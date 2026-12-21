"""空闲 turn/start 主动推送引擎（MVP 2）。

设计原则（对齐设计文档 v1.2 第 7 节与 Spike 3/4 真机校准）：
1. 不打断用户：仅当 Router Session 处于 idle / notLoaded 时通过 turn/start 写入推送；
   若用户正在 Router 会话中对话（active），本轮推迟不打断，事件留在 pending 中自动合并。
2. 极简单行气泡：turn/start 的合成 userMessage 会展示在聊天流中，因此严格压缩为
   `🔔 [Router 推送 · N 条] P0 <标题>(<短ID>) <要点>；...`，再由 Router 助手回复结构化建议卡片。
3. 驱动未读红点：使用 turnTrigger="router_proactive_push"，稳定触发 app-server 的
   thread/readState/changed（firstUnread: null -> turnId），点亮桌面端侧边栏未读标记。
4. 误删/归档自愈：若已绑定的 Router Session 被删除或归档且队列中出现 P0 硬异常，
   自动重建并重新绑定 Router Session，保证关键告警不漏推。
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from codex_router.app_server import RpcError
from codex_router.config import RouterConfig
from codex_router.extractor import truncate_text
from codex_router.router_session import RouterSessionManager
from codex_router.store import RouterStore

LOGGER = logging.getLogger(__name__)


def format_push_user_line(events: list[dict[str, Any]], max_line_chars: int = 320) -> str:
    """把一批待推事件压缩为适合桌面端单行灰色用户气泡的极简触发语。"""
    clauses: list[str] = []
    for event_item in events:
        severity = str(event_item.get("severity") or "P2")
        title = truncate_text(str(event_item.get("display_title") or event_item["thread_id"][:8]), 24)
        short_id = str(event_item["thread_id"])[:8]
        payload = event_item.get("payload") or {}
        detail = truncate_text(
            str(payload.get("detail") or event_item.get("event_type") or "状态更新"),
            60,
        )
        clauses.append(f"{severity} {title}({short_id}) {detail}")

    header = f"🔔 [Router 推送 · {len(events)} 条] "
    joined = "；".join(clauses)
    full_text = header + joined
    if len(full_text) <= max_line_chars:
        return full_text
    return full_text[: max_line_chars - 1] + "…"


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

    def flush_pending_events(self, *, allow_auto_heal: bool = True) -> dict[str, Any]:
        """尝试把一批 pending 事件推送进空闲 Router Session；忙态或未初始化时安全推迟。"""
        pending = self._store.list_pending_events_for_push(
            limit=self._config.push_batch_max_events,
            include_milestones=self._config.push_milestones,
        )
        if not pending:
            return {
                "action": "noop",
                "reason": "no_pending_events",
                "pushed_count": 0,
            }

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
            try:
                self._client.request(
                    "thread/resume", {"threadId": router_tid}, timeout=15.0
                )
            except RpcError as exc:
                LOGGER.warning("恢复未加载的 Router 会话失败，延后重试: %s", exc)
                return {
                    "action": "deferred",
                    "reason": "router_resume_failed",
                    "error": str(exc),
                    "pushed_count": 0,
                }

        push_line = format_push_user_line(pending)
        try:
            turn_resp = self._client.request(
                "turn/start",
                {
                    "threadId": router_tid,
                    "turnTrigger": "router_proactive_push",
                    "input": [
                        {"type": "text", "text": push_line, "text_elements": []}
                    ],
                    "effort": self._config.push_effort,
                },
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
            "event_ids": event_ids,
            "push_line": push_line,
        }
        if healed_info is not None:
            result["healed_router"] = healed_info
        return result
