"""Tests for zero-idle-burn distill triggers, 30-min cooldown batching, nightly 0-LLM gate, and PermissionError safety."""

from datetime import datetime
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from hq_pilot.agents.agy import AgyAdapter
from hq_pilot.cli import main as hq_main
from hq_pilot.daemon import GENERAL_PANE_NAME, HQDaemon, _clean_wal_text
from hq_pilot.db import HQDatabase
from hq_pilot.gatekeeper import (
    collect_distill_slices,
    request_distill_trigger,
    scan_distill_candidates,
    scan_repo_commits,
)
from hq_pilot.hook_cli import handle_hook_event
from hq_pilot.terminals.base import PaneInfo

try:
    from tests.test_archiver_resume_cursors import _init_git_repo
    from tests.test_dream_and_distill_hardening import _setup_guard_clean_hq
    from tests.test_v2_interaction_flows import (
        IndicatorFakeChannel,
        NoHeadlessAgyAdapter,
        StatusAwareTerminal,
    )
except ModuleNotFoundError:
    from test_archiver_resume_cursors import _init_git_repo
    from test_dream_and_distill_hardening import _setup_guard_clean_hq
    from test_v2_interaction_flows import (
        IndicatorFakeChannel,
        NoHeadlessAgyAdapter,
        StatusAwareTerminal,
    )


def _write_turns(path: Path, pairs: list[tuple[str, str]], extra_tool_lines: int = 0) -> None:
    lines: list[str] = []
    for role, content in pairs:
        lines.append(json.dumps({"role": role, "content": content}, ensure_ascii=False))
    for i in range(extra_tool_lines):
        lines.append(json.dumps({"type": "TOOL_CALL", "name": f"read_file_{i}"}, ensure_ascii=False))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _append_turns(path: Path, pairs: list[tuple[str, str]]) -> None:
    with path.open("a", encoding="utf-8") as fh:
        for role, content in pairs:
            fh.write(json.dumps({"role": role, "content": content}, ensure_ascii=False) + "\n")


def _git_commit_at(repo_dir: Path, rel_path: str, content: str, msg: str, commit_ts: int) -> None:
    target = repo_dir / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    env = dict(os.environ)
    env["GIT_AUTHOR_DATE"] = f"@{commit_ts} +0000"
    env["GIT_COMMITTER_DATE"] = f"@{commit_ts} +0000"
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True, env=env)
    subprocess.run(
        ["git", "commit", "-m", msg],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )


class TestDistillCooldownAndNightlyGate(unittest.TestCase):
    def test_default_idle_polling_disabled_zero_distill_zero_llm(self) -> None:
        """With default distill_idle_enabled=False, repeated idle ticks enqueue 0 distill events and invoke 0 LLM."""
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = _setup_guard_clean_hq(tmp)
            t1 = Path(tmp) / "idle_sess.jsonl"
            _write_turns(
                t1,
                [("user" if i % 2 == 0 else "assistant", f"substantive work item #{i} " + "x" * 60) for i in range(10)],
            )
            term = StatusAwareTerminal(reply_fn=lambda name, text: "- [DECISION] should never run")
            daemon = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=term,
                channel=IndicatorFakeChannel(),
            )
            try:
                self.assertFalse(daemon.config.tuning.distill_idle_enabled)
                base_ts = int(datetime(2026, 11, 26, 11, 0, 0).timestamp())
                daemon.db.set_meta("last_digest_date", "2026-11-26", now=base_ts)
                daemon.db.create_session(
                    "s-idle",
                    "TOPIC",
                    "agy",
                    status="active",
                    agent_session_id="conv-idle-1",
                    transcript_path=str(t1),
                    now=base_ts,
                )
                for tick_ts in (base_ts + 30 * 60, base_ts + 70 * 60, base_ts + 180 * 60):
                    s = daemon.run_once(now=tick_ts)
                    self.assertEqual(s.distill_enqueued, 0)
                    self.assertEqual(s.events_processed, 0)
                self.assertEqual(term.start_agent_calls, [])
                self.assertEqual(
                    daemon.cursors.get_transcript_cursor("conv-idle-1")["last_summarized_line"],
                    0,
                )
            finally:
                daemon.close()

    def test_trigger1_after_agent_hook_water_meter_substantive_vs_chatter(self) -> None:
        """AfterAgent stop hook ignores short chatter and HQ_EPHEMERAL, triggers on >=8 turns with >=400 chars or tool steps, and short-circuits when dirty."""
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = _setup_guard_clean_hq(tmp)
            ch = IndicatorFakeChannel()

            # 1. 8 short chatter turns (<400 chars, no tool steps) -> does NOT trigger
            t_chat = Path(tmp) / "chat.jsonl"
            _write_turns(t_chat, [("user" if i % 2 == 0 else "assistant", "ok") for i in range(8)])
            handle_hook_event(
                "agy",
                {
                    "hookEventName": "Stop",
                    "conversation_id": "conv-chat",
                    "transcript_path": str(t_chat),
                },
                hq_dir=hq_dir,
                channel=ch,
                now=1000,
            )
            db = HQDatabase(hq_dir / ".hq" / "runtime.sqlite")
            try:
                self.assertIsNone(db.get_meta("distill_dirty"))
            finally:
                db.close()

            # 2. HQ_EPHEMERAL=1 -> never triggers even with huge substantive transcript
            t_eph = Path(tmp) / "eph.jsonl"
            _write_turns(
                t_eph,
                [("user" if i % 2 == 0 else "assistant", "detailed architecture note " * 5) for i in range(10)],
                extra_tool_lines=3,
            )
            with patch.dict(os.environ, {"HQ_EPHEMERAL": "1"}, clear=False):
                handle_hook_event(
                    "agy",
                    {
                        "hookEventName": "Stop",
                        "conversation_id": "conv-eph",
                        "transcript_path": str(t_eph),
                    },
                    hq_dir=hq_dir,
                    channel=ch,
                    now=1010,
                )
            db = HQDatabase(hq_dir / ".hq" / "runtime.sqlite")
            try:
                self.assertIsNone(db.get_meta("distill_dirty"))
            finally:
                db.close()

            # 3. 8 short turns WITH tool steps ((total_lines - from_line) > len(turns)) -> triggers!
            t_tools = Path(tmp) / "tools.jsonl"
            _write_turns(
                t_tools,
                [("user" if i % 2 == 0 else "assistant", "step") for i in range(8)],
                extra_tool_lines=2,
            )
            handle_hook_event(
                "agy",
                {
                    "hookEventName": "Stop",
                    "conversation_id": "conv-tools",
                    "transcript_path": str(t_tools),
                },
                hq_dir=hq_dir,
                channel=ch,
                now=1020,
            )
            db = HQDatabase(hq_dir / ".hq" / "runtime.sqlite")
            try:
                self.assertEqual(db.get_meta("distill_dirty"), "1")
                self.assertIn("hook_stop:local:conv-tools", db.get_meta("distill_dirty_reasons") or "")
            finally:
                db.close()

            # 4. Short-circuit when distill_dirty == "1": second stop hook does not re-read for distill check
            with patch("hq_pilot.hook_cli.CursorStore") as mock_cursor_cls:
                handle_hook_event(
                    "agy",
                    {
                        "hookEventName": "Stop",
                        "conversation_id": "conv-tools",
                        "transcript_path": str(t_tools),
                    },
                    hq_dir=hq_dir,
                    channel=ch,
                    now=1030,
                )
                mock_cursor_cls.assert_not_called()

            # 5. Clear dirty and verify >=8 turns with >=400 chars (no tool steps) triggers & executes immediately on run_once
            db = HQDatabase(hq_dir / ".hq" / "runtime.sqlite")
            try:
                db.delete_meta("distill_dirty")
                db.delete_meta("distill_dirty_reasons")
            finally:
                db.close()

            t_long = Path(tmp) / "long.jsonl"
            _write_turns(
                t_long,
                [("user" if i % 2 == 0 else "assistant", f"decision detail #{i} " + "a" * 60) for i in range(8)],
            )
            handle_hook_event(
                "agy",
                {
                    "hookEventName": "Stop",
                    "conversation_id": "conv-long",
                    "transcript_path": str(t_long),
                },
                hq_dir=hq_dir,
                channel=ch,
                now=1040,
            )
            term = StatusAwareTerminal(reply_fn=lambda name, text: "- [DECISION] captured from hook trigger")
            daemon = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=term,
                channel=ch,
            )
            try:
                self.assertEqual(daemon.db.get_meta("distill_dirty"), "1")
                s = daemon.run_once(now=1050)
                self.assertEqual(s.distill_enqueued, 1)
                distill_starts = [c for c in term.start_agent_calls if c["name"].startswith("hq-bg-distill-")]
                self.assertEqual(len(distill_starts), 1)
                self.assertEqual(daemon.cursors.get_transcript_cursor("conv-long")["last_summarized_line"], 8)
                self.assertIn("captured from hook trigger", (hq_dir / "notes" / "today.md").read_text(encoding="utf-8"))
            finally:
                daemon.close()

    def test_trigger2_git_commit_non_watched_path_triggers_distill_and_keeps_return_semantics(self) -> None:
        """Any new commit on a registered repo sets distill_dirty even if not in watch_paths, without changing scan_repo_commits return value."""
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = _setup_guard_clean_hq(tmp)
            gw_dir = Path(tmp) / "gateway-svc"
            # Commit initial fixture files so repo starts clean for scan_repo_commits
            _git_commit_at(gw_dir, "api/router.py", "def route(): pass\n", "seed router", commit_ts=900)
            tfile = Path(tmp) / "gen.jsonl"
            _write_turns(tfile, [("user", "finish docs"), ("assistant", "committed docs")])

            term = StatusAwareTerminal(reply_fn=lambda name, text: "- [DECISION] post-commit distill")
            daemon = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=term,
                channel=IndicatorFakeChannel(),
            )
            try:
                daemon.db.create_session(
                    "general:1",
                    "GENERAL",
                    "agy",
                    status="active",
                    agent_session_id="conv-git-1",
                    transcript_path=str(tfile),
                    now=1000,
                )
                # First scan initializes git_heads cursor without setting distill_dirty
                enq0 = scan_repo_commits(daemon.config, daemon.cursors, daemon.db, now=1000)
                self.assertEqual(enq0, [])
                self.assertIsNone(daemon.db.get_meta("distill_dirty"))

                # Commit on non-watched path (docs/changelog.md)
                _git_commit_at(gw_dir, "docs/changelog.md", "v2\n", "docs update", commit_ts=1050)
                enq1 = scan_repo_commits(daemon.config, daemon.cursors, daemon.db, now=2000)
                self.assertEqual(enq1, [])  # Return semantics unchanged!
                self.assertEqual(daemon.db.get_meta("distill_dirty"), "1")
                self.assertIn("git_commit:gateway-svc:", daemon.db.get_meta("distill_dirty_reasons") or "")

                # Leading-edge flush immediately runs 1 batched distill on run_once
                s = daemon.run_once(now=2005)
                self.assertEqual(s.distill_enqueued, 1)
                distill_starts = [c for c in term.start_agent_calls if c["name"].startswith("hq-bg-distill-")]
                self.assertEqual(len(distill_starts), 1)
                self.assertEqual(daemon.cursors.get_transcript_cursor("conv-git-1")["last_summarized_line"], 2)
            finally:
                daemon.close()

    def test_trigger3_seal_rotate_and_manual_pane_close_all_trigger_distill(self) -> None:
        """seal_session, rotate_general_session, and manual Herdr pane exit/unbind each set distill_dirty and flush immediately."""
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = _setup_guard_clean_hq(tmp)
            t_topic = Path(tmp) / "topic.jsonl"
            t_gen = Path(tmp) / "gen.jsonl"
            t_manual = Path(tmp) / "manual.jsonl"
            _write_turns(t_topic, [("user", "done topic"), ("assistant", "sealed")])
            _write_turns(t_gen, [("user", "rotate me"), ("assistant", "rotated")])
            _write_turns(t_manual, [("user", "manual work"), ("assistant", "done manual")])

            term = StatusAwareTerminal(reply_fn=lambda name, text: "- [DECISION] trigger3 summary")
            daemon = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=term,
                channel=IndicatorFakeChannel(),
            )
            try:
                # 1. seal_session trigger
                daemon.db.create_session(
                    "task:gateway-svc:feat-a:100",
                    "TOPIC",
                    "agy",
                    status="active",
                    agent_session_id="conv-t3-seal",
                    transcript_path=str(t_topic),
                    now=1000,
                )
                daemon.seal_session("task:gateway-svc:feat-a:100", now=1010)
                self.assertEqual(daemon.db.get_meta("distill_dirty"), "1")
                self.assertIn("seal:task:gateway-svc:feat-a:100", daemon.db.get_meta("distill_dirty_reasons") or "")
                daemon.run_once(now=1020)
                self.assertEqual(daemon.cursors.get_transcript_cursor("conv-t3-seal")["last_summarized_line"], 2)

                # 2. rotate_general_session trigger (after cooldown expires at 1020 + 1800)
                gen = daemon._ensure_general_session(1020)
                daemon.db.update_session(
                    gen["session_key"],
                    agent_session_id="conv-t3-gen",
                    transcript_path=str(t_gen),
                )
                term.set_pane(GENERAL_PANE_NAME, status="idle")
                rotated = daemon.rotate_general_session(now=3000, force=True, reason="size")
                self.assertTrue(rotated)
                self.assertEqual(daemon.db.get_meta("distill_dirty"), "1")
                self.assertIn("rotate:general:1", daemon.db.get_meta("distill_dirty_reasons") or "")
                daemon.run_once(now=3010)
                self.assertEqual(daemon.cursors.get_transcript_cursor("conv-t3-gen")["last_summarized_line"], 2)

                # 3. manual Herdr pane exit/unbind trigger (after cooldown expires at 3010 + 1800)
                daemon.db.create_session(
                    "local:conv-t3-manual",
                    "LOCAL",
                    "agy",
                    status="pinned",
                    pinned=True,
                    agent_session_id="conv-t3-manual",
                    transcript_path=str(t_manual),
                    now=4000,
                )
                daemon.db.set_meta(
                    "herdr_manual_pane:w9:p1",
                    json.dumps(
                        {
                            "pane_id": "w9:p1",
                            "workspace_id": "w9",
                            "conversation_id": "conv-t3-manual",
                            "session_key": "local:conv-t3-manual",
                            "cwd": str(hq_dir),
                            "updated_at": 4000,
                        }
                    ),
                    now=4000,
                )
                # First tick sees manual pane live
                term.panes["manual-side"] = PaneInfo(
                    name="manual-side",
                    cwd=str(hq_dir),
                    status="idle",
                    agent_live=True,
                    pane_id="w9:p1",
                    workspace_id="w9",
                )
                daemon.run_once(now=5000)
                self.assertIsNone(daemon.db.get_meta("distill_dirty"))
                # Pane exits -> next tick unbinds + sets distill_dirty + flushes immediately!
                term.panes["manual-side"] = PaneInfo(
                    name="manual-side",
                    cwd=str(hq_dir),
                    status="exited",
                    agent_live=False,
                    pane_id="w9:p1",
                    workspace_id="w9",
                )
                daemon.run_once(now=5010)
                self.assertIsNone(daemon.db.get_meta("herdr_manual_pane:w9:p1"))
                self.assertEqual(daemon.cursors.get_transcript_cursor("conv-t3-manual")["last_summarized_line"], 2)
                distill_starts = [c for c in term.start_agent_calls if c["name"].startswith("hq-bg-distill-")]
                self.assertEqual(len(distill_starts), 3)
            finally:
                daemon.close()

    def test_cooldown_30m_state_machine_and_multi_session_single_batch(self) -> None:
        """Verify IDLE -> DISTILLING -> COOLDOWN -> COOLDOWN_DIRTY -> (30m single batch) -> COOLDOWN -> IDLE, with multi-session single-pane batching and NOOP safety."""
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = _setup_guard_clean_hq(tmp)
            t_gen = Path(tmp) / "gen.jsonl"
            t_loc = Path(tmp) / "loc.jsonl"
            _write_turns(t_gen, [("user", "gen turn 1"), ("assistant", "gen ans 1")])
            _write_turns(t_loc, [("user", "loc turn 1"), ("assistant", "loc ans 1")])

            replies = iter([
                "- [DECISION] Batch #1 from general + local",
                "NOOP",
            ])
            term = StatusAwareTerminal(reply_fn=lambda name, text: next(replies))
            daemon = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=term,
                channel=IndicatorFakeChannel(),
            )
            try:
                base_ts = int(datetime(2026, 11, 26, 10, 0, 0).timestamp())
                daemon.db.set_meta("last_digest_date", "2026-11-26", now=base_ts)
                daemon.db.create_session(
                    "general:1",
                    "GENERAL",
                    "agy",
                    status="active",
                    agent_session_id="conv-gen-batch",
                    transcript_path=str(t_gen),
                    now=base_ts,
                )
                daemon.db.create_session(
                    "local:conv-loc-batch",
                    "LOCAL",
                    "agy",
                    status="pinned",
                    pinned=True,
                    agent_session_id="conv-loc-batch",
                    transcript_path=str(t_loc),
                    now=base_ts,
                )

                # State: IDLE -> 0 LLM
                self.assertEqual(daemon.run_once(now=base_ts + 600).distill_enqueued, 0)
                self.assertEqual(term.start_agent_calls, [])

                # Leading-edge trigger at t0 -> merges BOTH sessions into strictly 1 hq-bg-distill pane!
                t0 = base_ts + 3600
                request_distill_trigger(daemon.db, reason="hook_stop:general:1", now=t0)
                s1 = daemon.run_once(now=t0)
                self.assertEqual(s1.distill_enqueued, 1)
                self.assertEqual(s1.events_processed, 1)
                self.assertEqual(len(term.start_agent_calls), 1)
                self.assertTrue(term.start_agent_calls[0]["name"].startswith("hq-bg-distill-"))

                # Prompt contains both sessions batched
                p1 = (hq_dir / ".hq" / "prompts" / f"distill-{t0}.md").read_text(encoding="utf-8")
                self.assertIn("conv-gen-batch", p1)
                self.assertIn("conv-loc-batch", p1)
                self.assertIn('"batched": true', p1)

                # Both cursors advanced, sessions_since_dream == 1, cooldown set to t0 + 1800
                self.assertEqual(daemon.cursors.get_transcript_cursor("conv-gen-batch")["last_summarized_line"], 2)
                self.assertEqual(daemon.cursors.get_transcript_cursor("conv-loc-batch")["last_summarized_line"], 2)
                self.assertEqual(daemon.db.get_meta("sessions_since_dream"), "1")
                self.assertEqual(daemon.db.get_meta("distill_cooldown_until"), str(t0 + 1800))
                self.assertIsNone(daemon.db.get_meta("distill_dirty"))

                # State: COOLDOWN -> COOLDOWN_DIRTY (multiple triggers inside 30m coalesce, 0 LLM until t0+1800)
                _append_turns(t_gen, [("user", "gen turn 2"), ("assistant", "gen ans 2")])
                _append_turns(t_loc, [("user", "loc turn 2"), ("assistant", "loc ans 2")])
                request_distill_trigger(daemon.db, reason="git_commit:gateway-svc:aaaa1111", now=t0 + 300)
                request_distill_trigger(daemon.db, reason="hook_stop:local:conv-loc-batch", now=t0 + 600)
                request_distill_trigger(daemon.db, reason="git_commit:gateway-svc:aaaa1111", now=t0 + 700)  # deduped

                for mid_ts in (t0 + 600, t0 + 1200, t0 + 1799):
                    sm = daemon.run_once(now=mid_ts)
                    self.assertEqual(sm.distill_enqueued, 0)
                    self.assertEqual(len(term.start_agent_calls), 1)
                    self.assertEqual(daemon.db.get_meta("distill_dirty"), "1")

                # Cooldown expires at t0 + 1800 -> strictly 1 batched distill runs (this one replies NOOP)
                s2 = daemon.run_once(now=t0 + 1800)
                self.assertEqual(s2.distill_enqueued, 1)
                self.assertEqual(len(term.start_agent_calls), 2)
                self.assertEqual(daemon.cursors.get_transcript_cursor("conv-gen-batch")["last_summarized_line"], 4)
                self.assertEqual(daemon.cursors.get_transcript_cursor("conv-loc-batch")["last_summarized_line"], 4)
                # NOOP did NOT increment sessions_since_dream (still 1)
                self.assertEqual(daemon.db.get_meta("sessions_since_dream"), "1")
                self.assertEqual(daemon.db.get_meta("distill_cooldown_until"), str(t0 + 3600))
                self.assertIsNone(daemon.db.get_meta("distill_dirty"))

                # After second cooldown expires with NO new trigger -> IDLE, 0 LLM
                for idle_ts in (t0 + 2500, t0 + 3600, t0 + 7200):
                    si = daemon.run_once(now=idle_ts)
                    self.assertEqual(si.distill_enqueued, 0)
                    self.assertEqual(len(term.start_agent_calls), 2)

                # Trigger with 0 unsummarized turns -> 0 LLM, does NOT extend cooldown
                request_distill_trigger(daemon.db, reason="seal:general:1", now=t0 + 8000)
                s_empty = daemon.run_once(now=t0 + 8000)
                self.assertEqual(s_empty.distill_enqueued, 0)
                self.assertEqual(len(term.start_agent_calls), 2)
                self.assertEqual(daemon.db.get_meta("distill_cooldown_until"), str(t0 + 3600))
                self.assertIsNone(daemon.db.get_meta("distill_dirty"))
            finally:
                daemon.close()

    def test_nightly_multi_day_idle_zero_llm_zero_empty_archive_zero_empty_commit(self) -> None:
        """Multiple consecutive idle nights at 23:30 perform 0 LLM calls, create 0 empty archives, do not advance last_dream_success_at, and make 0 empty git commits."""
        self.assertEqual(_clean_wal_text("# Today WAL [UNVERIFIED / TODAY ONLY]\n\n<!-- note -->\n"), "")
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = _setup_guard_clean_hq(tmp)
            # Initialize HQ workspace as a git repo so sync_hq_repo can be verified for 0 empty commits
            subprocess.run(["git", "init", "-b", "main"], cwd=str(hq_dir), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(hq_dir), check=True)
            subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(hq_dir), check=True)
            subprocess.run(["git", "add", "-A"], cwd=str(hq_dir), check=True)
            subprocess.run(["git", "commit", "-m", "initial hq"], cwd=str(hq_dir), check=True, capture_output=True)

            def _commit_count() -> int:
                out = subprocess.run(
                    ["git", "rev-list", "--count", "HEAD"],
                    cwd=str(hq_dir),
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()
                return int(out)

            initial_commits = _commit_count()
            # Add an HTML comment line to today.md to prove _clean_wal_text ignores template + comments
            (hq_dir / "notes" / "today.md").write_text(
                "# Today WAL [UNVERIFIED / TODAY ONLY]\n\n<!-- automated placeholder -->\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "notes/today.md"], cwd=str(hq_dir), check=True)
            subprocess.run(["git", "commit", "-m", "placeholder"], cwd=str(hq_dir), check=True, capture_output=True)
            initial_commits = _commit_count()

            term = StatusAwareTerminal(reply_fn=lambda name, text: "DREAM_DONE")
            daemon = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=term,
                channel=IndicatorFakeChannel(),
            )
            try:
                for day in (25, 26, 27):
                    ts = int(datetime(2026, 11, day, 23, 30, 0).timestamp())
                    daemon.run_nightly_pipeline(now=ts)
                    self.assertEqual(term.start_agent_calls, [])
                    self.assertEqual(daemon.db.get_meta("last_dream_status"), "skipped_no_activity")
                    self.assertIsNone(daemon.db.get_meta("last_dream_success_at"))
                    self.assertIsNone(daemon.db.get_meta("last_dream_at"))
                    self.assertEqual(list((hq_dir / "notes" / "archive").glob("*.md")), [])
                    self.assertEqual(_commit_count(), initial_commits)

                # Direct run_dream() returns skipped=True
                res = daemon.run_dream(now=int(datetime(2026, 11, 28, 23, 30, 0).timestamp()))
                self.assertTrue(res.ok)
                self.assertTrue(res.skipped)
                self.assertFalse(res.archived)
                self.assertEqual(res.reply, "")
                self.assertEqual(term.start_agent_calls, [])
            finally:
                daemon.close()

    def test_nightly_wakes_up_after_idle_days_on_commit_wal_or_failed_retry_and_batches_step0(self) -> None:
        """After idle days, Dreaming wakes up on a new repo commit, substantive WAL, or prior failed dream retry; Step 0 batches multi-session turns into 1 distill."""
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = _setup_guard_clean_hq(tmp)
            gw_dir = Path(tmp) / "gateway-svc"
            t1 = Path(tmp) / "s1.jsonl"
            t2 = Path(tmp) / "s2.jsonl"
            _write_turns(t1, [("user", "s1 late msg"), ("assistant", "s1 late ans")])
            _write_turns(t2, [("user", "s2 late msg"), ("assistant", "s2 late ans")])

            # Seed Day 1 commit BEFORE Day 1 dream
            day1_ts = int(datetime(2026, 11, 20, 23, 30, 0).timestamp())
            _git_commit_at(gw_dir, "api/router.py", "def route(): return 1\n", "day1", commit_ts=day1_ts - 3600)
            wk_dir = Path(tmp) / "worker-svc"
            _git_commit_at(wk_dir, "jobs/runner.py", "def run(): return 1\n", "day1", commit_ts=day1_ts - 3600)

            term = StatusAwareTerminal(
                reply_fn=lambda name, text: (
                    "DREAM_DONE"
                    if name.startswith("hq-bg-dream-")
                    else "- [DECISION] Step 0 batched nightly summary"
                )
            )
            daemon = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=term,
                channel=IndicatorFakeChannel(),
            )
            try:
                # Baseline: Day 1 dream succeeded at day1_ts
                daemon.db.set_meta("last_dream_success_at", str(day1_ts), now=day1_ts)
                daemon.db.set_meta("last_dream_at", str(day1_ts), now=day1_ts)

                # Day 2 idle -> skipped (0 LLM)
                day2_ts = int(datetime(2026, 11, 21, 23, 30, 0).timestamp())
                daemon.run_nightly_pipeline(now=day2_ts)
                self.assertEqual(term.start_agent_calls, [])
                self.assertEqual(daemon.db.get_meta("last_dream_status"), "skipped_no_activity")
                self.assertEqual(daemon.db.get_meta("last_dream_success_at"), str(day1_ts))

                # Day 3: New commit on gateway-svc with timestamp > day1_ts (today.md still template-only!)
                day3_ts = int(datetime(2026, 11, 22, 23, 30, 0).timestamp())
                _git_commit_at(gw_dir, "api/router.py", "def route(): return 2\n", "day3 feature", commit_ts=day3_ts - 1800)
                daemon.run_nightly_pipeline(now=day3_ts)
                dream_calls = [c for c in term.start_agent_calls if c["name"].startswith("hq-bg-dream-")]
                self.assertEqual(len(dream_calls), 1)
                self.assertEqual(daemon.db.get_meta("last_dream_status"), "ok")
                self.assertEqual(daemon.db.get_meta("last_dream_success_at"), str(day3_ts))
                # Because today.md had no substantive content, NO empty archive file was written!
                self.assertFalse((hq_dir / "notes" / "archive" / "2026-11-22.md").exists())

                # Day 4: Two sessions have unsummarized turns -> Step 0 batches BOTH into strictly 1 distill, then Dreaming runs & archives WAL
                daemon.db.create_session(
                    "general:1",
                    "GENERAL",
                    "agy",
                    status="active",
                    agent_session_id="conv-n-1",
                    transcript_path=str(t1),
                    now=day3_ts + 100,
                )
                daemon.db.create_session(
                    "local:conv-n-2",
                    "LOCAL",
                    "agy",
                    status="pinned",
                    pinned=True,
                    agent_session_id="conv-n-2",
                    transcript_path=str(t2),
                    now=day3_ts + 100,
                )
                day4_ts = int(datetime(2026, 11, 23, 23, 30, 0).timestamp())
                daemon.run_nightly_pipeline(now=day4_ts)
                distill_calls = [c for c in term.start_agent_calls if c["name"].startswith("hq-bg-distill-")]
                dream_calls = [c for c in term.start_agent_calls if c["name"].startswith("hq-bg-dream-")]
                self.assertEqual(len(distill_calls), 1)
                self.assertEqual(len(dream_calls), 2)
                self.assertEqual(daemon.cursors.get_transcript_cursor("conv-n-1")["last_summarized_line"], 2)
                self.assertEqual(daemon.cursors.get_transcript_cursor("conv-n-2")["last_summarized_line"], 2)
                self.assertTrue((hq_dir / "notes" / "archive" / "2026-11-23.md").exists())

                # Day 5: Dream fails (no DREAM_DONE) -> sets last_dream_attempt_at > last_dream_success_at & status='failed'
                day5_ts = int(datetime(2026, 11, 24, 23, 30, 0).timestamp())
                (hq_dir / "notes" / "today.md").write_text(
                    "# Today WAL [UNVERIFIED / TODAY ONLY]\n\n- [WIP] Day 5 work\n",
                    encoding="utf-8",
                )
                term.reply_fn = lambda name, text: "missing marker"
                res_fail = daemon.run_dream(now=day5_ts)
                self.assertFalse(res_fail.ok)
                self.assertEqual(daemon.db.get_meta("last_dream_status"), "failed")
                self.assertEqual(daemon.db.get_meta("last_dream_attempt_at"), str(day5_ts))
                self.assertEqual(daemon.db.get_meta("last_dream_success_at"), str(day4_ts))

                # Even if today.md were cleared, Day 6 MUST wake up to retry failed dream (Signal 5)!
                (hq_dir / "notes" / "today.md").write_text(
                    "# Today WAL [UNVERIFIED / TODAY ONLY]\n\n",
                    encoding="utf-8",
                )
                term.reply_fn = lambda name, text: "DREAM_DONE"
                day6_ts = int(datetime(2026, 11, 25, 23, 30, 0).timestamp())
                res_retry = daemon.run_dream(now=day6_ts)
                self.assertTrue(res_retry.ok)
                self.assertFalse(res_retry.skipped)
                self.assertEqual(daemon.db.get_meta("last_dream_status"), "ok")
                self.assertEqual(daemon.db.get_meta("last_dream_success_at"), str(day6_ts))
            finally:
                daemon.close()

    def test_cli_dream_force_bypasses_idle_gate(self) -> None:
        """`herdr-bot dream` passes force=True so manual CLI always runs Dreaming even on an idle workspace."""
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = _setup_guard_clean_hq(tmp)
            term = StatusAwareTerminal(reply_fn=lambda name, text: "DREAM_DONE: no-op")
            buf_out = io.StringIO()
            with (
                patch("hq_pilot.daemon.get_agent_adapter", return_value=NoHeadlessAgyAdapter()),
                patch("hq_pilot.daemon.get_terminal_driver", return_value=term),
                patch("hq_pilot.daemon.get_channel", return_value=IndicatorFakeChannel()),
                patch("sys.stdout", buf_out),
            ):
                rc = hq_main(["dream", "--hq-dir", str(hq_dir)])
            self.assertEqual(rc, 0)
            self.assertEqual(len(term.start_agent_calls), 1)
            self.assertTrue(term.start_agent_calls[0]["name"].startswith("hq-bg-dream-"))
            # Template-only today.md must NOT create an empty archive file!
            self.assertEqual(list((hq_dir / "notes" / "archive").glob("*.md")), [])
            self.assertIn("archived=False", buf_out.getvalue())

    def test_unreadable_transcript_path_permission_error_does_not_crash_daemon(self) -> None:
        """Cross-user unreadable transcript_path raising PermissionError degrades safely across daemon, gatekeeper, adapter, and hook_cli."""
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = _setup_guard_clean_hq(tmp)
            secret_path = str(Path(tmp) / "other-user" / "transcript.jsonl")
            term = StatusAwareTerminal()
            adapter = AgyAdapter()
            daemon = HQDaemon(
                hq_dir,
                agent_adapter=adapter,
                terminal_driver=term,
                channel=IndicatorFakeChannel(),
            )
            try:
                sess = daemon.db.create_session(
                    "general:1",
                    "GENERAL",
                    "agy",
                    status="active",
                    agent_session_id="conv-perm-1",
                    transcript_path=secret_path,
                    now=1000,
                )
                orig_exists = Path.exists
                orig_stat = Path.stat

                def _deny_secret_exists(self_path: Path) -> bool:
                    if str(self_path) == secret_path:
                        raise PermissionError(13, "Permission denied", str(self_path))
                    return orig_exists(self_path)

                def _deny_secret_stat(self_path: Path, *args, **kwargs):
                    if str(self_path) == secret_path:
                        raise PermissionError(13, "Permission denied", str(self_path))
                    return orig_stat(self_path, *args, **kwargs)

                with (
                    patch.object(Path, "exists", _deny_secret_exists),
                    patch.object(Path, "stat", _deny_secret_stat),
                ):
                    self.assertEqual(daemon._get_valid_transcript_mtime(sess, now=2000), 0)
                    self.assertEqual(daemon._get_transcript_size_bytes(sess), 0)
                    busy, _, _ = daemon._inspect_session_busy(sess, now=2000)
                    self.assertFalse(busy)
                    handoff = daemon._build_general_handoff_summary(sess, now=2000)
                    self.assertTrue(bool(handoff))
                    self.assertEqual(adapter.count_transcript_lines(secret_path), 0)
                    self.assertEqual(adapter.read_transcript_slice(secret_path, from_line=0), ([], 0))
                    self.assertEqual(
                        collect_distill_slices(daemon.db, daemon.cursors, adapter, daemon.config, now=5000, force_all=True),
                        [],
                    )
                    self.assertEqual(
                        scan_distill_candidates(daemon.db, daemon.cursors, adapter, daemon.config, now=5000, force_all=True),
                        [],
                    )
                    request_distill_trigger(daemon.db, reason="seal:general:1", now=5000)
                    summary = daemon.run_once(now=5000)
                    self.assertEqual(summary.events_failed, 0)
                    self.assertEqual(summary.distill_enqueued, 0)

                    # Hook stop with unreadable transcript path also succeeds safely
                    res_hook = handle_hook_event(
                        "agy",
                        {
                            "hookEventName": "Stop",
                            "conversation_id": "conv-perm-1",
                            "transcript_path": secret_path,
                        },
                        hq_dir=hq_dir,
                        channel=IndicatorFakeChannel(),
                        now=5010,
                    )
                    self.assertEqual(res_hook["status"], "ok")
            finally:
                daemon.close()


if __name__ == "__main__":
    unittest.main()
