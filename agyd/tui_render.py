"""Screen layout and Curses viewport rendering for AgydTUI."""

from __future__ import annotations

import curses
import time
from typing import Any

from . import __version__
from .formatters import display_width, render_chat_lines, truncate_width
from .tui_popups import _safe_addstr


def init_colors() -> None:
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(1, curses.COLOR_WHITE, -1)
    curses.init_pair(2, curses.COLOR_CYAN, -1)      # accent / headers
    curses.init_pair(3, curses.COLOR_GREEN, -1)     # running / additions
    curses.init_pair(4, curses.COLOR_WHITE, -1)     # muted (with A_DIM)
    curses.init_pair(5, curses.COLOR_RED, -1)       # error / deletions / warn
    curses.init_pair(6, curses.COLOR_YELLOW, -1)    # approval / code / highlights


def render_tui(stdscr: curses.window, app: Any) -> None:
    stdscr.erase()
    h, w = stdscr.getmaxyx()
    if h < 10 or w < 44:
        _safe_addstr(stdscr, 0, 0, "终端窗口过小，请拉大尺寸 (≥44x10)")
        stdscr.refresh()
        return

    # 1) Top status bar
    conn_dot = "●" if app.bridge.get("can_send") else "○"
    title = str(app.detail.get("title") or "未选择对话")
    status_txt = (
        f" ⚠ {len(app.pending_approvals)} 待确认(Ctrl-Y)"
        if app.pending_approvals
        else (f" ⚡ {app.active_tool or '运行中…'}" if app.is_running else "")
    )
    top_left = f" agyd v{__version__} │ {conn_dot} {app.client.config.base_url} │ {title}{status_txt}"
    top_right = "Tab切栏 ^N新建 ^D Diff ^A文档 ^O模型 ^Y审批 ^Q退 "
    _safe_addstr(stdscr, 0, 0, " " * w, curses.A_REVERSE)
    _safe_addstr(
        stdscr,
        0,
        0,
        truncate_width(top_left, max(12, w - display_width(top_right) - 1)),
        curses.A_REVERSE | curses.A_BOLD,
    )
    if w > display_width(top_right) + 20:
        _safe_addstr(stdscr, 0, w - display_width(top_right), top_right, curses.A_REVERSE)

    sidebar_w = 28 if (app.show_sidebar and w >= 88) else 0
    chat_x = sidebar_w + (1 if sidebar_w else 0)
    chat_w = w - chat_x
    has_approval = bool(app.pending_approvals)
    dock_h = 4 + (2 if has_approval else 0)
    body_top = 1
    body_bot = h - dock_h

    # 2) Left sidebar
    if sidebar_w:
        s_hdr = " 会话列表 [↑↓/Enter/n/p/x] " if app.focus == "sidebar" else " 会话列表 (Tab 聚焦) "
        _safe_addstr(stdscr, body_top, 0, truncate_width(s_hdr, sidebar_w), curses.color_pair(2) | curses.A_BOLD)
        for ry in range(body_top, body_bot):
            _safe_addstr(stdscr, ry, sidebar_w, "│", curses.color_pair(4) | curses.A_DIM)
        vis_rows = max(1, body_bot - body_top - 1)
        start_i = max(0, app.sidebar_idx - vis_rows + 1)
        for idx_row in range(vis_rows):
            ci = start_i + idx_row
            if ci >= len(app.conversations):
                break
            conv = app.conversations[ci]
            prefix = (
                "!"
                if (conv.get("pending_approval_count") or 0) > 0
                else ("●" if conv.get("is_running") else ("★" if conv.get("pinned") else " "))
            )
            label = f"{prefix} {conv.get('title') or conv.get('id', '')[:8]}"
            is_cur = conv.get("id") == app.active_id
            is_sel = ci == app.sidebar_idx and app.focus == "sidebar"
            attr = curses.A_NORMAL
            if is_sel:
                attr = curses.color_pair(2) | curses.A_REVERSE | curses.A_BOLD
            elif is_cur:
                attr = curses.color_pair(2) | curses.A_BOLD
            elif prefix == "!":
                attr = curses.color_pair(6) | curses.A_BOLD
            elif prefix == "●":
                attr = curses.color_pair(3)
            _safe_addstr(stdscr, body_top + 1 + idx_row, 0, truncate_width(label, sidebar_w - 1), attr)

    # 3) Live Steps Strip
    chat_top = body_top
    if app.steps:
        done_n = sum(1 for s in app.steps if s.get("status") == "done")
        cur_s = next((s.get("title") for s in app.steps if s.get("status") == "in_progress"), "")
        bar = f" ☑ 清单 {done_n}/{len(app.steps)}" + (f" · {cur_s}" if cur_s else " · 全部完成")
        _safe_addstr(stdscr, chat_top, chat_x, truncate_width(bar, chat_w - 1), curses.color_pair(3) | curses.A_BOLD)
        chat_top += 1

    # 4) Chat viewport
    lines = render_chat_lines(app.messages, chat_w, show_thoughts=app.show_thoughts)
    if app.is_running:
        lines.append(("running", f"  ◌ AGY 正在{('调用 ' + app.active_tool) if app.active_tool else '思考'}…"))
    if not lines:
        lines = [("muted", "  暂无消息，直接在下方输入指令或按 Ctrl-N 新建桌面对话。")]

    vis_h = max(1, body_bot - chat_top)
    max_scroll = max(0, len(lines) - vis_h)
    if app.pin_bottom:
        app.chat_scroll = max_scroll
    else:
        app.chat_scroll = max(0, min(app.chat_scroll, max_scroll))

    tag_attrs = {
        "user_hdr": curses.color_pair(2) | curses.A_BOLD,
        "user_body": curses.A_BOLD,
        "agy_hdr": curses.color_pair(3) | curses.A_BOLD,
        "heading": curses.color_pair(2) | curses.A_BOLD,
        "code_bar": curses.color_pair(6) | curses.A_DIM,
        "code": curses.color_pair(6),
        "accent": curses.color_pair(2),
        "warn": curses.color_pair(6) | curses.A_BOLD,
        "error": curses.color_pair(5) | curses.A_BOLD,
        "running": curses.color_pair(3),
        "muted": curses.color_pair(4) | curses.A_DIM,
        "body": curses.A_NORMAL,
    }
    for i in range(vis_h):
        li = app.chat_scroll + i
        if li >= len(lines):
            break
        tag, txt = lines[li]
        _safe_addstr(stdscr, chat_top + i, chat_x, txt, tag_attrs.get(tag, curses.A_NORMAL))

    # 5) Approval Dock + Input Box
    dock_y = body_bot
    if has_approval:
        apr = app.pending_approvals[0]
        banner = f" ⚠ 待确认 [{apr.get('tool_name')}] {apr.get('summary', '')}  — 按 Ctrl-Y 允许/拒绝 "
        _safe_addstr(stdscr, dock_y, 0, " " * w, curses.color_pair(6) | curses.A_REVERSE)
        _safe_addstr(
            stdscr,
            dock_y,
            0,
            truncate_width(banner, w - 1),
            curses.color_pair(6) | curses.A_REVERSE | curses.A_BOLD,
        )
        dock_y += 2

    border_attr = curses.color_pair(2) if app.focus == "input" else curses.color_pair(4) | curses.A_DIM
    _safe_addstr(stdscr, dock_y, 0, "─" * w, border_attr)
    model_tag = app.selected_model or str(app.detail.get("model_short") or "默认模型")
    prompt_prefix = f"[{model_tag}] › "
    raw_input = "".join(app.input_buf)
    avail_w = max(8, w - display_width(prompt_prefix) - 2)
    vis_in = raw_input
    while display_width(vis_in) > avail_w and len(vis_in) > 1:
        vis_in = vis_in[1:]
    _safe_addstr(stdscr, dock_y + 1, 0, prompt_prefix, curses.color_pair(2) | curses.A_BOLD)
    _safe_addstr(stdscr, dock_y + 1, display_width(prompt_prefix), vis_in, curses.A_NORMAL)

    now = time.monotonic()
    has_toast = bool(app.toast and now < app.toast_until)
    bottom_msg = (
        app.toast
        if has_toast
        else "输入文字回车发送 · 输入 / 查看快捷命令 · PgUp/PgDn 翻页 · 实时同步 mm4 桌面与手机 Larum"
    )
    _safe_addstr(
        stdscr,
        h - 1,
        0,
        truncate_width(" " + bottom_msg, w - 1),
        curses.color_pair(6) if has_toast else curses.color_pair(4) | curses.A_DIM,
    )

    if app.focus == "input":
        curses.curs_set(1)
        try:
            stdscr.move(dock_y + 1, min(w - 1, display_width(prompt_prefix) + display_width(vis_in)))
        except curses.error:
            pass
    else:
        curses.curs_set(0)
    stdscr.refresh()
