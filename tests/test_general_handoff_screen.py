"""Tests for #General on-screen handoff card rendering after /new and empty-session anti-re-clear guard."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from hq_pilot.channels.base import InboundMessage
from hq_pilot.cli import main as hq_main
from hq_pilot.config import TUNING_DESCRIPTIONS, TuningConfig, update_tuning_value
from hq_pilot.daemon import GENERAL_PANE_NAME, HQDaemon
from hq_pilot.hook_cli import handle_hook_event
from hq_pilot.terminals.base import AgentBlockedError

try:
    from tests.test_adapters_and_channels import FakeChannel
    from tests.test_general_daily_rotation import StatusAwareTerminal
    from tests.test_herdr_interactive_mode import NoHeadlessAgyAdapter
except ModuleNotFoundError:
    from test_adapters_and_channels import FakeChannel
    from test_general_daily_rotation import StatusAwareTerminal
    from test_herdr_interactive_mode import NoHeadlessAgyAdapter


class HerdrNamedStatusTerminal(StatusAwareTerminal):
    """StatusAwareTerminal reporting driver name='herdr' to exercise the 1.5s settle sleep."""

    name = "herdr"


class TestGeneralHandoffScreenAndEmptyGuard(unittest.TestCase):
    def test_tuning_flag_present_in_config_and_descriptions(self) -> None:
        self.assertIn("general_handoff_render_on_screen", TUNING_DESCRIPTIONS)
        self.assertTrue(TuningConfig().general_handoff_render_on_screen)

    def test_handoff_summary_combines_today_or_archive_wip_topics_turns_and_timers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = Path(tmp) / "acme-hq"
            hq_main(["init", str(hq_dir)])
            now = int(datetime(2026, 6, 10, 0, 30, 0).timestamp())
            yesterday_str = (datetime.fromtimestamp(now) - timedelta(days=1)).strftime("%Y-%m-%d")

            # Empty/header-only today.md -> should fall back to yesterday's archive
            (hq_dir / "notes" / "today.md").write_text(
                "# Today WAL [UNVERIFIED / TODAY ONLY]\n<!-- distill:empty -->\n",
                encoding="utf-8",
            )
            archive_dir = hq_dir / "notes" / "archive"
            archive_dir.mkdir(parents=True, exist_ok=True)
            archive_lines = [f"- [DECISION] Archive item {i}: " + ("x" * 200) for i in range(1, 16)]
            (archive_dir / f"{yesterday_str}.md").write_text(
                "# Today WAL [UNVERIFIED / TODAY ONLY]\n" + "\n".join(archive_lines) + "\n",
                encoding="utf-8",
            )

            # tasks/active-wip.md with headings + 15 lines -> headings stripped, capped at 12
            wip_lines = [f"- [WIP] Task item {i}" for i in range(1, 16)]
            (hq_dir / "tasks" / "active-wip.md").write_text(
                "# Active Cross-Repo WIP\n## Current\n<!-- comment -->\n" + "\n".join(wip_lines) + "\n",
                encoding="utf-8",
            )

            tfile = Path(tmp) / "gen_prev.jsonl"
            tfile.write_text(
                json.dumps({"type": "USER_INPUT", "content": "请总结昨晚进展"}, ensure_ascii=False)
                + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "content": "已完成灰度发布，待今日复测"}, ensure_ascii=False)
                + "\n",
                encoding="utf-8",
            )

            term = StatusAwareTerminal()
            daemon = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=term,
                channel=FakeChannel(),
            )
            try:
                gen = daemon._ensure_general_session(now - 7200)
                daemon.db.update_session(
                    gen["session_key"],
                    transcript_path=str(tfile),
                    turn_count=3,
                )
                daemon.db.create_session(
                    "task:gateway-svc:auth-fix:100",
                    "TOPIC",
                    "agy",
                    status="active",
                    pane_name="hq-auth-fix",
                    branch_name="hq/auth-fix",
                    now=now - 3600,
                )
                daemon.db.create_timer(
                    reason="上午复查镜像构建",
                    fire_at=now + 3600,
                    kind="once",
                    session_key=gen["session_key"],
                    now=now - 3600,
                )

                summary = daemon._build_general_handoff_summary(
                    daemon.db.get_session(gen["session_key"]), now
                )
                # Section order: progress -> WIP/topics -> recent context -> timers
                idx_prog = summary.index("### 昨日/当日研发推进")
                idx_wip = summary.index("### 当前在途任务")
                idx_ctx = summary.index("### 上一轮总管会话最近上下文")
                idx_tm = summary.index("### 当前待触发定时器")
                self.assertLess(idx_prog, idx_wip)
                self.assertLess(idx_wip, idx_ctx)
                self.assertLess(idx_ctx, idx_tm)

                # Archive fallback capped at 12 lines & clipped
                self.assertIn("Archive item 1:", summary)
                self.assertIn("Archive item 12:", summary)
                self.assertNotIn("Archive item 13:", summary)
                self.assertIn("...", summary)

                # Active WIP headings excluded and capped at 12 lines + active topic included
                self.assertNotIn("# Active Cross-Repo WIP", summary)
                self.assertNotIn("## Current", summary)
                self.assertIn("Task item 1", summary)
                self.assertIn("Task item 12", summary)
                self.assertNotIn("Task item 13", summary)
                self.assertIn("task:gateway-svc:auth-fix:100", summary)

                # Recent context & timer included
                self.assertIn("已完成灰度发布，待今日复测", summary)
                self.assertIn("上午复查镜像构建", summary)

                # When notes/today.md IS substantive, it takes precedence over archive
                (hq_dir / "notes" / "today.md").write_text(
                    "# Today WAL [UNVERIFIED / TODAY ONLY]\n- [WIP] Today fresh milestone\n",
                    encoding="utf-8",
                )
                summary_today = daemon._build_general_handoff_summary(
                    daemon.db.get_session(gen["session_key"]), now
                )
                self.assertIn("Today fresh milestone", summary_today)
                self.assertNotIn("Archive item 1:", summary_today)
            finally:
                daemon.close()

    def test_rotation_renders_silent_on_screen_card_with_meta_isolation_and_zero_channel_push(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = Path(tmp) / "acme-hq"
            hq_main(["init", str(hq_dir)])
            now = int(datetime(2026, 6, 10, 1, 0, 0).timestamp())

            (hq_dir / "notes" / "today.md").write_text(
                "# Today WAL [UNVERIFIED / TODAY ONLY]\n- [DECISION] 完成接口重构与冒烟测试\n",
                encoding="utf-8",
            )
            (hq_dir / "tasks" / "active-wip.md").write_text(
                "# Active Cross-Repo WIP\n- [WIP] 等待次日性能回归验收\n",
                encoding="utf-8",
            )
            tfile = Path(tmp) / "gen1.jsonl"
            tfile.write_text(
                json.dumps({"type": "USER_INPUT", "content": "收尾如何？"}, ensure_ascii=False)
                + "\n"
                + json.dumps({"type": "PLANNER_RESPONSE", "content": "接口已就绪，明天跑性能回归"}, ensure_ascii=False)
                + "\n",
                encoding="utf-8",
            )

            observed_during_prompt = {}
            ch = FakeChannel()
            daemon_holder = {}

            def _inspect_and_reply(pane_name: str, prompt_text: str) -> str:
                d = daemon_holder["daemon"]
                observed_during_prompt["daemon_waiting"] = d.db.get_meta("daemon_waiting:general:2")
                observed_during_prompt["daemon_waiting_pane"] = d.db.get_meta(
                    f"daemon_waiting_pane:{pane_name}"
                )
                observed_during_prompt["last_input_origin"] = d.db.get_meta(
                    "last_input_origin:general:2"
                )
                # Simulate Stop hook firing during prompt_agent and bumping turn_count + last_reply
                d.db.update_session("general:2", turn_count=1)
                d.db.set_meta("last_reply:general:2", "一、上轮/昨日推进\n...", now=now)
                d.db.set_meta(f"last_reply_pane:{pane_name}", "一、上轮/昨日推进\n...", now=now)
                return "一、上轮/昨日推进\n- 完成接口重构"

            term = HerdrNamedStatusTerminal(reply_fn=_inspect_and_reply)
            term.set_pane(GENERAL_PANE_NAME, status="idle")
            daemon = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=term,
                channel=ch,
            )
            daemon_holder["daemon"] = daemon
            try:
                gen1 = daemon._ensure_general_session(now - 7200)
                daemon.db.update_session(
                    gen1["session_key"],
                    transcript_path=str(tfile),
                    turn_count=5,
                )

                with patch("hq_pilot.daemon.time.sleep") as mock_sleep:
                    rotated = daemon.rotate_general_session(now=now, force=False, reason="night")

                self.assertTrue(rotated)
                mock_sleep.assert_called_once_with(1.5)

                # Sent /new then prompt_agent with wait=True
                self.assertEqual(
                    term.sent_texts[0],
                    {"name": GENERAL_PANE_NAME, "text": "/new", "enter": True},
                )
                self.assertEqual(len(term.prompt_calls), 1)
                call = term.prompt_calls[0]
                self.assertEqual(call["name"], GENERAL_PANE_NAME)
                self.assertTrue(call["wait"])
                self.assertIn("上轮工作交接状态", call["text"])
                self.assertIn("一、上轮/昨日推进", call["text"])
                self.assertIn("二、当前在途任务", call["text"])
                self.assertIn("三、待办与衔接点", call["text"])
                self.assertIn("严禁调用工具", call["text"])
                self.assertIn("完成接口重构与冒烟测试", call["text"])
                self.assertIn("等待次日性能回归验收", call["text"])
                self.assertIn("接口已就绪，明天跑性能回归", call["text"])

                # Guard meta flags were set during prompt_agent (prevents hook_cli Feishu push)
                self.assertEqual(observed_during_prompt["daemon_waiting"], "1")
                self.assertEqual(observed_during_prompt["daemon_waiting_pane"], "1")
                self.assertEqual(observed_during_prompt["last_input_origin"], "local_tty")

                # All transient flags cleaned up in finally; handoff_pending cleared; turn_count reset to 0; handoff_only="1"
                self.assertIsNone(daemon.db.get_meta("daemon_waiting:general:2"))
                self.assertIsNone(daemon.db.get_meta(f"daemon_waiting_pane:{GENERAL_PANE_NAME}"))
                self.assertIsNone(daemon.db.get_meta("last_reply:general:2"))
                self.assertIsNone(daemon.db.get_meta(f"last_reply_pane:{GENERAL_PANE_NAME}"))
                self.assertIsNone(daemon.db.get_meta("last_input_origin:general:2"))
                self.assertIsNone(daemon.db.get_meta("general_handoff_pending"))
                self.assertEqual(daemon.db.get_meta("handoff_only:general:2"), "1")
                self.assertEqual(daemon.db.get_session("general:2")["turn_count"], 0)

                # Zero outbound channel messages!
                self.assertEqual(ch.sent, [])
            finally:
                daemon.close()

    def test_on_screen_render_failure_degrades_gracefully_and_keeps_pending_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = Path(tmp) / "acme-hq"
            hq_main(["init", str(hq_dir)])
            ch = FakeChannel()

            def _boom(pane_name: str, prompt_text: str) -> str:
                raise AgentBlockedError(pane_name=pane_name, detail="unexpected prompt error")

            term = StatusAwareTerminal(reply_fn=_boom)
            term.set_pane(GENERAL_PANE_NAME, status="idle")
            daemon = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=term,
                channel=ch,
            )
            try:
                gen1 = daemon._ensure_general_session(1000)
                daemon.db.update_session(gen1["session_key"], turn_count=4)

                with patch("hq_pilot.daemon.time.sleep") as mock_sleep:
                    rotated = daemon.rotate_general_session(now=2000, force=False, reason="night")

                # Non-herdr terminal never sleeps
                mock_sleep.assert_not_called()
                # Rotation itself STILL succeeds
                self.assertTrue(rotated)
                self.assertEqual(daemon.db.get_session("general:1")["status"], "sealed")
                self.assertEqual(daemon.db.get_session("general:2")["status"], "active")
                # Pending handoff preserved for next-turn fallback; handoff_only NOT set
                self.assertEqual(daemon.db.get_meta("general_handoff_pending"), "1")
                self.assertIsNone(daemon.db.get_meta("handoff_only:general:2"))
                # Transient meta cleaned up in finally
                self.assertIsNone(daemon.db.get_meta("daemon_waiting:general:2"))
                self.assertIsNone(daemon.db.get_meta(f"daemon_waiting_pane:{GENERAL_PANE_NAME}"))
                self.assertIsNone(daemon.db.get_meta("last_input_origin:general:2"))
                self.assertEqual(ch.sent, [])
            finally:
                daemon.close()

    def test_disable_render_on_screen_toggle_sends_only_slash_new(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = Path(tmp) / "acme-hq"
            hq_main(["init", str(hq_dir)])
            update_tuning_value(hq_dir, "general_handoff_render_on_screen", "false")
            term = StatusAwareTerminal()
            term.set_pane(GENERAL_PANE_NAME, status="idle")
            ch = FakeChannel()
            daemon = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=term,
                channel=ch,
            )
            try:
                gen1 = daemon._ensure_general_session(1000)
                daemon.db.update_session(gen1["session_key"], turn_count=3)
                self.assertTrue(daemon.rotate_general_session(now=2000, force=False, reason="night"))
                self.assertEqual(
                    term.sent_texts,
                    [{"name": GENERAL_PANE_NAME, "text": "/new", "enter": True}],
                )
                self.assertEqual(term.prompt_calls, [])
                self.assertEqual(daemon.db.get_meta("general_handoff_pending"), "1")
                self.assertIsNone(daemon.db.get_meta("handoff_only:general:2"))
                self.assertEqual(ch.sent, [])
            finally:
                daemon.close()

    def test_empty_session_skips_nightly_rotation_until_real_user_interaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = Path(tmp) / "acme-hq"
            hq_main(["init", str(hq_dir)])
            term = StatusAwareTerminal(reply_fn=lambda name, text: "已收到")
            term.set_pane(GENERAL_PANE_NAME, status="idle")
            ch = FakeChannel()
            daemon = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=term,
                channel=ch,
            )
            try:
                # Day 1: active session with real turns rotates and renders handoff card -> general:2 (handoff_only=1, turn_count=0)
                gen1 = daemon._ensure_general_session(1000)
                daemon.db.update_session(gen1["session_key"], turn_count=3, last_active_at=1000)
                self.assertTrue(daemon.rotate_general_session(now=5000, force=False, reason="night"))
                self.assertEqual(daemon.db.get_session("general:2")["status"], "active")
                self.assertEqual(daemon.db.get_session("general:2")["turn_count"], 0)
                self.assertEqual(daemon.db.get_meta("handoff_only:general:2"), "1")

                # Even if transcript_path was created by the handoff card render, handoff_only + turn_count==0 is still empty!
                card_tfile = Path(tmp) / "handoff_card.jsonl"
                card_tfile.write_text('{"type":"PLANNER_RESPONSE","content":"card"}\n', encoding="utf-8")
                daemon.db.update_session(
                    "general:2",
                    agent_session_id="conv-gen-2",
                    transcript_path=str(card_tfile),
                )

                term.sent_texts.clear()
                term.prompt_calls.clear()

                # Day 2 (idle day, no real user dialogue): general_rotation_due="night" MUST skip /new (0 LLM)
                day2_night = 5000 + 24 * 3600
                daemon.db.set_meta("general_rotation_due", "night", now=day2_night)
                rotated_day2 = daemon._maybe_run_due_general_rotation(day2_night + 7200)
                self.assertFalse(rotated_day2)
                self.assertIsNone(daemon.db.get_meta("general_rotation_due"))
                self.assertEqual(term.sent_texts, [])
                self.assertEqual(term.prompt_calls, [])
                self.assertEqual(daemon.db.get_session("general:2")["status"], "active")
                self.assertIsNone(daemon.db.get_session("general:3"))

                # Idle seal (>24h) also preserves handoff_only screen card
                daemon._seal_idle_general_sessions(now=day2_night + 48 * 3600)
                self.assertEqual(term.sent_texts, [])
                self.assertEqual(daemon.db.get_session("general:2")["status"], "active")

                # Day 3: Real local Herdr user prompt clears handoff_only via hook_cli, and Stop bumps turn_count
                real_tfile = Path(tmp) / "gen2_real.jsonl"
                real_tfile.write_text(
                    json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>早上好，看下状态</USER_REQUEST>"}, ensure_ascii=False)
                    + "\n"
                    + json.dumps({"type": "PLANNER_RESPONSE", "content": "一切正常"}, ensure_ascii=False)
                    + "\n",
                    encoding="utf-8",
                )
                daemon.db.update_session("general:2", transcript_path=str(real_tfile), reply_line_offset=0)
                day3_morning = day2_night + 50 * 3600
                with patch.dict(os.environ, {"HQ_SESSION_KEY": "general:2"}):
                    handle_hook_event(
                        "agy",
                        {
                            "hookEventName": "PreInvocation",
                            "conversationId": "conv-gen-2",
                            "lastUserInput": "<USER_REQUEST>早上好，看下状态</USER_REQUEST>",
                        },
                        hq_dir=hq_dir,
                        channel=ch,
                        now=day3_morning,
                    )
                    handle_hook_event(
                        "agy",
                        {
                            "hookEventName": "Stop",
                            "conversationId": "conv-gen-2",
                            "transcriptPath": str(real_tfile),
                        },
                        hq_dir=hq_dir,
                        channel=ch,
                        now=day3_morning + 5,
                    )

                self.assertIsNone(daemon.db.get_meta("handoff_only:general:2"))
                self.assertGreater(daemon.db.get_session("general:2")["turn_count"], 0)

                # Day 3 night after quiet window -> rotates normally to general:3!
                day3_night = day3_morning + 4 * 3600
                os.utime(real_tfile, (day3_morning + 5, day3_morning + 5))
                daemon.db.set_meta("general_rotation_due", "night", now=day3_night)
                self.assertTrue(daemon._maybe_run_due_general_rotation(day3_night + 7200))
                self.assertEqual(daemon.db.get_session("general:2")["status"], "sealed")
                self.assertEqual(daemon.db.get_session("general:3")["status"], "active")
                self.assertEqual(daemon.db.get_meta("handoff_only:general:3"), "1")

                # Day 4: Feishu inbound message also clears handoff_only and bumps turn_count -> next night rotates to general:4
                day4_morning = day3_night + 12 * 3600
                ch.updates.append(
                    InboundMessage(10, "c1", None, "u1", "帮我查下今天构建", message_id="m-feishu-day4")
                )
                daemon.run_once(now=day4_morning)
                self.assertIsNone(daemon.db.get_meta("handoff_only:general:3"))
                self.assertGreater(daemon.db.get_session("general:3")["turn_count"], 0)

                day4_night = day4_morning + 4 * 3600
                daemon.db.set_meta("general_rotation_due", "night", now=day4_night)
                self.assertTrue(daemon._maybe_run_due_general_rotation(day4_night + 7200))
                self.assertEqual(daemon.db.get_session("general:3")["status"], "sealed")
                self.assertEqual(daemon.db.get_session("general:4")["status"], "active")
            finally:
                daemon.close()

    def test_brand_new_empty_session_skips_nightly_rotation_while_busy_sessions_strictly_block_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = Path(tmp) / "acme-hq"
            hq_main(["init", str(hq_dir)])
            term = StatusAwareTerminal()
            term.set_pane(GENERAL_PANE_NAME, status="idle")
            daemon = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=term,
                channel=FakeChannel(),
            )
            try:
                # 1. Brand-new session (turn_count=0, transcript_path=None, size=0, no handoff_only) skips night rotation
                daemon._ensure_general_session(1000)
                daemon.db.set_meta("general_rotation_due", "night", now=5000)
                self.assertFalse(daemon._maybe_run_due_general_rotation(now=10000))
                self.assertIsNone(daemon.db.get_meta("general_rotation_due"))
                self.assertEqual(term.sent_texts, [])
                self.assertEqual(daemon.db.get_session("general:1")["status"], "active")

                # 2. Active session with real turns still strictly refuses auto /new when busy
                tfile = Path(tmp) / "active.jsonl"
                tfile.write_text('{"type":"USER_INPUT","content":"working"}\n', encoding="utf-8")
                daemon.db.update_session(
                    "general:1",
                    turn_count=4,
                    transcript_path=str(tfile),
                    reply_line_offset=0,
                    last_active_at=1000,
                )
                os.utime(tfile, (1000, 1000))
                daemon.db.set_meta("general_rotation_due", "night", now=5000)

                # 2a. Pane working
                term.set_pane(GENERAL_PANE_NAME, status="working")
                self.assertFalse(daemon._maybe_run_due_general_rotation(now=10000))
                self.assertEqual(daemon.db.get_meta("general_rotation_due"), "night")

                # 2b. Pane blocked
                term.set_pane(GENERAL_PANE_NAME, status="blocked")
                self.assertFalse(daemon._maybe_run_due_general_rotation(now=10000))
                self.assertEqual(daemon.db.get_meta("general_rotation_due"), "night")

                # 2c. Transcript active (background subagent writing after Stop)
                term.set_pane(GENERAL_PANE_NAME, status="idle")
                os.utime(tfile, (9980, 9980))
                daemon.db.set_meta("last_stop_mtime:general:1", "9900", now=9900)
                self.assertFalse(daemon._maybe_run_due_general_rotation(now=10000))
                self.assertEqual(daemon.db.get_meta("general_rotation_due"), "night")

                # 2d. Queued channel message
                os.utime(tfile, (1000, 1000))
                daemon.db.set_meta("last_stop_mtime:general:1", "1000", now=1000)
                daemon.db.enqueue_event(
                    source="channel",
                    dedupe_key="ch:busy-guard:1",
                    priority=10,
                    available_at=10000,
                    payload={"text": "排队消息", "thread_id": None, "received_at": 10000},
                    now=10000,
                )
                self.assertFalse(daemon._maybe_run_due_general_rotation(now=10000))
                self.assertEqual(daemon.db.get_meta("general_rotation_due"), "night")
                self.assertEqual(term.sent_texts, [])
                self.assertEqual(daemon.db.get_session("general:1")["status"], "active")
            finally:
                daemon.close()


if __name__ == "__main__":
    unittest.main()
