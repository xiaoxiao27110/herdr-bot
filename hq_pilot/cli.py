"""Main `herdr-bot` CLI entrypoint."""

from __future__ import annotations

import argparse
from dataclasses import fields
from datetime import datetime, timedelta
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, TextIO, Tuple

from hq_pilot.agents.registry import get_agent_adapter
from hq_pilot.archiver import archive_eligible_sessions
from hq_pilot.channels.feishu import detect_feishu_chats
from hq_pilot.channels.telegram import detect_telegram_chats
from hq_pilot.chat_cli import run_chat_loop
from hq_pilot.config import (
    HQConfig,
    TUNING_DESCRIPTIONS,
    TuningConfig,
    ensure_default_hq_dir,
    get_default_hq_dir,
    get_default_hq_file,
    load_config,
    load_secrets_env,
    resolve_hq_dir,
    set_default_hq_dir,
    update_tuning_value,
)
from hq_pilot.daemon import (
    GENERAL_PANE_NAME,
    GENERAL_TRACKS,
    HQDaemon,
    _has_missing_conversation_warning,
    _is_unhealthy_pane_failure,
)
from hq_pilot.db import HQDatabase, summarize_event_payload
from hq_pilot.guards import run_memory_guard, run_oss_guard
from hq_pilot.service_cli import (
    _run_cmd as _run_service_cmd,
    get_systemd_service_state,
    install_systemd_service,
    register_service_subparser,
    restart_systemd_service,
    service_unit_exists,
    start_systemd_service,
    stop_systemd_service,
)
from hq_pilot.setup_cli import register_setup_subparser
from hq_pilot.syncer import sync_hq_repo
from hq_pilot.terminals.base import TerminalDriver, git_worktree_add
from hq_pilot.terminals.herdr import install_herdr_guide
from hq_pilot.terminals.registry import get_terminal_driver


DEFAULT_SERVICE_NAME = "herdr-bot"
DAEMON_LOG_MAX_BYTES = 5 * 1024 * 1024


def _templates_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "templates"


def _require_hq_workspace(hq_dir: Path) -> bool:
    if (hq_dir / "hq.yaml").is_file():
        return True
    print(
        f"错误: 未找到 HQ 工作区（{hq_dir / 'hq.yaml'} 不存在）。"
        "请传入 --hq-dir <dir>，或运行：herdr-bot use <hq-dir>",
        file=sys.stderr,
    )
    return False


def _resolve_terminal_driver(cfg: HQConfig) -> TerminalDriver:
    backend = cfg.terminal.backend
    bin_override = cfg.local.bin_overrides.get(backend)
    if not bin_override and backend == "auto":
        bin_override = cfg.local.bin_overrides.get("herdr")
    return get_terminal_driver(backend, bin_path=bin_override)


def _capture_pane_text_from_driver(
    term: TerminalDriver, pane_name: str, lines: int = 80
) -> str:
    capture_fn = getattr(term, "capture_pane", None)
    if callable(capture_fn):
        try:
            captured = str(capture_fn(pane_name) or "")
            if captured:
                return captured
        except Exception:
            pass
    try:
        text = str(term.read_pane(pane_name, lines=lines) or "")
        if text:
            return text
    except Exception:
        pass
    try:
        return str(term.read_visible_pane(pane_name, lines=min(lines, 40)) or "")
    except Exception:
        return ""


def _inspect_general_pane(
    term: TerminalDriver,
    pane_name: str = GENERAL_PANE_NAME,
) -> Dict[str, Any]:
    try:
        panes = term.list_panes()
    except Exception as exc:
        return {
            "exists": False,
            "pane": None,
            "status": "unavailable",
            "screen_text": "",
            "unhealthy": False,
            "reason": "",
            "missing_conversation": False,
            "error": str(exc),
        }

    target = None
    for p in panes:
        if p.name == pane_name and p.status != "exited" and p.agent_live is not False:
            target = p
            break

    if target is None:
        return {
            "exists": False,
            "pane": None,
            "status": "missing",
            "screen_text": "",
            "unhealthy": False,
            "reason": "",
            "missing_conversation": False,
            "error": "",
        }

    screen_text = _capture_pane_text_from_driver(term, pane_name, lines=80)
    unhealthy, reason = _is_unhealthy_pane_failure(RuntimeError(""), screen_text)
    missing_conv = _has_missing_conversation_warning(screen_text)
    reasons: List[str] = []
    if reason:
        reasons.append(reason)
    if missing_conv:
        reasons.append("missing_conversation")
    return {
        "exists": True,
        "pane": target,
        "status": target.status or "unknown",
        "screen_text": screen_text,
        "unhealthy": bool(unhealthy or missing_conv),
        "reason": ", ".join(reasons),
        "missing_conversation": missing_conv,
        "error": "",
    }


def _read_pid_status(hq_dir: Path) -> Tuple[Optional[int], bool]:
    pid_file = hq_dir / ".hq" / "daemon.pid"
    if not pid_file.is_file():
        return None, False
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None, False
    if pid <= 0:
        return None, False
    try:
        os.kill(pid, 0)
        return pid, True
    except ProcessLookupError:
        return pid, False
    except PermissionError:
        return pid, True
    except OSError:
        return pid, False


def _format_duration_compact(seconds: int) -> str:
    sec = max(0, int(seconds))
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        m, s = divmod(sec, 60)
        return f"{m}m{s}s" if s else f"{m}m"
    h, rem = divmod(sec, 3600)
    m = rem // 60
    return f"{h}h{m}m" if m else f"{h}h"


class _RotatingLogSink:
    """Thread-safe line-flushed log sink with single-backup size rotation (`.1`)."""

    def __init__(self, log_path: Path, max_bytes: int = DAEMON_LOG_MAX_BYTES) -> None:
        self.log_path = Path(log_path)
        self.backup_path = Path(f"{self.log_path}.1")
        self.max_bytes = max(1024, int(max_bytes))
        self._lock = threading.Lock()
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._size = self.log_path.stat().st_size if self.log_path.exists() else 0
        self._fh: Optional[TextIO] = self.log_path.open("a", encoding="utf-8")

    def _rotate_locked(self) -> None:
        if self._fh is not None:
            try:
                self._fh.flush()
                self._fh.close()
            except OSError:
                pass
            self._fh = None
        if self.log_path.exists():
            try:
                os.replace(self.log_path, self.backup_path)
            except OSError:
                pass
        self._fh = self.log_path.open("a", encoding="utf-8")
        self._size = 0

    def write(self, data: str) -> None:
        if not data:
            return
        byte_len = len(data.encode("utf-8", errors="replace"))
        with self._lock:
            if self._fh is None:
                return
            if self._size > 0 and self._size + byte_len > self.max_bytes:
                self._rotate_locked()
            if self._fh is None:
                return
            try:
                self._fh.write(data)
                self._size += byte_len
                if "\n" in data:
                    self._fh.flush()
            except OSError:
                pass

    def flush(self) -> None:
        with self._lock:
            if self._fh is not None:
                try:
                    self._fh.flush()
                except OSError:
                    pass

    def close(self) -> None:
        with self._lock:
            if self._fh is not None:
                try:
                    self._fh.flush()
                    self._fh.close()
                except OSError:
                    pass
                self._fh = None


class _TeeStream:
    """Text stream wrapper that mirrors output to both an original stream and a log sink."""

    def __init__(self, original: TextIO, sink: _RotatingLogSink) -> None:
        self._original = original
        self._sink = sink
        self.encoding = getattr(original, "encoding", "utf-8") or "utf-8"
        self.errors = getattr(original, "errors", "replace") or "replace"

    def write(self, data: str) -> int:
        if not isinstance(data, str):
            data = str(data)
        try:
            self._original.write(data)
            if "\n" in data:
                self._original.flush()
        except OSError:
            pass
        self._sink.write(data)
        return len(data)

    def flush(self) -> None:
        try:
            self._original.flush()
        except OSError:
            pass
        self._sink.flush()

    def isatty(self) -> bool:
        fn = getattr(self._original, "isatty", None)
        return bool(fn()) if callable(fn) else False

    def fileno(self) -> int:
        return self._original.fileno()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._original, name)


class DaemonLogTee:
    """Context manager teeing stdout, stderr, and active StreamHandlers to `.hq/daemon.log`."""

    def __init__(self, log_path: Path, max_bytes: int = DAEMON_LOG_MAX_BYTES) -> None:
        self.log_path = Path(log_path)
        self.max_bytes = max_bytes
        self._sink: Optional[_RotatingLogSink] = None
        self._orig_stdout: Optional[TextIO] = None
        self._orig_stderr: Optional[TextIO] = None
        self._rebound_handlers: List[Tuple[logging.StreamHandler[Any], Any]] = []

    def __enter__(self) -> "DaemonLogTee":
        self._sink = _RotatingLogSink(self.log_path, max_bytes=self.max_bytes)
        self._orig_stdout = sys.stdout
        self._orig_stderr = sys.stderr
        tee_out = _TeeStream(self._orig_stdout, self._sink)
        tee_err = _TeeStream(self._orig_stderr, self._sink)
        sys.stdout = tee_out  # type: ignore[assignment]
        sys.stderr = tee_err  # type: ignore[assignment]

        # Also redirect already-registered StreamHandlers (e.g. Lark SDK logger)
        loggers: List[logging.Logger] = [logging.getLogger()]
        for obj in list(logging.root.manager.loggerDict.values()):
            if isinstance(obj, logging.Logger):
                loggers.append(obj)
        seen: set[int] = set()
        for lg in loggers:
            for h in lg.handlers:
                if id(h) in seen or not isinstance(h, logging.StreamHandler):
                    continue
                seen.add(id(h))
                if h.stream is self._orig_stdout:
                    self._rebound_handlers.append((h, self._orig_stdout))
                    h.stream = tee_out
                elif h.stream is self._orig_stderr:
                    self._rebound_handlers.append((h, self._orig_stderr))
                    h.stream = tee_err
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        for h, orig_stream in self._rebound_handlers:
            try:
                h.flush()
            except Exception:
                pass
            h.stream = orig_stream
        self._rebound_handlers.clear()
        if self._orig_stdout is not None:
            sys.stdout = self._orig_stdout
        if self._orig_stderr is not None:
            sys.stderr = self._orig_stderr
        if self._sink is not None:
            self._sink.close()
            self._sink = None


def _read_tail_lines(log_path: Path, n: int) -> List[str]:
    if n <= 0:
        return []
    lines: List[str] = []
    if log_path.is_file():
        try:
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
    if len(lines) < n:
        backup = Path(f"{log_path}.1")
        if backup.is_file():
            try:
                prev_lines = backup.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                prev_lines = []
            needed = n - len(lines)
            if prev_lines:
                lines = prev_lines[-needed:] + lines
    return lines[-n:]


_TS_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})\b")


def _extract_log_timestamp(line: str) -> str:
    m = _TS_RE.search(line)
    return m.group(1) if m else ""


def _parse_channel_status_from_text(channel_backend: str, text: str) -> str:
    backend = (channel_backend or "unknown").strip().lower()
    if backend == "local":
        return "local (terminal)"
    if not text:
        return f"{backend}: unknown"

    disconnect_markers = (
        "disconnected to ",
        "connect failed",
        "trying to reconnect",
        "receive message loop exit",
        "ping failed",
        "ws disconnected",
        "disconnected",
    )
    connect_markers = (
        "connected to ",
        "reconnected",
        "ping success",
        "receive pong",
        "ws connected",
    )

    for raw_line in reversed(text.splitlines()):
        line = raw_line.strip()
        if not line:
            continue
        lowered = line.lower()
        ts = _extract_log_timestamp(line)
        if any(m in lowered for m in disconnect_markers):
            detail = ts or "recent log"
            if "connect failed" in lowered:
                detail = f"{ts}, connect failed" if ts else "connect failed"
            elif "trying to reconnect" in lowered:
                detail = f"{ts}, reconnecting" if ts else "reconnecting"
            return f"{backend}: disconnected ({detail})"
        if any(m in lowered for m in connect_markers):
            detail = ts or "recent log"
            return f"{backend}: connected ({detail})"

    return f"{backend}: unknown"


def _detect_channel_status(
    cfg: HQConfig,
    service_name: str = DEFAULT_SERVICE_NAME,
) -> str:
    backend = (cfg.channel.backend or "unknown").strip().lower()
    if backend == "local":
        return "local (terminal)"

    log_path = cfg.hq_dir / ".hq" / "daemon.log"
    if log_path.is_file():
        tail_text = "\n".join(_read_tail_lines(log_path, 200))
        parsed = _parse_channel_status_from_text(backend, tail_text)
        if not parsed.endswith(": unknown"):
            return parsed

    res = _run_service_cmd(
        ["systemctl", "--user", "status", f"{service_name}.service", "-n", "50", "--no-pager"]
    )
    combined = "\n".join(part for part in (res.stdout, res.stderr) if part)
    if combined.strip():
        return _parse_channel_status_from_text(backend, combined)
    return f"{backend}: unknown"


# ---------------------------------------------------------------------------
# 7 Core User-Facing Commands
# ---------------------------------------------------------------------------


def cmd_use(args: argparse.Namespace) -> int:
    raw_dir = getattr(args, "dir", None)
    cfg_file = get_default_hq_file()
    if raw_dir is None:
        effective = resolve_hq_dir(None)
        saved = get_default_hq_dir()
        has_yaml = (effective / "hq.yaml").is_file()
        status_note = "有效" if has_yaml else "未找到 hq.yaml"
        print(f"当前生效工作区: {effective.resolve()} ({status_note})")
        print(f"默认工作区记忆: {saved if saved is not None else '(未设置)'}")
        print(f"配置文件路径: {cfg_file}")
        if not has_yaml:
            print("提示: 运行 herdr-bot use <hq-dir> 设置默认 HQ 工作区。")
        return 0

    target = Path(raw_dir).expanduser().resolve()
    if not (target / "hq.yaml").is_file():
        print(
            f"错误: {target} 不是有效的 HQ 工作区（未找到 {target / 'hq.yaml'}）。",
            file=sys.stderr,
        )
        return 1

    saved_path = set_default_hq_dir(target)
    print(f"已设置默认 HQ 工作区: {saved_path}")
    print(f"记忆文件: {cfg_file}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    hq_dir = resolve_hq_dir(getattr(args, "hq_dir", None))
    if not _require_hq_workspace(hq_dir):
        return 1

    cfg = load_config(hq_dir)
    now_ts = int(time.time())

    # 1. Workspace
    model_str = cfg.agent.model or "default"
    print(
        f"Workspace: {cfg.hq_dir} "
        f"({cfg.project_name}, agent={cfg.agent.backend}, model={model_str}, effort={cfg.agent.default_effort})"
    )

    # 2. Daemon
    svc_state: Dict[str, Any] = {}
    try:
        svc_state = get_systemd_service_state(DEFAULT_SERVICE_NAME)
    except Exception:
        svc_state = {}
    pid_val, pid_alive = _read_pid_status(cfg.hq_dir)
    if svc_state.get("active"):
        eff_pid = svc_state.get("main_pid") or pid_val or 0
        sub_state = svc_state.get("sub_state") or "running"
        pid_part = f", pid={eff_pid}" if eff_pid else ""
        print(f"Daemon: running (systemd {DEFAULT_SERVICE_NAME}.service, active/{sub_state}{pid_part})")
    elif pid_alive and pid_val is not None:
        print(f"Daemon: running (pid={pid_val}, foreground)")
    elif svc_state.get("installed"):
        act = svc_state.get("active_state") or "inactive"
        print(f"Daemon: stopped (systemd {DEFAULT_SERVICE_NAME}.service: {act})")
    else:
        print("Daemon: stopped")

    # 3. Channel
    try:
        chan_status = _detect_channel_status(cfg, service_name=DEFAULT_SERVICE_NAME)
    except Exception:
        chan_status = f"{cfg.channel.backend}: unknown"
    print(f"Channel: {chan_status}")

    # 4. hq-general Pane
    try:
        term = _resolve_terminal_driver(cfg)
        pane_info = _inspect_general_pane(term, GENERAL_PANE_NAME)
    except Exception as exc:
        pane_info = {"exists": False, "status": "unavailable", "unhealthy": False, "reason": "", "error": str(exc)}

    if pane_info.get("unhealthy"):
        reason_desc = pane_info.get("reason") or "unhealthy"
        p_status = pane_info.get("status") or "unknown"
        print(
            f"{GENERAL_PANE_NAME} Pane: UNHEALTHY ({reason_desc}, status={p_status}) "
            "— 运行 herdr-bot restart 可自动修复"
        )
    elif pane_info.get("exists"):
        pane_obj = pane_info.get("pane")
        attached_note = " (attached)" if getattr(pane_obj, "attached", False) else ""
        print(f"{GENERAL_PANE_NAME} Pane: {pane_info.get('status', 'unknown')}{attached_note}")
    elif pane_info.get("status") == "unavailable":
        print(f"{GENERAL_PANE_NAME} Pane: unavailable ({pane_info.get('error', '')})")
    else:
        print(f"{GENERAL_PANE_NAME} Pane: missing")

    # 5 & 6 & 7. Inbox, Memory, Sessions (read-only: avoid creating sqlite if missing)
    db_path = cfg.hq_dir / ".hq" / "runtime.sqlite"
    if not db_path.is_file():
        print("Inbox: pending=0, waiting=0, dead(24h)=0")
        print("Memory: last_dream_status=-, last_dream_date=-, distill_dirty=0, cooldown=0s")
        print("Sessions (0):")
        return 0

    db = HQDatabase(db_path)
    try:
        counts = db.count_events_by_status(["pending", "waiting_general", "leased"])
        dead_24h = db.list_recent_dead_events(
            source="channel",
            since_ts=now_ts - 86400,
            limit=50,
        )
        print(
            f"Inbox: pending={counts.get('pending', 0)}, "
            f"waiting={counts.get('waiting_general', 0)}, "
            f"dead(24h)={len(dead_24h)}"
        )
        if dead_24h:
            for ev in dead_24h[:3]:
                ts_str = datetime.fromtimestamp(ev.created_at).strftime("%m-%d %H:%M")
                summary = summarize_event_payload(ev.source, ev.payload, max_len=60)
                print(f"  - #{ev.id} [{ts_str}] {summary}")
            print("  提示: 运行 herdr-bot retry 可一键重放")

        last_dream_status = db.get_meta("last_dream_status") or "-"
        last_dream_date = db.get_meta("last_dream_date") or "-"
        distill_dirty = 1 if db.get_meta("distill_dirty") == "1" else 0
        try:
            cooldown_until = int(db.get_meta("distill_cooldown_until", "0") or "0")
        except ValueError:
            cooldown_until = 0
        cooldown_rem = max(0, cooldown_until - now_ts)
        print(
            f"Memory: last_dream_status={last_dream_status}, "
            f"last_dream_date={last_dream_date}, "
            f"distill_dirty={distill_dirty}, "
            f"cooldown={_format_duration_compact(cooldown_rem)}"
        )

        sessions = db.list_sessions()
        print(f"Sessions ({len(sessions)}):")
        for s in sessions:
            topic_str = s.get("topic_slug") or "-"
            print(
                f"  - {s['session_key']} | track={s['track']} | status={s['status']} "
                f"| pinned={s['pinned']} | topic={topic_str} "
                f"| branch={s.get('branch_name') or '-'} "
                f"| agent_id={s.get('agent_session_id') or '-'}"
            )
    finally:
        db.close()
    return 0


def cmd_start(args: argparse.Namespace) -> int:
    hq_dir = resolve_hq_dir(getattr(args, "hq_dir", None))
    if not _require_hq_workspace(hq_dir):
        return 1

    if getattr(args, "foreground", False):
        ensure_default_hq_dir(hq_dir, overwrite=False)
        up_args = argparse.Namespace(
            hq_dir=str(hq_dir),
            interval=float(getattr(args, "interval", 2.0)),
        )
        return cmd_up(up_args)

    if not service_unit_exists(DEFAULT_SERVICE_NAME):
        rc = install_systemd_service(hq_dir, name=DEFAULT_SERVICE_NAME, render_only=False)
        if rc == 0:
            ensure_default_hq_dir(hq_dir, overwrite=False)
        return rc

    res = start_systemd_service(DEFAULT_SERVICE_NAME)
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "start failed").strip()
        print(
            f"Error: systemctl --user start {DEFAULT_SERVICE_NAME}.service failed: {err}",
            file=sys.stderr,
        )
        return res.returncode or 1

    ensure_default_hq_dir(hq_dir, overwrite=False)
    print(f"Started {DEFAULT_SERVICE_NAME}.service (workspace: {hq_dir})")
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    hq_dir = resolve_hq_dir(getattr(args, "hq_dir", None))
    stopped_any = False

    try:
        svc_state = get_systemd_service_state(DEFAULT_SERVICE_NAME)
    except Exception:
        svc_state = {}

    if svc_state.get("active") or svc_state.get("active_state") in {"active", "activating"}:
        res = stop_systemd_service(DEFAULT_SERVICE_NAME)
        if res.returncode == 0:
            stopped_any = True
            print(f"Stopped systemd service {DEFAULT_SERVICE_NAME}.service")
        else:
            err = (res.stderr or res.stdout or "stop failed").strip()
            print(
                f"[warn] systemctl --user stop {DEFAULT_SERVICE_NAME}.service failed: {err}",
                file=sys.stderr,
            )

    pid_file = hq_dir / ".hq" / "daemon.pid"
    if pid_file.exists():
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
            os.kill(pid, signal.SIGTERM)
            stopped_any = True
            print(f"Sent SIGTERM to daemon pid {pid}")
        except ProcessLookupError:
            if not stopped_any:
                print(f"Daemon pid {pid} is not running (stale daemon.pid).")
        except (OSError, ValueError) as exc:
            if not stopped_any:
                print(f"[warn] Could not stop daemon pid: {exc}", file=sys.stderr)
    elif not stopped_any:
        print("Daemon is not running (no daemon.pid).")

    if getattr(args, "all", False):
        try:
            if (hq_dir / "hq.yaml").is_file():
                cfg = load_config(hq_dir)
                term = _resolve_terminal_driver(cfg)
            else:
                term = get_terminal_driver("auto")
            term.kill_pane(GENERAL_PANE_NAME)
            print(f"Closed managed pane: {GENERAL_PANE_NAME}")
        except Exception as exc:
            print(f"[warn] Failed to close {GENERAL_PANE_NAME} pane: {exc}", file=sys.stderr)

    return 0


def _replay_dead_events(
    hq_dir: Path,
    *,
    event_id: Optional[int] = None,
    hours: float = 24.0,
) -> int:
    db_path = hq_dir / ".hq" / "runtime.sqlite"
    if not db_path.is_file():
        print("没有需要重放的失败消息")
        return 1 if event_id is not None else 0

    now_ts = int(time.time())
    db = HQDatabase(db_path)
    try:
        if event_id is not None:
            requeued = db.requeue_dead_events(event_ids=[int(event_id)], now=now_ts)
        else:
            since_ts = max(0, int(now_ts - max(0.0, float(hours)) * 3600))
            requeued = db.requeue_dead_events(
                source="channel",
                since_ts=since_ts,
                now=now_ts,
            )
    finally:
        db.close()

    if not requeued:
        if event_id is not None:
            print(f"没有需要重放的失败消息（未找到 dead/failed 事件 #{event_id}）")
            return 1
        print("没有需要重放的失败消息")
        return 0

    print(f"已重放 {len(requeued)} 条失败消息（状态已重置为 pending）：")
    for item in requeued:
        print(f"  - #{item['id']} ({item['source']}) {item['summary']}")
    return 0


def cmd_retry(args: argparse.Namespace) -> int:
    hq_dir = resolve_hq_dir(getattr(args, "hq_dir", None))
    if not _require_hq_workspace(hq_dir):
        return 1
    return _replay_dead_events(
        hq_dir,
        event_id=getattr(args, "event_id", None),
        hours=float(getattr(args, "hours", 24.0)),
    )


def cmd_restart(args: argparse.Namespace) -> int:
    hq_dir = resolve_hq_dir(getattr(args, "hq_dir", None))
    if not _require_hq_workspace(hq_dir):
        return 1

    cfg = load_config(hq_dir)
    reset_pane = bool(getattr(args, "reset", False))
    retry_dead = bool(getattr(args, "retry", False))

    # 1. Inspect hq-general pane health and auto-heal if needed
    term: Optional[TerminalDriver] = None
    pane_info: Dict[str, Any] = {
        "exists": False,
        "status": "unknown",
        "unhealthy": False,
        "reason": "",
        "missing_conversation": False,
    }
    try:
        term = _resolve_terminal_driver(cfg)
        pane_info = _inspect_general_pane(term, GENERAL_PANE_NAME)
    except Exception as exc:
        print(f"[warn] 检查 {GENERAL_PANE_NAME} 面板状态失败: {exc}", file=sys.stderr)

    should_kill = reset_pane or bool(pane_info.get("unhealthy"))
    if should_kill:
        if pane_info.get("missing_conversation"):
            db_path = cfg.hq_dir / ".hq" / "runtime.sqlite"
            if db_path.is_file():
                db = HQDatabase(db_path)
                try:
                    for sess in db.list_sessions(statuses=["active"]):
                        if sess.get("track") in GENERAL_TRACKS:
                            db.update_session(
                                str(sess["session_key"]),
                                agent_session_id=None,
                                transcript_path=None,
                                reply_line_offset=0,
                            )
                            print(
                                f"已清理过期 #General 会话绑定（{sess['session_key']}），"
                                "重建后将自动开启新对话。"
                            )
                finally:
                    db.close()

        if term is not None:
            try:
                term.kill_pane(GENERAL_PANE_NAME)
            except Exception as exc:
                print(f"[warn] 关闭 {GENERAL_PANE_NAME} 面板失败: {exc}", file=sys.stderr)

        if reset_pane:
            print(f"已按 --reset 强制关闭 {GENERAL_PANE_NAME} 面板，重启后将自动重建。")
        else:
            reason_desc = pane_info.get("reason") or "异常"
            print(
                f"检测到 {GENERAL_PANE_NAME} 面板异常（{reason_desc}），"
                "已自动关闭坏面板，重启后将自动重建。"
            )
    elif pane_info.get("exists"):
        print(
            f"{GENERAL_PANE_NAME} 状态正常已保留"
            "（如需强制重建请用 herdr-bot restart --reset）"
        )
    else:
        print(f"{GENERAL_PANE_NAME} 面板当前不存在，重启后将自动拉起。")

    # 2. Restart daemon service
    svc_state: Dict[str, Any] = {}
    try:
        svc_state = get_systemd_service_state(DEFAULT_SERVICE_NAME)
    except Exception:
        svc_state = {}

    if svc_state.get("installed"):
        res = restart_systemd_service(DEFAULT_SERVICE_NAME)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "restart failed").strip()
            print(
                f"Error: systemctl --user restart {DEFAULT_SERVICE_NAME}.service failed: {err}",
                file=sys.stderr,
            )
            return res.returncode or 1
        print(f"已重启后台服务 {DEFAULT_SERVICE_NAME}.service。")
    else:
        pid_val, pid_alive = _read_pid_status(cfg.hq_dir)
        if pid_alive and pid_val is not None:
            print(
                f"未安装 systemd 用户服务（检测到前台进程 pid={pid_val}）；"
                "请重启前台进程，或运行 herdr-bot start 安装常驻服务。"
            )
        else:
            print("未安装 systemd 用户服务，运行 herdr-bot start 可安装并启动常驻服务。")

    # 3. Optional dead-event replay or reminder
    if retry_dead:
        _replay_dead_events(cfg.hq_dir, hours=24.0)
    else:
        db_path = cfg.hq_dir / ".hq" / "runtime.sqlite"
        if db_path.is_file():
            db = HQDatabase(db_path)
            try:
                dead_recent = db.list_recent_dead_events(
                    source="channel",
                    since_ts=int(time.time()) - 86400,
                    limit=100,
                )
            finally:
                db.close()
            if dead_recent:
                print(
                    f"发现 {len(dead_recent)} 条失败消息，运行 herdr-bot retry 可一键重放"
                )
    return 0


def cmd_logs(args: argparse.Namespace) -> int:
    hq_dir = resolve_hq_dir(getattr(args, "hq_dir", None))
    lines_n = max(0, int(getattr(args, "lines", 50)))
    follow = bool(getattr(args, "follow", False))
    log_path = hq_dir / ".hq" / "daemon.log"

    if log_path.is_file():
        initial_lines = _read_tail_lines(log_path, lines_n)
        for line in initial_lines:
            print(line)
        sys.stdout.flush()

        if not follow:
            return 0

        try:
            cur_stat = log_path.stat()
            cur_inode = cur_stat.st_ino
            offset = cur_stat.st_size
            while True:
                time.sleep(0.25)
                try:
                    st = log_path.stat()
                except FileNotFoundError:
                    continue
                if st.st_ino != cur_inode or st.st_size < offset:
                    cur_inode = st.st_ino
                    offset = 0
                if st.st_size > offset:
                    with log_path.open("r", encoding="utf-8", errors="replace") as fh:
                        fh.seek(offset)
                        chunk = fh.read()
                        offset = fh.tell()
                    if chunk:
                        sys.stdout.write(chunk)
                        sys.stdout.flush()
        except KeyboardInterrupt:
            return 0

    # Fallback when .hq/daemon.log does not yet exist
    unit_name = f"{DEFAULT_SERVICE_NAME}.service"
    if follow:
        try:
            proc = subprocess.run(
                ["journalctl", "--user", "-u", unit_name, "-n", str(lines_n), "-f"],
                check=False,
            )
            if proc.returncode == 0:
                return 0
        except KeyboardInterrupt:
            return 0
        except FileNotFoundError:
            pass
        status_res = _run_service_cmd(
            ["systemctl", "--user", "status", unit_name, "-n", str(lines_n), "--no-pager"]
        )
        if status_res.stdout:
            sys.stdout.write(status_res.stdout)
        elif status_res.stderr:
            sys.stderr.write(status_res.stderr)
        print(
            f"[note] 未找到本地日志文件 {log_path}，待服务重启后将自动落盘。",
            file=sys.stderr,
        )
        return 0

    j_res = _run_service_cmd(
        ["journalctl", "--user", "-u", unit_name, "-n", str(lines_n), "--no-pager"]
    )
    j_out = (j_res.stdout or "").strip()
    if j_res.returncode == 0 and j_out and j_out != "-- No entries --":
        sys.stdout.write(j_res.stdout)
        return 0

    s_res = _run_service_cmd(
        ["systemctl", "--user", "status", unit_name, "-n", str(lines_n), "--no-pager"]
    )
    if (s_res.stdout or "").strip():
        sys.stdout.write(s_res.stdout)
        return 0

    print(
        f"暂无日志：未找到 {log_path}，且 systemd 用户日志不可用。"
        "请先运行 herdr-bot start 启动服务。"
    )
    return 0


# ---------------------------------------------------------------------------
# Internal / Advanced Commands (Hidden from top-level --help, 100% compatible)
# ---------------------------------------------------------------------------


def cmd_init(args: argparse.Namespace) -> int:
    target = Path(args.dir).expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)
    for sub in ("memory/contracts", "tasks", "notes/archive", ".hq/worktrees", ".hq/logs"):
        (target / sub).mkdir(parents=True, exist_ok=True)

    tdir = _templates_dir()
    copies = [
        ("hq.example.yaml", "hq.yaml"),
        ("repo-boundaries.example.yaml", "repo-boundaries.yaml"),
        ("AGENTS.example.md", "AGENTS.md"),
        ("user-notes.example.md", "memory/user-notes.md"),
        ("secrets.env.example", ".hq/secrets.env.example"),
    ]
    for src_name, dst_rel in copies:
        src = tdir / src_name
        dst = target / dst_rel
        if src.exists() and not dst.exists():
            shutil.copyfile(src, dst)

    gi = target / ".gitignore"
    if not gi.exists():
        gi.write_text(".hq/\n", encoding="utf-8")

    decisions = target / "memory" / "decisions.md"
    if not decisions.exists():
        decisions.write_text("# Architecture Decisions\n\n", encoding="utf-8")

    wip = target / "tasks" / "active-wip.md"
    if not wip.exists():
        wip.write_text("# Active Cross-Repo WIP\n\n", encoding="utf-8")

    today = target / "notes" / "today.md"
    if not today.exists():
        today.write_text("# Today WAL [UNVERIFIED / TODAY ONLY]\n\n", encoding="utf-8")

    local_ex = target / ".hq" / "local.yaml.example"
    if not local_ex.exists():
        local_ex.write_text("repo_paths: {}\nbin_overrides: {}\n", encoding="utf-8")

    ensure_default_hq_dir(target, overwrite=False)
    print(f"Initialized HQ workspace at {target}")
    return 0


def cmd_bootstrap(args: argparse.Namespace) -> int:
    hq_dir = resolve_hq_dir(args.hq_dir)
    cfg = load_config(hq_dir)
    for name, repo in sorted(cfg.repos.items()):
        target = cfg.get_repo_path(name)
        if target.exists():
            print(f"[ok] {name} already exists at {target}")
            continue
        if not repo.git_url:
            print(f"[skip] {name} has no git_url configured")
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "clone", "--branch", repo.default_branch, repo.git_url, str(target)],
            check=True,
        )
        print(f"[cloned] {name} -> {target}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    hq_dir = resolve_hq_dir(args.hq_dir)
    cfg = load_config(hq_dir)
    print(f"Project: {cfg.project_name} ({cfg.hq_dir})")
    print(f"git: {shutil.which('git') or 'MISSING'}")
    agent_bin = cfg.get_agent_bin_override() or shutil.which(cfg.agent.backend)
    try:
        adapter = get_agent_adapter(cfg.agent.backend, bin_path=cfg.get_agent_bin_override())
        override = cfg.get_agent_bin_override(adapter_name=adapter.name) or ""
        agent_bin = adapter.detect_bin(existing_override=override) or None
    except Exception:
        pass
    print(f"agent ({cfg.agent.backend}): {agent_bin or 'NOT FOUND'}")
    herdr_path = (
        cfg.local.bin_overrides.get("herdr")
        or shutil.which("herdr")
        or (
            str(Path.home() / ".local" / "bin" / "herdr")
            if (Path.home() / ".local" / "bin" / "herdr").is_file()
            else None
        )
    )
    tmux_path = cfg.local.bin_overrides.get("tmux") or shutil.which("tmux")
    print(f"herdr: {herdr_path or 'NOT FOUND'}")
    print(f"tmux: {tmux_path or 'NOT FOUND'}")
    if not herdr_path:
        print("\n" + install_herdr_guide())
    secrets = load_secrets_env(cfg.hq_dir)
    print(f"\nsecrets.env keys: {sorted(secrets.keys()) if secrets else '(none)'}")
    return 0


def cmd_task_spawn(args: argparse.Namespace) -> int:
    repo = getattr(args, "repo_opt", None) or getattr(args, "repo_pos", None)
    slug = getattr(args, "slug_opt", None) or getattr(args, "slug_pos", None)
    prompt = (
        args.prompt_opt
        if getattr(args, "prompt_opt", None) is not None
        else getattr(args, "prompt_pos", None)
    )
    if not repo or not slug or prompt is None:
        print(
            "Usage: herdr-bot task spawn <repo> <slug> <prompt> [--hq-dir DIR]",
            file=sys.stderr,
        )
        return 2

    hq_dir = resolve_hq_dir(args.hq_dir)
    daemon = HQDaemon(hq_dir)
    try:
        sess = daemon.spawn_task(repo, slug, prompt)
        print(
            f"Spawned {sess['session_key']} | pane={sess['pane_name']} "
            f"| branch={sess['branch_name']} | worktree={sess['worktree_path']}"
        )
        return 0
    finally:
        daemon.close()


def cmd_seal(args: argparse.Namespace) -> int:
    hq_dir = resolve_hq_dir(args.hq_dir)
    daemon = HQDaemon(hq_dir)
    try:
        try:
            sess = daemon.seal_session(args.session_key, reason=args.reason)
        except KeyError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"Sealed {sess['session_key']}")
        return 0
    finally:
        daemon.close()


_DURATION_UNIT_SEC = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_DURATION_TOKEN_RE = re.compile(r"(\d+)\s*([smhdSMHD])")


def parse_duration_seconds(spec: str) -> int:
    """Parse human duration strings such as '30s', '15m', '2h', '1d', or '1h30m'."""
    raw = (spec or "").strip()
    if not raw:
        raise ValueError("Duration must not be empty")
    pos = 0
    total = 0
    for match in _DURATION_TOKEN_RE.finditer(raw):
        if match.start() != pos:
            raise ValueError(f"Invalid duration format: {spec!r}")
        total += int(match.group(1)) * _DURATION_UNIT_SEC[match.group(2).lower()]
        pos = match.end()
    if pos != len(raw) or total <= 0:
        raise ValueError(f"Invalid duration format: {spec!r}")
    return total


def parse_fire_at(spec: str, now: Optional[int] = None) -> int:
    """Parse --at time spec: unix_ts, 'YYYY-MM-DD HH:MM[:SS]', or 'HH:MM[:SS]'."""
    raw = (spec or "").strip()
    if not raw:
        raise ValueError("Time specification must not be empty")
    ts_now = int(now if now is not None else time.time())
    if raw.isdigit():
        return int(raw)
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M",
    ):
        try:
            return int(datetime.strptime(raw, fmt).timestamp())
        except ValueError:
            continue
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            parsed_t = datetime.strptime(raw, fmt)
            base = datetime.fromtimestamp(ts_now)
            candidate = base.replace(
                hour=parsed_t.hour,
                minute=parsed_t.minute,
                second=parsed_t.second,
                microsecond=0,
            )
            if int(candidate.timestamp()) <= ts_now:
                candidate += timedelta(days=1)
            return int(candidate.timestamp())
        except ValueError:
            continue
    raise ValueError(f"Unsupported --at time format: {spec!r}")


def cmd_timer_set(args: argparse.Namespace) -> int:
    in_spec = getattr(args, "in_spec", None)
    at_spec = getattr(args, "at_spec", None)
    every_spec = getattr(args, "every", None)

    if in_spec and at_spec:
        print("Cannot specify both --in and --at.", file=sys.stderr)
        return 2

    now_ts = int(time.time())
    try:
        every_sec = parse_duration_seconds(every_spec) if every_spec else 0
        kind = "recurring" if every_spec else "once"
        if in_spec:
            fire_at = now_ts + parse_duration_seconds(in_spec)
        elif at_spec:
            fire_at = parse_fire_at(at_spec, now=now_ts)
        elif every_spec:
            fire_at = now_ts + every_sec
        else:
            print("Must specify --in, --at, or --every.", file=sys.stderr)
            return 2
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    session_key = (
        args.session
        if args.session is not None
        else (os.environ.get("HQ_SESSION_KEY") or None)
    )
    hq_dir = resolve_hq_dir(args.hq_dir)
    cfg = load_config(hq_dir)
    db = HQDatabase(cfg.hq_dir / ".hq" / "runtime.sqlite")
    try:
        timer = db.create_timer(
            reason=args.reason,
            fire_at=fire_at,
            kind=kind,
            every_sec=every_sec,
            session_key=session_key,
            name=args.name,
            now=now_ts,
        )
    finally:
        db.close()

    next_iso = datetime.fromtimestamp(int(timer["next_fire_at"])).strftime("%Y-%m-%d %H:%M:%S")
    every_note = f" | every={timer['every_sec']}s" if timer["kind"] == "recurring" else ""
    name_note = f" | name={timer['name']}" if timer.get("name") else ""
    print(
        f"Scheduled timer #{timer['id']} | kind={timer['kind']} "
        f"| next_fire_at={next_iso} ({timer['next_fire_at']}){every_note} "
        f"| session={timer.get('session_key') or 'general'}{name_note} "
        f"| reason={timer['reason']}"
    )
    return 0


def cmd_timer_list(args: argparse.Namespace) -> int:
    hq_dir = resolve_hq_dir(args.hq_dir)
    cfg = load_config(hq_dir)
    db = HQDatabase(cfg.hq_dir / ".hq" / "runtime.sqlite")
    try:
        timers = db.list_timers(statuses=None if args.all else ["active"])
    finally:
        db.close()

    if not timers:
        print("No timers found.")
        return 0

    print(f"Timers ({len(timers)}):")
    for t in timers:
        next_iso = datetime.fromtimestamp(int(t["next_fire_at"])).strftime("%Y-%m-%d %H:%M:%S")
        every_note = f" every={t['every_sec']}s" if t["kind"] == "recurring" else ""
        name_note = f" name={t['name']}" if t.get("name") else ""
        print(
            f"  - #{t['id']} | status={t['status']} | kind={t['kind']}{every_note} "
            f"| next={next_iso} ({t['next_fire_at']}) | fired={t['fired_count']} "
            f"| session={t.get('session_key') or 'general'}{name_note} "
            f"| reason={t['reason']}"
        )
    return 0


def cmd_timer_cancel(args: argparse.Namespace) -> int:
    hq_dir = resolve_hq_dir(args.hq_dir)
    cfg = load_config(hq_dir)
    db = HQDatabase(cfg.hq_dir / ".hq" / "runtime.sqlite")
    try:
        ok = db.cancel_timer(int(args.timer_id))
    finally:
        db.close()
    if not ok:
        print(f"Timer #{args.timer_id} not found or not active.", file=sys.stderr)
        return 1
    print(f"Cancelled timer #{args.timer_id}")
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    hq_dir = resolve_hq_dir(args.hq_dir)
    cfg = load_config(hq_dir)
    if args.config_action == "list":
        defaults = TuningConfig()
        print(f"{'KEY':<28} {'CURRENT':<12} {'DEFAULT':<12} DESCRIPTION")
        print("-" * 88)
        for f in fields(TuningConfig):
            cur_val = getattr(cfg.tuning, f.name)
            def_val = getattr(defaults, f.name)
            desc = TUNING_DESCRIPTIONS.get(f.name, "")
            print(f"{f.name:<28} {str(cur_val):<12} {str(def_val):<12} {desc}")
        return 0

    if args.config_action == "set":
        old_val, new_val = update_tuning_value(hq_dir, args.key, args.value)
        print(f"Updated {args.key}: {old_val!r} -> {new_val!r}")
        return 0
    return 1


def cmd_up(args: argparse.Namespace) -> int:
    hq_dir = resolve_hq_dir(args.hq_dir)
    log_path = hq_dir / ".hq" / "daemon.log"
    with DaemonLogTee(log_path):
        daemon = HQDaemon(hq_dir)
        daemon.run_forever(poll_interval=args.interval)
    return 0


def cmd_run_once(args: argparse.Namespace) -> int:
    hq_dir = resolve_hq_dir(args.hq_dir)
    daemon = HQDaemon(hq_dir)
    try:
        summary = daemon.run_once()
        print(
            f"events_processed={summary.events_processed} "
            f"events_failed={summary.events_failed} "
            f"commits={summary.commits_enqueued} "
            f"distill={summary.distill_enqueued} "
            f"nightly={summary.nightly_ran} "
            f"digest={summary.digest_sent}"
        )
    finally:
        daemon.close()
    return 0


def cmd_digest(args: argparse.Namespace) -> int:
    hq_dir = resolve_hq_dir(args.hq_dir)
    daemon = HQDaemon(hq_dir)
    try:
        now_ts = int(time.time())
        ok = daemon.run_morning_digest(now=now_ts, use_llm=not bool(args.no_llm))
        if args.mark_sent:
            today_str = datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d")
            daemon.db.set_meta("last_digest_date", today_str, now=now_ts)
        if daemon.last_digest_text:
            print(daemon.last_digest_text)
        else:
            print(f"Morning digest sent={ok}")
        return 0 if ok else 1
    finally:
        daemon.close()


def cmd_dream(args: argparse.Namespace) -> int:
    hq_dir = resolve_hq_dir(args.hq_dir)
    daemon = HQDaemon(hq_dir)
    try:
        res = daemon.run_dream(archive=not bool(args.no_archive), force=True)
        if res.reply:
            print(res.reply)
        if res.ok:
            archives_desc = ", ".join(res.included_archives) if res.included_archives else "(none)"
            print(
                f"dream: PASS (archived={res.archived}, included_archives={archives_desc})"
            )
            return 0
        print(f"dream: FAIL ({res.error})", file=sys.stderr)
        return 1
    finally:
        daemon.close()


def cmd_resume(args: argparse.Namespace) -> int:
    hq_dir = resolve_hq_dir(args.hq_dir)
    cfg = load_config(hq_dir)
    db = HQDatabase(cfg.hq_dir / ".hq" / "runtime.sqlite")
    adapter = get_agent_adapter(
        cfg.agent.backend,
        bin_path=cfg.get_agent_bin_override(),
    )
    try:
        sess = db.find_session(args.id_or_slug)
        if not sess:
            print(f"Session not found: {args.id_or_slug}", file=sys.stderr)
            return 1

        skey = str(sess["session_key"])
        wt_str = sess.get("worktree_path")
        repo_name = sess.get("repo_name")
        branch_name = sess.get("branch_name")
        if wt_str and repo_name and branch_name:
            wt_path = Path(str(wt_str))
            if not wt_path.exists():
                repo_path = cfg.get_repo_path(str(repo_name))
                base_branch = (
                    cfg.repos[str(repo_name)].default_branch
                    if str(repo_name) in cfg.repos
                    else "main"
                )
                git_worktree_add(repo_path, wt_path, str(branch_name), base_branch=base_branch)
                print(f"Rebuilt worktree at {wt_path} on branch {branch_name}")

        db.pin_session(skey, reason="resumed")
        cmd = adapter.build_interactive_cmd(
            session_id=sess.get("agent_session_id"),
            model=cfg.agent.model,
            effort=cfg.agent.default_effort,
        )
        print("Resume command:", " ".join(cmd))
        if not args.dry_run:
            cwd = Path(str(wt_str)) if wt_str and Path(str(wt_str)).exists() else cfg.hq_dir
            trust_dirs: List[Path] = [cwd, cfg.hq_dir]
            if repo_name:
                trust_dirs.append(cfg.get_repo_path(str(repo_name)))
            trust_res = adapter.ensure_project_trusted(
                trust_dirs,
                auto_trust=cfg.agent.auto_trust_project,
            )
            if trust_res.supported and not trust_res.auto_trust and trust_res.manual_snippet:
                print(
                    f"[herdr-bot] agent.auto_trust_project=false; add the following to "
                    f"{trust_res.config_path}:\n{trust_res.manual_snippet}"
                )
            os.chdir(cwd)
            os.execvp(cmd[0], cmd)
        return 0
    finally:
        db.close()


def cmd_pin(args: argparse.Namespace) -> int:
    hq_dir = resolve_hq_dir(args.hq_dir)
    cfg = load_config(hq_dir)
    db = HQDatabase(cfg.hq_dir / ".hq" / "runtime.sqlite")
    try:
        sess = db.find_session(args.id_or_slug)
        if not sess:
            print(f"Session not found: {args.id_or_slug}", file=sys.stderr)
            return 1
        db.pin_session(str(sess["session_key"]), reason="cli_pin")
        print(f"Pinned {sess['session_key']}")
        return 0
    finally:
        db.close()


def cmd_unpin(args: argparse.Namespace) -> int:
    hq_dir = resolve_hq_dir(args.hq_dir)
    cfg = load_config(hq_dir)
    db = HQDatabase(cfg.hq_dir / ".hq" / "runtime.sqlite")
    try:
        sess = db.find_session(args.id_or_slug)
        if not sess:
            print(f"Session not found: {args.id_or_slug}", file=sys.stderr)
            return 1
        db.unpin_session(str(sess["session_key"]), target_status="sealed")
        print(f"Unpinned {sess['session_key']} -> sealed")
        return 0
    finally:
        db.close()


def cmd_archive(args: argparse.Namespace) -> int:
    hq_dir = resolve_hq_dir(args.hq_dir)
    cfg = load_config(hq_dir)
    db = HQDatabase(cfg.hq_dir / ".hq" / "runtime.sqlite")
    term = _resolve_terminal_driver(cfg)
    try:
        if args.id_or_slug:
            sess = db.find_session(args.id_or_slug)
            if not sess:
                print(f"Session not found: {args.id_or_slug}", file=sys.stderr)
                return 1
            db.unpin_session(str(sess["session_key"]), target_status="sealed")
        report = archive_eligible_sessions(cfg, db, terminal_driver=term)
        print(
            f"Archived: {report.archived}; Blocked dirty: {report.blocked_dirty}; "
            f"Errors: {report.errors}"
        )
        return 0 if not report.errors else 1
    finally:
        db.close()


def cmd_sync(args: argparse.Namespace) -> int:
    hq_dir = resolve_hq_dir(args.hq_dir)
    res = sync_hq_repo(hq_dir, push=not args.no_push)
    print(res.message)
    return 0


def cmd_guard(args: argparse.Namespace) -> int:
    hq_dir = resolve_hq_dir(args.hq_dir)
    res = run_memory_guard(hq_dir)
    if res.ok:
        print("memory_guard: PASS")
        return 0
    for v in res.violations:
        print(f"[FAIL] {v}", file=sys.stderr)
    return 1


def cmd_oss_check(args: argparse.Namespace) -> int:
    res = run_oss_guard(args.repo, check_git_history=not args.no_git_history)
    if res.ok:
        print("oss_guard: PASS (0 violations)")
        return 0
    for v in res.violations:
        print(f"[VIOLATION] {v}", file=sys.stderr)
    return 1


def cmd_chat(args: argparse.Namespace) -> int:
    hq_dir = resolve_hq_dir(args.hq_dir)
    return run_chat_loop(hq_dir, standalone=bool(args.standalone))


def cmd_telegram_detect_chat(args: argparse.Namespace) -> int:
    hq_dir = resolve_hq_dir(args.hq_dir)
    cfg = load_config(hq_dir)
    secrets = load_secrets_env(cfg.hq_dir)
    token = secrets.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        print(
            "TELEGRAM_BOT_TOKEN is not set in .hq/secrets.env",
            file=sys.stderr,
        )
        return 1
    api_base = secrets.get("TELEGRAM_API_BASE", "").strip() or "https://api.telegram.org"
    chats = detect_telegram_chats(token, api_base=api_base)
    if not chats:
        print("No recent Telegram updates found. Send a message in your target group/chat and retry.")
        return 0
    for c in chats:
        print(
            f"chat_id={c['chat_id']} | type={c['type']} "
            f"| is_forum={c['is_forum']} | title={c['title']}"
        )
    return 0


def cmd_feishu_detect_chat(args: argparse.Namespace) -> int:
    hq_dir = resolve_hq_dir(args.hq_dir)
    cfg = load_config(hq_dir)
    secrets = load_secrets_env(cfg.hq_dir)
    app_id = secrets.get("FEISHU_APP_ID", "").strip()
    app_secret = secrets.get("FEISHU_APP_SECRET", "").strip()
    if not app_id or not app_secret:
        print(
            "FEISHU_APP_ID and FEISHU_APP_SECRET must be set in .hq/secrets.env",
            file=sys.stderr,
        )
        return 1
    api_base = secrets.get("FEISHU_API_BASE", "").strip() or "https://open.feishu.cn"
    res = detect_feishu_chats(
        app_id,
        app_secret,
        api_base=api_base,
        listen_seconds=max(0, int(args.timeout)),
    )
    print("Feishu tenant_access_token: OK")
    group_chats = res.get("group_chats") or []
    seen_chats = res.get("seen_chats") or []
    if group_chats:
        print(f"Joined group chats ({len(group_chats)}):")
        for c in group_chats:
            print(
                f"  chat_id={c['chat_id']} | mode={c.get('chat_mode', 'group')} "
                f"| name={c.get('name', '(unnamed)')}"
            )
    else:
        print("Joined group chats: (none)")
    if seen_chats:
        print(f"Detected inbound chats ({len(seen_chats)}):")
        for c in seen_chats:
            print(
                f"  chat_id={c['chat_id']} | type={c.get('chat_type', 'unknown')} "
                f"| sender_id={c.get('sender_id', '')}"
            )
    return 0


def build_parser(prog: Optional[str] = None) -> argparse.ArgumentParser:
    prog_name = prog or "herdr-bot"
    p = argparse.ArgumentParser(
        prog=prog_name,
        description="herdr-bot — 24/7 multi-repo R&D orchestrator",
    )
    sub = p.add_subparsers(dest="command", required=True, metavar="<command>")

    # ------------------------------------------------------------------
    # 7 Core Daily Commands (visible in `herdr-bot --help`)
    # ------------------------------------------------------------------
    sp_st = sub.add_parser(
        "status",
        help="Show one-screen health overview (daemon, channel, hq-general, inbox, memory, sessions)",
    )
    sp_st.add_argument("--hq-dir", default=None, help="Target HQ workspace directory")
    sp_st.set_defaults(func=cmd_status)

    sp_start = sub.add_parser(
        "start",
        help="Start background service (auto-installs systemd user service; or --foreground)",
    )
    sp_start.add_argument("--hq-dir", default=None, help="Target HQ workspace directory")
    sp_start.add_argument(
        "--foreground",
        action="store_true",
        help="Run daemon in foreground instead of systemd --user background service",
    )
    sp_start.add_argument(
        "--interval",
        type=float,
        default=2.0,
        help="Daemon poll interval in seconds (used with --foreground)",
    )
    sp_start.set_defaults(func=cmd_start)

    sp_stop = sub.add_parser(
        "stop",
        help="Stop background service (--all also closes managed hq-general pane)",
    )
    sp_stop.add_argument("--hq-dir", default=None, help="Target HQ workspace directory")
    sp_stop.add_argument(
        "--all",
        action="store_true",
        help="Also close the managed hq-general terminal pane",
    )
    sp_stop.set_defaults(func=cmd_stop)

    sp_restart = sub.add_parser(
        "restart",
        help="Smart restart: auto-heal broken hq-general pane (--reset to force, --retry dead messages)",
    )
    sp_restart.add_argument("--hq-dir", default=None, help="Target HQ workspace directory")
    sp_restart.add_argument(
        "--reset",
        action="store_true",
        help="Force close and recreate the hq-general pane on restart",
    )
    sp_restart.add_argument(
        "--retry",
        action="store_true",
        help="Also replay recent failed (dead) channel inbox messages",
    )
    sp_restart.set_defaults(func=cmd_restart)

    sp_logs = sub.add_parser(
        "logs",
        help="View daemon logs (-f/--follow to stream, -n LINES default 50)",
    )
    sp_logs.add_argument("--hq-dir", default=None, help="Target HQ workspace directory")
    sp_logs.add_argument(
        "-n",
        "--lines",
        type=int,
        default=50,
        help="Number of recent lines to display (default: 50)",
    )
    sp_logs.add_argument(
        "-f",
        "--follow",
        action="store_true",
        help="Follow log output in real time",
    )
    sp_logs.set_defaults(func=cmd_logs)

    sp_retry = sub.add_parser(
        "retry",
        help="Replay recent failed (dead) inbox messages (--id EVENT_ID or --hours 24)",
    )
    sp_retry.add_argument("--hq-dir", default=None, help="Target HQ workspace directory")
    sp_retry.add_argument(
        "--id",
        dest="event_id",
        type=int,
        default=None,
        help="Replay a specific failed/dead event by numeric ID",
    )
    sp_retry.add_argument(
        "--hours",
        type=float,
        default=24.0,
        help="Replay dead channel events created within the last N hours (default: 24)",
    )
    sp_retry.set_defaults(func=cmd_retry)

    sp_use = sub.add_parser(
        "use",
        help="Show or switch default HQ workspace (saved in default_hq)",
    )
    sp_use.add_argument(
        "dir",
        nargs="?",
        default=None,
        help="HQ workspace directory to save as default",
    )
    sp_use.set_defaults(func=cmd_use)

    # ------------------------------------------------------------------
    # Hidden Advanced / Internal Commands (100% backward compatible)
    # ------------------------------------------------------------------
    register_setup_subparser(sub, hidden=True)
    register_service_subparser(sub, hidden=True)

    sp_init = sub.add_parser("init", description="Initialize a new HQ memory repository")
    sp_init.add_argument("dir", nargs="?", default=".")
    sp_init.set_defaults(func=cmd_init)

    sp_boot = sub.add_parser("bootstrap", description="Clone missing configured repos")
    sp_boot.add_argument("--hq-dir", default=None)
    sp_boot.set_defaults(func=cmd_bootstrap)

    sp_doc = sub.add_parser("doctor", description="Check host dependencies and tools")
    sp_doc.add_argument("--hq-dir", default=None)
    sp_doc.set_defaults(func=cmd_doctor)

    sp_cfg = sub.add_parser("config", description="View or update tuning configuration")
    cfg_sub = sp_cfg.add_subparsers(dest="config_action", required=True)
    sp_cfg_list = cfg_sub.add_parser("list", help="List all tuning parameters")
    sp_cfg_list.add_argument("--hq-dir", default=None)
    sp_cfg_list.set_defaults(func=cmd_config)
    sp_cfg_set = cfg_sub.add_parser("set", help="Set a tuning parameter in hq.yaml")
    sp_cfg_set.add_argument("key")
    sp_cfg_set.add_argument("value")
    sp_cfg_set.add_argument("--hq-dir", default=None)
    sp_cfg_set.set_defaults(func=cmd_config)

    sp_up = sub.add_parser("up", description="Start hq-daemon event loop")
    sp_up.add_argument("--hq-dir", default=None)
    sp_up.add_argument("--interval", type=float, default=2.0)
    sp_up.set_defaults(func=cmd_up)

    sp_ro = sub.add_parser("run-once", description="Run a single daemon tick")
    sp_ro.add_argument("--hq-dir", default=None)
    sp_ro.set_defaults(func=cmd_run_once)

    sp_digest = sub.add_parser(
        "digest", description="Generate and send the daily R&D morning digest now"
    )
    sp_digest.add_argument("--hq-dir", default=None)
    sp_digest.add_argument(
        "--no-llm",
        action="store_true",
        help="Skip ephemeral LLM summarization and send plain alert/status digest",
    )
    sp_digest.add_argument(
        "--mark-sent",
        action="store_true",
        help="Record today's date in last_digest_date to avoid duplicate scheduled push",
    )
    sp_digest.set_defaults(func=cmd_digest)

    sp_dream = sub.add_parser(
        "dream", description="Run memory dreaming consolidation in an ephemeral pane"
    )
    sp_dream.add_argument("--hq-dir", default=None)
    sp_dream.add_argument(
        "--no-archive",
        action="store_true",
        help="Promote verified memory without archiving or resetting notes/today.md",
    )
    sp_dream.set_defaults(func=cmd_dream)

    sp_res = sub.add_parser(
        "resume", description="Resume a session (rebuilding worktree if archived)"
    )
    sp_res.add_argument("id_or_slug")
    sp_res.add_argument("--hq-dir", default=None)
    sp_res.add_argument("--dry-run", action="store_true")
    sp_res.set_defaults(func=cmd_resume)

    sp_pin = sub.add_parser("pin", description="Pin a session to exempt it from nightly archive")
    sp_pin.add_argument("id_or_slug")
    sp_pin.add_argument("--hq-dir", default=None)
    sp_pin.set_defaults(func=cmd_pin)

    sp_unpin = sub.add_parser("unpin", description="Unpin a session")
    sp_unpin.add_argument("id_or_slug")
    sp_unpin.add_argument("--hq-dir", default=None)
    sp_unpin.set_defaults(func=cmd_unpin)

    sp_seal = sub.add_parser(
        "seal",
        description="Seal a session (preserving worktree until nightly safe archive)",
    )
    sp_seal.add_argument("session_key", help="Session key, agent session ID, or topic slug")
    sp_seal.add_argument("--reason", default="", help="Optional reason recorded in seal notice")
    sp_seal.add_argument("--hq-dir", default=None)
    sp_seal.set_defaults(func=cmd_seal)

    sp_arch = sub.add_parser("archive", description="Archive eligible sealed sessions")
    sp_arch.add_argument("id_or_slug", nargs="?")
    sp_arch.add_argument("--hq-dir", default=None)
    sp_arch.set_defaults(func=cmd_archive)

    sp_sync = sub.add_parser("sync", description="Git commit and push HQ memory repository")
    sp_sync.add_argument("--hq-dir", default=None)
    sp_sync.add_argument("--no-push", action="store_true")
    sp_sync.set_defaults(func=cmd_sync)

    sp_guard = sub.add_parser("guard", description="Run memory guard checks")
    sp_guard.add_argument("--hq-dir", default=None)
    sp_guard.set_defaults(func=cmd_guard)

    sp_oss = sub.add_parser(
        "oss-check", description="Scan engine repo for open-source purity violations"
    )
    sp_oss.add_argument("--repo", default=".")
    sp_oss.add_argument("--no-git-history", action="store_true")
    sp_oss.set_defaults(func=cmd_oss_check)

    sp_task = sub.add_parser("task", description="Manage #Topic interactive worktree tasks")
    task_sub = sp_task.add_subparsers(dest="task_action", required=True)
    sp_task_spawn = task_sub.add_parser("spawn", help="Spawn a #Topic worktree + Herdr pane + thread")
    sp_task_spawn.add_argument("repo_pos", nargs="?", metavar="repo", help="Target repository name")
    sp_task_spawn.add_argument("slug_pos", nargs="?", metavar="slug", help="Short task slug")
    sp_task_spawn.add_argument("prompt_pos", nargs="?", metavar="prompt", help="Initial task prompt")
    sp_task_spawn.add_argument("--repo", dest="repo_opt", default=None, help="Target repository name")
    sp_task_spawn.add_argument("--slug", dest="slug_opt", default=None, help="Short task slug")
    sp_task_spawn.add_argument("--prompt", dest="prompt_opt", default=None, help="Initial task prompt")
    sp_task_spawn.add_argument("--hq-dir", default=None)
    sp_task_spawn.set_defaults(func=cmd_task_spawn)

    sp_timer = sub.add_parser("timer", description="Manage self-scheduled agent follow-up timers")
    timer_sub = sp_timer.add_subparsers(dest="timer_action", required=True)

    sp_timer_set = timer_sub.add_parser("set", help="Schedule a one-shot or recurring wake timer")
    sp_timer_set.add_argument("--reason", required=True, help="Follow-up reason injected on wake")
    sp_timer_set.add_argument("--in", dest="in_spec", default=None, help="Relative delay (e.g. 30s, 15m, 2h, 1d)")
    sp_timer_set.add_argument("--at", dest="at_spec", default=None, help="Target time (HH:MM, YYYY-MM-DD HH:MM, or unix_ts)")
    sp_timer_set.add_argument("--every", default=None, help="Recurring interval (e.g. 15m, 1h, 1d)")
    sp_timer_set.add_argument("--session", default=None, help="Target session_key (defaults to $HQ_SESSION_KEY)")
    sp_timer_set.add_argument("--name", default=None, help="Optional human-readable label")
    sp_timer_set.add_argument("--hq-dir", default=None)
    sp_timer_set.set_defaults(func=cmd_timer_set)

    sp_timer_list = timer_sub.add_parser("list", help="List scheduled timers")
    sp_timer_list.add_argument("--all", action="store_true", help="Include fired and cancelled timers")
    sp_timer_list.add_argument("--hq-dir", default=None)
    sp_timer_list.set_defaults(func=cmd_timer_list)

    sp_timer_cancel = timer_sub.add_parser("cancel", help="Cancel an active timer")
    sp_timer_cancel.add_argument("timer_id", type=int, help="Numeric timer ID")
    sp_timer_cancel.add_argument("--hq-dir", default=None)
    sp_timer_cancel.set_defaults(func=cmd_timer_cancel)

    sp_chat = sub.add_parser("chat", description="Open interactive local terminal chat")
    sp_chat.add_argument("--hq-dir", default=None)
    sp_chat.add_argument(
        "--standalone",
        action="store_true",
        help="Run embedded hq-daemon loop in background thread",
    )
    sp_chat.set_defaults(func=cmd_chat)

    sp_tg = sub.add_parser("telegram", description="Telegram helper utilities")
    tg_sub = sp_tg.add_subparsers(dest="telegram_action", required=True)
    sp_tg_detect = tg_sub.add_parser(
        "detect-chat",
        help="Detect Telegram chat IDs from recent bot updates",
    )
    sp_tg_detect.add_argument("--hq-dir", default=None)
    sp_tg_detect.set_defaults(func=cmd_telegram_detect_chat)

    sp_fs = sub.add_parser("feishu", description="Feishu/Lark helper utilities")
    fs_sub = sp_fs.add_subparsers(dest="feishu_action", required=True)
    sp_fs_detect = fs_sub.add_parser(
        "detect-chat",
        help="Validate Feishu credentials, list joined chats, and optionally capture DM chat_id",
    )
    sp_fs_detect.add_argument("--hq-dir", default=None)
    sp_fs_detect.add_argument("--timeout", type=int, default=30)
    sp_fs_detect.set_defaults(func=cmd_feishu_detect_chat)

    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
