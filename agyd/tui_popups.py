"""Neovim-styled rounded curses modal dialogs with mouse support (Approvals, Folder Projects, Pickers, Diff, Artifacts)."""

from __future__ import annotations

import curses
import re
import time
from pathlib import Path
from typing import Any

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


def read_term_event(win: curses.window, *, default_timeout: int = -1) -> tuple[str, Any]:
    """Read a normalized event from curses supporting SGR 1006 mouse (>95 cols!), legacy KEY_MOUSE,
    bracketed paste, Shift/Alt/Ctrl+Enter, Alt+Up/Down, and plain Esc.

    Returns one of:
      - ("NONE", None) on timeout
      - ("MOUSE", (x, y, kind)) where kind in ("left", "wheel_up", "wheel_down")
      - ("PASTE", text)
      - ("ALT_ENTER" | "SHIFT_ENTER" | "CTRL_ENTER" | "ALT_UP" | "ALT_DOWN" | "ESC", None)
      - ("KEY", key)
    """
    try:
        key = win.get_wch()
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
        return ("KEY", key)

    win.nodelay(True)
    try:
        try:
            ch1 = win.get_wch()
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
                ch2 = win.get_wch()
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
                c = win.get_wch()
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
            pasted: list[str] = []
            win.timeout(80)
            while True:
                try:
                    pc = win.get_wch()
                except curses.error:
                    break
                if pc == "\x1b":
                    tail: list[str] = []
                    win.nodelay(True)
                    for _ in range(6):
                        try:
                            tc = win.get_wch()
                        except curses.error:
                            break
                        if isinstance(tc, str):
                            tail.append(tc)
                            if tc == "~":
                                break
                    win.timeout(80)
                    if "".join(tail) == "[201~":
                        break
                    pasted.append("\x1b" + "".join(tail))
                elif isinstance(pc, str):
                    pasted.append(pc)
            return ("PASTE", "".join(pasted))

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
    while True:
        win, my, mx = _make_modal(stdscr, 0.34, 0.74, title, tr("pop.prompt_footer"), min_h=11)
        mh, mw = win.getmaxyx()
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
    """Interactive ask_question single/multi-select + custom Other input modal with mouse support."""
    questions = payload.get("questions") or []
    if not questions:
        return None
    interactive = bool(payload.get("interactive"))
    desktop_blocking = bool(payload.get("desktop_blocking"))
    q_idx = 0
    opt_idx = 0
    selections: dict[int, list[str]] = {}
    custom_inputs: dict[int, str] = {}
    curses.curs_set(0)

    while True:
        q = questions[q_idx]
        opts: list[str] = list(q.get("options") or [])
        multi = bool(q.get("is_multi_select"))
        total_rows = len(opts) + 1
        opt_idx = min(opt_idx, total_rows - 1)

        answered_count = sum(
            1 for i in range(len(questions))
            if selections.get(i) or (custom_inputs.get(i) or "").strip()
        )
        title = tr("pop.ask.title", cur=q_idx + 1, total=len(questions), mode=tr("pop.ask.multi") if multi else tr("pop.ask.single"))
        if len(questions) > 1:
            title += f" [{answered_count}/{len(questions)}]"
        footer = tr("pop.ask.footer_live") if interactive else tr("pop.ask.footer")
        win, my, mx = _make_modal(stdscr, 0.76, 0.82, title, footer, border_pair=P_CYAN if not desktop_blocking else P_AMBER)
        mh, mw = win.getmaxyx()

        row = 2
        if interactive:
            _safe_addstr(win, row, 2, truncate_width(tr("pop.ask.live_hint"), mw - 5), curses.color_pair(P_GREEN))
            row += 1
        elif desktop_blocking:
            _safe_addstr(win, row, 2, truncate_width(tr("pop.ask.desktop_hint"), mw - 5), curses.color_pair(P_AMBER) | curses.A_BOLD)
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
            is_sel = opt in picked_list
            box = "[✓]" if (multi and is_sel) else ("[ ]" if multi else ("(●)" if is_sel else "( )"))
            label = f" {box} {i + 1}. {opt}"
            attr = (curses.color_pair(P_SEL_ROW) | curses.A_BOLD) if i == opt_idx else (
                curses.color_pair(P_CYAN) if is_sel else curses.color_pair(P_NORMAL)
            )
            _safe_addstr(win, row, 2, label + " " * max(0, mw - 5 - display_width(label)), attr)
            row += 1

        custom_val = custom_inputs.get(q_idx, "")
        other_lbl = tr("pop.ask.other", val=custom_val or tr("pop.ask.other_hint"))
        other_attr = (curses.color_pair(P_SEL_ROW) | curses.A_BOLD) if opt_idx == len(opts) else curses.color_pair(P_MUTED)
        if row < mh - 4:
            _safe_addstr(win, row, 2, other_lbl + " " * max(0, mw - 5 - display_width(other_lbl)), other_attr)

        q_btn_y = mh - 3
        q_btns: list[tuple[int, int, str]] = []
        qbx = 2
        q_btn_defs = [("submit", tr("pop.ask.submit"), P_BTN_ALLOW)]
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
                if opt_start_row <= rel_y < opt_start_row + total_rows and 1 <= rel_x < mw - 1:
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
        if key in ("\x1b", 27, "\x03"):
            return None
        if key in (curses.KEY_UP, "k"):
            opt_idx = (opt_idx - 1) % total_rows
        elif key in (curses.KEY_DOWN, "j"):
            opt_idx = (opt_idx + 1) % total_rows
        elif key == curses.KEY_LEFT and q_idx > 0:
            q_idx -= 1
            opt_idx = 0
        elif key == curses.KEY_RIGHT and q_idx + 1 < len(questions):
            q_idx += 1
            opt_idx = 0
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


def _draw_modal_spans(win: curses.window, y: int, x: int, max_w: int, spans: list[tuple[str, str]]) -> None:
    cur_x = x
    end_x = x + max(0, max_w)
    for style, text in spans:
        if not text or cur_x >= end_x:
            break
        rem = end_x - cur_x
        piece = truncate_width(text, rem, ellipsis="") if display_width(text) > rem else text
        if not piece:
            break
        _safe_addstr(win, y, cur_x, piece, resolve_span_attr(style))
        cur_x += display_width(piece)


def run_image_modal(stdscr: curses.window, title: str, grid: Any) -> None:
    """Full-size terminal lightbox for a rendered Silex 2x2 Quadrant image grid."""
    curses.curs_set(0)
    while True:
        dim_s = f" ({grid.src_width}×{grid.src_height})" if getattr(grid, "src_width", 0) else ""
        win, my, mx = _make_modal(
            stdscr,
            0.88,
            0.90,
            f"🖼 {title}{dim_s}",
            tr("pop.img.footer"),
            border_pair=P_CYAN,
        )
        mh, mw = win.getmaxyx()
        rows = list(getattr(grid, "span_rows", []) or [])
        vis_h = max(2, mh - 4)
        vis_w = max(8, mw - 4)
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
                continue
            return


def run_artifact_modal(
    stdscr: curses.window,
    filename: str,
    content: str,
    *,
    request_feedback: bool = False,
    image_renderer: ImageRenderer | None = None,
) -> str | None:
    """Scrollable rich-Markdown Artifact viewer with mouse wheel, inline images & Proceed button."""
    curses.curs_set(0)
    scroll = 0
    while True:
        footer = tr("pop.art.footer_fb") if request_feedback else tr("pop.art.footer")
        win, my, mx = _make_modal(stdscr, 0.84, 0.88, f"📄 {filename}", footer, border_pair=P_CYAN)
        mh, mw = win.getmaxyx()
        rich_lines = render_markdown_document(content, max(16, mw - 5), image_renderer=image_renderer)
        vis_h = max(4, mh - (6 if request_feedback else 4))
        max_scroll = max(0, len(rich_lines) - vis_h)
        scroll = max(0, min(scroll, max_scroll))
        for i in range(vis_h):
            if scroll + i >= len(rich_lines):
                break
            _, plain, spans = rich_lines[scroll + i]
            if spans:
                _draw_modal_spans(win, 2 + i, 2, mw - 4, spans)
            else:
                _safe_addstr(win, 2 + i, 2, plain, curses.color_pair(P_NORMAL))
        btn_y = mh - 3
        btn_zones: list[tuple[int, int, str]] = []
        if request_feedback:
            bx = 2
            for bid, blbl, bpair in [("proceed", tr("pop.art.proceed"), P_BTN_ALLOW), ("changes", tr("pop.art.changes"), P_BTN_WARN)]:
                bw = display_width(blbl)
                _safe_addstr(win, btn_y, bx, blbl, curses.color_pair(bpair) | curses.A_BOLD)
                btn_zones.append((bx, bx + bw - 1, bid))
                bx += bw + 2
        win.refresh()
        ev, val = read_term_event(win)
        if ev == "NONE":
            continue
        if ev == "ESC":
            return None
        if ev == "MOUSE":
            cx, cy, mkind = val
            if mkind == "wheel_up":
                scroll = max(0, scroll - 3)
            elif mkind == "wheel_down":
                scroll = min(max_scroll, scroll + 3)
            elif mkind == "left":
                rel_y, rel_x = cy - my, cx - mx
                if _is_close_click(rel_y, rel_x, mh, mw):
                    return None
                if request_feedback and rel_y == btn_y:
                    for x1, x2, bid in btn_zones:
                        if x1 <= rel_x <= x2:
                            return bid
            continue
        key = val if ev == "KEY" else None
        if key == curses.KEY_RESIZE:
            curses.update_lines_cols()
            continue
        if key in ("\x1b", 27, "q", "\x03"):
            return None
        if request_feedback and key in ("p", "P"):
            return "proceed"
        if request_feedback and key in ("c", "C"):
            return "changes"
        if key in (curses.KEY_UP, "k"):
            scroll = max(0, scroll - 1)
        elif key in (curses.KEY_DOWN, "j"):
            scroll = min(max_scroll, scroll + 1)
        elif key == curses.KEY_PPAGE:
            scroll = max(0, scroll - vis_h)
        elif key == curses.KEY_NPAGE:
            scroll = min(max_scroll, scroll + vis_h)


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
