"""测试 v1.9 高优项目跟进加速、行为消退消抖、会话级 TODO 主动扫描、卡片与 MCP/CLI 闭环。"""

from __future__ import annotations

import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from codex_router.app_server import RpcError
from codex_router.cards import (
    render_notification_card_html,
    render_priority_focus_card_html,
    render_priority_todo_card_html,
)
from codex_router.cli import build_parser, main as cli_main
from codex_router.config import RouterConfig
from codex_router.daemon import RouterDaemon
from codex_router.extractor import detect_anomalies
from codex_router.followup import evaluate_followup_reminders
from codex_router.mcp_server import RouterMcpServer
from codex_router.priority import (
    PriorityManager,
    evaluate_focus_fadeout,
    match_session_to_focus,
    normalize_todo_fingerprint,
    resolve_session_priorities,
)
from codex_router.pusher import (
    ProactivePusher,
    format_push_developer_context,
    format_push_user_line,
    is_event_still_valid,
)
from codex_router.router_session import (
    ROUTER_BASE_INSTRUCTIONS,
    ROUTER_DEVELOPER_INSTRUCTIONS,
    ROUTER_WORKSPACE_AGENTS_MD,
)
from codex_router.store import SCHEMA_VERSION, RouterStore

VISUALIZE_RENDER_SCRIPT = Path(
    "/data00/home/lizeyan.42/.codex/plugins/cache/openai-curated-remote"
    "/visualize/1.1.1/skills/visualize/scripts/render.py"
)


def _ts(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    """按本机时区构造可读时间戳，避免跨时区静默窗口漂移。"""
    return int(datetime(year, month, day, hour, minute).timestamp())


def _seed_session(
    store: RouterStore,
    *,
    thread_id: str,
    name: str,
    cwd: str,
    status: str = "idle",
    last_activity_at: int,
    completed_at: Optional[int] = None,
    completed_turn_id: Optional[str] = None,
    has_unread: bool = False,
    followup_status: Optional[str] = None,
    mission: Optional[str] = None,
    progress_short: Optional[str] = None,
    next_step: Optional[str] = None,
    git_branch: Optional[str] = "main",
) -> None:
    """在测试 SQLite 中写入单条标准顶层会话记录及可选摘要。"""
    if completed_at is not None and status == "idle":
        store.upsert_session_facts(
            thread_id=thread_id,
            parent_thread_id=None,
            name=name,
            preview=name,
            cwd=cwd,
            git_branch=git_branch,
            source_kind="vscode",
            status="active",
            active_flags=[],
            active_turn_id=completed_turn_id or "turn_act",
            has_unread=False,
            last_activity_at=completed_at - 10,
            consecutive_fails=0,
            last_seen_item_id="item_0",
            facts={"latest_turn_id": completed_turn_id or "turn_act", "latest_turn_status": "inProgress"},
            now_ts=completed_at - 10,
        )
    store.upsert_session_facts(
        thread_id=thread_id,
        parent_thread_id=None,
        name=name,
        preview=name,
        cwd=cwd,
        git_branch=git_branch,
        source_kind="vscode",
        status=status,
        active_flags=[],
        active_turn_id="turn_act" if status == "active" else None,
        has_unread=has_unread,
        last_activity_at=last_activity_at,
        consecutive_fails=0,
        last_seen_item_id="item_1",
        facts={
            "latest_turn_id": completed_turn_id,
            "latest_turn_status": "completed" if status == "idle" else "inProgress",
        },
        now_ts=completed_at if completed_at is not None else last_activity_at,
    )
    if mission is not None or followup_status is not None:
        store.save_session_summary(
            thread_id,
            mission=mission or f"推进 {name}",
            progress_short=progress_short or "阶段验证完成",
            progress_detail="详细上下文用于测试",
            blocker_or_risk="无",
            next_step=next_step or "确认是否继续执行下一步",
            glossary={},
            followup_status=followup_status,
        )


class _FakeTodoAppClient:
    """模拟真实 app-server：拒绝 ephemeral 线程 thread/read(includeTurns=True)，经通知流回传完成事件。"""

    def __init__(
        self,
        *,
        listed_threads: Optional[list[dict[str, Any]]] = None,
        thread_turns: Optional[dict[str, list[dict[str, Any]]]] = None,
        llm_outputs: Optional[list[Optional[dict[str, Any]]]] = None,
        fail_output_schema: bool = False,
    ) -> None:
        self.is_connected = True
        self.listed_threads = list(listed_threads or [])
        self.thread_turns = dict(thread_turns or {})
        self.llm_outputs = list(llm_outputs if llm_outputs is not None else [])
        self.fail_output_schema = fail_output_schema
        self.fallback_used = False
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.llm_payloads: list[dict[str, Any]] = []
        self._ephemeral_seq = 0
        self._ephemeral_ids: set[str] = set()
        self._notifications: list[dict[str, Any]] = []

    def notification_watermark(self) -> int:
        return len(self._notifications)

    def notifications_since(self, watermark: int) -> list[dict[str, Any]]:
        return list(self._notifications[watermark:])

    def wait_for_notification(
        self, predicate: Any, timeout: float = 30.0, since_watermark: int = 0
    ) -> Any:
        for msg in self._notifications[since_watermark:]:
            if predicate(msg):
                return msg
        return None

    def request(
        self, method: str, params: dict[str, Any], timeout: float = 10.0
    ) -> dict[str, Any]:
        self.calls.append((method, params))
        if method == "thread/list":
            return {"data": list(self.listed_threads)}
        if method == "thread/start":
            self._ephemeral_seq += 1
            tid = f"eph-todo-{self._ephemeral_seq:04d}"
            if params.get("ephemeral"):
                self._ephemeral_ids.add(tid)
            return {"thread": {"id": tid}}
        if method == "turn/start":
            if self.fail_output_schema and "outputSchema" in params:
                self.fallback_used = True
                raise RpcError(
                    "turn/start",
                    {"code": -32602, "message": "outputSchema unsupported"},
                )
            tid = str(params["threadId"])
            text = str((params.get("input") or [{}])[0].get("text") or "")
            if "：" in text:
                try:
                    self.llm_payloads.append(json.loads(text.split("：\n", 1)[1]))
                except json.JSONDecodeError:
                    pass
            out = (
                self.llm_outputs.pop(0)
                if self.llm_outputs
                else {"new_todos": [], "completed_todo_ids": []}
            )
            turn_id = f"turn-eph-{self._ephemeral_seq}"
            if out is None:
                self._notifications.append(
                    {
                        "method": "turn/completed",
                        "params": {
                            "threadId": tid,
                            "turn": {"id": turn_id, "status": "failed"},
                        },
                    }
                )
            else:
                self._notifications.append(
                    {
                        "method": "item/completed",
                        "params": {
                            "threadId": tid,
                            "item": {
                                "type": "agentMessage",
                                "text": json.dumps(out, ensure_ascii=False),
                            },
                        },
                    }
                )
                self._notifications.append(
                    {
                        "method": "turn/completed",
                        "params": {
                            "threadId": tid,
                            "turn": {"id": turn_id, "status": "completed"},
                        },
                    }
                )
            return {"turn": {"id": turn_id, "status": "inProgress"}}
        if method == "thread/read":
            tid = str(params["threadId"])
            if tid in self._ephemeral_ids and params.get("includeTurns"):
                # 与真实 codex app-server 一致：ephemeral 线程不支持 includeTurns
                raise RpcError(
                    "thread/read",
                    {
                        "code": -32600,
                        "message": "ephemeral threads do not support includeTurns",
                    },
                )
            turns = self.thread_turns.get(tid) or [
                {
                    "id": f"turn-real-{tid[:6]}",
                    "status": "completed",
                    "items": [
                        {
                            "type": "userMessage",
                            "content": [{"type": "text", "text": f"推进 {tid} 的核心任务"}],
                        },
                        {
                            "type": "plan",
                            "steps": [
                                {"status": "completed", "step": "完成核心接口改造"},
                                {"status": "pending", "step": "补充灰度回归与压测验证"},
                            ],
                        },
                        {
                            "type": "agentMessage",
                            "text": "主干改造已完成，后续建议补跑灰度回归测试并清理旧开关。",
                        },
                    ],
                }
            ]
            return {
                "thread": {
                    "id": tid,
                    "status": {"type": "idle", "activeFlags": []},
                    "turns": turns,
                }
            }
        raise AssertionError(f"未预期的 RPC 方法: {method}")


class _FakePushRouterClient:
    """模拟承载 Router 主动推送的 app-server，记录 inject_items 与 turn/start 调用。"""

    def __init__(self, router_tid: str) -> None:
        self.router_tid = router_tid
        self.is_connected = True
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def request(
        self, method: str, params: dict[str, Any], timeout: float = 10.0
    ) -> dict[str, Any]:
        self.calls.append((method, params))
        if method == "thread/read":
            return {
                "thread": {
                    "id": self.router_tid,
                    "status": {"type": "idle", "activeFlags": []},
                    "createdAt": 1766400000,
                }
            }
        if method == "thread/inject_items":
            return {"ok": True}
        if method == "plugin/installed":
            return {"marketplaces": []}
        if method == "turn/start":
            return {"turn": {"id": "turn-push-pri-001", "status": "inProgress"}}
        raise AssertionError(f"未预期的推送 RPC: {method}")


class PrioritySystemTests(unittest.TestCase):
    """覆盖 v1.9 高优系统端到端核心行为与边界条件。"""

    def setUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp_dir.name)
        self.db_path = self.tmp_root / "router.sqlite"
        self.cards_dir = self.tmp_root / "cards"
        self.config = RouterConfig(
            db_path=self.db_path,
            thread_link_host_id="remote-ssh-discovered:devbox",
            cards_output_dir=self.cards_dir,
            enable_interactive_cards=True,
            push_settle_seconds=30,
        )
        self.store = RouterStore(self.db_path)
        self.store.set_meta("router_thread_id", "router-main-0001")

    def tearDown(self) -> None:
        self._tmp_dir.cleanup()

    # ---------- 1. Schema 升级迁移 ----------

    def test_v17_to_v19_schema_migration_preserves_data_and_creates_priority_tables(self) -> None:
        """旧版 v1.7 SQLite 升级到 v1.9 时应无损保留数据并自动补建 priority_focuses / priority_todos 表。"""
        old_db = self.tmp_root / "legacy_v17.sqlite"
        RouterStore(old_db)
        with sqlite3.connect(old_db) as conn:
            conn.execute("DROP TABLE priority_todos")
            conn.execute("DROP TABLE priority_focuses")
            conn.execute("UPDATE router_meta SET value = '1.7' WHERE key = 'schema_version'")
            conn.execute(
                "INSERT OR REPLACE INTO router_meta (key, value, updated_at) VALUES ('legacy_flag', 'ok', 1766400000)"
            )

        migrated = RouterStore(old_db)
        self.assertEqual(SCHEMA_VERSION, "1.9")
        self.assertEqual(migrated.get_meta("schema_version"), "1.9")
        self.assertEqual(migrated.get_meta("legacy_flag"), "ok")

        focus = migrated.create_priority_focus(
            name="支付结算升级",
            projects=["checkout-api"],
            keywords=["结算"],
            now_ts=1766400000,
        )
        todo = migrated.create_priority_todo(
            focus_id=focus["focus_id"],
            source_thread_id="tid-checkout-0001",
            related_thread_ids=["tid-checkout-0001"],
            title="补齐幂等回调回归单测",
            action_prompt="为支付回调接口补充并发幂等单测并验证通过",
            evidence="原会话收尾建议补充并发回调压测",
            fingerprint=normalize_todo_fingerprint(focus["focus_id"], "补齐幂等回调回归单测"),
            now_ts=1766400000,
        )
        self.assertEqual(todo["state"], "proposed")
        self.assertEqual(migrated.get_priority_focus(focus["focus_id"])["name"], "支付结算升级")
        self.assertEqual(migrated.get_priority_todo(todo["todo_id"])["title"], "补齐幂等回调回归单测")

    # ---------- 2. 组合匹配规则、优先级顺序与新会话自动继承 ----------

    def test_composite_matching_precedence_and_new_session_inheritance(self) -> None:
        """验证 显式排除 > 显式绑定 > 项目/目录 > 关键词 优先级，以及新开/分叉会话自动继承高优。"""
        focus = self.store.create_priority_focus(
            name="核心发布冲刺",
            projects=["checkout-api", "/workspace/release/pipeline"],
            keywords=["灰度发布", "切流"],
            pinned_thread_ids=["tid-pinned-0001"],
            excluded_thread_ids=["tid-excl-0001"],
            now_ts=1766400000,
        )

        s_excl = {
            "thread_id": "tid-excl-0001",
            "name": "灰度发布临时排查",
            "cwd": "/workspace/checkout-api",
            "summary": {"mission": "切流核查"},
        }
        s_pinned = {
            "thread_id": "tid-pinned-0001",
            "name": "文档整理",
            "cwd": "/workspace/other-repo",
            "summary": {},
        }
        s_proj = {
            "thread_id": "tid-proj-0001",
            "name": "新增订单索引",
            "cwd": "/workspace/worktrees/wt1/checkout-api",
            "summary": {},
        }
        s_dir_prefix = {
            "thread_id": "tid-dir-0001",
            "name": "流水线检查",
            "cwd": "/workspace/release/pipeline/scripts",
            "summary": {},
        }
        s_kw = {
            "thread_id": "tid-kw-0001",
            "name": "前端面板调整",
            "cwd": "/workspace/web-dashboard",
            "summary": {"mission": "配合灰度发布展示实时切流指标"},
        }
        s_normal = {
            "thread_id": "tid-normal-0001",
            "name": "日常依赖升级",
            "cwd": "/workspace/docs-site",
            "summary": {"mission": "升级静态构建依赖"},
        }
        # 新分叉出的同项目会话无需手动绑定即可自动命中高优
        s_forked_new = {
            "thread_id": "tid-forked-new-9999",
            "name": "分叉验证超时配置",
            "cwd": "/workspace/worktrees/wt2/checkout-api",
            "summary": {},
        }

        self.assertIsNone(match_session_to_focus(s_excl, focus))
        self.assertEqual(match_session_to_focus(s_pinned, focus), "pinned")
        self.assertEqual(match_session_to_focus(s_proj, focus), "project:checkout-api")
        self.assertEqual(
            match_session_to_focus(s_dir_prefix, focus),
            "project:/workspace/release/pipeline",
        )
        self.assertEqual(match_session_to_focus(s_kw, focus), "keyword:灰度发布")
        self.assertIsNone(match_session_to_focus(s_normal, focus))
        self.assertEqual(match_session_to_focus(s_forked_new, focus), "project:checkout-api")

        # 降回 normal 后不再命中任何会话
        normal_focus = {**focus, "state": "normal"}
        self.assertIsNone(match_session_to_focus(s_proj, normal_focus))
        resolved = resolve_session_priorities(
            [s_excl, s_pinned, s_proj, s_kw, s_normal, s_forked_new], [focus]
        )
        self.assertEqual(
            set(resolved.keys()),
            {"tid-pinned-0001", "tid-proj-0001", "tid-kw-0001", "tid-forked-new-9999"},
        )

    # ---------- 3. 高优节奏全面提速与夜间静默守底 ----------

    def test_high_priority_accelerated_anomaly_and_read_idle_cadence(self) -> None:
        """高优会话审批超时 2m、静默卡滞 5m、已读未续 10m + (+20m/+40m/+1h/+2h) 最多 5 次；普通会话保持原阈值。"""
        # 3a) 审批超时：3 分钟时仅高优触发，普通不触发
        anomalies_normal_wait = detect_anomalies(
            status="active",
            active_flags=["waitingOnApproval"],
            latest_turn_status="inProgress",
            latest_turn_error=None,
            consecutive_fails=0,
            silent_duration_s=180.0,
            in_progress_item=None,
            config=self.config,
            is_high_priority=False,
        )
        anomalies_high_wait = detect_anomalies(
            status="active",
            active_flags=["waitingOnApproval"],
            latest_turn_status="inProgress",
            latest_turn_error=None,
            consecutive_fails=0,
            silent_duration_s=180.0,
            in_progress_item=None,
            config=self.config,
            is_high_priority=True,
        )
        self.assertEqual(anomalies_normal_wait, [])
        self.assertEqual(len(anomalies_high_wait), 1)
        self.assertEqual(anomalies_high_wait[0]["kind"], "human_block_timeout")

        # 3b) 静默卡滞：6 分钟时仅高优触发，普通不触发
        anomalies_normal_hang = detect_anomalies(
            status="active",
            active_flags=[],
            latest_turn_status="inProgress",
            latest_turn_error=None,
            consecutive_fails=0,
            silent_duration_s=360.0,
            in_progress_item=None,
            config=self.config,
            is_high_priority=False,
        )
        anomalies_high_hang = detect_anomalies(
            status="active",
            active_flags=[],
            latest_turn_status="inProgress",
            latest_turn_error=None,
            consecutive_fails=0,
            silent_duration_s=360.0,
            in_progress_item=None,
            config=self.config,
            is_high_priority=True,
        )
        self.assertEqual(anomalies_normal_hang, [])
        self.assertEqual(len(anomalies_high_hang), 1)
        self.assertEqual(anomalies_high_hang[0]["kind"], "silent_hang")

        # 3c) 已读未续提速与 5 次上限
        t_base = _ts(2026, 12, 21, 10, 0)
        self.store.create_priority_focus(
            name="支付核心", projects=["checkout-api"], now_ts=t_base
        )
        _seed_session(
            self.store,
            thread_id="tid-high-idle-0001",
            name="支付超时重构",
            cwd="/workspace/checkout-api",
            status="idle",
            last_activity_at=t_base,
            completed_at=t_base,
            completed_turn_id="turn_h1",
            has_unread=False,
            followup_status="awaiting_user",
            next_step="核验压测结果后合并",
        )
        _seed_session(
            self.store,
            thread_id="tid-norm-idle-0001",
            name="文档排版优化",
            cwd="/workspace/docs-site",
            status="idle",
            last_activity_at=t_base,
            completed_at=t_base,
            completed_turn_id="turn_n1",
            has_unread=False,
            followup_status="awaiting_user",
            next_step="确认样式修改",
        )

        # 12 分钟后：高优已触发第 1 次，普通尚未到 30 分钟不触发
        r1 = evaluate_followup_reminders(
            self.store, self.config, now_ts=t_base + 12 * 60, exclude_thread_id="router-main-0001"
        )
        self.assertEqual(r1["read_idle_created"], 1)
        pending = self.store.list_pending_events_for_push(limit=10)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["thread_id"], "tid-high-idle-0001")
        self.assertTrue(pending[0]["payload"]["is_high_priority"])

        # 高优第 2~5 次退避：+20m / +40m / +1h / +2h；第 6 次不再触发
        schedule_offsets = [20 * 60, 40 * 60, 3600, 7200]
        curr = t_base + 12 * 60
        for expected_idx, delta in enumerate(schedule_offsets, start=2):
            evaluate_followup_reminders(
                self.store,
                self.config,
                now_ts=curr + delta - 60,
                exclude_thread_id="router-main-0001",
            )
            sess_h = self.store.get_session("tid-high-idle-0001")
            self.assertEqual(sess_h["followup"]["read_idle_reminder_count"], expected_idx - 1)
            curr = curr + delta
            evaluate_followup_reminders(
                self.store,
                self.config,
                now_ts=curr,
                exclude_thread_id="router-main-0001",
            )
            sess_h = self.store.get_session("tid-high-idle-0001")
            self.assertEqual(sess_h["followup"]["read_idle_reminder_count"], expected_idx)

        # 超过 5 次上限后，再过 10 小时也不再触发第 6 次
        evaluate_followup_reminders(
            self.store,
            self.config,
            now_ts=curr + 10 * 3600,
            exclude_thread_id="router-main-0001",
        )
        self.assertEqual(
            self.store.get_session("tid-high-idle-0001")["followup"]["read_idle_reminder_count"],
            5,
        )

    def test_daemon_emits_priority_milestone_only_for_high_priority_and_respects_quiet_hours(self) -> None:
        """高优会话正常回合完成自动生成 priority_milestone（普通不生成）；夜间静默推迟全部 P2 但放行 P0/P1。"""
        t_day = int(time.time())
        focus_ms = self.store.create_priority_focus(
            name="支付发布", projects=["checkout-api"], now_ts=t_day
        )
        _seed_session(
            self.store,
            thread_id="tid-pri-ms-0001",
            name="高优切流检查",
            cwd="/workspace/checkout-api",
            status="active",
            last_activity_at=t_day - 60,
        )
        _seed_session(
            self.store,
            thread_id="tid-ord-ms-0001",
            name="普通文档更新",
            cwd="/workspace/docs-site",
            status="active",
            last_activity_at=t_day - 60,
        )

        class _FakeDaemonClient:
            is_connected = True

            def request(self, method: str, params: dict[str, Any], timeout: float = 10.0) -> dict[str, Any]:
                if method == "thread/loaded/list":
                    return {"data": ["tid-pri-ms-0001", "tid-ord-ms-0001"]}
                if method == "thread/list":
                    if params.get("ancestorThreadId"):
                        return {"data": []}
                    return {
                        "data": [
                            {
                                "id": "tid-pri-ms-0001",
                                "name": "高优切流检查",
                                "cwd": "/workspace/checkout-api",
                                "updatedAt": t_day,
                                "status": {"type": "idle", "activeFlags": []},
                            },
                            {
                                "id": "tid-ord-ms-0001",
                                "name": "普通文档更新",
                                "cwd": "/workspace/docs-site",
                                "updatedAt": t_day,
                                "status": {"type": "idle", "activeFlags": []},
                            },
                        ]
                    }
                if method == "thread/readState/list":
                    return {"data": []}
                if method == "thread/read":
                    tid = params["threadId"]
                    is_pri = tid == "tid-pri-ms-0001"
                    return {
                        "thread": {
                            "id": tid,
                            "name": "高优切流检查" if is_pri else "普通文档更新",
                            "cwd": "/workspace/checkout-api" if is_pri else "/workspace/docs-site",
                            "updatedAt": t_day,
                            "status": {"type": "idle", "activeFlags": []},
                            "turns": [
                                {
                                    "id": f"turn-done-{tid[:6]}",
                                    "status": "completed",
                                    "items": [{"id": "it-done", "type": "agentMessage", "text": "完成"}],
                                }
                            ],
                        }
                    }
                return {}

        daemon = RouterDaemon(self.config, client=_FakeDaemonClient(), store=self.store)
        daemon.reconcile_once(
            run_summarizer=False,
            run_pusher=False,
            run_recovery=False,
            run_scheduler=False,
            run_followup=False,
            run_keepalive=False,
            run_priority=False,
            ensure_router_sub=False,
            sync_mcp=False,
        )
        events = self.store.list_pending_events_for_push(limit=10)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["thread_id"], "tid-pri-ms-0001")
        self.assertEqual(events[0]["event_type"], "priority_milestone")

        # 夜间 01:30 时，P2 的 priority_milestone / priority_fadeout 必须全部静默推迟，但 P0 立即放行
        next_day_dt = datetime.fromtimestamp(t_day + 86400).replace(
            hour=1, minute=30, second=0, microsecond=0
        )
        t_night = int(next_day_dt.timestamp())
        fid_ms = focus_ms["focus_id"]
        self.store.update_priority_focus_fadeout(
            fid_ms,
            candidate_since=t_night - 13 * 3600,
        )
        self.store.record_event_if_not_cooled_down(
            thread_id=f"focus:{fid_ms}",
            severity="P2",
            event_type="priority_fadeout",
            dedup_key=f"focus:{fid_ms}:fadeout:1",
            payload={"focus_id": fid_ms, "focus_name": "支付发布", "detail": "长时间无推进"},
            cooldown_seconds=None,
            now_ts=t_night - 120,
        )
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "UPDATE session_events SET created_at = ? WHERE event_type = 'priority_milestone'",
                (t_night - 120,),
            )

        push_client = _FakePushRouterClient("router-main-0001")
        pusher = ProactivePusher(push_client, self.store, self.config)
        night_res = pusher.flush_pending_events(now_ts=t_night)
        self.assertEqual(night_res["pushed_count"], 0)
        self.assertEqual(night_res["reason"], "quiet_hours")
        self.assertEqual(night_res["quiet_deferred_count"], 2)

        # 夜间补入一条 P0 告警，应立刻放行（绝不被静默）
        self.store.record_event_if_not_cooled_down(
            thread_id="tid-pri-ms-0001",
            severity="P0",
            event_type="hard_error",
            dedup_key="tid-pri-ms-0001:hard_error:night",
            payload={"name": "高优切流检查", "detail": "不可恢复异常"},
            cooldown_seconds=None,
            now_ts=t_night,
        )
        night_p0 = pusher.flush_pending_events(now_ts=t_night)
        self.assertEqual(night_p0["pushed_count"], 1)

    # ---------- 4. 行为消退与 12h 连续消抖 ----------

    def test_behavioral_fadeout_effort_shift_vacation_protection_debounce_and_cooldown(self) -> None:
        """验证精力转向 3d + 12h 消抖、周末休假保护、7d 基线、活跃清零与 keep_high 7d 冷却。"""
        day = 86400
        t0 = _ts(2026, 12, 10, 10, 0)
        focus = self.store.create_priority_focus(
            name="支付升级", projects=["checkout-api"], now_ts=t0
        )
        high_sess = {
            "thread_id": "tid-pay-1",
            "name": "支付接口改造",
            "display_title": "支付接口改造",
            "cwd": "/workspace/checkout-api",
            "status": "idle",
            "last_activity_at": t0,
            "completed_at": t0,
            "followup": {"status": "awaiting_user"},
            "summary": {},
        }
        other_1 = {
            "thread_id": "tid-other-1",
            "name": "监控面板开发",
            "display_title": "监控面板开发",
            "cwd": "/workspace/web-dashboard",
            "status": "idle",
            "last_activity_at": t0 + 2 * day,
            "completed_at": t0 + 2 * day,
            "followup": {},
            "summary": {},
        }
        other_2 = {
            "thread_id": "tid-other-2",
            "name": "发布流水线优化",
            "display_title": "发布流水线优化",
            "cwd": "/workspace/release-pipeline",
            "status": "active",
            "last_activity_at": t0 + 3 * day,
            "completed_at": None,
            "followup": {},
            "summary": {},
        }

        # 4a) 周末/休假保护：静默 4 天甚至 8 天，但其他项目毫无活动且高优会话未收尾 -> 不误判消退
        res_vacation_4d = evaluate_focus_fadeout(
            focus,
            all_top_sessions=[high_sess],
            recent_dispatches=[],
            now_ts=t0 + 4 * day,
            config=self.config,
        )
        self.assertEqual(res_vacation_4d["action"], "reset")
        res_vacation_8d = evaluate_focus_fadeout(
            focus,
            all_top_sessions=[high_sess],
            recent_dispatches=[],
            now_ts=t0 + 8 * day,
            config=self.config,
        )
        self.assertEqual(res_vacation_8d["action"], "reset")

        # 4b) 条件 A（精力转向）：高优静默 >= 3 天，且用户在 2 个其他项目活跃 -> 先进入 12h 消抖
        t_shift = t0 + 3 * day + 60
        res_start = evaluate_focus_fadeout(
            focus,
            all_top_sessions=[high_sess, other_1, other_2],
            recent_dispatches=[],
            now_ts=t_shift,
            config=self.config,
        )
        self.assertEqual(res_start["action"], "start_debounce")
        focus["fadeout_candidate_since"] = res_start["candidate_since"]

        # 消抖 6 小时（< 12h）：持续观察不推送
        res_mid = evaluate_focus_fadeout(
            focus,
            all_top_sessions=[high_sess, other_1, other_2],
            recent_dispatches=[],
            now_ts=t_shift + 6 * 3600,
            config=self.config,
        )
        self.assertEqual(res_mid["action"], "debouncing")

        # 消抖满 12 小时：生成消退确认提示
        t_prompt = t_shift + 12 * 3600 + 10
        res_prompt = evaluate_focus_fadeout(
            focus,
            all_top_sessions=[high_sess, other_1, other_2],
            recent_dispatches=[],
            now_ts=t_prompt,
            config=self.config,
        )
        self.assertEqual(res_prompt["action"], "prompt_fadeout")
        self.assertIn("web-dashboard", res_prompt["reason_summary"])

        # 已经提示过同一消抖周期 -> already_prompted 不重复催
        focus["fadeout_prompted_at"] = t_prompt
        res_dup = evaluate_focus_fadeout(
            focus,
            all_top_sessions=[high_sess, other_1, other_2],
            recent_dispatches=[],
            now_ts=t_prompt + 3600,
            config=self.config,
        )
        self.assertEqual(res_dup["action"], "already_prompted")

        # 4c) 活跃重置：高优会话恢复 active -> 立即 reset
        high_active = {**high_sess, "status": "active"}
        res_active = evaluate_focus_fadeout(
            focus,
            all_top_sessions=[high_active, other_1, other_2],
            recent_dispatches=[],
            now_ts=t_prompt + 3600,
            config=self.config,
        )
        self.assertEqual(res_active["action"], "reset")

        # 4d) 条件 B（默认 7 天内部基线）：高优会话已收尾且满 7 天 -> 进入消抖并最终提示
        finished_high = {**high_sess, "followup": {"status": "completed"}}
        focus_clean = {**focus, "fadeout_candidate_since": None, "fadeout_prompted_at": None}
        res_b = evaluate_focus_fadeout(
            focus_clean,
            all_top_sessions=[finished_high],
            recent_dispatches=[],
            now_ts=t0 + 7 * day + 60,
            config=self.config,
        )
        self.assertEqual(res_b["action"], "start_debounce")

        # 4e) 用户点「继续保持高优」写入 7 天冷却期 -> 冷却期内永不触发消退
        focus_cooled = {
            **focus_clean,
            "fadeout_cooldown_until": t_shift + 7 * day,
        }
        res_cooled = evaluate_focus_fadeout(
            focus_cooled,
            all_top_sessions=[high_sess, other_1, other_2],
            recent_dispatches=[],
            now_ts=t_shift + 4 * day,
            config=self.config,
        )
        self.assertEqual(res_cooled["action"], "reset")

    # ---------- 5. 会话级 TODO 扫描、去重、自动销项、暂缓唤醒与 LLM 失败冷却 ----------

    def test_todo_scanner_initial_lookback_incremental_dedup_auto_done_snooze_and_backoff(self) -> None:
        """验证初始近 7 天会话扫描、增量跳过、指纹/忽略防重提、自动销项、暂缓唤醒新批次与 LLM 失败 120s 退避。"""
        t_now = _ts(2026, 12, 21, 15, 0)
        focus = self.store.create_priority_focus(
            name="支付升级", projects=["checkout-api"], now_ts=t_now
        )
        _seed_session(
            self.store,
            thread_id="tid-managed-0001",
            name="支付接口主干改造",
            cwd="/workspace/checkout-api",
            status="idle",
            last_activity_at=t_now - 300,
            completed_at=t_now - 300,
            completed_turn_id="turn_m1",
            mission="重构支付结算状态机",
        )

        # 近 7 天未归档但尚未进入 managed_sessions 的历史同项目会话（初始扫描应覆盖）
        listed_threads = [
            {
                "id": "tid-recent-unmanaged-0002",
                "name": "历史超时压测核查",
                "cwd": "/workspace/checkout-api",
                "updatedAt": t_now - 2 * 86400,
                "status": {"type": "notLoaded", "activeFlags": []},
            },
            # 超过 7 天的老会话应被过滤
            {
                "id": "tid-too-old-0003",
                "name": "上月需求",
                "cwd": "/workspace/checkout-api",
                "updatedAt": t_now - 10 * 86400,
                "status": {"type": "notLoaded", "activeFlags": []},
            },
            # 子代理与一次性 exec 会话应被过滤
            {
                "id": "tid-subagent-0004",
                "name": "子代理探索",
                "cwd": "/workspace/checkout-api",
                "updatedAt": t_now - 100,
                "source": {"subAgent": {"thread_spawn": {"parent_thread_id": "tid-managed-0001"}}},
            },
            {
                "id": "tid-exec-0005",
                "name": "一次性脚本",
                "cwd": "/workspace/checkout-api",
                "updatedAt": t_now - 100,
                "source": "exec",
            },
        ]

        llm_outputs = [
            {
                "new_todos": [
                    {
                        "title": "补跑灰度回归压测",
                        "action_prompt": "在 checkout-api 补跑灰度环境的结算回调压测并汇总 P99 指标",
                        "evidence": "支付接口主干改造计划项中灰度回归仍处于 pending",
                        "source_thread_id": "tid-managed-0001",
                        "related_thread_ids": ["tid-managed-0001", "tid-recent-unmanaged-0002"],
                    },
                    {
                        "title": "清理旧版超时兼容开关",
                        "action_prompt": "核对历史超时压测结论，移除旧版兼容降级配置",
                        "evidence": "历史超时压测核查收尾建议清理旧开关",
                        "source_thread_id": "tid-recent-unmanaged-0002",
                        "related_thread_ids": ["tid-recent-unmanaged-0002"],
                    },
                    {
                        "title": "伪造不存在会话的待办",
                        "action_prompt": "不应入库",
                        "evidence": "非法来源",
                        "source_thread_id": "tid-non-existent-9999",
                        "related_thread_ids": [],
                    },
                ],
                "completed_todo_ids": [],
            }
        ]
        fake_client = _FakeTodoAppClient(listed_threads=listed_threads, llm_outputs=llm_outputs)
        manager = PriorityManager(fake_client, self.store, self.config)

        res1 = manager.scan_focus_todos(
            focus, now_ts=t_now, exclude_thread_id="router-main-0001"
        )
        self.assertEqual(res1["created"], 2)
        self.assertEqual(res1["scanned_sessions"], 2)
        scanned_tids = {s["thread_id"] for s in fake_client.llm_payloads[0]["sessions"]}
        self.assertEqual(scanned_tids, {"tid-managed-0001", "tid-recent-unmanaged-0002"})

        todos = self.store.list_priority_todos(focus_id=focus["focus_id"])
        self.assertEqual(len(todos), 2)
        by_title = {t["title"]: t for t in todos}
        t_regress = by_title["补跑灰度回归压测"]
        t_cleanup = by_title["清理旧版超时兼容开关"]

        # 同一时刻无变化再扫 -> skipped="unchanged"（不额外调用 LLM）
        fresh_focus = self.store.get_priority_focus(focus["focus_id"])
        res_skip = manager.scan_focus_todos(
            fresh_focus, now_ts=t_now + 60, exclude_thread_id="router-main-0001"
        )
        self.assertEqual(res_skip["skipped"], "unchanged")

        # 聚合推送一次 -> 标记 prompted_at
        ev_cnt = manager.enqueue_due_todo_pushes(fresh_focus, now_ts=t_now + 60)
        self.assertEqual(ev_cnt, 1)
        self.assertEqual(manager.enqueue_due_todo_pushes(fresh_focus, now_ts=t_now + 120), 0)

        # 用户把第 2 条点「不用做（dismissed）」，并把第 1 条先暂缓 2 小时后再唤醒
        self.store.update_priority_todo_state(t_cleanup["todo_id"], state="dismissed", now_ts=t_now + 120)
        self.store.update_priority_todo_state(
            t_regress["todo_id"],
            state="snoozed",
            snoozed_until=t_now + 7200,
            now_ts=t_now + 120,
        )
        # 暂缓到期唤醒后，updated_at 变化，生成新的 dedup_key 能重新入队推送
        ev_woken = manager.enqueue_due_todo_pushes(fresh_focus, now_ts=t_now + 7205)
        self.assertEqual(ev_woken, 1)

        # 模拟受管会话推进新回合，增量扫描时：尝试重复提「清理旧版超时兼容开关」（被指纹拦截）+ 自动销项 t_regress
        _seed_session(
            self.store,
            thread_id="tid-managed-0001",
            name="支付接口主干改造",
            cwd="/workspace/checkout-api",
            status="idle",
            last_activity_at=t_now + 7300,
            completed_at=t_now + 7300,
            completed_turn_id="turn_m2",
            mission="重构支付结算状态机",
        )
        fake_client.llm_outputs = [
            {
                "new_todos": [
                    {
                        "title": "清理旧版超时兼容开关！",
                        "action_prompt": "重复提案",
                        "evidence": "重复",
                        "source_thread_id": "tid-managed-0001",
                        "related_thread_ids": ["tid-managed-0001"],
                    }
                ],
                "completed_todo_ids": [t_regress["todo_id"]],
            }
        ]
        res2 = manager.scan_focus_todos(
            self.store.get_priority_focus(focus["focus_id"]),
            now_ts=t_now + 7300,
            exclude_thread_id="router-main-0001",
        )
        self.assertEqual(res2["created"], 0)
        self.assertEqual(res2["auto_done"], 1)
        self.assertEqual(self.store.get_priority_todo(t_regress["todo_id"])["state"], "done")
        self.assertEqual(self.store.get_priority_todo(t_cleanup["todo_id"])["state"], "dismissed")

        # 测试 LLM 失败 120s 冷却退避：新焦点首次扫描失败后，30s 内再跑 evaluate_cycle 不会反复打 LLM
        focus_fail = self.store.create_priority_focus(
            name="失败退避验证", projects=["checkout-api"], now_ts=t_now + 8000
        )
        fail_client = _FakeTodoAppClient(llm_outputs=[None, None])
        fail_mgr = PriorityManager(fail_client, self.store, self.config)
        fail_mgr.evaluate_cycle(
            now_ts=t_now + 8000,
            exclude_thread_id="router-main-0001",
            allow_llm_scan=True,
        )
        calls_after_first = sum(1 for m, _ in fail_client.calls if m == "thread/start")
        self.assertEqual(calls_after_first, 1)
        fail_mgr.evaluate_cycle(
            now_ts=t_now + 8030,
            exclude_thread_id="router-main-0001",
            allow_llm_scan=True,
        )
        self.assertEqual(
            sum(1 for m, _ in fail_client.calls if m == "thread/start"),
            1,
        )
        fail_mgr.evaluate_cycle(
            now_ts=t_now + 8125,
            exclude_thread_id="router-main-0001",
            allow_llm_scan=True,
        )
        self.assertEqual(
            sum(1 for m, _ in fail_client.calls if m == "thread/start"),
            2,
        )
        self.assertIsNotNone(self.store.get_priority_focus(focus_fail["focus_id"]))

    # ---------- 6. 交互式卡片渲染、XSS 转义、render.py --check 与 Pusher 多卡闭环 ----------

    def test_priority_cards_html_xss_check_and_pusher_multicard_live_filter(self) -> None:
        """验证高优确认卡、TODO 卡、里程碑/消退通知卡均防 XSS、通过 render.py --check，且推送层支持多卡与实时过滤。"""
        xss_focus = {
            "focus_id": "pri_xss001",
            "name": "高优<script>alert(1)</script>冲刺",
            "description": "核验 <img src=x onerror=alert(2)>",
            "projects": ["checkout-api"],
            "keywords": ["灰度"],
            "pinned_thread_ids": [],
            "excluded_thread_ids": [],
        }
        matched_sessions = [
            {
                "thread_id": "tid-xss-0001",
                "short_id": "tid-xss-",
                "display_title": "接口重构<b>bold</b>",
                "project": "checkout-api",
                "status": "idle",
                "match_reason": "project:checkout-api",
                "mission": "完成改造",
            }
        ]
        focus_html = render_priority_focus_card_html(
            xss_focus,
            matched_sessions,
            host_id="remote-ssh-discovered:devbox",
        )
        self.assertNotIn("<script>alert(1)</script>", focus_html)
        self.assertNotIn("<img src=x", focus_html)
        self.assertIn("codex://threads/tid-xss-0001?hostId=remote-ssh-discovered%3Adevbox", focus_html)
        self.assertIn("立即扫描 TODO", focus_html)
        self.assertIn("降回普通", focus_html)

        todo_html = render_priority_todo_card_html(
            focus_id="pri_xss001",
            focus_name=xss_focus["name"],
            todos=[
                {
                    "todo_id": "todo_abc123",
                    "title": "补跑回归</script><script>x()</script>",
                    "action_prompt": "执行完整压测回归",
                    "evidence": "计划第 2 步未完成",
                    "source_thread_id": "tid-xss-0001",
                    "source_short_id": "tid-xss-",
                    "source_title": "接口重构",
                }
            ],
            host_id="remote-ssh-discovered:devbox",
        )
        self.assertNotIn("<script>x()</script>", todo_html)
        self.assertIn("去做", todo_html)
        self.assertIn("暂缓 24h", todo_html)
        self.assertIn("不用做", todo_html)
        self.assertIn("action=todo_accept", todo_html)

        fade_and_ms_html = render_notification_card_html(
            [
                {
                    "event_id": "ev-ms-1",
                    "thread_id": "tid-xss-0001",
                    "severity": "P2",
                    "event_type": "priority_milestone",
                    "display_title": "接口重构",
                    "payload": {"is_high_priority": True, "detail": "高优会话本轮已完成"},
                    "session_context": {
                        "project": "checkout-api",
                        "mission": "完成改造",
                        "progress_short": "核心代码已通过测试",
                        "next_step": "灰度上线验证",
                    },
                },
                {
                    "event_id": "ev-fade-1",
                    "thread_id": "focus:pri_xss001",
                    "severity": "P2",
                    "event_type": "priority_fadeout",
                    "display_title": "高优 · 支付升级",
                    "payload": {
                        "focus_id": "pri_xss001",
                        "focus_name": "支付升级",
                        "detail": "已连续 3 天无推进，主要精力已转向其他项目",
                    },
                },
            ],
            host_id="remote-ssh-discovered:devbox",
        )
        self.assertNotIn("codex://threads/focus:", fade_and_ms_html)
        self.assertIn("降回普通", fade_and_ms_html)
        self.assertIn("继续保持高优", fade_and_ms_html)

        # 若宿主机存在 visualize render.py 校验脚本，逐张通过官方静态检查
        if VISUALIZE_RENDER_SCRIPT.exists():
            for idx, fragment in enumerate([focus_html, todo_html, fade_and_ms_html]):
                card_file = self.tmp_root / f"check_card_{idx}.html"
                card_file.write_text(fragment, encoding="utf-8")
                proc = subprocess.run(
                    [sys.executable, str(VISUALIZE_RENDER_SCRIPT), "--check", str(card_file)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"卡片 {idx} 未通过 render.py --check: {proc.stdout}\n{proc.stderr}",
                )

        # 测试 Pusher：focus:* 事件不拼假深链；多卡引用同时透传；推送前实时过滤已非 proposed 的 TODO
        t_day = _ts(2026, 12, 21, 16, 0)
        focus = self.store.create_priority_focus(
            name="支付升级", projects=["checkout-api"], now_ts=t_day
        )
        _seed_session(
            self.store,
            thread_id="tid-live-0001",
            name="支付回调优化",
            cwd="/workspace/checkout-api",
            status="idle",
            last_activity_at=t_day - 100,
            mission="优化支付回调稳定性",
        )
        todo_keep = self.store.create_priority_todo(
            focus_id=focus["focus_id"],
            source_thread_id="tid-live-0001",
            related_thread_ids=["tid-live-0001"],
            title="补充回调超时监控",
            action_prompt="为回调链路添加超时指标埋点",
            evidence="原会话提到监控未补全",
            fingerprint=normalize_todo_fingerprint(focus["focus_id"], "补充回调超时监控"),
            now_ts=t_day - 100,
        )
        todo_stale = self.store.create_priority_todo(
            focus_id=focus["focus_id"],
            source_thread_id="tid-live-0001",
            related_thread_ids=["tid-live-0001"],
            title="已人工忽略的旧建议",
            action_prompt="不应被推送",
            evidence="旧建议",
            fingerprint=normalize_todo_fingerprint(focus["focus_id"], "已人工忽略的旧建议"),
            now_ts=t_day - 100,
        )
        self.store.update_priority_todo_state(todo_stale["todo_id"], state="dismissed", now_ts=t_day - 50)

        self.store.record_event_if_not_cooled_down(
            thread_id="tid-live-0001",
            severity="P2",
            event_type="priority_milestone",
            dedup_key="tid-live-0001:priority_milestone:t1",
            payload={"name": "支付回调优化", "is_high_priority": True, "detail": "高优会话本轮已完成"},
            cooldown_seconds=None,
            now_ts=t_day - 60,
        )
        self.store.record_event_if_not_cooled_down(
            thread_id=f"focus:{focus['focus_id']}",
            severity="P2",
            event_type="priority_todo",
            dedup_key=f"focus:{focus['focus_id']}:priority_todo:batch1",
            payload={
                "focus_id": focus["focus_id"],
                "focus_name": "支付升级",
                "name": "高优 · 支付升级",
                "todo_ids": [todo_keep["todo_id"], todo_stale["todo_id"]],
                "todos": [
                    {
                        "todo_id": todo_keep["todo_id"],
                        "title": todo_keep["title"],
                        "action_prompt": todo_keep["action_prompt"],
                        "evidence": todo_keep["evidence"],
                        "source_thread_id": "tid-live-0001",
                        "source_short_id": "tid-live",
                        "source_title": "支付回调优化",
                    },
                    {
                        "todo_id": todo_stale["todo_id"],
                        "title": todo_stale["title"],
                        "action_prompt": todo_stale["action_prompt"],
                        "evidence": todo_stale["evidence"],
                        "source_thread_id": "tid-live-0001",
                        "source_short_id": "tid-live",
                        "source_title": "支付回调优化",
                    },
                ],
                "detail": "发现 2 条可能待办",
            },
            cooldown_seconds=None,
            now_ts=t_day - 5,
        )

        push_client = _FakePushRouterClient("router-main-0001")
        pusher = ProactivePusher(push_client, self.store, self.config)
        flush_res = pusher.flush_pending_events(now_ts=t_day)
        self.assertEqual(flush_res["pushed_count"], 2)
        self.assertEqual(len(flush_res["card_references"]), 2)

        inject_call = next(p for m, p in push_client.calls if m == "thread/inject_items")
        dev_text = inject_call["items"][0]["content"][0]["text"]
        self.assertNotIn("codex://threads/focus:", dev_text)
        for ref in flush_res["card_references"]:
            self.assertIn(ref, dev_text)

        todo_card_path = next(p for p in flush_res["card_paths"] if "router-priority-todo" in p)
        todo_card_html = Path(todo_card_path).read_text(encoding="utf-8")
        self.assertIn("补充回调超时监控", todo_card_html)
        self.assertNotIn("已人工忽略的旧建议", todo_card_html)

        # 核验 is_event_still_valid 对高优 5m silent_hang 与遗留 unread_stale 的判定
        self.assertTrue(
            is_event_still_valid(
                {
                    "severity": "P1",
                    "event_type": "silent_hang",
                    "payload": {"is_high_priority": True},
                    "session_live": {"status": "active", "last_activity_at": t_day - 360},
                },
                t_day,
                self.config,
                store=self.store,
            )
        )
        self.assertFalse(
            is_event_still_valid(
                {
                    "severity": "P2",
                    "event_type": "unread_stale",
                    "payload": {"completed_turn_id": "t1"},
                    "session_live": {
                        "status": "idle",
                        "has_unread": True,
                        "completed_turn_id": "t1",
                    },
                },
                t_day,
                self.config,
                store=self.store,
            )
        )
        focus_ev_sample = {
            "thread_id": f"focus:{focus['focus_id']}",
            "severity": "P2",
            "event_type": "priority_fadeout",
            "display_title": "高优 · 支付升级",
            "payload": {"focus_id": focus["focus_id"], "focus_name": "支付升级", "detail": "长时间无推进"},
        }
        self.assertNotIn(
            "codex://threads/focus:",
            format_push_user_line([focus_ev_sample], host_id="remote-ssh-discovered:devbox"),
        )
        self.assertNotIn(
            "codex://threads/focus:",
            format_push_developer_context([focus_ev_sample], host_id="remote-ssh-discovered:devbox"),
        )

    # ---------- 7. MCP priorities_control、sessions_list 置顶与 session_detail ----------

    def test_mcp_priorities_control_full_lifecycle_and_dashboard_sorting(self) -> None:
        """验证 priorities_control 全部 8 个动作、sessions_list 高优置顶与 session_detail 透出高优及待办。"""
        t_now = int(time.time())
        _seed_session(
            self.store,
            thread_id="tid-norm-newer-0001",
            name="普通新会话",
            cwd="/workspace/docs-site",
            status="idle",
            last_activity_at=t_now,
        )
        _seed_session(
            self.store,
            thread_id="tid-high-older-0002",
            name="支付核心联调",
            cwd="/workspace/checkout-api",
            status="idle",
            last_activity_at=t_now - 600,
        )
        _seed_session(
            self.store,
            thread_id="tid-pin-0003",
            name="跨仓配合联调",
            cwd="/workspace/web-dashboard",
            status="idle",
            last_activity_at=t_now - 900,
        )

        fake_app = _FakeTodoAppClient(
            llm_outputs=[
                {
                    "new_todos": [
                        {
                            "title": "验证前端支付错误码展示",
                            "action_prompt": "检查 web-dashboard 对新支付错误码的提示文案并补单测",
                            "evidence": "联调会话提到错误码映射尚未验证",
                            "source_thread_id": "tid-pin-0003",
                            "related_thread_ids": ["tid-pin-0003", "tid-high-older-0002"],
                        }
                    ],
                    "completed_todo_ids": [],
                }
            ]
        )
        server = RouterMcpServer(
            self.config,
            store=self.store,
            app_client_factory=lambda: fake_app,
        )

        # 7a) set 创建高优项并返回确认卡片
        set_res = server.dispatch_tool(
            "priorities_control",
            {
                "action": "set",
                "name": "支付升级",
                "projects": ["checkout-api"],
                "pinned_thread_ids": ["tid-pin-0003"],
            },
        )
        self.assertTrue(set_res["created"])
        self.assertEqual(set_res["matched_count"], 2)
        self.assertIn("card_reference", set_res)
        focus_id = set_res["focus"]["focus_id"]

        # 7b) sessions_list 自动将高优会话置顶并附带 active_priorities
        list_res = server.dispatch_tool("sessions_list", {"scope": "recent"})
        self.assertEqual(len(list_res["active_priorities"]), 1)
        ordered_tids = [s["thread_id"] for s in list_res["sessions"]]
        self.assertEqual(ordered_tids[-1], "tid-norm-newer-0001")
        self.assertEqual(list_res["sessions"][0]["priority"], "high")
        self.assertEqual(list_res["sessions"][-1]["priority"], "normal")

        # 7c) scan_now 立即扫描 TODO 并标记 prompted + 生成 TODO 卡片
        scan_res = server.dispatch_tool(
            "priorities_control", {"action": "scan_now", "focus_id": focus_id}
        )
        self.assertEqual(scan_res["todo_count"], 1)
        self.assertIn("card_reference", scan_res)
        todo_id = scan_res["todos"][0]["todo_id"]
        self.assertIsNotNone(self.store.get_priority_todo(todo_id)["prompted_at"])

        # 7d) session_detail 透出高优归属与关联待办
        detail_res = server.dispatch_tool("session_detail", {"thread_id": "tid-pin-0003"})
        self.assertEqual(detail_res["priority"], "high")
        self.assertEqual(detail_res["priority_focuses"], ["支付升级"])
        self.assertEqual(len(detail_res["open_todos"]), 1)

        # 7e) act_todo(accept) 返回 dispatch_hint 引导走 session_dispatch 确认，不静默派发
        act_accept = server.dispatch_tool(
            "priorities_control",
            {"action": "act_todo", "todo_id": todo_id, "todo_action": "accept"},
        )
        self.assertEqual(act_accept["todo"]["state"], "accepted")
        self.assertIn("dispatch_hint", act_accept)
        self.assertEqual(act_accept["dispatch_hint"]["source_thread_id"], "tid-pin-0003")
        self.assertIn("tid-high-older-0002", act_accept["dispatch_hint"]["reference_thread_ids"])
        business_turns = [
            p
            for m, p in fake_app.calls
            if m == "turn/start" and not str(p.get("threadId", "")).startswith("eph-")
        ]
        self.assertEqual(business_turns, [])

        # 7f) update 增量排除原本 pinned 的会话时自动从 pinned 移除
        upd_res = server.dispatch_tool(
            "priorities_control",
            {
                "action": "update",
                "focus_id": focus_id,
                "add_excluded_thread_ids": ["tid-pin-0003"],
            },
        )
        self.assertNotIn("tid-pin-0003", upd_res["focus"]["pinned_thread_ids"])
        self.assertIn("tid-pin-0003", upd_res["focus"]["excluded_thread_ids"])
        self.assertEqual(upd_res["matched_count"], 1)

        # 7g) keep_high 设置 7d 冷却，downgrade 降回普通，list(include_normal=True) 可回溯
        keep_res = server.dispatch_tool(
            "priorities_control", {"action": "keep_high", "focus_id": focus_id}
        )
        self.assertGreater(keep_res["cooldown_until"], t_now)

        down_res = server.dispatch_tool(
            "priorities_control", {"action": "downgrade", "focus_id": focus_id}
        )
        self.assertEqual(down_res["state"], "normal")
        self.assertEqual(
            server.dispatch_tool("priorities_control", {"action": "list"})["count"], 0
        )
        self.assertEqual(
            server.dispatch_tool(
                "priorities_control", {"action": "list", "include_normal": True}
            )["count"],
            1,
        )

    # ---------- 8. CLI 与 Router 指令/SKILL 覆盖 ----------

    def test_cli_priorities_status_and_router_instructions_cover_v19(self) -> None:
        """验证 priorities / status / daemon --no-priority CLI 与 Router 指令/SKILL 完整涵盖 v1.9。"""
        parser = build_parser()
        args = parser.parse_args(["daemon", "--no-priority"])
        self.assertTrue(args.no_priority)

        t_now = int(time.time())
        self.store.create_priority_focus(
            name="结算重构", projects=["checkout-api"], now_ts=t_now
        )
        _seed_session(
            self.store,
            thread_id="tid-cli-high-0001",
            name="结算接口改造",
            cwd="/workspace/checkout-api",
            status="idle",
            last_activity_at=t_now - 300,
        )
        _seed_session(
            self.store,
            thread_id="tid-cli-norm-0002",
            name="普通任务",
            cwd="/workspace/docs-site",
            status="idle",
            last_activity_at=t_now,
        )

        buf_pri = io.StringIO()
        with redirect_stdout(buf_pri):
            rc1 = cli_main(["--db", str(self.db_path), "priorities"])
        self.assertEqual(rc1, 0)
        self.assertIn("结算重构", buf_pri.getvalue())

        buf_status = io.StringIO()
        with redirect_stdout(buf_status):
            rc2 = cli_main(["--db", str(self.db_path), "status"])
        self.assertEqual(rc2, 0)
        out_status = buf_status.getvalue()
        self.assertIn("[高优]", out_status)
        self.assertLess(out_status.index("结算接口改造"), out_status.index("普通任务"))

        skill_text = (
            Path(__file__).resolve().parent.parent
            / "plugin"
            / "skills"
            / "codex-router"
            / "SKILL.md"
        ).read_text(encoding="utf-8")
        for text in (
            ROUTER_BASE_INSTRUCTIONS,
            ROUTER_DEVELOPER_INSTRUCTIONS,
            ROUTER_WORKSPACE_AGENTS_MD,
            skill_text,
        ):
            self.assertIn("priorities_control", text)


if __name__ == "__main__":
    unittest.main()
