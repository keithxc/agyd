"""SSH-friendly clipboard helper using OSC 52 terminal sequences with local pbcopy/xclip fallback."""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
import sys

from .i18n import tr

# Keep OSC 52 payload safely under common terminal limits (~100 KB base64).
MAX_OSC52_BYTES = 72 * 1024


def build_osc52_sequence(text: str, *, in_tmux: bool = False) -> str:
    raw = (text or "").encode("utf-8")[:MAX_OSC52_BYTES]
    b64 = base64.b64encode(raw).decode("ascii")
    seq = f"\x1b]52;c;{b64}\x07"
    if in_tmux:
        # tmux DCS passthrough wraps inner ESC as doubled ESC
        return "\x1bPtmux;" + seq.replace("\x1b", "\x1b\x1b") + "\x1b\\"
    return seq


def copy_to_clipboard(text: str) -> tuple[bool, str]:
    """Copy UTF-8 text to user's clipboard (works over SSH via OSC 52 + local fallback).

    Returns `(ok, method_label)`.
    """
    payload = text or ""
    if not payload:
        return False, tr("clip.empty")

    methods: list[str] = []
    # 1) Always emit OSC 52 to the controlling TTY so remote SSH clients (Windows Terminal / WSL / iTerm2) receive it.
    osc = build_osc52_sequence(payload, in_tmux=bool(os.environ.get("TMUX")))
    try:
        with open("/dev/tty", "w", encoding="utf-8", errors="ignore") as tty:
            tty.write(osc)
            tty.flush()
        methods.append("OSC52")
    except Exception:
        try:
            sys.stdout.write(osc)
            sys.stdout.flush()
            methods.append("OSC52")
        except Exception:
            pass

    # 2) Also sync host clipboard when running locally (non-SSH) so macOS Terminal.app works seamlessly.
    if not os.environ.get("SSH_TTY") and not os.environ.get("SSH_CONNECTION"):
        for cmd in (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"]):
            if shutil.which(cmd[0]):
                try:
                    subprocess.run(cmd, input=payload.encode("utf-8"), timeout=2, check=True)
                    methods.append(cmd[0])
                    break
                except Exception:
                    pass

    return (bool(methods), "+".join(methods) if methods else "failed")
