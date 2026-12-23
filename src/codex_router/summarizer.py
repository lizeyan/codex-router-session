"""Layer 2 全会话双尺度自包含摘要器（对齐产品设计文档 v1.2 第 6.3–6.4 节）。

核心机制：
1. 冷启动建档（Bootstrap）吃全会话时间轴骨架；稳态运行期吃「上一版摘要 + 术语表 + 时间正序增量」，
   彻底避免末轮细碎收尾指令冲掉整个会话的大方向。
2. 严格区分“初心 Case 锚点”（如 ACC CPU / BurnRatePOT / 黑屏规则，必须保留）与“中途过程黑话”
   （如集群代号 / 样本编号 / 裸 SHA，必须白话化或附释义），确保未看过原会话的读者一次看懂。
3. 在单个 ephemeral=True 临时线程内复用本机 Codex 鉴权调用轻量快模型，不落盘、不污染侧边栏。
"""

from __future__ import annotations

import json
import logging
import re
import threading
from typing import Any, Optional

from codex_router.app_server import RpcError
from codex_router.config import RouterConfig
from codex_router.extractor import collect_session_spine, format_duration
from codex_router.store import RouterStore

LOGGER = logging.getLogger(__name__)

VALID_FOLLOWUP_STATUSES: tuple[str, ...] = (
    "awaiting_user",
    "completed",
    "waiting_external",
    "on_hold",
)

SUMMARY_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "recommended_title",
        "mission",
        "progress_short",
        "progress_detail",
        "blocker_or_risk",
        "next_step",
        "followup_status",
        "glossary_entries",
    ],
    "properties": {
        "recommended_title": {"type": "string"},
        "mission": {"type": "string"},
        "progress_short": {"type": "string"},
        "progress_detail": {"type": "string"},
        "blocker_or_risk": {"type": "string"},
        "next_step": {"type": "string"},
        "followup_status": {
            "type": "string",
            "enum": list(VALID_FOLLOWUP_STATUSES),
        },
        "glossary_entries": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["term", "meaning"],
                "properties": {
                    "term": {"type": "string"},
                    "meaning": {"type": "string"},
                },
            },
        },
    },
}

SUMMARIZER_DEV_INSTRUCTIONS = """你是 Codex Router 的全会话全局摘要器。你的读者完全没有打开过原会话，也不了解会话中途冒出的内部代号或样本编号。
请严格遵守以下 6 条硬规则并只输出符合 JSON Schema 的纯 JSON：

1. 【全会话大方向优先，拒绝末轮近视与代码噪音】
   - mission（<=50字）：概括整个会话真正在推进的业务/工程目标，跨回合保持稳定；绝不要因为最后一个回合只是“提交推送”或“跑测试”就把整个会话窄化成提交文件。
   - progress_short（<=48字，供总览看板 1 句话扫读）与 progress_detail（<=140字，供单会话详情展开）：重点写阶段性结果与当前进展，禁止堆砌裸 commit hash、零散文件名或底层 shell 命令。

2. 【零前提自包含 + 初心锚点保留】
   - 必须保留（初心 Case 锚点）：用户首轮明确点名的核心业务 Case、故障场景或目标规则名（如 ACC CPU、BurnRatePOT、黑屏规则、无AK鉴权），方便用户在侧边栏一眼对号入座。
   - 必须改写或释义（过程黑话）：会话中途出现的机器/集群名、内部阶段缩写、样本编号（如 R0、loamppe-gl、035/037）优先直接替换为白话业务语义；确需保留时首次出现必须带类型定语或括号解释，并把对照写入 glossary_entries；若上下文无法确证某缩写含义，上提为高层可理解表述，严禁照抄悬空黑话。

3. 【自动标题规范（recommended_title，8~18 中文字）】
   - 结构：<具体动作> + <明确业务对象> + <具体改动或目标>；禁用路径、URL、裸 SHA、会话 ID、口语长句。
   - 忠实于明确改动：如果用户首轮已经提出明确修改要求（如“排除流式音频接口过滤”），标题直接体现该具体改动，绝不擅自泛化成“修复误报 / 排查问题 / 优化逻辑”。
   - 保留初心锚点：长会话从排查某 Case 演进到底层修复时，保留开篇 Case 锚点并补充收敛方向（如“ACC CPU 根因定位与切窗推理修复”）。

4. 【时间先后与阻塞准确】
   - recent_agent_msgs_chronological 与 recent_commands_chronological 均按从旧到新排列，最后一条才是最新状态。
   - blocker_or_risk 仅记录顶层主会话当前尚未解决的风险或异常（无则严格填“无”）；绝不把已被后续提交/通过覆盖的早期失败当成当前阻塞，也不把子代理的瞬时重试写入父会话阻塞。

5. 【下一步简洁可执行】
   - next_step（<=35字）：写明接下来要推进的动作或等待的外部依赖。

6. 【空闲跟进状态判定（followup_status，四选一）】
   - awaiting_user：本回合已产出方案、改动或核查结果，且明确需要用户拍板、验收、回复确认、补充信息或继续下发下一步动作。
   - completed：整个任务已完整交付、提交或结案，不再需要用户进一步操作（如“已交付完成”“无需进一步处理”）。
   - waiting_external：正在等待外部条件（如他人评审、发布观察窗、线上数据成熟、上游依赖），暂无需用户立刻动作。
   - on_hold：标题或上下文明确表示暂停、搁置、HOLD（如含【HOLD】/暂缓）。
   - 保守兜底：会话仍在 active 运行时按当前趋势判断；若拿不准且无明确待用户拍板事项，优先判为 completed 或 waiting_external，避免误打扰。"""


def build_summary_input(
    *,
    facts: dict[str, Any],
    existing_session: Optional[dict[str, Any]],
    spine: Optional[dict[str, Any]],
    active_subagents: list[dict[str, Any]],
) -> dict[str, Any]:
    """组装结构化摘要输入：冷启动带全会话骨架，增量模式带上一版持久化摘要与术语表。"""
    prev_summary = (existing_session or {}).get("summary") or {}
    is_bootstrap = spine is not None

    payload: dict[str, Any] = {
        "mode": "bootstrap" if is_bootstrap else "incremental",
        "short_id": facts["short_id"],
        "current_name": facts.get("name"),
        "status": facts["status"],
        "active_flags": facts.get("active_flags") or [],
        "cwd": facts.get("cwd_short"),
        "branch": facts.get("git_branch"),
        "turn_duration": format_duration(facts.get("latest_turn_duration_s")),
        "silent_duration": format_duration(facts.get("silent_duration_s")),
        "in_progress_item": facts.get("in_progress_item"),
        "latest_turn_opening_user_prompt": facts.get("opening_user_prompt"),
        "recent_agent_msgs_chronological": facts.get(
            "recent_agent_msgs_chronological", []
        ),
        "recent_commands_chronological": facts.get(
            "recent_commands_chronological", []
        ),
        "active_subagents": [
            {
                "nickname": sub.get("nickname") or sub.get("short_id"),
                "status": sub.get("status"),
                "silent": format_duration(sub.get("silent_duration_s")),
            }
            for sub in active_subagents
        ],
        "anomalies": facts.get("anomalies") or [],
    }

    if is_bootstrap:
        payload["whole_session_total_turns"] = spine["total_turns"]
        payload["whole_session_timeline"] = spine["sampled_timeline"]
    else:
        payload["previous_summary"] = {
            "mission": prev_summary.get("mission"),
            "progress_detail": prev_summary.get("progress_detail"),
            "blocker_or_risk": prev_summary.get("blocker_or_risk"),
            "next_step": prev_summary.get("next_step"),
            "followup_status": prev_summary.get("followup_status"),
            "glossary": prev_summary.get("glossary") or {},
        }

    return payload


def parse_summary_json(raw_text: str) -> dict[str, Any]:
    """解析模型输出 JSON（兼容偶发 Markdown 代码块包裹）并规整 glossary 字典。"""
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.S)
    parsed = json.loads(cleaned)

    glossary: dict[str, str] = {}
    for entry in parsed.get("glossary_entries") or []:
        term = str(entry.get("term") or "").strip()
        meaning = str(entry.get("meaning") or "").strip()
        if term and meaning:
            glossary[term] = meaning

    raw_followup = str(parsed.get("followup_status") or "").strip()
    followup_status = (
        raw_followup if raw_followup in VALID_FOLLOWUP_STATUSES else None
    )
    return {
        "recommended_title": str(parsed.get("recommended_title") or "").strip(),
        "mission": str(parsed.get("mission") or "").strip(),
        "progress_short": str(parsed.get("progress_short") or "").strip(),
        "progress_detail": str(parsed.get("progress_detail") or "").strip(),
        "blocker_or_risk": str(parsed.get("blocker_or_risk") or "无").strip() or "无",
        "next_step": str(parsed.get("next_step") or "").strip(),
        "followup_status": followup_status,
        "glossary": glossary,
    }


class SessionSummarizer:
    """负责按会话串行调用轻量模型生成/滚动更新全会话自包含摘要。"""

    def __init__(self, client: Any, store: RouterStore, config: RouterConfig) -> None:
        self._client = client
        self._store = store
        self._config = config
        self._locks_guard = threading.Lock()
        self._session_locks: dict[str, threading.Lock] = {}

    def _lock_for(self, thread_id: str) -> threading.Lock:
        """为每个被管会话返回独立互斥锁，避免高频事件并发覆盖造成摘要乱序。"""
        with self._locks_guard:
            lock = self._session_locks.get(thread_id)
            if lock is None:
                lock = threading.Lock()
                self._session_locks[thread_id] = lock
            return lock

    def summarize_session(
        self,
        *,
        facts: dict[str, Any],
        active_subagents: list[dict[str, Any]],
        force_bootstrap: bool = False,
    ) -> Optional[dict[str, Any]]:
        """针对单个会话执行冷启动建档或增量滚动摘要，并写回 SQLite。"""
        thread_id = facts["thread_id"]
        with self._lock_for(thread_id):
            existing = self._store.get_session(thread_id)
            need_bootstrap = (
                force_bootstrap
                or existing is None
                or not existing.get("bootstrap_done")
                or not (existing.get("summary") or {}).get("mission")
            )
            spine = (
                collect_session_spine(self._client, thread_id)
                if need_bootstrap
                else None
            )
            payload = build_summary_input(
                facts=facts,
                existing_session=existing,
                spine=spine,
                active_subagents=active_subagents,
            )
            result = self._invoke_ephemeral_llm(payload)
            if result is None:
                return None

            # 合并历史 glossary，避免增量回合漏掉早期已解释过的术语
            merged_glossary = dict(
                ((existing or {}).get("summary") or {}).get("glossary") or {}
            )
            merged_glossary.update(result["glossary"])
            result["glossary"] = merged_glossary

            self._store.save_session_summary(
                thread_id,
                mission=result["mission"],
                progress_short=result["progress_short"],
                progress_detail=result["progress_detail"],
                blocker_or_risk=result["blocker_or_risk"],
                next_step=result["next_step"],
                glossary=merged_glossary,
                recommended_title=result["recommended_title"],
                followup_status=result.get("followup_status"),
                mark_bootstrap_done=True,
            )
            return result

    def _invoke_ephemeral_llm(
        self, payload: dict[str, Any]
    ) -> Optional[dict[str, Any]]:
        """在单个 ephemeral=True 线程内复用本地 Codex 鉴权调用轻量模型。"""
        watermark = self._client.notification_watermark()
        start_resp = self._client.request(
            "thread/start",
            {
                "cwd": str(self._config.db_path.parent),
                "model": self._config.summary_model,
                "sandbox": "read-only",
                "approvalPolicy": "never",
                "ephemeral": True,
                "developerInstructions": SUMMARIZER_DEV_INSTRUCTIONS,
            },
            timeout=20.0,
        )
        sum_thread_id = start_resp["thread"]["id"]
        prompt_text = (
            "请根据以下会话事实态生成符合规范的全会话中文摘要 JSON：\n"
            + json.dumps(payload, ensure_ascii=False)
        )
        turn_params: dict[str, Any] = {
            "threadId": sum_thread_id,
            "input": [{"type": "text", "text": prompt_text, "text_elements": []}],
            "effort": self._config.summary_effort,
            "outputSchema": SUMMARY_OUTPUT_SCHEMA,
        }
        try:
            turn_resp = self._client.request("turn/start", turn_params, timeout=20.0)
        except RpcError:
            # 部分模型路由可能不支持结构化 outputSchema，自动降级为纯 Prompt JSON 约束
            turn_params.pop("outputSchema", None)
            turn_resp = self._client.request("turn/start", turn_params, timeout=20.0)

        sum_turn_id = turn_resp["turn"]["id"]
        done = self._client.wait_for_notification(
            lambda msg: msg.get("method") == "turn/completed"
            and msg.get("params", {}).get("threadId") == sum_thread_id
            and msg.get("params", {}).get("turn", {}).get("id") == sum_turn_id,
            timeout=60.0,
            since_watermark=watermark,
        )
        if done is None:
            LOGGER.warning("轻量摘要回合超时: sum_thread=%s", sum_thread_id)
            return None

        final_text = ""
        for msg in self._client.notifications_since(watermark):
            params = msg.get("params") or {}
            if params.get("threadId") != sum_thread_id:
                continue
            if msg.get("method") == "item/completed":
                item_obj = params.get("item") or {}
                if item_obj.get("type") == "agentMessage" and item_obj.get("text"):
                    final_text = str(item_obj["text"])

        if not final_text:
            LOGGER.warning("轻量摘要返回空文本: sum_thread=%s", sum_thread_id)
            return None
        try:
            return parse_summary_json(final_text)
        except Exception as exc:
            LOGGER.warning("轻量摘要 JSON 解析失败: %s", exc)
            return None
