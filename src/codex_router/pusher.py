"""空闲 turn/start 主动推送引擎（MVP 2）。

设计原则（对齐设计文档 v1.2 第 7 节与 Spike 3/4 真机校准）：
1. 不打断用户：仅当 Router Session 处于 idle / notLoaded 时通过 turn/start 写入推送；
   若用户正在 Router 会话中对话（active），本轮推迟不打断，事件留在 pending 中自动合并。
2. 稳态去噪与推送前二次校验：非 P0 事件需经过 push_settle_seconds 稳定观察窗，且在真正推送前
   按 SQLite 最新会话态复核是否仍然成立（已自愈的 retry_loop、已解除的阻塞、已重启的 milestone 自动标为 expired）。
3. 极简自包含单行气泡（方案 2A）：turn/start 的合成 userMessage 压缩为
   `🔔 [Router 推送 · N 条] P0 <标题>(<短ID>) <完整要点>；...`，让 Router 助手零工具直出通知卡片。
4. 驱动未读红点与误删自愈：使用 turnTrigger="router_proactive_push" 点亮未读标记；
   若已绑定的 Router Session 被删除或归档且队列中出现 P0 硬异常，
   自动重建并重新绑定 Router Session，保证关键告警不漏推。
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional

from codex_router.app_server import RpcError
from codex_router.cards import (
    strip_redundant_next_step,
    write_notification_card,
    write_priority_todo_card,
)
from codex_router.config import RouterConfig, resolve_thread_link_host_id
from codex_router.extractor import format_thread_markdown_link, truncate_text
from codex_router.followup import is_in_quiet_hours
from codex_router.priority import is_todo_source_active_or_stale
from codex_router.router_session import (
    RouterSessionManager,
    collect_disabled_plugin_ids,
)
from codex_router.store import RouterStore

LOGGER = logging.getLogger(__name__)


# app-server 广播 thread/status/changed(idle) 与 thread/readState/changed(firstUnread) 存在毫秒级先后差；
# 对刚生成不足该宽限的高优完成播报先放行进 settling 观察，避免被提前误判为已读而永久过期。
PRIORITY_MILESTONE_READSTATE_GRACE_SECONDS = 5.0


def _priority_milestone_invalid_reason(
    event_item: dict[str, Any],
    now_ts: float,
) -> Optional[str]:
    """返回 priority_milestone 失效原因；返回 None 表示当前仍应推送。"""
    live_state = event_item.get("session_live")
    if not isinstance(live_state, dict):
        return "missing_live_state"
    live_status = str(live_state.get("status") or "unknown")
    if live_status in ("active", "systemError"):
        return "status_invalid"
    muted_until = live_state.get("muted_until")
    if muted_until is not None and int(muted_until) > now_ts:
        return "muted"
    if live_state.get("followup_suppressed_forever"):
        return "suppressed_forever"
    payload = event_item.get("payload") or {}
    expected_turn_id = str(payload.get("completed_turn_id") or "").strip()
    live_turn_id = str(live_state.get("completed_turn_id") or "").strip()
    if expected_turn_id and live_turn_id and live_turn_id != expected_turn_id:
        return "turn_superseded"
    if (
        expected_turn_id
        and str(live_state.get("followup_suppressed_turn_id") or "").strip() == expected_turn_id
    ):
        return "turn_suppressed"
    # 等待外部发布/CI 或已挂起会话本轮无需打扰；已完结（completed）但用户尚未阅读仍保留播报
    if live_state.get("followup_status") in ("waiting_external", "on_hold"):
        return "followup_inactive"
    if not bool(live_state.get("has_unread")):
        return "already_read"
    return None


def _is_focus_event(event_item: dict[str, Any]) -> bool:
    """判断事件是否属于高优关注项级（focus:*），此类事件无单会话深链。"""
    return str(event_item.get("thread_id") or "").startswith("focus:")


def _event_short_id(event_item: dict[str, Any]) -> str:
    """提取用于单行气泡与卡片标题的短标识（高优项取 focus_id，会话取 8 位短 ID）。"""
    thread_id = str(event_item.get("thread_id") or "")
    payload = event_item.get("payload") or {}
    if thread_id.startswith("focus:"):
        return str(payload.get("focus_id") or thread_id.split(":", 1)[-1])
    return thread_id[:8]


def format_push_user_line(
    events: list[dict[str, Any]],
    max_line_chars: Optional[int] = None,
    *,
    host_id: Optional[str] = None,
    include_links: bool = True,
    strip_next_step: bool = False,
) -> str:
    """把一批待推事件压缩为适合桌面端单行灰色气泡的触发语；仅降级模式内嵌 URL 且截断绝不腰斩链接。"""
    limit = max_line_chars if max_line_chars is not None else (1400 if include_links else 420)
    if not include_links:
        clauses: list[str] = []
        for event_item in events:
            severity = str(event_item.get("severity") or "P2")
            short_id = _event_short_id(event_item)
            title = truncate_text(
                str(event_item.get("display_title") or short_id), 24
            )
            payload = event_item.get("payload") or {}
            raw_detail = str(
                payload.get("detail") or event_item.get("event_type") or "状态更新"
            )
            if strip_next_step:
                raw_detail = strip_redundant_next_step(
                    raw_detail, str(payload.get("next_step") or "")
                )
            detail = truncate_text(raw_detail, 100)
            clauses.append(f"{severity} {title}({short_id}) {detail}")
        full_plain = f"🔔 [Router 推送 · {len(events)} 条] " + "；".join(clauses)
        if len(full_plain) <= limit:
            return full_plain
        return full_plain[: limit - 1] + "…"

    # 降级路径（服务端不支持 thread/inject_items 时）：在触发语内直接携带完整 Markdown 深链
    entries: list[tuple[str, str]] = []
    for event_item in events:
        severity = str(event_item.get("severity") or "P2")
        thread_id = str(event_item["thread_id"])
        short_id = _event_short_id(event_item)
        title = truncate_text(
            str(event_item.get("display_title") or short_id), 24
        )
        payload = event_item.get("payload") or {}
        detail = truncate_text(
            str(payload.get("detail") or event_item.get("event_type") or "状态更新"),
            100,
        )
        if _is_focus_event(event_item):
            prefix = f"{severity} {title}({short_id})"
        else:
            link_md = format_thread_markdown_link(title, thread_id, host_id=host_id)
            prefix = f"{severity} {link_md} ({short_id})"
        entries.append((prefix, detail))

    header = f"🔔 [Router 推送 · {len(events)} 条] "
    clauses = [f"{prefix} {detail}" for prefix, detail in entries]
    joined = "；".join(clauses)
    full_text = header + joined
    if len(full_text) <= limit:
        return full_text

    # 优先压缩每条 detail 长度以保住全部事件的完整 codex://threads/... 链接不被腰斩
    sep_len = max(0, len(entries) - 1)
    prefixes_len = sum(len(prefix) for prefix, _ in entries) + len(entries)
    detail_budget = limit - len(header) - sep_len - prefixes_len
    if entries and detail_budget >= len(entries) * 6:
        per_detail = detail_budget // len(entries)
        shrunk = [
            f"{prefix} {truncate_text(detail, per_detail)}"
            for prefix, detail in entries
        ]
        candidate = header + "；".join(shrunk)
        if len(candidate) <= limit:
            return candidate

    # 预算极紧时保留尽量多的完整链接条目并附省略号，避免输出半截失效深链
    kept: list[str] = []
    used_len = len(header)
    for prefix, detail in entries:
        extra_sep = 1 if kept else 0
        min_clause = f"{prefix} {truncate_text(detail, 12)}"
        if used_len + extra_sep + len(min_clause) + 1 <= limit:
            kept.append(min_clause)
            used_len += extra_sep + len(min_clause)
        elif used_len + extra_sep + len(prefix) + 1 <= limit:
            kept.append(prefix)
            used_len += extra_sep + len(prefix)
        else:
            break
    if kept:
        return header + "；".join(kept) + "…"
    return full_text[: limit - 1] + "…"


def format_push_developer_context(
    events: list[dict[str, Any]],
    *,
    host_id: Optional[str] = None,
    card_reference: Optional[str] = None,
    card_references: Optional[list[str]] = None,
) -> str:
    """构造 UI 不可见的 developer 推送上下文，为下一条推送回合提供精确可点击深链并打破历史无链接惯性。"""
    effective_refs: list[str] = []
    for ref in (card_references or []):
        if ref and ref not in effective_refs:
            effective_refs.append(ref)
    if card_reference and card_reference not in effective_refs:
        effective_refs.append(card_reference)

    if effective_refs:
        # 已渲染包含完整会话进展与快捷按钮的交互卡片时，正文仅保留 1 行直达链接，彻底杜绝与卡片内容重复
        lines = [
            "【本回合主动推送（已附交互式通知卡片 · 严禁正文重复卡片内容）】",
            "即将收到一条 `🔔 [Router 推送` 触发消息。下方交互式卡片已完整展示每个会话的任务大方向、当前进展、风险阻塞、状态详情、建议下一步与快捷操作按钮。",
            "请严格遵守以下 3 条规则（禁止调用任何工具、禁止寒暄、禁止输出“进展/现象/建议动作/屏蔽提示”等任何重复正文）：",
            "1. 仅按下方清单原样输出每条 1 行可点击直达链接（绝不剥离 `codex://threads/...` URL）；",
            "2. 紧接其后将下方每条卡片引用行分别另起独立一行**一字不差原样输出**（严禁放进代码块、行内反引号或修改任何字符，不要提及 HTML/脚本/文件路径）；",
            "3. 除此之外不要补充任何额外说明、分点或总结。",
            "",
            "请直接按以下内容输出：",
        ]
        for event_item in events:
            severity = str(event_item.get("severity") or "P2")
            thread_id = str(event_item["thread_id"])
            short_id = _event_short_id(event_item)
            title = truncate_text(
                str(event_item.get("display_title") or short_id), 32
            )
            if _is_focus_event(event_item):
                lines.append(f"- **[{severity}]** {title} (`{short_id}`)")
            else:
                link_md = format_thread_markdown_link(title, thread_id, host_id=host_id)
                lines.append(f"- **[{severity}]** {link_md} (`{short_id}`)")
        lines.append("")
        for ref in effective_refs:
            lines.append(ref)
        return "\n".join(lines)

    lines = [
        "【本回合主动推送数据与强制输出格式（禁止调用工具、禁止寒暄、严禁退回纯文本标题）】",
        "即将收到一条 `🔔 [Router 推送` 触发消息。请严格按以下格式逐条输出极简通知卡片，"
        "并**原样复制**每条对应的 Markdown 可点击链接（绝不剥离 `codex://threads/...` URL）：",
        "- **[P0/P1/P2]** [会话标题](完整URL) (`8位短ID`)",
        "  - **进展**：简述会话大方向与当前进展（若有）",
        "  - **现象**：一句话描述当前状态或异常",
        "  - **建议动作**：1 句明确可执行建议",
        "",
        "待渲染事件清单：",
    ]
    for event_item in events:
        severity = str(event_item.get("severity") or "P2")
        event_type = str(event_item.get("event_type") or "")
        thread_id = str(event_item["thread_id"])
        short_id = _event_short_id(event_item)
        title = truncate_text(
            str(event_item.get("display_title") or short_id), 32
        )
        payload = event_item.get("payload") or {}
        if event_type == "priority_todo":
            focus_name = str(payload.get("focus_name") or title)
            todo_items = list(payload.get("todos") or [])
            lines.append(
                f"- **[{severity}]** [高优 TODO] {focus_name} (`{short_id}`) | "
                f"共发现 {len(todo_items)} 条遗留/衍生待办，请逐条列出并询问用户要不要做（可回复“去做 #N / 暂缓 24h #N / 不用做 #N”）："
            )
            for idx, todo in enumerate(todo_items, start=1):
                src_tid = str(todo.get("source_thread_id") or "")
                src_short = str(todo.get("source_short_id") or src_tid[:8])
                src_title = truncate_text(str(todo.get("source_title") or src_short), 28)
                src_link = (
                    format_thread_markdown_link(src_title, src_tid, host_id=host_id)
                    if src_tid
                    else src_title
                )
                lines.append(
                    f"  - #{idx} **{todo.get('title')}** (`{todo.get('todo_id')}`) | "
                    f"来源：{src_link} (`{src_short}`) | 依据：{todo.get('evidence')} | "
                    f"建议执行：{truncate_text(str(todo.get('action_prompt') or ''), 120)}"
                )
            continue
        if event_type == "priority_fadeout":
            focus_name = str(payload.get("focus_name") or title)
            detail = truncate_text(str(payload.get("detail") or "长时间无推进"), 220)
            lines.append(
                f"- **[{severity}]** [高优消退确认] {focus_name} (`{short_id}`) | 现象：{detail} | "
                f"建议动作：询问用户是否将「{focus_name}」降回普通优先级，或回复“继续保持高优”（7 天内不再询问）"
            )
            continue

        link_md = format_thread_markdown_link(title, thread_id, host_id=host_id)
        detail = truncate_text(
            str(payload.get("detail") or event_item.get("event_type") or "状态更新"),
            180,
        )
        priority_tag = "[高优] " if payload.get("is_high_priority") else ""
        session_ctx = event_item.get("session_context") or {}
        mission = truncate_text(str(session_ctx.get("mission") or ""), 70)
        progress_short = truncate_text(str(session_ctx.get("progress_short") or ""), 90)
        next_step = truncate_text(str(payload.get("next_step") or ""), 90)
        ctx_parts: list[str] = []
        if mission:
            ctx_parts.append(f"目标：{mission}")
        if progress_short:
            ctx_parts.append(f"进展：{progress_short}")
        if next_step:
            ctx_parts.append(f"建议下一步：{next_step}")
        ctx_suffix = (" | " + " / ".join(ctx_parts)) if ctx_parts else ""
        extra_hint = ""
        if event_type in ("unread_stale", "read_idle"):
            extra_hint = (
                f" | 快捷说明：若无需再跟进或分类有误，建议动作中提醒用户可直接回复"
                f"“屏蔽 {short_id} 本轮提醒”或“永久屏蔽 {short_id} 滞留提醒”"
            )
        lines.append(
            f"- **[{severity}]** {priority_tag}{link_md} (`{short_id}`) | 现象：{detail}{ctx_suffix}{extra_hint}"
        )
    return "\n".join(lines)


def is_event_still_valid(
    event_item: dict[str, Any],
    now_ts: float,
    config: RouterConfig,
    store: Optional[RouterStore] = None,
) -> bool:
    """推送前按 SQLite 最新事实态二次校验事件是否仍成立，防止已自愈瞬态抖动误推送。"""
    severity = str(event_item.get("severity") or "P2")
    event_type = str(event_item.get("event_type") or "")
    if severity == "P0" or event_type == "hard_error":
        return True

    payload = event_item.get("payload") or {}
    if event_type == "priority_todo":
        focus_id = str(payload.get("focus_id") or "")
        todo_ids = list(payload.get("todo_ids") or [])
        if not focus_id or not todo_ids:
            return False
        if store is None:
            return bool(payload.get("todos") or todo_ids)
        focus = store.get_priority_focus(focus_id)
        if focus is None or focus.get("state") != "active":
            return False
        for tid in todo_ids:
            todo_row = store.get_priority_todo(str(tid))
            if todo_row is None or todo_row.get("state") != "proposed":
                continue
            # 门禁 3（Pusher 校验）：来源会话已恢复运行或进入新回合时，该待办视为失效
            src_sess = store.get_session(str(todo_row["source_thread_id"]))
            if is_todo_source_active_or_stale(
                src_sess,
                source_turn_id=todo_row.get("source_turn_id"),
            ):
                continue
            return True
        return False

    if event_type == "priority_fadeout":
        focus_id = str(payload.get("focus_id") or "")
        if not focus_id:
            return False
        if store is None:
            return True
        focus = store.get_priority_focus(focus_id)
        if focus is None or focus.get("state") != "active":
            return False
        cooldown_until = focus.get("fadeout_cooldown_until")
        if cooldown_until is not None and int(cooldown_until) > now_ts:
            return False
        return focus.get("fadeout_candidate_since") is not None

    live_state = event_item.get("session_live")
    if not isinstance(live_state, dict):
        return False

    live_status = str(live_state.get("status") or "unknown")
    live_flags = list(live_state.get("active_flags") or [])
    live_fails = int(live_state.get("consecutive_fails") or 0)
    live_last_activity = float(live_state.get("last_activity_at") or 0)

    if event_type == "retry_loop":
        return (
            live_status == "active"
            and live_fails >= config.retry_loop_threshold
        )
    if event_type == "human_block_timeout":
        return live_status == "active" and any(
            flag in ("waitingOnApproval", "waitingOnUserInput")
            for flag in live_flags
        )
    if event_type == "silent_hang":
        hang_threshold = (
            config.high_priority_silent_hang_seconds
            if payload.get("is_high_priority")
            else config.silent_hang_seconds
        )
        return (
            live_status == "active"
            and (now_ts - live_last_activity) >= hang_threshold
        )
    if event_type == "milestone":
        muted_until = live_state.get("muted_until")
        if muted_until is not None and int(muted_until) > now_ts:
            return False
        return live_status != "active"
    if event_type == "priority_milestone":
        return _priority_milestone_invalid_reason(event_item, now_ts) is None
    if event_type in ("unread_stale", "read_idle"):
        if live_status in ("active", "systemError"):
            return False
        if live_state.get("followup_suppressed_forever"):
            return False
        muted_until = live_state.get("muted_until")
        if muted_until is not None and int(muted_until) > now_ts:
            return False
        payload = event_item.get("payload") or {}
        expected_turn_id = payload.get("completed_turn_id")
        live_turn_id = live_state.get("completed_turn_id")
        if expected_turn_id and live_turn_id != expected_turn_id:
            return False
        if (
            expected_turn_id
            and live_state.get("followup_suppressed_turn_id") == expected_turn_id
        ):
            return False
        if event_type == "unread_stale":
            # 未读提醒已取消（与 Codex 原生未读提醒重复），升级前遗留的 pending 事件自动过期不再推送
            return False
        # 若已有更新次数的已读未续提醒生成，旧次数待推事件自动过期，避免跨夜或忙后重复推送
        reminder_index = payload.get("reminder_index")
        latest_count = int(live_state.get("read_idle_reminder_count") or 0)
        if isinstance(reminder_index, int) and latest_count > reminder_index:
            return False
        return (
            not bool(live_state.get("has_unread"))
            and live_state.get("followup_status") == "awaiting_user"
        )
    return True


class ProactivePusher:
    """从 SQLite 消费待推事件，在 Router 会话空闲时合并推送并标记 pushed。"""

    def __init__(
        self,
        client: Any,
        store: RouterStore,
        config: RouterConfig,
        router_manager: Optional[RouterSessionManager] = None,
    ) -> None:
        self._client = client
        self._store = store
        self._config = config
        self._router_manager = router_manager or RouterSessionManager(
            client, store, config
        )

    def flush_pending_events(
        self,
        *,
        allow_auto_heal: bool = True,
        now_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        """尝试把一批 pending 事件推送进空闲 Router Session；忙态或未初始化时安全推迟。"""
        current_ts = time.time() if now_ts is None else now_ts
        # 多取若干候选，避免前置已自愈过期事件挤占本轮有效事件的推送名额
        fetch_limit = max(self._config.push_batch_max_events * 4, 20)
        candidates = self._store.list_pending_events_for_push(
            limit=fetch_limit,
            include_milestones=self._config.push_milestones,
        )
        if not candidates:
            return {
                "action": "noop",
                "reason": "no_pending_events",
                "pushed_count": 0,
            }

        expired_ids: list[str] = []
        settling_events: list[dict[str, Any]] = []
        quiet_deferred_events: list[dict[str, Any]] = []
        ready_events: list[dict[str, Any]] = []
        in_quiet_hours = is_in_quiet_hours(current_ts, self._config.followup_quiet_hours)
        for event_item in candidates:
            event_type = str(event_item.get("event_type") or "")
            age_s = max(0.0, current_ts - float(event_item.get("created_at") or 0))
            if event_type == "priority_milestone":
                invalid_reason = _priority_milestone_invalid_reason(event_item, current_ts)
                read_grace = min(
                    PRIORITY_MILESTONE_READSTATE_GRACE_SECONDS,
                    float(self._config.push_settle_seconds),
                )
                if invalid_reason == "already_read" and age_s < read_grace:
                    settling_events.append(event_item)
                    continue
                if invalid_reason is not None:
                    expired_ids.append(str(event_item["event_id"]))
                    continue
            if not is_event_still_valid(
                event_item, current_ts, self._config, store=self._store
            ):
                expired_ids.append(str(event_item["event_id"]))
                continue
            severity = str(event_item.get("severity") or "P2")
            # 夜间静默窗口推迟全部 P2 提醒（滞留、高优进展、TODO、消退确认），绝不影响 P0/P1 告警
            if (
                severity == "P2"
                or event_type
                in (
                    "unread_stale",
                    "read_idle",
                    "priority_milestone",
                    "priority_todo",
                    "priority_fadeout",
                )
            ) and in_quiet_hours:
                quiet_deferred_events.append(event_item)
                continue
            # P0 硬异常、滞留提醒以及已通过扫描/消抖门禁的高优 TODO/消退确认立即推送；
            # 其余 P1/P2（含高优回合完成 priority_milestone）需度过 30s 稳定观察窗口
            if (
                severity != "P0"
                and event_type
                not in ("unread_stale", "read_idle", "priority_todo", "priority_fadeout")
                and age_s < self._config.push_settle_seconds
            ):
                settling_events.append(event_item)
                continue
            if event_type == "priority_todo":
                # 仅保留当前仍处于 proposed 状态的待办，防止推送前已被处理/自动销项的旧待办出现在卡片上
                payload_copy = dict(event_item.get("payload") or {})
                live_todos: list[dict[str, Any]] = []
                for todo_entry in payload_copy.get("todos") or []:
                    tid = str(todo_entry.get("todo_id") or "")
                    live_row = self._store.get_priority_todo(tid) if tid else None
                    if live_row is None or live_row.get("state") != "proposed":
                        continue
                    src_sess = self._store.get_session(str(live_row["source_thread_id"]))
                    if is_todo_source_active_or_stale(
                        src_sess,
                        source_turn_id=live_row.get("source_turn_id"),
                    ):
                        continue
                    src_title = (
                        (src_sess.get("display_title") or src_sess.get("name"))
                        if src_sess
                        else str(todo_entry.get("source_title") or live_row["source_thread_id"][:8])
                    )
                    live_todos.append(
                        {
                            **todo_entry,
                            "title": live_row["title"],
                            "action_prompt": live_row["action_prompt"],
                            "evidence": live_row["evidence"],
                            "source_title": str(src_title),
                        }
                    )
                if not live_todos:
                    expired_ids.append(str(event_item["event_id"]))
                    continue
                payload_copy["todos"] = live_todos
                payload_copy["todo_ids"] = [t["todo_id"] for t in live_todos]
                payload_copy["detail"] = f"发现 {len(live_todos)} 条可能待办，待确认是否执行"
                event_item = {**event_item, "payload": payload_copy}
            if len(ready_events) < self._config.push_batch_max_events:
                ready_events.append(event_item)

        if expired_ids:
            self._store.mark_events_expired(expired_ids)

        if not ready_events:
            if settling_events:
                return {
                    "action": "deferred",
                    "reason": "settling",
                    "settling_count": len(settling_events),
                    "expired_count": len(expired_ids),
                    "pushed_count": 0,
                }
            if quiet_deferred_events:
                return {
                    "action": "deferred",
                    "reason": "quiet_hours",
                    "quiet_deferred_count": len(quiet_deferred_events),
                    "expired_count": len(expired_ids),
                    "pushed_count": 0,
                }
            return {
                "action": "noop",
                "reason": "all_events_expired",
                "expired_count": len(expired_ids),
                "pushed_count": 0,
            }

        pending = ready_events
        has_p0 = any(item.get("severity") == "P0" for item in pending)
        router_state = self._router_manager.inspect_bound_router()
        healed_info: Optional[dict[str, Any]] = None

        if not router_state["exists"]:
            reason = str(router_state.get("reason") or "unbound")
            # 仅当此前已初始化绑定过且被删除/归档，且当前包含 P0 硬异常时触发后台自动重建；
            # 若用户从未运行过 init-router（unbound），则不擅自往侧边栏创建会话。
            if (
                reason in ("deleted", "archived")
                and has_p0
                and allow_auto_heal
                and self._config.auto_heal_router_on_p0
            ):
                LOGGER.warning(
                    "检测到 Router 会话已 %s 且存在 P0 硬异常，自动重建并重新绑定 Router 会话",
                    reason,
                )
                healed_info = self._router_manager.ensure_router_session(
                    force_recreate=True
                )
                router_tid = healed_info["thread_id"]
                router_status = "idle"
            else:
                return {
                    "action": "deferred" if reason != "unbound" else "skipped",
                    "reason": f"router_{reason}",
                    "pending_count": len(pending),
                    "pushed_count": 0,
                }
        else:
            if not router_state["is_idle"]:
                return {
                    "action": "deferred",
                    "reason": "router_busy",
                    "router_thread_id": router_state["thread_id"],
                    "pending_count": len(pending),
                    "pushed_count": 0,
                }
            router_tid = router_state["thread_id"]
            router_status = router_state["status"]

        # 若 Router 会话当前尚未加载进内存，先 resume 再 turn/start（保证跨重启仍可推送）
        if router_status == "notLoaded":
            resumed = self._router_manager.ensure_router_loaded(
                router_tid, attach_mcp=False
            )
            if not resumed:
                return {
                    "action": "deferred",
                    "reason": "router_resume_failed",
                    "pushed_count": 0,
                }

        effective_host_id = resolve_thread_link_host_id(self._config, self._store)
        raw_created = router_state.get("created_at") if router_state.get("exists") else None
        router_created_at: Optional[float] = None
        if raw_created is not None:
            try:
                router_created_at = float(raw_created)
            except (TypeError, ValueError):
                router_created_at = None
        card_info: Optional[dict[str, str]] = None
        card_references: list[str] = []
        card_paths: list[str] = []
        if self._config.enable_interactive_cards:
            todo_events = [
                ev for ev in pending if ev.get("event_type") == "priority_todo"
            ]
            regular_events = [
                ev for ev in pending if ev.get("event_type") != "priority_todo"
            ]
            if regular_events:
                try:
                    reg_card = write_notification_card(
                        regular_events,
                        config=self._config,
                        store=self._store,
                        router_thread_id=router_tid,
                        router_created_at=router_created_at,
                        host_id=effective_host_id,
                    )
                    if reg_card is not None:
                        card_references.append(reg_card["card_reference"])
                        card_paths.append(reg_card["card_path"])
                except Exception as exc:
                    LOGGER.warning("生成主动推送交互卡片失败，自动降级纯文本推送: %s", exc)
            for todo_ev in todo_events:
                try:
                    t_payload = todo_ev.get("payload") or {}
                    t_card = write_priority_todo_card(
                        focus_id=str(t_payload.get("focus_id") or ""),
                        focus_name=str(
                            t_payload.get("focus_name") or todo_ev.get("display_title") or ""
                        ),
                        todos=list(t_payload.get("todos") or []),
                        config=self._config,
                        store=self._store,
                        router_thread_id=router_tid,
                        router_created_at=router_created_at,
                        host_id=effective_host_id,
                    )
                    if t_card is not None:
                        card_references.append(t_card["card_reference"])
                        card_paths.append(t_card["card_path"])
                except Exception as exc:
                    LOGGER.warning("生成高优 TODO 交互卡片失败，自动降级纯文本推送: %s", exc)
            if card_references:
                card_info = {
                    "card_path": card_paths[0],
                    "card_reference": card_references[0],
                }

        # 优先经 UI 不可见的 thread/inject_items 下发精确深链与交互卡片引用，既保持灰色气泡整洁又压制轻量模型历史惯性
        link_injection_mode = "developer_inject"
        try:
            self._client.request(
                "thread/inject_items",
                {
                    "threadId": router_tid,
                    "items": [
                        {
                            "type": "message",
                            "role": "developer",
                            "content": [
                                {
                                    "type": "input_text",
                                    "text": format_push_developer_context(
                                        pending,
                                        host_id=effective_host_id,
                                        card_references=card_references or None,
                                    ),
                                }
                            ],
                        }
                    ],
                },
                timeout=15.0,
            )
            push_line = format_push_user_line(
                pending,
                include_links=False,
                strip_next_step=card_info is not None,
            )
        except RpcError as exc:
            LOGGER.warning("推送前注入 developer 深链上下文失败，降级写入触发语: %s", exc)
            link_injection_mode = "user_line_fallback"
            card_info = None
            card_references = []
            card_paths = []
            push_line = format_push_user_line(
                pending, host_id=effective_host_id, include_links=True
            )
        turn_params: dict[str, Any] = {
            "threadId": router_tid,
            "turnTrigger": "router_proactive_push",
            "input": [{"type": "text", "text": push_line, "text_elements": []}],
            "effort": self._config.push_effort,
        }
        disabled_plugins = collect_disabled_plugin_ids(self._client)
        if disabled_plugins:
            turn_params["disabledPluginIds"] = disabled_plugins
        try:
            turn_resp = self._client.request(
                "turn/start",
                turn_params,
                timeout=20.0,
            )
        except RpcError as exc:
            LOGGER.warning("向 Router 会话发起主动推送 turn/start 失败: %s", exc)
            return {
                "action": "error",
                "reason": "turn_start_failed",
                "error": str(exc),
                "pushed_count": 0,
            }

        push_turn_id = str((turn_resp or {}).get("turn", {}).get("id") or "")
        event_ids = [str(item["event_id"]) for item in pending]
        pushed_count = self._store.mark_events_pushed(
            event_ids, push_turn_id=push_turn_id or None
        )
        result: dict[str, Any] = {
            "action": "pushed",
            "router_thread_id": router_tid,
            "push_turn_id": push_turn_id,
            "pushed_count": pushed_count,
            "expired_count": len(expired_ids),
            "event_ids": event_ids,
            "push_line": push_line,
            "link_injection_mode": link_injection_mode,
        }
        if card_info is not None:
            result["card_path"] = card_info["card_path"]
            result["card_reference"] = card_info["card_reference"]
            result["card_paths"] = card_paths
            result["card_references"] = card_references
        if healed_info is not None:
            result["healed_router"] = healed_info
        return result
