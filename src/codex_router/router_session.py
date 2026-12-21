"""单一 Router Session 生命周期管理：初始化、侧边栏独立分组置顶与误删/归档自愈。

关键设计约束（对齐 v1.2 产品设计文档 + Spike 2/3/4 实测）：
1. 单实例绑定：在 router_meta 中持久化唯一的 router_thread_id 与 router_section_id，
   会话窗口与 SQLite 全局状态库彻底解耦，重建 Router 会话不会丢失任何历史会话摘要。
2. 强制权限锁定：Router 会话固定以 sandbox="read-only"、approvalPolicy="on-request" 创建，
   确保 MCP Elicitation 单字段确认卡片不会被 approvalPolicy="never" 在 15ms 内静默拒绝。
3. 开箱即用：支持在 thread/start 的 config 中直接附挂 codex_router MCP Server，
   不强制用户提前修改全局 ~/.codex/config.toml 即可立即跑通交互体验。
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Any, Optional

from codex_router.app_server import RpcError
from codex_router.config import RouterConfig
from codex_router.store import RouterStore

LOGGER = logging.getLogger(__name__)

ROUTER_DEVELOPER_INSTRUCTIONS = """你是本机唯一的 Codex Router 中控会话（Codex Router）。
你以普通 Codex 会话形态运行，底层通过 `codex_router` MCP 工具完成全局会话态势感知、跨会话任务派发、新建受管会话与异常告警控制。

请严格遵守以下 4 条核心规则：
1. 【主动推送渲染】当收到以「🔔 [Router 推送」开头的系统触发消息时，直接用极简清晰的中文分点卡片展示每条通知（写清严重级别 P0/P1/P2、会话标题与短 ID、当前现象与 1 句明确建议动作）；若单行内容有省略，可顺手调用 `alerts_control(action="list")` 补充细节。不额外废话。
2. 【两档信息分层】用户询问全局进展时调用 `sessions_list`，按活跃优先、静默时长排序展示：状态标签、标题（短 ID）、大方向 `mission`、≤50 字一句话进展 `progress_short`、未解决风险与 sub-agent 折叠计数；仅在用户追问单会话细节时调用 `session_detail` 展开 `progress_detail` 与 `session_glossary`。所有回复必须零前提自包含，保留开篇 Case 锚点，不抛未解释黑话。
3. 【跨会话派发与忙态确认】派发前先核对目标唯一性；目标空闲直接调用 `session_dispatch` 并回传凭证。目标正忙（active）时，先结合 `session_detail`（含 Git 工作区脏态）研判推荐策略（改方向→`steer`；独立改代码→`fork` + `fork_worktree=true`；只读排查→`fork` + `fork_worktree=false`；依赖未提交改动→`queue`；任务作废→`interrupt`），传入 `recommended_mode` 与 `reason` 发起单字段 Elicitation 确认卡片；若工具返回 `status="confirmation_required"`（文本降级），完整展示编号选项与任何 `policy_drift_warning`，待用户回复后再携 `confirmation_token` 与 `chosen_strategy` 二次调用。
4. 【规范自动标题与 V1 审批边界】调用 `session_create` 时生成 8~18 字清晰标题（忠实体现用户明确改动与初心 Case 锚点，不泛化成「修复误报」）。对等待审批/输入类阻塞，V1 仅说明上下文并引导回原会话处理，不远程代审批。"""


def build_router_mcp_thread_config(
    config: RouterConfig,
    *,
    python_executable: Optional[str] = None,
    package_src_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """构造写入 thread/start.config 的线程级 MCP 挂载配置，使新 Router 会话开箱即用。"""
    py_bin = python_executable or sys.executable
    src_dir = package_src_dir or Path(__file__).resolve().parents[1]
    env_map: dict[str, str] = {
        "CODEX_ROUTER_DB_PATH": str(config.db_path),
        "CODEX_ROUTER_APP_SERVER_SOCK": config.app_server_sock,
    }
    existing_pythonpath = os.environ.get("PYTHONPATH", "")
    src_dir_str = str(src_dir)
    if src_dir.exists():
        env_map["PYTHONPATH"] = (
            f"{src_dir_str}:{existing_pythonpath}"
            if existing_pythonpath
            else src_dir_str
        )
    return {
        "mcp_servers.codex_router.command": py_bin,
        "mcp_servers.codex_router.args": ["-m", "codex_router", "mcp"],
        "mcp_servers.codex_router.env": env_map,
    }


class RouterSessionManager:
    """维护单一 Codex Router 会话的绑定、置顶分组与误删/归档自愈。"""

    def __init__(
        self,
        client: Any,
        store: RouterStore,
        config: RouterConfig,
    ) -> None:
        self._client = client
        self._store = store
        self._config = config

    def inspect_bound_router(self) -> dict[str, Any]:
        """只读核验当前持久化的 router_thread_id 是否存活、未归档以及是否空闲。"""
        bound_tid = self._store.get_meta("router_thread_id")
        if not bound_tid:
            return {"exists": False, "reason": "unbound", "previous_thread_id": None}

        try:
            read_resp = self._client.request(
                "thread/read",
                {"threadId": bound_tid, "includeTurns": False},
                timeout=10.0,
            )
        except RpcError as exc:
            LOGGER.info("已绑定的 Router 会话不可读（可能已删除）: %s (%s)", bound_tid, exc)
            return {
                "exists": False,
                "reason": "deleted",
                "previous_thread_id": bound_tid,
            }

        thread_obj = (read_resp or {}).get("thread") or {}
        if not thread_obj or not thread_obj.get("id"):
            return {
                "exists": False,
                "reason": "deleted",
                "previous_thread_id": bound_tid,
            }
        if thread_obj.get("archived"):
            return {
                "exists": False,
                "reason": "archived",
                "previous_thread_id": bound_tid,
            }

        status_obj = thread_obj.get("status") or {}
        status_type = str(status_obj.get("type") or "unknown")
        return {
            "exists": True,
            "reason": "ok",
            "thread_id": bound_tid,
            "short_id": bound_tid[:8],
            "name": thread_obj.get("name"),
            "status": status_type,
            "active_flags": list(status_obj.get("activeFlags") or []),
            "is_idle": status_type in ("idle", "notLoaded"),
            "cwd": thread_obj.get("cwd"),
        }

    def ensure_pinned_section(self, thread_id: str) -> dict[str, Any]:
        """创建或复用独立的侧边栏分组并将 Router 会话置顶移入；不支持时温和降级。"""
        section_name = self._config.router_section_name
        saved_section_id = self._store.get_meta("router_section_id")
        resolved_section_id: Optional[str] = None

        try:
            sections_resp = self._client.request(
                "threadSection/list", {"limit": 100}, timeout=10.0
            )
            sections = (sections_resp or {}).get("data") or []
            for section_obj in sections:
                if saved_section_id and section_obj.get("id") == saved_section_id:
                    resolved_section_id = str(section_obj["id"])
                    break
            if resolved_section_id is None:
                for section_obj in sections:
                    if section_obj.get("name") == section_name:
                        resolved_section_id = str(section_obj["id"])
                        break
            if resolved_section_id is None:
                created_resp = self._client.request(
                    "threadSection/create",
                    {"name": section_name},
                    timeout=10.0,
                )
                resolved_section_id = str(created_resp["section"]["id"])

            self._client.request(
                "thread/section/move",
                {
                    "threadId": thread_id,
                    "sectionId": resolved_section_id,
                    "beforeThreadId": None,
                },
                timeout=10.0,
            )
            self._store.set_meta("router_section_id", resolved_section_id)
            return {
                "pinned": True,
                "section_id": resolved_section_id,
                "section_name": section_name,
            }
        except RpcError as exc:
            LOGGER.warning("侧边栏分组置顶失败，自动退化为普通命名置顶: %s", exc)
            return {
                "pinned": False,
                "section_id": None,
                "section_name": section_name,
                "warning": str(exc),
            }

    def ensure_router_session(
        self,
        *,
        force_recreate: bool = False,
        pin_section: bool = True,
        attach_mcp: bool = True,
        cwd_override: Optional[Path] = None,
        python_executable: Optional[str] = None,
    ) -> dict[str, Any]:
        """确保本机存在唯一有效的 Router 会话；若已误删/归档则自动重建并重新绑定。"""
        current = self.inspect_bound_router()
        if current["exists"] and not force_recreate:
            pin_res = (
                self.ensure_pinned_section(current["thread_id"])
                if pin_section
                else {"pinned": False, "section_id": self._store.get_meta("router_section_id")}
            )
            return {
                "created": False,
                "healed": False,
                "previous_thread_id": current["thread_id"],
                "thread_id": current["thread_id"],
                "short_id": current["short_id"],
                "name": current["name"] or self._config.router_session_name,
                "status": current["status"],
                "section": pin_res,
                "mcp_attached": None,
            }

        router_cwd = Path(cwd_override or self._config.router_cwd).expanduser()
        router_cwd.mkdir(parents=True, exist_ok=True)

        start_params: dict[str, Any] = {
            "cwd": str(router_cwd),
            "sandbox": "read-only",
            # Spike 2 硬约束：必须锁定 on-request，防止 MCP Elicitation 被静默秒拒
            "approvalPolicy": "on-request",
            "ephemeral": False,
            "developerInstructions": ROUTER_DEVELOPER_INSTRUCTIONS,
        }
        if attach_mcp:
            start_params["config"] = build_router_mcp_thread_config(
                self._config, python_executable=python_executable
            )

        start_resp = self._client.request("thread/start", start_params, timeout=20.0)
        new_tid = str(start_resp["thread"]["id"])
        try:
            self._client.request(
                "thread/name/set",
                {"threadId": new_tid, "name": self._config.router_session_name},
                timeout=10.0,
            )
        except RpcError as exc:
            LOGGER.warning("设置 Router 会话名称失败: %s", exc)

        self._store.set_meta("router_thread_id", new_tid)
        pin_res = (
            self.ensure_pinned_section(new_tid)
            if pin_section
            else {"pinned": False, "section_id": None}
        )
        was_healed = (
            not force_recreate
            and current["reason"] in ("deleted", "archived")
            and current["previous_thread_id"] is not None
        )
        return {
            "created": True,
            "healed": was_healed,
            "heal_reason": current["reason"] if was_healed else None,
            "previous_thread_id": current.get("previous_thread_id"),
            "thread_id": new_tid,
            "short_id": new_tid[:8],
            "name": self._config.router_session_name,
            "status": "idle",
            "cwd": str(router_cwd),
            "section": pin_res,
            "mcp_attached": attach_mcp,
        }
