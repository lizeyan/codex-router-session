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
from codex_router.app_server import RpcError


class FakeDaemonClient:
    """模拟 app-server 全局接口，验证 Daemon 活跃会话保活挂载、子代理不上浮告警与 Router 常驻订阅。"""

    def __init__(self, now_ts: float) -> None:
        self.now_ts = now_ts
        self.is_connected = True
        self.methods_called: list[str] = []
        self.resume_targets: list[str] = []
        self.keepalive_resume_targets: list[str] = []
        self.unsubscribed_targets: list[str] = []
        self._handler: Any = None
        self._server_req_handler: Any = None
        self.parent_status = "active"
        self.parent_turn_status = "inProgress"
        self.parent_turn_error: Any = None
        self.parent_turn_id = "parent-turn-1"
        self.parent_active_flags: list[str] = []
        self.parent_updated_at: float = now_ts - 10
        self.sub_status = "active"
        self.sub_updated_at: float = now_ts - 900
        self.grandchild_active = False
        self.grandchild_updated_at: float = now_ts - 5
        self.truncate_descendants = False
        # 可选模拟：首次 thread/read 返回旧状态（如 systemError），后续重读返回新状态（active）
        self.parent_status_sequence: list[str] = []
        self.thread_read_counts: dict[str, int] = {}
        self.parent_items_desc: list[dict[str, Any]] = []
        self.router_status = "idle"
        self.mcp_config_entry: dict[str, Any] = {
            "command": "/usr/bin/python3",
            "args": ["-m", "codex_router", "mcp"],
            "env": {"CODEX_ROUTER_MCP_REV": "stale-rev"},
        }
        self.fail_mcp_reload = False
        self.mcp_reload_count = 0

    def set_notification_handler(self, handler: Any) -> None:
        self._handler = handler

    def set_server_request_handler(self, handler: Any) -> None:
        self._server_req_handler = handler

    def respond_server_request(self, request_id: Any, result: dict[str, Any]) -> None:
        pass

    def request(
        self, method: str, params: dict[str, Any], timeout: float = 30.0
    ) -> dict[str, Any]:
        self.methods_called.append(method)
        if method == "thread/loaded/list":
            loaded = [
                "parent-top-0001",
                "sub-child-0001",
                "router-self-9999",
                "ephem-temp-0001",
            ]
            if self.grandchild_active:
                loaded.append("sub-grandchild-0001")
            return {"data": loaded}
        if method == "thread/list":
            if params.get("ancestorThreadId") == "parent-top-0001":
                if self.truncate_descendants:
                    return {"data": []}
                return {
                    "data": [
                        {
                            "id": "sub-child-0001",
                            "status": {"type": self.sub_status, "activeFlags": []},
                            "agentNickname": "ExploreSub",
                            "updatedAt": self.sub_updated_at,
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
            self.thread_read_counts[tid] = self.thread_read_counts.get(tid, 0) + 1
            if tid == "parent-top-0001":
                if self.parent_status_sequence:
                    current_status = self.parent_status_sequence.pop(0)
                else:
                    current_status = self.parent_status
                return {
                    "thread": {
                        "id": tid,
                        "name": "主会话排查任务",
                        "cwd": "/repo/main",
                        "status": {
                            "type": current_status,
                            "activeFlags": list(self.parent_active_flags),
                        },
                        "updatedAt": self.parent_updated_at,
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
                        "status": {"type": self.sub_status, "activeFlags": []},
                        "updatedAt": self.sub_updated_at,
                        "source": {
                            "subAgent": {
                                "thread_spawn": {"parent_thread_id": "parent-top-0001"}
                            }
                        },
                    }
                }
            if tid == "sub-grandchild-0001":
                return {
                    "thread": {
                        "id": tid,
                        "agentNickname": "NestedSub",
                        "cwd": "/repo/main",
                        "status": {"type": "active", "activeFlags": []},
                        "updatedAt": self.grandchild_updated_at,
                        "source": {
                            "subAgent": {
                                "thread_spawn": {"parent_thread_id": "sub-child-0001"}
                            }
                        },
                    }
                }
            if tid == "router-self-9999":
                return {
                    "thread": {
                        "id": tid,
                        "name": "Codex Router",
                        "status": {"type": self.router_status, "activeFlags": []},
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
                            "status": "inProgress" if self.sub_status == "active" else "completed",
                            "startedAt": self.sub_updated_at,
                        }
                    ]
                }
            if tid == "sub-grandchild-0001":
                return {
                    "data": [
                        {
                            "id": "sub-gc-turn-1",
                            "status": "inProgress",
                            "startedAt": self.grandchild_updated_at,
                        }
                    ]
                }
            return {
                "data": [
                    {
                        "id": self.parent_turn_id,
                        "status": self.parent_turn_status,
                        "error": self.parent_turn_error,
                        "startedAt": self.now_ts - 30,
                    }
                ]
            }
        if method == "thread/items/list":
            if params.get("threadId") == "parent-top-0001" and params.get("sortDirection") == "desc":
                return {"data": list(self.parent_items_desc)}
            return {"data": []}
        if method == "thread/resume":
            tid = params["threadId"]
            if tid == "router-self-9999":
                self.resume_targets.append(tid)
            else:
                if not params.get("excludeTurns"):
                    raise AssertionError(f"业务会话保活挂载必须使用 excludeTurns=True: {params}")
                self.keepalive_resume_targets.append(tid)
            return {"thread": {"id": tid}}
        if method == "thread/unsubscribe":
            self.unsubscribed_targets.append(params["threadId"])
            return {}
        if method == "plugin/installed":
            return {"marketplaces": []}
        if method == "thread/settings/update":
            return {}
        if method == "thread/inject_items":
            return {}
        if method == "turn/start":
            return {"turn": {"id": "daemon-push-turn-1"}}
        if method == "config/read":
            if self.fail_mcp_reload:
                raise RpcError(method, {"code": -32601, "message": "Method not found"})
            return {"config": {"mcp_servers": {"codex_router": dict(self.mcp_config_entry)}}}
        if method == "config/batchWrite":
            if self.fail_mcp_reload:
                raise RpcError(method, {"code": -32601, "message": "Method not found"})
            for edit in params.get("edits") or []:
                if edit.get("keyPath") == "mcp_servers.codex_router.env.CODEX_ROUTER_MCP_REV":
                    env = dict(self.mcp_config_entry.get("env") or {})
                    env["CODEX_ROUTER_MCP_REV"] = edit.get("value")
                    self.mcp_config_entry["env"] = env
            return {"status": "ok"}
        if method == "config/mcpServer/reload":
            if self.fail_mcp_reload:
                raise RpcError(method, {"code": -32601, "message": "Method not found"})
            self.mcp_reload_count += 1
            return {}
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
            cards_output_dir=Path(self._tmp_dir.name) / "cards",
        )

    def tearDown(self) -> None:
        self._tmp_dir.cleanup()

    def test_reconcile_does_not_escalate_subagent_alerts_and_keeps_router_subscribed(self) -> None:
        """子代理静默卡死仅作状态折叠、不生成用户告警；排除 router/ephemeral/exec，并同时为 Router 与活跃业务/子代理线程维护保活订阅。"""
        now_ts = time.time()
        fake_client = FakeDaemonClient(now_ts)
        daemon = RouterDaemon(self.config, store=self.store, client=fake_client)

        stats = daemon.reconcile_once(run_summarizer=False)
        self.assertEqual(stats["managed_sessions"], 1)
        self.assertEqual(stats["events_created"], 0)
        self.assertEqual(stats["push_result"]["action"], "noop")
        # Router 自身保活一次，且活跃的顶层主会话与活跃子代理均以 excludeTurns=True 挂载离线保活
        self.assertEqual(fake_client.resume_targets, ["router-self-9999"])
        self.assertEqual(
            sorted(fake_client.keepalive_resume_targets),
            ["parent-top-0001", "sub-child-0001"],
        )

        # 确认被排除会话未入库
        self.assertIsNone(self.store.get_session("router-self-9999"))
        self.assertIsNone(self.store.get_session("ephem-temp-0001"))
        self.assertIsNone(self.store.get_session("exec-oneshot-01"))

        # 子代理仍入库用于父会话折叠展示，但不会产生推给用户的告警
        self.assertIsNotNone(self.store.get_session("sub-child-0001"))
        parent_events = self.store.list_events(thread_id="parent-top-0001")
        self.assertEqual(parent_events, [])

        # 若顶层主会话自身发生不可自动恢复的 Tier 4 硬异常，则立即建档并推送 P0
        fake_client.parent_turn_status = "failed"
        fake_client.parent_turn_error = {
            "codexErrorInfo": "usageLimitExceeded",
            "message": "quota exceeded",
        }
        stats_p0 = daemon.reconcile_once(run_summarizer=False)
        self.assertEqual(stats_p0["events_created"], 1)
        self.assertEqual(stats_p0["push_result"]["action"], "pushed")
        parent_events = self.store.list_events(thread_id="parent-top-0001")
        self.assertEqual(len(parent_events), 1)
        self.assertEqual(parent_events[0]["severity"], "P0")
        self.assertEqual(parent_events[0]["event_type"], "hard_error")
        self.assertEqual(parent_events[0]["state"], "pushed")

    def test_sync_once_mode_skips_router_subscription(self) -> None:
        """sync-once 模式（ensure_router_sub=False 且 run_keepalive=False）保持绝对零 thread/resume 只读。"""
        now_ts = time.time()
        fake_client = FakeDaemonClient(now_ts)
        daemon = RouterDaemon(self.config, store=self.store, client=fake_client)
        daemon.reconcile_once(
            run_summarizer=False,
            run_pusher=False,
            run_keepalive=False,
            ensure_router_sub=False,
        )
        self.assertEqual(fake_client.resume_targets, [])
        self.assertEqual(fake_client.keepalive_resume_targets, [])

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

    def test_stale_system_error_snapshot_with_in_progress_turn_no_phantom_p0(self) -> None:
        """首读命中旧 systemError 但最新回合已无错 inProgress 时，不生成幽灵 P0 并修正库内状态。"""
        now_ts = time.time()
        fake_client = FakeDaemonClient(now_ts)
        fake_client.parent_status = "active"
        fake_client.parent_status_sequence = ["systemError", "active"]
        fake_client.parent_turn_status = "inProgress"
        fake_client.parent_turn_error = None
        daemon = RouterDaemon(self.config, store=self.store, client=fake_client)

        stats = daemon.reconcile_once(run_summarizer=False, run_pusher=False)
        self.assertEqual(stats["events_created"], 0)
        self.assertEqual(self.store.list_events(thread_id="parent-top-0001"), [])
        sess = self.store.get_session("parent-top-0001")
        assert sess is not None
        self.assertEqual(sess["status"], "active")

    def test_same_failed_turn_alerts_once_and_ephemeral_read_is_cached(self) -> None:
        """同一失败 turn_id 冷却过期后不得重复推送 P0，且已识别的 ephemeral 线程不重复 thread/read。"""
        now_ts = time.time()
        short_cooldown_cfg = RouterConfig(
            db_path=self.db_path,
            enable_summarizer=False,
            alert_cooldown_seconds=0,
            silent_hang_seconds=600,
            router_cwd=Path(self._tmp_dir.name) / "router-home",
            cards_output_dir=Path(self._tmp_dir.name) / "cards",
        )
        fake_client = FakeDaemonClient(now_ts)
        fake_client.parent_status = "systemError"
        fake_client.parent_turn_id = "turn-fail-once-001"
        fake_client.parent_turn_status = "failed"
        fake_client.parent_turn_error = {"codexErrorInfo": "unauthorized", "message": "401"}
        daemon = RouterDaemon(short_cooldown_cfg, store=self.store, client=fake_client)

        stats1 = daemon.reconcile_once(run_summarizer=False, run_pusher=False)
        self.assertEqual(stats1["events_created"], 1)
        self.assertEqual(fake_client.thread_read_counts.get("ephem-temp-0001"), 1)

        # 把已告警事件时间拨回 1 小时前，验证即使超过冷却窗口，同一失败回合仍不重复告警
        with self.store._connect() as conn:
            conn.execute("UPDATE session_events SET created_at = created_at - 3600")

        # 第二轮即使 alert_cooldown_seconds=0，同一失败回合绝不重复建 P0，且不再重读已知 ephemeral 线程
        stats2 = daemon.reconcile_once(run_summarizer=False, run_pusher=False)
        self.assertEqual(stats2["events_created"], 0)
        self.assertEqual(len(self.store.list_events(thread_id="parent-top-0001")), 1)
        self.assertEqual(fake_client.thread_read_counts.get("ephem-temp-0001"), 1)

        # 若后续产生了新的失败回合，则应立即生成新 P0
        fake_client.parent_turn_id = "turn-fail-once-002"
        stats3 = daemon.reconcile_once(run_summarizer=False, run_pusher=False)
        self.assertEqual(stats3["events_created"], 1)
        self.assertEqual(len(self.store.list_events(thread_id="parent-top-0001")), 2)

    def test_daemon_auto_reloads_mcp_when_code_fingerprint_changes_and_avoids_error_spam(self) -> None:
        """源码指纹变更时 Daemon 应在 Router 空闲时自动刷新 MCP 一次；sync_mcp=False 跳过；RpcError 不死循环刷屏。"""
        from codex_router.router_session import mcp_code_fingerprint

        now_ts = time.time()
        expected_fp = mcp_code_fingerprint()

        # 1) sync_mcp=False（如 sync-once）绝不触发 MCP 刷新
        fake_client = FakeDaemonClient(now_ts)
        daemon = RouterDaemon(self.config, store=self.store, client=fake_client)
        stats_skip = daemon.reconcile_once(
            run_summarizer=False,
            run_pusher=False,
            run_keepalive=False,
            sync_mcp=False,
        )
        self.assertIsNone(stats_skip["mcp_sync_result"])
        self.assertEqual(fake_client.mcp_reload_count, 0)

        # 2) Router 忙时推迟，转空闲后自动刷新一次，后续对账不再重复 reload
        fake_client.router_status = "active"
        stats_busy = daemon.reconcile_once(
            run_summarizer=False, run_pusher=False, run_keepalive=False
        )
        self.assertEqual(stats_busy["mcp_sync_result"]["reason"], "router_busy")
        self.assertEqual(fake_client.mcp_reload_count, 0)

        fake_client.router_status = "idle"
        stats_ok = daemon.reconcile_once(
            run_summarizer=False, run_pusher=False, run_keepalive=False
        )
        self.assertTrue(stats_ok["mcp_sync_result"]["reloaded"])
        self.assertEqual(fake_client.mcp_reload_count, 1)
        self.assertEqual(
            fake_client.mcp_config_entry["env"]["CODEX_ROUTER_MCP_REV"],
            expected_fp,
        )
        self.assertEqual(self.store.get_meta("mcp_code_fingerprint"), expected_fp)

        # 再次对账指纹已最新，不再触发 reload
        stats_noop = daemon.reconcile_once(
            run_summarizer=False, run_pusher=False, run_keepalive=False
        )
        self.assertIsNone(stats_noop["mcp_sync_result"])
        self.assertEqual(fake_client.mcp_reload_count, 1)

        # 3) 当服务端不支持 config/* RPC 报错时，同指纹不再每轮循环刷屏重试
        self.store.set_meta("mcp_code_fingerprint", "old-fp-force-fail")
        failing_client = FakeDaemonClient(now_ts)
        failing_client.fail_mcp_reload = True
        failing_daemon = RouterDaemon(self.config, store=self.store, client=failing_client)
        stats_err1 = failing_daemon.reconcile_once(
            run_summarizer=False, run_pusher=False, run_keepalive=False
        )
        self.assertEqual(stats_err1["mcp_sync_result"]["reason"], "rpc_error")
        calls_after_err1 = failing_client.methods_called.count("config/read")
        self.assertEqual(calls_after_err1, 1)

        stats_err2 = failing_daemon.reconcile_once(
            run_summarizer=False, run_pusher=False, run_keepalive=False
        )
        self.assertIsNone(stats_err2["mcp_sync_result"])
        self.assertEqual(failing_client.methods_called.count("config/read"), 1)

    def test_stale_anomalies_auto_resolve_on_healthy_activity_and_clean_completion(self) -> None:
        """会话恢复健康运行或新回合正常完成后，陈旧 P0/P1 告警自动标记 resolved；仍处于失败态的 P0 不误消解。"""
        now_ts = time.time()
        fake_client = FakeDaemonClient(now_ts)
        daemon = RouterDaemon(self.config, store=self.store, client=fake_client)

        # 先在库中植入两条已推送的历史 P1 异常（模拟早先重试失败和短暂卡滞）
        ev1 = self.store.record_event_if_not_cooled_down(
            thread_id="parent-top-0001",
            severity="P1",
            event_type="retry_loop",
            dedup_key="parent-top-0001:retry_loop:fails_3",
            payload={"detail": "旧重试失败"},
            now_ts=int(now_ts - 3600),
        )
        ev2 = self.store.record_event_if_not_cooled_down(
            thread_id="parent-top-0001",
            severity="P1",
            event_type="silent_hang",
            dedup_key="parent-top-0001:silent_hang:silent_hang",
            payload={"detail": "旧卡滞"},
            now_ts=int(now_ts - 1800),
        )
        assert ev1 and ev2
        self.store.mark_events_pushed([ev1["event_id"], ev2["event_id"]])

        # 1) 父会话当前健康 active -> 旧 P1 自动消解
        daemon.reconcile_once(run_summarizer=False, run_pusher=False, run_keepalive=False)
        self.assertEqual(self.store.list_events(thread_id="parent-top-0001"), [])
        self.assertEqual(
            self.store.has_active_work_or_open_alerts(exclude_thread_id="router-self-9999")[
                "open_alert_count"
            ],
            0,
        )

        # 2) 父会话发生 P0 失败回合，即便 status 转为 idle 但 latest_turn 仍 failed，P0 必须保持打开
        fake_client.parent_status = "idle"
        fake_client.parent_turn_id = "turn-fail-a"
        fake_client.parent_turn_status = "failed"
        fake_client.parent_turn_error = {"codexErrorInfo": "unauthorized", "message": "401"}
        daemon.reconcile_once(run_summarizer=False, run_pusher=False, run_keepalive=False)
        open_evs = self.store.list_events(thread_id="parent-top-0001")
        self.assertEqual(len(open_evs), 1)
        self.assertEqual(open_evs[0]["event_type"], "hard_error")
        self.store.mark_events_pushed([open_evs[0]["event_id"]])
        # 再对账一轮仍未恢复 -> P0 不得被消解
        daemon.reconcile_once(run_summarizer=False, run_pusher=False, run_keepalive=False)
        self.assertEqual(len(self.store.list_events(thread_id="parent-top-0001")), 1)

        # 3) 用户开启新回合且正常完成 -> 旧 P0 自动消解，同时保留 turn-fail-a 的去重记录
        fake_client.parent_turn_id = "turn-ok-b"
        fake_client.parent_turn_status = "completed"
        fake_client.parent_turn_error = None
        daemon.reconcile_once(run_summarizer=False, run_pusher=False, run_keepalive=False)
        self.assertEqual(self.store.list_events(thread_id="parent-top-0001"), [])
        self.assertTrue(
            self.store.has_hard_error_event_for_turn("parent-top-0001", "turn-fail-a")
        )

    def test_parent_waiting_on_active_subagent_suppresses_false_silent_hang(self) -> None:
        """父会话等待活跃子/孙代理产出时不误报 silent_hang；全员静默仍正常告警；且绝不掩盖人工审批超时。"""
        now_ts = time.time()
        fake_client = FakeDaemonClient(now_ts)
        fake_client.parent_status = "active"
        fake_client.parent_updated_at = now_ts - 900  # 父会话 15m 无自身新输出（超出 10m 阈值）
        fake_client.sub_status = "active"
        fake_client.sub_updated_at = now_ts - 20  # 直接子代理 20s 前刚有输出
        daemon = RouterDaemon(self.config, store=self.store, client=fake_client)

        # A) 直接子代理持续产出 -> 抑制父会话 silent_hang 误报，并刷新父会话有效活跃时间
        stats_a = daemon.reconcile_once(
            run_summarizer=False, run_pusher=False, run_keepalive=False
        )
        self.assertEqual(stats_a["events_created"], 0)
        self.assertEqual(self.store.list_events(thread_id="parent-top-0001"), [])
        sess_a = self.store.get_session("parent-top-0001")
        assert sess_a is not None
        self.assertGreaterEqual(sess_a["last_activity_at"], int(now_ts - 25))

        # B) 历史子代理超限导致 thread/list 截断时，BFS 展开 loaded_subs_by_parent 仍捕获活跃孙代理
        fake_client.sub_updated_at = now_ts - 900
        fake_client.grandchild_active = True
        fake_client.grandchild_updated_at = now_ts - 15
        fake_client.truncate_descendants = True
        stats_b = daemon.reconcile_once(
            run_summarizer=False, run_pusher=False, run_keepalive=False
        )
        self.assertEqual(stats_b["events_created"], 0)
        self.assertEqual(self.store.list_events(thread_id="parent-top-0001"), [])
        sess_b = self.store.get_session("parent-top-0001")
        assert sess_b is not None
        self.assertGreaterEqual(sess_b["last_activity_at"], int(now_ts - 20))

        # C) 父会话与所有活跃子代理均静默超阈值 -> 仍正常产生 silent_hang 并注明活跃子代理均无输出
        fake_client.grandchild_active = False
        fake_client.truncate_descendants = False
        fake_client.sub_updated_at = now_ts - 700
        stats_c = daemon.reconcile_once(
            run_summarizer=False, run_pusher=False, run_keepalive=False
        )
        self.assertEqual(stats_c["events_created"], 1)
        hang_evs = self.store.list_events(thread_id="parent-top-0001")
        self.assertEqual(len(hang_evs), 1)
        self.assertEqual(hang_evs[0]["event_type"], "silent_hang")
        self.assertIn("活跃子代理", hang_evs[0]["payload"]["detail"])

        # D) 安全边界：父会话卡在 waitingOnApproval 超过 5m，即使子代理刚刚活跃，仍必须报 human_block_timeout
        fake_client.parent_active_flags = ["waitingOnApproval"]
        fake_client.parent_updated_at = now_ts - 400
        fake_client.sub_updated_at = now_ts - 5
        stats_d = daemon.reconcile_once(
            run_summarizer=False, run_pusher=False, run_keepalive=False
        )
        self.assertEqual(stats_d["events_created"], 1)
        evs_d = self.store.list_events(thread_id="parent-top-0001")
        self.assertTrue(any(ev["event_type"] == "human_block_timeout" for ev in evs_d))


if __name__ == "__main__":
    unittest.main()
