//! macOS 原生质感亮/暗色自适应配色与时间格式化工具。
//!
//! 严格落实两档「待我处理」视觉分级（Q5）：
//! - 红色档（`#DC2626`）：实时阻塞（等待审批 / 用户输入）与异常告警；
//! - 琥珀档（`#D97706`）：待验收 / 决策、读后停滞、深度 TODO、高优淡出建议。

use gpui::{Hsla, WindowAppearance, rgb, rgba};

/// 应用全局语义色板（根据 macOS 系统外观自动切换亮/暗色）。
#[derive(Debug, Clone, Copy)]
pub struct ThemePalette {
    #[allow(dead_code)]
    pub is_dark: bool,
    pub bg_canvas: Hsla,
    pub bg_surface: Hsla,
    pub bg_subtle: Hsla,
    pub bg_elevated: Hsla,
    pub bg_hover: Hsla,
    pub border: Hsla,
    pub border_strong: Hsla,
    pub text_primary: Hsla,
    pub text_secondary: Hsla,
    pub text_muted: Hsla,
    pub accent: Hsla,
    pub accent_soft: Hsla,
    pub red: Hsla,
    pub red_soft: Hsla,
    pub red_border: Hsla,
    pub amber: Hsla,
    pub amber_soft: Hsla,
    pub amber_border: Hsla,
    pub green: Hsla,
    pub green_soft: Hsla,
    pub purple: Hsla,
    pub purple_soft: Hsla,
    pub modal_backdrop: Hsla,
}

impl ThemePalette {
    /// 按当前窗口外观生成适配色板。
    pub fn for_appearance(appearance: WindowAppearance) -> Self {
        let dark = matches!(
            appearance,
            WindowAppearance::Dark | WindowAppearance::VibrantDark
        );
        if dark {
            Self::dark()
        } else {
            Self::light()
        }
    }

    /// macOS 亮色主题：低饱和冷灰底面 + 纯白卡片 + 高辨识红/琥珀语义色。
    pub fn light() -> Self {
        Self {
            is_dark: false,
            bg_canvas: rgb(0xf4f6f9).into(),
            bg_surface: rgb(0xffffff).into(),
            bg_subtle: rgb(0xedf0f5).into(),
            bg_elevated: rgb(0xf9fafb).into(),
            bg_hover: rgb(0xe5e9f0).into(),
            border: rgb(0xe2e6ee).into(),
            border_strong: rgb(0xcbd2df).into(),
            text_primary: rgb(0x111827).into(),
            text_secondary: rgb(0x4b5563).into(),
            text_muted: rgb(0x6b7280).into(),
            accent: rgb(0x2563eb).into(),
            accent_soft: rgb(0xeff6ff).into(),
            red: rgb(0xdc2626).into(),
            red_soft: rgb(0xfef2f2).into(),
            red_border: rgb(0xfecaca).into(),
            amber: rgb(0xd97706).into(),
            amber_soft: rgb(0xfffbeb).into(),
            amber_border: rgb(0xfde68a).into(),
            green: rgb(0x16a34a).into(),
            green_soft: rgb(0xf0fdf4).into(),
            purple: rgb(0x7c3aed).into(),
            purple_soft: rgb(0xf5f3ff).into(),
            modal_backdrop: rgba(0x0f172a66).into(),
        }
    }

    /// macOS 暗色主题：深石墨底面 + 清晰卡片层级 + 克制的暗调红/琥珀提示底色。
    pub fn dark() -> Self {
        Self {
            is_dark: true,
            bg_canvas: rgb(0x111318).into(),
            bg_surface: rgb(0x191d24).into(),
            bg_subtle: rgb(0x222732).into(),
            bg_elevated: rgb(0x1f242e).into(),
            bg_hover: rgb(0x2a3140).into(),
            border: rgb(0x2c3342).into(),
            border_strong: rgb(0x3f485c).into(),
            text_primary: rgb(0xf3f4f6).into(),
            text_secondary: rgb(0xb8c0cc).into(),
            text_muted: rgb(0x8892a4).into(),
            accent: rgb(0x60a5fa).into(),
            accent_soft: rgb(0x172554).into(),
            red: rgb(0xf87171).into(),
            red_soft: rgb(0x2d1519).into(),
            red_border: rgb(0x7f1d1d).into(),
            amber: rgb(0xfbbf24).into(),
            amber_soft: rgb(0x2b2110).into(),
            amber_border: rgb(0x78350f).into(),
            green: rgb(0x4ade80).into(),
            green_soft: rgb(0x132a1d).into(),
            purple: rgb(0xa78bfa).into(),
            purple_soft: rgb(0x231942).into(),
            modal_backdrop: rgba(0x00000099).into(),
        }
    }
}

/// 将 Unix 秒级时间戳格式化为简洁中文相对时间（如「刚刚」「5 分钟前」「3 小时前」「2 天前」）。
pub fn format_relative_time_zh(ts: i64, now_ts: i64) -> String {
    if ts <= 0 {
        return "未知".to_string();
    }
    let diff = (now_ts - ts).max(0);
    if diff < 60 {
        "刚刚".to_string()
    } else if diff < 3600 {
        format!("{} 分钟前", diff / 60)
    } else if diff < 86400 {
        format!("{} 小时前", diff / 3600)
    } else {
        format!("{} 天前", diff / 86400)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_format_relative_time_zh_buckets() {
        let now = 1_700_000_000;
        assert_eq!(format_relative_time_zh(0, now), "未知");
        assert_eq!(format_relative_time_zh(now - 20, now), "刚刚");
        assert_eq!(format_relative_time_zh(now - 300, now), "5 分钟前");
        assert_eq!(format_relative_time_zh(now - 7200, now), "2 小时前");
        assert_eq!(format_relative_time_zh(now - 172800, now), "2 天前");
    }

    #[test]
    fn test_palette_switches_with_appearance() {
        assert!(ThemePalette::for_appearance(WindowAppearance::Dark).is_dark);
        assert!(!ThemePalette::for_appearance(WindowAppearance::Light).is_dark);
    }
}
