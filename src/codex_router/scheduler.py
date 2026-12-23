"""通用定时（scheduled）与延迟（delayed）任务调度引擎（v1.5）。

设计原则（默认零任务，完全由用户在 Router 会话按需创建与管理）：
1. 统一在 Router Session 内通过 `turn/start(turnTrigger="router_scheduled_task")` 执行：
   与方案 2A 异常推送（禁止调用工具）区分，定时任务回合允许 Router 自由调用 `codex_router`
   的 MCP 工具采集最新态势、检查详情或管理告警；若任务涉及跨会话写派发，仍受原有用户确认门禁保护。
2. 槽位幂等去重与停机合并：每个触发槽位生成唯一 `slot_key = sched:<schedule_id>:<due_epoch>`
   （手动触发为 `sched:<schedule_id>:manual:<epoch>`）；进程停机/休眠错过多个周期时，
   仅折叠合并为最新一个槽位并将 `next_run_at` 推进至严格未来，绝不雪崩补发。
3. 不打断用户与免 token 条件过滤：Router 正忙（`active`）时仅推迟保留 `pending_slot_key`，
   等待 `thread/status/changed(idle)` 广播立即唤醒执行；开启 `only_if_active=True` 且全机无
   运行中顶层会话及未处理 P0/P1 告警时，零 LLM 成本静默跳过（手动 `trigger_now` 不受此限制）。
4. 失败有界重试：临时 `turn/start` 或加载失败在同一 `slot_key` 下按配置退避（默认 +30s/+120s/+300s）
   最多重试 3 次，耗尽后记为 `failed` 并记录 `last_error`，绝不无限自旋阻塞后续槽位。
"""

from __future__ import annotations

import logging
import math
import re
import time
from datetime import datetime, timedelta
from typing import Any, Optional

from codex_router.app_server import RpcError
from codex_router.config import RouterConfig
from codex_router.extractor import truncate_text
from codex_router.router_session import (
    RouterSessionManager,
    collect_disabled_plugin_ids,
)
from codex_router.store import RouterStore

LOGGER = logging.getLogger(__name__)

VALID_WEEKDAYS: tuple[str, ...] = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
WEEKDAY_ZH_LABELS: dict[str, str] = {
    "MO": "周一",
    "TU": "周二",
    "WE": "周三",
    "TH": "周四",
    "FR": "周五",
    "SA": "周六",
    "SU": "周日",
}
_WEEKDAY_ALIASES: dict[str, str] = {
    "MO": "MO",
    "MON": "MO",
    "MONDAY": "MO",
    "TU": "TU",
    "TUE": "TU",
    "TUESDAY": "TU",
    "WE": "WE",
    "WED": "WE",
    "WEDNESDAY": "WE",
    "TH": "TH",
    "THU": "TH",
    "THURSDAY": "TH",
    "FR": "FR",
    "FRI": "FR",
    "FRIDAY": "FR",
    "SA": "SA",
    "SAT": "SA",
    "SATURDAY": "SA",
    "SU": "SU",
    "SUN": "SU",
    "SUNDAY": "SU",
}
_DAILY_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_TIME_ONLY_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?$")


def parse_daily_time(raw: str) -> tuple[int, int]:
    """解析本地 HH:MM 每日触发时间并返回 (hour, minute)。"""
    cleaned = str(raw or "").strip()
    match = _DAILY_TIME_RE.match(cleaned)
    if not match:
        raise ValueError(f"daily_time 必须为 24 小时制 HH:MM（如 09:30），收到: {raw!r}")
    return int(match.group(1)), int(match.group(2))


def normalize_weekdays(raw_weekdays: Optional[Any]) -> list[str]:
    """校验并去重排序星期缩写列表（规范为 MO..SU；空列表表示每天）。"""
    if raw_weekdays is None:
        return []
    if not isinstance(raw_weekdays, (list, tuple)):
        raise ValueError("weekdays 必须是字符串数组，例如 ['MO', 'TU', 'WE', 'TH', 'FR']")
    selected: set[str] = set()
    for item in raw_weekdays:
        key = str(item or "").strip().upper()
        mapped = _WEEKDAY_ALIASES.get(key)
        if not mapped:
            raise ValueError(
                f"不支持的 weekday 值: {item!r}，仅支持 {', '.join(VALID_WEEKDAYS)}"
            )
        selected.add(mapped)
    return [day for day in VALID_WEEKDAYS if day in selected]


def parse_run_at(raw: Any, *, now_ts: Optional[float] = None) -> int:
    """解析一次性任务的绝对触发时间，支持本地时间字符串、ISO 8601、Unix 时间戳或当日/次日 HH:MM。"""
    if isinstance(raw, bool) or raw is None:
        raise ValueError("run_at 不能为空或布尔值")
    current_ts = time.time() if now_ts is None else float(now_ts)

    if isinstance(raw, (int, float)):
        ts_val = int(round(float(raw)))
        if ts_val <= 0:
            raise ValueError(f"run_at 时间戳必须为正数: {raw!r}")
        return ts_val

    text = str(raw).strip()
    if not text:
        raise ValueError("run_at 不能为空字符串")

    # 纯数字字符串按 Unix 秒级时间戳处理
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        ts_val = int(round(float(text)))
        if ts_val <= 0:
            raise ValueError(f"run_at 时间戳必须为正数: {raw!r}")
        return ts_val

    local_now = datetime.fromtimestamp(current_ts).astimezone()

    # 兼容仅传本地 HH:MM[:SS]（无 shell 的 Router 会话无需查日期即可安排今天/明天某刻）
    time_match = _TIME_ONLY_RE.match(text)
    if time_match:
        hour = int(time_match.group(1))
        minute = int(time_match.group(2))
        second = int(time_match.group(3) or 0)
        cand_naive = datetime(
            local_now.year, local_now.month, local_now.day, hour, minute, second
        )
        cand_ts = cand_naive.astimezone().timestamp()
        if cand_ts <= current_ts:
            cand_naive = cand_naive + timedelta(days=1)
            cand_ts = cand_naive.astimezone().timestamp()
        return int(round(cand_ts))

    iso_text = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        parsed = datetime.fromisoformat(iso_text)
    except ValueError as exc:
        raise ValueError(
            "run_at 格式无效，请使用 'YYYY-MM-DD HH:MM[:SS]'、ISO 8601、'HH:MM' 或 Unix 时间戳"
        ) from exc

    if parsed.tzinfo is None:
        # 未带时区偏移时按本机本地时区解释
        parsed = parsed.astimezone()
    return int(round(parsed.timestamp()))


def format_local_time(ts: Optional[float]) -> Optional[str]:
    """将 Unix 时间戳格式化为带本地时区偏移的可读时间字符串。"""
    if ts is None:
        return None
    return datetime.fromtimestamp(float(ts)).astimezone().isoformat(
        sep=" ", timespec="seconds"
    )


def _local_aligned_interval_next(now_ts: float, interval_minutes: int) -> float:
    """计算严格晚于 now_ts 的下一个本地时钟对齐周期槽位（例如 :00 / :30）。"""
    interval_sec = max(60, int(interval_minutes) * 60)
    local_dt = datetime.fromtimestamp(now_ts).astimezone()
    day_start = local_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    elapsed = (local_dt - day_start).total_seconds()
    next_slot_idx = int(math.floor(elapsed / interval_sec)) + 1
    next_dt = day_start + timedelta(seconds=next_slot_idx * interval_sec)
    return float(int(round(next_dt.timestamp())))


def _next_daily_after(
    now_ts: float,
    daily_time: str,
    weekdays: Optional[list[str]] = None,
) -> float:
    """计算严格晚于 now_ts 的下一次每日/按星期触发时间戳。"""
    hour, minute = parse_daily_time(daily_time)
    allowed = set(normalize_weekdays(weekdays))
    local_now = datetime.fromtimestamp(now_ts).astimezone()
    for day_offset in range(0, 8):
        cand_date = (local_now + timedelta(days=day_offset)).date()
        if allowed and VALID_WEEKDAYS[cand_date.weekday()] not in allowed:
            continue
        cand_dt = datetime(
            cand_date.year, cand_date.month, cand_date.day, hour, minute, 0
        ).astimezone()
        cand_ts = float(int(round(cand_dt.timestamp())))
        if cand_ts > now_ts:
            return cand_ts
    raise ValueError("无法计算下一次 daily 触发时间，请检查 daily_time 与 weekdays")


def _latest_daily_at_or_before(
    now_ts: float,
    daily_time: str,
    weekdays: Optional[list[str]] = None,
) -> Optional[float]:
    """向前回溯查找不晚于 now_ts 的最近一个 daily 触发槽位，用于停机错过周期折叠。"""
    hour, minute = parse_daily_time(daily_time)
    allowed = set(normalize_weekdays(weekdays))
    local_now = datetime.fromtimestamp(now_ts).astimezone()
    for day_offset in range(0, 8):
        cand_date = (local_now - timedelta(days=day_offset)).date()
        if allowed and VALID_WEEKDAYS[cand_date.weekday()] not in allowed:
            continue
        cand_dt = datetime(
            cand_date.year, cand_date.month, cand_date.day, hour, minute, 0
        ).astimezone()
        cand_ts = float(int(round(cand_dt.timestamp())))
        if cand_ts <= now_ts:
            return cand_ts
    return None


def compute_initial_next_run_at(
    *,
    schedule_kind: str,
    now_ts: float,
    delay_minutes: Optional[float] = None,
    run_at: Optional[int] = None,
    interval_minutes: Optional[int] = None,
    align_to_clock: bool = False,
    daily_time: Optional[str] = None,
    weekdays: Optional[list[str]] = None,
) -> tuple[float, Optional[int]]:
    """校验调度参数并计算首次（或恢复后的）严格未来触发时间，返回 (next_run_at, resolved_run_at)。"""
    if schedule_kind == "once":
        if delay_minutes is not None and run_at is not None:
            raise ValueError("once 任务不能同时指定 delay_minutes 与 run_at")
        if delay_minutes is not None:
            if isinstance(delay_minutes, bool) or float(delay_minutes) < 0.1:
                raise ValueError("delay_minutes 必须为 >= 0.1 的数值（最少 6 秒）")
            target = int(round(now_ts + float(delay_minutes) * 60.0))
            if target <= int(now_ts):
                target = int(now_ts) + 1
            return float(target), target
        if run_at is not None:
            if float(run_at) <= now_ts:
                raise ValueError("run_at 必须是晚于当前时间的未来时刻")
            return float(int(run_at)), int(run_at)
        raise ValueError("once 任务必须提供 delay_minutes 或 run_at")

    if schedule_kind == "interval":
        if interval_minutes is None or isinstance(interval_minutes, bool):
            raise ValueError("interval 任务必须提供正整数 interval_minutes")
        mins = int(interval_minutes)
        if mins < 1:
            raise ValueError("interval_minutes 必须 >= 1")
        if align_to_clock:
            return _local_aligned_interval_next(now_ts, mins), None
        return float(int(round(now_ts)) + mins * 60), None

    if schedule_kind == "daily":
        if not daily_time:
            raise ValueError("daily 任务必须提供 HH:MM 格式的 daily_time")
        return _next_daily_after(now_ts, daily_time, weekdays), None

    raise ValueError(f"不支持的 schedule_kind: {schedule_kind!r}")


def compute_due_and_next_slot(
    schedule: dict[str, Any],
    now_ts: float,
) -> tuple[Optional[float], Optional[float]]:
    """评估单条任务是否已到期；若停机错过多个周期，折叠返回 (最新到期槽位, 严格未来的下次槽位)。"""
    raw_next = schedule.get("next_run_at")
    if raw_next is None:
        return None, None
    prev_next = float(raw_next)
    if now_ts < prev_next:
        return None, prev_next

    kind = str(schedule.get("schedule_kind") or "")
    if kind == "once":
        return prev_next, None

    if kind == "interval":
        mins = max(1, int(schedule.get("interval_minutes") or 60))
        interval_sec = mins * 60
        if schedule.get("align_to_clock"):
            next_future = _local_aligned_interval_next(now_ts, mins)
            latest_aligned = next_future - interval_sec
            due_at = latest_aligned if latest_aligned >= prev_next else prev_next
            return float(int(round(due_at))), next_future
        steps = int((now_ts - prev_next) // interval_sec)
        due_at = prev_next + steps * interval_sec
        return float(int(round(due_at))), float(int(round(due_at + interval_sec)))

    if kind == "daily":
        daily_time = str(schedule.get("daily_time") or "09:00")
        weekdays = list(schedule.get("weekdays") or [])
        next_future = _next_daily_after(now_ts, daily_time, weekdays)
        latest_due = _latest_daily_at_or_before(now_ts, daily_time, weekdays)
        due_at = (
            latest_due
            if latest_due is not None and latest_due >= prev_next
            else prev_next
        )
        return float(int(round(due_at))), next_future

    return prev_next, None


def describe_schedule(schedule: dict[str, Any]) -> str:
    """把定时任务的触发规则渲染为简洁易懂的中文短句。"""
    kind = str(schedule.get("schedule_kind") or "")
    if kind == "once":
        target_ts = schedule.get("run_at") or schedule.get("next_run_at")
        return f"一次性 · {format_local_time(target_ts) or '待定'}"
    if kind == "interval":
        mins = int(schedule.get("interval_minutes") or 60)
        if mins % 60 == 0 and mins >= 60:
            unit_desc = f"每 {mins // 60} 小时"
        else:
            unit_desc = f"每 {mins} 分钟"
        suffix = "（时钟对齐）" if schedule.get("align_to_clock") else ""
        return f"{unit_desc}{suffix}"
    if kind == "daily":
        daily_time = str(schedule.get("daily_time") or "09:00")
        weekdays = list(schedule.get("weekdays") or [])
        if not weekdays or len(weekdays) == 7:
            day_desc = "每天"
        elif weekdays == ["MO", "TU", "WE", "TH", "FR"]:
            day_desc = "工作日（周一至周五）"
        else:
            day_desc = "、".join(WEEKDAY_ZH_LABELS.get(d, d) for d in weekdays)
        return f"{day_desc} {daily_time}"
    return kind


def format_schedule_user_line(
    schedule: dict[str, Any],
    *,
    include_full_prompt: bool = False,
) -> str:
    """构造写入 Router 会话的定时任务单行触发语（视觉紧凑，避免刷屏）。"""
    name = truncate_text(str(schedule.get("name") or schedule["schedule_id"]), 28)
    prompt = str(schedule.get("prompt") or "").strip()
    if include_full_prompt:
        body = truncate_text(prompt, 1200)
    else:
        body = truncate_text(prompt, 120)
    return f"⏰ [Router 定时任务 · {name}] {body}"


def format_schedule_developer_context(
    schedule: dict[str, Any],
    *,
    slot_key: str,
    now_ts: float,
    is_manual: bool = False,
) -> str:
    """构造 UI 不可见的 developer 上下文，授权 Router 本回合可调用 MCP 工具并交代完整任务指令。"""
    trigger_label = "手动立即触发（trigger_now）" if is_manual else "到期自动触发"
    lines = [
        "【本回合为 Router 定时/延迟任务自动触发（允许并鼓励按需调用 codex_router MCP 工具）】",
        "即将收到一条 `⏰ [Router 定时任务 · ...]` 触发消息。与 `🔔 [Router 推送` 不同：",
        "1. 本回合**可以自由调用** `sessions_list` / `session_detail` / `alerts_control` / `schedules_control` 等只读或管理类 MCP 工具以获取实时数据并完成任务；",
        "2. 严禁回复“收到/好的，我开始处理”等空话，请直接执行并向用户输出结构清晰的结果卡片；",
        "3. 回复中凡提及任意受管会话，必须原样使用工具返回的完整 `thread_url` 渲染为可点击 Markdown 链接 `[会话标题](thread_url)` (`短ID`)；",
        "4. 若任务指令涉及向其他业务会话派发写操作或新建会话，仍须先检查最新状态并遵循既有一键确认门禁，不得在无人值守时绕过确认静默改动业务会话。",
        "",
        f"- 任务 ID：`{schedule['schedule_id']}`",
        f"- 任务名称：{schedule['name']}",
        f"- 调度规则：{describe_schedule(schedule)}",
        f"- 触发方式：{trigger_label}（当前本地时间 {format_local_time(now_ts)}，槽位 `{slot_key}`）",
        f"- 完整执行指令：{schedule['prompt']}",
    ]
    return "\n".join(lines)


class TaskScheduler:
    """消费 SQLite `scheduled_tasks`，在 Router 会话空闲时触发到期或手动排队的定时/延迟任务。"""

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

    def _handle_transient_failure(
        self,
        schedule: dict[str, Any],
        slot_key: str,
        *,
        error_text: str,
        now_ts: float,
    ) -> bool:
        """对可重试的瞬时发送失败应用有界退避重试；超过上限则标为 failed 并返回 True。"""
        backoffs = self._config.schedule_retry_backoffs
        retries_done = int(schedule.get("retry_count") or 0)
        if retries_done < len(backoffs):
            delay_s = float(backoffs[retries_done])
            self._store.update_schedule(
                schedule["schedule_id"],
                now_ts=now_ts,
                retry_count=retries_done + 1,
                next_retry_at=now_ts + delay_s,
                last_status="retry_scheduled",
                last_error=truncate_text(error_text, 240),
            )
            return False

        # 重试次数耗尽：放弃该槽位，避免永久卡死或覆盖后续周期
        fields: dict[str, Any] = {
            "pending_slot_key": None,
            "pending_due_at": None,
            "retry_count": 0,
            "next_retry_at": None,
            "last_slot_key": slot_key,
            "last_run_at": int(now_ts),
            "last_status": "failed",
            "last_error": truncate_text(error_text, 240),
        }
        if schedule.get("schedule_kind") == "once" and schedule.get("next_run_at") is None:
            fields["state"] = "completed"
            fields["enabled"] = False
        self._store.update_schedule(schedule["schedule_id"], now_ts=now_ts, **fields)
        return True

    def process_due_schedules(
        self,
        *,
        now_ts: Optional[float] = None,
        allow_dispatch: bool = True,
    ) -> dict[str, Any]:
        """推进到期槽位（停机自动折叠合并）并在 Router 空闲时至多触发 1 条定时任务回合。"""
        current_ts = time.time() if now_ts is None else float(now_ts)
        runnable = self._store.list_runnable_schedules()
        if not runnable:
            return {
                "action": "noop",
                "triggered_count": 0,
                "skipped_idle_count": 0,
                "deferred_count": 0,
                "failed_count": 0,
                "triggered": [],
            }

        # 第一阶段：推进所有已到期任务的 next_run_at，并把错过的多个周期折叠为最新单一槽位
        for sched in runnable:
            due_at, next_future = compute_due_and_next_slot(sched, current_ts)
            if due_at is None:
                continue
            slot_key = f"sched:{sched['schedule_id']}:{int(due_at)}"
            if (
                slot_key == sched.get("last_slot_key")
                or slot_key == sched.get("pending_slot_key")
            ):
                if next_future != sched.get("next_run_at"):
                    self._store.update_schedule(
                        sched["schedule_id"],
                        now_ts=current_ts,
                        next_run_at=next_future,
                    )
                continue
            # 新槽位到来时直接覆盖尚未发出的旧推迟槽位，确保积压不会叠加成重复多发
            self._store.update_schedule(
                sched["schedule_id"],
                now_ts=current_ts,
                next_run_at=next_future,
                pending_slot_key=slot_key,
                pending_due_at=due_at,
                retry_count=0,
                next_retry_at=None,
            )

        # 第二阶段：消费处于就绪态的 pending_slot_key（本轮至多发起 1 次 Router turn/start）
        pending_list = [
            item
            for item in self._store.list_runnable_schedules()
            if item.get("pending_slot_key")
        ]
        if not pending_list:
            return {
                "action": "noop",
                "triggered_count": 0,
                "skipped_idle_count": 0,
                "deferred_count": 0,
                "failed_count": 0,
                "triggered": [],
            }

        bound_router_tid = self._store.get_meta("router_thread_id")
        active_snapshot: Optional[dict[str, Any]] = None
        router_state: Optional[dict[str, Any]] = None
        dispatched_this_cycle = not allow_dispatch

        triggered_count = 0
        skipped_idle_count = 0
        deferred_count = 0
        failed_count = 0
        triggered_items: list[dict[str, Any]] = []

        for sched in pending_list:
            slot_key = str(sched["pending_slot_key"])
            next_retry_at = sched.get("next_retry_at")
            if next_retry_at is not None and current_ts < float(next_retry_at):
                continue

            # 幂等兜底：若槽位已在 last_slot_key 中，直接清理不再重复触发
            if slot_key == sched.get("last_slot_key"):
                clear_fields: dict[str, Any] = {
                    "pending_slot_key": None,
                    "pending_due_at": None,
                    "retry_count": 0,
                    "next_retry_at": None,
                }
                if sched.get("schedule_kind") == "once" and sched.get("next_run_at") is None:
                    clear_fields["state"] = "completed"
                    clear_fields["enabled"] = False
                self._store.update_schedule(
                    sched["schedule_id"], now_ts=current_ts, **clear_fields
                )
                continue

            is_manual = ":manual:" in slot_key
            if sched.get("only_if_active") and not is_manual:
                if active_snapshot is None:
                    active_snapshot = self._store.has_active_work_or_open_alerts(
                        exclude_thread_id=bound_router_tid
                    )
                if not active_snapshot["has_active"]:
                    skip_fields: dict[str, Any] = {
                        "pending_slot_key": None,
                        "pending_due_at": None,
                        "retry_count": 0,
                        "next_retry_at": None,
                        "last_slot_key": slot_key,
                        "last_run_at": int(current_ts),
                        "last_status": "skipped_idle",
                        "last_error": None,
                    }
                    if (
                        sched.get("schedule_kind") == "once"
                        and sched.get("next_run_at") is None
                    ):
                        skip_fields["state"] = "completed"
                        skip_fields["enabled"] = False
                    self._store.update_schedule(
                        sched["schedule_id"], now_ts=current_ts, **skip_fields
                    )
                    skipped_idle_count += 1
                    continue

            if dispatched_this_cycle:
                self._store.update_schedule(
                    sched["schedule_id"],
                    now_ts=current_ts,
                    last_status="deferred_busy",
                )
                deferred_count += 1
                continue

            if router_state is None:
                router_state = self._router_manager.inspect_bound_router()

            if not router_state["exists"]:
                # 定时任务不擅自重建被删除/归档或未初始化的 Router 会话，记为失败供排查
                reason = str(router_state.get("reason") or "unbound")
                fail_fields: dict[str, Any] = {
                    "pending_slot_key": None,
                    "pending_due_at": None,
                    "retry_count": 0,
                    "next_retry_at": None,
                    "last_slot_key": slot_key,
                    "last_run_at": int(current_ts),
                    "last_status": "failed",
                    "last_error": f"router_{reason}",
                }
                if (
                    sched.get("schedule_kind") == "once"
                    and sched.get("next_run_at") is None
                ):
                    fail_fields["state"] = "completed"
                    fail_fields["enabled"] = False
                self._store.update_schedule(
                    sched["schedule_id"], now_ts=current_ts, **fail_fields
                )
                failed_count += 1
                continue

            if not router_state["is_idle"]:
                self._store.update_schedule(
                    sched["schedule_id"],
                    now_ts=current_ts,
                    last_status="deferred_busy",
                )
                deferred_count += 1
                continue

            router_tid = str(router_state["thread_id"])
            if router_state.get("status") == "notLoaded":
                resumed = self._router_manager.ensure_router_loaded(
                    router_tid, attach_mcp=False
                )
                if not resumed:
                    if self._handle_transient_failure(
                        sched,
                        slot_key,
                        error_text="router_resume_failed",
                        now_ts=current_ts,
                    ):
                        failed_count += 1
                    continue
                router_state["status"] = "idle"

            injection_mode = "developer_inject"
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
                                        "text": format_schedule_developer_context(
                                            sched,
                                            slot_key=slot_key,
                                            now_ts=current_ts,
                                            is_manual=is_manual,
                                        ),
                                    }
                                ],
                            }
                        ],
                    },
                    timeout=15.0,
                )
                user_line = format_schedule_user_line(sched, include_full_prompt=False)
            except RpcError as exc:
                LOGGER.warning("定时任务注入 developer 上下文失败，降级写入触发语: %s", exc)
                injection_mode = "user_line_fallback"
                user_line = format_schedule_user_line(sched, include_full_prompt=True)

            turn_params: dict[str, Any] = {
                "threadId": router_tid,
                "turnTrigger": "router_scheduled_task",
                "input": [{"type": "text", "text": user_line, "text_elements": []}],
                "effort": self._config.router_default_effort,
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
                LOGGER.warning(
                    "定时任务 %s 发起 turn/start 失败: %s", sched["schedule_id"], exc
                )
                if self._handle_transient_failure(
                    sched, slot_key, error_text=str(exc), now_ts=current_ts
                ):
                    failed_count += 1
                continue

            turn_id = str((turn_resp or {}).get("turn", {}).get("id") or "")
            done_fields: dict[str, Any] = {
                "pending_slot_key": None,
                "pending_due_at": None,
                "retry_count": 0,
                "next_retry_at": None,
                "last_slot_key": slot_key,
                "last_run_at": int(current_ts),
                "last_turn_id": turn_id or None,
                "last_status": "triggered",
                "last_error": None,
                "run_count": int(sched.get("run_count") or 0) + 1,
            }
            if (
                sched.get("schedule_kind") == "once"
                and sched.get("next_run_at") is None
            ):
                done_fields["state"] = "completed"
                done_fields["enabled"] = False
            self._store.update_schedule(
                sched["schedule_id"], now_ts=current_ts, **done_fields
            )

            triggered_count += 1
            dispatched_this_cycle = True
            triggered_items.append(
                {
                    "schedule_id": sched["schedule_id"],
                    "name": sched["name"],
                    "slot_key": slot_key,
                    "turn_id": turn_id,
                    "injection_mode": injection_mode,
                }
            )

        action = "noop"
        if triggered_count > 0:
            action = "triggered"
        elif deferred_count > 0:
            action = "deferred"
        elif failed_count > 0:
            action = "failed"
        elif skipped_idle_count > 0:
            action = "skipped_idle"

        return {
            "action": action,
            "triggered_count": triggered_count,
            "skipped_idle_count": skipped_idle_count,
            "deferred_count": deferred_count,
            "failed_count": failed_count,
            "triggered": triggered_items,
        }
