"""Tests for 4-valve memory stability (5-tag capture, user-notes pool guard, Dreaming low-pass & handbook drift) and ephemeral pane retry."""

from __future__ import annotations

import io
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from hq_pilot.cli import main as hq_main
from hq_pilot.config import TUNING_DESCRIPTIONS, TuningConfig, load_config
from hq_pilot.daemon import (
    DIGEST_CATEGORY_LABELS,
    HQDaemon,
    _discover_repo_handbooks,
    _extract_handbook_drift_alerts,
    _is_noop_distill_reply,
    _summarize_pane_screen,
)
from hq_pilot.guards import run_memory_guard
from hq_pilot.prompt_builder import build_prompt

try:
    from tests.test_adapters_and_channels import FakeChannel
    from tests.test_dream_and_distill_hardening import _setup_guard_clean_hq
    from tests.test_review_fixes import RecordingTerminal
    from tests.test_v2_interaction_flows import (
        IndicatorFakeChannel,
        NoHeadlessAgyAdapter,
        StatusAwareTerminal,
    )
except ModuleNotFoundError:
    from test_adapters_and_channels import FakeChannel
    from test_dream_and_distill_hardening import _setup_guard_clean_hq
    from test_review_fixes import RecordingTerminal
    from test_v2_interaction_flows import (
        IndicatorFakeChannel,
        NoHeadlessAgyAdapter,
        StatusAwareTerminal,
    )


class _EphemeralRetryTerminal(RecordingTerminal):
    """RecordingTerminal that records capture/kill order and replays scripted prompt outcomes."""

    name = "herdr"

    def __init__(self, *, outcomes, screen_by_call=None) -> None:
        super().__init__()
        self.outcomes = list(outcomes)
        self.screen_by_call = list(screen_by_call or [])
        self.events = []
        self.killed_panes = []

    def read_pane(self, name: str, lines: int = 80) -> str:
        _ = lines
        self.events.append(("capture", name))
        if self.screen_by_call:
            return str(self.screen_by_call.pop(0))
        return ""

    def kill_pane(self, name: str) -> None:
        self.events.append(("kill", name))
        self.killed_panes.append(name)
        super().kill_pane(name)

    def prompt_agent(self, name: str, text: str, wait: bool = True, timeout_ms: int = 300000) -> str:
        self.events.append(("prompt", name))
        self.prompt_calls.append({"name": name, "text": text, "wait": wait, "timeout_ms": timeout_ms})
        if self.outcomes:
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return str(outcome)
        return ""


class TestMemoryStabilityAndEphemeralRetry(unittest.TestCase):
    def test_user_notes_max_lines_config_hot_reload_and_guard(self) -> None:
        self.assertEqual(TuningConfig().user_notes_max_lines, 60)
        self.assertIn("user_notes_max_lines", TUNING_DESCRIPTIONS)

        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = _setup_guard_clean_hq(tmp)
            cfg = load_config(hq_dir)
            self.assertEqual(cfg.tuning.user_notes_max_lines, 60)

            notes_path = hq_dir / "memory" / "user-notes.md"
            # 60 lines -> guard passes
            lines_60 = ["# User Notes"] + [f"- pref {i}" for i in range(1, 60)]
            notes_path.write_text("\n".join(lines_60) + "\n", encoding="utf-8")
            res_ok = run_memory_guard(hq_dir, config=cfg)
            self.assertTrue(res_ok.ok, msg=res_ok.violations)

            # 61 lines -> guard blocks (even when check_today_wal_lines=False)
            lines_61 = ["# User Notes"] + [f"- pref {i}" for i in range(1, 61)]
            notes_path.write_text("\n".join(lines_61) + "\n", encoding="utf-8")
            res_bad = run_memory_guard(hq_dir, config=cfg, check_today_wal_lines=False)
            self.assertFalse(res_bad.ok)
            self.assertTrue(
                any("memory/user-notes.md exceeds max lines: 61 > 60" in v for v in res_bad.violations),
                msg=res_bad.violations,
            )

            # Hot-update via CLI `config set user_notes_max_lines 70` -> guard passes after reload
            time.sleep(0.02)
            with patch("sys.stdout", io.StringIO()):
                rc = hq_main(["config", "set", "user_notes_max_lines", "70", "--hq-dir", str(hq_dir)])
            self.assertEqual(rc, 0)
            self.assertTrue(cfg.reload_if_changed())
            self.assertEqual(cfg.tuning.user_notes_max_lines, 70)
            res_after = run_memory_guard(hq_dir, config=cfg)
            self.assertTrue(res_after.ok, msg=res_after.violations)

    def test_build_prompt_inlines_55_lines_and_falls_back_over_60_and_includes_write_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = _setup_guard_clean_hq(tmp)
            cfg = load_config(hq_dir)
            notes_path = hq_dir / "memory" / "user-notes.md"

            # 55 lines (<= 60) -> full inline
            lines_55 = ["# User Notes"] + [f"- rule {i}" for i in range(1, 55)]
            self.assertEqual(len(lines_55), 55)
            notes_path.write_text("\n".join(lines_55) + "\n", encoding="utf-8")
            prompt_55 = build_prompt(hq_dir, cfg, {"text": "check"})
            self.assertIn("## 1.5 User Notes\n# User Notes", prompt_55)
            self.assertIn("- rule 54", prompt_55)
            # Memory scope & explicit/implicit write-gate guidance in GENERAL_ORCHESTRATION_GUIDE
            self.assertIn("<repo>/AGENTS.md", prompt_55)
            self.assertIn("显式/隐式写入门禁", prompt_55)
            self.assertIn("已记入长期偏好", prompt_55)

            # 61 lines (> 60) -> degraded pointer
            lines_61 = ["# User Notes"] + [f"- rule {i}" for i in range(1, 61)]
            self.assertEqual(len(lines_61), 61)
            notes_path.write_text("\n".join(lines_61) + "\n", encoding="utf-8")
            prompt_61 = build_prompt(hq_dir, cfg, {"text": "check"})
            self.assertIn("## 1.5 User Notes\nSee `memory/user-notes.md` (61 lines)", prompt_61)
            self.assertNotIn("- rule 60", prompt_61)

    def test_distill_noop_classifier_accepts_pref_and_ref_and_blocks_noop(self) -> None:
        # Valid [PREF] and [REF] variants must NOT be classified as NOOP
        self.assertFalse(_is_noop_distill_reply("- [PREF] (global|explicit) 回复保持简洁中文"))
        self.assertFalse(_is_noop_distill_reply("- [PREF] (global|implicit) 偏好用表格对比方案"))
        self.assertFalse(_is_noop_distill_reply("- [PREF] (gateway-svc|explicit) 改动前必须跑单测"))
        self.assertFalse(_is_noop_distill_reply("- [PREF](global|explicit) 无需重复测试计数"))
        self.assertFalse(_is_noop_distill_reply("[PREF] (global|explicit) 裸标签也放行"))
        self.assertFalse(_is_noop_distill_reply("- `[PREF]` (global|explicit) 反引号标签放行"))
        self.assertFalse(_is_noop_distill_reply("- [REF] 监控看板 https://metrics.example.com/overview"))
        self.assertFalse(_is_noop_distill_reply("[REF] 灰度测试环境 https://staging.example.com"))
        self.assertFalse(_is_noop_distill_reply("无新增 `[DECISION]`\n- [PREF] (global|explicit) 保留简洁输出"))

        # True NOOPs and markdown link false-positives must still be classified as NOOP
        self.assertTrue(_is_noop_distill_reply("NOOP"))
        self.assertTrue(
            _is_noop_distill_reply("- [distill-1.md](file:///tmp/d.md) 核对完毕，已跳过写入。")
        )
        self.assertTrue(
            _is_noop_distill_reply(
                "- **结论**：无新增 `[DECISION]`、`[CONTRACT_CHANGE]`、`[WIP]`、`[PREF]` 或 `[REF]` 高信号条目，已跳过写入。"
            )
        )

    def test_dream_prompt_injects_repo_handbooks_and_low_pass_filter_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = _setup_guard_clean_hq(tmp)
            gw_dir = Path(tmp) / "gateway-svc"
            wk_dir = Path(tmp) / "worker-svc"
            (gw_dir / "AGENTS.md").write_text("# Gateway Handbook\n", encoding="utf-8")
            (wk_dir / "CLAUDE.md").write_text("# Worker Handbook\n", encoding="utf-8")

            cfg = load_config(hq_dir)
            handbooks = _discover_repo_handbooks(cfg)
            self.assertEqual(
                handbooks,
                [
                    ("gateway-svc", (gw_dir / "AGENTS.md").resolve()),
                    ("worker-svc", (wk_dir / "CLAUDE.md").resolve()),
                ],
            )

            daemon = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=StatusAwareTerminal(reply_fn=lambda _n, _t: "DREAM_DONE"),
                channel=IndicatorFakeChannel(),
            )
            try:
                prompt, _ = daemon._build_dream_prompt(now=10000)
                self.assertIn("## 6.5 Registered Repo Handbooks (Read-Only Reference)", prompt)
                self.assertIn(str((gw_dir / "AGENTS.md").resolve()), prompt)
                self.assertIn(str((wk_dir / "CLAUDE.md").resolve()), prompt)
                self.assertIn("严禁修改业务仓文件", prompt)
                self.assertIn("滞后低通滤波", prompt)
                self.assertIn(">= 2", prompt)
                self.assertIn("固定容量水池", prompt)
                self.assertIn("HANDBOOK_DRIFT:", prompt)

                # When no repo has AGENTS.md / CLAUDE.md, section degrades cleanly to (none)
                (gw_dir / "AGENTS.md").unlink()
                (wk_dir / "CLAUDE.md").unlink()
                prompt_none, _ = daemon._build_dream_prompt(now=10001)
                self.assertIn("## 6.5 Registered Repo Handbooks (Read-Only Reference)\n(none)", prompt_none)
            finally:
                daemon.close()

    def test_run_dream_extracts_handbook_drift_alerts_into_digest_and_morning_context(self) -> None:
        self.assertEqual(DIGEST_CATEGORY_LABELS.get("handbook_drift"), "仓库手册对账提醒")

        long_detail = "gateway-svc:AGENTS.md:42 " + ("说明" * 160)
        parsed = _extract_handbook_drift_alerts(
            "\n".join(
                [
                    "已完成整理。",
                    "HANDBOOK_DRIFT: gateway-svc:AGENTS.md:12 缺少新鉴权头约束",
                    "- HANDBOOK_DRIFT: gateway-svc:AGENTS.md:12 缺少新鉴权头约束",
                    "`HANDBOOK_DRIFT: worker-svc:CLAUDE.md:8 队列重试配置冲突`",
                    f"HANDBOOK_DRIFT：{long_detail}",
                    "DREAM_DONE",
                ]
            )
        )
        self.assertEqual(len(parsed), 3)
        self.assertEqual(parsed[0], "gateway-svc:AGENTS.md:12 缺少新鉴权头约束")
        self.assertEqual(parsed[1], "worker-svc:CLAUDE.md:8 队列重试配置冲突")
        self.assertLessEqual(len(parsed[2]), 240)
        self.assertTrue(parsed[2].endswith("..."))

        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = _setup_guard_clean_hq(tmp)
            (hq_dir / "notes" / "today.md").write_text(
                "# Today WAL [UNVERIFIED / TODAY ONLY]\n\n"
                "- [PREF] (gateway-svc|explicit) 禁止直接修改默认路由端口\n",
                encoding="utf-8",
            )
            dream_reply = (
                "已核对并完成整合。\n"
                "HANDBOOK_DRIFT: gateway-svc:AGENTS.md:18 手册仍写旧端口 8080，与最新偏好冲突\n"
                "HANDBOOK_DRIFT: gateway-svc:AGENTS.md:18 手册仍写旧端口 8080，与最新偏好冲突\n"
                "DREAM_DONE"
            )
            term = StatusAwareTerminal(reply_fn=lambda _name, _text: dream_reply)
            daemon = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=term,
                channel=IndicatorFakeChannel(),
            )
            try:
                res = daemon.run_dream(now=20000, archive=False)
                self.assertTrue(res.ok)

                pending = daemon.db.list_pending_digest_items()
                drift_items = [it for it in pending if it["category"] == "handbook_drift"]
                self.assertEqual(len(drift_items), 1)
                self.assertEqual(drift_items[0]["level"], "alert")
                self.assertIn("gateway-svc:AGENTS.md:18", drift_items[0]["message"])

                ctx = daemon._collect_morning_digest_context(now=20060)
                ctx_drift = [a for a in ctx["alerts"] if a["category"] == "handbook_drift"]
                self.assertEqual(len(ctx_drift), 1)
                self.assertEqual(ctx_drift[0]["label"], "仓库手册对账提醒")
                self.assertIn("gateway-svc:AGENTS.md:18", ctx_drift[0]["message"])

                fallback = daemon._format_fallback_morning_digest(ctx)
                self.assertIn("【仓库手册对账提醒】", fallback)
                self.assertIn("gateway-svc:AGENTS.md:18", fallback)

                digest_prompt = daemon._build_morning_digest_prompt(ctx, now=20060)
                self.assertIn("【仓库手册对账提醒】", digest_prompt)
                self.assertIn("gateway-svc:AGENTS.md:18", digest_prompt)
            finally:
                daemon.close()

    def test_ephemeral_background_task_captures_screen_recreates_and_retries_once(self) -> None:
        # Verify redaction + truncation helper
        fake_key = "sk-" + "AbCdEfGh1234567890"
        summarized = _summarize_pane_screen(f"error auth token={fake_key} " + ("x" * 250), max_chars=180)
        self.assertNotIn(fake_key, summarized)
        self.assertIn("sk-***", summarized)
        self.assertLessEqual(len(summarized), 180)

        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = _setup_guard_clean_hq(tmp)
            # Case 1: First attempt stalls -> captures screen BEFORE kill, retries on new pane, succeeds
            term_recover = _EphemeralRetryTerminal(
                outcomes=[
                    RuntimeError("Herdr agent prompt failed (rc=1): agent_prompt_stalled"),
                    "recovered ephemeral reply",
                ],
                screen_by_call=[
                    "failed to construct executor: plan model not specified; check config",
                ],
            )
            daemon = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=term_recover,
                channel=FakeChannel(),
            )
            try:
                buf_out = io.StringIO()
                with patch("sys.stdout", buf_out):
                    reply = daemon._run_ephemeral_background_task(
                        "run nightly dream",
                        effort="high",
                        now=30000,
                        tag="dream",
                        retry_delay_sec=0,
                    )
                self.assertEqual(reply, "recovered ephemeral reply")
                self.assertEqual(len(term_recover.start_agent_calls), 2)
                self.assertEqual(len(term_recover.prompt_calls), 2)
                pane1 = term_recover.start_agent_calls[0]["name"]
                pane2 = term_recover.start_agent_calls[1]["name"]
                self.assertNotEqual(pane1, pane2)
                self.assertEqual(term_recover.killed_panes, [pane1, pane2])
                # Capture must occur BEFORE kill for pane1
                self.assertLess(
                    term_recover.events.index(("capture", pane1)),
                    term_recover.events.index(("kill", pane1)),
                )
                log_out = buf_out.getvalue()
                self.assertIn("plan_model_not_specified", log_out)
                self.assertIn("failed to construct executor", log_out)
            finally:
                daemon.close()

            # Case 2: Second attempt also stalls -> stops after 1 retry, raises clear error with [screen: ...]
            term_fail = _EphemeralRetryTerminal(
                outcomes=[
                    RuntimeError("attempt 1: agent_prompt_stalled"),
                    RuntimeError("attempt 2: agent_prompt_stalled"),
                    "unreachable attempt 3",
                ],
                screen_by_call=[
                    "screen 1: startup stuck",
                    "screen 2: still stuck waiting for model",
                ],
            )
            daemon2 = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=term_fail,
                channel=FakeChannel(),
            )
            try:
                with patch("sys.stdout", io.StringIO()):
                    with self.assertRaises(RuntimeError) as ctx:
                        daemon2._run_ephemeral_background_task(
                            "run nightly dream",
                            effort="high",
                            now=30100,
                            tag="dream",
                            retry_delay_sec=0,
                        )
                err_msg = str(ctx.exception)
                self.assertIn("attempt 2: agent_prompt_stalled", err_msg)
                self.assertIn("[screen: screen 2: still stuck waiting for model]", err_msg)
                self.assertEqual(len(term_fail.start_agent_calls), 2)
                self.assertEqual(len(term_fail.prompt_calls), 2)
                self.assertEqual(len(term_fail.killed_panes), 2)
            finally:
                daemon2.close()

            # Case 3: Non-unhealthy failure on first attempt -> does NOT retry, includes [screen: ...]
            term_non_unhealthy = _EphemeralRetryTerminal(
                outcomes=[
                    RuntimeError("unrelated transport error"),
                    "should never run",
                ],
                screen_by_call=[
                    "normal terminal output before transport drop",
                ],
            )
            daemon3 = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=term_non_unhealthy,
                channel=FakeChannel(),
            )
            try:
                with self.assertRaises(RuntimeError) as ctx3:
                    daemon3._run_ephemeral_background_task(
                        "run distill",
                        effort="low",
                        now=30200,
                        tag="distill",
                        retry_delay_sec=0,
                    )
                err_msg3 = str(ctx3.exception)
                self.assertIn("unrelated transport error", err_msg3)
                self.assertIn("[screen: normal terminal output before transport drop]", err_msg3)
                self.assertEqual(len(term_non_unhealthy.start_agent_calls), 1)
                self.assertEqual(len(term_non_unhealthy.prompt_calls), 1)
                self.assertEqual(len(term_non_unhealthy.killed_panes), 1)
            finally:
                daemon3.close()


if __name__ == "__main__":
    unittest.main()
