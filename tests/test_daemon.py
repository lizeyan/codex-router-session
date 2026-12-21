"""测试常驻 RouterDaemon：全局广播处理、只读对账、子代理异常上浮与排除边界。"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from codex_router.config import RouterConfig
from codex_router.daemon import RouterDaemon
from codex_router.store import RouterStore


class FakeDaemonClient:
    """模拟 app-server 全局只读接口，验证 Daemon 对业务会话零 resume、子代理不上浮告警与 Router 保活订阅。"""

    def __init__(self, now_ts: float) -> None:
        self.now_ts = now_ts
        self.is_connected = True
        self.methods_called: list[str] = []
        self.resume_targets: list[str] = []
        self._handler: Any = None
        self.parent_status = "active"
        self.parent_turn_status = "inProgress"
        self.parent_turn_error: Any = None

    def set_notification_handler(self, handler: Any) -> None:
        self._handler = handler

    def request(
        self, method: str, params: dict[str, Any], timeout: float = 30.0
    ) -> dict[str, Any]:
        self.methods_called.append(method)
        if method == "thread/loaded/list":
            return {
                "data": [
                    "parent-top-0001",
                    "sub-child-0001",
                    "router-self-9999",
                    "ephem-temp-0001",
                ]
            }
        if method == "thread/list":
            if params.get("ancestorThreadId") == "parent-top-0001":
                return {
                    "data": [
                        {
                            "id": "sub-child-0001",
                            "status": {"type": "active", "activeFlags": []},
                            "agentNickname": "ExploreSub",
                            "updatedAt": self.now_ts - 900,
                            "source": {
                                "subAgent": {
                                    "thread_spawn": {"parent_thread_id": "parent-top-0001"}
                                }
                            },
                        }
                    ]
                }
            return {
                "data": [
                    {
                        "id": "exec-oneshot-01",
                        "status": {"type": "idle", "activeFlags": []},
                        "updatedAt": self.now_ts - 30,
                        "source": "exec",
                    }
                ]
            }
        if method == "thread/read":
            tid = params["threadId"]
            if tid == "parent-top-0001":
                return {
                    "thread": {
                        "id": tid,
                        "name": "主会话排查任务",
                        "cwd": "/repo/main",
                        "status": {"type": self.parent_status, "activeFlags": []},
                        "updatedAt": self.now_ts - 10,
                        "source": "vscode",
                    },
                    "readState": {"firstUnread": "turn-p1"},
                }
            if tid == "sub-child-0001":
                return {
                    "thread": {
                        "id": tid,
                        "agentNickname": "ExploreSub",
                        "cwd": "/repo/main",
                        "status": {"type": "active", "activeFlags": []},
                        "updatedAt": self.now_ts - 900,
                        "source": {
                            "subAgent": {
                                "thread_spawn": {"parent_thread_id": "parent-top-0001"}
                            }
                        },
                    }
                }
            if tid == "router-self-9999":
                return {
                    "thread": {
                        "id": tid,
                        "name": "Codex Router",
                        "status": {"type": "idle", "activeFlags": []},
                        "updatedAt": self.now_ts,
                        "source": "vscode",
                    }
                }
            if tid == "ephem-temp-0001":
                return {
                    "thread": {
                        "id": tid,
                        "ephemeral": True,
                        "status": {"type": "idle", "activeFlags": []},
                        "updatedAt": self.now_ts,
                        "source": "appServer",
                    }
                }
        if method == "thread/turns/list":
            tid = params["threadId"]
            if tid == "sub-child-0001":
                return {
                    "data": [
                        {
                            "id": "sub-turn-1",
                            "status": "inProgress",
                            "startedAt": self.now_ts - 900,
                        }
                    ]
                }
            return {
                "data": [
                    {
                        "id": "parent-turn-1",
                        "status": self.parent_turn_status
                        if self.parent_status == "active"
                        else "completed",
                        "error": self.parent_turn_error,
                        "startedAt": self.now_ts - 30,
                    }
                ]
            }
        if method == "thread/items/list":
            return {"data": []}
        if method == "thread/resume":
            tid = params["threadId"]
            if tid != "router-self-9999":
                raise AssertionError(f"严禁对业务会话调用 thread/resume: {tid}")
            self.resume_targets.append(tid)
            return {"thread": {"id": tid}}
        if method == "plugin/installed":
            return {"marketplaces": []}
        if method == "thread/settings/update":
            return {}
        if method == "turn/start":
            return {"turn": {"id": "daemon-push-turn-1"}}
        raise AssertionError(f"Unexpected RPC: {method} {params}")

    def close(self) -> None:
        self.is_connected = False


class RouterDaemonTest(unittest.TestCase):
    """验证 Daemon 对账、子代理异常上浮、里程碑事件与实时广播处理。"""

    def setUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp_dir.name) / "state.sqlite"
        self.store = RouterStore(self.db_path)
        self.store.set_meta("router_thread_id", "router-self-9999")
        self.config = RouterConfig(
            db_path=self.db_path,
            enable_summarizer=False,
            silent_hang_seconds=600,
            router_cwd=Path(self._tmp_dir.name) / "router-home",
        )

    def tearDown(self) -> None:
        self._tmp_dir.cleanup()

    def test_reconcile_does_not_escalate_subagent_alerts_and_keeps_router_subscribed(self) -> None:
        """子代理静默卡死仅作状态折叠、不生成用户告警；排除 router/ephemeral/exec，且保活订阅仅针对 Router。"""
        now_ts = time.time()
        fake_client = FakeDaemonClient(now_ts)
        daemon = RouterDaemon(self.config, store=self.store, client=fake_client)

        stats = daemon.reconcile_once(run_summarizer=False)
        self.assertEqual(stats["managed_sessions"], 1)
        self.assertEqual(stats["events_created"], 0)
        self.assertEqual(stats["push_result"]["action"], "noop")
        # 仅对 Router 自身做过一次保活订阅，绝不侵入任何业务会话
        self.assertEqual(fake_client.resume_targets, ["router-self-9999"])

        # 确认被排除会话未入库
        self.assertIsNone(self.store.get_session("router-self-9999"))
        self.assertIsNone(self.store.get_session("ephem-temp-0001"))
        self.assertIsNone(self.store.get_session("exec-oneshot-01"))

        # 子代理仍入库用于父会话折叠展示，但不会产生推给用户的告警
        self.assertIsNotNone(self.store.get_session("sub-child-0001"))
        parent_events = self.store.list_events(thread_id="parent-top-0001")
        self.assertEqual(parent_events, [])

        # 若顶层主会话自身发生 P0 硬异常，则立即建档并推送
        fake_client.parent_turn_status = "failed"
        fake_client.parent_turn_error = {"code": "contextWindowExceeded"}
        stats_p0 = daemon.reconcile_once(run_summarizer=False)
        self.assertEqual(stats_p0["events_created"], 1)
        self.assertEqual(stats_p0["push_result"]["action"], "pushed")
        parent_events = self.store.list_events(thread_id="parent-top-0001")
        self.assertEqual(len(parent_events), 1)
        self.assertEqual(parent_events[0]["severity"], "P0")
        self.assertEqual(parent_events[0]["event_type"], "hard_error")
        self.assertEqual(parent_events[0]["state"], "pushed")

    def test_sync_once_mode_skips_router_subscription(self) -> None:
        """ensure_router_sub=False（如 sync-once）保持绝对零 thread/resume 只读。"""
        now_ts = time.time()
        fake_client = FakeDaemonClient(now_ts)
        daemon = RouterDaemon(self.config, store=self.store, client=fake_client)
        daemon.reconcile_once(run_summarizer=False, run_pusher=False, ensure_router_sub=False)
        self.assertEqual(fake_client.resume_targets, [])

    def test_handle_global_broadcast_updates_status_and_unread(self) -> None:
        """全局 WebSocket 广播应即时同步状态、未读标记与用户改名。"""
        now_ts = time.time()
        fake_client = FakeDaemonClient(now_ts)
        daemon = RouterDaemon(self.config, store=self.store, client=fake_client)
        daemon.reconcile_once(run_summarizer=False)

        daemon.handle_notification(
            {
                "method": "thread/status/changed",
                "params": {
                    "threadId": "parent-top-0001",
                    "status": {"type": "idle", "activeFlags": []},
                },
            }
        )
        daemon.handle_notification(
            {
                "method": "thread/readState/changed",
                "params": {
                    "threadId": "parent-top-0001",
                    "readState": {"firstUnread": None},
                },
            }
        )
        sess = self.store.get_session("parent-top-0001")
        assert sess is not None
        self.assertEqual(sess["status"], "idle")
        self.assertFalse(sess["has_unread"])


if __name__ == "__main__":
    unittest.main()
