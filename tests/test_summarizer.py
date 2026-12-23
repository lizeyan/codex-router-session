"""测试 Layer 2 全会话摘要器：冷启动/增量双模式、glossary 合并与 outputSchema 降级。"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from codex_router.app_server import RpcError
from codex_router.config import RouterConfig
from codex_router.store import RouterStore
from codex_router.summarizer import SessionSummarizer, parse_summary_json


class FakeSummarizerClient:
    """模拟 ephemeral 轻量模型调用，支持测试 outputSchema 降级分支。"""

    def __init__(self, summary_json: dict[str, Any], *, fail_output_schema: bool = False) -> None:
        self.summary_json = summary_json
        self.fail_output_schema = fail_output_schema
        self.started_ephemeral = False
        self.fallback_used = False
        self._notifications: list[dict[str, Any]] = []

    def notification_watermark(self) -> int:
        return len(self._notifications)

    def notifications_since(self, watermark: int) -> list[dict[str, Any]]:
        return self._notifications[watermark:]

    def wait_for_notification(self, predicate: Any, timeout: float = 30.0, since_watermark: int = 0) -> Any:
        for msg in self._notifications[since_watermark:]:
            if predicate(msg):
                return msg
        return None

    def request(self, method: str, params: dict[str, Any], timeout: float = 20.0) -> dict[str, Any]:
        if method == "thread/turns/list":
            return {"data": [{"id": "t1", "status": "completed"}]}
        if method == "thread/items/list":
            if params.get("sortDirection") == "asc":
                return {
                    "data": [
                        {
                            "item": {
                                "type": "userMessage",
                                "content": [{"type": "text", "text": "排查 ACC CPU 飙高并修复切窗推理"}],
                            }
                        }
                    ]
                }
            return {
                "data": [
                    {
                        "item": {
                            "type": "agentMessage",
                            "text": "已定位切窗逻辑截断上下文，正在补充回归测试",
                        }
                    }
                ]
            }
        if method == "thread/start":
            self.started_ephemeral = bool(params.get("ephemeral"))
            return {"thread": {"id": "ephem-sum-1"}}
        if method == "turn/start":
            if self.fail_output_schema and "outputSchema" in params:
                self.fallback_used = True
                raise RpcError("turn/start", {"code": -32602, "message": "outputSchema unsupported"})
            self._notifications.append(
                {
                    "method": "item/completed",
                    "params": {
                        "threadId": "ephem-sum-1",
                        "item": {
                            "type": "agentMessage",
                            "text": "```json\n"
                            + json.dumps(self.summary_json, ensure_ascii=False)
                            + "\n```",
                        },
                    },
                }
            )
            self._notifications.append(
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": "ephem-sum-1",
                        "turn": {"id": "sum-turn-1", "status": "completed"},
                    },
                }
            )
            return {"turn": {"id": "sum-turn-1"}}
        raise AssertionError(f"Unexpected RPC: {method}")


class SummarizerTest(unittest.TestCase):
    """验证 Layer 2 摘要解析、冷启动与增量 glossary 累积。"""

    def setUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp_dir.name) / "state.sqlite"
        self.config = RouterConfig(db_path=self.db_path)
        self.store = RouterStore(self.db_path)

    def tearDown(self) -> None:
        self._tmp_dir.cleanup()

    def test_parse_fenced_json_and_glossary(self) -> None:
        """解析带 Markdown 代码块包裹的 JSON 输出并规整术语表。"""
        raw = '```json\n{"recommended_title":"ACC CPU 根因定位与切窗修复","mission":"修复切窗丢失","progress_short":"回归测试通过","progress_detail":"已修复切窗截断并通过回归","blocker_or_risk":"","next_step":"准备提交","followup_status":"awaiting_user","glossary_entries":[{"term":"ACC CPU","meaning":"核心性能诊断场景"}]}\n```'
        parsed = parse_summary_json(raw)
        self.assertEqual(parsed["blocker_or_risk"], "无")
        self.assertEqual(parsed["followup_status"], "awaiting_user")
        self.assertEqual(parsed["glossary"], {"ACC CPU": "核心性能诊断场景"})
        # 旧模型漏传或传非法值时温和降级为 None，不中断解析
        legacy = parse_summary_json('{"recommended_title":"t","mission":"m","progress_short":"p","progress_detail":"d","blocker_or_risk":"无","next_step":"n","glossary_entries":[]}')
        self.assertIsNone(legacy["followup_status"])

    def test_bootstrap_then_incremental_preserves_glossary_and_fallback(self) -> None:
        """验证冷启动 -> 增量更新合并历史 glossary，且支持 outputSchema 自动降级。"""
        tid = "acc-cpu-thread-0001"
        now_ts = int(time.time())
        self.store.upsert_session_facts(
            thread_id=tid,
            parent_thread_id=None,
            name=None,
            preview="排查 ACC CPU 飙高并修复切窗推理",
            cwd="/repo/faultscout",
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
        first_client = FakeSummarizerClient(
            {
                "recommended_title": "ACC CPU 根因定位与切窗修复",
                "mission": "定位 ACC CPU 异常并修复诊断切窗丢失上下文",
                "progress_short": "已定位切窗截断原因，正补回归测试",
                "progress_detail": "定位到时间窗切分逻辑丢弃前置状态，正在编写覆盖测试",
                "blocker_or_risk": "无",
                "next_step": "跑完回归并提交",
                "glossary_entries": [{"term": "ACC CPU", "meaning": "重点诊断 Case 锚点"}],
            },
            fail_output_schema=True,
        )
        summarizer = SessionSummarizer(first_client, self.store, self.config)
        facts = {
            "thread_id": tid,
            "short_id": tid[:8],
            "name": None,
            "status": "active",
            "active_flags": [],
            "cwd_short": "repo/faultscout",
            "git_branch": "main",
            "latest_turn_duration_s": 40.0,
            "silent_duration_s": 5.0,
            "in_progress_item": None,
            "opening_user_prompt": "排查 ACC CPU 飙高并修复切窗推理",
            "recent_agent_msgs_chronological": [],
            "recent_commands_chronological": [],
            "anomalies": [],
        }
        first_res = summarizer.summarize_session(facts=facts, active_subagents=[])
        self.assertIsNotNone(first_res)
        self.assertTrue(first_client.started_ephemeral)
        self.assertTrue(first_client.fallback_used)

        # 增量第二轮只返回新术语，应保留首轮 glossary
        second_client = FakeSummarizerClient(
            {
                "recommended_title": "ACC CPU 根因定位与切窗修复",
                "mission": "定位 ACC CPU 异常并修复诊断切窗丢失上下文",
                "progress_short": "回归测试全部通过，待合并",
                "progress_detail": "切窗修复和回归测试均已通过验证",
                "blocker_or_risk": "无",
                "next_step": "发起 MR 评审",
                "followup_status": "waiting_external",
                "glossary_entries": [{"term": "切窗推理", "meaning": "长监控窗口分段分析逻辑"}],
            }
        )
        summarizer_inc = SessionSummarizer(second_client, self.store, self.config)
        second_res = summarizer_inc.summarize_session(facts=facts, active_subagents=[])
        self.assertIsNotNone(second_res)

        saved = self.store.get_session(tid)
        assert saved is not None
        self.assertTrue(saved["bootstrap_done"])
        self.assertEqual(saved["display_title"], "ACC CPU 根因定位与切窗修复")
        self.assertEqual(saved["followup"]["status"], "waiting_external")
        self.assertIn("ACC CPU", saved["summary"]["glossary"])
        self.assertIn("切窗推理", saved["summary"]["glossary"])


if __name__ == "__main__":
    unittest.main()
