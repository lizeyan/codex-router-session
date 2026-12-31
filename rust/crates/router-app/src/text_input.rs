//! 纯 GPUI 文本输入组件（支持单行横向跟随滚动、多行自动换行撑高、macOS 中文输入法 IME、剪贴板、选区与回车提交）。
//!
//! 基于 `gpui 0.2.2` 的 `EntityInputHandler` 与 `Element` 协议实现，
//! 使用标准库 UTF-8 `char_indices` 做安全边界切分，避免中文/Emoji 切片越界。

use gpui::{
    App, AvailableSpace, Bounds, ClipboardItem, ContentMask, Context, CursorStyle, ElementId,
    ElementInputHandler, Entity, EntityInputHandler, EventEmitter, FocusHandle, Focusable,
    GlobalElementId, Hsla, KeyBinding, LayoutId, MouseButton, MouseDownEvent, MouseMoveEvent,
    MouseUpEvent, PaintQuad, Pixels, Point, ScrollWheelEvent, ShapedLine, SharedString, Size,
    Style, TextAlign, TextRun, UTF16Selection, UnderlineStyle, Window, WrappedLine, actions, div,
    fill, point, prelude::*, px, relative, rgba, size,
};
use std::cell::RefCell;
use std::ops::Range;
use std::rc::Rc;
use std::sync::Arc;

actions!(
    router_input,
    [
        Backspace,
        Delete,
        Left,
        Right,
        Up,
        Down,
        SelectLeft,
        SelectRight,
        SelectUp,
        SelectDown,
        SelectAll,
        Home,
        End,
        Paste,
        Cut,
        Copy,
        Submit,
        InsertNewline,
    ]
);

/// 向 GPUI 注册文本输入框所需的默认 macOS 快捷键绑定。
pub fn bind_text_input_keys(cx: &mut App) {
    cx.bind_keys([
        KeyBinding::new("backspace", Backspace, Some("RouterTextInput")),
        KeyBinding::new("delete", Delete, Some("RouterTextInput")),
        KeyBinding::new("left", Left, Some("RouterTextInput")),
        KeyBinding::new("right", Right, Some("RouterTextInput")),
        KeyBinding::new("up", Up, Some("RouterTextInput")),
        KeyBinding::new("down", Down, Some("RouterTextInput")),
        KeyBinding::new("shift-left", SelectLeft, Some("RouterTextInput")),
        KeyBinding::new("shift-right", SelectRight, Some("RouterTextInput")),
        KeyBinding::new("shift-up", SelectUp, Some("RouterTextInput")),
        KeyBinding::new("shift-down", SelectDown, Some("RouterTextInput")),
        KeyBinding::new("cmd-a", SelectAll, Some("RouterTextInput")),
        KeyBinding::new("home", Home, Some("RouterTextInput")),
        KeyBinding::new("end", End, Some("RouterTextInput")),
        KeyBinding::new("cmd-left", Home, Some("RouterTextInput")),
        KeyBinding::new("cmd-right", End, Some("RouterTextInput")),
        KeyBinding::new("cmd-v", Paste, Some("RouterTextInput")),
        KeyBinding::new("cmd-c", Copy, Some("RouterTextInput")),
        KeyBinding::new("cmd-x", Cut, Some("RouterTextInput")),
        KeyBinding::new("enter", Submit, Some("RouterTextInput")),
        KeyBinding::new("shift-enter", InsertNewline, Some("RouterTextInput")),
        KeyBinding::new("alt-enter", InsertNewline, Some("RouterTextInput")),
    ]);
}

/// 文本输入框对外发出的事件。
#[derive(Debug, Clone)]
pub enum TextInputEvent {
    /// 文本内容发生变化（用于顶部搜索栏实时过滤）。
    Changed(String),
    /// 用户按下回车提交当前输入框（如秘书自定义回答、专题改名）。
    Submitted,
}

/// 单次排版后的文本几何快照，供绘制、鼠标命中、上下方向键导航与 macOS IME 定位共用。
enum LayoutLines {
    Single(ShapedLine),
    Wrapped(Arc<Vec<WrappedLine>>),
}

/// 多行文本 `shape_text` 排版结果缓存键。
///
/// 设计权衡：GPUI 每帧渲染多行输入框时都会先执行 `request_measured_layout` 再执行 `prepaint`，
/// 若不跨阶段缓存，即使文本、字号与容器宽度完全未变也会在一帧内重复调用两次 CoreText `shape_text`。
/// 使用单线程 `Rc<RefCell<_>>` 与 `Arc<Vec<WrappedLine>>` 零拷贝复用，将静态/空闲帧排版开销降为零。
#[derive(Clone, PartialEq, Eq)]
struct WrappedTextCacheKey {
    display_text: SharedString,
    has_content: bool,
    marked_range: Option<Range<usize>>,
    font: gpui::Font,
    text_color_bits: [u32; 4],
    font_size_bits: u32,
    line_height_bits: u32,
    wrap_width_bits: Option<u32>,
}

struct CachedWrappedLines {
    key: WrappedTextCacheKey,
    lines: Arc<Vec<WrappedLine>>,
    total_height: Pixels,
}

/// 将 `Hsla` 四个浮点分量转为位模式，便于做精确 `Eq` 缓存键比对。
fn hsla_bits(color: Hsla) -> [u32; 4] {
    [
        color.h.to_bits(),
        color.s.to_bits(),
        color.l.to_bits(),
        color.a.to_bits(),
    ]
}

/// 带缓存的多行文本排版：`request_layout` 与 `prepaint` 共享同一缓存槽，命中时直接复用 `Arc<Vec<WrappedLine>>`。
fn shape_wrapped_cached(
    cache: &Rc<RefCell<Option<CachedWrappedLines>>>,
    window: &Window,
    display_text: SharedString,
    has_content: bool,
    marked_range: Option<Range<usize>>,
    font: gpui::Font,
    text_color: Hsla,
    font_size: Pixels,
    line_height: Pixels,
    wrap_width: Option<Pixels>,
) -> (Arc<Vec<WrappedLine>>, Pixels) {
    let key = WrappedTextCacheKey {
        display_text: display_text.clone(),
        has_content,
        marked_range: marked_range.clone(),
        font: font.clone(),
        text_color_bits: hsla_bits(text_color),
        font_size_bits: f32::from(font_size).to_bits(),
        line_height_bits: f32::from(line_height).to_bits(),
        wrap_width_bits: wrap_width.map(|w| f32::from(w).to_bits()),
    };
    if let Some(hit) = cache.borrow().as_ref() {
        if hit.key == key {
            return (Arc::clone(&hit.lines), hit.total_height);
        }
    }
    let runs = build_text_runs(
        &display_text,
        has_content,
        marked_range.as_ref(),
        font,
        text_color,
    );
    let wrapped = window
        .text_system()
        .shape_text(display_text, font_size, &runs, wrap_width, None)
        .map(|v| v.into_vec())
        .unwrap_or_default();
    let total_height = wrapped
        .iter()
        .fold(px(0.0), |acc, l| acc + l.size(line_height).height)
        .max(line_height);
    let lines = Arc::new(wrapped);
    *cache.borrow_mut() = Some(CachedWrappedLines {
        key,
        lines: Arc::clone(&lines),
        total_height,
    });
    (lines, total_height)
}

struct TextInputLayout {
    lines: LayoutLines,
    line_height: Pixels,
    total_width: Pixels,
    total_height: Pixels,
    has_content: bool,
}

impl TextInputLayout {
    /// 计算给定 UTF-8 字节偏移在内容坐标系（未减滚动偏移）下的左上角像素位置。
    fn position_for_index(&self, index: usize) -> Point<Pixels> {
        if !self.has_content {
            return point(px(0.0), px(0.0));
        }
        match &self.lines {
            LayoutLines::Single(line) => point(line.x_for_index(index), px(0.0)),
            LayoutLines::Wrapped(lines) => {
                let mut line_start_ix = 0usize;
                let mut y_offset = px(0.0);
                for line in lines.iter() {
                    let line_end_ix = line_start_ix + line.len();
                    if index <= line_end_ix {
                        let within = index - line_start_ix;
                        let rel = line
                            .position_for_index(within, self.line_height)
                            .unwrap_or_else(|| point(px(0.0), px(0.0)));
                        return point(rel.x, y_offset + rel.y);
                    }
                    y_offset += line.size(self.line_height).height;
                    line_start_ix = line_end_ix + 1;
                }
                if let Some(last) = lines.last() {
                    let last_h = last.size(self.line_height).height;
                    let base_y = (y_offset - last_h).max(px(0.0));
                    let rel = last
                        .position_for_index(last.len(), self.line_height)
                        .unwrap_or_else(|| point(px(0.0), px(0.0)));
                    point(rel.x, base_y + rel.y)
                } else {
                    point(px(0.0), px(0.0))
                }
            }
        }
    }

    /// 根据内容坐标系下的点位置，反查最接近的 UTF-8 字节边界偏移。
    fn closest_index_for_position(&self, content_pos: Point<Pixels>, content_len: usize) -> usize {
        if !self.has_content || content_len == 0 {
            return 0;
        }
        match &self.lines {
            LayoutLines::Single(line) => {
                line.closest_index_for_x(content_pos.x.max(px(0.0))).min(content_len)
            }
            LayoutLines::Wrapped(lines) => {
                if content_pos.y < px(0.0) {
                    return 0;
                }
                let mut line_start_ix = 0usize;
                let mut y_offset = px(0.0);
                for line in lines.iter() {
                    let line_h = line.size(self.line_height).height;
                    let line_bottom = y_offset + line_h;
                    if content_pos.y < line_bottom {
                        // 将行内 y 严格钳制在 `[0, line_h - 0.01]`，避免浮点误差导致 GPUI 越界误返回 Err(0)
                        let rel_y = (content_pos.y - y_offset)
                            .clamp(px(0.0), (line_h - px(0.01)).max(px(0.0)));
                        let rel = point(content_pos.x.max(px(0.0)), rel_y);
                        let within = match line.closest_index_for_position(rel, self.line_height) {
                            Ok(idx) | Err(idx) => idx,
                        };
                        return (line_start_ix + within).min(content_len);
                    }
                    y_offset = line_bottom;
                    line_start_ix += line.len() + 1;
                }
                content_len
            }
        }
    }

    /// 生成单行或跨多行/跨折行的高亮选区矩形列表。
    fn selection_quads(
        &self,
        range: Range<usize>,
        bounds: Bounds<Pixels>,
        scroll_x: Pixels,
        scroll_y: Pixels,
    ) -> Vec<PaintQuad> {
        if !self.has_content || range.is_empty() {
            return Vec::new();
        }
        let highlight = rgba(0x2563eb44);
        match &self.lines {
            LayoutLines::Single(line) => {
                let x0 = bounds.left() + line.x_for_index(range.start) - scroll_x;
                let x1 = bounds.left() + line.x_for_index(range.end) - scroll_x;
                vec![fill(
                    Bounds::from_corners(point(x0, bounds.top()), point(x1, bounds.bottom())),
                    highlight,
                )]
            }
            LayoutLines::Wrapped(lines) => {
                let mut quads = Vec::new();
                let mut line_start_ix = 0usize;
                let mut y_offset = px(0.0);

                for line in lines.iter() {
                    let line_len = line.len();
                    let line_end_ix = line_start_ix + line_len;
                    let line_h = line.size(self.line_height).height;

                    if range.end >= line_start_ix && range.start <= line_end_ix {
                        let mut row_boundaries = Vec::with_capacity(line.wrap_boundaries.len() + 2);
                        row_boundaries.push(0usize);
                        for wb in &line.wrap_boundaries {
                            let run = &line.unwrapped_layout.runs[wb.run_ix];
                            let glyph = &run.glyphs[wb.glyph_ix];
                            row_boundaries.push(glyph.index);
                        }
                        row_boundaries.push(line_len);

                        let row_count = row_boundaries.len().saturating_sub(1);
                        for row_ix in 0..row_count {
                            let row_local_start = row_boundaries[row_ix];
                            let row_local_end = row_boundaries[row_ix + 1];
                            let row_global_start = line_start_ix + row_local_start;
                            let row_global_end = line_start_ix + row_local_end;

                            let sel_s = range.start.max(row_global_start);
                            let sel_e = range.end.min(row_global_end);
                            let crosses_newline = row_ix + 1 == row_count
                                && range.end > line_end_ix
                                && range.start <= line_end_ix;

                            if sel_s < sel_e || crosses_newline {
                                let row_start_x =
                                    line.unwrapped_layout.x_for_index(row_local_start);
                                let x0 = line
                                    .unwrapped_layout
                                    .x_for_index(sel_s.saturating_sub(line_start_ix))
                                    - row_start_x;
                                let mut x1 = line
                                    .unwrapped_layout
                                    .x_for_index(sel_e.saturating_sub(line_start_ix))
                                    - row_start_x;
                                if crosses_newline {
                                    x1 += px(6.0);
                                }
                                let row_top = bounds.top()
                                    + y_offset
                                    + self.line_height * (row_ix as f32)
                                    - scroll_y;
                                quads.push(fill(
                                    Bounds::from_corners(
                                        point(bounds.left() + x0 - scroll_x, row_top),
                                        point(
                                            bounds.left() + x1 - scroll_x,
                                            row_top + self.line_height,
                                        ),
                                    ),
                                    highlight,
                                ));
                            }
                        }
                    }

                    y_offset += line_h;
                    line_start_ix = line_end_ix + 1;
                }
                quads
            }
        }
    }
}

/// 支持中文 IME、剪贴板、单行横向跟随滚动与多行自动换行的原生文本输入框。
pub struct TextInput {
    focus_handle: FocusHandle,
    content: SharedString,
    placeholder: SharedString,
    multiline: bool,
    min_lines: usize,
    max_lines: usize,
    submit_on_enter: bool,
    selected_range: Range<usize>,
    selection_reversed: bool,
    marked_range: Option<Range<usize>>,
    last_layout: Option<TextInputLayout>,
    last_bounds: Option<Bounds<Pixels>>,
    /// 跨 `request_layout` 与 `prepaint` 共享的多行排版结果缓存，避免静止状态下反复 `shape_text`。
    wrapped_cache: Rc<RefCell<Option<CachedWrappedLines>>>,
    scroll_x: Pixels,
    scroll_y: Pixels,
    pending_scroll_to_cursor: bool,
    vertical_move_x: Option<Pixels>,
    is_selecting: bool,
    bg_color: Hsla,
    border_color: Hsla,
    focus_border_color: Hsla,
    text_color: Hsla,
    placeholder_color: Hsla,
    cursor_color: Hsla,
}

impl EventEmitter<TextInputEvent> for TextInput {}

impl TextInput {
    /// 构造一个新的单行文本输入框实例（超宽时自动横向跟随光标滚动）。
    pub fn new(placeholder: impl Into<SharedString>, cx: &mut Context<Self>) -> Self {
        Self::with_config(placeholder, false, 1, 1, true, cx)
    }

    /// 构造一个支持自动换行与按内容自适应增高的多行文本输入框实例。
    ///
    /// - `min_lines` / `max_lines` 控制最小与最大可见行数，超出 `max_lines` 后在框内垂直滚动；
    /// - `submit_on_enter` 为 true 时 `Enter` 触发提交、`Shift+Enter` 换行；为 false 时两者均插入换行。
    pub fn new_multiline(
        placeholder: impl Into<SharedString>,
        min_lines: usize,
        max_lines: usize,
        submit_on_enter: bool,
        cx: &mut Context<Self>,
    ) -> Self {
        let min_l = min_lines.max(1);
        let max_l = max_lines.max(min_l);
        Self::with_config(placeholder, true, min_l, max_l, submit_on_enter, cx)
    }

    fn with_config(
        placeholder: impl Into<SharedString>,
        multiline: bool,
        min_lines: usize,
        max_lines: usize,
        submit_on_enter: bool,
        cx: &mut Context<Self>,
    ) -> Self {
        Self {
            focus_handle: cx.focus_handle(),
            content: "".into(),
            placeholder: placeholder.into(),
            multiline,
            min_lines,
            max_lines,
            submit_on_enter,
            selected_range: 0..0,
            selection_reversed: false,
            marked_range: None,
            last_layout: None,
            last_bounds: None,
            wrapped_cache: Rc::new(RefCell::new(None)),
            scroll_x: px(0.0),
            scroll_y: px(0.0),
            pending_scroll_to_cursor: false,
            vertical_move_x: None,
            is_selecting: false,
            bg_color: gpui::rgb(0xffffff).into(),
            border_color: gpui::rgb(0xd1d5db).into(),
            focus_border_color: gpui::rgb(0x2563eb).into(),
            text_color: gpui::rgb(0x111827).into(),
            placeholder_color: gpui::rgb(0x9ca3af).into(),
            cursor_color: gpui::rgb(0x2563eb).into(),
        }
    }

    /// 同步主题配色（适配系统亮/暗色切换）。
    pub fn apply_colors(
        &mut self,
        bg: Hsla,
        border: Hsla,
        focus_border: Hsla,
        text: Hsla,
        placeholder: Hsla,
        cursor: Hsla,
    ) {
        self.bg_color = bg;
        self.border_color = border;
        self.focus_border_color = focus_border;
        self.text_color = text;
        self.placeholder_color = placeholder;
        self.cursor_color = cursor;
    }

    /// 读取当前文本内容。
    pub fn text(&self) -> String {
        self.content.to_string()
    }

    /// 以编程方式设置文本并把光标移到末尾。
    pub fn set_text(&mut self, value: impl Into<String>, cx: &mut Context<Self>) {
        let raw = value.into();
        let s = sanitize_input_text(&raw, self.multiline);
        let len = s.len();
        self.content = s.into();
        self.selected_range = len..len;
        self.selection_reversed = false;
        self.marked_range = None;
        self.vertical_move_x = None;
        self.pending_scroll_to_cursor = true;
        if len == 0 {
            self.scroll_x = px(0.0);
            self.scroll_y = px(0.0);
        }
        cx.emit(TextInputEvent::Changed(self.content.to_string()));
        cx.notify();
    }

    /// 清空输入框内容。
    pub fn clear(&mut self, cx: &mut Context<Self>) {
        self.set_text("", cx);
    }

    fn left(&mut self, _: &Left, _: &mut Window, cx: &mut Context<Self>) {
        self.vertical_move_x = None;
        if self.selected_range.is_empty() {
            self.move_to(self.previous_boundary(self.cursor_offset()), cx);
        } else {
            self.move_to(self.selected_range.start, cx);
        }
    }

    fn right(&mut self, _: &Right, _: &mut Window, cx: &mut Context<Self>) {
        self.vertical_move_x = None;
        if self.selected_range.is_empty() {
            self.move_to(self.next_boundary(self.selected_range.end), cx);
        } else {
            self.move_to(self.selected_range.end, cx);
        }
    }

    fn up(&mut self, _: &Up, _: &mut Window, cx: &mut Context<Self>) {
        if !self.multiline {
            self.vertical_move_x = None;
            self.move_to(0, cx);
            return;
        }
        let target = self.vertical_target_offset(-1);
        self.move_to_preserving_x(target, cx);
    }

    fn down(&mut self, _: &Down, _: &mut Window, cx: &mut Context<Self>) {
        if !self.multiline {
            self.vertical_move_x = None;
            self.move_to(self.content.len(), cx);
            return;
        }
        let target = self.vertical_target_offset(1);
        self.move_to_preserving_x(target, cx);
    }

    fn select_left(&mut self, _: &SelectLeft, _: &mut Window, cx: &mut Context<Self>) {
        self.vertical_move_x = None;
        self.select_to(self.previous_boundary(self.cursor_offset()), cx);
    }

    fn select_right(&mut self, _: &SelectRight, _: &mut Window, cx: &mut Context<Self>) {
        self.vertical_move_x = None;
        self.select_to(self.next_boundary(self.cursor_offset()), cx);
    }

    fn select_up(&mut self, _: &SelectUp, _: &mut Window, cx: &mut Context<Self>) {
        let target = if self.multiline {
            self.vertical_target_offset(-1)
        } else {
            0
        };
        self.select_to_preserving_x(target, cx);
    }

    fn select_down(&mut self, _: &SelectDown, _: &mut Window, cx: &mut Context<Self>) {
        let target = if self.multiline {
            self.vertical_target_offset(1)
        } else {
            self.content.len()
        };
        self.select_to_preserving_x(target, cx);
    }

    fn select_all(&mut self, _: &SelectAll, _: &mut Window, cx: &mut Context<Self>) {
        self.vertical_move_x = None;
        self.move_to(0, cx);
        self.select_to(self.content.len(), cx);
    }

    fn home(&mut self, _: &Home, _: &mut Window, cx: &mut Context<Self>) {
        self.vertical_move_x = None;
        let target = if self.multiline {
            line_start_offset(&self.content, self.cursor_offset())
        } else {
            0
        };
        self.move_to(target, cx);
    }

    fn end(&mut self, _: &End, _: &mut Window, cx: &mut Context<Self>) {
        self.vertical_move_x = None;
        let target = if self.multiline {
            line_end_offset(&self.content, self.cursor_offset())
        } else {
            self.content.len()
        };
        self.move_to(target, cx);
    }

    fn backspace(&mut self, _: &Backspace, window: &mut Window, cx: &mut Context<Self>) {
        if self.selected_range.is_empty() {
            self.select_to(self.previous_boundary(self.cursor_offset()), cx);
        }
        self.replace_text_in_range(None, "", window, cx);
    }

    fn delete(&mut self, _: &Delete, window: &mut Window, cx: &mut Context<Self>) {
        if self.selected_range.is_empty() {
            self.select_to(self.next_boundary(self.cursor_offset()), cx);
        }
        self.replace_text_in_range(None, "", window, cx);
    }

    fn submit(&mut self, _: &Submit, window: &mut Window, cx: &mut Context<Self>) {
        // 若中文 IME 尚有未确认的组字标记，不提前触发提交
        if self.marked_range.is_some() {
            return;
        }
        if self.multiline && !self.submit_on_enter {
            self.replace_text_in_range(None, "\n", window, cx);
            return;
        }
        cx.emit(TextInputEvent::Submitted);
    }

    fn insert_newline(&mut self, _: &InsertNewline, window: &mut Window, cx: &mut Context<Self>) {
        if self.marked_range.is_some() || !self.multiline {
            return;
        }
        self.replace_text_in_range(None, "\n", window, cx);
    }

    fn paste(&mut self, _: &Paste, window: &mut Window, cx: &mut Context<Self>) {
        if let Some(text) = cx.read_from_clipboard().and_then(|item| item.text()) {
            let sanitized = sanitize_input_text(&text, self.multiline);
            self.replace_text_in_range(None, &sanitized, window, cx);
        }
    }

    fn copy(&mut self, _: &Copy, _: &mut Window, cx: &mut Context<Self>) {
        if !self.selected_range.is_empty() {
            cx.write_to_clipboard(ClipboardItem::new_string(
                self.content[self.selected_range.clone()].to_string(),
            ));
        }
    }

    fn cut(&mut self, _: &Cut, window: &mut Window, cx: &mut Context<Self>) {
        if !self.selected_range.is_empty() {
            cx.write_to_clipboard(ClipboardItem::new_string(
                self.content[self.selected_range.clone()].to_string(),
            ));
            self.replace_text_in_range(None, "", window, cx);
        }
    }

    fn on_mouse_down(
        &mut self,
        event: &MouseDownEvent,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        self.focus_handle.focus(window);
        self.is_selecting = true;
        self.vertical_move_x = None;
        if event.modifiers.shift {
            self.select_to(self.index_for_mouse_position(event.position), cx);
        } else {
            self.move_to(self.index_for_mouse_position(event.position), cx);
        }
    }

    fn on_mouse_up(&mut self, _: &MouseUpEvent, _: &mut Window, _: &mut Context<Self>) {
        self.is_selecting = false;
    }

    fn on_mouse_move(&mut self, event: &MouseMoveEvent, _: &mut Window, cx: &mut Context<Self>) {
        if self.is_selecting {
            self.select_to(self.index_for_mouse_position(event.position), cx);
        }
    }

    fn on_scroll_wheel(
        &mut self,
        event: &ScrollWheelEvent,
        _window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        if !self.multiline {
            return;
        }
        let (Some(layout), Some(bounds)) = (self.last_layout.as_ref(), self.last_bounds.as_ref())
        else {
            return;
        };
        let max_scroll_y = (layout.total_height - bounds.size.height).max(px(0.0));
        if max_scroll_y <= px(0.0) {
            return;
        }
        let delta = event.delta.pixel_delta(layout.line_height);
        // GPUI 的 ScrollWheelEvent 向下滚动时 delta.y 为负，因此用减法映射到正向 scroll_y
        let next_y = (self.scroll_y - delta.y).clamp(px(0.0), max_scroll_y);
        if next_y != self.scroll_y {
            self.scroll_y = next_y;
            self.pending_scroll_to_cursor = false;
            cx.notify();
        }
        cx.stop_propagation();
    }

    /// 计算在多行布局中向上（`dir = -1`）或向下（`dir = 1`）移动一行后的目标字节偏移。
    fn vertical_target_offset(&mut self, dir: i32) -> usize {
        let Some(layout) = self.last_layout.as_ref() else {
            return if dir < 0 { 0 } else { self.content.len() };
        };
        let cursor = self.cursor_offset();
        let pos = layout.position_for_index(cursor);
        let target_x = *self.vertical_move_x.get_or_insert(pos.x);
        let lh = layout.line_height;
        if dir < 0 {
            if pos.y < lh * 0.5 {
                return 0;
            }
            let target_pt = point(target_x, (pos.y - lh * 0.5).max(px(0.0)));
            self.clamp_to_char_boundary(
                layout.closest_index_for_position(target_pt, self.content.len()),
            )
        } else {
            if pos.y + lh >= layout.total_height - px(0.5) {
                return self.content.len();
            }
            let target_pt = point(target_x, pos.y + lh * 1.5);
            self.clamp_to_char_boundary(
                layout.closest_index_for_position(target_pt, self.content.len()),
            )
        }
    }

    fn move_to(&mut self, offset: usize, cx: &mut Context<Self>) {
        self.vertical_move_x = None;
        self.move_to_preserving_x(offset, cx);
    }

    fn move_to_preserving_x(&mut self, offset: usize, cx: &mut Context<Self>) {
        let clamped = self.clamp_to_char_boundary(offset);
        self.selected_range = clamped..clamped;
        self.selection_reversed = false;
        self.pending_scroll_to_cursor = true;
        cx.notify();
    }

    fn cursor_offset(&self) -> usize {
        if self.selection_reversed {
            self.selected_range.start
        } else {
            self.selected_range.end
        }
    }

    fn select_to(&mut self, offset: usize, cx: &mut Context<Self>) {
        self.vertical_move_x = None;
        self.select_to_preserving_x(offset, cx);
    }

    fn select_to_preserving_x(&mut self, offset: usize, cx: &mut Context<Self>) {
        let clamped = self.clamp_to_char_boundary(offset);
        if self.selection_reversed {
            self.selected_range.start = clamped;
        } else {
            self.selected_range.end = clamped;
        }
        if self.selected_range.end < self.selected_range.start {
            self.selection_reversed = !self.selection_reversed;
            self.selected_range = self.selected_range.end..self.selected_range.start;
        }
        self.pending_scroll_to_cursor = true;
        cx.notify();
    }

    fn index_for_mouse_position(&self, position: Point<Pixels>) -> usize {
        if self.content.is_empty() {
            return 0;
        }
        let (Some(bounds), Some(layout)) = (self.last_bounds.as_ref(), self.last_layout.as_ref())
        else {
            return self.content.len();
        };
        if !self.multiline {
            if position.y < bounds.top() {
                return 0;
            }
            if position.y > bounds.bottom() {
                return self.content.len();
            }
            let content_x = px(localize_to_content_x(
                f32::from(position.x),
                f32::from(bounds.left()),
                f32::from(self.scroll_x),
            ));
            return self.clamp_to_char_boundary(
                layout.closest_index_for_position(point(content_x, px(0.0)), self.content.len()),
            );
        }
        let content_pt = point(
            px(localize_to_content_x(
                f32::from(position.x),
                f32::from(bounds.left()),
                f32::from(self.scroll_x),
            )),
            position.y - bounds.top() + self.scroll_y,
        );
        self.clamp_to_char_boundary(
            layout.closest_index_for_position(content_pt, self.content.len()),
        )
    }

    fn clamp_to_char_boundary(&self, idx: usize) -> usize {
        let mut pos = idx.min(self.content.len());
        while pos > 0 && !self.content.is_char_boundary(pos) {
            pos -= 1;
        }
        pos
    }

    fn previous_boundary(&self, offset: usize) -> usize {
        let clamped = self.clamp_to_char_boundary(offset);
        self.content[..clamped]
            .char_indices()
            .next_back()
            .map(|(idx, _)| idx)
            .unwrap_or(0)
    }

    fn next_boundary(&self, offset: usize) -> usize {
        let clamped = self.clamp_to_char_boundary(offset);
        if clamped >= self.content.len() {
            return self.content.len();
        }
        let ch = self.content[clamped..].chars().next();
        match ch {
            Some(c) => clamped + c.len_utf8(),
            None => self.content.len(),
        }
    }

    fn offset_from_utf16(&self, offset: usize) -> usize {
        let mut utf8_offset = 0;
        let mut utf16_count = 0;
        for ch in self.content.chars() {
            if utf16_count >= offset {
                break;
            }
            utf16_count += ch.len_utf16();
            utf8_offset += ch.len_utf8();
        }
        utf8_offset
    }

    fn offset_to_utf16(&self, offset: usize) -> usize {
        let clamped = self.clamp_to_char_boundary(offset);
        self.content[..clamped].encode_utf16().count()
    }

    fn range_to_utf16(&self, range: &Range<usize>) -> Range<usize> {
        self.offset_to_utf16(range.start)..self.offset_to_utf16(range.end)
    }

    fn range_from_utf16(&self, range_utf16: &Range<usize>) -> Range<usize> {
        self.offset_from_utf16(range_utf16.start)..self.offset_from_utf16(range_utf16.end)
    }
}

impl Focusable for TextInput {
    fn focus_handle(&self, _cx: &App) -> FocusHandle {
        self.focus_handle.clone()
    }
}

impl EntityInputHandler for TextInput {
    fn text_for_range(
        &mut self,
        range_utf16: Range<usize>,
        actual_range: &mut Option<Range<usize>>,
        _window: &mut Window,
        _cx: &mut Context<Self>,
    ) -> Option<String> {
        let range = self.range_from_utf16(&range_utf16);
        actual_range.replace(self.range_to_utf16(&range));
        Some(self.content[range].to_string())
    }

    fn selected_text_range(
        &mut self,
        _ignore_disabled_input: bool,
        _window: &mut Window,
        _cx: &mut Context<Self>,
    ) -> Option<UTF16Selection> {
        Some(UTF16Selection {
            range: self.range_to_utf16(&self.selected_range),
            reversed: self.selection_reversed,
        })
    }

    fn marked_text_range(
        &self,
        _window: &mut Window,
        _cx: &mut Context<Self>,
    ) -> Option<Range<usize>> {
        self.marked_range
            .as_ref()
            .map(|range| self.range_to_utf16(range))
    }

    fn unmark_text(&mut self, _window: &mut Window, _cx: &mut Context<Self>) {
        self.marked_range = None;
    }

    fn replace_text_in_range(
        &mut self,
        range_utf16: Option<Range<usize>>,
        new_text: &str,
        _window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        let range = range_utf16
            .as_ref()
            .map(|r| self.range_from_utf16(r))
            .or_else(|| self.marked_range.clone())
            .unwrap_or_else(|| self.selected_range.clone());
        let start = self.clamp_to_char_boundary(range.start);
        let end = self.clamp_to_char_boundary(range.end.max(start));

        let clean_text = sanitize_input_text(new_text, self.multiline);
        let next = format!(
            "{}{}{}",
            &self.content[..start],
            clean_text,
            &self.content[end..]
        );
        self.content = next.into();
        let new_cursor = start + clean_text.len();
        self.selected_range = new_cursor..new_cursor;
        self.selection_reversed = false;
        self.marked_range = None;
        self.vertical_move_x = None;
        self.pending_scroll_to_cursor = true;
        cx.emit(TextInputEvent::Changed(self.content.to_string()));
        cx.notify();
    }

    fn replace_and_mark_text_in_range(
        &mut self,
        range_utf16: Option<Range<usize>>,
        new_text: &str,
        new_selected_range_utf16: Option<Range<usize>>,
        _window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        let range = range_utf16
            .as_ref()
            .map(|r| self.range_from_utf16(r))
            .or_else(|| self.marked_range.clone())
            .unwrap_or_else(|| self.selected_range.clone());
        let start = self.clamp_to_char_boundary(range.start);
        let end = self.clamp_to_char_boundary(range.end.max(start));

        let clean_text = sanitize_input_text(new_text, self.multiline);
        let next = format!(
            "{}{}{}",
            &self.content[..start],
            clean_text,
            &self.content[end..]
        );
        self.content = next.into();
        if !clean_text.is_empty() {
            self.marked_range = Some(start..start + clean_text.len());
        } else {
            self.marked_range = None;
        }
        self.selected_range = new_selected_range_utf16
            .as_ref()
            .map(|r| self.range_from_utf16(r))
            .map(|nr| {
                let s = self.clamp_to_char_boundary((nr.start + start).min(self.content.len()));
                let e = self.clamp_to_char_boundary((nr.end + start).min(self.content.len()));
                s..e
            })
            .unwrap_or_else(|| start + clean_text.len()..start + clean_text.len());
        self.vertical_move_x = None;
        self.pending_scroll_to_cursor = true;
        cx.emit(TextInputEvent::Changed(self.content.to_string()));
        cx.notify();
    }

    fn bounds_for_range(
        &mut self,
        range_utf16: Range<usize>,
        bounds: Bounds<Pixels>,
        _window: &mut Window,
        _cx: &mut Context<Self>,
    ) -> Option<Bounds<Pixels>> {
        let layout = self.last_layout.as_ref()?;
        let range = self.range_from_utf16(&range_utf16);
        let start_pos = layout.position_for_index(range.start);
        let end_pos = layout.position_for_index(range.end);
        let left = (bounds.left() + start_pos.x - self.scroll_x)
            .clamp(bounds.left(), bounds.right());
        let top = (bounds.top() + start_pos.y - self.scroll_y)
            .clamp(bounds.top(), bounds.bottom());
        let right = if start_pos.y == end_pos.y {
            (bounds.left() + end_pos.x - self.scroll_x).clamp(left, bounds.right())
        } else {
            bounds.right()
        };
        let bottom = (top + layout.line_height).clamp(top, bounds.bottom());
        Some(Bounds::from_corners(point(left, top), point(right, bottom)))
    }

    fn character_index_for_point(
        &mut self,
        pt: Point<Pixels>,
        _window: &mut Window,
        _cx: &mut Context<Self>,
    ) -> Option<usize> {
        let bounds = self.last_bounds?;
        let local = bounds.localize(&pt)?;
        let layout = self.last_layout.as_ref()?;
        let content_pt = point(local.x + self.scroll_x, local.y + self.scroll_y);
        let utf8_index = self.clamp_to_char_boundary(
            layout.closest_index_for_position(content_pt, self.content.len()),
        );
        Some(self.offset_to_utf16(utf8_index))
    }
}

impl Render for TextInput {
    fn render(&mut self, window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let focused = self.focus_handle.is_focused(window);
        let border = if focused {
            self.focus_border_color
        } else {
            self.border_color
        };
        div()
            .key_context("RouterTextInput")
            .track_focus(&self.focus_handle)
            .cursor(CursorStyle::IBeam)
            .on_action(cx.listener(Self::backspace))
            .on_action(cx.listener(Self::delete))
            .on_action(cx.listener(Self::left))
            .on_action(cx.listener(Self::right))
            .on_action(cx.listener(Self::up))
            .on_action(cx.listener(Self::down))
            .on_action(cx.listener(Self::select_left))
            .on_action(cx.listener(Self::select_right))
            .on_action(cx.listener(Self::select_up))
            .on_action(cx.listener(Self::select_down))
            .on_action(cx.listener(Self::select_all))
            .on_action(cx.listener(Self::home))
            .on_action(cx.listener(Self::end))
            .on_action(cx.listener(Self::paste))
            .on_action(cx.listener(Self::copy))
            .on_action(cx.listener(Self::cut))
            .on_action(cx.listener(Self::submit))
            .on_action(cx.listener(Self::insert_newline))
            .on_mouse_down(MouseButton::Left, cx.listener(Self::on_mouse_down))
            .on_mouse_up(MouseButton::Left, cx.listener(Self::on_mouse_up))
            .on_mouse_up_out(MouseButton::Left, cx.listener(Self::on_mouse_up))
            .on_mouse_move(cx.listener(Self::on_mouse_move))
            .on_scroll_wheel(cx.listener(Self::on_scroll_wheel))
            .w_full()
            .px_2p5()
            .py_1p5()
            .rounded_md()
            .bg(self.bg_color)
            .border_1()
            .border_color(border)
            .text_sm()
            .text_color(self.text_color)
            .overflow_hidden()
            .child(TextLineElement {
                input: cx.entity().clone(),
            })
    }
}

struct TextLineElement {
    input: Entity<TextInput>,
}

struct TextLinePrepaint {
    layout: Option<TextInputLayout>,
    cursor: Option<PaintQuad>,
    selections: Vec<PaintQuad>,
    scroll_x: Pixels,
    scroll_y: Pixels,
}

/// 根据当前内容、占位符和 IME 组字区间构造 GPUI `TextRun` 列表。
fn build_text_runs(
    display_text: &str,
    has_content: bool,
    marked_range: Option<&Range<usize>>,
    font: gpui::Font,
    text_color: Hsla,
) -> Vec<TextRun> {
    let base_run = TextRun {
        len: display_text.len(),
        font,
        color: text_color,
        background_color: None,
        underline: None,
        strikethrough: None,
    };
    if has_content {
        if let Some(marked) = marked_range {
            let mut m_start = marked.start.min(display_text.len());
            while m_start > 0 && !display_text.is_char_boundary(m_start) {
                m_start -= 1;
            }
            let mut m_end = marked.end.min(display_text.len()).max(m_start);
            while m_end > m_start && !display_text.is_char_boundary(m_end) {
                m_end -= 1;
            }
            return vec![
                TextRun {
                    len: m_start,
                    ..base_run.clone()
                },
                TextRun {
                    len: m_end - m_start,
                    underline: Some(UnderlineStyle {
                        color: Some(base_run.color),
                        thickness: px(1.0),
                        wavy: false,
                    }),
                    ..base_run.clone()
                },
                TextRun {
                    len: display_text.len() - m_end,
                    ..base_run
                },
            ]
            .into_iter()
            .filter(|r| r.len > 0)
            .collect();
        }
    }
    vec![base_run]
}

impl IntoElement for TextLineElement {
    type Element = Self;
    fn into_element(self) -> Self::Element {
        self
    }
}

impl Element for TextLineElement {
    type RequestLayoutState = ();
    type PrepaintState = TextLinePrepaint;

    fn id(&self) -> Option<ElementId> {
        None
    }

    fn source_location(&self) -> Option<&'static core::panic::Location<'static>> {
        None
    }

    fn request_layout(
        &mut self,
        _id: Option<&GlobalElementId>,
        _inspector_id: Option<&gpui::InspectorElementId>,
        window: &mut Window,
        cx: &mut App,
    ) -> (LayoutId, Self::RequestLayoutState) {
        let input = self.input.read(cx);
        let multiline = input.multiline;
        let min_lines = input.min_lines;
        let max_lines = input.max_lines;
        let line_height = window.line_height();

        if !multiline {
            let mut style = Style::default();
            style.size.width = relative(1.).into();
            style.size.height = line_height.into();
            return (window.request_layout(style, [], cx), ());
        }

        // 在进入 measure 闭包前捕获当前继承的文字样式与文本，避免离开外层 div 样式作用域后丢失字号/行高
        let text_style = window.text_style();
        let font_size = text_style.font_size.to_pixels(window.rem_size());
        let font = text_style.font();
        let has_content = !input.content.is_empty();
        let (display_text, text_color) = if has_content {
            (input.content.clone(), input.text_color)
        } else {
            (input.placeholder.clone(), input.placeholder_color)
        };
        let marked_range = input.marked_range.clone();
        let wrapped_cache = Rc::clone(&input.wrapped_cache);

        let mut style = Style::default();
        style.size.width = relative(1.).into();
        let layout_id = window.request_measured_layout(
            style,
            move |known_dimensions, available_space, window, _cx| {
                let avail_w = known_dimensions.width.or(match available_space.width {
                    AvailableSpace::Definite(w) => Some(w),
                    _ => None,
                });
                let wrap_width = avail_w.map(|w| (w - px(2.0)).max(px(16.0)));
                let (_, total_h) = shape_wrapped_cached(
                    &wrapped_cache,
                    window,
                    display_text.clone(),
                    has_content,
                    marked_range.clone(),
                    font.clone(),
                    text_color,
                    font_size,
                    line_height,
                    wrap_width,
                );
                let box_h = px(compute_multiline_box_height(
                    f32::from(total_h),
                    f32::from(line_height),
                    min_lines,
                    max_lines,
                ));
                Size {
                    width: avail_w.unwrap_or(px(0.0)),
                    height: box_h,
                }
            },
        );
        (layout_id, ())
    }

    fn prepaint(
        &mut self,
        _id: Option<&GlobalElementId>,
        _inspector_id: Option<&gpui::InspectorElementId>,
        bounds: Bounds<Pixels>,
        _req: &mut Self::RequestLayoutState,
        window: &mut Window,
        cx: &mut App,
    ) -> Self::PrepaintState {
        let input = self.input.read(cx);
        let content = input.content.clone();
        let has_content = !content.is_empty();
        let multiline = input.multiline;
        let selected_range = input.selected_range.clone();
        let cursor = input.cursor_offset();
        let cursor_color = input.cursor_color;
        let prev_scroll_x = input.scroll_x;
        let prev_scroll_y = input.scroll_y;
        let follow_cursor = input.pending_scroll_to_cursor;
        let style = window.text_style();
        let line_height = window.line_height();

        let (display_text, text_color) = if !has_content {
            (input.placeholder.clone(), input.placeholder_color)
        } else {
            (content, input.text_color)
        };

        let font_size = style.font_size.to_pixels(window.rem_size());
        let font = style.font();
        let marked_range = input.marked_range.clone();
        let wrapped_cache = Rc::clone(&input.wrapped_cache);

        let layout = if multiline {
            // 预留 2px 右侧余量给 1.8px 竖线光标，防止行末光标被 ContentMask 裁掉
            let wrap_width = Some((bounds.size.width - px(2.0)).max(px(16.0)));
            let (wrapped, total_height) = shape_wrapped_cached(
                &wrapped_cache,
                window,
                display_text,
                has_content,
                marked_range,
                font,
                text_color,
                font_size,
                line_height,
                wrap_width,
            );
            TextInputLayout {
                lines: LayoutLines::Wrapped(wrapped),
                line_height,
                total_width: bounds.size.width,
                total_height,
                has_content,
            }
        } else {
            let runs = build_text_runs(
                &display_text,
                has_content,
                marked_range.as_ref(),
                font,
                text_color,
            );
            let line = window
                .text_system()
                .shape_line(display_text, font_size, &runs, None);
            let total_width = line.width;
            TextInputLayout {
                lines: LayoutLines::Single(line),
                line_height,
                total_width,
                total_height: line_height,
                has_content,
            }
        };

        let cursor_pos = layout.position_for_index(cursor);
        let caret_w = px(1.8);

        // 根据单行/多行模式计算最新滚动偏移，确保光标永不跑出可见边界
        let (scroll_x, scroll_y) = if multiline {
            let max_y = (layout.total_height - bounds.size.height).max(px(0.0));
            let next_y = if follow_cursor {
                px(compute_cursor_scroll_offset(
                    f32::from(prev_scroll_y),
                    f32::from(cursor_pos.y),
                    f32::from(cursor_pos.y + line_height),
                    f32::from(bounds.size.height),
                    f32::from(layout.total_height),
                    0.0,
                ))
            } else {
                prev_scroll_y.clamp(px(0.0), max_y)
            };
            (px(0.0), next_y)
        } else {
            let content_w = (layout.total_width + px(4.0)).max(cursor_pos.x + caret_w + px(2.0));
            let max_x = (content_w - bounds.size.width).max(px(0.0));
            let next_x = if follow_cursor {
                px(compute_cursor_scroll_offset(
                    f32::from(prev_scroll_x),
                    f32::from(cursor_pos.x),
                    f32::from(cursor_pos.x + caret_w),
                    f32::from(bounds.size.width),
                    f32::from(content_w),
                    8.0,
                ))
            } else {
                prev_scroll_x.clamp(px(0.0), max_x)
            };
            (next_x, px(0.0))
        };

        let (selections, cursor_quad) = if selected_range.is_empty() {
            let caret_x = (bounds.left() + cursor_pos.x - scroll_x)
                .min((bounds.right() - caret_w).max(bounds.left()));
            let caret_y = bounds.top() + cursor_pos.y - scroll_y;
            let caret_h = if multiline {
                line_height
            } else {
                bounds.bottom() - bounds.top()
            };
            (
                Vec::new(),
                Some(fill(
                    Bounds::new(point(caret_x, caret_y), size(caret_w, caret_h)),
                    cursor_color,
                )),
            )
        } else {
            (
                layout.selection_quads(selected_range, bounds, scroll_x, scroll_y),
                None,
            )
        };

        TextLinePrepaint {
            layout: Some(layout),
            cursor: cursor_quad,
            selections,
            scroll_x,
            scroll_y,
        }
    }

    fn paint(
        &mut self,
        _id: Option<&GlobalElementId>,
        _inspector_id: Option<&gpui::InspectorElementId>,
        bounds: Bounds<Pixels>,
        _req: &mut Self::RequestLayoutState,
        prepaint: &mut Self::PrepaintState,
        window: &mut Window,
        cx: &mut App,
    ) {
        let focus_handle = self.input.read(cx).focus_handle.clone();
        window.handle_input(
            &focus_handle,
            ElementInputHandler::new(bounds, self.input.clone()),
            cx,
        );
        let layout = prepaint.layout.take().unwrap();
        let scroll_x = prepaint.scroll_x;
        let scroll_y = prepaint.scroll_y;
        let line_height = layout.line_height;

        // 使用 ContentMask 严格裁剪到输入框内部边界，避免较长占位符或用户输入越界绘制
        window.with_content_mask(Some(ContentMask { bounds }), |window| {
            for sel in prepaint.selections.drain(..) {
                window.paint_quad(sel);
            }
            match &layout.lines {
                LayoutLines::Single(line) => {
                    let origin = point(bounds.left() - scroll_x, bounds.top());
                    let _ = line.paint(origin, line_height, window, cx);
                }
                LayoutLines::Wrapped(lines) => {
                    let mut origin = point(bounds.left() - scroll_x, bounds.top() - scroll_y);
                    for line in lines.iter() {
                        let line_h = line.size(line_height).height;
                        // 跳过完全位于可见区域上/下方的段落行，减少长文本无效绘制
                        if origin.y + line_h >= bounds.top() && origin.y <= bounds.bottom() {
                            let _ = line.paint(
                                origin,
                                line_height,
                                TextAlign::Left,
                                Some(bounds),
                                window,
                                cx,
                            );
                        }
                        origin.y += line_h;
                    }
                }
            }
            if focus_handle.is_focused(window) {
                if let Some(cursor) = prepaint.cursor.take() {
                    window.paint_quad(cursor);
                }
            }
        });
        self.input.update(cx, |input, _| {
            input.last_layout = Some(layout);
            input.last_bounds = Some(bounds);
            input.scroll_x = scroll_x;
            input.scroll_y = scroll_y;
            input.pending_scroll_to_cursor = false;
        });
    }
}

/// 清洗粘贴或输入的换行符：多行模式统一为 `\n` 保留段落，单行模式折叠为单个空格。
pub(crate) fn sanitize_input_text(text: &str, multiline: bool) -> String {
    let normalized = text.replace("\r\n", "\n").replace('\r', "\n");
    if multiline {
        normalized
    } else {
        normalized.replace('\n', " ")
    }
}

/// 计算一维视口跟随光标滚动的新偏移量（单行用于水平 `scroll_x`，多行用于垂直 `scroll_y`）。
///
/// 仅在光标区间 `[cursor_start, cursor_end]` 超出当前可视窗口时推进滚动，避免正常打字时视角晃动。
pub(crate) fn compute_cursor_scroll_offset(
    current_scroll: f32,
    cursor_start: f32,
    cursor_end: f32,
    viewport_extent: f32,
    content_extent: f32,
    edge_padding: f32,
) -> f32 {
    if viewport_extent <= 0.0 || content_extent <= viewport_extent {
        return 0.0;
    }
    let max_scroll = (content_extent - viewport_extent).max(0.0);
    let mut scroll = current_scroll.clamp(0.0, max_scroll);
    let pad = edge_padding.min(viewport_extent * 0.25).max(0.0);

    if cursor_start < scroll + pad {
        scroll = (cursor_start - pad).max(0.0);
    } else if cursor_end > scroll + viewport_extent - pad {
        scroll = (cursor_end - viewport_extent + pad).min(max_scroll);
    }
    scroll.clamp(0.0, max_scroll)
}

/// 计算多行输入框在 `[min_lines, max_lines]` 区间内的自适应渲染高度。
pub(crate) fn compute_multiline_box_height(
    content_height: f32,
    line_height: f32,
    min_lines: usize,
    max_lines: usize,
) -> f32 {
    let min_l = min_lines.max(1) as f32;
    let max_l = max_lines.max(min_lines.max(1)) as f32;
    let min_h = line_height * min_l;
    let max_h = line_height * max_l;
    content_height.clamp(min_h, max_h)
}

/// 将窗口坐标系下的水平坐标换算到已滚动的内容坐标系。
pub(crate) fn localize_to_content_x(pt_x: f32, bounds_left: f32, scroll_x: f32) -> f32 {
    (pt_x - bounds_left) + scroll_x
}

/// 返回光标所在逻辑行（以 `\n` 划分）的行首 UTF-8 字节偏移。
pub(crate) fn line_start_offset(text: &str, cursor: usize) -> usize {
    let mut pos = cursor.min(text.len());
    while pos > 0 && !text.is_char_boundary(pos) {
        pos -= 1;
    }
    text[..pos].rfind('\n').map(|idx| idx + 1).unwrap_or(0)
}

/// 返回光标所在逻辑行（以 `\n` 划分）的行尾 UTF-8 字节偏移。
pub(crate) fn line_end_offset(text: &str, cursor: usize) -> usize {
    let mut pos = cursor.min(text.len());
    while pos > 0 && !text.is_char_boundary(pos) {
        pos -= 1;
    }
    text[pos..]
        .find('\n')
        .map(|rel| pos + rel)
        .unwrap_or(text.len())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_single_line_scroll_follows_cursor_when_text_overflows() {
        // 复现截图中 270px 宽输入框输入超长文本（内容宽 360px、光标在 355px）被硬裁切的问题
        let scrolled = compute_cursor_scroll_offset(0.0, 355.0, 357.0, 270.0, 360.0, 8.0);
        assert!(
            scrolled >= 85.0 && scrolled <= 90.0,
            "超宽输入时视口应自动右滚以露出光标，实际 scroll_x={scrolled}"
        );

        // 光标左移回起点附近时应平滑回滚至 0
        let back = compute_cursor_scroll_offset(scrolled, 4.0, 6.0, 270.0, 360.0, 8.0);
        assert_eq!(back, 0.0);

        // 内容未超宽时始终为 0
        let fits = compute_cursor_scroll_offset(40.0, 120.0, 122.0, 270.0, 200.0, 8.0);
        assert_eq!(fits, 0.0);
    }

    #[test]
    fn test_multiline_box_height_grows_within_min_and_max_lines() {
        let lh = 20.0;
        // 空文本时保持 min_lines=2 的舒适初始高度
        assert_eq!(compute_multiline_box_height(20.0, lh, 2, 6), 40.0);
        // 自动折成 4 行时自适应撑高到 80px
        assert_eq!(compute_multiline_box_height(80.0, lh, 2, 6), 80.0);
        // 超过 max_lines=6 时封顶 120px，交由垂直滚动承载
        assert_eq!(compute_multiline_box_height(180.0, lh, 2, 6), 120.0);
    }

    #[test]
    fn test_multiline_scroll_follows_cursor_vertically() {
        // 视口 120px（6行）、内容 180px（9行），光标在第 8 行 [140, 160]
        let y = compute_cursor_scroll_offset(0.0, 140.0, 160.0, 120.0, 180.0, 0.0);
        assert_eq!(y, 40.0);
        // 光标上移至第 1 行 [0, 20] 时回滚到顶部
        let top = compute_cursor_scroll_offset(y, 0.0, 20.0, 120.0, 180.0, 0.0);
        assert_eq!(top, 0.0);
    }

    #[test]
    fn test_sanitize_input_text_preserves_newlines_only_in_multiline() {
        assert_eq!(
            sanitize_input_text("第一行\r\n第二行\n第三行", false),
            "第一行 第二行 第三行"
        );
        assert_eq!(
            sanitize_input_text("第一行\r\n第二行\r第三行\n", true),
            "第一行\n第二行\n第三行\n"
        );
    }

    #[test]
    fn test_localize_to_content_x_respects_bounds_and_scroll() {
        // 输入框位于窗口 x=1000，已横向滚动 80px，点击窗口 x=1050 应对应内容 x=130
        assert_eq!(localize_to_content_x(1050.0, 1000.0, 80.0), 130.0);
    }

    #[test]
    fn test_line_start_and_end_offsets_handle_utf8_multiline() {
        let text = "如果 P0_notification_receiver\n配置不为空\n则发通知";
        let line2_mid = text.find("不为空").unwrap();
        let start = line_start_offset(text, line2_mid);
        let end = line_end_offset(text, line2_mid);
        assert_eq!(&text[start..end], "配置不为空");
    }
}
