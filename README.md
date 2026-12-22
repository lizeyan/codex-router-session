# Codex Session Router

面向本地多会话并行的 Codex 统一状态维护服务与单一 `router session` 中控方案（基于 `codex-cli 0.174.0` 共享 `codex app-server`）。

## 核心定位

- **状态维护底座（Router Daemon）**：直连本地共享 `codex app-server`（`~/.codex/app-server-control/app-server-control.sock`，WebSocket + JSON-RPC 2.0），通过全局状态广播主总线 + 插件 Async Hooks + 增量分页拉取，持续维护活跃顶层会话的零成本实时事实态与关键节点轻量语义摘要（`sub-agent` 归并展示在父会话下）。
- **原生单一入口（Router Session）**：以普通 Codex 会话形态置顶在侧边栏（`Codex Router`），通过持久化极简 `baseInstructions` + `<router_cwd>/AGENTS.md`、物理裁剪 `shell`/`multi_agent`/`apps` 等无关能力、`effort="low"` 与 5 个极简 MCP 工具实现秒级响应与纯路由硬边界。
- **全量一键确认派发、可点击直达深链与四级自动修复**：无论目标会话空闲还是正忙，派发前均自动研判策略并弹出原生可点击确认卡片（新建会话卡片与回执同时明确展示目标 `project` 与工作目录 `cwd`，兼容 Desktop「完全访问」的 Default Mode `request_user_input` 3 按钮卡片及双向 TOCTOU 校验）；所有回复与主动推送中提及会话均渲染为可点击跳转的 `codex://threads/<thread_id>`（Remote SSH 支持 `--thread-host-id` 持久同步 `?hostId=...`）Markdown 链接；对常见可恢复报错（瞬时流断/5xx/429、敏感词误拦截、上下文超限/加密态校验失败）执行四级自动续跑/异步压缩修复（同类最多 2 次，失败再升级 P0），结合单失败回合永久去重与方案 2A 零工具空闲 `turn/start` 推送维持高信噪比。

## 仓库目录

- `docs/codex-router-product-design.html`：自包含离线单页产品与架构设计文档（**v1.4 · 四级可恢复报错自动修复、稳定性根治与项目目录确认版**），直接用浏览器打开即可阅读。
- `src/codex_router/`：MVP 1 + MVP 2 零第三方依赖 Python 实现（Python >= 3.10）：
  - `config.py`：连接路径、降噪异常阈值（`retry_loop_threshold=6`、`push_settle_seconds=30`）、四级自动修复参数（`enable_auto_recovery=True`、`auto_recovery_max_attempts=2`、`auto_recovery_backoff_seconds=8.0`、`auto_recovery_compact_timeout_seconds=180.0`）、轻量摘要模型、Router Harness 瘦身、`router_enable_request_user_input` 与会话深链 `thread_link_host_id` 解析/持久化同步（`router_meta`）。
  - `app_server.py`：标准库 Unix Socket WebSocket JSON-RPC 2.0 客户端，支持实时消费全机广播通知与有界环形缓冲。
  - `store.py`：SQLite WAL 5 表存储（`router_meta` / `managed_sessions` / `session_events` / `dispatch_audit` / `session_recovery`，`SCHEMA_VERSION = "1.4"`），落实人工标题永久锁定、sub-agent 折叠、单失败回合永久去重、告警静默、自动修复状态持久化与待推事件按优先级出队/原子标记 `pushed`。
  - `extractor.py`：Layer 1 零侵入只读采集器（零 `thread/resume` 穿透 `active` 会话）、`subAgent` 与 `attachedToThreadId` 边界区分、`Response annotations` 清洗、幽灵 `systemError` 过滤与 `contextCompaction` 回合识别、全会话时间轴骨架采样、4 类异常判定与 `codex://threads/...` 深链/安全 Markdown 链接构造（防 `hostId` 二次编码及标题方括号转义）。
  - `summarizer.py`：Layer 2 全会话双尺度自包含摘要器（冷启动时间轴骨架 + 增量滚动更新 + 初心 Case 锚点保留 + `ephemeral: true` 轻量模型调用）。
  - `recovery.py`：v1.4 四级可恢复报错自动修复与两阶段自动继续状态机（`tier1_direct` 退避续跑 / `tier2_sensitive` 阶梯续跑→压缩 / `tier3_compact` 异步 `thread/compact/start`→二阶段续跑 / `tier4_non_recoverable` 立刻升级 P0；同类上限 2 次 + 链式上限 4 次、冷启动基线保护、执行前实时 `thread/read` 核查与合成 P0 兜底）。
  - `router_session.py`：单一 Router Session 生命周期与 Harness 瘦身管理（`sandbox="read-only"` + `approvalPolicy="on-request"`、持久化 `baseInstructions` 与 `~/.codex/router/AGENTS.md`、基于指令指纹的 `thread/inject_items` 空闲热同步机制以解决已加载长会话不重读指令的问题、关闭 7 项无关内置特性、`features.default_mode_request_user_input=True`、`effort="low"`、`disabledPluginIds`、侧边栏分组置顶与误删自愈）。
  - `pusher.py`：空闲 `turn/start` 主动推送引擎（非 P0 稳定观察窗 + 推送前二次状态复核自动过期已自愈抖动、推送前通过 UI 不可见的 `thread/inject_items(role="developer")` 注入精确深链与格式约束以打破轻量模型历史无链接惯性并保持灰色用户气泡极简纯文本、服务端不支持 `inject_items` 时自动降级至触发语直传且截断不腰斩 URL、`turnTrigger="router_proactive_push"` 驱动未读红点、忙态自动推迟合并、`notLoaded` 自动以瘦身配置 `resume`、P0 硬异常触发误删自愈）。
  - `daemon.py`：本地常驻状态维护守护进程（全局广播驱动 + 低频只读对账 + `_known_ephemeral_ids` 临时线程缓存消除 120s 扫描卡顿 + 实时复读防幽灵 `systemError` + 四级自动修复调度 + 仅监控顶层主会话告警、子代理仅状态折叠 + Router 线程常驻保活订阅 + 4 节点增量摘要调度 + Router 回落空闲时立即唤醒主动推送）。
  - `mcp_server.py`：stdio MCP `2025-11-25` 服务端，暴露 5 个稳定工具（`sessions_list` 预聚合 `projects_summary` 含各项目最近活跃 `cwd` / `session_detail` 附 `auto_recovery` 轨迹 / `session_dispatch` / `session_create` 回执附 `project` 与 `cwd` / `alerts_control`），全部 5 个工具统一透出规范 `thread_url` / `target_thread_url` / `source_thread_url` / `result_thread_url` 深链；`session_dispatch` 对空闲（`direct_turn_start`）与忙态统一先确认再派发，支持单字段 `oneOf+default` Elicitation 与同回合 `request_user_input` 3 按钮可点击卡片、双向 TOCTOU 实时校验及兼容旧版 Git 的隔离 worktree 分叉。
  - `cli.py`：统一 CLI 入口（`init-router` / `daemon`（含 `--no-auto-recovery`） / `push-once` / `print-config` / `sync-once`（严格只读不触发自动修复） / `status` / `mcp` / `hook-event`），公共参数支持 `--thread-host-id` / `CODEX_ROUTER_THREAD_HOST_ID`。
- `plugin/`：完整 Codex 本地插件包：
  - `plugin/.codex-plugin/plugin.json`：Codex 插件清单（名称、能力与默认提示词）。
  - `plugin/.mcp.json`：插件内置 `codex_router` stdio MCP 服务声明。
  - `plugin/skills/codex-router/SKILL.md`：Router Session 专属行为规范（两档展示、空闲/忙态全量 `request_user_input` 一键确认卡片、新建会话明确确认目标项目与 `cwd`、规范自动标题、方案 2A 零工具主动推送渲染）。
  - `plugin/hooks/hooks.json`：Async Hooks 配置，同时订阅严格互斥的 `Stop` 与 `Interrupt`（及 `SessionStart` / `PermissionRequest`）。
  - `tests/`：基于标准库 `unittest` 的 53 项自动化单元测试，覆盖存储（含 `session_recovery`）、只读采集与幽灵异常过滤、可点击 `codex://threads/...` 深链与防腰斩截断、指令指纹热同步与隐形 `developer` 推送注入、四级自动修复状态机、摘要器、Router 单实例与 Harness 瘦身、主动推送引擎、Daemon 与 MCP Server 全量确认/项目目录透出/TOCTOU 校验全链路。
- `spikes/`：针对 `codex-cli 0.174.0` 真机 `app-server` 与 CLI TUI 的最小验证脚本集（零第三方 Python 依赖，不修改 `~/.codex/config.toml` 或 `~/.codex/hooks.json`）：
  - `spikes/app_server_client.py`：标准库实现的 Unix Socket WebSocket JSON-RPC 2.0 客户端。
  - `spikes/spike1_busy_fork.py`：忙态 `thread/fork(beforeTurnId)` 与 Git worktree `cwd` 覆写并发验证。
  - `spikes/spike2_elicit_mcp.py`：最小 stdio MCP 2025-11-25 服务端（含单字段生产校准版 `spike_confirm_busy_dispatch`）。
  - `spikes/spike2_elicitation.py`：`app-server` 协议层 Elicitation 验证（对比 `approvalPolicy: "never"` vs `"on-request"`、`readOnlyHint`、`accept`/`decline`/`cancel` 及 `activeFlags`）。
  - `spikes/spike2b_tui_render.py`：真实 PTY 下 `codex` CLI TUI 的 Elicitation 表单渲染与按键返回码验证。
  - `spikes/spike3_proactive_push.py`：`turn/start` 跨连接主动推送、`thread/readState/changed` 未读标记、`thread/inject_items` 可见性及未订阅全局广播验证。
  - `spikes/spike4_hooks_and_unread.py`：`firstUnread` 翻转（`null -> turnId`）、`PermissionRequest` / `Stop` / `Interrupt` Hook 触发与互斥语义及 3 线程并发验证。
  - `spikes/desktop_preview.py`：用于在本地共享 `app-server` 上拉起/清理 `[SPIKE-DESKTOP-PREVIEW]` 临时目视验收会话。

## 4 项真机 Spike 核心校准结论（v1.1）

1. **忙态 `thread/fork` 必须显式传 `beforeTurnId`（或 `lastTurnId`）**：实测带 `beforeTurnId` 分叉耗时约 `83ms`，不中断父会话且 `cwd` 覆写为新 Git worktree 生效；若漏传 `beforeTurnId`，进行中的回合会被以 `interrupted` 污染进子会话。
2. **Router 会话必须锁定 `approvalPolicy: "on-request"` 且 MCP 工具声明 `readOnlyHint: true`**：在 `approvalPolicy: "never"` 下，Codex 会拒调未声明 `readOnlyHint` 的工具，并对 `elicitation/create` 在 `~15ms` 内静默回 `decline`；同时确认等待 Elicitation 时 `activeFlags` 为 `["waitingOnApproval"]`。
3. **确认卡片收敛为单字段 `oneOf` + `default`**：`app-server` 按字母序序列化 `requestedSchema.properties`，多字段会导致可选备注字段抢占 `Field 1/2`；单字段可实现 TUI/Desktop 一键确认（TUI：`Enter`=accept、`F6`=decline、`Esc`=cancel）。
4. **全局广播升级为状态同步主总线 + 极简推送前缀**：未订阅连接也能实时收到全机 `thread/started` / `thread/status/changed` / `thread/readState/changed` / `thread/name/updated` 广播；`turn/start` 推送可稳定驱动 `firstUnread: null -> turnId` 且无需先 `thread/resume`，但合成 `userMessage` 会出现在聊天流中，须保持单行极简可读；`thread/inject_items` 仅对模型可见、UI 零可见。
5. **Hook 互斥与插件分发**：`Stop` 与 `Interrupt` 严格互斥，插件 `hooks/hooks.json` 必须同时注册两者，并利用插件级 `source: "plugin"` / `trusted` 全局生效能力避免目录信任限制。

## 生产联调校准亮点（v1.3）

- **全量派发一键确认卡片（兼容 Desktop「完全访问」）**：`session_dispatch` 对空闲（`direct_turn_start`）与忙态统一要求先确认再执行；Router 线程建连即开启 `features.default_mode_request_user_input=True`，当 Desktop「完全访问」（`approvalPolicy="never"`）导致 MCP Elicitation `<100ms` 被跳过时，在同一回合无缝弹出原生 `request_user_input` 3 按钮可点击卡片（推荐项居首 + 次优备选 + `取消派发` + 客户端自带 `Other`），并具备双向 TOCTOU 保护（忙转闲平滑直派、闲转忙重弹忙态确认）。
- **Router Harness 物理瘦身与防失忆**：持久化极简 `baseInstructions` + `~/.codex/router/AGENTS.md`，物理关闭 `shell_tool` / `unified_exec` / `multi_agent` / `apps` / `image_generation` / `goals` / `browser_use` 并按 `disabledPluginIds` 屏蔽无关插件，默认 `effort="low"` + Daemon 常驻订阅保活 + `sessions_list` 压缩至 `~4KB`，消除 3 分钟汇总延迟与越界干活。
- **告警降噪与方案 2A 零工具推送**：移除子代理异常直推（仅折叠展示，由父会话自处理）；普通会话偶发 1~5 次工具报错不告警（`retry_loop_threshold=6` + 非 P0 `30s` 稳定观察窗 + 推送前二次状态复核）；推送消息以方案 2A 零工具直出卡片、不触发应答式对话。

## 稳定性根治、四级自动修复与项目目录确认（v1.4）

- **根治线上隔夜三大痛点**：实时复读过滤过期快照产生的幽灵 `systemError` P0（`turnStatus=inProgress` 且无错误）；将 `hard_error` 去重绑定至 `latest_turn_id` 并永久只推 1 次（消除整夜 15 分钟刷屏）；缓存 `_known_ephemeral_ids` 并为异常态重摘要加增量门禁，彻底消除 500+ 临时摘要线程导致的 `120–153s` 对账阻塞（降至 `<1s`）。
- **四级可恢复报错自动修复（同类最多 2 次）**：`AutoRecoveryManager` + `session_recovery` 持久化表自动区分 Tier 1（瞬时流断/5xx/429 → 退避 8s 直接续跑）、Tier 2（Ark/Magpie 敏感词误拦截 → 第 1 次直接续跑、第 2 次异步压缩后再续跑）、Tier 3（上下文超限/加密校验失败/远程压缩报错 → 异步 `thread/compact/start` 后二阶段续跑）与 Tier 4（配额/鉴权/模型/沙箱/未知错误 → 绝不重试立刻推 P0）；具备冷启动基线保护、执行前实时 `thread/read` 核查（防抢人工控制权）、链式上限 4 次、压缩超时合成 P0 与 `--no-auto-recovery` 开关。
- **新建会话明确展示目标项目与工作目录**：`sessions_list` 的 `projects_summary[project]` 透出最近活跃 `cwd`，Router 在确认新建会话的 `request_user_input` 问题与推荐按钮中明确写清项目名与目录（如 `在 volc-tsa 新建会话 (Recommended)`），`session_create` 回执同步包含 `project` 与 `cwd`。
- **回复与主动推送内置可点击会话直达深链（含长会话热更新）**：全部 5 个 MCP 工具统一透出 `thread_url`（及派发场景的 `target_thread_url` / `source_thread_url` / `result_thread_url`）；针对已加载长生命周期 Router 会话不随 `thread/resume` 重载新指令以及历史无链接 few-shot 惯性，Router 升级后会在空闲态通过 UI 不可见的 `thread/inject_items(role="developer")` 按指令指纹一次性热同步最新规范，且每次主动推送前经同一通道注入精确深链与格式约束（保持用户气泡极简纯文本，同时在不支持 `inject_items` 时自动降级回触发语直传且绝不腰斩 URL）；本机默认生成 `codex://threads/<thread_id>`，Remote SSH 场景只需给 `daemon` 或 `init-router` 传入 `--thread-host-id remote-ssh-discovered:<host>`（或设置 `CODEX_ROUTER_THREAD_HOST_ID`），即自动持久化至 SQLite `router_meta["thread_link_host_id"]` 供独立拉起的 MCP 子进程共享，无需手改 `~/.codex/config.toml`。

## 快速上手（MVP 1 + MVP 2，零第三方依赖）

```bash
# 1. 运行全部单元测试（52 项）
PYTHONPATH=src python3 -m unittest discover -s tests -v

# 2. 零改全局配置，一键创建并置顶本机唯一的 Codex Router 会话
#    （自动启用 Harness 瘦身与 Default Mode request_user_input；升级旧 Router 线程可加 --force-recreate）
PYTHONPATH=src python3 -m codex_router init-router

# 3. 执行一次严格只读状态同步（可加 --no-summarize 零模型成本体验；加 --push 顺带触发空闲推送）
PYTHONPATH=src python3 -m codex_router sync-once --no-summarize
PYTHONPATH=src python3 -m codex_router status

# 4. 启动常驻 Daemon（全机广播驱动 + 15s 只读对账 + 轻量摘要 + 空闲 turn/start 主动推送）
#    如需仅维护状态不主动推送，可附加 --no-push；如需关闭可恢复报错自动续跑，可附加 --no-auto-recovery
#    若通过 Remote SSH 桌面端连接本机，追加 --thread-host-id remote-ssh-discovered:<host> 即可自动同步可点击深链
PYTHONPATH=src python3 -m codex_router daemon --interval 15

# 5. 手动触发一次待推事件下发（如排查推送队列）
PYTHONPATH=src python3 -m codex_router push-once
```

### 一键生成本机挂载指引（MCP / 本地插件 / 常驻 Daemon）

直接运行以下命令即可按当前机器实际路径打印完整挂载片段（纯只读输出，不会自动改动 `~/.codex/config.toml` 或 `~/.codex/hooks.json`）：

```bash
PYTHONPATH=src python3 -m codex_router print-config --format all
```

如需全局安装 `codex-router` CLI 命令并挂载本地插件包（含 Skill 与互斥 `Stop`/`Interrupt` Async Hooks）：

```bash
# 1. 安装入口命令 codex-router
pip install --no-build-isolation -e .

# 2. （可选）全局注册 MCP 服务（若仅使用 init-router 线程级附挂可跳过）
codex mcp add codex_router -- codex-router mcp

# 3. （可选）安装本地插件到个人插件缓存目录，并在 ~/.codex/config.toml 启用
mkdir -p ~/.codex/plugins/cache/personal/codex-router
cp -R ./plugin ~/.codex/plugins/cache/personal/codex-router/0.1.0
# 然后在 ~/.codex/config.toml 追加：
# [plugins."codex-router@personal"]
# enabled = true
```

## 运行 Spike（本地需已启动 `codex app-server`）

```bash
python3 -u spikes/spike1_busy_fork.py
python3 -u spikes/spike2_elicitation.py
python3 -u spikes/spike2b_tui_render.py
python3 -u spikes/spike3_proactive_push.py
python3 -u spikes/spike4_hooks_and_unread.py

# 可选：拉起 Codex Desktop 临时目视验收会话（验收后按返回的 thread_id 删除）
python3 -u spikes/desktop_preview.py
python3 -u spikes/desktop_preview.py delete <thread_id>
```
