//! Codex Router 纯 Rust 多宿主后台 Daemon 核心库。

pub mod engines;
pub mod ipc;
pub mod llm;
pub mod local_adapter;
pub mod mcp_cards;
pub mod mcp_server;
pub mod remote_adapter;
pub mod router_chat;
pub mod rpc;
pub mod service;

pub use remote_adapter::import_legacy_sqlite_from_ssh;
pub use service::{DaemonCommand, RouterDaemonHandle};
