"""Zero-dependency rotating diagnostic log for agyd (API/send/SSE errors & runtime events).

Log file location:
  1. `$AGYD_LOG_FILE` (explicit override, e.g. for debugging/tests)
  2. `$XDG_STATE_HOME/agyd/agyd.log`
  3. `~/.local/state/agyd/agyd.log`

All writes are thread-safe, bounded by automatic size rotation (1 MB -> `.1`),
and never log credentials or auth tokens.
"""

from __future__ import annotations

import os
import threading
import traceback
from datetime import datetime
from pathlib import Path

_LOG_LOCK = threading.Lock()
_MAX_LOG_BYTES = 1024 * 1024  # 1 MiB


def resolve_log_path() -> Path:
    """Return the active diagnostic log file path."""
    override = os.environ.get("AGYD_LOG_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    if xdg_state:
        return Path(xdg_state).expanduser() / "agyd" / "agyd.log"
    return Path.home() / ".local" / "state" / "agyd" / "agyd.log"


def _rotate_if_needed(path: Path) -> None:
    try:
        if path.exists() and path.stat().st_size >= _MAX_LOG_BYTES:
            backup = path.with_name(path.name + ".1")
            if backup.exists():
                backup.unlink()
            path.replace(backup)
    except OSError:
        pass


def log_event(
    level: str,
    category: str,
    message: str,
    *,
    detail: str = "",
    exc: BaseException | None = None,
) -> None:
    """Append a structured diagnostic line (and optional indented detail/traceback) to agyd.log."""
    path = resolve_log_path()
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    lvl = (level or "INFO").upper()[:5]
    cat = (category or "app").strip()
    msg_clean = (message or "").replace("\r", " ").replace("\n", " ").strip()
    lines = [f"{ts} [{lvl}] [{cat}] {msg_clean}"]
    if detail:
        for dl in str(detail).replace("\r\n", "\n").replace("\r", "\n").splitlines()[:60]:
            lines.append(f"    | {dl[:1000]}")
    if exc is not None:
        tb_txt = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).strip()
        for tl in tb_txt.splitlines()[-30:]:
            lines.append(f"    ! {tl[:1000]}")
    payload = "\n".join(lines) + "\n"
    with _LOG_LOCK:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            _rotate_if_needed(path)
            with path.open("a", encoding="utf-8", errors="replace") as fh:
                fh.write(payload)
        except OSError:
            pass


def read_recent_log(*, max_lines: int = 300) -> str:
    """Read the latest `max_lines` lines from agyd.log (including `.1` tail if active file is short)."""
    path = resolve_log_path()
    with _LOG_LOCK:
        collected: list[str] = []
        try:
            if path.exists():
                collected = path.read_text("utf-8", errors="replace").splitlines()
            if len(collected) < max_lines:
                backup = path.with_name(path.name + ".1")
                if backup.exists():
                    prev = backup.read_text("utf-8", errors="replace").splitlines()
                    need = max_lines - len(collected)
                    collected = prev[-need:] + collected
        except OSError:
            return ""
    if len(collected) > max_lines:
        collected = collected[-max_lines:]
    return "\n".join(collected)


def clear_log() -> None:
    """Truncate the current diagnostic log file."""
    path = resolve_log_path()
    with _LOG_LOCK:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("", encoding="utf-8")
            backup = path.with_name(path.name + ".1")
            if backup.exists():
                backup.unlink()
        except OSError:
            pass
