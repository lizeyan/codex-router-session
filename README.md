# Codex Session Router

面向本地多会话并行的 Codex 统一状态维护服务与单一 `router session` 中控方案（基于 `codex-cli 0.174.0` 共享 `codex app-server`）。

## 核心定位

- **状态维护底座（Router Daemon）**：直连本地共享 `codex app-server`（`~/.codex/app-server-control/app-server-control.sock`，WebSocket + JSON-RPC 2.0），通过全局状态广播主总线 + 插件 Async Hooks + 增量分页拉取，持续维护活跃顶层会话的零成本实时事实态与关键节点轻量语义摘要（`sub-agent` 归并展示在父会话下）。
- **原生单一入口（Router Session）**：以普通 Codex 会话形态置顶在侧边栏（`Codex Router`），通过持久化极简 `baseInstructions` + `<router_cwd>/AGENTS.md`、物理裁剪 `shell`/`multi_agent`/`apps` 等无关能力、`effort="low"` 与 5 个极简 MCP 工具实现秒级响应与纯路由硬边界。
- **全量一键确认派发与降噪推送**：无论目标会话空闲还是正忙，派发前均自动研判策略并弹出原生可点击确认卡片（优先单字段 `MCP Elicitation`，在 Desktop「完全访问」下自动同回合触发 Default Mode 内置 `request_user_input` 3 按钮卡片，并执行双向 TOCTOU 校验）；仅对顶层主会话的 P0/P1 异常与里程碑做降噪去重、方案 2A 零工具空闲 `turn/start` 推送与未读红点驱动。

## 仓库目录

- `docs/codex-router-product-design.html`：自包含离线单页产品与架构设计文档（**v1.3 · 全量一键确认卡片与 Router Harness 瘦身校准版**），直接用浏览器打开即可阅读。
- `src/codex_router/`：MVP 1 + MVP 2 零第三方依赖 Python 实现（Python >= 3.10）：
  - `config.py`：连接路径、降噪异常阈值（`retry_loop_threshold=6`、`push_settle_seconds=30`）、轻量摘要模型、Router Harness 瘦身与 `router_enable_request_user_input` 配置。
  - `app_server.py`：标准库 Unix Socket WebSocket JSON-RPC 2.0 客户端，支持实时消费全机广播通知与有界环形缓冲。
  - `store.py`：SQLite WAL 4 表存储（`router_meta` / `managed_sessions` / `session_events` / `dispatch_audit`），落实人工标题永久锁定、sub-agent 折叠、冷却去重、告警静默与待推事件按优先级出队/原子标记 `pushed`。
  - `extractor.py`：Layer 1 零侵入只读采集器（零 `thread/resume` 穿透 `active` 会话）、`subAgent` 与 `attachedToThreadId` 边界区分、`Response annotations` 清洗、全会话时间轴骨架采样与 4 类异常判定。
  - `summarizer.py`：Layer 2 全会话双尺度自包含摘要器（冷启动时间轴骨架 + 增量滚动更新 + 初心 Case 锚点保留 + `ephemeral: true` 轻量模型调用）。
  - `router_session.py`：单一 Router Session 生命周期与 Harness 瘦身管理（`sandbox="read-only"` + `approvalPolicy="on-request"`、持久化 `baseInstructions` 与 `~/.codex/router/AGENTS.md`、关闭 7 项无关内置特性、`features.default_mode_request_user_input=True`、`effort="low"`、`disabledPluginIds`、侧边栏分组置顶与误删自愈）。
  - `pusher.py`：空闲 `turn/start` 主动推送引擎（非 P0 稳定观察窗 + 推送前二次状态复核自动过期已自愈抖动、方案 2A 零工具直出卡片、`turnTrigger="router_proactive_push"` 驱动未读红点、忙态自动推迟合并、`notLoaded` 自动以瘦身配置 `resume`、P0 硬异常触发误删自愈）。
  - `daemon.py`：本地常驻状态维护守护进程（全局广播驱动 + 低频只读对账 + 仅监控顶层主会话告警、子代理仅状态折叠 + Router 线程常驻保活订阅 + 4 节点增量摘要调度 + Router 回落空闲时立即唤醒主动推送）。
  - `mcp_server.py`：stdio MCP `2025-11-25` 服务端，暴露 5 个稳定工具（`sessions_list` 预聚合 `project` 并压缩返回体至 `~4KB` / `session_detail` / `session_dispatch` / `session_create` / `alerts_control`）；`session_dispatch` 对空闲（`direct_turn_start`）与忙态统一先确认再派发，支持单字段 `oneOf+default` Elicitation 与同回合 `request_user_input` 3 按钮可点击卡片、双向 TOCTOU 实时校验及兼容旧版 Git 的隔离 worktree 分叉。
  - `cli.py`：统一 CLI 入口（`init-router` / `daemon` / `push-once` / `print-config` / `sync-once` / `status` / `mcp` / `hook-event`）。
- `plugin/`：完整 Codex 本地插件包：
  - `plugin/.codex-plugin/plugin.json`：Codex 插件清单（名称、能力与默认提示词）。
  - `plugin/.mcp.json`：插件内置 `codex_router` stdio MCP 服务声明。
  - `plugin/skills/codex-router/SKILL.md`：Router Session 专属行为规范（两档展示、空闲/忙态全量 `request_user_input` 一键确认卡片、规范自动标题、方案 2A 零工具主动推送渲染）。
  - `plugin/hooks/hooks.json`：Async Hooks 配置，同时订阅严格互斥的 `Stop` 与 `Interrupt`（及 `SessionStart` / `PermissionRequest`）。
- `tests/`：基于标准库 `unittest` 的 35 项自动化单元测试，覆盖存储、只读采集、摘要器、Router 单实例与 Harness 瘦身、主动推送引擎、Daemon 与 MCP Server 全量确认/TOCTOU 校验全链路。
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

## 快速上手（MVP 1 + MVP 2，零第三方依赖）

```bash
# 1. 运行全部单元测试（35 项）
PYTHONPATH=src python3 -m unittest discover -s tests -v

# 2. 零改全局配置，一键创建并置顶本机唯一的 Codex Router 会话
#    （自动启用 Harness 瘦身与 Default Mode request_user_input；升级旧 Router 线程可加 --force-recreate）
PYTHONPATH=src python3 -m codex_router init-router

# 3. 执行一次严格只读状态同步（可加 --no-summarize 零模型成本体验；加 --push 顺带触发空闲推送）
PYTHONPATH=src python3 -m codex_router sync-once --no-summarize
PYTHONPATH=src python3 -m codex_router status

# 4. 启动常驻 Daemon（全机广播驱动 + 15s 只读对账 + 轻量摘要 + 空闲 turn/start 主动推送）
#    如需仅维护状态不主动推送，可附加 --no-push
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
