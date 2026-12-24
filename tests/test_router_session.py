"""测试单一 Router Session 生命周期：创建、内置置顶（Pinned）、旧分区安全清理、降级兜底与误删/归档自愈。"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from codex_router.app_server import RpcError
from codex_router.config import RouterConfig
from codex_router.router_session import (
    BUILTIN_PINNED_SECTION_ID,
    BUILTIN_PINNED_SECTION_NAME,
    RouterSessionManager,
)
from codex_router.store import RouterStore


class FakeRouterLifecycleClient:
    """模拟 thread/start、thread/read 与 threadSection/* RPC，验证单实例与自愈逻辑。"""

    def __init__(
        self,
        *,
        section_supported: bool = True,
        has_builtin_pinned: bool = True,
        inject_supported: bool = True,
        mcp_config_entry: dict[str, Any] | None = None,
        mcp_config_layers: list[dict[str, Any]] | None = None,
        fail_mcp_reload_rpc: bool = False,
        fail_move_with_before: bool = False,
    ) -> None:
        self.section_supported = section_supported
        self.has_builtin_pinned = has_builtin_pinned
        self.inject_supported = inject_supported
        self.mcp_config_entry = mcp_config_entry
        self.mcp_config_layers = mcp_config_layers
        self.fail_mcp_reload_rpc = fail_mcp_reload_rpc
        self.fail_move_with_before = fail_move_with_before
        self.threads: dict[str, dict[str, Any]] = {}
        self.sections: list[dict[str, Any]] = []
        self.section_orders: dict[str, list[str]] = {}
        if has_builtin_pinned:
            self.sections.append(
                {
                    "id": BUILTIN_PINNED_SECTION_ID,
                    "name": BUILTIN_PINNED_SECTION_NAME,
                    "appearance": None,
                }
            )
            self.section_orders[BUILTIN_PINNED_SECTION_ID] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._seq = 0

    def add_thread(
        self,
        thread_id: str,
        *,
        name: str | None = None,
        cwd: str = "/tmp/work",
        archived: bool = False,
        section_id: str | None = None,
    ) -> None:
        """在模拟服务端预置一个会话，并按需挂入指定分区。"""
        section_obj = next(
            (sec for sec in self.sections if sec["id"] == section_id), None
        )
        self.threads[thread_id] = {
            "id": thread_id,
            "name": name,
            "cwd": cwd,
            "archived": archived,
            "section": dict(section_obj) if section_obj else None,
            "status": {"type": "idle", "activeFlags": []},
        }
        if section_id:
            order = self.section_orders.setdefault(section_id, [])
            if thread_id not in order:
                order.append(thread_id)

    def request(
        self, method: str, params: dict[str, Any], timeout: float = 10.0
    ) -> dict[str, Any]:
        self.calls.append((method, params))
        if method == "thread/read":
            tid = params["threadId"]
            if tid not in self.threads:
                raise RpcError(method, {"code": -32004, "message": "thread not found"})
            return {"thread": self.threads[tid]}
        if method == "thread/start":
            self._seq += 1
            new_tid = f"router-inst-{self._seq:04d}"
            self.threads[new_tid] = {
                "id": new_tid,
                "name": None,
                "cwd": params["cwd"],
                "archived": False,
                "section": None,
                "status": {"type": "idle", "activeFlags": []},
            }
            return {"thread": self.threads[new_tid]}
        if method == "thread/name/set":
            self.threads[params["threadId"]]["name"] = params["name"]
            return {}
        if method == "threadSection/list":
            if not self.section_supported:
                raise RpcError(method, {"code": -32601, "message": "Method not found"})
            return {"data": list(self.sections), "nextCursor": None}
        if method == "threadSection/create":
            section_obj = {
                "id": f"sec-{len(self.sections) + 1:04d}",
                "name": params["name"],
                "appearance": None,
            }
            self.sections.append(section_obj)
            self.section_orders.setdefault(section_obj["id"], [])
            return {"section": section_obj}
        if method == "threadSection/delete":
            sec_id = params["sectionId"]
            if sec_id == BUILTIN_PINNED_SECTION_ID:
                raise RpcError(
                    method,
                    {"code": -32602, "message": "built-in pinned thread section cannot be deleted"},
                )
            self.sections = [sec for sec in self.sections if sec["id"] != sec_id]
            self.section_orders.pop(sec_id, None)
            for thread_obj in self.threads.values():
                if (thread_obj.get("section") or {}).get("id") == sec_id:
                    thread_obj["section"] = None
            return {}
        if method == "thread/section/move":
            tid = params["threadId"]
            sec_id = params.get("sectionId")
            before_tid = params.get("beforeThreadId")
            if self.fail_move_with_before and before_tid is not None:
                raise RpcError(method, {"code": -32602, "message": "beforeThreadId not in section"})
            for existing_order in self.section_orders.values():
                if tid in existing_order:
                    existing_order.remove(tid)
            section_obj = next((sec for sec in self.sections if sec["id"] == sec_id), None)
            if tid in self.threads:
                self.threads[tid]["section"] = dict(section_obj) if section_obj else None
            if sec_id is not None:
                order = self.section_orders.setdefault(sec_id, [])
                if before_tid and before_tid in order:
                    order.insert(order.index(before_tid), tid)
                else:
                    order.append(tid)
            return {}
        if method == "thread/list":
            sec_id = params.get("sectionId")
            archived_filter = params.get("archived")
            limit = int(params.get("limit") or 50)
            if sec_id is not None:
                ordered_ids = list(self.section_orders.get(sec_id, []))
            else:
                ordered_ids = list(self.threads.keys())
            items: list[dict[str, Any]] = []
            for tid in ordered_ids:
                thread_obj = self.threads.get(tid)
                if not thread_obj:
                    continue
                if archived_filter is not None and bool(thread_obj.get("archived")) != bool(
                    archived_filter
                ):
                    continue
                items.append(thread_obj)
                if len(items) >= limit:
                    break
            return {"data": items, "nextCursor": None}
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
                        "name": "openai-curated",
                        "plugins": [
                            {"id": "google-drive@openai-curated", "enabled": True},
                            {"id": "disabled-one@openai-curated", "enabled": False},
                        ],
                    },
                ]
            }
        if method == "thread/settings/update":
            return {}
        if method == "thread/resume":
            tid = params["threadId"]
            if tid not in self.threads:
                raise RpcError(method, {"code": -32004, "message": "thread not found"})
            return {"thread": self.threads[tid]}
        if method == "thread/inject_items":
            if not self.inject_supported:
                raise RpcError(method, {"code": -32601, "message": "Method not found"})
            return {}
        if method == "config/read":
            if self.fail_mcp_reload_rpc:
                raise RpcError(method, {"code": -32601, "message": "Method not found"})
            mcp_servers: dict[str, Any] = {}
            if self.mcp_config_entry is not None:
                mcp_servers["codex_router"] = dict(self.mcp_config_entry)
            resp: dict[str, Any] = {"config": {"mcp_servers": mcp_servers}}
            if self.mcp_config_layers is not None:
                resp["layers"] = self.mcp_config_layers
            return resp
        if method == "config/batchWrite":
            if self.fail_mcp_reload_rpc:
                raise RpcError(method, {"code": -32601, "message": "Method not found"})
            for edit in params.get("edits") or []:
                if (
                    edit.get("keyPath")
                    == "mcp_servers.codex_router.env.CODEX_ROUTER_MCP_REV"
                    and self.mcp_config_entry is not None
                ):
                    env = dict(self.mcp_config_entry.get("env") or {})
                    env["CODEX_ROUTER_MCP_REV"] = edit.get("value")
                    self.mcp_config_entry["env"] = env
            return {"status": "ok"}
        if method == "config/mcpServer/reload":
            if self.fail_mcp_reload_rpc:
                raise RpcError(method, {"code": -32601, "message": "Method not found"})
            return {}
        raise AssertionError(f"Unexpected RPC: {method} {params}")


class RouterSessionManagerTest(unittest.TestCase):
    """验证单实例绑定、approvalPolicy 锁定、侧边栏置顶与误删/归档自愈。"""

    def setUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp_dir.name)
        self.db_path = self.tmp_root / "state.sqlite"
        self.config = RouterConfig(
            db_path=self.db_path,
            router_cwd=self.tmp_root / "router-home",
        )
        self.store = RouterStore(self.db_path)

    def tearDown(self) -> None:
        self._tmp_dir.cleanup()

    def test_create_idempotent_reuse_and_pin_section(self) -> None:
        """首次创建锁定 on-request + 附挂 MCP + 置顶到内置 Pinned 顶部（不建独立分区）；二次调用幂等复用且不破坏排序。"""
        fake_client = FakeRouterLifecycleClient(section_supported=True)
        fake_client.add_thread(
            "pinned-existing-01",
            name="已有置顶会话",
            section_id=BUILTIN_PINNED_SECTION_ID,
        )
        manager = RouterSessionManager(fake_client, self.store, self.config)

        first = manager.ensure_router_session()
        self.assertTrue(first["created"])
        self.assertFalse(first["healed"])
        self.assertEqual(first["thread_id"], "router-inst-0001")
        self.assertTrue(first["section"]["pinned"])
        self.assertFalse(first["section"]["already_pinned"])
        self.assertEqual(first["section"]["section_id"], BUILTIN_PINNED_SECTION_ID)
        self.assertEqual(first["section"]["section_name"], BUILTIN_PINNED_SECTION_NAME)
        self.assertEqual(first["section"]["before_thread_id"], "pinned-existing-01")
        self.assertEqual(self.store.get_meta("router_thread_id"), "router-inst-0001")
        self.assertEqual(
            self.store.get_meta("router_section_id"), BUILTIN_PINNED_SECTION_ID
        )
        # 严格验证不再创建独立自定义分区，且新 Router 排在内置 Pinned 最顶部
        self.assertEqual(
            [m for m, _ in fake_client.calls if m == "threadSection/create"], []
        )
        self.assertEqual(
            fake_client.section_orders[BUILTIN_PINNED_SECTION_ID],
            ["router-inst-0001", "pinned-existing-01"],
        )

        start_calls = [params for method, params in fake_client.calls if method == "thread/start"]
        self.assertEqual(len(start_calls), 1)
        self.assertEqual(start_calls[0]["approvalPolicy"], "on-request")
        self.assertEqual(start_calls[0]["sandbox"], "read-only")
        self.assertIn("Codex Router", start_calls[0]["baseInstructions"])
        self.assertIn("严禁调用任何工具", start_calls[0]["baseInstructions"])
        self.assertIn("mcp_servers.codex_router.command", start_calls[0]["config"])
        self.assertFalse(start_calls[0]["config"]["features.shell_tool"])
        self.assertFalse(start_calls[0]["config"]["features.unified_exec"])
        self.assertFalse(start_calls[0]["config"]["features.multi_agent"])
        self.assertFalse(start_calls[0]["config"]["features.apps"])
        self.assertTrue(start_calls[0]["config"]["features.default_mode_request_user_input"])
        self.assertEqual(start_calls[0]["config"]["model_reasoning_effort"], "low")

        # 自动落盘 <router_cwd>/AGENTS.md 并通过 thread/settings/update 禁用无关插件
        agents_file = self.config.router_cwd / "AGENTS.md"
        self.assertTrue(agents_file.exists())
        self.assertIn("纯路由，不亲自干活", agents_file.read_text(encoding="utf-8"))
        settings_calls = [
            params for method, params in fake_client.calls if method == "thread/settings/update"
        ]
        self.assertEqual(len(settings_calls), 1)
        self.assertEqual(settings_calls[0]["effort"], "low")
        self.assertEqual(
            set(settings_calls[0]["disabledPluginIds"]),
            {"workspace-sync@personal", "google-drive@openai-curated"},
        )
        self.assertNotIn("codex-router@personal", settings_calls[0]["disabledPluginIds"])

        # 模拟用户手动把 Router 拖到第二个位置，二次调用应幂等复用且不覆盖用户排序
        fake_client.section_orders[BUILTIN_PINNED_SECTION_ID] = [
            "pinned-existing-01",
            "router-inst-0001",
        ]
        move_calls_before = len(
            [m for m, _ in fake_client.calls if m == "thread/section/move"]
        )
        second = manager.ensure_router_session()
        self.assertFalse(second["created"])
        self.assertEqual(second["thread_id"], "router-inst-0001")
        self.assertTrue(second["section"]["pinned"])
        self.assertTrue(second["section"]["already_pinned"])
        self.assertEqual(len(fake_client.sections), 1)
        self.assertEqual(
            len([m for m, _ in fake_client.calls if m == "thread/section/move"]),
            move_calls_before,
        )
        self.assertEqual(
            fake_client.section_orders[BUILTIN_PINNED_SECTION_ID],
            ["pinned-existing-01", "router-inst-0001"],
        )
        self.assertEqual(
            len([method for method, _ in fake_client.calls if method == "thread/start"]),
            1,
        )

    def test_self_heal_on_archived_or_deleted_preserves_managed_sessions(self) -> None:
        """Router 会话被归档或删除后自动重建并重绑，SQLite 中的历史受管会话完好无损。"""
        fake_client = FakeRouterLifecycleClient(section_supported=True)
        manager = RouterSessionManager(fake_client, self.store, self.config)
        manager.ensure_router_session()

        # 写入一条受管业务会话，确认重建 Router 不会影响全局状态库
        self.store.upsert_session_facts(
            thread_id="biz-session-001",
            parent_thread_id=None,
            name="核心业务改造",
            preview="核心业务改造",
            cwd="/repo/biz",
            git_branch="main",
            source_kind="vscode",
            status="idle",
            active_flags=[],
            active_turn_id=None,
            has_unread=False,
            last_activity_at=int(time.time()),
            consecutive_fails=0,
            last_seen_item_id="i1",
            facts={},
        )

        # 场景 1：用户误归档 Router 会话 -> 自动自愈重建
        fake_client.threads["router-inst-0001"]["archived"] = True
        healed_arch = manager.ensure_router_session()
        self.assertTrue(healed_arch["created"])
        self.assertTrue(healed_arch["healed"])
        self.assertEqual(healed_arch["heal_reason"], "archived")
        self.assertEqual(healed_arch["thread_id"], "router-inst-0002")

        # 场景 2：用户误删 Router 会话 -> 再次自愈重建
        del fake_client.threads["router-inst-0002"]
        healed_del = manager.ensure_router_session()
        self.assertTrue(healed_del["healed"])
        self.assertEqual(healed_del["heal_reason"], "deleted")
        self.assertEqual(healed_del["thread_id"], "router-inst-0003")
        self.assertEqual(self.store.get_meta("router_thread_id"), "router-inst-0003")
        self.assertIsNotNone(self.store.get_session("biz-session-001"))

    def test_section_unsupported_degrades_gracefully(self) -> None:
        """服务端不支持 threadSection/* 或无内置 Pinned 时温和降级，绝不创建独立分区。"""
        fake_client = FakeRouterLifecycleClient(section_supported=False)
        manager = RouterSessionManager(fake_client, self.store, self.config)
        res = manager.ensure_router_session()
        self.assertTrue(res["created"])
        self.assertFalse(res["section"]["pinned"])
        self.assertIn("warning", res["section"])
        self.assertEqual(
            [m for m, _ in fake_client.calls if m == "threadSection/create"], []
        )

        # 场景 2：支持 threadSection/list 但没有内置 Pinned 分区 -> 同样温和降级、不新建分区
        no_pinned_client = FakeRouterLifecycleClient(
            section_supported=True, has_builtin_pinned=False
        )
        no_pinned_client.sections.append(
            {"id": "user-sec-1", "name": "常用", "appearance": None}
        )
        no_pinned_mgr = RouterSessionManager(no_pinned_client, self.store, self.config)
        res2 = no_pinned_mgr.ensure_router_session(force_recreate=True)
        self.assertFalse(res2["section"]["pinned"])
        self.assertIn("warning", res2["section"])
        self.assertEqual(
            [m for m, _ in no_pinned_client.calls if m == "threadSection/create"], []
        )
        self.assertEqual([sec["id"] for sec in no_pinned_client.sections], ["user-sec-1"])

    def test_legacy_custom_section_migrated_and_deleted_only_when_empty(self) -> None:
        """升级迁移：自动把旧独立分区中的 Router 移入内置 Pinned，仅当旧分区彻底为空时删除。"""
        fake_client = FakeRouterLifecycleClient(section_supported=True)
        legacy_sec_id = "01a2a2b4-7001-7072-b684-4fd662dd3bce"
        fake_client.sections.append(
            {"id": legacy_sec_id, "name": "Codex Router", "appearance": None}
        )
        fake_client.section_orders[legacy_sec_id] = []
        fake_client.add_thread(
            "legacy-router-01",
            name="Codex Router",
            cwd=str(self.config.router_cwd),
            section_id=legacy_sec_id,
        )
        self.store.set_meta("router_thread_id", "legacy-router-01")
        self.store.set_meta("router_section_id", legacy_sec_id)

        manager = RouterSessionManager(fake_client, self.store, self.config)
        migrated = manager.ensure_router_session()
        self.assertFalse(migrated["created"])
        self.assertTrue(migrated["section"]["pinned"])
        self.assertEqual(migrated["section"]["section_id"], BUILTIN_PINNED_SECTION_ID)
        self.assertEqual(migrated["section"]["cleaned_legacy_section_id"], legacy_sec_id)
        self.assertEqual(
            self.store.get_meta("router_section_id"), BUILTIN_PINNED_SECTION_ID
        )
        self.assertEqual(
            [sec["id"] for sec in fake_client.sections], [BUILTIN_PINNED_SECTION_ID]
        )

        # 场景 2：旧分区中若仍有其他会话（含已归档会话），绝不误删旧分区
        non_empty_sec = "legacy-sec-with-user-thread"
        fake_client.sections.append(
            {"id": non_empty_sec, "name": "Codex Router", "appearance": None}
        )
        fake_client.add_thread(
            "archived-user-thread",
            name="历史归档会话",
            archived=True,
            section_id=non_empty_sec,
        )
        self.store.set_meta("router_section_id", non_empty_sec)
        res_keep = manager.ensure_router_session()
        self.assertTrue(res_keep["section"]["pinned"])
        self.assertNotIn("cleaned_legacy_section_id", res_keep["section"])
        self.assertIn(non_empty_sec, [sec["id"] for sec in fake_client.sections])

    def test_pin_retries_append_when_before_thread_id_rejected_and_no_pin_skips(self) -> None:
        """顶部锚点 move 竞态失败时自动退化追加置顶；pin_section=False 跳过所有分组 RPC。"""
        fake_client = FakeRouterLifecycleClient(
            section_supported=True, fail_move_with_before=True
        )
        fake_client.add_thread(
            "pinned-anchor-01",
            name="已有置顶",
            section_id=BUILTIN_PINNED_SECTION_ID,
        )
        manager = RouterSessionManager(fake_client, self.store, self.config)
        res = manager.ensure_router_session()
        self.assertTrue(res["section"]["pinned"])
        move_calls = [
            params for method, params in fake_client.calls if method == "thread/section/move"
        ]
        self.assertEqual(len(move_calls), 2)
        self.assertEqual(move_calls[0]["beforeThreadId"], "pinned-anchor-01")
        self.assertIsNone(move_calls[1]["beforeThreadId"])

        # pin_section=False 时不调用任何 threadSection/* 或 thread/section/move
        no_pin_client = FakeRouterLifecycleClient(section_supported=True)
        no_pin_mgr = RouterSessionManager(no_pin_client, self.store, self.config)
        res_no_pin = no_pin_mgr.ensure_router_session(
            force_recreate=True, pin_section=False
        )
        self.assertFalse(res_no_pin["section"]["pinned"])
        self.assertEqual(
            [
                m
                for m, _ in no_pin_client.calls
                if m.startswith("threadSection/") or m == "thread/section/move"
            ],
            [],
        )

    def test_ensure_router_loaded_applies_pruned_config_and_settings(self) -> None:
        """常驻保活加载 Router 线程时携带瘦身 features、baseInstructions 与插件裁剪。"""
        fake_client = FakeRouterLifecycleClient(section_supported=True)
        manager = RouterSessionManager(fake_client, self.store, self.config)
        created = manager.ensure_router_session()

        ok = manager.ensure_router_loaded(created["thread_id"], attach_mcp=False)
        self.assertTrue(ok)
        resume_calls = [params for method, params in fake_client.calls if method == "thread/resume"]
        self.assertEqual(len(resume_calls), 1)
        self.assertTrue(resume_calls[0]["excludeTurns"])
        self.assertFalse(resume_calls[0]["config"]["features.shell_tool"])
        self.assertTrue(resume_calls[0]["config"]["features.default_mode_request_user_input"])
        self.assertNotIn("mcp_servers.codex_router.command", resume_calls[0]["config"])

    def test_router_instructions_require_project_and_cwd_for_new_session_confirmation(self) -> None:
        """新建会话确认卡片与回执必须明确项目名与 cwd，且复用 projects_summary 目录映射。"""
        from codex_router.router_session import (
            ROUTER_BASE_INSTRUCTIONS,
            ROUTER_DEVELOPER_INSTRUCTIONS,
            ROUTER_WORKSPACE_AGENTS_MD,
        )

        for text in (ROUTER_BASE_INSTRUCTIONS, ROUTER_WORKSPACE_AGENTS_MD):
            self.assertIn("projects_summary", text)
            self.assertIn("cwd", text)
            self.assertIn("在 volc-tsa 新建会话 (Recommended)", text)
            self.assertIn("project", text)
            self.assertIn("thread_url", text)
            self.assertIn("codex://threads/", text)
            self.assertIn("?hostId=", text)
        self.assertIn("thread_url", ROUTER_DEVELOPER_INSTRUCTIONS)
        self.assertIn("?hostId=", ROUTER_DEVELOPER_INSTRUCTIONS)

    def test_router_instructions_cover_cross_session_references_and_readonly_fork_shared(
        self,
    ) -> None:
        """Router 持久化与热同步指令应完整覆盖跨会话汇总参考链接、单会话边界与只读 fork_shared。"""
        from codex_router.router_session import (
            ROUTER_BASE_INSTRUCTIONS,
            ROUTER_DEVELOPER_INSTRUCTIONS,
            ROUTER_WORKSPACE_AGENTS_MD,
            build_router_hot_sync_developer_message,
        )

        hot_sync_msg = build_router_hot_sync_developer_message()
        for text in (ROUTER_BASE_INSTRUCTIONS, ROUTER_WORKSPACE_AGENTS_MD, hot_sync_msg):
            self.assertIn("reference_thread_ids", text)
            self.assertIn("fork_shared", text)
            self.assertIn('recommended_target="new_session"', text)
        self.assertIn("referenced_sessions", ROUTER_BASE_INSTRUCTIONS)
        self.assertIn("reference_thread_ids", ROUTER_DEVELOPER_INSTRUCTIONS)

    def test_ensure_router_session_persists_thread_host_id_and_injects_mcp_env(self) -> None:
        """显式配置 thread_link_host_id 时应持久化写入 router_meta 并透传给线程级 MCP env。"""
        from codex_router.cli import build_parser
        from codex_router.router_session import build_router_mcp_thread_config

        self.config.thread_link_host_id = "remote-ssh-discovered:devbox"
        mcp_cfg = build_router_mcp_thread_config(self.config)
        self.assertEqual(
            mcp_cfg["mcp_servers.codex_router.env"]["CODEX_ROUTER_THREAD_HOST_ID"],
            "remote-ssh-discovered:devbox",
        )

        fake_client = FakeRouterLifecycleClient(section_supported=True)
        manager = RouterSessionManager(fake_client, self.store, self.config)
        manager.ensure_router_session()
        self.assertEqual(
            self.store.get_meta("thread_link_host_id"),
            "remote-ssh-discovered:devbox",
        )

        # CLI 根参数与子命令参数两种顺序均能正确解析 --thread-host-id
        parser = build_parser()
        args_sub = parser.parse_args(
            ["daemon", "--thread-host-id", "remote-ssh-discovered:devbox"]
        )
        self.assertEqual(args_sub.thread_host_id, "remote-ssh-discovered:devbox")
        args_root = parser.parse_args(
            ["--thread-host-id", "", "init-router"]
        )
        self.assertEqual(args_root.thread_host_id, "")

    def test_ensure_router_loaded_hot_syncs_stale_instructions_via_inject_items_when_idle(self) -> None:
        """旧 Router 会话在指令版本升级后，忙时跳过、空闲时经 thread/inject_items 一次性热注入最新规范。"""
        from codex_router.router_session import router_instructions_fingerprint

        fake_client = FakeRouterLifecycleClient(section_supported=True)
        manager = RouterSessionManager(fake_client, self.store, self.config)

        # 场景 1：全新创建的 Router 会话自带最新 baseInstructions，不应重复 inject_items
        created = manager.ensure_router_session()
        new_tid = created["thread_id"]
        expected_fp = f"{new_tid}:{router_instructions_fingerprint()}"
        self.assertEqual(self.store.get_meta("router_instructions_sync"), expected_fp)
        self.assertFalse(manager.needs_instruction_sync(new_tid))
        self.assertEqual(
            [p for m, p in fake_client.calls if m == "thread/inject_items"],
            [],
        )

        # 场景 2：模拟升级前创建的旧会话（router_instructions_sync 过旧）
        self.store.set_meta("router_instructions_sync", f"{new_tid}:oldhash00000000")
        self.assertTrue(manager.needs_instruction_sync(new_tid))

        # 会话正忙（active）时不注入，等待转为空闲
        fake_client.threads[new_tid]["status"] = {"type": "active", "activeFlags": []}
        ok_busy = manager.ensure_router_loaded(new_tid, attach_mcp=False)
        self.assertTrue(ok_busy)
        self.assertTrue(manager.needs_instruction_sync(new_tid))
        self.assertEqual(
            [p for m, p in fake_client.calls if m == "thread/inject_items"],
            [],
        )

        # 转回 idle 后执行热同步，应一次性注入 role=developer 指令并写入新指纹
        fake_client.threads[new_tid]["status"] = {"type": "idle", "activeFlags": []}
        synced = manager.sync_router_instructions_if_needed(new_tid)
        self.assertTrue(synced)
        self.assertFalse(manager.needs_instruction_sync(new_tid))
        self.assertEqual(self.store.get_meta("router_instructions_sync"), expected_fp)

        inject_calls = [
            params
            for method, params in fake_client.calls
            if method == "thread/inject_items"
        ]
        self.assertEqual(len(inject_calls), 1)
        self.assertEqual(inject_calls[0]["threadId"], new_tid)
        injected_item = inject_calls[0]["items"][0]
        self.assertEqual(injected_item["type"], "message")
        self.assertEqual(injected_item["role"], "developer")
        injected_text = injected_item["content"][0]["text"]
        self.assertIn("codex://threads/", injected_text)
        self.assertIn("thread_url", injected_text)

        # 再次调用应幂等跳过，不再重复注入
        synced_again = manager.sync_router_instructions_if_needed(new_tid)
        self.assertFalse(synced_again)
        self.assertEqual(
            len([p for m, p in fake_client.calls if m == "thread/inject_items"]),
            1,
        )

    def test_mcp_code_fingerprint_changes_when_python_source_changes(self) -> None:
        """源码目录任意 .py 文件内容变化时，mcp_code_fingerprint 应立即变化且长度固定为 16。"""
        from codex_router.router_session import mcp_code_fingerprint

        pkg_dir = self.tmp_root / "fake_pkg"
        pkg_dir.mkdir()
        target_py = pkg_dir / "mcp_server.py"
        target_py.write_text("VALUE = 1\n", encoding="utf-8")

        fp1 = mcp_code_fingerprint(pkg_dir)
        fp1_repeat = mcp_code_fingerprint(pkg_dir)
        self.assertEqual(len(fp1), 16)
        self.assertEqual(fp1, fp1_repeat)

        target_py.write_text("VALUE = 2\n", encoding="utf-8")
        fp2 = mcp_code_fingerprint(pkg_dir)
        self.assertNotEqual(fp1, fp2)

    def test_sync_mcp_server_defers_when_busy_updates_rev_when_idle_and_is_idempotent(self) -> None:
        """Router 忙时推迟 MCP 刷新；转空闲后先更新 CODEX_ROUTER_MCP_REV 再 reload，二次调用幂等跳过。"""
        fake_client = FakeRouterLifecycleClient(
            section_supported=True,
            mcp_config_entry={
                "command": "/usr/bin/python3",
                "args": ["-m", "codex_router", "mcp"],
                "env": {
                    "CODEX_ROUTER_DB_PATH": str(self.db_path),
                    "CODEX_ROUTER_MCP_REV": "old-rev-00000000",
                },
            },
        )
        manager = RouterSessionManager(fake_client, self.store, self.config)
        created = manager.ensure_router_session()
        router_tid = created["thread_id"]

        # 场景 1：Router 正忙（active）时必须推迟，绝不中途重启 MCP 子进程
        fake_client.threads[router_tid]["status"] = {"type": "active", "activeFlags": []}
        busy_res = manager.sync_mcp_server_if_needed(router_tid, fingerprint="fp11112222333344")
        self.assertFalse(busy_res["reloaded"])
        self.assertEqual(busy_res["reason"], "router_busy")
        self.assertIsNone(self.store.get_meta("mcp_code_fingerprint"))
        self.assertEqual(
            [m for m, _ in fake_client.calls if m in ("config/batchWrite", "config/mcpServer/reload")],
            [],
        )

        # 场景 2：Router 转为空闲后，应按 config/read -> config/batchWrite -> config/mcpServer/reload 顺序刷新
        fake_client.threads[router_tid]["status"] = {"type": "idle", "activeFlags": []}
        ok_res = manager.sync_mcp_server_if_needed(router_tid, fingerprint="fp11112222333344")
        self.assertTrue(ok_res["reloaded"])
        self.assertEqual(ok_res["reason"], "reloaded")
        self.assertTrue(ok_res["config_updated"])
        self.assertEqual(self.store.get_meta("mcp_code_fingerprint"), "fp11112222333344")
        self.assertEqual(
            fake_client.mcp_config_entry["env"]["CODEX_ROUTER_MCP_REV"],
            "fp11112222333344",
        )

        mcp_calls = [
            (m, p)
            for m, p in fake_client.calls
            if m in ("config/read", "config/batchWrite", "config/mcpServer/reload")
        ]
        self.assertEqual(
            [m for m, _ in mcp_calls],
            ["config/read", "config/batchWrite", "config/mcpServer/reload"],
        )
        batch_params = mcp_calls[1][1]
        self.assertTrue(batch_params["reloadUserConfig"])
        self.assertEqual(
            batch_params["edits"],
            [
                {
                    "keyPath": "mcp_servers.codex_router.env.CODEX_ROUTER_MCP_REV",
                    "value": "fp11112222333344",
                    "mergeStrategy": "replace",
                }
            ],
        )
        self.assertIsNone(mcp_calls[2][1])

        # 场景 3：指纹一致时再次调用应直接命中 up_to_date，不再触发任何 RPC
        calls_before = len(fake_client.calls)
        again_res = manager.sync_mcp_server_if_needed(router_tid, fingerprint="fp11112222333344")
        self.assertFalse(again_res["reloaded"])
        self.assertEqual(again_res["reason"], "up_to_date")
        self.assertEqual(len(fake_client.calls), calls_before)

    def test_sync_mcp_server_skips_batch_write_when_plugin_only_and_degrades_on_rpc_error(self) -> None:
        """未在 config.toml 配置 codex_router 时不写残缺配置块；RPC 不支持时温和降级不抛异常。"""
        # 场景 1：仅插件挂载（config.toml 无 mcp_servers.codex_router）
        plugin_only_client = FakeRouterLifecycleClient(mcp_config_entry=None)
        manager = RouterSessionManager(plugin_only_client, self.store, self.config)
        res = manager.sync_mcp_server_if_needed(None, fingerprint="fp_plugin_only_01")
        self.assertTrue(res["reloaded"])
        self.assertFalse(res["config_updated"])
        self.assertEqual(
            [
                m
                for m, _ in plugin_only_client.calls
                if m in ("config/read", "config/batchWrite", "config/mcpServer/reload")
            ],
            ["config/read", "config/mcpServer/reload"],
        )
        self.assertEqual(self.store.get_meta("mcp_code_fingerprint"), "fp_plugin_only_01")

        # 场景 2：旧版 app-server 报 RpcError 时温和降级且不污染已记录指纹
        failing_client = FakeRouterLifecycleClient(fail_mcp_reload_rpc=True)
        failing_manager = RouterSessionManager(failing_client, self.store, self.config)
        err_res = failing_manager.sync_mcp_server_if_needed(None, fingerprint="fp_new_needs_rpc")
        self.assertFalse(err_res["reloaded"])
        self.assertEqual(err_res["reason"], "rpc_error")
        self.assertEqual(self.store.get_meta("mcp_code_fingerprint"), "fp_plugin_only_01")

    def test_install_router_workspace_config_isolates_project_mcp_and_prunes_global(self) -> None:
        """安装配置维护应落盘项目级 .codex/config.toml、添加信任项并清理全局残留 codex_router MCP。"""
        import tomllib

        from codex_router.router_session import install_router_workspace_config

        router_dir = self.tmp_root / "router_ws"
        user_cfg_path = self.tmp_root / "user_config.toml"
        user_cfg_path.write_text(
            '# 用户自定义注释\n'
            'model = "gpt-6-sol"\n\n'
            '[projects."/tmp/other"]\n'
            'trust_level = "trusted"\n\n'
            '[mcp_servers.botmux]\n'
            'command = "/usr/local/bin/botmux"\n\n'
            '[mcp_servers.codex_router]\n'
            'command = "/old/python"\n'
            'args = ["-m", "codex_router", "mcp"]\n\n'
            '[mcp_servers.codex_router.env]\n'
            'CODEX_ROUTER_DB_PATH = "/old/state.sqlite"\n'
            'CODEX_ROUTER_MCP_REV = "oldrev"\n\n'
            '[mcp_servers.faultscout]\n'
            'url = "https://example.invalid/mcp"\n',
            encoding="utf-8",
        )
        cfg = RouterConfig(
            db_path=router_dir / "state.sqlite",
            router_cwd=router_dir,
            thread_link_host_id="remote-ssh-discovered:devbox",
        )
        res1 = install_router_workspace_config(
            cfg,
            router_cwd=router_dir,
            user_config_path=user_cfg_path,
            prune_global_mcp=True,
            python_executable="/usr/bin/python3",
            code_fingerprint="fp_isolated_0001",
        )

        self.assertTrue(res1["pruned_global_mcp"])
        self.assertTrue(Path(res1["agents_md_path"]).exists())
        proj_cfg_path = Path(res1["project_config_path"])
        self.assertEqual(proj_cfg_path, router_dir / ".codex" / "config.toml")
        self.assertTrue(proj_cfg_path.exists())

        proj_data = tomllib.loads(proj_cfg_path.read_text(encoding="utf-8"))
        proj_entry = proj_data["mcp_servers"]["codex_router"]
        self.assertEqual(proj_entry["command"], "/usr/bin/python3")
        self.assertEqual(proj_entry["args"], ["-m", "codex_router", "mcp"])
        self.assertEqual(proj_entry["env"]["CODEX_ROUTER_CWD"], str(router_dir.resolve()))
        self.assertEqual(proj_entry["env"]["CODEX_ROUTER_MCP_REV"], "fp_isolated_0001")
        self.assertEqual(
            proj_entry["env"]["CODEX_ROUTER_THREAD_HOST_ID"],
            "remote-ssh-discovered:devbox",
        )

        user_text = user_cfg_path.read_text(encoding="utf-8")
        self.assertIn("# 用户自定义注释", user_text)
        user_data = tomllib.loads(user_text)
        self.assertNotIn("codex_router", user_data.get("mcp_servers", {}))
        self.assertIn("botmux", user_data.get("mcp_servers", {}))
        self.assertIn("faultscout", user_data.get("mcp_servers", {}))
        self.assertEqual(
            user_data["projects"][str(router_dir.resolve())]["trust_level"],
            "trusted",
        )

        # 重复运行必须幂等，不重复追加信任表也不破坏文件
        res2 = install_router_workspace_config(
            cfg,
            router_cwd=router_dir,
            user_config_path=user_cfg_path,
            prune_global_mcp=True,
            python_executable="/usr/bin/python3",
            code_fingerprint="fp_isolated_0001",
        )
        self.assertFalse(res2["pruned_global_mcp"])
        self.assertEqual(res2["added_trusted_projects"], [])
        self.assertEqual(user_cfg_path.read_text(encoding="utf-8"), user_text)

    def test_sync_mcp_server_writes_rev_to_project_config_layer_not_global(self) -> None:
        """codex_router 来自项目级 .codex/config.toml 时，应直接原子写回项目文件而非调 config/batchWrite（app-server 禁止写项目层）。"""
        import tomllib

        router_dir = self.tmp_root / "router_ws_sync"
        dot_codex = router_dir / ".codex"
        dot_codex.mkdir(parents=True, exist_ok=True)
        proj_cfg_file = dot_codex / "config.toml"
        proj_cfg_file.write_text(
            '# 保留项目注释\n'
            '[custom_section]\n'
            'flag = true\n\n'
            '[mcp_servers.codex_router]\ncommand = "/usr/bin/python3"\n',
            encoding="utf-8",
        )

        entry = {
            "command": "/usr/bin/python3",
            "args": ["-m", "codex_router", "mcp"],
            "env": {
                "CODEX_ROUTER_CWD": str(router_dir.resolve()),
                "CODEX_ROUTER_MCP_REV": "old-rev-project",
                "CUSTOM_KEEP": "yes",
            },
        }
        fake_client = FakeRouterLifecycleClient(
            mcp_config_entry=entry,
            mcp_config_layers=[
                {
                    "name": {"type": "project", "dotCodexFolder": str(dot_codex)},
                    "disabledReason": None,
                    "config": {"mcp_servers": {"codex_router": entry}},
                },
                {
                    "name": {"type": "user", "file": str(self.tmp_root / "global.toml")},
                    "disabledReason": None,
                    "config": {"mcp_servers": {}},
                },
            ],
        )
        cfg = RouterConfig(db_path=self.db_path, router_cwd=router_dir)
        manager = RouterSessionManager(fake_client, self.store, cfg)
        res = manager.sync_mcp_server_if_needed(None, fingerprint="fp_proj_99887766")
        self.assertTrue(res["reloaded"])
        self.assertTrue(res["config_updated"])

        read_call = next(p for m, p in fake_client.calls if m == "config/read")
        self.assertEqual(read_call.get("cwd"), str(router_dir))
        self.assertTrue(read_call.get("includeLayers"))

        batch_calls = [p for m, p in fake_client.calls if m == "config/batchWrite"]
        self.assertEqual(batch_calls, [])
        reload_calls = [m for m, _ in fake_client.calls if m == "config/mcpServer/reload"]
        self.assertEqual(len(reload_calls), 1)

        updated_data = tomllib.loads(proj_cfg_file.read_text(encoding="utf-8"))
        self.assertTrue(updated_data["custom_section"]["flag"])
        self.assertEqual(
            updated_data["mcp_servers"]["codex_router"]["env"]["CODEX_ROUTER_MCP_REV"],
            "fp_proj_99887766",
        )
        self.assertEqual(
            updated_data["mcp_servers"]["codex_router"]["env"]["CUSTOM_KEEP"],
            "yes",
        )

    def test_cli_install_config_only_maintains_isolated_files(self) -> None:
        """codex-router install --config-only --no-reload 应可离线独立完成目录配置与全局清理。"""
        from codex_router.cli import main as cli_main

        router_dir = self.tmp_root / "cli_router_dir"
        user_cfg = self.tmp_root / "cli_user_config.toml"
        user_cfg.write_text('[mcp_servers.codex_router]\ncommand = "py"\n', encoding="utf-8")
        rc = cli_main(
            [
                "install",
                "--config-only",
                "--no-reload",
                "--db",
                str(router_dir / "state.sqlite"),
                "--cwd",
                str(router_dir),
                "--codex-config",
                str(user_cfg),
            ]
        )
        self.assertEqual(rc, 0)
        self.assertTrue((router_dir / ".codex" / "config.toml").exists())
        self.assertTrue((router_dir / "AGENTS.md").exists())
        self.assertNotIn("[mcp_servers.codex_router]", user_cfg.read_text(encoding="utf-8"))

    def test_inspect_router_thread_detects_archived_by_rollout_path(self) -> None:
        """即便 thread/read 不返回 archived 布尔键，inspect_bound_router 也应通过 archived_sessions 路径识别并自愈。"""
        fake_client = FakeRouterLifecycleClient()
        manager = RouterSessionManager(fake_client, self.store, self.config)
        created = manager.ensure_router_session(pin_section=False)
        old_tid = created["thread_id"]
        # 模拟真实 app-server 返回：无 archived 字段，但 rollout path 已移至 archived_sessions
        fake_client.threads[old_tid].pop("archived", None)
        fake_client.threads[old_tid]["path"] = (
            f"/home/u/.codex/archived_sessions/rollout-{old_tid}.jsonl"
        )

        inspected = manager.inspect_bound_router()
        self.assertFalse(inspected["exists"])
        self.assertEqual(inspected["reason"], "archived")

        healed = manager.ensure_router_session(pin_section=False)
        self.assertTrue(healed["created"])
        self.assertTrue(healed["healed"])
        self.assertEqual(healed["heal_reason"], "archived")
        self.assertNotEqual(healed["thread_id"], old_tid)

    def test_router_instructions_cover_archived_session_workflow(self) -> None:
        """Router 持久化指令与 AGENTS.md 均应明确指导归档会话检索、只读核对与自动取消归档派发。"""
        from codex_router.router_session import (
            ROUTER_BASE_INSTRUCTIONS,
            ROUTER_DEVELOPER_INSTRUCTIONS,
            ROUTER_WORKSPACE_AGENTS_MD,
        )

        for text in (
            ROUTER_BASE_INSTRUCTIONS,
            ROUTER_DEVELOPER_INSTRUCTIONS,
            ROUTER_WORKSPACE_AGENTS_MD,
        ):
            self.assertIn('scope="archived"', text)
            self.assertIn("取消归档", text)

    def test_router_instructions_ignore_visualization_state_snapshots(self) -> None:
        """Router 指令、热同步消息与 SKILL 必须显式忽略历史 visualization_state_* 快照，只执行真实卡片回传消息。"""
        from pathlib import Path
        from codex_router.router_session import (
            ROUTER_BASE_INSTRUCTIONS,
            ROUTER_DEVELOPER_INSTRUCTIONS,
            ROUTER_WORKSPACE_AGENTS_MD,
            build_router_hot_sync_developer_message,
        )

        skill_text = (
            Path(__file__).resolve().parents[1]
            / "plugin"
            / "skills"
            / "codex-router"
            / "SKILL.md"
        ).read_text(encoding="utf-8")

        for name, text in (
            ("base", ROUTER_BASE_INSTRUCTIONS),
            ("developer", ROUTER_DEVELOPER_INSTRUCTIONS),
            ("agents_md", ROUTER_WORKSPACE_AGENTS_MD),
            ("hot_sync", build_router_hot_sync_developer_message()),
            ("skill", skill_text),
        ):
            with self.subTest(target=name):
                self.assertIn("visualization_state_", text)
                self.assertIn('kind":"message"', text)


if __name__ == "__main__":
    unittest.main()
