"""测试完成后滞留提醒引擎（取消未读提醒 / 已读未续 5 次阶梯退避 / 夜间静默 / 热迁移 / 屏蔽闭环）。"""

from __future__ import annotations

import datetime
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any

from codex_router.config import RouterConfig
from codex_router.followup import (
    evaluate_followup_reminders,
    is_in_quiet_hours,
    title_indicates_hold_or_done,
)
from codex_router.mcp_server import RouterMcpServer
from codex_router.pusher import ProactivePusher
from codex_router.store import RouterStore, SCHEMA_VERSION


def _local_ts(hour: int, minute: int = 0, day: int = 23) -> float:
    """构造本机时区指定日期时刻的 Unix 时间戳，消除测试对运行钟点的依赖。"""
    dt = datetime.datetime(2026, 12, day, hour, minute, 0)
    return dt.timestamp()


class FakeFollowupPushClient:
    """极简 app-server 替身，用于验证滞留提醒推送与静默窗口行为。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def request(
        self, method: str, params: dict[str, Any], timeout: float = 20.0
    ) -> dict[str, Any]:
        self.calls.append((method, params))
        if method == "thread/read":
            return {
                "thread": {
                    "id": params["threadId"],
                    "name": "Codex Router",
                    "cwd": "/tmp/router",
                    "archived": False,
                    "status": {"type": "idle", "activeFlags": []},
                }
            }
        if method == "plugin/installed":
            return {"marketplaces": []}
        if method == "thread/inject_items":
            return {}
        if method == "turn/start":
            return {"turn": {"id": "followup-push-turn-1"}}
        raise AssertionError(f"Unexpected RPC: {method} {params}")


class FollowupReminderTest(unittest.TestCase):
    """覆盖 v1.6 滞留提醒的核心规则、边界条件与 MCP 控制动作。"""

    def setUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp_dir.name)
        self.db_path = self.tmp_root / "state.sqlite"
        self.config = RouterConfig(
            db_path=self.db_path,
            router_cwd=self.tmp_root / "router-home",
            cards_output_dir=self.tmp_root / "cards",
        )
        self.store = RouterStore(self.db_path)

    def tearDown(self) -> None:
        self._tmp_dir.cleanup()

    def _seed_active_then_complete(
        self,
        thread_id: str,
        *,
        name: str,
        turn_id: str,
        complete_ts: float,
        has_unread: bool,
        followup_status: str | None = "awaiting_user",
        next_step: str = "请确认修复方案并回复是否合入",
        via_realtime_first: bool = False,
    ) -> None:
        """模拟一次真实业务回合从 active 正常完成转入 idle，并写入 Layer 2 摘要分类。"""
        self.store.upsert_session_facts(
            thread_id=thread_id,
            parent_thread_id=None,
            name=name,
            preview=name,
            cwd="/repo/demo",
            git_branch="main",
            source_kind="vscode",
            status="active",
            active_flags=[],
            active_turn_id=turn_id,
            has_unread=False,
            last_activity_at=int(complete_ts) - 60,
            consecutive_fails=0,
            last_seen_item_id=f"{turn_id}-start",
            facts={"latest_turn_id": turn_id, "latest_turn_status": "inProgress"},
            now_ts=int(complete_ts) - 60,
        )
        if via_realtime_first:
            # 模拟 WebSocket thread/status/changed(idle) 抢在 reconcile_once 前到达的真实竞态
            self.store.apply_realtime_status(
                thread_id, status="idle", active_flags=[], now_ts=int(complete_ts)
            )
        self.store.upsert_session_facts(
            thread_id=thread_id,
            parent_thread_id=None,
            name=name,
            preview=name,
            cwd="/repo/demo",
            git_branch="main",
            source_kind="vscode",
            status="idle",
            active_flags=[],
            active_turn_id=None,
            has_unread=has_unread,
            last_activity_at=int(complete_ts),
            consecutive_fails=0,
            last_seen_item_id=f"{turn_id}-end",
            facts={"latest_turn_id": turn_id, "latest_turn_status": "completed"},
            now_ts=int(complete_ts),
        )
        if followup_status is not None:
            self.store.save_session_summary(
                thread_id,
                mission="演示任务目标",
                progress_short="已完成首版输出",
                progress_detail="详细输出已就绪",
                blocker_or_risk="无",
                next_step=next_step,
                glossary={},
                followup_status=followup_status,
            )

    def test_v15_schema_migrates_cleanly_to_v16_without_data_loss(self) -> None:
        """已存在的 v1.5 SQLite 数据库自动执行幂等 ALTER TABLE 补列并保留历史数据。"""
        legacy_db = self.tmp_root / "legacy_v15.sqlite"
        with sqlite3.connect(str(legacy_db)) as conn:
            conn.executescript(
                """
                CREATE TABLE router_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                INSERT INTO router_meta VALUES ('schema_version', '1.5', 1000);
                CREATE TABLE managed_sessions (
                    thread_id TEXT PRIMARY KEY,
                    parent_thread_id TEXT,
                    name TEXT,
                    display_title TEXT,
                    title_source TEXT NOT NULL DEFAULT 'unknown',
                    cwd TEXT,
                    git_branch TEXT,
                    source_kind TEXT,
                    status TEXT NOT NULL,
                    active_flags_json TEXT NOT NULL DEFAULT '[]',
                    active_turn_id TEXT,
                    has_unread INTEGER NOT NULL DEFAULT 0,
                    last_activity_at INTEGER NOT NULL,
                    waiting_since_at INTEGER,
                    consecutive_fails INTEGER NOT NULL DEFAULT 0,
                    last_seen_item_id TEXT,
                    facts_json TEXT NOT NULL DEFAULT '{}',
                    bootstrap_done INTEGER NOT NULL DEFAULT 0,
                    summary_mission TEXT,
                    summary_progress TEXT,
                    summary_detail TEXT,
                    summary_blocker TEXT,
                    summary_next TEXT,
                    summary_glossary TEXT NOT NULL DEFAULT '{}',
                    summary_updated_at INTEGER,
                    muted_until INTEGER,
                    updated_at INTEGER NOT NULL
                );
                INSERT INTO managed_sessions (
                    thread_id, name, display_title, status, last_activity_at, updated_at
                ) VALUES ('legacy-tid-0001', '历史任务', '历史任务', 'idle', 1000, 1000);
                """
            )
        migrated_store = RouterStore(legacy_db)
        self.assertEqual(migrated_store.get_meta("schema_version"), SCHEMA_VERSION)
        sess = migrated_store.get_session("legacy-tid-0001")
        self.assertIsNotNone(sess)
        assert sess is not None
        self.assertEqual(sess["display_title"], "历史任务")
        self.assertFalse(sess["followup"]["suppressed_forever"])
        self.assertEqual(sess["followup"]["read_idle_reminder_count"], 0)

    def test_cold_start_baseline_suppresses_old_read_idle_and_tracks_recent_unread_after_read(
        self,
    ) -> None:
        """冷启动保护：升级前已读旧会话绝不刷屏；24h 内未读会话未读时不打扰，用户点开阅读后正常进入已读未续计时。"""
        now_ts = _local_ts(14, 0)
        # 1. 升级前已读空闲会话（2 小时前完成）-> 自动基线屏蔽，不发提醒
        self.store.upsert_session_facts(
            thread_id="old-read-0001",
            parent_thread_id=None,
            name="历史已读会话",
            preview="历史已读会话",
            cwd="/repo/demo",
            git_branch="main",
            source_kind="vscode",
            status="idle",
            active_flags=[],
            active_turn_id=None,
            has_unread=False,
            last_activity_at=int(now_ts) - 7200,
            consecutive_fails=0,
            last_seen_item_id="i1",
            facts={"latest_turn_id": "turn-old-read", "latest_turn_status": "completed"},
            now_ts=int(now_ts),
        )
        self.store.save_session_summary(
            "old-read-0001",
            mission="旧任务",
            progress_short="已完",
            progress_detail="已完",
            blocker_or_risk="无",
            next_step="等待拍板",
            glossary={},
            followup_status="awaiting_user",
        )

        # 2. 升级前 30 分钟前完成但用户一直未读的会话 -> 未读提醒已取消，未读阶段不发提醒；
        #    待用户阅读后（has_unread=False）满 30 分钟再进入已读未续提醒
        self.store.upsert_session_facts(
            thread_id="recent-unread-0001",
            parent_thread_id=None,
            name="近期未读会话",
            preview="近期未读会话",
            cwd="/repo/demo",
            git_branch="main",
            source_kind="vscode",
            status="idle",
            active_flags=[],
            active_turn_id=None,
            has_unread=True,
            last_activity_at=int(now_ts) - 1800,
            consecutive_fails=0,
            last_seen_item_id="i2",
            facts={"latest_turn_id": "turn-unread", "latest_turn_status": "completed"},
            now_ts=int(now_ts),
        )
        self.store.save_session_summary(
            "recent-unread-0001",
            mission="待确认任务",
            progress_short="已完成输出",
            progress_detail="待用户阅读并拍板",
            blocker_or_risk="无",
            next_step="请确认是否发布",
            glossary={},
            followup_status="awaiting_user",
        )

        res = evaluate_followup_reminders(self.store, self.config, now_ts=now_ts)
        self.assertEqual(res["unread_created"], 0)
        self.assertEqual(res["read_idle_created"], 0)
        self.assertEqual(self.store.list_events(), [])

        # 用户点开阅读后记录 read_at，30 分钟后正常产生 1 条 read_idle（历史旧会话仍保持零事件）
        self.store.apply_realtime_status(
            "recent-unread-0001", has_unread=False, now_ts=int(now_ts + 60)
        )
        res_after_read = evaluate_followup_reminders(
            self.store, self.config, now_ts=now_ts + 31 * 60
        )
        self.assertEqual(res_after_read["read_idle_created"], 1)
        events = self.store.list_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["thread_id"], "recent-unread-0001")
        self.assertEqual(events[0]["event_type"], "read_idle")

    def test_unread_sessions_do_not_remind_and_legacy_pending_unread_stale_expires(
        self,
    ) -> None:
        """取消未读提醒：未读期间无论多久均不生成 unread_stale；已读后转入已读未续，升级遗留 pending 自动过期。"""
        t0 = _local_ts(10, 0)
        self._seed_active_then_complete(
            "unread-tid-0001",
            name="交付文档编写",
            turn_id="turn-u1",
            complete_ts=t0,
            has_unread=True,
            followup_status="awaiting_user",
            via_realtime_first=True,
        )

        # 未读状态下无论 15m、40m 还是 3h 均绝不生成未读滞留提醒（避免与 Codex 原生未读提醒重复）
        for delta_min in (15, 40, 180):
            res = evaluate_followup_reminders(
                self.store, self.config, now_ts=t0 + delta_min * 60
            )
            self.assertEqual(res["events_created"], 0)
            self.assertEqual(res["unread_created"], 0)
            self.assertEqual(res["read_idle_created"], 0)
        self.assertEqual(self.store.list_events(), [])

        # 模拟升级前遗留在 SQLite 中的 pending unread_stale 事件 -> 推送前校验必须直接过期不推送
        self.store.record_event_if_not_cooled_down(
            thread_id="unread-tid-0001",
            severity="P2",
            event_type="unread_stale",
            dedup_key="unread-tid-0001:unread_stale:turn-u1:1",
            payload={
                "short_id": "unread-t",
                "name": "交付文档编写",
                "detail": "任务已完成 15 分钟仍未查看",
                "completed_turn_id": "turn-u1",
            },
            cooldown_seconds=None,
            now_ts=int(t0 + 15 * 60),
        )
        self.store.set_meta("router_thread_id", "router-main-0001")
        pusher = ProactivePusher(FakeFollowupPushClient(), self.store, self.config)
        push_res = pusher.flush_pending_events(now_ts=t0 + 16 * 60)
        self.assertEqual(push_res["action"], "noop")
        self.assertEqual(push_res["expired_count"], 1)

        # 用户点开阅读（has_unread: True -> False）-> 精确记录 read_at，30 分钟后正常进入已读未续
        self.store.apply_realtime_status(
            "unread-tid-0001", has_unread=False, now_ts=int(t0 + 16 * 60)
        )
        sess = self.store.get_session("unread-tid-0001")
        assert sess is not None
        self.assertEqual(sess["followup"]["read_at"], int(t0 + 16 * 60))
        res_read_idle = evaluate_followup_reminders(
            self.store, self.config, now_ts=t0 + 46 * 60
        )
        self.assertEqual(res_read_idle["read_idle_created"], 1)

    def test_read_idle_semantic_filter_title_guards_and_five_step_backoff(self) -> None:
        """已读未续仅对 awaiting_user 生效、过滤 HOLD/已完成标题，并严格按 30m/+2h/+6h/+24h/+48h 最多提醒 5 次。"""
        t0 = _local_ts(9, 10)
        self.assertTrue(title_indicates_hold_or_done("【HOLD】等待上游排期"))
        self.assertTrue(title_indicates_hold_or_done("重构模块 [DONE]"))
        self.assertFalse(title_indicates_hold_or_done("修复告警规则过滤"))

        # 对照组：completed / waiting_external / 【HOLD】标题 均不应触发 read_idle
        self._seed_active_then_complete(
            "done-tid-0001",
            name="已完成任务",
            turn_id="t-done",
            complete_ts=t0,
            has_unread=False,
            followup_status="completed",
        )
        self._seed_active_then_complete(
            "ext-tid-0001",
            name="等待外部评审",
            turn_id="t-ext",
            complete_ts=t0,
            has_unread=False,
            followup_status="waiting_external",
        )
        self._seed_active_then_complete(
            "hold-tid-0001",
            name="【HOLD】挂起需求",
            turn_id="t-hold",
            complete_ts=t0,
            has_unread=False,
            followup_status="awaiting_user",
        )
        # 目标组：完成时已在窗口内（has_unread=False），followup_status=awaiting_user
        self._seed_active_then_complete(
            "follow-tid-0001",
            name="方案评审待拍板",
            turn_id="t-follow",
            complete_ts=t0,
            has_unread=False,
            followup_status="awaiting_user",
            next_step="拍板选方案 A 还是方案 B",
        )

        # 使用无静默窗口配置专注验证跨多天 5 次阶梯退避时序（30m, +2h, +6h, +24h, +48h，约 3.5 天）
        no_quiet_cfg = RouterConfig(
            db_path=self.db_path,
            router_cwd=self.tmp_root / "router-home",
            followup_quiet_hours=None,
            cards_output_dir=self.tmp_root / "cards",
        )
        # 29m 未到阈值
        self.assertEqual(
            evaluate_followup_reminders(self.store, no_quiet_cfg, now_ts=t0 + 29 * 60)["read_idle_created"],
            0,
        )

        # 第 1~5 次严格按 30m -> +2h -> +6h -> +24h -> +48h 触发
        trigger_offsets_min = [30, 150, 510, 1950, 4830]
        for idx, offset_min in enumerate(trigger_offsets_min, start=1):
            # 提前 1 分钟不应触发
            early = evaluate_followup_reminders(
                self.store, no_quiet_cfg, now_ts=t0 + (offset_min - 1) * 60
            )
            self.assertEqual(early["read_idle_created"], 0, f"step {idx} fired too early")
            due = evaluate_followup_reminders(
                self.store, no_quiet_cfg, now_ts=t0 + offset_min * 60
            )
            self.assertEqual(due["read_idle_created"], 1, f"step {idx} did not fire")

        # 即使再过数天，第 6 次绝不触发
        after_cap = evaluate_followup_reminders(
            self.store, no_quiet_cfg, now_ts=t0 + 10000 * 60
        )
        self.assertEqual(after_cap["read_idle_created"], 0)

        events = self.store.list_events(thread_id="follow-tid-0001")
        self.assertEqual(len(events), 5)
        # 最新第 5 条应携带明确次数与 next_step
        self.assertIn("第 5/5 次提醒", events[0]["payload"]["detail"])
        self.assertIn("拍板选方案 A 还是方案 B", events[0]["payload"]["detail"])
        # 对照组全程零事件
        for skipped_tid in ("done-tid-0001", "ext-tid-0001", "hold-tid-0001"):
            self.assertEqual(self.store.list_events(thread_id=skipped_tid), [])

    def test_quiet_hours_defers_followup_without_blocking_p0_and_avoids_morning_burst(self) -> None:
        """夜间静默（23:00–09:00）推迟 P2 滞留提醒且不阻塞 P0；次日 09:00 仅发 1 条不连爆。"""
        self.assertTrue(is_in_quiet_hours(_local_ts(23, 5), (23, 9)))
        self.assertTrue(is_in_quiet_hours(_local_ts(3, 30), (23, 9)))
        self.assertTrue(is_in_quiet_hours(_local_ts(8, 59), (23, 9)))
        self.assertFalse(is_in_quiet_hours(_local_ts(9, 0), (23, 9)))
        self.assertFalse(is_in_quiet_hours(_local_ts(22, 59), (23, 9)))

        t_complete = _local_ts(22, 0, day=23)
        self._seed_active_then_complete(
            "night-tid-0001",
            name="夜间任务",
            turn_id="t-night",
            complete_ts=t_complete,
            has_unread=False,
            followup_status="awaiting_user",
        )
        # 22:30 触发第 1 次提醒
        res1 = evaluate_followup_reminders(
            self.store, self.config, now_ts=_local_ts(22, 30, day=23)
        )
        self.assertEqual(res1["read_idle_created"], 1)

        # 23:35 进入夜间静默：不再生成第 2 次提醒，且未推送的第 1 条留在 pending 推迟；
        # 同刻若出现 P0 硬异常，P0 立即推送不受静默窗口影响
        res_night = evaluate_followup_reminders(
            self.store, self.config, now_ts=_local_ts(23, 35, day=23)
        )
        self.assertEqual(res_night["skipped_reason"], "quiet_hours")
        self.store.set_meta("router_thread_id", "router-main-0001")
        p0_ev = self.store.record_event_if_not_cooled_down(
            thread_id="night-tid-0001",
            severity="P0",
            event_type="hard_error",
            dedup_key="night-p0",
            payload={"detail": "contextWindowExceeded"},
        )
        assert p0_ev is not None
        fake_client = FakeFollowupPushClient()
        pusher = ProactivePusher(fake_client, self.store, self.config)
        night_push = pusher.flush_pending_events(now_ts=_local_ts(23, 36, day=23))
        self.assertEqual(night_push["action"], "pushed")
        self.assertEqual(night_push["pushed_count"], 1)
        self.assertIn("P0", night_push["push_line"])

        # 确认 P0 解决后，次日 09:05 醒来发第 2 条，且 09:30 不会因为跨夜超过 2h 而连爆第 3 条
        self.store.ack_events(event_id=p0_ev["event_id"])
        res_morning = evaluate_followup_reminders(
            self.store, self.config, now_ts=_local_ts(9, 5, day=24)
        )
        self.assertEqual(res_morning["read_idle_created"], 1)
        morning_push = pusher.flush_pending_events(now_ts=_local_ts(9, 6, day=24))
        self.assertEqual(morning_push["action"], "pushed")
        self.assertEqual(morning_push["pushed_count"], 1)
        self.assertEqual(morning_push["expired_count"], 1)
        self.assertIn("第 2/5 次提醒", morning_push["push_line"])
        res_no_burst = evaluate_followup_reminders(
            self.store, self.config, now_ts=_local_ts(9, 30, day=24)
        )
        self.assertEqual(res_no_burst["read_idle_created"], 0)

    def test_default_config_pushes_followup_without_unconditional_milestone(self) -> None:
        """默认配置（push_milestones=False）不推送旧版 milestone，但正常推送 P2 滞留提醒。"""
        self.assertFalse(self.config.push_milestones)
        t0 = _local_ts(14, 0)
        self._seed_active_then_complete(
            "push-tid-0001",
            name="待确认改动",
            turn_id="t-push-1",
            complete_ts=t0,
            has_unread=False,
            followup_status="awaiting_user",
            next_step="请验收改动是否合入",
        )
        # 手动放一条 legacy milestone，验证被默认过滤
        self.store.record_event_if_not_cooled_down(
            thread_id="push-tid-0001",
            severity="P2",
            event_type="milestone",
            dedup_key="legacy-ms",
            payload={"detail": "旧版 30s 里程碑"},
        )
        evaluate_followup_reminders(self.store, self.config, now_ts=t0 + 35 * 60)
        self.store.set_meta("router_thread_id", "router-main-0001")
        fake_client = FakeFollowupPushClient()
        pusher = ProactivePusher(fake_client, self.store, self.config)
        push_res = pusher.flush_pending_events(now_ts=t0 + 35 * 60)
        self.assertEqual(push_res["action"], "pushed")
        self.assertEqual(push_res["pushed_count"], 1)
        self.assertIn("已读 35 分钟尚无下一步", push_res["push_line"])
        self.assertNotIn("待跟进：请验收改动是否合入", push_res["push_line"])
        self.assertIn("card_reference", push_res)
        # 卡片模式下隐形 developer 注入仅保留 1 行直达链接与 card_reference，严禁正文重复卡片内进展/屏蔽提示
        inject_params = [p for m, p in fake_client.calls if m == "thread/inject_items"][0]
        dev_text = inject_params["items"][0]["content"][0]["text"]
        self.assertIn(push_res["card_reference"], dev_text)
        self.assertIn("[待确认改动](codex://threads/push-tid-0001)", dev_text)
        self.assertNotIn("屏蔽 push-tid 本轮提醒", dev_text)
        self.assertNotIn("请验收改动是否合入", dev_text)
        # 验证落盘卡片包含原生直达链接与屏蔽按钮且滞留状态无重复 next_step
        card_html = Path(push_res["card_path"]).read_text(encoding="utf-8")
        self.assertIn('href="codex://threads/push-tid-0001"', card_html)
        self.assertIn("前往会话", card_html)
        self.assertIn("屏蔽本轮提醒", card_html)
        self.assertIn("请验收改动是否合入", card_html)

    def test_text_fallback_keeps_inline_suppress_hint_when_cards_disabled(self) -> None:
        """关闭交互卡片时（纯文本兜底）隐形 developer 注入仍保留快捷屏蔽提示与建议动作。"""
        t0 = _local_ts(14, 0)
        self._seed_active_then_complete(
            "push-tid-0002",
            name="纯文本兜底会话",
            turn_id="t-push-2",
            complete_ts=t0,
            has_unread=False,
            followup_status="awaiting_user",
            next_step="确认压测数据",
        )
        text_only_config = RouterConfig(
            db_path=self.db_path,
            router_cwd=self.tmp_root / "router-home",
            cards_output_dir=self.tmp_root / "cards",
            enable_interactive_cards=False,
        )
        evaluate_followup_reminders(self.store, text_only_config, now_ts=t0 + 35 * 60)
        self.store.set_meta("router_thread_id", "router-main-0001")
        fake_client = FakeFollowupPushClient()
        pusher = ProactivePusher(fake_client, self.store, text_only_config)
        push_res = pusher.flush_pending_events(now_ts=t0 + 35 * 60)
        self.assertEqual(push_res["action"], "pushed")
        self.assertNotIn("card_reference", push_res)
        inject_params = [p for m, p in fake_client.calls if m == "thread/inject_items"][0]
        dev_text = inject_params["items"][0]["content"][0]["text"]
        self.assertIn("屏蔽 push-tid 本轮提醒", dev_text)
        self.assertIn("确认压测数据", dev_text)

    def test_mcp_suppress_followup_current_turn_vs_session_and_unsuppress(self) -> None:
        """通过 alerts_control 屏蔽本轮/永久滞留提醒，验证待推事件立即失效及新回合恢复行为。"""
        t0 = _local_ts(11, 0)
        self._seed_active_then_complete(
            "sup-tid-0001",
            name="误分类可屏蔽会话",
            turn_id="t-sup-1",
            complete_ts=t0,
            has_unread=False,
            followup_status="awaiting_user",
        )
        # 产生第 1 条待推事件
        self.assertEqual(
            evaluate_followup_reminders(self.store, self.config, now_ts=t0 + 35 * 60)["read_idle_created"],
            1,
        )

        server = RouterMcpServer(self.config, store=self.store)
        # 1. 屏蔽本轮（current_turn）-> 已有 pending 事件立刻过期，本轮不再催办
        sup_turn = server.dispatch_tool(
            "alerts_control",
            {"action": "suppress_followup", "thread_id": "sup-tid-", "scope": "current_turn"},
        )
        self.assertTrue(sup_turn["suppressed"])
        self.assertEqual(sup_turn["expired_pending_count"], 1)
        self.assertEqual(
            evaluate_followup_reminders(self.store, self.config, now_ts=t0 + 180 * 60)["read_idle_created"],
            0,
        )

        # 2. 开启并完成新回合 t-sup-2 -> 本轮屏蔽自动解除，恢复正常滞留提醒
        t1 = _local_ts(15, 0)
        self._seed_active_then_complete(
            "sup-tid-0001",
            name="误分类可屏蔽会话",
            turn_id="t-sup-2",
            complete_ts=t1,
            has_unread=False,
            followup_status="awaiting_user",
        )
        self.assertEqual(
            evaluate_followup_reminders(self.store, self.config, now_ts=t1 + 35 * 60)["read_idle_created"],
            1,
        )

        # 3. 永久屏蔽（scope="session"）-> 跨新回合持续生效，直到 unsuppress_followup
        sup_forever = server.dispatch_tool(
            "alerts_control",
            {"action": "suppress_followup", "thread_id": "sup-tid-0001", "scope": "session"},
        )
        self.assertEqual(sup_forever["scope"], "session")
        self.assertEqual(sup_forever["expired_pending_count"], 1)
        t2 = _local_ts(17, 0)
        self._seed_active_then_complete(
            "sup-tid-0001",
            name="误分类可屏蔽会话",
            turn_id="t-sup-3",
            complete_ts=t2,
            has_unread=False,
            followup_status="awaiting_user",
        )
        self.assertEqual(
            evaluate_followup_reminders(self.store, self.config, now_ts=t2 + 35 * 60)["read_idle_created"],
            0,
        )

        # 4. 解除屏蔽后立即恢复提醒
        unsup = server.dispatch_tool(
            "alerts_control",
            {"action": "unsuppress_followup", "thread_id": "sup-tid-0001"},
        )
        self.assertFalse(unsup["suppressed"])
        self.assertEqual(
            evaluate_followup_reminders(self.store, self.config, now_ts=t2 + 35 * 60)["read_idle_created"],
            1,
        )

    def test_historical_p0_p1_before_completion_does_not_block_read_idle_and_backfills(self) -> None:
        """正常完成前的陈旧 P0/P1 不应阻塞已读未续，启动回填仅消解完成前异常且保留去重历史。"""
        t_complete = _local_ts(10, 30, day=25)
        self._seed_active_then_complete(
            "hist-alert-0001",
            name="历史异常已恢复会话",
            turn_id="t-clean-1",
            complete_ts=t_complete,
            has_unread=False,
            followup_status="awaiting_user",
            next_step="确认下一步实验参数",
        )
        self._seed_active_then_complete(
            "post-alert-0001",
            name="完成后新报错会话",
            turn_id="t-post-1",
            complete_ts=t_complete,
            has_unread=False,
            followup_status="awaiting_user",
            next_step="核验报错",
        )

        # 模拟完成前已推送的历史 P1 retry_loop 与更早失败回合的 P0 hard_error
        ev_p1 = self.store.record_event_if_not_cooled_down(
            thread_id="hist-alert-0001",
            severity="P1",
            event_type="retry_loop",
            dedup_key="hist-alert-0001:retry_loop:fails_3",
            payload={"detail": "连续 3 次失败"},
            now_ts=int(t_complete - 3600),
        )
        ev_p0_old = self.store.record_event_if_not_cooled_down(
            thread_id="hist-alert-0001",
            severity="P0",
            event_type="hard_error",
            dedup_key="hist-alert-0001:hard_error:unauthorized:turn-old-fail",
            payload={"detail": "401"},
            cooldown_seconds=None,
            now_ts=int(t_complete - 7200),
        )
        # 模拟完成后新发生的 P0（必须保持未消解并继续阻塞 read_idle）
        ev_p0_post = self.store.record_event_if_not_cooled_down(
            thread_id="post-alert-0001",
            severity="P0",
            event_type="hard_error",
            dedup_key="post-alert-0001:hard_error:contextWindowExceeded:t-post-2",
            payload={"detail": "contextWindowExceeded"},
            cooldown_seconds=None,
            now_ts=int(t_complete + 60),
        )
        assert ev_p1 and ev_p0_old and ev_p0_post
        self.store.mark_events_pushed(
            [ev_p1["event_id"], ev_p0_old["event_id"], ev_p0_post["event_id"]]
        )

        # 1) 候选查询：仅完成后产生的 P0/P1 才算当前阻塞
        candidates = {
            c["thread_id"]: c for c in self.store.list_followup_candidates()
        }
        self.assertFalse(candidates["hist-alert-0001"]["has_open_p0_p1"])
        self.assertTrue(candidates["post-alert-0001"]["has_open_p0_p1"])

        # 2) 已读 35 分钟后，hist-alert-0001 正常触发 read_idle，post-alert-0001 仍被 P0 阻塞
        res = evaluate_followup_reminders(
            self.store, self.config, now_ts=t_complete + 35 * 60
        )
        self.assertEqual(res["read_idle_created"], 1)
        hist_read_idle = [
            ev for ev in self.store.list_events(thread_id="hist-alert-0001")
            if ev["event_type"] == "read_idle"
        ]
        post_read_idle = [
            ev for ev in self.store.list_events(thread_id="post-alert-0001")
            if ev["event_type"] == "read_idle"
        ]
        self.assertEqual(len(hist_read_idle), 1)
        self.assertEqual(post_read_idle, [])

        # 3) 启动回填：仅消解完成前的 2 条历史异常，不碰完成后 P0，且保留原失败回合去重记录
        resolved_count = self.store.resolve_stale_anomalies()
        self.assertEqual(resolved_count, 2)
        sessions = {
            s["thread_id"]: s
            for s in self.store.list_top_level_sessions(scope="all", now_ts=int(t_complete + 3600))
        }
        self.assertEqual(sessions["hist-alert-0001"]["open_alerts"], [])
        self.assertEqual(len(sessions["post-alert-0001"]["open_alerts"]), 1)
        self.assertTrue(
            self.store.has_hard_error_event_for_turn("hist-alert-0001", "turn-old-fail")
        )
        dup = self.store.record_event_if_not_cooled_down(
            thread_id="hist-alert-0001",
            severity="P0",
            event_type="hard_error",
            dedup_key="hist-alert-0001:hard_error:unauthorized:turn-old-fail",
            payload={"detail": "401"},
            cooldown_seconds=None,
            now_ts=int(t_complete + 3600),
        )
        self.assertIsNone(dup)


if __name__ == "__main__":
    unittest.main()
