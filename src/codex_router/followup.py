"""完成后滞留提醒引擎（v1.6+）：聚焦「已读未续」防遗忘跟进场景。

核心规则：
1. 未读会话（has_unread=True）不额外推送未读提醒，避免与 Codex 客户端自带的未读红点与通知重复；
   待用户点开阅读（has_unread 翻转为 False）后由状态库记录 read_at，自动进入已读未续计时。
2. 已读未续（read_idle）：用户已读（has_unread=False）且 Layer 2 摘要判定 followup_status=awaiting_user
   （同时排除标题含 HOLD/已完成 标记及人工屏蔽会话）后，超过首次阈值（默认 30 分钟）仍无新回合时提醒，
   同一完成回合最多提醒 5 次，后续按跨多天阶梯退避（默认 +2h/+6h/+24h/+48h，约 3.5 天）递减打扰频率。
3. 夜间静默窗口（默认本机 23:00–09:00）仅推迟 P2 滞留提醒，永不影响 P0/P1 异常告警。
"""

from __future__ import annotations

import time
from typing import Any, Optional

from codex_router.config import RouterConfig
from codex_router.extractor import truncate_text
from codex_router.store import RouterStore

# 标题中显式标识挂起或完结的常见标签（统一按小写子串匹配，避免对已收尾会话重复催办）
HOLD_OR_DONE_TITLE_MARKERS: tuple[str, ...] = (
    "【hold】",
    "[hold]",
    "【已完成】",
    "[已完成]",
    "【done】",
    "[done]",
    "【已结束】",
    "【归档】",
    "【暂缓】",
)


def title_indicates_hold_or_done(title: Optional[str]) -> bool:
    """判断会话标题是否已显式标记 HOLD 或已完成，命中时自动跳过已读未续催办。"""
    if not title:
        return False
    lowered = title.strip().lower()
    return any(marker in lowered for marker in HOLD_OR_DONE_TITLE_MARKERS)


def is_in_quiet_hours(
    now_ts: float, quiet_hours: Optional[tuple[int, int]]
) -> bool:
    """判断给定时间戳在本机时区是否处于静默窗口 [start_hour, end_hour) 内。"""
    if quiet_hours is None:
        return False
    start_hour, end_hour = int(quiet_hours[0]) % 24, int(quiet_hours[1]) % 24
    if start_hour == end_hour:
        return False
    local_hour = time.localtime(now_ts).tm_hour
    if start_hour < end_hour:
        return start_hour <= local_hour < end_hour
    # 跨午夜区间（例如 23:00 -> 次日 09:00）
    return local_hour >= start_hour or local_hour < end_hour


def next_read_idle_due_at(
    *,
    read_at: int,
    reminder_count: int,
    last_reminded_at: Optional[int],
    config: RouterConfig,
    is_high_priority: bool = False,
) -> Optional[float]:
    """计算下一次已读未续提醒的到期时间戳；超过上限时返回 None。

    第 1 次从 read_at 起算 read_idle_seconds；第 2~N 次从上次提醒时刻起算阶梯退避间隔，
    确保夜间静默结束后次日早上最多先发 1 条，不会在 09:00 瞬间连爆多条。
    """
    max_reminders = (
        config.high_priority_read_idle_max_reminders
        if is_high_priority
        else config.read_idle_max_reminders
    )
    if reminder_count >= max_reminders:
        return None
    first_delay = (
        config.high_priority_read_idle_seconds
        if is_high_priority
        else config.read_idle_seconds
    )
    if reminder_count <= 0:
        return float(read_at + first_delay)
    raw_backoffs = (
        config.high_priority_read_idle_repeat_backoffs
        if is_high_priority
        else config.read_idle_repeat_backoffs
    )
    backoffs = raw_backoffs or (3600,)
    idx = min(reminder_count - 1, len(backoffs) - 1)
    anchor_ts = last_reminded_at if last_reminded_at is not None else read_at
    return float(anchor_ts + int(backoffs[idx]))


def _format_elapsed_label(elapsed_seconds: float) -> str:
    """将滞留时长格式化为简洁中文展示（例如 15m、1h30m）。"""
    total_minutes = max(1, int(elapsed_seconds // 60))
    if total_minutes < 60:
        return f"{total_minutes} 分钟"
    hours, minutes = divmod(total_minutes, 60)
    if minutes == 0:
        return f"{hours} 小时"
    return f"{hours} 小时 {minutes} 分钟"


def evaluate_followup_reminders(
    store: RouterStore,
    config: RouterConfig,
    *,
    now_ts: Optional[float] = None,
    exclude_thread_id: Optional[str] = None,
    high_priority_map: Optional[dict[str, list[dict[str, Any]]]] = None,
) -> dict[str, Any]:
    """扫描已完成的非活跃顶层会话，为满足阈值的「已读未续」会话写入 P2 提醒事件。"""
    current_ts = time.time() if now_ts is None else float(now_ts)
    if not config.enable_followup_reminders:
        return {
            "events_created": 0,
            "unread_created": 0,
            "read_idle_created": 0,
            "skipped_reason": "disabled",
        }
    if is_in_quiet_hours(current_ts, config.followup_quiet_hours):
        return {
            "events_created": 0,
            "unread_created": 0,
            "read_idle_created": 0,
            "skipped_reason": "quiet_hours",
        }

    candidates = store.list_followup_candidates(exclude_thread_id=exclude_thread_id)
    resolved_priorities: dict[str, list[dict[str, Any]]] = {}
    if high_priority_map is not None:
        resolved_priorities = high_priority_map
    elif config.enable_priority_system:
        # 延迟导入避免 priority.py <-> followup.py 循环依赖
        from codex_router.priority import resolve_session_priorities

        active_focuses = store.list_priority_focuses(state="active")
        resolved_priorities = resolve_session_priorities(
            candidates, active_focuses, store=store
        )
    read_idle_created = 0

    for sess in candidates:
        thread_id = str(sess["thread_id"])
        muted_until = sess.get("muted_until")
        if muted_until is not None and int(muted_until) > current_ts:
            continue
        # 若该会话仍有未处理的 P0/P1 异常告警，优先处理告警而不叠加温和催办
        if sess.get("has_open_p0_p1"):
            continue

        followup = sess.get("followup") or {}
        completed_turn_id = str(followup.get("completed_turn_id") or "").strip()
        completed_at = followup.get("completed_at")
        if not completed_turn_id or completed_at is None:
            continue
        if followup.get("suppressed_forever"):
            continue
        if followup.get("suppressed_turn_id") == completed_turn_id:
            continue

        summary = sess.get("summary") or {}
        next_step_raw = str(summary.get("next_step") or "").strip()
        next_step = "" if next_step_raw in ("无", "-") else truncate_text(next_step_raw, 80)
        display_title = str(sess.get("display_title") or sess.get("name") or thread_id[:8])

        # 未读提醒已取消（与 Codex 原生未读提醒重复）；待用户已读后进入下方已读未续计时
        if sess.get("has_unread"):
            continue

        # 已读未续（has_unread=False）：仅对语义判定为 awaiting_user 且非 HOLD/已完成 的会话提醒
        if followup.get("status") != "awaiting_user":
            continue
        if title_indicates_hold_or_done(display_title) or title_indicates_hold_or_done(
            sess.get("name")
        ):
            continue
        read_at = followup.get("read_at")
        if read_at is None:
            continue

        matched_focuses = resolved_priorities.get(thread_id) or []
        is_high_priority = bool(matched_focuses)
        max_reminders = (
            config.high_priority_read_idle_max_reminders
            if is_high_priority
            else config.read_idle_max_reminders
        )
        count = int(followup.get("read_idle_reminder_count") or 0)
        due_at = next_read_idle_due_at(
            read_at=int(read_at),
            reminder_count=count,
            last_reminded_at=followup.get("read_idle_last_reminded_at"),
            config=config,
            is_high_priority=is_high_priority,
        )
        if due_at is None or current_ts < due_at:
            continue

        step_num = count + 1
        elapsed_s = max(60.0, current_ts - float(read_at))
        elapsed_label = _format_elapsed_label(elapsed_s)
        prefix = "[高优] " if is_high_priority else ""
        detail = (
            f"{prefix}已读 {elapsed_label}尚无下一步（第 {step_num}/{max_reminders} 次提醒）"
        )
        if next_step:
            detail += f"；待跟进：{next_step}"
        created = store.record_event_if_not_cooled_down(
            thread_id=thread_id,
            severity="P2",
            event_type="read_idle",
            dedup_key=f"{thread_id}:read_idle:{completed_turn_id}:{step_num}",
            payload={
                "short_id": thread_id[:8],
                "name": display_title,
                "detail": detail,
                "completed_turn_id": completed_turn_id,
                "next_step": next_step,
                "followup_status": "awaiting_user",
                "reminder_index": step_num,
                "max_reminders": max_reminders,
                "elapsed_minutes": max(1, int(elapsed_s // 60)),
                "is_high_priority": is_high_priority,
                "priority_focus_names": [str(f["name"]) for f in matched_focuses],
            },
            cooldown_seconds=None,
            now_ts=int(current_ts),
        )
        if created is not None:
            store.record_followup_reminder_emitted(
                thread_id,
                reminder_kind="read_idle",
                reminder_count=step_num,
                now_ts=int(current_ts),
            )
            read_idle_created += 1

    return {
        "events_created": read_idle_created,
        "unread_created": 0,
        "read_idle_created": read_idle_created,
        "skipped_reason": None,
    }
