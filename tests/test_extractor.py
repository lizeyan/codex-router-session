"""测试 Layer 1 只读采集器：sub-agent 判定边界、批注清洗、时间正序与四类异常检测。"""

from __future__ import annotations

import unittest
from typing import Any

from codex_router.config import RouterConfig
from codex_router.extractor import (
    build_thread_url,
    clean_user_prompt,
    detect_anomalies,
    extract_subagent_parent_id,
    format_thread_markdown_link,
    infer_project_name,
    inspect_thread_facts,
    is_thread_archived,
    select_spine_indices,
)


class FakeReadOnlyClient:
    """只读模拟客户端，用于断言 inspect_thread_facts 绝不调用 thread/resume 且正确反序。"""

    def __init__(self, turns: list[dict[str, Any]], items_desc: list[dict[str, Any]], items_asc: list[dict[str, Any]]) -> None:
        self.turns = turns
        self.items_desc = items_desc
        self.items_asc = items_asc
        self.methods_called: list[str] = []

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.methods_called.append(method)
        if method == "thread/turns/list":
            return {"data": self.turns}
        if method == "thread/items/list":
            if params.get("sortDirection") == "asc":
                return {"data": self.items_asc}
            return {"data": self.items_desc}
        raise AssertionError(f"Unexpected RPC method: {method}")


class ExtractorTest(unittest.TestCase):
    """验证 v1.2 真机校准后的所有提取与判定规则。"""

    def test_subagent_parent_vs_attached_thread_boundary(self) -> None:
        """source.subAgent.thread_spawn 识别为子代理，但 attachedToThreadId 严禁折叠。"""
        real_subagent = {
            "id": "sub-1",
            "parentThreadId": None,
            "source": {
                "subAgent": {
                    "thread_spawn": {"parent_thread_id": "parent-real-001"}
                }
            },
        }
        self.assertEqual(extract_subagent_parent_id(real_subagent), "parent-real-001")

        desktop_attached_session = {
            "id": "user-linked-2",
            "parentThreadId": None,
            "attachedToThreadId": "some-other-user-thread",
            "source": "vscode",
        }
        self.assertIsNone(extract_subagent_parent_id(desktop_attached_session))

    def test_clean_user_prompt_strips_annotations_template(self) -> None:
        """剥离 Response annotations 模板与图片标签，保留真实批注与正文诉求。"""
        raw_prompt = (
            "# Response annotations:\n"
            "<response-annotations>\n"
            '[{"id":"1","text":"修复方舟语音告警误报","annotation":"直接写排除流式接口"}]\n'
            "</response-annotations>\n"
            "## My request:\n请同步更新标题规范 <image name=[Image #1]>desc</image>"
        )
        cleaned = clean_user_prompt(raw_prompt)
        self.assertIn("直接写排除流式接口", cleaned)
        self.assertIn("请同步更新标题规范", cleaned)
        self.assertIn("[附截图]", cleaned)
        self.assertNotIn("<response-annotations>", cleaned)

    def test_select_spine_indices_covers_head_mid_tail(self) -> None:
        """长会话骨架采样涵盖首 2 轮、中段里程碑与最近 4 轮，且严格递增。"""
        self.assertEqual(select_spine_indices(5), [0, 1, 2, 3, 4])
        picked = select_spine_indices(20)
        self.assertEqual(picked[:2], [0, 1])
        self.assertEqual(picked[-4:], [16, 17, 18, 19])
        self.assertTrue(any(2 <= idx < 16 for idx in picked))
        self.assertEqual(picked, sorted(set(picked)))

    def test_detect_four_anomaly_classes(self) -> None:
        """验证 P0 硬异常、P1 重试死循环、P1 人工阻塞超时与 P1 静默卡死四类规则。"""
        cfg = RouterConfig(
            approval_timeout_seconds=300,
            silent_hang_seconds=600,
            retry_loop_threshold=3,
        )
        p0_list = detect_anomalies(
            status="systemError",
            active_flags=[],
            latest_turn_status="failed",
            latest_turn_error={"code": "contextWindowExceeded"},
            consecutive_fails=0,
            silent_duration_s=10,
            in_progress_item=None,
            config=cfg,
        )
        self.assertEqual([item["kind"] for item in p0_list], ["hard_error"])
        self.assertEqual(p0_list[0]["level"], "P0")

        retry_list = detect_anomalies(
            status="active",
            active_flags=[],
            latest_turn_status="inProgress",
            latest_turn_error=None,
            consecutive_fails=3,
            silent_duration_s=20,
            in_progress_item=None,
            config=cfg,
        )
        self.assertEqual([item["kind"] for item in retry_list], ["retry_loop"])

        block_list = detect_anomalies(
            status="active",
            active_flags=["waitingOnApproval"],
            latest_turn_status="inProgress",
            latest_turn_error=None,
            consecutive_fails=0,
            silent_duration_s=360,
            in_progress_item=None,
            config=cfg,
        )
        self.assertEqual([item["kind"] for item in block_list], ["human_block_timeout"])

        hang_list = detect_anomalies(
            status="active",
            active_flags=[],
            latest_turn_status="inProgress",
            latest_turn_error=None,
            consecutive_fails=0,
            silent_duration_s=720,
            in_progress_item={"type": "commandExecution", "detail": "pytest"},
            config=cfg,
        )
        self.assertEqual([item["kind"] for item in hang_list], ["silent_hang"])

    def test_stale_system_error_ignored_when_new_turn_in_progress(self) -> None:
        """旧快照残留 status=systemError 但最新回合已无错 inProgress 时，严禁误报幽灵 P0。"""
        cfg = RouterConfig()
        anomalies = detect_anomalies(
            status="systemError",
            active_flags=[],
            latest_turn_status="inProgress",
            latest_turn_error=None,
            consecutive_fails=0,
            silent_duration_s=5,
            in_progress_item=None,
            config=cfg,
            latest_turn_id="turn-fresh-001",
        )
        self.assertEqual(anomalies, [])

    def test_hard_error_signature_binds_to_turn_id_not_transient_status(self) -> None:
        """hard_error 去重签名应按失败回合 ID 归一化，避免状态抖动导致重复 P0。"""
        cfg = RouterConfig()
        err_payload = {"codexErrorInfo": "other", "message": "upstream failed"}
        first = detect_anomalies(
            status="systemError",
            active_flags=[],
            latest_turn_status="failed",
            latest_turn_error=err_payload,
            consecutive_fails=0,
            silent_duration_s=5,
            in_progress_item=None,
            config=cfg,
            latest_turn_id="turn-fail-xyz",
        )
        second = detect_anomalies(
            status="idle",
            active_flags=[],
            latest_turn_status="failed",
            latest_turn_error=err_payload,
            consecutive_fails=0,
            silent_duration_s=120,
            in_progress_item=None,
            config=cfg,
            latest_turn_id="turn-fail-xyz",
        )
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]["signature"], second[0]["signature"])
        self.assertIn("turn-fail-xyz", first[0]["signature"])

    def test_inspect_thread_facts_chronological_order_and_read_only(self) -> None:
        """验证近期消息按从旧到新排列、零 thread/resume 调用，且尾部成功会重置连续失败计数。"""
        now_ts = 1_700_000_000.0
        fake_client = FakeReadOnlyClient(
            turns=[
                {
                    "id": "turn-latest",
                    "status": "inProgress",
                    "startedAt": now_ts - 90,
                }
            ],
            items_desc=[
                {
                    "completedAtMs": int((now_ts - 5) * 1000),
                    "item": {
                        "id": "item-3",
                        "type": "agentMessage",
                        "phase": "commentary",
                        "text": "测试已全部通过",
                    },
                },
                {
                    "completedAtMs": int((now_ts - 10) * 1000),
                    "item": {
                        "id": "item-2",
                        "type": "commandExecution",
                        "command": "pytest",
                        "status": "completed",
                        "exitCode": 0,
                    },
                },
                {
                    "completedAtMs": int((now_ts - 40) * 1000),
                    "item": {
                        "id": "item-1",
                        "type": "agentMessage",
                        "phase": "commentary",
                        "text": "早期报错正在修复",
                    },
                },
            ],
            items_asc=[
                {
                    "item": {
                        "id": "item-0",
                        "type": "userMessage",
                        "content": [{"type": "text", "text": "修复 ACC CPU 切窗推理"}],
                    }
                }
            ],
        )
        facts = inspect_thread_facts(
            fake_client,
            {
                "id": "tid-chron-123456",
                "status": {"type": "active", "activeFlags": []},
                "cwd": "/workspace/faultscout",
                "gitInfo": {"branch": "fix-acc"},
                "updatedAt": now_ts - 5,
                "source": "vscode",
            },
            now_ts=now_ts,
            is_loaded=True,
            config=RouterConfig(),
        )
        self.assertNotIn("thread/resume", fake_client.methods_called)
        self.assertEqual(facts["consecutive_fails"], 0)
        self.assertEqual(facts["active_turn_id"], "turn-latest")
        # 时间正序：早期消息在前，最新通过消息在后
        msgs = facts["recent_agent_msgs_chronological"]
        self.assertEqual(len(msgs), 2)
        self.assertIn("早期报错", msgs[0])
        self.assertIn("测试已全部通过", msgs[1])

    def test_retry_loop_threshold_idle_and_file_change_progress(self) -> None:
        """偶发 1~5 次工具报错、已空闲会话或中间有文件修改进展时，均不误报 retry_loop。"""
        default_cfg = RouterConfig()
        self.assertEqual(default_cfg.retry_loop_threshold, 6)

        # 5 次失败低于默认阈值 6 -> 不告警
        below_thresh = detect_anomalies(
            status="active",
            active_flags=[],
            latest_turn_status="inProgress",
            latest_turn_error=None,
            consecutive_fails=5,
            silent_duration_s=15,
            in_progress_item=None,
            config=default_cfg,
        )
        self.assertEqual(below_thresh, [])

        # 已转入 idle 的会话即使尾部有 6 次失败也不报 retry_loop
        idle_session = detect_anomalies(
            status="idle",
            active_flags=[],
            latest_turn_status="completed",
            latest_turn_error=None,
            consecutive_fails=6,
            silent_duration_s=15,
            in_progress_item=None,
            config=default_cfg,
        )
        self.assertEqual(idle_session, [])

        # active 且连续失败 >= 6 -> 触发 retry_loop
        at_thresh = detect_anomalies(
            status="active",
            active_flags=[],
            latest_turn_status="inProgress",
            latest_turn_error=None,
            consecutive_fails=6,
            silent_duration_s=15,
            in_progress_item=None,
            config=default_cfg,
        )
        self.assertEqual([item["kind"] for item in at_thresh], ["retry_loop"])

        # 工具失败之间夹有成功 fileChange 说明仍在实质推进，打断连续失败统计
        now_ts = 1_700_000_000.0
        fake_client = FakeReadOnlyClient(
            turns=[{"id": "t1", "status": "inProgress", "startedAt": now_ts - 60}],
            items_desc=[
                {
                    "completedAtMs": int((now_ts - 5) * 1000),
                    "item": {
                        "id": "cmd-fail-1",
                        "type": "commandExecution",
                        "command": "pytest",
                        "status": "failed",
                        "exitCode": 1,
                    },
                },
                {
                    "completedAtMs": int((now_ts - 10) * 1000),
                    "item": {
                        "id": "edit-1",
                        "type": "fileChange",
                        "status": "completed",
                        "changes": [{"path": "/workspace/faultscout/a.py"}],
                    },
                },
                {
                    "completedAtMs": int((now_ts - 20) * 1000),
                    "item": {
                        "id": "cmd-fail-2",
                        "type": "commandExecution",
                        "command": "pytest",
                        "status": "failed",
                        "exitCode": 1,
                    },
                },
            ],
            items_asc=[],
        )
        facts = inspect_thread_facts(
            fake_client,
            {
                "id": "tid-progress-1",
                "status": {"type": "active", "activeFlags": []},
                "cwd": "/workspace/.codex/worktrees/65cb/FaultScout",
                "updatedAt": now_ts - 5,
                "source": "vscode",
            },
            now_ts=now_ts,
            is_loaded=True,
            config=default_cfg,
        )
        self.assertEqual(facts["consecutive_fails"], 1)
        self.assertEqual(infer_project_name("/workspace/.codex/worktrees/65cb/FaultScout"), "FaultScout")
        self.assertEqual(infer_project_name("/home/user/api_server"), "api_server")
        self.assertEqual(infer_project_name(None), "other")

    def test_build_thread_url_and_markdown_link_escaping(self) -> None:
        """深链应区分本机与 Remote SSH、避免 hostId 二次编码，并安全转义标题方括号。"""
        tid = "01a27cc6-1111-7777-8888-abcdef012345"
        self.assertEqual(build_thread_url(tid), f"codex://threads/{tid}")
        self.assertEqual(build_thread_url(""), "")
        self.assertEqual(
            build_thread_url(tid, host_id="remote-ssh-discovered:devbox"),
            f"codex://threads/{tid}?hostId=remote-ssh-discovered%3Adevbox",
        )
        # 用户直接复制 URL 中的已编码 hostId 时，不得重复编码为 %253A
        self.assertEqual(
            build_thread_url(tid, host_id="remote-ssh-discovered%3Adevbox"),
            f"codex://threads/{tid}?hostId=remote-ssh-discovered%3Adevbox",
        )

        link = format_thread_markdown_link(
            "[SPIKE]  评估 ACC\\CPU\n能力",
            tid,
            host_id="remote-ssh-discovered:devbox",
        )
        self.assertEqual(
            link,
            f"[\\[SPIKE\\] 评估 ACC\\\\CPU 能力](codex://threads/{tid}?hostId=remote-ssh-discovered%3Adevbox)",
        )
        self.assertEqual(
            format_thread_markdown_link("", tid),
            f"[01a27cc6](codex://threads/{tid})",
        )

    def test_is_thread_archived_detects_rollout_path_and_explicit_flag(self) -> None:
        """依据 rollout 路径是否位于 archived_sessions 或显式 archived 字段准确识别归档态。"""
        self.assertTrue(
            is_thread_archived(
                {
                    "id": "arch-path-1",
                    "path": "/home/u/.codex/archived_sessions/rollout-2026-12-23.jsonl",
                }
            )
        )
        self.assertFalse(
            is_thread_archived(
                {
                    "id": "active-path-1",
                    "path": "/home/u/.codex/sessions/2026/12/24/rollout-2026-12-24.jsonl",
                }
            )
        )
        self.assertTrue(is_thread_archived({"id": "flag-1", "archived": True}))
        self.assertFalse(is_thread_archived({"id": "empty-1"}))
        self.assertFalse(is_thread_archived(None))

if __name__ == "__main__":
    unittest.main()
