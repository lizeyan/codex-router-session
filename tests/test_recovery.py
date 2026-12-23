"""v1.4 自动错误分级与两阶段自动恢复状态机测试。"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Optional

from codex_router.app_server import RpcError
from codex_router.config import RouterConfig
from codex_router.daemon import RouterDaemon
from codex_router.recovery import (
    AUTO_RECOVERY_CONTINUE_PROMPT,
    classify_turn_error,
    plan_recovery_action,
)
from codex_router.store import RouterStore


ARK_SENSITIVE_ERROR = {
    "codexErrorInfo": "other",
    "message": (
        '{"error":{"code":null,"message":"gemini-4-neon-ark: The request failed '
        'because the input text may contain sensitive information. Request id: '
        '0217000001","param":null,"type":"InputTextSensitiveContentDetected"}}'
    ),
}


class FakeRecoveryClient:
    """模拟 app-server 以端到端验证退避、直连续跑、两阶段压缩、预检拦截与重启恢复。"""

    def __init__(self, now_ts: float) -> None:
        self.now_ts = now_ts
        self.is_connected = True
        self.thread_id = "biz-thread-0001"
        self.router_id = "router-self-9999"
        self.thread_status = "idle"
        self.latest_turn_id = "turn-001"
        self.latest_turn_status = "completed"
        self.latest_turn_error: Any = None
        self.latest_opening_text = "评估 ACC CPU 根因定位能力"
        self.is_compaction_turn = False
        self.precheck_override: Optional[dict[str, Any]] = None
        self.fail_next_continue_rpc = False
        self.turn_counter = 1
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.read_calls_for_biz = 0

    def connect(self) -> None:
        self.is_connected = True

    def close(self) -> None:
        self.is_connected = False

    def _make_thread(self, tid: str) -> dict[str, Any]:
        if tid == self.router_id:
            return {
                "id": tid,
                "name": "Codex Router",
                "cwd": "/tmp/router",
                "status": {"type": "idle"},
                "source": "vscode",
                "ephemeral": False,
                "updatedAt": int(self.now_ts),
            }
        return {
            "id": tid,
            "name": "【发布中】评估 ACC CPU 根因定位能力",
            "cwd": "/tmp/faultscout",
            "status": {"type": self.thread_status},
            "source": "vscode",
            "ephemeral": False,
            "updatedAt": int(self.now_ts),
        }

    def request(
        self, method: str, params: dict[str, Any], timeout: float = 20.0
    ) -> dict[str, Any]:
        self.calls.append((method, params))
        if method == "thread/loaded/list":
            return {"data": [self.thread_id, self.router_id]}
        if method == "thread/list":
            return {
                "data": [self._make_thread(self.thread_id), self._make_thread(self.router_id)],
                "nextCursor": None,
            }
        if method == "thread/read":
            tid = params["threadId"]
            if tid == self.thread_id:
                self.read_calls_for_biz += 1
                if self.precheck_override and self.read_calls_for_biz >= self.precheck_override.get("on_read_index", 2):
                    obj = self._make_thread(tid)
                    obj["status"] = {"type": self.precheck_override["status"]}
                    return {"thread": obj}
            return {"thread": self._make_thread(tid)}
        if method == "thread/turns/list":
            tid = params["threadId"]
            if tid == self.thread_id:
                turn_id = self.latest_turn_id
                turn_status = self.latest_turn_status
                if self.precheck_override and self.read_calls_for_biz >= self.precheck_override.get("on_read_index", 2):
                    turn_id = self.precheck_override.get("turn_id", turn_id)
                    turn_status = self.precheck_override.get("turn_status", turn_status)
                return {
                    "data": [
                        {
                            "id": turn_id,
                            "status": turn_status,
                            "error": self.latest_turn_error,
                            "startedAt": int(self.now_ts) - 5,
                        }
                    ]
                }
            return {"data": []}
        if method == "thread/items/list":
            if self.is_compaction_turn:
                return {
                    "data": [
                        {
                            "item": {"id": "item-compact", "type": "contextCompaction"},
                            "completedAtMs": int(self.now_ts * 1000),
                        }
                    ]
                }
            return {
                "data": [
                    {
                        "item": {
                            "id": "item-user",
                            "type": "userMessage",
                            "content": [{"type": "text", "text": self.latest_opening_text}],
                        },
                        "startedAtMs": int(self.now_ts * 1000),
                    }
                ]
            }
        if method == "thread/resume":
            return {"thread": self._make_thread(params["threadId"])}
        if method == "thread/settings/update":
            return {}
        if method == "thread/compact/start":
            # 模拟 app-server 异步立即返回并切到压缩回合
            self.turn_counter += 1
            self.thread_status = "active"
            self.latest_turn_id = f"turn-compact-{self.turn_counter}"
            self.latest_turn_status = "inProgress"
            self.latest_turn_error = None
            self.is_compaction_turn = True
            self.latest_opening_text = ""
            return {}
        if method == "turn/start":
            tid = params["threadId"]
            if tid == self.router_id:
                return {"turn": {"id": f"router-push-{self.turn_counter}"}}
            if self.fail_next_continue_rpc:
                self.fail_next_continue_rpc = False
                raise RpcError("turn/start", {"code": -32000, "message": "upstream unavailable"})
            self.turn_counter += 1
            new_tid = f"turn-recover-{self.turn_counter}"
            self.thread_status = "active"
            self.latest_turn_id = new_tid
            self.latest_turn_status = "inProgress"
            self.latest_turn_error = None
            self.is_compaction_turn = False
            self.latest_opening_text = params["input"][0]["text"]
            return {"turn": {"id": new_tid}}
        raise AssertionError(f"Unexpected RPC: {method} {params}")


class ErrorClassificationTest(unittest.TestCase):
    """验证 4 级错误分类与动作规划严格符合边界。"""

    def test_four_tier_classification_and_real_payloads(self) -> None:
        # Tier 2：真实 Ark 嵌套 JSON 敏感词误拦截
        ark = classify_turn_error(ARK_SENSITIVE_ERROR)
        self.assertEqual(ark["tier"], "tier2_sensitive")
        self.assertTrue(ark["recoverable"])
        self.assertEqual(ark["error_class"], "sensitive_content")
        self.assertIn("gemini-4-neon-ark", ark["summary"])
        self.assertEqual(plan_recovery_action(ark, 0, 2), "direct_continue")
        self.assertEqual(plan_recovery_action(ark, 1, 2), "compact_then_continue")
        self.assertIsNone(plan_recovery_action(ark, 2, 2))

        # Tier 3：上下文超限 / 加密状态校验失败 / 远程压缩异常
        for err_payload, expected_cls in [
            ({"codexErrorInfo": "contextWindowExceeded", "message": "context exceeded"}, "context_window_exceeded"),
            (
                {"codexErrorInfo": "other", "message": "The encrypted content gAAAA... could not be verified."},
                "encrypted_content_unverified",
            ),
            (
                {"codexErrorInfo": "other", "message": "Error running remote compact task: 500"},
                "remote_compact_failed",
            ),
        ]:
            res = classify_turn_error(err_payload)
            self.assertEqual(res["tier"], "tier3_compact")
            self.assertTrue(res["recoverable"])
            self.assertEqual(res["error_class"], expected_cls)
            self.assertEqual(plan_recovery_action(res, 0, 2), "compact_then_continue")
            self.assertEqual(plan_recovery_action(res, 1, 2), "compact_then_continue")
            self.assertIsNone(plan_recovery_action(res, 2, 2))

        # Tier 1：瞬时流断连 / 502 / 429
        for err_payload in [
            {"codexErrorInfo": "responseStreamDisconnected", "message": "stream disconnected"},
            {"codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 502}}, "message": "502 Bad Gateway"},
            {"codexErrorInfo": "other", "message": "Idle timeout waiting for SSE"},
        ]:
            res = classify_turn_error(err_payload)
            self.assertEqual(res["tier"], "tier1_direct")
            self.assertTrue(res["recoverable"])
            self.assertEqual(plan_recovery_action(res, 0, 2), "direct_continue")
            self.assertEqual(plan_recovery_action(res, 1, 2), "direct_continue")
            self.assertIsNone(plan_recovery_action(res, 2, 2))

        # Tier 4：鉴权 / 额度 / 沙箱 / 403 / 未知错误 绝不自动重试
        for err_payload in [
            {"codexErrorInfo": "usageLimitExceeded", "message": "usage limit exceeded"},
            {"codexErrorInfo": "unauthorized", "message": "401 Unauthorized"},
            {"codexErrorInfo": "modelNotFound", "message": "model not found"},
            {"codexErrorInfo": "sandboxError", "message": "sandbox denied"},
            {"codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 403}}, "message": "403 Forbidden"},
            {"codexErrorInfo": "other", "message": "something completely unknown"},
        ]:
            res = classify_turn_error(err_payload)
            self.assertEqual(res["tier"], "tier4_non_recoverable")
            self.assertFalse(res["recoverable"])
            self.assertIsNone(plan_recovery_action(res, 0, 2))


class AutoRecoveryStateMachineTest(unittest.TestCase):
    """验证两阶段自动恢复、2 次上限熔断、持久化重启、冷启动护栏与重置条件。"""

    def setUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp_dir.name) / "state.sqlite"
        self.store = RouterStore(self.db_path)
        self.store.set_meta("router_thread_id", "router-self-9999")

    def tearDown(self) -> None:
        self._tmp_dir.cleanup()

    def _make_config(self, backoff_s: float = 0.0) -> RouterConfig:
        return RouterConfig(
            db_path=self.db_path,
            enable_summarizer=False,
            enable_proactive_push=False,
            push_milestones=True,
            enable_auto_recovery=True,
            auto_recovery_max_attempts=2,
            auto_recovery_backoff_seconds=backoff_s,
            auto_recovery_compact_timeout_seconds=180.0,
            router_cwd=Path(self._tmp_dir.name) / "router-home",
            cards_output_dir=Path(self._tmp_dir.name) / "cards",
        )

    def test_tier2_sensitive_escalates_direct_then_compact_then_p0_on_third_failure(self) -> None:
        """Tier 2 敏感词拦截：第 1 次直接继续 -> 第 2 次压缩后继续（不发假里程碑）-> 第 3 次熔断发 P0。"""
        now_ts = time.time()
        client = FakeRecoveryClient(now_ts)
        daemon = RouterDaemon(self._make_config(backoff_s=0.0), store=self.store, client=client)

        # 基线扫描：健康会话
        daemon.reconcile_once(run_summarizer=False, run_pusher=False, ensure_router_sub=False)

        # 第 1 次遇到 Ark 敏感词误拦截 -> 自动直接继续，不发 P0
        client.thread_status = "systemError"
        client.latest_turn_id = "turn-fail-1"
        client.latest_turn_status = "failed"
        client.latest_turn_error = ARK_SENSITIVE_ERROR
        s1 = daemon.reconcile_once(run_summarizer=False, run_pusher=False, ensure_router_sub=False)
        self.assertEqual(s1["recoveries_triggered"], 1)
        self.assertEqual(s1["events_created"], 0)
        self.assertEqual(client.latest_opening_text, AUTO_RECOVERY_CONTINUE_PROMPT)
        rec1 = self.store.get_recovery_state(client.thread_id)
        self.assertIsNotNone(rec1)
        self.assertEqual(rec1["attempts"], 1)
        self.assertEqual(rec1["phase"], "awaiting_continue")

        # 第 1 次续跑再次触发同类敏感词报错 -> 第 2 次走异步压缩（Phase 1）
        client.thread_status = "systemError"
        client.latest_turn_status = "failed"
        client.latest_turn_error = ARK_SENSITIVE_ERROR
        s2 = daemon.reconcile_once(run_summarizer=False, run_pusher=False, ensure_router_sub=False)
        self.assertEqual(s2["recoveries_triggered"], 1)
        self.assertEqual(s2["events_created"], 0)
        compact_calls = [m for m, _ in client.calls if m == "thread/compact/start"]
        self.assertEqual(len(compact_calls), 1)
        rec2 = self.store.get_recovery_state(client.thread_id)
        self.assertEqual(rec2["attempts"], 2)
        self.assertEqual(rec2["phase"], "awaiting_compact")

        # 压缩进行中：静默等待
        s_wait = daemon.reconcile_once(run_summarizer=False, run_pusher=False, ensure_router_sub=False)
        self.assertEqual(s_wait["events_created"], 0)
        self.assertEqual(s_wait["recoveries_triggered"], 0)

        # 压缩回合正常完成 -> 不发假 P2 里程碑、不清零计数，并立即发起 Phase 2 续跑 turn/start
        client.thread_status = "idle"
        client.latest_turn_status = "completed"
        s_phase2 = daemon.reconcile_once(run_summarizer=False, run_pusher=False, ensure_router_sub=False)
        self.assertEqual(s_phase2["recoveries_triggered"], 1)
        self.assertEqual(s_phase2["events_created"], 0)
        self.assertEqual(self.store.list_events(thread_id=client.thread_id), [])
        rec_p2 = self.store.get_recovery_state(client.thread_id)
        self.assertEqual(rec_p2["attempts"], 2)
        self.assertEqual(rec_p2["phase"], "awaiting_continue")

        # 第 2 次续跑仍失败（第 3 次撞同一报错）-> 严格熔断，不再自动重试，写入带动作轨迹的 P0
        client.thread_status = "systemError"
        client.latest_turn_status = "failed"
        client.latest_turn_error = ARK_SENSITIVE_ERROR
        s3 = daemon.reconcile_once(run_summarizer=False, run_pusher=False, ensure_router_sub=False)
        self.assertEqual(s3["recoveries_triggered"], 0)
        self.assertEqual(s3["events_created"], 1)
        events = self.store.list_events(thread_id=client.thread_id)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["severity"], "P0")
        detail = events[0]["payload"]["detail"]
        self.assertIn("已自动尝试 2 次仍失败", detail)
        self.assertIn("直接继续 → 压缩上下文后继续", detail)
        rec3 = self.store.get_recovery_state(client.thread_id)
        self.assertEqual(rec3["phase"], "exhausted")

    def test_tier1_cap_persists_across_daemon_restart_and_backoff(self) -> None:
        """Tier 1 瞬时报错计数持久化到 SQLite，Daemon 重启后仍严格遵守 2 次上限。"""
        now_ts = time.time()
        client = FakeRecoveryClient(now_ts)
        daemon1 = RouterDaemon(self._make_config(backoff_s=10.0), store=self.store, client=client)
        daemon1.reconcile_once(run_summarizer=False, run_pusher=False, ensure_router_sub=False)

        # 报错 1 -> 先进入 backoff，不发 P0 也不立即 turn/start
        client.thread_status = "systemError"
        client.latest_turn_id = "turn-net-1"
        client.latest_turn_status = "failed"
        client.latest_turn_error = {"codexErrorInfo": "responseStreamDisconnected", "message": "stream lost"}
        daemon1.reconcile_once(run_summarizer=False, run_pusher=False, ensure_router_sub=False)
        rec_bo = self.store.get_recovery_state(client.thread_id)
        self.assertEqual(rec_bo["phase"], "backoff")
        self.assertIsNotNone(self.store.next_recovery_retry_at())

        # 模拟退避到期并触发第 1 次 direct_continue
        self.store.upsert_recovery_state(
            client.thread_id,
            error_class=rec_bo["error_class"],
            attempts=rec_bo["attempts"],
            chain_attempts=rec_bo["chain_attempts"],
            phase="backoff",
            last_failed_turn_id=rec_bo["last_failed_turn_id"],
            last_recovery_turn_id=None,
            last_action=rec_bo["last_action"],
            phase_started_at=rec_bo["phase_started_at"],
            next_retry_at=time.time() - 1.0,
            last_error_summary=rec_bo["last_error_summary"],
            history=rec_bo["history"],
        )
        s_try1 = daemon1.reconcile_once(run_summarizer=False, run_pusher=False, ensure_router_sub=False)
        self.assertEqual(s_try1["recoveries_triggered"], 1)

        # 模拟 Daemon 进程重启（全新 RouterDaemon 实例复用同一 SQLite）
        daemon2 = RouterDaemon(self._make_config(backoff_s=0.0), store=self.store, client=client)
        # 重启后首次扫描看到第 1 次续跑失败 -> 延续 attempts=1，发起第 2 次直接继续
        client.thread_status = "systemError"
        client.latest_turn_status = "failed"
        client.latest_turn_error = {"codexErrorInfo": "responseStreamDisconnected", "message": "stream lost"}
        s_try2 = daemon2.reconcile_once(run_summarizer=False, run_pusher=False, ensure_router_sub=False)
        self.assertEqual(s_try2["recoveries_triggered"], 1)
        self.assertEqual(self.store.get_recovery_state(client.thread_id)["attempts"], 2)

        # 第 2 次续跑再失败 -> 立即熔断推 P0，且动作轨迹显示 直接继续 ×2
        client.thread_status = "systemError"
        client.latest_turn_status = "failed"
        client.latest_turn_error = {"codexErrorInfo": "responseStreamDisconnected", "message": "stream lost"}
        s_fail3 = daemon2.reconcile_once(run_summarizer=False, run_pusher=False, ensure_router_sub=False)
        self.assertEqual(s_fail3["recoveries_triggered"], 0)
        self.assertEqual(s_fail3["events_created"], 1)
        detail = self.store.list_events(thread_id=client.thread_id)[0]["payload"]["detail"]
        self.assertIn("已自动尝试 2 次仍失败（动作：直接继续 ×2）", detail)

    def test_reset_on_clean_completion_and_user_new_turn(self) -> None:
        """自动恢复成功跑通后静默清零并放行常规 P2 里程碑；后续新周期计数与动作轨迹互不串扰。"""
        now_ts = time.time()
        client = FakeRecoveryClient(now_ts)
        daemon = RouterDaemon(self._make_config(backoff_s=0.0), store=self.store, client=client)
        daemon.reconcile_once(run_summarizer=False, run_pusher=False, ensure_router_sub=False)

        # 报错触发第 1 次自动继续
        client.thread_status = "systemError"
        client.latest_turn_id = "turn-err-1"
        client.latest_turn_status = "failed"
        client.latest_turn_error = {"codexErrorInfo": "serverOverloaded", "message": "overloaded"}
        daemon.reconcile_once(run_summarizer=False, run_pusher=False, ensure_router_sub=False)
        # 模拟续跑回合正在运行（先让库里记录 active，再切到 idle 触发正常 P2 里程碑）
        daemon.reconcile_once(run_summarizer=False, run_pusher=False, ensure_router_sub=False)
        client.thread_status = "idle"
        client.latest_turn_status = "completed"
        s_done = daemon.reconcile_once(run_summarizer=False, run_pusher=False, ensure_router_sub=False)
        self.assertEqual(s_done["events_created"], 1)
        events = self.store.list_events(thread_id=client.thread_id)
        self.assertEqual(events[0]["event_type"], "milestone")
        self.assertEqual(self.store.get_recovery_state(client.thread_id)["attempts"], 0)

        # 新的一轮用户任务连续失败 3 次 -> 新周期重新拥有完整 2 次额度且动作轨迹仅显示 ×2（不含上周期历史）
        client.thread_status = "systemError"
        client.latest_turn_id = "turn-user-2"
        client.latest_turn_status = "failed"
        client.latest_opening_text = "用户新发起的任务"
        client.latest_turn_error = {"codexErrorInfo": "serverOverloaded", "message": "overloaded again"}
        self.assertEqual(
            daemon.reconcile_once(run_summarizer=False, run_pusher=False, ensure_router_sub=False)["recoveries_triggered"],
            1,
        )
        client.thread_status = "systemError"
        client.latest_turn_status = "failed"
        client.latest_turn_error = {"codexErrorInfo": "serverOverloaded", "message": "overloaded again"}
        self.assertEqual(
            daemon.reconcile_once(run_summarizer=False, run_pusher=False, ensure_router_sub=False)["recoveries_triggered"],
            1,
        )
        client.thread_status = "systemError"
        client.latest_turn_status = "failed"
        client.latest_turn_error = {"codexErrorInfo": "serverOverloaded", "message": "overloaded again"}
        self.assertEqual(
            daemon.reconcile_once(run_summarizer=False, run_pusher=False, ensure_router_sub=False)["recoveries_triggered"],
            0,
        )
        p0s = [ev for ev in self.store.list_events(thread_id=client.thread_id) if ev["severity"] == "P0"]
        self.assertEqual(len(p0s), 1)
        self.assertIn("直接继续 ×2", p0s[0]["payload"]["detail"])

        # 熔断后用户手动发新回合 -> 重置计数
        client.thread_status = "active"
        client.latest_turn_id = "turn-user-manual-3"
        client.latest_turn_status = "inProgress"
        client.latest_turn_error = None
        client.latest_opening_text = "我手动改了一下配置再试"
        daemon.reconcile_once(run_summarizer=False, run_pusher=False, ensure_router_sub=False)
        rec_reset = self.store.get_recovery_state(client.thread_id)
        self.assertEqual(rec_reset["attempts"], 0)
        self.assertEqual(rec_reset["phase"], "idle")

    def test_cold_start_baseline_never_retries_preexisting_failure(self) -> None:
        """冷启动首轮已处于失败状态的旧会话严禁被自动重试，后续轮次也持续忽略该旧回合。"""
        now_ts = time.time()
        client = FakeRecoveryClient(now_ts)
        client.thread_status = "systemError"
        client.latest_turn_id = "turn-ancient-fail"
        client.latest_turn_status = "failed"
        client.latest_turn_error = ARK_SENSITIVE_ERROR

        daemon = RouterDaemon(self._make_config(backoff_s=0.0), store=self.store, client=client)
        s1 = daemon.reconcile_once(run_summarizer=False, run_pusher=False, ensure_router_sub=False)
        s2 = daemon.reconcile_once(run_summarizer=False, run_pusher=False, ensure_router_sub=False)
        self.assertEqual(s1["recoveries_triggered"], 0)
        self.assertEqual(s2["recoveries_triggered"], 0)
        write_calls = [m for m, _ in client.calls if m in ("turn/start", "thread/compact/start")]
        self.assertEqual(write_calls, [])

    def test_live_precheck_aborts_if_user_already_resumed_and_sync_once_stays_readonly(self) -> None:
        """写前实时预检发现线程已被用户接管为 active 时立即放弃；run_recovery=False 保持绝对只读。"""
        now_ts = time.time()
        client = FakeRecoveryClient(now_ts)
        daemon = RouterDaemon(self._make_config(backoff_s=0.0), store=self.store, client=client)
        daemon.reconcile_once(run_summarizer=False, run_pusher=False, ensure_router_sub=False)

        # 1. sync-once 模式（run_recovery=False）绝不触发写操作
        client.thread_status = "systemError"
        client.latest_turn_id = "turn-readonly-1"
        client.latest_turn_status = "failed"
        client.latest_turn_error = {"codexErrorInfo": "responseStreamDisconnected", "message": "lost"}
        s_ro = daemon.reconcile_once(
            run_summarizer=False, run_pusher=False, run_recovery=False, ensure_router_sub=False
        )
        self.assertEqual(s_ro["recoveries_triggered"], 0)
        self.assertEqual([m for m, _ in client.calls if m == "turn/start"], [])

        # 2. 新失败回合在写前实时 precheck 发现用户已手动变为 active -> 放弃续跑且不发 P0
        client.latest_turn_id = "turn-precheck-2"
        client.read_calls_for_biz = 0
        # 第 1 次 thread/read 发生在 systemError 复读，第 2 次发生在 _live_precheck
        client.precheck_override = {"on_read_index": 2, "status": "active", "turn_status": "inProgress"}
        s_abort = daemon.reconcile_once(run_summarizer=False, run_pusher=False, ensure_router_sub=False)
        self.assertEqual(s_abort["recoveries_triggered"], 0)
        self.assertEqual([m for m, _ in client.calls if m == "turn/start"], [])
        rec = self.store.get_recovery_state(client.thread_id)
        self.assertEqual(rec["phase"], "idle")
        self.assertEqual(rec["attempts"], 0)

    def test_compact_phase2_rpc_failure_emits_synthetic_p0(self) -> None:
        """压缩回合正常完成后若第二阶段 turn/start 失败，必须发出合成 P0 避免会话静默挂死。"""
        now_ts = time.time()
        client = FakeRecoveryClient(now_ts)
        daemon = RouterDaemon(self._make_config(backoff_s=0.0), store=self.store, client=client)
        daemon.reconcile_once(run_summarizer=False, run_pusher=False, ensure_router_sub=False)

        # Tier 3 触发压缩
        client.thread_status = "systemError"
        client.latest_turn_id = "turn-ctx-1"
        client.latest_turn_status = "failed"
        client.latest_turn_error = {"codexErrorInfo": "contextWindowExceeded", "message": "too long"}
        daemon.reconcile_once(run_summarizer=False, run_pusher=False, ensure_router_sub=False)

        # 压缩完成但第二阶段 turn/start 抛 RpcError -> 补发合成 P0 且不发假里程碑
        client.thread_status = "idle"
        client.latest_turn_status = "completed"
        client.fail_next_continue_rpc = True
        s_fail = daemon.reconcile_once(run_summarizer=False, run_pusher=False, ensure_router_sub=False)
        self.assertEqual(s_fail["events_created"], 1)
        events = self.store.list_events(thread_id=client.thread_id)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["severity"], "P0")
        self.assertIn("续跑请求失败", events[0]["payload"]["detail"])


if __name__ == "__main__":
    unittest.main()
