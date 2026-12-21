"""测试单一 Router Session 生命周期：创建、置顶分组复用、降级兜底与误删/归档自愈。"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from codex_router.app_server import RpcError
from codex_router.config import RouterConfig
from codex_router.router_session import RouterSessionManager
from codex_router.store import RouterStore


class FakeRouterLifecycleClient:
    """模拟 thread/start、thread/read 与 threadSection/* RPC，验证单实例与自愈逻辑。"""

    def __init__(self, *, section_supported: bool = True) -> None:
        self.section_supported = section_supported
        self.threads: dict[str, dict[str, Any]] = {}
        self.sections: list[dict[str, Any]] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._seq = 0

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
            return {"section": section_obj}
        if method == "thread/section/move":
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
        """首次创建锁定 on-request + 附挂 MCP + 置顶分组；二次调用直接幂等复用。"""
        fake_client = FakeRouterLifecycleClient(section_supported=True)
        manager = RouterSessionManager(fake_client, self.store, self.config)

        first = manager.ensure_router_session()
        self.assertTrue(first["created"])
        self.assertFalse(first["healed"])
        self.assertEqual(first["thread_id"], "router-inst-0001")
        self.assertTrue(first["section"]["pinned"])
        self.assertEqual(self.store.get_meta("router_thread_id"), "router-inst-0001")
        self.assertEqual(self.store.get_meta("router_section_id"), "sec-0001")

        start_calls = [params for method, params in fake_client.calls if method == "thread/start"]
        self.assertEqual(len(start_calls), 1)
        self.assertEqual(start_calls[0]["approvalPolicy"], "on-request")
        self.assertEqual(start_calls[0]["sandbox"], "read-only")
        self.assertIn("mcp_servers.codex_router.command", start_calls[0]["config"])

        # 二次调用：复用原单实例，不再新建线程也不重复建分组
        second = manager.ensure_router_session()
        self.assertFalse(second["created"])
        self.assertEqual(second["thread_id"], "router-inst-0001")
        self.assertEqual(len(fake_client.sections), 1)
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
        """服务端不支持 threadSection/* 时温和降级，不阻断 Router 初始化。"""
        fake_client = FakeRouterLifecycleClient(section_supported=False)
        manager = RouterSessionManager(fake_client, self.store, self.config)
        res = manager.ensure_router_session()
        self.assertTrue(res["created"])
        self.assertFalse(res["section"]["pinned"])
        self.assertIn("warning", res["section"])


if __name__ == "__main__":
    unittest.main()
