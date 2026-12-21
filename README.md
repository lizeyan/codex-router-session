# Codex Session Router

面向本地多会话并行的 Codex 统一状态维护服务与单一 `router session` 中控方案（基于 `codex-cli 0.174.0` 共享 `codex app-server`）。

## 核心定位

- **状态维护底座（Router Daemon）**：直连本地共享 `codex app-server`（`~/.codex/app-server-control/app-server-control.sock`，WebSocket + JSON-RPC 2.0），通过全局状态广播主总线 + 插件 Async Hooks + 增量分页拉取，持续维护活跃顶层会话的零成本实时事实态与关键节点轻量语义摘要（`sub-agent` 归并展示在父会话下）。
- **原生单一入口（Router Session）**：以普通 Codex 会话形态置顶在侧边栏（`Codex Router`），由 Codex 插件封装 Skill、5 个极简 MCP 工具（支持原生 `MCP Elicitation` 表单确认）与生命周期 Hooks 自定义底层行为。
- **智能跨会话派发与主动推送**：支持空闲直推与忙态语义研判（推荐 `steer` / `fork` + Git worktree 隔离 / `interrupt` / `queue`，经单字段确认卡片执行），并对 P0/P1 异常与里程碑做分级去重、空闲 `turn/start` 推送与未读红点驱动。

## 仓库目录

- `docs/codex-router-product-design.html`：自包含离线单页产品与架构设计文档（**v1.1 · 4 项真机 Spike 实测校准版**），直接用浏览器打开即可阅读。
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
