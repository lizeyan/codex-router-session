"""高优关注项两阶段语义匹配、行为消退消抖评估与相关会话 TODO 低频深度扫描引擎（v1.10）。

核心职责：
1. 两档优先级模型（默认「普通」 / 标记「高优」）：
   - 人工决策层最高优先级：`excluded_thread_ids` > `pinned_thread_ids`（显式绑定绕过 HOLD/done）> 过滤非活跃 HOLD/done 会话。
   - 显式 `scope` 分流：默认 `scope="topic"`（两阶段语义匹配：四路宽召回 + 批量语义精判 + SQLite 指纹缓存，
     读路径纯查缓存零 LLM 阻塞、失败绝不回退粗糙 OR）；仅当用户显式将整个代码仓标为高优时使用 `scope="project"` 整仓规则直通。
2. 行为消退与消抖判定（无硬性 upfront 有效期）：把 7 天作为默认内部基线，综合检测
   「高优项目持续无推进 + 用户精力明显转向其他项目」或「持续超过 7 天无推进/全部收尾」，
   通过连续消抖观察窗（默认 12h）避免频繁抖动，永远提请用户确认后再降级。
3. 会话级 TODO 低频深度扫描（聚焦对话与计划上下文，不扫代码仓 // TODO 注释）：
   取消回合完成即刻触发，改为纯低频定时深度扫描（默认每 6 小时，支持 4~8h 可配，夜间静默期既不扫也不推）；
   新设高优时自动做一次初始深扫（覆盖已沉淀的受管与近 7 天未归档相关会话），且单个会话处于 active 或
   刚结束不满 30 分钟时仅用于自动销项、绝不提炼新 TODO；深扫使用主模型 + medium 深度上下文并在后台
   异步执行，绝不阻塞 Daemon 的 15 秒状态对账与 P0/P1 异常推送。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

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

# 单次语义精判最多送入 15 条候选并逐批落盘：既避免冷启动 35 条单发超时，又保证局部失败时不丢失前批成果
PRIORITY_MATCH_BATCH_SIZE = 15


def _session_completed_at(sess: dict[str, Any]) -> int:
    """统一读取会话最近完成时间戳（兼容 SQLite 嵌套 followup.completed_at 与扁平字典）。"""
    followup = sess.get("followup")
    nested = followup.get("completed_at") if isinstance(followup, dict) else None
    raw = nested if nested is not None else sess.get("completed_at")
    try:
        return int(raw or 0)
    except (TypeError, ValueError):
        return 0


def _session_completed_turn_id(sess: dict[str, Any]) -> str:
    """统一读取会话最近完成回合 ID（兼容 SQLite 嵌套 followup.completed_turn_id 与扁平字典）。"""
    followup = sess.get("followup")
    nested = followup.get("completed_turn_id") if isinstance(followup, dict) else None
    raw = nested if nested is not None else sess.get("completed_turn_id")
    return str(raw or "").strip()


def is_todo_source_active_or_stale(
    src_sess: Optional[dict[str, Any]],
    *,
    source_turn_id: Optional[str] = None,
) -> bool:
    """判断 TODO 来源会话是否正处于运行中，或已推进到新回合导致该待办可能过时。

    用于深扫写库前、入队推送前与 Pusher 发送前三道活态门禁；
    若来源会话不在受管会话表中（如仅来自 7 天历史未受管会话），返回 False 避免误杀历史待办。
    """
    if src_sess is None:
        return False
    if str(src_sess.get("status") or "") == "active":
        return True
    live_turn_id = _session_completed_turn_id(src_sess)
    if live_turn_id == "__pending__":
        return True
    src_tid = str(source_turn_id or "").strip()
    if (
        src_tid
        and live_turn_id
        and not (
            live_turn_id.startswith("baseline:") and not src_tid.startswith("baseline:")
        )
        and live_turn_id != src_tid
    ):
        return True
    return False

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

TODO_SCAN_DEV_INSTRUCTIONS = """你是 Codex Router 的高优项目深度待办（TODO）审计器。
你每天只运行 2~3 次低频深度巡检，因此必须对输入中所有关联会话的首轮原始目标、最近多轮完整对话、全部计划项与状态摘要做交叉核对：
找出**真正被遗忘、尚未被其他会话承接、且值得向用户确认“要不要做”的高价值遗留或衍生可执行待办**，同时精准识别已经落盘或过时的旧待办以自动销项。

请严格遵守以下 6 条硬规则，并只输出符合 JSON Schema 的纯 JSON：

1. 【严守热会话保护红线（eligible_for_new_todos）】
   - 输入 `sessions` 中每个会话都有布尔字段 `eligible_for_new_todos`。
   - 凡是 `eligible_for_new_todos == false` 的会话（正在 active 执行，或刚完成不满 30 分钟、用户可能正在阅读与操作）：
     **绝对禁止**将其作为 `new_todos` 的 `source_thread_id`，也不要从该会话的新近发言里提炼新待办！
   - 这些热会话仅作为只读上下文，用来交叉判断：① 某个旧 TODO 是否已被该会话承接或完成（放入 `completed_todo_ids`）；② 其他已沉淀会话里的潜在遗留项是否已经被该热会话正在推进（若正在推进则不要重复提）。

2. 【宁缺毋滥，跨会话交叉核对，严格过滤噪点】
   - 仅提取同时满足以下条件的真实待办：
     (a) 来自已沉淀会话（`eligible_for_new_todos == true`）的未完成计划项、明确遗留风险、模型或用户提到的后续验证/改造建议、未收口收尾步骤或跨会话遗漏项；
     (b) 当前**没有在任何会话中正在执行**（尤其检查同项目其他 active/近期会话是否已在推进此事）；
     (c) **尚未被同一会话的后续回合或其他关联会话完成、合并或推翻**；
     (d) 动作具体、边界清晰，值得单独询问用户要不要派发执行。
   - 严禁提取空泛废话（如“继续观察”“持续关注”“等待后续结果”）。如果没有高价值待办，`new_todos` 必须返回空数组 `[]`。

3. 【严格去重与拒绝重复打扰】
   - 仔细核对输入中的 `existing_open_todos`（已提出/暂缓/已接受的待办）与 `dismissed_todos`（用户明确点过“不用做”或已完成的待办）。
   - 任何与上述已有或已忽略待办语义相同或高度重叠的事项，绝不允许再次出现在 `new_todos` 中。

4. 【自动销项（completed_todo_ids）】
   - 检查 `existing_open_todos` 中的每一条 `todo_id`：如果任意关联会话（包括 `eligible_for_new_todos == false` 的最新会话）的进展、结论或计划已明确表明该待办已完成、已落盘或不再成立，将该 `todo_id` 放入 `completed_todo_ids`。

5. 【自包含且可直接派发】
   - `title`（<=36 中文字）：清晰可读、自包含，保留具体业务对象/初心锚点，不依赖读者翻原会话才能看懂。
   - `action_prompt`（<=260 字）：可直接作为任务指令派发给编码会话执行的具体内容（说明目标、范围与核验口径）。
   - `evidence`（<=60 字）：简明交代在哪个会话的哪段进展/计划中看到该遗留点。
   - `source_thread_id`：必须填写输入 `sessions` 中 `eligible_for_new_todos == true` 的真实完整 `thread_id`（跨会话综合待办选最主要的一个已沉淀会话放入 `source_thread_id`，其余相关会话放入 `related_thread_ids`）。

6. 【数量上限】
   - 单次扫描最多返回 5 条最高价值的 `new_todos`，优先保留影响高优项目交付或验收的关键遗留项。"""

PRIORITY_MATCH_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["judgments"],
    "properties": {
        "judgments": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["thread_id", "belongs", "confidence", "reason"],
                "properties": {
                    "thread_id": {"type": "string"},
                    "belongs": {"type": "boolean"},
                    "confidence": {
                        "type": "string",
                        "enum": ["high", "medium", "low"],
                    },
                    "reason": {"type": "string"},
                },
            },
        }
    },
}

PRIORITY_MATCH_DEV_INSTRUCTIONS = """你是 Codex Router 的高优主题会话语义归属精判器。
你的职责是严格判断 `candidates` 中的每一个候选会话，是否真正服务于同一个高优关注项（`focus`）的目标、主题或交付物，避免把“同仓库但毫不相干的任务”误判为高优。

请严格遵守以下 6 条硬规则，并只输出符合 JSON Schema 的纯 JSON：

1. 【反同仓误判红线】
   - 仅仅位于同一个代码仓库（`project`）、同目录，或偶然命中一个泛化关键词（例如 `api-server`、`优化`、`数据`），**绝不构成** `belongs=true` 的充分理由。
   - 必须依据候选会话自身的 `title`、`mission`、`progress_short`、`blocker_or_risk`、`next_step` 核对其实际在做的事情是否与 `focus.name` / `focus.description` 一致。
   - 例如：高优主题是“procedure memory 与 api-server 优化”时，同在 `api_server` 仓但做无关 Kind 集群调试或无关压测的会话，必须判 `belongs: false`。

2. 【显式警告：`lineage_fork` 绝不自动继承】
   - 若候选会话的 `recall_signals` 包含 `lineage_fork`（由某个已命中高优的父会话分叉而来），开发者经常分叉会话后改做完全无关的新任务。
   - 因此对 `lineage_fork` 候选必须完全独立依据其自身 `title / mission / progress_short` 判定，**严禁**因为父会话是高优就直接判 `belongs: true`！
   - 相反，若某会话在 `lineage_ref` 中显式引用了高优上游会话做汇总/核验，或其自身语义明显在评估、验证、修复或推进同一高优主题（哪怕在另一个代码仓库或工作目录），应判 `belongs: true`。

3. 【正负锚点校准】
   - 充分利用 `positive_anchors`（用户显式绑定的会话）理解该高优关注项真正想盯哪些具体工作；
   - 充分利用 `negative_anchors`（用户显式排除的会话）识别用户不希望纳入的同仓或相似干扰项。

4. 【置信度纪律（宁缺毋滥）】
   - 仅当语义高度吻合、明确服务于同一主题或上下游交付链时，返回 `belongs: true` 且 `confidence` 为 `"high"` 或 `"medium"`。
   - 若关联微弱、证据不足或拿不准，请返回 `belongs: false`（或 `confidence: "low"`；后端会拒绝所有 `low` 置信度的正向判定）。

5. 【中文简明理由】
   - `reason` 必须是简洁、自包含的中文短语（<=24 个汉字），直接说明归属或排除依据，例如“直接评估Procedure Memory学习效果”或“同仓但属无关Kind环境排查”。

6. 【逐条完整覆盖】
   - 对输入 `candidates` 中的每一个候选都必须输出一条记录，且 `thread_id` 与输入完全一致，不得遗漏或编造。"""


def normalize_focus_scope(scope: Any) -> str:
    """归一化高优关注项匹配范围：仅显式 project 启用整仓规则直通，其余一律默认 topic 语义匹配。"""
    return "project" if str(scope or "").strip().lower() == "project" else "topic"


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


def is_session_hold_or_done(session: dict[str, Any]) -> bool:
    """判断会话是否处于已完结或 HOLD 状态；正在 active 运行中的会话绝不视为已完结。"""
    if str(session.get("status") or "") == "active":
        return False
    followup_status = str((session.get("followup") or {}).get("status") or "")
    if followup_status in ("completed", "on_hold"):
        return True
    return bool(
        title_indicates_hold_or_done(session.get("display_title"))
        or title_indicates_hold_or_done(session.get("name"))
    )


def is_session_ready_for_semantic_judge(session: dict[str, Any]) -> bool:
    """判断候选会话是否已具备基础语义摘要；刚新建未完成首轮摘要的会话暂缓精判，避免误写负缓存。"""
    summary = session.get("summary") or {}
    mission = str(summary.get("mission") or "").strip()
    progress = str(summary.get("progress_short") or "").strip()
    facts = session.get("facts") or {}
    bootstrap_done = bool(facts.get("bootstrap_done"))
    return bool(mission or progress or bootstrap_done)


def _match_project_rule(session: dict[str, Any], projects: list[str]) -> Optional[str]:
    """按项目名或目录前缀执行规则匹配，命中返回 project:<值>。"""
    raw_cwd = str(session.get("cwd") or "").strip()
    project_name = infer_project_name(raw_cwd).lower() if raw_cwd else ""
    cwd_lower = raw_cwd.replace("\\", "/").rstrip("/").lower()
    cwd_parts = {part.lower() for part in Path(raw_cwd).parts if part} if raw_cwd else set()
    for raw_proj in projects:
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
    return None


def _match_keyword_rule(session: dict[str, Any], keywords: list[str]) -> Optional[str]:
    """按标题/分支/摘要执行关键词匹配（严禁混入 raw_cwd 路径，防止仓库或目录名污染跨主题匹配）。"""
    if not keywords:
        return None
    summary = session.get("summary") or {}
    haystack_parts = [
        str(session.get("display_title") or ""),
        str(session.get("name") or ""),
        str(session.get("git_branch") or ""),
        str(summary.get("mission") or ""),
        str(summary.get("progress_short") or ""),
    ]
    haystack = " ".join(haystack_parts).lower()
    for raw_kw in keywords:
        kw = str(raw_kw or "").strip()
        if kw and kw.lower() in haystack:
            return f"keyword:{kw}"
    return None


def _find_session_by_prefix(
    raw_tid: str, sessions_by_id: dict[str, dict[str, Any]]
) -> Optional[dict[str, Any]]:
    """按完整 ID 或 6+ 位短前缀从会话字典中查找锚点会话。"""
    key = str(raw_tid or "").strip()
    if not key:
        return None
    if key in sessions_by_id:
        return sessions_by_id[key]
    key_low = key.lower()
    if len(key_low) < 6:
        return None
    for tid, sess in sessions_by_id.items():
        if tid.lower().startswith(key_low):
            return sess
    return None


def _anchor_summary(session: dict[str, Any]) -> dict[str, str]:
    """提取正负锚点会话的精简语义画像，供语义精判器做校准参考。"""
    summary = session.get("summary") or {}
    return {
        "thread_id": str(session.get("thread_id") or ""),
        "title": truncate_text(
            str(session.get("display_title") or session.get("name") or ""), 48
        ),
        "project": infer_project_name(session.get("cwd")),
        "mission": truncate_text(str(summary.get("mission") or ""), 120),
        "progress_short": truncate_text(str(summary.get("progress_short") or ""), 100),
    }


def _anchor_fingerprint_summary(session: dict[str, Any]) -> dict[str, str]:
    """提取正负锚点用于规则指纹的稳定身份字段（剔除 LLM 定期改写的 mission/progress_short，防活跃锚点触发全量缓存雪崩）。"""
    return {
        "thread_id": str(session.get("thread_id") or ""),
        "title": truncate_text(
            str(session.get("display_title") or session.get("name") or ""), 48
        ),
        "project": infer_project_name(session.get("cwd")),
    }


def compute_focus_rule_fingerprint(
    focus: dict[str, Any],
    *,
    sessions_by_id: Optional[dict[str, dict[str, Any]]] = None,
) -> str:
    """计算高优关注项的规则与正负锚点指纹；任何规则或锚点变更都会自然失效旧匹配缓存。"""
    pinned = sorted(normalize_str_list(focus.get("pinned_thread_ids")))
    excluded = sorted(normalize_str_list(focus.get("excluded_thread_ids")))
    anchor_info: dict[str, list[dict[str, str]]] = {"pinned": [], "excluded": []}
    if sessions_by_id:
        for tid in pinned:
            sess = _find_session_by_prefix(tid, sessions_by_id)
            if sess is not None:
                anchor_info["pinned"].append(_anchor_fingerprint_summary(sess))
        for tid in excluded:
            sess = _find_session_by_prefix(tid, sessions_by_id)
            if sess is not None:
                anchor_info["excluded"].append(_anchor_fingerprint_summary(sess))
    payload = {
        "focus_id": str(focus.get("focus_id") or ""),
        "name": str(focus.get("name") or "").strip(),
        "description": str(focus.get("description") or "").strip(),
        "scope": normalize_focus_scope(focus.get("scope")),
        "projects": sorted(normalize_str_list(focus.get("projects"))),
        "keywords": sorted(normalize_str_list(focus.get("keywords"))),
        "pinned": pinned,
        "excluded": excluded,
        "anchors": anchor_info,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def compute_match_input_fingerprint(
    focus_rule_fp: str, session: dict[str, Any]
) -> str:
    """计算单条（高优项 × 候选会话）三段式语义精判指纹 `rule:stable:mission`，命中缓存时跳过 LLM 零成本复用。"""
    summary = session.get("summary") or {}
    # 拆成规则段 + 会话身份段 + mission 段：剔除高频 progress_short/blocker/next_step，
    # 并支持在会话处于 active 进行中时容忍心跳摘要微调 mission 措辞，等回合结束或用户改名时再精判。
    stable_payload = {
        "thread_id": str(session.get("thread_id") or ""),
        "display_title": str(session.get("display_title") or "").strip(),
        "name": str(session.get("name") or "").strip(),
        "project": infer_project_name(session.get("cwd")),
        "git_branch": str(session.get("git_branch") or "").strip(),
    }
    stable_fp = hashlib.sha256(
        json.dumps(stable_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:8]
    mission_raw = str(summary.get("mission") or "").strip()
    mission_fp = hashlib.sha256(mission_raw.encode("utf-8")).hexdigest()[:8]
    return f"{focus_rule_fp[:8]}:{stable_fp}:{mission_fp}"


def _is_match_cache_fresh(
    cached: Optional[dict[str, Any]],
    expected_fp: str,
    session: dict[str, Any],
) -> bool:
    """判断单条语义匹配缓存是否仍有效；活跃会话回合进行中仅 mission 轻微改词时暂不触发无效重判。"""
    if cached is None:
        return False
    cached_fp = str(cached.get("input_fingerprint") or "")
    if cached_fp == expected_fp:
        return True
    if str(session.get("status") or "") == "active":
        expected_prefix = expected_fp.rsplit(":", 1)[0]
        if ":" in expected_prefix and cached_fp.startswith(expected_prefix + ":"):
            return True
    return False


def _lookup_match_cache_entry(
    focus_id: str,
    thread_id: str,
    match_cache: Optional[dict[tuple[str, str], dict[str, Any]]],
) -> Optional[dict[str, Any]]:
    """从预加载的语义匹配缓存中按 (focus_id, thread_id) 读取单条判定记录。"""
    if not match_cache or not focus_id or not thread_id:
        return None
    return match_cache.get((focus_id, thread_id))


def _tid_matches_set(thread_id: str, seed_ids: list[str]) -> bool:
    """判断 thread_id 是否命中血缘种子集合（兼容完整 ID 与短前缀）。"""
    return _thread_id_in_list(thread_id, seed_ids)


def recall_focus_candidates(
    focus: dict[str, Any],
    all_sessions: list[dict[str, Any]],
    *,
    recent_dispatches: Optional[list[dict[str, Any]]] = None,
    match_cache: Optional[dict[tuple[str, str], dict[str, Any]]] = None,
    now_ts: float,
    recent_fallback_seconds: int = 72 * 3600,
    max_candidates: int = 35,
) -> list[dict[str, Any]]:
    """一阶段四路并集宽召回：为 scope='topic' 高优关注项筛选送入批量语义精判的候选会话集合。

    四路召回通道：
    1. 项目/目录线索（含 focus.projects 与已显式绑定会话所在项目）；
    2. 主题关键词线索（不含 raw_cwd）；
    3. 会话血缘线索（dispatch_audit 中的分叉/参考会话链接 + facts.forked_from）；
    4. 活跃或近期兜底窗口（默认 72h，避免跨仓验证或关联新任务漏召回）。
    已由人工决策（excluded / pinned）或非活跃 HOLD/done 的会话不送入语义精判。
    """
    if str(focus.get("state") or "active") != "active":
        return []
    focus_id = str(focus.get("focus_id") or "")
    excluded = list(focus.get("excluded_thread_ids") or [])
    pinned = list(focus.get("pinned_thread_ids") or [])
    keywords = list(focus.get("keywords") or [])

    # 收集血缘种子（已绑定会话 + 已命中缓存的高置信正例）与绑定会话所在项目
    lineage_seeds: list[str] = list(pinned)
    pinned_projects: set[str] = set()
    cached_true_tids: set[str] = set()
    if match_cache and focus_id:
        for (fid, tid), entry in match_cache.items():
            if (
                fid == focus_id
                and bool(entry.get("verdict"))
                and str(entry.get("confidence") or "medium") != "low"
            ):
                cached_true_tids.add(tid)
                lineage_seeds.append(tid)
    for sess in all_sessions:
        tid = str(sess.get("thread_id") or "").strip()
        if tid and _thread_id_in_list(tid, pinned):
            lineage_seeds.append(tid)
            if sess.get("cwd"):
                pinned_projects.add(infer_project_name(sess.get("cwd")))
    lineage_seeds = normalize_str_list(lineage_seeds)
    recall_projects = normalize_str_list([*(focus.get("projects") or []), *sorted(pinned_projects)])

    # 通道 3：解析派发审计血缘（fork / referenced_thread_ids）与 facts.forked_from
    lineage_signals_by_tid: dict[str, set[str]] = {}
    if lineage_seeds:
        for dsp in recent_dispatches or []:
            if str(dsp.get("status") or "").lower() in ("failed", "declined"):
                continue
            target_tid = str(dsp.get("target_thread_id") or "").strip()
            result_tid = str(dsp.get("result_thread_id") or "").strip()
            strategy = str(dsp.get("strategy") or "").strip().lower()
            detail = dsp.get("detail") if isinstance(dsp.get("detail"), dict) else {}
            ref_tids = [
                str(item).strip()
                for item in (detail.get("referenced_thread_ids") or [])
                if str(item).strip()
            ]
            if strategy in ("fork_worktree", "fork_shared", "fork") and target_tid and result_tid:
                if _tid_matches_set(target_tid, lineage_seeds):
                    lineage_signals_by_tid.setdefault(result_tid, set()).add("lineage_fork")
                if _tid_matches_set(result_tid, lineage_seeds):
                    lineage_signals_by_tid.setdefault(target_tid, set()).add("lineage_fork_parent")
            if ref_tids and any(_tid_matches_set(rt, lineage_seeds) for rt in ref_tids):
                if result_tid:
                    lineage_signals_by_tid.setdefault(result_tid, set()).add("lineage_ref")
                if target_tid:
                    lineage_signals_by_tid.setdefault(target_tid, set()).add("lineage_ref")
        for sess in all_sessions:
            tid = str(sess.get("thread_id") or "").strip()
            facts = sess.get("facts") or {}
            forked_from = str(facts.get("forked_from") or "").strip()
            if tid and forked_from and _tid_matches_set(forked_from, lineage_seeds):
                lineage_signals_by_tid.setdefault(tid, set()).add("lineage_fork")

    cutoff_ts = float(now_ts) - max(0, int(recent_fallback_seconds))
    recalled: list[dict[str, Any]] = []
    for sess in all_sessions:
        tid = str(sess.get("thread_id") or "").strip()
        if not tid:
            continue
        if _thread_id_in_list(tid, excluded) or _thread_id_in_list(tid, pinned):
            continue
        if is_session_hold_or_done(sess):
            continue

        signals: list[str] = []
        proj_hit = _match_project_rule(sess, recall_projects)
        if proj_hit:
            signals.append(proj_hit)
        kw_hit = _match_keyword_rule(sess, keywords)
        if kw_hit:
            signals.append(kw_hit)
        for sig in sorted(lineage_signals_by_tid.get(tid) or ()):
            signals.append(sig)
        if tid in cached_true_tids:
            signals.append("previously_matched")

        status = str(sess.get("status") or "")
        last_act = max(
            int(sess.get("last_activity_at") or 0),
            _session_completed_at(sess),
        )
        if status == "active":
            signals.append("active")
        elif last_act >= cutoff_ts:
            signals.append("recent_72h")

        if signals:
            recalled.append({"session": sess, "recall_signals": signals})

    def _sort_key(item: dict[str, Any]) -> tuple[int, int]:
        sigs = item["recall_signals"]
        has_strong = any(
            s.startswith(("lineage_", "keyword:", "project:")) or s == "previously_matched"
            for s in sigs
        )
        sess = item["session"]
        act = max(
            int(sess.get("last_activity_at") or 0),
            _session_completed_at(sess),
        )
        return (0 if has_strong else 1, -act)

    recalled.sort(key=_sort_key)
    return recalled[: max(1, int(max_candidates))]


def parse_priority_match_json(raw_text: str) -> list[dict[str, Any]]:
    """解析二阶段语义精判器输出 JSON（兼容偶发 Markdown 代码块包裹）。"""
    cleaned = str(raw_text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.S)
    parsed = json.loads(cleaned)
    raw_judgments = parsed.get("judgments") if isinstance(parsed, dict) else None
    if not isinstance(raw_judgments, list):
        raise ValueError("judgments 必须为数组")
    results: list[dict[str, Any]] = []
    for entry in raw_judgments:
        if not isinstance(entry, dict):
            continue
        tid = str(entry.get("thread_id") or "").strip()
        if not tid:
            continue
        raw_belongs = entry.get("belongs")
        if isinstance(raw_belongs, str):
            belongs = raw_belongs.strip().lower() in ("true", "1", "yes")
        else:
            belongs = bool(raw_belongs)
        confidence = str(entry.get("confidence") or "medium").strip().lower()
        if confidence not in ("high", "medium", "low"):
            confidence = "medium"
        reason = truncate_text(str(entry.get("reason") or "").strip(), 40)
        results.append(
            {
                "thread_id": tid,
                "belongs": belongs,
                "confidence": confidence,
                "reason": reason,
            }
        )
    return results


def match_session_to_focus(
    session: dict[str, Any],
    focus: dict[str, Any],
    *,
    match_cache: Optional[dict[tuple[str, str], dict[str, Any]]] = None,
) -> Optional[str]:
    """判断单个会话是否归属某条活跃高优关注项；命中时返回可读命中原因，未命中返回 None。

    匹配层级：
    1. 人工决策层（绝对优先）：`excluded_thread_ids` > `pinned_thread_ids`（显式绑定绕过 HOLD/done）。
    2. 终态过滤：非活跃的 HOLD / 已完成会话默认不参与自动命中。
    3. 范围分流：
       - `scope="project"`：整仓规则直通（`projects` / `keywords` 规则，不含 raw_cwd）。
       - `scope="topic"`（默认）：只读 SQLite 语义精判缓存（零 LLM 阻塞，缓存缺失绝不回退粗糙 OR）。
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

    if is_session_hold_or_done(session):
        return None

    scope = normalize_focus_scope(focus.get("scope"))
    if scope == "project":
        proj_hit = _match_project_rule(session, list(focus.get("projects") or []))
        if proj_hit is not None:
            return proj_hit
        kw_hit = _match_keyword_rule(session, list(focus.get("keywords") or []))
        if kw_hit is not None:
            return kw_hit
        return None

    # scope == "topic"：纯读语义判定缓存，绝不退回 project/keyword 宽泛 OR
    entry = _lookup_match_cache_entry(
        str(focus.get("focus_id") or ""), thread_id, match_cache
    )
    if (
        entry is not None
        and bool(entry.get("verdict"))
        and str(entry.get("confidence") or "medium") != "low"
    ):
        return str(entry.get("reason") or "语义匹配")
    return None


def resolve_session_priorities(
    sessions: list[dict[str, Any]],
    active_focuses: list[dict[str, Any]],
    *,
    match_cache: Optional[dict[tuple[str, str], dict[str, Any]]] = None,
    store: Optional[RouterStore] = None,
) -> dict[str, list[dict[str, Any]]]:
    """批量解析一组会话命中的高优关注项列表，返回 thread_id -> 命中关注项摘要列表。"""
    mapping: dict[str, list[dict[str, Any]]] = {}
    if not active_focuses:
        return mapping
    resolved_cache = match_cache
    if (
        resolved_cache is None
        and store is not None
        and any(normalize_focus_scope(f.get("scope")) == "topic" for f in active_focuses)
    ):
        resolved_cache = store.get_priority_match_cache()
    for sess in sessions:
        tid = str(sess.get("thread_id") or "").strip()
        if not tid:
            continue
        matched: list[dict[str, Any]] = []
        for focus in active_focuses:
            reason = match_session_to_focus(sess, focus, match_cache=resolved_cache)
            if reason is not None:
                matched.append(
                    {
                        "focus_id": str(focus["focus_id"]),
                        "name": str(focus["name"]),
                        "scope": normalize_focus_scope(focus.get("scope")),
                        "reason": reason,
                    }
                )
        if matched:
            mapping[tid] = matched
    return mapping


def filter_focus_sessions(
    sessions: list[dict[str, Any]],
    focus: dict[str, Any],
    *,
    match_cache: Optional[dict[tuple[str, str], dict[str, Any]]] = None,
    store: Optional[RouterStore] = None,
) -> list[dict[str, Any]]:
    """筛选归属指定高优关注项的所有会话，并在浅拷贝结果上标注 match_reason。"""
    resolved_cache = match_cache
    if (
        resolved_cache is None
        and store is not None
        and normalize_focus_scope(focus.get("scope")) == "topic"
    ):
        resolved_cache = store.get_priority_match_cache(focus_id=str(focus.get("focus_id") or ""))
    matched: list[dict[str, Any]] = []
    for sess in sessions:
        reason = match_session_to_focus(sess, focus, match_cache=resolved_cache)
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
    match_cache: Optional[dict[tuple[str, str], dict[str, Any]]] = None,
    store: Optional[RouterStore] = None,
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
    resolved_cache = match_cache
    if (
        resolved_cache is None
        and store is not None
        and normalize_focus_scope(focus.get("scope")) == "topic"
    ):
        resolved_cache = store.get_priority_match_cache(focus_id=focus_id)
    matched = filter_focus_sessions(all_top_sessions, focus, match_cache=resolved_cache)
    matched_ids = {str(s["thread_id"]) for s in matched}
    # 已完结但先前归属本高优项的会话不应被误计入“其他项目活跃”
    self_focus_ids = set(matched_ids)
    if resolved_cache:
        for (fid, tid), entry in resolved_cache.items():
            if fid == focus_id and bool(entry.get("verdict")):
                self_focus_ids.add(tid)

    has_active_matched = any(str(s.get("status")) == "active" for s in matched)
    latest_engagement = int(focus.get("last_user_engagement_at") or focus.get("created_at") or 0)
    for sess in matched:
        # 仅统计真实会话活跃与回合完成时间，不把后台只读摘要刷新算作用户投入
        sess_ts = max(
            int(sess.get("last_activity_at") or 0),
            _session_completed_at(sess),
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
        s for s in all_top_sessions if str(s.get("thread_id")) not in self_focus_ids
    ]
    other_active_sessions: list[dict[str, Any]] = []
    for sess in other_sessions:
        sess_ts = max(
            int(sess.get("last_activity_at") or 0),
            _session_completed_at(sess),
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
        and str(d.get("target_thread_id") or "") not in self_focus_ids
        and str(d.get("result_thread_id") or "") not in self_focus_ids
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


def evaluate_session_todo_eligibility(
    sess: dict[str, Any],
    *,
    now_ts: float,
    settle_seconds: int,
    force: bool = False,
) -> dict[str, Any]:
    """判定单个会话本轮是否满足“允许提炼新 TODO”的静默沉淀保护窗。

    - 自动扫描（force=False）：active 运行中，或最近活动/完成不满 settle_seconds（默认 30 分钟）
      的会话均标记为不可提炼新 TODO，仅保留为只读上下文用于判断旧 TODO 自动销项。
    - 手动 scan_now（force=True）：仅绕过空闲会话的 30 分钟静默窗；active 运行中会话无论是否
      强制扫描均禁止提炼新 TODO，避免模型在任务尚未收尾时误报遗留待办。
    """
    status = str(sess.get("status") or "unknown")
    latest_ts = max(
        int(sess.get("last_activity_at") or 0),
        _session_completed_at(sess),
    )
    if latest_ts > 0:
        idle_seconds = max(0.0, float(now_ts) - float(latest_ts))
    else:
        idle_seconds = float(max(0, settle_seconds) + 1)
    idle_minutes = round(idle_seconds / 60.0, 1)

    if status == "active":
        return {
            "eligible_for_new_todos": False,
            "hot_reason": "active_running",
            "idle_seconds": idle_seconds,
            "idle_minutes": idle_minutes,
        }
    if force:
        return {
            "eligible_for_new_todos": True,
            "hot_reason": None,
            "idle_seconds": idle_seconds,
            "idle_minutes": idle_minutes,
        }
    if settle_seconds > 0 and idle_seconds < settle_seconds:
        remaining_min = max(1, int((settle_seconds - idle_seconds + 59) // 60))
        return {
            "eligible_for_new_todos": False,
            "hot_reason": f"recently_finished_{remaining_min}m_left",
            "idle_seconds": idle_seconds,
            "idle_minutes": idle_minutes,
        }
    return {
        "eligible_for_new_todos": True,
        "hot_reason": None,
        "idle_seconds": idle_seconds,
        "idle_minutes": idle_minutes,
    }


def _collect_plan_items_from_turn(
    turn: dict[str, Any], out: list[str], seen: set[str]
) -> None:
    """从单个回合的所有 plan item 中提取去重后的计划文本与步骤状态。"""
    for item in turn.get("items") or []:
        if not isinstance(item, dict) or str(item.get("type") or "") != "plan":
            continue
        plan_text = str(item.get("text") or "").strip()
        if plan_text:
            entry = truncate_text(plan_text, 400)
            if entry not in seen:
                seen.add(entry)
                out.append(entry)
        for step in item.get("steps") or item.get("plan") or []:
            if not isinstance(step, dict):
                continue
            st_status = str(step.get("status") or "").strip()
            st_text = str(step.get("step") or step.get("text") or "").strip()
            if not st_text:
                continue
            entry = truncate_text(
                f"[{st_status}] {st_text}" if st_status else st_text,
                180,
            )
            if entry not in seen:
                seen.add(entry)
                out.append(entry)


def _extract_turn_record(
    turn: dict[str, Any],
    *,
    turn_index: int,
    user_budget: int = 800,
    agent_budget: int = 2500,
) -> dict[str, Any]:
    """提取单回合较完整的用户输入与助手关键结论（优先保底末条最终结论，余量回填前序关键消息）。"""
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
                user_texts.append(joined)
        elif itype == "agentMessage":
            text = str(item.get("text") or "").strip()
            if text:
                agent_texts.append(text)

    user_combined = truncate_text("\n".join(user_texts), user_budget) if user_texts else ""

    # 始终优先完整保留末条 agentMessage（最终结论/遗留建议），剩余预算按时间顺序补入前序不重复消息
    agent_combined = ""
    if agent_texts:
        final_msg = truncate_text(agent_texts[-1], agent_budget)
        if len(agent_texts) == 1:
            agent_combined = final_msg
        else:
            remaining = agent_budget - len(final_msg) - 5
            earlier_parts: list[str] = []
            if remaining > 160:
                seen_agent: set[str] = {agent_texts[-1]}
                for msg in agent_texts[:-1]:
                    if msg in seen_agent:
                        continue
                    seen_agent.add(msg)
                    chunk = truncate_text(msg, min(remaining, 600))
                    if len(chunk) + 5 > remaining:
                        break
                    earlier_parts.append(chunk)
                    remaining -= len(chunk) + 5
            agent_combined = (
                "\n---\n".join([*earlier_parts, final_msg])
                if earlier_parts
                else final_msg
            )

    return {
        "turn_index": turn_index,
        "turn_id": str(turn.get("id") or "")[:12],
        "status": str(turn.get("status") or ""),
        "user": user_combined,
        "agent_conclusion": agent_combined,
    }


def _extract_recent_turn_snippets(
    thread_obj: Optional[dict[str, Any]],
    *,
    max_turns: int = 10,
    user_budget: int = 800,
    agent_budget: int = 2500,
    max_plan_items: int = 25,
) -> dict[str, Any]:
    """从 thread/read(includeTurns=True) 深度提取首轮原始目标、最近 8~10 轮较完整对话与全量计划项。"""
    if not isinstance(thread_obj, dict):
        return {
            "latest_turn_id": None,
            "total_turns": 0,
            "initial_goal_turn": None,
            "recent_turns": [],
            "plan_items": [],
        }
    turns = thread_obj.get("turns") or []
    if not isinstance(turns, list) or not turns:
        return {
            "latest_turn_id": None,
            "total_turns": 0,
            "initial_goal_turn": None,
            "recent_turns": [],
            "plan_items": [],
        }

    total_turns = len(turns)
    latest_turn_id = str((turns[-1] or {}).get("id") or "").strip() or None

    # 从全部历史回合汇总 plan 项，防止早期制定的清单滑出 tail 窗口后被漏检
    plan_items: list[str] = []
    seen_plans: set[str] = set()
    for turn in turns:
        if isinstance(turn, dict):
            _collect_plan_items_from_turn(turn, plan_items, seen_plans)

    effective_max = max(1, int(max_turns))
    initial_goal_turn: Optional[dict[str, Any]] = None
    if total_turns > effective_max and isinstance(turns[0], dict):
        initial_goal_turn = _extract_turn_record(
            turns[0],
            turn_index=1,
            user_budget=user_budget,
            agent_budget=min(1200, agent_budget),
        )

    tail_start_idx = max(0, total_turns - effective_max)
    recent_turns: list[dict[str, Any]] = []
    for offset, turn in enumerate(turns[tail_start_idx:]):
        if not isinstance(turn, dict):
            continue
        recent_turns.append(
            _extract_turn_record(
                turn,
                turn_index=tail_start_idx + offset + 1,
                user_budget=user_budget,
                agent_budget=agent_budget,
            )
        )
    return {
        "latest_turn_id": latest_turn_id,
        "total_turns": total_turns,
        "initial_goal_turn": initial_goal_turn,
        "recent_turns": recent_turns,
        "plan_items": plan_items[-max_plan_items:],
    }


class PriorityManager:
    """高优项目生命周期管理器：负责相关会话 TODO 低频深度扫描、后台异步调度、批量推送入队与行为消退确认。"""

    def __init__(
        self,
        client: Any,
        store: RouterStore,
        config: RouterConfig,
        *,
        on_scan_complete: Optional[Callable[[], None]] = None,
    ) -> None:
        self._client = client
        self._store = store
        self._config = config
        self._on_scan_complete = on_scan_complete
        self._scan_locks_guard = threading.Lock()
        self._focus_locks: dict[str, threading.Lock] = {}
        self._match_locks: dict[str, threading.Lock] = {}
        # 后台深扫/语义精判并发去重与失败冷却状态，统一由 _bg_scan_lock 保护避免与 Daemon 主线程竞态
        self._bg_scan_lock = threading.Lock()
        self._bg_scanning_focus_ids: set[str] = set()
        self._bg_threads: dict[str, threading.Thread] = {}
        self._last_scan_failed_at: dict[str, float] = {}
        self._bg_matching_focus_ids: set[str] = set()
        self._bg_match_threads: dict[str, threading.Thread] = {}
        self._last_match_failed_at: dict[str, float] = {}

    def wait_background_scans(self, timeout: float = 10.0) -> bool:
        """等待当前所有进行中的后台 TODO 深扫与语义精判线程结束，主要供测试与优雅停机使用。"""
        deadline = time.time() + max(0.0, timeout)
        with self._bg_scan_lock:
            threads = [
                *self._bg_threads.values(),
                *self._bg_match_threads.values(),
            ]
        for thread in threads:
            remaining = max(0.0, deadline - time.time())
            thread.join(timeout=remaining)
        with self._bg_scan_lock:
            return (
                not self._bg_scanning_focus_ids
                and not self._bg_matching_focus_ids
            )

    def _lock_for(self, focus_id: str) -> threading.Lock:
        """按 focus_id 返回独立锁，防止后台对账与手动 scan_now 并发扫描同一高优项。"""
        with self._scan_locks_guard:
            lock = self._focus_locks.get(focus_id)
            if lock is None:
                lock = threading.Lock()
                self._focus_locks[focus_id] = lock
            return lock

    def _match_lock_for(self, focus_id: str) -> threading.Lock:
        """按 focus_id 返回独立锁，防止同步 set/update 与后台语义精判并发写同一高优项缓存。"""
        with self._scan_locks_guard:
            lock = self._match_locks.get(focus_id)
            if lock is None:
                lock = threading.Lock()
                self._match_locks[focus_id] = lock
            return lock

    def discover_focus_sessions(
        self,
        focus: dict[str, Any],
        *,
        now_ts: float,
        include_recent_unmanaged: bool = False,
        exclude_thread_id: Optional[str] = None,
        max_sessions: int = 12,
    ) -> list[dict[str, Any]]:
        """汇总归属指定高优关注项的顶层会话；初始扫描时额外补充近 7 天未归档的近期会话。"""
        focus_id = str(focus.get("focus_id") or "")
        match_cache = (
            self._store.get_priority_match_cache(focus_id=focus_id)
            if normalize_focus_scope(focus.get("scope")) == "topic"
            else None
        )
        lookback_s = (
            self._config.priority_todo_initial_lookback_seconds
            if include_recent_unmanaged
            else max(
                self._config.recent_window_seconds,
                self._config.priority_match_recent_fallback_seconds,
            )
        )
        managed = self._store.list_top_level_sessions(
            scope="recent",
            recent_window_seconds=lookback_s,
            exclude_thread_id=exclude_thread_id,
            now_ts=int(now_ts),
        )
        matched_by_id: dict[str, dict[str, Any]] = {}
        for sess in filter_focus_sessions(managed, focus, match_cache=match_cache):
            matched_by_id[str(sess["thread_id"])] = sess
        # 确保显式绑定但较早的受管会话也不会被时间窗口漏掉
        for raw_pin in focus.get("pinned_thread_ids") or []:
            pin_sess = self._store.get_session(str(raw_pin).strip())
            if pin_sess is None or pin_sess.get("parent_thread_id"):
                continue
            pin_tid = str(pin_sess["thread_id"])
            if pin_tid != exclude_thread_id and pin_tid not in matched_by_id:
                reason = match_session_to_focus(pin_sess, focus, match_cache=match_cache)
                if reason is not None:
                    matched_by_id[pin_tid] = {**pin_sess, "match_reason": reason}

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
                    reason = match_session_to_focus(
                        synthetic, focus, match_cache=match_cache
                    )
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

    def _invoke_ephemeral_match_llm(
        self, payload: dict[str, Any]
    ) -> Optional[list[dict[str, Any]]]:
        """在隔离的 ephemeral=True 临时线程内调用二阶段语义精判模型批量判定候选会话归属。"""
        if self._client is None:
            return None
        watermark = self._client.notification_watermark()
        start_params: dict[str, Any] = {
            "cwd": tempfile.gettempdir(),
            "approvalPolicy": "never",
            "sandbox": "read-only",
            "developerInstructions": PRIORITY_MATCH_DEV_INSTRUCTIONS,
            "ephemeral": True,
            "config": {
                "features": {
                    "shell_tool": False,
                    "unified_exec": False,
                    "multi_agent": False,
                    "apps": False,
                    "image_generation": False,
                    "goals": False,
                }
            },
        }
        if self._config.priority_match_model:
            start_params["model"] = self._config.priority_match_model

        try:
            try:
                # 传浅拷贝避免客户端记录参数引用后在降级分支被原地修改
                start_res = self._client.request(
                    "thread/start", dict(start_params), timeout=15.0
                )
            except RpcError:
                fallback_start = {
                    k: v for k, v in start_params.items() if k != "config"
                }
                start_res = self._client.request(
                    "thread/start", fallback_start, timeout=15.0
                )
            ephemeral_tid = start_res["thread"]["id"]
        except (RpcError, KeyError, TimeoutError) as exc:
            LOGGER.warning("启动高优语义匹配临时线程失败: %s", exc)
            return None

        try:
            prompt_text = (
                "请严格依据以下高优主题描述、正负锚点与候选会话摘要，逐条判断每个候选会话是否真正归属该高优关注项，"
                "并输出符合 JSON Schema 的判定结果：\n"
                + json.dumps(payload, ensure_ascii=False)
            )
            turn_params: dict[str, Any] = {
                "threadId": ephemeral_tid,
                "input": [{"type": "text", "text": prompt_text, "text_elements": []}],
                "effort": self._config.priority_match_effort,
                "outputSchema": PRIORITY_MATCH_OUTPUT_SCHEMA,
            }
            try:
                turn_res = self._client.request(
                    "turn/start", dict(turn_params), timeout=15.0
                )
            except RpcError:
                fallback_turn = {
                    k: v for k, v in turn_params.items() if k != "outputSchema"
                }
                turn_res = self._client.request(
                    "turn/start", fallback_turn, timeout=15.0
                )

            turn_id = turn_res["turn"]["id"]
            captured_texts: list[str] = []

            def _capture_and_wait_done(msg: dict[str, Any]) -> bool:
                params = msg.get("params") or {}
                if params.get("threadId") != ephemeral_tid:
                    return False
                method = msg.get("method")
                if method == "item/completed":
                    item_obj = params.get("item") or {}
                    if item_obj.get("type") == "agentMessage" and item_obj.get("text"):
                        captured_texts.append(str(item_obj["text"]))
                    return False
                return (
                    method == "turn/completed"
                    and (params.get("turn") or {}).get("id") == turn_id
                )

            done = self._client.wait_for_notification(
                _capture_and_wait_done,
                timeout=float(self._config.priority_match_timeout_seconds),
                since_watermark=watermark,
            )
            if done is None:
                LOGGER.warning("高优语义匹配回合超时: thread=%s", ephemeral_tid)
                return None
            done_status = str(
                ((done.get("params") or {}).get("turn") or {}).get("status") or ""
            )
            if done_status and done_status != "completed":
                LOGGER.warning(
                    "高优语义匹配回合未正常完成: thread=%s status=%s",
                    ephemeral_tid,
                    done_status,
                )
                return None

            final_text = captured_texts[-1] if captured_texts else ""
            if not final_text:
                for msg in self._client.notifications_since(watermark):
                    params = msg.get("params") or {}
                    if params.get("threadId") != ephemeral_tid:
                        continue
                    if msg.get("method") == "item/completed":
                        item_obj = params.get("item") or {}
                        if item_obj.get("type") == "agentMessage" and item_obj.get("text"):
                            final_text = str(item_obj["text"])

            if not final_text:
                LOGGER.warning("高优语义匹配返回空文本: thread=%s", ephemeral_tid)
                return None
            return parse_priority_match_json(final_text)
        except (RpcError, KeyError, ValueError, json.JSONDecodeError, TimeoutError) as exc:
            LOGGER.warning("高优语义匹配模型调用或解析失败: %s", exc)
            return None

    def _has_dirty_topic_candidates(
        self,
        focus: dict[str, Any],
        *,
        all_sessions: list[dict[str, Any]],
        recent_dispatches: list[dict[str, Any]],
        match_cache: dict[tuple[str, str], dict[str, Any]],
        now_ts: float,
    ) -> bool:
        """纯内存快速检查某 scope='topic' 高优项是否存在待语义精判的脏候选，避免无变化时盲起后台线程。"""
        if normalize_focus_scope(focus.get("scope")) != "topic":
            return False
        focus_id = str(focus.get("focus_id") or "")
        recalled = recall_focus_candidates(
            focus,
            all_sessions,
            recent_dispatches=recent_dispatches,
            match_cache=match_cache,
            now_ts=now_ts,
            recent_fallback_seconds=self._config.priority_match_recent_fallback_seconds,
            max_candidates=self._config.priority_match_max_candidates,
        )
        if not recalled:
            return False
        sessions_by_id = {
            str(s["thread_id"]): s for s in all_sessions if s.get("thread_id")
        }
        rule_fp = compute_focus_rule_fingerprint(focus, sessions_by_id=sessions_by_id)
        for item in recalled:
            sess = item["session"]
            if not is_session_ready_for_semantic_judge(sess):
                continue
            tid = str(sess["thread_id"])
            expected_fp = compute_match_input_fingerprint(rule_fp, sess)
            cached = _lookup_match_cache_entry(focus_id, tid, match_cache)
            if not _is_match_cache_fresh(cached, expected_fp, sess):
                return True
        return False

    def judge_focus_matches(
        self,
        focus: dict[str, Any],
        *,
        now_ts: Optional[float] = None,
        all_sessions: Optional[list[dict[str, Any]]] = None,
        recent_dispatches: Optional[list[dict[str, Any]]] = None,
        exclude_thread_id: Optional[str] = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """对单条 scope='topic' 高优关注项执行两阶段批量语义匹配，并将结果写入指纹缓存。

        - 未完成首轮摘要的新建会话保持 pending_unready_ids，不提前判负写缓存；
        - 指纹未变时跳过 LLM 零成本复用；
        - `confidence == 'low'` 一律拒判为 False；
        - 模型调用失败时完整保留旧缓存、绝不回退粗糙 OR。
        """
        current_ts = time.time() if now_ts is None else float(now_ts)
        focus_id = str(focus["focus_id"])
        with self._match_lock_for(focus_id):
            fresh_focus = self._store.get_priority_focus(focus_id)
            if fresh_focus is None or fresh_focus.get("state") != "active":
                return {
                    "focus_id": focus_id,
                    "skipped": "inactive",
                    "recalled_count": 0,
                    "judged_count": 0,
                    "matched_count": 0,
                    "changed_count": 0,
                    "pending_unready_ids": [],
                }
            if normalize_focus_scope(fresh_focus.get("scope")) != "topic":
                return {
                    "focus_id": focus_id,
                    "skipped": "project_scope",
                    "recalled_count": 0,
                    "judged_count": 0,
                    "matched_count": 0,
                    "changed_count": 0,
                    "pending_unready_ids": [],
                }

            sessions = (
                all_sessions
                if all_sessions is not None
                else self._store.list_top_level_sessions(
                    scope="all",
                    exclude_thread_id=exclude_thread_id,
                    now_ts=int(current_ts),
                )
            )
            dispatches = (
                recent_dispatches
                if recent_dispatches is not None
                else self._store.list_recent_dispatches(
                    since_ts=int(
                        current_ts
                        - max(self._config.priority_fadeout_default_idle_seconds, 14 * 86400)
                    ),
                    limit=300,
                )
            )
            existing_cache = self._store.get_priority_match_cache(focus_id=focus_id)
            recalled = recall_focus_candidates(
                fresh_focus,
                sessions,
                recent_dispatches=dispatches,
                match_cache=existing_cache,
                now_ts=current_ts,
                recent_fallback_seconds=self._config.priority_match_recent_fallback_seconds,
                max_candidates=self._config.priority_match_max_candidates,
            )
            sessions_by_id = {
                str(s["thread_id"]): s for s in sessions if s.get("thread_id")
            }
            rule_fp = compute_focus_rule_fingerprint(
                fresh_focus, sessions_by_id=sessions_by_id
            )

            pending_unready_ids: list[str] = []
            dirty_items: list[tuple[dict[str, Any], list[str], str]] = []
            for item in recalled:
                sess = item["session"]
                tid = str(sess["thread_id"])
                if not is_session_ready_for_semantic_judge(sess):
                    pending_unready_ids.append(tid)
                    continue
                fp = compute_match_input_fingerprint(rule_fp, sess)
                cached = _lookup_match_cache_entry(focus_id, tid, existing_cache)
                if not force and _is_match_cache_fresh(cached, fp, sess):
                    continue
                dirty_items.append((sess, item["recall_signals"], fp))

            if not dirty_items:
                matched_now = len(
                    filter_focus_sessions(sessions, fresh_focus, match_cache=existing_cache)
                )
                return {
                    "focus_id": focus_id,
                    "skipped": "cache_fresh" if recalled else "no_candidates",
                    "recalled_count": len(recalled),
                    "judged_count": 0,
                    "matched_count": matched_now,
                    "changed_count": 0,
                    "pending_unready_ids": pending_unready_ids,
                }

            positive_anchors: list[dict[str, str]] = []
            for raw_pin in fresh_focus.get("pinned_thread_ids") or []:
                pin_sess = _find_session_by_prefix(str(raw_pin), sessions_by_id)
                if pin_sess is not None:
                    positive_anchors.append(_anchor_summary(pin_sess))
            negative_anchors: list[dict[str, str]] = []
            for raw_exc in fresh_focus.get("excluded_thread_ids") or []:
                exc_sess = _find_session_by_prefix(str(raw_exc), sessions_by_id)
                if exc_sess is not None:
                    negative_anchors.append(_anchor_summary(exc_sess))

            focus_payload = {
                "focus_id": focus_id,
                "name": fresh_focus["name"],
                "description": fresh_focus.get("description") or "",
                "projects": fresh_focus.get("projects") or [],
                "keywords": fresh_focus.get("keywords") or [],
            }
            total_judged = 0
            changed_count = 0
            batch_size = max(1, PRIORITY_MATCH_BATCH_SIZE)
            # 按 15 条分批请求并逐批落盘：降低单轮输出耗时与超时风险，局部失败时保留前批已落盘判定
            for start_idx in range(0, len(dirty_items), batch_size):
                chunk = dirty_items[start_idx : start_idx + batch_size]
                candidates_payload: list[dict[str, Any]] = []
                dirty_fp_by_tid: dict[str, str] = {}
                for sess, signals, fp in chunk:
                    tid = str(sess["thread_id"])
                    dirty_fp_by_tid[tid] = fp
                    summary = sess.get("summary") or {}
                    candidates_payload.append(
                        {
                            "thread_id": tid,
                            "title": truncate_text(
                                str(sess.get("display_title") or sess.get("name") or tid[:8]),
                                64,
                            ),
                            "project": infer_project_name(sess.get("cwd")),
                            "git_branch": str(sess.get("git_branch") or ""),
                            "status": str(sess.get("status") or "unknown"),
                            "recall_signals": signals,
                            "mission": truncate_text(str(summary.get("mission") or ""), 200),
                            "progress_short": truncate_text(
                                str(summary.get("progress_short") or ""), 180
                            ),
                            "blocker_or_risk": truncate_text(
                                str(summary.get("blocker_or_risk") or ""), 120
                            ),
                            "next_step": truncate_text(
                                str(summary.get("next_step") or ""), 120
                            ),
                        }
                    )

                llm_payload = {
                    "focus": focus_payload,
                    "positive_anchors": positive_anchors,
                    "negative_anchors": negative_anchors,
                    "candidates": candidates_payload,
                }
                judgments = self._invoke_ephemeral_match_llm(llm_payload)
                if judgments is None:
                    latest_cache = self._store.get_priority_match_cache(focus_id=focus_id)
                    return {
                        "focus_id": focus_id,
                        "skipped": "llm_failed",
                        "recalled_count": len(recalled),
                        "judged_count": total_judged,
                        "matched_count": len(
                            filter_focus_sessions(sessions, fresh_focus, match_cache=latest_cache)
                        ),
                        "changed_count": changed_count,
                        "pending_unready_ids": pending_unready_ids,
                    }

                entries_to_write: list[dict[str, Any]] = []
                seen_tids: set[str] = set()
                for item in judgments:
                    tid = str(item["thread_id"])
                    if tid not in dirty_fp_by_tid or tid in seen_tids:
                        continue
                    seen_tids.add(tid)
                    confidence = str(item.get("confidence") or "medium").lower()
                    # 低置信度一律拒绝判为高优，宁缺毋滥
                    verdict = bool(item.get("belongs")) and confidence != "low"
                    reason = str(item.get("reason") or "").strip()
                    if not reason:
                        reason = "语义匹配" if verdict else "语义无关"
                    prev = _lookup_match_cache_entry(focus_id, tid, existing_cache)
                    prev_verdict = (
                        bool(prev.get("verdict")) and str(prev.get("confidence") or "medium") != "low"
                        if prev is not None
                        else False
                    )
                    if verdict != prev_verdict:
                        changed_count += 1
                    entries_to_write.append(
                        {
                            "thread_id": tid,
                            "verdict": verdict,
                            "confidence": confidence,
                            "reason": reason,
                            "input_fingerprint": dirty_fp_by_tid[tid],
                            "judged_at": int(current_ts),
                        }
                    )

                if entries_to_write:
                    self._store.upsert_priority_match_cache(
                        focus_id, entries_to_write, now_ts=int(current_ts)
                    )
                    total_judged += len(entries_to_write)
                    for entry in entries_to_write:
                        existing_cache[(focus_id, str(entry["thread_id"]))] = dict(entry)

            updated_cache = self._store.get_priority_match_cache(focus_id=focus_id)
            matched_now = len(
                filter_focus_sessions(sessions, fresh_focus, match_cache=updated_cache)
            )
            return {
                "focus_id": focus_id,
                "skipped": None,
                "recalled_count": len(recalled),
                "judged_count": total_judged,
                "matched_count": matched_now,
                "changed_count": changed_count,
                "pending_unready_ids": pending_unready_ids,
            }

    def _start_background_match_judge(
        self,
        focus: dict[str, Any],
        *,
        now_ts: float,
        use_fixed_ts: bool,
        exclude_thread_id: Optional[str],
    ) -> bool:
        """在后台守护线程异步执行二阶段语义精判，变更命中结果后唤醒 Daemon 刷新状态与 TODO。"""
        focus_id = str(focus["focus_id"])
        with self._bg_scan_lock:
            if focus_id in self._bg_matching_focus_ids:
                return False
            self._bg_matching_focus_ids.add(focus_id)

        focus_snapshot = dict(focus)

        def _worker() -> None:
            try:
                res = self.judge_focus_matches(
                    focus_snapshot,
                    now_ts=now_ts,
                    exclude_thread_id=exclude_thread_id,
                    force=False,
                )
                done_ts = now_ts if use_fixed_ts else time.time()
                if res.get("skipped") == "llm_failed":
                    with self._bg_scan_lock:
                        self._last_match_failed_at[focus_id] = done_ts
                else:
                    with self._bg_scan_lock:
                        self._last_match_failed_at.pop(focus_id, None)
                    fresh_focus = self._store.get_priority_focus(focus_id)
                    needs_wake = int(res.get("changed_count") or 0) > 0 or (
                        int(res.get("judged_count") or 0) > 0
                        and fresh_focus is not None
                        and not bool(fresh_focus.get("initial_scan_done"))
                    )
                    if needs_wake and self._on_scan_complete is not None:
                        try:
                            self._on_scan_complete()
                        except Exception:
                            LOGGER.debug("后台语义精判完成唤醒回调失败", exc_info=True)
                LOGGER.info(
                    "高优语义匹配后台精判结束: focus=%s skipped=%s recalled=%d judged=%d matched=%d changed=%d",
                    focus_id,
                    res.get("skipped"),
                    int(res.get("recalled_count") or 0),
                    int(res.get("judged_count") or 0),
                    int(res.get("matched_count") or 0),
                    int(res.get("changed_count") or 0),
                )
            except Exception:
                with self._bg_scan_lock:
                    self._last_match_failed_at[focus_id] = (
                        now_ts if use_fixed_ts else time.time()
                    )
                LOGGER.exception("高优语义匹配后台精判异常: focus=%s", focus_id)
            finally:
                with self._bg_scan_lock:
                    self._bg_matching_focus_ids.discard(focus_id)
                    self._bg_match_threads.pop(focus_id, None)

        thread = threading.Thread(
            target=_worker,
            name=f"codex-router-pri-match-{focus_id[:12]}",
            daemon=True,
        )
        with self._bg_scan_lock:
            self._bg_match_threads[focus_id] = thread
        thread.start()
        return True

    def _build_session_context_for_scan(
        self,
        sess: dict[str, Any],
        *,
        eligibility: dict[str, Any],
        max_turns: int = 10,
    ) -> dict[str, Any]:
        """为单个高优关联会话组装深度只读对话、首轮目标、计划项与沉淀资格，供深度审计器交叉核对。"""
        tid = str(sess["thread_id"])
        summary = sess.get("summary") or {}
        followup = sess.get("followup") or {}
        fallback_turn_id = _session_completed_turn_id(sess) or sess.get("active_turn_id")
        snippets: dict[str, Any] = {
            "latest_turn_id": fallback_turn_id,
            "total_turns": 0,
            "initial_goal_turn": None,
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
                snippets = _extract_recent_turn_snippets(
                    thread_obj,
                    max_turns=max_turns,
                    user_budget=800,
                    agent_budget=2500,
                    max_plan_items=25,
                )
                if not snippets.get("latest_turn_id") and fallback_turn_id:
                    snippets["latest_turn_id"] = fallback_turn_id
            except Exception as exc:
                LOGGER.debug("TODO 扫描读取会话 %s 最近回合失败，降级使用摘要: %s", tid[:8], exc)

        return {
            "thread_id": tid,
            "short_id": tid[:8],
            "title": str(sess.get("display_title") or sess.get("name") or tid[:8]),
            "project": infer_project_name(sess.get("cwd")),
            "status": str(sess.get("status") or "unknown"),
            "followup_status": followup.get("status"),
            "has_unread": bool(sess.get("has_unread")),
            "idle_minutes": eligibility["idle_minutes"],
            "eligible_for_new_todos": bool(eligibility["eligible_for_new_todos"]),
            "hot_reason": eligibility["hot_reason"],
            "mission": summary.get("mission") or "",
            "progress_short": summary.get("progress_short") or "",
            "progress_detail": summary.get("progress_detail") or "",
            "blocker_or_risk": summary.get("blocker_or_risk") or "",
            "next_step": summary.get("next_step") or "",
            "latest_turn_id": snippets["latest_turn_id"],
            "total_turns": snippets["total_turns"],
            "initial_goal_turn": snippets["initial_goal_turn"],
            "plan_items": snippets["plan_items"],
            "recent_turns": snippets["recent_turns"],
        }

    def _invoke_ephemeral_todo_llm(
        self, payload: dict[str, Any]
    ) -> Optional[dict[str, Any]]:
        """在隔离的 ephemeral=True 临时线程内调用高优深度审计模型（默认继承 Codex 主模型 + medium）执行跨会话 TODO 核对。"""
        if self._client is None:
            return None
        # codex app-server 不支持对 ephemeral 线程调用 thread/read(includeTurns=True)，
        # 因此必须在 thread/start 前记录通知水位，经 turn/completed 与 item/completed 通知流回收结果。
        watermark = self._client.notification_watermark()
        # 使用系统临时目录作为 cwd 并显式关闭工具/MCP/子代理特性，避免拉起 codex_router MCP 或加载 Router AGENTS.md
        start_params: dict[str, Any] = {
            "cwd": tempfile.gettempdir(),
            "approvalPolicy": "never",
            "sandbox": "read-only",
            "developerInstructions": TODO_SCAN_DEV_INSTRUCTIONS,
            "ephemeral": True,
            "config": {
                "features": {
                    "shell_tool": False,
                    "unified_exec": False,
                    "multi_agent": False,
                    "apps": False,
                    "image_generation": False,
                    "goals": False,
                }
            },
        }
        if self._config.priority_todo_scan_model:
            start_params["model"] = self._config.priority_todo_scan_model

        try:
            try:
                # 传浅拷贝防止调用方保留引用后在降级分支被原地修改
                start_res = self._client.request(
                    "thread/start", dict(start_params), timeout=20.0
                )
            except RpcError:
                # 兼容不支持单线程 features 裁剪的旧版 app-server
                fallback_start = {
                    k: v for k, v in start_params.items() if k != "config"
                }
                start_res = self._client.request(
                    "thread/start", fallback_start, timeout=20.0
                )
            ephemeral_tid = start_res["thread"]["id"]
        except (RpcError, KeyError, TimeoutError) as exc:
            LOGGER.warning("启动高优 TODO 扫描临时线程失败: %s", exc)
            return None

        try:
            prompt_text = (
                "请对以下高优项目及其全部关联会话的完整目标、多轮对话与计划项进行深度交叉核对，"
                "严守 eligible_for_new_todos 红线，并输出符合 JSON Schema 的待办审计结果：\n"
                + json.dumps(payload, ensure_ascii=False)
            )
            turn_params: dict[str, Any] = {
                "threadId": ephemeral_tid,
                "input": [{"type": "text", "text": prompt_text, "text_elements": []}],
                "effort": self._config.priority_todo_scan_effort,
                "outputSchema": TODO_SCAN_OUTPUT_SCHEMA,
            }
            try:
                turn_res = self._client.request(
                    "turn/start", dict(turn_params), timeout=20.0
                )
            except RpcError:
                # 部分模型路由可能不支持结构化 outputSchema，自动降级为纯 Prompt JSON 约束
                fallback_turn = {
                    k: v for k, v in turn_params.items() if k != "outputSchema"
                }
                turn_res = self._client.request(
                    "turn/start", fallback_turn, timeout=20.0
                )

            turn_id = turn_res["turn"]["id"]
            # 在等待断言内实时截获 item/completed(agentMessage)，防止本机并发线程大量 delta 冲刷
            # AppServerClient 500 条环形缓冲区导致结果在 turn/completed 之后被挤出
            captured_texts: list[str] = []

            def _capture_and_wait_done(msg: dict[str, Any]) -> bool:
                params = msg.get("params") or {}
                if params.get("threadId") != ephemeral_tid:
                    return False
                method = msg.get("method")
                if method == "item/completed":
                    item_obj = params.get("item") or {}
                    if item_obj.get("type") == "agentMessage" and item_obj.get("text"):
                        captured_texts.append(str(item_obj["text"]))
                    return False
                return (
                    method == "turn/completed"
                    and (params.get("turn") or {}).get("id") == turn_id
                )

            done = self._client.wait_for_notification(
                _capture_and_wait_done,
                timeout=float(self._config.priority_todo_scan_timeout_seconds),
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

            final_text = captured_texts[-1] if captured_texts else ""
            if not final_text:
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
            LOGGER.warning("高优 TODO 深度扫描模型调用或解析失败: %s", exc)
            return None

    def scan_focus_todos(
        self,
        focus: dict[str, Any],
        *,
        now_ts: Optional[float] = None,
        force: bool = False,
        exclude_thread_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """深度扫描单个高优关注项的关联会话，严守 30m 热会话保护窗，增量入库新 TODO 并自动销项旧 TODO。"""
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
            if not sessions:
                self._store.update_priority_focus_scan_state(
                    focus_id,
                    initial_scan_done=True,
                    last_todo_scan_at=int(current_ts),
                    scan_cursors=cursors,
                )
                return {
                    "focus_id": focus_id,
                    "skipped": "no_sessions",
                    "scanned_sessions": 0,
                    "eligible_sessions": 0,
                    "hot_sessions": 0,
                    "created": 0,
                    "auto_done": 0,
                }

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

            elig_by_tid: dict[str, dict[str, Any]] = {}
            changed_eligible: list[dict[str, Any]] = []
            changed_hot: list[dict[str, Any]] = []
            eligible_tids: set[str] = set()
            hot_count = 0

            for sess in sessions:
                tid = str(sess["thread_id"])
                elig = evaluate_session_todo_eligibility(
                    sess,
                    now_ts=current_ts,
                    settle_seconds=self._config.priority_todo_session_settle_seconds,
                    force=force,
                )
                elig_by_tid[tid] = elig
                if elig["eligible_for_new_todos"]:
                    eligible_tids.add(tid)
                else:
                    hot_count += 1

                prev_cursor = cursors.get(tid) or {}
                curr_act = int(sess.get("last_activity_at") or 0)
                curr_turn = _session_completed_turn_id(sess)
                is_changed = (
                    force
                    or is_initial
                    or tid not in cursors
                    or curr_act > int(prev_cursor.get("last_activity_at") or 0)
                    or (curr_turn and curr_turn != str(prev_cursor.get("last_turn_id") or ""))
                )
                if is_changed:
                    if elig["eligible_for_new_todos"]:
                        changed_eligible.append(sess)
                    else:
                        changed_hot.append(sess)

            # 自动扫描若全部命中热会话且没有待销项旧 TODO，或无任何有效变化，则零 LLM 调用直接推进扫描时间
            # 注意：不推进热会话游标，保证其静默满 30 分钟后能在下一轮定时深扫中被重新纳入
            # 手动 force=True 且所有命中会话均为 active 且无待销项旧 TODO 时，同样跳过无意义 LLM 调用
            if not eligible_tids and not open_todos:
                self._store.update_priority_focus_scan_state(
                    focus_id,
                    initial_scan_done=True,
                    last_todo_scan_at=int(current_ts),
                    scan_cursors=cursors,
                )
                return {
                    "focus_id": focus_id,
                    "skipped": "hot_only",
                    "scanned_sessions": len(sessions),
                    "eligible_sessions": 0,
                    "hot_sessions": hot_count,
                    "created": 0,
                    "auto_done": 0,
                }
            if not force and not changed_eligible and (not changed_hot or not open_todos):
                self._store.update_priority_focus_scan_state(
                    focus_id,
                    initial_scan_done=True,
                    last_todo_scan_at=int(current_ts),
                    scan_cursors=cursors,
                )
                return {
                    "focus_id": focus_id,
                    "skipped": "unchanged",
                    "scanned_sessions": len(sessions),
                    "eligible_sessions": len(eligible_tids),
                    "hot_sessions": hot_count,
                    "created": 0,
                    "auto_done": 0,
                }

            # 会话数量较多（>6）时自动收窄至 8 轮，否则取配置上限（默认 10 轮），保持深度与 token 平衡
            per_session_turns = (
                min(8, max(1, int(self._config.priority_todo_scan_max_turns)))
                if len(sessions) > 6
                else max(1, int(self._config.priority_todo_scan_max_turns))
            )
            session_contexts = [
                self._build_session_context_for_scan(
                    sess,
                    eligibility=elig_by_tid[str(sess["thread_id"])],
                    max_turns=per_session_turns,
                )
                for sess in sessions
            ]
            valid_tids = {ctx["thread_id"] for ctx in session_contexts}

            llm_payload = {
                "focus": {
                    "focus_id": focus_id,
                    "name": fresh_focus["name"],
                    "description": fresh_focus.get("description") or "",
                    "projects": fresh_focus.get("projects") or [],
                    "keywords": fresh_focus.get("keywords") or [],
                },
                "scan_mode": "manual" if force else ("initial" if is_initial else "periodic_deep"),
                "settle_window_minutes": round(
                    self._config.priority_todo_session_settle_seconds / 60.0, 1
                ),
                "sessions": session_contexts,
                "existing_open_todos": open_todos,
                "dismissed_todos": dismissed_todos[:30],
            }
            sess_snapshot_by_tid = {str(s["thread_id"]): s for s in sessions}
            managed_before_scan = {
                tid
                for tid in sess_snapshot_by_tid
                if self._store.get_session(tid) is not None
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
                # 后端硬性兜底：绝不信任模型自觉，强制拒绝来源为热会话/未沉淀会话的新 TODO
                if source_tid not in eligible_tids:
                    if source_tid in valid_tids:
                        LOGGER.info(
                            "后端已拦截来自热会话 %s 的新 TODO 提案（30m 保护窗）: %s",
                            source_tid[:8],
                            item.get("title"),
                        )
                    continue
                snap = sess_snapshot_by_tid.get(source_tid) or {}
                snap_turn_id = _session_completed_turn_id(snap) or str(
                    ctx_turn_map.get(source_tid) or ""
                ).strip()
                live_src = self._store.get_session(source_tid)
                # 门禁 1（写库前复核）：深扫 LLM 耗时 30~60s，若期间来源会话恢复运行、推进新回合或已移出受管库，直接丢弃过期提案
                if live_src is None and source_tid in managed_before_scan:
                    LOGGER.info(
                        "深扫写库前复核：来源会话 %s 已移出受管列表，跳过新 TODO: %s",
                        source_tid[:8],
                        item.get("title"),
                    )
                    continue
                if live_src is not None and (
                    is_todo_source_active_or_stale(live_src, source_turn_id=snap_turn_id)
                    or int(live_src.get("last_activity_at") or 0)
                    > int(snap.get("last_activity_at") or 0)
                    or _session_completed_at(live_src) > _session_completed_at(snap)
                ):
                    LOGGER.info(
                        "深扫写库前复核：来源会话 %s 在扫描期间已恢复运行或推进新回合，跳过过期 TODO: %s",
                        source_tid[:8],
                        item.get("title"),
                    )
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
                    source_turn_id=(
                        _session_completed_turn_id(snap)
                        or str(ctx_turn_map.get(source_tid) or "").strip()
                        or None
                    ),
                    now_ts=int(current_ts),
                )
                known_fingerprints.add(fp)
                created += 1

            # 仅推进已沉淀且扫描期间未发生状态变更的会话游标；热会话或中途恢复运行的会话保持旧游标以便重新沉淀后补扫
            for sess in sessions:
                tid = str(sess["thread_id"])
                if tid not in eligible_tids:
                    continue
                snap_turn_id = _session_completed_turn_id(sess) or str(
                    ctx_turn_map.get(tid) or ""
                ).strip()
                live_src = self._store.get_session(tid)
                if live_src is not None and (
                    is_todo_source_active_or_stale(live_src, source_turn_id=snap_turn_id)
                    or int(live_src.get("last_activity_at") or 0)
                    > int(sess.get("last_activity_at") or 0)
                    or _session_completed_at(live_src) > _session_completed_at(sess)
                ):
                    continue
                cursors[tid] = {
                    "last_activity_at": int(sess.get("last_activity_at") or 0),
                    "last_turn_id": _session_completed_turn_id(sess)
                    or str(ctx_turn_map.get(tid) or ""),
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
                "eligible_sessions": len(eligible_tids),
                "hot_sessions": hot_count,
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

        max_per_push = max(1, int(self._config.priority_todo_max_per_push))
        # 门禁 2（入队推送前复核）：跳过来源会话正 active 或已推进到新回合的待办，避免因前面被跳过而饿死其余有效待办
        candidates = self._store.list_unprompted_proposed_todos(
            focus_id=focus_id,
            limit=max_per_push * 3,
        )
        unprompted = [
            item
            for item in candidates
            if not is_todo_source_active_or_stale(
                self._store.get_session(str(item["source_thread_id"])),
                source_turn_id=item.get("source_turn_id"),
            )
        ][:max_per_push]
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

    def _start_background_scan(
        self,
        focus: dict[str, Any],
        *,
        now_ts: float,
        use_fixed_ts: bool,
        exclude_thread_id: Optional[str],
    ) -> bool:
        """在独立守护线程中异步执行高优深度 TODO 扫描，完成后自动入队推送并唤醒 Daemon。"""
        focus_id = str(focus["focus_id"])
        with self._bg_scan_lock:
            if focus_id in self._bg_scanning_focus_ids:
                return False
            self._bg_scanning_focus_ids.add(focus_id)

        focus_snapshot = dict(focus)

        def _worker() -> None:
            try:
                scan_res = self.scan_focus_todos(
                    focus_snapshot,
                    now_ts=now_ts,
                    force=False,
                    exclude_thread_id=exclude_thread_id,
                )
                done_ts = now_ts if use_fixed_ts else time.time()
                if scan_res.get("skipped") == "llm_failed":
                    with self._bg_scan_lock:
                        self._last_scan_failed_at[focus_id] = done_ts
                else:
                    with self._bg_scan_lock:
                        self._last_scan_failed_at.pop(focus_id, None)
                    if int(scan_res.get("created") or 0) > 0:
                        fresh_focus = self._store.get_priority_focus(focus_id)
                        if fresh_focus is not None and fresh_focus.get("state") == "active":
                            pushed_ev = self.enqueue_due_todo_pushes(
                                fresh_focus, now_ts=done_ts
                            )
                            if pushed_ev > 0 and self._on_scan_complete is not None:
                                try:
                                    self._on_scan_complete()
                                except Exception:
                                    LOGGER.debug("后台 TODO 扫描完成唤醒回调失败", exc_info=True)
                LOGGER.info(
                    "高优深度 TODO 后台扫描结束: focus=%s skipped=%s scanned=%d eligible=%d created=%d auto_done=%d",
                    focus_id,
                    scan_res.get("skipped"),
                    int(scan_res.get("scanned_sessions") or 0),
                    int(scan_res.get("eligible_sessions") or 0),
                    int(scan_res.get("created") or 0),
                    int(scan_res.get("auto_done") or 0),
                )
            except Exception:
                with self._bg_scan_lock:
                    self._last_scan_failed_at[focus_id] = (
                        now_ts if use_fixed_ts else time.time()
                    )
                LOGGER.exception("高优深度 TODO 后台扫描异常: focus=%s", focus_id)
            finally:
                with self._bg_scan_lock:
                    self._bg_scanning_focus_ids.discard(focus_id)
                    self._bg_threads.pop(focus_id, None)

        thread = threading.Thread(
            target=_worker,
            name=f"codex-router-todo-scan-{focus_id[:12]}",
            daemon=True,
        )
        with self._bg_scan_lock:
            self._bg_threads[focus_id] = thread
        thread.start()
        return True

    def evaluate_cycle(
        self,
        *,
        now_ts: Optional[float] = None,
        exclude_thread_id: Optional[str] = None,
        completed_thread_ids: Optional[set[str]] = None,
        allow_llm_scan: bool = True,
        max_scans_per_cycle: int = 2,
        async_scan: bool = False,
    ) -> dict[str, Any]:
        """在 Daemon 对账循环中统一驱动高优 TODO 低频定时深扫、批量推送与行为消退评估。"""
        # 保留 completed_thread_ids 参数仅作向后兼容；v1.9.1 起彻底取消回合完成即刻触发 TODO 扫描
        _ = completed_thread_ids
        use_fixed_ts = now_ts is not None
        current_ts = time.time() if now_ts is None else float(now_ts)
        if not self._config.enable_priority_system:
            return {
                "focuses_active": 0,
                "matches_run": 0,
                "matches_started_bg": 0,
                "scans_run": 0,
                "scans_started_bg": 0,
                "todos_created": 0,
                "todos_auto_done": 0,
                "events_created": 0,
                "fadeout_prompts": 0,
            }

        focuses = self._store.list_priority_focuses(state="active")
        if not focuses:
            return {
                "focuses_active": 0,
                "matches_run": 0,
                "matches_started_bg": 0,
                "scans_run": 0,
                "scans_started_bg": 0,
                "todos_created": 0,
                "todos_auto_done": 0,
                "events_created": 0,
                "fadeout_prompts": 0,
            }

        all_top_sessions = self._store.list_top_level_sessions(
            scope="all",
            exclude_thread_id=exclude_thread_id,
            now_ts=int(current_ts),
        )
        recent_dispatches = self._store.list_recent_dispatches(
            since_ts=int(current_ts - max(self._config.priority_fadeout_default_idle_seconds, 7 * 86400))
        )
        in_quiet = is_in_quiet_hours(current_ts, self._config.followup_quiet_hours)
        match_cache = self._store.get_priority_match_cache()

        matches_run = 0
        matches_started_bg = 0
        scans_run = 0
        scans_started_bg = 0
        todos_created = 0
        todos_auto_done = 0
        events_created = 0
        fadeout_prompts = 0

        for focus in focuses:
            focus_id = str(focus["focus_id"])

            # 0) 对 scope="topic" 高优项按指纹差量触发二阶段语义精判（后台异步或测试同步）
            if (
                allow_llm_scan
                and normalize_focus_scope(focus.get("scope")) == "topic"
                and self._has_dirty_topic_candidates(
                    focus,
                    all_sessions=all_top_sessions,
                    recent_dispatches=recent_dispatches,
                    match_cache=match_cache,
                    now_ts=current_ts,
                )
            ):
                with self._bg_scan_lock:
                    last_match_fail = self._last_match_failed_at.get(focus_id, 0.0)
                if (current_ts - last_match_fail) >= 120.0:
                    if async_scan:
                        if self._start_background_match_judge(
                            focus,
                            now_ts=current_ts,
                            use_fixed_ts=use_fixed_ts,
                            exclude_thread_id=exclude_thread_id,
                        ):
                            matches_started_bg += 1
                    else:
                        m_res = self.judge_focus_matches(
                            focus,
                            now_ts=current_ts,
                            all_sessions=all_top_sessions,
                            recent_dispatches=recent_dispatches,
                            exclude_thread_id=exclude_thread_id,
                            force=False,
                        )
                        if m_res.get("skipped") == "llm_failed":
                            with self._bg_scan_lock:
                                self._last_match_failed_at[focus_id] = current_ts
                        else:
                            with self._bg_scan_lock:
                                self._last_match_failed_at.pop(focus_id, None)
                            matches_run += 1
                            match_cache.update(
                                self._store.get_priority_match_cache(focus_id=focus_id)
                            )

            matched = filter_focus_sessions(all_top_sessions, focus, match_cache=match_cache)
            with self._bg_scan_lock:
                match_running_bg = focus_id in self._bg_matching_focus_ids

            # 1) 根据匹配会话的真实活跃/完成刷新高优用户投入时间，并在有新推进时立即清零消退消抖计时
            latest_matched_ts = int(focus.get("last_user_engagement_at") or 0)
            has_active_matched = False
            for sess in matched:
                if str(sess.get("status")) == "active":
                    has_active_matched = True
                sess_ts = max(
                    int(sess.get("last_activity_at") or 0),
                    _session_completed_at(sess),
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

            # 2) 纯低频定时深度 TODO 扫描（新建高优项初始深扫 / 每 6 小时定时深扫；夜间静默期既不扫也不推）
            if (
                allow_llm_scan
                and not in_quiet
                and not match_running_bg
                and (scans_run + scans_started_bg) < max_scans_per_cycle
            ):
                needs_initial = not bool(focus.get("initial_scan_done"))
                last_scan = int(focus.get("last_todo_scan_at") or 0)
                cursors = focus.get("scan_cursors") or {}
                interval_elapsed = (
                    current_ts - last_scan
                    >= self._config.priority_todo_scan_interval_seconds
                )
                # 基于会话自身扫描游标判断是否有未扫新变化，防止某会话上轮处于 30m 保护窗跳过后下轮被漏扫
                has_unscanned_change = any(
                    str(s["thread_id"]) not in cursors
                    or int(s.get("last_activity_at") or 0)
                    > int((cursors.get(str(s["thread_id"])) or {}).get("last_activity_at") or 0)
                    or (
                        _session_completed_turn_id(s)
                        and _session_completed_turn_id(s)
                        != str((cursors.get(str(s["thread_id"])) or {}).get("last_turn_id") or "")
                    )
                    for s in matched
                )
                periodic_due = interval_elapsed and has_unscanned_change
                with self._bg_scan_lock:
                    last_fail = self._last_scan_failed_at.get(focus_id, 0.0)
                fail_cooling = (current_ts - last_fail) < 120.0
                if (needs_initial or periodic_due) and not fail_cooling:
                    if async_scan:
                        if self._start_background_scan(
                            focus,
                            now_ts=current_ts,
                            use_fixed_ts=use_fixed_ts,
                            exclude_thread_id=exclude_thread_id,
                        ):
                            scans_started_bg += 1
                    else:
                        scan_res = self.scan_focus_todos(
                            focus,
                            now_ts=current_ts,
                            force=False,
                            exclude_thread_id=exclude_thread_id,
                        )
                        if scan_res.get("skipped") == "llm_failed":
                            with self._bg_scan_lock:
                                self._last_scan_failed_at[focus_id] = current_ts
                        else:
                            with self._bg_scan_lock:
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
                match_cache=match_cache,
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
            "matches_run": matches_run,
            "matches_started_bg": matches_started_bg,
            "scans_run": scans_run,
            "scans_started_bg": scans_started_bg,
            "todos_created": todos_created,
            "todos_auto_done": todos_auto_done,
            "events_created": events_created,
            "fadeout_prompts": fadeout_prompts,
        }
