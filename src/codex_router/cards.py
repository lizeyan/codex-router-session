"""Codex Desktop 原生交互式卡片渲染与落盘管理（v1.7，零第三方依赖）。

设计约束（对齐 visualize 规范与主机桥接实测）：
1. 输出严格为合法 HTML 片段（不含 <!doctype>/<html>/<head>/<body>），完全复用主机主题 CSS 变量，
   绝不硬编码浅色/深色字面量，不嵌套 .card，不在 .card 内使用 .text-muted。
2. 通知卡片（单条或合并批量）展示会话完整进展上下文（项目、大方向、当前进展、风险、现象与建议下一步），
   每个按钮在点击事件处理器内同步调用 window.openai.sendFollowUpMessage（满足 userActivation 校验），
   同时乐观更新局部状态并经 setWidgetState 的 privateContent 持久化（modelContent 置 null，避免向模型堆积历史 visualization_state_* 快照）。
3. 统一派发确认卡片支持单候选、多候选（Top 5）与「新建会话（项目目录/自定义路径/Worktree/标题）」同卡一站式确认，
   采用「先在卡内调整选项，再点击确认派发」交互；「取消派发」在本地零 token 生效。
"""

from __future__ import annotations

import html
import json
import re
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from codex_router.config import RouterConfig
from codex_router.extractor import build_thread_url, truncate_text
from codex_router.store import RouterStore

VISUALIZE_REF_START = "\ue200visualize\ue202"
VISUALIZE_REF_END = "\ue201"

CARD_FILE_GLOBS: tuple[str, ...] = ("router-notify-*.html", "router-dispatch-*.html")

STRATEGY_META: dict[str, dict[str, str]] = {
    "direct_turn_start": {
        "label": "直接派发至该会话（direct_turn_start）",
        "desc": "在原会话立即启动新回合执行，完整延续既有上下文。",
    },
    "steer": {
        "label": "中途引导当前会话（steer）",
        "desc": "将补充指令直接注入正在运行的回合，动态纠偏或聚焦方向。",
    },
    "fork_worktree": {
        "label": "新建独立 Git Worktree 分叉（fork_worktree）",
        "desc": "在隔离 Git worktree 目录并行执行，不覆盖原会话未提交改动（亦不含原会话未提交改动）。",
    },
    "fork_shared": {
        "label": "共享当前目录分叉（fork_shared）",
        "desc": "共享原工作目录分叉出新会话，仅适合只读排查、日志核查或方案调研。",
    },
    "queue": {
        "label": "末尾排队等待（queue）",
        "desc": "加入该会话待执行队列，等当前回合落盘结束后顺序执行。",
    },
    "interrupt": {
        "label": "打断当前任务重来（interrupt）",
        "desc": "立刻中止目标会话正在运行的回合，改为执行本次新指令。",
    },
}

EVENT_TYPE_META: dict[str, dict[str, str]] = {
    "hard_error": {
        "badge": "硬异常",
        "state_label": "异常中断",
        "tone": "danger",
        "detail_label": "异常现象",
    },
    "human_block_timeout": {
        "badge": "人工阻塞",
        "state_label": "等待处理",
        "tone": "warning",
        "detail_label": "阻塞状态",
    },
    "silent_hang": {
        "badge": "静默卡滞",
        "state_label": "疑似卡滞",
        "tone": "warning",
        "detail_label": "卡滞状态",
    },
    "retry_loop": {
        "badge": "连续重试",
        "state_label": "重试受阻",
        "tone": "warning",
        "detail_label": "重试现象",
    },
    "unread_stale": {
        "badge": "未读滞留",
        "state_label": "未读待看",
        "tone": "warning",
        "detail_label": "滞留状态",
    },
    "read_idle": {
        "badge": "已读未续",
        "state_label": "等待跟进",
        "tone": "warning",
        "detail_label": "滞留状态",
    },
    "milestone": {
        "badge": "阶段完成",
        "state_label": "本轮完成",
        "tone": "info",
        "detail_label": "完成状态",
    },
    "priority_milestone": {
        "badge": "高优进展",
        "state_label": "本轮完成",
        "tone": "info",
        "detail_label": "进展状态",
    },
    "priority_fadeout": {
        "badge": "高优消退确认",
        "state_label": "待你确认",
        "tone": "warning",
        "detail_label": "判定依据",
    },
}

SESSION_STATUS_LABELS: dict[str, str] = {
    "active": "运行中",
    "idle": "空闲",
    "notLoaded": "未加载",
    "systemError": "异常",
}


def _escape_html(value: Any) -> str:
    """转义 HTML 文本与属性值，防止任意会话标题或 prompt 造成注入。"""
    return html.escape(str(value or ""), quote=True)


def _safe_json_for_script(data: Any) -> str:
    """将对象序列化为可安全嵌入 <script> 的 JSON 字符串（严格转义 < / > / & 及行分隔符）。"""
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _sanitize_dom_id(raw_id: str) -> str:
    """清洗 DOM 根容器 ID，仅保留 ASCII 字母、数字与连字符。"""
    cleaned = re.sub(r"[^a-zA-Z0-9-]+", "-", raw_id).strip("-")
    return cleaned or f"cr-{uuid.uuid4().hex[:8]}"


def strip_redundant_next_step(detail: str, next_step: str = "") -> str:
    """剥离滞留事件 detail 尾部附带的「；建议下一步：/；待跟进：」段，避免与独立展示项重复。"""
    text = (detail or "").strip()
    if not text:
        return ""
    for marker in ("；建议下一步：", "; 建议下一步：", "；待跟进：", "; 待跟进："):
        idx = text.find(marker)
        if idx != -1:
            prefix = text[:idx].strip()
            if prefix:
                return prefix
    clean_next = (next_step or "").strip()
    if clean_next and text.endswith(clean_next) and len(text) > len(clean_next) + 2:
        candidate = text[: -len(clean_next)].rstrip("；;:： ")
        if candidate:
            return candidate
    return text


def _clean_optional_text(value: Any, *, max_chars: int) -> str:
    """过滤占位词（无/-/暂无）并截断，避免卡片渲染无意义的空白提示行。"""
    text = str(value or "").strip()
    if not text or text in ("无", "-", "—", "暂无", "暂无阻塞", "无阻塞"):
        return ""
    return truncate_text(text, max_chars)


def format_visualize_reference(card_path: Path) -> str:
    """生成 Codex Desktop 可识别的原生 inline visualize 卡片引用行。"""
    resolved = Path(card_path).expanduser().resolve()
    payload = json.dumps(
        {"path": str(resolved)}, ensure_ascii=False, separators=(",", ":")
    )
    return f"{VISUALIZE_REF_START}{payload}{VISUALIZE_REF_END}"


def resolve_router_cards_dir(
    config: RouterConfig,
    store: Optional[RouterStore] = None,
    *,
    router_thread_id: Optional[str] = None,
    router_created_at: Optional[float] = None,
    codex_home: Optional[Path] = None,
) -> Optional[Path]:
    """解析当前 Router 会话专属的交互卡片输出目录（始终使用 resolve 后的真实绝对路径）。

    解析顺序：
    1. 显式配置的 config.cards_output_dir（常用于单测或自定义挂载）；
    2. 若已绑定 router_thread_id，优先复用 ~/.codex/visualizations/*/*/*/<router_thread_id> 下已有目录；
    3. 否则按 router_created_at（本地日期 YYYY/MM/DD）创建对应目录；
    4. 若未配置目录且尚未绑定 Router 会话，返回 None 并自动降级为纯文本交互，避免污染全局目录。
    """
    if config.cards_output_dir is not None:
        explicit_dir = Path(config.cards_output_dir).expanduser().resolve()
        explicit_dir.mkdir(parents=True, exist_ok=True)
        return explicit_dir

    tid = (
        router_thread_id
        or (store.get_meta("router_thread_id") if store is not None else None)
        or ""
    ).strip()
    if not tid:
        return None

    home_dir = (
        Path(codex_home).expanduser().resolve()
        if codex_home is not None
        else Path("~/.codex").expanduser().resolve()
    )
    vis_root = home_dir / "visualizations"
    if vis_root.exists():
        existing = sorted(
            [p for p in vis_root.glob(f"*/*/*/{tid}") if p.is_dir()],
            key=lambda p: str(p),
            reverse=True,
        )
        if existing:
            return existing[0].resolve()

    created_ts = router_created_at
    if created_ts is None and store is not None:
        saved_created = store.get_meta("router_created_at")
        if saved_created:
            try:
                created_ts = float(saved_created)
            except ValueError:
                created_ts = None
    lt = time.localtime(created_ts if created_ts is not None else time.time())
    target_dir = (
        vis_root
        / f"{lt.tm_year:04d}"
        / f"{lt.tm_mon:02d}"
        / f"{lt.tm_mday:02d}"
        / tid
    )
    target_dir.mkdir(parents=True, exist_ok=True)
    return target_dir.resolve()


def prune_old_card_files(cards_dir: Path, *, max_files: int = 80) -> int:
    """按修改时间倒序仅清理超出保留上限的 Router 卡片文件，绝不误删其他文件。"""
    if max_files <= 0 or not cards_dir.exists():
        return 0
    candidates: list[Path] = []
    for pattern in CARD_FILE_GLOBS:
        candidates.extend(p for p in cards_dir.glob(pattern) if p.is_file())
    if len(candidates) <= max_files:
        return 0
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    removed = 0
    for stale in candidates[max_files:]:
        try:
            stale.unlink()
            removed += 1
        except OSError:
            continue
    return removed


def _build_notification_actions(
    *,
    event_id: str,
    event_type: str,
    thread_id: str,
    short_id: str,
    title: str,
    thread_url: str,
    payload: Optional[dict[str, Any]] = None,
) -> list[dict[str, str]]:
    """按事件类型生成分层快捷动作列表：跳转会话使用原生 <a> 深链直达，控制动作通过 follow-up 回传。"""
    safe_title = truncate_text(title, 40) or short_id
    quoted_tid = json.dumps(thread_id, ensure_ascii=False)
    quoted_eid = json.dumps(event_id, ensure_ascii=False)
    extra = payload or {}

    def _open_session_action(variant: str) -> Optional[dict[str, str]]:
        if not thread_url:
            return None
        return {
            "id": "open_session",
            "kind": "link",
            "label": "前往会话",
            "variant": variant,
            "href": thread_url,
        }

    suppress_turn_action = {
        "id": "suppress_turn",
        "kind": "followup",
        "label": "屏蔽本轮提醒",
        "variant": "primary",
        "done_label": "已屏蔽本轮提醒",
        "done_tone": "done",
        "title": f"屏蔽「{safe_title}」本轮滞留提醒",
        "prompt": (
            f"[Router卡片操作] action=suppress_followup scope=current_turn thread_id={thread_id}\n"
            f"请立即调用 alerts_control(action=\"suppress_followup\", thread_id={quoted_tid}, scope=\"current_turn\") "
            f"屏蔽会话「{safe_title}」（{short_id}）本轮的滞留提醒。"
        ),
    }
    suppress_forever_action = {
        "id": "suppress_forever",
        "kind": "followup",
        "label": "永久屏蔽此会话",
        "variant": "secondary",
        "done_label": "已永久屏蔽提醒",
        "done_tone": "done",
        "title": f"永久屏蔽「{safe_title}」滞留提醒",
        "prompt": (
            f"[Router卡片操作] action=suppress_followup scope=session thread_id={thread_id}\n"
            f"请立即调用 alerts_control(action=\"suppress_followup\", thread_id={quoted_tid}, scope=\"session\") "
            f"永久屏蔽会话「{safe_title}」（{short_id}）的滞留跟进提醒。"
        ),
    }
    ack_action = {
        "id": "ack",
        "kind": "followup",
        "label": "确认已知晓",
        "variant": "ghost",
        "done_label": "已确认告警",
        "done_tone": "done",
        "title": f"确认「{safe_title}」告警",
        "prompt": (
            f"[Router卡片操作] action=ack event_id={event_id} thread_id={thread_id}\n"
            f"请立即调用 alerts_control(action=\"ack\", event_id={quoted_eid}) "
            f"将会话「{safe_title}」（{short_id}）的该条告警标记为已确认。"
        ),
    }

    def _compact(actions: list[Optional[dict[str, str]]]) -> list[dict[str, str]]:
        return [act for act in actions if act is not None]

    if event_type in ("unread_stale", "read_idle"):
        return _compact(
            [
                suppress_turn_action,
                suppress_forever_action,
                _open_session_action("ghost"),
            ]
        )

    if event_type == "hard_error":
        return _compact(
            [
                _open_session_action("primary"),
                {
                    "id": "prepare_fork",
                    "kind": "followup",
                    "label": "发起分叉续接",
                    "variant": "secondary",
                    "done_label": "已发起分叉确认",
                    "done_tone": "info",
                    "title": f"为「{safe_title}」打开分叉续接确认",
                    "prompt": (
                        f"[Router卡片操作] action=prepare_fork thread_id={thread_id}\n"
                        f"请先查阅异常会话「{safe_title}」（{short_id}）的详情，再调用 session_dispatch "
                        f"为我打开交互式分叉续接确认卡片（默认推荐分叉续接，严禁未确认直接写入）。"
                    ),
                },
                ack_action,
            ]
        )

    if event_type in ("human_block_timeout", "silent_hang", "retry_loop"):
        return _compact(
            [
                _open_session_action("primary"),
                {
                    "id": "mute_1h",
                    "kind": "followup",
                    "label": "静默 1 小时",
                    "variant": "secondary",
                    "done_label": "已静默 1 小时",
                    "done_tone": "done",
                    "title": f"静默「{safe_title}」告警 1 小时",
                    "prompt": (
                        f"[Router卡片操作] action=mute duration_minutes=60 thread_id={thread_id}\n"
                        f"请立即调用 alerts_control(action=\"mute\", thread_id={quoted_tid}, duration_minutes=60) "
                        f"将会话「{safe_title}」（{short_id}）的告警静默 60 分钟。"
                    ),
                },
                ack_action,
            ]
        )

    if event_type == "priority_fadeout":
        focus_id = str(extra.get("focus_id") or "")
        focus_name = truncate_text(str(extra.get("focus_name") or safe_title), 36)
        quoted_fid = json.dumps(focus_id, ensure_ascii=False)
        return _compact(
            [
                {
                    "id": "priority_downgrade",
                    "kind": "followup",
                    "label": "降回普通",
                    "variant": "primary",
                    "done_label": "已降回普通",
                    "done_tone": "done",
                    "title": f"将「{focus_name}」降回普通优先级",
                    "prompt": (
                        f"[Router卡片操作] action=priority_downgrade focus_id={focus_id}\n"
                        f"请立即调用 priorities_control(action=\"downgrade\", focus_id={quoted_fid}) "
                        f"将高优关注项「{focus_name}」降回普通优先级并回报结果。"
                    ),
                },
                {
                    "id": "priority_keep_high",
                    "kind": "followup",
                    "label": "继续保持高优（7天内不再问）",
                    "variant": "secondary",
                    "done_label": "已保持高优",
                    "done_tone": "info",
                    "title": f"保持「{focus_name}」为高优",
                    "prompt": (
                        f"[Router卡片操作] action=priority_keep_high focus_id={focus_id}\n"
                        f"请立即调用 priorities_control(action=\"keep_high\", focus_id={quoted_fid}) "
                        f"继续保持「{focus_name}」为高优优先级（7 天内不再重复询问消退）。"
                    ),
                },
            ]
        )

    if event_type == "priority_milestone":
        return _compact(
            [
                _open_session_action("primary"),
                ack_action,
                {**suppress_turn_action, "label": "屏蔽本轮后续提醒", "variant": "ghost"},
            ]
        )

    # P2 milestone 及兜底类型
    return _compact(
        [
            _open_session_action("primary"),
            {**suppress_turn_action, "label": "屏蔽本轮后续提醒", "variant": "ghost"},
        ]
    )


def _normalize_notification_item(
    event_item: dict[str, Any],
    *,
    host_id: Optional[str] = None,
) -> dict[str, Any]:
    """将待推事件与 session_context 归一化为卡片条目模型，确保每条通知自带会话进展上下文。"""
    event_id = str(event_item.get("event_id") or f"evt_{uuid.uuid4().hex[:8]}")
    thread_id = str(event_item.get("thread_id") or "")
    severity = str(event_item.get("severity") or "P2")
    event_type = str(event_item.get("event_type") or "milestone")
    payload = event_item.get("payload") or {}
    is_focus_event = thread_id.startswith("focus:")
    short_id = (
        str(payload.get("focus_id") or thread_id.split(":", 1)[-1])
        if is_focus_event
        else (thread_id[:8] if thread_id else "unknown")
    )
    thread_url = (
        ""
        if is_focus_event or not thread_id
        else build_thread_url(thread_id, host_id=host_id)
    )
    ctx = event_item.get("session_context") or {}
    live = event_item.get("session_live") or {}
    meta = EVENT_TYPE_META.get(event_type, EVENT_TYPE_META["milestone"])

    title = truncate_text(
        str(event_item.get("display_title") or payload.get("name") or short_id), 48
    )
    project = str(ctx.get("project") or "")
    git_branch = str(ctx.get("git_branch") or "")
    mission = truncate_text(str(ctx.get("mission") or ""), 140)
    progress_short = truncate_text(str(ctx.get("progress_short") or ""), 160)
    blocker_or_risk = _clean_optional_text(ctx.get("blocker_or_risk"), max_chars=140)
    next_step = _clean_optional_text(
        ctx.get("next_step") or payload.get("next_step") or live.get("summary_next"),
        max_chars=140,
    )
    raw_detail = str(payload.get("detail") or event_type or "状态更新")
    clean_detail = (
        strip_redundant_next_step(raw_detail, next_step) if next_step else raw_detail
    )
    detail = truncate_text(clean_detail, 220)

    reminder_badge = ""
    reminder_idx = payload.get("reminder_index")
    max_reminders = payload.get("max_reminders")
    if isinstance(reminder_idx, int) and isinstance(max_reminders, int) and max_reminders > 1:
        reminder_badge = f"第 {reminder_idx}/{max_reminders} 次"

    actions = _build_notification_actions(
        event_id=event_id,
        event_type=event_type,
        thread_id=thread_id,
        short_id=short_id,
        title=title,
        thread_url=thread_url,
        payload=payload,
    )
    is_high_priority = bool(payload.get("is_high_priority")) or event_type in (
        "priority_milestone",
        "priority_fadeout",
    )
    focus_names = [
        str(n).strip()
        for n in (payload.get("priority_focus_names") or [])
        if str(n or "").strip()
    ]
    if not focus_names and payload.get("focus_name"):
        focus_names = [str(payload["focus_name"]).strip()]
    priority_badge = ""
    if is_high_priority:
        priority_badge = (
            f"高优 · {truncate_text(focus_names[0], 18)}" if focus_names else "高优"
        )
    return {
        "event_id": event_id,
        "thread_id": thread_id,
        "short_id": short_id,
        "thread_url": thread_url,
        "title": title,
        "severity": severity,
        "event_type": event_type,
        "badge_text": f"{severity} · {meta['badge']}",
        "priority_badge": priority_badge,
        "reminder_badge": reminder_badge,
        "default_state_label": meta["state_label"],
        "default_tone": meta["tone"],
        "detail_label": meta["detail_label"],
        "project": project,
        "git_branch": git_branch,
        "mission": mission,
        "progress_short": progress_short,
        "blocker_or_risk": blocker_or_risk,
        "detail": detail,
        "next_step": next_step,
        "actions": actions,
    }


def render_notification_card_html(
    events: list[dict[str, Any]],
    *,
    host_id: Optional[str] = None,
    card_id: Optional[str] = None,
) -> str:
    """渲染支持单条或合并批量的 Codex Router 交互式通知卡片 HTML 片段。"""
    root_id = _sanitize_dom_id(card_id or f"cr-notify-{uuid.uuid4().hex[:8]}")
    items = [_normalize_notification_item(ev, host_id=host_id) for ev in events]
    is_batch = len(items) > 1

    css = f"""<style>
  #{root_id} {{
    width: 100%;
    box-sizing: border-box;
  }}
  #{root_id} .cr-top-bar {{
    display: flex;
    flex-direction: column;
    gap: 6px;
    padding-right: 96px;
    margin-bottom: 12px;
  }}
  #{root_id} .cr-item-header {{
    display: flex;
    flex-direction: column;
    gap: 6px;
    margin-bottom: 10px;
  }}
  #{root_id} .cr-item-header.cr-single-header {{
    padding-right: 96px;
  }}
  #{root_id} .cr-badges {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
  }}
  #{root_id} .cr-title-row {{
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: 8px;
  }}
  #{root_id} .cr-title-link {{
    color: var(--card-foreground);
    text-decoration: none;
  }}
  #{root_id} .cr-title-link:hover {{
    text-decoration: underline;
    text-underline-offset: 3px;
  }}
  #{root_id} .cr-code {{
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    font-size: 12px;
    padding: 2px 6px;
    border-radius: 6px;
    background: color-mix(in srgb, var(--card-foreground) 9%, var(--card));
    color: var(--card-foreground);
  }}
  #{root_id} .cr-pill {{
    display: inline-flex;
    align-items: center;
    gap: 4px;
    font-size: 12px;
    font-weight: 500;
    padding: 2px 8px;
    border-radius: 999px;
    background: color-mix(in srgb, var(--orange) 16%, var(--card));
    color: var(--card-foreground);
  }}
  #{root_id} .cr-pill[data-tone="danger"] {{
    background: color-mix(in srgb, var(--red) 18%, var(--card));
  }}
  #{root_id} .cr-pill[data-tone="info"] {{
    background: color-mix(in srgb, var(--blue) 16%, var(--card));
  }}
  #{root_id} .cr-pill[data-tone="done"] {{
    background: color-mix(in srgb, var(--green) 16%, var(--card));
  }}
  #{root_id} .cr-pill[data-tone="priority"] {{
    background: color-mix(in srgb, var(--orange) 24%, var(--card));
    font-weight: 600;
  }}
  #{root_id} .cr-meta {{
    display: grid;
    grid-template-columns: auto 1fr;
    gap: 6px 12px;
    margin: 0 0 12px 0;
    font-size: 14px;
    line-height: 1.5;
  }}
  #{root_id} .cr-label {{
    color: color-mix(in srgb, var(--card-foreground) 72%, var(--card));
    white-space: nowrap;
  }}
  #{root_id} .cr-value {{
    color: var(--card-foreground);
    margin: 0;
    overflow-wrap: anywhere;
  }}
  #{root_id} .cr-feedback {{
    margin-top: 10px;
    padding: 8px 10px;
    border-radius: 8px;
    background: color-mix(in srgb, var(--card-foreground) 6%, var(--card));
    color: var(--card-foreground);
    font-size: 12px;
    line-height: 1.5;
    overflow-wrap: anywhere;
  }}
  #{root_id} .cr-item-sep {{
    margin: 14px 0;
  }}
  @media (max-width: 480px) {{
    #{root_id} .cr-top-bar,
    #{root_id} .cr-item-header.cr-single-header {{
      padding-right: 0;
      padding-top: 36px;
    }}
    #{root_id} .cr-meta {{
      grid-template-columns: 1fr;
      gap: 2px;
    }}
  }}
</style>"""

    header_html = ""
    if is_batch:
        counts = {"P0": 0, "P1": 0, "P2": 0}
        for item in items:
            sev = item["severity"]
            if sev in counts:
                counts[sev] += 1
        count_badges = "".join(
            f'<span class="viz-badge tabular-nums">{sev} ×{cnt}</span>'
            for sev, cnt in counts.items()
            if cnt > 0
        )
        header_html = (
            f'<div class="cr-top-bar">'
            f'<div class="cr-badges"><span class="viz-badge">Codex Router 合并通知</span>{count_badges}</div>'
            f'<h3>待处理动态 · 共 {len(items)} 条</h3>'
            f"</div><hr>"
        )

    item_blocks: list[str] = []
    for idx, item in enumerate(items):
        badges: list[str] = [f'<span class="viz-badge">{_escape_html(item["badge_text"])}</span>']
        if item.get("priority_badge"):
            badges.append(
                f'<span class="cr-pill" data-tone="priority">{_escape_html(item["priority_badge"])}</span>'
            )
        if item["reminder_badge"]:
            badges.append(
                f'<span class="viz-badge tabular-nums">{_escape_html(item["reminder_badge"])}</span>'
            )
        if item["project"]:
            proj_text = item["project"]
            if item["git_branch"]:
                proj_text = f"{proj_text} ({item['git_branch']})"
            badges.append(f'<span class="viz-badge">{_escape_html(proj_text)}</span>')
        badges.append(
            f'<span class="cr-pill" data-role="pill" data-tone="{_escape_html(item["default_tone"])}">'
            f'<span data-role="pill-text">{_escape_html(item["default_state_label"])}</span>'
            f"</span>"
        )

        meta_rows: list[tuple[str, str]] = []
        if item["mission"]:
            meta_rows.append(("任务大方向", item["mission"]))
        if item["progress_short"]:
            meta_rows.append(("当前进展", item["progress_short"]))
        if item["blocker_or_risk"]:
            meta_rows.append(("风险与阻塞", item["blocker_or_risk"]))
        meta_rows.append((item["detail_label"], item["detail"]))
        if item["next_step"]:
            meta_rows.append(("建议下一步", item["next_step"]))

        dl_html = "".join(
            f'<dt class="cr-label">{_escape_html(label)}</dt>'
            f'<dd class="cr-value">{_escape_html(val)}</dd>'
            for label, val in meta_rows
        )

        btn_html_parts: list[str] = []
        for act in item["actions"]:
            cls = "btn"
            if act["variant"] == "primary":
                cls = "btn btn-primary"
            elif act["variant"] == "ghost":
                cls = "btn btn-ghost"
            if act.get("kind") == "link" and act.get("href"):
                # 使用原生 <a>.btn 交由宿主桥接 openExternal 直接跳转原会话，不发起 follow-up 回合
                btn_html_parts.append(
                    f'<a class="{cls}" href="{_escape_html(act["href"])}">'
                    f'{_escape_html(act["label"])}</a>'
                )
            else:
                btn_html_parts.append(
                    f'<button type="button" class="{cls}" data-action-id="{_escape_html(act["id"])}" aria-pressed="false">'
                    f'{_escape_html(act["label"])}</button>'
                )

        header_cls = "cr-item-header cr-single-header" if not is_batch else "cr-item-header"
        sep_html = '<hr class="cr-item-sep">' if idx > 0 else ""
        title_html = (
            f'<a class="cr-title-link" href="{_escape_html(item["thread_url"])}">'
            f'{_escape_html(item["title"])}</a>'
            if item["thread_url"]
            else _escape_html(item["title"])
        )
        item_blocks.append(
            f"{sep_html}"
            f'<section class="cr-item" data-item-index="{idx}" data-event-id="{_escape_html(item["event_id"])}">'
            f'<div class="{header_cls}">'
            f'<div class="cr-badges">{"".join(badges)}</div>'
            f'<div class="cr-title-row"><h3>{title_html}</h3>'
            f'<span class="cr-code">{_escape_html(item["short_id"])}</span></div>'
            f"</div>"
            f'<dl class="cr-meta">{dl_html}</dl>'
            f'<div class="viz-row" role="group" aria-label="快捷操作">{"".join(btn_html_parts)}</div>'
            f'<div class="cr-feedback" data-role="feedback" aria-live="polite" hidden></div>'
            f"</section>"
        )

    data_script_id = f"{root_id}-data"
    embedded_payload = {
        "items": [
            {
                "event_id": item["event_id"],
                "thread_id": item["thread_id"],
                "short_id": item["short_id"],
                "default_state_label": item["default_state_label"],
                "default_tone": item["default_tone"],
                "actions": [
                    act for act in item["actions"] if act.get("kind") != "link"
                ],
            }
            for item in items
        ]
    }

    js = f"""<script type="application/json" id="{data_script_id}">{_safe_json_for_script(embedded_payload)}</script>
<script>
(() => {{
  const root = document.getElementById({json.dumps(root_id)});
  const dataEl = document.getElementById({json.dumps(data_script_id)});
  if (!root || !dataEl) return;
  const payload = JSON.parse(dataEl.textContent || "{{}}");
  const items = Array.isArray(payload.items) ? payload.items : [];
  let itemStates = {{}};

  function normalizeStates(raw) {{
    const src = raw && raw.privateContent ? raw.privateContent : raw;
    if (src && src.itemStates && typeof src.itemStates === "object") {{
      return {{ ...src.itemStates }};
    }}
    return {{}};
  }}

  function persist() {{
    if (window.openai && typeof window.openai.setWidgetState === "function") {{
      // 动作已通过 sendFollowUpMessage 显式回传，仅将按钮态写入 privateContent，
      // 置空 modelContent 以防长会话积累历史 visualization_state_* 覆盖真实点击输入。
      window.openai.setWidgetState({{
        modelContent: null,
        privateContent: {{ itemStates }},
      }}).catch(() => {{}});
    }}
  }}

  function renderItem(idx) {{
    const item = items[idx];
    const section = root.querySelector('[data-item-index="' + idx + '"]');
    if (!item || !section) return;
    const st = itemStates[item.event_id] || null;
    const pill = section.querySelector('[data-role="pill"]');
    const pillText = section.querySelector('[data-role="pill-text"]');
    const feedback = section.querySelector('[data-role="feedback"]');
    if (pill && pillText) {{
      pill.dataset.tone = st ? (st.tone || "done") : item.default_tone;
      pillText.textContent = st ? st.label : item.default_state_label;
    }}
    const buttons = section.querySelectorAll("button[data-action-id]");
    buttons.forEach((btn) => {{
      const aid = btn.getAttribute("data-action-id");
      btn.setAttribute("aria-pressed", String(Boolean(st && st.actionId === aid)));
    }});
    if (feedback) {{
      if (st && st.message) {{
        feedback.hidden = false;
        feedback.textContent = st.message;
      }} else {{
        feedback.hidden = true;
        feedback.textContent = "";
      }}
    }}
  }}

  function renderAll() {{
    for (let i = 0; i < items.length; i += 1) {{
      renderItem(i);
    }}
  }}

  root.addEventListener("click", (ev) => {{
    const btn = ev.target && ev.target.closest ? ev.target.closest("button[data-action-id]") : null;
    if (!btn || !root.contains(btn)) return;
    const section = btn.closest("[data-item-index]");
    if (!section) return;
    const idx = Number(section.getAttribute("data-item-index"));
    const item = items[idx];
    if (!item) return;
    const actionId = btn.getAttribute("data-action-id");
    const act = (item.actions || []).find((a) => a.id === actionId);
    if (!act) return;

    const prev = itemStates[item.event_id] ? {{ ...itemStates[item.event_id] }} : null;
    if (window.openai && typeof window.openai.sendFollowUpMessage === "function") {{
      // 必须在点击事件同步调用栈内直接发起 sendFollowUpMessage，确保 userActivation 有效
      const promise = window.openai.sendFollowUpMessage({{
        prompt: act.prompt,
        title: act.title,
      }});
      itemStates[item.event_id] = {{
        actionId: act.id,
        label: act.done_label,
        tone: act.done_tone || "done",
        message: "已向 Codex Router 发送「" + act.label + "」指令，正在执行…",
      }};
      renderItem(idx);
      persist();
      if (promise && typeof promise.then === "function") {{
        promise.then(
          () => {{
            itemStates[item.event_id] = {{
              actionId: act.id,
              label: act.done_label,
              tone: act.done_tone || "done",
              message: "已完成回传：「" + act.label + "」。",
            }};
            renderItem(idx);
            persist();
          }},
          () => {{
            if (prev) {{
              itemStates[item.event_id] = prev;
            }} else {{
              delete itemStates[item.event_id];
            }}
            renderItem(idx);
            const fb = section.querySelector('[data-role="feedback"]');
            if (fb) {{
              fb.hidden = false;
              fb.textContent = "已取消本次操作回传，可随时再次点击。";
            }}
            persist();
          }}
        );
      }}
    }} else {{
      itemStates[item.event_id] = {{
        actionId: act.id,
        label: act.done_label,
        tone: act.done_tone || "done",
        message: "当前为离线预览环境，实际点击将回传：" + act.prompt,
      }};
      renderItem(idx);
    }}
  }});

  if (window.openai && window.openai.widgetState) {{
    itemStates = normalizeStates(window.openai.widgetState);
  }}
  window.addEventListener("openai:set_globals", (ev) => {{
    const ws = ev && ev.detail && ev.detail.globals && ev.detail.globals.widgetState;
    if (ws) {{
      itemStates = normalizeStates(ws);
      renderAll();
    }}
  }});

  renderAll();
}})();
</script>"""

    return (
        f"{css}\n"
        f'<div id="{root_id}">\n'
        f'  <div class="card">\n'
        f"    {header_html}\n"
        f'    {"".join(item_blocks)}\n'
        f"  </div>\n"
        f"</div>\n"
        f"{js}\n"
    )


def write_notification_card(
    events: list[dict[str, Any]],
    *,
    config: RouterConfig,
    store: Optional[RouterStore] = None,
    router_thread_id: Optional[str] = None,
    router_created_at: Optional[float] = None,
    host_id: Optional[str] = None,
    card_id: Optional[str] = None,
) -> Optional[dict[str, str]]:
    """生成并落盘通知交互卡片，返回绝对路径与原生 visualize 引用行；不可用时返回 None。"""
    if not config.enable_interactive_cards or not events:
        return None
    cards_dir = resolve_router_cards_dir(
        config,
        store,
        router_thread_id=router_thread_id,
        router_created_at=router_created_at,
    )
    if cards_dir is None:
        return None
    unique_suffix = f"{int(time.time())}-{uuid.uuid4().hex[:6]}"
    effective_card_id = _sanitize_dom_id(card_id or f"cr-notify-{unique_suffix}")
    fragment_html = render_notification_card_html(
        events, host_id=host_id, card_id=effective_card_id
    )
    file_path = (cards_dir / f"router-notify-{unique_suffix}.html").resolve()
    file_path.write_text(fragment_html, encoding="utf-8")
    prune_old_card_files(cards_dir, max_files=config.cards_retention_max_files)
    return {
        "card_id": effective_card_id,
        "card_path": str(file_path),
        "card_reference": format_visualize_reference(file_path),
    }


def render_priority_focus_card_html(
    focus: dict[str, Any],
    matched_sessions: list[dict[str, Any]],
    *,
    host_id: Optional[str] = None,
    card_id: Optional[str] = None,
) -> str:
    """渲染高优关注确认卡：展示匹配规则、提速参数与命中会话列表，支持一键排除误命中、立即扫 TODO 或降回普通。"""
    focus_id = str(focus.get("focus_id") or "")
    focus_name = truncate_text(str(focus.get("name") or focus_id), 40)
    focus_scope = (
        "project"
        if str(focus.get("scope") or "").strip().lower() == "project"
        else "topic"
    )
    scope_badge_label = "整仓规则匹配" if focus_scope == "project" else "主题语义匹配"
    rules_label = "匹配规则" if focus_scope == "project" else "召回线索"
    focus_desc = str(focus.get("description") or "").strip()
    root_id = _sanitize_dom_id(card_id or f"cr-pri-focus-{focus_id or uuid.uuid4().hex[:8]}")
    quoted_fid = json.dumps(focus_id, ensure_ascii=False)

    rules_parts: list[str] = []
    if focus.get("projects"):
        rules_parts.append("项目：" + "、".join(str(p) for p in focus["projects"]))
    if focus.get("keywords"):
        rules_parts.append("关键词：" + "、".join(str(k) for k in focus["keywords"]))
    if focus.get("pinned_thread_ids"):
        rules_parts.append(f"显式绑定 {len(focus['pinned_thread_ids'])} 个会话")
    if focus.get("excluded_thread_ids"):
        rules_parts.append(f"已排除 {len(focus['excluded_thread_ids'])} 个会话")
    rules_text = "；".join(rules_parts) or "按显式会话规则匹配"

    action_map: dict[str, dict[str, str]] = {
        "scan_now": {
            "label": "立即扫描 TODO",
            "done_label": "已发起 TODO 扫描",
            "title": f"立即扫描「{focus_name}」相关会话 TODO",
            "prompt": (
                f"[Router卡片操作] action=priority_scan_now focus_id={focus_id}\n"
                f"请立即调用 priorities_control(action=\"scan_now\", focus_id={quoted_fid}) "
                f"扫描高优项「{focus_name}」的相关会话并回报发现的待办。"
            ),
        },
        "downgrade": {
            "label": "降回普通（撤销）",
            "done_label": "已降回普通",
            "title": f"将「{focus_name}」降回普通优先级",
            "prompt": (
                f"[Router卡片操作] action=priority_downgrade focus_id={focus_id}\n"
                f"请立即调用 priorities_control(action=\"downgrade\", focus_id={quoted_fid}) "
                f"将「{focus_name}」降回普通优先级并确认结果。"
            ),
        },
    }

    session_rows_html: list[str] = []
    for idx, sess in enumerate(matched_sessions[:12]):
        tid = str(sess.get("thread_id") or "")
        short_id = tid[:8]
        stitle = truncate_text(
            str(sess.get("display_title") or sess.get("name") or short_id), 36
        )
        surl = build_thread_url(tid, host_id=host_id) if tid else ""
        status_raw = str(sess.get("status") or "unknown")
        status_lbl = SESSION_STATUS_LABELS.get(status_raw, status_raw)
        raw_reason = str(sess.get("match_reason") or "").strip()
        if raw_reason == "pinned":
            reason = "显式绑定"
        elif raw_reason.startswith("project:"):
            reason = f"项目：{raw_reason.split(':', 1)[1]}"
        elif raw_reason.startswith("keyword:"):
            reason = f"关键词：{raw_reason.split(':', 1)[1]}"
        else:
            reason = raw_reason
        act_id = f"exclude_{idx}"
        action_map[act_id] = {
            "label": "移出高优",
            "done_label": f"已申请移出 {short_id}",
            "title": f"将「{stitle}」移出高优关注",
            "prompt": (
                f"[Router卡片操作] action=priority_exclude_thread focus_id={focus_id} thread_id={tid}\n"
                f"请立即调用 priorities_control(action=\"update\", focus_id={quoted_fid}, "
                f"add_excluded_thread_ids=[{json.dumps(tid, ensure_ascii=False)}]) "
                f"将会话「{stitle}」（{short_id}）移出高优关注项「{focus_name}」。"
            ),
        }
        link_html = (
            f'<a class="cpf-link" href="{_escape_html(surl)}">{_escape_html(stitle)}</a>'
            if surl
            else _escape_html(stitle)
        )
        reason_badge = (
            f'<span class="viz-badge">{_escape_html(reason)}</span>' if reason else ""
        )
        session_rows_html.append(
            f'<div class="cpf-sess-row" data-sess-id="{_escape_html(tid)}">'
            f'  <div class="cpf-sess-main">'
            f'    <div class="cpf-sess-title">{link_html} <span class="cpf-code">{_escape_html(short_id)}</span></div>'
            f'    <div class="cpf-sess-meta"><span class="viz-badge">{_escape_html(status_lbl)}</span>{reason_badge}</div>'
            f"  </div>"
            f'  <button type="button" class="btn btn-ghost cpf-mini-btn" data-action-id="{_escape_html(act_id)}">移出高优</button>'
            f"</div>"
        )

    if not session_rows_html:
        empty_text = (
            "当前暂未语义命中已加载/近期会话；后续新建、分叉或更新摘要的相关会话将自动进入语义判别。"
            if focus_scope == "topic"
            else "当前暂未命中已加载/近期会话；后续在该项目下新建或分叉的会话将自动纳入高优跟进。"
        )
        session_rows_html.append(
            f'<div class="cpf-empty">{_escape_html(empty_text)}</div>'
        )

    data_script_id = f"{root_id}-data"
    css = f"""<style>
  #{root_id} {{
    width: 100%;
    box-sizing: border-box;
    font-family: inherit;
  }}
  #{root_id} .cpf-card {{
    position: relative;
  }}
  #{root_id} .cpf-head {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
    padding-right: 40px;
    margin-bottom: 8px;
  }}
  #{root_id} .cpf-pill {{
    display: inline-flex;
    align-items: center;
    font-size: 12px;
    font-weight: 600;
    padding: 2px 8px;
    border-radius: 999px;
    background: color-mix(in srgb, var(--orange) 22%, var(--card));
    color: var(--card-foreground);
  }}
  #{root_id} .cpf-meta {{
    display: grid;
    grid-template-columns: auto 1fr;
    gap: 6px 12px;
    margin: 8px 0 12px 0;
    font-size: 13px;
    line-height: 1.5;
  }}
  #{root_id} .cpf-label {{
    color: color-mix(in srgb, var(--card-foreground) 70%, var(--card));
    white-space: nowrap;
  }}
  #{root_id} .cpf-value {{
    margin: 0;
    overflow-wrap: anywhere;
  }}
  #{root_id} .cpf-sess-list {{
    display: flex;
    flex-direction: column;
    gap: 8px;
    margin: 10px 0 14px 0;
  }}
  #{root_id} .cpf-sess-row {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    padding: 8px 10px;
    border-radius: 10px;
    background: color-mix(in srgb, var(--card-foreground) 5%, var(--card));
  }}
  #{root_id} .cpf-sess-main {{
    min-width: 0;
    display: flex;
    flex-direction: column;
    gap: 4px;
  }}
  #{root_id} .cpf-sess-title {{
    font-size: 13px;
    font-weight: 500;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
  }}
  #{root_id} .cpf-sess-meta {{
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
  }}
  #{root_id} .cpf-link {{
    color: inherit;
    text-decoration: none;
  }}
  #{root_id} .cpf-link:hover {{
    text-decoration: underline;
  }}
  #{root_id} .cpf-code {{
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    font-size: 11px;
    padding: 1px 5px;
    border-radius: 5px;
    background: color-mix(in srgb, var(--card-foreground) 10%, var(--card));
  }}
  #{root_id} .cpf-mini-btn {{
    flex-shrink: 0;
    font-size: 12px;
    padding: 4px 10px;
  }}
  #{root_id} .cpf-empty {{
    font-size: 13px;
    color: color-mix(in srgb, var(--card-foreground) 72%, var(--card));
    padding: 8px 10px;
    border-radius: 8px;
    background: color-mix(in srgb, var(--card-foreground) 4%, var(--card));
  }}
  #{root_id} .cpf-feedback {{
    margin-top: 10px;
    padding: 8px 10px;
    border-radius: 8px;
    background: color-mix(in srgb, var(--card-foreground) 6%, var(--card));
    font-size: 12px;
  }}
</style>"""

    js = f"""<script type="application/json" id="{data_script_id}">{_safe_json_for_script(action_map)}</script>
<script>
(() => {{
  const root = document.getElementById({json.dumps(root_id)});
  const dataEl = document.getElementById({json.dumps(data_script_id)});
  if (!root || !dataEl) return;
  const actions = JSON.parse(dataEl.textContent || "{{}}");
  const feedback = root.querySelector('[data-role="feedback"]');
  root.addEventListener("click", (ev) => {{
    const btn = ev.target && ev.target.closest ? ev.target.closest("button[data-action-id]") : null;
    if (!btn || !root.contains(btn)) return;
    const aid = btn.getAttribute("data-action-id");
    const act = actions[aid];
    if (!act) return;
    if (window.openai && typeof window.openai.sendFollowUpMessage === "function") {{
      const p = window.openai.sendFollowUpMessage({{ prompt: act.prompt, title: act.title }});
      if (feedback) {{
        feedback.hidden = false;
        feedback.textContent = "已发送「" + act.label + "」指令…";
      }}
      if (p && typeof p.then === "function") {{
        p.then(() => {{
          if (feedback) {{
            feedback.hidden = false;
            feedback.textContent = "已完成回传：「" + act.done_label + "」。";
          }}
        }}).catch(() => {{}});
      }}
    }}
  }});
}})();
</script>"""

    desc_row_html = (
        f'      <dt class="cpf-label">关注范围</dt><dd class="cpf-value">{_escape_html(focus_desc)}</dd>\n'
        if focus_desc
        else ""
    )
    return (
        f"{css}\n"
        f'<div id="{root_id}">\n'
        f'  <div class="viz-card cpf-card">\n'
        f'    <div class="cpf-head">\n'
        f'      <span class="cpf-pill">高优关注已生效</span>\n'
        f'      <span class="viz-badge">{_escape_html(scope_badge_label)}</span>\n'
        f'      <span class="viz-badge">{_escape_html(focus_id)}</span>\n'
        f'      <span class="viz-badge tabular-nums">已命中 {len(matched_sessions)} 个会话</span>\n'
        f"    </div>\n"
        f'    <h3>{_escape_html(focus_name)}</h3>\n'
        f'    <dl class="cpf-meta">\n'
        f"{desc_row_html}"
        f'      <dt class="cpf-label">{_escape_html(rules_label)}</dt><dd class="cpf-value">{_escape_html(rules_text)}</dd>\n'
        f'      <dt class="cpf-label">高优提速</dt><dd class="cpf-value">已读未续 10m 起（+20m/+40m/+1h/+2h）；回合完成主动播报；审批 2m / 卡滞 5m 预警；每 6 小时低频深度扫描会话 TODO（热会话 30m 保护）；行为消退前先确认（仍守 23:00–09:00 夜间静默）</dd>\n'
        f"    </dl>\n"
        f'    <div class="cpf-sess-list">{"".join(session_rows_html)}</div>\n'
        f'    <div class="viz-row" role="group" aria-label="高优管理操作">\n'
        f'      <button type="button" class="btn btn-primary" data-action-id="scan_now">立即扫描 TODO</button>\n'
        f'      <button type="button" class="btn btn-ghost" data-action-id="downgrade">降回普通（撤销）</button>\n'
        f"    </div>\n"
        f'    <div class="cpf-feedback" data-role="feedback" aria-live="polite" hidden></div>\n'
        f"  </div>\n"
        f"</div>\n"
        f"{js}\n"
    )


def write_priority_focus_card(
    focus: dict[str, Any],
    matched_sessions: list[dict[str, Any]],
    *,
    config: RouterConfig,
    store: Optional[RouterStore] = None,
    host_id: Optional[str] = None,
    router_thread_id: Optional[str] = None,
    router_created_at: Optional[float] = None,
) -> Optional[dict[str, str]]:
    """生成并落盘高优关注确认卡，返回绝对路径与原生 visualize 引用行；不可用时返回 None。"""
    if not config.enable_interactive_cards:
        return None
    cards_dir = resolve_router_cards_dir(
        config,
        store,
        router_thread_id=router_thread_id,
        router_created_at=router_created_at,
    )
    if cards_dir is None:
        return None
    slug = _sanitize_dom_id(f"{focus.get('focus_id') or 'focus'}-{int(time.time())}")
    effective_card_id = _sanitize_dom_id(f"cr-pri-focus-{slug}")
    fragment_html = render_priority_focus_card_html(
        focus,
        matched_sessions,
        host_id=host_id,
        card_id=effective_card_id,
    )
    file_path = (cards_dir / f"router-priority-focus-{slug}.html").resolve()
    file_path.write_text(fragment_html, encoding="utf-8")
    prune_old_card_files(cards_dir, max_files=config.cards_retention_max_files)
    return {
        "card_id": effective_card_id,
        "card_path": str(file_path),
        "card_reference": format_visualize_reference(file_path),
    }


def render_priority_todo_card_html(
    *,
    focus_id: str,
    focus_name: str,
    todos: list[dict[str, Any]],
    host_id: Optional[str] = None,
    card_id: Optional[str] = None,
) -> str:
    """渲染高优项目候选 TODO 建议卡片：逐条展示来源会话直达链接、发现依据与「去做 / 暂缓 24h / 不用做」按钮。"""
    root_id = _sanitize_dom_id(card_id or f"cr-pri-todo-{uuid.uuid4().hex[:8]}")
    safe_focus = truncate_text(focus_name or focus_id, 36)
    embedded_items: list[dict[str, Any]] = []
    blocks: list[str] = []

    for idx, item in enumerate(todos):
        todo_id = str(item.get("todo_id") or f"todo_{idx}")
        title = truncate_text(str(item.get("title") or "待确认待办"), 48)
        evidence = truncate_text(str(item.get("evidence") or ""), 120)
        action_prompt = truncate_text(str(item.get("action_prompt") or ""), 180)
        src_tid = str(item.get("source_thread_id") or "")
        src_short = str(item.get("source_short_id") or src_tid[:8])
        src_title = truncate_text(str(item.get("source_title") or src_short), 32)
        src_url = build_thread_url(src_tid, host_id=host_id) if src_tid else ""
        quoted_todo_id = json.dumps(todo_id, ensure_ascii=False)

        item_actions = [
            {
                "id": "accept",
                "label": "去做",
                "variant": "primary",
                "done_label": "已进入派发确认",
                "done_tone": "info",
                "title": f"准备派发待办：{title}",
                "prompt": (
                    f"[Router卡片操作] action=todo_accept todo_id={todo_id}\n"
                    f"请立即调用 priorities_control(action=\"act_todo\", todo_id={quoted_todo_id}, todo_action=\"accept\") "
                    f"获取该待办的预填任务内容与参考会话链接，并紧接着调用 session_dispatch "
                    f"为我弹出统一派发确认卡片（严禁未确认直接下发）。"
                ),
            },
            {
                "id": "snooze",
                "label": "暂缓 24h",
                "variant": "secondary",
                "done_label": "已暂缓 24 小时",
                "done_tone": "done",
                "title": f"暂缓待办 24 小时：{title}",
                "prompt": (
                    f"[Router卡片操作] action=todo_snooze todo_id={todo_id} snooze_hours=24\n"
                    f"请立即调用 priorities_control(action=\"act_todo\", todo_id={quoted_todo_id}, "
                    f"todo_action=\"snooze\", snooze_hours=24) 暂缓该待办 24 小时。"
                ),
            },
            {
                "id": "dismiss",
                "label": "不用做",
                "variant": "ghost",
                "done_label": "已忽略不再提醒",
                "done_tone": "done",
                "title": f"忽略待办：{title}",
                "prompt": (
                    f"[Router卡片操作] action=todo_dismiss todo_id={todo_id}\n"
                    f"请立即调用 priorities_control(action=\"act_todo\", todo_id={quoted_todo_id}, todo_action=\"dismiss\") "
                    f"忽略该待办，后续扫描不再重复提起。"
                ),
            },
        ]
        embedded_items.append(
            {
                "todo_id": todo_id,
                "default_state_label": "待你决定",
                "default_tone": "warning",
                "actions": item_actions,
            }
        )

        src_html = (
            f'<a class="cpt-link" href="{_escape_html(src_url)}">{_escape_html(src_title)}</a> '
            f'<span class="cpt-code">{_escape_html(src_short)}</span>'
            if src_url
            else f'{_escape_html(src_title)} <span class="cpt-code">{_escape_html(src_short)}</span>'
        )
        btns_html = "".join(
            f'<button type="button" class="{"btn btn-primary" if a["variant"] == "primary" else ("btn btn-ghost" if a["variant"] == "ghost" else "btn")}" '
            f'data-action-id="{_escape_html(a["id"])}" aria-pressed="false">{_escape_html(a["label"])}</button>'
            for a in item_actions
        )
        sep = '<hr class="cpt-sep">' if idx > 0 else ""
        blocks.append(
            f"{sep}"
            f'<section class="cpt-item" data-item-index="{idx}" data-todo-id="{_escape_html(todo_id)}">'
            f'  <div class="cpt-item-head">'
            f'    <span class="cpt-idx tabular-nums">#{idx + 1}</span>'
            f'    <h4 class="cpt-title">{_escape_html(title)}</h4>'
            f'    <span class="cpt-pill" data-role="pill" data-tone="warning"><span data-role="pill-text">待你决定</span></span>'
            f"  </div>"
            f'  <dl class="cpt-meta">'
            f'    <dt class="cpt-label">来源会话</dt><dd class="cpt-value">{src_html}</dd>'
            f'    <dt class="cpt-label">发现依据</dt><dd class="cpt-value">{_escape_html(evidence)}</dd>'
            f'    <dt class="cpt-label">建议执行</dt><dd class="cpt-value">{_escape_html(action_prompt)}</dd>'
            f"  </dl>"
            f'  <div class="viz-row" role="group" aria-label="待办处理操作">{btns_html}</div>'
            f'  <div class="cpt-feedback" data-role="feedback" aria-live="polite" hidden></div>'
            f"</section>"
        )

    data_script_id = f"{root_id}-data"
    css = f"""<style>
  #{root_id} {{
    width: 100%;
    box-sizing: border-box;
    font-family: inherit;
  }}
  #{root_id} .cpt-top {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
    padding-right: 40px;
    margin-bottom: 6px;
  }}
  #{root_id} .cpt-pri-badge {{
    display: inline-flex;
    align-items: center;
    font-size: 12px;
    font-weight: 600;
    padding: 2px 8px;
    border-radius: 999px;
    background: color-mix(in srgb, var(--orange) 24%, var(--card));
    color: var(--card-foreground);
  }}
  #{root_id} .cpt-sep {{
    margin: 14px 0;
  }}
  #{root_id} .cpt-item-head {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
    margin-bottom: 8px;
  }}
  #{root_id} .cpt-idx {{
    font-size: 12px;
    font-weight: 600;
    opacity: 0.7;
  }}
  #{root_id} .cpt-title {{
    margin: 0;
    font-size: 15px;
    font-weight: 600;
    line-height: 1.35;
  }}
  #{root_id} .cpt-pill {{
    display: inline-flex;
    align-items: center;
    font-size: 12px;
    font-weight: 500;
    padding: 2px 8px;
    border-radius: 999px;
    background: color-mix(in srgb, var(--orange) 16%, var(--card));
  }}
  #{root_id} .cpt-pill[data-tone="info"] {{
    background: color-mix(in srgb, var(--blue) 16%, var(--card));
  }}
  #{root_id} .cpt-pill[data-tone="done"] {{
    background: color-mix(in srgb, var(--green) 16%, var(--card));
  }}
  #{root_id} .cpt-meta {{
    display: grid;
    grid-template-columns: auto 1fr;
    gap: 5px 12px;
    margin: 0 0 10px 0;
    font-size: 13px;
    line-height: 1.5;
  }}
  #{root_id} .cpt-label {{
    color: color-mix(in srgb, var(--card-foreground) 70%, var(--card));
    white-space: nowrap;
  }}
  #{root_id} .cpt-value {{
    margin: 0;
    overflow-wrap: anywhere;
  }}
  #{root_id} .cpt-link {{
    color: inherit;
    font-weight: 500;
    text-decoration: underline;
    text-underline-offset: 2px;
  }}
  #{root_id} .cpt-code {{
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    font-size: 11px;
    padding: 1px 5px;
    border-radius: 5px;
    background: color-mix(in srgb, var(--card-foreground) 9%, var(--card));
  }}
  #{root_id} .cpt-feedback {{
    margin-top: 8px;
    padding: 7px 10px;
    border-radius: 8px;
    background: color-mix(in srgb, var(--card-foreground) 6%, var(--card));
    font-size: 12px;
  }}
</style>"""

    js = f"""<script type="application/json" id="{data_script_id}">{_safe_json_for_script({"items": embedded_items})}</script>
<script>
(() => {{
  const root = document.getElementById({json.dumps(root_id)});
  const dataEl = document.getElementById({json.dumps(data_script_id)});
  if (!root || !dataEl) return;
  const payload = JSON.parse(dataEl.textContent || "{{}}");
  const items = Array.isArray(payload.items) ? payload.items : [];
  let itemStates = {{}};

  function persist() {{
    if (window.openai && typeof window.openai.setWidgetState === "function") {{
      // 置空 modelContent，避免历史待办卡快照在后续点击回合被追加到真实指令之后。
      window.openai.setWidgetState({{
        modelContent: null,
        privateContent: {{ itemStates }},
      }}).catch(() => {{}});
    }}
  }}

  function renderItem(idx) {{
    const item = items[idx];
    const section = root.querySelector('[data-item-index="' + idx + '"]');
    if (!item || !section) return;
    const st = itemStates[item.todo_id] || null;
    const pill = section.querySelector('[data-role="pill"]');
    const pillText = section.querySelector('[data-role="pill-text"]');
    const feedback = section.querySelector('[data-role="feedback"]');
    if (pill && pillText) {{
      pill.dataset.tone = st ? (st.tone || "done") : item.default_tone;
      pillText.textContent = st ? st.label : item.default_state_label;
    }}
    section.querySelectorAll("button[data-action-id]").forEach((btn) => {{
      const aid = btn.getAttribute("data-action-id");
      btn.setAttribute("aria-pressed", String(Boolean(st && st.actionId === aid)));
    }});
    if (feedback) {{
      feedback.hidden = !(st && st.message);
      feedback.textContent = st && st.message ? st.message : "";
    }}
  }}

  root.addEventListener("click", (ev) => {{
    const btn = ev.target && ev.target.closest ? ev.target.closest("button[data-action-id]") : null;
    if (!btn || !root.contains(btn)) return;
    const section = btn.closest("[data-item-index]");
    if (!section) return;
    const idx = Number(section.getAttribute("data-item-index"));
    const item = items[idx];
    if (!item) return;
    const aid = btn.getAttribute("data-action-id");
    const act = (item.actions || []).find((a) => a.id === aid);
    if (!act) return;
    if (window.openai && typeof window.openai.sendFollowUpMessage === "function") {{
      const p = window.openai.sendFollowUpMessage({{ prompt: act.prompt, title: act.title }});
      itemStates[item.todo_id] = {{
        actionId: act.id,
        label: act.done_label,
        tone: act.done_tone || "done",
        message: "已向 Codex Router 发送「" + act.label + "」指令…",
      }};
      renderItem(idx);
      persist();
      if (p && typeof p.then === "function") {{
        p.then(() => {{
          itemStates[item.todo_id] = {{
            actionId: act.id,
            label: act.done_label,
            tone: act.done_tone || "done",
            message: "已完成回传：「" + act.label + "」。",
          }};
          renderItem(idx);
          persist();
        }}).catch(() => {{}});
      }}
    }}
  }});
}})();
</script>"""

    return (
        f"{css}\n"
        f'<div id="{root_id}">\n'
        f'  <div class="viz-card">\n'
        f'    <div class="cpt-top">\n'
        f'      <span class="cpt-pri-badge">高优 · {_escape_html(safe_focus)}</span>\n'
        f'      <span class="viz-badge tabular-nums">发现 {len(todos)} 条可能 TODO</span>\n'
        f"    </div>\n"
        f'    <h3>以下遗留事项要不要安排执行？</h3>\n'
        f"    <hr>\n"
        f'    {"".join(blocks)}\n'
        f"  </div>\n"
        f"</div>\n"
        f"{js}\n"
    )


def write_priority_todo_card(
    *,
    focus_id: str,
    focus_name: str,
    todos: list[dict[str, Any]],
    config: RouterConfig,
    store: Optional[RouterStore] = None,
    host_id: Optional[str] = None,
    router_thread_id: Optional[str] = None,
    router_created_at: Optional[float] = None,
) -> Optional[dict[str, str]]:
    """生成并落盘高优项目候选 TODO 建议卡片，返回绝对路径与原生 visualize 引用行；不可用时返回 None。"""
    if not config.enable_interactive_cards or not todos:
        return None
    cards_dir = resolve_router_cards_dir(
        config,
        store,
        router_thread_id=router_thread_id,
        router_created_at=router_created_at,
    )
    if cards_dir is None:
        return None
    slug = _sanitize_dom_id(f"{focus_id}-{int(time.time())}-{uuid.uuid4().hex[:6]}")
    effective_card_id = _sanitize_dom_id(f"cr-pri-todo-{slug}")
    fragment_html = render_priority_todo_card_html(
        focus_id=focus_id,
        focus_name=focus_name,
        todos=todos,
        host_id=host_id,
        card_id=effective_card_id,
    )
    file_path = (cards_dir / f"router-priority-todo-{slug}.html").resolve()
    file_path.write_text(fragment_html, encoding="utf-8")
    prune_old_card_files(cards_dir, max_files=config.cards_retention_max_files)
    return {
        "card_id": effective_card_id,
        "card_path": str(file_path),
        "card_reference": format_visualize_reference(file_path),
    }


def _candidate_strategies(candidate: dict[str, Any]) -> list[str]:
    """按候选会话忙闲态与 Git 属性返回可选策略清单（默认推荐策略排在首位）。"""
    is_busy = bool(candidate.get("is_busy"))
    is_git_repo = candidate.get("is_git_repo")
    default_strategy = str(
        candidate.get("default_strategy")
        or ("steer" if is_busy else "direct_turn_start")
    )
    if is_busy:
        base = ["steer", "fork_worktree", "fork_shared", "queue", "interrupt"]
    else:
        base = ["direct_turn_start", "fork_worktree", "fork_shared"]
    if is_git_repo is False:
        base = [item for item in base if item != "fork_worktree"]
        if default_strategy == "fork_worktree":
            default_strategy = "fork_shared"
    ordered: list[str] = []
    if default_strategy in STRATEGY_META and default_strategy in base:
        ordered.append(default_strategy)
    for strategy in base:
        if strategy not in ordered:
            ordered.append(strategy)
    return ordered


def render_dispatch_card_html(
    proposal: dict[str, Any],
    *,
    card_id: Optional[str] = None,
) -> str:
    """渲染统一非阻塞任务派发确认卡片 HTML 片段（候选会话 + 策略选择 + 同卡新建会话）。"""
    token = str(proposal.get("confirmation_token") or f"cfm_{uuid.uuid4().hex[:8]}")
    root_id = _sanitize_dom_id(card_id or f"cr-dispatch-{token}")
    prompt_text = str(proposal.get("prompt") or "")
    prompt_preview = truncate_text(prompt_text, 360)
    reason_text = truncate_text(
        str(proposal.get("reason") or "请确认最合适的承接会话与执行方式"), 220
    )
    candidates_raw = list(proposal.get("candidates") or [])[:5]
    projects_raw = list(proposal.get("projects") or [])
    new_session_cfg = proposal.get("new_session") or {}
    references_raw = list(proposal.get("reference_sessions") or [])[:8]
    explicit_refs_raw = list(proposal.get("explicit_reference_ids") or [])
    default_new_refs_raw = proposal.get("default_reference_ids_for_new")
    recommended_target = str(proposal.get("recommended_target") or "")
    if not recommended_target:
        recommended_target = (
            str(candidates_raw[0]["thread_id"]) if candidates_raw else "new_session"
        )
    if recommended_target != "new_session" and not any(
        str(item.get("thread_id")) == recommended_target for item in candidates_raw
    ):
        recommended_target = (
            str(candidates_raw[0]["thread_id"]) if candidates_raw else "new_session"
        )

    normalized_candidates: list[dict[str, Any]] = []
    for item in candidates_raw:
        tid = str(item.get("thread_id") or "")
        if not tid:
            continue
        strategies = _candidate_strategies(item)
        is_archived = bool(item.get("archived"))
        raw_status = str(item.get("status") or "unknown")
        normalized_candidates.append(
            {
                "thread_id": tid,
                "short_id": str(item.get("short_id") or tid[:8]),
                "title": truncate_text(str(item.get("title") or tid[:8]), 48),
                "status": raw_status,
                "archived": is_archived,
                "status_label": (
                    "已归档"
                    if is_archived
                    else SESSION_STATUS_LABELS.get(
                        raw_status,
                        str(item.get("status") or "未知"),
                    )
                ),
                "is_busy": bool(item.get("is_busy")),
                "project": str(item.get("project") or ""),
                "cwd": str(item.get("cwd") or ""),
                "git_dirty": bool(item.get("git_dirty")),
                "is_git_repo": item.get("is_git_repo"),
                "mission": truncate_text(str(item.get("mission") or ""), 110),
                "progress_short": truncate_text(
                    str(item.get("progress_short") or ""), 120
                ),
                "default_strategy": strategies[0] if strategies else "direct_turn_start",
                "strategies": strategies,
                "recommended": tid == recommended_target,
            }
        )

    normalized_projects: list[dict[str, Any]] = []
    seen_cwds: set[str] = set()
    for proj in projects_raw:
        cwd_val = str(proj.get("cwd") or "").strip()
        if not cwd_val or cwd_val in seen_cwds:
            continue
        seen_cwds.add(cwd_val)
        normalized_projects.append(
            {
                "project": str(proj.get("project") or Path(cwd_val).name or cwd_val),
                "cwd": cwd_val,
                "short_cwd": str(proj.get("short_cwd") or cwd_val),
            }
        )

    recommended_cwd = str(new_session_cfg.get("recommended_cwd") or "").strip()
    if recommended_cwd and recommended_cwd not in seen_cwds:
        normalized_projects.insert(
            0,
            {
                "project": Path(recommended_cwd).name or recommended_cwd,
                "cwd": recommended_cwd,
                "short_cwd": recommended_cwd,
            },
        )
        seen_cwds.add(recommended_cwd)
    if not recommended_cwd and normalized_projects:
        recommended_cwd = normalized_projects[0]["cwd"]

    recommended_title = truncate_text(
        str(new_session_cfg.get("recommended_title") or ""), 40
    )
    default_use_worktree = bool(new_session_cfg.get("default_use_worktree"))

    normalized_references: list[dict[str, Any]] = []
    seen_ref_ids: set[str] = set()
    for ref in references_raw:
        rtid = str(ref.get("thread_id") or "").strip()
        if not rtid or rtid in seen_ref_ids:
            continue
        seen_ref_ids.add(rtid)
        rstatus = str(ref.get("status") or "unknown")
        r_archived = bool(ref.get("archived"))
        normalized_references.append(
            {
                "thread_id": rtid,
                "short_id": str(ref.get("short_id") or rtid[:8]),
                "title": truncate_text(str(ref.get("title") or rtid[:8]), 48),
                "status": rstatus,
                "archived": r_archived,
                "status_label": (
                    "已归档"
                    if r_archived
                    else SESSION_STATUS_LABELS.get(rstatus, rstatus)
                ),
                "project": str(ref.get("project") or ""),
            }
        )
    normalized_explicit_refs = [
        str(tid) for tid in explicit_refs_raw if str(tid) in seen_ref_ids
    ]
    if isinstance(default_new_refs_raw, list):
        normalized_default_new_refs = [
            str(tid) for tid in default_new_refs_raw if str(tid) in seen_ref_ids
        ]
    else:
        normalized_default_new_refs = [
            item["thread_id"] for item in normalized_references
        ]
    initial_target_val = (
        "__new_session__"
        if recommended_target == "new_session" or not normalized_candidates
        else recommended_target
    )
    radio_name = f"{root_id}-target"

    css = f"""<style>
  #{root_id} {{
    width: 100%;
    box-sizing: border-box;
  }}
  #{root_id} .crd-header {{
    display: flex;
    flex-direction: column;
    gap: 6px;
    padding-right: 96px;
    margin-bottom: 12px;
  }}
  #{root_id} .crd-badges {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
  }}
  #{root_id} .crd-pill {{
    display: inline-flex;
    align-items: center;
    font-size: 12px;
    font-weight: 500;
    padding: 2px 8px;
    border-radius: 999px;
    background: color-mix(in srgb, var(--blue) 16%, var(--card));
    color: var(--card-foreground);
  }}
  #{root_id} .crd-pill[data-tone="done"] {{
    background: color-mix(in srgb, var(--green) 16%, var(--card));
  }}
  #{root_id} .crd-pill[data-tone="muted"] {{
    background: color-mix(in srgb, var(--card-foreground) 12%, var(--card));
  }}
  #{root_id} .crd-meta {{
    display: grid;
    grid-template-columns: auto 1fr;
    gap: 6px 12px;
    margin: 0 0 12px 0;
    font-size: 14px;
    line-height: 1.5;
  }}
  #{root_id} .crd-label {{
    color: color-mix(in srgb, var(--card-foreground) 72%, var(--card));
    white-space: nowrap;
  }}
  #{root_id} .crd-value {{
    color: var(--card-foreground);
    margin: 0;
    overflow-wrap: anywhere;
  }}
  #{root_id} .crd-fieldset {{
    border: 0;
    padding: 0;
    margin: 0 0 12px 0;
    display: flex;
    flex-direction: column;
    gap: 8px;
  }}
  #{root_id} .crd-option {{
    display: flex;
    align-items: flex-start;
    gap: 10px;
    padding: 10px 12px;
    border-radius: 10px;
    border: 1px solid var(--border);
    background: color-mix(in srgb, var(--card-foreground) 3%, var(--card));
  }}
  #{root_id} .crd-option.is-selected {{
    border-color: var(--primary);
    background: color-mix(in srgb, var(--primary) 8%, var(--card));
  }}
  #{root_id} .crd-option-body {{
    display: flex;
    flex-direction: column;
    gap: 4px;
    min-width: 0;
    flex: 1;
  }}
  #{root_id} .crd-option-top {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
  }}
  #{root_id} .crd-option-title {{
    font-weight: 500;
    color: var(--card-foreground);
    overflow-wrap: anywhere;
  }}
  #{root_id} .crd-code {{
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    font-size: 12px;
    padding: 1px 6px;
    border-radius: 6px;
    background: color-mix(in srgb, var(--card-foreground) 9%, var(--card));
    color: var(--card-foreground);
  }}
  #{root_id} .crd-sub {{
    font-size: 12px;
    line-height: 1.45;
    color: color-mix(in srgb, var(--card-foreground) 76%, var(--card));
    overflow-wrap: anywhere;
  }}
  #{root_id} .crd-panel {{
    display: flex;
    flex-direction: column;
    gap: 10px;
    margin: 0 0 12px 0;
    padding: 12px;
    border-radius: 10px;
    border: 1px solid var(--border);
    background: color-mix(in srgb, var(--card-foreground) 3%, var(--card));
  }}
  #{root_id} .crd-field {{
    display: flex;
    flex-direction: column;
    gap: 4px;
  }}
  #{root_id} .crd-hint {{
    font-size: 12px;
    line-height: 1.45;
    color: color-mix(in srgb, var(--card-foreground) 76%, var(--card));
    overflow-wrap: anywhere;
  }}
  #{root_id} .crd-refs-head {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }}
  #{root_id} .crd-refs-title {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
  }}
  #{root_id} .crd-refs-label {{
    margin: 0;
    font-size: 13px;
    font-weight: 500;
    color: var(--card-foreground);
  }}
  #{root_id} .crd-refs-actions {{
    display: flex;
    align-items: center;
    gap: 4px;
  }}
  #{root_id} .crd-refs-action {{
    padding: 2px 8px;
    font-size: 12px;
  }}
  #{root_id} .crd-refs-list {{
    display: flex;
    flex-direction: column;
    gap: 6px;
  }}
  #{root_id} .crd-ref-item {{
    display: flex;
    align-items: flex-start;
    gap: 8px;
    padding: 7px 10px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: color-mix(in srgb, var(--card-foreground) 2%, var(--card));
  }}
  #{root_id} .crd-ref-item.is-checked {{
    border-color: color-mix(in srgb, var(--primary) 55%, var(--border));
    background: color-mix(in srgb, var(--primary) 6%, var(--card));
  }}
  #{root_id} .crd-ref-body {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
    min-width: 0;
    flex: 1;
    font-size: 13px;
  }}
  #{root_id} .crd-feedback {{
    margin-top: 10px;
    padding: 8px 10px;
    border-radius: 8px;
    background: color-mix(in srgb, var(--card-foreground) 6%, var(--card));
    color: var(--card-foreground);
    font-size: 12px;
    line-height: 1.5;
    overflow-wrap: anywhere;
  }}
  @media (max-width: 480px) {{
    #{root_id} .crd-header {{
      padding-right: 0;
      padding-top: 36px;
    }}
    #{root_id} .crd-meta {{
      grid-template-columns: 1fr;
      gap: 2px;
    }}
  }}
</style>"""

    option_blocks: list[str] = []
    for cand in normalized_candidates:
        checked = " checked" if cand["thread_id"] == initial_target_val else ""
        selected_cls = (
            " is-selected" if cand["thread_id"] == initial_target_val else ""
        )
        pills: list[str] = []
        if cand["recommended"]:
            pills.append('<span class="viz-badge">推荐</span>')
        pills.append(
            f'<span class="viz-badge">{_escape_html(cand["status_label"])}</span>'
        )
        if cand["project"]:
            pills.append(
                f'<span class="viz-badge">{_escape_html(cand["project"])}</span>'
            )
        if cand["git_dirty"]:
            pills.append('<span class="viz-badge">Git 有未提交改动</span>')

        sub_lines: list[str] = []
        if cand["mission"]:
            sub_lines.append(f'<div class="crd-sub">大方向：{_escape_html(cand["mission"])}</div>')
        if cand["progress_short"]:
            sub_lines.append(
                f'<div class="crd-sub">当前进展：{_escape_html(cand["progress_short"])}</div>'
            )
        option_blocks.append(
            f'<label class="crd-option cursor-interaction{selected_cls}" data-target-card="{_escape_html(cand["thread_id"])}">'
            f'<input type="radio" class="form-check-input" name="{_escape_html(radio_name)}" value="{_escape_html(cand["thread_id"])}"{checked}>'
            f'<span class="crd-option-body">'
            f'<span class="crd-option-top">'
            f'<span class="crd-option-title">{_escape_html(cand["title"])}</span>'
            f'<span class="crd-code">{_escape_html(cand["short_id"])}</span>'
            f'{"".join(pills)}'
            f"</span>"
            f'{"".join(sub_lines)}'
            f"</span>"
            f"</label>"
        )

    new_checked = " checked" if initial_target_val == "__new_session__" else ""
    new_selected_cls = (
        " is-selected" if initial_target_val == "__new_session__" else ""
    )
    new_rec_badge = (
        '<span class="viz-badge">推荐</span>'
        if recommended_target == "new_session" or not normalized_candidates
        else ""
    )
    option_blocks.append(
        f'<label class="crd-option cursor-interaction{new_selected_cls}" data-target-card="__new_session__">'
        f'<input type="radio" class="form-check-input" name="{_escape_html(radio_name)}" value="__new_session__"{new_checked}>'
        f'<span class="crd-option-body">'
        f'<span class="crd-option-top">'
        f'<span class="crd-option-title">新建受管会话</span>'
        f"{new_rec_badge}"
        f"</span>"
        f'<div class="crd-sub">在本卡内一次指定目标项目/目录、隔离 Worktree 与会话标题，随后立即启动执行。</div>'
        f"</span>"
        f"</label>"
    )

    project_options_html: list[str] = []
    for proj in normalized_projects:
        sel = " selected" if proj["cwd"] == recommended_cwd else ""
        label = f"{proj['project']} — {proj['short_cwd']}"
        project_options_html.append(
            f'<option value="{_escape_html(proj["cwd"])}"{sel}>{_escape_html(label)}</option>'
        )
    custom_selected = (
        " selected"
        if not normalized_projects
        or (recommended_cwd and recommended_cwd not in seen_cwds)
        else ""
    )
    project_options_html.append(
        f'<option value="__custom__"{custom_selected}>自定义工作目录路径…</option>'
    )

    data_script_id = f"{root_id}-data"
    embedded_data = {
        "token": token,
        "initialTarget": initial_target_val,
        "candidates": normalized_candidates,
        "projects": normalized_projects,
        "referenceSessions": normalized_references,
        "explicitReferenceIds": normalized_explicit_refs,
        "defaultReferenceIdsForNew": normalized_default_new_refs,
        "strategyMeta": STRATEGY_META,
        "newSession": {
            "recommendedCwd": recommended_cwd,
            "recommendedTitle": recommended_title,
            "defaultUseWorktree": default_use_worktree,
        },
    }

    strategy_select_id = f"{root_id}-strategy"
    project_select_id = f"{root_id}-project"
    custom_cwd_id = f"{root_id}-custom-cwd"
    title_input_id = f"{root_id}-new-title"
    worktree_check_id = f"{root_id}-new-worktree"

    js = f"""<script type="application/json" id="{data_script_id}">{_safe_json_for_script(embedded_data)}</script>
<script>
(() => {{
  const root = document.getElementById({json.dumps(root_id)});
  const dataEl = document.getElementById({json.dumps(data_script_id)});
  if (!root || !dataEl) return;
  const cfg = JSON.parse(dataEl.textContent || "{{}}");
  const candidates = Array.isArray(cfg.candidates) ? cfg.candidates : [];
  const candMap = new Map(candidates.map((c) => [c.thread_id, c]));
  const referenceSessions = Array.isArray(cfg.referenceSessions) ? cfg.referenceSessions : [];
  const explicitReferenceIds = Array.isArray(cfg.explicitReferenceIds) ? cfg.explicitReferenceIds : [];
  const defaultReferenceIdsForNew = Array.isArray(cfg.defaultReferenceIdsForNew)
    ? cfg.defaultReferenceIdsForNew
    : referenceSessions.map((r) => r.thread_id);
  const strategyMeta = cfg.strategyMeta || {{}};

  const pill = root.querySelector('[data-role="status-pill"]');
  const formBody = root.querySelector('[data-role="form-body"]');
  const existingPanel = root.querySelector('[data-role="existing-panel"]');
  const newPanel = root.querySelector('[data-role="new-panel"]');
  const strategySelect = document.getElementById({json.dumps(strategy_select_id)});
  const strategyHint = root.querySelector('[data-role="strategy-hint"]');
  const projectSelect = document.getElementById({json.dumps(project_select_id)});
  const customCwdWrap = root.querySelector('[data-role="custom-cwd-wrap"]');
  const customCwdInput = document.getElementById({json.dumps(custom_cwd_id)});
  const titleInput = document.getElementById({json.dumps(title_input_id)});
  const worktreeCheck = document.getElementById({json.dumps(worktree_check_id)});
  const refsPanel = root.querySelector('[data-role="refs-panel"]');
  const refsCount = root.querySelector('[data-role="refs-count"]');
  const refsHint = root.querySelector('[data-role="refs-hint"]');
  const refsList = root.querySelector('[data-role="refs-list"]');
  const btnRefsAll = root.querySelector('[data-role="btn-refs-all"]');
  const btnRefsNone = root.querySelector('[data-role="btn-refs-none"]');
  const btnConfirm = root.querySelector('[data-role="btn-confirm"]');
  const btnCancel = root.querySelector('[data-role="btn-cancel"]');
  const btnReopen = root.querySelector('[data-role="btn-reopen"]');
  const errorBox = root.querySelector('[data-role="error-box"]');
  const feedbackBox = root.querySelector('[data-role="feedback-box"]');

  let state = {{
    status: "pending",
    target: cfg.initialTarget || "__new_session__",
    strategyByTarget: {{}},
    refsByTarget: {{}},
    projectChoice: (cfg.projects && cfg.projects.length > 0)
      ? ((cfg.newSession && cfg.newSession.recommendedCwd) || cfg.projects[0].cwd)
      : "__custom__",
    customCwd: "",
    newTitle: (cfg.newSession && cfg.newSession.recommendedTitle) || "",
    useWorktree: Boolean(cfg.newSession && cfg.newSession.defaultUseWorktree),
    feedbackText: "",
  }};
  state.refsByTarget["__new_session__"] = defaultReferenceIdsForNew.slice();
  candidates.forEach((c) => {{
    state.strategyByTarget[c.thread_id] = c.default_strategy;
    state.refsByTarget[c.thread_id] = explicitReferenceIds.filter((id) => id !== c.thread_id);
  }});

  function visibleReferencesForTarget(targetVal) {{
    if (!referenceSessions.length) return [];
    if (targetVal === "__new_session__") return referenceSessions;
    return referenceSessions.filter((r) => r.thread_id !== targetVal);
  }}

  function getSelectedRefsForTarget(targetVal) {{
    const visible = visibleReferencesForTarget(targetVal);
    if (!visible.length) return [];
    const allowed = new Set(visible.map((r) => r.thread_id));
    const raw = Array.isArray(state.refsByTarget[targetVal])
      ? state.refsByTarget[targetVal]
      : (targetVal === "__new_session__" ? defaultReferenceIdsForNew : explicitReferenceIds);
    const picked = new Set(raw.filter((id) => allowed.has(id)));
    return visible.map((r) => r.thread_id).filter((id) => picked.has(id));
  }}

  function normalizeState(raw) {{
    const src = raw && raw.privateContent ? raw.privateContent : raw;
    if (!src || typeof src !== "object") return state;
    const next = {{ ...state }};
    if (src.status === "pending" || src.status === "submitted" || src.status === "cancelled") {{
      next.status = src.status;
    }}
    if (typeof src.target === "string" && (src.target === "__new_session__" || candMap.has(src.target))) {{
      next.target = src.target;
    }}
    if (src.strategyByTarget && typeof src.strategyByTarget === "object") {{
      next.strategyByTarget = {{ ...next.strategyByTarget, ...src.strategyByTarget }};
    }}
    if (src.refsByTarget && typeof src.refsByTarget === "object") {{
      const mergedRefs = {{ ...next.refsByTarget }};
      Object.keys(src.refsByTarget).forEach((k) => {{
        if (Array.isArray(src.refsByTarget[k])) {{
          mergedRefs[k] = src.refsByTarget[k].filter((id) => typeof id === "string");
        }}
      }});
      next.refsByTarget = mergedRefs;
    }}
    if (typeof src.projectChoice === "string") next.projectChoice = src.projectChoice;
    if (typeof src.customCwd === "string") next.customCwd = src.customCwd;
    if (typeof src.newTitle === "string") next.newTitle = src.newTitle;
    if (typeof src.useWorktree === "boolean") next.useWorktree = src.useWorktree;
    if (typeof src.feedbackText === "string") next.feedbackText = src.feedbackText;
    return next;
  }}

  function persist() {{
    if (window.openai && typeof window.openai.setWidgetState === "function") {{
      // 派发确认参数已由 sendFollowUpMessage 完整回传，置空 modelContent 避免历史快照干扰模型。
      window.openai.setWidgetState({{
        modelContent: null,
        privateContent: state,
      }}).catch(() => {{}});
    }}
  }}

  function syncStrategySelect(cand) {{
    if (!strategySelect || !cand) return;
    const list = Array.isArray(cand.strategies) ? cand.strategies : [];
    const current = state.strategyByTarget[cand.thread_id] || cand.default_strategy;
    strategySelect.innerHTML = "";
    list.forEach((key) => {{
      const opt = document.createElement("option");
      const meta = strategyMeta[key] || {{ label: key }};
      opt.value = key;
      opt.textContent = (key === cand.default_strategy ? "[推荐] " : "") + meta.label;
      if (key === current) opt.selected = true;
      strategySelect.appendChild(opt);
    }});
    const chosen = strategySelect.value || cand.default_strategy;
    state.strategyByTarget[cand.thread_id] = chosen;
    if (strategyHint) {{
      const meta = strategyMeta[chosen] || {{}};
      let hint = meta.desc || "";
      if (cand.archived) {{
        if (chosen === "direct_turn_start") {{
          hint = "将自动取消归档并恢复该会话至活跃列表，随后延续既有上下文启动新回合。";
        }} else if (chosen === "fork_worktree" || chosen === "fork_shared") {{
          hint += " 原归档会话在分叉后仍保持已归档状态。";
        }}
      }}
      if (chosen === "fork_worktree" && cand.git_dirty) {{
        hint += " 当前主工作区存在未提交改动，新建 worktree 将从 HEAD 隔离分叉。";
      }}
      strategyHint.textContent = hint;
    }}
  }}

  function render() {{
    const isNew = state.target === "__new_session__";
    const isLocked = state.status !== "pending";

    if (pill) {{
      if (state.status === "submitted") {{
        pill.dataset.tone = "done";
        pill.textContent = "已提交派发";
      }} else if (state.status === "cancelled") {{
        pill.dataset.tone = "muted";
        pill.textContent = "已本地取消";
      }} else {{
        pill.dataset.tone = "info";
        pill.textContent = "待确认";
      }}
    }}

    root.querySelectorAll("[data-target-card]").forEach((labelEl) => {{
      const val = labelEl.getAttribute("data-target-card");
      labelEl.classList.toggle("is-selected", val === state.target);
      const radio = labelEl.querySelector('input[type="radio"]');
      if (radio) {{
        radio.checked = val === state.target;
        radio.disabled = isLocked;
      }}
    }});

    if (formBody) formBody.hidden = state.status === "cancelled";
    if (existingPanel) existingPanel.hidden = isNew;
    if (newPanel) newPanel.hidden = !isNew;

    if (!isNew) {{
      const cand = candMap.get(state.target);
      syncStrategySelect(cand);
      if (strategySelect) strategySelect.disabled = isLocked;
    }} else {{
      if (projectSelect) {{
        projectSelect.value = state.projectChoice;
        projectSelect.disabled = isLocked;
      }}
      const useCustom = state.projectChoice === "__custom__" || !(cfg.projects && cfg.projects.length > 0);
      if (customCwdWrap) customCwdWrap.hidden = !useCustom;
      if (customCwdInput) {{
        if (customCwdInput.value !== state.customCwd) customCwdInput.value = state.customCwd;
        customCwdInput.disabled = isLocked;
      }}
      if (titleInput) {{
        if (titleInput.value !== state.newTitle) titleInput.value = state.newTitle;
        titleInput.disabled = isLocked;
      }}
      if (worktreeCheck) {{
        worktreeCheck.checked = Boolean(state.useWorktree);
        worktreeCheck.disabled = isLocked;
      }}
    }}

    if (refsPanel && refsList) {{
      const visibleRefs = visibleReferencesForTarget(state.target);
      if (!visibleRefs.length) {{
        refsPanel.hidden = true;
        refsList.textContent = "";
      }} else {{
        refsPanel.hidden = false;
        const selectedIds = getSelectedRefsForTarget(state.target);
        const selectedSet = new Set(selectedIds);
        if (refsCount) {{
          refsCount.textContent = "已选 " + selectedIds.length + "/" + visibleRefs.length;
        }}
        if (refsHint) {{
          refsHint.textContent = isNew
            ? "新建会话将自动附带已勾选参考会话的可点击链接，并静默提供工作目录与原始日志路径；点击「清空」可彻底另起炉灶。"
            : "可选：勾选后会把以下相关会话的可点击链接一并附带进本次派发指令（已自动排除当前目标会话自身）。";
        }}
        if (btnRefsAll) {{
          btnRefsAll.hidden = isLocked;
          btnRefsAll.disabled = isLocked || selectedIds.length === visibleRefs.length;
        }}
        if (btnRefsNone) {{
          btnRefsNone.hidden = isLocked;
          btnRefsNone.disabled = isLocked || selectedIds.length === 0;
        }}
        refsList.textContent = "";
        visibleRefs.forEach((ref) => {{
          const checked = selectedSet.has(ref.thread_id);
          const row = document.createElement("label");
          row.className = "crd-ref-item cursor-interaction" + (checked ? " is-checked" : "");
          const cb = document.createElement("input");
          cb.type = "checkbox";
          cb.className = "form-check-input";
          cb.dataset.refId = ref.thread_id;
          cb.checked = checked;
          cb.disabled = isLocked;
          const body = document.createElement("span");
          body.className = "crd-ref-body";
          const titleSpan = document.createElement("span");
          titleSpan.className = "crd-option-title";
          titleSpan.textContent = ref.title;
          body.appendChild(titleSpan);
          const codeSpan = document.createElement("span");
          codeSpan.className = "crd-code";
          codeSpan.textContent = ref.short_id;
          body.appendChild(codeSpan);
          if (ref.status_label) {{
            const stBadge = document.createElement("span");
            stBadge.className = "viz-badge";
            stBadge.textContent = ref.status_label;
            body.appendChild(stBadge);
          }}
          if (ref.project) {{
            const projBadge = document.createElement("span");
            projBadge.className = "viz-badge";
            projBadge.textContent = ref.project;
            body.appendChild(projBadge);
          }}
          row.appendChild(cb);
          row.appendChild(body);
          refsList.appendChild(row);
        }});
      }}
    }}

    if (btnConfirm) {{
      btnConfirm.hidden = isLocked;
      btnConfirm.disabled = isLocked;
      if (isNew) {{
        btnConfirm.textContent = "确认新建并派发";
      }} else {{
        const activeCand = candMap.get(state.target);
        const chosenStrategy = activeCand
          ? (state.strategyByTarget[activeCand.thread_id] || activeCand.default_strategy)
          : "";
        btnConfirm.textContent =
          activeCand && activeCand.archived && chosenStrategy === "direct_turn_start"
            ? "确认取消归档并派发"
            : "确认派发";
      }}
    }}
    if (btnCancel) {{
      btnCancel.hidden = isLocked;
      btnCancel.disabled = isLocked;
    }}
    if (btnReopen) {{
      btnReopen.hidden = state.status !== "cancelled";
    }}
    if (feedbackBox) {{
      if (state.feedbackText) {{
        feedbackBox.hidden = false;
        feedbackBox.textContent = state.feedbackText;
      }} else {{
        feedbackBox.hidden = true;
        feedbackBox.textContent = "";
      }}
    }}
  }}

  function setError(msg) {{
    if (!errorBox) return;
    if (msg) {{
      errorBox.hidden = false;
      errorBox.textContent = msg;
    }} else {{
      errorBox.hidden = true;
      errorBox.textContent = "";
    }}
  }}

  root.addEventListener("change", (ev) => {{
    const el = ev.target;
    if (!el) return;
    setError("");
    if (el.type === "radio" && el.name === {json.dumps(radio_name)}) {{
      state.target = el.value;
      render();
      persist();
    }} else if (el === strategySelect) {{
      state.strategyByTarget[state.target] = el.value;
      render();
      persist();
    }} else if (el === projectSelect) {{
      state.projectChoice = el.value;
      render();
      persist();
    }} else if (el === worktreeCheck) {{
      state.useWorktree = Boolean(el.checked);
      persist();
    }} else if (el.type === "checkbox" && el.dataset && el.dataset.refId) {{
      const rid = el.dataset.refId;
      const cur = new Set(getSelectedRefsForTarget(state.target));
      if (el.checked) {{
        cur.add(rid);
      }} else {{
        cur.delete(rid);
      }}
      state.refsByTarget[state.target] = visibleReferencesForTarget(state.target)
        .map((r) => r.thread_id)
        .filter((id) => cur.has(id));
      render();
      persist();
    }}
  }});

  if (btnRefsAll) {{
    btnRefsAll.addEventListener("click", () => {{
      if (state.status !== "pending") return;
      state.refsByTarget[state.target] = visibleReferencesForTarget(state.target).map((r) => r.thread_id);
      render();
      persist();
    }});
  }}

  if (btnRefsNone) {{
    btnRefsNone.addEventListener("click", () => {{
      if (state.status !== "pending") return;
      state.refsByTarget[state.target] = [];
      render();
      persist();
    }});
  }}

  if (customCwdInput) {{
    customCwdInput.addEventListener("input", () => {{
      state.customCwd = customCwdInput.value;
      setError("");
    }});
    customCwdInput.addEventListener("change", () => {{
      state.customCwd = customCwdInput.value;
      persist();
    }});
  }}
  if (titleInput) {{
    titleInput.addEventListener("input", () => {{
      state.newTitle = titleInput.value;
    }});
    titleInput.addEventListener("change", () => {{
      state.newTitle = titleInput.value;
      persist();
    }});
  }}

  if (btnCancel) {{
    btnCancel.addEventListener("click", () => {{
      setError("");
      state.status = "cancelled";
      state.feedbackText = "已在本地取消本次派发（未发起新回合，不消耗 token）。";
      render();
      persist();
    }});
  }}

  if (btnReopen) {{
    btnReopen.addEventListener("click", () => {{
      setError("");
      state.status = "pending";
      state.feedbackText = "";
      render();
      persist();
    }});
  }}

  if (btnConfirm) {{
    btnConfirm.addEventListener("click", () => {{
      if (state.status !== "pending") return;
      setError("");
      const isNew = state.target === "__new_session__";
      const visibleRefs = visibleReferencesForTarget(state.target);
      const selectedRefs = getSelectedRefsForTarget(state.target);
      const refsHeaderPart = visibleRefs.length > 0
        ? " reference_thread_ids=" + JSON.stringify(selectedRefs)
        : "";
      const refsCallPart = visibleRefs.length > 0
        ? ", reference_thread_ids=" + JSON.stringify(selectedRefs)
        : "";
      let followUpPrompt = "";
      let followUpTitle = "";

      if (isNew) {{
        if (customCwdInput) state.customCwd = customCwdInput.value;
        if (titleInput) state.newTitle = titleInput.value;
        const effectiveCwd = (
          state.projectChoice === "__custom__" || !(cfg.projects && cfg.projects.length > 0)
            ? (state.customCwd || "")
            : state.projectChoice
        ).trim();
        if (!effectiveCwd) {{
          setError("请先选择一个项目目录或填写自定义工作目录绝对路径。");
          return;
        }}
        const cleanTitle = (state.newTitle || "").trim();
        const worktreeFlag = state.useWorktree ? "true" : "false";
        followUpTitle = "确认在 " + effectiveCwd + " 新建会话并派发";
        followUpPrompt =
          "[Router派发确认] token=" + cfg.token +
          " strategy=create_new cwd=" + JSON.stringify(effectiveCwd) +
          " use_worktree=" + worktreeFlag +
          (cleanTitle ? " name=" + JSON.stringify(cleanTitle) : "") +
          refsHeaderPart +
          "\\n请立即调用 session_dispatch(confirmation_token=" + JSON.stringify(cfg.token) +
          ', chosen_strategy="create_new", cwd=' + JSON.stringify(effectiveCwd) +
          ", use_worktree=" + worktreeFlag +
          (cleanTitle ? ", name=" + JSON.stringify(cleanTitle) : "") +
          refsCallPart +
          ") 执行新建并派发。";
      }} else {{
        const cand = candMap.get(state.target);
        if (!cand) {{
          setError("请选择有效的目标会话。");
          return;
        }}
        const chosenStrategy = state.strategyByTarget[cand.thread_id] || cand.default_strategy;
        followUpTitle =
          (cand.archived && chosenStrategy === "direct_turn_start"
            ? "确认取消归档并派发至「"
            : "确认派发至「") +
          cand.title +
          "」(" +
          chosenStrategy +
          ")";
        followUpPrompt =
          "[Router派发确认] token=" + cfg.token +
          " target_thread_id=" + cand.thread_id +
          " strategy=" + chosenStrategy +
          refsHeaderPart +
          "\\n请立即调用 session_dispatch(confirmation_token=" + JSON.stringify(cfg.token) +
          ", thread_id=" + JSON.stringify(cand.thread_id) +
          ", chosen_strategy=" + JSON.stringify(chosenStrategy) +
          refsCallPart +
          ") 完成派发。";
      }}

      if (window.openai && typeof window.openai.sendFollowUpMessage === "function") {{
        // 点击后同步触发回传，保留主机 userActivation
        const promise = window.openai.sendFollowUpMessage({{
          prompt: followUpPrompt,
          title: followUpTitle,
        }});
        state.status = "submitted";
        state.feedbackText = "已向 Codex Router 提交确认，正在执行派发…";
        render();
        persist();
        if (promise && typeof promise.then === "function") {{
          promise.then(
            () => {{
              state.feedbackText = "确认指令已回传 Codex Router，等待返回任务凭证。";
              render();
              persist();
            }},
            () => {{
              state.status = "pending";
              state.feedbackText = "已取消本次提交，你可继续调整目标或策略后重新确认。";
              render();
              persist();
            }}
          );
        }}
      }} else {{
        state.status = "submitted";
        state.feedbackText = "当前为离线预览环境，实际点击将回传：" + followUpPrompt;
        render();
      }}
    }});
  }}

  if (window.openai && window.openai.widgetState) {{
    state = normalizeState(window.openai.widgetState);
  }}
  window.addEventListener("openai:set_globals", (ev) => {{
    const ws = ev && ev.detail && ev.detail.globals && ev.detail.globals.widgetState;
    if (ws) {{
      state = normalizeState(ws);
      render();
    }}
  }});

  render();
}})();
</script>"""

    return (
        f"{css}\n"
        f'<div id="{root_id}">\n'
        f'  <div class="card">\n'
        f'    <div class="crd-header">\n'
        f'      <div class="crd-badges">\n'
        f'        <span class="viz-badge">任务派发确认</span>\n'
        f'        <span class="crd-code">{_escape_html(token)}</span>\n'
        f'        <span class="crd-pill" data-role="status-pill" data-tone="info">待确认</span>\n'
        f"      </div>\n"
        f"      <h3>确认承接会话与派发方式</h3>\n"
        f"    </div>\n"
        f'    <dl class="crd-meta">\n'
        f'      <dt class="crd-label">待派发指令</dt>\n'
        f'      <dd class="crd-value">{_escape_html(prompt_preview)}</dd>\n'
        f'      <dt class="crd-label">研判理由</dt>\n'
        f'      <dd class="crd-value">{_escape_html(reason_text)}</dd>\n'
        f"    </dl>\n"
        f'    <div data-role="form-body">\n'
        f'      <fieldset class="crd-fieldset">\n'
        f'        <legend class="sr-only">选择目标会话或新建会话</legend>\n'
        f'        {"".join(option_blocks)}\n'
        f"      </fieldset>\n"
        f'      <div class="crd-panel" data-role="existing-panel">\n'
        f'        <div class="crd-field">\n'
        f'          <label class="form-label" for="{strategy_select_id}">执行策略</label>\n'
        f'          <select class="form-select" id="{strategy_select_id}"></select>\n'
        f"        </div>\n"
        f'        <div class="crd-hint" data-role="strategy-hint"></div>\n'
        f"      </div>\n"
        f'      <div class="crd-panel" data-role="new-panel" hidden>\n'
        f'        <div class="crd-field">\n'
        f'          <label class="form-label" for="{project_select_id}">目标项目与工作目录</label>\n'
        f'          <select class="form-select" id="{project_select_id}">{"".join(project_options_html)}</select>\n'
        f"        </div>\n"
        f'        <div class="crd-field" data-role="custom-cwd-wrap" hidden>\n'
        f'          <label class="form-label" for="{custom_cwd_id}">自定义目录绝对路径</label>\n'
        f'          <input type="text" class="form-control" id="{custom_cwd_id}" placeholder="/data00/home/.../project-repo">\n'
        f"        </div>\n"
        f'        <div class="crd-field">\n'
        f'          <label class="form-label" for="{title_input_id}">新会话标题（可修改）</label>\n'
        f'          <input type="text" class="form-control" id="{title_input_id}" value="{_escape_html(recommended_title)}" placeholder="8~18 中文字，体现明确改动与 Case 锚点">\n'
        f"        </div>\n"
        f'        <label class="form-check form-switch">\n'
        f'          <input type="checkbox" class="form-check-input" id="{worktree_check_id}"{" checked" if default_use_worktree else ""}>\n'
        f'          <span class="form-check-label">创建独立 Git Worktree 隔离目录</span>\n'
        f"        </label>\n"
        f"      </div>\n"
        f'      <div class="crd-panel" data-role="refs-panel" hidden>\n'
        f'        <div class="crd-refs-head">\n'
        f'          <div class="crd-refs-title">\n'
        f'            <span class="crd-refs-label">附带参考会话链接</span>\n'
        f'            <span class="viz-badge" data-role="refs-count">已选 0/0</span>\n'
        f"          </div>\n"
        f'          <div class="crd-refs-actions">\n'
        f'            <button type="button" class="btn btn-ghost crd-refs-action" data-role="btn-refs-all">全选</button>\n'
        f'            <button type="button" class="btn btn-ghost crd-refs-action" data-role="btn-refs-none">清空</button>\n'
        f"          </div>\n"
        f"        </div>\n"
        f'        <div class="crd-hint" data-role="refs-hint"></div>\n'
        f'        <div class="crd-refs-list" data-role="refs-list"></div>\n'
        f"      </div>\n"
        f'      <div class="text-destructive text-small" data-role="error-box" role="alert" hidden></div>\n'
        f"    </div>\n"
        f"    <hr>\n"
        f'    <div class="viz-row" role="group" aria-label="派发确认操作">\n'
        f'      <button type="button" class="btn btn-primary" data-role="btn-confirm">确认派发</button>\n'
        f'      <button type="button" class="btn btn-ghost" data-role="btn-cancel">取消派发</button>\n'
        f'      <button type="button" class="btn btn-ghost" data-role="btn-reopen" hidden>重新选择</button>\n'
        f"    </div>\n"
        f'    <div class="crd-feedback" data-role="feedback-box" aria-live="polite" hidden></div>\n'
        f"  </div>\n"
        f"</div>\n"
        f"{js}\n"
    )


def write_dispatch_card(
    proposal: dict[str, Any],
    *,
    config: RouterConfig,
    store: Optional[RouterStore] = None,
    router_thread_id: Optional[str] = None,
    router_created_at: Optional[float] = None,
    card_id: Optional[str] = None,
) -> Optional[dict[str, str]]:
    """生成并落盘统一派发确认卡片，返回绝对路径与原生 visualize 引用行；不可用时返回 None。"""
    if not config.enable_interactive_cards:
        return None
    cards_dir = resolve_router_cards_dir(
        config,
        store,
        router_thread_id=router_thread_id,
        router_created_at=router_created_at,
    )
    if cards_dir is None:
        return None
    token = str(proposal.get("confirmation_token") or uuid.uuid4().hex[:8])
    slug = _sanitize_dom_id(token)
    effective_card_id = _sanitize_dom_id(card_id or f"cr-dispatch-{slug}")
    fragment_html = render_dispatch_card_html(proposal, card_id=effective_card_id)
    file_path = (cards_dir / f"router-dispatch-{slug}.html").resolve()
    file_path.write_text(fragment_html, encoding="utf-8")
    prune_old_card_files(cards_dir, max_files=config.cards_retention_max_files)
    return {
        "card_id": effective_card_id,
        "card_path": str(file_path),
        "card_reference": format_visualize_reference(file_path),
    }
