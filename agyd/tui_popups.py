"""Neovim-styled rounded curses modal dialogs with mouse support (Approvals, Folder Projects, Pickers, Diff, Artifacts)."""

from __future__ import annotations

import curses
import re
import time
from pathlib import Path
from typing import Any, Callable

from .formatters import char_width, display_width, format_question_answers, truncate_width, wrap_cjk
from .i18n import tr
from .markdown import ImageRenderer, render_markdown_document
from .theme import (
    P_ACCENT,
    P_AMBER,
    P_BORDER_FOCUS,
    P_BTN_ALLOW,
    P_BTN_ALWAYS,
    P_BTN_DENY,
    P_BTN_WARN,
    P_CYAN,
    P_FOLDER,
    P_GREEN,
    P_MUTED,
    P_NORMAL,
    P_RED,
    P_SEL_ROW,
    resolve_span_attr,
)

WHEEL_UP = getattr(curses, "BUTTON4_PRESSED", 0x10000)
WHEEL_DOWN = getattr(curses, "BUTTON5_PRESSED", 0x200000)
LEFT_CLICK = curses.BUTTON1_CLICKED | curses.BUTTON1_PRESSED | curses.BUTTON1_DOUBLE_CLICKED

_SGR_MOUSE_RE = re.compile(r"^<(\d+);(\d+);(\d+)([Mm])$")
_KITTY_CSI_U_RE = re.compile(r"^(\d+)(?::(\d+))?(?::\d+)*(?:;(\d+)(?::(\d+))?)?u$")
_XTERM_MOD_KEY_RE = re.compile(r"^27;(\d+);(\d+)~$")


def _decode_extended_key(cp: int, mod_raw: int, *, shifted_cp: int | None = None) -> tuple[str, Any]:
    """Normalize Kitty CSI-u and xterm modifyOtherKeys sequences into agyd term events."""
    mods = max(0, mod_raw - 1) & ~0xC0  # strip CapsLock (64) and NumLock (128)
    shift = bool(mods & 1)
    alt = bool(mods & 2)
    ctrl = bool(mods & 4)
    super_mod = bool(mods & 8)

    if cp in (13, 57414):  # Enter / Keypad Enter
        if ctrl and not alt and not super_mod:
            return ("CTRL_ENTER", None)
        if alt and not ctrl and not super_mod:
            return ("ALT_ENTER", None)
        if shift and not ctrl and not alt and not super_mod:
            return ("SHIFT_ENTER", None)
        if mods == 0:
            return ("KEY", "\r")
        return ("SHIFT_ENTER", None)

    if cp == 27:  # Plain Esc arrives as CSI 27 u under Kitty flags=1
        return ("ESC", None)

    if cp == 9:  # Tab
        return ("KEY", "\t")

    if cp in (127, 8):  # Backspace
        if ctrl or alt:
            return ("KEY", "\x17")
        return ("KEY", curses.KEY_BACKSPACE)

    if ctrl and not alt and not super_mod:
        if 97 <= cp <= 122:  # Ctrl+a..z -> \x01..\x1a
            return ("KEY", chr(cp - 96))
        if 65 <= cp <= 90:  # Ctrl+A..Z -> \x01..\x1a
            return ("KEY", chr(cp - 64))
        if cp == 91:  # Ctrl+[ -> Esc
            return ("ESC", None)
        if 92 <= cp <= 95:
            return ("KEY", chr(cp - 64))
        return ("NONE", None)

    if not ctrl and not alt and not super_mod and 32 <= cp < 0xE000:
        if shift and shifted_cp is not None and 32 <= shifted_cp < 0xE000:
            return ("KEY", chr(shifted_cp))
        ch = chr(cp)
        if shift and "a" <= ch <= "z":
            ch = ch.upper()
        return ("KEY", ch)

    return ("NONE", None)


_CURSES_WIN_TYPE = getattr(curses, "window", None)
_PENDING_EVENTS: dict[int, list[tuple[str, Any]]] = {}
_PENDING_RAW: dict[int, list[Any]] = {}


def _stream_key(win: Any) -> int:
    """Share one pushback queue across all real curses windows (single TTY stdin); keep test doubles isolated."""
    if _CURSES_WIN_TYPE is not None and isinstance(win, _CURSES_WIN_TYPE):
        return 0
    return id(win)


def _raw_get_wch(win: curses.window) -> Any:
    sk = _stream_key(win)
    rq = _PENDING_RAW.get(sk)
    if rq:
        ch = rq.pop(0)
        if not rq:
            _PENDING_RAW.pop(sk, None)
        return ch
    return win.get_wch()


def _raw_push_front(win: curses.window, items: list[Any]) -> None:
    if not items:
        return
    rq = _PENDING_RAW.setdefault(_stream_key(win), [])
    rq[:0] = items


def _event_push_front(win: curses.window, items: list[tuple[str, Any]]) -> None:
    if not items:
        return
    pq = _PENDING_EVENTS.setdefault(_stream_key(win), [])
    pq[:0] = items


def coalesce_wheel_events(
    win: curses.window,
    mkind: str,
    *,
    max_extra: int = 8,
    default_timeout: int = -1,
) -> int:
    """Drain consecutive queued wheel events in one tick without losing any other input event."""
    count = 1
    try:
        win.nodelay(True)
    except Exception:
        return 1
    try:
        for _ in range(max_extra):
            ev, val = read_term_event(win, default_timeout=0)
            if ev == "NONE":
                break
            if ev == "MOUSE" and isinstance(val, tuple) and len(val) == 3 and val[2] == mkind:
                count += 1
            else:
                _PENDING_EVENTS.setdefault(_stream_key(win), []).append((ev, val))
                break
    finally:
        try:
            win.nodelay(False)
            win.timeout(default_timeout)
        except Exception:
            pass
    return count


def _read_bracketed_paste_body(win: curses.window, *, max_chars: int = 262144) -> str:
    """Read characters inside ESC[200~ ... ESC[201~ safely over SSH (merging back-to-back paste chunks)."""
    pasted: list[str] = []
    while len(pasted) < max_chars:
        # Generous 500ms tolerance for SSH / Windows Terminal chunked paste pauses
        win.timeout(500)
        try:
            pc = _raw_get_wch(win)
        except curses.error:
            break
        if pc == "\x1b":
            tail: list[str] = []
            win.timeout(50)
            for _ in range(6):
                try:
                    tc = _raw_get_wch(win)
                except curses.error:
                    break
                if tc == "\x1b":
                    _raw_push_front(win, [tc])
                    break
                if isinstance(tc, str):
                    tail.append(tc)
                    if tc == "~":
                        break
            joined_tail = "".join(tail)
            if joined_tail == "[201~":
                # Some terminals (e.g. Windows Terminal / ConPTY) split large pastes into
                # back-to-back ESC[200~...ESC[201~ brackets; peek briefly to coalesce them!
                win.timeout(45)
                try:
                    nxt = _raw_get_wch(win)
                except curses.error:
                    break
                if nxt == "\x1b":
                    hdr: list[str] = []
                    win.timeout(35)
                    for _ in range(6):
                        try:
                            hc = _raw_get_wch(win)
                        except curses.error:
                            break
                        if isinstance(hc, str):
                            hdr.append(hc)
                            if ("A" <= hc <= "Z") or ("a" <= hc <= "z") or hc == "~":
                                break
                    if "".join(hdr) == "[200~":
                        continue
                    _raw_push_front(win, ["\x1b", *hdr])
                    break
                _raw_push_front(win, [nxt])
                break
            pasted.append("\x1b" + joined_tail)
        elif isinstance(pc, str):
            pasted.append(pc)
    return "".join(pasted)


def _drain_unbracketed_burst(win: curses.window, first_key: str, *, default_timeout: int) -> tuple[str, Any]:
    """Detect & merge unbracketed multi-line/bulk pastes without affecting human typing or sidebar navigation."""
    buf: list[str] = [first_key]
    saw_linebreak = first_key in ("\r", "\n")
    saw_tab = first_key == "\t"

    def _accept_char(ch: Any) -> bool:
        nonlocal saw_linebreak, saw_tab
        if isinstance(ch, str) and (ch in ("\r", "\n", "\t") or ch.isprintable()):
            buf.append(ch)
            if ch in ("\r", "\n"):
                saw_linebreak = True
            elif ch == "\t":
                saw_tab = True
            return True
        return False

    def _peek_esc_seq() -> tuple[str, list[str]]:
        win.timeout(25)
        esc_rest: list[str] = []
        for _ in range(8):
            try:
                ec = _raw_get_wch(win)
            except curses.error:
                break
            if isinstance(ec, str):
                esc_rest.append(ec)
                if ("A" <= ec <= "Z") or ("a" <= ec <= "z") or ec == "~":
                    break
            else:
                _raw_push_front(win, [ec])
                break
        return "".join(esc_rest), esc_rest

    # For plain Enter (\r), peek 35ms to see if paste text immediately follows it over SSH;
    # for normal printable keys, peek non-blocking (0ms overhead for human typing!).
    try:
        if first_key == "\r":
            win.timeout(35 if default_timeout != 0 else 10)
        else:
            win.nodelay(True)

        try:
            nxt = _raw_get_wch(win)
        except curses.error:
            return ("KEY", first_key)

        if nxt == "\x1b":
            code_s, esc_rest = _peek_esc_seq()
            if code_s == "[200~":
                buf.append(_read_bracketed_paste_body(win))
                return ("PASTE", "".join(buf))
            _raw_push_front(win, ["\x1b", *esc_rest])
            return ("KEY", first_key)
        if not _accept_char(nxt):
            _raw_push_front(win, [nxt])
            return ("KEY", first_key)

        # Drain any further immediately queued characters (0ms)
        win.nodelay(True)
        while len(buf) < 65536:
            try:
                ch = _raw_get_wch(win)
            except curses.error:
                break
            if ch == "\x1b":
                code_s, esc_rest = _peek_esc_seq()
                if code_s == "[200~":
                    buf.append(_read_bracketed_paste_body(win))
                    saw_linebreak = True
                    win.nodelay(True)
                    continue
                _raw_push_front(win, ["\x1b", *esc_rest])
                break
            if not _accept_char(ch):
                _raw_push_front(win, [ch])
                break

        is_paste = saw_linebreak or (saw_tab and len(buf) >= 2) or len(buf) >= 12
        if not is_paste:
            # Short printable burst (e.g. CJK IME phrase or rapid 'jj' in sidebar): preserve as normal KEYs
            if len(buf) > 1:
                _event_push_front(win, [("KEY", c) for c in buf[1:]])
            return ("KEY", buf[0])

        # Confirmed unbracketed paste! Keep draining across brief SSH packet gaps (50ms quiet settles it)
        win.timeout(50)
        while len(buf) < 65536:
            try:
                ch = _raw_get_wch(win)
            except curses.error:
                break
            if ch == "\x1b":
                code_s, esc_rest = _peek_esc_seq()
                if code_s == "[200~":
                    buf.append(_read_bracketed_paste_body(win))
                    win.timeout(50)
                    continue
                if code_s == "[201~":
                    win.timeout(50)
                    continue
                _raw_push_front(win, ["\x1b", *esc_rest])
                break
            if not _accept_char(ch):
                _raw_push_front(win, [ch])
                break

        return ("PASTE", "".join(buf))
    finally:
        try:
            win.nodelay(False)
            win.timeout(default_timeout)
        except Exception:
            pass


def read_term_event(win: curses.window, *, default_timeout: int = -1) -> tuple[str, Any]:
    """Read a normalized event from curses supporting SGR 1006 mouse (>95 cols!), legacy KEY_MOUSE,
    bracketed & unbracketed burst paste, Shift/Alt/Ctrl+Enter, Alt+Up/Down, and plain Esc.

    Returns one of:
      - ("NONE", None) on timeout
      - ("MOUSE", (x, y, kind)) where kind in ("left", "wheel_up", "wheel_down")
      - ("PASTE", text)
      - ("ALT_ENTER" | "SHIFT_ENTER" | "CTRL_ENTER" | "ALT_UP" | "ALT_DOWN" | "ESC", None)
      - ("KEY", key)
    """
    sk = _stream_key(win)
    pq = _PENDING_EVENTS.get(sk)
    if pq:
        item = pq.pop(0)
        if not pq:
            _PENDING_EVENTS.pop(sk, None)
        return item
    try:
        key = _raw_get_wch(win)
    except curses.error:
        return ("NONE", None)

    if key == curses.KEY_MOUSE:
        try:
            _, cx, cy, _, bstate = curses.getmouse()
        except curses.error:
            return ("NONE", None)
        if bstate & WHEEL_UP:
            return ("MOUSE", (cx, cy, "wheel_up"))
        if bstate & WHEEL_DOWN:
            return ("MOUSE", (cx, cy, "wheel_down"))
        if bstate & LEFT_CLICK:
            return ("MOUSE", (cx, cy, "left"))
        return ("NONE", None)

    if key != "\x1b":
        if isinstance(key, str) and (key in ("\r", "\t") or key.isprintable()):
            return _drain_unbracketed_burst(win, key, default_timeout=default_timeout)
        return ("KEY", key)

    # Allow brief SSH packet-split tolerance between ESC and '[' / 'O' / Alt-key
    win.timeout(15)
    try:
        try:
            ch1 = _raw_get_wch(win)
        except curses.error:
            return ("ESC", None)
        if ch1 in ("\r", "\n"):
            return ("ALT_ENTER", None)
        if ch1 in ("\x7f", "\b"):
            return ("KEY", "\x17")
        if ch1 == "O":
            # SS3 function keys (e.g. \x1bOP=F1, \x1bOQ=F2, \x1bOR=F3) when raw/nodelay catches them
            win.timeout(20)
            try:
                ch2 = _raw_get_wch(win)
            except curses.error:
                return ("ESC", None)
            ss3 = {"P": curses.KEY_F1, "Q": curses.KEY_F2, "R": curses.KEY_F3, "S": curses.KEY_F4}
            if isinstance(ch2, str) and ch2 in ss3:
                return ("KEY", ss3[ch2])
            return ("NONE", None)
        if ch1 != "[":
            return ("NONE", None)

        # Allow brief SSH jitter while finishing an in-progress CSI sequence
        win.timeout(20)
        seq: list[str] = []
        for _ in range(32):
            try:
                c = _raw_get_wch(win)
            except curses.error:
                break
            if not isinstance(c, str):
                break
            seq.append(c)
            if ("A" <= c <= "Z") or ("a" <= c <= "z") or c == "~":
                break
        code = "".join(seq)

        # SGR 1006 extended mouse: \x1b[<btn;col;rowM (press) or m (release) — works at ANY column!
        m = _SGR_MOUSE_RE.match(code)
        if m:
            btn = int(m.group(1))
            cx = max(0, int(m.group(2)) - 1)
            cy = max(0, int(m.group(3)) - 1)
            is_press = m.group(4) == "M"
            if not is_press:
                return ("NONE", None)
            if btn & 32:  # ignore drag/motion spam
                return ("NONE", None)
            if btn == 64:
                return ("MOUSE", (cx, cy, "wheel_up"))
            if btn == 65:
                return ("MOUSE", (cx, cy, "wheel_down"))
            if (btn & 3) == 0 and (btn & 64) == 0:
                return ("MOUSE", (cx, cy, "left"))
            return ("NONE", None)

        if code == "200~":
            return ("PASTE", _read_bracketed_paste_body(win))
        if code == "201~":
            return ("NONE", None)

        km = _KITTY_CSI_U_RE.match(code)
        if km:
            ev_type = int(km.group(4)) if km.group(4) else 1
            if ev_type == 3:  # ignore key-release events
                return ("NONE", None)
            cp = int(km.group(1))
            shifted_cp = int(km.group(2)) if km.group(2) else None
            mod_raw = int(km.group(3)) if km.group(3) else 1
            return _decode_extended_key(cp, mod_raw, shifted_cp=shifted_cp)

        xm = _XTERM_MOD_KEY_RE.match(code)
        if xm:
            mod_raw = int(xm.group(1))
            cp = int(xm.group(2))
            return _decode_extended_key(cp, mod_raw)

        if code == "1;3A":
            return ("ALT_UP", None)
        if code == "1;3B":
            return ("ALT_DOWN", None)
        csi_nav = {
            "A": curses.KEY_UP,
            "B": curses.KEY_DOWN,
            "C": curses.KEY_RIGHT,
            "D": curses.KEY_LEFT,
            "H": curses.KEY_HOME,
            "F": curses.KEY_END,
            "1~": curses.KEY_HOME,
            "3~": curses.KEY_DC,
            "4~": curses.KEY_END,
            "5~": curses.KEY_PPAGE,
            "6~": curses.KEY_NPAGE,
            "7~": curses.KEY_HOME,
            "8~": curses.KEY_END,
            "11~": curses.KEY_F1,
            "12~": curses.KEY_F2,
            "13~": curses.KEY_F3,
            "14~": curses.KEY_F4,
        }
        if code in csi_nav:
            return ("KEY", csi_nav[code])
        return ("NONE", None)
    finally:
        win.nodelay(False)
        win.timeout(default_timeout)


def _safe_addstr(win: curses.window, y: int, x: int, text: str, attr: int = 0) -> None:
    h, w = win.getmaxyx()
    if y < 0 or y >= h or x >= w:
        return
    clipped = truncate_width(text, max(0, w - x - (1 if y == h - 1 else 0)))
    try:
        win.addstr(y, x, clipped, attr)
    except curses.error:
        pass


def draw_rounded_box(win: curses.window, title: str, footer: str, border_pair: int = P_BORDER_FOCUS) -> None:
    """Draw a Snacks/Neovim-style rounded floating frame (`╭─╮│╰─╯`) with top-right clickable [✕]."""
    h, w = win.getmaxyx()
    if h < 4 or w < 10:
        return
    b_attr = curses.color_pair(border_pair)
    _safe_addstr(win, 0, 0, "╭" + "─" * (w - 2) + "╮", b_attr)
    for row in range(1, h - 1):
        _safe_addstr(win, row, 0, "│", b_attr)
        _safe_addstr(win, row, w - 1, "│", b_attr)
    _safe_addstr(win, h - 1, 0, "╰" + "─" * (w - 2) + "╯", b_attr)
    if title:
        _safe_addstr(win, 0, 2, truncate_width(f" {title} ", max(6, w - 10)), curses.color_pair(P_CYAN) | curses.A_BOLD)
    if w >= 16:
        _safe_addstr(win, 0, w - 6, " [✕] ", curses.color_pair(P_RED) | curses.A_BOLD)
    if footer:
        _safe_addstr(win, h - 1, 2, truncate_width(f" {footer} ", max(6, w - 4)), curses.color_pair(P_MUTED))


def _is_close_click(rel_y: int, rel_x: int, mh: int, mw: int) -> bool:
    """Return True if mouse click hit the top-right [✕] button or outside the modal frame."""
    if rel_y < 0 or rel_y >= mh or rel_x < 0 or rel_x >= mw:
        return True
    return rel_y == 0 and rel_x >= mw - 6


_BEFORE_MODAL_HOOK: Callable[[], None] | None = None


def set_before_modal_hook(hook: Callable[[], None] | None) -> None:
    """Register a callback run before opening any modal/dropdown (clears native graphics overlays)."""
    global _BEFORE_MODAL_HOOK
    _BEFORE_MODAL_HOOK = hook


def _run_before_modal_hook() -> None:
    if _BEFORE_MODAL_HOOK is not None:
        try:
            _BEFORE_MODAL_HOOK()
        except Exception:
            pass


def _make_modal(
    stdscr: curses.window,
    height_ratio: float,
    width_ratio: float,
    title: str,
    footer: str,
    *,
    border_pair: int = P_BORDER_FOCUS,
    min_h: int = 10,
    min_w: int = 44,
) -> tuple[curses.window, int, int]:
    _run_before_modal_hook()
    sh, sw = stdscr.getmaxyx()
    mh = max(min_h, min(sh - 2, int(sh * height_ratio)))
    mw = max(min_w, min(sw - 4, int(sw * width_ratio)))
    my = max(1, (sh - mh) // 2)
    mx = max(2, (sw - mw) // 2)
    win = curses.newwin(mh, mw, my, mx)
    win.keypad(True)
    win.erase()
    draw_rounded_box(win, title, footer, border_pair=border_pair)
    return win, my, mx


def run_prompt_modal(stdscr: curses.window, title: str, subtitle: str, initial: str = "") -> str | None:
    """Single-line UTF-8/CJK text prompt modal with keyboard + clickable OK / Cancel buttons."""
    buf = list(initial)
    cursor = len(buf)
    win: curses.window | None = None
    my = mx = mh = mw = 0
    last_dims: tuple[int, int] = (-1, -1)
    while True:
        cur_dims = stdscr.getmaxyx()
        if win is None or cur_dims != last_dims:
            win, my, mx = _make_modal(stdscr, 0.34, 0.74, title, tr("pop.prompt_footer"), min_h=11)
            mh, mw = win.getmaxyx()
            last_dims = cur_dims
        else:
            win.erase()
            draw_rounded_box(win, title, tr("pop.prompt_footer"), border_pair=P_BORDER_FOCUS)
        _safe_addstr(win, 2, 2, subtitle, curses.color_pair(P_MUTED))
        field_w = max(12, mw - 6)
        text = "".join(buf)

        prefix_w = display_width(text[:cursor])
        skip = max(0, prefix_w - (field_w - 2))
        vis_chars: list[str] = []
        seen = 0
        drawn = 0
        cur_x = 0
        for ci, ch in enumerate(text):
            cw = char_width(ch)
            if ci == cursor:
                cur_x = drawn
            if seen + cw <= skip:
                seen += cw
                continue
            if drawn + cw > field_w:
                break
            vis_chars.append(ch)
            drawn += cw
            seen += cw
        if cursor >= len(text):
            cur_x = drawn
        vis = "".join(vis_chars)

        _safe_addstr(win, 4, 2, "╭" + "─" * (field_w + 1) + "╮", curses.color_pair(P_ACCENT))
        _safe_addstr(win, 5, 2, "│ " + vis + " " * max(0, field_w - display_width(vis)) + "│", curses.A_BOLD)
        _safe_addstr(win, 6, 2, "╰" + "─" * (field_w + 1) + "╯", curses.color_pair(P_ACCENT))

        btn_y = min(mh - 3, 8)
        ok_lbl, cancel_lbl, clr_lbl = tr("pop.ok"), tr("pop.cancel"), tr("pop.clear")
        ok_x = 2
        can_x = ok_x + display_width(ok_lbl) + 2
        clr_x = can_x + display_width(cancel_lbl) + 2
        _safe_addstr(win, btn_y, ok_x, ok_lbl, curses.color_pair(P_BTN_ALLOW) | curses.A_BOLD)
        _safe_addstr(win, btn_y, can_x, cancel_lbl, curses.color_pair(P_BTN_DENY) | curses.A_BOLD)
        if clr_x + display_width(clr_lbl) < mw - 2:
            _safe_addstr(win, btn_y, clr_x, clr_lbl, curses.color_pair(P_MUTED) | curses.A_BOLD)

        curses.curs_set(1)
        try:
            win.move(5, min(mw - 3, 4 + cur_x))
        except curses.error:
            pass
        win.refresh()
        ev, val = read_term_event(win)
        if ev == "NONE":
            continue
        if ev == "ESC":
            return None
        if ev == "PASTE":
            clean_p = str(val or "").replace("\r", " ").replace("\n", " ")
            for ch in clean_p:
                if ch.isprintable():
                    buf.insert(cursor, ch)
                    cursor += 1
            continue
        if ev == "MOUSE":
            cx, cy, mkind = val
            if mkind == "left":
                rel_y, rel_x = cy - my, cx - mx
                if _is_close_click(rel_y, rel_x, mh, mw):
                    return None
                if rel_y == btn_y:
                    if ok_x <= rel_x < ok_x + display_width(ok_lbl):
                        return "".join(buf).strip()
                    if can_x <= rel_x < can_x + display_width(cancel_lbl):
                        return None
                    if clr_x <= rel_x < clr_x + display_width(clr_lbl):
                        buf.clear()
                        cursor = 0
            continue
        key = val if ev == "KEY" else None
        if key == curses.KEY_RESIZE:
            curses.update_lines_cols()
            continue
        if key in ("\x1b", 27, "\x03"):
            return None
        if key in ("\n", "\r", curses.KEY_ENTER):
            return "".join(buf).strip()
        if key in (curses.KEY_BACKSPACE, "\x7f", "\b", 127):
            if cursor > 0:
                buf.pop(cursor - 1)
                cursor -= 1
        elif key == curses.KEY_DC:
            if cursor < len(buf):
                buf.pop(cursor)
        elif key == curses.KEY_LEFT:
            cursor = max(0, cursor - 1)
        elif key == curses.KEY_RIGHT:
            cursor = min(len(buf), cursor + 1)
        elif key in (curses.KEY_HOME, "\x01"):
            cursor = 0
        elif key in (curses.KEY_END, "\x05"):
            cursor = len(buf)
        elif key == "\x15":
            buf.clear()
            cursor = 0
        elif isinstance(key, str) and key.isprintable():
            buf.insert(cursor, key)
            cursor += 1


def run_picker_modal(
    stdscr: curses.window,
    title: str,
    options: list[tuple[str, str]],
    *,
    selected_id: str | None = None,
) -> str | None:
    """List selector modal with mouse click & wheel support returning chosen option ID, or None on Esc."""
    if not options:
        return None
    idx = 0
    if selected_id is not None:
        for i, (oid, _) in enumerate(options):
            if oid == selected_id:
                idx = i
                break
    scroll = 0
    curses.curs_set(0)
    while True:
        win, my, mx = _make_modal(stdscr, 0.68, 0.70, title, tr("pop.picker_footer"))
        mh, mw = win.getmaxyx()
        vis_h = max(3, mh - 4)
        if idx < scroll:
            scroll = idx
        elif idx >= scroll + vis_h:
            scroll = idx - vis_h + 1
        for row_i in range(vis_h):
            item_i = scroll + row_i
            if item_i >= len(options):
                break
            oid, label = options[item_i]
            mark = "● " if oid == selected_id else "  "
            line = f"{mark}{label}"
            attr = (curses.color_pair(P_SEL_ROW) | curses.A_BOLD) if item_i == idx else curses.color_pair(P_NORMAL)
            _safe_addstr(win, 2 + row_i, 2, line + " " * max(0, mw - 5 - display_width(line)), attr)
        win.refresh()
        ev, val = read_term_event(win)
        if ev == "NONE":
            continue
        if ev == "ESC":
            return None
        if ev == "MOUSE":
            cx, cy, mkind = val
            if mkind == "wheel_up":
                idx = max(0, idx - 3)
            elif mkind == "wheel_down":
                idx = min(len(options) - 1, idx + 3)
            elif mkind == "left":
                rel_y, rel_x = cy - my, cx - mx
                if _is_close_click(rel_y, rel_x, mh, mw):
                    return None
                if 2 <= rel_y < 2 + vis_h and 1 <= rel_x < mw - 1:
                    clicked = scroll + (rel_y - 2)
                    if 0 <= clicked < len(options):
                        return options[clicked][0]
            continue
        key = val if ev == "KEY" else None
        if key == curses.KEY_RESIZE:
            curses.update_lines_cols()
            continue
        if key in ("\x1b", 27, "q", "\x03"):
            return None
        if key in ("\n", "\r", curses.KEY_ENTER):
            return options[idx][0]
        if key in (curses.KEY_UP, "k"):
            idx = (idx - 1) % len(options)
        elif key in (curses.KEY_DOWN, "j"):
            idx = (idx + 1) % len(options)


def run_dropdown_popover(
    stdscr: curses.window,
    title: str,
    options: list[tuple[str, str]],
    *,
    anchor_y: int = 1,
    anchor_x: int | None = None,
    selected_id: str | None = None,
    drop_up: bool = False,
    border_pair: int = P_BORDER_FOCUS,
) -> str | None:
    """Compact anchored dropdown menu rendered right under/above a clicked status bar pill.

    Divider rows use option IDs starting with `'__sep__'` and are skipped during navigation/clicks.
    """
    if not options:
        return None
    selectable = [i for i, (oid, _) in enumerate(options) if not str(oid).startswith("__sep__")]
    if not selectable:
        return None
    idx = selectable[0]
    if selected_id is not None:
        for i in selectable:
            if options[i][0] == selected_id:
                idx = i
                break
    scroll = 0
    curses.curs_set(0)

    def _move(cur: int, step: int) -> int:
        pos = selectable.index(cur) if cur in selectable else 0
        return selectable[(pos + step) % len(selectable)]

    while True:
        sh, sw = stdscr.getmaxyx()
        max_lbl_w = max((display_width(lbl) for _, lbl in options), default=20)
        mw = max(28, min(sw - 4, max(max_lbl_w + 8, display_width(title) + 12)))
        mh = max(5, min(sh - 3, len(options) + 2))
        if anchor_x is None:
            mx = max(1, (sw - mw) // 2)
        else:
            mx = max(1, min(sw - mw - 1, anchor_x))
        if drop_up:
            my = max(1, anchor_y - mh)
        else:
            my = max(1, min(sh - mh - 1, anchor_y))

        _run_before_modal_hook()
        win = curses.newwin(mh, mw, my, mx)
        win.keypad(True)
        win.erase()
        draw_rounded_box(win, title, tr("pop.drop_footer"), border_pair=border_pair)

        vis_h = max(1, mh - 2)
        if idx < scroll:
            scroll = idx
        elif idx >= scroll + vis_h:
            scroll = idx - vis_h + 1
        scroll = max(0, min(scroll, max(0, len(options) - vis_h)))

        for row_i in range(vis_h):
            item_i = scroll + row_i
            if item_i >= len(options):
                break
            oid, label = options[item_i]
            if str(oid).startswith("__sep__"):
                sep_txt = label if label else "─" * max(4, mw - 4)
                _safe_addstr(win, 1 + row_i, 2, truncate_width(sep_txt, mw - 4), curses.color_pair(P_MUTED))
                continue
            mark = "● " if oid == selected_id else "  "
            line = f"{mark}{label}"
            padded = truncate_width(line, mw - 4)
            padded += " " * max(0, mw - 4 - display_width(padded))
            attr = (curses.color_pair(P_SEL_ROW) | curses.A_BOLD) if item_i == idx else curses.color_pair(P_NORMAL)
            _safe_addstr(win, 1 + row_i, 2, padded, attr)
        win.refresh()
        ev, val = read_term_event(win)
        if ev == "NONE":
            continue
        if ev == "ESC":
            return None
        if ev == "MOUSE":
            cx, cy, mkind = val
            if mkind == "wheel_up":
                idx = _move(idx, -1)
            elif mkind == "wheel_down":
                idx = _move(idx, 1)
            elif mkind == "left":
                rel_y, rel_x = cy - my, cx - mx
                if _is_close_click(rel_y, rel_x, mh, mw):
                    return None
                if 1 <= rel_y < 1 + vis_h and 1 <= rel_x < mw - 1:
                    clicked = scroll + (rel_y - 1)
                    if 0 <= clicked < len(options) and not str(options[clicked][0]).startswith("__sep__"):
                        return options[clicked][0]
            continue
        key = val if ev == "KEY" else None
        if key == curses.KEY_RESIZE:
            curses.update_lines_cols()
            continue
        if key in ("\x1b", 27, "q", "\x03"):
            return None
        if key in ("\n", "\r", curses.KEY_ENTER, " "):
            return options[idx][0]
        if key in (curses.KEY_UP, "k"):
            idx = _move(idx, -1)
        elif key in (curses.KEY_DOWN, "j"):
            idx = _move(idx, 1)


def run_approval_modal(
    stdscr: curses.window,
    approval: dict[str, Any],
    *,
    app: Any = None,
    queue_total: int = 1,
) -> tuple[str, str, bool] | None:
    """Non-blocking PreToolUse approval dialog with live countdown, SSE sync & clickable buttons."""
    curses.curs_set(0)
    apr_id = str(approval.get("id") or "")
    tool_name = str(approval.get("tool_name") or "tool")
    summary = str(approval.get("summary") or "")
    preview = str(
        approval.get("command_preview") or approval.get("file_path") or approval.get("args_preview") or ""
    )
    started_at = time.monotonic()
    base_expires = int(approval.get("expires_in_sec") or 0)

    while True:
        if app is not None:
            app._drain_events()
            # Auto-close cleanly if resolved externally (e.g. Desktop or companion client).
            live = next((a for a in app.pending_approvals if a.get("id") == apr_id), None)
            if live is None and apr_id:
                app._set_toast(tr("pop.apr_ext_done"), 2.5)
                return None
            if live is not None:
                queue_total = len(app.pending_approvals)
                if live.get("expires_in_sec"):
                    base_expires = int(live["expires_in_sec"])
                    started_at = time.monotonic()

        rem = max(0, base_expires - int(time.monotonic() - started_at)) if base_expires else 0
        q_tag = f" (1/{queue_total})" if queue_total > 1 else ""
        title = tr("pop.apr_title", q=q_tag, tool=tool_name)
        footer = tr("pop.apr_footer")
        win, my, mx = _make_modal(stdscr, 0.62, 0.80, title, footer, border_pair=P_AMBER)
        win.timeout(250)
        mh, mw = win.getmaxyx()

        row = 2
        if rem > 0:
            _safe_addstr(win, row, 2, tr("pop.apr_rem", sec=rem), curses.color_pair(P_AMBER) | curses.A_BOLD)
            row += 1
        for wl in wrap_cjk(tr("pop.apr_summary", summary=summary), mw - 5):
            if row < mh - 5:
                _safe_addstr(win, row, 2, wl, curses.A_BOLD)
                row += 1
        row += 1
        if preview and row < mh - 5:
            _safe_addstr(win, row, 2, tr("pop.apr_preview"), curses.color_pair(P_MUTED))
            row += 1
            for wl in wrap_cjk(preview, mw - 6):
                if row < mh - 4:
                    _safe_addstr(win, row, 3, wl, curses.color_pair(P_CYAN))
                    row += 1

        # Clickable button strip at bottom of modal
        btn_y = mh - 3
        buttons = [
            ("allow", tr("ui.apr.btn_allow"), P_BTN_ALLOW),
            ("always", tr("ui.apr.btn_always"), P_BTN_ALWAYS),
            ("deny", tr("ui.apr.btn_deny"), P_BTN_DENY),
            ("reason", tr("ui.apr.btn_reason"), P_BTN_WARN),
        ]
        btn_zones: list[tuple[int, int, str]] = []
        bx = 2
        for bid, blabel, bpair in buttons:
            bw = display_width(blabel)
            if bx + bw < mw - 2:
                _safe_addstr(win, btn_y, bx, blabel, curses.color_pair(bpair) | curses.A_BOLD)
                btn_zones.append((bx, bx + bw - 1, bid))
                bx += bw + 2

        win.refresh()
        ev, val = read_term_event(win, default_timeout=250)
        if ev == "NONE":
            continue
        if ev == "ESC":
            return None
        if ev == "MOUSE":
            cx, cy, mkind = val
            if mkind == "left":
                rel_y, rel_x = cy - my, cx - mx
                if _is_close_click(rel_y, rel_x, mh, mw):
                    return None
                if rel_y == btn_y:
                    for x1, x2, bid in btn_zones:
                        if x1 <= rel_x <= x2:
                            if bid == "allow":
                                return ("allow", "", False)
                            if bid == "always":
                                return ("allow", "", True)
                            if bid == "deny":
                                return ("deny", "", False)
                            if bid == "reason":
                                reason = run_prompt_modal(stdscr, tr("act.deny_title"), tr("act.deny_sub", tool=tool_name))
                                if reason is not None:
                                    return ("deny", reason, False)
            continue
        key = val if ev == "KEY" else None
        if key == curses.KEY_RESIZE:
            curses.update_lines_cols()
            continue
        if key in ("\x1b", 27, "\x03"):
            return None
        if key in ("y", "Y", "\n", "\r", curses.KEY_ENTER):
            return ("allow", "", False)
        if key in ("a", "A"):
            return ("allow", "", True)
        if key in ("n", "N"):
            return ("deny", "", False)
        if key in ("r", "R"):
            reason = run_prompt_modal(stdscr, tr("act.deny_title"), tr("act.deny_sub", tool=tool_name))
            if reason is not None:
                return ("deny", reason, False)


def run_folder_project_modal(stdscr: curses.window, start_dir: Path | None = None) -> tuple[str, str, bool] | None:
    """Interactive folder picker + new-folder creator to add a directory as an Antigravity Project.

    Returns `(folder_path, project_name, create_dir)` or None if cancelled.
    """
    cur_dir = (start_dir or (Path.home() / "mygit")).expanduser()
    if not cur_dir.is_dir():
        cur_dir = Path.home()
    cur_dir = cur_dir.resolve()
    idx = 0
    scroll = 0
    curses.curs_set(0)

    while True:
        subdirs: list[Path] = []
        try:
            for entry in sorted(cur_dir.iterdir(), key=lambda p: p.name.lower()):
                if entry.is_dir() and not entry.name.startswith("."):
                    subdirs.append(entry)
        except OSError:
            pass

        entries: list[tuple[str, str, Path | None]] = [
            ("select_cur", tr("pop.folder.select_cur", name=cur_dir.name, path=cur_dir), cur_dir),
            ("manual", tr("pop.folder.manual"), None),
        ]
        if cur_dir.parent != cur_dir:
            entries.append(("up", tr("pop.folder.up"), cur_dir.parent))
        for sd in subdirs:
            git_mark = " [git]" if (sd / ".git").exists() else ""
            entries.append(("dir", f"▸ {sd.name}/{git_mark}", sd))

        idx = max(0, min(idx, len(entries) - 1))
        title = tr("pop.folder.title", path=cur_dir)
        footer = tr("pop.folder.footer")
        win, my, mx = _make_modal(stdscr, 0.76, 0.80, title, footer, border_pair=P_FOLDER)
        mh, mw = win.getmaxyx()
        vis_h = max(4, mh - 4)
        if idx < scroll:
            scroll = idx
        elif idx >= scroll + vis_h:
            scroll = idx - vis_h + 1

        for row_i in range(vis_h):
            ei = scroll + row_i
            if ei >= len(entries):
                break
            kind, lbl, _ = entries[ei]
            if ei == idx:
                attr = curses.color_pair(P_SEL_ROW) | curses.A_BOLD
            elif kind == "select_cur":
                attr = curses.color_pair(P_GREEN) | curses.A_BOLD
            elif kind == "manual":
                attr = curses.color_pair(P_CYAN) | curses.A_BOLD
            elif kind == "up":
                attr = curses.color_pair(P_MUTED)
            else:
                attr = curses.color_pair(P_NORMAL)
            _safe_addstr(win, 2 + row_i, 2, lbl + " " * max(0, mw - 5 - display_width(lbl)), attr)
        win.refresh()
        ev, val = read_term_event(win)
        if ev == "NONE":
            continue
        if ev == "ESC":
            return None

        chosen_idx: int | None = None
        if ev == "MOUSE":
            cx, cy, mkind = val
            if mkind == "wheel_up":
                idx = max(0, idx - 3)
            elif mkind == "wheel_down":
                idx = min(len(entries) - 1, idx + 3)
            elif mkind == "left":
                rel_y, rel_x = cy - my, cx - mx
                if _is_close_click(rel_y, rel_x, mh, mw):
                    return None
                if 2 <= rel_y < 2 + vis_h and 1 <= rel_x < mw - 1:
                    clicked = scroll + (rel_y - 2)
                    if 0 <= clicked < len(entries):
                        chosen_idx = clicked
            if chosen_idx is None:
                continue
        else:
            key = val if ev == "KEY" else None
            if key == curses.KEY_RESIZE:
                curses.update_lines_cols()
                continue
            if key in ("\x1b", 27, "q", "\x03"):
                return None
            elif key in (curses.KEY_UP, "k"):
                idx = (idx - 1) % len(entries)
                continue
            elif key in (curses.KEY_DOWN, "j"):
                idx = (idx + 1) % len(entries)
                continue
            elif key in (curses.KEY_BACKSPACE, "\x7f", "\b", 127, "h", curses.KEY_LEFT):
                if cur_dir.parent != cur_dir:
                    cur_dir = cur_dir.parent
                    idx = 0
                    scroll = 0
                continue
            elif key in ("n", "N"):
                chosen_idx = 1  # manual path / new folder
            elif key == " ":
                kind, _, target = entries[idx]
                if kind in ("dir", "select_cur") and target is not None:
                    pname = run_prompt_modal(stdscr, tr("pop.folder.confirm_name"), tr("pop.folder.dir_label", path=target), target.name)
                    if pname is not None:
                        return (str(target), pname or target.name, False)
                continue
            elif key in ("\n", "\r", curses.KEY_ENTER, "l", curses.KEY_RIGHT):
                chosen_idx = idx
            else:
                continue

        if chosen_idx is None:
            continue
        kind, _, target = entries[chosen_idx]
        if kind == "up" and target is not None:
            cur_dir = target
            idx = 0
            scroll = 0
        elif kind == "dir" and target is not None:
            cur_dir = target
            idx = 0
            scroll = 0
        elif kind == "select_cur" and target is not None:
            pname = run_prompt_modal(stdscr, tr("pop.folder.confirm_name"), tr("pop.folder.dir_label", path=target), target.name)
            if pname is not None:
                return (str(target), pname or target.name, False)
        elif kind == "manual":
            raw_path = run_prompt_modal(
                stdscr,
                tr("pop.folder.new_title"),
                tr("pop.folder.new_sub"),
                str(cur_dir) + "/",
            )
            if not raw_path:
                continue
            p = Path(raw_path).expanduser()
            create_dir = not p.exists()
            pname = run_prompt_modal(
                stdscr,
                tr("pop.folder.name_title"),
                tr("pop.folder.path_sub", path=p, extra=tr("pop.folder.will_create") if create_dir else ""),
                p.name,
            )
            if pname is not None:
                return (str(p), pname or p.name, create_dir)


HANDOFF_TO_DESKTOP_SENTINEL = "__AGYD_HANDOFF_DESKTOP__"


def run_question_modal(stdscr: curses.window, payload: dict[str, Any]) -> str | None:
    """Interactive ask_question single/multi-select modal (read-only when Desktop owns the blocking popup)."""
    questions = payload.get("questions") or []
    if not questions:
        return None
    interactive = bool(payload.get("interactive")) and not bool(payload.get("desktop_blocking"))
    q_idx = 0
    opt_idx = 0
    selections: dict[int, list[str]] = {}
    custom_inputs: dict[int, str] = {}
    curses.curs_set(0)

    while True:
        q = questions[q_idx]
        opts: list[str] = list(q.get("options") or [])
        multi = bool(q.get("is_multi_select"))
        total_rows = len(opts) + (1 if interactive else 0)
        if total_rows > 0:
            opt_idx = min(opt_idx, total_rows - 1)

        answered_count = sum(
            1 for i in range(len(questions))
            if selections.get(i) or (custom_inputs.get(i) or "").strip()
        )
        title = tr("pop.ask.title", cur=q_idx + 1, total=len(questions), mode=tr("pop.ask.multi") if multi else tr("pop.ask.single"))
        if interactive and len(questions) > 1:
            title += f" [{answered_count}/{len(questions)}]"
        footer = tr("pop.ask.footer_live") if interactive else tr("pop.ask.footer_readonly")
        win, my, mx = _make_modal(stdscr, 0.76, 0.82, title, footer, border_pair=P_CYAN if interactive else P_AMBER)
        mh, mw = win.getmaxyx()

        row = 2
        if interactive:
            _safe_addstr(win, row, 2, truncate_width(tr("pop.ask.live_hint"), mw - 5), curses.color_pair(P_GREEN))
            row += 1
        else:
            for wl in wrap_cjk(tr("pop.ask.desktop_hint"), mw - 5):
                if row < mh - 5:
                    _safe_addstr(win, row, 2, wl, curses.color_pair(P_AMBER) | curses.A_BOLD)
                    row += 1
        for wl in wrap_cjk(str(q.get("question") or ""), mw - 5):
            if row < mh - 5:
                _safe_addstr(win, row, 2, wl, curses.A_BOLD)
                row += 1
        row += 1
        opt_start_row = row

        picked_list = selections.get(q_idx, [])
        for i, opt in enumerate(opts):
            if row >= mh - 3:
                break
            is_sel = interactive and (opt in picked_list)
            if interactive:
                box = "[✓]" if (multi and is_sel) else ("[ ]" if multi else ("(●)" if is_sel else "( )"))
                label = f" {box} {i + 1}. {opt}"
                attr = (curses.color_pair(P_SEL_ROW) | curses.A_BOLD) if i == opt_idx else (
                    curses.color_pair(P_CYAN) if is_sel else curses.color_pair(P_NORMAL)
                )
            else:
                label = f"  ({i + 1}) {opt}"
                attr = curses.color_pair(P_NORMAL)
            _safe_addstr(win, row, 2, label + " " * max(0, mw - 5 - display_width(label)), attr)
            row += 1

        custom_val = custom_inputs.get(q_idx, "")
        if interactive and row < mh - 4:
            other_lbl = tr("pop.ask.other", val=custom_val or tr("pop.ask.other_hint"))
            other_attr = (curses.color_pair(P_SEL_ROW) | curses.A_BOLD) if opt_idx == len(opts) else curses.color_pair(P_MUTED)
            _safe_addstr(win, row, 2, other_lbl + " " * max(0, mw - 5 - display_width(other_lbl)), other_attr)

        q_btn_y = mh - 3
        q_btns: list[tuple[int, int, str]] = []
        qbx = 2
        q_btn_defs: list[tuple[str, str, int]] = []
        if interactive:
            q_btn_defs.append(("submit", tr("pop.ask.submit"), P_BTN_ALLOW))
        if q_idx > 0:
            q_btn_defs.append(("prev", tr("pop.ask.prev"), P_BTN_ALWAYS))
        if q_idx + 1 < len(questions):
            q_btn_defs.append(("next", tr("pop.ask.next"), P_BTN_ALWAYS))
        if interactive:
            q_btn_defs.append(("desktop", tr("pop.ask.desktop"), P_BTN_ALWAYS))
        q_btn_defs.append(("cancel", tr("pop.cancel"), P_BTN_DENY))
        for qbid, qblbl, qbpair in q_btn_defs:
            qbw = display_width(qblbl)
            if qbx + qbw < mw - 2:
                _safe_addstr(win, q_btn_y, qbx, qblbl, curses.color_pair(qbpair) | curses.A_BOLD)
                q_btns.append((qbx, qbx + qbw - 1, qbid))
                qbx += qbw + 2
        win.refresh()
        ev, val = read_term_event(win)
        if ev == "NONE":
            continue
        if ev == "ESC":
            return None
        key: Any = None
        if ev == "MOUSE":
            cx, cy, mkind = val
            if mkind == "left":
                rel_y, rel_x = cy - my, cx - mx
                if _is_close_click(rel_y, rel_x, mh, mw):
                    return None
                if rel_y == q_btn_y:
                    for x1, x2, qbid in q_btns:
                        if x1 <= rel_x <= x2:
                            if qbid == "submit":
                                ans = format_question_answers(questions, selections, custom_inputs)
                                if ans:
                                    return ans
                            elif qbid == "prev" and q_idx > 0:
                                q_idx -= 1
                                opt_idx = 0
                            elif qbid == "next" and q_idx + 1 < len(questions):
                                q_idx += 1
                                opt_idx = 0
                            elif qbid == "desktop" and interactive:
                                return HANDOFF_TO_DESKTOP_SENTINEL
                            elif qbid == "cancel":
                                return None
                    continue
                if interactive and opt_start_row <= rel_y < opt_start_row + total_rows and 1 <= rel_x < mw - 1:
                    opt_idx = rel_y - opt_start_row
                    key = "\n"
                else:
                    continue
            else:
                continue
        else:
            key = val if ev == "KEY" else None
        if key == curses.KEY_RESIZE:
            curses.update_lines_cols()
            continue
        if key in ("\x1b", 27, "\x03", "q") and (not interactive or key != "q"):
            return None
        if key in (curses.KEY_LEFT, "h") and q_idx > 0:
            q_idx -= 1
            opt_idx = 0
        elif key in (curses.KEY_RIGHT, "l") and q_idx + 1 < len(questions):
            q_idx += 1
            opt_idx = 0
        elif not interactive:
            continue
        elif key in (curses.KEY_UP, "k"):
            opt_idx = (opt_idx - 1) % total_rows
        elif key in (curses.KEY_DOWN, "j"):
            opt_idx = (opt_idx + 1) % total_rows
        elif isinstance(key, str) and key.isdigit() and 1 <= int(key) <= len(opts):
            chosen = opts[int(key) - 1]
            if multi:
                cur = list(selections.get(q_idx, []))
                if chosen in cur:
                    cur.remove(chosen)
                else:
                    cur.append(chosen)
                selections[q_idx] = cur
            else:
                selections[q_idx] = [chosen]
                if len(questions) == 1:
                    return format_question_answers(questions, selections, custom_inputs)
        elif key in (" ", "\n", "\r", curses.KEY_ENTER):
            if opt_idx == len(opts):
                val = run_prompt_modal(stdscr, tr("pop.ask.custom_title"), str(q.get("question") or ""), custom_val)
                if val is not None:
                    custom_inputs[q_idx] = val
            else:
                chosen = opts[opt_idx]
                if multi:
                    cur = list(selections.get(q_idx, []))
                    if chosen in cur:
                        cur.remove(chosen)
                    else:
                        cur.append(chosen)
                    selections[q_idx] = cur
                else:
                    selections[q_idx] = [chosen]
                    if key in ("\n", "\r", curses.KEY_ENTER) and q_idx + 1 < len(questions):
                        q_idx += 1
                        opt_idx = 0
                    elif key in ("\n", "\r", curses.KEY_ENTER) and len(questions) == 1:
                        return format_question_answers(questions, selections, custom_inputs)
        elif key in ("s", "S"):
            ans = format_question_answers(questions, selections, custom_inputs)
            if ans:
                return ans
        elif key in ("d", "D") and interactive:
            return HANDOFF_TO_DESKTOP_SENTINEL


def _draw_modal_spans(
    win: curses.window,
    y: int,
    x: int,
    max_w: int,
    spans: list[tuple[str, str]],
) -> list[tuple[int, int, str]]:
    cur_x = x
    end_x = x + max(0, max_w)
    md_hits: list[tuple[int, int, str]] = []
    for style, text in spans:
        if cur_x >= end_x:
            break
        if not text:
            continue
        rem = end_x - cur_x
        piece = truncate_width(text, rem, ellipsis="") if display_width(text) > rem else text
        if not piece:
            break
        pw = display_width(piece)
        _safe_addstr(win, y, cur_x, piece, resolve_span_attr(style))
        if style.startswith("md_file:") and pw > 0:
            md_hits.append((cur_x, cur_x + pw - 1, style[8:]))
        cur_x += pw
    return md_hits


def run_image_modal(
    stdscr: curses.window,
    title: str,
    grid: Any,
    *,
    native_draw: Callable[[int, int, int, int], bool] | None = None,
    native_clear: Callable[[], None] | None = None,
    src_dims: tuple[int, int] | None = None,
    proto_badge: str = "",
) -> None:
    """Full-size terminal lightbox supporting native HD graphics (Kitty/iTerm2/Sixel) and Quadrant fallback."""
    curses.curs_set(0)
    try:
        while True:
            sw_px, sh_px = src_dims if src_dims else (getattr(grid, "src_width", 0), getattr(grid, "src_height", 0))
            dim_s = f" ({sw_px}×{sh_px})" if sw_px and sh_px else ""
            proto_s = f" [{proto_badge}]" if proto_badge else ""
            win, my, mx = _make_modal(
                stdscr,
                0.88,
                0.90,
                f"🖼 {title}{dim_s}{proto_s}",
                tr("pop.img.footer"),
                border_pair=P_CYAN,
            )
            mh, mw = win.getmaxyx()
            vis_h = max(2, mh - 4)
            vis_w = max(8, mw - 4)
            used_native = False
            if native_draw is not None:
                win.refresh()
                used_native = bool(native_draw(my + 2, mx + 2, vis_w, vis_h))
            if not used_native:
                rows = list(getattr(grid, "span_rows", []) or [])
                top_pad = max(0, (vis_h - len(rows)) // 2)
                left_pad = max(0, (vis_w - int(getattr(grid, "cols", 0) or 0)) // 2)
                for idx, row_spans in enumerate(rows[:vis_h]):
                    _draw_modal_spans(win, 2 + top_pad + idx, 2 + left_pad, vis_w - left_pad, row_spans)
                win.refresh()
            ev, val = read_term_event(win)
            if ev == "NONE":
                continue
            if ev == "ESC":
                return
            if ev == "MOUSE":
                cx, cy, mkind = val
                if mkind == "left":
                    rel_y, rel_x = cy - my, cx - mx
                    if _is_close_click(rel_y, rel_x, mh, mw) or rel_y < 0 or rel_x < 0 or rel_y >= mh or rel_x >= mw:
                        return
                continue
            if ev == "KEY":
                if val == curses.KEY_RESIZE:
                    curses.update_lines_cols()
                    if native_clear is not None:
                        native_clear()
                    continue
                return
    finally:
        if native_clear is not None:
            try:
                native_clear()
            except Exception:
                pass
        try:
            stdscr.clearok(True)
            stdscr.touchwin()
        except Exception:
            pass


def run_artifact_modal(
    stdscr: curses.window,
    filename: str,
    content: str,
    *,
    request_feedback: bool = False,
    image_renderer: ImageRenderer | None = None,
    on_before_render: Callable[[], None] | None = None,
    native_sync: Callable[[curses.window, list[dict[str, Any]]], None] | None = None,
    native_clear: Callable[[], None] | None = None,
    on_scroll: Callable[[curses.window], None] | None = None,
    on_image_click: Callable[[str], None] | None = None,
    on_md_click: Callable[[str], None] | None = None,
    poll_ready: Callable[[], bool] | None = None,
) -> str | None:
    """Scrollable rich-Markdown Artifact viewer with native HD inline images, zoom lightbox & Proceed button."""
    curses.curs_set(0)
    scroll = 0
    dirty = True
    layout_dirty = True
    cached_mw = -1
    rich_lines: list[tuple[str, str, list[tuple[str, str]]]] = []
    win: curses.window | None = None
    my = mx = mh = mw = 0
    vis_h = 4
    max_scroll = 0
    btn_y = 0
    btn_zones: list[tuple[int, int, str]] = []
    img_hit_rows: dict[int, str] = {}
    md_hit_rows: dict[int, list[tuple[int, int, str]]] = {}
    try:
        while True:
            if dirty or win is None:
                footer = tr("pop.art.footer_fb") if request_feedback else tr("pop.art.footer")
                win, my, mx = _make_modal(stdscr, 0.84, 0.88, f"📄 {filename}", footer, border_pair=P_CYAN)
                mh, mw = win.getmaxyx()
                if layout_dirty or mw != cached_mw:
                    if on_before_render is not None:
                        on_before_render()
                    rich_lines = render_markdown_document(content, max(16, mw - 5), image_renderer=image_renderer)
                    cached_mw = mw
                    layout_dirty = False
                vis_h = max(4, mh - (6 if request_feedback else 4))
                max_scroll = max(0, len(rich_lines) - vis_h)
                scroll = max(0, min(scroll, max_scroll))
                visible_img_slots: dict[str, dict[str, Any]] = {}
                img_hit_rows = {}
                md_hit_rows = {}
                for i in range(vis_h):
                    if scroll + i >= len(rich_lines):
                        break
                    tag, plain, spans = rich_lines[scroll + i]
                    ry_rel = 2 + i
                    if spans:
                        row_md_hits = _draw_modal_spans(win, ry_rel, 2, mw - 4, spans)
                        if row_md_hits:
                            md_hit_rows[ry_rel] = row_md_hits
                    else:
                        _safe_addstr(win, ry_rel, 2, plain, curses.color_pair(P_NORMAL))
                    if tag.startswith("img_slot:"):
                        parts = tag.split(":", 5)
                        if len(parts) == 6:
                            slot_id, sub_s, tot_s, cols_s, raw_img = parts[1], parts[2], parts[3], parts[4], parts[5]
                            try:
                                sub_row = int(sub_s)
                                tot_rows = max(1, int(tot_s))
                                slot_cols = max(1, int(cols_s))
                            except ValueError:
                                sub_row, tot_rows, slot_cols = 0, 1, 1
                            bar_idx = plain.find("│ ")
                            prefix_cols = display_width(plain[: bar_idx + 2]) if bar_idx >= 0 else 2
                            abs_col = mx + 2 + prefix_cols
                            draw_cols = min(slot_cols, max(1, (mx + mw - 2) - abs_col))
                            rec = visible_img_slots.get(slot_id)
                            if rec is None:
                                visible_img_slots[slot_id] = {
                                    "slot_id": slot_id,
                                    "target": raw_img,
                                    "row": my + ry_rel,
                                    "col": abs_col,
                                    "cols": draw_cols,
                                    "clip_top": sub_row,
                                    "vis_rows": 1,
                                    "total_rows": tot_rows,
                                }
                            else:
                                rec["vis_rows"] += 1
                            img_hit_rows[ry_rel] = raw_img
                    elif tag.startswith("img_preview:"):
                        img_hit_rows[ry_rel] = tag.split(":", 1)[1]
                btn_y = mh - 3
                btn_zones = []
                if request_feedback:
                    bx = 2
                    for bid, blbl, bpair in [("proceed", tr("pop.art.proceed"), P_BTN_ALLOW), ("changes", tr("pop.art.changes"), P_BTN_WARN)]:
                        bw = display_width(blbl)
                        _safe_addstr(win, btn_y, bx, blbl, curses.color_pair(bpair) | curses.A_BOLD)
                        btn_zones.append((bx, bx + bw - 1, bid))
                        bx += bw + 2
                win.refresh()
                if native_sync is not None:
                    native_sync(win, list(visible_img_slots.values()))
                dirty = False

            win.timeout(60)
            ev, val = read_term_event(win, default_timeout=60)
            if ev == "NONE":
                if poll_ready is not None and poll_ready():
                    layout_dirty = True
                    dirty = True
                continue
            if ev == "ESC":
                return None
            if ev == "MOUSE":
                cx, cy, mkind = val
                if mkind == "wheel_up":
                    ticks = coalesce_wheel_events(win, "wheel_up", default_timeout=60)
                    nxt = max(0, scroll - 3 * ticks)
                    if nxt != scroll:
                        scroll = nxt
                        if on_scroll is not None:
                            on_scroll(win)
                        dirty = True
                elif mkind == "wheel_down":
                    ticks = coalesce_wheel_events(win, "wheel_down", default_timeout=60)
                    nxt = min(max_scroll, scroll + 3 * ticks)
                    if nxt != scroll:
                        scroll = nxt
                        if on_scroll is not None:
                            on_scroll(win)
                        dirty = True
                elif mkind == "left":
                    rel_y, rel_x = cy - my, cx - mx
                    if _is_close_click(rel_y, rel_x, mh, mw):
                        return None
                    if request_feedback and rel_y == btn_y:
                        for x1, x2, bid in btn_zones:
                            if x1 <= rel_x <= x2:
                                return bid
                    if rel_y in img_hit_rows and on_image_click is not None:
                        if native_clear is not None:
                            native_clear()
                        on_image_click(img_hit_rows[rel_y])
                        try:
                            stdscr.touchwin()
                            stdscr.refresh()
                        except Exception:
                            pass
                        dirty = True
                    elif rel_y in md_hit_rows and on_md_click is not None:
                        row_hits = md_hit_rows[rel_y]
                        picked_md = next((u for x1, x2, u in row_hits if x1 <= rel_x <= x2), None)
                        if picked_md is None and len(row_hits) == 1 and 2 <= rel_x < mw - 2:
                            picked_md = row_hits[0][2]
                        if picked_md:
                            if native_clear is not None:
                                native_clear()
                            on_md_click(picked_md)
                            try:
                                stdscr.touchwin()
                                stdscr.refresh()
                            except Exception:
                                pass
                            dirty = True
                continue
            key = val if ev == "KEY" else None
            if key == curses.KEY_RESIZE:
                curses.update_lines_cols()
                if native_clear is not None:
                    native_clear()
                layout_dirty = True
                dirty = True
                continue
            if key in ("\x1b", 27, "q", "\x03"):
                return None
            if request_feedback and key in ("p", "P"):
                return "proceed"
            if request_feedback and key in ("c", "C"):
                return "changes"
            prev_s = scroll
            if key in (curses.KEY_UP, "k"):
                scroll = max(0, scroll - 1)
            elif key in (curses.KEY_DOWN, "j"):
                scroll = min(max_scroll, scroll + 1)
            elif key == curses.KEY_PPAGE:
                scroll = max(0, scroll - vis_h)
            elif key == curses.KEY_NPAGE:
                scroll = min(max_scroll, scroll + vis_h)
            elif key in (curses.KEY_HOME, "g"):
                scroll = 0
            elif key in (curses.KEY_END, "G"):
                scroll = max_scroll
            if scroll != prev_s:
                if on_scroll is not None:
                    on_scroll(win)
                dirty = True
    finally:
        if native_clear is not None:
            try:
                native_clear()
            except Exception:
                pass
        try:
            stdscr.clearok(True)
            stdscr.touchwin()
        except Exception:
            pass


def run_diff_modal(stdscr: curses.window, diff_data: dict[str, Any]) -> None:
    """Scrollable colorized Git diff viewer with mouse wheel support."""
    curses.curs_set(0)
    repo = str(diff_data.get("repo_name") or "workspace")
    branch = str(diff_data.get("branch") or "")
    header = f"{repo} ({branch}) · {diff_data.get('files_changed', 0)} files  +{diff_data.get('insertions', 0)} -{diff_data.get('deletions', 0)}"
    rows: list[tuple[str, str]] = [("hdr", header), ("muted", "")]
    for f in diff_data.get("file_diffs") or []:
        rows.append(("file", f"══ {f.get('path', '')}  (+{f.get('additions', 0)} -{f.get('deletions', 0)})"))
        for dl in f.get("lines") or []:
            rows.append((str(dl.get("kind") or "ctx"), str(dl.get("text") or "")))
        rows.append(("ctx", ""))
    if not diff_data.get("available"):
        rows = [("muted", tr("pop.diff.empty"))]

    scroll = 0
    while True:
        win, my, mx = _make_modal(stdscr, 0.86, 0.90, "Git Diff Review", tr("pop.diff.footer"), border_pair=P_ACCENT)
        mh, mw = win.getmaxyx()
        vis_h = max(4, mh - 4)
        max_scroll = max(0, len(rows) - vis_h)
        scroll = max(0, min(scroll, max_scroll))
        for i in range(vis_h):
            if scroll + i >= len(rows):
                break
            kind, txt = rows[scroll + i]
            attr = curses.color_pair(P_NORMAL)
            if kind == "add":
                attr = curses.color_pair(P_GREEN)
            elif kind == "del":
                attr = curses.color_pair(P_RED)
            elif kind in ("hunk", "file", "hdr"):
                attr = curses.color_pair(P_CYAN) | curses.A_BOLD
            elif kind == "muted":
                attr = curses.color_pair(P_MUTED)
            _safe_addstr(win, 2 + i, 2, txt, attr)
        win.refresh()
        ev, val = read_term_event(win)
        if ev == "NONE":
            continue
        if ev == "ESC":
            return
        if ev == "MOUSE":
            cx, cy, mkind = val
            if mkind == "wheel_up":
                scroll = max(0, scroll - 3)
            elif mkind == "wheel_down":
                scroll = min(max_scroll, scroll + 3)
            elif mkind == "left":
                if _is_close_click(cy - my, cx - mx, mh, mw):
                    return
            continue
        key = val if ev == "KEY" else None
        if key == curses.KEY_RESIZE:
            curses.update_lines_cols()
            continue
        if key in ("\x1b", 27, "q", "\x03"):
            return
        if key in (curses.KEY_UP, "k"):
            scroll = max(0, scroll - 1)
        elif key in (curses.KEY_DOWN, "j"):
            scroll = min(max_scroll, scroll + 1)
        elif key == curses.KEY_PPAGE:
            scroll = max(0, scroll - vis_h)
        elif key == curses.KEY_NPAGE:
            scroll = min(max_scroll, scroll + vis_h)


def run_log_modal(
    stdscr: curses.window,
    log_path: str,
    read_fn: Callable[[], str],
    *,
    on_copy: Callable[[str], None] | None = None,
    on_clear: Callable[[], None] | None = None,
) -> None:
    """Scrollable diagnostic log viewer anchored at the latest entries with copy/refresh/clear."""
    curses.curs_set(0)
    raw_text = read_fn()
    scroll = -1  # -1 means pin to bottom (latest entries) on initial open or refresh
    while True:
        win, my, mx = _make_modal(
            stdscr,
            0.88,
            0.92,
            tr("pop.log.title", path=log_path),
            tr("pop.log.footer"),
            border_pair=P_AMBER,
        )
        mh, mw = win.getmaxyx()
        vis_h = max(4, mh - 4)
        inner_w = max(20, mw - 4)
        rows: list[tuple[str, str]] = []
        if not raw_text.strip():
            rows.append(("muted", tr("pop.log.empty", path=log_path)))
        else:
            for ln in raw_text.splitlines():
                kind = "normal"
                if " [ERROR] " in ln or ln.startswith("    ! "):
                    kind = "error"
                elif " [WARN] " in ln:
                    kind = "warn"
                elif ln.startswith("    | "):
                    kind = "muted"
                elif " [INFO] " in ln:
                    kind = "info"
                for wl in wrap_cjk(ln, inner_w):
                    rows.append((kind, wl))
        max_scroll = max(0, len(rows) - vis_h)
        if scroll < 0:
            scroll = max_scroll
        else:
            scroll = max(0, min(scroll, max_scroll))
        for i in range(vis_h):
            if scroll + i >= len(rows):
                break
            kind, txt = rows[scroll + i]
            attr = curses.color_pair(P_NORMAL)
            if kind == "error":
                attr = curses.color_pair(P_RED) | curses.A_BOLD
            elif kind == "warn":
                attr = curses.color_pair(P_AMBER) | curses.A_BOLD
            elif kind == "info":
                attr = curses.color_pair(P_CYAN)
            elif kind == "muted":
                attr = curses.color_pair(P_MUTED)
            _safe_addstr(win, 2 + i, 2, txt, attr)
        win.refresh()
        ev, val = read_term_event(win)
        if ev == "NONE":
            continue
        if ev == "ESC":
            return
        if ev == "MOUSE":
            cx, cy, mkind = val
            if mkind == "wheel_up":
                scroll = max(0, scroll - 3)
            elif mkind == "wheel_down":
                scroll = min(max_scroll, scroll + 3)
            elif mkind == "left":
                if _is_close_click(cy - my, cx - mx, mh, mw):
                    return
            continue
        key = val if ev == "KEY" else None
        if key == curses.KEY_RESIZE:
            curses.update_lines_cols()
            continue
        if key in ("\x1b", 27, "q", "\x03"):
            return
        if key in ("r", "R"):
            raw_text = read_fn()
            scroll = -1
        elif key in ("c", "C") and on_copy is not None:
            on_copy(raw_text)
        elif key in ("x", "X") and on_clear is not None:
            on_clear()
            raw_text = read_fn()
            scroll = 0
        elif key in (curses.KEY_UP, "k"):
            scroll = max(0, scroll - 1)
        elif key in (curses.KEY_DOWN, "j"):
            scroll = min(max_scroll, scroll + 1)
        elif key == curses.KEY_PPAGE:
            scroll = max(0, scroll - vis_h)
        elif key == curses.KEY_NPAGE:
            scroll = min(max_scroll, scroll + vis_h)
        elif key in (curses.KEY_HOME, "g"):
            scroll = 0
        elif key in (curses.KEY_END, "G"):
            scroll = max_scroll
