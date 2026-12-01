"""Unit tests for boot network gating, unhealthy pane self-healing, and stale session rebinding."""

from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from hq_pilot.channels.base import MessagingChannel
from hq_pilot.channels.local import LocalChannel
from hq_pilot.channels.registry import CompositeChannel
from hq_pilot.cli import main as hq_main
from hq_pilot.daemon import (
    GENERAL_PANE_NAME,
    HQDaemon,
    _has_missing_conversation_warning,
    _is_unhealthy_pane_failure,
)
from hq_pilot.hook_cli import handle_hook_event

try:
    from tests.test_adapters_and_channels import FakeChannel
    from tests.test_herdr_interactive_mode import NoHeadlessAgyAdapter
    from tests.test_review_fixes import RecordingTerminal
except ModuleNotFoundError:
    from test_adapters_and_channels import FakeChannel
    from test_herdr_interactive_mode import NoHeadlessAgyAdapter
    from test_review_fixes import RecordingTerminal


class _FlakyPaneTerminal(RecordingTerminal):
    """RecordingTerminal that simulates unhealthy pane failures and screen output."""

    name = "herdr"

    def __init__(
        self,
        *,
        screen_text: str = "",
        prompt_outcomes=None,
        on_success_hook=None,
    ) -> None:
        super().__init__()
        self.screen_text = screen_text
        self.prompt_outcomes = list(prompt_outcomes or [])
        self.on_success_hook = on_success_hook
        self.killed_panes = []

    def read_pane(self, name: str, lines: int = 80) -> str:
        _ = (name, lines)
        return self.screen_text

    def kill_pane(self, name: str) -> None:
        self.killed_panes.append(name)
        super().kill_pane(name)

    def prompt_agent(self, name: str, text: str, wait: bool = True, timeout_ms: int = 300000) -> str:
        self.prompt_calls.append({"name": name, "text": text, "wait": wait, "timeout_ms": timeout_ms})
        if self.prompt_outcomes:
            outcome = self.prompt_outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            if callable(self.on_success_hook):
                self.on_success_hook(name, text, outcome)
            return str(outcome)
        return ""


class _NamedStubChannel(MessagingChannel):
    def __init__(self, name: str) -> None:
        self.name = name

    def poll_updates(self, timeout: int = 10):
        _ = timeout
        return []

    def send_message(self, text: str, thread_id=None, buttons=None):
        _ = (text, thread_id, buttons)
        return "msg-1"

    def create_thread(self, title: str):
        _ = title
        return None

    def close_thread(self, thread_id: str) -> bool:
        _ = thread_id
        return True

    def answer_callback(self, callback_id: str, text: str = "") -> bool:
        _ = (callback_id, text)
        return True


class TestBootSelfHealing(unittest.TestCase):
    def test_unhealthy_pane_and_missing_conversation_detectors(self) -> None:
        ok, reason = _is_unhealthy_pane_failure(
            RuntimeError("Herdr agent prompt failed: agent_prompt_stalled"),
            "failed to construct executor: plan model not specified; you must specify a valid model",
        )
        self.assertTrue(ok)
        self.assertEqual(reason, "plan_model_not_specified")

        ok2, reason2 = _is_unhealthy_pane_failure(
            RuntimeError("generic error"),
            "Error: FAILED TO CONSTRUCT EXECUTOR",
        )
        self.assertTrue(ok2)
        self.assertEqual(reason2, "failed_to_construct_executor")

        ok3, reason3 = _is_unhealthy_pane_failure(
            RuntimeError("Herdr error code: agent_prompt_stalled"),
            "",
        )
        self.assertTrue(ok3)
        self.assertEqual(reason3, "agent_prompt_stalled")

        ok4, reason4 = _is_unhealthy_pane_failure(
            RuntimeError("transient network hiccup"),
            "normal terminal output",
        )
        self.assertFalse(ok4)
        self.assertEqual(reason4, "")

        self.assertTrue(
            _has_missing_conversation_warning(
                'warning: conversation "conv-stale-123" not found\nstarting fresh session'
            )
        )
        self.assertTrue(
            _has_missing_conversation_warning(
                "Warning: conversation 'conv-stale-456' not found"
            )
        )
        self.assertFalse(
            _has_missing_conversation_warning("conversation resumed successfully")
        )

    def test_dispatch_interactive_recreates_unhealthy_pane_and_retries_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = Path(tmp) / "acme-hq"
            hq_main(["init", str(hq_dir)])
            ch = FakeChannel()
            daemon_ref = []

            def on_success(pane_name: str, _text: str, reply: str) -> None:
                daemon_ref[0].db.set_meta("last_reply:general:1", reply, now=1001)
                daemon_ref[0].db.set_meta(f"last_reply_pane:{pane_name}", reply, now=1001)

            term = _FlakyPaneTerminal(
                screen_text=(
                    "failed to construct executor: plan model not specified; "
                    "you must specify a valid model"
                ),
                prompt_outcomes=[
                    RuntimeError("Herdr agent prompt failed (rc=1): agent_prompt_stalled"),
                    "recovered reply from fresh pane",
                ],
                on_success_hook=on_success,
            )
            daemon = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=term,
                channel=ch,
            )
            daemon_ref.append(daemon)
            try:
                sess = daemon.db.create_session(
                    "general:1",
                    "GENERAL",
                    "agy",
                    status="active",
                    agent_session_id="conv-valid-keep",
                    pane_name=GENERAL_PANE_NAME,
                    now=1000,
                )
                reply = daemon._dispatch_interactive(
                    sess,
                    prompt="hello after reboot",
                    effort="high",
                    now=1001,
                    wait=True,
                )
                self.assertEqual(reply, "recovered reply from fresh pane")
                self.assertEqual(term.killed_panes, [GENERAL_PANE_NAME])
                self.assertEqual(len(term.start_agent_calls), 2)
                self.assertEqual(len(term.prompt_calls), 2)
                # Without missing-conversation warning, existing conversation ID is preserved.
                self.assertIn("--conversation", term.start_agent_calls[1]["agent_args"])
                self.assertIn("conv-valid-keep", term.start_agent_calls[1]["agent_args"])
                self.assertIsNone(daemon.db.get_meta("daemon_waiting:general:1"))
                self.assertIsNone(daemon.db.get_meta(f"daemon_waiting_pane:{GENERAL_PANE_NAME}"))
            finally:
                daemon.close()

    def test_dispatch_interactive_clears_stale_conversation_id_before_recreate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = Path(tmp) / "acme-hq"
            hq_main(["init", str(hq_dir)])
            ch = FakeChannel()
            daemon_ref = []

            def on_success(pane_name: str, _text: str, reply: str) -> None:
                daemon_ref[0].db.set_meta("last_reply:general:1", reply, now=1010)
                daemon_ref[0].db.set_meta(f"last_reply_pane:{pane_name}", reply, now=1010)

            term = _FlakyPaneTerminal(
                screen_text=(
                    'warning: conversation "old-id" not found\n'
                    "failed to construct executor: plan model not specified"
                ),
                prompt_outcomes=[
                    RuntimeError("Herdr agent prompt failed (rc=1): agent_prompt_stalled"),
                    "fresh session reply",
                ],
                on_success_hook=on_success,
            )
            daemon = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=term,
                channel=ch,
            )
            daemon_ref.append(daemon)
            try:
                sess = daemon.db.create_session(
                    "general:1",
                    "GENERAL",
                    "agy",
                    status="active",
                    agent_session_id="old-id",
                    pane_name=GENERAL_PANE_NAME,
                    transcript_path=str(Path(tmp) / "missing-old.jsonl"),
                    now=1000,
                )
                daemon.db.update_session("general:1", reply_line_offset=42)
                reply = daemon._dispatch_interactive(
                    sess,
                    prompt="check status",
                    effort="high",
                    now=1010,
                    wait=True,
                )
                self.assertEqual(reply, "fresh session reply")
                self.assertEqual(term.killed_panes, [GENERAL_PANE_NAME])
                self.assertEqual(len(term.start_agent_calls), 2)
                # First start carried stale --conversation old-id; recreated start must omit it.
                self.assertIn("--conversation", term.start_agent_calls[0]["agent_args"])
                self.assertIn("old-id", term.start_agent_calls[0]["agent_args"])
                self.assertNotIn("--conversation", term.start_agent_calls[1]["agent_args"])
                self.assertNotIn("old-id", term.start_agent_calls[1]["agent_args"])

                refreshed = daemon.db.get_session("general:1")
                self.assertIsNone(refreshed["agent_session_id"])
                self.assertIsNone(refreshed["transcript_path"])
                self.assertEqual(refreshed["reply_line_offset"], 0)
            finally:
                daemon.close()

    def test_dispatch_interactive_stops_after_single_retry_and_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = Path(tmp) / "acme-hq"
            hq_main(["init", str(hq_dir)])
            term = _FlakyPaneTerminal(
                screen_text="failed to construct executor: plan model not specified",
                prompt_outcomes=[
                    RuntimeError("first attempt: agent_prompt_stalled"),
                    RuntimeError("second attempt: agent_prompt_stalled"),
                    "unreachable third attempt",
                ],
            )
            daemon = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=term,
                channel=FakeChannel(),
            )
            try:
                sess = daemon.db.create_session(
                    "general:1",
                    "GENERAL",
                    "agy",
                    status="active",
                    pane_name=GENERAL_PANE_NAME,
                    now=1000,
                )
                with self.assertRaises(RuntimeError) as ctx:
                    daemon._dispatch_interactive(
                        sess,
                        prompt="still failing",
                        effort="high",
                        now=1005,
                        wait=True,
                    )
                self.assertIn("second attempt", str(ctx.exception))
                self.assertEqual(len(term.prompt_calls), 2)
                self.assertEqual(len(term.killed_panes), 1)
                self.assertEqual(len(term.start_agent_calls), 2)
                self.assertIsNone(daemon.db.get_meta("daemon_waiting:general:1"))
                self.assertIsNone(daemon.db.get_meta(f"daemon_waiting_pane:{GENERAL_PANE_NAME}"))
            finally:
                daemon.close()

    def test_dispatch_interactive_does_not_recreate_on_ordinary_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = Path(tmp) / "acme-hq"
            hq_main(["init", str(hq_dir)])
            term = _FlakyPaneTerminal(
                screen_text="normal agent output",
                prompt_outcomes=[RuntimeError("unrelated transport timeout")],
            )
            daemon = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=term,
                channel=FakeChannel(),
            )
            try:
                sess = daemon.db.create_session(
                    "general:1",
                    "GENERAL",
                    "agy",
                    status="active",
                    pane_name=GENERAL_PANE_NAME,
                    now=1000,
                )
                with self.assertRaises(RuntimeError) as ctx:
                    daemon._dispatch_interactive(
                        sess,
                        prompt="normal msg",
                        effort="high",
                        now=1005,
                        wait=True,
                    )
                self.assertIn("unrelated transport timeout", str(ctx.exception))
                self.assertEqual(len(term.prompt_calls), 1)
                self.assertEqual(term.killed_panes, [])
                self.assertEqual(len(term.start_agent_calls), 1)
            finally:
                daemon.close()

    def test_startup_network_ready_helper_checks_dns_only_for_external_channels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = Path(tmp) / "acme-hq"
            hq_main(["init", str(hq_dir)])

            # Non-network/mock/fake channel always returns True without DNS lookup
            daemon_fake = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=RecordingTerminal(),
                channel=FakeChannel(),
            )
            try:
                with patch("hq_pilot.daemon.socket.getaddrinfo", side_effect=AssertionError("should not probe DNS")):
                    self.assertTrue(daemon_fake._is_startup_network_ready())
            finally:
                daemon_fake.close()

            # CompositeChannel([feishu, local]) probes open.feishu.cn:443
            daemon_fs = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=RecordingTerminal(),
                channel=FakeChannel(),
            )
            try:
                daemon_fs.config.channel.backend = "feishu"
                daemon_fs.channel = CompositeChannel(
                    [_NamedStubChannel("feishu"), LocalChannel(daemon_fs.db)]
                )
                with patch(
                    "hq_pilot.daemon.socket.getaddrinfo",
                    side_effect=socket.gaierror(-3, "Temporary failure in name resolution"),
                ) as mock_dns:
                    self.assertFalse(daemon_fs._is_startup_network_ready())
                    mock_dns.assert_called_once_with("open.feishu.cn", 443)

                with patch("hq_pilot.daemon.socket.getaddrinfo", return_value=[]) as mock_dns_ok:
                    self.assertTrue(daemon_fs._is_startup_network_ready())
                    mock_dns_ok.assert_called_once_with("open.feishu.cn", 443)
            finally:
                daemon_fs.close()

    def test_run_forever_defers_boot_prestart_until_network_recovers_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = Path(tmp) / "acme-hq"
            hq_main(["init", str(hq_dir)])
            term = RecordingTerminal()
            daemon = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=term,
                channel=FakeChannel(),
            )
            try:
                # 1. Boot while network is down: run_forever defers prestart and exits loop immediately
                net_states = [False]
                ensure_calls = []
                restore_calls = []

                orig_ensure = daemon._ensure_general_pane
                orig_restore = daemon._restore_manual_herdr_sessions

                def spy_ensure(now=None):
                    ensure_calls.append(now)
                    return orig_ensure(now=now)

                def spy_restore(now=None):
                    restore_calls.append(now)
                    return orig_restore(now=now)

                def stop_immediately_run_once(now=None):
                    _ = now
                    daemon._stop_requested = True
                    return None

                with (
                    patch.object(daemon, "_is_startup_network_ready", side_effect=lambda: net_states[0]),
                    patch.object(daemon, "_ensure_general_pane", side_effect=spy_ensure),
                    patch.object(daemon, "_restore_manual_herdr_sessions", side_effect=spy_restore),
                    patch.object(daemon, "run_once", side_effect=stop_immediately_run_once),
                    patch("hq_pilot.daemon.time.sleep", return_value=None),
                    patch("hq_pilot.daemon.signal.signal", return_value=None),
                    patch.object(daemon, "close", return_value=None),
                ):
                    daemon.run_forever(poll_interval=0.01)

                self.assertTrue(daemon._pending_boot_prestart)
                self.assertEqual(ensure_calls, [])
                self.assertEqual(restore_calls, [])
                self.assertEqual(term.start_agent_calls, [])

                # 2. Still offline at ts=1000 -> checks once, stays deferred
                with (
                    patch.object(daemon, "_is_startup_network_ready", side_effect=lambda: net_states[0]) as mock_net,
                    patch.object(daemon, "_ensure_general_pane", side_effect=spy_ensure),
                    patch.object(daemon, "_restore_manual_herdr_sessions", side_effect=spy_restore),
                ):
                    daemon.run_once(now=1000)
                    self.assertEqual(mock_net.call_count, 1)
                    self.assertTrue(daemon._pending_boot_prestart)
                    self.assertEqual(ensure_calls, [])

                    # 3. Within 15s throttle window -> does not re-probe DNS
                    net_states[0] = True
                    daemon.run_once(now=1010)
                    self.assertEqual(mock_net.call_count, 1)
                    self.assertTrue(daemon._pending_boot_prestart)
                    self.assertEqual(ensure_calls, [])

                    # 4. At >=15s after last check, network is ready -> prestarts once and clears flag
                    daemon.run_once(now=1015)
                    self.assertEqual(mock_net.call_count, 2)
                    self.assertFalse(daemon._pending_boot_prestart)
                    self.assertEqual(ensure_calls, [1015])
                    self.assertEqual(restore_calls, [1015])
                    self.assertEqual(len(term.start_agent_calls), 1)
                    self.assertEqual(term.start_agent_calls[0]["name"], GENERAL_PANE_NAME)

                    # 5. Subsequent ticks never repeat boot prestart
                    daemon.run_once(now=1060)
                    self.assertEqual(mock_net.call_count, 2)
                    self.assertEqual(ensure_calls, [1015])
                    self.assertEqual(restore_calls, [1015])
            finally:
                daemon.close()

    def test_hook_cli_rebinds_stale_session_on_top_level_user_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = Path(tmp) / "acme-hq"
            hq_main(["init", str(hq_dir)])
            missing_old_tfile = Path(tmp) / "nonexistent-old.jsonl"
            new_tfile = Path(tmp) / "new-session.jsonl"
            new_tfile.write_text(
                json.dumps({"role": "user", "content": "hello from user"}) + "\n"
                + json.dumps({"role": "assistant", "content": "hello back"}) + "\n",
                encoding="utf-8",
            )
            ch = FakeChannel()
            daemon = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=RecordingTerminal(),
                channel=ch,
            )
            try:
                daemon.db.create_session(
                    "general:1",
                    "GENERAL",
                    "agy",
                    status="active",
                    agent_session_id="conv-stale-old",
                    pane_name=GENERAL_PANE_NAME,
                    transcript_path=str(missing_old_tfile),
                    now=1000,
                )
                daemon.db.update_session("general:1", reply_line_offset=99, turn_count=5)
            finally:
                daemon.close()

            with patch.dict(os.environ, {"HQ_SESSION_KEY": "general:1"}):
                res_pre = handle_hook_event(
                    "agy",
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": "conv-fresh-new",
                        "lastUserInput": "hello from user",
                    },
                    hq_dir=hq_dir,
                    channel=ch,
                    now=1020,
                )
                res_stop = handle_hook_event(
                    "agy",
                    {
                        "hookEventName": "Stop",
                        "conversationId": "conv-fresh-new",
                        "transcriptPath": str(new_tfile),
                    },
                    hq_dir=hq_dir,
                    channel=ch,
                    now=1025,
                )

            self.assertEqual(res_pre["status"], "ok")
            self.assertEqual(res_pre["session_key"], "general:1")
            self.assertEqual(res_stop["status"], "ok")
            self.assertEqual(res_stop["session_key"], "general:1")

            daemon2 = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=RecordingTerminal(),
                channel=ch,
            )
            try:
                sess = daemon2.db.get_session("general:1")
                self.assertEqual(sess["agent_session_id"], "conv-fresh-new")
                self.assertEqual(sess["transcript_path"], str(new_tfile))
                self.assertEqual(sess["reply_line_offset"], 2)
                self.assertEqual(daemon2.db.get_meta("last_reply:general:1"), "hello back")
            finally:
                daemon2.close()

    def test_hook_cli_rebinds_stale_session_on_daemon_dispatch_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = Path(tmp) / "acme-hq"
            hq_main(["init", str(hq_dir)])
            new_tfile = Path(tmp) / "daemon-dispatched-new.jsonl"
            new_tfile.write_text(
                json.dumps({"role": "user", "content": "<USER_REQUEST>deploy status?</USER_REQUEST>"}) + "\n"
                + json.dumps({"role": "assistant", "content": "all services healthy"}) + "\n",
                encoding="utf-8",
            )
            ch = FakeChannel()
            daemon = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=RecordingTerminal(),
                channel=ch,
            )
            try:
                daemon.db.create_session(
                    "general:1",
                    "GENERAL",
                    "agy",
                    status="active",
                    agent_session_id="conv-stale-old",
                    pane_name=GENERAL_PANE_NAME,
                    transcript_path=None,
                    now=1000,
                )
                daemon.db.update_session("general:1", reply_line_offset=50)
                daemon.db.record_dispatch("general:1", "conv-stale-old", "deploy status?", now=1010)
                daemon.db.set_meta("last_input_origin:general:1", "daemon", now=1010)
            finally:
                daemon.close()

            # Non-matching stop (not daemon dispatch) must still be ignored
            unrelated_tfile = Path(tmp) / "unrelated.jsonl"
            unrelated_tfile.write_text(
                json.dumps({"role": "user", "content": "internal subagent task"}) + "\n"
                + json.dumps({"role": "assistant", "content": "internal result"}) + "\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"HQ_SESSION_KEY": "general:1"}):
                res_unrelated = handle_hook_event(
                    "agy",
                    {
                        "hookEventName": "Stop",
                        "conversationId": "conv-unrelated-sub",
                        "transcriptPath": str(unrelated_tfile),
                    },
                    hq_dir=hq_dir,
                    channel=ch,
                    now=1015,
                )
                res_stop = handle_hook_event(
                    "agy",
                    {
                        "hookEventName": "Stop",
                        "conversationId": "conv-replaced-top",
                        "transcriptPath": str(new_tfile),
                    },
                    hq_dir=hq_dir,
                    channel=ch,
                    now=1020,
                )

            self.assertEqual(
                res_unrelated,
                {"status": "ignored", "reason": "subagent_session_mismatch", "event": "Stop"},
            )
            self.assertEqual(res_stop["status"], "ok")
            self.assertTrue(res_stop["reply_pushed"])
            self.assertEqual(len(ch.sent), 1)
            self.assertEqual(ch.sent[0]["text"], "all services healthy")

            daemon2 = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=RecordingTerminal(),
                channel=ch,
            )
            try:
                sess = daemon2.db.get_session("general:1")
                self.assertEqual(sess["agent_session_id"], "conv-replaced-top")
                self.assertEqual(sess["transcript_path"], str(new_tfile))
                self.assertEqual(sess["reply_line_offset"], 2)
                self.assertEqual(daemon2.db.get_meta("last_reply:general:1"), "all services healthy")
            finally:
                daemon2.close()

    def test_hook_cli_strictly_rejects_subagent_when_old_transcript_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = Path(tmp) / "acme-hq"
            hq_main(["init", str(hq_dir)])
            live_main_tfile = Path(tmp) / "live-main.jsonl"
            live_main_tfile.write_text(
                json.dumps({"role": "user", "content": "main prompt"}) + "\n"
                + json.dumps({"role": "assistant", "content": "main reply"}) + "\n",
                encoding="utf-8",
            )
            sub_tfile = Path(tmp) / "sub.jsonl"
            sub_tfile.write_text(
                json.dumps({"role": "user", "content": "main prompt"}) + "\n"
                + json.dumps({"role": "assistant", "content": "subagent reply"}) + "\n",
                encoding="utf-8",
            )
            ch = FakeChannel()
            daemon = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=RecordingTerminal(),
                channel=ch,
            )
            try:
                daemon.db.create_session(
                    "general:1",
                    "GENERAL",
                    "agy",
                    status="active",
                    agent_session_id="conv-live-main",
                    pane_name=GENERAL_PANE_NAME,
                    transcript_path=str(live_main_tfile),
                    now=1000,
                )
                daemon.db.record_dispatch("general:1", "conv-live-main", "main prompt", now=1001)
            finally:
                daemon.close()

            with patch.dict(os.environ, {"HQ_SESSION_KEY": "general:1"}):
                res_pre = handle_hook_event(
                    "agy",
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": "conv-subagent-999",
                        "lastUserInput": "main prompt",
                    },
                    hq_dir=hq_dir,
                    channel=ch,
                    now=1010,
                )
                res_stop = handle_hook_event(
                    "agy",
                    {
                        "hookEventName": "Stop",
                        "conversationId": "conv-subagent-999",
                        "transcriptPath": str(sub_tfile),
                    },
                    hq_dir=hq_dir,
                    channel=ch,
                    now=1011,
                )

            self.assertEqual(
                res_pre,
                {"status": "ignored", "reason": "subagent_session_mismatch", "event": "PreInvocation"},
            )
            self.assertEqual(
                res_stop,
                {"status": "ignored", "reason": "subagent_session_mismatch", "event": "Stop"},
            )
            self.assertEqual(ch.sent, [])

            daemon2 = HQDaemon(
                hq_dir,
                agent_adapter=NoHeadlessAgyAdapter(),
                terminal_driver=RecordingTerminal(),
                channel=ch,
            )
            try:
                sess = daemon2.db.get_session("general:1")
                self.assertEqual(sess["agent_session_id"], "conv-live-main")
                self.assertEqual(sess["transcript_path"], str(live_main_tfile))
            finally:
                daemon2.close()


if __name__ == "__main__":
    unittest.main()
