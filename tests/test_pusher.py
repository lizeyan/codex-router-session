"""测试空闲 turn/start 主动推送引擎：优先级聚合、忙态推迟、未加载恢复与 P0 自愈推送。"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from codex_router.app_server import RpcError
from codex_router.config import RouterConfig
from codex_router.daemon import RouterDaemon
from codex_router.pusher import ProactivePusher, format_push_user_line
from codex_router.router_session import (
    BUILTIN_PINNED_SECTION_ID,
    BUILTIN_PINNED_SECTION_NAME,
    RouterSessionManager,
)
from codex_router.store import RouterStore


class FakePushClient:
    """模拟 app-server 对 Router 会话的只读探活、resume、重建与 turn/start 推送。"""

    def __init__(
        self,
        *,
        router_status: str = "idle",
        router_exists: bool = True,
        router_archived: bool = False,
        inject_supported: bool = True,
    ) -> None:
        self.is_connected = True
        self.router_status = router_status
        self.router_exists = router_exists
        self.router_archived = router_archived
        self.inject_supported = inject_supported
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._seq = 0

    def request(
        self, method: str, params: dict[str, Any], timeout: float = 20.0
    ) -> dict[str, Any]:
        self.calls.append((method, params))
        if method == "thread/read":
            if not self.router_exists:
                raise RpcError(method, {"code": -32004, "message": "not found"})
            return {
                "thread": {
                    "id": params["threadId"],
                    "name": "Codex Router",
                    "cwd": "/tmp/router",
                    "archived": self.router_archived,
                    "status": {"type": self.router_status, "activeFlags": []},
                }
            }
        if method == "thread/resume":
            self.router_status = "idle"
            return {"thread": {"id": params["threadId"]}}
        if method == "thread/start":
            self._seq += 1
            self.router_exists = True
            self.router_archived = False
            self.router_status = "idle"
            return {
                "thread": {
                    "id": f"router-healed-{self._seq:04d}",
                    "cwd": params["cwd"],
                    "archived": False,
                    "status": {"type": "idle", "activeFlags": []},
                }
            }
        if method in ("thread/name/set", "thread/section/move"):
            return {}
        if method == "threadSection/list":
            return {
                "data": [
                    {
                        "id": BUILTIN_PINNED_SECTION_ID,
                        "name": BUILTIN_PINNED_SECTION_NAME,
                        "appearance": None,
                    }
                ],
                "nextCursor": None,
            }
        if method == "thread/list":
            return {"data": [], "nextCursor": None}
        if method == "plugin/installed":
            return {
                "marketplaces": [
                    {
                        "name": "personal",
                        "plugins": [
                            {"id": "codex-router@personal", "enabled": True},
                            {"id": "workspace-sync@personal", "enabled": True},
                        ],
                    }
                ]
            }
        if method == "thread/settings/update":
            return {}
        if method == "thread/inject_items":
            if not self.inject_supported:
                raise RpcError(method, {"code": -32601, "message": "Method not found"})
            return {}
        if method == "turn/start":
            return {"turn": {"id": "push-turn-777"}}
        raise AssertionError(f"Unexpected RPC: {method} {params}")

    def close(self) -> None:
        self.is_connected = False


class ProactivePusherTest(unittest.TestCase):
    """验证主动推送在空闲、忙态、未加载、未绑定与误删 P0 场景下的精确行为。"""

    def setUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp_dir.name)
        self.db_path = self.tmp_root / "state.sqlite"
        self.config = RouterConfig(
            db_path=self.db_path,
            router_cwd=self.tmp_root / "router-home",
            cards_output_dir=self.tmp_root / "cards",
            push_settle_seconds=30,
            push_milestones=True,
        )
        self.store = RouterStore(self.db_path)
        now_ts = int(time.time())
        for tid, title in (
            ("sess-alpha-0001", "重构告警网关"),
            ("sess-beta-0002", "ACC CPU 切窗修复"),
        ):
            self.store.upsert_session_facts(
                thread_id=tid,
                parent_thread_id=None,
                name=title,
                preview=title,
                cwd="/repo/demo",
                git_branch="main",
                source_kind="vscode",
                status="active",
                active_flags=[],
                active_turn_id="t1",
                has_unread=False,
                last_activity_at=now_ts,
                consecutive_fails=0,
                last_seen_item_id="i1",
                facts={},
            )

    def tearDown(self) -> None:
        self._tmp_dir.cleanup()

    def test_idle_push_orders_p0_first_and_marks_pushed(self) -> None:
        """空闲推送按 P0>P1>P2 合并为单行前缀，使用 router_proactive_push 并原子标记 pushed。"""
        self.store.set_meta("router_thread_id", "router-live-0001")
        # sess-beta-0002 已进入 idle，milestone 事件度过稳定观察窗后可推送
        self.store.apply_realtime_status("sess-beta-0002", status="idle", active_flags=[])
        self.store.record_event_if_not_cooled_down(
            thread_id="sess-beta-0002",
            severity="P2",
            event_type="milestone",
            dedup_key="m1",
            payload={"detail": "回归测试通过并转入空闲"},
        )
        self.store.record_event_if_not_cooled_down(
            thread_id="sess-alpha-0001",
            severity="P0",
            event_type="hard_error",
            dedup_key="e1",
            payload={"detail": "contextWindowExceeded"},
        )

        fake_client = FakePushClient(router_status="idle")
        pusher = ProactivePusher(fake_client, self.store, self.config)
        res = pusher.flush_pending_events(now_ts=time.time() + 35)

        self.assertEqual(res["action"], "pushed")
        self.assertEqual(res["pushed_count"], 2)
        self.assertEqual(res["push_turn_id"], "push-turn-777")
        self.assertEqual(res["link_injection_mode"], "developer_inject")
        # 用户气泡保持极简纯文本（不把长 URL 暴露在灰气泡中），完整深链通过隐形 developer 项注入
        self.assertTrue(
            res["push_line"].startswith(
                "🔔 [Router 推送 · 2 条] P0 重构告警网关(sess-alp)"
            )
        )
        self.assertIn("P2 ACC CPU 切窗修复(sess-bet)", res["push_line"])
        self.assertNotIn("codex://threads/", res["push_line"])

        methods = [method for method, _ in fake_client.calls]
        self.assertIn("thread/inject_items", methods)
        self.assertLess(methods.index("thread/inject_items"), methods.index("turn/start"))
        inject_calls = [
            params for method, params in fake_client.calls if method == "thread/inject_items"
        ]
        self.assertEqual(len(inject_calls), 1)
        dev_item = inject_calls[0]["items"][0]
        self.assertEqual(dev_item["role"], "developer")
        dev_text = dev_item["content"][0]["text"]
        self.assertIn(
            "[重构告警网关](codex://threads/sess-alpha-0001)",
            dev_text,
        )
        self.assertIn(
            "[ACC CPU 切窗修复](codex://threads/sess-beta-0002)",
            dev_text,
        )

        turn_calls = [params for method, params in fake_client.calls if method == "turn/start"]
        self.assertEqual(len(turn_calls), 1)
        self.assertEqual(turn_calls[0]["turnTrigger"], "router_proactive_push")
        self.assertEqual(turn_calls[0]["disabledPluginIds"], ["workspace-sync@personal"])
        self.assertEqual(self.store.get_meta("last_push_turn_id"), "push-turn-777")
        # 已推送事件不再出现在 pending 队列中
        self.assertEqual(pusher.flush_pending_events(now_ts=time.time() + 40)["action"], "noop")

    def test_busy_router_defers_without_interrupting(self) -> None:
        """用户正在 Router 会话对话（active）时绝不打断，保留 pending 等待合并。"""
        self.store.set_meta("router_thread_id", "router-live-0001")
        self.store.apply_realtime_status(
            "sess-alpha-0001", status="active", active_flags=["waitingOnApproval"]
        )
        self.store.record_event_if_not_cooled_down(
            thread_id="sess-alpha-0001",
            severity="P1",
            event_type="human_block_timeout",
            dedup_key="b1",
            payload={"detail": "waitingOnApproval 超时 6m"},
        )
        fake_client = FakePushClient(router_status="active")
        pusher = ProactivePusher(fake_client, self.store, self.config)
        res = pusher.flush_pending_events(now_ts=time.time() + 35)

        self.assertEqual(res["action"], "deferred")
        self.assertEqual(res["reason"], "router_busy")
        self.assertEqual(res["pushed_count"], 0)
        self.assertEqual(
            len([method for method, _ in fake_client.calls if method == "turn/start"]),
            0,
        )
        self.assertEqual(len(self.store.list_pending_events_for_push()), 1)

    def test_not_loaded_router_resumes_before_turn_start(self) -> None:
        """Router 会话处于 notLoaded 时先 thread/resume 再 turn/start。"""
        self.store.set_meta("router_thread_id", "router-live-0001")
        # 模拟 sess-alpha-0001 确实处于静默超时状态
        self.store.upsert_session_facts(
            thread_id="sess-alpha-0001",
            parent_thread_id=None,
            name="重构告警网关",
            preview="重构告警网关",
            cwd="/repo/demo",
            git_branch="main",
            source_kind="vscode",
            status="active",
            active_flags=[],
            active_turn_id="t1",
            has_unread=False,
            last_activity_at=int(time.time()) - 900,
            consecutive_fails=0,
            last_seen_item_id="i1",
            facts={},
        )
        self.store.record_event_if_not_cooled_down(
            thread_id="sess-alpha-0001",
            severity="P1",
            event_type="silent_hang",
            dedup_key="h1",
            payload={"detail": "静默 12m"},
        )
        fake_client = FakePushClient(router_status="notLoaded")
        pusher = ProactivePusher(fake_client, self.store, self.config)
        res = pusher.flush_pending_events(now_ts=time.time() + 35)

        self.assertEqual(res["action"], "pushed")
        methods = [method for method, _ in fake_client.calls]
        self.assertIn("thread/resume", methods)
        self.assertLess(methods.index("thread/resume"), methods.index("turn/start"))

    def test_settle_window_defers_p1_and_live_revalidation_expires_recovered_events(self) -> None:
        """P1/P2 受 30s 观察窗延迟（P0 立即推），且已自愈的 retry_loop 与重激活 milestone 自动过期不推送。"""
        self.store.set_meta("router_thread_id", "router-live-0001")
        base_ts = time.time()

        # sess-alpha-0001 正在经历连续 6 次失败
        self.store.upsert_session_facts(
            thread_id="sess-alpha-0001",
            parent_thread_id=None,
            name="重构告警网关",
            preview="重构告警网关",
            cwd="/repo/demo",
            git_branch="main",
            source_kind="vscode",
            status="active",
            active_flags=[],
            active_turn_id="t1",
            has_unread=False,
            last_activity_at=int(base_ts),
            consecutive_fails=6,
            last_seen_item_id="i1",
            facts={},
        )
        self.store.record_event_if_not_cooled_down(
            thread_id="sess-alpha-0001",
            severity="P1",
            event_type="retry_loop",
            dedup_key="rl-1",
            payload={"detail": "连续 6 次失败"},
        )
        # sess-beta-0002 已重新变为 active，历史 milestone 应失效
        self.store.record_event_if_not_cooled_down(
            thread_id="sess-beta-0002",
            severity="P2",
            event_type="milestone",
            dedup_key="ms-stale",
            payload={"detail": "旧完成通知"},
        )

        fake_client = FakePushClient(router_status="idle")
        pusher = ProactivePusher(fake_client, self.store, self.config)
        # 第 1 次（刚产生 5 秒）：stale milestone 被标 expired，retry_loop 留在 settling
        res_settle = pusher.flush_pending_events(now_ts=base_ts + 5)
        self.assertEqual(res_settle["action"], "deferred")
        self.assertEqual(res_settle["reason"], "settling")
        self.assertEqual(res_settle["expired_count"], 1)
        self.assertEqual(res_settle["settling_count"], 1)

        # 观察窗期间 sess-alpha-0001 自己恢复了（consecutive_fails 归零）
        self.store.upsert_session_facts(
            thread_id="sess-alpha-0001",
            parent_thread_id=None,
            name="重构告警网关",
            preview="重构告警网关",
            cwd="/repo/demo",
            git_branch="main",
            source_kind="vscode",
            status="active",
            active_flags=[],
            active_turn_id="t1",
            has_unread=False,
            last_activity_at=int(base_ts + 20),
            consecutive_fails=0,
            last_seen_item_id="i2",
            facts={},
        )
        res_expired = pusher.flush_pending_events(now_ts=base_ts + 35)
        self.assertEqual(res_expired["action"], "noop")
        self.assertEqual(res_expired["reason"], "all_events_expired")
        self.assertEqual(res_expired["expired_count"], 1)
        self.assertEqual(
            len([method for method, _ in fake_client.calls if method == "turn/start"]),
            0,
        )

    def test_deleted_router_auto_heals_on_p0_only_and_skips_when_unbound(self) -> None:
        """从未初始化（unbound）时静默跳过；已绑定但被删时，遇 P0 自动自愈并推送。"""
        self.store.record_event_if_not_cooled_down(
            thread_id="sess-alpha-0001",
            severity="P0",
            event_type="hard_error",
            dedup_key="p0_unbound",
            payload={"detail": "unauthorized"},
        )
        # 未绑定任何 router_thread_id -> 不擅自创建会话
        client_unbound = FakePushClient(router_exists=False)
        pusher_unbound = ProactivePusher(client_unbound, self.store, self.config)
        skip_res = pusher_unbound.flush_pending_events()
        self.assertEqual(skip_res["action"], "skipped")
        self.assertEqual(skip_res["reason"], "router_unbound")

        # 曾绑定但被用户误删 -> 遇 P0 自动重建并成功送达推送
        self.store.set_meta("router_thread_id", "router-deleted-0001")
        client_deleted = FakePushClient(router_exists=False)
        manager = RouterSessionManager(client_deleted, self.store, self.config)
        pusher_heal = ProactivePusher(client_deleted, self.store, self.config, manager)
        heal_res = pusher_heal.flush_pending_events()

        self.assertEqual(heal_res["action"], "pushed")
        self.assertEqual(heal_res["router_thread_id"], "router-healed-0001")
        self.assertTrue(heal_res["healed_router"]["created"])
        self.assertEqual(self.store.get_meta("router_thread_id"), "router-healed-0001")

    def test_daemon_wakes_immediately_when_router_becomes_idle(self) -> None:
        """当全局广播告知 Router 从忙态变为 idle 时，Daemon 应立即唤醒以冲刷积压推送。"""
        self.store.set_meta("router_thread_id", "router-live-0001")
        daemon = RouterDaemon(
            self.config, store=self.store, client=FakePushClient(router_status="idle")
        )
        self.assertFalse(daemon._wake_event.is_set())
        daemon.handle_notification(
            {
                "method": "thread/status/changed",
                "params": {
                    "threadId": "router-live-0001",
                    "status": {"type": "idle", "activeFlags": []},
                },
            }
        )
        self.assertTrue(daemon._wake_event.is_set())
        # Router 自身仍被严格排除在业务会话表之外
        self.assertIsNone(self.store.get_session("router-live-0001"))

    def test_format_push_user_line_truncates_safely(self) -> None:
        """超长多条推送严格截断在单行气泡上限以内，且绝不把 codex://threads 深链拦腰截断。"""
        long_events = [
            {
                "thread_id": f"tid-long-{idx:04d}",
                "severity": "P1",
                "display_title": f"[发布中] 超长标题会话名称示例编号{idx}",
                "payload": {"detail": "非常详细的错误上下文描述信息" * 6},
            }
            for idx in range(5)
        ]
        line = format_push_user_line(
            long_events,
            max_line_chars=180,
            host_id="remote-ssh-discovered:devbox",
        )
        self.assertLessEqual(len(line), 180)
        self.assertTrue(line.endswith("…"))
        self.assertIn(
            "[\\[发布中\\] 超长标题会话名称示例编号0](codex://threads/tid-long-0000?hostId=remote-ssh-discovered%3Adevbox)",
            line,
        )
        # 出现的每个 codex://threads/ 链接都必须以完整的右括号收尾
        self.assertEqual(line.count("codex://threads/"), line.count("?hostId=remote-ssh-discovered%3Adevbox)"))

    def test_idle_push_inherits_remote_host_id_from_router_meta(self) -> None:
        """Daemon/init-router 写入 router_meta.thread_link_host_id 后，隐形 developer 注入自动携带 ?hostId=；不支持 inject 时降级写入用户气泡。"""
        self.store.set_meta("router_thread_id", "router-live-0001")
        self.store.set_meta("thread_link_host_id", "remote-ssh-discovered:devbox")
        self.store.record_event_if_not_cooled_down(
            thread_id="sess-alpha-0001",
            severity="P0",
            event_type="hard_error",
            dedup_key="e-remote-host",
            payload={"detail": "upstream 502"},
        )
        fake_client = FakePushClient(router_status="idle")
        pusher = ProactivePusher(fake_client, self.store, self.config)
        res = pusher.flush_pending_events(now_ts=time.time() + 5)

        self.assertEqual(res["action"], "pushed")
        self.assertEqual(res["link_injection_mode"], "developer_inject")
        self.assertNotIn("codex://threads/", res["push_line"])
        inject_calls = [
            params for method, params in fake_client.calls if method == "thread/inject_items"
        ]
        self.assertEqual(len(inject_calls), 1)
        self.assertIn(
            "[重构告警网关](codex://threads/sess-alpha-0001?hostId=remote-ssh-discovered%3Adevbox)",
            inject_calls[0]["items"][0]["content"][0]["text"],
        )

        # 服务端不支持 thread/inject_items 时，自动降级把完整 Markdown 链接嵌入用户触发语
        self.store.record_event_if_not_cooled_down(
            thread_id="sess-alpha-0001",
            severity="P0",
            event_type="hard_error",
            dedup_key="e-remote-host-fallback",
            payload={"detail": "upstream 503"},
        )
        fallback_client = FakePushClient(router_status="idle", inject_supported=False)
        fallback_pusher = ProactivePusher(fallback_client, self.store, self.config)
        fallback_res = fallback_pusher.flush_pending_events(now_ts=time.time() + 10)
        self.assertEqual(fallback_res["action"], "pushed")
        self.assertEqual(fallback_res["link_injection_mode"], "user_line_fallback")
        self.assertIn(
            "[重构告警网关](codex://threads/sess-alpha-0001?hostId=remote-ssh-discovered%3Adevbox)",
            fallback_res["push_line"],
        )


if __name__ == "__main__":
    unittest.main()
