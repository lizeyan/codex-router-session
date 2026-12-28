"""测试 v1.9 高优项目跟进加速、行为消退消抖、会话级 TODO 主动扫描、卡片与 MCP/CLI 闭环。"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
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
from codex_router.config import (
    RouterConfig,
    default_todo_scan_effort,
    default_todo_scan_interval_seconds,
    default_todo_scan_model,
)
from codex_router.daemon import RouterDaemon
from codex_router.extractor import detect_anomalies
from codex_router.followup import evaluate_followup_reminders
from codex_router.mcp_server import RouterMcpServer
from codex_router.priority import (
    PriorityManager,
    _extract_recent_turn_snippets,
    evaluate_focus_fadeout,
    evaluate_session_todo_eligibility,
    filter_focus_sessions,
    match_session_to_focus,
    normalize_todo_fingerprint,
    recall_focus_candidates,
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

VISUALIZE_RENDER_SCRIPT = (
    Path.home()
    / ".codex/plugins/cache/openai-curated-remote/visualize/1.1.1/skills/visualize/scripts/render.py"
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
        fail_config_features: bool = False,
        evict_after_wait: bool = False,
        delay_turn_seconds: float = 0.0,
    ) -> None:
        self.is_connected = True
        self.listed_threads = list(listed_threads or [])
        self.thread_turns = dict(thread_turns or {})
        self.llm_outputs = list(llm_outputs if llm_outputs is not None else [])
        self.fail_output_schema = fail_output_schema
        self.fail_config_features = fail_config_features
        self.evict_after_wait = evict_after_wait
        self.delay_turn_seconds = delay_turn_seconds
        self.fallback_used = False
        self.config_fallback_used = False
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.llm_payloads: list[dict[str, Any]] = []
        self._ephemeral_seq = 0
        self._ephemeral_ids: set[str] = set()
        self._notifications: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def notification_watermark(self) -> int:
        return len(self._notifications)

    def notifications_since(self, watermark: int) -> list[dict[str, Any]]:
        return list(self._notifications[watermark:])

    def wait_for_notification(
        self, predicate: Any, timeout: float = 30.0, since_watermark: int = 0
    ) -> Any:
        for msg in self._notifications[since_watermark:]:
            if predicate(msg):
                if self.evict_after_wait:
                    # 模拟 14+ 活跃线程高频 delta 冲刷环形缓冲区，使 notifications_since 事后读不到 item/completed
                    self._notifications.clear()
                return msg
        return None

    def request(
        self, method: str, params: dict[str, Any], timeout: float = 10.0
    ) -> dict[str, Any]:
        with self._lock:
            self.calls.append((method, params))
        if method == "thread/list":
            return {"data": list(self.listed_threads)}
        if method == "thread/start":
            if self.fail_config_features and "config" in params:
                self.config_fallback_used = True
                raise RpcError(
                    "thread/start",
                    {"code": -32602, "message": "config.features unsupported"},
                )
            self._ephemeral_seq += 1
            tid = f"eph-todo-{self._ephemeral_seq:04d}"
            if params.get("ephemeral"):
                self._ephemeral_ids.add(tid)
            return {"thread": {"id": tid}}
        if method == "turn/start":
            if self.delay_turn_seconds > 0:
                time.sleep(self.delay_turn_seconds)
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
        self.assertEqual(SCHEMA_VERSION, "1.10")
        self.assertEqual(migrated.get_meta("schema_version"), "1.10")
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
            scope="project",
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
            name="支付核心", projects=["checkout-api"], scope="project", now_ts=t_base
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
            name="支付发布", projects=["checkout-api"], scope="project", now_ts=t_day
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
                        },
                        "readState": {"firstUnread": f"turn-done-{tid[:6]}"} if is_pri else {},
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
            name="支付升级", projects=["checkout-api"], scope="project", now_ts=t0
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
            name="支付升级", projects=["checkout-api"], scope="project", now_ts=t_now
        )
        _seed_session(
            self.store,
            thread_id="tid-managed-0001",
            name="支付接口主干改造",
            cwd="/workspace/checkout-api",
            status="idle",
            # 超过 30m 静默保护窗，属于可提炼新 TODO 的已沉淀会话
            last_activity_at=t_now - 3600,
            completed_at=t_now - 3600,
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
            # 会话推进后静默满 30m 再进入定时深扫，避免命中热会话保护窗
            now_ts=t_now + 7300 + 2100,
            exclude_thread_id="router-main-0001",
        )
        self.assertEqual(res2["created"], 0)
        self.assertEqual(res2["auto_done"], 1)
        self.assertEqual(self.store.get_priority_todo(t_regress["todo_id"])["state"], "done")
        self.assertEqual(self.store.get_priority_todo(t_cleanup["todo_id"])["state"], "dismissed")

        # 测试 LLM 失败 120s 冷却退避：新焦点首次扫描失败后，30s 内再跑 evaluate_cycle 不会反复打 LLM
        t_fail = t_now + 10000
        focus_fail = self.store.create_priority_focus(
            name="失败退避验证", projects=["checkout-api"], scope="project", now_ts=t_fail
        )
        fail_client = _FakeTodoAppClient(llm_outputs=[None, None])
        fail_mgr = PriorityManager(fail_client, self.store, self.config)
        fail_mgr.evaluate_cycle(
            now_ts=t_fail,
            exclude_thread_id="router-main-0001",
            allow_llm_scan=True,
        )
        calls_after_first = sum(1 for m, _ in fail_client.calls if m == "thread/start")
        self.assertEqual(calls_after_first, 1)
        fail_mgr.evaluate_cycle(
            now_ts=t_fail + 30,
            exclude_thread_id="router-main-0001",
            allow_llm_scan=True,
        )
        self.assertEqual(
            sum(1 for m, _ in fail_client.calls if m == "thread/start"),
            1,
        )
        fail_mgr.evaluate_cycle(
            now_ts=t_fail + 125,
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
            name="支付升级", projects=["checkout-api"], scope="project", now_ts=t_day
        )
        _seed_session(
            self.store,
            thread_id="tid-live-0001",
            name="支付回调优化",
            cwd="/workspace/checkout-api",
            status="idle",
            last_activity_at=t_day - 100,
            has_unread=True,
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
                "scope": "project",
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
            name="结算重构", projects=["checkout-api"], scope="project", now_ts=t_now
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

    # ---------- 9. v1.9.1 低频定时深度 TODO 扫描、30m 热会话保护窗、主模型与异步后台化 ----------

    def test_todo_scan_no_turn_trigger_6h_cadence_quiet_hours_and_config_overrides(self) -> None:
        """取消回合完成即刻触发，改为默认 6h 定时深扫且夜间 23:00–09:00 既不扫也不推，支持 CLI/环境变量配置。"""
        self.assertEqual(self.config.priority_todo_scan_interval_seconds, 6 * 3600)
        self.assertEqual(self.config.priority_todo_session_settle_seconds, 30 * 60)
        self.assertIsNone(self.config.priority_todo_scan_model)
        self.assertEqual(self.config.priority_todo_scan_effort, "medium")

        with mock.patch.dict(
            os.environ,
            {
                "CODEX_ROUTER_TODO_SCAN_MODEL": "custom/deep-model",
                "CODEX_ROUTER_TODO_SCAN_EFFORT": "high",
                "CODEX_ROUTER_TODO_SCAN_INTERVAL_HOURS": "4",
            },
            clear=False,
        ):
            self.assertEqual(default_todo_scan_model(), "custom/deep-model")
            self.assertEqual(default_todo_scan_effort(), "high")
            self.assertEqual(default_todo_scan_interval_seconds(), 4 * 3600)

        parser = build_parser()
        daemon_args = parser.parse_args(["daemon", "--priority-todo-scan-hours", "8"])
        self.assertEqual(daemon_args.priority_todo_scan_hours, 8.0)

        # 1) 夜间 01:30 新建高优关注项：夜间既不推也不扫（零 LLM 调用，initial_scan_done 维持 False）
        t_night = _ts(2026, 12, 22, 1, 30)
        focus = self.store.create_priority_focus(
            name="支付升级", projects=["checkout-api"], scope="project", now_ts=t_night
        )
        _seed_session(
            self.store,
            thread_id="tid-settled-0001",
            name="支付状态机改造",
            cwd="/workspace/checkout-api",
            status="idle",
            last_activity_at=t_night - 3600,
            completed_at=t_night - 3600,
            completed_turn_id="turn_1",
        )
        client = _FakeTodoAppClient(
            llm_outputs=[
                {"new_todos": [], "completed_todo_ids": []},
                {"new_todos": [], "completed_todo_ids": []},
            ]
        )
        mgr = PriorityManager(client, self.store, self.config)
        res_night = mgr.evaluate_cycle(
            now_ts=t_night,
            exclude_thread_id="router-main-0001",
            completed_thread_ids={"tid-settled-0001"},
        )
        self.assertEqual(res_night["scans_run"], 0)
        self.assertEqual(sum(1 for m, _ in client.calls if m == "thread/start"), 0)
        self.assertFalse(self.store.get_priority_focus(focus["focus_id"])["initial_scan_done"])

        # 2) 白天 09:30 完成初始深度扫描
        t_morning = _ts(2026, 12, 22, 9, 30)
        res_init = mgr.evaluate_cycle(
            now_ts=t_morning,
            exclude_thread_id="router-main-0001",
        )
        self.assertEqual(res_init["scans_run"], 1)
        self.assertEqual(sum(1 for m, _ in client.calls if m == "thread/start"), 1)

        # 3) 10:30 会话推进新回合且传入 completed_thread_ids：绝不因回合完成即刻触发扫描（未满 6h）
        t_turn2 = _ts(2026, 12, 22, 10, 30)
        _seed_session(
            self.store,
            thread_id="tid-settled-0001",
            name="支付状态机改造",
            cwd="/workspace/checkout-api",
            status="idle",
            last_activity_at=t_turn2,
            completed_at=t_turn2,
            completed_turn_id="turn_2",
        )
        res_after_turn = mgr.evaluate_cycle(
            now_ts=t_turn2 + 2400,  # 即使已超过 30m 保护窗，但距上次扫描仅 ~1.7h < 6h
            exclude_thread_id="router-main-0001",
            completed_thread_ids={"tid-settled-0001"},
        )
        self.assertEqual(res_after_turn["scans_run"], 0)
        self.assertEqual(sum(1 for m, _ in client.calls if m == "thread/start"), 1)

        # 4) 15:35（满 6h 且白天非静默期）：定时深度扫描自动触发
        t_due = _ts(2026, 12, 22, 15, 35)
        res_due = mgr.evaluate_cycle(
            now_ts=t_due,
            exclude_thread_id="router-main-0001",
        )
        self.assertEqual(res_due["scans_run"], 1)
        self.assertEqual(sum(1 for m, _ in client.calls if m == "thread/start"), 2)

        # 5) 23:40 再次满 6h 且有新变化但落入夜间静默窗：不扫描
        t_late = _ts(2026, 12, 22, 23, 40)
        _seed_session(
            self.store,
            thread_id="tid-settled-0001",
            name="支付状态机改造",
            cwd="/workspace/checkout-api",
            status="idle",
            last_activity_at=t_late - 3600,
            completed_at=t_late - 3600,
            completed_turn_id="turn_3",
        )
        res_late = mgr.evaluate_cycle(
            now_ts=t_late,
            exclude_thread_id="router-main-0001",
        )
        self.assertEqual(res_late["scans_run"], 0)
        self.assertEqual(sum(1 for m, _ in client.calls if m == "thread/start"), 2)

    def test_todo_scan_30m_hot_session_protection_cursor_preservation_and_manual_override(self) -> None:
        """active 或刚完成 <30m 热会话不得产出新 TODO（后端硬拦截）、可协助旧 TODO 销项、保留游标待沉淀后补扫，且手动 scan_now 不受限。"""
        t0 = _ts(2026, 12, 22, 10, 0)
        focus = self.store.create_priority_focus(
            name="热会话保护验证", projects=["checkout-api"], scope="project", now_ts=t0
        )
        # 仅有一个刚完成 5 分钟的热会话 + 无旧 TODO -> 自动扫描零 LLM 跳过（hot_only），且不推进其游标
        _seed_session(
            self.store,
            thread_id="tid-hot-recent-0001",
            name="刚结束的热会话",
            cwd="/workspace/checkout-api",
            status="idle",
            last_activity_at=t0 - 5 * 60,
            completed_at=t0 - 5 * 60,
            completed_turn_id="turn_hot_1",
        )
        elig_hot = evaluate_session_todo_eligibility(
            self.store.get_session("tid-hot-recent-0001"),
            now_ts=t0,
            settle_seconds=1800,
            force=False,
        )
        self.assertFalse(elig_hot["eligible_for_new_todos"])
        self.assertEqual(elig_hot["hot_reason"], "recently_finished_25m_left")

        client = _FakeTodoAppClient(llm_outputs=[])
        mgr = PriorityManager(client, self.store, self.config)
        res_hot_only = mgr.scan_focus_todos(focus, now_ts=t0, force=False)
        self.assertEqual(res_hot_only["skipped"], "hot_only")
        self.assertEqual(res_hot_only["eligible_sessions"], 0)
        self.assertEqual(res_hot_only["hot_sessions"], 1)
        self.assertEqual(sum(1 for m, _ in client.calls if m == "thread/start"), 0)
        saved_after_hot = self.store.get_priority_focus(focus["focus_id"])
        self.assertTrue(saved_after_hot["initial_scan_done"])
        self.assertNotIn("tid-hot-recent-0001", saved_after_hot["scan_cursors"])

        # 引入一个已沉淀 2h 的会话、一个 active 运行中会话，以及一条待销项的旧 TODO
        _seed_session(
            self.store,
            thread_id="tid-settled-0002",
            name="已沉淀会话",
            cwd="/workspace/checkout-api",
            status="idle",
            last_activity_at=t0 - 2 * 3600,
            completed_at=t0 - 2 * 3600,
            completed_turn_id="turn_s1",
        )
        _seed_session(
            self.store,
            thread_id="tid-active-0003",
            name="运行中会话",
            cwd="/workspace/checkout-api",
            status="active",
            last_activity_at=t0 - 30,
        )
        old_todo = self.store.create_priority_todo(
            focus_id=focus["focus_id"],
            source_thread_id="tid-settled-0002",
            related_thread_ids=["tid-settled-0002"],
            title="补齐旧告警单测",
            action_prompt="补单测",
            evidence="旧遗留",
            fingerprint=normalize_todo_fingerprint(focus["focus_id"], "补齐旧告警单测"),
            now_ts=t0 - 3600,
        )
        # 模拟模型“不听话”同时返回了来自热会话、active 会话与已沉淀会话的 TODO，并借助热会话销项 old_todo
        client.llm_outputs = [
            {
                "new_todos": [
                    {
                        "title": "来自刚结束热会话的越权待办",
                        "action_prompt": "应被后端硬拦截",
                        "evidence": "热会话",
                        "source_thread_id": "tid-hot-recent-0001",
                        "related_thread_ids": ["tid-hot-recent-0001"],
                    },
                    {
                        "title": "来自运行中会话的越权待办",
                        "action_prompt": "应被后端硬拦截",
                        "evidence": "运行中",
                        "source_thread_id": "tid-active-0003",
                        "related_thread_ids": ["tid-active-0003"],
                    },
                    {
                        "title": "已沉淀会话的合规待办",
                        "action_prompt": "核查历史接口幂等键并补压测",
                        "evidence": "已沉淀 2 小时未处理",
                        "source_thread_id": "tid-settled-0002",
                        "related_thread_ids": ["tid-settled-0002", "tid-hot-recent-0001"],
                    },
                ],
                "completed_todo_ids": [old_todo["todo_id"]],
            }
        ]
        res_mix = mgr.scan_focus_todos(
            self.store.get_priority_focus(focus["focus_id"]),
            now_ts=t0 + 60,
            force=False,
        )
        self.assertIsNone(res_mix["skipped"])
        self.assertEqual(res_mix["eligible_sessions"], 1)
        self.assertEqual(res_mix["hot_sessions"], 2)
        self.assertEqual(res_mix["created"], 1)
        self.assertEqual(res_mix["auto_done"], 1)
        self.assertEqual(self.store.get_priority_todo(old_todo["todo_id"])["state"], "done")
        proposed = self.store.list_priority_todos(focus_id=focus["focus_id"], states=["proposed"])
        self.assertEqual([t["title"] for t in proposed], ["已沉淀会话的合规待办"])
        # 检查传给 LLM 的上下文中清晰标注了 eligible_for_new_todos 与 hot_reason
        ctx_by_id = {c["thread_id"]: c for c in client.llm_payloads[-1]["sessions"]}
        self.assertTrue(ctx_by_id["tid-settled-0002"]["eligible_for_new_todos"])
        self.assertFalse(ctx_by_id["tid-hot-recent-0001"]["eligible_for_new_todos"])
        self.assertEqual(ctx_by_id["tid-active-0003"]["hot_reason"], "active_running")
        # 仅推进已沉淀会话游标；两个热会话未入 cursors
        cursors_mix = self.store.get_priority_focus(focus["focus_id"])["scan_cursors"]
        self.assertIn("tid-settled-0002", cursors_mix)
        self.assertNotIn("tid-hot-recent-0001", cursors_mix)
        self.assertNotIn("tid-active-0003", cursors_mix)

        # 6 小时后 tid-hot-recent-0001 早已沉淀，evaluate_cycle 因游标未推进会自动纳入下一轮定时深扫
        t_6h = t0 + 6 * 3600 + 120
        client.llm_outputs = [
            {
                "new_todos": [
                    {
                        "title": "沉淀后补扫出的遗留项",
                        "action_prompt": "完成收尾校验",
                        "evidence": "静默 6 小时仍未推进",
                        "source_thread_id": "tid-hot-recent-0001",
                        "related_thread_ids": ["tid-hot-recent-0001"],
                    }
                ],
                "completed_todo_ids": [],
            }
        ]
        res_6h = mgr.evaluate_cycle(now_ts=t_6h, exclude_thread_id="router-main-0001")
        self.assertEqual(res_6h["scans_run"], 1)
        self.assertEqual(res_6h["todos_created"], 1)
        self.assertIn(
            "tid-hot-recent-0001",
            self.store.get_priority_focus(focus["focus_id"])["scan_cursors"],
        )

        # 手动 scan_now（force=True）绕过 30m 保护窗：刚结束 2 分钟的会话也能立即提炼待办
        _seed_session(
            self.store,
            thread_id="tid-manual-fresh-0004",
            name="刚跑完但用户手动要求扫",
            cwd="/workspace/checkout-api",
            status="idle",
            last_activity_at=t_6h + 60,
            completed_at=t_6h + 60,
            completed_turn_id="turn_f1",
        )
        client.llm_outputs = [
            {
                "new_todos": [
                    {
                        "title": "手动深扫即时发现的待办",
                        "action_prompt": "立即执行手动深扫待办",
                        "evidence": "手动触发 scan_now",
                        "source_thread_id": "tid-manual-fresh-0004",
                        "related_thread_ids": ["tid-manual-fresh-0004"],
                    }
                ],
                "completed_todo_ids": [],
            }
        ]
        res_manual = mgr.scan_focus_todos(
            self.store.get_priority_focus(focus["focus_id"]),
            now_ts=t_6h + 180,
            force=True,
        )
        self.assertEqual(res_manual["created"], 1)

    def test_todo_scan_deep_context_primary_model_isolation_and_async_background_worker(self) -> None:
        """验证首轮目标 + 最近 10 轮深度提取、主模型继承/特征裁剪/环形缓冲抗冲刷与后台异步非阻塞扫描。"""
        # 1) 14 轮长会话深度提取：保留首轮 initial_goal_turn、最近 10 轮（5..14）、800/2500 字上限与跨全会话计划项
        long_turns: list[dict[str, Any]] = []
        for idx in range(1, 15):
            items: list[dict[str, Any]] = [
                {
                    "type": "userMessage",
                    "content": [{"type": "text", "text": f"第{idx}轮诉求：" + ("U" * 950)}],
                },
                {
                    "type": "agentMessage",
                    "text": f"第{idx}轮中间分析：定位了关键链路",
                },
                {
                    "type": "agentMessage",
                    "text": f"第{idx}轮最终结论：" + ("A" * 2400),
                },
            ]
            if idx == 2:
                items.append(
                    {
                        "type": "plan",
                        "steps": [
                            {"status": "completed", "step": "早期计划步骤1"},
                            {"status": "pending", "step": "早期遗留步骤2"},
                        ],
                    }
                )
            long_turns.append({"id": f"turn-long-{idx:02d}", "status": "completed", "items": items})

        snips = _extract_recent_turn_snippets({"turns": long_turns}, max_turns=10)
        self.assertEqual(snips["total_turns"], 14)
        self.assertEqual(snips["latest_turn_id"], "turn-long-14")
        self.assertIsNotNone(snips["initial_goal_turn"])
        self.assertEqual(snips["initial_goal_turn"]["turn_index"], 1)
        self.assertEqual(len(snips["recent_turns"]), 10)
        self.assertEqual(snips["recent_turns"][0]["turn_index"], 5)
        self.assertEqual(snips["recent_turns"][-1]["turn_index"], 14)
        self.assertLessEqual(len(snips["recent_turns"][-1]["user"]), 800)
        self.assertLessEqual(len(snips["recent_turns"][-1]["agent_conclusion"]), 2500)
        self.assertGreater(len(snips["recent_turns"][-1]["agent_conclusion"]), 1800)
        self.assertIn("[pending] 早期遗留步骤2", snips["plan_items"])

        # 2) ephemeral 线程隔离：默认省略 model（继承主模型）、cwd=/tmp、裁剪 features（含失败降级）、medium、抗环形缓冲冲刷
        t0 = _ts(2026, 12, 22, 14, 0)
        focus = self.store.create_priority_focus(
            name="异步深扫验证", projects=["checkout-api"], scope="project", now_ts=t0
        )
        _seed_session(
            self.store,
            thread_id="tid-deep-0001",
            name="深度上下文会话",
            cwd="/workspace/checkout-api",
            status="idle",
            last_activity_at=t0 - 3600,
            completed_at=t0 - 3600,
            completed_turn_id="turn-long-14",
        )
        iso_client = _FakeTodoAppClient(
            thread_turns={"tid-deep-0001": long_turns},
            llm_outputs=[
                {
                    "new_todos": [
                        {
                            "title": "补齐早期计划遗留步骤2",
                            "action_prompt": "完成早期计划步骤2的回归验收",
                            "evidence": "第2轮计划中仍处于 pending",
                            "source_thread_id": "tid-deep-0001",
                            "related_thread_ids": ["tid-deep-0001"],
                        }
                    ],
                    "completed_todo_ids": [],
                }
            ],
            fail_config_features=True,
            evict_after_wait=True,
            delay_turn_seconds=0.15,
        )
        woken = threading.Event()
        async_mgr = PriorityManager(
            iso_client,
            self.store,
            self.config,
            on_scan_complete=woken.set,
        )

        # 3) 后台异步非阻塞 + 并发去重：立即返回且二次触发不重复启动同一 focus
        t_start = time.perf_counter()
        res_bg1 = async_mgr.evaluate_cycle(
            now_ts=t0,
            exclude_thread_id="router-main-0001",
            async_scan=True,
        )
        elapsed_bg = time.perf_counter() - t_start
        self.assertLess(elapsed_bg, 0.12)
        self.assertEqual(res_bg1["scans_started_bg"], 1)
        self.assertEqual(res_bg1["scans_run"], 0)

        # 后台线程正在跑时再来一轮对账 -> 去重不重复拉起
        res_bg2 = async_mgr.evaluate_cycle(
            now_ts=t0 + 1,
            exclude_thread_id="router-main-0001",
            async_scan=True,
        )
        self.assertEqual(res_bg2["scans_started_bg"], 0)

        self.assertTrue(async_mgr.wait_background_scans(timeout=5.0))
        self.assertTrue(woken.is_set())
        self.assertTrue(iso_client.config_fallback_used)

        # 校验 thread/start 省略 model、cwd=/tmp，turn/start 使用 medium，且结果已落盘入队推送
        start_calls = [p for m, p in iso_client.calls if m == "thread/start"]
        self.assertEqual(len(start_calls), 2)  # 第1次带 config.features 失败，第2次降级成功
        self.assertNotIn("model", start_calls[0])
        self.assertEqual(start_calls[0]["cwd"], tempfile.gettempdir())
        self.assertFalse(start_calls[0]["config"]["features"]["shell_tool"])
        turn_calls = [p for m, p in iso_client.calls if m == "turn/start"]
        self.assertEqual(turn_calls[0]["effort"], "medium")

        todos = self.store.list_priority_todos(focus_id=focus["focus_id"])
        self.assertEqual(len(todos), 1)
        self.assertEqual(todos[0]["title"], "补齐早期计划遗留步骤2")
        pending_events = self.store.list_pending_events_for_push(limit=10)
        self.assertTrue(any(ev["event_type"] == "priority_todo" for ev in pending_events))

        # 4) 显式覆写 priority_todo_scan_model 时应透传 model 字段
        self.config.priority_todo_scan_model = "override/custom-model"
        override_client = _FakeTodoAppClient(
            llm_outputs=[{"new_todos": [], "completed_todo_ids": []}]
        )
        override_mgr = PriorityManager(override_client, self.store, self.config)
        override_mgr.scan_focus_todos(
            self.store.get_priority_focus(focus["focus_id"]),
            now_ts=t0 + 500,
            force=True,
        )
        ov_start = [p for m, p in override_client.calls if m == "thread/start"][0]
        self.assertEqual(ov_start["model"], "override/custom-model")

    # ---------- 10. v1.10 两阶段语义高优匹配（人裁层 + 四路宽召回 + 批量精判 + 指纹缓存） ----------

    def test_v19_to_v110_migration_adds_scope_and_match_cache(self) -> None:
        """旧版 v1.9 数据库迁移至 v1.10 应自动补齐 scope='topic' 列与 priority_match_cache 表且无损保留旧数据。"""
        legacy_db = self.tmp_root / "legacy_v19.sqlite"
        RouterStore(legacy_db)
        with sqlite3.connect(legacy_db) as conn:
            conn.execute("DROP TABLE priority_match_cache")
            conn.execute("DROP TABLE priority_focuses")
            conn.execute(
                """
                CREATE TABLE priority_focuses (
                    focus_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    projects_json TEXT NOT NULL DEFAULT '[]',
                    keywords_json TEXT NOT NULL DEFAULT '[]',
                    pinned_thread_ids_json TEXT NOT NULL DEFAULT '[]',
                    excluded_thread_ids_json TEXT NOT NULL DEFAULT '[]',
                    state TEXT NOT NULL DEFAULT 'active',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    last_user_engagement_at INTEGER NOT NULL,
                    fadeout_candidate_since INTEGER,
                    fadeout_prompted_at INTEGER,
                    fadeout_cooldown_until INTEGER,
                    initial_scan_done INTEGER NOT NULL DEFAULT 0,
                    last_todo_scan_at INTEGER,
                    scan_cursors_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            conn.execute(
                """
                INSERT INTO priority_focuses (
                    focus_id, name, description, projects_json, keywords_json,
                    pinned_thread_ids_json, excluded_thread_ids_json, state,
                    created_at, updated_at, last_user_engagement_at
                ) VALUES (
                    'pri_legacy0001', '记忆系统优化', '仅聚焦文档学习与召回优化',
                    '["api-server"]', '["记忆"]', '["tid-pin-1"]', '[]',
                    'active', 1766400000, 1766400000, 1766400000
                )
                """
            )
            conn.execute("UPDATE router_meta SET value = '1.9' WHERE key = 'schema_version'")

        migrated = RouterStore(legacy_db)
        self.assertEqual(migrated.get_meta("schema_version"), "1.10")
        row = migrated.get_priority_focus("pri_legacy0001")
        self.assertIsNotNone(row)
        self.assertEqual(row["scope"], "topic")
        self.assertEqual(row["pinned_thread_ids"], ["tid-pin-1"])

        migrated.upsert_priority_match_cache(
            "pri_legacy0001",
            [
                {
                    "thread_id": "tid-cand-1",
                    "verdict": True,
                    "confidence": "high",
                    "reason": "核查记忆文档学习效果",
                    "input_fingerprint": "fp_abc123",
                }
            ],
            now_ts=1766400100,
        )
        cache = migrated.get_priority_match_cache(focus_id="pri_legacy0001")
        entry = cache[("pri_legacy0001", "tid-cand-1")]
        self.assertTrue(entry["verdict"])
        self.assertEqual(entry["confidence"], "high")
        self.assertEqual(entry["reason"], "核查记忆文档学习效果")
        migrated.clear_priority_match_cache(focus_id="pri_legacy0001")
        self.assertEqual(migrated.get_priority_match_cache(focus_id="pri_legacy0001"), {})

    def test_human_decision_layer_hold_done_raw_cwd_and_zero_or_fallback(self) -> None:
        """验证人裁层优先级、HOLD/已完成过滤、raw_cwd 不参与关键词匹配以及 topic 读路径绝不降级 OR。"""
        t0 = _ts(2026, 12, 23, 10, 0)
        focus_topic = self.store.create_priority_focus(
            name="支付限流专项",
            description="仅关注支付核心接口限流与降级改造",
            projects=["checkout-api"],
            keywords=["checkout"],
            pinned_thread_ids=["tid-pin-hold", "tid-both-excl"],
            excluded_thread_ids=["tid-both-excl", "tid-excl-cached"],
            now_ts=t0,
        )
        self.assertEqual(focus_topic["scope"], "topic")

        focus_proj = self.store.create_priority_focus(
            name="整仓关键词测试",
            projects=[],
            keywords=["checkout"],
            pinned_thread_ids=["tid-pin-hold"],
            scope="project",
            now_ts=t0,
        )

        # 仅 cwd 路径包含 checkout，但标题/摘要/分支全不含 checkout -> 不得触发关键词命中
        s_raw_cwd_only = {
            "thread_id": "tid-raw-cwd",
            "name": "静态文案调整",
            "display_title": "静态文案调整",
            "cwd": "/workspace/worktrees/checkout-demo/docs-site",
            "git_branch": "main",
            "status": "idle",
            "summary": {"mission": "修正文档错别字", "progress_short": "已完成校对"},
            "followup": {"status": "awaiting_user"},
        }
        self.assertIsNone(match_session_to_focus(s_raw_cwd_only, focus_proj))

        # topic 模式下未写缓存的同项目/同关键词会话：读路径零 LLM 且绝不回退 OR
        s_uncached = {
            "thread_id": "tid-uncached",
            "name": "支付接口 checkout 限流方案",
            "display_title": "支付接口 checkout 限流方案",
            "cwd": "/workspace/checkout-api",
            "status": "idle",
            "summary": {"mission": "设计支付限流策略"},
            "followup": {"status": "awaiting_user"},
        }
        self.assertIsNone(match_session_to_focus(s_uncached, focus_topic, match_cache={}))
        self.assertEqual(
            resolve_session_priorities([s_uncached], [focus_topic], match_cache={}), {}
        )

        # 写缓存 verdict=True 后可立即 O(1) 命中；但 excluded 优先级最高
        cache = {
            (focus_topic["focus_id"], "tid-uncached"): {
                "verdict": True,
                "confidence": "high",
                "reason": "直接属于支付限流改造",
            },
            (focus_topic["focus_id"], "tid-excl-cached"): {
                "verdict": True,
                "confidence": "high",
                "reason": "曾经命中但已人工排除",
            },
            (focus_topic["focus_id"], "tid-hold-idle"): {
                "verdict": True,
                "confidence": "high",
                "reason": "已归档暂停的旧会话",
            },
            (focus_topic["focus_id"], "tid-done-active"): {
                "verdict": True,
                "confidence": "high",
                "reason": "标了完成但正在活跃续跑",
            },
        }
        self.assertEqual(
            match_session_to_focus(s_uncached, focus_topic, match_cache=cache),
            "直接属于支付限流改造",
        )
        self.assertIsNone(
            match_session_to_focus(
                {"thread_id": "tid-both-excl", "name": "支付限流", "status": "idle"},
                focus_topic,
                match_cache=cache,
            )
        )
        self.assertIsNone(
            match_session_to_focus(
                {"thread_id": "tid-excl-cached", "name": "支付限流", "status": "idle"},
                focus_topic,
                match_cache=cache,
            )
        )

        # HOLD/已完成过滤：非 active 且未 pinned 一律滤掉；pinned 或 active 均放行
        s_pin_hold = {
            "thread_id": "tid-pin-hold",
            "name": "【HOLD】人工强绑的暂停会话",
            "display_title": "【HOLD】人工强绑的暂停会话",
            "status": "idle",
            "followup": {"status": "on_hold"},
        }
        self.assertEqual(
            match_session_to_focus(s_pin_hold, focus_topic, match_cache=cache), "pinned"
        )
        s_hold_idle = {
            "thread_id": "tid-hold-idle",
            "name": "【已完成】旧限流评估",
            "display_title": "【已完成】旧限流评估",
            "status": "idle",
            "followup": {"status": "completed"},
        }
        self.assertIsNone(
            match_session_to_focus(s_hold_idle, focus_topic, match_cache=cache)
        )
        s_done_active = {
            "thread_id": "tid-done-active",
            "name": "【HOLD】重启排查的活跃会话",
            "display_title": "【HOLD】重启排查的活跃会话",
            "status": "active",
            "followup": {"status": "on_hold"},
        }
        self.assertEqual(
            match_session_to_focus(s_done_active, focus_topic, match_cache=cache),
            "标了完成但正在活跃续跑",
        )

    def test_four_way_wide_recall_and_fork_non_inheritance(self) -> None:
        """验证四路宽召回（项目+锚点同仓、关键词不含raw_cwd、派生谱系、72h兜底）及 fork 不自动继承高优。"""
        t0 = _ts(2026, 12, 23, 14, 0)
        focus = self.store.create_priority_focus(
            name="流程记忆批量学习",
            description="评估线上批量文档学习与流程召回效果",
            projects=["agent-core"],
            keywords=["批量学习"],
            pinned_thread_ids=["tid-anchor-pin"],
            excluded_thread_ids=["tid-excl-skip"],
            now_ts=t0,
        )
        # 锚点会话位于 memory-engine 仓库（未显式写在 focus.projects 中）
        _seed_session(
            self.store,
            thread_id="tid-anchor-pin",
            name="记忆核心评估",
            cwd="/workspace/memory-engine",
            status="idle",
            last_activity_at=t0 - 10 * 86400,
            completed_at=t0 - 10 * 86400,
            completed_turn_id="t_anc",
            mission="评估流程记忆在线上数据集的批量学习效果",
        )
        # 路 1（锚点同仓）：位于 memory-engine 但超过 72h 且标题无关键词 -> 应由锚点同仓召回
        _seed_session(
            self.store,
            thread_id="tid-same-pin-repo",
            name="快照文档抽样分析",
            cwd="/workspace/memory-engine",
            status="idle",
            last_activity_at=t0 - 5 * 86400,
            completed_at=t0 - 5 * 86400,
            completed_turn_id="t_r1",
            mission="核查 19 条快照的文档型产出质量",
        )
        # 路 2（关键词）：位于其他目录但摘要含“批量学习”
        _seed_session(
            self.store,
            thread_id="tid-kw-recall",
            name="离线评估脚本",
            cwd="/workspace/eval-tools",
            status="idle",
            last_activity_at=t0 - 6 * 86400,
            completed_at=t0 - 6 * 86400,
            completed_turn_id="t_r2",
            mission="统计批量学习指标波动",
        )
        # 路 3a（dispatch_audit fork 派生）与 路 3b（referenced_thread_ids 跨会话引用）
        _seed_session(
            self.store,
            thread_id="tid-forked-offtopic",
            name="顺手修下本地测试环境",
            cwd="/workspace/misc-repo",
            status="idle",
            last_activity_at=t0 - 5 * 86400,
            completed_at=t0 - 5 * 86400,
            completed_turn_id="t_r3a",
            mission="修复本地 Kind 测试集群权限配置",
        )
        self.store.record_dispatch_audit(
            target_thread_id="tid-anchor-pin",
            strategy="fork_worktree",
            confirmation_mode="card",
            result_thread_id="tid-forked-offtopic",
            status="sent",
            detail={"referenced_thread_ids": []},
        )
        _seed_session(
            self.store,
            thread_id="tid-ref-summary",
            name="跨线效果总汇报",
            cwd="/workspace/reports",
            status="idle",
            last_activity_at=t0 - 5 * 86400,
            completed_at=t0 - 5 * 86400,
            completed_turn_id="t_r3b",
            mission="汇总各评估线产出与遗留风险",
        )
        self.store.record_dispatch_audit(
            target_thread_id="new_session",
            strategy="create_new",
            confirmation_mode="card",
            result_thread_id="tid-ref-summary",
            status="sent",
            detail={"referenced_thread_ids": ["tid-anchor-pin"]},
        )
        # 路 4（72h 近期活跃兜底）：完全不同仓库且无关键词，但 12h 前活跃
        _seed_session(
            self.store,
            thread_id="tid-recent-72h",
            name="线上日志抽查",
            cwd="/workspace/ops-scripts",
            status="idle",
            last_activity_at=t0 - 12 * 3600,
            completed_at=t0 - 12 * 3600,
            completed_turn_id="t_r4",
            mission="排查线上数据管道延迟",
        )
        # 噪音：超过 72h、无关目录、仅 raw_cwd 含关键词、已排除或已完结 -> 均不应召回
        _seed_session(
            self.store,
            thread_id="tid-old-unrelated",
            name="古老前端样式",
            cwd="/workspace/批量学习-unrelated/web",
            status="idle",
            last_activity_at=t0 - 10 * 86400,
            completed_at=t0 - 10 * 86400,
            completed_turn_id="t_old",
            mission="修改按钮颜色",
        )
        _seed_session(
            self.store,
            thread_id="tid-excl-skip",
            name="批量学习排除项",
            cwd="/workspace/agent-core",
            status="idle",
            last_activity_at=t0 - 600,
            completed_at=t0 - 600,
            completed_turn_id="t_ex",
            mission="已被人工排除",
        )
        _seed_session(
            self.store,
            thread_id="tid-hold-skip",
            name="【HOLD】已暂停的批量学习调研",
            cwd="/workspace/agent-core",
            status="idle",
            last_activity_at=t0 - 600,
            completed_at=t0 - 600,
            completed_turn_id="t_hd",
            followup_status="on_hold",
            mission="暂停中的旧任务",
        )

        all_sessions = self.store.list_top_level_sessions(scope="all", now_ts=t0)
        dispatches = self.store.list_recent_dispatches(since_ts=t0 - 14 * 86400, limit=50)
        recalled = recall_focus_candidates(
            focus,
            all_sessions,
            recent_dispatches=dispatches,
            match_cache={},
            now_ts=t0,
        )
        recalled_map = {item["session"]["thread_id"]: item["recall_signals"] for item in recalled}

        self.assertIn("tid-same-pin-repo", recalled_map)
        self.assertIn("tid-kw-recall", recalled_map)
        self.assertIn("tid-forked-offtopic", recalled_map)
        self.assertIn("lineage_fork", recalled_map["tid-forked-offtopic"])
        self.assertIn("tid-ref-summary", recalled_map)
        self.assertIn("lineage_ref", recalled_map["tid-ref-summary"])
        self.assertIn("tid-recent-72h", recalled_map)
        self.assertNotIn("tid-anchor-pin", recalled_map)  # 已 pinned 无需再送模型
        self.assertNotIn("tid-excl-skip", recalled_map)
        self.assertNotIn("tid-hold-skip", recalled_map)
        self.assertNotIn("tid-old-unrelated", recalled_map)

        # fork 出的偏题会话在 topic 模式下绝不自动继承高优，且送入模型时携带 lineage_fork 警告标签
        self.assertIsNone(
            match_session_to_focus(
                self.store.get_session("tid-forked-offtopic"), focus, match_cache={}
            )
        )
        client = _FakeTodoAppClient(
            llm_outputs=[
                {
                    "judgments": [
                        {
                            "thread_id": "tid-same-pin-repo",
                            "belongs": True,
                            "confidence": "high",
                            "reason": "快照文档产出评估",
                        },
                        {
                            "thread_id": "tid-forked-offtopic",
                            "belongs": False,
                            "confidence": "high",
                            "reason": "分叉后仅修本地测试环境",
                        },
                    ]
                }
            ]
        )
        mgr = PriorityManager(client, self.store, self.config)
        res = mgr.judge_focus_matches(focus, now_ts=t0)
        self.assertEqual(res["judged_count"], 2)
        self.assertEqual(len(client.llm_payloads), 1)
        sent_cands = {c["thread_id"]: c for c in client.llm_payloads[0]["candidates"]}
        self.assertEqual(len(sent_cands), 5)
        self.assertIn("lineage_fork", sent_cands["tid-forked-offtopic"]["recall_signals"])
        # 校验 dev instructions 含显式 fork 不继承提醒
        start_params = [p for m, p in client.calls if m == "thread/start"][0]
        self.assertIn("lineage_fork", start_params["developerInstructions"])

        matched_after = filter_focus_sessions(all_sessions, focus, store=self.store)
        matched_ids = {s["thread_id"] for s in matched_after}
        self.assertIn("tid-anchor-pin", matched_ids)
        self.assertIn("tid-same-pin-repo", matched_ids)
        self.assertNotIn("tid-forked-offtopic", matched_ids)

    def test_semantic_match_unready_fingerprint_cache_confidence_and_error_isolation(self) -> None:
        """验证新建未就绪会话不提前判负、指纹命中免调 LLM、锚点/摘要变更失效、low 置信度拒判及失败保留旧缓存。"""
        t0 = _ts(2026, 12, 23, 15, 0)
        focus = self.store.create_priority_focus(
            name="文档记忆优化",
            description="仅聚焦文档型记忆学习与召回率提升",
            projects=["api-server"],
            now_ts=t0,
        )
        # 1) 刚建好、尚无摘要也无 completed_turn_id 的新会话 -> 保持 pending_unready_ids，不调 LLM 也不写缓存
        _seed_session(
            self.store,
            thread_id="tid-brand-new",
            name="新会话",
            cwd="/workspace/api-server",
            status="active",
            last_activity_at=t0 - 10,
        )
        # 2) 已就绪的两个同仓会话：一个真相关，一个低置信度，一个同仓无关
        _seed_session(
            self.store,
            thread_id="tid-real-hit",
            name="评估文档记忆批量学习效果",
            cwd="/workspace/api-server",
            status="idle",
            last_activity_at=t0 - 600,
            completed_at=t0 - 600,
            completed_turn_id="turn_h1",
            mission="评估线上文档型记忆批量学习质量与召回率",
            progress_short="已完成 19 条样本抽检",
        )
        _seed_session(
            self.store,
            thread_id="tid-low-conf",
            name="边缘日志统计",
            cwd="/workspace/api-server",
            status="idle",
            last_activity_at=t0 - 700,
            completed_at=t0 - 700,
            completed_turn_id="turn_l1",
            mission="统计接口耗时分布",
        )
        _seed_session(
            self.store,
            thread_id="tid-same-repo-noise",
            name="Kind 本地集群修复",
            cwd="/workspace/api-server",
            status="idle",
            last_activity_at=t0 - 800,
            completed_at=t0 - 800,
            completed_turn_id="turn_n1",
            mission="解决本地 Kind 集群启动报错",
        )

        client = _FakeTodoAppClient(
            llm_outputs=[
                {
                    "judgments": [
                        {
                            "thread_id": "tid-real-hit",
                            "belongs": True,
                            "confidence": "high",
                            "reason": "直接评估文档记忆批量学习",
                        },
                        {
                            "thread_id": "tid-low-conf",
                            "belongs": True,
                            "confidence": "low",
                            "reason": "不确定是否相关",
                        },
                        {
                            "thread_id": "tid-same-repo-noise",
                            "belongs": False,
                            "confidence": "high",
                            "reason": "仅处理同仓本地环境问题",
                        },
                    ]
                },
                # 第二次（摘要更新后重判）返回的新结论
                {
                    "judgments": [
                        {
                            "thread_id": "tid-same-repo-noise",
                            "belongs": False,
                            "confidence": "high",
                            "reason": "仍属测试集群配置",
                        }
                    ]
                },
                # 第三次（锚点变更后失败模拟）-> None
                None,
            ]
        )
        mgr = PriorityManager(client, self.store, self.config)
        r1 = mgr.judge_focus_matches(focus, now_ts=t0)
        self.assertEqual(r1["pending_unready_ids"], ["tid-brand-new"])
        self.assertEqual(r1["judged_count"], 3)
        self.assertEqual(r1["matched_count"], 1)
        self.assertEqual(sum(1 for m, _ in client.calls if m == "turn/start"), 1)

        cache1 = self.store.get_priority_match_cache(focus_id=focus["focus_id"])
        self.assertNotIn((focus["focus_id"], "tid-brand-new"), cache1)
        self.assertTrue(cache1[(focus["focus_id"], "tid-real-hit")]["verdict"])
        # confidence == low 必须强制拒判为 False
        self.assertFalse(cache1[(focus["focus_id"], "tid-low-conf")]["verdict"])
        self.assertFalse(cache1[(focus["focus_id"], "tid-same-repo-noise")]["verdict"])

        # 再次调用且无任何变化 -> 100% 命中指纹缓存，零 LLM 调用
        r2 = mgr.judge_focus_matches(focus, now_ts=t0 + 60)
        self.assertEqual(r2["judged_count"], 0)
        self.assertEqual(sum(1 for m, _ in client.calls if m == "turn/start"), 1)

        # 仅更新 tid-same-repo-noise 的摘要 -> 只重判这一条，不重判另外两条
        self.store.save_session_summary(
            "tid-same-repo-noise",
            mission="继续排查 Kind 网络插件异常",
            progress_short="已定位 CNI 配置错误",
            progress_detail="",
            blocker_or_risk="",
            next_step="",
            glossary={},
        )
        r3 = mgr.judge_focus_matches(focus, now_ts=t0 + 120)
        self.assertEqual(r3["judged_count"], 1)
        self.assertEqual(sum(1 for m, _ in client.calls if m == "turn/start"), 2)
        self.assertEqual(
            [c["thread_id"] for c in client.llm_payloads[-1]["candidates"]],
            ["tid-same-repo-noise"],
        )

        # 变更 focus 负锚点（excluded_thread_ids）并模拟 LLM 失败 -> 旧缓存必须完好保留，绝不回退 OR
        updated_focus = self.store.update_priority_focus(
            focus["focus_id"],
            excluded_thread_ids=["tid-same-repo-noise"],
            now_ts=t0 + 200,
        )
        r4 = mgr.judge_focus_matches(updated_focus, now_ts=t0 + 200)
        self.assertEqual(r4.get("skipped"), "llm_failed")
        # 检查负锚点已带入 prompt，且失败后 tid-real-hit 缓存仍保持 True、tid-low-conf 仍 False
        self.assertEqual(
            [a["thread_id"] for a in client.llm_payloads[-1]["negative_anchors"]],
            ["tid-same-repo-noise"],
        )
        all_after_fail = self.store.list_top_level_sessions(scope="all", now_ts=t0 + 200)
        matched_after_fail = filter_focus_sessions(
            all_after_fail, updated_focus, store=self.store
        )
        self.assertEqual([s["thread_id"] for s in matched_after_fail], ["tid-real-hit"])

    def test_mcp_sync_topic_match_card_and_daemon_bg_match_defers_todo_scan(self) -> None:
        """验证 MCP set/update 同步精判与卡片展示、app-server 离线不降级 OR，以及后台语义匹配期间延后初始 TODO 扫描。"""
        t0 = _ts(2026, 12, 23, 16, 0)
        _seed_session(
            self.store,
            thread_id="tid-topic-hit",
            name="评估文档批量学习产出",
            cwd="/workspace/api-server",
            status="idle",
            last_activity_at=t0 - 3600,
            completed_at=t0 - 3600,
            completed_turn_id="turn_th1",
            mission="评估线上文档型记忆批量学习质量",
            progress_short="已完成抽样打分",
        )
        _seed_session(
            self.store,
            thread_id="tid-topic-noise",
            name="Kind 环境升级",
            cwd="/workspace/api-server",
            status="idle",
            last_activity_at=t0 - 3600,
            completed_at=t0 - 3600,
            completed_turn_id="turn_tn1",
            mission="升级本地 Kind 集群版本",
            progress_short="已完成镜像拉取",
        )

        fake_app = _FakeTodoAppClient(
            llm_outputs=[
                {
                    "judgments": [
                        {
                            "thread_id": "tid-topic-hit",
                            "belongs": True,
                            "confidence": "high",
                            "reason": "直接评估文档批量学习效果",
                        },
                        {
                            "thread_id": "tid-topic-noise",
                            "belongs": False,
                            "confidence": "high",
                            "reason": "同仓基础设施维护",
                        },
                    ]
                }
            ]
        )
        server = RouterMcpServer(
            self.config,
            store=self.store,
            app_client_factory=lambda: fake_app,
        )

        # 1) MCP priorities_control(set) 默认 scope="topic"，同步精判后确认卡片仅命中真正相关会话
        set_res = server.dispatch_tool(
            "priorities_control",
            {
                "action": "set",
                "name": "文档批量学习",
                "description": "仅关注文档型记忆批量学习与评估",
                "projects": ["api-server"],
            },
        )
        self.assertEqual(set_res["focus"]["scope"], "topic")
        self.assertEqual(set_res["matched_count"], 1)
        self.assertEqual(
            [s["thread_id"] for s in set_res["matched_sessions"]], ["tid-topic-hit"]
        )
        self.assertEqual(
            set_res["matched_sessions"][0]["match_reason"], "直接评估文档批量学习效果"
        )
        self.assertIn("match_judge", set_res)

        # 校验高优关注确认卡片包含 scope 徽标、关注范围描述、召回线索标签与语义中文原因
        card_html = Path(set_res["card_path"]).read_text(encoding="utf-8")
        self.assertIn("主题语义匹配", card_html)
        self.assertIn("关注范围", card_html)
        self.assertIn("仅关注文档型记忆批量学习与评估", card_html)
        self.assertIn("召回线索", card_html)
        self.assertIn("直接评估文档批量学习效果", card_html)
        self.assertIn("每 6 小时低频深度扫描会话 TODO", card_html)
        if VISUALIZE_RENDER_SCRIPT.exists():
            proc = subprocess.run(
                [sys.executable, str(VISUALIZE_RENDER_SCRIPT), "--check", set_res["card_path"]],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

        # 2) app-server 不可用时 MCP set 温和降级，绝不回退粗糙 OR
        def _broken_client() -> Any:
            raise RuntimeError("socket down")

        offline_server = RouterMcpServer(
            self.config,
            store=self.store,
            app_client_factory=_broken_client,
        )
        off_res = offline_server.dispatch_tool(
            "priorities_control",
            {
                "action": "set",
                "name": "离线语义焦点",
                "description": "测试离线不回退 OR",
                "projects": ["api-server"],
            },
        )
        self.assertEqual(off_res["matched_count"], 0)
        self.assertEqual(off_res["match_judge"]["skipped"], "app_server_unavailable")

        # 3) 后台异步语义匹配期间，evaluate_cycle 延后该 focus 的初始 TODO 扫描，匹配完成后再扫
        # 清理前面两个焦点，单独测一个干净的 async topic focus
        self.store.update_priority_focus(set_res["focus"]["focus_id"], state="normal", now_ts=t0)
        self.store.update_priority_focus(off_res["focus"]["focus_id"], state="normal", now_ts=t0)
        bg_focus = self.store.create_priority_focus(
            name="后台异步语义焦点",
            description="仅关注文档批量学习",
            projects=["api-server"],
            now_ts=t0,
        )
        bg_client = _FakeTodoAppClient(
            llm_outputs=[
                {
                    "judgments": [
                        {
                            "thread_id": "tid-topic-hit",
                            "belongs": True,
                            "confidence": "high",
                            "reason": "直接匹配文档学习",
                        },
                        {
                            "thread_id": "tid-topic-noise",
                            "belongs": False,
                            "confidence": "high",
                            "reason": "基础设施维护无关",
                        },
                    ]
                },
                {
                    "new_todos": [
                        {
                            "title": "复核 19 条样本低分 case",
                            "action_prompt": "抽查文档批量学习低分样本定位根因",
                            "evidence": "已完成抽样打分但尚未复核低分 case",
                            "source_thread_id": "tid-topic-hit",
                            "related_thread_ids": ["tid-topic-hit"],
                        }
                    ],
                    "completed_todo_ids": [],
                },
            ],
            delay_turn_seconds=0.12,
        )
        woken = threading.Event()
        bg_mgr = PriorityManager(
            bg_client, self.store, self.config, on_scan_complete=woken.set
        )
        cyc1 = bg_mgr.evaluate_cycle(
            now_ts=t0,
            exclude_thread_id="router-main-0001",
            async_scan=True,
        )
        self.assertEqual(cyc1["matches_started_bg"], 1)
        self.assertEqual(cyc1["scans_started_bg"], 0)  # 等待语义匹配完再启动初始 TODO 扫描
        self.assertTrue(bg_mgr.wait_background_scans(timeout=5.0))
        self.assertTrue(woken.is_set())

        # 下一周期缓存已干净 -> 立即启动后台 TODO 深扫且仅扫语义命中的 tid-topic-hit
        cyc2 = bg_mgr.evaluate_cycle(
            now_ts=t0 + 15,
            exclude_thread_id="router-main-0001",
            async_scan=True,
        )
        self.assertEqual(cyc2["matches_started_bg"], 0)
        self.assertEqual(cyc2["scans_started_bg"], 1)
        self.assertTrue(bg_mgr.wait_background_scans(timeout=5.0))
        todos = self.store.list_priority_todos(focus_id=bg_focus["focus_id"])
        self.assertEqual(len(todos), 1)
        self.assertEqual(todos[0]["source_thread_id"], "tid-topic-hit")

    def test_topic_match_cache_ignores_volatile_progress_heartbeats(self) -> None:
        """验证活跃锚点与候选会话心跳刷新（含 progress_short 与 mission 轻微改词）不触发缓存雪崩，仅规则/改名或回合落定变更时失效。"""
        t0 = _ts(2026, 12, 24, 15, 0)
        _seed_session(
            self.store,
            thread_id="tid-anchor-active",
            name="procedure memory 线上评估",
            cwd="/workspace/agent",
            status="active",
            last_activity_at=t0 - 60,
            mission="评估 Procedure Memory 线上学习效果",
            progress_short="心跳 v1：正在拉取线上样本",
            next_step="完成指标汇总",
        )
        _seed_session(
            self.store,
            thread_id="tid-cand-active",
            name="文档批量学习抽检",
            cwd="/workspace/agent",
            status="active",
            last_activity_at=t0 - 30,
            mission="核查文档型记忆批量学习质量",
            progress_short="心跳 v1：已跑完 10/19 条",
            next_step="跑完剩余样本",
        )
        focus = self.store.create_priority_focus(
            name="procedure memory 评估",
            description="聚焦 Procedure Memory 学习质量与文档批量学习",
            projects=["agent"],
            pinned_thread_ids=["tid-anchor-active"],
            now_ts=t0,
        )
        client = _FakeTodoAppClient(
            llm_outputs=[
                {
                    "judgments": [
                        {
                            "thread_id": "tid-cand-active",
                            "belongs": True,
                            "confidence": "high",
                            "reason": "直接属于文档批量学习评估",
                        }
                    ]
                },
                {
                    "judgments": [
                        {
                            "thread_id": "tid-cand-active",
                            "belongs": True,
                            "confidence": "high",
                            "reason": "锚点任务大方向更新后仍匹配",
                        }
                    ]
                },
            ]
        )
        mgr = PriorityManager(client, self.store, self.config)
        r1 = mgr.judge_focus_matches(focus, now_ts=t0)
        self.assertEqual(r1["judged_count"], 1)
        self.assertEqual(sum(1 for m, _ in client.calls if m == "turn/start"), 1)
        # 送给 LLM 的载荷仍应保留实时 progress_short 供上下文判断
        self.assertIn("心跳 v1", client.llm_payloads[-1]["positive_anchors"][0]["progress_short"])
        self.assertIn("心跳 v1", client.llm_payloads[-1]["candidates"][0]["progress_short"])

        # 模拟 90s / 180s 活跃心跳：锚点与活跃候选均刷新 progress_short 且轻微改写 mission 措辞
        self.store.save_session_summary(
            "tid-anchor-active",
            mission="推进 Procedure Memory 修复并复验线上学习效果",
            progress_short="心跳 v2：已拉取 80% 样本",
            progress_detail="detail v2",
            blocker_or_risk="瞬时限流",
            next_step="等待聚合完成",
            glossary={},
        )
        self.store.save_session_summary(
            "tid-cand-active",
            mission="核查并复盘文档型记忆批量学习质量",
            progress_short="心跳 v2：已跑完 18/19 条",
            progress_detail="detail v2",
            blocker_or_risk="无",
            next_step="输出最终对比表",
            glossary={},
        )
        r2 = mgr.judge_focus_matches(focus, now_ts=t0 + 90)
        self.assertEqual(r2["judged_count"], 0)
        self.assertEqual(r2["skipped"], "cache_fresh")
        self.assertEqual(sum(1 for m, _ in client.calls if m == "turn/start"), 1)

        # 当活跃候选回合结束转入 idle（带新 mission）时，必须正常失效并重判一次，且送给 LLM 的锚点带最新实时摘要
        _seed_session(
            self.store,
            thread_id="tid-cand-active",
            name="文档批量学习抽检",
            cwd="/workspace/agent",
            status="idle",
            last_activity_at=t0 + 180,
            completed_at=t0 + 180,
            completed_turn_id="turn_cand_done",
            mission="复盘文档型记忆批量学习质量并整理修复结论",
            progress_short="心跳 v3：19 条全部验收完毕",
        )
        r3 = mgr.judge_focus_matches(focus, now_ts=t0 + 180)
        self.assertEqual(r3["judged_count"], 1)
        self.assertEqual(sum(1 for m, _ in client.calls if m == "turn/start"), 2)
        self.assertIn("心跳 v2", client.llm_payloads[-1]["positive_anchors"][0]["progress_short"])

    def test_topic_match_chunks_large_batch_persists_partial_and_backs_off(self) -> None:
        """验证超过 15 条脏候选时分批调用并逐批落盘、局部失败不丢前批缓存且遵守 120s 退避，以及 Daemon 传入实时时间。"""
        self.assertGreaterEqual(RouterConfig().priority_match_timeout_seconds, 90.0)

        t0 = _ts(2026, 12, 24, 15, 30)
        # 构造 20 条可判定的同仓候选会话（触发 15 + 5 分批）
        for idx in range(20):
            _seed_session(
                self.store,
                thread_id=f"tid-batch-{idx:02d}",
                name=f"候选任务 {idx:02d}",
                cwd="/workspace/api-server",
                status="idle",
                last_activity_at=t0 - 100 - idx,
                completed_at=t0 - 100 - idx,
                completed_turn_id=f"turn-b-{idx:02d}",
                mission=f"执行文档学习子项 {idx:02d}" if idx < 2 else f"处理其他模块 {idx:02d}",
                progress_short="已完成初版验证",
            )
        focus = self.store.create_priority_focus(
            name="文档批量学习专项",
            description="只追踪文档学习相关会话",
            projects=["api-server"],
            now_ts=t0,
        )
        batch1_judgments = [
            {
                "thread_id": f"tid-batch-{idx:02d}",
                "belongs": idx < 2,
                "confidence": "high",
                "reason": "直接相关" if idx < 2 else "无关模块",
            }
            for idx in range(15)
        ]
        batch2_judgments = [
            {
                "thread_id": f"tid-batch-{idx:02d}",
                "belongs": idx == 19,
                "confidence": "high",
                "reason": "补录相关" if idx == 19 else "无关模块",
            }
            for idx in range(15, 20)
        ]
        client = _FakeTodoAppClient(
            llm_outputs=[
                {"judgments": batch1_judgments},
                None,  # 第 2 批模拟超时失败
                {"judgments": batch2_judgments},
            ]
        )
        mgr = PriorityManager(client, self.store, self.config)

        # 第 1 次 evaluate_cycle：分 2 批（15 + 5），第 1 批立即落盘、第 2 批失败进入 120s 退避
        cyc1 = mgr.evaluate_cycle(now_ts=t0, allow_llm_scan=True, async_scan=False)
        self.assertEqual(cyc1["matches_run"], 0)
        self.assertEqual(sum(1 for m, _ in client.calls if m == "turn/start"), 2)
        self.assertEqual(len(client.llm_payloads[0]["candidates"]), 15)
        self.assertEqual(len(client.llm_payloads[1]["candidates"]), 5)

        # 第 1 批的 15 条判定已落盘，前 2 条命中会话立即可见
        cache_mid = self.store.get_priority_match_cache(focus_id=focus["focus_id"])
        self.assertEqual(len(cache_mid), 15)
        all_sess = self.store.list_top_level_sessions(scope="all", now_ts=t0)
        matched_mid = filter_focus_sessions(all_sess, focus, match_cache=cache_mid)
        self.assertEqual(
            sorted(s["thread_id"] for s in matched_mid),
            ["tid-batch-00", "tid-batch-01"],
        )

        # 30s 后再跑 evaluate_cycle：处于 120s 失败退避期内，零 LLM 重试
        mgr.evaluate_cycle(now_ts=t0 + 30, allow_llm_scan=True, async_scan=False)
        self.assertEqual(sum(1 for m, _ in client.calls if m == "turn/start"), 2)

        # 130s 后退避到期：仅补判剩余 5 条未缓存候选，不重跑前 15 条
        cyc3 = mgr.evaluate_cycle(now_ts=t0 + 130, allow_llm_scan=True, async_scan=False)
        self.assertEqual(cyc3["matches_run"], 1)
        self.assertEqual(sum(1 for m, _ in client.calls if m == "turn/start"), 3)
        self.assertEqual(len(client.llm_payloads[2]["candidates"]), 5)
        cache_done = self.store.get_priority_match_cache(focus_id=focus["focus_id"])
        self.assertEqual(len(cache_done), 20)
        matched_done = filter_focus_sessions(all_sess, focus, match_cache=cache_done)
        self.assertEqual(
            sorted(s["thread_id"] for s in matched_done),
            ["tid-batch-00", "tid-batch-01", "tid-batch-19"],
        )

        # 验证 RouterDaemon.reconcile_once 调用 evaluate_cycle 时传 now_ts=None，避免旧时间戳击穿后台失败退避
        captured_kwargs: list[dict[str, Any]] = []

        class _MinClient:
            def request(self, method: str, params: dict[str, Any], timeout: float = 10.0) -> dict[str, Any]:
                return {"data": []}

        daemon = RouterDaemon(self.config, client=_MinClient(), store=self.store)
        with mock.patch.object(
            daemon.priority_manager,
            "evaluate_cycle",
            side_effect=lambda **kw: captured_kwargs.append(kw) or {"events_created": 0},
        ):
            daemon.reconcile_once(
                run_summarizer=False,
                run_pusher=False,
                run_recovery=False,
                run_scheduler=False,
                run_followup=False,
                run_keepalive=False,
                run_priority=True,
                ensure_router_sub=False,
                sync_mcp=False,
            )
        self.assertEqual(len(captured_kwargs), 1)
        self.assertIsNone(captured_kwargs[0].get("now_ts"))

    def test_milestone_and_priority_milestone_dedup_permanently_per_turn(self) -> None:
        """同一 latest_turn_id 在状态抖动超过 60s 后严禁重复生成 milestone 或 priority_milestone，且 payload 携带 completed_turn_id。"""
        # reconcile_once 内部按真实时钟评估活跃/近期窗口，使用相对当前时刻的过去时间戳避免跨日失效
        t0 = int(time.time()) - 600
        self.store.create_priority_focus(
            name="发布流水线", projects=["checkout-api"], scope="project", now_ts=t0
        )
        _seed_session(
            self.store,
            thread_id="tid-dedup-pri-0001",
            name="高优发布核验",
            cwd="/workspace/checkout-api",
            status="active",
            last_activity_at=t0 - 30,
        )
        _seed_session(
            self.store,
            thread_id="tid-dedup-ord-0002",
            name="普通文档构建",
            cwd="/workspace/docs-site",
            status="active",
            last_activity_at=t0 - 30,
        )

        state = {"turn_id": "turn-same-001", "updated_at": t0}

        class _FlickerDaemonClient:
            is_connected = True

            def request(self, method: str, params: dict[str, Any], timeout: float = 10.0) -> dict[str, Any]:
                if method == "thread/loaded/list":
                    return {"data": ["tid-dedup-pri-0001", "tid-dedup-ord-0002"]}
                if method == "thread/list":
                    if params.get("ancestorThreadId"):
                        return {"data": []}
                    return {
                        "data": [
                            {
                                "id": "tid-dedup-pri-0001",
                                "name": "高优发布核验",
                                "cwd": "/workspace/checkout-api",
                                "updatedAt": state["updated_at"],
                                "status": {"type": "idle", "activeFlags": []},
                            },
                            {
                                "id": "tid-dedup-ord-0002",
                                "name": "普通文档构建",
                                "cwd": "/workspace/docs-site",
                                "updatedAt": state["updated_at"],
                                "status": {"type": "idle", "activeFlags": []},
                            },
                        ]
                    }
                if method == "thread/read":
                    tid = params["threadId"]
                    is_pri = tid == "tid-dedup-pri-0001"
                    return {
                        "thread": {
                            "id": tid,
                            "name": "高优发布核验" if is_pri else "普通文档构建",
                            "cwd": "/workspace/checkout-api" if is_pri else "/workspace/docs-site",
                            "updatedAt": state["updated_at"],
                            "status": {"type": "idle", "activeFlags": []},
                            "turns": [
                                {
                                    "id": state["turn_id"],
                                    "status": "completed",
                                    "items": [{"id": f"it-{state['turn_id']}", "type": "agentMessage", "text": "完成"}],
                                }
                            ],
                        },
                        "readState": {"firstUnread": state["turn_id"]},
                    }
                if method == "thread/turns/list":
                    return {
                        "data": [
                            {
                                "id": state["turn_id"],
                                "status": "completed",
                                "startedAt": state["updated_at"] - 5,
                                "durationMs": 5000,
                            }
                        ]
                    }
                if method == "thread/items/list":
                    return {
                        "data": [
                            {
                                "id": f"it-{state['turn_id']}",
                                "type": "agentMessage",
                                "text": "完成",
                            }
                        ]
                    }
                return {}

        # 1) 校验 priority_milestone（默认 push_milestones=False）
        daemon = RouterDaemon(self.config, client=_FlickerDaemonClient(), store=self.store)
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
        pri_events = self.store.list_pending_events_for_push(limit=10)
        self.assertEqual(len(pri_events), 1)
        self.assertEqual(pri_events[0]["event_type"], "priority_milestone")
        self.assertEqual(pri_events[0]["payload"].get("completed_turn_id"), "turn-same-001")

        # 标记已推并将 created_at 倒拨 180 秒（超过旧版 60s 冷却），再模拟一次 active->idle 抖动
        self.store.mark_events_pushed([pri_events[0]["event_id"]], push_turn_id="pt-1")
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "UPDATE session_events SET created_at = created_at - 180 WHERE event_id = ?",
                (pri_events[0]["event_id"],),
            )
        self.store.apply_realtime_status("tid-dedup-pri-0001", status="active", active_flags=[])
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
        self.assertEqual(self.store.list_pending_events_for_push(limit=10), [])

        # 真正推进到下一回合 turn-next-002 时应正常生成新 priority_milestone
        state["turn_id"] = "turn-next-002"
        state["updated_at"] = t0 + 300
        self.store.apply_realtime_status("tid-dedup-pri-0001", status="active", active_flags=[])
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
        pri_events_2 = self.store.list_pending_events_for_push(limit=10)
        self.assertEqual(len(pri_events_2), 1)
        self.assertEqual(pri_events_2[0]["payload"].get("completed_turn_id"), "turn-next-002")

        # 2) 校验普通 milestone（显式开启 push_milestones=True）同样按回合永久去重
        self.config.push_milestones = True
        self.store.mark_events_pushed([pri_events_2[0]["event_id"]], push_turn_id="pt-2")
        self.store.apply_realtime_status("tid-dedup-ord-0002", status="active", active_flags=[])
        daemon_ms = RouterDaemon(self.config, client=_FlickerDaemonClient(), store=self.store)
        daemon_ms.reconcile_once(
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
        ord_events = [
            e for e in self.store.list_pending_events_for_push(limit=10)
            if e["thread_id"] == "tid-dedup-ord-0002"
        ]
        self.assertEqual(len(ord_events), 1)
        self.assertEqual(ord_events[0]["event_type"], "milestone")
        self.assertEqual(ord_events[0]["payload"].get("completed_turn_id"), "turn-next-002")
        self.store.mark_events_pushed([ord_events[0]["event_id"]], push_turn_id="pt-3")
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "UPDATE session_events SET created_at = created_at - 180 WHERE event_id = ?",
                (ord_events[0]["event_id"],),
            )
        self.store.apply_realtime_status("tid-dedup-ord-0002", status="active", active_flags=[])
        daemon_ms.reconcile_once(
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
        ord_events_after = [
            e for e in self.store.list_pending_events_for_push(limit=10)
            if e["thread_id"] == "tid-dedup-ord-0002"
        ]
        self.assertEqual(ord_events_after, [])

    def test_priority_milestone_suppressed_for_waiting_external_on_hold_already_read_and_grace(self) -> None:
        """priority_milestone 在 waiting_external / on_hold / 已读 / 屏蔽 / 回合被覆盖时抑制，同时保留 completed 未读与 5s readState 竞态宽限。"""
        now_ts = float(_ts(2026, 12, 24, 15, 0))

        def _make_ev(**live_overrides: Any) -> dict[str, Any]:
            live = {
                "status": "idle",
                "active_flags": [],
                "consecutive_fails": 0,
                "last_activity_at": int(now_ts) - 60,
                "has_unread": True,
                "followup_status": "awaiting_user",
                "completed_turn_id": "turn-1",
                "followup_suppressed_turn_id": None,
                "followup_suppressed_forever": False,
                "muted_until": None,
            }
            live.update(live_overrides)
            return {
                "event_id": "evt_pm_1",
                "thread_id": "tid-pm-0001",
                "severity": "P2",
                "event_type": "priority_milestone",
                "payload": {"completed_turn_id": "turn-1", "is_high_priority": True},
                "created_at": int(now_ts) - 40,
                "session_live": live,
            }

        # 1) 单测 is_event_still_valid 各类口径
        self.assertTrue(is_event_still_valid(_make_ev(), now_ts, self.config))
        self.assertTrue(
            is_event_still_valid(_make_ev(followup_status="completed", has_unread=True), now_ts, self.config)
        )
        self.assertFalse(
            is_event_still_valid(_make_ev(followup_status="waiting_external", has_unread=True), now_ts, self.config)
        )
        self.assertFalse(
            is_event_still_valid(_make_ev(followup_status="on_hold", has_unread=True), now_ts, self.config)
        )
        self.assertFalse(
            is_event_still_valid(_make_ev(has_unread=False), now_ts, self.config)
        )
        self.assertFalse(
            is_event_still_valid(_make_ev(followup_suppressed_forever=True), now_ts, self.config)
        )
        self.assertFalse(
            is_event_still_valid(_make_ev(followup_suppressed_turn_id="turn-1"), now_ts, self.config)
        )
        self.assertFalse(
            is_event_still_valid(_make_ev(completed_turn_id="turn-2"), now_ts, self.config)
        )
        self.assertFalse(
            is_event_still_valid(_make_ev(status="systemError"), now_ts, self.config)
        )

        # 2) 端到端 Pusher：5s 内 readState 尚未到达时先进入 settling 宽限，满 5s 仍已读才过期；若宽限内变未读则正常推送
        t0 = _ts(2026, 12, 24, 15, 10)
        _seed_session(
            self.store,
            thread_id="tid-grace-read-0001",
            name="一直已读的高优会话",
            cwd="/workspace/checkout-api",
            status="idle",
            last_activity_at=t0,
            completed_at=t0,
            completed_turn_id="turn-g1",
            has_unread=False,
            followup_status="awaiting_user",
        )
        self.store.record_event_if_not_cooled_down(
            thread_id="tid-grace-read-0001",
            severity="P2",
            event_type="priority_milestone",
            dedup_key="tid-grace-read-0001:priority_milestone:turn-g1",
            payload={"name": "一直已读的高优会话", "completed_turn_id": "turn-g1", "is_high_priority": True},
            cooldown_seconds=None,
            now_ts=t0,
        )
        push_client = _FakePushRouterClient("router-main-0001")
        pusher = ProactivePusher(push_client, self.store, self.config)
        # 1 秒时给予 readState 宽限（推迟 settling，不可过早过期）
        res_1s = pusher.flush_pending_events(now_ts=t0 + 1)
        self.assertEqual(res_1s["action"], "deferred")
        self.assertEqual(res_1s["reason"], "settling")
        self.assertEqual(len(self.store.list_pending_events_for_push(limit=10)), 1)
        # 6 秒时仍为已读 -> 干净过期，永不推送
        res_6s = pusher.flush_pending_events(now_ts=t0 + 6)
        self.assertEqual(res_6s["pushed_count"], 0)
        self.assertEqual(res_6s["expired_count"], 1)
        self.assertEqual(self.store.list_pending_events_for_push(limit=10), [])

        # 3) 宽限期内 readState 迟到翻为未读 -> 度过 30s 后成功推送；waiting_external 即使未读也过期
        _seed_session(
            self.store,
            thread_id="tid-grace-unread-0002",
            name="未读迟到的高优会话",
            cwd="/workspace/checkout-api",
            status="idle",
            last_activity_at=t0,
            completed_at=t0,
            completed_turn_id="turn-g2",
            has_unread=False,
            followup_status="awaiting_user",
        )
        _seed_session(
            self.store,
            thread_id="tid-wait-ext-0003",
            name="等待发布流水线",
            cwd="/workspace/checkout-api",
            status="idle",
            last_activity_at=t0,
            completed_at=t0,
            completed_turn_id="turn-g3",
            has_unread=True,
            followup_status="waiting_external",
        )
        self.store.record_event_if_not_cooled_down(
            thread_id="tid-grace-unread-0002",
            severity="P2",
            event_type="priority_milestone",
            dedup_key="tid-grace-unread-0002:priority_milestone:turn-g2",
            payload={"name": "未读迟到的高优会话", "completed_turn_id": "turn-g2", "is_high_priority": True},
            cooldown_seconds=None,
            now_ts=t0,
        )
        self.store.record_event_if_not_cooled_down(
            thread_id="tid-wait-ext-0003",
            severity="P2",
            event_type="priority_milestone",
            dedup_key="tid-wait-ext-0003:priority_milestone:turn-g3",
            payload={"name": "等待发布流水线", "completed_turn_id": "turn-g3", "is_high_priority": True},
            cooldown_seconds=None,
            now_ts=t0,
        )
        # t0+1s: tid-wait-ext-0003 立即因 waiting_external 过期，tid-grace-unread-0002 进宽限
        res_mix_1s = pusher.flush_pending_events(now_ts=t0 + 1)
        self.assertEqual(res_mix_1s["action"], "deferred")
        self.assertEqual(res_mix_1s["reason"], "settling")
        # t0+2s: app-server 广播补报 firstUnread
        self.store.apply_realtime_status("tid-grace-unread-0002", has_unread=True)
        res_mix_35s = pusher.flush_pending_events(now_ts=t0 + 35)
        self.assertEqual(res_mix_35s["action"], "pushed")
        self.assertEqual(res_mix_35s["pushed_count"], 1)

    def test_force_todo_scan_never_extracts_from_active_session_and_reads_nested_followup(self) -> None:
        """手动 scan_now（force=True）仍严禁从 active 运行中会话提炼新 TODO；同时正确读取嵌套 followup.completed_at。"""
        t0 = _ts(2026, 12, 24, 16, 0)
        focus = self.store.create_priority_focus(
            name="补丁优化", projects=["checkout-api"], scope="project", now_ts=t0 - 7200
        )
        # 1) 真实 DB 行：last_activity_at 较老（1 小时前），但 followup.completed_at 在 5 分钟前
        _seed_session(
            self.store,
            thread_id="tid-nested-fup-0001",
            name="嵌套完成时间校验",
            cwd="/workspace/checkout-api",
            status="idle",
            last_activity_at=t0 - 3600,
            completed_at=t0 - 300,
            completed_turn_id="turn-recent-5m",
        )
        nested_row = self.store.get_session("tid-nested-fup-0001")
        self.assertIsNotNone(nested_row)
        elig_nested = evaluate_session_todo_eligibility(
            nested_row,
            now_ts=t0,
            settle_seconds=30 * 60,
            force=False,
        )
        self.assertFalse(elig_nested["eligible_for_new_todos"])
        self.assertTrue(str(elig_nested["hot_reason"]).startswith("recently_finished_"))
        # 手动 force=True 仅绕过 30m 沉淀窗（对 idle 会话放行）
        elig_nested_force = evaluate_session_todo_eligibility(
            nested_row,
            now_ts=t0,
            settle_seconds=30 * 60,
            force=True,
        )
        self.assertTrue(elig_nested_force["eligible_for_new_todos"])

        # 2) active 运行中会话：即便 force=True 也必须返回 eligible_for_new_todos=False
        _seed_session(
            self.store,
            thread_id="tid-active-force-0002",
            name="优化 patch 设计",
            cwd="/workspace/checkout-api",
            status="active",
            last_activity_at=t0 - 10,
        )
        active_row = self.store.get_session("tid-active-force-0002")
        self.assertIsNotNone(active_row)
        elig_active_force = evaluate_session_todo_eligibility(
            active_row,
            now_ts=t0,
            settle_seconds=30 * 60,
            force=True,
        )
        self.assertFalse(elig_active_force["eligible_for_new_todos"])
        self.assertEqual(elig_active_force["hot_reason"], "active_running")

        # 3) 端到端 scan_focus_todos(force=True)：模型即便返回 active 会话待办也被后端硬拦截，idle 会话正常通过
        client = _FakeTodoAppClient(
            llm_outputs=[
                {
                    "new_todos": [
                        {
                            "title": "对运行中会话的越权待办",
                            "action_prompt": "不应被写入",
                            "evidence": "模型误把 active 会话当遗留",
                            "source_thread_id": "tid-active-force-0002",
                            "related_thread_ids": ["tid-active-force-0002"],
                        },
                        {
                            "title": "已空闲会话的合法手动待办",
                            "action_prompt": "补齐回归验证",
                            "evidence": "会话已空闲",
                            "source_thread_id": "tid-nested-fup-0001",
                            "related_thread_ids": ["tid-nested-fup-0001"],
                        },
                    ],
                    "completed_todo_ids": [],
                }
            ]
        )
        mgr = PriorityManager(client, self.store, self.config)
        res = mgr.scan_focus_todos(focus, now_ts=t0, force=True)
        self.assertEqual(res["created"], 1)
        todos = self.store.list_priority_todos(focus_id=focus["focus_id"])
        self.assertEqual([t["source_thread_id"] for t in todos], ["tid-nested-fup-0001"])

    def test_todo_live_state_recheck_blocks_active_and_superseded_at_write_enqueue_and_push(self) -> None:
        """三道活态门禁：深扫写库前、入队推送前、Pusher 发送前均复核来源会话，拦截 active 或已推进到新回合的过期 TODO。"""
        t0 = _ts(2026, 12, 24, 16, 30)
        focus = self.store.create_priority_focus(
            name="网关优化", projects=["checkout-api"], scope="project", now_ts=t0 - 7200
        )

        # --- Gate 1: 写库前竞态（扫描启动时 3 条会话均已沉淀 idle，LLM 推理期间 1 条变 active、1 条推进到新回合） ---
        _seed_session(
            self.store,
            thread_id="tid-race-active-0001",
            name="中途被重启的会话",
            cwd="/workspace/checkout-api",
            status="idle",
            last_activity_at=t0 - 3600,
            completed_at=t0 - 3600,
            completed_turn_id="turn-a1",
        )
        _seed_session(
            self.store,
            thread_id="tid-race-turn-0002",
            name="中途完成新回合的会话",
            cwd="/workspace/checkout-api",
            status="idle",
            last_activity_at=t0 - 3600,
            completed_at=t0 - 3600,
            completed_turn_id="turn-b1",
        )
        _seed_session(
            self.store,
            thread_id="tid-race-stable-0003",
            name="持续稳定的会话",
            cwd="/workspace/checkout-api",
            status="idle",
            last_activity_at=t0 - 3600,
            completed_at=t0 - 3600,
            completed_turn_id="turn-c1",
        )
        mgr = PriorityManager(None, self.store, self.config)

        def _fake_llm_with_midflight_mutations(_payload: dict[str, Any]) -> dict[str, Any]:
            # 模拟深扫 LLM 推理期间真实并发变化
            self.store.apply_realtime_status(
                "tid-race-active-0001", status="active", active_flags=[], now_ts=t0 + 10
            )
            _seed_session(
                self.store,
                thread_id="tid-race-turn-0002",
                name="中途完成新回合的会话",
                cwd="/workspace/checkout-api",
                status="idle",
                last_activity_at=t0 + 15,
                completed_at=t0 + 15,
                completed_turn_id="turn-b2",
            )
            return {
                "new_todos": [
                    {
                        "title": "竞态运行中会话待办",
                        "action_prompt": "不应入库",
                        "evidence": "扫描期间已变 active",
                        "source_thread_id": "tid-race-active-0001",
                        "related_thread_ids": ["tid-race-active-0001"],
                    },
                    {
                        "title": "竞态已推进新回合待办",
                        "action_prompt": "不应入库",
                        "evidence": "扫描期间已进入 turn-b2",
                        "source_thread_id": "tid-race-turn-0002",
                        "related_thread_ids": ["tid-race-turn-0002"],
                    },
                    {
                        "title": "稳定会话有效待办",
                        "action_prompt": "执行稳定待办",
                        "evidence": "会话状态未变更",
                        "source_thread_id": "tid-race-stable-0003",
                        "related_thread_ids": ["tid-race-stable-0003"],
                    },
                ],
                "completed_todo_ids": [],
            }

        with mock.patch.object(mgr, "_invoke_ephemeral_todo_llm", side_effect=_fake_llm_with_midflight_mutations):
            scan_res = mgr.scan_focus_todos(focus, now_ts=t0, force=False)
        self.assertEqual(scan_res["created"], 1)
        created_todos = self.store.list_priority_todos(focus_id=focus["focus_id"])
        self.assertEqual([t["source_thread_id"] for t in created_todos], ["tid-race-stable-0003"])
        updated_cursors = self.store.get_priority_focus(focus["focus_id"])["scan_cursors"]
        self.assertIn("tid-race-stable-0003", updated_cursors)
        self.assertNotIn("tid-race-active-0001", updated_cursors)
        self.assertNotIn("tid-race-turn-0002", updated_cursors)

        # --- Gate 2: 入队推送前（enqueue_due_todo_pushes）跳过来源为 active 或回合已推进的未推 TODO ---
        todo_active = self.store.create_priority_todo(
            focus_id=focus["focus_id"],
            source_thread_id="tid-race-active-0001",
            related_thread_ids=["tid-race-active-0001"],
            title="来源正在运行的旧待办",
            action_prompt="暂不入队",
            evidence="来源 active",
            fingerprint=normalize_todo_fingerprint(focus["focus_id"], "来源正在运行的旧待办"),
            source_turn_id="turn-a1",
            now_ts=t0 + 20,
        )
        todo_stale = self.store.create_priority_todo(
            focus_id=focus["focus_id"],
            source_thread_id="tid-race-turn-0002",
            related_thread_ids=["tid-race-turn-0002"],
            title="来源已推进回合的旧待办",
            action_prompt="暂不入队",
            evidence="来源已进入 turn-b2",
            fingerprint=normalize_todo_fingerprint(focus["focus_id"], "来源已推进回合的旧待办"),
            source_turn_id="turn-b1",
            now_ts=t0 + 20,
        )
        enqueued = mgr.enqueue_due_todo_pushes(focus, now_ts=t0 + 30)
        self.assertEqual(enqueued, 1)
        pending_evs = self.store.list_pending_events_for_push(limit=10)
        self.assertEqual(len(pending_evs), 1)
        self.assertEqual(pending_evs[0]["payload"]["todo_ids"], [created_todos[0]["todo_id"]])
        self.assertIsNone(self.store.get_priority_todo(todo_active["todo_id"])["prompted_at"])
        self.assertIsNone(self.store.get_priority_todo(todo_stale["todo_id"])["prompted_at"])

        # --- Gate 3A: 推送前来源变 active -> 整条 priority_todo 事件自动过期 ---
        self.store.apply_realtime_status(
            "tid-race-stable-0003", status="active", active_flags=[], now_ts=t0 + 40
        )
        refreshed_evs = self.store.list_pending_events_for_push(limit=10)
        self.assertFalse(
            is_event_still_valid(refreshed_evs[0], float(t0 + 45), self.config, store=self.store)
        )
        push_client = _FakePushRouterClient("router-main-0001")
        pusher = ProactivePusher(push_client, self.store, self.config)
        res_exp = pusher.flush_pending_events(now_ts=t0 + 45)
        self.assertEqual(res_exp["pushed_count"], 0)
        self.assertEqual(res_exp["expired_count"], 1)

        # --- Gate 3B: 混合批次推送前过滤过期回合 TODO，仅保留仍然有效的 TODO ---
        _seed_session(
            self.store,
            thread_id="tid-keep-ok-0004",
            name="待办仍有效会话",
            cwd="/workspace/checkout-api",
            status="idle",
            last_activity_at=t0 - 100,
            completed_at=t0 - 100,
            completed_turn_id="turn-keep-1",
        )
        todo_keep = self.store.create_priority_todo(
            focus_id=focus["focus_id"],
            source_thread_id="tid-keep-ok-0004",
            related_thread_ids=["tid-keep-ok-0004"],
            title="唯一有效的混合批次待办",
            action_prompt="推进有效待办",
            evidence="仍停留在 turn-keep-1",
            fingerprint=normalize_todo_fingerprint(focus["focus_id"], "唯一有效的混合批次待办"),
            source_turn_id="turn-keep-1",
            now_ts=t0 + 50,
        )
        self.store.record_event_if_not_cooled_down(
            thread_id=f"focus:{focus['focus_id']}",
            severity="P2",
            event_type="priority_todo",
            dedup_key=f"focus:{focus['focus_id']}:priority_todo:mixed-gate3",
            payload={
                "focus_id": focus["focus_id"],
                "focus_name": "网关优化",
                "name": "高优 · 网关优化",
                "todo_ids": [todo_stale["todo_id"], todo_keep["todo_id"]],
                "todos": [
                    {
                        "todo_id": todo_stale["todo_id"],
                        "title": todo_stale["title"],
                        "action_prompt": todo_stale["action_prompt"],
                        "evidence": todo_stale["evidence"],
                        "source_thread_id": "tid-race-turn-0002",
                        "source_short_id": "tid-race",
                        "source_title": "中途完成新回合的会话",
                    },
                    {
                        "todo_id": todo_keep["todo_id"],
                        "title": todo_keep["title"],
                        "action_prompt": todo_keep["action_prompt"],
                        "evidence": todo_keep["evidence"],
                        "source_thread_id": "tid-keep-ok-0004",
                        "source_short_id": "tid-keep",
                        "source_title": "待办仍有效会话",
                    },
                ],
                "detail": "发现 2 条可能待办",
            },
            cooldown_seconds=None,
            now_ts=t0 + 55,
        )
        res_mix = pusher.flush_pending_events(now_ts=t0 + 60)
        self.assertEqual(res_mix["action"], "pushed")
        self.assertEqual(res_mix["pushed_count"], 1)
        self.assertIn("发现 1 条可能待办", res_mix["push_line"])
        self.assertIn("card_path", res_mix)
        card_html = Path(res_mix["card_path"]).read_text(encoding="utf-8")
        self.assertIn("唯一有效的混合批次待办", card_html)
        self.assertNotIn("来源已推进回合的旧待办", card_html)


if __name__ == "__main__":
    unittest.main()
