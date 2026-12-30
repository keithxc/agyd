"""Slash command dispatch, anchored status-bar dropdown popovers & modal action handlers for AgydTUI."""

from __future__ import annotations

import curses
import re
import time
import urllib.parse
from pathlib import Path
from typing import Any

from .client import AgydAPIError
from .clipboard import copy_to_clipboard
from .config import save_config
from .diaglog import clear_log, read_recent_log, resolve_log_path
from .i18n import LANG_OPTIONS, get_lang, set_lang, tr
from .markdown import extract_local_file_path
from .theme import THEMES, apply_theme
from .tui_popups import (
    run_approval_modal,
    run_artifact_modal,
    run_diff_modal,
    run_dropdown_popover,
    run_folder_project_modal,
    run_log_modal,
    run_picker_modal,
    run_prompt_modal,
    run_question_modal,
)

_SLASH_KEYS: tuple[tuple[str, str], ...] = (
    ("/plan", "slash.plan"), ("/grill-me", "slash.grill_me"), ("/compact", "slash.compact"),
    ("/goal", "slash.goal"), ("/boost", "slash.boost"), ("/learn", "slash.learn"),
    ("/sendnow", "slash.sendnow"), ("/add-project", "slash.add_project"), ("/new", "slash.new"),
    ("/diff", "slash.diff"), ("/artifacts", "slash.artifacts"), ("/model", "slash.model"),
    ("/theme", "slash.theme"), ("/lang", "slash.lang"), ("/turbo", "slash.turbo"),
    ("/approval-mode", "slash.approval_mode"), ("/approve", "slash.approve"), ("/ask", "slash.ask"),
    ("/thought", "slash.thought"), ("/copy", "slash.copy"), ("/select", "slash.select"),
    ("/todo", "slash.todo"), ("/more", "slash.more"), ("/log", "slash.log"), ("/find", "slash.find"),
    ("/archived", "slash.archived"), ("/rename", "slash.rename"), ("/pin", "slash.pin"),
    ("/archive", "slash.archive"), ("/delete", "slash.delete"), ("/q", "slash.quit"),
)


def slash_options() -> list[tuple[str, str]]:
    return [(cmd, tr(key)) for cmd, key in _SLASH_KEYS]


def _pick_from_menu(
    stdscr: curses.window,
    title: str,
    options: list[tuple[str, str]],
    *,
    selected_id: str | None = None,
    anchor: tuple[int, int, bool] | None = None,
) -> str | None:
    """Show a sleek anchored dropdown when triggered from a bar pill, or centered modal otherwise."""
    if anchor is not None:
        ay, ax, drop_up = anchor
        return run_dropdown_popover(
            stdscr,
            title,
            options,
            anchor_y=ay,
            anchor_x=ax,
            selected_id=selected_id,
            drop_up=drop_up,
        )
    filtered = [(oid, lbl) for oid, lbl in options if not str(oid).startswith("__sep__")]
    return run_picker_modal(stdscr, title, filtered, selected_id=selected_id)


def resolve_pending_approval(
    app: Any,
    decision: str,
    *,
    reason: str = "",
    always_allow: bool = False,
) -> bool:
    """Resolve the head pending approval cleanly, auto-clearing stale 404 entries."""
    if not app.pending_approvals:
        app._set_toast(tr("act.no_pending_apr"))
        return False
    apr = app.pending_approvals[0]
    aid = str(apr.get("id") or "")
    try:
        app.client.resolve_approval(aid, decision=decision, reason=reason, always_allow_tool=always_allow)
        app.pending_approvals = [a for a in app.pending_approvals if a.get("id") != aid]
        if decision == "allow":
            msg = tr("act.apr_always") if always_allow else tr("act.apr_allow")
        else:
            msg = tr("act.apr_deny")
        if app.pending_approvals:
            msg += tr("act.apr_more", n=len(app.pending_approvals))
        app._set_toast(msg, 3.0)
        return True
    except AgydAPIError as exc:
        if exc.status_code == 404:
            app.pending_approvals = [a for a in app.pending_approvals if a.get("id") != aid]
            app._set_toast(tr("act.apr_stale"), 3.0)
            if app.active_id:
                app._async_open_conv(app.active_id)
            return False
        app._set_toast(tr("act.apr_err", exc=exc), 4.5)
        return False


def execute_command_or_send(app: Any, stdscr: curses.window, text: str, *, force_immediate: bool = False) -> None:
    stripped = text.strip()
    low = stripped.lower()

    # Intercept quick approval inputs (y/a/n or /y /a /n) whenever an approval is pending
    if app.pending_approvals and low in ("y", "/y", "yes"):
        resolve_pending_approval(app, "allow")
        return
    if app.pending_approvals and low in ("a", "/a"):
        resolve_pending_approval(app, "allow", always_allow=True)
        return
    if app.pending_approvals and low in ("n", "/n", "no"):
        resolve_pending_approval(app, "deny")
        return

    if low in ("/q", "/quit", "/exit"):
        app._running = False
    elif low == "/ls":
        app.show_sidebar = True
        app.focus = "sidebar"
        app._persist_ui_state()
        app._async_fetch_list()
    elif low == "/new":
        action_new_conversation(app, stdscr)
    elif low in ("/add-project", "/project", "/addfolder"):
        action_add_project(app, stdscr)
    elif low == "/diff":
        action_diff(app, stdscr)
    elif low == "/artifacts":
        action_artifacts(app, stdscr)
    elif low == "/model":
        action_pick_model(app, stdscr)
    elif low == "/theme":
        action_pick_theme(app, stdscr)
    elif low == "/lang":
        action_pick_lang(app, stdscr)
    elif low in ("/approve", "/y", "/a", "/n"):
        if low == "/y":
            resolve_pending_approval(app, "allow")
        elif low == "/a":
            resolve_pending_approval(app, "allow", always_allow=True)
        elif low == "/n":
            resolve_pending_approval(app, "deny")
        else:
            action_approval(app, stdscr)
    elif low == "/ask":
        action_question(app, stdscr)
    elif low == "/sendnow":
        action_send_now(app)
    elif low == "/thought":
        app.show_thoughts = not app.show_thoughts
        app._persist_ui_state()
        app._set_toast(tr("act.thoughts_on_detail") if app.show_thoughts else tr("act.thoughts_off_detail"))
    elif low == "/todo":
        app.show_todo_expanded = not app.show_todo_expanded
        app._persist_ui_state()
        app._set_toast(tr("act.todo_on") if app.show_todo_expanded else tr("act.todo_off"))
    elif low == "/copy":
        action_copy_menu(app, stdscr)
    elif low == "/select":
        app._toggle_select_mode()
    elif low == "/more":
        app._async_load_older()
    elif low in ("/log", "/logs"):
        action_view_log(app, stdscr)
    elif low == "/find":
        action_filter_sidebar(app, stdscr)
    elif low == "/archived":
        app.include_archived = not app.include_archived
        app._persist_ui_state()
        app._set_toast(tr("tui.toast.archived_on") if app.include_archived else tr("tui.toast.archived_off"))
        app._async_fetch_list()
    elif low in ("/approval-mode", "/turbo"):
        action_toggle_approval_mode(app)
    elif low == "/retry":
        last_u = next((m.get("text") for m in reversed(app.messages) if m.get("role") == "user" and m.get("text")), "")
        if last_u:
            app._async_send(str(last_u))
        else:
            app._set_toast(tr("act.no_retry"))
    elif low == "/rename":
        if not app.active_id:
            app._set_toast(tr("act.no_open_conv"))
            return
        new_t = run_prompt_modal(stdscr, tr("act.rename_title"), tr("act.rename_sub"), str(app.detail.get("title") or ""))
        if new_t:
            try:
                app.client.update_conversation(app.active_id, title=new_t)
                app._set_toast(tr("act.renamed"))
                app._async_open_conv(app.active_id, restart_sse=False)
                app._async_fetch_list()
            except AgydAPIError as exc:
                app._set_toast(str(exc))
    elif low == "/pin":
        if not app.active_id:
            app._set_toast(tr("act.no_open_conv"))
            return
        nxt = not bool(app.detail.get("pinned"))
        try:
            app.client.update_conversation(app.active_id, pinned=nxt)
            app._set_toast(tr("tui.toast.pinned") if nxt else tr("tui.toast.unpinned"))
            app._async_fetch_list()
        except AgydAPIError as exc:
            app._set_toast(str(exc))
    elif low == "/archive":
        if not app.active_id:
            app._set_toast(tr("tui.toast.no_archive"))
            return
        app.archive_conversation(app.active_id, archived=not bool(app.detail.get("archived")))
    elif low == "/delete":
        if not app.active_id:
            app._set_toast(tr("tui.toast.no_delete"))
            return
        confirm = run_prompt_modal(stdscr, tr("act.del_title"), tr("act.del_sub"))
        if confirm == "DELETE":
            app.delete_conversation(app.active_id)
    elif low in ("/plan", "/grill-me", "/compact", "/goal", "/boost", "/learn"):
        app.input_buf.set_text(stripped + " ")
    elif low == "/help":
        chosen = run_picker_modal(stdscr, tr("act.help_title"), slash_options())
        if chosen:
            execute_command_or_send(app, stdscr, chosen)
    else:
        app.input_buf.record_history(stripped)
        if app.is_running and not force_immediate:
            app.queued_messages.append(stripped)
            app._set_toast(tr("act.queued_toast"), 4.0)
        else:
            app._async_send(stripped, immediate=app.is_running)


def action_send_now(app: Any) -> None:
    """Immediately send current input draft (if non-empty) or head of queued_messages into running turn."""
    draft = app.input_buf.text.strip()
    if draft:
        app.input_buf.clear()
        app.input_buf.record_history(draft)
        app._async_send(draft, immediate=True)
        return
    if app.queued_messages:
        nxt = app.queued_messages.pop(0)
        app._async_send(nxt, immediate=True)
        return
    app._set_toast(tr("act.no_sendnow"))


def _apply_approval_intercept(app: Any, enabled: bool) -> None:
    app.approval_intercept = bool(enabled)
    try:
        save_config(approval_intercept=app.approval_intercept, config_path=app.client.config.config_path)
    except Exception:
        pass
    if app.active_id:
        try:
            app.client.set_approval_mode(app.active_id, app.approval_intercept)
            app.mobile_approval_enabled = app.approval_intercept
            app._start_sse(app.active_id, app.max_step)
        except AgydAPIError as exc:
            app._set_toast(str(exc))
            return
    if app.approval_intercept:
        app._set_toast(tr("act.mode_manual"), 3.5)
    else:
        app._set_toast(tr("act.mode_turbo", preset=app.desktop_preset_short), 3.5)


def action_toggle_approval_mode(app: Any) -> None:
    """Direct keyboard toggle (`Ctrl-K` / `/turbo`) between Turbo pass-through and terminal manual approval."""
    _apply_approval_intercept(app, not bool(app.approval_intercept))


def action_permission_menu(
    app: Any,
    stdscr: curses.window,
    *,
    anchor: tuple[int, int, bool] | None = None,
) -> None:
    """Anchored top-bar dropdown for switching Turbo pass-through vs Terminal manual approval."""
    cur_id = "manual" if app.approval_intercept else "turbo"
    opts: list[tuple[str, str]] = [
        ("turbo", tr("act.perm_turbo", preset=app.desktop_preset_short)),
        ("manual", tr("act.perm_manual")),
        ("__sep__1", "─────────────────────────────"),
        ("__sep__2", tr("act.perm_desktop", preset=app.desktop_preset_short)),
    ]
    if app.pending_approvals:
        opts.insert(0, ("open_pending", tr("act.perm_pending", n=len(app.pending_approvals))))
    chosen = _pick_from_menu(stdscr, tr("act.perm_title"), opts, selected_id=cur_id, anchor=anchor)
    if chosen == "turbo":
        _apply_approval_intercept(app, False)
    elif chosen == "manual":
        _apply_approval_intercept(app, True)
    elif chosen == "open_pending":
        action_approval(app, stdscr)


def action_copy_text(app: Any, label: str, text: str) -> None:
    clean = (text or "").strip()
    if not clean:
        app._set_toast(tr("act.copy_none", label=label))
        return
    ok, via = copy_to_clipboard(clean)
    if ok:
        app._set_toast(tr("act.copy_ok", label=label, n=len(clean), via=via), 3.5)
    else:
        app._set_toast(tr("act.copy_fail"), 4.0)


def action_copy_menu(
    app: Any,
    stdscr: curses.window,
    *,
    anchor: tuple[int, int, bool] | None = None,
) -> None:
    """Anchored dropdown for one-click copying (last reply, last code block, full chat, or F3 drag-select)."""
    opts: list[tuple[str, str]] = [
        ("last_agy", tr("act.copy.last_agy")),
        ("last_code", tr("act.copy.last_code")),
        ("last_user", tr("act.copy.last_user")),
        ("all_chat", tr("act.copy.all_chat")),
        ("__sep__1", "─────────────────────────"),
        ("select_mode", tr("act.copy.select")),
        ("__sep__2", tr("act.copy.hint")),
    ]
    chosen = _pick_from_menu(stdscr, tr("act.copy.title"), opts, anchor=anchor)
    if chosen == "select_mode":
        app._toggle_select_mode(True)
    elif chosen == "last_agy":
        last = next((str(m.get("text") or "") for m in reversed(app.messages) if m.get("role") == "assistant" and str(m.get("text") or "").strip()), "")
        action_copy_text(app, tr("act.copy.lbl_agy"), last)
    elif chosen == "last_user":
        last = next((str(m.get("text") or "") for m in reversed(app.messages) if m.get("role") == "user" and str(m.get("text") or "").strip()), "")
        action_copy_text(app, tr("act.copy.lbl_user"), last)
    elif chosen == "last_code":
        code_txt = ""
        for m in reversed(app.messages):
            for blk in reversed(m.get("blocks") or []):
                if blk.get("kind") == "code" and str(blk.get("text") or "").strip():
                    code_txt = str(blk.get("text"))
                    break
            if code_txt:
                break
        action_copy_text(app, tr("act.copy.lbl_code"), code_txt)
    elif chosen == "all_chat":
        parts = []
        for m in app.messages:
            role = m.get("role")
            txt = str(m.get("text") or "").strip()
            if role in ("user", "assistant") and txt:
                who = tr("fmt.you") if role == "user" else "AGY"
                parts.append(f"## {who}\n\n{txt}")
        action_copy_text(app, tr("act.copy.lbl_all"), "\n\n".join(parts))


def action_view_menu(
    app: Any,
    stdscr: curses.window,
    *,
    anchor: tuple[int, int, bool] | None = None,
) -> None:
    """Anchored top-bar dropdown for display toggles (Thoughts, TODO card, Sidebar, Archived, Select Mode)."""
    gfx_badge = app.gfx_caps.badge if getattr(app, "gfx_caps", None) else "Quad"
    opts: list[tuple[str, str]] = [
        ("thoughts", tr("act.view.thoughts", m="✓" if app.show_thoughts else "○")),
        ("todo", tr("act.view.todo", m="✓" if app.show_todo_expanded else "○")),
        ("sidebar", tr("act.view.sidebar", m="✓" if app.show_sidebar else "○")),
        ("archived", tr("act.view.archived", m="✓" if app.include_archived else "○")),
        ("select_mode", tr("act.view.select", m="✓" if app.select_mode else "○")),
        ("img_proto", tr("act.view.img_proto", proto=gfx_badge)),
        ("__sep__1", "─────────────────────────"),
        ("refresh", tr("act.view.refresh")),
    ]
    chosen = _pick_from_menu(stdscr, tr("act.view.title"), opts, anchor=anchor)
    if chosen == "thoughts":
        app.show_thoughts = not app.show_thoughts
        app._persist_ui_state()
        app._set_toast(tr("tui.toast.thoughts_on") if app.show_thoughts else tr("tui.toast.thoughts_off"), 2.0)
    elif chosen == "todo":
        app.show_todo_expanded = not app.show_todo_expanded
        app._persist_ui_state()
    elif chosen == "sidebar":
        app.show_sidebar = not app.show_sidebar
        if not app.show_sidebar:
            app.focus = "input"
        app._persist_ui_state()
    elif chosen == "archived":
        app.include_archived = not app.include_archived
        app._persist_ui_state()
        app._async_fetch_list()
    elif chosen == "select_mode":
        app._toggle_select_mode()
    elif chosen == "img_proto":
        if hasattr(app, "cycle_image_protocol"):
            app.cycle_image_protocol(stdscr)
    elif chosen == "refresh":
        app._async_fetch_list()
        app._set_toast(tr("tui.toast.refreshed"), 2.0)


def action_quick_menu(
    app: Any,
    stdscr: curses.window,
    *,
    anchor: tuple[int, int, bool] | None = None,
) -> None:
    """Anchored dropdown for quick session actions + full slash palette."""
    opts: list[tuple[str, str]] = [
        ("/find", tr("act.menu.find")),
        ("/rename", tr("act.menu.rename")),
        ("/pin", tr("act.menu.unpin") if app.detail.get("pinned") else tr("act.menu.pin")),
        ("/more", tr("act.menu.more")),
        ("/log", tr("act.menu.log")),
        ("/archive", tr("act.menu.unarchive") if app.detail.get("archived") else tr("act.menu.archive")),
        ("/delete", tr("act.menu.delete")),
        ("/lang", tr("act.menu.lang", lang=get_lang())),
        ("__sep__1", "─────────────────────"),
        ("__palette__", tr("act.menu.palette")),
        ("/q", tr("act.menu.quit")),
    ]
    chosen = _pick_from_menu(stdscr, tr("act.menu.title"), opts, anchor=anchor)
    if chosen == "__palette__":
        picked = run_picker_modal(stdscr, tr("tui.palette.full"), slash_options())
        if picked:
            execute_command_or_send(app, stdscr, picked)
    elif chosen:
        execute_command_or_send(app, stdscr, chosen)


def action_approval(app: Any, stdscr: curses.window) -> None:
    """Open live non-blocking approval modal and chain cleanly through multiple pending approvals."""
    if not app.pending_approvals:
        app._set_toast(tr("act.no_pending_apr"))
        return
    while app.pending_approvals:
        apr = app.pending_approvals[0]
        res = run_approval_modal(stdscr, apr, app=app, queue_total=len(app.pending_approvals))
        if not res:
            return
        decision, reason, always_allow = res
        resolve_pending_approval(app, decision, reason=reason, always_allow=always_allow)


def action_approval_deny_with_reason(app: Any, stdscr: curses.window) -> None:
    if not app.pending_approvals:
        app._set_toast(tr("act.no_pending_apr"))
        return
    tool_name = str(app.pending_approvals[0].get("tool_name") or "tool")
    reason = run_prompt_modal(stdscr, tr("act.deny_title"), tr("act.deny_sub", tool=tool_name))
    if reason is not None:
        resolve_pending_approval(app, "deny", reason=reason)


def action_question(app: Any, stdscr: curses.window) -> None:
    q = app.active_question
    if not q or q.get("answered") or not q.get("questions"):
        app._set_toast(tr("act.no_question"))
        return
    ans = run_question_modal(stdscr, q)
    if ans:
        app.submit_question_answer(q, ans)


_MD_LINK_RE = re.compile(r"(?<!!)\[([^\]]+)\]\(([^)\s]+)\)")
_MAX_LOCAL_MD_BYTES = 2 * 1024 * 1024


def _clean_md_target_path(raw_target: str) -> str:
    return extract_local_file_path(raw_target)


def resolve_local_markdown_path(raw_target: str, base_dirs: list[Path] | None = None) -> Path | None:
    """Resolve a clicked `file://` or relative `.md` link target to an existing local Markdown file."""
    cleaned = _clean_md_target_path(raw_target)
    if not cleaned or not cleaned.lower().endswith((".md", ".markdown")):
        return None
    cand = Path(cleaned).expanduser()
    if cand.is_file():
        return cand
    for bd in base_dirs or []:
        try:
            joined = (bd / cleaned).resolve()
            if joined.is_file():
                return joined
        except OSError:
            continue
    return None


def _collect_message_md_links(app: Any) -> list[dict[str, str]]:
    """Collect distinct local `.md` links referenced in chat messages for `[Docs▾]` convenience."""
    existing_paths = {str(a.get("path") or "").strip() for a in (getattr(app, "artifacts", None) or [])}
    base_dirs = app._image_base_dirs() if hasattr(app, "_image_base_dirs") else []
    out: list[dict[str, str]] = []
    seen: set[str] = set(existing_paths)
    for m in getattr(app, "messages", None) or []:
        txt = str(m.get("text") or "")
        if ".md" not in txt.lower():
            continue
        for lbl, url in _MD_LINK_RE.findall(txt):
            cleaned = _clean_md_target_path(url)
            if not cleaned or not cleaned.lower().endswith((".md", ".markdown")):
                continue
            local = resolve_local_markdown_path(url, base_dirs)
            key = str(local) if local is not None else cleaned
            if key in seen:
                continue
            if local is None and getattr(app, "_is_loopback_hub", lambda: False)():
                continue
            seen.add(key)
            out.append({"path": key, "filename": Path(key).name or lbl.strip() or "doc.md"})
    return out


def _open_markdown_viewer(
    app: Any,
    stdscr: curses.window,
    *,
    filename: str,
    content: str,
    request_feedback: bool = False,
    art: dict[str, Any] | None = None,
    doc_dir: Path | None = None,
    depth: int = 0,
) -> None:
    img_fn = getattr(app, "render_inline_image", None)
    seen_img_ver = [int(getattr(app, "_img_version", 0))]

    def _poll_img_ready() -> bool:
        cur_v = int(getattr(app, "_img_version", 0))
        if cur_v != seen_img_ver[0]:
            seen_img_ver[0] = cur_v
            return True
        if getattr(app, "_gfx_awaiting_settle", False) and time.monotonic() >= float(getattr(app, "_gfx_scroll_until", 0.0)):
            return True
        return False

    def _before_art_render() -> None:
        app._frame_img_seq = 0

    def _clear_art_gfx() -> None:
        if hasattr(app, "_reset_page_graphics"):
            app._reset_page_graphics(clearok=True)
        elif hasattr(app, "_clear_native_graphics"):
            app._clear_native_graphics(free_data=False)
            app._last_gfx_slots = ()
            app._gfx_dirty = True

    def _on_nested_md(raw_u: str) -> None:
        if depth < 6:
            action_open_markdown(app, stdscr, raw_u, base_dir=doc_dir, _depth=depth + 1)

    extra_dirs: list[Path] | None = getattr(app, "_extra_image_dirs", None)
    pushed_dir = False
    if doc_dir is not None and extra_dirs is not None and doc_dir.is_dir():
        extra_dirs.append(doc_dir)
        pushed_dir = True
    try:
        act = run_artifact_modal(
            stdscr,
            filename,
            content,
            request_feedback=request_feedback,
            image_renderer=(lambda u, a, w: img_fn(u, a, w, allow_native=True, max_cols=min(w - 4, 92), max_rows=24))
            if img_fn
            else None,
            on_before_render=_before_art_render,
            native_sync=getattr(app, "_sync_native_graphics", None),
            native_clear=_clear_art_gfx,
            on_scroll=getattr(app, "_on_chat_scrolled", None),
            on_image_click=(lambda raw_u: app.open_image_lightbox(stdscr, raw_u)) if hasattr(app, "open_image_lightbox") else None,
            on_md_click=_on_nested_md if depth < 6 else None,
            poll_ready=_poll_img_ready,
        )
    finally:
        if pushed_dir and extra_dirs:
            extra_dirs.pop()
    app._gfx_dirty = True
    if art is not None and request_feedback:
        fname = str(art.get("filename") or filename or tr("repl.plan_default"))
        if act == "proceed":
            app.dismiss_pending_feedback(art)
            app._async_send(tr("repl.proceed_msg", fname=fname), immediate=app.is_running)
        elif act == "changes":
            app.input_buf.set_text(tr("act.art_changes_prefix", fname=fname))
            app.focus = "input"


def action_open_markdown(
    app: Any,
    stdscr: curses.window,
    raw_target: str,
    *,
    base_dir: Path | None = None,
    _depth: int = 0,
) -> None:
    """Open any clicked `.md` link (chat `file://` link, workspace relative `.md`, or artifact card)."""
    cleaned = _clean_md_target_path(raw_target)
    if not cleaned:
        return

    # 1) Match against conversation artifacts first so Proceed/Changes feedback buttons stay wired
    arts = list(getattr(app, "artifacts", None) or [])
    matched_art = next(
        (
            a
            for a in arts
            if str(a.get("path") or "").strip() == cleaned
            or (cleaned and Path(cleaned).name and str(a.get("filename") or "") == Path(cleaned).name)
        ),
        None,
    )
    if matched_art is not None:
        art_path = str(matched_art.get("path") or cleaned)
        try:
            doc = app.client.get_artifact(app.active_id, art_path)
            _open_markdown_viewer(
                app,
                stdscr,
                filename=str(doc.get("filename") or matched_art.get("filename") or Path(art_path).name or "artifact.md"),
                content=str(doc.get("content") or ""),
                request_feedback=bool(matched_art.get("request_feedback")),
                art=matched_art,
                doc_dir=Path(art_path).expanduser().parent if art_path else None,
                depth=_depth,
            )
            return
        except AgydAPIError:
            pass

    # 2) Direct local file read (works for any workspace/docs `.md` file on the loopback host)
    base_dirs: list[Path] = []
    if base_dir is not None and base_dir.is_dir():
        base_dirs.append(base_dir)
    if hasattr(app, "_image_base_dirs"):
        base_dirs.extend(app._image_base_dirs())
    local = resolve_local_markdown_path(raw_target, base_dirs)
    if local is not None:
        try:
            raw_bytes = local.read_bytes()
            if len(raw_bytes) > _MAX_LOCAL_MD_BYTES:
                content = raw_bytes[:_MAX_LOCAL_MD_BYTES].decode("utf-8", errors="replace") + "\n\n… (truncated)"
            else:
                content = raw_bytes.decode("utf-8", errors="replace")
            _open_markdown_viewer(
                app,
                stdscr,
                filename=local.name,
                content=content,
                request_feedback=False,
                doc_dir=local.parent,
                depth=_depth,
            )
            return
        except OSError as exc:
            app._set_toast(tr("act.md_not_found", target=f"{local.name} ({exc})"), 4.0)
            return

    # 3) Remote Hub fallback: ask Hub's artifact endpoint for the path
    if getattr(app, "active_id", ""):
        try:
            doc = app.client.get_artifact(app.active_id, cleaned)
            _open_markdown_viewer(
                app,
                stdscr,
                filename=str(doc.get("filename") or Path(cleaned).name or "doc.md"),
                content=str(doc.get("content") or ""),
                request_feedback=False,
                doc_dir=Path(cleaned).expanduser().parent if cleaned else None,
                depth=_depth,
            )
            return
        except AgydAPIError:
            pass

    app._set_toast(tr("act.md_not_found", target=Path(cleaned).name or cleaned), 3.5)


def action_artifacts(
    app: Any,
    stdscr: curses.window,
    *,
    anchor: tuple[int, int, bool] | None = None,
) -> None:
    linked_mds = _collect_message_md_links(app)
    if not app.artifacts and not linked_mds:
        app._set_toast(tr("act.no_artifacts"))
        return
    if app.artifacts:
        default_path = str((app.pending_feedback_artifact or app.artifacts[-1]).get("path") or "")
    else:
        default_path = str(linked_mds[-1].get("path") or "")

    total_docs = len(app.artifacts) + len(linked_mds)
    picked_path = default_path
    if total_docs > 1 or (anchor is not None and total_docs >= 1):
        opts: list[tuple[str, str]] = [
            (str(a["path"]), f"📄 {a.get('filename', '')}" + (tr("act.art_pending_tag") if a.get("request_feedback") else ""))
            for a in app.artifacts
        ]
        if app.artifacts and linked_mds:
            opts.append(("__sep__md", "─────────────────────────"))
        for md in linked_mds:
            opts.append((str(md["path"]), f"📝 {md['filename']}"))
        picked = _pick_from_menu(stdscr, tr("act.art_title"), opts, selected_id=default_path, anchor=anchor)
        if not picked:
            return
        picked_path = picked

    action_open_markdown(app, stdscr, picked_path)


def action_view_log(app: Any, stdscr: curses.window) -> None:
    """Open scrollable diagnostic log viewer showing recent API/send/SSE errors."""
    log_path = str(resolve_log_path())
    run_log_modal(
        stdscr,
        log_path,
        lambda: read_recent_log(max_lines=300),
        on_copy=lambda txt: action_copy_text(app, tr("act.log_copied"), txt),
        on_clear=lambda: (clear_log(), app._set_toast(tr("act.log_cleared"), 2.0)),
    )


def action_diff(
    app: Any,
    stdscr: curses.window,
    *,
    anchor: tuple[int, int, bool] | None = None,
) -> None:
    if not app.active_id:
        return
    scope = ""
    if anchor is not None:
        opts = [
            ("", tr("act.diff.auto")),
            ("working", tr("act.diff.working")),
            ("last_commit", tr("act.diff.last_commit")),
        ]
        picked = _pick_from_menu(stdscr, tr("act.diff.title"), opts, selected_id="", anchor=anchor)
        if picked is None:
            return
        scope = picked
    try:
        diff = app.client.get_diff(app.active_id, scope=scope)
        run_diff_modal(stdscr, diff)
    except AgydAPIError as exc:
        app._set_toast(str(exc))


def action_pick_model(
    app: Any,
    stdscr: curses.window,
    *,
    anchor: tuple[int, int, bool] | None = None,
) -> None:
    """Pick model from anchored dropdown & persist remembered default (while supporting Desktop inheritance)."""
    models = app.models
    if not models:
        try:
            models = app.client.models()
            app.models = models
        except AgydAPIError:
            models = []
    conv_model = str(app.detail.get("model") or "")
    conv_short = str(app.detail.get("model_short") or conv_model or tr("act.model.sys_default"))
    opts: list[tuple[str, str]] = [
        ("__inherit__", tr("act.model.inherit", short=conv_short)),
        ("__sep__1", "─────────────────────────"),
    ]
    for m in models:
        mid = str(m.get("id") or "")
        mlbl = str(m.get("label") or mid or tr("ui.input.default_model"))
        if mid:
            opts.append((mid, mlbl))

    cur_sel = app.selected_model if app.selected_model else "__inherit__"
    chosen = _pick_from_menu(stdscr, tr("act.model.title"), opts, selected_id=cur_sel, anchor=anchor)
    if chosen is None:
        return
    if chosen == "__inherit__":
        if app.active_id:
            app.conv_model_overrides.pop(app.active_id, None)
        app.remembered_model = ""
        app.selected_model = conv_model
        try:
            save_config(default_model="", config_path=app.client.config.config_path)
        except Exception:
            pass
        app._set_toast(tr("act.model.inherited", short=conv_short), 2.5)
    else:
        app.selected_model = chosen
        app.remembered_model = chosen
        if app.active_id:
            app.conv_model_overrides[app.active_id] = chosen
        try:
            save_config(default_model=chosen, config_path=app.client.config.config_path)
        except Exception:
            pass
        lbl = next((str(m.get("label") or chosen) for m in models if m.get("id") == chosen), chosen)
        app._set_toast(tr("act.model.switched", label=lbl), 3.0)


def action_pick_theme(
    app: Any,
    stdscr: curses.window,
    *,
    anchor: tuple[int, int, bool] | None = None,
) -> None:
    opts = [
        (k, pal.label + (tr("theme.default_suffix") if k == "tokyonight-night" else ""))
        for k, pal in THEMES.items()
    ]
    chosen = _pick_from_menu(stdscr, tr("act.theme.title"), opts, selected_id=app.theme_name, anchor=anchor)
    if chosen:
        pal = apply_theme(chosen)
        app.theme_name = pal.name
        try:
            save_config(theme=pal.name, config_path=app.client.config.config_path)
        except Exception:
            pass
        app._set_toast(tr("act.theme.switched", label=pal.label), 2.5)


def action_pick_lang(
    app: Any,
    stdscr: curses.window,
    *,
    anchor: tuple[int, int, bool] | None = None,
) -> None:
    chosen = _pick_from_menu(stdscr, tr("act.lang.title"), list(LANG_OPTIONS), selected_id=get_lang(), anchor=anchor)
    if chosen:
        norm = set_lang(chosen)
        try:
            save_config(lang=norm, config_path=app.client.config.config_path)
        except Exception:
            pass
        app._rebuild_sidebar()
        lbl = next((label for code, label in LANG_OPTIONS if code == norm), norm)
        app._set_toast(tr("act.lang.switched", label=lbl), 2.5)


def action_filter_sidebar(app: Any, stdscr: curses.window) -> None:
    val = run_prompt_modal(stdscr, tr("act.filter.title"), tr("act.filter.sub"), app.sidebar_filter)
    if val is not None:
        app.sidebar_filter = val.strip()
        app.show_sidebar = True
        app._rebuild_sidebar()
        if app.sidebar_filter:
            app.focus = "sidebar"
            app._set_toast(tr("act.filter.toast", q=app.sidebar_filter), 2.0)


def action_add_project(app: Any, stdscr: curses.window) -> None:
    """Browse/create a folder and register it as an Antigravity Desktop Project."""
    start = Path.home() / "mygit"
    if not start.is_dir():
        start = Path.home()
    res = run_folder_project_modal(stdscr, start_dir=start)
    if not res:
        return
    folder_path, proj_name, create_dir = res
    try:
        out = app.client.create_project(folder_path, name=proj_name, create_dir=create_dir)
        proj = out.get("project") or {}
        pid = str(proj.get("id") or "")
        pname = str(proj.get("name") or proj_name)
        created = bool(out.get("created"))
        if pid:
            app.collapsed_groups.discard(pid)
            app.last_project_id = pid
            app._persist_ui_state()
        app._set_toast(tr("act.proj.added", name=pname) if created else tr("act.proj.exists", name=pname), 3.5)
        app._async_fetch_list()
        if pid:
            prompt = run_prompt_modal(stdscr, tr("act.proj.new_title", name=pname), tr("act.proj.new_sub"))
            if prompt:
                use_model = app.remembered_model or app.selected_model
                cres = app.client.create_conversation(prompt, project_id=pid, model=use_model)
                cid = str(cres.get("conversation_id") or "")
                app._set_toast(tr("act.proj.conv_created", name=pname))
                app._async_fetch_list(select_id=cid)
    except AgydAPIError as exc:
        app._set_toast(tr("act.proj.err", exc=exc), 4.5)


def action_new_conversation(
    app: Any,
    stdscr: curses.window,
    *,
    preselected_project_id: str | None = None,
    anchor: tuple[int, int, bool] | None = None,
) -> None:
    proj_id = preselected_project_id
    if proj_id is None:
        default_pid = str(app.detail.get("project_id") or app.last_project_id or "")
        user_projs = [p for p in app.projects if not p.get("is_system")]
        sys_projs = [p for p in app.projects if p.get("is_system")]
        p_opts: list[tuple[str, str]] = [
            ("__add_new__", tr("act.new.add_folder")),
            ("__sep__1", "─────────────────────────"),
            ("", tr("act.new.default_proj")),
        ]
        for p in user_projs:
            p_opts.append((str(p["id"]), f"◈ {p['name']}"))
        if sys_projs:
            p_opts.append(("__sep__2", tr("act.new.sys_sep")))
            for p in sys_projs:
                p_opts.append((str(p["id"]), f"◌ {p['name']}"))
        picked = _pick_from_menu(stdscr, tr("act.new.pick_title"), p_opts, selected_id=default_pid, anchor=anchor)
        if picked is None:
            return
        if picked == "__add_new__":
            action_add_project(app, stdscr)
            return
        proj_id = picked

    if proj_id:
        app.last_project_id = proj_id
        app._persist_ui_state()
    proj_name = next((str(p.get("name") or "") for p in app.projects if p.get("id") == proj_id), tr("act.new.default_proj"))
    prompt = run_prompt_modal(stdscr, tr("act.new.prompt_title", proj=proj_name), tr("act.new.prompt_sub"))
    if not prompt:
        return
    try:
        use_model = app.remembered_model or app.selected_model
        res = app.client.create_conversation(prompt, project_id=proj_id, model=use_model)
        cid = str(res.get("conversation_id") or "")
        if proj_id:
            app.collapsed_groups.discard(proj_id)
            app._persist_ui_state()
        app._set_toast(tr("act.proj.conv_created", name=proj_name))
        app._async_fetch_list(select_id=cid)
    except AgydAPIError as exc:
        app._set_toast(tr("act.new.err", exc=exc), 4.5)
