"""测试 v1.7 交互式通知卡片、统一派发确认卡片、SQLite 提案持久化与插件放行闭环。"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from codex_router.app_server import RpcError
from codex_router.cards import (
    VISUALIZE_REF_END,
    VISUALIZE_REF_START,
    format_visualize_reference,
    prune_old_card_files,
    render_dispatch_card_html,
    render_notification_card_html,
    resolve_router_cards_dir,
    write_notification_card,
)
from codex_router.cli import build_parser
from codex_router.config import RouterConfig
from codex_router.mcp_server import RouterMcpServer
from codex_router.pusher import ProactivePusher, format_push_developer_context
from codex_router.router_session import (
    RouterSessionManager,
    build_router_mcp_thread_config,
    collect_disabled_plugin_ids,
)
from codex_router.store import SCHEMA_VERSION, RouterStore

VISUALIZE_RENDER_SCRIPT = Path(
    "/data00/home/lizeyan.42/.codex/plugins/cache/openai-curated-remote"
    "/visualize/1.1.1/skills/visualize/scripts/render.py"
)


def _init_git_repo(repo_dir: Path) -> None:
    """初始化含初始提交的临时 Git 仓库，供新建/分叉 worktree 验证使用。"""
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo_dir), "init", "-q"], check=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "config", "user.email", "router@example.com"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo_dir), "config", "user.name", "Router Test"],
        check=True,
    )
    (repo_dir / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-q", "-m", "init"], check=True)


class _FakeMultiTargetAppClient:
    """支持多候选会话读取、分叉、续跑与新建会话的轻量 Mock app-server 客户端。"""

    def __init__(
        self,
        threads: dict[str, dict[str, Any]],
        *,
        fail_inject_items: bool = False,
    ) -> None:
        self.is_connected = True
        self.threads = threads
        self.fail_inject_items = fail_inject_items
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._seq = 0

    def request(
        self, method: str, params: dict[str, Any], timeout: float = 10.0
    ) -> dict[str, Any]:
        self.calls.append((method, params))
        if method == "thread/read":
            tid = params["threadId"]
            info = self.threads[tid]
            return {
                "thread": {
                    "id": tid,
                    "name": info["name"],
                    "cwd": info["cwd"],
                    "path": info.get("path", ""),
                    "archived": False,
                    "status": {"type": info["status"], "activeFlags": []},
                    "createdAt": info.get("created_at", 1766280000),
                }
            }
        if method == "thread/turns/list":
            tid = params["threadId"]
            info = self.threads[tid]
            if info["status"] == "active":
                return {"data": [{"id": info.get("active_turn_id", "turn-live-1"), "status": "inProgress"}]}
            return {"data": [{"id": "turn-done-1", "status": "completed"}]}
        if method == "thread/resume":
            return {"thread": {"id": params["threadId"]}}
        if method == "thread/start":
            self._seq += 1
            new_tid = f"created-thread-{self._seq:04d}"
            self.threads[new_tid] = {
                "name": "新建会话",
                "cwd": params["cwd"],
                "status": "active",
                "active_turn_id": f"turn-created-{self._seq}",
            }
            return {"thread": {"id": new_tid, "cwd": params["cwd"]}}
        if method == "thread/name/set":
            self.threads[params["threadId"]]["name"] = params["name"]
            return {}
        if method == "thread/fork":
            self._seq += 1
            fork_tid = f"forked-thread-{self._seq:04d}"
            return {"thread": {"id": fork_tid}}
        if method == "turn/start":
            return {"turn": {"id": f"turn-started-{len(self.calls)}"}}
        if method == "turn/steer":
            return {"turnId": params["expectedTurnId"]}
        if method == "thread/queue/add":
            return {"queuedTurn": {"id": "queued-1"}}
        if method == "plugin/installed":
            return {
                "marketplaces": [
                    {
                        "name": "personal",
                        "plugins": [
                            {"id": "codex-router@personal", "enabled": True},
                            {"id": "workspace-sync@personal", "enabled": True},
                        ],
                    },
                    {
                        "name": "openai-curated-remote",
                        "plugins": [
                            {"id": "visualize@openai-curated-remote", "enabled": True},
                            {"id": "visualize@openai-bundled", "enabled": True},
                            {"id": "google-drive@openai-curated", "enabled": True},
                        ],
                    },
                ]
            }
        if method == "thread/settings/update":
            return {}
        if method == "thread/inject_items":
            if self.fail_inject_items:
                raise RpcError(
                    "thread/inject_items",
                    {"code": -32601, "message": "Method not found"},
                )
            return {}
        raise AssertionError(f"Unexpected RPC: {method} {params}")

    def close(self) -> None:
        self.is_connected = False


class InteractiveCardsTest(unittest.TestCase):
    """覆盖通知卡片、派发确认卡片、目录解析、SQLite v1.7 迁移与全链路集成。"""

    def setUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp_dir.name)
        self.db_path = self.tmp_root / "state.sqlite"
        self.cards_dir = self.tmp_root / "cards"
        self.worktree_root = self.tmp_root / "worktrees"
        self.repo_a = self.tmp_root / "repo-alpha"
        self.repo_b = self.tmp_root / "repo-beta"
        _init_git_repo(self.repo_a)
        _init_git_repo(self.repo_b)
        self.config = RouterConfig(
            db_path=self.db_path,
            router_cwd=self.tmp_root / "router-home",
            cards_output_dir=self.cards_dir,
            push_settle_seconds=0,
            push_milestones=True,
            enable_interactive_cards=True,
            prefer_interactive_dispatch_card=True,
        )
        self.store = RouterStore(self.db_path)

    def tearDown(self) -> None:
        self._tmp_dir.cleanup()

    def _assert_visualize_check_passes(self, html_path: Path) -> None:
        """当宿主机装有 visualize 静态校验脚本时执行 --check，确保零语法/规范违规。"""
        if not VISUALIZE_RENDER_SCRIPT.exists():
            return
        proc = subprocess.run(
            [sys.executable, str(VISUALIZE_RENDER_SCRIPT), str(html_path), "--check"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"visualize render.py --check 失败: stdout={proc.stdout} stderr={proc.stderr}",
        )

    def test_resolve_cards_dir_prune_and_reference_format(self) -> None:
        """目录解析应优先复用既有可视化目录，未绑定时返回 None，清理按修改时间保留最新文件。"""
        unbound_cfg = RouterConfig(db_path=self.db_path, cards_output_dir=None)
        self.assertIsNone(resolve_router_cards_dir(unbound_cfg, self.store))

        fake_home = self.tmp_root / "fake-codex-home"
        existing_dir = fake_home / "visualizations" / "2026" / "12" / "21" / "router-tid-abc"
        existing_dir.mkdir(parents=True, exist_ok=True)
        resolved = resolve_router_cards_dir(
            unbound_cfg,
            self.store,
            router_thread_id="router-tid-abc",
            codex_home=fake_home,
        )
        self.assertEqual(resolved, existing_dir.resolve())

        # 未存在的会话应按 router_created_at 创建 YYYY/MM/DD/<tid>
        fresh_dir = resolve_router_cards_dir(
            unbound_cfg,
            self.store,
            router_thread_id="router-tid-new",
            router_created_at=time.mktime((2026, 12, 22, 10, 0, 0, 0, 0, -1)),
            codex_home=fake_home,
        )
        assert fresh_dir is not None
        self.assertTrue(str(fresh_dir).endswith("/visualizations/2026/12/22/router-tid-new"))

        # 验证 prune_old_card_files 仅清理旧 router-*.html 并保留非卡片文件
        prune_dir = self.tmp_root / "prune-test"
        prune_dir.mkdir()
        other_file = prune_dir / "keep-me.html"
        other_file.write_text("<div>keep</div>", encoding="utf-8")
        for idx in range(5):
            fp = prune_dir / f"router-notify-{idx:02d}.html"
            fp.write_text(f"<div>{idx}</div>", encoding="utf-8")
            ts = 1700000000 + idx * 10
            os.utime(fp, (ts, ts))
        removed = prune_old_card_files(prune_dir, max_files=2)
        self.assertEqual(removed, 3)
        self.assertTrue(other_file.exists())
        remaining_names = sorted(p.name for p in prune_dir.glob("router-*.html"))
        self.assertEqual(remaining_names, ["router-notify-03.html", "router-notify-04.html"])

        ref = format_visualize_reference(other_file)
        self.assertTrue(ref.startswith(VISUALIZE_REF_START))
        self.assertTrue(ref.endswith(VISUALIZE_REF_END))
        parsed = json.loads(ref[len(VISUALIZE_REF_START) : -len(VISUALIZE_REF_END)])
        self.assertEqual(parsed, {"path": str(other_file.resolve())})

    def test_notification_cards_all_event_types_xss_and_render_check(self) -> None:
        """7 类通知卡片均含完整进展上下文、差异化快捷按钮、XSS 安全转义并通过 render.py --check。"""
        now_ts = int(time.time())
        events = [
            {
                "event_id": "evt_read_idle",
                "thread_id": "tid-idle-11111111",
                "display_title": "方舟告警排除 </script><img src=x onerror=alert(1)>",
                "severity": "P2",
                "event_type": "read_idle",
                "created_at": now_ts,
                "payload": {
                    "detail": "已读 35m 仍未继续（第 1/5 次提醒）；待跟进：确认灰度阈值后触发发布流水线",
                    "next_step": "确认灰度阈值后触发发布流水线",
                },
                "session_context": {
                    "cwd": str(self.repo_a),
                    "git_branch": "feat/ark-filter",
                    "mission": "为方舟语音告警排除流式接口 method 误报",
                    "progress_short": "代码已合入测试分支，待确认灰度策略",
                    "blocker_or_risk": "未确认全量放量窗口",
                },
            },
            {
                "event_id": "evt_hard_error",
                "thread_id": "tid-err-22222222",
                "display_title": "ACC CPU 根因评估",
                "severity": "P0",
                "event_type": "hard_error",
                "created_at": now_ts,
                "payload": {"detail": "contextWindowExceeded: 上下文窗口已满"},
                "session_context": {
                    "cwd": str(self.repo_b),
                    "git_branch": "main",
                    "mission": "评估 ACC CPU 切窗推理的根因召回率",
                    "progress_short": "已完成 18/24 样本回放，第 19 例触发上下文上限",
                    "blocker_or_risk": "上下文溢出导致回合中断",
                },
            },
            {
                "event_id": "evt_block",
                "thread_id": "tid-blk-33333333",
                "display_title": "无 AK 鉴权发布核查",
                "severity": "P1",
                "event_type": "human_block_timeout",
                "created_at": now_ts,
                "payload": {"detail": "等待命令审批已超 6m"},
                "session_context": {
                    "cwd": str(self.repo_a),
                    "git_branch": "release/no-ak",
                    "mission": "清理旧 tls-for-bytebrain AK 残留依赖",
                    "progress_short": "已定位 2 处旧配置，等待执行集群探针审批",
                },
            },
            {
                "event_id": "evt_milestone",
                "thread_id": "tid-ms-44444444",
                "display_title": "单测补全完成",
                "severity": "P2",
                "event_type": "milestone",
                "created_at": now_ts,
                "payload": {"detail": "当前回合已完成并转入空闲"},
                "session_context": {
                    "cwd": str(self.repo_b),
                    "mission": "补齐调度器边界测试",
                    "progress_short": "全部 64 条测试通过",
                    "blocker_or_risk": "无",
                },
            },
        ]
        card_info = write_notification_card(
            events,
            config=self.config,
            store=self.store,
            router_thread_id="router-test-001",
            host_id="remote-ssh-discovered:devbox",
        )
        assert card_info is not None
        html_path = Path(card_info["card_path"])
        self.assertTrue(html_path.exists())
        html_text = html_path.read_text(encoding="utf-8")

        # 单张 .card 承载多条，以 <hr> 分隔，不出现未转义 </script>
        self.assertEqual(html_text.count('class="card"'), 1)
        self.assertIn("<hr", html_text)
        self.assertNotIn("</script><img", html_text)
        self.assertIn("为方舟语音告警排除流式接口 method 误报", html_text)
        self.assertIn("代码已合入测试分支，待确认灰度策略", html_text)
        self.assertIn("确认灰度阈值后触发发布流水线", html_text)
        # 卡片内「滞留状态」应剥离尾部重复的「；待跟进：...」，避免与「建议下一步」重复出现两次
        self.assertEqual(html_text.count("确认灰度阈值后触发发布流水线"), 1)
        self.assertNotIn("；待跟进：", html_text)
        # 占位值「无」不应渲染冗余的「风险与阻塞：无」行
        self.assertNotIn("<dd class=\"cr-value\">无</dd>", html_text)
        self.assertIn("屏蔽本轮提醒", html_text)
        self.assertIn("永久屏蔽此会话", html_text)
        self.assertIn("发起分叉续接", html_text)
        self.assertIn("静默 1 小时", html_text)
        self.assertIn("确认已知晓", html_text)
        self.assertIn("sendFollowUpMessage", html_text)
        # 跳转会话应使用原生 <a href="codex://threads/...">，不再触发 session_detail follow-up
        self.assertIn(
            'href="codex://threads/tid-idle-11111111?hostId=remote-ssh-discovered%3Adevbox"',
            html_text,
        )
        self.assertIn(">前往会话</a>", html_text)
        self.assertNotIn("action=session_detail", html_text)
        self.assertNotIn("view_detail", html_text)
        self._assert_visualize_check_passes(html_path)

    def test_v16_migrates_to_v17_and_dispatch_proposal_lifecycle(self) -> None:
        """旧版 v1.6 库应无缝迁移至 v1.7 并建表 dispatch_proposals；原子消费防双击重放。"""
        v16_path = self.tmp_root / "legacy_v16.sqlite"
        # 先借当前 store 建库，再删去 dispatch_proposals 并将 schema_version 改回 1.6 模拟历史库
        RouterStore(v16_path)
        with sqlite3.connect(v16_path) as conn:
            conn.execute("DROP TABLE dispatch_proposals")
            conn.execute(
                "UPDATE router_meta SET value = '1.6' WHERE key = 'schema_version'"
            )
            conn.execute(
                "INSERT OR REPLACE INTO router_meta (key, value, updated_at) VALUES ('keep_marker', 'alive', 1766400000)"
            )

        migrated = RouterStore(v16_path)
        self.assertEqual(SCHEMA_VERSION, "1.10")
        self.assertEqual(migrated.get_meta("schema_version"), "1.10")
        self.assertEqual(migrated.get_meta("keep_marker"), "alive")

        t0 = 1766400000
        token = migrated.create_dispatch_proposal(
            kind="dispatch",
            prompt="完整原始任务指令：核查 AKLTODhm 线上调用",
            target_thread_id="tid-a",
            payload={"allow_any_target": True, "default_strategy": "steer"},
            ttl_seconds=1800,
            now_ts=t0,
        )
        rec1, st1 = migrated.consume_dispatch_proposal(
            token, expected_kind="dispatch", expected_target="tid-b", now_ts=t0 + 10
        )
        self.assertEqual(st1, "ok")
        assert rec1 is not None
        self.assertEqual(rec1["prompt"], "完整原始任务指令：核查 AKLTODhm 线上调用")

        # 第二次点击同一按钮必须命中 already_executed
        _, st2 = migrated.consume_dispatch_proposal(
            token, expected_kind="dispatch", expected_target="tid-b", now_ts=t0 + 11
        )
        self.assertEqual(st2, "already_executed")

        # 过期与取消判定
        exp_token = migrated.create_dispatch_proposal(
            kind="dispatch",
            prompt="超时测试",
            target_thread_id="tid-a",
            payload={"allow_any_target": False},
            ttl_seconds=60,
            now_ts=t0,
        )
        _, st_mismatch = migrated.consume_dispatch_proposal(
            exp_token, expected_kind="dispatch", expected_target="tid-other", now_ts=t0 + 5
        )
        self.assertEqual(st_mismatch, "target_mismatch")
        _, st_exp = migrated.consume_dispatch_proposal(
            exp_token, expected_kind="dispatch", expected_target="tid-a", now_ts=t0 + 120
        )
        self.assertEqual(st_exp, "expired")

        cancel_token = migrated.create_dispatch_proposal(
            kind="dispatch",
            prompt="取消测试",
            target_thread_id="tid-a",
            now_ts=t0,
        )
        self.assertTrue(migrated.cancel_dispatch_proposal(cancel_token, now_ts=t0 + 1))
        _, st_cancel = migrated.consume_dispatch_proposal(
            cancel_token, expected_kind="dispatch", expected_target="tid-a", now_ts=t0 + 2
        )
        self.assertEqual(st_cancel, "cancelled")

    def test_pusher_writes_notification_card_injects_reference_and_keeps_visualize_plugin(self) -> None:
        """Pusher 开启卡片时应落盘通知卡、在 developer 上下文带出进度与 card_reference，并放行 visualize 插件。"""
        now_ts = int(time.time())
        self.store.set_meta("router_thread_id", "router-live-9001")
        self.store.upsert_session_facts(
            thread_id="biz-card-0001",
            parent_thread_id=None,
            name="方舟流式告警改造",
            preview="排查流式告警",
            cwd=str(self.repo_a),
            git_branch="main",
            source_kind="vscode",
            status="idle",
            active_flags=[],
            active_turn_id=None,
            has_unread=False,
            last_activity_at=now_ts - 2400,
            consecutive_fails=0,
            last_seen_item_id="i1",
            facts={},
        )
        self.store.save_session_summary(
            "biz-card-0001",
            mission="排除方舟流式接口误报规则",
            progress_short="单测全部通过，等待审批合入主干",
            progress_detail="详情",
            blocker_or_risk="无",
            next_step="发起灰度验证",
            glossary={},
            followup_status="awaiting_user",
        )
        self.store.record_event_if_not_cooled_down(
            thread_id="biz-card-0001",
            severity="P2",
            event_type="read_idle",
            dedup_key="read_idle:t1:1",
            payload={
                "detail": "已读 35m 仍未继续（第 1/5 次提醒）；待跟进：发起灰度验证",
                "next_step": "发起灰度验证",
            },
        )
        fake_client = _FakeMultiTargetAppClient(
            {
                "router-live-9001": {
                    "name": "Codex Router",
                    "cwd": str(self.tmp_root / "router-home"),
                    "status": "idle",
                    "created_at": 1766280000,
                }
            }
        )
        # 插件白名单必须放行 visualize@openai-curated-remote 与 visualize@openai-bundled
        disabled_plugins = collect_disabled_plugin_ids(fake_client)
        self.assertNotIn("codex-router@personal", disabled_plugins)
        self.assertNotIn("visualize@openai-curated-remote", disabled_plugins)
        self.assertNotIn("visualize@openai-bundled", disabled_plugins)
        self.assertIn("workspace-sync@personal", disabled_plugins)
        self.assertIn("google-drive@openai-curated", disabled_plugins)

        # 旧会话热同步应同时刷新 AGENTS.md 与 thread/settings/update 插件白名单
        manager = RouterSessionManager(fake_client, self.store, self.config)
        self.store.set_meta("router_instructions_sync", "router-live-9001:stale_fp")
        self.assertTrue(manager.sync_router_instructions_if_needed("router-live-9001"))
        self.assertTrue((self.config.router_cwd / "AGENTS.md").exists())
        settings_calls = [
            p for m, p in fake_client.calls if m == "thread/settings/update"
        ]
        self.assertEqual(len(settings_calls), 1)
        self.assertNotIn(
            "visualize@openai-curated-remote", settings_calls[0]["disabledPluginIds"]
        )

        pusher = ProactivePusher(fake_client, self.store, self.config, manager)
        res = pusher.flush_pending_events(now_ts=now_ts + 5)
        self.assertEqual(res["action"], "pushed")
        self.assertIn("card_path", res)
        self.assertIn("card_reference", res)
        card_file = Path(res["card_path"])
        self.assertTrue(card_file.exists())
        self._assert_visualize_check_passes(card_file)
        card_html = card_file.read_text(encoding="utf-8")
        # 完整会话进展与直达链接在卡片内呈现，且内部不重复展示「待跟进」
        self.assertIn("排除方舟流式接口误报规则", card_html)
        self.assertIn("单测全部通过，等待审批合入主干", card_html)
        self.assertIn('href="codex://threads/biz-card-0001"', card_html)
        self.assertEqual(card_html.count("发起灰度验证"), 1)
        # 用户气泡不含原样 visualize 控制符且剥离尾部重复的「待跟进」
        self.assertNotIn(VISUALIZE_REF_START, res["push_line"])
        self.assertNotIn("待跟进：发起灰度验证", res["push_line"])
        # 有交互卡片时，隐形 developer 上下文只给 1 行直达链接 + card_reference，不灌入重复进展避免模型复读
        inject_calls = [p for m, p in fake_client.calls if m == "thread/inject_items"]
        dev_text = inject_calls[-1]["items"][0]["content"][0]["text"]
        self.assertIn(res["card_reference"], dev_text)
        self.assertIn("[方舟流式告警改造](codex://threads/biz-card-0001)", dev_text)
        self.assertNotIn("排除方舟流式接口误报规则", dev_text)
        self.assertNotIn("单测全部通过，等待审批合入主干", dev_text)
        self.assertIn("严禁正文重复卡片内容", dev_text)

        # 关闭卡片降级模式（card_reference=None）时，developer 上下文仍保留完整进展/现象/建议下一步文本兜底
        fallback_dev = format_push_developer_context(
            [
                {
                    "event_id": "evt_fb_1",
                    "thread_id": "biz-card-0001",
                    "display_title": "方舟流式告警改造",
                    "severity": "P2",
                    "event_type": "read_idle",
                    "payload": {
                        "detail": "已读 35m 仍未继续（第 1/5 次提醒）",
                        "next_step": "发起灰度验证",
                    },
                    "session_context": {
                        "mission": "排除方舟流式接口误报规则",
                        "progress_short": "单测全部通过，等待审批合入主干",
                    },
                }
            ],
            card_reference=None,
        )
        self.assertIn("排除方舟流式接口误报规则", fallback_dev)
        self.assertIn("单测全部通过，等待审批合入主干", fallback_dev)
        self.assertIn("发起灰度验证", fallback_dev)

    def test_mcp_unified_dispatch_card_switch_candidate_create_new_and_dedup(self) -> None:
        """统一派发卡片支持切换候选会话、同卡新建会话（含 worktree）、双击幂等与忙态突变重弹。"""
        now_ts = int(time.time())
        self.store.set_meta("router_thread_id", "router-live-9001")
        self.store.upsert_session_facts(
            thread_id="cand-busy-0001",
            parent_thread_id=None,
            name="无 AK 鉴权改造",
            preview="无 AK 鉴权改造",
            cwd=str(self.repo_a),
            git_branch="main",
            source_kind="vscode",
            status="active",
            active_flags=[],
            active_turn_id="turn-busy-1",
            has_unread=False,
            last_activity_at=now_ts - 30,
            consecutive_fails=0,
            last_seen_item_id="i1",
            facts={},
        )
        self.store.save_session_summary(
            "cand-busy-0001",
            mission="移除旧版 AK 静态鉴权",
            progress_short="正在验证集群无 AK 访问",
            progress_detail="详情",
            blocker_or_risk="无",
            next_step="清理残留 AK",
            glossary={},
        )
        self.store.upsert_session_facts(
            thread_id="cand-idle-0002",
            parent_thread_id=None,
            name="FaultScout 日志核查",
            preview="日志核查",
            cwd=str(self.repo_b),
            git_branch="main",
            source_kind="vscode",
            status="idle",
            active_flags=[],
            active_turn_id=None,
            has_unread=False,
            last_activity_at=now_ts - 120,
            consecutive_fails=0,
            last_seen_item_id="i2",
            facts={},
        )
        self.store.save_session_summary(
            "cand-idle-0002",
            mission="排查 FaultScout 历史日志账号引用",
            progress_short="已完成测试环境检索，空闲待命",
            progress_detail="详情",
            blocker_or_risk="无",
            next_step="查线上环境",
            glossary={},
        )
        fake_app = _FakeMultiTargetAppClient(
            {
                "cand-busy-0001": {
                    "name": "无 AK 鉴权改造",
                    "cwd": str(self.repo_a),
                    "status": "active",
                    "active_turn_id": "turn-busy-1",
                },
                "cand-idle-0002": {
                    "name": "FaultScout 日志核查",
                    "cwd": str(self.repo_b),
                    "status": "idle",
                },
            }
        )
        server = RouterMcpServer(
            self.config,
            store=self.store,
            app_client_factory=lambda: fake_app,
            worktree_root=self.worktree_root,
        )

        # 场景 1：Turn 1 生成统一派发确认卡（带多候选与项目目录），Turn 2 切换至另一候选并省略 prompt
        original_prompt = "核查 tls-for-bytebrain AKLTODhm 在生产集群是否仍有调用"
        turn1 = server.dispatch_tool(
            "session_dispatch",
            {
                "thread_id": "cand-busy-0001",
                "candidate_thread_ids": ["cand-busy-0001", "cand-idle-0002"],
                "prompt": original_prompt,
                "recommended_mode": "fork",
                "fork_worktree": False,
                "reason": "优先沿用无 AK 改造会话只读分叉，也可切到空闲 FaultScout 核查会话。",
            },
        )
        self.assertEqual(turn1["status"], "confirmation_required")
        self.assertEqual(turn1["confirmation_mode"], "interactive_card")
        self.assertIn("card_reference", turn1)
        self.assertEqual(len(turn1["candidates"]), 2)
        self.assertGreaterEqual(len(turn1["projects"]), 2)
        dispatch_card_path = Path(turn1["card_path"])
        self.assertTrue(dispatch_card_path.exists())
        self._assert_visualize_check_passes(dispatch_card_path)

        # 用户在卡片中改选 cand-idle-0002 并点击确认（刻意不传 prompt，验证 SQLite 锁定原文生效）
        turn2 = server.dispatch_tool(
            "session_dispatch",
            {
                "confirmation_token": turn1["confirmation_token"],
                "thread_id": "cand-idle-0002",
                "chosen_strategy": "direct_turn_start",
            },
        )
        self.assertEqual(turn2["status"], "dispatched")
        self.assertEqual(turn2["target_thread_id"], "cand-idle-0002")
        self.assertEqual(turn2["confirmation_mode"], "interactive_card")
        start_calls = [p for m, p in fake_app.calls if m == "turn/start"]
        self.assertEqual(start_calls[-1]["threadId"], "cand-idle-0002")
        self.assertEqual(start_calls[-1]["input"][0]["text"], original_prompt)

        # 双击同一确认按钮：原子去重，返回 already_executed 且不重复发起 turn/start
        dup = server.dispatch_tool(
            "session_dispatch",
            {
                "confirmation_token": turn1["confirmation_token"],
                "thread_id": "cand-idle-0002",
                "chosen_strategy": "direct_turn_start",
            },
        )
        self.assertEqual(dup["status"], "already_executed")
        self.assertEqual(
            len([p for m, p in fake_app.calls if m == "turn/start"]),
            len(start_calls),
        )

        # 场景 2：无 thread_id、推荐新建会话 -> 同卡选项目 + 开启 worktree + 填标题并执行 create_new
        new_turn1 = server.dispatch_tool(
            "session_dispatch",
            {
                "prompt": "给 repo-beta 补齐健康检查路由与单测",
                "recommended_target": "new_session",
                "recommended_cwd": str(self.repo_b),
                "recommended_title": "补充 repo-beta 健康检查路由",
            },
        )
        self.assertEqual(new_turn1["status"], "confirmation_required")
        self.assertEqual(new_turn1["recommended_target"], "new_session")
        self.assertEqual(new_turn1["confirmation_mode"], "interactive_card")
        self._assert_visualize_check_passes(Path(new_turn1["card_path"]))

        new_turn2 = server.dispatch_tool(
            "session_dispatch",
            {
                "confirmation_token": new_turn1["confirmation_token"],
                "chosen_strategy": "create_new",
                "cwd": str(self.repo_b),
                "name": "补充 repo-beta 健康检查路由",
                "use_worktree": True,
            },
        )
        self.assertEqual(new_turn2["status"], "created")
        self.assertEqual(new_turn2["strategy"], "create_new")
        self.assertEqual(new_turn2["confirmation_mode"], "interactive_card")
        self.assertIsNotNone(new_turn2["worktree"])
        self.assertTrue(Path(new_turn2["cwd"]).exists())

        # 场景 3：确认等待期间空闲会话突变为 active -> 重生成忙态交互卡片而不覆盖运行中会话
        race_turn1 = server.dispatch_tool(
            "session_dispatch",
            {"thread_id": "cand-idle-0002", "prompt": "顺便补一条日志过滤单测"},
        )
        fake_app.threads["cand-idle-0002"]["status"] = "active"
        fake_app.threads["cand-idle-0002"]["active_turn_id"] = "turn-race-9"
        race_turn2 = server.dispatch_tool(
            "session_dispatch",
            {
                "confirmation_token": race_turn1["confirmation_token"],
                "thread_id": "cand-idle-0002",
                "chosen_strategy": "direct_turn_start",
            },
        )
        self.assertEqual(race_turn2["status"], "confirmation_required")
        self.assertEqual(race_turn2["fallback_reason"], "target_became_busy")
        self.assertEqual(race_turn2["confirmation_mode"], "interactive_card")
        self.assertNotEqual(
            race_turn2["confirmation_token"], race_turn1["confirmation_token"]
        )
        self._assert_visualize_check_passes(Path(race_turn2["card_path"]))

    def test_dispatch_card_cross_session_references_synthesis_exclusion_and_injection(
        self,
    ) -> None:
        """多会话汇总新建自动附带参考链接与 rollout 位置索引、排除无关填充，支持清空/自排除/去重与注入降级。"""
        now = time.time()
        self.store.set_meta("thread_link_host_id", "remote-ssh-discovered:devbox")

        # 写入 3 个相关监控会话（含 1 个带 XSS 特殊字符的标题）和 1 个无关同窗口近期会话
        sessions_spec = [
            (
                "mon-0001-aaaa-1111",
                "监控发布批次 A",
                "active",
                str(self.repo_a),
                "/home/dev/.codex/sessions/2026/12/24/rollout-mon-0001.jsonl",
                "监控批次 A 误报率",
                "已采集 20 条样本",
            ),
            (
                "mon-0002-bbbb-2222",
                '监控批次 B <img src=x onerror="alert(1)">',
                "idle",
                str(self.repo_a),
                "/home/dev/.codex/sessions/2026/12/24/rollout-mon-0002.jsonl",
                "监控批次 B 漏报情况",
                "已确认 2 例漏报",
            ),
            (
                "mon-0003-cccc-3333",
                "监控发布批次 C",
                "idle",
                str(self.repo_a),
                "/home/dev/.codex/sessions/2026/12/24/rollout-mon-0003.jsonl",
                "监控批次 C 告警噪声",
                "基线对比已完成",
            ),
            (
                "unrelated-9999-zzzz",
                "无关前端样式调整",
                "idle",
                str(self.repo_b),
                "/home/dev/.codex/sessions/2026/12/24/rollout-unrelated.jsonl",
                "调整导航栏配色",
                "已提 PR",
            ),
        ]
        fake_threads: dict[str, dict[str, Any]] = {}
        for idx, (tid, title, status, cwd_val, rollout_path, mission, progress) in enumerate(
            sessions_spec
        ):
            self.store.upsert_session_facts(
                thread_id=tid,
                parent_thread_id=None,
                name=title,
                preview=title,
                cwd=cwd_val,
                git_branch="main",
                source_kind="vscode",
                status=status,
                active_flags=[],
                active_turn_id="turn-mon-live-1" if status == "active" else None,
                has_unread=False,
                last_activity_at=int(now) - idx * 5,
                consecutive_fails=0,
                last_seen_item_id=f"item-{idx}",
                facts={},
            )
            self.store.save_session_summary(
                tid,
                mission=mission,
                progress_short=progress,
                progress_detail="二手摘要细节不应直接灌入 developer 注入",
                blocker_or_risk="无",
                next_step="等待汇总",
                glossary={},
            )
            fake_threads[tid] = {
                "name": title,
                "cwd": cwd_val,
                "path": rollout_path,
                "status": status,
                "active_turn_id": "turn-mon-live-1",
            }

        fake_app = _FakeMultiTargetAppClient(fake_threads)
        server = RouterMcpServer(
            self.config,
            store=self.store,
            app_client_factory=lambda: fake_app,
            worktree_root=self.worktree_root,
        )

        # 场景 1：跨 3 个监控会话综合汇总 -> 推荐新建会话 + 严格仅保留 3 个参考会话（排除 supplement_recent 无关会话）
        synth_prompt = "基于三个发布监控会话，汇总本次发布后的误报与漏报效果"
        turn1 = server.dispatch_tool(
            "session_dispatch",
            {
                "prompt": synth_prompt,
                "recommended_target": "new_session",
                "reference_thread_ids": [
                    "mon-0001",
                    "mon-0002-bbbb-2222",
                    "mon-0003-cccc-3333",
                ],
                "recommended_title": "汇总发布误报漏报效果",
            },
        )
        self.assertEqual(turn1["status"], "confirmation_required")
        self.assertEqual(turn1["recommended_target"], "new_session")
        self.assertEqual(turn1["default_strategy"], "create_new")
        self.assertEqual(
            [item["thread_id"] for item in turn1["reference_sessions"]],
            ["mon-0001-aaaa-1111", "mon-0002-bbbb-2222", "mon-0003-cccc-3333"],
        )
        self.assertEqual(
            turn1["default_reference_ids_for_new"],
            ["mon-0001-aaaa-1111", "mon-0002-bbbb-2222", "mon-0003-cccc-3333"],
        )
        # 无关近期会话可能出现在候选填充列表里，但绝不能混入 reference_sessions
        cand_ids = [c["thread_id"] for c in turn1["candidates"]]
        self.assertIn("unrelated-9999-zzzz", cand_ids)
        self.assertNotIn("unrelated-9999-zzzz", turn1["default_reference_ids_for_new"])

        card_path = Path(turn1["card_path"])
        card_html = card_path.read_text(encoding="utf-8")
        self.assertIn('data-role="refs-panel"', card_html)
        self.assertIn("defaultReferenceIdsForNew", card_html)
        self.assertNotIn('<img src=x onerror="alert(1)">', card_html)
        self._assert_visualize_check_passes(card_path)

        # Turn 2：确认新建并附带全部 3 个参考会话 -> 校验 Markdown 链接、developer 注入顺序与无二手摘要
        fake_app.calls.clear()
        turn2 = server.dispatch_tool(
            "session_dispatch",
            {
                "confirmation_token": turn1["confirmation_token"],
                "chosen_strategy": "create_new",
                "cwd": str(self.repo_a),
                "name": "汇总发布误报漏报效果",
                "use_worktree": False,
                "reference_thread_ids": [
                    "mon-0001-aaaa-1111",
                    "mon-0002-bbbb-2222",
                    "mon-0003-cccc-3333",
                ],
            },
        )
        self.assertEqual(turn2["status"], "created")
        self.assertTrue(turn2["reference_context_injected"])
        self.assertEqual(len(turn2["referenced_sessions"]), 3)
        methods = [m for m, _ in fake_app.calls]
        self.assertIn("thread/inject_items", methods)
        self.assertLess(methods.index("thread/inject_items"), methods.index("turn/start"))

        inject_params = next(p for m, p in fake_app.calls if m == "thread/inject_items")
        self.assertEqual(inject_params["threadId"], turn2["thread_id"])
        self.assertEqual(inject_params["items"][0]["role"], "developer")
        dev_text = inject_params["items"][0]["content"][0]["text"]
        self.assertIn("rollout-mon-0001.jsonl", dev_text)
        self.assertIn("rollout-mon-0002.jsonl", dev_text)
        self.assertIn("rollout-mon-0003.jsonl", dev_text)
        self.assertIn(str(self.repo_a), dev_text)
        self.assertNotIn("二手摘要细节不应直接灌入", dev_text)

        start_params = next(p for m, p in fake_app.calls if m == "turn/start")
        sent_prompt = start_params["input"][0]["text"]
        self.assertIn("参考会话：", sent_prompt)
        for tid in ("mon-0001-aaaa-1111", "mon-0002-bbbb-2222", "mon-0003-cccc-3333"):
            self.assertIn(
                f"codex://threads/{tid}?hostId=remote-ssh-discovered%3Adevbox",
                sent_prompt,
            )

        # 场景 2：用户在卡片点「清空」传 reference_thread_ids=[] -> 彻底另起炉灶，不附链接、不注入
        clear_t1 = server.dispatch_tool(
            "session_dispatch",
            {
                "prompt": "完全独立的新调研任务",
                "recommended_target": "new_session",
                "reference_thread_ids": ["mon-0001-aaaa-1111"],
            },
        )
        fake_app.calls.clear()
        clear_t2 = server.dispatch_tool(
            "session_dispatch",
            {
                "confirmation_token": clear_t1["confirmation_token"],
                "chosen_strategy": "create_new",
                "cwd": str(self.repo_a),
                "reference_thread_ids": [],
            },
        )
        self.assertEqual(clear_t2["status"], "created")
        self.assertNotIn("referenced_sessions", clear_t2)
        self.assertFalse(any(m == "thread/inject_items" for m, _ in fake_app.calls))
        clear_prompt = next(p for m, p in fake_app.calls if m == "turn/start")["input"][0]["text"]
        self.assertEqual(clear_prompt, "完全独立的新调研任务")

        # 场景 3（选项 A）：单会话 Turn 1 手动切到 create_new 且 Turn 2 未传 reference_thread_ids -> 自动继承默认参考会话
        switch_t1 = server.dispatch_tool(
            "session_dispatch",
            {"thread_id": "mon-0001-aaaa-1111", "prompt": "另开一个独立复盘会话"},
        )
        self.assertEqual(
            switch_t1["default_reference_ids_for_new"], ["mon-0001-aaaa-1111"]
        )
        fake_app.calls.clear()
        switch_t2 = server.dispatch_tool(
            "session_dispatch",
            {
                "confirmation_token": switch_t1["confirmation_token"],
                "chosen_strategy": "create_new",
                "cwd": str(self.repo_a),
            },
        )
        self.assertEqual(switch_t2["status"], "created")
        self.assertEqual(
            [r["thread_id"] for r in switch_t2["referenced_sessions"]],
            ["mon-0001-aaaa-1111"],
        )
        self.assertTrue(switch_t2["reference_context_injected"])

        # 场景 4：派往已有会话时自动排除自身、正文已有同 thread_id 自动去重、且 thread/inject_items 失败温和降级
        fake_app.fail_inject_items = True
        existing_prompt = "对比 mon-0002-bbbb-2222 与另外一批次的误报差异"
        exist_t1 = server.dispatch_tool(
            "session_dispatch",
            {
                "thread_id": "mon-0003-cccc-3333",
                "prompt": existing_prompt,
                "reference_thread_ids": [
                    "mon-0003-cccc-3333",
                    "mon-0002-bbbb-2222",
                    "mon-0001-aaaa-1111",
                ],
            },
        )
        fake_app.calls.clear()
        exist_t2 = server.dispatch_tool(
            "session_dispatch",
            {
                "confirmation_token": exist_t1["confirmation_token"],
                "thread_id": "mon-0003-cccc-3333",
                "chosen_strategy": "direct_turn_start",
            },
        )
        self.assertEqual(exist_t2["status"], "dispatched")
        self.assertFalse(exist_t2["reference_context_injected"])
        self.assertEqual(
            [r["thread_id"] for r in exist_t2["referenced_sessions"]],
            ["mon-0002-bbbb-2222", "mon-0001-aaaa-1111"],
        )
        exist_sent = next(p for m, p in fake_app.calls if m == "turn/start")["input"][0]["text"]
        self.assertEqual(exist_sent.count("mon-0002-bbbb-2222"), 1)
        self.assertIn("codex://threads/mon-0001-aaaa-1111", exist_sent)
        self.assertNotIn("codex://threads/mon-0003-cccc-3333", exist_sent)

    def test_cli_no_cards_flag_and_mcp_env_propagation(self) -> None:
        """验证 CLI --no-cards 开关与线程级 MCP env 透传 CODEX_ROUTER_ENABLE_CARDS=0。"""
        parser = build_parser()
        self.assertTrue(parser.parse_args(["daemon", "--no-cards"]).no_cards)
        self.assertTrue(parser.parse_args(["sync-once", "--push", "--no-cards"]).no_cards)
        self.assertTrue(parser.parse_args(["push-once", "--no-cards"]).no_cards)

        cfg = RouterConfig(
            db_path=self.db_path,
            enable_interactive_cards=False,
        )
        mcp_cfg = build_router_mcp_thread_config(cfg)
        self.assertEqual(
            mcp_cfg["mcp_servers.codex_router.env"]["CODEX_ROUTER_ENABLE_CARDS"],
            "0",
        )

    def test_dispatch_card_marks_archived_candidates_references_and_unarchive_button(self) -> None:
        """统一派发确认卡片应标注已归档候选与参考会话，并动态展示取消归档按钮与保归档分叉提示。"""
        from codex_router.cards import render_dispatch_card_html

        html = render_dispatch_card_html(
            {
                "confirmation_token": "cfm_arch_card_01",
                "prompt": "确认 tool_search 配置结论",
                "reason": "命中已归档排查会话，直接派发将自动取消归档并恢复续跑。",
                "recommended_target": "arch-0001-aaaa-1111",
                "candidates": [
                    {
                        "thread_id": "arch-0001-aaaa-1111",
                        "short_id": "arch-000",
                        "title": "修复 Agent 会话异常",
                        "status": "notLoaded",
                        "archived": True,
                        "is_busy": False,
                        "project": "agent",
                        "cwd": "/repo/agent",
                        "git_dirty": False,
                        "is_git_repo": True,
                        "mission": "核实 tool_search 支持情况",
                        "progress_short": "已定位配置项",
                        "default_strategy": "direct_turn_start",
                    }
                ],
                "projects": [{"project": "agent", "cwd": "/repo/agent", "short_cwd": "/repo/agent"}],
                "new_session": {
                    "recommended_cwd": "/repo/agent",
                    "recommended_title": "核实 tool_search 配置",
                    "default_use_worktree": False,
                },
                "reference_sessions": [
                    {
                        "thread_id": "arch-0001-aaaa-1111",
                        "short_id": "arch-000",
                        "title": "修复 Agent 会话异常",
                        "status": "notLoaded",
                        "archived": True,
                        "project": "agent",
                    }
                ],
                "explicit_reference_ids": ["arch-0001-aaaa-1111"],
                "default_reference_ids_for_new": ["arch-0001-aaaa-1111"],
            },
            card_id="dispatch-arch-test",
        )
        self.assertIn(">已归档<", html)
        self.assertIn("确认取消归档并派发", html)
        self.assertIn("原归档会话在分叉后仍保持已归档状态", html)
        self.assertIn('"archived":true', html)
        self.assertIn('"status_label":"已归档"', html)

    def test_interactive_cards_keep_model_content_null_in_widget_state(self) -> None:
        """交互卡片仅将 UI 状态写入 privateContent，绝不写入非空 modelContent，避免历史 visualization_state_* 覆盖真实点击消息。"""
        from codex_router.cards import (
            render_dispatch_card_html,
            render_notification_card_html,
            render_priority_todo_card_html,
        )

        notify_html = render_notification_card_html(
            [
                {
                    "event_id": "evt_widget_state_01",
                    "thread_id": "01a2a1dc-dc46-7a22-9918-2a73cc689414",
                    "event_type": "read_idle_stale",
                    "severity": "P2",
                    "message": "已读 30 分钟尚无下一步",
                    "title": "排查滞留提醒误读",
                    "project": "codex-router",
                }
            ],
            card_id="notify-widget-state-test",
        )
        todo_html = render_priority_todo_card_html(
            focus_id="pri_widget_state_01",
            focus_name="高优项目测试",
            todos=[
                {
                    "todo_id": "todo_widget_state_01",
                    "title": "补齐回归用例",
                    "evidence": "上一回合提到需验证边界条件",
                    "action_prompt": "补充边界测试",
                    "source_thread_id": "01a29d7f-bbd6-7022-bea6-375c59e4b4d2",
                    "source_title": "优化 patch 设计",
                }
            ],
            card_id="todo-widget-state-test",
        )
        dispatch_html = render_dispatch_card_html(
            {
                "confirmation_token": "cfm_widget_state_01",
                "prompt": "继续推进测试修复",
                "reason": "命中活跃会话",
                "recommended_target": "01a29d7f-bbd6-7022-bea6-375c59e4b4d2",
                "candidates": [
                    {
                        "thread_id": "01a29d7f-bbd6-7022-bea6-375c59e4b4d2",
                        "short_id": "01a29d7f",
                        "title": "优化 patch 设计",
                        "status": "idle",
                        "is_busy": False,
                        "project": "api_server",
                        "cwd": "/repo/api_server",
                        "git_dirty": False,
                        "is_git_repo": True,
                        "default_strategy": "direct_turn_start",
                    }
                ],
                "projects": [
                    {"project": "api_server", "cwd": "/repo/api_server", "short_cwd": "/repo/api_server"}
                ],
                "new_session": {
                    "recommended_cwd": "/repo/api_server",
                    "recommended_title": "推进测试修复",
                    "default_use_worktree": False,
                },
            },
            card_id="dispatch-widget-state-test",
        )

        for label, html_doc in (
            ("notification", notify_html),
            ("priority_todo", todo_html),
            ("dispatch", dispatch_html),
        ):
            with self.subTest(card=label):
                self.assertIn("setWidgetState", html_doc)
                self.assertIn("modelContent: null", html_doc)
                self.assertIn("privateContent:", html_doc)
                self.assertNotIn("notificationActions:", html_doc)
                self.assertNotIn("todoActions:", html_doc)
                self.assertNotRegex(html_doc, r"modelContent:\s*\{")


if __name__ == "__main__":
    unittest.main()
