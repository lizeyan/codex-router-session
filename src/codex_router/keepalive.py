"""Codex Desktop 离线/休眠期间的活跃会话保活与实时工具状态跟踪模块（v1.8）。

核心问题：
Codex Desktop 会向 app-server 注册 29 个客户端动态工具（namespace="codex_app"），最频繁的是
`codex_app.update_running_summary`。当 MacBook 休眠、SSH 断连、会话由 Router 分叉未在桌面打开，
或子代理继承了桌面动态工具（而 Desktop 从不订阅子代理）时，app-server 发出的 `item/tool/call`
ServerRequest 会无人响应，导致远程会话长时间卡死。

设计要点：
1. 零抢占共存：仅对处于 active 状态的顶层会话和子代理通过 `thread/resume(excludeTurns=True)`
   非侵入挂载；收到 `item/tool/call` 后先等待宽限期（顶层心跳 5s / 子代理心跳 1s / 其他桌面工具 15s）。
   桌面端在线时通常 20-70ms 即完成并广播 `item/completed`，本模块立即取消定时器不介入。
2. 离线正常放行：宽限期满桌面仍无响应，说明桌面端当前离线或无更新，由本模块统一返回语义诚实的
   `success: True` 响应（不返回失败错误码，避免模型误判工具故障并陷入重试），让远端任务继续推进。
3. 绝对安全边界：严格忽略所有人工审批、用户输入与交互确认请求（requestApproval /
   requestUserInput / mcpServer/elicitation/request），绝不代答。
4. 内存与生命周期：会话离开 active 后立即 `thread/unsubscribe` 释放引用（永不取消订阅 Router）；
   同步跟踪内存中的 `item/started` / `item/tool/call` / `item/completed`，为 `silent_hang`
   告警透出真实的卡滞工具名称。
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import json
import logging
import threading
import time
from typing import Any, Callable, Optional

from codex_router.app_server import RpcError
from codex_router.config import RouterConfig
from codex_router.extractor import truncate_text

LOGGER = logging.getLogger(__name__)

DESKTOP_TOOL_NAMESPACE = "codex_app"
HEARTBEAT_TOOL_NAME = "update_running_summary"

# 严格禁止任何自动代答的人工决策类 ServerRequest 方法集合
FORBIDDEN_SERVER_REQUEST_METHODS = frozenset(
    {
        "item/commandExecution/requestApproval",
        "item/fileChange/requestApproval",
        "item/tool/requestUserInput",
        "mcpServer/elicitation/request",
    }
)

# 仅跟踪具有明确执行生命周期的工具/动作类 ThreadItem，忽略纯文本消息与思考过程
_TRACKED_LIVE_ITEM_TYPES = frozenset(
    {
        "commandExecution",
        "mcpToolCall",
        "dynamicToolCall",
        "collabAgentToolCall",
        "webSearch",
        "fileChange",
        "imageGeneration",
        "sleep",
        "contextCompaction",
    }
)


@dataclass
class _PendingToolCall:
    """记录待宽限期仲裁的桌面动态工具调用上下文。"""

    call_id: str
    token: int
    request_id: Any
    thread_id: str
    turn_id: str
    bare_tool: str
    qualified_tool: str
    is_subagent: bool
    grace_seconds: float
    received_at: float
    response_payload: dict[str, Any]
    timer: Any


@dataclass
class _InFlightItem:
    """记录通过实时事件观测到的进行中工具/动作条目，补齐 thread/items/list 未落盘的在途视图。"""

    item_id: str
    thread_id: str
    turn_id: str
    item_type: str
    detail: str
    # 仅在服务端明确下发 startedAtMs 时记录真实启动时间；重放的 item/tool/call 保持 None 避免误刷新静默计时
    started_at: Optional[float]
    observed_at: float


def normalize_desktop_tool(
    namespace: Optional[str], tool: Optional[str]
) -> Optional[str]:
    """判断 item/tool/call 是否属于 Codex Desktop（codex_app）工具并返回归一化短名。"""
    raw_tool = str(tool or "").strip()
    if not raw_tool:
        return None
    raw_ns = str(namespace or "").strip()
    if raw_ns == DESKTOP_TOOL_NAMESPACE:
        return raw_tool.removeprefix(f"{DESKTOP_TOOL_NAMESPACE}.")
    if not raw_ns:
        if raw_tool.startswith(f"{DESKTOP_TOOL_NAMESPACE}."):
            return raw_tool.removeprefix(f"{DESKTOP_TOOL_NAMESPACE}.")
        if raw_tool == HEARTBEAT_TOOL_NAME:
            return HEARTBEAT_TOOL_NAME
    return None


def build_desktop_fallback_response(bare_tool: str) -> dict[str, Any]:
    """构造桌面端离线/无更新时的兜底 DynamicToolCallResponse（统一 success=True 避免模型误重试）。"""
    if bare_tool == HEARTBEAT_TOOL_NAME:
        text = "Running summary updated."
    elif bare_tool == "list_attachments":
        text = json.dumps(
            {
                "attachments": [],
                "desktopOffline": True,
                "note": "Codex Desktop client is currently offline/idle with no desktop attachment updates.",
            },
            ensure_ascii=False,
        )
    elif bare_tool == "read_thread_terminal":
        text = (
            "No app terminal session is attached or updated "
            "(Codex Desktop client is currently offline/asleep)."
        )
    elif bare_tool == "open_in_codex":
        text = json.dumps(
            {
                "status": "skipped",
                "reason": "Codex Desktop client is currently offline/asleep; no UI navigation update performed.",
            },
            ensure_ascii=False,
        )
    elif bare_tool in ("create_attachment", "attach_pull_request", "remove_attachment"):
        text = (
            f"Codex Desktop client is currently offline/asleep; no desktop attachment update "
            f"was applied for {DESKTOP_TOOL_NAMESPACE}.{bare_tool}. Continue the main task without retrying."
        )
    else:
        text = (
            f"Codex Desktop client is currently offline/asleep; no desktop update is available "
            f"for {DESKTOP_TOOL_NAMESPACE}.{bare_tool}. Continue the main task without waiting or retrying."
        )
    return {
        "success": True,
        "contentItems": [{"type": "inputText", "text": text}],
    }


def extract_item_summary(item_obj: dict[str, Any]) -> Optional[tuple[str, str]]:
    """从 ThreadItem 提取 (item_type, 易读工具摘要)，非工具类消息返回 None。"""
    item_type = str(item_obj.get("type") or "").strip()
    if item_type not in _TRACKED_LIVE_ITEM_TYPES:
        return None

    if item_type == "dynamicToolCall":
        ns = str(item_obj.get("namespace") or "").strip()
        tool = str(item_obj.get("tool") or "").strip()
        detail = f"{ns}.{tool}" if ns and tool and not tool.startswith(f"{ns}.") else (tool or ns or item_type)
    elif item_type == "mcpToolCall":
        server = str(item_obj.get("server") or "").strip()
        tool = str(item_obj.get("tool") or "").strip()
        detail = f"{server}.{tool}" if server and tool else (tool or server or item_type)
    elif item_type == "commandExecution":
        detail = str(item_obj.get("command") or item_type)
    elif item_type == "collabAgentToolCall":
        detail = str(item_obj.get("tool") or item_type)
    elif item_type == "webSearch":
        detail = str(item_obj.get("query") or item_type)
    elif item_type == "fileChange":
        changes = item_obj.get("changes") or []
        first_path = (
            str(changes[0].get("path") or "")
            if changes and isinstance(changes[0], dict)
            else ""
        )
        detail = first_path or item_type
    elif item_type == "sleep":
        duration_ms = item_obj.get("durationMs")
        detail = f"sleep({duration_ms}ms)" if duration_ms is not None else item_type
    else:
        detail = item_type

    return item_type, truncate_text(detail, 140)


class DesktopKeepAliveManager:
    """管理活跃会话的动态订阅、宽限期桌面工具兜底代答及实时在途工具追踪。"""

    def __init__(
        self,
        client: Any,
        config: RouterConfig,
        *,
        timer_factory: Callable[..., Any] = threading.Timer,
        max_answered_history: int = 256,
    ) -> None:
        self.client = client
        self.config = config
        self._timer_factory = timer_factory
        self._max_answered_history = max_answered_history

        self._lock = threading.Lock()
        self._closed = False
        self._next_token = 1
        self._subscribed_threads: set[str] = set()
        self._subagent_threads: set[str] = set()
        self._pending_calls: dict[str, _PendingToolCall] = {}
        self._answered_call_ids: OrderedDict[str, float] = OrderedDict()
        self._in_flight_items: dict[str, dict[str, _InFlightItem]] = {}

        # 运行期统计指标，供日志观测与单测断言
        self._answered_count = 0
        self._desktop_won_count = 0

    def is_subscribed(self, thread_id: str) -> bool:
        """返回指定线程当前是否已纳入保活订阅集合。"""
        with self._lock:
            return thread_id in self._subscribed_threads

    def stats_snapshot(self) -> dict[str, int]:
        """返回当前保活订阅、挂起宽限与历史代答统计快照。"""
        with self._lock:
            return {
                "subscribed_count": len(self._subscribed_threads),
                "pending_count": len(self._pending_calls),
                "answered_count": self._answered_count,
                "desktop_won_count": self._desktop_won_count,
            }

    def sync_active_threads(
        self,
        active_top_ids: set[str],
        active_subagent_ids: set[str],
        *,
        router_thread_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """按当前活跃顶层与子代理集合增量执行 thread/resume 挂载与离场 thread/unsubscribe。"""
        if not self.config.enable_desktop_keepalive:
            return {"enabled": False, "subscribed": 0, "unsubscribed": 0}

        excluded = {router_thread_id} if router_thread_id else set()
        desired_active = (set(active_top_ids) | set(active_subagent_ids)) - excluded

        with self._lock:
            # 先更新子代理身份表，确保随后 thread/resume 立即重放的 item/tool/call 能命中 1s 子代理宽限期
            self._subagent_threads = set(active_subagent_ids) - excluded
            to_subscribe = sorted(desired_active - self._subscribed_threads)
            to_unsubscribe = sorted(self._subscribed_threads - desired_active)

        subscribed_now = 0
        unsubscribed_now = 0
        failed_subscribe = 0

        for tid in to_subscribe:
            try:
                self.client.request(
                    "thread/resume",
                    {"threadId": tid, "excludeTurns": True},
                    timeout=10.0,
                )
            except ConnectionError:
                raise
            except RpcError as exc:
                # 首轮刚启动尚未落盘 rollout 的线程会返回 no rollout found，留待下一轮自然重试
                failed_subscribe += 1
                err_msg = str(exc)
                if "no rollout found" in err_msg.lower():
                    LOGGER.debug("保活订阅跳过尚未落盘的活跃线程 %s: %s", tid[:8], err_msg)
                else:
                    LOGGER.warning("保活订阅活跃线程 %s 失败: %s", tid[:8], err_msg)
                continue
            except Exception as exc:
                failed_subscribe += 1
                LOGGER.warning("保活订阅活跃线程 %s 异常: %s", tid[:8], exc)
                continue
            with self._lock:
                if not self._closed:
                    self._subscribed_threads.add(tid)
                    subscribed_now += 1

        for tid in to_unsubscribe:
            if router_thread_id and tid == router_thread_id:
                continue
            self._cancel_thread_state(tid, drop_subscription=True)
            try:
                self.client.request(
                    "thread/unsubscribe",
                    {"threadId": tid},
                    timeout=10.0,
                )
                unsubscribed_now += 1
            except ConnectionError:
                raise
            except Exception as exc:
                # 线程可能已被客户端卸载或关闭，忽略非连接错误即可
                LOGGER.debug("取消订阅非活跃线程 %s 返回异常（忽略）: %s", tid[:8], exc)

        snapshot = self.stats_snapshot()
        snapshot.update(
            {
                "enabled": True,
                "subscribed_now": subscribed_now,
                "unsubscribed_now": unsubscribed_now,
                "failed_subscribe": failed_subscribe,
            }
        )
        return snapshot

    def handle_server_request(self, msg: dict[str, Any]) -> None:
        """处理 app-server ServerRequest（运行在读线程，绝不发起同步 RPC 请求）。"""
        if not self.config.enable_desktop_keepalive:
            return
        method = str(msg.get("method") or "")
        # 严格安全红线：仅处理 item/tool/call，人工审批/输入/交互卡片一律原样放行给用户
        if method != "item/tool/call" or method in FORBIDDEN_SERVER_REQUEST_METHODS:
            return

        req_id = msg.get("id")
        params = msg.get("params") or {}
        thread_id = str(params.get("threadId") or "").strip()
        turn_id = str(params.get("turnId") or "").strip()
        call_id = str(params.get("callId") or "").strip()
        raw_ns = str(params.get("namespace") or "").strip()
        raw_tool = str(params.get("tool") or "").strip()
        if req_id is None or not thread_id or not call_id:
            return

        now_ts = time.time()
        qualified_display = (
            f"{raw_ns}.{raw_tool}"
            if raw_ns and raw_tool and not raw_tool.startswith(f"{raw_ns}.")
            else (raw_tool or raw_ns or "dynamicToolCall")
        )

        # 无论是否属于 codex_app，都先登记到在途工具表，供 silent_hang 精准透出卡滞工具名
        with self._lock:
            if self._closed:
                return
            thread_items = self._in_flight_items.setdefault(thread_id, {})
            if call_id not in thread_items:
                thread_items[call_id] = _InFlightItem(
                    item_id=call_id,
                    thread_id=thread_id,
                    turn_id=turn_id,
                    item_type="dynamicToolCall",
                    detail=truncate_text(qualified_display, 140),
                    started_at=None,
                    observed_at=now_ts,
                )

            bare_tool = normalize_desktop_tool(raw_ns, raw_tool)
            if bare_tool is None:
                return
            if call_id in self._answered_call_ids:
                return
            existing = self._pending_calls.get(call_id)
            if existing is not None:
                # 重复重放同一 callId 时保留原有宽限倒计时，仅刷新最新 JSON-RPC request_id
                existing.request_id = req_id
                return

            is_subagent = thread_id in self._subagent_threads
            if bare_tool == HEARTBEAT_TOOL_NAME:
                grace_s = (
                    self.config.keepalive_subagent_grace_seconds
                    if is_subagent
                    else self.config.keepalive_heartbeat_grace_seconds
                )
            else:
                grace_s = self.config.keepalive_other_tool_grace_seconds
            grace_s = max(0.0, float(grace_s))

            qualified_tool = f"{DESKTOP_TOOL_NAMESPACE}.{bare_tool}"
            response_payload = build_desktop_fallback_response(bare_tool)
            token = self._next_token
            self._next_token += 1
            timer = self._timer_factory(
                grace_s,
                self._on_grace_timeout,
                args=(call_id, token),
            )
            if hasattr(timer, "daemon"):
                timer.daemon = True
            self._pending_calls[call_id] = _PendingToolCall(
                call_id=call_id,
                token=token,
                request_id=req_id,
                thread_id=thread_id,
                turn_id=turn_id,
                bare_tool=bare_tool,
                qualified_tool=qualified_tool,
                is_subagent=is_subagent,
                grace_seconds=grace_s,
                received_at=now_ts,
                response_payload=response_payload,
                timer=timer,
            )
            timer.start()

    def _on_grace_timeout(self, call_id: str, expected_token: int) -> None:
        """宽限期到期且桌面端仍未完成时触发：释放锁后回包放行当前回合。"""
        with self._lock:
            if self._closed:
                return
            pending = self._pending_calls.get(call_id)
            if pending is None or pending.token != expected_token:
                return
            self._pending_calls.pop(call_id, None)
            self._record_answered_locked(call_id)
            reply_req_id = pending.request_id

        waited_s = max(0.0, time.time() - pending.received_at)
        role = "subagent" if pending.is_subagent else "top"
        try:
            self.client.respond_server_request(
                reply_req_id, pending.response_payload
            )
        except Exception as exc:
            LOGGER.warning(
                "离线保活回包失败（可能连接刚断开）: thread=%s tool=%s call_id=%s err=%s",
                pending.thread_id[:8],
                pending.qualified_tool,
                call_id,
                exc,
            )
            return

        with self._lock:
            self._answered_count += 1
            thread_items = self._in_flight_items.get(pending.thread_id)
            if thread_items is not None:
                thread_items.pop(call_id, None)
                if not thread_items:
                    self._in_flight_items.pop(pending.thread_id, None)

        LOGGER.info(
            "离线保活已代答桌面工具: thread=%s role=%s tool=%s call_id=%s waited=%.2fs",
            pending.thread_id[:8],
            role,
            pending.qualified_tool,
            call_id,
            waited_s,
        )

    def _record_answered_locked(self, call_id: str) -> None:
        """在持锁状态下登记已代答的 callId 并维持固定上限防止长期内存增长。"""
        self._answered_call_ids[call_id] = time.time()
        while len(self._answered_call_ids) > self._max_answered_history:
            self._answered_call_ids.popitem(last=False)

    def handle_notification(self, msg: dict[str, Any]) -> None:
        """消费实时广播：桌面端已完成工具时立即撤回定时器，并维护在途工具快照。"""
        method = str(msg.get("method") or "")
        params = msg.get("params") or {}

        if method == "item/started":
            thread_id = str(params.get("threadId") or "").strip()
            turn_id = str(params.get("turnId") or "").strip()
            item_obj = params.get("item") or {}
            item_id = str(item_obj.get("id") or "").strip()
            if not thread_id or not item_id:
                return
            summary = extract_item_summary(item_obj)
            if summary is None:
                return
            item_type, detail = summary
            started_ms = params.get("startedAtMs") or item_obj.get("startedAtMs")
            started_at = (
                float(started_ms) / 1000.0
                if isinstance(started_ms, (int, float)) and started_ms > 0
                else None
            )
            with self._lock:
                if self._closed:
                    return
                self._in_flight_items.setdefault(thread_id, {})[item_id] = _InFlightItem(
                    item_id=item_id,
                    thread_id=thread_id,
                    turn_id=turn_id,
                    item_type=item_type,
                    detail=detail,
                    started_at=started_at,
                    observed_at=time.time(),
                )
            return

        if method == "item/completed":
            thread_id = str(params.get("threadId") or "").strip()
            item_obj = params.get("item") or {}
            item_id = str(item_obj.get("id") or "").strip()
            if not item_id:
                return
            timer_to_cancel: Any = None
            with self._lock:
                pending = self._pending_calls.pop(item_id, None)
                if pending is not None:
                    timer_to_cancel = pending.timer
                    self._desktop_won_count += 1
                if thread_id:
                    thread_items = self._in_flight_items.get(thread_id)
                    if thread_items is not None:
                        thread_items.pop(item_id, None)
                        if not thread_items:
                            self._in_flight_items.pop(thread_id, None)
                else:
                    for items_map in list(self._in_flight_items.values()):
                        items_map.pop(item_id, None)
            if timer_to_cancel is not None:
                timer_to_cancel.cancel()
            return

        if method == "serverRequest/resolved":
            req_id = params.get("requestId")
            if req_id is None:
                return
            timer_to_cancel = None
            with self._lock:
                for cid, pending in list(self._pending_calls.items()):
                    if pending.request_id == req_id:
                        self._pending_calls.pop(cid, None)
                        timer_to_cancel = pending.timer
                        self._desktop_won_count += 1
                        break
            if timer_to_cancel is not None:
                timer_to_cancel.cancel()
            return

        if method == "turn/completed":
            thread_id = str(params.get("threadId") or "").strip()
            turn_obj = params.get("turn") or {}
            turn_id = str(params.get("turnId") or turn_obj.get("id") or "").strip()
            if not thread_id:
                return
            self._cancel_turn_state(thread_id, turn_id or None)
            return

        if method == "thread/status/changed":
            thread_id = str(params.get("threadId") or "").strip()
            status_type = str((params.get("status") or {}).get("type") or "")
            if thread_id and status_type and status_type != "active":
                self._cancel_thread_state(thread_id, drop_subscription=False)
            return

        if method == "thread/closed":
            thread_id = str(params.get("threadId") or "").strip()
            if thread_id:
                self._cancel_thread_state(thread_id, drop_subscription=True)

    def _cancel_turn_state(
        self, thread_id: str, turn_id: Optional[str]
    ) -> None:
        """回合结束时清理该回合对应的挂起宽限定时器与在途工具记录。"""
        timers: list[Any] = []
        with self._lock:
            for cid, pending in list(self._pending_calls.items()):
                if pending.thread_id == thread_id and (
                    turn_id is None or pending.turn_id == turn_id
                ):
                    self._pending_calls.pop(cid, None)
                    timers.append(pending.timer)
            thread_items = self._in_flight_items.get(thread_id)
            if thread_items is not None:
                if turn_id is None:
                    self._in_flight_items.pop(thread_id, None)
                else:
                    for item_id, item in list(thread_items.items()):
                        if not item.turn_id or item.turn_id == turn_id:
                            thread_items.pop(item_id, None)
                    if not thread_items:
                        self._in_flight_items.pop(thread_id, None)
        for timer in timers:
            timer.cancel()

    def _cancel_thread_state(
        self, thread_id: str, *, drop_subscription: bool
    ) -> None:
        """清理单个线程的挂起定时器与在途记录，按需移出已订阅集合。"""
        timers: list[Any] = []
        with self._lock:
            if drop_subscription:
                self._subscribed_threads.discard(thread_id)
                self._subagent_threads.discard(thread_id)
            for cid, pending in list(self._pending_calls.items()):
                if pending.thread_id == thread_id:
                    self._pending_calls.pop(cid, None)
                    timers.append(pending.timer)
            self._in_flight_items.pop(thread_id, None)
        for timer in timers:
            timer.cancel()

    def get_in_progress_item(
        self, thread_id: str, *, now_ts: Optional[float] = None
    ) -> Optional[dict[str, Any]]:
        """返回线程当前耗时最长的实时在途工具信息，供 extractor 精准填充 silent_hang 原因。"""
        ref_now = time.time() if now_ts is None else now_ts
        with self._lock:
            thread_items = self._in_flight_items.get(thread_id)
            if not thread_items:
                return None
            # 多个并发工具在途时优先暴露启动最早的那一项，它最可能是卡住当前回合的瓶颈
            oldest = min(
                thread_items.values(),
                key=lambda item: (
                    item.started_at if item.started_at is not None else item.observed_at
                ),
            )
            elapsed_s = (
                round(max(0.0, ref_now - oldest.started_at), 1)
                if oldest.started_at is not None
                else None
            )
            return {
                "type": oldest.item_type,
                "detail": oldest.detail,
                "elapsed_s": elapsed_s,
                "started_at": oldest.started_at,
            }

    def reset(self) -> None:
        """在 WebSocket 断线重连时清空旧连接订阅态与所有旧定时器（不置 _closed）。"""
        timers: list[Any] = []
        with self._lock:
            for pending in self._pending_calls.values():
                timers.append(pending.timer)
            self._pending_calls.clear()
            self._subscribed_threads.clear()
            self._subagent_threads.clear()
            self._in_flight_items.clear()
        for timer in timers:
            timer.cancel()

    def close(self) -> None:
        """停机时终止全部定时器并阻止后续回调再排程。"""
        timers: list[Any] = []
        with self._lock:
            self._closed = True
            for pending in self._pending_calls.values():
                timers.append(pending.timer)
            self._pending_calls.clear()
            self._subscribed_threads.clear()
            self._subagent_threads.clear()
            self._in_flight_items.clear()
        for timer in timers:
            timer.cancel()
