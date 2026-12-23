"""测试通用定时（scheduled）与延迟（delayed）任务调度引擎、schedules_control MCP 工具与 Daemon 集成。"""

from __future__ import annotations

import io
import json
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from codex_router.app_server import RpcError
from codex_router.cli import main as cli_main
from codex_router.config import RouterConfig
from codex_router.daemon import RouterDaemon
from codex_router.mcp_server import RouterMcpServer
from codex_router.scheduler import (
    TaskScheduler,
    compute_due_and_next_slot,
    compute_initial_next_run_at,
    describe_schedule,
    parse_run_at,
)
from codex_router.store import RouterStore


class FakeSchedulerAppClient:
    """模拟 app-server，支持可配置 Router 状态、inject 降级与 turn/start 瞬时报错。"""

    def __init__(
        self,
        *,
        router_tid: str = "router-tid-sched-0001",
        router_status: str = "idle",
        router_exists: bool = True,
        router_archived: bool = False,
        fail_inject: bool = False,
        fail_turn_start_count: int = 0,
        fail_resume: bool = False,
    ) -> None:
        self.router_tid = router_tid
        self.router_status = router_status
        self.router_exists = router_exists
        self.router_archived = router_archived
        self.fail_inject = fail_inject
        self.fail_turn_start_count = fail_turn_start_count
        self.fail_resume = fail_resume
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._turn_seq = 0

    def request(
        self, method: str, params: dict[str, Any], timeout: float = 15.0
    ) -> Any:
        self.calls.append((method, params))
        if method == "thread/read":
            tid = params["threadId"]
            if tid == self.router_tid:
                if not self.router_exists:
                    raise RpcError(method, {"code": -32004, "message": "thread not found"})
                return {
                    "thread": {
                        "id": tid,
                        "name": "Codex Router",
                        "cwd": "/tmp/router",
                        "archived": self.router_archived,
                        "status": {"type": self.router_status, "activeFlags": []},
                    },
                    "readState": {},
                }
            raise RpcError(method, {"code": -32004, "message": "thread not found"})

        if method == "thread/resume":
            if self.fail_resume:
                raise RpcError(method, {"code": -32000, "message": "resume failed"})
            if params.get("threadId") == self.router_tid:
                self.router_status = "idle"
            return {"thread": {"id": params["threadId"]}}

        if method == "thread/inject_items":
            if self.fail_inject:
                raise RpcError(method, {"code": -32601, "message": "Method not found"})
            return {}

        if method == "plugin/installed":
            return {
                "marketplaces": [
                    {
                        "plugins": [
                            {"id": "codex-router@personal", "enabled": True},
                            {"id": "other-plugin@remote", "enabled": True},
                        ]
                    }
                ]
            }

        if method == "thread/settings/update":
            return {}

        if method == "turn/start":
            if self.fail_turn_start_count > 0:
                self.fail_turn_start_count -= 1
                raise RpcError(method, {"code": -32000, "message": "transient upstream error"})
            self._turn_seq += 1
            return {"turn": {"id": f"sched-turn-{self._turn_seq}"}}

        if method == "thread/loaded/list":
            return {"data": [self.router_tid] if self.router_exists else []}

        if method == "thread/list":
            return {"data": []}

        raise AssertionError(f"未模拟的 RPC 方法: {method}")


class SchedulerTimeMathTest(unittest.TestCase):
    """验证时间解析、本地时钟对齐、按星期过滤与停机错过槽位折叠逻辑。"""

    def test_parse_run_at_formats_and_validation(self) -> None:
        """支持 epoch、ISO 8601、本地日期时间与当日/次日 HH:MM，并拒绝非法输入。"""
        base_dt = datetime(2026, 12, 20, 14, 0, 0).astimezone()
        base_ts = base_dt.timestamp()

        self.assertEqual(parse_run_at(int(base_ts) + 600, now_ts=base_ts), int(base_ts) + 600)
        self.assertEqual(parse_run_at(str(int(base_ts) + 600), now_ts=base_ts), int(base_ts) + 600)

        # 当日未来时刻 16:30 -> 当天 16:30
        later_same_day = parse_run_at("16:30", now_ts=base_ts)
        expected_same = datetime(2026, 12, 20, 16, 30, 0).astimezone().timestamp()
        self.assertEqual(later_same_day, int(round(expected_same)))

        # 当日已过时刻 09:30 -> 自动滚到次日 09:30
        next_day_morning = parse_run_at("09:30", now_ts=base_ts)
        expected_next = datetime(2026, 12, 21, 9, 30, 0).astimezone().timestamp()
        self.assertEqual(next_day_morning, int(round(expected_next)))

        # 明确本地日期时间字符串
        explicit_ts = parse_run_at("2026-12-21 10:15", now_ts=base_ts)
        expected_explicit = datetime(2026, 12, 21, 10, 15, 0).astimezone().timestamp()
        self.assertEqual(explicit_ts, int(round(expected_explicit)))

        # ISO 8601 Z 格式
        iso_ts = parse_run_at("2026-12-21T00:00:00Z", now_ts=base_ts)
        self.assertGreater(iso_ts, base_ts)

        with self.assertRaises(ValueError):
            parse_run_at("not-a-time", now_ts=base_ts)

    def test_interval_clock_alignment_and_missed_slot_coalescing(self) -> None:
        """周期任务开启时钟对齐应落在本地整点；停机错过多个周期仅折叠为最新单一槽位。"""
        t0 = datetime(2026, 12, 20, 14, 17, 25).astimezone().timestamp()
        next_aligned, _ = compute_initial_next_run_at(
            schedule_kind="interval",
            now_ts=t0,
            interval_minutes=60,
            align_to_clock=True,
        )
        aligned_dt = datetime.fromtimestamp(next_aligned).astimezone()
        self.assertEqual((aligned_dt.hour, aligned_dt.minute, aligned_dt.second), (15, 0, 0))

        # 模拟守护进程停机 3 小时 10 分钟（跳过 15:00 / 16:00 / 17:00，当前 18:10）
        sched = {
            "schedule_kind": "interval",
            "interval_minutes": 60,
            "align_to_clock": True,
            "next_run_at": next_aligned,
        }
        t_wake = datetime(2026, 12, 20, 18, 10, 0).astimezone().timestamp()
        due_at, next_future = compute_due_and_next_slot(sched, t_wake)
        assert due_at is not None and next_future is not None
        due_dt = datetime.fromtimestamp(due_at).astimezone()
        future_dt = datetime.fromtimestamp(next_future).astimezone()
        self.assertEqual((due_dt.hour, due_dt.minute), (18, 0))
        self.assertEqual((future_dt.hour, future_dt.minute), (19, 0))

    def test_daily_weekdays_skips_weekend_and_coalesces_across_days(self) -> None:
        """仅工作日（MO..FR）09:30 任务在周五 10:00 后下次跳至周一 09:30，且跨多日停机折叠为最近匹配槽位。"""
        # 2026-12-18 是周五（weekday=4）
        fri_morning = datetime(2026, 12, 18, 10, 0, 0).astimezone().timestamp()
        next_ts, _ = compute_initial_next_run_at(
            schedule_kind="daily",
            now_ts=fri_morning,
            daily_time="09:30",
            weekdays=["MO", "TU", "WE", "TH", "FR"],
        )
        next_dt = datetime.fromtimestamp(next_ts).astimezone()
        self.assertEqual((next_dt.year, next_dt.month, next_dt.day, next_dt.hour, next_dt.minute), (2026, 12, 21, 9, 30))

        # 假设机器休眠到周三 11:00（错过周一、周二、周三 09:30）-> 折叠为周三 09:30，下次推至周四 09:30
        wed_wake = datetime(2026, 12, 23, 11, 0, 0).astimezone().timestamp()
        due_at, future_at = compute_due_and_next_slot(
            {
                "schedule_kind": "daily",
                "daily_time": "09:30",
                "weekdays": ["MO", "TU", "WE", "TH", "FR"],
                "next_run_at": next_ts,
            },
            wed_wake,
        )
        assert due_at is not None and future_at is not None
        due_dt = datetime.fromtimestamp(due_at).astimezone()
        future_dt = datetime.fromtimestamp(future_at).astimezone()
        self.assertEqual((due_dt.day, due_dt.hour, due_dt.minute), (23, 9, 30))
        self.assertEqual((future_dt.day, future_dt.hour, future_dt.minute), (24, 9, 30))


class TaskSchedulerExecutionTest(unittest.TestCase):
    """覆盖 TaskScheduler 的触发、去重、only_if_active、忙态推迟、Router 缺失与失败退避。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.config = RouterConfig(
            db_path=self.tmp_dir / "state.sqlite",
            router_cwd=self.tmp_dir / "router",
            schedule_retry_backoffs=(30.0, 120.0, 300.0),
            cards_output_dir=self.tmp_dir / "cards",
        )
        self.store = RouterStore(self.config.db_path)
        self.router_tid = "router-tid-sched-0001"
        self.store.set_meta("router_thread_id", self.router_tid)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_once_task_fires_once_with_developer_context_and_completes(self) -> None:
        """一次性延迟任务到期后注入 developer 上下文、发起 router_scheduled_task 回合并自动标记 completed。"""
        now_ts = 1_760_000_000.0
        sched = self.store.create_schedule(
            name="检查发布结果",
            prompt="检查所有活跃会话并汇报发布验证进展",
            schedule_kind="once",
            run_at=int(now_ts + 60),
            next_run_at=now_ts + 60,
            now_ts=now_ts,
        )
        fake_client = FakeSchedulerAppClient(router_tid=self.router_tid)
        scheduler = TaskScheduler(fake_client, self.store, self.config)

        # 未到期时不触发
        before = scheduler.process_due_schedules(now_ts=now_ts + 30)
        self.assertEqual(before["triggered_count"], 0)

        # 到期触发 1 次
        res = scheduler.process_due_schedules(now_ts=now_ts + 60)
        self.assertEqual(res["action"], "triggered")
        self.assertEqual(res["triggered_count"], 1)
        self.assertEqual(res["triggered"][0]["injection_mode"], "developer_inject")

        inject_calls = [c for c in fake_client.calls if c[0] == "thread/inject_items"]
        turn_calls = [c for c in fake_client.calls if c[0] == "turn/start"]
        self.assertEqual(len(inject_calls), 1)
        self.assertEqual(len(turn_calls), 1)
        turn_params = turn_calls[0][1]
        self.assertEqual(turn_params["threadId"], self.router_tid)
        self.assertEqual(turn_params["turnTrigger"], "router_scheduled_task")
        self.assertEqual(turn_params["effort"], self.config.router_default_effort)
        self.assertIn("⏰ [Router 定时任务 · 检查发布结果]", turn_params["input"][0]["text"])
        self.assertEqual(turn_params["disabledPluginIds"], ["other-plugin@remote"])

        updated = self.store.get_schedule(sched["schedule_id"])
        assert updated is not None
        self.assertEqual(updated["state"], "completed")
        self.assertFalse(updated["enabled"])
        self.assertEqual(updated["run_count"], 1)
        self.assertEqual(updated["last_status"], "triggered")
        self.assertIsNone(updated["pending_slot_key"])

        # 重复扫描绝不重复触发
        again = scheduler.process_due_schedules(now_ts=now_ts + 120)
        self.assertEqual(again["triggered_count"], 0)
        self.assertEqual(len([c for c in fake_client.calls if c[0] == "turn/start"]), 1)

    def test_inject_failure_falls_back_to_full_prompt_in_user_line(self) -> None:
        """服务端不支持 thread/inject_items 时，优雅降级把完整任务指令写入触发语。"""
        now_ts = 1_760_000_000.0
        long_prompt = "汇总所有活跃会话的 mission、progress_short、风险与未处理告警并给出建议"
        self.store.create_schedule(
            name="小时汇报",
            prompt=long_prompt,
            schedule_kind="interval",
            interval_minutes=60,
            next_run_at=now_ts,
            now_ts=now_ts - 3600,
        )
        fake_client = FakeSchedulerAppClient(
            router_tid=self.router_tid, fail_inject=True
        )
        scheduler = TaskScheduler(fake_client, self.store, self.config)
        res = scheduler.process_due_schedules(now_ts=now_ts)
        self.assertEqual(res["triggered_count"], 1)
        self.assertEqual(res["triggered"][0]["injection_mode"], "user_line_fallback")
        turn_calls = [c for c in fake_client.calls if c[0] == "turn/start"]
        self.assertIn(long_prompt, turn_calls[0][1]["input"][0]["text"])

    def test_only_if_active_skips_idle_and_manual_bypasses(self) -> None:
        """开启 only_if_active 时，无活跃会话且无 P0/P1 告警零成本跳过；手动 trigger_now 可绕过该限制。"""
        now_ts = 1_760_000_000.0
        sched = self.store.create_schedule(
            name="活跃巡检",
            prompt="汇报活跃任务进展",
            schedule_kind="interval",
            interval_minutes=60,
            only_if_active=True,
            next_run_at=now_ts,
            now_ts=now_ts - 3600,
        )
        fake_client = FakeSchedulerAppClient(router_tid=self.router_tid)
        scheduler = TaskScheduler(fake_client, self.store, self.config)

        # 仅有一条 idle 会话 -> 应跳过且不调 turn/start
        self.store.upsert_session_facts(
            thread_id="biz-idle-0001",
            parent_thread_id=None,
            name="空闲会话",
            preview="done",
            cwd="/tmp/repo",
            git_branch="main",
            source_kind="vscode",
            status="idle",
            active_flags=[],
            active_turn_id=None,
            has_unread=False,
            last_activity_at=now_ts - 10,
            consecutive_fails=0,
            last_seen_item_id=None,
            facts={},
        )
        res_skip = scheduler.process_due_schedules(now_ts=now_ts)
        self.assertEqual(res_skip["action"], "skipped_idle")
        self.assertEqual(res_skip["skipped_idle_count"], 1)
        self.assertEqual(res_skip["triggered_count"], 0)
        self.assertEqual(len([c for c in fake_client.calls if c[0] == "turn/start"]), 0)
        after_skip = self.store.get_schedule(sched["schedule_id"])
        assert after_skip is not None
        self.assertEqual(after_skip["last_status"], "skipped_idle")
        self.assertEqual(after_skip["run_count"], 0)

        # 手动 trigger_now 写入 :manual: 槽位 -> 即使无活跃会话也必须立即执行
        self.store.update_schedule(
            sched["schedule_id"],
            now_ts=now_ts + 10,
            pending_slot_key=f"sched:{sched['schedule_id']}:manual:{int(now_ts + 10)}",
            pending_due_at=now_ts + 10,
            last_status="queued_manual",
        )
        res_manual = scheduler.process_due_schedules(now_ts=now_ts + 10)
        self.assertEqual(res_manual["triggered_count"], 1)

        # 存在未处理 P1 告警时，下个常规槽位应正常触发
        self.store.record_event_if_not_cooled_down(
            thread_id="biz-idle-0001",
            severity="P1",
            event_type="human_block_timeout",
            dedup_key="biz-idle-0001:block:1",
            payload={"detail": "审批超时"},
        )
        res_alert = scheduler.process_due_schedules(now_ts=now_ts + 3600)
        self.assertEqual(res_alert["triggered_count"], 1)

    def test_busy_router_defers_and_coalesces_newer_slot_without_spinning(self) -> None:
        """Router 忙态推迟执行且不触发忙等自旋；新周期到来覆盖旧槽位，恢复空闲后仅发 1 次。"""
        now_ts = 1_760_000_000.0
        sched = self.store.create_schedule(
            name="周期汇报",
            prompt="汇报当前活跃任务",
            schedule_kind="interval",
            interval_minutes=60,
            next_run_at=now_ts,
            now_ts=now_ts - 3600,
        )
        fake_client = FakeSchedulerAppClient(
            router_tid=self.router_tid, router_status="active"
        )
        scheduler = TaskScheduler(fake_client, self.store, self.config)

        # 槽位 1 到期时 Router 正忙 -> 推迟保留 pending_slot_key
        res1 = scheduler.process_due_schedules(now_ts=now_ts)
        self.assertEqual(res1["action"], "deferred")
        self.assertEqual(res1["deferred_count"], 1)
        s1 = self.store.get_schedule(sched["schedule_id"])
        assert s1 is not None
        self.assertEqual(s1["last_status"], "deferred_busy")
        self.assertEqual(s1["pending_slot_key"], f"sched:{sched['schedule_id']}:{int(now_ts)}")
        # deferred_busy 不会返回 0.0 导致主循环自旋，只返回下一个未来周期
        self.assertEqual(self.store.next_schedule_wake_at(), now_ts + 3600)

        # 1 小时后 Router 依然忙 -> 新槽位直接覆盖旧槽位，绝不叠发 2 次
        res2 = scheduler.process_due_schedules(now_ts=now_ts + 3600)
        self.assertEqual(res2["deferred_count"], 1)
        s2 = self.store.get_schedule(sched["schedule_id"])
        assert s2 is not None
        self.assertEqual(
            s2["pending_slot_key"], f"sched:{sched['schedule_id']}:{int(now_ts + 3600)}"
        )

        # Router 恢复空闲 -> 仅执行合并后的 1 次
        fake_client.router_status = "idle"
        res3 = scheduler.process_due_schedules(now_ts=now_ts + 3610)
        self.assertEqual(res3["triggered_count"], 1)
        self.assertEqual(len([c for c in fake_client.calls if c[0] == "turn/start"]), 1)

    def test_not_loaded_resumes_and_deleted_router_does_not_auto_heal(self) -> None:
        """notLoaded 会话应自动 resume 后触发；deleted/archived/unbound 绝不自动重建 Router，仅记 failed。"""
        now_ts = 1_760_000_000.0
        sched = self.store.create_schedule(
            name="唤醒检查",
            prompt="汇报活跃任务",
            schedule_kind="interval",
            interval_minutes=60,
            next_run_at=now_ts,
            now_ts=now_ts - 3600,
        )
        fake_client = FakeSchedulerAppClient(
            router_tid=self.router_tid, router_status="notLoaded"
        )
        scheduler = TaskScheduler(fake_client, self.store, self.config)
        res_loaded = scheduler.process_due_schedules(now_ts=now_ts)
        self.assertEqual(res_loaded["triggered_count"], 1)
        self.assertTrue(any(c[0] == "thread/resume" for c in fake_client.calls))

        # 下个周期 Router 被删除 -> 不得调用 thread/start，槽位记为 failed (router_deleted)
        fake_client.router_exists = False
        res_deleted = scheduler.process_due_schedules(now_ts=now_ts + 3600)
        self.assertEqual(res_deleted["action"], "failed")
        self.assertEqual(res_deleted["failed_count"], 1)
        self.assertFalse(any(c[0] == "thread/start" for c in fake_client.calls))
        after_del = self.store.get_schedule(sched["schedule_id"])
        assert after_del is not None
        self.assertEqual(after_del["last_status"], "failed")
        self.assertEqual(after_del["last_error"], "router_deleted")
        self.assertIsNone(after_del["pending_slot_key"])

    def test_transient_turn_start_error_retries_three_times_then_fails(self) -> None:
        """turn/start 瞬时报错在同一 slot_key 下按 +30s/+120s/+300s 最多重试 3 次，耗尽后记 failed。"""
        now_ts = 1_760_000_000.0
        sched = self.store.create_schedule(
            name="重试测试",
            prompt="执行定时检查",
            schedule_kind="once",
            run_at=int(now_ts),
            next_run_at=now_ts,
            now_ts=now_ts - 60,
        )
        fake_client = FakeSchedulerAppClient(
            router_tid=self.router_tid, fail_turn_start_count=10
        )
        scheduler = TaskScheduler(fake_client, self.store, self.config)
        expected_slot = f"sched:{sched['schedule_id']}:{int(now_ts)}"

        # 第 1 次失败 -> 安排 +30s 重试
        scheduler.process_due_schedules(now_ts=now_ts)
        s = self.store.get_schedule(sched["schedule_id"])
        assert s is not None
        self.assertEqual(s["retry_count"], 1)
        self.assertEqual(s["next_retry_at"], now_ts + 30.0)
        self.assertEqual(s["pending_slot_key"], expected_slot)
        self.assertEqual(s["last_status"], "retry_scheduled")
        self.assertEqual(self.store.next_schedule_wake_at(), now_ts + 30.0)

        # 未到退避时间不会提前重发
        scheduler.process_due_schedules(now_ts=now_ts + 15.0)
        self.assertEqual(len([c for c in fake_client.calls if c[0] == "turn/start"]), 1)

        # 第 2 次失败 (+30s) -> 安排 +120s 重试
        t2 = now_ts + 30.0
        scheduler.process_due_schedules(now_ts=t2)
        s = self.store.get_schedule(sched["schedule_id"])
        assert s is not None
        self.assertEqual(s["retry_count"], 2)
        self.assertEqual(s["next_retry_at"], t2 + 120.0)

        # 第 3 次失败 (+120s) -> 安排 +300s 重试
        t3 = t2 + 120.0
        scheduler.process_due_schedules(now_ts=t3)
        s = self.store.get_schedule(sched["schedule_id"])
        assert s is not None
        self.assertEqual(s["retry_count"], 3)
        self.assertEqual(s["next_retry_at"], t3 + 300.0)

        # 第 4 次失败 (+300s) -> 重试耗尽，标记 failed 并结束一次性任务
        t4 = t3 + 300.0
        res_final = scheduler.process_due_schedules(now_ts=t4)
        self.assertEqual(res_final["failed_count"], 1)
        s = self.store.get_schedule(sched["schedule_id"])
        assert s is not None
        self.assertEqual(s["last_status"], "failed")
        self.assertEqual(s["state"], "completed")
        self.assertFalse(s["enabled"])
        self.assertIsNone(s["pending_slot_key"])
        self.assertEqual(s["last_slot_key"], expected_slot)

    def test_at_most_one_scheduled_turn_per_cycle_and_daemon_respects_pusher(self) -> None:
        """单轮对账至多触发 1 个定时回合；若 Pusher 本轮已推送，则定时任务自动推迟到下次空闲。"""
        now_ts = 1_760_000_000.0
        s1 = self.store.create_schedule(
            name="任务 A",
            prompt="执行 A",
            schedule_kind="once",
            run_at=int(now_ts),
            next_run_at=now_ts,
            now_ts=now_ts - 60,
        )
        s2 = self.store.create_schedule(
            name="任务 B",
            prompt="执行 B",
            schedule_kind="once",
            run_at=int(now_ts + 1),
            next_run_at=now_ts + 1,
            now_ts=now_ts - 60,
        )
        fake_client = FakeSchedulerAppClient(router_tid=self.router_tid)
        scheduler = TaskScheduler(fake_client, self.store, self.config)

        # 本轮仅发任务 A，任务 B 自动推迟
        res_first = scheduler.process_due_schedules(now_ts=now_ts + 5)
        self.assertEqual(res_first["triggered_count"], 1)
        self.assertEqual(res_first["deferred_count"], 1)
        self.assertEqual(res_first["triggered"][0]["schedule_id"], s1["schedule_id"])
        b_mid = self.store.get_schedule(s2["schedule_id"])
        assert b_mid is not None
        self.assertEqual(b_mid["last_status"], "deferred_busy")

        # 下一轮空闲立刻发任务 B
        res_second = scheduler.process_due_schedules(now_ts=now_ts + 6)
        self.assertEqual(res_second["triggered_count"], 1)
        self.assertEqual(res_second["triggered"][0]["schedule_id"], s2["schedule_id"])

        # Daemon 集成：sync-once 模式（run_scheduler=False）绝不触发到期定时任务
        self.store.create_schedule(
            name="只读保护任务",
            prompt="测试只读保护",
            schedule_kind="once",
            run_at=int(time.time() - 5),
            next_run_at=time.time() - 5,
            now_ts=time.time() - 60,
        )
        daemon = RouterDaemon(
            self.config, store=self.store, client=fake_client
        )
        stats_ro = daemon.reconcile_once(
            run_summarizer=False,
            run_pusher=False,
            run_recovery=False,
            run_scheduler=False,
            ensure_router_sub=False,
        )
        self.assertIsNone(stats_ro["schedule_result"])

        # 正常对账开启 scheduler 后立即触发
        stats_on = daemon.reconcile_once(
            run_summarizer=False,
            run_pusher=False,
            run_recovery=False,
            run_scheduler=True,
            ensure_router_sub=False,
        )
        assert stats_on["schedule_result"] is not None
        self.assertEqual(stats_on["schedule_result"]["triggered_count"], 1)

        # 当 Pusher 同周期刚向 Router 推送消息时，scheduler 自动让路推迟（避免同周期双 turn/start）
        self.store.create_schedule(
            name="让路校验任务",
            prompt="测试与推送互斥",
            schedule_kind="once",
            run_at=int(time.time() - 5),
            next_run_at=time.time() - 5,
            now_ts=time.time() - 60,
        )
        class _StubPusher:
            def flush_pending_events(self) -> dict[str, Any]:
                return {"action": "pushed", "pushed_count": 1}

        daemon_with_push = RouterDaemon(
            self.config,
            store=self.store,
            client=fake_client,
            pusher=_StubPusher(),  # type: ignore[arg-type]
        )
        stats_yield = daemon_with_push.reconcile_once(
            run_summarizer=False,
            run_pusher=True,
            run_recovery=False,
            run_scheduler=True,
            ensure_router_sub=False,
        )
        assert stats_yield["schedule_result"] is not None
        self.assertEqual(stats_yield["schedule_result"]["triggered_count"], 0)
        self.assertEqual(stats_yield["schedule_result"]["deferred_count"], 1)


class SchedulesControlMcpAndCliTest(unittest.TestCase):
    """覆盖 schedules_control 全动作 CRUD、trigger_now、参数校验与 CLI schedules 视图。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.config = RouterConfig(
            db_path=self.tmp_dir / "state.sqlite",
            router_cwd=self.tmp_dir / "router",
            cards_output_dir=self.tmp_dir / "cards",
        )
        self.store = RouterStore(self.config.db_path)
        self.server = RouterMcpServer(self.config, store=self.store)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_crud_pause_resume_trigger_now_and_prefix_delete(self) -> None:
        """完整验证默认零任务 -> create/update/pause/resume/trigger_now/delete 及参数冲突校验。"""
        # 默认零任务
        listed0 = self.server.dispatch_tool("schedules_control", {"action": "list"})
        self.assertEqual(listed0["count"], 0)
        self.assertTrue(listed0["now_local"])

        # 创建每小时汇报（自动推断 schedule_kind=interval）
        created = self.server.dispatch_tool(
            "schedules_control",
            {
                "action": "create",
                "name": "每小时活跃任务汇报",
                "prompt": "调用 sessions_list(scope='active') 与 alerts_control(action='list')，汇总活跃任务进展与告警",
                "interval_minutes": 60,
                "align_to_clock": True,
                "only_if_active": True,
            },
        )
        sched = created["schedule"]
        sid = sched["schedule_id"]
        self.assertEqual(sched["schedule_kind"], "interval")
        self.assertTrue(sched["align_to_clock"])
        self.assertTrue(sched["only_if_active"])
        self.assertIn("每 1 小时（时钟对齐）", sched["schedule_summary"])
        orig_next = sched["next_run_at"]

        # trigger_now：写入 manual pending_slot_key 且不改动原有周期 next_run_at
        trig = self.server.dispatch_tool(
            "schedules_control", {"action": "trigger_now", "schedule_id": sid[:8]}
        )
        self.assertTrue(trig["queued"])
        self.assertIn(":manual:", trig["slot_key"])
        self.assertEqual(trig["schedule"]["next_run_at"], orig_next)

        # pause 应清理待发槽位并禁用；暂停态禁止 trigger_now
        paused = self.server.dispatch_tool(
            "schedules_control", {"action": "pause", "schedule_id": sid}
        )
        self.assertEqual(paused["schedule"]["state"], "paused")
        self.assertFalse(paused["schedule"]["enabled"])
        self.assertIsNone(paused["schedule"]["pending_slot_key"])
        with self.assertRaises(ValueError):
            self.server.dispatch_tool(
                "schedules_control", {"action": "trigger_now", "schedule_id": sid}
            )

        # 把 paused 任务的 next_run_at 人为调成过去时间，resume 必须重算严格未来的 next_run_at
        self.store.update_schedule(sid, next_run_at=time.time() - 7200)
        resumed = self.server.dispatch_tool(
            "schedules_control", {"action": "resume", "schedule_id": sid}
        )
        self.assertEqual(resumed["schedule"]["state"], "active")
        self.assertGreater(resumed["schedule"]["next_run_at"], time.time())

        # update 切换为工作日每日 09:30
        updated = self.server.dispatch_tool(
            "schedules_control",
            {
                "action": "update",
                "schedule_id": sid,
                "schedule_kind": "daily",
                "daily_time": "09:30",
                "weekdays": ["MO", "TU", "WE", "TH", "FR"],
                "only_if_active": False,
            },
        )
        self.assertEqual(updated["schedule"]["schedule_kind"], "daily")
        self.assertIsNone(updated["schedule"]["interval_minutes"])
        self.assertIn("工作日（周一至周五） 09:30", updated["schedule"]["schedule_summary"])

        # 创建一次性延迟任务（delay_minutes=30）
        once_created = self.server.dispatch_tool(
            "schedules_control",
            {
                "action": "create",
                "prompt": "30 分钟后提醒我检查发布状态",
                "delay_minutes": 30,
            },
        )
        self.assertEqual(once_created["schedule"]["schedule_kind"], "once")
        self.assertTrue(once_created["schedule"]["name"])

        # 参数冲突校验：同时传 interval_minutes 与 daily_time 必须报错
        with self.assertRaises(ValueError):
            self.server.dispatch_tool(
                "schedules_control",
                {
                    "action": "create",
                    "prompt": "冲突测试",
                    "interval_minutes": 30,
                    "daily_time": "09:00",
                },
            )

        # CLI schedules 子命令（纯文本与 JSON）
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["--db", str(self.config.db_path), "schedules", "--json"])
        self.assertEqual(rc, 0)
        parsed_cli = json.loads(buf.getvalue())
        self.assertEqual(len(parsed_cli), 2)

        # 前缀删除
        deleted = self.server.dispatch_tool(
            "schedules_control", {"action": "delete", "schedule_id": sid[:8]}
        )
        self.assertTrue(deleted["deleted"])
        self.assertIsNone(self.store.get_schedule(sid))


if __name__ == "__main__":
    unittest.main()
