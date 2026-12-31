# ADR-0002：多宿主接入边界与项目级事件驱动压缩汇总

- **状态**：已采纳
- **日期**：2026-12-28

## 背景

Codex Desktop 在本机采用 Electron 直接拉起私有 stdio `codex app-server`，而对远程 SSH 宿主采用 `ssh <alias> 'exec codex app-server proxy'` 接入共享 WebSocket 控制通道。同时，当跨宿主活跃会话超过几十个时，逐会话平铺摘要无法在一屏内完成全局扫读。

## 决策

1. **双形态宿主适配器**：
   - **本地宿主（`local`）**：只读观测 `~/.codex/state_5.sqlite`、`~/.codex/.codex-global-state.sqlite`、`~/.codex/thread-writer-locks/*.lock` 与 rollout JSONL 增量，仅纳管未归档（`archived=0`）的 Codex 会话（排除 ChatGPT 对话）；通过 App 自托管的本地 stdio `codex app-server` 承载专属 Router Thread、ephemeral LLM 摘要/精判/深扫任务以及空闲会话派发。不拦截 Codex Desktop 正在运行中的本地回合 KeepAlive/steer。
   - **远程 SSH 宿主（如 `devbox`）**：自动读取 Desktop 配置的 `codex-managed-remote-connections` 与自动连接偏好（支持 App 内逐宿主开关），通过 `ssh -T -o BatchMode=yes ... exec codex app-server proxy` 建立 RFC6455 WebSocket JSON-RPC 2.0 实时广播连接与 15s 兜底对账；检测 Kerberos / SSH 认证过期并暴露「认证过期 · 一键重连」状态；支持远端 Git Worktree 创建与全量忙态派发策略。
2. **项目级压缩汇总（Project Digest）**：
   - 在单会话 Living Summary 之上，按 `(host_id, project_name)` 增加一层事件驱动汇总；
   - 仅当某项目下存在会话 Living Summary 更新或 TODO 变更时标记该项目为脏，经 **60 秒防抖合并** 后调用轻量 ephemeral 模型（默认 `auto/deepseek-v4.1-flash`，`effort="low"`）合成为 **1 句整体进展 + 最多 3 条合并去重后的关键 TODO**；
   - 严禁定时空跑全量重算；项目卡片右上角提供手动立即刷新入口。
3. **自动折叠与最近活跃口径**：
   - 「最近活跃」默认 72 小时（支持切 `24h / 72h / 7d / 全部`），保留窗口内有活动、运行中、待我处理或命中活跃高优主题的项目与会话；
   - 同一项目下重复生成的定时自动化会话（`thread_source == "automation"`）在非阻塞/无异常时默认折叠仅展示最新 1 条，减少日常巡检噪音。
