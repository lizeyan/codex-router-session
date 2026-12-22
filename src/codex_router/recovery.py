"""可恢复报错自动分级与两阶段自动继续状态机（v1.4）。

核心边界：
1. 错误四级分类：
   - Tier 1（瞬时网络/SSE/5xx/429）：退避 5~10s 后直接发防重复续跑 prompt（turn/start）。
   - Tier 2（上游 Ark/Magpie 敏感词误拦截 InputTextSensitiveContentDetected）：
     第 1 次直接继续保留上下文，第 2 次先 thread/compact/start 清洗敏感片段再继续。
   - Tier 3（contextWindowExceeded / 加密上下文校验失败 / 远程压缩异常）：
     先异步执行 thread/compact/start，待压缩回合完成后再发 turn/start 继续。
   - Tier 4（鉴权、额度、模型不存在、沙箱策略、未知错误）：绝不自动重试，立即升级 P0。
2. 严格上限与重置：按 (thread_id, error_class) 持久化计数，同类错误最多自动尝试 2 次；
   第 3 次失败立即停止并推送写明“已自动尝试 2 次仍失败”的 P0；
   会话后续完整跑通一轮或用户手动开启新一轮时自动清零。
3. 防误操作护栏：仅针对 Daemon 启动后新观测到的失败回合触发，绝不冷启动重试历史失败会话；
   执行前实时重读 thread/read + latest turn，发现用户已接管（active 或 turn 变化）立即放弃；
   严禁触碰 Router 会话自身、subAgent、exec 或 ephemeral 线程。
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Optional

from codex_router.app_server import RpcError
from codex_router.config import RouterConfig
from codex_router.extractor import truncate_text
from codex_router.store import RouterStore

LOGGER = logging.getLogger(__name__)

AUTO_RECOVERY_CONTINUE_PROMPT = (
    "上一轮因上游瞬时错误中断，请从中断处继续完成原任务；"
    "先核对现场状态，不要重复执行已完成的代码提交、推送或线上发布等不可逆操作。"
)

# Tier 4：明确的配额、鉴权、策略与不可恢复错误码，严禁自动重试
NON_RECOVERABLE_ERROR_CODES: frozenset[str] = frozenset(
    {
        "usageLimitExceeded",
        "apiKeySpendLimitExceeded",
        "projectSpendLimitExceeded",
        "organizationSpendLimitExceeded",
        "sessionBudgetExceeded",
        "unauthorized",
        "modelNotFound",
        "sandboxError",
        "cyberPolicy",
        "bioPolicy",
        "misalignmentPolicyViolation",
        "inferenceHookDenied",
        "tooManyDenials",
    }
)

# Tier 1：上游瞬时流中断/连接抖动/过载/限流错误码
TRANSIENT_DIRECT_ERROR_CODES: frozenset[str] = frozenset(
    {
        "responseStreamDisconnected",
        "responseStreamConnectionFailed",
        "internalServerError",
        "serverOverloaded",
        "responseTooManyFailedAttempts",
        "rateLimitExceeded",
    }
)

ACTION_LABELS_ZH: dict[str, str] = {
    "direct_continue": "直接继续",
    "compact_then_continue": "压缩上下文后继续",
}


def _unwrap_nested_error_message(raw_message: str) -> str:
    """尝试剥离上游网关嵌套在 JSON 字符串中的 error.message，提取人类可读报错原因。"""
    text = raw_message.strip()
    if not text:
        return ""
    for _ in range(2):
        if text.startswith("{") and text.endswith("}"):
            try:
                parsed = json.loads(text)
            except Exception:
                break
            if isinstance(parsed, dict):
                err_obj = parsed.get("error")
                if isinstance(err_obj, dict) and err_obj.get("message"):
                    text = str(err_obj["message"]).strip()
                    continue
                if parsed.get("message"):
                    text = str(parsed["message"]).strip()
                    continue
        break
    return text


def _extract_error_fields(
    latest_turn_error: Any,
    *,
    status: str = "",
    latest_turn_status: Optional[str] = None,
) -> dict[str, Any]:
    """从 app-server 的 turn.error 结构中统一提取错误码、HTTP 状态码与可读摘要。"""
    codex_error_info = ""
    http_status_code: Optional[int] = None
    raw_chunks: list[str] = []
    readable_msg = ""

    if isinstance(latest_turn_error, dict):
        raw_info = latest_turn_error.get("codexErrorInfo")
        if isinstance(raw_info, dict) and raw_info:
            first_key = str(next(iter(raw_info.keys())))
            codex_error_info = first_key
            inner = raw_info.get(first_key)
            if isinstance(inner, dict):
                code_val = inner.get("httpStatusCode") or inner.get("statusCode")
                if isinstance(code_val, int):
                    http_status_code = code_val
                raw_chunks.append(json.dumps(inner, ensure_ascii=False))
            elif inner:
                raw_chunks.append(str(inner))
        elif isinstance(raw_info, str) and raw_info.strip():
            codex_error_info = raw_info.strip()

        if not codex_error_info and isinstance(latest_turn_error.get("code"), str):
            codex_error_info = str(latest_turn_error["code"]).strip()

        if isinstance(latest_turn_error.get("httpStatusCode"), int):
            http_status_code = int(latest_turn_error["httpStatusCode"])

        msg_field = latest_turn_error.get("message")
        if msg_field:
            msg_str = str(msg_field)
            raw_chunks.append(msg_str)
            readable_msg = _unwrap_nested_error_message(msg_str)

        details_field = latest_turn_error.get("additionalDetails")
        if details_field:
            details_str = (
                json.dumps(details_field, ensure_ascii=False)
                if isinstance(details_field, (dict, list))
                else str(details_field)
            )
            raw_chunks.append(details_str)
            if not readable_msg:
                readable_msg = _unwrap_nested_error_message(details_str)
    elif latest_turn_error is not None:
        text = str(latest_turn_error)
        raw_chunks.append(text)
        readable_msg = _unwrap_nested_error_message(text)

    combined_raw = " ".join(raw_chunks)
    if http_status_code is None and combined_raw:
        match = re.search(
            r"\b(?:http|status)(?:\s+code)?[\s:=]+([45]\d{2})\b",
            combined_raw,
            flags=re.I,
        )
        if match:
            http_status_code = int(match.group(1))

    summary = truncate_text(
        readable_msg
        or codex_error_info
        or f"status={status}, turnStatus={latest_turn_status}",
        120,
    )
    return {
        "codex_error_info": codex_error_info,
        "http_status_code": http_status_code,
        "combined_lower": f"{codex_error_info} {combined_raw} {readable_msg}".lower(),
        "summary": summary,
    }


def classify_turn_error(
    latest_turn_error: Any,
    *,
    status: str = "",
    latest_turn_status: Optional[str] = None,
) -> dict[str, Any]:
    """将回合硬异常归类到 4 级恢复策略，确保只对明确可恢复报错尝试自动继续。"""
    parsed = _extract_error_fields(
        latest_turn_error, status=status, latest_turn_status=latest_turn_status
    )
    err_code = parsed["codex_error_info"]
    http_code = parsed["http_status_code"]
    lower = parsed["combined_lower"]
    summary = parsed["summary"]

    # 1. 优先拦截明确不可恢复错误（Tier 4），避免配额/鉴权报错误命中瞬时模式
    if err_code in NON_RECOVERABLE_ERROR_CODES:
        return {
            "tier": "tier4_non_recoverable",
            "recoverable": False,
            "error_class": err_code,
            "summary": summary,
        }
    if any(
        marker in lower
        for marker in (
            "usage limit exceeded",
            "insufficient_quota",
            "invalid_api_key",
            "invalid api key",
            "spend limit",
            "model_not_found",
            "model not found",
            "unauthorized",
        )
    ):
        return {
            "tier": "tier4_non_recoverable",
            "recoverable": False,
            "error_class": err_code or "auth_or_quota_error",
            "summary": summary,
        }

    # 2. Tier 2：Ark/Magpie 安全审核敏感词误拦截（先直接继续，二次再压缩清洗后继续）
    if (
        "inputtextsensitivecontentdetected" in lower
        or "input text may contain sensitive information" in lower
    ):
        return {
            "tier": "tier2_sensitive",
            "recoverable": True,
            "error_class": "sensitive_content",
            "summary": summary,
        }

    # 3. Tier 3：上下文超限、加密状态校验失败或远程压缩任务异常 -> 压缩后继续
    if err_code == "contextWindowExceeded" or any(
        marker in lower
        for marker in (
            "context length exceeded",
            "context_length_exceeded",
            "maximum context length",
        )
    ):
        return {
            "tier": "tier3_compact",
            "recoverable": True,
            "error_class": "context_window_exceeded",
            "summary": summary,
        }
    if "encrypted content" in lower and "could not be verified" in lower:
        return {
            "tier": "tier3_compact",
            "recoverable": True,
            "error_class": "encrypted_content_unverified",
            "summary": summary,
        }
    if "error running remote compact task" in lower:
        return {
            "tier": "tier3_compact",
            "recoverable": True,
            "error_class": "remote_compact_failed",
            "summary": summary,
        }

    # 4. Tier 1：瞬时流中断 / 网络抖动 / 上游 5xx / 429 限流 -> 退避后直接继续
    if err_code in TRANSIENT_DIRECT_ERROR_CODES:
        return {
            "tier": "tier1_direct",
            "recoverable": True,
            "error_class": err_code,
            "summary": summary,
        }
    if err_code == "httpConnectionFailed":
        if http_code is None or http_code in (408, 429) or (500 <= http_code <= 599):
            return {
                "tier": "tier1_direct",
                "recoverable": True,
                "error_class": f"http_{http_code}" if http_code else "httpConnectionFailed",
                "summary": summary,
            }
        return {
            "tier": "tier4_non_recoverable",
            "recoverable": False,
            "error_class": f"http_{http_code}",
            "summary": summary,
        }

    if any(
        marker in lower
        for marker in (
            "stream disconnected before completion",
            "idle timeout waiting for sse",
            "connection reset by peer",
            "broken pipe",
            "bad gateway",
            "gateway timeout",
            "service unavailable",
            "server overloaded",
            "too many requests",
            "rate limit",
        )
    ) or (http_code is not None and (http_code in (408, 429) or 500 <= http_code <= 599)):
        if "rate limit" in lower or "too many requests" in lower or http_code == 429:
            err_cls = "rate_limit"
        elif "stream disconnected" in lower or "waiting for sse" in lower:
            err_cls = "transient_stream"
        elif http_code is not None and 500 <= http_code <= 599:
            err_cls = f"transient_http_{http_code}"
        else:
            err_cls = "transient_network"
        return {
            "tier": "tier1_direct",
            "recoverable": True,
            "error_class": err_cls,
            "summary": summary,
        }

    # 5. 未识别错误默认保守归为 Tier 4，宁可及时通知用户也不盲目重试
    return {
        "tier": "tier4_non_recoverable",
        "recoverable": False,
        "error_class": err_code or "unknown_error",
        "summary": summary,
    }


def plan_recovery_action(
    classification: dict[str, Any],
    prior_attempts: int,
    max_attempts: int,
) -> Optional[str]:
    """结合错误层级与同类已尝试次数决定下一步自动恢复动作；超限或不可恢复时返回 None。"""
    if not classification.get("recoverable") or prior_attempts >= max_attempts:
        return None
    tier = classification.get("tier")
    if tier == "tier1_direct":
        return "direct_continue"
    if tier == "tier2_sensitive":
        # 敏感词误拦截阶梯恢复：第 1 次保上下文直接继续，第 2 次压缩去敏后再继续
        return "direct_continue" if prior_attempts == 0 else "compact_then_continue"
    if tier == "tier3_compact":
        return "compact_then_continue"
    return None


def _format_actions_summary(history: list[dict[str, Any]], error_class: str) -> str:
    """把当前连续恢复周期内执行过的动作列表格式化为简洁中文轨迹（跳过早先已重置的旧历史）。"""
    reset_events = {
        "recovered",
        "reset_clean",
        "reset_user_turn",
        "aborted_user_intervened",
        "aborted_already_active",
        "aborted_turn_changed",
        "non_recoverable_stop",
    }
    start_idx = 0
    for idx, entry in enumerate(history):
        if entry.get("event") in reset_events:
            start_idx = idx + 1

    actions: list[str] = []
    for entry in history[start_idx:]:
        if entry.get("error_class") != error_class:
            continue
        action_name = entry.get("action")
        if action_name in ACTION_LABELS_ZH and entry.get("event") in (
            "dispatched_continue",
            "dispatched_compact",
            "rpc_failed",
        ):
            actions.append(ACTION_LABELS_ZH[str(action_name)])
    if not actions:
        return "自动继续"
    if len(actions) >= 2 and len(set(actions)) == 1:
        return f"{actions[0]} ×{len(actions)}"
    return " → ".join(actions)


def _is_auto_recovery_prompt(opening_prompt: str) -> bool:
    """判断回合首条用户消息是否由本自动恢复机制发出，用于区分用户手工介入。"""
    if not opening_prompt:
        return False
    return opening_prompt.startswith("上一轮因上游瞬时错误中断，请从中断处继续完成原任务")


class AutoRecoveryManager:
    """负责顶层受管会话可恢复报错的退避调度、两阶段压缩续跑与 2 次上限熔断。"""

    def __init__(
        self,
        client: Any,
        store: RouterStore,
        config: RouterConfig,
    ) -> None:
        self._client = client
        self._store = store
        self._config = config
        # 冷启动首轮扫描时记录已有失败回合，防止 Daemon 启动后误重试历史陈旧失败会话
        self._baseline_failed_turns: set[tuple[str, str]] = set()

    def _live_precheck(
        self,
        thread_id: str,
        *,
        expected_turn_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """在发起 compact/turn/start 前实时复核目标线程，若用户已手动接管则立刻放弃。"""
        read_resp = self._client.request(
            "thread/read",
            {"threadId": thread_id, "includeTurns": False},
            timeout=10.0,
        )
        thread_obj = (read_resp or {}).get("thread") or {}
        live_status = str((thread_obj.get("status") or {}).get("type") or "unknown")
        turns = (
            self._client.request(
                "thread/turns/list",
                {"threadId": thread_id, "limit": 1, "sortDirection": "desc"},
                timeout=10.0,
            ).get("data")
            or []
        )
        latest = turns[0] if turns else {}
        live_turn_id = latest.get("id")
        live_turn_status = latest.get("status")

        if live_status == "active" or live_turn_status == "inProgress":
            return {
                "ok": False,
                "reason": "already_active",
                "live_status": live_status,
                "live_turn_id": live_turn_id,
            }
        if expected_turn_id and live_turn_id and str(live_turn_id) != expected_turn_id:
            return {
                "ok": False,
                "reason": "turn_changed",
                "live_status": live_status,
                "live_turn_id": live_turn_id,
            }
        return {
            "ok": True,
            "reason": "ready",
            "live_status": live_status,
            "live_turn_id": live_turn_id,
        }

    def _ensure_loaded_for_write(self, thread_id: str, live_status: str) -> None:
        """仅在实际执行自动恢复写入前，按需对 notLoaded 目标线程执行轻量 resume。"""
        if live_status == "notLoaded":
            self._client.request(
                "thread/resume",
                {"threadId": thread_id, "excludeTurns": True},
                timeout=15.0,
            )

    def _send_continue_turn(self, thread_id: str) -> str:
        """向目标会话发送防重复副作用续跑指令，返回新回合 ID。"""
        resp = self._client.request(
            "turn/start",
            {
                "threadId": thread_id,
                "input": [
                    {
                        "type": "text",
                        "text": AUTO_RECOVERY_CONTINUE_PROMPT,
                        "text_elements": [],
                    }
                ],
            },
            timeout=20.0,
        )
        return str((resp or {}).get("turn", {}).get("id") or "")

    def _build_exhausted_detail(
        self,
        *,
        attempts: int,
        error_class: str,
        error_summary: str,
        history: list[dict[str, Any]],
        extra_note: str = "",
    ) -> str:
        """生成达到上限或恢复失败时写入 P0 告警的明确中文说明。"""
        actions_str = _format_actions_summary(history, error_class)
        note_suffix = f"；{extra_note}" if extra_note else ""
        return (
            f"已自动尝试 {attempts} 次仍失败（动作：{actions_str}{note_suffix}）"
            f"| 原因：{error_summary}"
        )

    def evaluate_thread(
        self,
        facts: dict[str, Any],
        *,
        now_ts: float,
        router_thread_id: Optional[str],
        baseline_scan: bool,
    ) -> dict[str, Any]:
        """在单轮对账中推进指定顶层会话的自动恢复状态机，返回是否抑制 P0/里程碑及改写文案。"""
        noop = {
            "suppress_hard_error_p0": False,
            "suppress_milestone": False,
            "p0_override_detail": None,
            "synthetic_p0_detail": None,
            "action_taken": None,
        }
        thread_id = str(facts["thread_id"])
        if (
            (router_thread_id and thread_id == router_thread_id)
            or facts.get("parent_thread_id")
            or facts.get("source_kind") in ("subAgent", "exec")
        ):
            return noop

        status = str(facts.get("status") or "unknown")
        latest_turn_id = facts.get("latest_turn_id")
        latest_turn_status = facts.get("latest_turn_status")
        latest_turn_error = facts.get("latest_turn_error")
        is_compaction_turn = bool(facts.get("is_compaction_turn"))
        opening_prompt = str(facts.get("opening_user_prompt") or "")
        has_hard_error = any(
            anom.get("kind") == "hard_error" for anom in (facts.get("anomalies") or [])
        )
        rec = self._store.get_recovery_state(thread_id)
        now_int = int(now_ts)
        max_attempts = max(1, int(self._config.auto_recovery_max_attempts))

        # 0. 冷启动首轮扫描：把尚未进入恢复流程的历史失败回合记入基线，绝不自动重试旧失败
        if baseline_scan:
            if has_hard_error and latest_turn_id:
                in_flight = rec is not None and rec["phase"] in (
                    "backoff",
                    "awaiting_compact",
                    "awaiting_continue",
                )
                if not in_flight:
                    self._baseline_failed_turns.add((thread_id, str(latest_turn_id)))
                    return noop
            elif not has_hard_error and rec is None:
                return noop

        # 1. 正在等待异步 thread/compact/start 完成的两阶段状态推进
        if rec is not None and rec["phase"] == "awaiting_compact":
            return self._advance_awaiting_compact(
                thread_id=thread_id,
                rec=rec,
                status=status,
                latest_turn_id=latest_turn_id,
                latest_turn_status=latest_turn_status,
                latest_turn_error=latest_turn_error,
                is_compaction_turn=is_compaction_turn,
                opening_prompt=opening_prompt,
                has_hard_error=has_hard_error,
                now_ts=now_ts,
                max_attempts=max_attempts,
            )

        # 2. 无硬异常时的恢复完成收敛与计数器重置（Q2 方案 A）
        if not has_hard_error:
            if rec is None:
                return noop
            history = list(rec["history"])
            is_user_new_turn = bool(
                latest_turn_id
                and latest_turn_id != rec["last_failed_turn_id"]
                and latest_turn_id != rec["last_recovery_turn_id"]
                and not is_compaction_turn
                and not _is_auto_recovery_prompt(opening_prompt)
            )
            if rec["phase"] == "awaiting_continue":
                if status == "active" or latest_turn_status == "inProgress":
                    if is_user_new_turn:
                        history.append(
                            {
                                "ts": now_int,
                                "event": "reset_user_turn",
                                "turn_id": latest_turn_id,
                                "error_class": rec["error_class"],
                            }
                        )
                        self._store.upsert_recovery_state(
                            thread_id,
                            error_class=rec["error_class"],
                            attempts=0,
                            chain_attempts=0,
                            phase="idle",
                            last_failed_turn_id=None,
                            last_recovery_turn_id=None,
                            last_action=rec["last_action"],
                            phase_started_at=now_int,
                            next_retry_at=None,
                            last_error_summary=None,
                            history=history,
                        )
                        return {**noop, "action_taken": "reset_user_turn"}
                    return noop
                if latest_turn_status == "completed" and not is_compaction_turn:
                    # 自动续跑回合成功完成：静默清零计数，交由常规 P2 里程碑通知用户
                    history.append(
                        {
                            "ts": now_int,
                            "event": "recovered",
                            "turn_id": latest_turn_id,
                            "error_class": rec["error_class"],
                            "attempts_used": rec["attempts"],
                        }
                    )
                    self._store.upsert_recovery_state(
                        thread_id,
                        error_class=rec["error_class"],
                        attempts=0,
                        chain_attempts=0,
                        phase="idle",
                        last_failed_turn_id=None,
                        last_recovery_turn_id=None,
                        last_action=rec["last_action"],
                        phase_started_at=now_int,
                        next_retry_at=None,
                        last_error_summary=None,
                        history=history,
                    )
                    return {**noop, "action_taken": "recovered"}
                return noop

            if rec["attempts"] > 0 or rec["phase"] != "idle":
                clean_completed = (
                    latest_turn_status == "completed" and not is_compaction_turn
                )
                if clean_completed or is_user_new_turn:
                    event_name = "reset_user_turn" if is_user_new_turn else "reset_clean"
                    history.append(
                        {
                            "ts": now_int,
                            "event": event_name,
                            "turn_id": latest_turn_id,
                            "error_class": rec["error_class"],
                        }
                    )
                    self._store.upsert_recovery_state(
                        thread_id,
                        error_class=rec["error_class"],
                        attempts=0,
                        chain_attempts=0,
                        phase="idle",
                        last_failed_turn_id=None,
                        last_recovery_turn_id=None,
                        last_action=rec["last_action"],
                        phase_started_at=now_int,
                        next_retry_at=None,
                        last_error_summary=None,
                        history=history,
                    )
                    return {**noop, "action_taken": event_name}
            return noop

        # 3. 观测到硬异常：先校验是否属于冷启动忽略的历史失败回合
        if latest_turn_id and (thread_id, str(latest_turn_id)) in self._baseline_failed_turns:
            return noop
        if (
            rec is None
            and latest_turn_id
            and self._store.has_hard_error_event_for_turn(thread_id, str(latest_turn_id))
        ):
            self._baseline_failed_turns.add((thread_id, str(latest_turn_id)))
            return noop

        # 若该失败回合已在本轮之前熔断，沿用已耗尽说明（由事件永久去重防重复推）
        if (
            rec is not None
            and rec["phase"] == "exhausted"
            and latest_turn_id
            and rec["last_failed_turn_id"] == latest_turn_id
        ):
            return {
                "suppress_hard_error_p0": False,
                "suppress_milestone": False,
                "p0_override_detail": self._build_exhausted_detail(
                    attempts=rec["attempts"],
                    error_class=rec["error_class"],
                    error_summary=rec["last_error_summary"] or "上游报错",
                    history=rec["history"],
                ),
                "synthetic_p0_detail": None,
                "action_taken": "already_exhausted",
            }

        # 刚发出续跑 turn/start 后若 app-server 尚未刷新出新回合，短暂容忍 15s 避免重复重试旧失败回合
        if (
            rec is not None
            and rec["phase"] == "awaiting_continue"
            and latest_turn_id
            and rec["last_failed_turn_id"] == latest_turn_id
            and (now_ts - float(rec["phase_started_at"])) < 15.0
        ):
            return {
                "suppress_hard_error_p0": True,
                "suppress_milestone": False,
                "p0_override_detail": None,
                "synthetic_p0_detail": None,
                "action_taken": "waiting_continue_start",
            }

        return self._handle_failure(
            thread_id=thread_id,
            rec=rec,
            status=status,
            latest_turn_id=latest_turn_id,
            latest_turn_status=latest_turn_status,
            latest_turn_error=latest_turn_error,
            is_compaction_turn=is_compaction_turn,
            opening_prompt=opening_prompt,
            now_ts=now_ts,
            max_attempts=max_attempts,
        )

    def _advance_awaiting_compact(
        self,
        *,
        thread_id: str,
        rec: dict[str, Any],
        status: str,
        latest_turn_id: Optional[str],
        latest_turn_status: Optional[str],
        latest_turn_error: Any,
        is_compaction_turn: bool,
        opening_prompt: str,
        has_hard_error: bool,
        now_ts: float,
        max_attempts: int,
    ) -> dict[str, Any]:
        """推进已发送 thread/compact/start 的会话：压缩完成后自动发起防重复续跑 turn/start。"""
        now_int = int(now_ts)
        history = list(rec["history"])
        failed_turn_id = rec["last_failed_turn_id"]

        # 压缩仍在执行中
        if status == "active" or latest_turn_status == "inProgress":
            elapsed = now_ts - float(rec["phase_started_at"])
            if elapsed < self._config.auto_recovery_compact_timeout_seconds:
                return {
                    "suppress_hard_error_p0": True,
                    "suppress_milestone": True,
                    "p0_override_detail": None,
                    "action_taken": "waiting_compact",
                }
            history.append(
                {
                    "ts": now_int,
                    "event": "compact_timeout",
                    "error_class": rec["error_class"],
                }
            )
            # 压缩超时时原回合已不在 hard_error 状态，必须标记熔断并发出合成 P0，防止静默挂死
            self._store.upsert_recovery_state(
                thread_id,
                error_class=rec["error_class"],
                attempts=rec["attempts"],
                chain_attempts=rec["chain_attempts"],
                phase="exhausted",
                last_failed_turn_id=latest_turn_id or failed_turn_id,
                last_recovery_turn_id=rec["last_recovery_turn_id"],
                last_action=rec["last_action"],
                phase_started_at=now_int,
                next_retry_at=None,
                last_error_summary=rec["last_error_summary"],
                history=history,
            )
            detail = self._build_exhausted_detail(
                attempts=rec["attempts"],
                error_class=rec["error_class"],
                error_summary=rec["last_error_summary"] or "压缩超时",
                history=history,
                extra_note="压缩上下文超时",
            )
            return {
                "suppress_hard_error_p0": False,
                "suppress_milestone": False,
                "p0_override_detail": detail,
                "synthetic_p0_detail": detail,
                "action_taken": "compact_timeout",
            }

        # 压缩回合本身报错失败 -> 走统一失败分支判断剩余配额或立即熔断 P0
        if has_hard_error and latest_turn_id and latest_turn_id != failed_turn_id:
            return self._handle_failure(
                thread_id=thread_id,
                rec=rec,
                status=status,
                latest_turn_id=latest_turn_id,
                latest_turn_status=latest_turn_status,
                latest_turn_error=latest_turn_error,
                is_compaction_turn=is_compaction_turn,
                opening_prompt=opening_prompt,
                now_ts=now_ts,
                max_attempts=max_attempts,
                from_compact_failure=True,
            )

        # 压缩期间用户自行发送了新消息 -> 放弃自动续跑并清零计数
        if (
            latest_turn_id
            and latest_turn_id != failed_turn_id
            and opening_prompt
            and not _is_auto_recovery_prompt(opening_prompt)
        ):
            history.append(
                {
                    "ts": now_int,
                    "event": "aborted_user_intervened",
                    "turn_id": latest_turn_id,
                    "error_class": rec["error_class"],
                }
            )
            self._store.upsert_recovery_state(
                thread_id,
                error_class=rec["error_class"],
                attempts=0,
                chain_attempts=0,
                phase="idle",
                last_failed_turn_id=None,
                last_recovery_turn_id=None,
                last_action=rec["last_action"],
                phase_started_at=now_int,
                next_retry_at=None,
                last_error_summary=None,
                history=history,
            )
            return {
                "suppress_hard_error_p0": False,
                "suppress_milestone": False,
                "p0_override_detail": None,
                "action_taken": "aborted_user_intervened",
            }

        # 压缩回合已正常完成（无 userMessage 或含 contextCompaction item）-> 发起第二阶段 turn/start
        if (
            latest_turn_id
            and latest_turn_id != failed_turn_id
            and latest_turn_status == "completed"
            and (is_compaction_turn or not opening_prompt)
        ):
            try:
                check = self._live_precheck(thread_id, expected_turn_id=latest_turn_id)
            except Exception as exc:
                LOGGER.warning("压缩后自动继续实时预检失败: thread=%s err=%s", thread_id, exc)
                check = {"ok": False, "reason": "precheck_error"}

            if not check["ok"]:
                history.append(
                    {
                        "ts": now_int,
                        "event": f"aborted_{check['reason']}",
                        "error_class": rec["error_class"],
                    }
                )
                reset_counts = check["reason"] in ("already_active", "turn_changed")
                self._store.upsert_recovery_state(
                    thread_id,
                    error_class=rec["error_class"],
                    attempts=0 if reset_counts else rec["attempts"],
                    chain_attempts=0 if reset_counts else rec["chain_attempts"],
                    phase="idle",
                    last_failed_turn_id=None if reset_counts else failed_turn_id,
                    last_recovery_turn_id=None,
                    last_action=rec["last_action"],
                    phase_started_at=now_int,
                    next_retry_at=None,
                    last_error_summary=None if reset_counts else rec["last_error_summary"],
                    history=history,
                )
                return {
                    "suppress_hard_error_p0": True,
                    "suppress_milestone": True,
                    "p0_override_detail": None,
                    "action_taken": f"aborted_{check['reason']}",
                }

            try:
                self._ensure_loaded_for_write(thread_id, str(check["live_status"]))
                continue_turn_id = self._send_continue_turn(thread_id)
            except Exception as exc:
                LOGGER.warning("压缩后发起自动继续 turn/start 失败: thread=%s err=%s", thread_id, exc)
                history.append(
                    {
                        "ts": now_int,
                        "event": "rpc_failed",
                        "action": "compact_then_continue",
                        "error_class": rec["error_class"],
                        "error": truncate_text(str(exc), 100),
                    }
                )
                self._store.record_dispatch_audit(
                    target_thread_id=thread_id,
                    strategy="auto_recover_compact_continue",
                    confirmation_mode="auto_recovery",
                    status="failed",
                    detail={"error_class": rec["error_class"], "error": str(exc)},
                )
                # 压缩回合已正常结束且无 hard_error，若第二阶段 turn/start 失败必须产出合成 P0 告知用户
                self._store.upsert_recovery_state(
                    thread_id,
                    error_class=rec["error_class"],
                    attempts=rec["attempts"],
                    chain_attempts=rec["chain_attempts"],
                    phase="exhausted",
                    last_failed_turn_id=latest_turn_id or failed_turn_id,
                    last_recovery_turn_id=None,
                    last_action="compact_then_continue",
                    phase_started_at=now_int,
                    next_retry_at=None,
                    last_error_summary=rec["last_error_summary"],
                    history=history,
                )
                detail = self._build_exhausted_detail(
                    attempts=rec["attempts"],
                    error_class=rec["error_class"],
                    error_summary=rec["last_error_summary"] or str(exc),
                    history=history,
                    extra_note="续跑请求失败",
                )
                return {
                    "suppress_hard_error_p0": False,
                    "suppress_milestone": True,
                    "p0_override_detail": detail,
                    "synthetic_p0_detail": detail,
                    "action_taken": "compact_continue_rpc_failed",
                }

            self._store.record_dispatch_audit(
                target_thread_id=thread_id,
                strategy="auto_recover_compact_continue",
                confirmation_mode="auto_recovery",
                result_thread_id=thread_id,
                result_turn_id=continue_turn_id or None,
                status="dispatched",
                detail={
                    "error_class": rec["error_class"],
                    "attempt": rec["attempts"],
                    "compact_turn_id": latest_turn_id,
                },
            )
            history.append(
                {
                    "ts": now_int,
                    "event": "compact_continue_sent",
                    "action": "compact_then_continue",
                    "error_class": rec["error_class"],
                    "attempt": rec["attempts"],
                    "turn_id": continue_turn_id,
                }
            )
            self._store.upsert_recovery_state(
                thread_id,
                error_class=rec["error_class"],
                attempts=rec["attempts"],
                chain_attempts=rec["chain_attempts"],
                phase="awaiting_continue",
                last_failed_turn_id=failed_turn_id,
                last_recovery_turn_id=continue_turn_id or None,
                last_action="compact_then_continue",
                phase_started_at=now_int,
                next_retry_at=None,
                last_error_summary=rec["last_error_summary"],
                history=history,
            )
            LOGGER.info(
                "会话 %s 压缩完成，已自动发起第 %d 次续跑（turn=%s）",
                thread_id[:8],
                rec["attempts"],
                continue_turn_id[:8] if continue_turn_id else "-",
            )
            return {
                "suppress_hard_error_p0": True,
                "suppress_milestone": True,
                "p0_override_detail": None,
                "action_taken": "compact_continue_sent",
            }

        # 压缩刚提交尚未切到新 turn 时短暂容忍 15s；超出则视为未启动并交回告警
        if now_ts - float(rec["phase_started_at"]) < 15.0:
            return {
                "suppress_hard_error_p0": True,
                "suppress_milestone": True,
                "p0_override_detail": None,
                "action_taken": "waiting_compact_start",
            }

        exhausted = rec["attempts"] >= max_attempts
        self._store.upsert_recovery_state(
            thread_id,
            error_class=rec["error_class"],
            attempts=rec["attempts"],
            chain_attempts=rec["chain_attempts"],
            phase="exhausted" if exhausted else "idle",
            last_failed_turn_id=failed_turn_id,
            last_recovery_turn_id=None,
            last_action=rec["last_action"],
            phase_started_at=now_int,
            next_retry_at=None,
            last_error_summary=rec["last_error_summary"],
            history=history,
        )
        return {
            "suppress_hard_error_p0": False,
            "suppress_milestone": False,
            "p0_override_detail": self._build_exhausted_detail(
                attempts=rec["attempts"],
                error_class=rec["error_class"],
                error_summary=rec["last_error_summary"] or "压缩未启动",
                history=history,
                extra_note="压缩任务未启动",
            ),
            "action_taken": "compact_not_started",
        }

    def _handle_failure(
        self,
        *,
        thread_id: str,
        rec: Optional[dict[str, Any]],
        status: str,
        latest_turn_id: Optional[str],
        latest_turn_status: Optional[str],
        latest_turn_error: Any,
        is_compaction_turn: bool,
        opening_prompt: str,
        now_ts: float,
        max_attempts: int,
        from_compact_failure: bool = False,
    ) -> dict[str, Any]:
        """处理新观测到或退避到期的硬异常：分类 -> 检查上限 -> 退避或执行恢复。"""
        now_int = int(now_ts)
        history = list(rec["history"]) if rec else []

        # 若用户手动发起了新一轮对话后失败，按 Q2 方案 A 重置连续自动重试次数
        user_started_new_failed_turn = bool(
            rec is not None
            and not from_compact_failure
            and latest_turn_id
            and latest_turn_id != rec["last_failed_turn_id"]
            and latest_turn_id != rec["last_recovery_turn_id"]
            and not is_compaction_turn
            and not _is_auto_recovery_prompt(opening_prompt)
        )

        classification = classify_turn_error(
            latest_turn_error,
            status=status,
            latest_turn_status=latest_turn_status,
        )
        err_class = str(classification["error_class"])
        err_summary = str(classification["summary"])

        # Tier 4 不可恢复错误：绝不自动重试，立即升级 P0
        if not classification["recoverable"]:
            if rec is not None and rec["phase"] != "idle":
                history.append(
                    {
                        "ts": now_int,
                        "event": "non_recoverable_stop",
                        "error_class": err_class,
                        "summary": err_summary,
                    }
                )
                self._store.upsert_recovery_state(
                    thread_id,
                    error_class=err_class,
                    attempts=0,
                    chain_attempts=0,
                    phase="idle",
                    last_failed_turn_id=latest_turn_id,
                    last_recovery_turn_id=None,
                    last_action=rec["last_action"],
                    phase_started_at=now_int,
                    next_retry_at=None,
                    last_error_summary=err_summary,
                    history=history,
                )
            return {
                "suppress_hard_error_p0": False,
                "suppress_milestone": False,
                "p0_override_detail": None,
                "action_taken": "non_recoverable",
            }

        # 压缩回合自身失败时沿用原错误类计数，避免压缩失败换一个 error_class 绕过 2 次上限
        effective_error_class = (
            rec["error_class"] if (from_compact_failure and rec is not None) else err_class
        )
        if rec is None or user_started_new_failed_turn:
            prior_attempts = 0
            chain_attempts = 0
        else:
            prior_attempts = (
                int(rec["attempts"])
                if rec["error_class"] == effective_error_class
                else 0
            )
            chain_attempts = int(rec["chain_attempts"])

        # 退避倒计时中的同一失败回合：未到期继续静默等待，到期后直接往下执行恢复动作
        in_backoff_for_this_turn = bool(
            rec is not None
            and not user_started_new_failed_turn
            and rec["phase"] == "backoff"
            and latest_turn_id
            and rec["last_failed_turn_id"] == latest_turn_id
        )
        if in_backoff_for_this_turn:
            next_retry_at = rec["next_retry_at"] if rec else None
            if next_retry_at is not None and now_ts < float(next_retry_at):
                return {
                    "suppress_hard_error_p0": True,
                    "suppress_milestone": False,
                    "p0_override_detail": None,
                    "action_taken": "waiting_backoff",
                }

        # 防止不同错误类交替出现造成无限链式重试，链式总上限设为 2 * max_attempts
        max_chain_attempts = max_attempts * 2
        planned_action = plan_recovery_action(
            classification, prior_attempts, max_attempts
        )
        if planned_action is None or chain_attempts >= max_chain_attempts:
            history.append(
                {
                    "ts": now_int,
                    "event": "exhausted",
                    "error_class": effective_error_class,
                    "attempts": prior_attempts,
                    "turn_id": latest_turn_id,
                    "summary": err_summary,
                }
            )
            self._store.upsert_recovery_state(
                thread_id,
                error_class=effective_error_class,
                attempts=prior_attempts,
                chain_attempts=chain_attempts,
                phase="exhausted",
                last_failed_turn_id=latest_turn_id,
                last_recovery_turn_id=rec["last_recovery_turn_id"] if rec else None,
                last_action=rec["last_action"] if rec else None,
                phase_started_at=now_int,
                next_retry_at=None,
                last_error_summary=err_summary,
                history=history,
            )
            detail = self._build_exhausted_detail(
                attempts=prior_attempts,
                error_class=effective_error_class,
                error_summary=err_summary,
                history=history,
            )
            LOGGER.warning("会话 %s 自动恢复达上限，升级 P0: %s", thread_id[:8], detail)
            return {
                "suppress_hard_error_p0": False,
                "suppress_milestone": False,
                "p0_override_detail": detail,
                "action_taken": "exhausted",
            }

        # 首次发现该失败回合且配置了退避窗口 -> 先进入 backoff，避免瞬时抖动立刻撞墙
        if not in_backoff_for_this_turn and self._config.auto_recovery_backoff_seconds > 0:
            next_retry_at = now_ts + float(self._config.auto_recovery_backoff_seconds)
            history.append(
                {
                    "ts": now_int,
                    "event": "scheduled_backoff",
                    "action": planned_action,
                    "error_class": effective_error_class,
                    "attempt_next": prior_attempts + 1,
                    "turn_id": latest_turn_id,
                }
            )
            self._store.upsert_recovery_state(
                thread_id,
                error_class=effective_error_class,
                attempts=prior_attempts,
                chain_attempts=chain_attempts,
                phase="backoff",
                last_failed_turn_id=latest_turn_id,
                last_recovery_turn_id=rec["last_recovery_turn_id"] if rec else None,
                last_action=planned_action,
                phase_started_at=now_int,
                next_retry_at=next_retry_at,
                last_error_summary=err_summary,
                history=history,
            )
            return {
                "suppress_hard_error_p0": True,
                "suppress_milestone": False,
                "p0_override_detail": None,
                "action_taken": "scheduled_backoff",
            }

        # 退避到期（或 backoff=0）：执行写前实时预检，确认用户未接管后再真正触发恢复动作
        try:
            check = self._live_precheck(thread_id, expected_turn_id=latest_turn_id)
        except Exception as exc:
            LOGGER.warning("自动恢复写前预检失败: thread=%s err=%s", thread_id, exc)
            return {
                "suppress_hard_error_p0": False,
                "suppress_milestone": False,
                "p0_override_detail": None,
                "action_taken": "precheck_failed",
            }

        if not check["ok"]:
            history.append(
                {
                    "ts": now_int,
                    "event": f"aborted_{check['reason']}",
                    "error_class": effective_error_class,
                }
            )
            self._store.upsert_recovery_state(
                thread_id,
                error_class=effective_error_class,
                attempts=0,
                chain_attempts=0,
                phase="idle",
                last_failed_turn_id=None,
                last_recovery_turn_id=None,
                last_action=rec["last_action"] if rec else None,
                phase_started_at=now_int,
                next_retry_at=None,
                last_error_summary=None,
                history=history,
            )
            return {
                "suppress_hard_error_p0": True,
                "suppress_milestone": False,
                "p0_override_detail": None,
                "action_taken": f"aborted_{check['reason']}",
            }

        new_attempts = prior_attempts + 1
        new_chain = chain_attempts + 1
        live_status = str(check["live_status"])

        try:
            self._ensure_loaded_for_write(thread_id, live_status)
            if planned_action == "compact_then_continue":
                self._client.request(
                    "thread/compact/start",
                    {"threadId": thread_id},
                    timeout=20.0,
                )
                self._store.record_dispatch_audit(
                    target_thread_id=thread_id,
                    strategy="auto_recover_compact",
                    confirmation_mode="auto_recovery",
                    result_thread_id=thread_id,
                    status="dispatched",
                    detail={
                        "error_class": effective_error_class,
                        "attempt": new_attempts,
                        "failed_turn_id": latest_turn_id,
                    },
                )
                history.append(
                    {
                        "ts": now_int,
                        "event": "dispatched_compact",
                        "action": "compact_then_continue",
                        "error_class": effective_error_class,
                        "attempt": new_attempts,
                        "failed_turn_id": latest_turn_id,
                    }
                )
                self._store.upsert_recovery_state(
                    thread_id,
                    error_class=effective_error_class,
                    attempts=new_attempts,
                    chain_attempts=new_chain,
                    phase="awaiting_compact",
                    last_failed_turn_id=latest_turn_id,
                    last_recovery_turn_id=None,
                    last_action="compact_then_continue",
                    phase_started_at=now_int,
                    next_retry_at=None,
                    last_error_summary=err_summary,
                    history=history,
                )
                LOGGER.info(
                    "会话 %s 命中 %s，已启动第 %d/%d 次自动恢复（压缩上下文后继续）",
                    thread_id[:8],
                    effective_error_class,
                    new_attempts,
                    max_attempts,
                )
                return {
                    "suppress_hard_error_p0": True,
                    "suppress_milestone": True,
                    "p0_override_detail": None,
                    "action_taken": "compact_started",
                }

            continue_turn_id = self._send_continue_turn(thread_id)
            self._store.record_dispatch_audit(
                target_thread_id=thread_id,
                strategy="auto_recover_continue",
                confirmation_mode="auto_recovery",
                result_thread_id=thread_id,
                result_turn_id=continue_turn_id or None,
                status="dispatched",
                detail={
                    "error_class": effective_error_class,
                    "attempt": new_attempts,
                    "failed_turn_id": latest_turn_id,
                },
            )
            history.append(
                {
                    "ts": now_int,
                    "event": "dispatched_continue",
                    "action": "direct_continue",
                    "error_class": effective_error_class,
                    "attempt": new_attempts,
                    "failed_turn_id": latest_turn_id,
                    "turn_id": continue_turn_id,
                }
            )
            self._store.upsert_recovery_state(
                thread_id,
                error_class=effective_error_class,
                attempts=new_attempts,
                chain_attempts=new_chain,
                phase="awaiting_continue",
                last_failed_turn_id=latest_turn_id,
                last_recovery_turn_id=continue_turn_id or None,
                last_action="direct_continue",
                phase_started_at=now_int,
                next_retry_at=None,
                last_error_summary=err_summary,
                history=history,
            )
            LOGGER.info(
                "会话 %s 命中 %s，已启动第 %d/%d 次自动恢复（直接继续 turn=%s）",
                thread_id[:8],
                effective_error_class,
                new_attempts,
                max_attempts,
                continue_turn_id[:8] if continue_turn_id else "-",
            )
            return {
                "suppress_hard_error_p0": True,
                "suppress_milestone": False,
                "p0_override_detail": None,
                "action_taken": "direct_continue",
            }
        except (RpcError, Exception) as exc:
            LOGGER.warning(
                "会话 %s 自动恢复 RPC(%s) 失败: %s",
                thread_id[:8],
                planned_action,
                exc,
            )
            history.append(
                {
                    "ts": now_int,
                    "event": "rpc_failed",
                    "action": planned_action,
                    "error_class": effective_error_class,
                    "attempt": new_attempts,
                    "error": truncate_text(str(exc), 100),
                }
            )
            self._store.record_dispatch_audit(
                target_thread_id=thread_id,
                strategy=f"auto_recover_{planned_action}",
                confirmation_mode="auto_recovery",
                status="failed",
                detail={
                    "error_class": effective_error_class,
                    "attempt": new_attempts,
                    "error": str(exc),
                },
            )
            if new_attempts >= max_attempts:
                self._store.upsert_recovery_state(
                    thread_id,
                    error_class=effective_error_class,
                    attempts=new_attempts,
                    chain_attempts=new_chain,
                    phase="exhausted",
                    last_failed_turn_id=latest_turn_id,
                    last_recovery_turn_id=None,
                    last_action=planned_action,
                    phase_started_at=now_int,
                    next_retry_at=None,
                    last_error_summary=err_summary,
                    history=history,
                )
                return {
                    "suppress_hard_error_p0": False,
                    "suppress_milestone": False,
                    "p0_override_detail": self._build_exhausted_detail(
                        attempts=new_attempts,
                        error_class=effective_error_class,
                        error_summary=err_summary,
                        history=history,
                        extra_note="自动恢复调用失败",
                    ),
                    "action_taken": "rpc_failed_exhausted",
                }

            next_retry_at = now_ts + max(1.0, float(self._config.auto_recovery_backoff_seconds))
            self._store.upsert_recovery_state(
                thread_id,
                error_class=effective_error_class,
                attempts=new_attempts,
                chain_attempts=new_chain,
                phase="backoff",
                last_failed_turn_id=latest_turn_id,
                last_recovery_turn_id=None,
                last_action=planned_action,
                phase_started_at=now_int,
                next_retry_at=next_retry_at,
                last_error_summary=err_summary,
                history=history,
            )
            return {
                "suppress_hard_error_p0": True,
                "suppress_milestone": False,
                "p0_override_detail": None,
                "action_taken": "rpc_failed_backoff",
            }
