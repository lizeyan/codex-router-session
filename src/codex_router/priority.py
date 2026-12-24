"""高优关注项匹配、行为消退消抖评估与相关会话 TODO 主动扫描引擎（v1.9）。

核心职责：
1. 两档优先级模型（默认「普通」 / 标记「高优」）：每条高优关注项支持组合规则匹配
   （项目/目录 + 主题关键词 + 显式绑定/排除会话），新开或分叉会话自动继承高优状态。
2. 行为消退与消抖判定（无硬性 upfront 有效期）：把 7 天作为默认内部基线，综合检测
   「高优项目持续无推进 + 用户精力明显转向其他项目」或「持续超过 7 天无推进/全部收尾」，
   通过连续消抖观察窗（默认 12h）避免频繁抖动，永远提请用户确认后再降级。
3. 会话级 TODO 主动扫描（聚焦对话与计划上下文，不扫代码仓 // TODO 注释）：
   刚设为高优时自动做一次初始扫描（覆盖受管会话 + 近 7 天未归档相关会话），稳态期按
   回合完成事件驱动 + 60 分钟低频兜底增量扫描，结合语义去重、自动销项与批量聚合推送。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Optional

from codex_router.app_server import RpcError
from codex_router.config import RouterConfig
from codex_router.extractor import (
    extract_source_kind,
    extract_subagent_parent_id,
    infer_project_name,
    is_thread_archived,
    truncate_text,
)
from codex_router.followup import is_in_quiet_hours, title_indicates_hold_or_done
from codex_router.store import RouterStore

LOGGER = logging.getLogger(__name__)

TODO_SCAN_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["new_todos", "completed_todo_ids"],
    "properties": {
        "new_todos": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "title",
                    "action_prompt",
                    "evidence",
                    "source_thread_id",
                    "related_thread_ids",
                ],
                "properties": {
                    "title": {"type": "string"},
                    "action_prompt": {"type": "string"},
                    "evidence": {"type": "string"},
                    "source_thread_id": {"type": "string"},
                    "related_thread_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                },
            },
        },
        "completed_todo_ids": {
            "type": "array",
            "items": {"type": "string"},
        },
    },
}

TODO_SCAN_DEV_INSTRUCTIONS = """你是 Codex Router 的高优项目待办（TODO）发现器。
你的唯一目标是从给定「高优关注项」关联的多个会话上下文中，发现**真正值得向用户确认“要不要做”的遗留或衍生可执行待办**，同时识别已经完成的旧待办以自动销项。

请严格遵守以下 5 条硬规则，并只输出符合 JSON Schema 的纯 JSON：

1. 【宁缺毋滥，严格过滤噪点】
   - 仅提取同时满足以下条件的真实待办：
     (a) 来自会话的计划项、遗留风险、模型给出的后续验证/改造建议、未收口收尾步骤或跨会话遗漏项；
     (b) 当前**没有正在执行中**（如果对应会话状态是 active 且正在执行这件事，绝不能提取为 TODO）；
     (c) **尚未被后续回合完成或覆盖**；
     (d) 动作具体、边界清晰，值得单独询问用户要不要派发执行。
   - 严禁提取空泛废话（如“继续观察”“持续关注”“等待后续结果”）。如果没有高价值待办，`new_todos` 必须返回空数组 `[]`。

2. 【严格去重与拒绝重复打扰】
   - 仔细核对输入中的 `existing_open_todos`（已提出/暂缓/已接受的待办）与 `dismissed_todos`（用户明确点过“不用做”的待办）。
   - 任何与上述已有或已忽略待办语义相同或高度重叠的事项，绝不允许再次出现在 `new_todos` 中。

3. 【自动销项（completed_todo_ids）】
   - 检查 `existing_open_todos` 中的每一条 `todo_id`：如果相关会话的最新进展、结论或状态已明确表明该待办已完成、已落盘或不再成立，将该 `todo_id` 放入 `completed_todo_ids`。

4. 【自包含且可直接派发】
   - `title`（<=36 中文字）：清晰可读、自包含，保留具体业务对象/初心锚点，不依赖读者翻原会话才能看懂。
   - `action_prompt`（<=260 字）：可直接作为任务指令派发给编码会话执行的具体内容（说明目标、范围与核验口径）。
   - `evidence`（<=60 字）：简明交代在哪个会话的哪段进展/计划中看到该遗留点。
   - `source_thread_id`：必须填写输入 `sessions` 中真实存在的完整 `thread_id`（跨会话综合待办选最主要的一个放入 `source_thread_id`，其余全部放入 `related_thread_ids`）。

5. 【数量上限】
   - 单次扫描最多返回 5 条最高价值的 `new_todos`，优先保留影响高优项目交付或验收的关键遗留项。"""


def normalize_str_list(values: Optional[list[Any]]) -> list[str]:
    """清洗并按大小写无关去重字符串列表，保持首次出现顺序。"""
    if not values:
        return []
    seen: set[str] = set()
    result: list[str] = []
    for item in values:
        cleaned = str(item or "").strip()
        if not cleaned:
            continue
        lowered = cleaned.lower()
        if lowered in seen:
            continue
        seen.add(lowered)
        result.append(cleaned)
    return result


def _thread_id_in_list(thread_id: str, candidates: list[str]) -> bool:
    """支持完整 thread_id 或 8+ 位前缀匹配，便于用户按短 ID 绑定或排除会话。"""
    tid_lower = str(thread_id or "").strip().lower()
    if not tid_lower:
        return False
    for raw in candidates:
        cand = str(raw or "").strip().lower()
        if not cand:
            continue
        if tid_lower == cand:
            return True
        if len(cand) >= 6 and tid_lower.startswith(cand):
            return True
    return False


def match_session_to_focus(
    session: dict[str, Any], focus: dict[str, Any]
) -> Optional[str]:
    """判断单个会话是否归属某条活跃高优关注项；命中时返回可读命中原因，未命中返回 None。

    匹配优先级：显式排除 > 显式绑定 > 项目/目录匹配 > 主题关键词匹配。
    """
    if str(focus.get("state") or "active") != "active":
        return None
    thread_id = str(session.get("thread_id") or "").strip()
    if not thread_id:
        return None

    excluded = list(focus.get("excluded_thread_ids") or [])
    if _thread_id_in_list(thread_id, excluded):
        return None

    pinned = list(focus.get("pinned_thread_ids") or [])
    if _thread_id_in_list(thread_id, pinned):
        return "pinned"

    raw_cwd = str(session.get("cwd") or "").strip()
    project_name = infer_project_name(raw_cwd).lower() if raw_cwd else ""
    cwd_lower = raw_cwd.replace("\\", "/").rstrip("/").lower()
    cwd_parts = {part.lower() for part in Path(raw_cwd).parts if part} if raw_cwd else set()

    for raw_proj in focus.get("projects") or []:
        proj = str(raw_proj or "").strip()
        if not proj:
            continue
        proj_lower = proj.replace("\\", "/").rstrip("/").lower()
        if "/" in proj_lower:
            if cwd_lower == proj_lower or cwd_lower.startswith(f"{proj_lower}/"):
                return f"project:{proj}"
        else:
            if project_name == proj_lower or proj_lower in cwd_parts:
                return f"project:{proj}"

    keywords = list(focus.get("keywords") or [])
    if keywords:
        summary = session.get("summary") or {}
        haystack_parts = [
            str(session.get("display_title") or ""),
            str(session.get("name") or ""),
            str(session.get("git_branch") or ""),
            str(summary.get("mission") or ""),
            str(summary.get("progress_short") or ""),
            raw_cwd,
        ]
        haystack = " ".join(haystack_parts).lower()
        for raw_kw in keywords:
            kw = str(raw_kw or "").strip()
            if kw and kw.lower() in haystack:
                return f"keyword:{kw}"

    return None


def resolve_session_priorities(
    sessions: list[dict[str, Any]],
    active_focuses: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """批量解析一组会话命中的高优关注项列表，返回 thread_id -> 命中关注项摘要列表。"""
    mapping: dict[str, list[dict[str, Any]]] = {}
    if not active_focuses:
        return mapping
    for sess in sessions:
        tid = str(sess.get("thread_id") or "").strip()
        if not tid:
            continue
        matched: list[dict[str, Any]] = []
        for focus in active_focuses:
            reason = match_session_to_focus(sess, focus)
            if reason is not None:
                matched.append(
                    {
                        "focus_id": str(focus["focus_id"]),
                        "name": str(focus["name"]),
                        "reason": reason,
                    }
                )
        if matched:
            mapping[tid] = matched
    return mapping


def filter_focus_sessions(
    sessions: list[dict[str, Any]], focus: dict[str, Any]
) -> list[dict[str, Any]]:
    """筛选归属指定高优关注项的所有会话，并在浅拷贝结果上标注 match_reason。"""
    matched: list[dict[str, Any]] = []
    for sess in sessions:
        reason = match_session_to_focus(sess, focus)
        if reason is not None:
            enriched = dict(sess)
            enriched["match_reason"] = reason
            matched.append(enriched)
    return matched


def normalize_todo_fingerprint(focus_id: str, title: str) -> str:
    """为待办标题生成去标点、大小写无关的稳定指纹，作为语义去重之外的确定性兜底防线。"""
    cleaned = re.sub(r"[\W_]+", "", str(title or "").lower(), flags=re.UNICODE)
    digest = hashlib.sha256(f"{focus_id}:{cleaned}".encode("utf-8")).hexdigest()[:16]
    return f"tfp_{digest}"


def format_idle_days_label(seconds: float) -> str:
    """将高优项目静默时长格式化为直观中文表达（如 3 天 12 小时 / 7 天）。"""
    total_hours = max(1, int(seconds // 3600))
    days, hours = divmod(total_hours, 24)
    if days <= 0:
        return f"{hours} 小时"
    if hours == 0:
        return f"{days} 天"
    return f"{days} 天 {hours} 小时"


def evaluate_focus_fadeout(
    focus: dict[str, Any],
    *,
    all_top_sessions: list[dict[str, Any]],
    recent_dispatches: list[dict[str, Any]],
    now_ts: float,
    config: RouterConfig,
) -> dict[str, Any]:
    """基于用户真实精力流向评估某条高优关注项是否可能已消退，内置连续消抖防止频繁切换。

    判定原则：
    - 若存在进行中的高优会话，或仍在用户点选「继续保持高优」后的冷却期内，立即重置消抖状态。
    - 条件 A（精力转移）：高优项目自身持续无活跃 >= shift_idle（默认 3 天），且期间用户在其他非高优
      项目上有明显活跃推进（>= 2 个其他会话或 >= 3 次其他会话活跃/派发），避免把周末/休假误判为消退。
    - 条件 B（默认内部 7 天基线）：高优项目持续无推进 >= default_idle（默认 7 天），且关联会话均已
      收尾/无进行中或期间存在其他项目活动。
    - 消抖门禁：首次命中后先记录 fadeout_candidate_since，持续满 debounce（默认 12h）无新投入才推确认卡。
    """
    focus_id = str(focus["focus_id"])
    focus_name = str(focus["name"])
    matched = filter_focus_sessions(all_top_sessions, focus)
    matched_ids = {str(s["thread_id"]) for s in matched}

    has_active_matched = any(str(s.get("status")) == "active" for s in matched)
    latest_engagement = int(focus.get("last_user_engagement_at") or focus.get("created_at") or 0)
    for sess in matched:
        # 仅统计真实会话活跃与回合完成时间，不把后台只读摘要刷新算作用户投入
        sess_ts = max(
            int(sess.get("last_activity_at") or 0),
            int(sess.get("completed_at") or 0),
        )
        if sess_ts > latest_engagement:
            latest_engagement = sess_ts
    for dsp in recent_dispatches:
        dsp_ts = int(dsp.get("created_at") or 0)
        if dsp_ts <= latest_engagement:
            continue
        if (
            str(dsp.get("target_thread_id") or "") in matched_ids
            or str(dsp.get("result_thread_id") or "") in matched_ids
        ):
            latest_engagement = dsp_ts

    cooldown_until = focus.get("fadeout_cooldown_until")
    if has_active_matched or (cooldown_until is not None and int(cooldown_until) > now_ts):
        return {
            "focus_id": focus_id,
            "action": "reset",
            "latest_engagement_at": latest_engagement,
            "idle_seconds": max(0.0, now_ts - latest_engagement),
            "reason_summary": None,
        }

    idle_seconds = max(0.0, now_ts - latest_engagement)
    other_sessions = [
        s for s in all_top_sessions if str(s.get("thread_id")) not in matched_ids
    ]
    other_active_sessions: list[dict[str, Any]] = []
    for sess in other_sessions:
        sess_ts = max(
            int(sess.get("last_activity_at") or 0),
            int(sess.get("completed_at") or 0),
        )
        if str(sess.get("status")) == "active" or sess_ts > latest_engagement:
            other_active_sessions.append(sess)

    other_projects = sorted(
        {
            infer_project_name(s.get("cwd"))
            for s in other_active_sessions
            if s.get("cwd")
        }
    )
    other_dispatches = [
        d
        for d in recent_dispatches
        if int(d.get("created_at") or 0) > latest_engagement
        and str(d.get("target_thread_id") or "") not in matched_ids
        and str(d.get("result_thread_id") or "") not in matched_ids
    ]

    all_matched_finished = bool(matched) and all(
        str(s.get("status")) != "active"
        and (
            str((s.get("followup") or {}).get("status") or "") in ("completed", "on_hold")
            or title_indicates_hold_or_done(s.get("display_title"))
            or title_indicates_hold_or_done(s.get("name"))
        )
        for s in matched
    )

    other_activity_score = len(other_active_sessions) + len(other_dispatches)
    effort_shifted = (
        idle_seconds >= config.priority_fadeout_shift_idle_seconds
        and (
            len(other_active_sessions) >= config.priority_fadeout_other_active_min_sessions
            or other_activity_score >= 3
        )
    )
    baseline_stale = (
        idle_seconds >= config.priority_fadeout_default_idle_seconds
        and (
            all_matched_finished
            or not matched
            or other_activity_score >= 1
        )
    )

    if not effort_shifted and not baseline_stale:
        return {
            "focus_id": focus_id,
            "action": "reset",
            "latest_engagement_at": latest_engagement,
            "idle_seconds": idle_seconds,
            "reason_summary": None,
        }

    candidate_since = focus.get("fadeout_candidate_since")
    if candidate_since is None:
        return {
            "focus_id": focus_id,
            "action": "start_debounce",
            "candidate_since": int(now_ts),
            "latest_engagement_at": latest_engagement,
            "idle_seconds": idle_seconds,
            "reason_summary": None,
        }

    if (now_ts - int(candidate_since)) < config.priority_fadeout_debounce_seconds:
        return {
            "focus_id": focus_id,
            "action": "debouncing",
            "candidate_since": int(candidate_since),
            "latest_engagement_at": latest_engagement,
            "idle_seconds": idle_seconds,
            "reason_summary": None,
        }

    prompted_at = focus.get("fadeout_prompted_at")
    if prompted_at is not None and int(prompted_at) >= int(candidate_since):
        return {
            "focus_id": focus_id,
            "action": "already_prompted",
            "candidate_since": int(candidate_since),
            "latest_engagement_at": latest_engagement,
            "idle_seconds": idle_seconds,
            "reason_summary": None,
        }

    idle_label = format_idle_days_label(idle_seconds)
    if effort_shifted:
        proj_preview = "、".join(other_projects[:3]) if other_projects else "其他项目"
        if len(other_projects) > 3:
            proj_preview += f" 等 {len(other_projects)} 个项目"
        reason_summary = (
            f"「{focus_name}」已连续 {idle_label} 无新推进，期间你的主要精力转向了 "
            f"{proj_preview}（涉及 {len(other_active_sessions)} 个活跃/近期会话）"
        )
    elif all_matched_finished:
        reason_summary = (
            f"「{focus_name}」已连续 {idle_label} 无新推进，且关联会话均已标记完成或暂缓"
        )
    else:
        reason_summary = (
            f"「{focus_name}」已连续 {idle_label} 无新推进，当前无进行中任务"
        )

    return {
        "focus_id": focus_id,
        "action": "prompt_fadeout",
        "candidate_since": int(candidate_since),
        "latest_engagement_at": latest_engagement,
        "idle_seconds": idle_seconds,
        "other_projects": other_projects[:5],
        "other_active_count": len(other_active_sessions),
        "matched_count": len(matched),
        "reason_summary": reason_summary,
    }


def parse_todo_scan_json(raw_text: str) -> dict[str, Any]:
    """解析 TODO 扫描器模型输出 JSON（兼容偶发 Markdown 代码块包裹）。"""
    cleaned = str(raw_text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.S)
    parsed = json.loads(cleaned)
    raw_todos = parsed.get("new_todos") or []
    new_todos: list[dict[str, Any]] = []
    for entry in raw_todos:
        if not isinstance(entry, dict):
            continue
        title = truncate_text(str(entry.get("title") or "").strip(), 48)
        action_prompt = truncate_text(str(entry.get("action_prompt") or "").strip(), 400)
        evidence = truncate_text(str(entry.get("evidence") or "").strip(), 100)
        source_tid = str(entry.get("source_thread_id") or "").strip()
        related = normalize_str_list(entry.get("related_thread_ids"))
        if not title or not action_prompt or not source_tid:
            continue
        if source_tid not in related:
            related = [source_tid, *related]
        new_todos.append(
            {
                "title": title,
                "action_prompt": action_prompt,
                "evidence": evidence or "来自关联会话最新进展中的未落盘后续事项",
                "source_thread_id": source_tid,
                "related_thread_ids": related[:6],
            }
        )
    completed_ids = normalize_str_list(parsed.get("completed_todo_ids"))
    return {
        "new_todos": new_todos[:5],
        "completed_todo_ids": completed_ids,
    }


def _extract_recent_turn_snippets(
    thread_obj: Optional[dict[str, Any]], *, max_turns: int = 3
) -> dict[str, Any]:
    """从 thread/read(includeTurns=True) 中只读提取最近若干回合的用户诉求、助手结论与计划项。"""
    if not isinstance(thread_obj, dict):
        return {"latest_turn_id": None, "recent_turns": [], "plan_items": []}
    turns = thread_obj.get("turns") or []
    if not isinstance(turns, list) or not turns:
        return {"latest_turn_id": None, "recent_turns": [], "plan_items": []}

    latest_turn_id = str((turns[-1] or {}).get("id") or "").strip() or None
    tail = turns[-max_turns:]
    recent_turns: list[dict[str, Any]] = []
    plan_items: list[str] = []

    for turn in tail:
        if not isinstance(turn, dict):
            continue
        user_texts: list[str] = []
        agent_texts: list[str] = []
        for item in turn.get("items") or []:
            if not isinstance(item, dict):
                continue
            itype = str(item.get("type") or "")
            if itype == "userMessage":
                parts = [
                    str(c.get("text") or "").strip()
                    for c in (item.get("content") or [])
                    if isinstance(c, dict) and c.get("type") == "text" and c.get("text")
                ]
                joined = " ".join(parts).strip()
                if joined:
                    user_texts.append(truncate_text(joined, 220))
            elif itype == "agentMessage":
                text = str(item.get("text") or "").strip()
                if text:
                    agent_texts.append(truncate_text(text, 480))
            elif itype == "plan":
                plan_text = str(item.get("text") or "").strip()
                if plan_text:
                    plan_items.append(truncate_text(plan_text, 300))
                for step in item.get("steps") or item.get("plan") or []:
                    if isinstance(step, dict):
                        st_status = str(step.get("status") or "").strip()
                        st_text = str(step.get("step") or step.get("text") or "").strip()
                        if st_text:
                            plan_items.append(
                                truncate_text(
                                    f"[{st_status}] {st_text}" if st_status else st_text,
                                    120,
                                )
                            )
        recent_turns.append(
            {
                "turn_id": str(turn.get("id") or "")[:12],
                "status": str(turn.get("status") or ""),
                "user": user_texts[-1] if user_texts else "",
                "agent_tail": agent_texts[-1] if agent_texts else "",
            }
        )
    return {
        "latest_turn_id": latest_turn_id,
        "recent_turns": recent_turns,
        "plan_items": plan_items[-10:],
    }


class PriorityManager:
    """高优项目生命周期管理器：负责相关会话 TODO 增量扫描、批量推送入队与行为消退确认。"""

    def __init__(
        self,
        client: Any,
        store: RouterStore,
        config: RouterConfig,
    ) -> None:
        self._client = client
        self._store = store
        self._config = config
        self._scan_locks_guard = threading.Lock()
        self._focus_locks: dict[str, threading.Lock] = {}
        # 记录最近一次后台 TODO 扫描 LLM 失败的时间，避免上游短暂波动时每轮对账高频重试
        self._last_scan_failed_at: dict[str, float] = {}

    def _lock_for(self, focus_id: str) -> threading.Lock:
        """按 focus_id 返回独立锁，防止后台对账与手动 scan_now 并发扫描同一高优项。"""
        with self._scan_locks_guard:
            lock = self._focus_locks.get(focus_id)
            if lock is None:
                lock = threading.Lock()
                self._focus_locks[focus_id] = lock
            return lock

    def discover_focus_sessions(
        self,
        focus: dict[str, Any],
        *,
        now_ts: float,
        include_recent_unmanaged: bool = False,
        exclude_thread_id: Optional[str] = None,
        max_sessions: int = 8,
    ) -> list[dict[str, Any]]:
        """汇总归属指定高优关注项的顶层会话；初始扫描时额外补充近 7 天未归档的近期会话。"""
        lookback_s = (
            self._config.priority_todo_initial_lookback_seconds
            if include_recent_unmanaged
            else self._config.recent_window_seconds
        )
        managed = self._store.list_top_level_sessions(
            scope="recent",
            recent_window_seconds=lookback_s,
            exclude_thread_id=exclude_thread_id,
            now_ts=int(now_ts),
        )
        matched_by_id: dict[str, dict[str, Any]] = {}
        for sess in filter_focus_sessions(managed, focus):
            matched_by_id[str(sess["thread_id"])] = sess

        if include_recent_unmanaged and self._client is not None:
            cutoff = now_ts - self._config.priority_todo_initial_lookback_seconds
            try:
                resp = self._client.request(
                    "thread/list",
                    {
                        "archived": False,
                        "limit": 100,
                        "sortKey": "updated_at",
                    },
                    timeout=10.0,
                )
                for item in resp.get("data") or []:
                    if not isinstance(item, dict):
                        continue
                    tid = str(item.get("id") or "").strip()
                    if not tid or tid in matched_by_id:
                        continue
                    if exclude_thread_id and tid == exclude_thread_id:
                        continue
                    if item.get("ephemeral") or is_thread_archived(item):
                        continue
                    if extract_subagent_parent_id(item) is not None:
                        continue
                    if extract_source_kind(item) == "exec":
                        continue
                    updated_at = int(item.get("updatedAt") or item.get("createdAt") or 0)
                    if updated_at < cutoff:
                        continue
                    synthetic = {
                        "thread_id": tid,
                        "name": item.get("name") or item.get("preview") or tid[:8],
                        "display_title": item.get("name") or item.get("preview") or tid[:8],
                        "cwd": item.get("cwd"),
                        "git_branch": (item.get("gitInfo") or {}).get("branch")
                        if isinstance(item.get("gitInfo"), dict)
                        else None,
                        "status": str((item.get("status") or {}).get("type") or "notLoaded"),
                        "last_activity_at": updated_at,
                        "summary": {},
                        "followup": {},
                    }
                    reason = match_session_to_focus(synthetic, focus)
                    if reason is not None:
                        synthetic["match_reason"] = reason
                        matched_by_id[tid] = synthetic
            except Exception as exc:
                LOGGER.debug("初始扫描补充近 7 天未归档会话失败（跳过）: %s", exc)

        ordered = sorted(
            matched_by_id.values(),
            key=lambda s: int(s.get("last_activity_at") or 0),
            reverse=True,
        )
        return ordered[:max_sessions]

    def _build_session_context_for_scan(self, sess: dict[str, Any]) -> dict[str, Any]:
        """为单个高优关联会话组装只读对话与计划上下文，供 TODO 发现器精准识别遗留事项。"""
        tid = str(sess["thread_id"])
        summary = sess.get("summary") or {}
        followup = sess.get("followup") or {}
        snippets: dict[str, Any] = {
            "latest_turn_id": sess.get("completed_turn_id") or sess.get("active_turn_id"),
            "recent_turns": [],
            "plan_items": [],
        }
        if self._client is not None:
            try:
                read_res = self._client.request(
                    "thread/read",
                    {"threadId": tid, "includeTurns": True},
                    timeout=10.0,
                )
                thread_obj = read_res.get("thread") if isinstance(read_res, dict) else None
                snippets = _extract_recent_turn_snippets(thread_obj, max_turns=3)
            except Exception as exc:
                LOGGER.debug("TODO 扫描读取会话 %s 最近回合失败，降级使用摘要: %s", tid[:8], exc)

        return {
            "thread_id": tid,
            "short_id": tid[:8],
            "title": str(sess.get("display_title") or sess.get("name") or tid[:8]),
            "project": infer_project_name(sess.get("cwd")),
            "status": str(sess.get("status") or "unknown"),
            "followup_status": followup.get("status"),
            "mission": summary.get("mission") or "",
            "progress_short": summary.get("progress_short") or "",
            "progress_detail": summary.get("progress_detail") or "",
            "blocker_or_risk": summary.get("blocker_or_risk") or "",
            "next_step": summary.get("next_step") or "",
            "latest_turn_id": snippets["latest_turn_id"],
            "plan_items": snippets["plan_items"],
            "recent_turns": snippets["recent_turns"],
        }

    def _invoke_ephemeral_todo_llm(
        self, payload: dict[str, Any]
    ) -> Optional[dict[str, Any]]:
        """在单个 ephemeral=True 临时线程内经通知流调用轻量快模型执行 TODO 识别与自动销项。"""
        if self._client is None:
            return None
        # codex app-server 不支持对 ephemeral 线程调用 thread/read(includeTurns=True)，
        # 因此必须在 thread/start 前记录通知水位，经 turn/completed 与 item/completed 通知流回收结果。
        watermark = self._client.notification_watermark()
        try:
            start_res = self._client.request(
                "thread/start",
                {
                    "cwd": str(self._config.db_path.parent),
                    "model": self._config.summary_model,
                    "approvalPolicy": "never",
                    "sandbox": "read-only",
                    "developerInstructions": TODO_SCAN_DEV_INSTRUCTIONS,
                    "ephemeral": True,
                },
                timeout=20.0,
            )
            ephemeral_tid = start_res["thread"]["id"]
        except (RpcError, KeyError, TimeoutError) as exc:
            LOGGER.warning("启动高优 TODO 扫描临时线程失败: %s", exc)
            return None

        try:
            prompt_text = (
                "请根据以下高优项目及其关联会话的最新上下文，输出符合 JSON Schema 的待办扫描结果：\n"
                + json.dumps(payload, ensure_ascii=False)
            )
            turn_params: dict[str, Any] = {
                "threadId": ephemeral_tid,
                "input": [{"type": "text", "text": prompt_text, "text_elements": []}],
                "effort": self._config.summary_effort,
                "outputSchema": TODO_SCAN_OUTPUT_SCHEMA,
            }
            try:
                turn_res = self._client.request("turn/start", turn_params, timeout=20.0)
            except RpcError:
                # 部分模型路由可能不支持结构化 outputSchema，自动降级为纯 Prompt JSON 约束
                turn_params.pop("outputSchema", None)
                turn_res = self._client.request("turn/start", turn_params, timeout=20.0)

            turn_id = turn_res["turn"]["id"]
            done = self._client.wait_for_notification(
                lambda msg: msg.get("method") == "turn/completed"
                and msg.get("params", {}).get("threadId") == ephemeral_tid
                and msg.get("params", {}).get("turn", {}).get("id") == turn_id,
                timeout=60.0,
                since_watermark=watermark,
            )
            if done is None:
                LOGGER.warning("高优 TODO 扫描回合超时: thread=%s", ephemeral_tid)
                return None
            done_status = str(
                ((done.get("params") or {}).get("turn") or {}).get("status") or ""
            )
            if done_status and done_status != "completed":
                LOGGER.warning(
                    "高优 TODO 扫描回合未正常完成: thread=%s status=%s",
                    ephemeral_tid,
                    done_status,
                )
                return None

            final_text = ""
            for msg in self._client.notifications_since(watermark):
                params = msg.get("params") or {}
                if params.get("threadId") != ephemeral_tid:
                    continue
                if msg.get("method") == "item/completed":
                    item_obj = params.get("item") or {}
                    if item_obj.get("type") == "agentMessage" and item_obj.get("text"):
                        final_text = str(item_obj["text"])

            if not final_text:
                LOGGER.warning("高优 TODO 扫描返回空文本: thread=%s", ephemeral_tid)
                return None
            return parse_todo_scan_json(final_text)
        except (RpcError, KeyError, ValueError, json.JSONDecodeError, TimeoutError) as exc:
            LOGGER.warning("高优 TODO 扫描轻量模型调用或解析失败: %s", exc)
            return None

    def scan_focus_todos(
        self,
        focus: dict[str, Any],
        *,
        now_ts: Optional[float] = None,
        force: bool = False,
        exclude_thread_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """扫描单个高优关注项的关联会话，增量入库新 TODO 并自动销项已完成旧 TODO。"""
        current_ts = time.time() if now_ts is None else float(now_ts)
        focus_id = str(focus["focus_id"])
        with self._lock_for(focus_id):
            fresh_focus = self._store.get_priority_focus(focus_id)
            if fresh_focus is None or fresh_focus.get("state") != "active":
                return {"focus_id": focus_id, "skipped": "inactive", "created": 0, "auto_done": 0}

            is_initial = not bool(fresh_focus.get("initial_scan_done"))
            sessions = self.discover_focus_sessions(
                fresh_focus,
                now_ts=current_ts,
                include_recent_unmanaged=is_initial or force,
                exclude_thread_id=exclude_thread_id,
            )
            cursors = dict(fresh_focus.get("scan_cursors") or {})
            changed_sessions: list[dict[str, Any]] = []
            for sess in sessions:
                tid = str(sess["thread_id"])
                prev_cursor = cursors.get(tid) or {}
                curr_act = int(sess.get("last_activity_at") or 0)
                curr_turn = str(sess.get("completed_turn_id") or "")
                if (
                    force
                    or is_initial
                    or tid not in cursors
                    or curr_act > int(prev_cursor.get("last_activity_at") or 0)
                    or (curr_turn and curr_turn != str(prev_cursor.get("last_turn_id") or ""))
                ):
                    changed_sessions.append(sess)

            if not sessions:
                self._store.update_priority_focus_scan_state(
                    focus_id,
                    initial_scan_done=True,
                    last_todo_scan_at=int(current_ts),
                    scan_cursors=cursors,
                )
                return {"focus_id": focus_id, "skipped": "no_sessions", "created": 0, "auto_done": 0}

            if not changed_sessions and not force and not is_initial:
                self._store.update_priority_focus_scan_state(
                    focus_id,
                    initial_scan_done=True,
                    last_todo_scan_at=int(current_ts),
                    scan_cursors=cursors,
                )
                return {"focus_id": focus_id, "skipped": "unchanged", "created": 0, "auto_done": 0}

            session_contexts = [
                self._build_session_context_for_scan(sess) for sess in sessions
            ]
            valid_tids = {ctx["thread_id"] for ctx in session_contexts}
            existing_todos = self._store.list_priority_todos(focus_id=focus_id, limit=60)
            open_todos = [
                {
                    "todo_id": t["todo_id"],
                    "title": t["title"],
                    "state": t["state"],
                    "source_thread_id": t["source_thread_id"],
                }
                for t in existing_todos
                if t["state"] in ("proposed", "snoozed", "accepted")
            ]
            dismissed_todos = [
                {"title": t["title"], "source_thread_id": t["source_thread_id"]}
                for t in existing_todos
                if t["state"] in ("dismissed", "done")
            ]
            known_fingerprints = {str(t["fingerprint"]) for t in existing_todos}

            llm_payload = {
                "focus": {
                    "focus_id": focus_id,
                    "name": fresh_focus["name"],
                    "description": fresh_focus.get("description") or "",
                    "projects": fresh_focus.get("projects") or [],
                    "keywords": fresh_focus.get("keywords") or [],
                },
                "scan_mode": "initial" if is_initial else "incremental",
                "sessions": session_contexts,
                "existing_open_todos": open_todos,
                "dismissed_todos": dismissed_todos[:30],
            }
            scan_result = self._invoke_ephemeral_todo_llm(llm_payload)
            if scan_result is None:
                return {"focus_id": focus_id, "skipped": "llm_failed", "created": 0, "auto_done": 0}

            auto_done = 0
            open_id_set = {item["todo_id"] for item in open_todos}
            for done_id in scan_result.get("completed_todo_ids") or []:
                if done_id in open_id_set:
                    updated = self._store.update_priority_todo_state(
                        done_id, state="done", now_ts=int(current_ts)
                    )
                    if updated is not None:
                        auto_done += 1

            created = 0
            ctx_turn_map = {ctx["thread_id"]: ctx.get("latest_turn_id") for ctx in session_contexts}
            for item in scan_result.get("new_todos") or []:
                source_tid = str(item["source_thread_id"])
                if source_tid not in valid_tids:
                    continue
                fp = normalize_todo_fingerprint(focus_id, item["title"])
                if fp in known_fingerprints:
                    continue
                related = [tid for tid in item.get("related_thread_ids") or [] if tid in valid_tids]
                if source_tid not in related:
                    related = [source_tid, *related]
                self._store.create_priority_todo(
                    focus_id=focus_id,
                    source_thread_id=source_tid,
                    related_thread_ids=related,
                    title=item["title"],
                    action_prompt=item["action_prompt"],
                    evidence=item["evidence"],
                    fingerprint=fp,
                    source_turn_id=ctx_turn_map.get(source_tid),
                    now_ts=int(current_ts),
                )
                known_fingerprints.add(fp)
                created += 1

            for sess in sessions:
                tid = str(sess["thread_id"])
                cursors[tid] = {
                    "last_activity_at": int(sess.get("last_activity_at") or 0),
                    "last_turn_id": str(sess.get("completed_turn_id") or ctx_turn_map.get(tid) or ""),
                    "scanned_at": int(current_ts),
                }
            self._store.update_priority_focus_scan_state(
                focus_id,
                initial_scan_done=True,
                last_todo_scan_at=int(current_ts),
                scan_cursors=cursors,
            )
            return {
                "focus_id": focus_id,
                "skipped": None,
                "scanned_sessions": len(sessions),
                "created": created,
                "auto_done": auto_done,
            }

    def enqueue_due_todo_pushes(
        self,
        focus: dict[str, Any],
        *,
        now_ts: float,
    ) -> int:
        """唤醒到期暂缓待办，并将同一高优关注项下未推送的 proposed TODO 聚合成单条推送事件。"""
        focus_id = str(focus["focus_id"])
        self._store.wake_due_snoozed_todos(focus_id=focus_id, now_ts=int(now_ts))
        if is_in_quiet_hours(now_ts, self._config.followup_quiet_hours):
            return 0

        unprompted = self._store.list_unprompted_proposed_todos(
            focus_id=focus_id,
            limit=max(1, int(self._config.priority_todo_max_per_push)),
        )
        if not unprompted:
            return 0

        todo_ids = [str(item["todo_id"]) for item in unprompted]
        # 把 updated_at 纳入批次指纹：暂缓到期唤醒会刷新 updated_at，确保唤醒后能够重新推送而非被旧 dedup_key 吞掉
        batch_tokens = sorted(
            f"{item['todo_id']}:{int(item.get('updated_at') or 0)}"
            for item in unprompted
        )
        batch_key = hashlib.sha256(",".join(batch_tokens).encode("utf-8")).hexdigest()[:12]
        items_payload: list[dict[str, Any]] = []
        for item in unprompted:
            src_sess = self._store.get_session(str(item["source_thread_id"]))
            src_title = (
                (src_sess.get("display_title") or src_sess.get("name"))
                if src_sess
                else str(item["source_thread_id"])[:8]
            )
            items_payload.append(
                {
                    "todo_id": str(item["todo_id"]),
                    "title": str(item["title"]),
                    "action_prompt": str(item["action_prompt"]),
                    "evidence": str(item["evidence"]),
                    "source_thread_id": str(item["source_thread_id"]),
                    "source_short_id": str(item["source_thread_id"])[:8],
                    "source_title": str(src_title),
                    "related_thread_ids": list(item.get("related_thread_ids") or []),
                }
            )

        created = self._store.record_event_if_not_cooled_down(
            thread_id=f"focus:{focus_id}",
            severity="P2",
            event_type="priority_todo",
            dedup_key=f"focus:{focus_id}:priority_todo:{batch_key}",
            payload={
                "focus_id": focus_id,
                "focus_name": str(focus["name"]),
                "name": f"高优 · {focus['name']}",
                "is_high_priority": True,
                "todo_ids": todo_ids,
                "todos": items_payload,
                "detail": f"发现 {len(items_payload)} 条可能待办，待确认是否执行",
            },
            cooldown_seconds=None,
            now_ts=int(now_ts),
        )
        if created is not None:
            self._store.mark_priority_todos_prompted(todo_ids, now_ts=int(now_ts))
            return 1
        return 0

    def evaluate_cycle(
        self,
        *,
        now_ts: Optional[float] = None,
        exclude_thread_id: Optional[str] = None,
        completed_thread_ids: Optional[set[str]] = None,
        allow_llm_scan: bool = True,
        max_scans_per_cycle: int = 2,
    ) -> dict[str, Any]:
        """在 Daemon 对账循环中统一驱动高优 TODO 增量扫描、批量推送与行为消退评估。"""
        current_ts = time.time() if now_ts is None else float(now_ts)
        if not self._config.enable_priority_system:
            return {
                "focuses_active": 0,
                "scans_run": 0,
                "todos_created": 0,
                "todos_auto_done": 0,
                "events_created": 0,
                "fadeout_prompts": 0,
            }

        focuses = self._store.list_priority_focuses(state="active")
        if not focuses:
            return {
                "focuses_active": 0,
                "scans_run": 0,
                "todos_created": 0,
                "todos_auto_done": 0,
                "events_created": 0,
                "fadeout_prompts": 0,
            }

        all_top_sessions = self._store.list_top_level_sessions(
            exclude_thread_id=exclude_thread_id
        )
        recent_dispatches = self._store.list_recent_dispatches(
            since_ts=int(current_ts - max(self._config.priority_fadeout_default_idle_seconds, 7 * 86400))
        )
        completed_set = completed_thread_ids or set()
        in_quiet = is_in_quiet_hours(current_ts, self._config.followup_quiet_hours)

        scans_run = 0
        todos_created = 0
        todos_auto_done = 0
        events_created = 0
        fadeout_prompts = 0

        for focus in focuses:
            focus_id = str(focus["focus_id"])
            matched = filter_focus_sessions(all_top_sessions, focus)
            matched_ids = {str(s["thread_id"]) for s in matched}

            # 1) 根据匹配会话的真实活跃/完成刷新高优用户投入时间，并在有新推进时立即清零消退消抖计时
            latest_matched_ts = int(focus.get("last_user_engagement_at") or 0)
            has_active_matched = False
            for sess in matched:
                if str(sess.get("status")) == "active":
                    has_active_matched = True
                sess_ts = max(
                    int(sess.get("last_activity_at") or 0),
                    int(sess.get("completed_at") or 0),
                )
                if sess_ts > latest_matched_ts:
                    latest_matched_ts = sess_ts
            if has_active_matched or latest_matched_ts > int(focus.get("last_user_engagement_at") or 0):
                new_eng = int(current_ts) if has_active_matched else latest_matched_ts
                self._store.touch_priority_focus_engagement(
                    focus_id, engaged_at=new_eng, reset_fadeout=True
                )
                focus["last_user_engagement_at"] = new_eng
                focus["fadeout_candidate_since"] = None

            # 2) 按预算执行 TODO 扫描：新建高优项初始扫描 / 相关会话刚完成回合 / 60 分钟周期兜底
            if allow_llm_scan and scans_run < max_scans_per_cycle:
                needs_initial = not bool(focus.get("initial_scan_done"))
                event_triggered = bool(matched_ids & completed_set)
                last_scan = int(focus.get("last_todo_scan_at") or 0)
                cursors = focus.get("scan_cursors") or {}
                periodic_due = (
                    current_ts - last_scan >= self._config.priority_todo_scan_interval_seconds
                    and any(
                        int(s.get("last_activity_at") or 0) > last_scan
                        or str(s["thread_id"]) not in cursors
                        for s in matched
                    )
                )
                last_fail = self._last_scan_failed_at.get(focus_id, 0.0)
                fail_cooling = (current_ts - last_fail) < 120.0
                if (needs_initial or event_triggered or periodic_due) and not fail_cooling:
                    scan_res = self.scan_focus_todos(
                        focus,
                        now_ts=current_ts,
                        force=False,
                        exclude_thread_id=exclude_thread_id,
                    )
                    if scan_res.get("skipped") == "llm_failed":
                        self._last_scan_failed_at[focus_id] = current_ts
                    else:
                        self._last_scan_failed_at.pop(focus_id, None)
                        scans_run += 1
                    todos_created += int(scan_res.get("created") or 0)
                    todos_auto_done += int(scan_res.get("auto_done") or 0)

            # 3) 唤醒到期暂缓待办并聚合推送未推送的 proposed TODO
            events_created += self.enqueue_due_todo_pushes(focus, now_ts=current_ts)

            # 4) 行为消退与连续消抖评估（静默期内不发 P2 确认卡，但正常维护消抖计时）
            fade_res = evaluate_focus_fadeout(
                focus,
                all_top_sessions=all_top_sessions,
                recent_dispatches=recent_dispatches,
                now_ts=current_ts,
                config=self._config,
            )
            fade_action = fade_res["action"]
            if fade_action == "reset":
                if focus.get("fadeout_candidate_since") is not None:
                    self._store.update_priority_focus_fadeout(
                        focus_id, candidate_since=None
                    )
            elif fade_action == "start_debounce":
                self._store.update_priority_focus_fadeout(
                    focus_id, candidate_since=int(fade_res["candidate_since"])
                )
            elif fade_action == "prompt_fadeout" and not in_quiet:
                created = self._store.record_event_if_not_cooled_down(
                    thread_id=f"focus:{focus_id}",
                    severity="P2",
                    event_type="priority_fadeout",
                    dedup_key=f"focus:{focus_id}:fadeout:{fade_res['candidate_since']}",
                    payload={
                        "focus_id": focus_id,
                        "focus_name": str(focus["name"]),
                        "name": f"高优 · {focus['name']}",
                        "is_high_priority": True,
                        "detail": str(fade_res["reason_summary"]),
                        "idle_seconds": int(fade_res["idle_seconds"]),
                        "other_projects": list(fade_res.get("other_projects") or []),
                        "other_active_count": int(fade_res.get("other_active_count") or 0),
                        "matched_count": int(fade_res.get("matched_count") or 0),
                    },
                    cooldown_seconds=None,
                    now_ts=int(current_ts),
                )
                if created is not None:
                    self._store.update_priority_focus_fadeout(
                        focus_id,
                        candidate_since=int(fade_res["candidate_since"]),
                        prompted_at=int(current_ts),
                    )
                    events_created += 1
                    fadeout_prompts += 1

        return {
            "focuses_active": len(focuses),
            "scans_run": scans_run,
            "todos_created": todos_created,
            "todos_auto_done": todos_auto_done,
            "events_created": events_created,
            "fadeout_prompts": fadeout_prompts,
        }
