"""Interactive curses modal dialogs for agyd (Approvals, ask_question, Artifacts, Diff, Pickers)."""

from __future__ import annotations

import curses
from typing import Any

from .formatters import display_width, format_question_answers, truncate_width, wrap_cjk


def _safe_addstr(win: curses.window, y: int, x: int, text: str, attr: int = 0) -> None:
    h, w = win.getmaxyx()
    if y < 0 or y >= h or x >= w:
        return
    clipped = truncate_width(text, max(0, w - x - (1 if y == h - 1 else 0)))
    try:
        win.addstr(y, x, clipped, attr)
    except curses.error:
        pass


def _make_modal(stdscr: curses.window, height_ratio: float, width_ratio: float, title: str, footer: str) -> curses.window:
    sh, sw = stdscr.getmaxyx()
    mh = max(12, min(sh - 2, int(sh * height_ratio)))
    mw = max(44, min(sw - 4, int(sw * width_ratio)))
    my = max(1, (sh - mh) // 2)
    mx = max(2, (sw - mw) // 2)
    win = curses.newwin(mh, mw, my, mx)
    win.keypad(True)
    win.erase()
    win.box()
    _safe_addstr(win, 0, 2, f" {title} ", curses.color_pair(2) | curses.A_BOLD)
    _safe_addstr(win, mh - 1, 2, f" {footer} ", curses.color_pair(4))
    return win


def run_prompt_modal(stdscr: curses.window, title: str, subtitle: str, initial: str = "") -> str | None:
    """Single-line UTF-8/CJK text prompt modal. Enter confirms, Esc cancels."""
    buf = list(initial)
    cursor = len(buf)
    while True:
        win = _make_modal(stdscr, 0.30, 0.72, title, "Enter 确认 · Esc 取消")
        mh, mw = win.getmaxyx()
        _safe_addstr(win, 2, 2, subtitle, curses.color_pair(4))
        field_w = mw - 6
        text = "".join(buf)
        # Keep tail visible if longer than box width
        vis = text
        while display_width(vis) > field_w - 2 and len(vis) > 1:
            vis = vis[1:]
        _safe_addstr(win, 4, 2, "┌" + "─" * (field_w + 1) + "┐", curses.color_pair(2))
        _safe_addstr(win, 5, 2, "│ " + vis + " " * max(0, field_w - display_width(vis)) + "│", curses.A_BOLD)
        _safe_addstr(win, 6, 2, "└" + "─" * (field_w + 1) + "┘", curses.color_pair(2))
        curses.curs_set(1)
        try:
            win.move(5, min(mw - 3, 4 + display_width(vis)))
        except curses.error:
            pass
        win.refresh()
        try:
            key = win.get_wch()
        except curses.error:
            continue
        if key in ("\x1b", 27):
            return None
        if key in ("\n", "\r", curses.KEY_ENTER):
            return "".join(buf).strip()
        if key in (curses.KEY_BACKSPACE, "\x7f", "\b", 127):
            if cursor > 0:
                buf.pop(cursor - 1)
                cursor -= 1
        elif key == curses.KEY_LEFT:
            cursor = max(0, cursor - 1)
        elif key == curses.KEY_RIGHT:
            cursor = min(len(buf), cursor + 1)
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
    """List selector modal returning chosen option ID, or None on Esc."""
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
        win = _make_modal(stdscr, 0.65, 0.68, title, "↑/↓ 选择 · Enter 确认 · Esc 取消")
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
            attr = (curses.color_pair(2) | curses.A_REVERSE | curses.A_BOLD) if item_i == idx else curses.A_NORMAL
            _safe_addstr(win, 2 + row_i, 2, line + " " * max(0, mw - 5 - display_width(line)), attr)
        win.refresh()
        try:
            key = win.get_wch()
        except curses.error:
            continue
        if key in ("\x1b", 27, "q"):
            return None
        if key in ("\n", "\r", curses.KEY_ENTER):
            return options[idx][0]
        if key in (curses.KEY_UP, "k"):
            idx = (idx - 1) % len(options)
        elif key in (curses.KEY_DOWN, "j"):
            idx = (idx + 1) % len(options)


def run_approval_modal(stdscr: curses.window, approval: dict[str, Any]) -> tuple[str, str, bool] | None:
    """PreToolUse interactive approval dialog. Returns (decision, reason, always_allow) or None."""
    curses.curs_set(0)
    tool_name = str(approval.get("tool_name") or "tool")
    summary = str(approval.get("summary") or "")
    preview = str(
        approval.get("command_preview") or approval.get("file_path") or approval.get("args_preview") or ""
    )
    expires = approval.get("expires_in_sec")

    while True:
        footer = "[y]允许  [a]本会话同类放行  [n]拒绝  [r]附原因拒绝  [Esc]稍后"
        win = _make_modal(stdscr, 0.56, 0.78, f"⚠ AGY 请求确认 · {tool_name}", footer)
        mh, mw = win.getmaxyx()
        row = 2
        if expires:
            _safe_addstr(win, row, 2, f"剩余等待时间：约 {expires}s", curses.color_pair(5) | curses.A_BOLD)
            row += 1
        for wl in wrap_cjk(f"操作摘要：{summary}", mw - 5):
            if row < mh - 3:
                _safe_addstr(win, row, 2, wl, curses.A_BOLD)
                row += 1
        row += 1
        if preview and row < mh - 3:
            _safe_addstr(win, row, 2, "详细参数 / 命令预览：", curses.color_pair(4))
            row += 1
            for wl in wrap_cjk(preview, mw - 6):
                if row < mh - 2:
                    _safe_addstr(win, row, 3, wl, curses.color_pair(6))
                    row += 1
        win.refresh()
        try:
            key = win.get_wch()
        except curses.error:
            continue
        if key in ("\x1b", 27):
            return None
        if key in ("y", "Y", "\n", "\r"):
            return ("allow", "", False)
        if key in ("a", "A"):
            return ("allow", "", True)
        if key in ("n", "N"):
            return ("deny", "", False)
        if key in ("r", "R"):
            reason = run_prompt_modal(stdscr, "拒绝执行原因", f"说明为何拒绝 {tool_name}：")
            if reason is not None:
                return ("deny", reason, False)


def run_question_modal(stdscr: curses.window, payload: dict[str, Any]) -> str | None:
    """Interactive ask_question single/multi-select + custom Other input modal."""
    questions = payload.get("questions") or []
    if not questions:
        return None
    q_idx = 0
    opt_idx = 0
    selections: dict[int, list[str]] = {}
    custom_inputs: dict[int, str] = {}
    curses.curs_set(0)

    while True:
        q = questions[q_idx]
        opts: list[str] = list(q.get("options") or [])
        multi = bool(q.get("is_multi_select"))
        total_rows = len(opts) + 1  # last row is custom "其他"
        opt_idx = min(opt_idx, total_rows - 1)

        title = f"❓ AGY 选择 ({q_idx + 1}/{len(questions)})" + (" [多选]" if multi else " [单选]")
        footer = "↑/↓ 移动 · Space/Enter 勾选 · [s]提交全部 · [←/→]切题 · Esc取消"
        win = _make_modal(stdscr, 0.72, 0.80, title, footer)
        mh, mw = win.getmaxyx()

        row = 2
        for wl in wrap_cjk(str(q.get("question") or ""), mw - 5):
            if row < mh - 5:
                _safe_addstr(win, row, 2, wl, curses.A_BOLD)
                row += 1
        row += 1

        picked_list = selections.get(q_idx, [])
        for i, opt in enumerate(opts):
            if row >= mh - 3:
                break
            is_sel = opt in picked_list
            box = "[✓]" if (multi and is_sel) else ("[ ]" if multi else ("(●)" if is_sel else "( )"))
            label = f" {box} {i + 1}. {opt}"
            attr = (curses.color_pair(2) | curses.A_REVERSE | curses.A_BOLD) if i == opt_idx else (
                curses.color_pair(2) if is_sel else curses.A_NORMAL
            )
            _safe_addstr(win, row, 2, label + " " * max(0, mw - 5 - display_width(label)), attr)
            row += 1

        custom_val = custom_inputs.get(q_idx, "")
        other_lbl = f" [✎] 其他自定义：{custom_val or '(按 Enter 输入)'}"
        other_attr = (curses.color_pair(2) | curses.A_REVERSE | curses.A_BOLD) if opt_idx == len(opts) else curses.color_pair(4)
        if row < mh - 2:
            _safe_addstr(win, row, 2, other_lbl + " " * max(0, mw - 5 - display_width(other_lbl)), other_attr)
        win.refresh()

        try:
            key = win.get_wch()
        except curses.error:
            continue
        if key in ("\x1b", 27):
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
                val = run_prompt_modal(stdscr, "自定义回答", str(q.get("question") or ""), custom_val)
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


def run_artifact_modal(
    stdscr: curses.window,
    filename: str,
    content: str,
    *,
    request_feedback: bool = False,
) -> str | None:
    """Scrollable Artifact viewer. Returns 'proceed' | 'changes' | None."""
    curses.curs_set(0)
    scroll = 0
    while True:
        footer = "[p]批准执行(Proceed) · [c]提修改意见 · ↑/↓翻页 · Esc关闭" if request_feedback else "↑/↓/PgUp/PgDn 翻页 · Esc 关闭"
        win = _make_modal(stdscr, 0.84, 0.88, f"📄 {filename}", footer)
        mh, mw = win.getmaxyx()
        lines = wrap_cjk(content, mw - 5)
        vis_h = max(4, mh - 4)
        max_scroll = max(0, len(lines) - vis_h)
        scroll = max(0, min(scroll, max_scroll))
        for i in range(vis_h):
            if scroll + i >= len(lines):
                break
            ln = lines[scroll + i]
            attr = curses.color_pair(2) | curses.A_BOLD if ln.startswith("#") else curses.A_NORMAL
            _safe_addstr(win, 2 + i, 2, ln, attr)
        win.refresh()
        try:
            key = win.get_wch()
        except curses.error:
            continue
        if key in ("\x1b", 27, "q"):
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
    """Scrollable colorized Git diff viewer."""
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
        rows = [("muted", "该会话当前无 Git 改动可预览。")]

    scroll = 0
    while True:
        win = _make_modal(stdscr, 0.86, 0.90, "Git Diff Review", "↑/↓/PgUp/PgDn 滚动 · Esc/q 关闭")
        mh, mw = win.getmaxyx()
        vis_h = max(4, mh - 4)
        max_scroll = max(0, len(rows) - vis_h)
        scroll = max(0, min(scroll, max_scroll))
        for i in range(vis_h):
            if scroll + i >= len(rows):
                break
            kind, txt = rows[scroll + i]
            attr = curses.A_NORMAL
            if kind == "add":
                attr = curses.color_pair(3)
            elif kind == "del":
                attr = curses.color_pair(5)
            elif kind in ("hunk", "file", "hdr"):
                attr = curses.color_pair(2) | curses.A_BOLD
            elif kind == "muted":
                attr = curses.color_pair(4)
            _safe_addstr(win, 2 + i, 2, txt, attr)
        win.refresh()
        try:
            key = win.get_wch()
        except curses.error:
            continue
        if key in ("\x1b", 27, "q"):
            return
        if key in (curses.KEY_UP, "k"):
            scroll = max(0, scroll - 1)
        elif key in (curses.KEY_DOWN, "j"):
            scroll = min(max_scroll, scroll + 1)
        elif key == curses.KEY_PPAGE:
            scroll = max(0, scroll - vis_h)
        elif key == curses.KEY_NPAGE:
            scroll = min(max_scroll, scroll + vis_h)
