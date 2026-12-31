//! Codex Router 辅助命令行工具：
//! - `status`：快速打印本机 + 远端已发现宿主、活跃项目数、会话数与待处理计数；
//! - `import-devbox`：从远端 `devbox`（或本地旧 SQLite 文件）一键幂等导入高优主题与 TODO；
//! - `daemon`：无界面模式运行后台 Daemon（便于命令行调试或排查日志）；
//! - `mcp`：以 stdio JSON-RPC 2.0 协议作为本地 MCP Server 运行，直连 `Codex Router.app` Daemon。

use anyhow::Result;
use clap::{Parser, Subcommand};
use router_core::config::RouterConfig;
use router_core::models::ActiveWindow;
use router_core::rules::build_project_cards;
use router_core::store::{RouterStore, now_unix_ts};
use router_daemon::local_adapter::{read_desktop_global_discovery, read_local_sessions};
use router_daemon::mcp_server::run_mcp_stdio_server;
use router_daemon::remote_adapter::import_legacy_sqlite_from_ssh;
use router_daemon::service::{DaemonCommand, RouterDaemonHandle};
use std::path::PathBuf;
use std::time::Duration;

#[derive(Parser)]
#[command(name = "codex-router-cli", about = "Codex Router 诊断、迁移与无头后台 CLI")]
struct Cli {
    #[command(subcommand)]
    command: Commands,
}

#[derive(Subcommand)]
enum Commands {
    /// 查看当前本机与远端发现宿主、已入库项目/会话/TODO 摘要。
    Status {
        /// 是否同步执行一次本机只读扫描再输出。
        #[arg(long, default_value_t = true)]
        scan_local: bool,
    },
    /// 从远端 devbox 或本地旧版 SQLite 一次性幂等导入高优主题、TODO、语义缓存与定时任务。
    ImportDevbox {
        /// SSH 宿主别名（默认 devbox）。
        #[arg(long, default_value = "devbox")]
        host: String,
        /// 导入后归属的目标规范宿主 ID（默认 remote-ssh-discovered:devbox）。
        #[arg(long)]
        target_host_id: Option<String>,
        /// 若已手工下载旧版 state.sqlite，可直接指定本地文件路径跳过 SSH 拉取。
        #[arg(long)]
        file: Option<PathBuf>,
    },
    /// 无界面模式运行后台 Daemon（Ctrl+C 优雅退出）。
    Daemon,
    /// 作为 Codex Desktop 置顶 SuperAgent 会话的本地 stdio MCP Server 运行。
    Mcp {
        /// 可选覆盖本地 Daemon Unix Socket 路径（默认读取 CODEX_ROUTER_IPC_SOCKET 或 ~/.codex/router/daemon.sock）。
        #[arg(long)]
        socket: Option<PathBuf>,
    },
}

#[tokio::main]
async fn main() -> Result<()> {
    // 必须先解析子命令：MCP 模式严禁向 stdout 打印任何日志，且不直接打开 SQLite，避免与 Daemon 抢锁。
    let cli = Cli::parse();
    if let Commands::Mcp { socket } = cli.command {
        tracing_subscriber::fmt()
            .with_writer(std::io::stderr)
            .with_ansi(false)
            .with_env_filter(
                tracing_subscriber::EnvFilter::try_from_default_env()
                    .unwrap_or_else(|_| tracing_subscriber::EnvFilter::new("warn")),
            )
            .init();

        let socket_path = socket
            .or_else(|| {
                std::env::var_os("CODEX_ROUTER_IPC_SOCKET")
                    .filter(|s| !s.is_empty())
                    .map(PathBuf::from)
            })
            .unwrap_or_else(|| RouterConfig::default().ipc_socket_path);
        return run_mcp_stdio_server(socket_path).await;
    }

    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| tracing_subscriber::EnvFilter::new("info")),
        )
        .init();

    let config = RouterConfig::default();
    let store = RouterStore::open(&config.db_path)?;

    match cli.command {
        Commands::Status { scan_local } => {
            let now = now_unix_ts();
            let discovery = read_desktop_global_discovery(&config.codex_home).unwrap_or_default();
            if scan_local {
                if let Ok(local_sessions) =
                    read_local_sessions(&config.codex_home, &discovery, None, Some(&config.router_cwd), now)
                {
                    let mut ids = Vec::with_capacity(local_sessions.len());
                    for s in &local_sessions {
                        ids.push(s.thread_id.clone());
                        let _ = store.upsert_session_facts(s);
                    }
                    let _ = store.prune_missing_sessions_for_host("local", &ids);
                }
            }

            let sessions = store.list_top_sessions()?;
            let digests = store.list_project_digests()?;
            let focuses = store.list_priority_focuses(true)?;
            let todos = store.list_priority_todos(Some(&["proposed"]))?;
            let schedules = store.list_scheduled_tasks()?;
            let cards =
                build_project_cards(&sessions, &digests, &[], &todos, ActiveWindow::Hours72, now);

            println!("Codex Router 状态摘要");
            println!("  状态库: {}", config.db_path.display());
            println!("  已发现远端宿主 ({}):", discovery.remote_hosts.len());
            for rh in &discovery.remote_hosts {
                println!(
                    "    - {} (ssh={}, auto_connect={})",
                    rh.host_id, rh.ssh_alias, rh.default_auto_connect
                );
            }
            println!(
                "  入库顶层会话: {} | 72h 活跃项目卡: {} | 活跃高优主题: {} | 待处理 TODO: {} | 定时任务: {}",
                sessions.len(),
                cards.len(),
                focuses.len(),
                todos.len(),
                schedules.len()
            );
            for card in cards.iter().take(8) {
                println!(
                    "    • [{}] {} ({}会话, {}运行): {}",
                    card.host_display_name,
                    card.project_name,
                    card.total_session_count,
                    card.running_session_count,
                    card.progress_summary
                );
            }
        }
        Commands::ImportDevbox {
            host,
            target_host_id,
            file,
        } => {
            let target =
                target_host_id.unwrap_or_else(|| format!("remote-ssh-discovered:{host}"));
            let report = if let Some(path) = file {
                store.import_from_legacy_sqlite(&path, &target)?
            } else {
                import_legacy_sqlite_from_ssh(&host, &target, &store).await?
            };
            println!("旧版数据导入完成 -> {}", config.db_path.display());
            println!("  目标宿主 ID: {target}");
            println!("  高优主题: {} 条", report.focuses_imported);
            println!("  高优 TODO: {} 条", report.todos_imported);
            println!("  语义匹配缓存: {} 条", report.match_cache_imported);
            println!("  定时任务: {} 条", report.schedules_imported);
        }
        Commands::Daemon => {
            let handle = RouterDaemonHandle::start(config)?;
            let mut snap_rx = handle.subscribe_snapshots();
            println!("Codex Router 无头 Daemon 已启动（按 Ctrl+C 退出）");
            loop {
                tokio::select! {
                    _ = tokio::signal::ctrl_c() => {
                        handle.send(DaemonCommand::Shutdown);
                        tokio::time::sleep(Duration::from_millis(300)).await;
                        break;
                    }
                    changed = snap_rx.changed() => {
                        if changed.is_err() {
                            break;
                        }
                        let snap = snap_rx.borrow().clone();
                        let (red, amber) = snap.attention_counts();
                        println!(
                            "[snapshot] hosts={} sessions={} attention=(红:{}, 琥珀:{})",
                            snap.hosts.len(),
                            snap.sessions.len(),
                            red,
                            amber
                        );
                    }
                }
            }
        }
        Commands::Mcp { .. } => unreachable!(),
    }

    Ok(())
}
