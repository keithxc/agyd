"""Neovim-styled Curses layout, TokyoNight Lualine statusline, Desktop project tree & mouse hit-zones."""

from __future__ import annotations

import curses
import sys
import time
from datetime import datetime, timezone
from typing import Any

from . import __version__
from .formatters import display_width, format_relative_age, render_chat_rows, truncate_width
from .i18n import tr
from .term_gfx import DEC_SYNC_BEGIN, DEC_SYNC_END
from .theme import (
    P_ACCENT,
    P_ACTIVE_ROW,
    P_AMBER,
    P_BORDER,
    P_BORDER_FOCUS,
    P_BTN_ALLOW,
    P_BTN_ALWAYS,
    P_BTN_DENY,
    P_BTN_WARN,
    P_CODE,
    P_CYAN,
    P_FOLDER,
    P_GREEN,
    P_MODE_APPROVAL,
    P_MODE_INSERT,
    P_MODE_RUNNING,
    P_MODE_SIDEBAR,
    P_MUTED,
    P_NORMAL,
    P_PURPLE,
    P_RED,
    P_SEL_ROW,
    P_STATUS_MID,
    P_STATUS_SUB,
    resolve_span_attr,
)
from .tui_popups import _safe_addstr


def draw_spans(
    win: curses.window,
    y: int,
    x: int,
    max_w: int,
    spans: list[tuple[str, str]],
) -> list[tuple[int, int, str]]:
    """Render styled `(style_key, text)` spans horizontally across a curses row with clipping."""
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


def _add_hit(app: Any, y: int, x1: int, x2: int, action: str, payload: Any = None) -> None:
    app.hit_zones.append((y, x1, x2, action, payload))


def render_tui(stdscr: curses.window, app: Any) -> None:
    if getattr(app, "_gfx_force_clearok", False):
        app._gfx_force_clearok = False
        try:
            stdscr.clearok(True)
        except Exception:
            pass
    stdscr.erase()
    app.hit_zones = []
    h, w = stdscr.getmaxyx()
    if h < 12 or w < 52:
        _safe_addstr(stdscr, 0, 0, tr("ui.too_small"))
        stdscr.refresh()
        if hasattr(app, "_sync_native_graphics"):
            app._sync_native_graphics(stdscr, [])
        return

    # ── 1) Top Bar (Neovim bufferline/tabline style with clickable action pills) ──
    conn_dot = "●" if app.bridge.get("can_send") else "○"
    conn_attr = curses.color_pair(P_GREEN if app.bridge.get("can_send") else P_RED) | curses.A_BOLD
    title = str(app.detail.get("title") or tr("ui.no_conv"))
    ws_lbl = str(app.detail.get("workspace_label") or "")
    ws_part = f" ◈ {ws_lbl} │" if ws_lbl else ""

    _safe_addstr(stdscr, 0, 0, " " * w, curses.color_pair(P_STATUS_MID))
    _safe_addstr(stdscr, 0, 1, conn_dot, conn_attr)

    if app.select_mode:
        perm_lbl, perm_pair = tr("ui.pill.select"), P_AMBER
        all_pills = [
            (perm_lbl, "toggle_select_mode", perm_pair),
            (tr("ui.pill.copy"), "copy_menu", P_GREEN),
        ]
    else:
        if app.approval_intercept:
            perm_lbl, perm_pair = tr("ui.pill.approve"), P_AMBER
        else:
            perm_lbl, perm_pair = f"{app.desktop_preset_short or 'Turbo'}▾", P_GREEN
        thought_lbl = tr("ui.pill.view_on") if app.show_thoughts else tr("ui.pill.view")
        # Pure ASCII/CJK labels with exact cell width — zero emoji width drift across Windows Terminal/WSL/macOS!
        all_pills = []
        if getattr(app, "unread_done_ids", None):
            all_pills.append((tr("ui.pill.done", count=len(app.unread_done_ids)), "jump_next_done", P_CYAN))
        all_pills.extend([
            (perm_lbl, "perm_menu", perm_pair),
            (tr("ui.pill.copy"), "copy_menu", P_GREEN),
            (tr("ui.pill.add_proj"), "add_project", P_FOLDER),
            (tr("ui.pill.new_conv"), "new_conv", P_CYAN),
            ("Diff▾", "diff", P_ACCENT),
            (tr("ui.pill.docs"), "artifacts", P_ACCENT),
            (tr("ui.pill.model"), "model", P_ACCENT),
            (thought_lbl, "view_menu", P_PURPLE if app.show_thoughts else P_MUTED),
            (tr("ui.pill.theme"), "theme", P_PURPLE),
            (tr("ui.pill.menu"), "quick_menu", P_CYAN),
        ])
    visible_pills: list[tuple[str, str, int]] = []
    pills_w = 1
    max_pills_budget = max(0, w - 22)
    for pill_item in all_pills:
        pw = display_width(f"[{pill_item[0]}] ")
        if pills_w + pw <= max_pills_budget:
            visible_pills.append(pill_item)
            pills_w += pw

    left_max = max(12, w - pills_w - 4)
    left_txt = truncate_width(f"{ws_part} {title}", left_max)
    _safe_addstr(stdscr, 0, 3, left_txt, curses.color_pair(P_STATUS_MID) | curses.A_BOLD)

    if visible_pills:
        px = w - pills_w
        for lbl, act, pair in visible_pills:
            pill = f"[{lbl}]"
            pw = display_width(pill)
            _safe_addstr(stdscr, 0, px, pill, curses.color_pair(pair) | curses.A_BOLD)
            _add_hit(app, 0, px, px + pw - 1, act, None)
            px += pw + 1

    # ── Compute dynamic bottom docks height ──
    has_approval = bool(app.pending_approvals)
    has_queue = bool(app.queued_messages)
    has_ask = bool(app.active_question and not app.active_question.get("answered") and app.active_question.get("questions"))
    has_plan_fb = bool(app.pending_feedback_artifact)
    has_hint_strip = (not has_approval) and (has_ask or has_plan_fb)

    input_vis_rows = max(1, min(5, len(app.input_buf.lines)))
    # Bottom layout: Lualine (1) + Input lines (input_vis_rows) + Input header divider (1)
    # + Queue strip (1 if has_queue) + Approval card (3 if has_approval) + Hint strip (1 if has_hint_strip)
    dock_h = (
        1
        + input_vis_rows
        + 1
        + (1 if has_queue else 0)
        + (3 if has_approval else 0)
        + (1 if has_hint_strip else 0)
    )
    body_top = 1
    body_bot = max(body_top + 3, h - dock_h)

    # Hide left sidebar automatically during Select Mode so mouse drag-selection stays 100% clean!
    effective_sidebar = app.show_sidebar and not app.select_mode
    sidebar_w = (
        36
        if (effective_sidebar and w >= 116)
        else (32 if (effective_sidebar and w >= 88) else (26 if (effective_sidebar and w >= 70) else 0))
    )
    chat_x = sidebar_w + (1 if sidebar_w else 0)
    chat_w = max(20, w - chat_x)
    app.layout_info = {
        "sidebar_w": sidebar_w,
        "chat_x": chat_x,
        "body_top": body_top,
        "body_bot": body_bot,
    }

    # ── 2) Left Sidebar (Snacks Explorer / Antigravity Desktop Folder-Grouped Tree) ──
    if sidebar_w:
        sep_pair = P_BORDER_FOCUS if app.focus == "sidebar" else P_BORDER
        for ry in range(body_top, body_bot):
            _safe_addstr(stdscr, ry, sidebar_w, "│", curses.color_pair(sep_pair))

        # Sidebar header with clickable [+Proj], [Arc], [↻]
        hdr_title = tr("ui.side.title")
        btn_add = tr("ui.side.add")
        btn_arc = tr("ui.side.arc_on") if app.include_archived else tr("ui.side.arc_off")
        btn_ref = "[↻]"
        right_btns_w = display_width(btn_add) + display_width(btn_arc) + display_width(btn_ref) + 3
        _safe_addstr(
            stdscr,
            body_top,
            0,
            truncate_width(hdr_title, max(5, sidebar_w - right_btns_w - 1)),
            curses.color_pair(P_FOLDER if app.focus == "sidebar" else P_CYAN) | curses.A_BOLD,
        )
        bx_ref = sidebar_w - display_width(btn_ref) - 1
        bx_arc = bx_ref - display_width(btn_arc) - 1
        bx_add = bx_arc - display_width(btn_add) - 1
        if bx_add > 4:
            _safe_addstr(stdscr, body_top, bx_add, btn_add, curses.color_pair(P_GREEN) | curses.A_BOLD)
            _add_hit(app, body_top, bx_add, bx_add + display_width(btn_add) - 1, "add_project", None)
        if bx_arc > 4:
            _safe_addstr(
                stdscr,
                body_top,
                bx_arc,
                btn_arc,
                curses.color_pair(P_AMBER if app.include_archived else P_MUTED) | (curses.A_BOLD if app.include_archived else 0),
            )
            _add_hit(app, body_top, bx_arc, bx_arc + display_width(btn_arc) - 1, "toggle_archived", None)
        if bx_ref > 4:
            _safe_addstr(stdscr, body_top, bx_ref, btn_ref, curses.color_pair(P_MUTED))
            _add_hit(app, body_top, bx_ref, bx_ref + display_width(btn_ref) - 1, "refresh_list", None)

        tree_top = body_top + 1
        if app.sidebar_filter:
            f_txt = f" / {app.sidebar_filter}"
            _safe_addstr(stdscr, tree_top, 0, truncate_width(f_txt, sidebar_w - 4), curses.color_pair(P_AMBER) | curses.A_BOLD)
            _safe_addstr(stdscr, tree_top, sidebar_w - 3, "[✕]", curses.color_pair(P_RED))
            _add_hit(app, tree_top, sidebar_w - 3, sidebar_w - 1, "clear_filter", None)
            tree_top += 1

        vis_rows = max(1, body_bot - tree_top)
        app.layout_info["sidebar_vis_rows"] = vis_rows
        total_rows = len(app.sidebar_rows)
        if total_rows:
            app.sidebar_idx = max(0, min(app.sidebar_idx, total_rows - 1))
            if app.sidebar_idx < app.sidebar_scroll:
                app.sidebar_scroll = app.sidebar_idx
            elif app.sidebar_idx >= app.sidebar_scroll + vis_rows:
                app.sidebar_scroll = app.sidebar_idx - vis_rows + 1
            app.sidebar_scroll = max(0, min(app.sidebar_scroll, max(0, total_rows - vis_rows)))
        else:
            app.sidebar_idx = 0
            app.sidebar_scroll = 0
            _safe_addstr(stdscr, tree_top + 1, 1, tr("ui.side.empty"), curses.color_pair(P_MUTED))

        now_utc = datetime.now(timezone.utc)
        for idx_row in range(vis_rows):
            ri = app.sidebar_scroll + idx_row
            if ri >= total_rows:
                break
            row_y = tree_top + idx_row
            item = app.sidebar_rows[ri]
            is_sel = (ri == app.sidebar_idx) and (app.focus == "sidebar")

            if item["kind"] == "group":
                arrow = "▸" if item["collapsed"] else "▾"
                icon = item.get("icon") or "◈"
                cnt = int(item.get("count") or 0)
                badge = f"({cnt})" if cnt else ""
                if item.get("pending_count"):
                    badge = f"!{item['pending_count']} {badge}".strip()
                elif item.get("done_count"):
                    badge = f"✓{item['done_count']} {badge}".strip()
                elif item.get("running_count"):
                    badge = f"●{item['running_count']} {badge}".strip()
                can_new = bool(item.get("can_new"))
                new_btn = "[+]" if can_new else ""
                max_lbl = sidebar_w - (display_width(new_btn) + 2 if can_new else 1)
                raw_lbl = f" {arrow} {icon} {item['label']} {badge}".rstrip()
                line_txt = truncate_width(raw_lbl, max_lbl)
                pad_len = max(0, sidebar_w - display_width(line_txt) - (display_width(new_btn) + 1 if can_new else 0))

                if is_sel:
                    attr = curses.color_pair(P_SEL_ROW) | curses.A_BOLD
                elif item.get("pending_count"):
                    attr = curses.color_pair(P_AMBER) | curses.A_BOLD
                elif item.get("done_count"):
                    attr = curses.color_pair(P_CYAN) | curses.A_BOLD
                else:
                    attr = curses.color_pair(P_FOLDER) | curses.A_BOLD
                _safe_addstr(stdscr, row_y, 0, line_txt + (" " * pad_len), attr)
                if can_new:
                    nx = sidebar_w - display_width(new_btn) - 1
                    _safe_addstr(stdscr, row_y, nx, new_btn, curses.color_pair(P_GREEN) | curses.A_BOLD)
                    _add_hit(app, row_y, nx, nx + display_width(new_btn) - 1, "new_conv_in_project", item.get("project_id", ""))
                    _add_hit(app, row_y, 0, nx - 1, "toggle_group", (ri, item["group_id"]))
                else:
                    _add_hit(app, row_y, 0, sidebar_w - 1, "toggle_group", (ri, item["group_id"]))
            else:
                conv = item["conv"]
                cid = str(conv.get("id") or "")
                apr = int(conv.get("pending_approval_count") or 0)
                is_unread_done = cid in getattr(app, "unread_done_ids", set())
                prefix = "!" if apr > 0 else ("●" if conv.get("is_running") else ("✓" if is_unread_done else ("★" if conv.get("pinned") else "·")))
                ws_tag = f"[{conv.get('workspace_label')}] " if (item.get("group_id") == "__pinned__" and conv.get("workspace_label")) else ""
                is_archived = bool(conv.get("archived"))
                done_suffix = tr("ui.side.done_tag") if is_unread_done else (tr("ui.side.arc_tag") if is_archived else "")
                age_txt = format_relative_age(conv.get("updated_at") or "", now=now_utc)
                age_w = display_width(age_txt)
                show_age = bool(age_txt) and (sidebar_w >= 24)
                title_budget = (sidebar_w - 2 - age_w) if show_age else (sidebar_w - 1)
                raw_lbl = f"   {prefix} {ws_tag}{conv.get('title') or cid[:8]}{done_suffix}"
                line_txt = truncate_width(raw_lbl, max(8, title_budget))
                is_cur = cid == app.active_id

                if is_sel:
                    attr = curses.color_pair(P_SEL_ROW) | curses.A_BOLD
                    age_attr = curses.color_pair(P_SEL_ROW)
                elif is_cur:
                    attr = curses.color_pair(P_ACTIVE_ROW) | curses.A_BOLD
                    age_attr = curses.color_pair(P_ACTIVE_ROW)
                elif apr > 0:
                    attr = curses.color_pair(P_AMBER) | curses.A_BOLD
                    age_attr = curses.color_pair(P_MUTED)
                elif is_unread_done:
                    attr = curses.color_pair(P_CYAN) | curses.A_BOLD
                    age_attr = curses.color_pair(P_MUTED)
                elif conv.get("is_running"):
                    attr = curses.color_pair(P_GREEN)
                    age_attr = curses.color_pair(P_MUTED)
                elif is_archived:
                    attr = curses.color_pair(P_MUTED)
                    age_attr = curses.color_pair(P_MUTED)
                else:
                    attr = curses.color_pair(P_NORMAL)
                    age_attr = curses.color_pair(P_MUTED)

                if show_age:
                    left_w = display_width(line_txt)
                    gap_w = max(1, (sidebar_w - 1) - left_w - age_w)
                    _safe_addstr(stdscr, row_y, 0, line_txt + (" " * gap_w), attr)
                    _safe_addstr(stdscr, row_y, left_w + gap_w, age_txt + " ", age_attr)
                else:
                    padded = line_txt + " " * max(0, sidebar_w - display_width(line_txt))
                    _safe_addstr(stdscr, row_y, 0, padded, attr)
                _add_hit(app, row_y, 0, sidebar_w - 1, "select_conv", (ri, cid))

    # ── 3) Interactive Expandable TODO Checklist Widget ──
    chat_top = body_top
    if app.steps:
        done_n = sum(1 for s in app.steps if s.get("status") == "done")
        cur_s = next((s.get("title") for s in app.steps if s.get("status") == "in_progress"), "")
        todo_open = bool(app.show_todo_expanded) and (body_bot - chat_top >= 8)
        if not todo_open:
            bar = f" ▸ ☑ TODO {done_n}/{len(app.steps)}" + (f" · ◌ {cur_s}" if cur_s else tr("ui.todo.all_done"))
            toggle_lbl = tr("ui.todo.expand")
            max_bar = max(10, chat_w - display_width(toggle_lbl) - 2)
            _safe_addstr(stdscr, chat_top, chat_x, truncate_width(bar, max_bar), curses.color_pair(P_GREEN) | curses.A_BOLD)
            tx = max(chat_x + 2, w - display_width(toggle_lbl) - 1)
            _safe_addstr(stdscr, chat_top, tx, toggle_lbl, curses.color_pair(P_MUTED))
            _add_hit(app, chat_top, chat_x, w - 1, "toggle_todo", None)
            chat_top += 1
        else:
            max_items = min(len(app.steps), max(2, min(7, (body_bot - chat_top) // 2 - 2)))
            hdr = tr("ui.todo.card_hdr", done=done_n, total=len(app.steps))
            close_lbl = tr("ui.todo.collapse")
            fill = "─" * max(1, chat_w - display_width(hdr) - display_width(close_lbl) - 1)
            _safe_addstr(stdscr, chat_top, chat_x, hdr + fill + close_lbl, curses.color_pair(P_GREEN) | curses.A_BOLD)
            _add_hit(app, chat_top, chat_x, w - 1, "toggle_todo", None)
            chat_top += 1
            for s in app.steps[:max_items]:
                st = str(s.get("status") or "pending")
                stitle = str(s.get("title") or "")
                if st == "done":
                    icon, pair, suffix = "✓", P_GREEN, ""
                    txt_attr = curses.color_pair(P_MUTED)
                elif st == "in_progress":
                    icon, pair, suffix = "◌", P_CYAN, tr("ui.todo.st_running")
                    txt_attr = curses.color_pair(P_CYAN) | curses.A_BOLD
                elif st == "failed":
                    icon, pair, suffix = "✖", P_RED, tr("ui.todo.st_failed")
                    txt_attr = curses.color_pair(P_RED) | curses.A_BOLD
                elif st == "skipped":
                    icon, pair, suffix = "⊘", P_MUTED, tr("ui.todo.st_skipped")
                    txt_attr = curses.color_pair(P_MUTED)
                else:
                    icon, pair, suffix = "○", P_MUTED, ""
                    txt_attr = curses.color_pair(P_NORMAL)
                _safe_addstr(stdscr, chat_top, chat_x, " │ ", curses.color_pair(P_BORDER_FOCUS))
                _safe_addstr(stdscr, chat_top, chat_x + 3, f"{icon} ", curses.color_pair(pair) | curses.A_BOLD)
                _safe_addstr(stdscr, chat_top, chat_x + 5, truncate_width(stitle + suffix, max(8, chat_w - 8)), txt_attr)
                _safe_addstr(stdscr, chat_top, w - 2, "│", curses.color_pair(P_BORDER_FOCUS))
                chat_top += 1
            if len(app.steps) > max_items:
                more_s = tr("ui.todo.more", count=len(app.steps) - max_items)
                _safe_addstr(stdscr, chat_top, chat_x, truncate_width(more_s, chat_w - 2), curses.color_pair(P_MUTED))
                _safe_addstr(stdscr, chat_top, w - 2, "│", curses.color_pair(P_BORDER_FOCUS))
                chat_top += 1
            _safe_addstr(stdscr, chat_top, chat_x, " ╰" + "─" * max(2, chat_w - 4) + "╯", curses.color_pair(P_BORDER_FOCUS))
            chat_top += 1

    # ── 4) Chat Viewport (cached Markdown layout so scrolling & 90ms idle ticks cost <0.3ms) ──
    gfx_caps = getattr(app, "gfx_caps", None)
    msg_sig = (
        len(app.messages),
        tuple(
            (
                m.get("step_index"),
                m.get("role"),
                len(str(m.get("text") or "")),
                m.get("time_label"),
                bool((m.get("ask_questions") or {}).get("answered")) if isinstance(m.get("ask_questions"), dict) else None,
                int(m.get("tool_count") or 0),
                len(m.get("artifacts") or ()),
            )
            for m in app.messages
        ),
    )
    chat_cache_key = (
        app.active_id,
        chat_w,
        bool(app.show_thoughts),
        tuple(sorted(app.expanded_thoughts)),
        bool(app.select_mode),
        gfx_caps.protocol if gfx_caps else "quad",
        gfx_caps.cell_w_px if gfx_caps else 9,
        gfx_caps.cell_h_px if gfx_caps else 18,
        int(getattr(app, "_img_version", 0)),
        bool(app.has_more),
        msg_sig,
    )
    cached_chat = getattr(app, "_chat_layout_cache", None)
    if cached_chat is not None and cached_chat[0] == chat_cache_key:
        lines = list(cached_chat[1])
        app.copy_targets = dict(cached_chat[2])
    else:
        app.copy_targets = {}
        app._frame_img_seq = 0
        base_lines: list[tuple[str, str, list[tuple[str, str]]]] = []
        if app.has_more and not app.select_mode:
            base_lines.append(("load_more", tr("ui.chat.load_more"), []))
        base_lines.extend(
            render_chat_rows(
                app.messages,
                chat_w,
                show_thoughts=app.show_thoughts,
                expanded_thoughts=app.expanded_thoughts,
                copy_targets=None if app.select_mode else app.copy_targets,
                image_renderer=getattr(app, "render_inline_image", None),
            )
        )
        app._chat_layout_cache = (chat_cache_key, base_lines, dict(app.copy_targets))
        lines = list(base_lines)
    now = time.monotonic()
    comp = getattr(app, "completed_info", None)
    has_completed_cur = bool(comp and comp.get("conv_id") == app.active_id and not app.is_running)
    if app.is_running:
        run_sec = max(0.0, now - float(getattr(app, "run_started_at", 0.0) or now)) if getattr(app, "run_started_at", 0.0) > 0 else 0.0
        dur_s = f" ({int(run_sec)}s)" if run_sec >= 1.0 else ""
        run_txt = tr("ui.chat.calling", tool=app.active_tool, dur=dur_s) if app.active_tool else tr("ui.chat.thinking", dur=dur_s)
        lines.append(("running", run_txt, []))
    elif has_completed_cur:
        dur_s = str(comp.get("elapsed_str") or "")
        clk_s = str(comp.get("clock") or "")
        meta_parts = [p for p in (tr("ui.chat.elapsed", dur=dur_s) if dur_s else "", clk_s) if p]
        meta_txt = f" ({' · '.join(meta_parts)})" if meta_parts else ""
        if comp.get("is_error"):
            lines.append(("done_err", tr("ui.chat.banner_err", meta=meta_txt), []))
        else:
            lines.append(("done_ok", tr("ui.chat.banner_ok", meta=meta_txt), []))
    if not lines:
        if app.detail.get("_loading"):
            lines = [("muted", tr("ui.chat.loading"), [])]
        else:
            lines = [("muted", tr("ui.chat.empty"), [])]

    vis_h = max(1, body_bot - chat_top)
    prev_prepend_rows = int(getattr(app, "_pending_prepend_prev_rows", 0) or 0)
    if prev_prepend_rows > 0:
        app._pending_prepend_prev_rows = 0
        if not app.pin_bottom and len(lines) > prev_prepend_rows:
            app.chat_scroll += len(lines) - prev_prepend_rows
    app._last_chat_row_count = len(lines)
    max_scroll = max(0, len(lines) - vis_h)
    app.chat_max_scroll = max_scroll
    if app.pin_bottom:
        app.chat_scroll = max_scroll
    else:
        app.chat_scroll = max(0, min(app.chat_scroll, max_scroll))

    tag_attrs = {
        "user_hdr": curses.color_pair(P_ACCENT) | curses.A_BOLD,
        "user_body": curses.color_pair(P_NORMAL) | curses.A_BOLD,
        "agy_hdr": curses.color_pair(P_GREEN) | curses.A_BOLD,
        "heading": curses.color_pair(P_CYAN) | curses.A_BOLD,
        "code_bar": curses.color_pair(P_BORDER_FOCUS),
        "code": curses.color_pair(P_CODE),
        "accent": curses.color_pair(P_CYAN),
        "artifact": curses.color_pair(P_PURPLE) | curses.A_BOLD,
        "ask_card": curses.color_pair(P_AMBER) | curses.A_BOLD,
        "load_more": curses.color_pair(P_ACCENT) | curses.A_BOLD,
        "warn": curses.color_pair(P_AMBER) | curses.A_BOLD,
        "error": curses.color_pair(P_RED) | curses.A_BOLD,
        "running": curses.color_pair(P_GREEN) | curses.A_BOLD,
        "done_ok": curses.color_pair(P_GREEN) | curses.A_BOLD,
        "done_err": curses.color_pair(P_RED) | curses.A_BOLD,
        "thought_body": curses.color_pair(P_MUTED),
        "muted": curses.color_pair(P_MUTED),
        "body": curses.color_pair(P_NORMAL),
    }
    visible_img_slots: dict[str, dict[str, Any]] = {}
    for i in range(vis_h):
        li = app.chat_scroll + i
        if li >= len(lines):
            break
        tag, txt, spans = lines[li]
        ry = chat_top + i
        if tag.startswith("thought_toggle:"):
            mkey = tag.split(":", 1)[1]
            attr = curses.color_pair(P_PURPLE) | curses.A_BOLD
            _safe_addstr(stdscr, ry, chat_x, txt, attr)
            _add_hit(app, ry, chat_x, w - 1, "toggle_thought_item", mkey)
        elif tag.startswith(("copy_agy:", "copy_user:", "copy_code:")):
            kind_p, ckey = tag.split(":", 1)
            if spans:
                draw_spans(stdscr, ry, chat_x, chat_w, spans)
            else:
                base_tag = "agy_hdr" if kind_p == "copy_agy" else ("user_hdr" if kind_p == "copy_user" else "code_bar")
                _safe_addstr(stdscr, ry, chat_x, txt, tag_attrs.get(base_tag, curses.color_pair(P_NORMAL)))
            _add_hit(app, ry, chat_x, w - 1, "copy_target", ckey)
        elif tag.startswith("img_slot:"):
            # img_slot:<slot_id>:<sub_row>:<total_rows>:<cols>:<raw_target>
            parts = tag.split(":", 5)
            if spans:
                draw_spans(stdscr, ry, chat_x, chat_w, spans)
            else:
                _safe_addstr(stdscr, ry, chat_x, txt, curses.color_pair(P_NORMAL))
            if len(parts) == 6:
                slot_id, sub_s, tot_s, cols_s, raw_img = parts[1], parts[2], parts[3], parts[4], parts[5]
                try:
                    sub_row = int(sub_s)
                    tot_rows = max(1, int(tot_s))
                    slot_cols = max(1, int(cols_s))
                except ValueError:
                    sub_row, tot_rows, slot_cols = 0, 1, 1
                bar_idx = txt.find("│ ")
                prefix_cols = display_width(txt[: bar_idx + 2]) if bar_idx >= 0 else 2
                abs_col = chat_x + prefix_cols
                draw_cols = min(slot_cols, max(1, w - abs_col))
                rec = visible_img_slots.get(slot_id)
                if rec is None:
                    visible_img_slots[slot_id] = {
                        "slot_id": slot_id,
                        "target": raw_img,
                        "row": ry,
                        "col": abs_col,
                        "cols": draw_cols,
                        "clip_top": sub_row,
                        "vis_rows": 1,
                        "total_rows": tot_rows,
                    }
                else:
                    rec["vis_rows"] += 1
                _add_hit(app, ry, chat_x, w - 1, "img_preview", raw_img)
        elif tag.startswith("img_preview:"):
            raw_img = tag.split(":", 1)[1]
            if spans:
                draw_spans(stdscr, ry, chat_x, chat_w, spans)
            else:
                _safe_addstr(stdscr, ry, chat_x, txt, curses.color_pair(P_CYAN))
            _add_hit(app, ry, chat_x, w - 1, "img_preview", raw_img)
        else:
            md_hits: list[tuple[int, int, str]] = []
            if spans:
                md_hits = draw_spans(stdscr, ry, chat_x, chat_w, spans)
            else:
                base_attr = tag_attrs["artifact"] if tag.startswith("artifact:") else tag_attrs.get(tag, curses.color_pair(P_NORMAL))
                _safe_addstr(stdscr, ry, chat_x, txt, base_attr)
            if tag == "load_more":
                _add_hit(app, ry, chat_x, w - 1, "load_older", None)
            elif tag.startswith("artifact:"):
                _add_hit(app, ry, chat_x, w - 1, "open_md", tag.split(":", 1)[1])
            elif tag == "artifact":
                _add_hit(app, ry, chat_x, w - 1, "artifacts", None)
            elif tag == "ask_card":
                _add_hit(app, ry, chat_x, w - 1, "open_question", None)
            elif md_hits:
                if len(md_hits) == 1:
                    _add_hit(app, ry, chat_x, w - 1, "open_md", md_hits[0][2])
                else:
                    for hx1, hx2, md_url in md_hits:
                        _add_hit(app, ry, hx1, hx2, "open_md", md_url)

    # ── 5) Interactive Docks (Approval Card / Plan-Question Hint / Running Queue Strip) ──
    dock_y = body_bot

    if has_approval:
        apr = app.pending_approvals[0]
        total_aprs = len(app.pending_approvals)
        q_lbl = f" 1/{total_aprs}" if total_aprs > 1 else ""
        exp = apr.get("expires_in_sec")
        exp_lbl = tr("ui.apr.rem", sec=exp) if exp else ""
        hdr = tr("ui.apr.hdr", q=q_lbl, tool=apr.get("tool_name", "tool"), exp=exp_lbl)
        _safe_addstr(
            stdscr,
            dock_y,
            0,
            hdr + "─" * max(1, w - display_width(hdr) - 1) + "╮",
            curses.color_pair(P_AMBER) | curses.A_BOLD,
        )
        preview = str(apr.get("command_preview") or apr.get("file_path") or apr.get("summary") or "")
        body_ln = f"│ {apr.get('summary', '')}" + (f"  —  {preview}" if preview and preview != apr.get("summary") else "")
        _safe_addstr(stdscr, dock_y + 1, 0, truncate_width(body_ln, w - 2), curses.color_pair(P_CYAN))
        _safe_addstr(stdscr, dock_y + 1, w - 1, "│", curses.color_pair(P_AMBER))

        _safe_addstr(stdscr, dock_y + 2, 0, "╰─ ", curses.color_pair(P_AMBER))
        bx = 3
        apr_btns = [
            (tr("ui.apr.btn_allow"), "apr_allow", P_BTN_ALLOW),
            (tr("ui.apr.btn_always"), "apr_always", P_BTN_ALWAYS),
            (tr("ui.apr.btn_deny"), "apr_deny", P_BTN_DENY),
            (tr("ui.apr.btn_reason"), "apr_reason", P_BTN_WARN),
            (tr("ui.apr.btn_detail"), "apr_modal", P_STATUS_SUB),
        ]
        for blbl, bact, bpair in apr_btns:
            bw = display_width(blbl)
            if bx + bw < w - 2:
                _safe_addstr(stdscr, dock_y + 2, bx, blbl, curses.color_pair(bpair) | curses.A_BOLD)
                _add_hit(app, dock_y + 2, bx, bx + bw - 1, bact, None)
                bx += bw + 1
        if bx < w - 1:
            _safe_addstr(stdscr, dock_y + 2, bx, "─" * max(0, w - bx - 1) + "╯", curses.color_pair(P_AMBER))
        dock_y += 3

    elif has_hint_strip:
        if has_ask:
            is_live_ask = bool((app.active_question or {}).get("interactive")) and not bool(
                (app.active_question or {}).get("desktop_blocking")
            )
            txt = tr("ui.hint.ask") if is_live_ask else tr("ui.hint.ask_desktop")
            btn = tr("ui.hint.ask_btn") if is_live_ask else tr("ui.hint.ask_view_btn")
            _safe_addstr(stdscr, dock_y, 0, txt, curses.color_pair(P_AMBER) | curses.A_BOLD)
            bx = display_width(txt)
            _safe_addstr(stdscr, dock_y, bx, btn, curses.color_pair(P_BTN_WARN) | curses.A_BOLD)
            _add_hit(app, dock_y, bx, bx + display_width(btn) - 1, "open_question", None)
        else:
            fname = str((app.pending_feedback_artifact or {}).get("filename") or tr("repl.plan_default"))
            txt = tr("ui.hint.plan", fname=fname)
            btn = tr("ui.hint.plan_btn")
            _safe_addstr(stdscr, dock_y, 0, txt, curses.color_pair(P_PURPLE) | curses.A_BOLD)
            bx = display_width(txt)
            _safe_addstr(stdscr, dock_y, bx, btn, curses.color_pair(P_BTN_ALWAYS) | curses.A_BOLD)
            _add_hit(app, dock_y, bx, bx + display_width(btn) - 1, "artifacts", None)
        dock_y += 1

    if has_queue:
        q_first = app.queued_messages[0].replace("\n", " ↵ ")
        q_btns = [
            (tr("ui.queue.send_now"), "queue_send_now", P_BTN_WARN),
            (tr("ui.queue.edit"), "queue_edit", P_STATUS_SUB),
            (tr("ui.queue.cancel"), "queue_cancel", P_BTN_DENY),
        ]
        q_btns_w = sum(display_width(b[0]) + 1 for b in q_btns)
        q_prefix = tr("ui.queue.prefix", count=len(app.queued_messages))
        q_prev = truncate_width(q_first, max(8, w - display_width(q_prefix) - q_btns_w - 2))
        _safe_addstr(stdscr, dock_y, 0, q_prefix, curses.color_pair(P_AMBER) | curses.A_BOLD)
        _safe_addstr(stdscr, dock_y, display_width(q_prefix), q_prev, curses.color_pair(P_NORMAL))
        bx = max(display_width(q_prefix) + display_width(q_prev) + 1, w - q_btns_w)
        for blbl, bact, bpair in q_btns:
            bw = display_width(blbl)
            if bx + bw < w:
                _safe_addstr(stdscr, dock_y, bx, blbl, curses.color_pair(bpair) | curses.A_BOLD)
                _add_hit(app, dock_y, bx, bx + bw - 1, bact, None)
                bx += bw + 1
        dock_y += 1

    # ── 6) Multi-line Input Box ──
    border_pair = P_BORDER_FOCUS if app.focus == "input" else P_BORDER
    model_tag = app._format_model_label(app.selected_model) or str(app.detail.get("model_short") or tr("ui.input.default_model"))
    line_cnt = len(app.input_buf.lines)
    ln_tag = f" · Ln {app.input_buf.row + 1}/{line_cnt}" if line_cnt > 1 else ""
    run_hint = tr("ui.input.hint_running") if app.is_running else tr("ui.input.hint_idle")
    send_btn = tr("ui.input.btn_send_now") if app.is_running else tr("ui.input.btn_send")
    send_pair = P_BTN_WARN if app.is_running else P_MODE_INSERT
    send_w = display_width(send_btn)

    _safe_addstr(stdscr, dock_y, 0, "─" * w, curses.color_pair(border_pair))
    model_pill = f"[{model_tag}]"
    _safe_addstr(stdscr, dock_y, 0, "── ", curses.color_pair(border_pair))
    _safe_addstr(stdscr, dock_y, 3, model_pill, curses.color_pair(P_CYAN) | curses.A_BOLD)
    _add_hit(app, dock_y, 3, 3 + display_width(model_pill) - 1, "model", None)
    hint_x = 3 + display_width(model_pill)
    if has_completed_cur:
        dur_s = str(comp.get("elapsed_str") or "")
        done_pill = tr("ui.input.done_err") if comp.get("is_error") else (tr("ui.input.done_ok", dur=dur_s) if dur_s else tr("ui.input.done_ok_short"))
        done_pair = P_BTN_DENY if comp.get("is_error") else P_MODE_RUNNING
        if hint_x + display_width(done_pill) + 2 < w - send_w:
            _safe_addstr(stdscr, dock_y, hint_x + 1, done_pill, curses.color_pair(done_pair) | curses.A_BOLD)
            hint_x += display_width(done_pill) + 1
    rest_hdr = f"{ln_tag}{run_hint} "
    _safe_addstr(
        stdscr,
        dock_y,
        hint_x,
        truncate_width(rest_hdr, max(0, w - hint_x - send_w - 2)),
        curses.color_pair(P_MUTED),
    )
    sb_x = max(1, w - send_w - 1)
    _safe_addstr(stdscr, dock_y, sb_x, send_btn, curses.color_pair(send_pair) | curses.A_BOLD)
    _add_hit(app, dock_y, sb_x, sb_x + send_w - 1, "send_now" if app.is_running else "send_input", None)
    dock_y += 1

    input_top_y = dock_y
    prompt_prefix = " › "
    prefix_w = display_width(prompt_prefix)
    avail_in_w = max(8, w - prefix_w - 2)
    vis_in_lines, cur_vis_row, cur_vis_col, start_row = app.input_buf.visible_slice(avail_in_w, max_rows=input_vis_rows)
    app.input_layout = {"top_y": input_top_y, "rows": input_vis_rows, "prefix_w": prefix_w, "start_row": start_row}

    for r_i in range(input_vis_rows):
        ry = input_top_y + r_i
        pfx = prompt_prefix if (start_row + r_i) == 0 else " · "
        _safe_addstr(stdscr, ry, 0, pfx, curses.color_pair(P_ACCENT if app.focus == "input" else P_MUTED) | curses.A_BOLD)
        txt = vis_in_lines[r_i] if r_i < len(vis_in_lines) else ""
        if not txt and app.input_buf.is_empty and r_i == 0:
            ph = tr("ui.input.placeholder")
            _safe_addstr(stdscr, ry, prefix_w, truncate_width(ph, avail_in_w), curses.color_pair(P_MUTED))
        else:
            _safe_addstr(stdscr, ry, prefix_w, txt, curses.color_pair(P_NORMAL))
        _add_hit(app, ry, 0, w - 1, "focus_input", r_i)

    # ── 7) Lualine-style Global Statusline (row h - 1) ──
    bar_y = h - 1
    _safe_addstr(stdscr, bar_y, 0, " " * (w - 1), curses.color_pair(P_STATUS_MID))
    done_flash = bool(has_completed_cur and now < float(comp.get("banner_until") or 0.0) and app.input_buf.is_empty)
    if app.select_mode:
        mode_lbl, mode_pair = " SELECT ", P_MODE_APPROVAL
    elif has_approval:
        mode_lbl, mode_pair = " APPROVAL ", P_MODE_APPROVAL
    elif app.focus == "sidebar":
        mode_lbl, mode_pair = " SIDEBAR ", P_MODE_SIDEBAR
    elif app.is_running:
        mode_lbl, mode_pair = " RUNNING ", P_MODE_RUNNING
    elif done_flash:
        mode_lbl, mode_pair = (" ✖ ERROR ", P_BTN_DENY) if comp.get("is_error") else (" ✓ DONE ", P_MODE_RUNNING)
    else:
        mode_lbl, mode_pair = " INSERT ", P_MODE_INSERT

    x_pos = 0
    _safe_addstr(stdscr, bar_y, x_pos, mode_lbl, curses.color_pair(mode_pair) | curses.A_BOLD)
    _add_hit(app, bar_y, x_pos, x_pos + display_width(mode_lbl) - 1, "open_palette", None)
    x_pos += display_width(mode_lbl)

    # Section B: workspace & git diff summary (mirrors Neovim lualine git branch/diff — clickable!)
    git_sum = app.detail.get("git_summary") if isinstance(app.detail, dict) else None
    sec_b = ""
    if isinstance(git_sum, dict) and git_sum.get("branch"):
        ins = int(git_sum.get("insertions") or 0)
        dels = int(git_sum.get("deletions") or 0)
        delta_s = f" +{ins} -{dels}" if (ins or dels) else ""
        sec_b = f" ⎇ {git_sum['branch']}{delta_s} "
    elif ws_lbl:
        sec_b = f" ◈ {ws_lbl} "
    if sec_b and x_pos + display_width(sec_b) < w - 24:
        _safe_addstr(stdscr, bar_y, x_pos, sec_b, curses.color_pair(P_STATUS_SUB) | curses.A_BOLD)
        _add_hit(app, bar_y, x_pos, x_pos + display_width(sec_b) - 1, "diff", None)
        x_pos += display_width(sec_b)

    right_pill = f" {app.theme_name} │ v{__version__} "
    right_w = display_width(right_pill)

    has_toast = bool(app.toast and now < app.toast_until)
    if app.select_mode:
        mid_msg = tr("ui.bar.select_msg")
    elif has_toast:
        mid_msg = f" {app.toast}"
    else:
        mid_msg = tr("ui.bar.default_msg")
    mid_max = max(0, w - x_pos - right_w - 2)
    if mid_max > 4:
        _safe_addstr(
            stdscr,
            bar_y,
            x_pos,
            truncate_width(mid_msg, mid_max),
            curses.color_pair(P_AMBER if has_toast else P_STATUS_MID) | (curses.A_BOLD if has_toast else 0),
        )
    if w > right_w + x_pos + 4:
        rx = w - right_w - 1
        _safe_addstr(stdscr, bar_y, rx, right_pill, curses.color_pair(P_STATUS_SUB))
        _add_hit(app, bar_y, rx, rx + right_w - 1, "theme", None)

    # Place hardware cursor accurately in multi-line input box
    if app.focus == "input":
        curses.curs_set(1)
        try:
            stdscr.move(
                min(h - 2, input_top_y + cur_vis_row),
                min(w - 1, prefix_w + cur_vis_col),
            )
        except curses.error:
            pass
    else:
        curses.curs_set(0)
    use_sync = bool(gfx_caps and gfx_caps.is_native and hasattr(app, "_sync_native_graphics"))
    if use_sync:
        try:
            sys.stdout.write(DEC_SYNC_BEGIN)
            sys.stdout.flush()
        except Exception:
            use_sync = False
    try:
        stdscr.refresh()
        if hasattr(app, "_sync_native_graphics"):
            app._sync_native_graphics(stdscr, list(visible_img_slots.values()))
    finally:
        if use_sync:
            try:
                sys.stdout.write(DEC_SYNC_END)
                sys.stdout.flush()
            except Exception:
                pass
