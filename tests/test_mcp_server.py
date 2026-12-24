"""测试 stdio MCP 2025-11-25 服务端：5 个工具契约、单字段 Elicitation、<100ms 秒拒降级与真 Git worktree 分叉。"""

from __future__ import annotations

import io
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from codex_router.config import RouterConfig
from codex_router.app_server import RpcError
from codex_router.mcp_server import RouterMcpServer
from codex_router.store import RouterStore


class FakeAppClient:
    """模拟 app-server 读写 RPC，记录所有调用参数以便精确断言协议合规性。"""

    def __init__(self, *, target_status: str = "active", target_cwd: str = "/tmp/demo") -> None:
        self.is_connected = True
        self.target_status = target_status
        self.target_cwd = target_cwd
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((method, params))
        if method == "thread/read":
            return {
                "thread": {
                    "id": params["threadId"],
                    "name": "主工作会话",
                    "cwd": self.target_cwd,
                    "path": f"/tmp/rollouts/{params['threadId']}.jsonl",
                    "status": {"type": self.target_status, "activeFlags": []},
                }
            }
        if method == "thread/turns/list":
            return {
                "data": [
                    {
                        "id": "turn-active-99",
                        "status": "inProgress" if self.target_status == "active" else "completed",
                    }
                ]
            }
        if method == "thread/items/list":
            return {"data": []}
        if method == "thread/queue/list":
            return {"data": []}
        if method == "turn/start":
            return {"turn": {"id": "turn-new-101"}}
        if method == "turn/steer":
            return {"turnId": params["expectedTurnId"]}
        if method == "turn/interrupt":
            return {}
        if method == "thread/fork":
            return {
                "thread": {
                    "id": "forked-thread-0001",
                    "cwd": params.get("cwd") or self.target_cwd,
                }
            }
        if method == "thread/start":
            return {
                "thread": {
                    "id": "created-thread-0001",
                    "cwd": params["cwd"],
                }
            }
        if method == "thread/name/set":
            return {}
        if method == "thread/resume":
            return {"thread": {"id": params["threadId"]}}
        if method == "thread/inject_items":
            return {}
        if method == "thread/list":
            return {
                "data": [
                    {
                        "id": "hist-0001",
                        "name": "历史排查会话",
                        "cwd": "/repo/hist",
                        "status": {"type": "notLoaded"},
                        "archived": True,
                        "updatedAt": 1_700_000_000,
                    }
                ]
            }
        raise AssertionError(f"Unexpected RPC: {method} {params}")

    def close(self) -> None:
        self.is_connected = False


def init_temp_git_repo(repo_dir: Path) -> None:
    """在临时目录初始化带一个提交和未提交改动的真实 Git 仓库，测试 worktree 创建。"""
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.local"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "RouterTest"], cwd=repo_dir, check=True)
    (repo_dir / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "DIRTY.txt").write_text("uncommitted\n", encoding="utf-8")


def run_stdio_exchange(
    server: RouterMcpServer, messages: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """把多条 MCP 消息喂给服务端，返回服务端写出的全部 JSON-RPC 报文。"""
    raw_in = "\n".join(json.dumps(item, ensure_ascii=False) for item in messages) + "\n"
    in_buf = io.StringIO(raw_in)
    out_buf = io.StringIO()
    server._input = in_buf
    server._output = out_buf
    server.serve_forever()
    return [
        json.loads(line)
        for line in out_buf.getvalue().splitlines()
        if line.strip()
    ]


class RouterMcpServerTest(unittest.TestCase):
    """端到端覆盖全部 5 个 MCP 工具、单字段 Elicitation 与文本确认降级路径。"""

    def setUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp_dir.name)
        self.db_path = self.tmp_root / "state.sqlite"
        self.worktree_root = self.tmp_root / "worktrees"
        self.repo_dir = self.tmp_root / "sample-repo"
        init_temp_git_repo(self.repo_dir)

        self.config = RouterConfig(
            db_path=self.db_path,
            fast_decline_threshold_ms=100.0,
            enable_interactive_cards=False,
            cards_output_dir=self.tmp_root / "cards",
        )
        self.store = RouterStore(self.db_path)
        now_ts = int(time.time())
        self.store.upsert_session_facts(
            thread_id="target-busy-0001",
            parent_thread_id=None,
            name="主工作会话",
            preview="开发核心模块",
            cwd=str(self.repo_dir),
            git_branch="main",
            source_kind="vscode",
            status="active",
            active_flags=[],
            active_turn_id="turn-active-99",
            has_unread=False,
            last_activity_at=now_ts,
            consecutive_fails=0,
            last_seen_item_id="i1",
            facts={},
        )
        self.store.save_session_summary(
            "target-busy-0001",
            mission="重构任务调度模块",
            progress_short="核心接口修改中，待补单测",
            progress_detail="正在调整调度器入口与并发锁实现",
            blocker_or_risk="无",
            next_step="补充单元测试",
            glossary={"调度器": "本地任务派发组件"},
        )

    def tearDown(self) -> None:
        self._tmp_dir.cleanup()

    def test_tools_list_all_declare_read_only_hint(self) -> None:
        """7 个 MCP 工具必须全部声明 readOnlyHint=True（Spike 2 生产硬约束）。"""
        server = RouterMcpServer(
            self.config,
            store=self.store,
            app_client_factory=lambda: FakeAppClient(target_cwd=str(self.repo_dir)),
            worktree_root=self.worktree_root,
        )
        responses = run_stdio_exchange(
            server,
            [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {"elicitation": {}},
                    },
                },
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            ],
        )
        tools = responses[1]["result"]["tools"]
        self.assertEqual(
            {tool["name"] for tool in tools},
            {
                "sessions_list",
                "session_detail",
                "session_dispatch",
                "session_create",
                "alerts_control",
                "schedules_control",
                "priorities_control",
            },
        )
        for tool in tools:
            self.assertTrue(
                tool["annotations"]["readOnlyHint"],
                f"工具 {tool['name']} 必须声明 readOnlyHint=True",
            )

    def test_busy_dispatch_elicitation_accept_fork_worktree_with_before_turn_id(self) -> None:
        """忙态确认卡片必须为单字段 schema；确认 fork_worktree 后创建真 Git worktree 并传 beforeTurnId。"""
        fake_app = FakeAppClient(target_status="active", target_cwd=str(self.repo_dir))
        server = RouterMcpServer(
            self.config,
            store=self.store,
            app_client_factory=lambda: fake_app,
            worktree_root=self.worktree_root,
        )
        responses = run_stdio_exchange(
            server,
            [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {"elicitation": {"form": {}}},
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "session_dispatch",
                        "arguments": {
                            "thread_id": "target-busy-0001",
                            "prompt": "独立给支付模块补充重试单测",
                            "recommended_mode": "fork",
                            "fork_worktree": True,
                            "reason": "目标工作区有未提交改动，建议新建 worktree 并行",
                        },
                    },
                },
                # 模拟客户端返回 accept + fork_worktree（对应服务端发出的首个反向请求 id=1000）
                {
                    "jsonrpc": "2.0",
                    "id": 1000,
                    "result": {
                        "action": "accept",
                        "content": {"strategy": "fork_worktree"},
                    },
                },
            ],
        )

        elicit_req = responses[1]
        self.assertEqual(elicit_req["method"], "elicitation/create")
        props = elicit_req["params"]["requestedSchema"]["properties"]
        # 严格校验单字段 schema，避免 app-server 字母序重排
        self.assertEqual(list(props.keys()), ["strategy"])
        self.assertEqual(props["strategy"]["default"], "fork_worktree")

        tool_payload = json.loads(responses[2]["result"]["content"][0]["text"])
        self.assertEqual(tool_payload["status"], "dispatched")
        self.assertEqual(tool_payload["strategy"], "fork_worktree")
        self.assertEqual(tool_payload["before_turn_id"], "turn-active-99")
        worktree_path = Path(tool_payload["worktree"]["worktree_path"])
        self.assertTrue(worktree_path.exists())
        # 新 worktree 不会包含主仓未提交脏文件 DIRTY.txt
        self.assertFalse((worktree_path / "DIRTY.txt").exists())

        fork_calls = [params for method, params in fake_app.calls if method == "thread/fork"]
        self.assertEqual(len(fork_calls), 1)
        self.assertEqual(fork_calls[0]["beforeTurnId"], "turn-active-99")
        self.assertEqual(fork_calls[0]["cwd"], str(worktree_path))

    def test_fast_decline_triggers_text_fallback_and_token_execution(self) -> None:
        """<100ms 静默 decline 触发策略漂移提示 + 确认令牌，携带令牌二次调用执行 steer。"""
        fake_app = FakeAppClient(target_status="active", target_cwd=str(self.repo_dir))
        server = RouterMcpServer(
            self.config,
            store=self.store,
            app_client_factory=lambda: fake_app,
            worktree_root=self.worktree_root,
        )
        responses = run_stdio_exchange(
            server,
            [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {"elicitation": {}},
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "session_dispatch",
                        "arguments": {
                            "thread_id": "target-busy-0001",
                            "prompt": "顺手把超时阈值改成 30 秒",
                            "recommended_mode": "steer",
                        },
                    },
                },
                # StringIO 同步即时回传 decline（耗时 <5ms << 100ms），触发秒拒降级
                {
                    "jsonrpc": "2.0",
                    "id": 1000,
                    "result": {"action": "decline"},
                },
            ],
        )
        fallback_res = json.loads(responses[2]["result"]["content"][0]["text"])
        self.assertEqual(fallback_res["status"], "confirmation_required")
        self.assertEqual(fallback_res["fallback_reason"], "fast_decline_policy_override")
        self.assertIn("policy_drift_warning", fallback_res)
        self.assertEqual(len(fallback_res["options"]), 2)
        self.assertEqual(fallback_res["options"][0]["strategy"], "steer")
        self.assertTrue(fallback_res["options"][0]["recommended"])
        token = fallback_res["confirmation_token"]

        # 用户回复确认后携带令牌二次调用，直接命中 turn/steer
        exec_res = server.dispatch_tool(
            "session_dispatch",
            {
                "thread_id": "target-busy-0001",
                "prompt": "顺手把超时阈值改成 30 秒",
                "confirmation_token": token,
                "chosen_strategy": "steer",
            },
        )
        self.assertEqual(exec_res["status"], "dispatched")
        self.assertEqual(exec_res["strategy"], "steer")
        self.assertEqual(exec_res["confirmation_mode"], "text_fallback")
        steer_calls = [params for method, params in fake_app.calls if method == "turn/steer"]
        self.assertEqual(len(steer_calls), 1)
        self.assertEqual(steer_calls[0]["expectedTurnId"], "turn-active-99")

    def test_session_create_records_router_auto_and_alerts_control(self) -> None:
        """验证 session_create 记录 router_auto 标题、session_detail 读取 Git 脏态及 alerts_control 闭环。"""
        fake_app = FakeAppClient(target_status="idle", target_cwd=str(self.repo_dir))
        server = RouterMcpServer(
            self.config,
            store=self.store,
            app_client_factory=lambda: fake_app,
            worktree_root=self.worktree_root,
        )
        create_res = server.dispatch_tool(
            "session_create",
            {
                "cwd": str(self.repo_dir),
                "prompt": "为黑屏规则排除流式音频接口",
                "name": "黑屏规则排除流式音频接口",
            },
        )
        self.assertEqual(create_res["status"], "created")
        self.assertEqual(create_res["title_source"], "router_auto")
        self.assertEqual(create_res["project"], self.repo_dir.name)
        self.assertEqual(create_res["cwd"], str(self.repo_dir))
        stored = self.store.get_session("created-thread-0001")
        assert stored is not None
        self.assertEqual(stored["title_source"], "router_auto")
        self.assertEqual(stored["display_title"], "黑屏规则排除流式音频接口")

        detail_res = server.dispatch_tool(
            "session_detail", {"thread_id": "target-busy-0001"}
        )
        self.assertTrue(detail_res["git_workspace"]["is_git_repo"])
        self.assertTrue(detail_res["git_workspace"]["dirty"])
        self.assertIn("auto_recovery", detail_res)

        self.store.record_event_if_not_cooled_down(
            thread_id="target-busy-0001",
            severity="P1",
            event_type="retry_loop",
            dedup_key="target-busy-0001:retry_loop",
            payload={"detail": "连续失败 3 次"},
        )
        listed = server.dispatch_tool("alerts_control", {"action": "list"})
        self.assertEqual(listed["count"], 1)
        muted = server.dispatch_tool(
            "alerts_control",
            {"action": "mute", "thread_id": "target-busy-0001", "duration_minutes": 30},
        )
        self.assertTrue(muted["updated"])
        acked = server.dispatch_tool(
            "alerts_control", {"action": "ack", "thread_id": "target-busy-0001"}
        )
        self.assertEqual(acked["acked_count"], 1)

    def test_idle_dispatch_direct_and_not_loaded_resumes_first(self) -> None:
        """空闲/notLoaded 派发同样先要求确认（推荐 direct_turn_start 居首），确认后再按需 resume 并 turn/start。"""
        fake_app = FakeAppClient(target_status="notLoaded", target_cwd=str(self.repo_dir))
        server = RouterMcpServer(
            self.config,
            store=self.store,
            app_client_factory=lambda: fake_app,
            worktree_root=self.worktree_root,
        )
        first_res = server.dispatch_tool(
            "session_dispatch",
            {
                "thread_id": "target-busy-0001",
                "prompt": "跑一遍完整单测",
            },
        )
        self.assertEqual(first_res["status"], "confirmation_required")
        self.assertFalse(first_res["is_busy"])
        self.assertEqual(first_res["default_strategy"], "direct_turn_start")
        self.assertEqual(len(first_res["options"]), 2)
        self.assertEqual(first_res["options"][0]["strategy"], "direct_turn_start")
        self.assertTrue(first_res["options"][0]["recommended"])
        # 确认前绝不擅自触发 thread/resume 或 turn/start
        self.assertNotIn("turn/start", [method for method, _ in fake_app.calls])

        res = server.dispatch_tool(
            "session_dispatch",
            {
                "thread_id": "target-busy-0001",
                "prompt": "跑一遍完整单测",
                "confirmation_token": first_res["confirmation_token"],
                "chosen_strategy": "direct_turn_start",
            },
        )
        self.assertEqual(res["status"], "dispatched")
        self.assertEqual(res["strategy"], "direct_turn_start")
        self.assertEqual(res["confirmation_mode"], "text_fallback")
        called_methods = [method for method, _ in fake_app.calls]
        self.assertIn("thread/resume", called_methods)
        self.assertLess(
            called_methods.index("thread/resume"), called_methods.index("turn/start")
        )

    def test_busy_dispatch_respects_explicit_fork_worktree_false_and_curates_options(self) -> None:
        """在 Git 仓库下显式传 recommended_mode=fork 且 fork_worktree=False 时，必须推荐 fork_shared 并仅返回 2 项精选选项。"""
        fake_app = FakeAppClient(target_status="active", target_cwd=str(self.repo_dir))
        server = RouterMcpServer(
            self.config,
            store=self.store,
            app_client_factory=lambda: fake_app,
            worktree_root=self.worktree_root,
        )
        res = server.dispatch_tool(
            "session_dispatch",
            {
                "thread_id": "target-busy-0001",
                "prompt": "只读核查线上旧 AK 使用情况",
                "recommended_mode": "fork",
                "fork_worktree": False,
                "reason": "只读排查任务，共享目录分叉最快且不干扰原会话",
            },
        )
        self.assertEqual(res["status"], "confirmation_required")
        self.assertTrue(res["is_busy"])
        self.assertEqual(res["default_strategy"], "fork_shared")
        self.assertEqual(
            [opt["strategy"] for opt in res["options"]],
            ["fork_shared", "steer"],
        )
        self.assertTrue(res["options"][0]["recommended"])
        self.assertFalse(res["options"][1]["recommended"])

    def test_auto_busy_readonly_prefers_fork_shared_and_session_create_references(
        self,
    ) -> None:
        """忙态自动研判且标记只读（fork_worktree=False）时优先 fork_shared；直接 session_create 支持附带参考会话链接。"""
        fake_app = FakeAppClient(target_status="active", target_cwd=str(self.repo_dir))
        server = RouterMcpServer(
            self.config,
            store=self.store,
            app_client_factory=lambda: fake_app,
            worktree_root=self.worktree_root,
        )
        # 1. recommended_mode="auto" + fork_worktree=False 在 Git 仓库下应选 fork_shared 而非 fork_worktree
        res = server.dispatch_tool(
            "session_dispatch",
            {
                "thread_id": "target-busy-0001",
                "prompt": "只读汇总当前会话排查出的日志结论",
                "recommended_mode": "auto",
                "fork_worktree": False,
            },
        )
        self.assertEqual(res["status"], "confirmation_required")
        self.assertEqual(res["default_strategy"], "fork_shared")

        # 2. 直接 session_create 支持通过短前缀附带参考会话链接与隐形 developer 位置索引
        fake_app.calls.clear()
        created = server.dispatch_tool(
            "session_create",
            {
                "cwd": str(self.repo_dir),
                "prompt": "汇总上游监控结果并产出结论",
                "name": "汇总上游监控结果",
                "reference_thread_ids": ["target-busy"],
            },
        )
        self.assertEqual(created["status"], "created")
        self.assertTrue(created["reference_context_injected"])
        self.assertEqual(
            [r["thread_id"] for r in created["referenced_sessions"]],
            ["target-busy-0001"],
        )
        methods = [m for m, _ in fake_app.calls]
        self.assertIn("thread/inject_items", methods)
        self.assertLess(methods.index("thread/inject_items"), methods.index("turn/start"))
        inject_text = next(p for m, p in fake_app.calls if m == "thread/inject_items")[
            "items"
        ][0]["content"][0]["text"]
        self.assertIn("/tmp/rollouts/target-busy-0001.jsonl", inject_text)
        start_prompt = next(p for m, p in fake_app.calls if m == "turn/start")[
            "input"
        ][0]["text"]
        self.assertIn(
            "[主工作会话](codex://threads/target-busy-0001)",
            start_prompt,
        )

    def test_idle_dispatch_target_became_busy_reprompts_instead_of_overwriting(self) -> None:
        """用户确认等待期间若空闲目标突变为 active，拒绝盲目 direct_turn_start 并改发忙态确认。"""
        fake_app = FakeAppClient(target_status="idle", target_cwd=str(self.repo_dir))
        server = RouterMcpServer(
            self.config,
            store=self.store,
            app_client_factory=lambda: fake_app,
            worktree_root=self.worktree_root,
        )
        first_res = server.dispatch_tool(
            "session_dispatch",
            {
                "thread_id": "target-busy-0001",
                "prompt": "补充告警规则单测",
            },
        )
        self.assertEqual(first_res["default_strategy"], "direct_turn_start")
        # 模拟用户在点击前目标会话突然转为运行中
        fake_app.target_status = "active"
        second_res = server.dispatch_tool(
            "session_dispatch",
            {
                "thread_id": "target-busy-0001",
                "prompt": "补充告警规则单测",
                "confirmation_token": first_res["confirmation_token"],
                "chosen_strategy": "direct_turn_start",
            },
        )
        self.assertEqual(second_res["status"], "confirmation_required")
        self.assertEqual(second_res["fallback_reason"], "target_became_busy")
        self.assertTrue(second_res["is_busy"])
        self.assertNotIn("turn/start", [method for method, _ in fake_app.calls])

    def test_high_risk_session_create_downgrades_safely_via_elicitation(self) -> None:
        """申请 danger-full-access 时弹出单字段确认，选择 downgrade_safe 自动降级安全沙箱。"""
        fake_app = FakeAppClient(target_status="idle", target_cwd=str(self.repo_dir))
        server = RouterMcpServer(
            self.config,
            store=self.store,
            app_client_factory=lambda: fake_app,
            worktree_root=self.worktree_root,
        )
        responses = run_stdio_exchange(
            server,
            [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {"elicitation": {}},
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "session_create",
                        "arguments": {
                            "cwd": str(self.repo_dir),
                            "prompt": "排查部署脚本权限问题",
                            "name": "排查部署脚本权限问题",
                            "sandbox": "danger-full-access",
                            "approval_policy": "never",
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 1000,
                    "result": {
                        "action": "accept",
                        "content": {"decision": "downgrade_safe"},
                    },
                },
            ],
        )
        elicit_props = responses[1]["params"]["requestedSchema"]["properties"]
        self.assertEqual(list(elicit_props.keys()), ["decision"])
        created = json.loads(responses[2]["result"]["content"][0]["text"])
        self.assertEqual(created["status"], "created")
        self.assertEqual(created["sandbox"], "workspace-write")
        self.assertEqual(created["approval_policy"], "on-request")

    def test_no_elicitation_client_falls_back_cleanly(self) -> None:
        """不支持 elicitation 的客户端直接返回文本编号确认令牌，不发送反向请求。"""
        fake_app = FakeAppClient(target_status="active", target_cwd=str(self.repo_dir))
        server = RouterMcpServer(
            self.config,
            store=self.store,
            app_client_factory=lambda: fake_app,
            worktree_root=self.worktree_root,
        )
        responses = run_stdio_exchange(
            server,
            [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-11-25", "capabilities": {}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "session_dispatch",
                        "arguments": {
                            "thread_id": "target-busy-0001",
                            "prompt": "顺便看一下日志格式",
                        },
                    },
                },
            ],
        )
        self.assertEqual(len(responses), 2)
        payload = json.loads(responses[1]["result"]["content"][0]["text"])
        self.assertEqual(payload["status"], "confirmation_required")
        self.assertEqual(payload["fallback_reason"], "unsupported")
        self.assertTrue(payload["confirmation_token"].startswith("cfm_"))

    def test_sessions_list_is_compact_and_pregrouped_by_project(self) -> None:
        """sessions_list 精简冗余字段并预聚合 project 统计，减少 Router 首轮 token 消耗。"""
        now_ts = int(time.time())
        self.store.upsert_session_facts(
            thread_id="fs-session-0001",
            parent_thread_id=None,
            name="无AK鉴权改造",
            preview="无AK鉴权改造",
            cwd="/data00/home/user/.codex/worktrees/65cb/FaultScout",
            git_branch="feat/no-ak",
            source_kind="vscode",
            status="idle",
            active_flags=[],
            active_turn_id=None,
            has_unread=False,
            last_activity_at=now_ts - 60,
            consecutive_fails=0,
            last_seen_item_id="i1",
            facts={},
        )
        self.store.save_session_summary(
            "fs-session-0001",
            mission="推进 FaultScout 无 AK 鉴权改造上线",
            progress_short="核心鉴权改造已合入发布分支",
            progress_detail="核心鉴权改造已合入发布分支",
            blocker_or_risk="无",
            next_step="等待灰度验证",
            glossary={},
        )
        self.store.upsert_session_facts(
            thread_id="fs-sub-0001",
            parent_thread_id="fs-session-0001",
            name="Darwin",
            preview="Darwin",
            cwd="/data00/home/user/.codex/worktrees/65cb/FaultScout",
            git_branch="feat/no-ak",
            source_kind="subAgent",
            status="active",
            active_flags=[],
            active_turn_id="st1",
            has_unread=False,
            last_activity_at=now_ts - 10,
            consecutive_fails=0,
            last_seen_item_id="si1",
            facts={},
        )
        # 已推送的 milestone 不属于未处理异常，不应污染 sessions_list.open_alerts
        self.store.record_event_if_not_cooled_down(
            thread_id="fs-session-0001",
            severity="P2",
            event_type="milestone",
            dedup_key="fs-session-0001:milestone:t1",
            payload={"detail": "当前回合已完成并转入空闲"},
        )

        server = RouterMcpServer(
            self.config,
            store=self.store,
            app_client_factory=lambda: FakeAppClient(target_cwd=str(self.repo_dir)),
            worktree_root=self.worktree_root,
        )
        # 同项目写入一条更早活跃的旧会话（不同路径），验证 projects_summary.cwd 取最近活跃会话路径
        self.store.upsert_session_facts(
            thread_id="fs-session-older",
            parent_thread_id=None,
            name="旧 FaultScout 会话",
            preview="旧会话",
            cwd="/old/path/FaultScout",
            git_branch="main",
            source_kind="vscode",
            status="idle",
            active_flags=[],
            active_turn_id=None,
            has_unread=False,
            last_activity_at=int(time.time()) - 3600,
            consecutive_fails=0,
            last_seen_item_id="i0",
            facts={},
        )
        responses = run_stdio_exchange(
            server,
            [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-11-25", "capabilities": {}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "sessions_list",
                        "arguments": {"scope": "recent"},
                    },
                },
            ],
        )
        payload = json.loads(responses[1]["result"]["content"][0]["text"])
        self.assertIn("projects_summary", payload)
        self.assertEqual(
            payload["projects_summary"]["FaultScout"],
            {
                "total": 2,
                "active": 0,
                "cwd": "/data00/home/user/.codex/worktrees/65cb/FaultScout",
            },
        )
        fs_item = next(
            item for item in payload["sessions"] if item["thread_id"] == "fs-session-0001"
        )
        self.assertEqual(fs_item["project"], "FaultScout")
        self.assertNotIn("short_id", fs_item)
        self.assertNotIn("cwd", fs_item)
        self.assertNotIn("cwd_full", fs_item)
        self.assertNotIn("git_branch", fs_item)
        self.assertNotIn("next_step", fs_item)
        self.assertNotIn("active_flags", fs_item)
        self.assertNotIn("blocker_or_risk", fs_item)
        self.assertNotIn("has_unread", fs_item)
        self.assertNotIn("open_alerts", fs_item)
        self.assertEqual(
            fs_item["subagents"],
            {"active": 1, "total": 1, "active_names": ["Darwin"]},
        )
        self.assertEqual(fs_item["thread_url"], "codex://threads/fs-session-0001")

    def test_all_tools_emit_thread_urls_and_inherit_router_meta_host_id(self) -> None:
        """全部 5 个 MCP 工具均输出规范深链，自动继承 router_meta.thread_link_host_id 且支持显式空串覆盖。"""
        self.store.set_meta("thread_link_host_id", "remote-ssh-discovered:devbox")
        self.store.record_event_if_not_cooled_down(
            thread_id="target-busy-0001",
            severity="P1",
            event_type="silent_hang",
            dedup_key="hang-url-1",
            payload={"detail": "active 静默 11m"},
        )
        suffix = "?hostId=remote-ssh-discovered%3Adevbox"
        fake_app = FakeAppClient(target_status="idle", target_cwd=str(self.repo_dir))
        server = RouterMcpServer(
            self.config,
            store=self.store,
            app_client_factory=lambda: fake_app,
            worktree_root=self.worktree_root,
        )
        # 1. sessions_list (recent & search)
        list_recent = server.dispatch_tool("sessions_list", {"scope": "recent"})
        recent_item = next(
            item for item in list_recent["sessions"] if item["thread_id"] == "target-busy-0001"
        )
        self.assertEqual(recent_item["thread_url"], f"codex://threads/target-busy-0001{suffix}")

        list_search = server.dispatch_tool("sessions_list", {"scope": "search", "query": "历史"})
        self.assertEqual(
            list_search["sessions"][0]["thread_url"],
            f"codex://threads/hist-0001{suffix}",
        )

        # 2. session_detail
        detail = server.dispatch_tool("session_detail", {"thread_id": "target-busy-0001"})
        self.assertEqual(detail["thread_url"], f"codex://threads/target-busy-0001{suffix}")

        # 3. session_dispatch（confirmation_required -> direct_turn_start & fork_shared）
        cfm = server.dispatch_tool(
            "session_dispatch",
            {"thread_id": "target-busy-0001", "prompt": "核查配置"},
        )
        self.assertEqual(cfm["status"], "confirmation_required")
        self.assertEqual(cfm["target_thread_url"], f"codex://threads/target-busy-0001{suffix}")

        dispatched = server.dispatch_tool(
            "session_dispatch",
            {
                "thread_id": "target-busy-0001",
                "prompt": "核查配置",
                "confirmation_token": cfm["confirmation_token"],
                "chosen_strategy": "direct_turn_start",
            },
        )
        self.assertEqual(dispatched["target_thread_url"], f"codex://threads/target-busy-0001{suffix}")
        self.assertEqual(dispatched["result_thread_url"], f"codex://threads/target-busy-0001{suffix}")

        cfm_fork = server.dispatch_tool(
            "session_dispatch",
            {
                "thread_id": "target-busy-0001",
                "prompt": "只读分叉排查",
                "recommended_mode": "fork",
                "fork_worktree": False,
            },
        )
        forked = server.dispatch_tool(
            "session_dispatch",
            {
                "thread_id": "target-busy-0001",
                "prompt": "只读分叉排查",
                "confirmation_token": cfm_fork["confirmation_token"],
                "chosen_strategy": "fork_shared",
            },
        )
        self.assertEqual(forked["source_thread_url"], f"codex://threads/target-busy-0001{suffix}")
        self.assertEqual(forked["result_thread_url"], f"codex://threads/forked-thread-0001{suffix}")

        # 4. session_create
        created = server.dispatch_tool(
            "session_create",
            {"cwd": str(self.repo_dir), "prompt": "初始化校验", "name": "初始化校验会话"},
        )
        self.assertEqual(created["thread_url"], f"codex://threads/created-thread-0001{suffix}")

        # 5. alerts_control（list / mute / unmute / ack）
        alerts_list = server.dispatch_tool("alerts_control", {"action": "list"})
        self.assertEqual(
            alerts_list["alerts"][0]["thread_url"],
            f"codex://threads/target-busy-0001{suffix}",
        )
        muted = server.dispatch_tool(
            "alerts_control",
            {"action": "mute", "thread_id": "target-busy-0001", "duration_minutes": 30},
        )
        self.assertEqual(muted["thread_url"], f"codex://threads/target-busy-0001{suffix}")
        unmuted = server.dispatch_tool(
            "alerts_control",
            {"action": "unmute", "thread_id": "target-busy-0001"},
        )
        self.assertEqual(unmuted["thread_url"], f"codex://threads/target-busy-0001{suffix}")
        acked = server.dispatch_tool(
            "alerts_control",
            {"action": "ack", "thread_id": "target-busy-0001"},
        )
        self.assertEqual(acked["thread_url"], f"codex://threads/target-busy-0001{suffix}")

        # 显式设为空串时强制退回本机裸深链（不读 router_meta）
        bare_cfg = RouterConfig(
            db_path=self.db_path,
            thread_link_host_id="",
            enable_interactive_cards=False,
            cards_output_dir=self.tmp_root / "cards",
        )
        bare_server = RouterMcpServer(
            bare_cfg,
            store=self.store,
            app_client_factory=lambda: fake_app,
            worktree_root=self.worktree_root,
        )
        bare_list = bare_server.dispatch_tool("sessions_list", {"scope": "recent"})
        bare_item = next(
            item for item in bare_list["sessions"] if item["thread_id"] == "target-busy-0001"
        )
        self.assertEqual(bare_item["thread_url"], "codex://threads/target-busy-0001")

    def test_enforce_router_cwd_blocks_ordinary_sessions_and_allows_router_dir(self) -> None:
        """开启 cwd 守卫时，普通业务目录会话看到的工具列表为空且调用被拒；Router 专属目录正常放行。"""
        router_dir = self.tmp_root / "router_only_dir"
        router_dir.mkdir(parents=True, exist_ok=True)
        other_dir = self.tmp_root / "ordinary_worktree"
        other_dir.mkdir(parents=True, exist_ok=True)
        symlink_router = self.tmp_root / "router_symlink"
        symlink_router.symlink_to(router_dir)

        cfg = RouterConfig(
            db_path=self.db_path,
            router_cwd=router_dir,
            enable_interactive_cards=False,
        )

        # 场景 1：普通会话目录 -> tools/list 返回空列表，tools/call 与 dispatch_tool 均拒绝
        blocked_out = io.StringIO()
        blocked_server = RouterMcpServer(
            cfg,
            store=self.store,
            output_stream=blocked_out,
            enforce_router_cwd=True,
            process_cwd=other_dir,
        )
        blocked_server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        blocked_server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "schedules_control", "arguments": {"action": "list"}},
            }
        )
        blocked_msgs = [json.loads(line) for line in blocked_out.getvalue().splitlines() if line.strip()]
        self.assertEqual(blocked_msgs[0]["result"]["tools"], [])
        self.assertTrue(blocked_msgs[1]["result"]["isError"])
        self.assertIn("Codex Router", blocked_msgs[1]["result"]["content"][0]["text"])
        with self.assertRaises(PermissionError):
            blocked_server.dispatch_tool("schedules_control", {"action": "list"})

        # 场景 2：Router 专属目录（含软链接路径） -> 正常暴露全部 7 个工具并允许调用
        allowed_out = io.StringIO()
        allowed_server = RouterMcpServer(
            cfg,
            store=self.store,
            output_stream=allowed_out,
            enforce_router_cwd=True,
            process_cwd=symlink_router,
        )
        allowed_server.handle_message({"jsonrpc": "2.0", "id": 10, "method": "tools/list"})
        allowed_msgs = [json.loads(line) for line in allowed_out.getvalue().splitlines() if line.strip()]
        tool_names = [t["name"] for t in allowed_msgs[0]["result"]["tools"]]
        self.assertIn("schedules_control", tool_names)
        self.assertIn("priorities_control", tool_names)
        self.assertEqual(len(tool_names), 7)
        list_res = allowed_server.dispatch_tool("schedules_control", {"action": "list"})
        self.assertEqual(list_res["count"], 0)

    def test_sessions_list_archived_and_search_pagination_ranking_and_enrichment(self) -> None:
        """验证 scope=archived 与 scope=search 分页检索、多词中英文排序、SQLite 摘要融合与过滤。"""
        self.store.set_meta("router_thread_id", "router-self-0001")
        # 为其中一条已归档会话预置历史摘要与术语表（验证无需扫磁盘 rollout 即可命中摘要词）
        self.store.upsert_session_facts(
            thread_id="arch-agent-0001",
            parent_thread_id=None,
            name=None,
            preview="排查 agent 会话异常",
            cwd="/repo/agent",
            git_branch="main",
            source_kind="vscode",
            status="notLoaded",
            active_flags=[],
            active_turn_id=None,
            has_unread=False,
            last_activity_at=1_734_900_000,
            consecutive_fails=0,
            last_seen_item_id=None,
            facts={},
        )
        self.store.save_session_summary(
            thread_id="arch-agent-0001",
            mission="修复 Agent 会话中断并核实云网关模型 tool_search 能力",
            progress_short="已确认云网关默认支持 tool search 配置",
            progress_detail="核实云网关接口支持 additional tools 与 tool_search 开关。",
            blocker_or_risk="无",
            next_step="上线配置验证",
            glossary={"CloudGate": "云网关推理平台"},
        )

        class PagedArchiveClient:
            def __init__(self) -> None:
                self.is_connected = True
                self.calls: list[tuple[str, dict[str, Any]]] = []

            def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
                self.calls.append((method, params))
                if method != "thread/list":
                    raise AssertionError(f"Unexpected RPC: {method} {params}")
                if params.get("archived"):
                    if not params.get("cursor"):
                        return {
                            "data": [
                                {
                                    "id": "router-self-0001",
                                    "name": "Codex Router",
                                    "cwd": "/tmp/router",
                                    "path": "/home/u/.codex/archived_sessions/r.jsonl",
                                    "status": {"type": "notLoaded"},
                                    "updatedAt": 1_734_999_000,
                                },
                                {
                                    "id": "sub-archived-0001",
                                    "name": "子代理排查",
                                    "cwd": "/repo/agent",
                                    "path": "/home/u/.codex/archived_sessions/sub.jsonl",
                                    "source": {
                                        "subAgent": {
                                            "thread_spawn": {
                                                "parent_thread_id": "arch-agent-0001"
                                            }
                                        }
                                    },
                                    "status": {"type": "notLoaded"},
                                    "updatedAt": 1_734_998_000,
                                },
                                {
                                    "id": "exec-archived-0001",
                                    "name": "一次性脚本",
                                    "cwd": "/repo/agent",
                                    "path": "/home/u/.codex/archived_sessions/exec.jsonl",
                                    "source": "exec",
                                    "status": {"type": "notLoaded"},
                                    "updatedAt": 1_734_997_000,
                                },
                                {
                                    "id": "arch-other-0002",
                                    "name": "文档站点样式调整",
                                    "preview": "更新首页导航条",
                                    "cwd": "/repo/docs-site",
                                    "path": "/home/u/.codex/archived_sessions/docs.jsonl",
                                    "status": {"type": "notLoaded"},
                                    "updatedAt": 1_734_960_000,
                                },
                            ],
                            "nextCursor": "page-2",
                        }
                    return {
                        "data": [
                            {
                                "id": "arch-agent-0001",
                                "name": "修复 Agent 会话异常",
                                "preview": "排查 agent 会话与模型调用",
                                "cwd": "/repo/agent",
                                "path": "/home/u/.codex/archived_sessions/agent.jsonl",
                                "status": {"type": "notLoaded"},
                                "updatedAt": 1_734_950_000_000,  # 毫秒时间戳归一化测试
                            }
                        ],
                        "nextCursor": None,
                    }
                return {
                    "data": [
                        {
                            "id": "live-agent-0003",
                            "name": "Agent 缓存优化",
                            "preview": "优化本地缓存",
                            "cwd": "/repo/agent",
                            "path": "/home/u/.codex/sessions/2026/12/24/live.jsonl",
                            "status": {"type": "idle"},
                            "updatedAt": 1_734_990_000,
                        }
                    ],
                    "nextCursor": None,
                }

            def close(self) -> None:
                self.is_connected = False

        fake_client = PagedArchiveClient()
        server = RouterMcpServer(
            self.config,
            store=self.store,
            app_client_factory=lambda: fake_client,
            worktree_root=self.worktree_root,
        )

        # 1. scope=archived 混合中英文词命中第 2 页归档会话（含 SQLite 摘要融合与排除 router/subagent/exec）
        res_arch = server.dispatch_tool(
            "sessions_list",
            {"scope": "archived", "query": "agent会话修复 云网关 tool_search", "cwd": "agent"},
        )
        self.assertEqual(res_arch["scope"], "archived")
        self.assertEqual(res_arch["count"], 1)
        self.assertEqual(res_arch["scanned_count"], 2)
        self.assertTrue(res_arch["now_local"])
        hit = res_arch["sessions"][0]
        self.assertEqual(hit["thread_id"], "arch-agent-0001")
        self.assertTrue(hit["archived"])
        self.assertEqual(hit["updated_at"], 1_734_950_000)
        self.assertTrue(hit["updated_at_local"])
        self.assertIn("tool_search", hit["mission"])
        self.assertIn("tool search", hit["progress_short"])

        # 2. scope=search 联合检索非归档历史与已归档会话，并按相关性将完整命中排在首位
        res_search = server.dispatch_tool(
            "sessions_list", {"scope": "search", "query": "agent tool_search"}
        )
        self.assertEqual(res_search["scope"], "search")
        returned_ids = [item["thread_id"] for item in res_search["sessions"]]
        self.assertEqual(returned_ids[0], "arch-agent-0001")
        self.assertIn("live-agent-0003", returned_ids)
        by_id = {item["thread_id"]: item for item in res_search["sessions"]}
        self.assertTrue(by_id["arch-agent-0001"]["archived"])
        self.assertFalse(by_id["live-agent-0003"]["archived"])

        # 3. 无命中时返回明确 hint 提示
        res_empty = server.dispatch_tool(
            "sessions_list", {"scope": "archived", "query": "完全不存在的关键词xyz999"}
        )
        self.assertEqual(res_empty["count"], 0)
        self.assertIn("hint", res_empty)

    def test_session_detail_reads_archived_session_without_unarchiving(self) -> None:
        """对已归档会话调用 session_detail 应严格只读返回 archived=True 与回合预览，不触发取消归档。"""
        class ArchivedReadOnlyClient:
            def __init__(self) -> None:
                self.is_connected = True
                self.calls: list[tuple[str, dict[str, Any]]] = []

            def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
                self.calls.append((method, params))
                if method == "thread/read":
                    return {
                        "thread": {
                            "id": params["threadId"],
                            "name": "归档排查会话",
                            "preview": "原始提问预览",
                            "cwd": "/repo/agent",
                            "path": "/home/u/.codex/archived_sessions/arch-detail.jsonl",
                            "status": {"type": "notLoaded"},
                        }
                    }
                if method == "thread/queue/list":
                    return {"data": []}
                if method == "thread/turns/list":
                    return {"data": [{"id": "t-1", "status": "completed"}]}
                if method == "thread/items/list":
                    if params.get("sortDirection") == "asc":
                        return {
                            "data": [
                                {
                                    "item": {
                                        "type": "userMessage",
                                        "content": [{"type": "text", "text": "核查配置"}],
                                    }
                                }
                            ]
                        }
                    return {
                        "data": [
                            {
                                "item": {
                                    "type": "agentMessage",
                                    "text": "已核查完毕，支持直接开启。",
                                }
                            }
                        ]
                    }
                raise AssertionError(f"Unexpected RPC: {method} {params}")

            def close(self) -> None:
                self.is_connected = False

        fake_client = ArchivedReadOnlyClient()
        server = RouterMcpServer(
            self.config,
            store=self.store,
            app_client_factory=lambda: fake_client,
            worktree_root=self.worktree_root,
        )
        detail = server.dispatch_tool("session_detail", {"thread_id": "arch-detail-0001"})
        self.assertTrue(detail["archived"])
        self.assertEqual(detail["display_title"], "归档排查会话")
        self.assertEqual(detail["project"], "agent")
        self.assertEqual(detail["cwd"], "/repo/agent")
        self.assertEqual(len(detail["recent_turns_chronological"]), 1)
        called_methods = [m for m, _ in fake_client.calls]
        self.assertNotIn("thread/unarchive", called_methods)
        self.assertNotIn("thread/resume", called_methods)

    def test_dispatch_archived_direct_unarchives_resumes_and_is_idempotent(self) -> None:
        """对已归档会话确认 direct_turn_start 应自动取消归档+resume+turn/start+即刻入库，并幂等容忍已提前取消归档。"""
        class ArchivedDispatchClient:
            def __init__(self, *, already_unarchived: bool = False) -> None:
                self.is_connected = True
                self.already_unarchived = already_unarchived
                self.calls: list[tuple[str, dict[str, Any]]] = []

            def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
                self.calls.append((method, params))
                if method == "thread/read":
                    return {
                        "thread": {
                            "id": params["threadId"],
                            "name": "旧归档排查",
                            "preview": "排查 agent 超时",
                            "cwd": str(self.repo_dir) if hasattr(self, "repo_dir") else "/tmp/demo",
                            "path": "/home/u/.codex/archived_sessions/arch-direct.jsonl",
                            "source": "vscode",
                            "status": {"type": "notLoaded"},
                        }
                    }
                if method == "thread/unarchive":
                    if self.already_unarchived:
                        raise RpcError(
                            "thread/unarchive",
                            {"code": -32600, "message": "no archived rollout found"},
                        )
                    return {"thread": {"id": params["threadId"], "status": {"type": "notLoaded"}}}
                if method == "thread/resume":
                    return {"thread": {"id": params["threadId"]}}
                if method == "turn/start":
                    return {"turn": {"id": "turn-after-unarchive-1"}}
                raise AssertionError(f"Unexpected RPC: {method} {params}")

            def close(self) -> None:
                self.is_connected = False

        # 场景 1：正常取消归档 -> resume -> turn/start -> 立即出现在 recent 列表
        client1 = ArchivedDispatchClient(already_unarchived=False)
        client1.repo_dir = self.repo_dir
        server1 = RouterMcpServer(
            self.config,
            store=self.store,
            app_client_factory=lambda: client1,
            worktree_root=self.worktree_root,
        )
        cfm = server1.dispatch_tool(
            "session_dispatch",
            {"thread_id": "arch-direct-0001", "prompt": "接着排查日志"},
        )
        self.assertEqual(cfm["status"], "confirmation_required")
        self.assertTrue(cfm["target_archived"])
        self.assertIn("取消归档", cfm["options"][0]["short_label"])

        res = server1.dispatch_tool(
            "session_dispatch",
            {
                "thread_id": "arch-direct-0001",
                "confirmation_token": cfm["confirmation_token"],
                "chosen_strategy": "direct_turn_start",
            },
        )
        self.assertEqual(res["status"], "dispatched")
        self.assertTrue(res["unarchived"])
        seq = [m for m, _ in client1.calls if m in ("thread/unarchive", "thread/resume", "turn/start")]
        self.assertEqual(seq, ["thread/unarchive", "thread/resume", "turn/start"])
        recent = server1.dispatch_tool("sessions_list", {"scope": "recent"})
        recent_ids = [s["thread_id"] for s in recent["sessions"]]
        self.assertIn("arch-direct-0001", recent_ids)

        # 场景 2：确认期间已被外部提前取消归档 -> 幂等容忍并继续完成派发
        client2 = ArchivedDispatchClient(already_unarchived=True)
        client2.repo_dir = self.repo_dir
        server2 = RouterMcpServer(
            self.config,
            store=self.store,
            app_client_factory=lambda: client2,
            worktree_root=self.worktree_root,
        )
        cfm2 = server2.dispatch_tool(
            "session_dispatch",
            {"thread_id": "arch-direct-0002", "prompt": "核对收尾"},
        )
        res2 = server2.dispatch_tool(
            "session_dispatch",
            {
                "thread_id": "arch-direct-0002",
                "confirmation_token": cfm2["confirmation_token"],
                "chosen_strategy": "direct_turn_start",
            },
        )
        self.assertEqual(res2["status"], "dispatched")
        self.assertFalse(res2["unarchived"])

    def test_dispatch_archived_fork_keeps_source_archived_on_success_and_error(self) -> None:
        """对已归档会话选择 fork 时临时取消归档并在成功或失败时都确保恢复归档；仅作参考会话时不取消归档。"""
        class ArchivedForkClient:
            def __init__(self, *, fail_fork: bool = False, repo_cwd: str = "/tmp/demo") -> None:
                self.is_connected = True
                self.fail_fork = fail_fork
                self.repo_cwd = repo_cwd
                self.calls: list[tuple[str, dict[str, Any]]] = []

            def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
                self.calls.append((method, params))
                if method == "thread/read":
                    return {
                        "thread": {
                            "id": params["threadId"],
                            "name": "归档源会话",
                            "cwd": self.repo_cwd,
                            "path": "/home/u/.codex/archived_sessions/arch-src.jsonl",
                            "status": {"type": "notLoaded"},
                        }
                    }
                if method == "thread/unarchive":
                    return {"thread": {"id": params["threadId"]}}
                if method == "thread/archive":
                    return {}
                if method == "thread/fork":
                    if self.fail_fork:
                        raise RpcError("thread/fork", {"code": -32000, "message": "disk full"})
                    return {"thread": {"id": "forked-from-arch-0001", "cwd": self.repo_cwd}}
                if method == "thread/start":
                    return {"thread": {"id": "new-ref-consumer-0001", "cwd": params["cwd"]}}
                if method == "thread/name/set":
                    return {}
                if method == "thread/inject_items":
                    return {}
                if method == "turn/start":
                    return {"turn": {"id": "turn-fork-1"}}
                raise AssertionError(f"Unexpected RPC: {method} {params}")

            def close(self) -> None:
                self.is_connected = False

        # 场景 1：fork_shared 成功 -> 临时 unarchive -> fork -> 恢复 archive
        c_ok = ArchivedForkClient(fail_fork=False, repo_cwd=str(self.repo_dir))
        s_ok = RouterMcpServer(
            self.config,
            store=self.store,
            app_client_factory=lambda: c_ok,
            worktree_root=self.worktree_root,
        )
        cfm_ok = s_ok.dispatch_tool(
            "session_dispatch",
            {
                "thread_id": "arch-src-0001",
                "prompt": "只读核查历史结论",
                "recommended_mode": "fork",
                "fork_worktree": False,
            },
        )
        res_ok = s_ok.dispatch_tool(
            "session_dispatch",
            {
                "thread_id": "arch-src-0001",
                "confirmation_token": cfm_ok["confirmation_token"],
                "chosen_strategy": "fork_shared",
            },
        )
        self.assertEqual(res_ok["status"], "dispatched")
        self.assertTrue(res_ok["source_remained_archived"])
        self.assertEqual(res_ok["result_thread_id"], "forked-from-arch-0001")
        seq_ok = [
            m for m, _ in c_ok.calls if m in ("thread/unarchive", "thread/fork", "thread/archive")
        ]
        self.assertEqual(seq_ok, ["thread/unarchive", "thread/fork", "thread/archive"])

        # 场景 2：fork 异常失败 -> finally 依然把原会话重新归档
        c_err = ArchivedForkClient(fail_fork=True, repo_cwd=str(self.repo_dir))
        s_err = RouterMcpServer(
            self.config,
            store=self.store,
            app_client_factory=lambda: c_err,
            worktree_root=self.worktree_root,
        )
        cfm_err = s_err.dispatch_tool(
            "session_dispatch",
            {"thread_id": "arch-src-0001", "prompt": "测试失败恢复归档"},
        )
        with self.assertRaises(RpcError):
            s_err.dispatch_tool(
                "session_dispatch",
                {
                    "thread_id": "arch-src-0001",
                    "confirmation_token": cfm_err["confirmation_token"],
                    "chosen_strategy": "fork_shared",
                },
            )
        seq_err = [
            m for m, _ in c_err.calls if m in ("thread/unarchive", "thread/fork", "thread/archive")
        ]
        self.assertEqual(seq_err, ["thread/unarchive", "thread/fork", "thread/archive"])

        # 场景 3：create_new 仅勾选归档会话作为参考 -> 严禁取消归档原会话
        c_ref = ArchivedForkClient(fail_fork=False, repo_cwd=str(self.repo_dir))
        s_ref = RouterMcpServer(
            self.config,
            store=self.store,
            app_client_factory=lambda: c_ref,
            worktree_root=self.worktree_root,
        )
        cfm_ref = s_ref.dispatch_tool(
            "session_dispatch",
            {
                "prompt": "总结归档会话关于 tool_search 的结论",
                "recommended_target": "new_session",
                "reference_thread_ids": ["arch-src-0001"],
                "recommended_cwd": str(self.repo_dir),
            },
        )
        self.assertTrue(cfm_ref["reference_sessions"][0]["archived"])
        res_ref = s_ref.dispatch_tool(
            "session_dispatch",
            {
                "confirmation_token": cfm_ref["confirmation_token"],
                "chosen_strategy": "create_new",
                "cwd": str(self.repo_dir),
                "reference_thread_ids": ["arch-src-0001"],
            },
        )
        self.assertEqual(res_ref["status"], "created")
        ref_methods = [m for m, _ in c_ref.calls]
        self.assertNotIn("thread/unarchive", ref_methods)
        inject_call = next(p for m, p in c_ref.calls if m == "thread/inject_items")
        self.assertIn("archived_sessions/arch-src.jsonl", str(inject_call))


if __name__ == "__main__":
    unittest.main()
