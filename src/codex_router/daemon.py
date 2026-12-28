"""Codex Router 本地常驻状态维护守护进程（MVP 1）。

核心职责：
1. 建立单条全局 WebSocket 长连接监听全机广播（thread/started、thread/status/changed、
   thread/name/updated、thread/readState/changed）；仅对 active 活跃顶层会话与子代理执行
   非侵入式保活挂载（excludeTurns=True，离开 active 即 unsubscribe），其余空闲会话保持零 resume。
2. 定期执行低频对账（reconcile_once）：采集顶层受管会话及活跃子代理的 Layer 1 事实态，
   仅对顶层主会话自身异常生成 session_events 告警（子代理问题交由父会话自治，仅作状态折叠），
   并对 Router 会话自身保持常驻订阅防止被卸载后丢弃瘦身配置。
3. 在关键节点（冷启动、active->idle 完成、异常进入、长任务 180s 心跳）触发 Layer 2 轻量摘要。
4. 桌面端离线/休眠保活（v1.8）：对超时未响应的 codex_app.* 动态工具宽限期后正常放行，
   严格忽略人工审批/输入/交互卡片，并跟踪实时在途工具补齐 silent_hang 告警细节。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Optional

from codex_router.app_server import AppServerClient
from codex_router.config import RouterConfig, sync_thread_link_host_id
from codex_router.extractor import (
    apply_active_subagent_activity,
    extract_subagent_parent_id,
    inspect_thread_facts,
)
from codex_router.followup import evaluate_followup_reminders
from codex_router.keepalive import DesktopKeepAliveManager
from codex_router.priority import PriorityManager, resolve_session_priorities
from codex_router.pusher import ProactivePusher
from codex_router.recovery import AutoRecoveryManager
from codex_router.router_session import RouterSessionManager, mcp_code_fingerprint
from codex_router.scheduler import TaskScheduler
from codex_router.store import ANOMALY_EVENT_TYPES, RouterStore
from codex_router.summarizer import SessionSummarizer

LOGGER = logging.getLogger(__name__)


class RouterDaemon:
    """常驻状态维护服务：全局广播驱动 + 只读兜底对账 + 异常告警记录 + 增量摘要调度。"""

    def __init__(
        self,
        config: RouterConfig,
        *,
        store: Optional[RouterStore] = None,
        client: Optional[Any] = None,
        summarizer: Optional[SessionSummarizer] = None,
        router_manager: Optional[RouterSessionManager] = None,
        pusher: Optional[ProactivePusher] = None,
        recovery_manager: Optional[AutoRecoveryManager] = None,
        scheduler: Optional[TaskScheduler] = None,
        keepalive: Optional[DesktopKeepAliveManager] = None,
        priority_manager: Optional[PriorityManager] = None,
    ) -> None:
        self.config = config
        self.store = store or RouterStore(config.db_path)
        # 启动时把显式配置的深链 hostId 同步进 SQLite router_meta，使独立拉起的 MCP 进程自动对齐
        sync_thread_link_host_id(self.config, self.store)
        # 启动时回填消解已完成会话在完成时刻前遗留的陈旧 P0/P1 异常，避免升级前旧告警永久阻塞后续提醒
        backfilled_anomalies = self.store.resolve_stale_anomalies()
        if backfilled_anomalies > 0:
            LOGGER.info("启动回填已自动消解 %d 条陈旧历史 P0/P1 异常事件", backfilled_anomalies)
        self.client = client or AppServerClient(
            sock_path=config.app_server_sock,
            client_name="codex-router-daemon",
            notification_handler=self.handle_notification,
            server_request_handler=self.handle_server_request,
        )
        if hasattr(self.client, "set_notification_handler"):
            self.client.set_notification_handler(self.handle_notification)
        if hasattr(self.client, "set_server_request_handler"):
            self.client.set_server_request_handler(self.handle_server_request)
        self.summarizer = summarizer or SessionSummarizer(
            self.client, self.store, self.config
        )
        self.router_manager = router_manager or RouterSessionManager(
            self.client, self.store, self.config
        )
        self.pusher = pusher or ProactivePusher(
            self.client, self.store, self.config, self.router_manager
        )
        self.recovery_manager = recovery_manager or AutoRecoveryManager(
            self.client, self.store, self.config
        )
        self.scheduler = scheduler or TaskScheduler(
            self.client, self.store, self.config, self.router_manager
        )
        self.keepalive = keepalive or DesktopKeepAliveManager(
            self.client, self.config
        )
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self.priority_manager = priority_manager or PriorityManager(
            self.client,
            self.store,
            self.config,
            on_scan_complete=self._wake_event.set,
        )
        self._dirty_lock = threading.Lock()
        self._dirty_threads: set[str] = set()
        self._router_subscribed_tid: Optional[str] = None
        # 记录因服务端不支持或 RPC 异常导致 MCP 自动刷新失败的指纹，避免同版本每轮循环刷屏重试
        self._mcp_sync_failed_fp: Optional[str] = None
        # 缓存已识别的 ephemeral 临时线程（如轻量摘要线程），避免每轮对账重复全量 thread/read 拖慢主循环
        self._known_ephemeral_ids: set[str] = set()
        # 标记冷启动首轮扫描是否完成，避免启动瞬间对历史陈旧失败回合误触发自动继续
        self._baseline_initialized = False

    def _is_excluded(self, thread_obj: dict[str, Any]) -> bool:
        """判定是否应硬排除（ephemeral 临时线程、Router 会话自身、配置排除前缀）。"""
        if thread_obj.get("ephemeral"):
            return True
        thread_id = str(thread_obj.get("id") or "")
        router_tid = self.store.get_meta("router_thread_id")
        if router_tid and thread_id == router_tid:
            return True
        for prefix in self.config.excluded_thread_prefixes:
            if prefix and thread_id.startswith(prefix):
                return True
        return False

    def handle_server_request(self, msg: dict[str, Any]) -> None:
        """将 app-server ServerRequest 交给桌面离线保活器处理（仅放行 codex_app.*，绝不碰人工审批）。"""
        if self.config.enable_desktop_keepalive:
            self.keepalive.handle_server_request(msg)

    def handle_notification(self, msg: dict[str, Any]) -> None:
        """实时消费 app-server 全局状态广播，毫秒级同步 SQLite 并唤醒对账循环。"""
        # 先同步给保活器（含 Router 线程的 item/completed），确保桌面端在线完成时立刻取消宽限定时器
        self.keepalive.handle_notification(msg)

        method = msg.get("method")
        params = msg.get("params") or {}

        if method == "thread/started":
            thread_obj = params.get("thread") or {}
            thread_id = thread_obj.get("id")
            if thread_id and not self._is_excluded(thread_obj):
                self._mark_dirty(str(thread_id))
            return

        thread_id = params.get("threadId")
        if not thread_id:
            return
        router_tid = self.store.get_meta("router_thread_id")
        if router_tid and thread_id == router_tid:
            # Router 自身绝不纳入业务会话监控；但一旦它从忙态恢复空闲，立即唤醒循环冲刷积压推送
            if method == "thread/status/changed":
                status_type = (params.get("status") or {}).get("type")
                if status_type == "idle":
                    self._wake_event.set()
            elif method == "thread/closed":
                # Router 线程若被意外卸载，清除订阅标记并尽快重新以瘦身配置保活加载
                self._router_subscribed_tid = None
                self._wake_event.set()
            return

        if method == "thread/status/changed":
            status_obj = params.get("status") or {}
            status_type = status_obj.get("type")
            active_flags = status_obj.get("activeFlags") or []
            updated = self.store.apply_realtime_status(
                thread_id, status=status_type, active_flags=active_flags
            )
            # 发生完成（active->idle）、阻塞或系统报错，以及未建档新会话时，立刻触发细粒度对账
            if (
                updated is None
                or (updated["prev_status"] == "active" and status_type == "idle")
                or status_type == "systemError"
                or any(
                    flag in ("waitingOnApproval", "waitingOnUserInput")
                    for flag in active_flags
                )
            ):
                self._mark_dirty(thread_id)
            elif (
                status_type == "active"
                and self.config.enable_desktop_keepalive
                and not self.keepalive.is_subscribed(thread_id)
            ):
                # 新进入 active 的会话立即唤醒主循环执行保活挂载，避免桌面休眠期间干等下一轮轮询
                self._wake_event.set()
        elif method == "thread/name/updated":
            new_name = params.get("threadName") or params.get("name")
            if new_name:
                self.store.apply_realtime_status(thread_id, name=str(new_name))
        elif method == "thread/readState/changed":
            read_state = params.get("readState") or {}
            has_unread = bool(read_state.get("firstUnread"))
            self.store.apply_realtime_status(thread_id, has_unread=has_unread)

    def _mark_dirty(self, thread_id: str) -> None:
        """登记有关键状态变化的线程并提前唤醒后台对账循环。"""
        with self._dirty_lock:
            self._dirty_threads.add(thread_id)
        self._wake_event.set()

    def _drain_dirty(self) -> set[str]:
        """取出并清空待优先刷新的脏线程集合。"""
        with self._dirty_lock:
            drained = set(self._dirty_threads)
            self._dirty_threads.clear()
            return drained

    def reconcile_once(
        self,
        *,
        run_summarizer: Optional[bool] = None,
        run_pusher: Optional[bool] = None,
        run_recovery: Optional[bool] = None,
        run_scheduler: Optional[bool] = None,
        run_followup: Optional[bool] = None,
        run_keepalive: Optional[bool] = None,
        run_priority: Optional[bool] = None,
        async_priority_scan: bool = True,
        ensure_router_sub: Optional[bool] = None,
        sync_mcp: Optional[bool] = None,
        max_summaries_per_cycle: int = 4,
    ) -> dict[str, Any]:
        """执行一轮严格只读的全量对账、子代理聚合、异常记录与按需轻量摘要。"""
        start_clock = time.perf_counter()
        now_ts = time.time()
        dirty_ids = self._drain_dirty()
        should_summarize = (
            self.config.enable_summarizer if run_summarizer is None else run_summarizer
        )
        should_push = (
            self.config.enable_proactive_push if run_pusher is None else run_pusher
        )
        should_recover = (
            self.config.enable_auto_recovery if run_recovery is None else run_recovery
        )
        should_schedule = (
            self.config.enable_scheduler if run_scheduler is None else run_scheduler
        )
        should_followup = (
            self.config.enable_followup_reminders
            if run_followup is None
            else run_followup
        )
        should_keepalive = (
            self.config.enable_desktop_keepalive
            if run_keepalive is None
            else run_keepalive
        )
        should_priority = (
            self.config.enable_priority_system
            if run_priority is None
            else run_priority
        )
        should_keep_router_sub = (
            self.config.keep_router_subscribed
            if ensure_router_sub is None
            else ensure_router_sub
        )
        should_sync_mcp = (
            (self.config.auto_reload_mcp_on_code_change and should_keep_router_sub)
            if sync_mcp is None
            else sync_mcp
        )
        is_baseline_scan = not self._baseline_initialized
        bound_router_tid = self.store.get_meta("router_thread_id")

        loaded_ids = list(
            self.client.request("thread/loaded/list", {}).get("data") or []
        )
        loaded_set = set(loaded_ids)

        # 对 Router 线程自身保持常驻订阅，防止被卸载后桌面端以默认 Coding Agent 配置重建；
        # 业务会话仅在启用离线保活且处于 active 时由 DesktopKeepAliveManager 动态挂卸
        if should_keep_router_sub:
            if bound_router_tid and (
                self._router_subscribed_tid != bound_router_tid
                or bound_router_tid not in loaded_set
            ):
                if self.router_manager.ensure_router_loaded(bound_router_tid):
                    self._router_subscribed_tid = bound_router_tid
                    loaded_set.add(bound_router_tid)
            elif bound_router_tid and self.router_manager.needs_instruction_sync(
                bound_router_tid
            ):
                # 若首次订阅时 Router 恰在忙态未能注入新版指令，待其回落空闲后在此补齐一次性热同步
                self.router_manager.sync_router_instructions_if_needed(bound_router_tid)

        mcp_sync_result: Optional[dict[str, Any]] = None
        if should_sync_mcp:
            code_fp = mcp_code_fingerprint()
            if (
                self.router_manager.needs_mcp_reload(fingerprint=code_fp)
                and self._mcp_sync_failed_fp != code_fp
            ):
                mcp_sync_result = self.router_manager.sync_mcp_server_if_needed(
                    bound_router_tid,
                    fingerprint=code_fp,
                )
                if mcp_sync_result.get("reason") == "rpc_error":
                    self._mcp_sync_failed_fp = code_fp
                elif mcp_sync_result.get("reloaded"):
                    self._mcp_sync_failed_fp = None
                    LOGGER.info(
                        "检测到源码变更，已自动刷新 codex_router MCP 进程 (fp=%s, config_updated=%s)",
                        code_fp,
                        mcp_sync_result.get("config_updated"),
                    )
        recent_list = (
            self.client.request(
                "thread/list",
                {
                    "limit": 80,
                    "archived": False,
                    "sortKey": "updated_at",
                    "useStateDbOnly": True,
                },
            ).get("data")
            or []
        )

        # 内存已加载会话优先用 thread/read 拿实时状态与 readState，未加载会话仅收最近活跃窗口内记录
        self._known_ephemeral_ids.intersection_update(loaded_set)
        candidates: dict[str, dict[str, Any]] = {}
        for thread_id in loaded_ids:
            if thread_id in self._known_ephemeral_ids:
                continue
            try:
                read_resp = self.client.request(
                    "thread/read", {"threadId": thread_id, "includeTurns": False}
                )
            except Exception:
                continue
            thread_obj = dict(read_resp["thread"])
            if thread_obj.get("ephemeral"):
                self._known_ephemeral_ids.add(thread_id)
                continue
            thread_obj["_read_state"] = read_resp.get("readState") or {}
            candidates[thread_id] = thread_obj

        for thread_obj in recent_list:
            thread_id = thread_obj["id"]
            if thread_id in candidates:
                continue
            updated_at = float(thread_obj.get("updatedAt") or 0)
            if now_ts - updated_at <= self.config.recent_window_seconds:
                candidates[thread_id] = thread_obj

        top_level: list[dict[str, Any]] = []
        loaded_subs_by_parent: dict[str, list[dict[str, Any]]] = {}
        for thread_obj in candidates.values():
            if self._is_excluded(thread_obj):
                continue
            # 默认过滤一次性非交互 exec 会话，避免短脚本刷屏
            if thread_obj.get("source") == "exec":
                continue
            parent_id = extract_subagent_parent_id(thread_obj)
            if parent_id:
                loaded_subs_by_parent.setdefault(parent_id, []).append(thread_obj)
            else:
                top_level.append(thread_obj)

        # v1.8：在进入只读对账与摘要前先同步活跃顶层与子代理的保活订阅，第一时间解救已挂起的桌面工具调用
        keepalive_result: Optional[dict[str, Any]] = None
        if should_keepalive:
            active_top_ids = {
                str(thread_obj["id"])
                for thread_obj in top_level
                if str((thread_obj.get("status") or {}).get("type") or "") == "active"
            }
            active_subagent_ids = {
                str(sub_obj["id"])
                for subs in loaded_subs_by_parent.values()
                for sub_obj in subs
                if str((sub_obj.get("status") or {}).get("type") or "") == "active"
            }
            keepalive_result = self.keepalive.sync_active_threads(
                active_top_ids,
                active_subagent_ids,
                router_thread_id=bound_router_tid,
            )

        managed_count = 0
        events_created = 0
        summaries_refreshed = 0
        recoveries_triggered = 0
        active_focuses = (
            self.store.list_priority_focuses(state="active")
            if self.config.enable_priority_system
            else []
        )
        stored_sessions_by_id: dict[str, dict[str, Any]] = {}
        priority_match_cache: dict[tuple[str, str], dict[str, Any]] = {}
        if active_focuses:
            priority_match_cache = self.store.get_priority_match_cache()
            for stored_sess in self.store.list_top_level_sessions(
                scope="all",
                exclude_thread_id=bound_router_tid,
                now_ts=int(now_ts),
            ):
                stored_sessions_by_id[str(stored_sess["thread_id"])] = stored_sess

        for thread_obj in top_level:
            thread_id = thread_obj["id"]
            status_type = str((thread_obj.get("status") or {}).get("type") or "unknown")
            updated_ago = max(0.0, now_ts - float(thread_obj.get("updatedAt") or 0))
            if status_type != "active" and updated_ago > self.config.recent_window_seconds:
                continue
            # 对疑似 systemError 的已加载会话在穿透回合前实时复读一次 thread/read，消除快照时间差
            if status_type == "systemError" and thread_id in loaded_set:
                try:
                    fresh_read = self.client.request(
                        "thread/read", {"threadId": thread_id, "includeTurns": False}
                    )
                    fresh_thread = dict(fresh_read["thread"])
                    fresh_thread["_read_state"] = fresh_read.get("readState") or {}
                    thread_obj = fresh_thread
                    status_type = str((thread_obj.get("status") or {}).get("type") or "unknown")
                except Exception:
                    pass

            matched_focuses: list[dict[str, Any]] = []
            if active_focuses:
                stored_sess = stored_sessions_by_id.get(thread_id) or {}
                git_info = thread_obj.get("gitInfo") or {}
                match_candidate = {
                    "thread_id": thread_id,
                    "name": thread_obj.get("name") or stored_sess.get("name"),
                    "display_title": stored_sess.get("display_title")
                    or thread_obj.get("name"),
                    "cwd": thread_obj.get("cwd") or stored_sess.get("cwd"),
                    "git_branch": (
                        git_info.get("branch") if isinstance(git_info, dict) else None
                    )
                    or stored_sess.get("git_branch"),
                    "status": status_type,
                    "summary": stored_sess.get("summary") or {},
                    "followup": stored_sess.get("followup") or {},
                }
                matched_focuses = resolve_session_priorities(
                    [match_candidate],
                    active_focuses,
                    match_cache=priority_match_cache,
                ).get(thread_id, [])
            is_high_priority = bool(matched_focuses)
            matched_focus_names = [str(f["name"]) for f in matched_focuses]

            facts = inspect_thread_facts(
                self.client,
                thread_obj,
                now_ts=now_ts,
                is_loaded=thread_id in loaded_set,
                config=self.config,
                item_limit=22,
                live_in_progress_item=self.keepalive.get_in_progress_item(
                    thread_id, now_ts=now_ts
                ),
                is_high_priority=is_high_priority,
            )
            has_unread = bool((thread_obj.get("_read_state") or {}).get("firstUnread"))
            facts["has_unread"] = has_unread

            # 聚合子代理并对活跃子代理采集事实态仅用于状态折叠展示；
            # 子代理自身异常由其上级父会话处理，不再上浮为面向用户的独立告警
            descendants = (
                self.client.request(
                    "thread/list",
                    {
                        "ancestorThreadId": thread_id,
                        "limit": 100,
                        "useStateDbOnly": True,
                    },
                ).get("data")
                or []
            )
            sub_map: dict[str, dict[str, Any]] = {sub["id"]: sub for sub in descendants}
            # 按 BFS 递归展开 loaded_subs_by_parent（含二级及多层嵌套活跃子代理），
            # 避免历史子代理超过 thread/list limit=100 截断后漏掉正在持续输出的活跃孙代理
            bfs_queue: list[str] = [thread_id, *list(sub_map.keys())]
            seen_parents: set[str] = set()
            while bfs_queue:
                curr_parent = bfs_queue.pop(0)
                if curr_parent in seen_parents:
                    continue
                seen_parents.add(curr_parent)
                for loaded_sub in loaded_subs_by_parent.get(curr_parent, []):
                    sub_tid = str(loaded_sub["id"])
                    sub_map[sub_tid] = loaded_sub
                    if sub_tid not in seen_parents:
                        bfs_queue.append(sub_tid)

            active_sub_facts: list[dict[str, Any]] = []
            for sub_id, sub_obj in sub_map.items():
                sub_status = str((sub_obj.get("status") or {}).get("type") or "unknown")
                if sub_status == "active":
                    sub_facts = inspect_thread_facts(
                        self.client,
                        sub_obj,
                        now_ts=now_ts,
                        is_loaded=sub_id in loaded_set,
                        config=self.config,
                        item_limit=10,
                        live_in_progress_item=self.keepalive.get_in_progress_item(
                            sub_id, now_ts=now_ts
                        ),
                    )
                    active_sub_facts.append(sub_facts)
                    self.store.upsert_session_facts(
                        thread_id=sub_id,
                        parent_thread_id=thread_id,
                        name=sub_facts.get("nickname") or sub_facts.get("name"),
                        preview=sub_facts.get("preview"),
                        cwd=sub_facts.get("cwd"),
                        git_branch=sub_facts.get("git_branch"),
                        source_kind="subAgent",
                        status=sub_facts["status"],
                        active_flags=sub_facts["active_flags"],
                        active_turn_id=sub_facts["active_turn_id"],
                        has_unread=False,
                        last_activity_at=sub_facts["last_activity_at"],
                        consecutive_fails=sub_facts["consecutive_fails"],
                        last_seen_item_id=sub_facts["last_seen_item_id"],
                        facts=sub_facts,
                    )

            facts["subagent_total"] = len(sub_map)
            facts["subagent_active_count"] = len(active_sub_facts)
            apply_active_subagent_activity(
                facts,
                active_sub_facts,
                now_ts=now_ts,
                config=self.config,
                is_high_priority=is_high_priority,
            )

            diff = self.store.upsert_session_facts(
                thread_id=thread_id,
                parent_thread_id=None,
                name=facts.get("name"),
                preview=facts.get("preview"),
                cwd=facts.get("cwd"),
                git_branch=facts.get("git_branch"),
                source_kind=facts["source_kind"],
                status=facts["status"],
                active_flags=facts["active_flags"],
                active_turn_id=facts["active_turn_id"],
                has_unread=has_unread,
                last_activity_at=facts["last_activity_at"],
                consecutive_fails=facts["consecutive_fails"],
                last_seen_item_id=facts["last_seen_item_id"],
                facts=facts,
                now_ts=int(now_ts),
                recent_window_seconds=self.config.recent_window_seconds,
            )
            managed_count += 1

            recovery_res = {
                "suppress_hard_error_p0": False,
                "suppress_milestone": False,
                "p0_override_detail": None,
                "synthetic_p0_detail": None,
                "action_taken": None,
            }
            if should_recover:
                recovery_res = self.recovery_manager.evaluate_thread(
                    facts,
                    now_ts=now_ts,
                    router_thread_id=bound_router_tid,
                    baseline_scan=is_baseline_scan,
                )
                if recovery_res.get("action_taken") in (
                    "direct_continue",
                    "compact_started",
                    "compact_continue_sent",
                ):
                    recoveries_triggered += 1

            # 写入冷却去重后的异常告警与阶段完成里程碑事件
            thread_events_created = 0
            hard_error_emitted = False
            for anom in facts["anomalies"]:
                if anom["kind"] == "hard_error" and recovery_res["suppress_hard_error_p0"]:
                    continue
                detail_text = anom["detail"]
                if anom["kind"] == "hard_error":
                    hard_error_emitted = True
                    if recovery_res.get("p0_override_detail"):
                        detail_text = str(recovery_res["p0_override_detail"])
                dedup_key = f"{thread_id}:{anom['kind']}:{anom.get('signature', '')}"
                # 绑定具体失败 turn_id 的 P0 硬异常仅告警一次，避免未处理会话每 15 分钟整夜重复刷屏
                cooldown = (
                    None
                    if anom["kind"] == "hard_error" and facts.get("latest_turn_id")
                    else self.config.alert_cooldown_seconds
                )
                created = self.store.record_event_if_not_cooled_down(
                    thread_id=thread_id,
                    severity=anom["level"],
                    event_type=anom["kind"],
                    dedup_key=dedup_key,
                    payload={
                        "short_id": thread_id[:8],
                        "name": facts.get("name"),
                        "detail": detail_text,
                        **(
                            {
                                "is_high_priority": True,
                                "priority_focus_names": matched_focus_names,
                            }
                            if is_high_priority
                            else {}
                        ),
                    },
                    cooldown_seconds=cooldown,
                )
                if created is not None:
                    events_created += 1
                    thread_events_created += 1

            # 当压缩超时或压缩后第二阶段续跑 RPC 失败时，原回合已无 hard_error，需补发合成 P0
            if not hard_error_emitted and recovery_res.get("synthetic_p0_detail"):
                synth_key = f"{thread_id}:hard_error:recovery_failed:{facts.get('latest_turn_id') or 'none'}"
                created = self.store.record_event_if_not_cooled_down(
                    thread_id=thread_id,
                    severity="P0",
                    event_type="hard_error",
                    dedup_key=synth_key,
                    payload={
                        "short_id": thread_id[:8],
                        "name": facts.get("name"),
                        "detail": str(recovery_res["synthetic_p0_detail"]),
                        **(
                            {
                                "is_high_priority": True,
                                "priority_focus_names": matched_focus_names,
                            }
                            if is_high_priority
                            else {}
                        ),
                    },
                    cooldown_seconds=None,
                )
                if created is not None:
                    events_created += 1
                    thread_events_created += 1

            # 会话恢复健康运行或新回合正常完成后，自动消解不再成立的陈旧 P0/P1 异常，
            # 避免历史旧告警长期污染 open_alerts、only_if_active 与已读未续提醒
            if (
                facts["status"] in ("idle", "notLoaded")
                and not facts["anomalies"]
                and not recovery_res.get("synthetic_p0_detail")
                and not facts.get("is_compaction_turn")
            ):
                self.store.resolve_thread_anomalies(thread_id)
            elif facts["status"] == "active":
                active_anom_kinds = {
                    str(anom["kind"]) for anom in facts["anomalies"]
                }
                if recovery_res.get("synthetic_p0_detail"):
                    active_anom_kinds.add("hard_error")
                stale_kinds = [
                    kind
                    for kind in ANOMALY_EVENT_TYPES
                    if kind not in active_anom_kinds
                ]
                if stale_kinds:
                    self.store.resolve_thread_anomalies(
                        thread_id, event_types=stale_kinds
                    )

            completed_transition = (
                bool(diff.get("new_completed_turn"))
                or (diff["prev_status"] == "active" and diff["new_status"] == "idle")
            )
            turn_id = str(facts.get("latest_turn_id") or "").strip()
            # 具备明确 latest_turn_id 时按回合永久去重（cooldown_seconds=None），防止状态抖动在 60s 后重复触发同一回合播报
            milestone_cooldown: Optional[int] = None if turn_id else 60
            if (
                self.config.push_milestones
                and completed_transition
                and not facts["anomalies"]
                and not recovery_res["suppress_milestone"]
            ):
                milestone = self.store.record_event_if_not_cooled_down(
                    thread_id=thread_id,
                    severity="P2",
                    event_type="milestone",
                    dedup_key=f"{thread_id}:milestone:{turn_id}",
                    payload={
                        "short_id": thread_id[:8],
                        "name": facts.get("name"),
                        "detail": "当前回合已完成并转入空闲",
                        **({"completed_turn_id": turn_id} if turn_id else {}),
                        **(
                            {
                                "is_high_priority": True,
                                "priority_focus_names": matched_focus_names,
                            }
                            if is_high_priority
                            else {}
                        ),
                    },
                    cooldown_seconds=milestone_cooldown,
                )
                if milestone is not None:
                    events_created += 1
            elif (
                is_high_priority
                and self.config.high_priority_push_milestones
                and completed_transition
                and not facts["anomalies"]
                and not recovery_res["suppress_milestone"]
            ):
                # 高优会话正常回合完成后主动推送阶段进展卡（经过 pusher 30s 稳定窗 + 夜间静默保护）
                pri_milestone = self.store.record_event_if_not_cooled_down(
                    thread_id=thread_id,
                    severity="P2",
                    event_type="priority_milestone",
                    dedup_key=f"{thread_id}:priority_milestone:{turn_id}",
                    payload={
                        "short_id": thread_id[:8],
                        "name": facts.get("name"),
                        "detail": "高优会话本轮已完成并转入空闲",
                        **({"completed_turn_id": turn_id} if turn_id else {}),
                        "is_high_priority": True,
                        "priority_focus_names": matched_focus_names,
                    },
                    cooldown_seconds=milestone_cooldown,
                )
                if pri_milestone is not None:
                    events_created += 1

            # 仅在 4 类关键节点按预算触发 Layer 2 摘要，控制 token 消耗与单轮耗时
            if should_summarize and summaries_refreshed < max_summaries_per_cycle:
                last_sum_at = diff.get("summary_updated_at") or 0
                heartbeat_interval = (
                    self.config.high_priority_summary_heartbeat_seconds
                    if is_high_priority
                    else self.config.summary_heartbeat_seconds
                )
                heartbeat_due = (
                    facts["status"] == "active"
                    and diff["has_new_items"]
                    and (now_ts - last_sum_at >= heartbeat_interval)
                )
                need_summary = (
                    not diff["bootstrap_done"]
                    or completed_transition
                    or bool(
                        facts["anomalies"]
                        and (diff["has_new_items"] or thread_events_created > 0)
                        and (now_ts - last_sum_at >= 60)
                    )
                    or heartbeat_due
                    or (thread_id in dirty_ids and diff["has_new_items"])
                )
                if need_summary:
                    summary_res = self.summarizer.summarize_session(
                        facts=facts,
                        active_subagents=active_sub_facts,
                        force_bootstrap=not diff["bootstrap_done"],
                    )
                    if summary_res is not None:
                        summaries_refreshed += 1

        followup_result: Optional[dict[str, Any]] = None
        if should_followup:
            followup_result = evaluate_followup_reminders(
                self.store,
                self.config,
                now_ts=now_ts,
                exclude_thread_id=bound_router_tid,
            )
            events_created += int(followup_result.get("events_created") or 0)

        priority_result: Optional[dict[str, Any]] = None
        if should_priority:
            # 传入 now_ts=None 让高优评估与后台精判/深扫失败退避使用实时墙钟，避免慢对账起始时间击穿 120s 退避
            priority_result = self.priority_manager.evaluate_cycle(
                now_ts=None,
                exclude_thread_id=bound_router_tid,
                allow_llm_scan=True,
                async_scan=async_priority_scan,
            )
            events_created += int(priority_result.get("events_created") or 0)

        push_result: Optional[dict[str, Any]] = None
        if should_push:
            push_result = self.pusher.flush_pending_events()

        schedule_result: Optional[dict[str, Any]] = None
        if should_schedule:
            pushed_this_cycle = bool(
                push_result and int(push_result.get("pushed_count") or 0) > 0
            )
            schedule_result = self.scheduler.process_due_schedules(
                now_ts=now_ts,
                allow_dispatch=not pushed_this_cycle,
            )

        self._baseline_initialized = True
        elapsed_ms = round((time.perf_counter() - start_clock) * 1000.0, 1)
        return {
            "elapsed_ms": elapsed_ms,
            "loaded_threads": len(loaded_ids),
            "managed_sessions": managed_count,
            "events_created": events_created,
            "summaries_refreshed": summaries_refreshed,
            "recoveries_triggered": recoveries_triggered,
            "followup_result": followup_result,
            "priority_result": priority_result,
            "push_result": push_result,
            "schedule_result": schedule_result,
            "keepalive_result": keepalive_result,
            "mcp_sync_result": mcp_sync_result,
        }

    def stop(self) -> None:
        """请求优雅停止常驻循环并关闭连接。"""
        self._stop_event.set()
        self._wake_event.set()
        self.keepalive.close()
        if hasattr(self.client, "close"):
            self.client.close()

    def run_forever(self) -> None:
        """常驻运行主循环：断线自动指数退避重连，周期执行只读对账。"""
        backoff_s = 1.0
        while not self._stop_event.is_set():
            try:
                if not self.client.is_connected:
                    LOGGER.info("连接本地 app-server: %s", self.config.app_server_sock)
                    self.client.connect()
                    self._router_subscribed_tid = None
                    self._mcp_sync_failed_fp = None
                    self.keepalive.reset()
                    backoff_s = 1.0
                stats = self.reconcile_once()
                pushed_count = (stats.get("push_result") or {}).get("pushed_count", 0)
                scheduled_count = (stats.get("schedule_result") or {}).get(
                    "triggered_count", 0
                )
                keepalive_info = stats.get("keepalive_result") or {}
                priority_info = stats.get("priority_result") or {}
                LOGGER.info(
                    "对账完成: managed=%d events=%d summaries=%d recoveries=%d pushed=%d scheduled=%d pri_match=%d pri_todos=%d pri_bg=%d keepalive_sub=%d keepalive_ans=%d elapsed=%.1fms",
                    stats["managed_sessions"],
                    stats["events_created"],
                    stats["summaries_refreshed"],
                    stats["recoveries_triggered"],
                    pushed_count,
                    scheduled_count,
                    int(priority_info.get("matches_run", 0))
                    + int(priority_info.get("matches_started_bg", 0)),
                    priority_info.get("todos_created", 0),
                    priority_info.get("scans_started_bg", 0),
                    keepalive_info.get("subscribed_count", 0),
                    keepalive_info.get("answered_count", 0),
                    stats["elapsed_ms"],
                )
                wait_timeout = self.config.reconcile_interval_seconds
                if self.config.enable_auto_recovery:
                    next_retry_at = self.store.next_recovery_retry_at()
                    if next_retry_at is not None:
                        wait_timeout = min(
                            wait_timeout, max(1.0, next_retry_at - time.time())
                        )
                if self.config.enable_scheduler:
                    next_schedule_at = self.store.next_schedule_wake_at()
                    if next_schedule_at is not None:
                        wait_timeout = min(
                            wait_timeout, max(0.5, next_schedule_at - time.time())
                        )
                self._wake_event.wait(timeout=wait_timeout)
                self._wake_event.clear()
            except Exception as exc:
                LOGGER.warning("Daemon 循环异常，%.1fs 后重试: %s", backoff_s, exc)
                try:
                    self.client.close()
                except Exception:
                    pass
                self._stop_event.wait(timeout=backoff_s)
                backoff_s = min(backoff_s * 2.0, 30.0)
