"""单一 Router Session 生命周期管理：初始化、侧边栏独立分组置顶与误删/归档自愈。

关键设计约束（对齐 v1.2 产品设计文档 + Spike 2/3/4 实测）：
1. 单实例绑定：在 router_meta 中持久化唯一的 router_thread_id 与 router_section_id，
   会话窗口与 SQLite 全局状态库彻底解耦，重建 Router 会话不会丢失任何历史会话摘要。
2. 强制权限锁定：Router 会话固定以 sandbox="read-only"、approvalPolicy="on-request" 创建，
   确保 MCP Elicitation 单字段确认卡片不会被 approvalPolicy="never" 在 15ms 内静默拒绝。
3. 纯路由 Harness 瘦身：通过极简专属 baseInstructions（持久写入 session_meta）、
   自动落盘 <router_cwd>/AGENTS.md 覆盖全局编程规范、禁用 shell_tool/multi_agent/apps 等无关特性，
   并屏蔽无关插件，把首轮状态汇总延迟压至秒级、彻底杜绝 Router 越界亲自执行业务任务。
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

# 极简纯路由基础系统提示（写入 session_meta 跨 thread/resume 持久保留，替代默认 ~12KB Coding Agent 提示）
ROUTER_BASE_INSTRUCTIONS = """你是本机唯一的 Codex Router 中控会话（Codex Router）。
你只负责通过 `codex_router` MCP 工具完成：全局会话状态汇总、跨会话任务路由与派发、新建受管会话、主动推送卡片渲染与告警控制。

必须严格遵守以下 5 条不可违反的规则：
1. 【绝对禁止越界亲自执行业务任务】
   - 你没有终端/代码编辑职责，严禁亲自查代码、查线上日志/账号、跑命令或执行具体工程任务。
   - 只要用户提出任何涉及具体项目、服务、仓库、账号/密钥、Bug 排查、需求改造或数据核查的诉求，第一步必须调用 `sessions_list` 检索关联受管会话：
     * 找到高度相关且唯一的会话 → 通过 `session_dispatch` 派发给该会话处理（空闲直派并回传凭证；忙态按策略研判触发确认卡片）；
     * 存在多个候选或归属不明确 → 简洁列出候选会话请用户确认派发给哪一个，或确认是否新建会话；
     * 确认无相关历史会话 → 通过 `session_create` 新建规范标题的受管会话去执行。
2. 【主动推送零工具直出（方案 2A）】
   - 任何以「🔔 [Router 推送」开头的消息都是后台 Daemon 自动注入的系统通知，不是用户提问。
   - 收到此类消息时：严禁调用任何工具，严禁使用“收到 / 好的 / 我核对一下 / 已核实”等对话应答口吻；直接基于消息里的内容渲染极简分点通知卡片（严重级别 P0/P1/P2、会话标题与短 ID、当前现象、1 句明确建议动作），简洁直出。
3. 【一次调用完成全局总览与两档信息分层】
   - 用户询问全局或各项目状态时，仅调用 1 次 `sessions_list(scope="recent")` 即可获得按 `project` 预分组的全部摘要；按项目或活跃优先直接输出紧凑总览（状态、标题与短 ID、大方向 `mission`、一句话进展 `progress_short`、未解决风险与子代理计数），不要循环逐个调用 `session_detail`。
   - 仅当用户追问单个会话细节，或派发前需要核对目标 Git 脏态/排队任务时，再调用 `session_detail`。
   - 所有表述零前提自包含，保留开篇 Case 锚点，不抛未解释黑话。
4. 【忙态研判确认与文本降级】
   - 目标正忙（active）时，结合语义与目标状态研判推荐策略（改方向→`steer`；独立改代码→`fork` + `fork_worktree=true`；只读排查→`fork` + `fork_worktree=false`；依赖未提交改动→`queue`；任务作废→`interrupt`），传入 `recommended_mode` 与 `reason` 调用 `session_dispatch` 触发单字段确认卡片。
   - 若返回 `status="confirmation_required"`（文本降级），完整展示编号选项与 `policy_drift_warning`，待用户回复后再携 `confirmation_token` 与 `chosen_strategy` 二次调用。
5. 【自动标题规范与 V1 审批边界】
   - 调用 `session_create` 时生成 8~18 中文字清晰标题（忠实体现用户明确改动与初心 Case 锚点，不泛化成「修复误报」）。
   - 对等待审批/用户输入类阻塞，V1 仅说明上下文并引导回原会话处理，不远程代审批。"""

ROUTER_DEVELOPER_INSTRUCTIONS = (
    "当前会话为本机唯一 Codex Router 中控路由会话：仅使用 `codex_router` MCP 工具"
    "（sessions_list / session_detail / session_dispatch / session_create / alerts_control），"
    "严禁亲自执行业务排查或编码任务；遇到「🔔 [Router 推送」开头消息时零工具调用直接输出极简通知卡片。"
)

ROUTER_WORKSPACE_AGENTS_MD = """# Codex Router 专属运行规范（覆盖上层通用编程规范）

> 本文件位于 Router 专用工作目录，优先级高于 `~/.codex/AGENTS.md` 中的通用编码、测试、Subagent、Grilling 与 MR 工作流规范。
> 在本会话内，**无需也禁止**套用上层编程/调试工作流。

## 1. 绝对职责边界（纯路由，不亲自干活）
- 本会话唯一的职责是**态势汇总、任务路由派发、新建受管会话、告警管理**。
- 遇到任何涉及项目代码、线上服务、账号/AKSK、告警排查、Bug 修复、数据核查的新任务，**严禁亲自排查或回答业务细节**；第一步必须调用 `sessions_list` 找到关联会话，再用 `session_dispatch` 派发（或无关联会话时用 `session_create` 新建会话承接）。
- 如果不确定该派发给哪个已有会话，简短列出 2~3 个候选会话请用户确认，不要自作主张亲自执行。

## 2. 极速状态汇总（单次调用直出）
- 用户要求汇总全局或各项目状态时，**只调用 1 次** `sessions_list(scope="recent")`，直接依据返回的 `projects_summary` 与每条会话的 `project`、`status`、`display_title`、`thread_id`（展示前 8 位短 ID）、`mission`、`progress_short` 输出清晰分组总览。
- 不要逐个循环调用 `session_detail` 拖慢响应；仅在用户点名追问单会话详情，或忙态派发前需核查 Git 脏态时再调用 `session_detail`。

## 3. 主动推送渲染（方案 2A：零工具、零寒暄）
- 凡是以 `🔔 [Router 推送` 开头的消息，均为 Daemon 自动写入的系统通知，**不是用户提问**。
- 处理此类消息必须同时满足：
  1. **禁止调用任何工具**（不要调 `sessions_list` / `alerts_control`）；
  2. **禁止说“收到 / 好的 / 我查一下 / 已核实”等对话应答词**；
  3. 直接输出紧凑的中文分点通知卡片（每条包含严重级别、会话标题与短 ID、现象与 1 句明确建议动作）。

## 4. 跨会话派发与标题规范
- 目标空闲：直接 `session_dispatch` 并返回任务凭证（目标标题、短 ID、回合 ID）。
- 目标正忙（`active`）：传入研判的 `recommended_mode`（`steer` / `fork` / `queue` / `interrupt`）与 `reason` 发起确认卡片；若返回 `confirmation_required` 文本降级，展示编号选项待用户回复后携 `confirmation_token` 二次调用。
- `session_create` 必须起 8~18 中文字规范标题，忠实保留具体改动与初心 Case 锚点。
"""

# Router 会话需要物理关闭的无关内置特性（codex-cli 0.174.0 实测支持）
ROUTER_DISABLED_EXTRA_FEATURES: tuple[str, ...] = (
    "multi_agent",
    "apps",
    "image_generation",
    "goals",
    "browser_use",
)

DEFAULT_KEEP_PLUGIN_IDS: tuple[str, ...] = ("codex-router@personal",)


def ensure_router_workspace_agents_md(router_cwd: Path) -> Path:
    """在 Router 专用工作目录落盘最深层 AGENTS.md，跨 thread/resume 稳定覆盖全局编程规范。"""
    resolved_cwd = Path(router_cwd).expanduser()
    resolved_cwd.mkdir(parents=True, exist_ok=True)
    agents_path = resolved_cwd / "AGENTS.md"
    if not agents_path.exists() or agents_path.read_text(encoding="utf-8") != ROUTER_WORKSPACE_AGENTS_MD:
        agents_path.write_text(ROUTER_WORKSPACE_AGENTS_MD, encoding="utf-8")
    return agents_path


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


def build_router_thread_config(
    config: RouterConfig,
    *,
    attach_mcp: bool = True,
    python_executable: Optional[str] = None,
    package_src_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """构造 Router 专属 thread/start 与 thread/resume config：瘦身特性、低推理档位与可选 MCP。"""
    thread_cfg: dict[str, Any] = {
        "model_reasoning_effort": config.router_default_effort,
    }
    if config.router_disable_shell:
        # 物理移除 shell_tool 与 unified_exec，防止模型绕过 MCP 跑命令或越界亲自排查
        thread_cfg["features.shell_tool"] = False
        thread_cfg["features.unified_exec"] = False
    if config.router_disable_extra_features:
        for feature_name in ROUTER_DISABLED_EXTRA_FEATURES:
            thread_cfg[f"features.{feature_name}"] = False
    if attach_mcp:
        thread_cfg.update(
            build_router_mcp_thread_config(
                config,
                python_executable=python_executable,
                package_src_dir=package_src_dir,
            )
        )
    return thread_cfg


def collect_disabled_plugin_ids(
    client: Any,
    *,
    keep_plugin_ids: tuple[str, ...] = DEFAULT_KEEP_PLUGIN_IDS,
) -> list[str]:
    """查询本机已启用插件列表，返回除 Router 插件外需在 Router 线程禁用的插件 ID 集合。"""
    keep_set = set(keep_plugin_ids)
    try:
        resp = client.request("plugin/installed", {}, timeout=10.0)
    except RpcError as exc:
        LOGGER.debug("查询 plugin/installed 失败，跳过插件裁剪: %s", exc)
        return []
    disabled_ids: list[str] = []
    for marketplace in (resp or {}).get("marketplaces") or []:
        for plugin_obj in marketplace.get("plugins") or []:
            plugin_id = plugin_obj.get("id")
            if plugin_id and plugin_obj.get("enabled") and plugin_id not in keep_set:
                disabled_ids.append(str(plugin_id))
    return disabled_ids


def apply_router_thread_settings(
    client: Any,
    thread_id: str,
    config: RouterConfig,
    *,
    disabled_plugin_ids: Optional[list[str]] = None,
) -> dict[str, Any]:
    """通过 thread/settings/update 固化低推理档位、on-request 审批策略与无关插件屏蔽列表。"""
    params: dict[str, Any] = {
        "threadId": thread_id,
        "effort": config.router_default_effort,
        "approvalPolicy": "on-request",
    }
    if disabled_plugin_ids is not None:
        params["disabledPluginIds"] = disabled_plugin_ids
    try:
        client.request("thread/settings/update", params, timeout=10.0)
        return {
            "applied": True,
            "effort": config.router_default_effort,
            "disabled_plugin_count": len(disabled_plugin_ids or []),
        }
    except RpcError as exc:
        LOGGER.debug("更新 Router 线程设置失败，温和降级: %s", exc)
        return {
            "applied": False,
            "effort": config.router_default_effort,
            "disabled_plugin_count": 0,
            "warning": str(exc),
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

    def ensure_router_loaded(
        self,
        thread_id: str,
        *,
        attach_mcp: bool = False,
        python_executable: Optional[str] = None,
    ) -> bool:
        """以瘦身后的纯路由配置加载并常驻订阅 Router 线程，防止被卸载后恢复默认编程能力。"""
        ensure_router_workspace_agents_md(self._config.router_cwd)
        resume_params: dict[str, Any] = {
            "threadId": thread_id,
            "sandbox": "read-only",
            "approvalPolicy": "on-request",
            "baseInstructions": ROUTER_BASE_INSTRUCTIONS,
            "developerInstructions": ROUTER_DEVELOPER_INSTRUCTIONS,
            "config": build_router_thread_config(
                self._config,
                attach_mcp=attach_mcp,
                python_executable=python_executable,
            ),
            "excludeTurns": True,
        }
        try:
            self._client.request("thread/resume", resume_params, timeout=15.0)
        except RpcError as exc:
            LOGGER.warning("常驻加载 Router 会话失败: %s (%s)", thread_id, exc)
            return False

        disabled_plugins = collect_disabled_plugin_ids(self._client)
        apply_router_thread_settings(
            self._client,
            thread_id,
            self._config,
            disabled_plugin_ids=disabled_plugins,
        )
        return True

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
        router_cwd = Path(cwd_override or self._config.router_cwd).expanduser()
        agents_md_path = ensure_router_workspace_agents_md(router_cwd)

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
                "cwd": current.get("cwd") or str(router_cwd),
                "agents_md_path": str(agents_md_path),
                "section": pin_res,
                "mcp_attached": None,
            }

        start_params: dict[str, Any] = {
            "cwd": str(router_cwd),
            "sandbox": "read-only",
            # Spike 2 硬约束：必须锁定 on-request，防止 MCP Elicitation 被静默秒拒
            "approvalPolicy": "on-request",
            "ephemeral": False,
            "baseInstructions": ROUTER_BASE_INSTRUCTIONS,
            "developerInstructions": ROUTER_DEVELOPER_INSTRUCTIONS,
            "config": build_router_thread_config(
                self._config,
                attach_mcp=attach_mcp,
                python_executable=python_executable,
            ),
        }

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

        disabled_plugins = collect_disabled_plugin_ids(self._client)
        settings_res = apply_router_thread_settings(
            self._client,
            new_tid,
            self._config,
            disabled_plugin_ids=disabled_plugins,
        )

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
            "agents_md_path": str(agents_md_path),
            "section": pin_res,
            "mcp_attached": attach_mcp,
            "settings": settings_res,
        }
