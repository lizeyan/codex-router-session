//! Codex Router 核心领域模型、确定性业务规则与多宿主 SQLite WAL 存储层。

pub mod config;
pub mod models;
pub mod rules;
pub mod store;

pub use config::{
    CROSS_HOST_GROUP_ID, DEFAULT_SUMMARY_MODEL, LOCAL_HOST_ID, OTHER_TASKS_PROJECT_NAME,
    RouterConfig, TEMP_PROJECT_NAME,
};
pub use models::*;
pub use rules::*;
pub use store::{LegacyImportReport, RouterStore, SCHEMA_VERSION, now_unix_ts};
