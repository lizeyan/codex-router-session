"""测试 SQLite WAL 持久化层：人工标题锁定、子代理聚合、冷却去重与告警控制。"""

from __future__ import annotations

import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from codex_router.store import RouterStore


class RouterStoreTest(unittest.TestCase):
    """验证 RouterStore 的核心不变量与边界行为。"""

    def setUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp_dir.name) / "state.sqlite"
        self.store = RouterStore(self.db_path)

    def tearDown(self) -> None:
        self._tmp_dir.cleanup()

    def test_manual_title_lock_and_router_auto_promotion(self) -> None:
        """用户手工标题永久锁定；router_auto 在用户改名后自动晋升为 user_manual。"""
        now_ts = int(time.time())
        # 1. 人工手工短标题：入库即为 user_manual，摘要推荐标题不得覆盖 display_title
        self.store.upsert_session_facts(
            thread_id="01a20001-aaaa-bbbb-cccc-000000000001",
            parent_thread_id=None,
            name="黑屏规则排除流式音频接口",
            preview="请帮我修改黑屏规则配置，排除 ark_speech 流式音频接口",
            cwd="/repo/demo",
            git_branch="main",
            source_kind="vscode",
            status="idle",
            active_flags=[],
            active_turn_id=None,
            has_unread=False,
            last_activity_at=now_ts,
            consecutive_fails=0,
            last_seen_item_id="item-1",
            facts={},
        )
        self.store.save_session_summary(
            "01a20001-aaaa-bbbb-cccc-000000000001",
            mission="修改黑屏告警规则",
            progress_short="已完成规则过滤修改",
            progress_detail="已在配置中排除流式音频方法并推送",
            blocker_or_risk="无",
            next_step="等待线上观察",
            glossary={},
            recommended_title="模型试图覆写的新标题",
        )
        manual_sess = self.store.get_session("01a20001")
        self.assertIsNotNone(manual_sess)
        assert manual_sess is not None
        self.assertEqual(manual_sess["title_source"], "user_manual")
        self.assertEqual(manual_sess["display_title"], "黑屏规则排除流式音频接口")

        # 2. router_auto 标题：摘要可以优化展示别名，但一旦用户改名立即晋升锁定
        auto_tid = "01a20002-aaaa-bbbb-cccc-000000000002"
        self.store.upsert_session_facts(
            thread_id=auto_tid,
            parent_thread_id=None,
            name="初始化自动化测试框架",
            preview="初始化自动化测试框架",
            cwd="/repo/demo",
            git_branch="main",
            source_kind="appServer",
            status="active",
            active_flags=[],
            active_turn_id="turn-1",
            has_unread=False,
            last_activity_at=now_ts,
            consecutive_fails=0,
            last_seen_item_id="item-2",
            facts={},
            explicit_title_source="router_auto",
        )
        self.store.apply_realtime_status(auto_tid, name="用户手改测试标题")
        promoted = self.store.get_session(auto_tid)
        assert promoted is not None
        self.assertEqual(promoted["title_source"], "user_manual")
        self.assertEqual(promoted["display_title"], "用户手改测试标题")

    def test_subagent_rollup_and_router_exclusion(self) -> None:
        """顶层列表正确聚合 sub-agent，并彻底排除 Router 自身会话。"""
        now_ts = int(time.time())
        self.store.set_meta("router_thread_id", "router-self-0000")

        for tid, parent_id, status in (
            ("router-self-0000", None, "active"),
            ("parent-0001-xxxx", None, "active"),
            ("sub-0001-active", "parent-0001-xxxx", "active"),
            ("sub-0002-idle", "parent-0001-xxxx", "idle"),
        ):
            self.store.upsert_session_facts(
                thread_id=tid,
                parent_thread_id=parent_id,
                name=tid,
                preview=tid,
                cwd="/repo/app",
                git_branch="main",
                source_kind="subAgent" if parent_id else "vscode",
                status=status,
                active_flags=[],
                active_turn_id="t1" if status == "active" else None,
                has_unread=False,
                last_activity_at=now_ts,
                consecutive_fails=0,
                last_seen_item_id=None,
                facts={},
            )

        top_list = self.store.list_top_level_sessions(
            scope="recent", exclude_thread_id="router-self-0000"
        )
        self.assertEqual(len(top_list), 1)
        parent_entry = top_list[0]
        self.assertEqual(parent_entry["thread_id"], "parent-0001-xxxx")
        self.assertEqual(parent_entry["subagents_summary"]["tracked_count"], 2)
        self.assertEqual(parent_entry["subagents_summary"]["active_count"], 1)

    def test_alert_cooldown_mute_and_ack(self) -> None:
        """验证同类异常冷却去重、静默只抑制 P1/P2 不漏报 P0，以及 ack 生效。"""
        now_ts = int(time.time())
        tid = "session-alert-001"
        self.store.upsert_session_facts(
            thread_id=tid,
            parent_thread_id=None,
            name="测试告警会话",
            preview="测试告警会话",
            cwd="/repo/app",
            git_branch="main",
            source_kind="cli",
            status="active",
            active_flags=["waitingOnApproval"],
            active_turn_id="turn-9",
            has_unread=False,
            last_activity_at=now_ts,
            consecutive_fails=0,
            last_seen_item_id=None,
            facts={},
        )
        first_ev = self.store.record_event_if_not_cooled_down(
            thread_id=tid,
            severity="P1",
            event_type="human_block_timeout",
            dedup_key=f"{tid}:human_block_timeout:waitingOnApproval",
            payload={"detail": "等待审批超时 6m"},
            cooldown_seconds=900,
        )
        self.assertIsNotNone(first_ev)
        # 同 dedup_key 在冷却窗口内被抑制
        dup_ev = self.store.record_event_if_not_cooled_down(
            thread_id=tid,
            severity="P1",
            event_type="human_block_timeout",
            dedup_key=f"{tid}:human_block_timeout:waitingOnApproval",
            payload={"detail": "重复告警"},
            cooldown_seconds=900,
        )
        self.assertIsNone(dup_ev)

        # 开启 60 分钟静默：新的 P1 被抑制，但 P0 硬异常依然记录不漏报
        self.assertTrue(self.store.set_mute(tid, 60))
        muted_p1 = self.store.record_event_if_not_cooled_down(
            thread_id=tid,
            severity="P1",
            event_type="silent_hang",
            dedup_key=f"{tid}:silent_hang",
            payload={"detail": "静默卡死"},
        )
        self.assertIsNone(muted_p1)
        urgent_p0 = self.store.record_event_if_not_cooled_down(
            thread_id=tid,
            severity="P0",
            event_type="hard_error",
            dedup_key=f"{tid}:hard_error",
            payload={"detail": "contextWindowExceeded"},
        )
        self.assertIsNotNone(urgent_p0)

        # ack 全部未处理告警
        acked_count = self.store.ack_events(thread_id=tid)
        self.assertEqual(acked_count, 2)
        self.assertEqual(self.store.list_events(thread_id=tid), [])

    def test_recovery_state_persistence_and_next_retry_at(self) -> None:
        """验证 session_recovery 持久化读写、历史长度裁剪与最早退避到期查询。"""
        tid = "rec-session-0001"
        self.assertIsNone(self.store.get_recovery_state(tid))
        self.assertIsNone(self.store.next_recovery_retry_at())

        long_history = [{"ts": i, "event": "dispatched_continue"} for i in range(20)]
        saved = self.store.upsert_recovery_state(
            tid,
            error_class="sensitive_content",
            attempts=1,
            chain_attempts=1,
            phase="backoff",
            last_failed_turn_id="turn-1",
            last_recovery_turn_id=None,
            last_action="direct_continue",
            phase_started_at=1000,
            next_retry_at=1010.5,
            last_error_summary="sensitive",
            history=long_history,
        )
        self.assertEqual(len(saved["history"]), 12)
        self.assertEqual(self.store.next_recovery_retry_at(), 1010.5)

        loaded = self.store.get_recovery_state(tid)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["attempts"], 1)
        self.assertEqual(loaded["error_class"], "sensitive_content")

    def test_connect_explicitly_closes_connection_on_exit_and_rollback(self) -> None:
        """验证 _connect 退出 with 后会显式关闭底层 SQLite 连接，并在异常时回滚且关闭。"""
        with self.store._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO router_meta(key, value, updated_at) VALUES (?, ?, ?)",
                ("close_test_ok", "1", 100),
            )
        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
        self.assertEqual(self.store.get_meta("close_test_ok"), "1")

        captured: dict[str, sqlite3.Connection] = {}
        with self.assertRaises(RuntimeError):
            with self.store._connect() as err_conn:
                captured["conn"] = err_conn
                err_conn.execute(
                    "INSERT OR REPLACE INTO router_meta(key, value, updated_at) VALUES (?, ?, ?)",
                    ("close_test_rollback", "1", 100),
                )
                raise RuntimeError("模拟事务内异常")
        with self.assertRaises(sqlite3.ProgrammingError):
            captured["conn"].execute("SELECT 1")
        self.assertIsNone(self.store.get_meta("close_test_rollback"))


if __name__ == "__main__":
    unittest.main()
