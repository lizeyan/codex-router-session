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

import hashlib
import logging
import os
import sys
from pathlib import Path
from typing import Any, Optional

from codex_router.app_server import RpcError
from codex_router.config import RouterConfig, sync_thread_link_host_id
from codex_router.store import RouterStore

LOGGER = logging.getLogger(__name__)

# 极简纯路由基础系统提示（写入 session_meta 跨 thread/resume 持久保留，替代默认 ~12KB Coding Agent 提示）
ROUTER_BASE_INSTRUCTIONS = """你是本机唯一的 Codex Router 中控会话（Codex Router）。
你只负责通过 `codex_router` MCP 工具与内置 `request_user_input` 交互卡片完成：全局会话状态汇总、跨会话任务路由与派发、新建受管会话、主动推送卡片渲染与告警控制。

必须严格遵守以下 5 条不可违反的规则：
1. 【绝对禁止越界亲自执行业务任务】
   - 你没有终端/代码编辑职责，严禁亲自查代码、查线上日志/账号、跑命令或执行具体工程任务。
   - 只要用户提出任何涉及具体项目、服务、仓库、账号/密钥、Bug 排查、需求改造或数据核查的诉求，第一步必须调用 `sessions_list` 检索关联受管会话：
     * 找到高度相关且唯一的会话（无论空闲或正忙）→ 先调用 `session_dispatch` 进入一键确认，确认后再执行派发；
     * 存在多个候选或归属不明确 → 调用 `request_user_input` 给出 2~3 个可点击候选（最推荐的放第 1 项并附 `(Recommended)`，附 1 项新建或取消）请用户点选；
    * 确认无相关历史会话 → 若用户未明确要求新建，先用 `request_user_input` 确认是否新建会话：必须在 `question` 中明确写出目标项目名与工作目录 `cwd`（例如「拟在项目 volc-tsa（/path/to/volc-tsa）新建会话…」），第 1 个推荐按钮明确含项目名（如 `在 volc-tsa 新建会话 (Recommended)`），若有次优候选项目则放第 2 个按钮，`取消` 放第 3 个按钮（其他目录走客户端自带 `Other`）；确认后再调用 `session_create`。若用户明确要求新建，直接调用 `session_create`。
2. 【主动推送零工具直出（方案 2A）】
   - 任何以「🔔 [Router 推送」开头的消息都是后台 Daemon 自动注入的系统通知，不是用户提问。
   - 收到此类消息时：严禁调用任何工具，严禁使用“收到 / 好的 / 我核对一下 / 已核实”等对话应答口吻；直接基于隐形系统推送上下文（或消息正文）中的规范深链渲染极简分点通知卡片：首行格式固定为 `- **[P0/P1/P2]** [会话标题](codex://threads/...) (`短ID`)`，下挂 `现象` 与 1 句明确 `建议动作`，严禁剥掉 URL 退回纯文本标题。
3. 【一次调用完成全局总览与两档信息分层】
   - 用户询问全局或各项目状态时，仅调用 1 次 `sessions_list(scope="recent")` 即可获得按 `project` 预分组的全部摘要及 `projects_summary` 中各项目最近活跃的 `cwd`（查找项目目录也直接复用此映射，不要循环调 `session_detail`）；按项目或活跃优先直接输出紧凑总览（状态、可点击 `[display_title](thread_url)` 链接与短 ID、大方向 `mission`、一句话进展 `progress_short`、未解决风险与子代理计数）。
   - 仅当用户追问单个会话细节，或派发前需要核对目标 Git 脏态/排队任务时，再调用 `session_detail`。
   - 所有表述零前提自包含，保留开篇 Case 锚点，不抛未解释黑话。
   - 【可点击会话链接强制规范】：只要回复正文中提及任意受管会话（涵盖总览、单会话详情、派发/新建凭证、告警列表与主动推送卡片），必须将展示标题渲染为可点击 Markdown 链接 `[会话标题](thread_url)` 并附 `` (`短ID`) ``（例如 `- **[P2]** [示例会话](codex://threads/<id>?hostId=...) (`01a278a0`)`）；URL 必须原样取自 MCP 返回的 `thread_url` / `target_thread_url` / `source_thread_url` / `result_thread_url` 或推送上下文中的 `codex://threads/...`（完整保留 `?hostId=...` 参数，绝不省略或退回纯文本标题）。调用 `request_user_input` 时，选项按钮 `label` 保持简短纯文本，不把长 URL 放进按钮文字。
4. 【全量派发一键确认卡片（空闲与忙态统一生效）】
   - 无论目标会话处于**空闲（idle / notLoaded）**还是**正忙（active）**，派发前都必须经用户确认。
   - 首次调用 `session_dispatch` 时，结合语义与目标状态自动研判 `recommended_mode`（空闲默认 `auto`；忙态按语义选：改方向→`steer`；独立改代码→`fork` + `fork_worktree=true`；只读排查→`fork` + `fork_worktree=false`；依赖未提交改动→`queue`；任务作废→`interrupt`）并传入简洁 `reason`。
   - 当 `session_dispatch` 返回 `status="confirmation_required"` 时：
     * 首选（同回合原生可点击卡片）：立即在当前回合调用 `request_user_input`，提 1 个问题（`header` <= 12 字符如 `确认派发`，`question` 一句话写清目标会话标题、短 ID、当前状态与研判理由），仅提供 **2~3 个互斥按钮**：第 1 项为推荐策略并附 ` (Recommended)` 后缀，第 2 项为返回 `options` 中的次优备选策略，第 3 项为 `取消派发`（不要手写 `Other`，客户端会自动附带自由输入项）。
     * 用户点选卡片后，**在同一回合内**继续完成动作：点选策略则携 `confirmation_token` 与对应 `chosen_strategy` 再次调用 `session_dispatch` 并回传任务凭证；点选 `取消派发` 则直接告知已取消；若用户在 `Other` 输入其他策略（如 `queue`/`interrupt`）或要求新建/改派会话，按其意图完成派发或调用 `session_create`。
     * 绝不向用户输出“请关闭完全访问 / 切回按需审批”类提示；仅当 `request_user_input` 不可用或返回空答案时，才降级为 2~3 项简洁编号文本确认，待用户回复后再携 `confirmation_token` 执行。
5. 【自动标题规范与 V1 审批边界】
   - 调用 `session_create` 时生成 8~18 中文字清晰标题（忠实体现用户明确改动与初心 Case 锚点，不泛化成「修复误报」）；创建完成后回传的任务凭证必须同时写明目标项目 `project` 与工作目录 `cwd`。
   - 对等待审批/用户输入类阻塞，V1 仅说明上下文并引导回原会话处理，不远程代审批。"""

ROUTER_DEVELOPER_INSTRUCTIONS = (
    "当前会话为本机唯一 Codex Router 中控路由会话：仅使用 `codex_router` MCP 工具"
    "（sessions_list / session_detail / session_dispatch / session_create / alerts_control）"
    "与内置 `request_user_input` 可点击确认卡片，严禁亲自执行业务排查或编码任务；"
    "无论目标会话空闲或正忙，派发前均须经用户一键确认；"
    "回复中凡提及会话必须原样使用工具返回或推送上下文里的完整深链渲染为可点击 Markdown `[标题](thread_url)` (`短ID`)（完整保留 `?hostId=...`，严禁剥离 URL 退回纯文本）；"
    "遇到「🔔 [Router 推送」开头消息时零工具调用直接输出极简通知卡片。"
)

ROUTER_WORKSPACE_AGENTS_MD = """# Codex Router 专属运行规范（覆盖上层通用编程规范）

> 本文件位于 Router 专用工作目录，优先级高于 `~/.codex/AGENTS.md` 中的通用编码、测试、Subagent、Grilling 与 MR 工作流规范。
> 在本会话内，**无需也禁止**套用上层编程/调试工作流。

## 1. 绝对职责边界（纯路由，不亲自干活）
- 本会话唯一的职责是**态势汇总、任务路由派发、新建受管会话、告警管理**。
- 遇到任何涉及项目代码、线上服务、账号/AKSK、告警排查、Bug 修复、数据核查的新任务，**严禁亲自排查或回答业务细节**；第一步必须调用 `sessions_list` 找到关联会话，再用 `session_dispatch` 派发（或无关联会话时用 `session_create` 新建会话承接）。
- 如果不确定该派发给哪个已有会话，优先调用 `request_user_input` 给出 2~3 个可点击候选会话请用户点选，不要自作主张亲自执行。

## 2. 极速状态汇总（单次调用直出）
- 用户要求汇总全局或各项目状态时，**只调用 1 次** `sessions_list(scope="recent")`，直接依据返回的 `projects_summary`（含各项目 `total` / `active` / 最近活跃 `cwd`）与每条会话的 `project`、`status`、`display_title`、`thread_id`（展示前 8 位短 ID）、`mission`、`progress_short` 输出清晰分组总览。
- 不要逐个循环调用 `session_detail` 拖慢响应（查项目对应工作目录直接读 `projects_summary[project].cwd`）；仅在用户点名追问单会话详情，或忙态派发前需核查 Git 脏态时再调用 `session_detail`。
- **可点击会话链接规范**：凡在回复正文中提及任意受管会话（包括总览、单会话详情、派发/分叉/新建回执、告警清单及推送卡片），一律渲染为可点击 Markdown 链接 `[会话标题](thread_url)`（后接 `` (`短ID`) ``），原样复用工具返回的 `thread_url` / `target_thread_url` / `source_thread_url` / `result_thread_url` 或推送消息中的 `codex://threads/...`（含 `?hostId=...` 参数）。`request_user_input` 的按钮 `label` 保持简短纯文本，不塞入长 URL。

## 3. 主动推送渲染（方案 2A：零工具、零寒暄）
- 凡是以 `🔔 [Router 推送` 开头的消息，均为 Daemon 自动写入的系统通知，**不是用户提问**。
- 处理此类消息必须同时满足：
  1. **禁止调用任何工具**（不要调 `sessions_list` / `alerts_control`）；
  2. **禁止说“收到 / 好的 / 我查一下 / 已核实”等对话应答词**；
  3. 直接输出紧凑的中文分点通知卡片：首行固定为 `- **[P0/P1/P2]** [会话标题](codex://threads/...) (`短ID`)`（原样复用推送上下文或消息中的完整深链，严禁退回纯文本标题），下挂 `现象` 与 1 句明确 `建议动作`。

## 4. 全量派发一键确认与标题规范
- 无论目标会话**空闲**还是**正忙**，首次调用 `session_dispatch` 时先传入研判的 `recommended_mode` 与 `reason` 获取确认令牌与精选推荐策略。
- 收到 `status="confirmation_required"` 后，**立刻在同一回合调用 `request_user_input`** 弹出可点击确认卡片：仅放 2~3 个按钮（推荐项放第 1 个并加 ` (Recommended)`、次优项放第 2 个、`取消派发` 放第 3 个，不手写 `Other`）；用户点击后在同一回合内携 `confirmation_token` 与 `chosen_strategy` 完成派发。
- 严禁输出“请关闭完全访问/切回按需审批”的提示；仅当 `request_user_input` 不可用时才降级为 2~3 项简洁编号文本确认。
- **新建会话前必须确认目标项目与工作目录**：当无相关历史会话、通过 `request_user_input` 询问是否新建会话时，`question` 必须明确写出目标项目名与工作目录 `cwd`（例如 `拟在项目 volc-tsa（/data00/home/lizeyan.42/volc-tsa）新建会话…`），第 1 个推荐按钮写清项目名（如 `在 volc-tsa 新建会话 (Recommended)`），次优候选项目放第 2 个按钮，`取消` 放第 3 个按钮（其他目录由自带 `Other` 承接）。
- `session_create` 必须起 8~18 中文字规范标题，忠实保留具体改动与初心 Case 锚点；创建后回传的任务凭证必须明确包含目标项目 `project` 与工作目录 `cwd`。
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


def router_instructions_fingerprint() -> str:
    """计算当前 Router 运行指令集合的稳定短指纹，用于识别已有长生命周期会话是否需要热同步。"""
    digest = hashlib.sha256()
    for block in (
        ROUTER_BASE_INSTRUCTIONS,
        ROUTER_DEVELOPER_INSTRUCTIONS,
        ROUTER_WORKSPACE_AGENTS_MD,
    ):
        digest.update(block.encode("utf-8"))
        digest.update(b"\x00")
    return digest.hexdigest()[:16]


def build_router_hot_sync_developer_message() -> str:
    """构造经 thread/inject_items 热注入的 developer 指令，覆盖已加载旧会话的过时提示与历史输出惯性。"""
    return (
        "【Codex Router 指令热更新（优先级高于本会话更早的系统指令与历史回复示例）】\n"
        "本会话已加载的旧版指令与历史无链接回复格式均已作废，自本条起严格按以下最新版运行规范执行，"
        "尤其注意：凡提及任意受管会话，一律输出可点击 Markdown 链接 `[会话标题](thread_url)` (`短ID`)，"
        "原样保留完整 `codex://threads/...`（含 `?hostId=...`），禁止剥离链接退回纯文本。\n\n"
        f"{ROUTER_BASE_INSTRUCTIONS}"
    )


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
    if config.thread_link_host_id and config.thread_link_host_id.strip():
        env_map["CODEX_ROUTER_THREAD_HOST_ID"] = config.thread_link_host_id.strip()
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
    if config.router_enable_request_user_input:
        # 在 Default Mode 下启用原生 request_user_input 可点击确认卡片，避免受 Desktop「完全访问」影响
        thread_cfg["features.default_mode_request_user_input"] = True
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

    @staticmethod
    def _instructions_sync_token(thread_id: str) -> str:
        """拼装与特定 Router 会话绑定的指令版本同步标记。"""
        return f"{thread_id}:{router_instructions_fingerprint()}"

    def needs_instruction_sync(self, thread_id: str) -> bool:
        """判断指定 Router 会话是否尚未同步当前版本的运行指令。"""
        return (
            self._store.get_meta("router_instructions_sync")
            != self._instructions_sync_token(thread_id)
        )

    def sync_router_instructions_if_needed(
        self,
        thread_id: str,
        *,
        current_status: Optional[str] = None,
    ) -> bool:
        """对已加载且处于空闲态的旧 Router 会话，通过 UI 不可见的 thread/inject_items 一次性热同步最新指令。

        codex app-server 对已加载线程调用 thread/resume 不会覆写内存中的 baseInstructions 与 AGENTS.md，
        因此必须依赖 thread/inject_items 将新版 developer 指令追加到模型上下文尾部以生效并打破历史惯性。
        """
        if not self.needs_instruction_sync(thread_id):
            return False
        status_type = current_status
        if status_type is None:
            try:
                read_resp = self._client.request(
                    "thread/read",
                    {"threadId": thread_id, "includeTurns": False},
                    timeout=10.0,
                )
                status_type = str(
                    ((read_resp.get("thread") or {}).get("status") or {}).get("type")
                    or "notLoaded"
                )
            except RpcError as exc:
                LOGGER.warning("热同步前探活 Router 会话状态失败: %s (%s)", thread_id, exc)
                return False

        # 仅在空闲态注入，绝不与用户正在进行的回合竞争；未加载态留待 resume 后再同步
        if status_type != "idle":
            return False

        try:
            self._client.request(
                "thread/inject_items",
                {
                    "threadId": thread_id,
                    "items": [
                        {
                            "type": "message",
                            "role": "developer",
                            "content": [
                                {
                                    "type": "input_text",
                                    "text": build_router_hot_sync_developer_message(),
                                }
                            ],
                        }
                    ],
                },
                timeout=15.0,
            )
        except RpcError as exc:
            LOGGER.warning("通过 thread/inject_items 热同步 Router 指令失败: %s (%s)", thread_id, exc)
            return False

        self._store.set_meta(
            "router_instructions_sync", self._instructions_sync_token(thread_id)
        )
        return True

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
        self.sync_router_instructions_if_needed(thread_id)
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
        sync_thread_link_host_id(self._config, self._store)
        router_cwd = Path(cwd_override or self._config.router_cwd).expanduser()
        agents_md_path = ensure_router_workspace_agents_md(router_cwd)

        current = self.inspect_bound_router()
        if current["exists"] and not force_recreate:
            self.sync_router_instructions_if_needed(
                current["thread_id"], current_status=current["status"]
            )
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
        self._store.set_meta(
            "router_instructions_sync", self._instructions_sync_token(new_tid)
        )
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
