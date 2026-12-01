"""Tests for the streamlined 7-command `herdr-bot` CLI UX, default HQ resolution,
local rotating daemon log, smart self-healing restart, dead-event retry, and stop --all.
"""

from __future__ import annotations

import io
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from hq_pilot.cli import DaemonLogTee, build_parser, main as hq_main
from hq_pilot.config import (
    get_default_hq_dir,
    get_default_hq_file,
    resolve_hq_dir,
    set_default_hq_dir,
)
from hq_pilot.db import HQDatabase
from hq_pilot.terminals.base import PaneInfo

try:
    from tests.test_adapters_and_channels import DummyTerminal
except ModuleNotFoundError:
    from test_adapters_and_channels import DummyTerminal


REPO_ROOT = Path(__file__).resolve().parent.parent


class _InspectableTerminal(DummyTerminal):
    """DummyTerminal extended with controllable pane list, screen output, and kill tracking."""

    def __init__(self, panes=None, screen_map=None) -> None:
        super().__init__()
        self._pane_infos = list(panes or [])
        self._screen_map = dict(screen_map or {})
        self.killed_panes: list[str] = []

    def list_panes(self):
        return list(self._pane_infos)

    def read_pane(self, name: str, lines: int = 80) -> str:
        return self._screen_map.get(name, "")

    def read_visible_pane(self, name: str, lines: int = 30) -> str:
        return self._screen_map.get(name, "")

    def kill_pane(self, name: str) -> None:
        self.killed_panes.append(name)
        self._pane_infos = [p for p in self._pane_infos if p.name != name]


class TestCLIUXCommands(unittest.TestCase):
    def test_help_lists_only_seven_core_commands_and_hides_internal_ones(self) -> None:
        parser = build_parser()
        help_text = parser.format_help()

        self.assertIn("usage: herdr-bot [-h] <command> ...", help_text)
        self.assertNotIn("alias: hq", help_text)
        self.assertNotIn("(hq)", help_text)

        # Extract listed subcommand names under positional arguments -> <command>
        listed: list[str] = []
        in_cmd_section = False
        for line in help_text.splitlines():
            if line.strip() == "<command>":
                in_cmd_section = True
                continue
            if in_cmd_section:
                if not line.strip():
                    break
                if line.startswith("    ") and not line.startswith("      "):
                    token = line.strip().split()[0]
                    listed.append(token)
        self.assertEqual(
            listed,
            ["status", "start", "stop", "restart", "logs", "retry", "use"],
        )

        # Ensure hidden commands do not appear in top-level help
        for hidden in (
            "setup",
            "service",
            "init",
            "bootstrap",
            "doctor",
            "config",
            "up",
            "run-once",
            "digest",
            "dream",
            "resume",
            "pin",
            "unpin",
            "seal",
            "archive",
            "sync",
            "guard",
            "oss-check",
            "task",
            "timer",
            "chat",
            "telegram",
            "feishu",
        ):
            self.assertNotIn(f"    {hidden}", help_text)

        # Verify hidden commands still parse cleanly
        self.assertEqual(parser.parse_args(["up", "--interval", "5"]).command, "up")
        self.assertEqual(parser.parse_args(["dream", "--no-archive"]).command, "dream")
        self.assertEqual(parser.parse_args(["seal", "my-slug"]).command, "seal")
        self.assertEqual(parser.parse_args(["guard"]).command, "guard")
        self.assertEqual(parser.parse_args(["oss-check", "--no-git-history"]).command, "oss-check")
        self.assertEqual(parser.parse_args(["service", "start"]).service_action, "start")
        self.assertEqual(parser.parse_args(["service", "stop"]).service_action, "stop")
        self.assertEqual(parser.parse_args(["setup", "--non-interactive"]).command, "setup")

        # Verify real binary `bin/herdr-bot --help` output matches
        env = dict(os.environ)
        env["HQ_PYTHON"] = sys.executable
        res = subprocess.run(
            [str(REPO_ROOT / "bin" / "herdr-bot"), "--help"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("usage: herdr-bot [-h] <command> ...", res.stdout)
        self.assertNotIn("alias: hq", res.stdout)

        # Verify hidden `guard` executes cleanly end-to-end
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = Path(tmp) / "compat-hq"
            with patch("sys.stdout", io.StringIO()):
                self.assertEqual(hq_main(["init", str(hq_dir)]), 0)
                (hq_dir / "AGENTS.md").write_text("# Index\n", encoding="utf-8")
                self.assertEqual(hq_main(["guard", "--hq-dir", str(hq_dir)]), 0)

    def test_use_and_hq_dir_resolution_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_home = Path(tmp) / "cfg-home"
            xdg_home = Path(tmp) / "xdg-home"
            hq_a = Path(tmp) / "hq-a"
            hq_b = Path(tmp) / "hq-b"
            non_hq = Path(tmp) / "elsewhere"
            non_hq.mkdir()

            with patch.dict(
                os.environ,
                {"HERDR_BOT_CONFIG_HOME": str(cfg_home), "HQ_DIR": ""},
                clear=False,
            ):
                with patch("sys.stdout", io.StringIO()):
                    self.assertEqual(hq_main(["init", str(hq_a)]), 0)
                    # init auto-remembers first HQ workspace when unset
                    self.assertEqual(get_default_hq_dir(), hq_a.resolve())

                    self.assertEqual(hq_main(["init", str(hq_b)]), 0)
                    # second init does not clobber existing valid default
                    self.assertEqual(get_default_hq_dir(), hq_a.resolve())

                # Invalid dir rejected by `use`
                err_buf = io.StringIO()
                with patch("sys.stderr", err_buf):
                    rc_bad = hq_main(["use", str(non_hq)])
                self.assertEqual(rc_bad, 1)
                self.assertIn("hq.yaml", err_buf.getvalue())

                # Valid `use` switches default_hq
                out_use = io.StringIO()
                with patch("sys.stdout", out_use):
                    rc_ok = hq_main(["use", str(hq_b)])
                self.assertEqual(rc_ok, 0)
                self.assertEqual(get_default_hq_dir(), hq_b.resolve())
                self.assertTrue(get_default_hq_file().is_file())
                self.assertIn(str(hq_b.resolve()), out_use.getvalue())

                # `use` without args prints effective workspace and memory path
                out_show = io.StringIO()
                prev_cwd = os.getcwd()
                try:
                    os.chdir(non_hq)
                    with patch("sys.stdout", out_show):
                        self.assertEqual(hq_main(["use"]), 0)
                    self.assertIn(str(hq_b.resolve()), out_show.getvalue())
                    self.assertIn(str(get_default_hq_file()), out_show.getvalue())

                    # Priority 4: default_hq used from arbitrary non-HQ cwd
                    self.assertEqual(resolve_hq_dir(None), hq_b.resolve())

                    # Priority 3: cwd/hq.yaml beats default_hq
                    os.chdir(hq_a)
                    self.assertEqual(resolve_hq_dir(None), hq_a.resolve())

                    # Priority 2: HQ_DIR beats cwd/hq.yaml and default_hq
                    with patch.dict(os.environ, {"HQ_DIR": str(hq_b)}, clear=False):
                        self.assertEqual(resolve_hq_dir(None), hq_b.resolve())
                        # Priority 1: explicit --hq-dir beats HQ_DIR
                        self.assertEqual(resolve_hq_dir(str(hq_a)), hq_a.resolve())

                    # Priority 5: fallback to Path(".") when nothing set and cwd has no hq.yaml
                    os.chdir(non_hq)
                    get_default_hq_file().unlink()
                    self.assertEqual(resolve_hq_dir(None), Path("."))

                    err_missing = io.StringIO()
                    with patch("sys.stderr", err_missing):
                        rc_st = hq_main(["status"])
                    self.assertEqual(rc_st, 1)
                    self.assertIn("herdr-bot use <hq-dir>", err_missing.getvalue())
                finally:
                    os.chdir(prev_cwd)

            # Verify XDG_CONFIG_HOME fallback when HERDR_BOT_CONFIG_HOME is unset
            env_without_custom = dict(os.environ)
            env_without_custom.pop("HERDR_BOT_CONFIG_HOME", None)
            env_without_custom["XDG_CONFIG_HOME"] = str(xdg_home)
            with patch.dict(os.environ, env_without_custom, clear=True):
                set_default_hq_dir(hq_a)
                self.assertEqual(
                    get_default_hq_file(),
                    xdg_home / "herdr-bot" / "default_hq",
                )
                self.assertEqual(get_default_hq_dir(), hq_a.resolve())

    def test_status_one_screen_overview_healthy_and_unhealthy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = Path(tmp) / "status-hq"
            with patch("sys.stdout", io.StringIO()):
                self.assertEqual(hq_main(["init", str(hq_dir)]), 0)
            (hq_dir / "hq.yaml").write_text(
                "version: 1\nproject_name: demo-suite\n"
                "agent:\n  backend: agy\n  model: test-model\n  default_effort: high\n"
                "channel:\n  backend: feishu\n  allowed_chat_id: oc_test\n",
                encoding="utf-8",
            )
            log_path = hq_dir / ".hq" / "daemon.log"
            log_path.write_text(
                "[hq-daemon] running pid=4321\n"
                "[Lark] [2026-12-01 08:00:00] [INFO] connected to wss://ws.example.com/ws\n",
                encoding="utf-8",
            )

            now_ts = int(time.time())
            db = HQDatabase(hq_dir / ".hq" / "runtime.sqlite")
            try:
                db.create_session(
                    "general:1",
                    "GENERAL",
                    "agy",
                    status="active",
                    agent_session_id="conv-gen-1",
                    now=now_ts - 600,
                )
                db.create_session(
                    "task:api:fix-auth:100",
                    "TOPIC",
                    "agy",
                    status="pinned",
                    pinned=True,
                    topic_slug="fix-auth",
                    branch_name="hq/fix-auth",
                    now=now_ts - 300,
                )
                # Pending + waiting + 2 recent dead channel events + 1 old dead event
                db.enqueue_event("channel", "k-pend", 1, {"text": "pending msg"}, now=now_ts - 10)
                ev_wait = db.enqueue_event("channel", "k-wait", 1, {"text": "waiting msg"}, now=now_ts - 9)
                assert ev_wait is not None
                db.park_event_waiting(ev_wait)

                ev_dead1 = db.enqueue_event(
                    "channel", "k-dead1", 1, {"text": "请检查接口超时问题"}, now=now_ts - 120
                )
                ev_dead2 = db.enqueue_event(
                    "channel", "k-dead2", 1, {"text": "看下测试失败原因"}, now=now_ts - 60
                )
                ev_dead_old = db.enqueue_event(
                    "channel", "k-dead-old", 1, {"text": "两天前的死信"}, now=now_ts - 50 * 3600
                )
                assert ev_dead1 and ev_dead2 and ev_dead_old
                db.mark_events_dead([ev_dead1, ev_dead2, ev_dead_old])

                db.set_meta("last_dream_status", "ok", now=now_ts)
                db.set_meta("last_dream_date", "2026-11-30", now=now_ts)
                db.set_meta("distill_dirty", "1", now=now_ts)
                db.set_meta("distill_cooldown_until", str(now_ts + 605), now=now_ts)
            finally:
                db.close()

            healthy_term = _InspectableTerminal(
                panes=[PaneInfo(name="hq-general", status="idle", agent_live=True)],
                screen_map={"hq-general": "Ready for input"},
            )
            svc_active = {
                "installed": True,
                "active": True,
                "active_state": "active",
                "sub_state": "running",
                "main_pid": 4321,
            }
            buf = io.StringIO()
            with (
                patch("hq_pilot.cli.get_systemd_service_state", return_value=svc_active),
                patch("hq_pilot.cli._resolve_terminal_driver", return_value=healthy_term),
                patch("sys.stdout", buf),
            ):
                rc = hq_main(["status", "--hq-dir", str(hq_dir)])
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("Workspace:", out)
            self.assertIn("demo-suite", out)
            self.assertIn("test-model", out)
            self.assertIn("Daemon: running (systemd herdr-bot.service, active/running, pid=4321)", out)
            self.assertIn("Channel: feishu: connected (2026-12-01 08:00:00)", out)
            self.assertIn("hq-general Pane: idle", out)
            self.assertIn("Inbox: pending=1, waiting=1, dead(24h)=2", out)
            self.assertIn("请检查接口超时问题", out)
            self.assertIn("herdr-bot retry", out)
            self.assertIn("Memory: last_dream_status=ok, last_dream_date=2026-11-30, distill_dirty=1", out)
            self.assertIn("Sessions (2):", out)
            self.assertIn("general:1", out)
            self.assertIn("topic=fix-auth", out)

            # Now simulate unhealthy pane + disconnected WS log
            log_path.write_text(
                "[Lark] [2026-12-01 08:00:00] [INFO] connected to wss://ws.example.com/ws\n"
                "[Lark] [2026-12-01 08:05:00] [INFO] disconnected to wss://ws.example.com/ws\n",
                encoding="utf-8",
            )
            broken_term = _InspectableTerminal(
                panes=[PaneInfo(name="hq-general", status="idle", agent_live=True)],
                screen_map={"hq-general": "Error: plan model not specified"},
            )
            buf2 = io.StringIO()
            with (
                patch("hq_pilot.cli.get_systemd_service_state", return_value=svc_active),
                patch("hq_pilot.cli._resolve_terminal_driver", return_value=broken_term),
                patch("sys.stdout", buf2),
            ):
                rc2 = hq_main(["status", "--hq-dir", str(hq_dir)])
            self.assertEqual(rc2, 0)
            out2 = buf2.getvalue()
            self.assertIn("Channel: feishu: disconnected (2026-12-01 08:05:00)", out2)
            self.assertIn("UNHEALTHY (plan_model_not_specified", out2)
            self.assertIn("herdr-bot restart", out2)

    def test_restart_smart_self_healing_reset_and_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = Path(tmp) / "restart-hq"
            with patch("sys.stdout", io.StringIO()):
                self.assertEqual(hq_main(["init", str(hq_dir)]), 0)

            now_ts = int(time.time())
            db = HQDatabase(hq_dir / ".hq" / "runtime.sqlite")
            try:
                db.create_session(
                    "general:1",
                    "GENERAL",
                    "agy",
                    status="active",
                    agent_session_id="conv-stale-9",
                    transcript_path="/tmp/stale.jsonl",
                    now=now_ts - 500,
                )
                db.update_session("general:1", reply_line_offset=12)
                dead_id = db.enqueue_event(
                    "channel", "k-dead-r1", 1, {"text": "重放测试消息"}, now=now_ts - 60
                )
                assert dead_id is not None
                db.mark_events_dead([dead_id])
            finally:
                db.close()

            svc_installed = {"installed": True, "active": True, "active_state": "active"}
            restart_calls: list[str] = []

            def fake_restart(name: str = "herdr-bot"):
                restart_calls.append(name)
                return subprocess.CompletedProcess(["systemctl"], 0, stdout="", stderr="")

            # 1) Healthy pane without --reset -> preserved, NOT killed; reminds about dead event
            healthy_term = _InspectableTerminal(
                panes=[PaneInfo(name="hq-general", status="idle", agent_live=True)],
                screen_map={"hq-general": "Everything looks healthy"},
            )
            buf1 = io.StringIO()
            with (
                patch("hq_pilot.cli._resolve_terminal_driver", return_value=healthy_term),
                patch("hq_pilot.cli.get_systemd_service_state", return_value=svc_installed),
                patch("hq_pilot.cli.restart_systemd_service", side_effect=fake_restart),
                patch("sys.stdout", buf1),
            ):
                rc1 = hq_main(["restart", "--hq-dir", str(hq_dir)])
            self.assertEqual(rc1, 0)
            self.assertEqual(healthy_term.killed_panes, [])
            self.assertEqual(len(restart_calls), 1)
            self.assertIn("hq-general 状态正常已保留", buf1.getvalue())
            self.assertIn("发现 1 条失败消息，运行 herdr-bot retry 可一键重放", buf1.getvalue())

            # 2) Unhealthy pane (`plan model not specified`) -> auto-killed & rebuilt
            broken_term = _InspectableTerminal(
                panes=[PaneInfo(name="hq-general", status="idle", agent_live=True)],
                screen_map={"hq-general": "fatal: plan model not specified"},
            )
            buf2 = io.StringIO()
            with (
                patch("hq_pilot.cli._resolve_terminal_driver", return_value=broken_term),
                patch("hq_pilot.cli.get_systemd_service_state", return_value=svc_installed),
                patch("hq_pilot.cli.restart_systemd_service", side_effect=fake_restart),
                patch("sys.stdout", buf2),
            ):
                rc2 = hq_main(["restart", "--hq-dir", str(hq_dir)])
            self.assertEqual(rc2, 0)
            self.assertEqual(broken_term.killed_panes, ["hq-general"])
            self.assertIn("plan_model_not_specified", buf2.getvalue())

            # 3) Missing conversation warning -> kills pane AND clears stale #General DB binding
            missing_conv_term = _InspectableTerminal(
                panes=[PaneInfo(name="hq-general", status="idle", agent_live=True)],
                screen_map={
                    "hq-general": 'warning: conversation "conv-stale-9" not found\nfailed to construct executor'
                },
            )
            buf3 = io.StringIO()
            with (
                patch("hq_pilot.cli._resolve_terminal_driver", return_value=missing_conv_term),
                patch("hq_pilot.cli.get_systemd_service_state", return_value=svc_installed),
                patch("hq_pilot.cli.restart_systemd_service", side_effect=fake_restart),
                patch("sys.stdout", buf3),
            ):
                rc3 = hq_main(["restart", "--hq-dir", str(hq_dir)])
            self.assertEqual(rc3, 0)
            self.assertEqual(missing_conv_term.killed_panes, ["hq-general"])
            db2 = HQDatabase(hq_dir / ".hq" / "runtime.sqlite")
            try:
                gen = db2.get_session("general:1")
                self.assertIsNone(gen["agent_session_id"])
                self.assertIsNone(gen["transcript_path"])
                self.assertEqual(gen["reply_line_offset"], 0)
            finally:
                db2.close()

            # 4) --reset --retry on healthy pane -> force kills pane AND replays dead event
            healthy_term2 = _InspectableTerminal(
                panes=[PaneInfo(name="hq-general", status="idle", agent_live=True)],
                screen_map={"hq-general": "healthy"},
            )
            buf4 = io.StringIO()
            with (
                patch("hq_pilot.cli._resolve_terminal_driver", return_value=healthy_term2),
                patch("hq_pilot.cli.get_systemd_service_state", return_value=svc_installed),
                patch("hq_pilot.cli.restart_systemd_service", side_effect=fake_restart),
                patch("sys.stdout", buf4),
            ):
                rc4 = hq_main(["restart", "--hq-dir", str(hq_dir), "--reset", "--retry"])
            self.assertEqual(rc4, 0)
            self.assertEqual(healthy_term2.killed_panes, ["hq-general"])
            self.assertIn("--reset", buf4.getvalue())
            self.assertIn("重放测试消息", buf4.getvalue())
            db3 = HQDatabase(hq_dir / ".hq" / "runtime.sqlite")
            try:
                ev = db3.get_event(dead_id)
                self.assertEqual(ev["status"], "pending")
                self.assertEqual(ev["attempts"], 0)
                self.assertEqual(ev["lease_until"], 0)
            finally:
                db3.close()

    def test_retry_batch_by_hours_and_single_by_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = Path(tmp) / "retry-hq"
            with patch("sys.stdout", io.StringIO()):
                self.assertEqual(hq_main(["init", str(hq_dir)]), 0)

            now_ts = int(time.time())
            db = HQDatabase(hq_dir / ".hq" / "runtime.sqlite")
            try:
                ev_recent = db.enqueue_event(
                    "channel", "r-recent", 1, {"text": "最近失败的飞书消息"}, now=now_ts - 300
                )
                ev_old = db.enqueue_event(
                    "channel", "r-old", 1, {"text": "三天前的旧消息"}, now=now_ts - 72 * 3600
                )
                ev_other = db.enqueue_event(
                    "git_commit", "r-git", 5, {"commit": "abc123"}, now=now_ts - 200
                )
                ev_failed = db.enqueue_event(
                    "channel", "r-failed", 1, {"text": "手动标记 failed 的消息"}, now=now_ts - 100
                )
                assert ev_recent and ev_old and ev_other and ev_failed
                db.conn.execute(
                    "UPDATE events SET status = 'dead', attempts = 3, lease_until = 999 WHERE id IN (?, ?, ?)",
                    (ev_recent, ev_old, ev_other),
                )
                db.conn.execute(
                    "UPDATE events SET status = 'failed', attempts = 2, lease_until = 999 WHERE id = ?",
                    (ev_failed,),
                )
            finally:
                db.close()

            # Batch replay last 24h channel dead events
            buf1 = io.StringIO()
            with patch("sys.stdout", buf1):
                rc1 = hq_main(["retry", "--hq-dir", str(hq_dir), "--hours", "24"])
            self.assertEqual(rc1, 0)
            self.assertIn("已重放 1 条失败消息", buf1.getvalue())
            self.assertIn("最近失败的飞书消息", buf1.getvalue())

            db2 = HQDatabase(hq_dir / ".hq" / "runtime.sqlite")
            try:
                r1 = db2.get_event(ev_recent)
                r_old = db2.get_event(ev_old)
                r_git = db2.get_event(ev_other)
                self.assertEqual(r1["status"], "pending")
                self.assertEqual(r1["attempts"], 0)
                self.assertEqual(r1["lease_until"], 0)
                self.assertEqual(r_old["status"], "dead")
                self.assertEqual(r_git["status"], "dead")
            finally:
                db2.close()

            # Re-running batch replay finds nothing left
            buf2 = io.StringIO()
            with patch("sys.stdout", buf2):
                rc2 = hq_main(["retry", "--hq-dir", str(hq_dir)])
            self.assertEqual(rc2, 0)
            self.assertIn("没有需要重放的失败消息", buf2.getvalue())

            # Targeted --id replay works on old dead AND failed status events
            buf3 = io.StringIO()
            with patch("sys.stdout", buf3):
                rc3 = hq_main(["retry", "--hq-dir", str(hq_dir), "--id", str(ev_old)])
                rc4 = hq_main(["retry", "--hq-dir", str(hq_dir), "--id", str(ev_failed)])
            self.assertEqual(rc3, 0)
            self.assertEqual(rc4, 0)
            self.assertIn("三天前的旧消息", buf3.getvalue())
            self.assertIn("手动标记 failed 的消息", buf3.getvalue())

            db3 = HQDatabase(hq_dir / ".hq" / "runtime.sqlite")
            try:
                self.assertEqual(db3.get_event(ev_old)["status"], "pending")
                self.assertEqual(db3.get_event(ev_old)["attempts"], 0)
                self.assertEqual(db3.get_event(ev_failed)["status"], "pending")
                self.assertEqual(db3.get_event(ev_failed)["attempts"], 0)
            finally:
                db3.close()

            # Non-existent ID returns 1
            buf_miss = io.StringIO()
            with patch("sys.stdout", buf_miss):
                rc_miss = hq_main(["retry", "--hq-dir", str(hq_dir), "--id", "999999"])
            self.assertEqual(rc_miss, 1)
            self.assertIn("没有需要重放的失败消息", buf_miss.getvalue())

    def test_logs_tee_rotation_tail_and_systemd_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hq_dir = Path(tmp) / "logs-hq"
            with patch("sys.stdout", io.StringIO()):
                self.assertEqual(hq_main(["init", str(hq_dir)]), 0)
            log_path = hq_dir / ".hq" / "daemon.log"

            # 1) DaemonLogTee mirrors stdout, stderr, and logging StreamHandler + rotates on size
            fake_out = io.StringIO()
            fake_err = io.StringIO()
            test_logger = logging.getLogger("herdr_bot_test_tee")
            test_logger.setLevel(logging.INFO)
            test_logger.propagate = False
            handler = logging.StreamHandler(fake_out)
            test_logger.addHandler(handler)
            try:
                with patch("sys.stdout", fake_out), patch("sys.stderr", fake_err):
                    with DaemonLogTee(log_path, max_bytes=1024):
                        for i in range(40):
                            print(f"line-{i:02d} " + "x" * 30)
                        print("stderr-marker-line", file=sys.stderr)
                        test_logger.info("lark-logger-line")
            finally:
                test_logger.removeHandler(handler)

            self.assertTrue(log_path.is_file())
            self.assertTrue(Path(f"{log_path}.1").is_file())
            combined = Path(f"{log_path}.1").read_text(encoding="utf-8") + log_path.read_text(
                encoding="utf-8"
            )
            self.assertIn("line-00", combined)
            self.assertIn("line-39", combined)
            self.assertIn("stderr-marker-line", combined)
            self.assertIn("lark-logger-line", combined)

            # 2) `herdr-bot logs -n 5` prints last 5 lines from .hq/daemon.log
            out_tail = io.StringIO()
            with patch("sys.stdout", out_tail):
                rc_tail = hq_main(["logs", "--hq-dir", str(hq_dir), "-n", "5"])
            self.assertEqual(rc_tail, 0)
            tail_lines = out_tail.getvalue().splitlines()
            self.assertEqual(len(tail_lines), 5)
            self.assertIn("lark-logger-line", tail_lines[-1])
            self.assertIn("stderr-marker-line", tail_lines[-2])

            # 3) Fallback when .hq/daemon.log does not exist and journalctl has no entries
            log_path.unlink()
            Path(f"{log_path}.1").unlink()

            def fake_svc_cmd(cmd):
                if cmd[0] == "journalctl":
                    return subprocess.CompletedProcess(cmd, 0, stdout="-- No entries --\n", stderr="")
                if cmd[0] == "systemctl":
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout="● herdr-bot.service - active (running)\n  recent systemd line\n",
                        stderr="",
                    )
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

            out_fb = io.StringIO()
            with (
                patch("hq_pilot.cli._run_service_cmd", side_effect=fake_svc_cmd),
                patch("sys.stdout", out_fb),
            ):
                rc_fb = hq_main(["logs", "--hq-dir", str(hq_dir), "-n", "20"])
            self.assertEqual(rc_fb, 0)
            self.assertIn("recent systemd line", out_fb.getvalue())

    def test_start_auto_install_and_stop_all(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_home = Path(tmp) / "cfg"
            fake_home = Path(tmp) / "home"
            fake_home.mkdir()
            hq_dir = Path(tmp) / "svc-hq"

            with patch.dict(
                os.environ,
                {"HERDR_BOT_CONFIG_HOME": str(cfg_home), "HQ_DIR": ""},
                clear=False,
            ):
                with patch("sys.stdout", io.StringIO()):
                    self.assertEqual(hq_main(["init", str(hq_dir)]), 0)
                # Clear default_hq so we verify `start` remembers it
                if get_default_hq_file().exists():
                    get_default_hq_file().unlink()

                invoked: list[list[str]] = []

                def fake_subproc(cmd, capture_output=True, text=True, check=False):
                    invoked.append(list(cmd))
                    if cmd[:2] == ["systemctl", "--user"] and "show" in cmd:
                        return subprocess.CompletedProcess(
                            cmd,
                            0,
                            stdout="LoadState=loaded\nActiveState=active\nSubState=running\nMainPID=5555\n",
                            stderr="",
                        )
                    return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

                # 1) `start` when unit not installed -> auto-installs + enables + remembers default
                with (
                    patch("pathlib.Path.home", return_value=fake_home),
                    patch("hq_pilot.service_cli.subprocess.run", side_effect=fake_subproc),
                    patch("sys.stdout", io.StringIO()),
                ):
                    rc_s1 = hq_main(["start", "--hq-dir", str(hq_dir)])
                self.assertEqual(rc_s1, 0)
                self.assertTrue((fake_home / ".config" / "systemd" / "user" / "herdr-bot.service").is_file())
                self.assertIn(["systemctl", "--user", "enable", "--now", "herdr-bot.service"], invoked)
                self.assertEqual(get_default_hq_dir(), hq_dir.resolve())

                # 2) `start` when unit already installed -> calls `systemctl --user start`
                invoked.clear()
                with (
                    patch("pathlib.Path.home", return_value=fake_home),
                    patch("hq_pilot.service_cli.subprocess.run", side_effect=fake_subproc),
                    patch("sys.stdout", io.StringIO()),
                ):
                    rc_s2 = hq_main(["start", "--hq-dir", str(hq_dir)])
                self.assertEqual(rc_s2, 0)
                self.assertIn(["systemctl", "--user", "start", "herdr-bot.service"], invoked)

                # 3) `start --foreground` invokes `cmd_up`
                seen_up: list[tuple[str, float]] = []

                def fake_up(up_args):
                    seen_up.append((str(up_args.hq_dir), float(up_args.interval)))
                    return 0

                with patch("hq_pilot.cli.cmd_up", side_effect=fake_up):
                    rc_fg = hq_main(["start", "--hq-dir", str(hq_dir), "--foreground", "--interval", "3.5"])
                self.assertEqual(rc_fg, 0)
                self.assertEqual(seen_up, [(str(hq_dir.resolve()), 3.5)])

                # 4) `stop --all` stops systemd service, sends SIGTERM to daemon.pid, and kills hq-general
                pid_file = hq_dir / ".hq" / "daemon.pid"
                pid_file.write_text("5555", encoding="utf-8")
                term = _InspectableTerminal(
                    panes=[PaneInfo(name="hq-general", status="idle", agent_live=True)]
                )
                killed_pids: list[tuple[int, int]] = []
                invoked.clear()
                out_stop = io.StringIO()
                with (
                    patch("pathlib.Path.home", return_value=fake_home),
                    patch("hq_pilot.service_cli.subprocess.run", side_effect=fake_subproc),
                    patch("hq_pilot.cli._resolve_terminal_driver", return_value=term),
                    patch("os.kill", side_effect=lambda p, sig: killed_pids.append((p, sig))),
                    patch("sys.stdout", out_stop),
                ):
                    rc_stop = hq_main(["stop", "--hq-dir", str(hq_dir), "--all"])
                self.assertEqual(rc_stop, 0)
                self.assertIn(["systemctl", "--user", "stop", "herdr-bot.service"], invoked)
                self.assertEqual(killed_pids, [(5555, signal.SIGTERM)])
                self.assertEqual(term.killed_panes, ["hq-general"])
                self.assertIn("Closed managed pane: hq-general", out_stop.getvalue())


if __name__ == "__main__":
    unittest.main()
