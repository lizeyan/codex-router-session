# ADR-0001：纯 Rust 本地多宿主 Daemon 与 GPUI macOS 原生应用架构

- **状态**：已采纳
- **日期**：2026-12-28

## 背景

旧版 `codex-router-session` 以 Python Daemon 形态运行在远端 `devbox`，通过 Codex Desktop 的 `[Codex Router]` 会话与 visualize HTML 卡片推送状态与操作。该方案存在以下痛点：
1. 只能观测单一宿主，无法同时统管 Mac 本地项目与多台 SSH 远端机器；
2. 后台告警、滞留跟进、TODO 建议全部写入 Router 聊天流，造成会话刷屏；
3. 缺少能够一屏速览全项目核心进展与关键 TODO 的桌面级看板，以及原生 macOS 菜单栏与系统通知体验。

## 决策

1. **纯 Rust 同仓重写**：在现有 Git 仓库内保留原 Python 代码不动，新增 `rust/` Cargo Workspace，拆分为三个 crate：
   - `router-core`：领域模型、SQLite WAL 多宿主存储、旧库导入器、纯函数业务规则；
   - `router-daemon`：多宿主传输（local + SSH proxy WebSocket）、Living Summary、项目汇总防抖引擎、四级 AutoRecovery、高优语义匹配与行为淡出、6h 深度 TODO 扫描、定时调度、派发与本地 Router Thread 桥接；
   - `router-app`：基于 `gpui` 的 macOS 原生桌面应用，直接进程内托管 `router-daemon`，主窗口关闭后退居菜单栏（`NSStatusBar`）持续运行。
2. **全部运行在 Mac 上**：不在远端保留常驻保活进程，Mac App 通过本地与按需 SSH 通道统一观测和控制所有已启用宿主；迁移完成后停用远端旧 Python Daemon。
3. **原生卡片与通知收口**：
   - 后台主动事件（异常、审批阻塞、读后停滞、深度 TODO、高优淡出）仅进入主界面「待我处理」区并触发 macOS 常规通知（遵守 `23:00–09:00` 夜间静默，不做无视静默的强通知），不再写入 Router 对话流；
   - 派发确认按触发入口原地渲染：Router 对话触发的派发直接嵌在右侧聊天流中以原生 GPUI 卡片呈现；TODO 卡片点击「去做」直接弹出原生派发确认框，无需再绕一圈 LLM。

## 影响

- 彻底摆脱 Python 运行时与 visualize HTML 卡片绕路；
- App 与 Daemon 共享进程内 `watch` 状态流与同一份 SQLite WAL 数据库，UI 渲染零 IPC 序列化损耗；
- 需要将二进制打包并签名成标准 `Codex Router.app` Bundle 以获得完整的 `UNUserNotificationCenter` 权限与点击跳转能力。
