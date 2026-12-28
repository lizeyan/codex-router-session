"""Layer 1 零 LLM 成本只读采集、时间轴骨架采样与 4 类异常判定模块。

真机校准要点（v1.2）：
1. sub-agent 的真实父 ID 位于 source.subAgent.thread_spawn.parent_thread_id（顶层 parentThreadId 常为 None）；
   桌面端 attachedToThreadId 指向的是用户关联的独立交互会话，严禁将其误归类为 sub-agent。
2. thread/turns/list 与 thread/items/list 支持对 active 线程零侵入只读穿透，绝不调用 thread/resume。
3. 喂给 Layer 2 的近期消息与命令必须转为“从旧到新时间正序 + 相对年龄”，并清洗 Response annotations 模板噪声。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote, unquote

from codex_router.config import RouterConfig


def truncate_text(raw_text: Optional[str], max_chars: int = 240) -> str:
    """折叠空白字符并安全截断，防止超长输出撑爆摘要上下文。"""
    if not raw_text:
        return ""
    collapsed = re.sub(r"\s+", " ", raw_text).strip()
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[: max_chars - 1] + "…"


def format_duration(seconds: Optional[float]) -> str:
    """将秒数格式化为可读的简短时长（如 45s、12m05s、2h10m）。"""
    if seconds is None or seconds < 0:
        return "-"
    total_sec = int(seconds)
    if total_sec < 60:
        return f"{total_sec}s"
    if total_sec < 3600:
        minutes, rem_sec = divmod(total_sec, 60)
        return f"{minutes}m{rem_sec:02d}s"
    hours, rem = divmod(total_sec, 3600)
    minutes = rem // 60
    return f"{hours}h{minutes:02d}m"


def short_cwd(cwd_path: Optional[str]) -> str:
    """把绝对路径缩写为仓库或 worktree 易读片段。"""
    if not cwd_path:
        return "-"
    parts = Path(cwd_path).parts
    if "worktrees" in parts:
        wt_idx = parts.index("worktrees")
        return "/".join(parts[wt_idx:])
    if len(parts) >= 2:
        return "/".join(parts[-2:])
    return cwd_path


def infer_project_name(cwd_path: Optional[str]) -> str:
    """从会话 cwd 推导所属仓库/项目名，便于 sessions_list 一次返回按项目分组视图。"""
    if not cwd_path:
        return "other"
    path_obj = Path(cwd_path)
    if path_obj.name:
        return path_obj.name
    return "root"


def build_thread_url(thread_id: str, host_id: Optional[str] = None) -> str:
    """构造 Codex Desktop 可点击跳转的会话深链；Remote SSH 场景附带单次 URL 编码的 hostId。"""
    clean_tid = str(thread_id or "").strip()
    if not clean_tid:
        return ""
    base_url = f"codex://threads/{clean_tid}"
    clean_host = (host_id or "").strip()
    if not clean_host:
        return base_url
    # 先 unquote 再 quote，避免用户从链接中直接复制已编码的 remote-ssh-discovered%3Adevbox 时被二次编码
    encoded_host = quote(unquote(clean_host), safe="")
    return f"{base_url}?hostId={encoded_host}"


def format_thread_markdown_link(
    title: str,
    thread_id: str,
    host_id: Optional[str] = None,
) -> str:
    """将展示标题与会话深链拼装为安全 Markdown 链接，转义标题方括号防止语法断裂。"""
    raw_label = re.sub(r"\s+", " ", (title or "").strip()) or str(thread_id)[:8]
    safe_label = (
        raw_label.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
    )
    url = build_thread_url(thread_id, host_id=host_id)
    if not url:
        return safe_label
    return f"[{safe_label}]({url})"


def short_file_path(file_path: str, cwd_path: Optional[str]) -> str:
    """优先返回相对 cwd 路径，缩短变更文件列表。"""
    if cwd_path:
        prefix = cwd_path.rstrip("/") + "/"
        if file_path.startswith(prefix):
            return file_path[len(prefix) :]
    parts = Path(file_path).parts
    return "/".join(parts[-3:]) if len(parts) > 3 else file_path


def extract_source_kind(thread_obj: dict[str, Any]) -> str:
    """将 app-server 的 source 字段规整为可读字符串（cli / vscode / appServer / subAgent）。"""
    source = thread_obj.get("source")
    if isinstance(source, str):
        return source
    if isinstance(source, dict):
        if "subAgent" in source:
            return "subAgent"
        keys = list(source.keys())
        return str(keys[0]) if keys else "unknown"
    return "unknown"


def is_thread_archived(thread_obj: Optional[dict[str, Any]]) -> bool:
    """判断 app-server 返回的 Thread 对象是否处于归档状态。

    说明：当前 codex app-server 的 Thread JSON 不携带 archived 布尔键，真实归档态体现为
    rollout path 落在 ~/.codex/archived_sessions/ 目录下；同时兼容显式 archived=True 字段。
    """
    if not isinstance(thread_obj, dict):
        return False
    if thread_obj.get("archived"):
        return True
    raw_path = str(thread_obj.get("path") or "").strip()
    if not raw_path:
        return False
    try:
        parts = Path(raw_path).parts
    except Exception:
        parts = tuple(raw_path.replace("\\", "/").split("/"))
    return "archived_sessions" in parts


def extract_subagent_parent_id(thread_obj: dict[str, Any]) -> Optional[str]:
    """提取 sub-agent 的父线程 ID。

    关键边界：attachedToThreadId 属于桌面端关联的独立用户会话（source='vscode'），
    绝不在此当作 sub-agent 处理，避免把用户主动开启的关联会话误折叠。
    """
    direct_parent = thread_obj.get("parentThreadId")
    if direct_parent:
        return str(direct_parent)
    source = thread_obj.get("source")
    if isinstance(source, dict):
        sub_agent = source.get("subAgent")
        if isinstance(sub_agent, dict):
            spawn = sub_agent.get("thread_spawn")
            if isinstance(spawn, dict) and spawn.get("parent_thread_id"):
                return str(spawn["parent_thread_id"])
    return None


def extract_user_text_from_item(item_obj: dict[str, Any]) -> str:
    """从 userMessage item 中抽取纯文本。"""
    content = item_obj.get("content")
    if isinstance(content, list):
        chunks: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("text"):
                chunks.append(str(block["text"]))
        return "\n".join(chunks)
    if isinstance(item_obj.get("text"), str):
        return item_obj["text"]
    return ""


def clean_user_prompt(raw_text: str, max_chars: int = 240) -> str:
    """清洗用户消息里的 Response annotations 模板与图片占位，保留真实人类意图。"""
    if not raw_text:
        return ""
    parts: list[str] = []
    ann_match = re.search(
        r"<response-annotations>\s*(\[.*?\])\s*</response-annotations>",
        raw_text,
        flags=re.S,
    )
    if ann_match:
        try:
            ann_list = json.loads(ann_match.group(1))
            comments: list[str] = []
            for entry in ann_list[:3]:
                comment = (entry.get("annotation") or "").strip()
                excerpt = truncate_text(entry.get("text") or "", 45)
                if comment:
                    comments.append(f"针对「{excerpt}」批注：{comment}")
            if comments:
                parts.append("；".join(comments))
        except Exception:
            pass

    req_match = re.search(r"##\s*My request:\s*(.*)", raw_text, flags=re.S)
    if req_match:
        req_body = re.sub(
            r"<image[^>]*>.*?</image>", "[附截图]", req_match.group(1).strip(), flags=re.S
        )
        if req_body:
            parts.append(req_body)

    if parts:
        return truncate_text(" | ".join(parts), max_chars)
    cleaned = re.sub(r"<image[^>]*>.*?</image>", "[附截图]", raw_text, flags=re.S)
    return truncate_text(cleaned, max_chars)


def detect_anomalies(
    *,
    status: str,
    active_flags: list[str],
    latest_turn_status: Optional[str],
    latest_turn_error: Any,
    consecutive_fails: int,
    silent_duration_s: Optional[float],
    in_progress_item: Optional[dict[str, Any]],
    config: RouterConfig,
    latest_turn_id: Optional[str] = None,
    is_high_priority: bool = False,
) -> list[dict[str, Any]]:
    """执行 v1.2 四类异常判定（P0 硬异常 / P1 重试死循环 / P1 人工阻塞超时 / P1 静默卡死）。"""
    anomalies: list[dict[str, Any]] = []

    # 防幽灵 P0：若最新回合已无错重新进入 inProgress，说明此前快照里的 systemError 已过期
    stale_system_error = (
        status == "systemError"
        and latest_turn_status == "inProgress"
        and not latest_turn_error
    )
    if not stale_system_error and (
        status == "systemError" or latest_turn_status == "failed" or latest_turn_error
    ):
        detail = (
            truncate_text(json.dumps(latest_turn_error, ensure_ascii=False), 160)
            if latest_turn_error
            else f"status={status}, turnStatus={latest_turn_status}"
        )
        # 按失败回合 ID 归一化签名，避免状态在 systemError/idle 间变化或冷却过期后重复推送同一失败回合
        err_tag = "system_error"
        if isinstance(latest_turn_error, dict):
            raw_info = latest_turn_error.get("codexErrorInfo") or latest_turn_error.get("code")
            if isinstance(raw_info, dict) and raw_info:
                err_tag = str(next(iter(raw_info.keys())))
            elif raw_info:
                err_tag = str(raw_info)
        signature = (
            f"{err_tag}:{latest_turn_id}"
            if latest_turn_id
            else str(latest_turn_status or status)
        )
        anomalies.append(
            {
                "level": "P0",
                "kind": "hard_error",
                "signature": signature,
                "detail": detail,
            }
        )

    # 仅在会话仍处于 active 且尾部连续失败达到阈值时判定重试死循环，避免对已结束或偶发失败误报
    if (
        status == "active"
        and consecutive_fails >= config.retry_loop_threshold
    ):
        anomalies.append(
            {
                "level": "P1",
                "kind": "retry_loop",
                "signature": f"fails_{consecutive_fails}",
                "detail": f"连续 {consecutive_fails} 次工具/命令调用失败且无进展",
            }
        )

    approval_timeout_s = (
        config.high_priority_approval_timeout_seconds
        if is_high_priority
        else config.approval_timeout_seconds
    )
    silent_hang_s = (
        config.high_priority_silent_hang_seconds
        if is_high_priority
        else config.silent_hang_seconds
    )
    is_waiting = any(
        flag in ("waitingOnApproval", "waitingOnUserInput") for flag in active_flags
    )
    if is_waiting and silent_duration_s is not None:
        if silent_duration_s >= approval_timeout_s:
            flags_label = "/".join(active_flags)
            anomalies.append(
                {
                    "level": "P1",
                    "kind": "human_block_timeout",
                    "signature": flags_label,
                    "detail": f"{flags_label} 等待已达 {format_duration(silent_duration_s)}",
                }
            )

    if (
        status == "active"
        and not is_waiting
        and silent_duration_s is not None
        and silent_duration_s >= silent_hang_s
    ):
        hang_note = (
            f"进行中操作 {in_progress_item['type']}({in_progress_item['detail'][:60]}) 无新输出"
            if in_progress_item
            else "无进行中工具且无新输出"
        )
        anomalies.append(
            {
                "level": "P1",
                "kind": "silent_hang",
                "signature": "silent_hang",
                "detail": f"active 状态已静默 {format_duration(silent_duration_s)}（{hang_note}）",
            }
        )

    return anomalies


def inspect_thread_facts(
    client: Any,
    thread_obj: dict[str, Any],
    *,
    now_ts: float,
    is_loaded: bool,
    config: RouterConfig,
    item_limit: int = 20,
    live_in_progress_item: Optional[dict[str, Any]] = None,
    is_high_priority: bool = False,
) -> dict[str, Any]:
    """只读穿透单个线程最新回合，提取 Layer 1 事实态、时间正序轨迹与异常列表。"""
    thread_id = thread_obj["id"]
    status_obj = thread_obj.get("status") or {}
    status_type = str(status_obj.get("type") or "unknown")
    active_flags = list(status_obj.get("activeFlags") or [])
    cwd_path = thread_obj.get("cwd")
    git_info = thread_obj.get("gitInfo") or {}

    turns_resp = client.request(
        "thread/turns/list",
        {"threadId": thread_id, "limit": 3, "sortDirection": "desc"},
    )
    turns = turns_resp.get("data") or []
    latest_turn = turns[0] if turns else None
    latest_turn_id = latest_turn.get("id") if latest_turn else None
    latest_turn_status = latest_turn.get("status") if latest_turn else None
    latest_turn_error = latest_turn.get("error") if latest_turn else None
    latest_turn_started = latest_turn.get("startedAt") if latest_turn else None

    turn_duration_s: Optional[float] = None
    if latest_turn_status == "inProgress" and latest_turn_started:
        turn_duration_s = max(0.0, now_ts - float(latest_turn_started))
    elif latest_turn and latest_turn.get("durationMs") is not None:
        turn_duration_s = float(latest_turn["durationMs"]) / 1000.0

    recent_entries: list[dict[str, Any]] = []
    opening_entries: list[dict[str, Any]] = []
    if latest_turn_id:
        recent_entries = (
            client.request(
                "thread/items/list",
                {
                    "threadId": thread_id,
                    "turnId": latest_turn_id,
                    "limit": item_limit,
                    "sortDirection": "desc",
                },
            ).get("data")
            or []
        )
        opening_entries = (
            client.request(
                "thread/items/list",
                {
                    "threadId": thread_id,
                    "turnId": latest_turn_id,
                    "limit": 2,
                    "sortDirection": "asc",
                },
            ).get("data")
            or []
        )

    opening_user_prompt = ""
    for entry in opening_entries:
        item_obj = entry.get("item") or {}
        if item_obj.get("type") == "userMessage":
            opening_user_prompt = clean_user_prompt(
                extract_user_text_from_item(item_obj), 260
            )
            break

    # recent_entries 倒序排列（最新在前），先统计尾部连续失败与最新游标，最后再反转成正序喂给摘要器
    latest_item_id: Optional[str] = None
    recent_agent_msgs_desc: list[str] = []
    recent_commands_desc: list[dict[str, Any]] = []
    recent_files: list[str] = []
    in_progress_item: Optional[dict[str, Any]] = None
    last_activity_ts = float(thread_obj.get("updatedAt") or 0)
    consecutive_fails = 0
    counting_fails = True
    has_compaction_item = False

    for entry in recent_entries:
        item_obj = entry.get("item") or {}
        item_id = item_obj.get("id")
        if latest_item_id is None and item_id:
            latest_item_id = str(item_id)

        item_type = item_obj.get("type")
        started_ms = entry.get("startedAtMs") or item_obj.get("startedAtMs")
        completed_ms = entry.get("completedAtMs") or item_obj.get("completedAtMs")
        for stamp_ms in (completed_ms, started_ms):
            if isinstance(stamp_ms, (int, float)) and stamp_ms > 0:
                last_activity_ts = max(last_activity_ts, float(stamp_ms) / 1000.0)

        item_status = item_obj.get("status")
        if in_progress_item is None and item_status == "inProgress":
            elapsed_s = (
                max(0.0, now_ts - float(started_ms) / 1000.0)
                if isinstance(started_ms, (int, float)) and started_ms > 0
                else None
            )
            if item_type == "dynamicToolCall":
                ns = str(item_obj.get("namespace") or "").strip()
                tool = str(item_obj.get("tool") or "").strip()
                raw_detail = (
                    f"{ns}.{tool}"
                    if ns and tool and not tool.startswith(f"{ns}.")
                    else (tool or ns or str(item_type))
                )
            elif item_type == "mcpToolCall":
                srv = str(item_obj.get("server") or "").strip()
                tool = str(item_obj.get("tool") or "").strip()
                raw_detail = f"{srv}.{tool}" if srv and tool else (tool or srv or str(item_type))
            else:
                raw_detail = (
                    item_obj.get("command")
                    or item_obj.get("tool")
                    or item_obj.get("server")
                    or str(item_type)
                )
            in_progress_item = {
                "type": item_type,
                "elapsed_s": round(elapsed_s, 1) if elapsed_s is not None else None,
                "detail": truncate_text(str(raw_detail), 140),
            }

        ref_ms = completed_ms or started_ms
        age_s = (
            max(0.0, now_ts - float(ref_ms) / 1000.0)
            if isinstance(ref_ms, (int, float)) and ref_ms > 0
            else None
        )
        age_label = f"-{format_duration(age_s)}"

        if item_type == "agentMessage":
            msg_text = truncate_text(item_obj.get("text"), 260)
            if msg_text and len(recent_agent_msgs_desc) < 3:
                recent_agent_msgs_desc.append(
                    f"[{age_label}][{item_obj.get('phase') or 'msg'}] {msg_text}"
                )
        elif item_type == "commandExecution":
            exit_code = item_obj.get("exitCode")
            failed = item_status == "failed" or (
                isinstance(exit_code, int) and exit_code != 0
            )
            if counting_fails:
                if failed:
                    consecutive_fails += 1
                else:
                    counting_fails = False
            if len(recent_commands_desc) < 4:
                recent_commands_desc.append(
                    {
                        "age": age_label,
                        "command": truncate_text(item_obj.get("command"), 120),
                        "status": item_status,
                        "exit_code": exit_code,
                    }
                )
        elif item_type == "fileChange":
            # 成功修改代码文件说明任务仍在实质推进，打断连续失败计数
            if counting_fails and item_status != "failed":
                counting_fails = False
            for change in item_obj.get("changes") or []:
                raw_path = change.get("path")
                if raw_path:
                    rel_path = short_file_path(str(raw_path), cwd_path)
                    if rel_path not in recent_files and len(recent_files) < 8:
                        recent_files.append(rel_path)
        elif item_type == "mcpToolCall":
            failed = item_status == "failed" or bool(item_obj.get("error"))
            if counting_fails:
                if failed:
                    consecutive_fails += 1
                else:
                    counting_fails = False
        elif item_type == "contextCompaction":
            has_compaction_item = True

    # app-server 不会在在途工具完成前写入 thread/items/list；若实时事件已观测到在途工具则补齐该视图
    if in_progress_item is None and live_in_progress_item is not None and status_type == "active":
        in_progress_item = {
            "type": live_in_progress_item.get("type"),
            "elapsed_s": live_in_progress_item.get("elapsed_s"),
            "detail": truncate_text(str(live_in_progress_item.get("detail") or ""), 140),
        }
        live_started_at = live_in_progress_item.get("started_at")
        # 仅用服务端下发的真实 startedAtMs 推进活动时间，避免重放的旧请求误重置静默计时
        if isinstance(live_started_at, (int, float)) and live_started_at > 0:
            last_activity_ts = max(last_activity_ts, float(live_started_at))

    silent_duration_s = (
        max(0.0, now_ts - last_activity_ts) if last_activity_ts > 0 else None
    )
    # 若快照 status 残留 systemError 但最新回合已无错运行中，同时纠正事实态中的 status 避免污染 SQLite
    if (
        status_type == "systemError"
        and latest_turn_status == "inProgress"
        and not latest_turn_error
    ):
        status_type = "active"
    anomalies = detect_anomalies(
        status=status_type,
        active_flags=active_flags,
        latest_turn_status=latest_turn_status,
        latest_turn_error=latest_turn_error,
        consecutive_fails=consecutive_fails,
        silent_duration_s=silent_duration_s,
        in_progress_item=in_progress_item,
        config=config,
        latest_turn_id=latest_turn_id,
        is_high_priority=is_high_priority,
    )

    return {
        "thread_id": thread_id,
        "short_id": thread_id[:8],
        "parent_thread_id": extract_subagent_parent_id(thread_obj),
        "name": thread_obj.get("name"),
        "preview": thread_obj.get("preview"),
        "nickname": thread_obj.get("agentNickname"),
        "source_kind": extract_source_kind(thread_obj),
        "is_loaded": is_loaded,
        "status": status_type,
        "active_flags": active_flags,
        "cwd": cwd_path,
        "cwd_short": short_cwd(cwd_path),
        "git_branch": git_info.get("branch"),
        "active_turn_id": latest_turn_id if latest_turn_status == "inProgress" else None,
        "latest_turn_id": latest_turn_id,
        "latest_turn_status": latest_turn_status,
        "latest_turn_error": latest_turn_error,
        "is_compaction_turn": bool(has_compaction_item and not opening_user_prompt),
        "latest_turn_duration_s": (
            round(turn_duration_s, 1) if turn_duration_s is not None else None
        ),
        "last_activity_at": int(last_activity_ts or now_ts),
        "silent_duration_s": (
            round(silent_duration_s, 1) if silent_duration_s is not None else None
        ),
        "consecutive_fails": consecutive_fails,
        "last_seen_item_id": latest_item_id,
        "in_progress_item": in_progress_item,
        "opening_user_prompt": opening_user_prompt,
        # 转为从旧到新的时间正序，防止小模型把已被后续成功覆盖的早期报错当成当前阻塞
        "recent_agent_msgs_chronological": list(reversed(recent_agent_msgs_desc)),
        "recent_commands_chronological": list(reversed(recent_commands_desc)),
        "recent_files": recent_files,
        "anomalies": anomalies,
    }


def apply_active_subagent_activity(
    facts: dict[str, Any],
    active_sub_facts: list[dict[str, Any]],
    *,
    now_ts: float,
    config: RouterConfig,
    is_high_priority: bool = False,
) -> dict[str, Any]:
    """用活跃子代理的最新产出时间修正父会话有效活跃度，防止等待子代理时误报 silent_hang。

    安全边界：若父会话正卡在人工审批或等待用户输入（waitingOnApproval / waitingOnUserInput），
    直接原样返回，确保活跃子代理绝不会掩盖父会话自身的人工阻塞超时。
    """
    if facts.get("status") != "active" or not active_sub_facts:
        return facts
    active_flags = list(facts.get("active_flags") or [])
    if any(
        flag in ("waitingOnApproval", "waitingOnUserInput")
        for flag in active_flags
    ):
        return facts

    silent_hang_s = (
        config.high_priority_silent_hang_seconds
        if is_high_priority
        else config.silent_hang_seconds
    )
    parent_last_activity = int(facts.get("last_activity_at") or 0)
    freshest_sub_ts = max(
        (int(sub.get("last_activity_at") or 0) for sub in active_sub_facts),
        default=0,
    )
    anomalies = list(facts.get("anomalies") or [])
    sub_note = f"含 {len(active_sub_facts)} 个活跃子代理均无新输出"

    if freshest_sub_ts > parent_last_activity:
        effective_silent_s = max(0.0, now_ts - float(freshest_sub_ts))
        facts["last_activity_at"] = freshest_sub_ts
        facts["silent_duration_s"] = round(effective_silent_s, 1)
        filtered = [a for a in anomalies if a.get("kind") != "silent_hang"]
        if effective_silent_s >= silent_hang_s:
            in_progress_item = facts.get("in_progress_item")
            hang_note = (
                f"进行中操作 {in_progress_item['type']}({in_progress_item['detail'][:60]}) 无新输出"
                if in_progress_item
                else "无进行中工具且无新输出"
            )
            filtered.append(
                {
                    "level": "P1",
                    "kind": "silent_hang",
                    "signature": "silent_hang",
                    "detail": (
                        f"active 状态已静默 {format_duration(effective_silent_s)}"
                        f"（{hang_note}，{sub_note}）"
                    ),
                }
            )
        facts["anomalies"] = filtered
    else:
        for anom in anomalies:
            if anom.get("kind") == "silent_hang":
                detail = str(anom.get("detail") or "")
                if "活跃子代理" not in detail:
                    anom["detail"] = (
                        f"{detail[:-1]}，{sub_note}）"
                        if detail.endswith("）")
                        else f"{detail}（{sub_note}）"
                    )
        facts["anomalies"] = anomalies
    return facts


def select_spine_indices(total_turns: int) -> list[int]:
    """为冷启动建档挑选代表性回合下标（首 2 轮 + 中段均匀里程碑 + 最近 4 轮）。"""
    if total_turns <= 8:
        return list(range(total_turns))
    picked: set[int] = {
        0,
        1,
        total_turns - 4,
        total_turns - 3,
        total_turns - 2,
        total_turns - 1,
    }
    mid_start = 2
    mid_end = total_turns - 4
    if mid_end > mid_start:
        step = max(1, (mid_end - mid_start) // 3)
        for cursor in range(mid_start, mid_end, step):
            picked.add(cursor)
            if len(picked) >= 10:
                break
    return sorted(idx for idx in picked if 0 <= idx < total_turns)


def collect_session_spine(client: Any, thread_id: str) -> dict[str, Any]:
    """冷启动建档时只读采样整个会话的演进时间轴，还原初始大方向与术语背景。"""
    turns = (
        client.request(
            "thread/turns/list",
            {"threadId": thread_id, "limit": 60, "sortDirection": "asc"},
        ).get("data")
        or []
    )
    total_turns = len(turns)
    timeline: list[dict[str, Any]] = []

    for idx in select_spine_indices(total_turns):
        turn = turns[idx]
        turn_id = turn["id"]
        items_asc = (
            client.request(
                "thread/items/list",
                {"threadId": thread_id, "turnId": turn_id, "limit": 2, "sortDirection": "asc"},
            ).get("data")
            or []
        )
        items_desc = (
            client.request(
                "thread/items/list",
                {"threadId": thread_id, "turnId": turn_id, "limit": 6, "sortDirection": "desc"},
            ).get("data")
            or []
        )

        user_intent = ""
        for entry in items_asc:
            item_obj = entry.get("item") or {}
            if item_obj.get("type") == "userMessage":
                user_intent = clean_user_prompt(
                    extract_user_text_from_item(item_obj), 220
                )
                break

        assistant_summary = ""
        for entry in items_desc:
            item_obj = entry.get("item") or {}
            if item_obj.get("type") == "agentMessage" and item_obj.get("text"):
                assistant_summary = truncate_text(item_obj.get("text"), 260)
                break

        timeline.append(
            {
                "turn_no": f"T{idx + 1}/{total_turns}",
                "status": turn.get("status"),
                "user": user_intent,
                "assistant": assistant_summary,
            }
        )

    return {"total_turns": total_turns, "sampled_timeline": timeline}
