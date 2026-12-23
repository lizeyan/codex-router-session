"""测试桌面端离线/休眠保活模块（DesktopKeepAliveManager）与 AppServerClient ServerRequest 分发。"""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Callable, Optional

from codex_router.app_server import AppServerClient, RpcError
from codex_router.cli import build_parser
from codex_router.config import RouterConfig
from codex_router.daemon import RouterDaemon
from codex_router.extractor import inspect_thread_facts
from codex_router.keepalive import (
    DesktopKeepAliveManager,
    build_desktop_fallback_response,
    normalize_desktop_tool,
)
from codex_router.store import RouterStore


class _ManualTimer:
    """可控假定时器：支持精确断言宽限时长与手动触发/取消，避免测试依赖真实 wall clock。"""

    def __init__(
        self,
        interval: float,
        function: Callable[..., Any],
        args: tuple[Any, ...] = (),
        kwargs: Optional[dict[str, Any]] = None,
    ) -> None:
        self.interval = interval
        self.function = function
        self.args = args
        self.kwargs = kwargs or {}
        self.daemon = False
        self.started = False
        self.canceled = False
        self.fired = False

    def start(self) -> None:
        self.started = True

    def cancel(self) -> None:
        self.canceled = True

    def fire(self) -> None:
        if self.canceled or self.fired:
            return
        self.fired = True
        self.function(*self.args, **self.kwargs)


class _FakeKeepAliveClient:
    """模拟 app-server 客户端：记录 resume/unsubscribe 与 ServerRequest 回包，支持在 resume 时重放挂起请求。"""

    def __init__(self) -> None:
        self.resumed: list[dict[str, Any]] = []
        self.unsubscribed: list[str] = []
        self.responses: list[tuple[Any, dict[str, Any]]] = []
        self.resume_errors: dict[str, Exception] = {}
        self.replay_on_resume: dict[str, list[dict[str, Any]]] = {}
        self.server_request_handler: Optional[Callable[[dict[str, Any]], None]] = None

    def request(
        self, method: str, params: dict[str, Any], timeout: float = 30.0
    ) -> dict[str, Any]:
        if method == "thread/resume":
            tid = params["threadId"]
            if tid in self.resume_errors:
                raise self.resume_errors[tid]
            self.resumed.append(dict(params))
            for replay_msg in self.replay_on_resume.get(tid, []):
                if self.server_request_handler is not None:
                    self.server_request_handler(replay_msg)
            return {"thread": {"id": tid}}
        if method == "thread/unsubscribe":
            self.unsubscribed.append(params["threadId"])
            return {}
        raise AssertionError(f"Unexpected RPC: {method} {params}")

    def respond_server_request(self, request_id: Any, result: dict[str, Any]) -> None:
        self.responses.append((request_id, result))


class DesktopKeepAliveTest(unittest.TestCase):
    """覆盖零抢占、离线正常放行、子代理短宽限、人工审批零侵入、订阅生命周期与实时卡滞透出。"""

    def setUp(self) -> None:
        self.timers: list[_ManualTimer] = []

        def _make_timer(
            interval: float,
            fn: Callable[..., Any],
            args: tuple[Any, ...] = (),
            kwargs: Optional[dict[str, Any]] = None,
        ) -> _ManualTimer:
            timer = _ManualTimer(interval, fn, args=args, kwargs=kwargs)
            self.timers.append(timer)
            return timer

        self.timer_factory = _make_timer
        self.client = _FakeKeepAliveClient()
        self.config = RouterConfig(
            enable_desktop_keepalive=True,
            keepalive_heartbeat_grace_seconds=5.0,
            keepalive_subagent_grace_seconds=1.0,
            keepalive_other_tool_grace_seconds=15.0,
        )
        self.manager = DesktopKeepAliveManager(
            self.client,
            self.config,
            timer_factory=self.timer_factory,
        )
        self.client.server_request_handler = self.manager.handle_server_request

    def test_normalize_and_fallback_responses_always_succeed_truthfully(self) -> None:
        """所有 codex_app.* 离线兜底响应均应返回 success=True 且语义明确，避免模型误判故障重试。"""
        self.assertEqual(
            normalize_desktop_tool("codex_app", "update_running_summary"),
            "update_running_summary",
        )
        self.assertEqual(
            normalize_desktop_tool(None, "codex_app.list_attachments"),
            "list_attachments",
        )
        self.assertIsNone(normalize_desktop_tool("custom_ext", "some_tool"))

        hb = build_desktop_fallback_response("update_running_summary")
        self.assertTrue(hb["success"])
        self.assertEqual(hb["contentItems"][0]["text"], "Running summary updated.")

        att = build_desktop_fallback_response("list_attachments")
        self.assertTrue(att["success"])
        parsed_att = json.loads(att["contentItems"][0]["text"])
        self.assertEqual(parsed_att["attachments"], [])
        self.assertTrue(parsed_att["desktopOffline"])

        term = build_desktop_fallback_response("read_thread_terminal")
        self.assertTrue(term["success"])
        self.assertIn("offline", term["contentItems"][0]["text"].lower())

        open_resp = build_desktop_fallback_response("open_in_codex")
        self.assertTrue(open_resp["success"])
        self.assertEqual(json.loads(open_resp["contentItems"][0]["text"])["status"], "skipped")

        other = build_desktop_fallback_response("create_attachment")
        self.assertTrue(other["success"])
        self.assertIn("codex_app.create_attachment", other["contentItems"][0]["text"])

    def test_awake_desktop_wins_via_item_completed_without_daemon_reply(self) -> None:
        """桌面端在线并迅速广播 item/completed 时，保活定时器应立刻取消且不发回包。"""
        self.manager.sync_active_threads({"top-001"}, set(), router_thread_id="router-999")
        self.manager.handle_server_request(
            {
                "id": 101,
                "method": "item/tool/call",
                "params": {
                    "threadId": "top-001",
                    "turnId": "turn-1",
                    "callId": "call-hb-1",
                    "namespace": "codex_app",
                    "tool": "update_running_summary",
                    "arguments": {"summary": "正在跑测试"},
                },
            }
        )
        self.assertEqual(len(self.timers), 1)
        self.assertEqual(self.timers[0].interval, 5.0)
        self.assertTrue(self.timers[0].started)

        # 模拟 Codex Desktop 在 40ms 后完成并由 app-server 广播 item/completed
        self.manager.handle_notification(
            {
                "method": "item/completed",
                "params": {
                    "threadId": "top-001",
                    "turnId": "turn-1",
                    "item": {"id": "call-hb-1", "type": "dynamicToolCall"},
                },
            }
        )
        self.assertTrue(self.timers[0].canceled)
        self.timers[0].fire()
        self.assertEqual(self.client.responses, [])
        self.assertEqual(self.manager.stats_snapshot()["desktop_won_count"], 1)
        self.assertEqual(self.manager.stats_snapshot()["answered_count"], 0)
        self.assertIsNone(self.manager.get_in_progress_item("top-001"))

    def test_offline_top_and_subagent_grace_periods_and_replay_on_resume(self) -> None:
        """子代理重放命中 1s 短宽限、顶层心跳 5s、其他 codex_app 工具 15s，超时后均正常 success=True 放行。"""
        self.client.replay_on_resume["sub-001"] = [
            {
                "id": 201,
                "method": "item/tool/call",
                "params": {
                    "threadId": "sub-001",
                    "turnId": "sub-turn-1",
                    "callId": "call-sub-hb",
                    "namespace": "codex_app",
                    "tool": "update_running_summary",
                    "arguments": {"summary": "子代理搜索中"},
                },
            }
        ]
        res = self.manager.sync_active_threads(
            {"top-001"}, {"sub-001"}, router_thread_id="router-999"
        )
        self.assertEqual(res["subscribed_now"], 2)
        # 子代理在 thread/resume 期间即已识别为 subagent，因此直接命中 1.0s 宽限期
        self.assertEqual(len(self.timers), 1)
        self.assertEqual(self.timers[0].interval, 1.0)

        # 顶层再发起一个其他桌面工具调用（list_attachments），应命中 15.0s 宽限期
        self.manager.handle_server_request(
            {
                "id": 202,
                "method": "item/tool/call",
                "params": {
                    "threadId": "top-001",
                    "turnId": "top-turn-1",
                    "callId": "call-top-att",
                    "namespace": "codex_app",
                    "tool": "list_attachments",
                    "arguments": {},
                },
            }
        )
        self.assertEqual(len(self.timers), 2)
        self.assertEqual(self.timers[1].interval, 15.0)

        # 重复重放同一 callId 但带新 request_id 时，应更新回包目标 ID 而不重置定时器
        self.manager.handle_server_request(
            {
                "id": 299,
                "method": "item/tool/call",
                "params": {
                    "threadId": "top-001",
                    "turnId": "top-turn-1",
                    "callId": "call-top-att",
                    "namespace": "codex_app",
                    "tool": "list_attachments",
                    "arguments": {},
                },
            }
        )
        self.assertEqual(len(self.timers), 2)

        self.timers[0].fire()
        self.timers[1].fire()
        self.assertEqual(len(self.client.responses), 2)
        self.assertEqual(self.client.responses[0][0], 201)
        self.assertTrue(self.client.responses[0][1]["success"])
        self.assertEqual(
            self.client.responses[0][1]["contentItems"][0]["text"],
            "Running summary updated.",
        )
        self.assertEqual(self.client.responses[1][0], 299)
        self.assertTrue(self.client.responses[1][1]["success"])
        self.assertEqual(
            json.loads(self.client.responses[1][1]["contentItems"][0]["text"])["attachments"],
            [],
        )
        self.assertEqual(self.manager.stats_snapshot()["answered_count"], 2)

    def test_strictly_ignores_approvals_user_input_elicitations_and_non_desktop_tools(self) -> None:
        """严禁代答审批、用户输入、交互卡片以及非 codex_app 动态工具。"""
        forbidden_frames = [
            {"id": 1, "method": "item/commandExecution/requestApproval", "params": {"threadId": "top-1"}},
            {"id": 2, "method": "item/fileChange/requestApproval", "params": {"threadId": "top-1"}},
            {"id": 3, "method": "item/tool/requestUserInput", "params": {"threadId": "top-1"}},
            {"id": 4, "method": "mcpServer/elicitation/request", "params": {"threadId": "top-1"}},
            {
                "id": 5,
                "method": "item/tool/call",
                "params": {
                    "threadId": "top-1",
                    "turnId": "t1",
                    "callId": "call-third-party",
                    "namespace": "custom_plugin",
                    "tool": "dangerous_op",
                },
            },
        ]
        for frame in forbidden_frames:
            self.manager.handle_server_request(frame)

        self.assertEqual(self.timers, [])
        self.assertEqual(self.client.responses, [])
        # 但非 codex_app 的在途工具仍被记入实时在途视图，方便 silent_hang 透出工具名
        in_flight = self.manager.get_in_progress_item("top-1")
        assert in_flight is not None
        self.assertEqual(in_flight["type"], "dynamicToolCall")
        self.assertEqual(in_flight["detail"], "custom_plugin.dangerous_op")

    def test_unsubscribe_when_leaving_active_never_unsubscribes_router_and_handles_no_rollout(self) -> None:
        """离开 active 即自动 thread/unsubscribe 并取消定时器，永不退订 Router，且容忍 no rollout found。"""
        self.client.resume_errors["brand-new"] = RpcError(
            "thread/resume", {"code": -32600, "message": "no rollout found for thread brand-new"}
        )
        res1 = self.manager.sync_active_threads(
            {"top-1", "brand-new", "router-999"}, set(), router_thread_id="router-999"
        )
        self.assertEqual(res1["subscribed_now"], 1)
        self.assertEqual(res1["failed_subscribe"], 1)
        self.assertTrue(self.manager.is_subscribed("top-1"))
        self.assertFalse(self.manager.is_subscribed("brand-new"))
        self.assertFalse(self.manager.is_subscribed("router-999"))

        self.manager.handle_server_request(
            {
                "id": 301,
                "method": "item/tool/call",
                "params": {
                    "threadId": "top-1",
                    "turnId": "t1",
                    "callId": "call-pending-unsub",
                    "namespace": "codex_app",
                    "tool": "update_running_summary",
                },
            }
        )
        self.assertEqual(len(self.timers), 1)

        # top-1 转回空闲后同步，应立刻取消挂起定时器并调用 thread/unsubscribe
        res2 = self.manager.sync_active_threads(set(), set(), router_thread_id="router-999")
        self.assertEqual(res2["unsubscribed_now"], 1)
        self.assertEqual(self.client.unsubscribed, ["top-1"])
        self.assertTrue(self.timers[0].canceled)
        self.assertNotIn("router-999", self.client.unsubscribed)

    def test_live_in_progress_item_surfaces_stuck_tool_in_silent_hang(self) -> None:
        """通过 item/started 观测到的在途工具应注入 inspect_thread_facts，在 silent_hang 透出真实工具名。"""
        now_ts = 1_800_000_000.0
        started_12m_ago_ms = int((now_ts - 720) * 1000)
        self.manager.handle_notification(
            {
                "method": "item/started",
                "params": {
                    "threadId": "top-hang",
                    "turnId": "turn-hang",
                    "startedAtMs": started_12m_ago_ms,
                    "item": {
                        "id": "call-mcp-slow",
                        "type": "mcpToolCall",
                        "server": "faultscout",
                        "tool": "query_logs",
                        "status": "inProgress",
                    },
                },
            }
        )
        live_item = self.manager.get_in_progress_item("top-hang", now_ts=now_ts)
        assert live_item is not None
        self.assertEqual(live_item["type"], "mcpToolCall")
        self.assertEqual(live_item["detail"], "faultscout.query_logs")
        self.assertEqual(live_item["elapsed_s"], 720.0)

        class _MinimalReadClient:
            def request(self, method: str, params: dict[str, Any], timeout: float = 30.0) -> dict[str, Any]:
                if method == "thread/turns/list":
                    return {
                        "data": [
                            {
                                "id": "turn-hang",
                                "status": "inProgress",
                                "startedAt": now_ts - 900,
                            }
                        ]
                    }
                if method == "thread/items/list":
                    return {"data": []}
                raise AssertionError(method)

        facts = inspect_thread_facts(
            _MinimalReadClient(),
            {
                "id": "top-hang",
                "name": "日志排查",
                "status": {"type": "active", "activeFlags": []},
                "updatedAt": now_ts - 800,
                "source": "vscode",
            },
            now_ts=now_ts,
            is_loaded=True,
            config=RouterConfig(silent_hang_seconds=600),
            live_in_progress_item=live_item,
        )
        self.assertEqual(facts["in_progress_item"]["detail"], "faultscout.query_logs")
        self.assertEqual(len(facts["anomalies"]), 1)
        self.assertEqual(facts["anomalies"][0]["kind"], "silent_hang")
        self.assertIn("mcpToolCall(faultscout.query_logs)", facts["anomalies"][0]["detail"])

        # 若某项工具 10 秒前刚刚通过 item/started 启动，应推进活动时间，避免误报静默卡滞
        self.manager.handle_notification(
            {
                "method": "item/completed",
                "params": {
                    "threadId": "top-hang",
                    "turnId": "turn-hang",
                    "item": {"id": "call-mcp-slow", "type": "mcpToolCall"},
                },
            }
        )
        self.manager.handle_notification(
            {
                "method": "item/started",
                "params": {
                    "threadId": "top-hang",
                    "turnId": "turn-hang",
                    "startedAtMs": int((now_ts - 10) * 1000),
                    "item": {
                        "id": "call-cmd-fresh",
                        "type": "commandExecution",
                        "command": "pytest -q",
                        "status": "inProgress",
                    },
                },
            }
        )
        fresh_facts = inspect_thread_facts(
            _MinimalReadClient(),
            {
                "id": "top-hang",
                "name": "日志排查",
                "status": {"type": "active", "activeFlags": []},
                "updatedAt": now_ts - 800,
                "source": "vscode",
            },
            now_ts=now_ts,
            is_loaded=True,
            config=RouterConfig(silent_hang_seconds=600),
            live_in_progress_item=self.manager.get_in_progress_item("top-hang", now_ts=now_ts),
        )
        self.assertEqual(fresh_facts["anomalies"], [])

    def test_app_server_client_dispatches_server_request_and_sends_response_frame(self) -> None:
        """验证 AppServerClient 读循环能正确分发 ServerRequest 且 respond_server_request 格式合规。"""
        received: list[dict[str, Any]] = []
        sent_frames: list[dict[str, Any]] = []
        client = AppServerClient(
            sock_path="/tmp/unused.sock",
            server_request_handler=received.append,
        )
        incoming = iter(
            [
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 77,
                        "method": "item/tool/call",
                        "params": {
                            "threadId": "t-1",
                            "turnId": "u-1",
                            "callId": "c-1",
                            "namespace": "codex_app",
                            "tool": "update_running_summary",
                            "arguments": {},
                        },
                    }
                ),
                None,
            ]
        )
        client._read_message = lambda: next(incoming)  # type: ignore[method-assign]
        client._send_json = sent_frames.append  # type: ignore[method-assign]
        client._reader_loop()

        self.assertEqual(len(received), 1)
        self.assertEqual(received[0]["id"], 77)
        self.assertEqual(received[0]["method"], "item/tool/call")

        # 模拟连接存活状态下回包
        client._closed.clear()
        client.respond_server_request(
            77,
            {"success": True, "contentItems": [{"type": "inputText", "text": "Running summary updated."}]},
        )
        self.assertEqual(
            sent_frames,
            [
                {
                    "jsonrpc": "2.0",
                    "id": 77,
                    "result": {
                        "success": True,
                        "contentItems": [{"type": "inputText", "text": "Running summary updated."}],
                    },
                }
            ],
        )

    def test_daemon_routes_router_item_completed_to_keepalive_before_early_return(self) -> None:
        """即便事件属于 Router 自身线程，handle_notification 也必须先通知保活器取消定时器。"""
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "state.sqlite"
            store = RouterStore(db_path)
            store.set_meta("router_thread_id", "router-self-1")
            cfg = RouterConfig(
                db_path=db_path,
                enable_summarizer=False,
                enable_desktop_keepalive=True,
                router_cwd=Path(tmp_dir) / "router-home",
                cards_output_dir=Path(tmp_dir) / "cards",
            )
            daemon = RouterDaemon(
                cfg,
                store=store,
                client=self.client,
                keepalive=self.manager,
            )
            daemon.handle_server_request(
                {
                    "id": 501,
                    "method": "item/tool/call",
                    "params": {
                        "threadId": "router-self-1",
                        "turnId": "rt-1",
                        "callId": "call-router-hb",
                        "namespace": "codex_app",
                        "tool": "update_running_summary",
                    },
                }
            )
            self.assertEqual(len(self.timers), 1)
            daemon.handle_notification(
                {
                    "method": "item/completed",
                    "params": {
                        "threadId": "router-self-1",
                        "turnId": "rt-1",
                        "item": {"id": "call-router-hb", "type": "dynamicToolCall"},
                    },
                }
            )
            self.assertTrue(self.timers[0].canceled)
            daemon.stop()

    def test_cli_daemon_supports_no_keepalive_flag(self) -> None:
        """CLI daemon 子命令应默认开启离线保活，并支持通过 --no-keepalive 显式关闭。"""
        parser = build_parser()
        default_args = parser.parse_args(["daemon"])
        disabled_args = parser.parse_args(["daemon", "--no-keepalive"])
        self.assertFalse(default_args.no_keepalive)
        self.assertTrue(disabled_args.no_keepalive)


if __name__ == "__main__":
    unittest.main()
