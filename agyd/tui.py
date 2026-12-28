"""Full-screen Neovim-styled Curses TUI synced in real time with Antigravity Desktop."""

from __future__ import annotations

import curses
import locale
import queue
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from .client import AgydAPIError, AgydClient
from .config import save_config
from .i18n import set_lang, tr
from .input_buf import MultiLineInput
from .markdown import RichLine, Span
from .media import ImagePreviewCache
from .projects import (
    AUTOMATIONS_GROUP_ID,
    DESKTOP_PERMISSION_PRESETS,
    OTHER_GROUP_ID,
    build_sidebar_rows,
    merge_projects,
    read_desktop_permission_preset,
    scan_local_projects,
)
from .theme import apply_theme, detect_neovim_theme
from .tui_actions import (
    action_add_project,
    action_approval,
    action_approval_deny_with_reason,
    action_artifacts,
    action_copy_menu,
    action_copy_text,
    action_diff,
    action_filter_sidebar,
    action_new_conversation,
    action_permission_menu,
    action_pick_model,
    action_pick_theme,
    action_question,
    action_quick_menu,
    action_send_now,
    action_toggle_approval_mode,
    action_view_menu,
    execute_command_or_send,
    resolve_pending_approval,
    slash_options,
)
from .tui_popups import read_term_event, run_image_modal, run_picker_modal
from .tui_render import render_tui

_BRACKETED_PASTE_ON = "\x1b[?2004h"
_BRACKETED_PASTE_OFF = "\x1b[?2004l"
_EXT_KEYS_ON = "\x1b[>4;2m\x1b[>1u"
_EXT_KEYS_OFF = "\x1b[<u\x1b[>4;0m"
_MOUSE_ON_SEQ = "\x1b[?1000h\x1b[?1006h"
_MOUSE_OFF_SEQ = "\x1b[?1006l\x1b[?1003l\x1b[?1002l\x1b[?1000l"


def format_elapsed(seconds: float) -> str:
    """Format run duration concisely (e.g. '<1s', '18s', '2m05s', '1h04m')."""
    secs = int(max(0.0, seconds))
    if secs < 1:
        return "<1s"
    if secs < 60:
        return f"{secs}s"
    mins, rem_s = divmod(secs, 60)
    if mins < 60:
        return f"{mins}m{rem_s:02d}s"
    hrs, rem_m = divmod(mins, 60)
    return f"{hrs}h{rem_m:02d}m"


class AgydTUI:
    def __init__(self, client: AgydClient, *, initial_conv_id: str = "") -> None:
        self.client = client
        if getattr(client.config, "lang", ""):
            set_lang(client.config.lang)
        self.initial_conv_id = initial_conv_id
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.bridge: dict[str, Any] = {}
        self.projects: list[dict[str, Any]] = []
        self.models: list[dict[str, str]] = []
        self.conversations: list[dict[str, Any]] = []
        self.sidebar_rows: list[dict[str, Any]] = []
        self.collapsed_groups: set[str] = (
            set(client.config.collapsed_groups)
            if client.config.collapsed_groups is not None
            else {AUTOMATIONS_GROUP_ID, OTHER_GROUP_ID}
        )
        self.sidebar_filter: str = ""
        self.active_id: str = ""
        self.last_project_id: str = client.config.last_project_id
        self.sidebar_idx: int = 0
        self.sidebar_scroll: int = 0
        self.include_archived = bool(client.config.include_archived)

        self.detail: dict[str, Any] = {}
        self.messages: list[dict[str, Any]] = []
        self.steps: list[dict[str, str]] = []
        self.artifacts: list[dict[str, Any]] = []
        self.pending_approvals: list[dict[str, Any]] = []
        self.active_question: dict[str, Any] | None = None
        self.pending_feedback_artifact: dict[str, Any] | None = None
        self._answered_questions: set[tuple[str, int, str]] = set()
        self._dismissed_feedback_artifacts: set[tuple[str, str]] = set()
        self.approval_intercept = bool(client.config.approval_intercept)
        self.mobile_approval_enabled = self.approval_intercept
        preset_key = read_desktop_permission_preset() if self._is_loopback_hub() else "AGENT_PERMISSION_PRESET_TURBO"
        self.desktop_preset_short = DESKTOP_PERMISSION_PRESETS.get(preset_key, ("Turbo", ""))[0]
        self.is_running = False
        self.active_tool = ""
        self.run_started_at: float = 0.0
        self.completed_info: dict[str, Any] | None = None
        self._known_running_ids: set[str] = set()
        self._list_initialized: bool = False
        self.unread_done_ids: set[str] = set()
        self._last_term_title: str = ""
        self.max_step = 0
        self.min_step = 0
        self.has_more = False
        self._loading_older = False
        self.remembered_model = client.config.default_model
        self.selected_model = self.remembered_model
        self.conv_model_overrides: dict[str, str] = {}
        self.theme_name = client.config.theme or detect_neovim_theme()

        self.focus = "input"  # "input" | "sidebar"
        self.show_sidebar = bool(client.config.show_sidebar)
        self.show_thoughts = bool(client.config.show_thoughts)
        self.expanded_thoughts: set[str] = set()
        self.show_todo_expanded = bool(client.config.show_todo_expanded)
        self.select_mode = False
        self.copy_targets: dict[str, tuple[str, str]] = {}
        self.image_cache = ImagePreviewCache()
        self._image_lock = threading.Lock()
        self.chat_scroll = 0
        self.chat_max_scroll = 0
        self.pin_bottom = True
        self.input_buf = MultiLineInput()
        self.queued_messages: list[str] = []
        self.toast = ""
        self.toast_until = 0.0

        self.hit_zones: list[tuple[int, int, int, str, Any]] = []
        self.layout_info: dict[str, int] = {}
        self.input_layout: dict[str, int] = {}

        self._sse_lock = threading.Lock()
        self._sse_stop: threading.Event | None = None
        self._sse_close: Callable[[], None] | None = None
        self._sse_thread: threading.Thread | None = None
        self._last_list_refresh = 0.0
        self._list_req_seq: int = 0
        self._pending_hidden_ids: dict[str, float] = {}
        self._running = True

    def _is_loopback_hub(self) -> bool:
        host = urllib.parse.urlparse(self.client.config.base_url).hostname or ""
        return host in ("127.0.0.1", "localhost", "::1")

    def _format_model_label(self, model_id: str) -> str:
        mid = (model_id or "").strip()
        if not mid:
            return ""
        for m in self.models:
            if str(m.get("id") or "") == mid:
                return str(m.get("label") or mid)
        if mid == str(self.detail.get("model") or "") and self.detail.get("model_short"):
            return str(self.detail["model_short"])
        return mid

    def _persist_ui_state(self) -> None:
        try:
            save_config(
                last_conv_id=self.active_id or None,
                last_project_id=self.last_project_id or None,
                show_sidebar=self.show_sidebar,
                show_thoughts=self.show_thoughts,
                show_todo_expanded=self.show_todo_expanded,
                include_archived=self.include_archived,
                collapsed_groups=self.collapsed_groups,
                config_path=self.client.config.config_path,
            )
        except Exception:
            pass

    def run(self) -> int:
        try:
            locale.setlocale(locale.LC_ALL, "")
        except locale.Error:
            pass
        try:
            curses.wrapper(self._main)
            return 0
        finally:
            self._stop_sse()

    def _image_base_dirs(self) -> list[Path]:
        dirs: list[Path] = []
        ws_path = str(self.detail.get("workspace_path") or "").strip()
        if ws_path:
            p = Path(ws_path).expanduser()
            if p.is_dir():
                dirs.append(p)
        for art in self.artifacts:
            ap = str(art.get("path") or "").strip()
            if ap:
                parent = Path(ap).expanduser().parent
                if parent.is_dir() and parent not in dirs:
                    dirs.append(parent)
        return dirs

    def _async_load_image(self, target: str) -> None:
        with self._image_lock:
            if not self.image_cache.mark_pending(target):
                return
        base_dirs = self._image_base_dirs()

        def _job() -> None:
            decoded = self.image_cache.load_sync(
                target,
                base_dirs=base_dirs,
                fetch_remote=self.client.fetch_bytes,
                max_px=240,
            )
            with self._image_lock:
                self.image_cache.store_decoded(target, decoded)
            self.events.put(("image_ready", target))

        threading.Thread(target=_job, daemon=True).start()

    def render_inline_image(self, target: str, caption: str, width: int) -> list[RichLine]:
        """Render an embedded Markdown or uploaded image inline via Silex 2x2 quadrant glyphs."""
        raw = (target or "").strip()
        if not raw:
            return []
        clean_name = Path(raw.split("#", 1)[0].split("?", 1)[0]).name or caption or "image"
        lbl_name = caption if (caption and caption != clean_name) else clean_name
        if self.select_mode:
            txt = f"[🖼 {lbl_name}]"
            return [("muted", txt, [("muted", txt)])]

        with self._image_lock:
            loaded = self.image_cache.is_loaded(raw)
            grid = self.image_cache.get_grid(raw, max_cols=max(12, min(width - 4, 62)), max_rows=14) if loaded else None

        if not loaded:
            self._async_load_image(raw)
            load_s = tr("tui.img.loading")
            txt = f"╭─ 🖼 {lbl_name}{load_s}"
            return [("accent", txt, [("code_bar", "╭─ "), ("accent", f"🖼 {lbl_name}"), ("muted", load_s)])]

        if grid is None:
            txt = tr("tui.img.failed", name=lbl_name)
            return [("muted", txt, [("muted", txt)])]

        dim_s = f" {grid.src_width}×{grid.src_height}"
        tag = f"img_preview:{raw}"
        hdr_spans: list[Span] = [
            ("code_bar", "╭─ "),
            ("accent", f"🖼 {lbl_name}"),
            ("muted", dim_s),
            ("green", tr("tui.img.zoom")),
        ]
        out: list[RichLine] = [(tag, "".join(t for _, t in hdr_spans), hdr_spans)]
        for row_spans in grid.span_rows:
            line_spans: list[Span] = [("code_bar", "│ ")] + list(row_spans)
            out.append((tag, "".join(t for _, t in line_spans), line_spans))
        bot = "╰" + "─" * min(max(8, grid.cols + 2), max(8, width - 2))
        out.append(("code_bar", bot, [("code_bar", bot)]))
        return out

    def _set_toast(self, msg: str, seconds: float = 3.0) -> None:
        self.toast = msg
        self.toast_until = time.monotonic() + seconds

    def _ring_bell(self) -> None:
        try:
            curses.beep()
        except Exception:
            pass

    def _sync_term_title(self) -> None:
        """Update terminal window/tab title via OSC 0 so unfocused SSH tabs show run/done state."""
        title = str(self.detail.get("title") or "").strip()[:32]
        now = time.monotonic()
        done_active = (
            self.completed_info is not None
            and self.completed_info.get("conv_id") == self.active_id
            and now < float(self.completed_info.get("banner_until") or 0.0)
        )
        if self.pending_approvals:
            prefix = tr("tui.title.approval")
        elif self.is_running:
            prefix = tr("tui.title.running")
        elif done_active:
            prefix = tr("tui.title.err") if self.completed_info and self.completed_info.get("is_error") else tr("tui.title.done")
        elif self.unread_done_ids:
            prefix = tr("tui.title.done_n", count=len(self.unread_done_ids))
        else:
            prefix = "agyd"
        new_title = f"{prefix} · {title}" if (title and prefix != "agyd") else (f"agyd · {title}" if title else prefix)
        if new_title != self._last_term_title:
            self._last_term_title = new_title
            try:
                if sys.stdout.isatty():
                    clean = new_title.replace("\x07", "").replace("\x1b", "")
                    sys.stdout.write(f"\x1b]0;{clean}\x07")
                    sys.stdout.flush()
            except Exception:
                pass

    def _on_active_run_finished(self, conv_id: str) -> None:
        """Record visible run-completion banner, toast, and terminal bell exactly once per turn."""
        if not conv_id:
            return
        now = time.monotonic()
        if (
            self.completed_info is not None
            and self.completed_info.get("conv_id") == conv_id
            and (now - float(self.completed_info.get("ended_at") or 0.0)) < 3.0
        ):
            return
        elapsed_str = format_elapsed(now - self.run_started_at) if self.run_started_at > 0.0 else ""
        self.run_started_at = 0.0
        is_error = bool(self.messages and self.messages[-1].get("role") == "error")
        self.completed_info = {
            "conv_id": conv_id,
            "ended_at": now,
            "banner_until": now + 15.0,
            "elapsed_str": elapsed_str,
            "clock": time.strftime("%H:%M:%S"),
            "is_error": is_error,
        }
        self._ring_bell()
        dur_part = f" ({tr('ui.chat.elapsed', dur=elapsed_str)})" if elapsed_str else ""
        if is_error:
            self._set_toast(tr("tui.toast.err_done", dur=dur_part), 8.0)
        else:
            self._set_toast(tr("tui.toast.ok_done", dur=dur_part), 8.0)

    def _toggle_select_mode(self, enable: bool | None = None) -> None:
        """Toggle native terminal mouse drag-selection by releasing/restoring SGR 1006 + curses mouse."""
        target = (not self.select_mode) if enable is None else bool(enable)
        self.select_mode = target
        try:
            if target:
                curses.mousemask(0)
                sys.stdout.write(_MOUSE_OFF_SEQ)
                sys.stdout.flush()
                self.focus = "input"
                self._set_toast(tr("tui.toast.select_on"), 5.0)
            else:
                curses.mousemask(curses.ALL_MOUSE_EVENTS)
                if hasattr(curses, "mouseinterval"):
                    curses.mouseinterval(0)
                sys.stdout.write(_MOUSE_ON_SEQ)
                sys.stdout.flush()
                self._set_toast(tr("tui.toast.select_off"), 3.0)
        except Exception:
            pass

    def _stop_sse(self) -> None:
        with self._sse_lock:
            stop = self._sse_stop
            closer = self._sse_close
            self._sse_stop = None
            self._sse_close = None
        if stop is not None:
            stop.set()
        if closer is not None:
            try:
                closer()
            except Exception:
                pass

    def _start_sse(self, conv_id: str, after_step: int) -> None:
        self._stop_sse()
        if not conv_id:
            return
        stop = threading.Event()
        with self._sse_lock:
            self._sse_stop = stop

        def _on_open(closer: Callable[[], None]) -> None:
            with self._sse_lock:
                if self._sse_stop is stop:
                    self._sse_close = closer
                else:
                    try:
                        closer()
                    except Exception:
                        pass

        def _worker() -> None:
            cursor = after_step
            intercept = self.approval_intercept
            while not stop.is_set():
                try:
                    for evt, payload in self.client.stream_events(
                        conv_id,
                        after_step=cursor,
                        approval_intercept=intercept,
                        stop_event=stop,
                        on_open=_on_open,
                    ):
                        if stop.is_set():
                            break
                        if evt == "delta":
                            new_max = int(payload.get("max_step") or cursor)
                            if new_max > cursor:
                                cursor = new_max
                        self.events.put(("sse", (conv_id, evt, payload)))
                except Exception:
                    if stop.is_set():
                        break
                    time.sleep(1.2)

        th = threading.Thread(target=_worker, daemon=True)
        self._sse_thread = th
        th.start()

    def _rebuild_sidebar(
        self,
        keep_conv_id: str = "",
        *,
        anchor_pos: tuple[int, int] | None = None,
    ) -> None:
        prev_selected_cid = keep_conv_id
        prev_group_id = ""
        old_idx = self.sidebar_idx
        old_scroll = self.sidebar_scroll
        if anchor_pos is not None:
            old_idx, old_scroll = anchor_pos

        if 0 <= self.sidebar_idx < len(self.sidebar_rows):
            cur = self.sidebar_rows[self.sidebar_idx]
            if cur["kind"] == "conv":
                if not prev_selected_cid:
                    prev_selected_cid = str(cur["conv"].get("id") or "")
            elif cur["kind"] == "group" and not prev_selected_cid:
                prev_group_id = str(cur.get("group_id") or "")

        self.sidebar_rows = build_sidebar_rows(
            self.conversations,
            self.projects,
            self.collapsed_groups,
            filter_text=self.sidebar_filter,
            active_conv_id=self.active_id,
            done_ids=self.unread_done_ids,
        )

        new_idx: int | None = None
        if prev_selected_cid:
            for idx, r in enumerate(self.sidebar_rows):
                if r["kind"] == "conv" and str(r["conv"].get("id") or "") == prev_selected_cid:
                    new_idx = idx
                    break
        if new_idx is None and prev_group_id:
            for idx, r in enumerate(self.sidebar_rows):
                if r["kind"] == "group" and str(r.get("group_id") or "") == prev_group_id:
                    new_idx = idx
                    break

        if new_idx is not None:
            self.sidebar_idx = new_idx
        elif self.sidebar_rows:
            self.sidebar_idx = max(0, min(old_idx, len(self.sidebar_rows) - 1))
        else:
            self.sidebar_idx = 0
            self.sidebar_scroll = 0
            return

        total_rows = len(self.sidebar_rows)
        vis_rows = int(self.layout_info.get("sidebar_vis_rows") or 0)
        if vis_rows > 0:
            max_scroll = max(0, total_rows - vis_rows)
            if self.sidebar_idx < old_scroll or self.sidebar_idx >= old_scroll + vis_rows:
                visual_offset = max(0, min(vis_rows - 1, old_idx - old_scroll))
                self.sidebar_scroll = max(0, min(max_scroll, self.sidebar_idx - visual_offset))
            else:
                self.sidebar_scroll = max(0, min(max_scroll, old_scroll))
        else:
            self.sidebar_scroll = max(0, min(old_scroll, max(0, total_rows - 1)))

    def _pick_neighbor_conv_id(self, removed_cid: str, *, valid_ids: set[str] | None = None) -> str:
        """Choose the most natural adjacent conversation after archiving/deleting `removed_cid`."""

        def _ok(cid: str) -> bool:
            if not cid or cid == removed_cid:
                return False
            if valid_ids is not None and cid not in valid_ids:
                return False
            return True

        pos = -1
        gid = ""
        for idx, row in enumerate(self.sidebar_rows):
            if row["kind"] == "conv" and str(row["conv"].get("id") or "") == removed_cid:
                pos = idx
                gid = str(row.get("group_id") or "")
                break

        if pos >= 0:
            # 1) Next sibling in the same folder/group
            for idx in range(pos + 1, len(self.sidebar_rows)):
                r = self.sidebar_rows[idx]
                if r["kind"] == "group":
                    break
                if r["kind"] == "conv" and str(r.get("group_id") or "") == gid:
                    cid = str(r["conv"].get("id") or "")
                    if _ok(cid):
                        return cid
            # 2) Previous sibling in the same folder/group
            for idx in range(pos - 1, -1, -1):
                r = self.sidebar_rows[idx]
                if r["kind"] == "group":
                    break
                if r["kind"] == "conv" and str(r.get("group_id") or "") == gid:
                    cid = str(r["conv"].get("id") or "")
                    if _ok(cid):
                        return cid
            # 3) Nearest visible conversation below in any group
            for idx in range(pos + 1, len(self.sidebar_rows)):
                r = self.sidebar_rows[idx]
                if r["kind"] == "conv":
                    cid = str(r["conv"].get("id") or "")
                    if _ok(cid):
                        return cid
            # 4) Nearest visible conversation above in any group
            for idx in range(pos - 1, -1, -1):
                r = self.sidebar_rows[idx]
                if r["kind"] == "conv":
                    cid = str(r["conv"].get("id") or "")
                    if _ok(cid):
                        return cid

        # 5) Fallback when the removed item was inside a collapsed group or filtered out
        cids = [str(c.get("id") or "") for c in self.conversations if c.get("id")]
        if removed_cid in cids:
            cpos = cids.index(removed_cid)
            for cid in cids[cpos + 1 :] + list(reversed(cids[:cpos])):
                if _ok(cid):
                    return cid
        for cid in cids:
            if _ok(cid):
                return cid
        if valid_ids:
            for cid in sorted(valid_ids):
                if _ok(cid):
                    return cid
        return ""

    def _clear_active_conversation(self) -> None:
        """Stop active SSE stream and reset right-pane state cleanly when no conversation remains."""
        self._stop_sse()
        self.active_id = ""
        self.detail = {}
        self.messages = []
        self.steps = []
        self.artifacts = []
        self.pending_approvals = []
        self.active_question = None
        self.pending_feedback_artifact = None
        self.queued_messages = []
        self.is_running = False
        self.active_tool = ""
        self.run_started_at = 0.0
        self.completed_info = None
        self.has_more = False
        self.min_step = 0
        self.max_step = 0
        self.chat_scroll = 0
        self.chat_max_scroll = 0
        self.pin_bottom = True

    def _prepare_conv_switch(self, next_conv_id: str) -> None:
        """Immediately vacate stale archived/deleted right-pane messages while the next conversation loads."""
        nxt_meta = next((c for c in self.conversations if str(c.get("id") or "") == next_conv_id), {})
        self._stop_sse()
        self.detail = {
            "id": next_conv_id,
            "title": str(nxt_meta.get("title") or next_conv_id[:8]),
            "workspace_label": str(nxt_meta.get("workspace_label") or ""),
            "project_id": str(nxt_meta.get("project_id") or ""),
            "_loading": True,
        }
        self.messages = []
        self.steps = []
        self.artifacts = []
        self.pending_approvals = []
        self.active_question = None
        self.pending_feedback_artifact = None
        self.queued_messages = []
        self.is_running = False
        self.active_tool = ""
        self.run_started_at = 0.0
        self.completed_info = None
        self.has_more = False
        self.min_step = 0
        self.max_step = 0
        self.chat_scroll = 0
        self.chat_max_scroll = 0
        self.pin_bottom = True

    def _remove_conv_and_advance(self, conv_id: str, *, toast_prefix: str) -> None:
        """Optimistically remove an archived/deleted conversation without sidebar jump or stale right pane."""
        was_active = conv_id == self.active_id
        anchor_idx = self.sidebar_idx
        for idx, row in enumerate(self.sidebar_rows):
            if row["kind"] == "conv" and str(row["conv"].get("id") or "") == conv_id:
                anchor_idx = idx
                break
        anchor_pos = (anchor_idx, self.sidebar_scroll)

        next_cid = self._pick_neighbor_conv_id(conv_id)
        self._pending_hidden_ids[conv_id] = time.monotonic() + 8.0
        self.conversations = [c for c in self.conversations if str(c.get("id") or "") != conv_id]
        self.unread_done_ids.discard(conv_id)
        self._known_running_ids.discard(conv_id)

        if was_active:
            if next_cid:
                self._prepare_conv_switch(next_cid)
                self._async_open_conv(next_cid)
                self._set_toast(tr("tui.toast.switched_next", prefix=toast_prefix), 2.5)
            else:
                self._clear_active_conversation()
                self._set_toast(tr("tui.toast.no_other_conv", prefix=toast_prefix), 2.5)
        else:
            self._set_toast(toast_prefix, 2.0)

        self._rebuild_sidebar(keep_conv_id=next_cid, anchor_pos=anchor_pos)
        self._async_fetch_list(select_id=next_cid if was_active else "")

    def archive_conversation(self, conv_id: str, *, archived: bool = True) -> bool:
        """Archive or unarchive a conversation with instant right-pane handoff and steady sidebar scroll."""
        cid = str(conv_id or "").strip()
        if not cid:
            self._set_toast(tr("tui.toast.no_archive"))
            return False
        try:
            self.client.update_conversation(cid, archived=archived)
        except AgydAPIError as exc:
            self._set_toast(str(exc))
            return False

        if archived and not self.include_archived:
            self._remove_conv_and_advance(cid, toast_prefix=tr("tui.toast.archived"))
            return True

        self._pending_hidden_ids.pop(cid, None)
        for c in self.conversations:
            if str(c.get("id") or "") == cid:
                c["archived"] = bool(archived)
                break
        if cid == self.active_id and self.detail:
            self.detail["archived"] = bool(archived)
        self._set_toast(tr("tui.toast.archived") if archived else tr("tui.toast.unarchived"), 2.0)
        self._rebuild_sidebar(keep_conv_id=cid)
        self._async_fetch_list(select_id=cid if cid == self.active_id else "")
        return True

    def delete_conversation(self, conv_id: str) -> bool:
        """Permanently delete a conversation with instant right-pane handoff and steady sidebar scroll."""
        cid = str(conv_id or "").strip()
        if not cid:
            self._set_toast(tr("tui.toast.no_delete"))
            return False
        try:
            self.client.delete_conversation(cid)
        except AgydAPIError as exc:
            self._set_toast(str(exc))
            return False
        self._remove_conv_and_advance(cid, toast_prefix=tr("tui.toast.deleted"))
        return True

    def _async_fetch_list(self, select_id: str = "") -> None:
        self._last_list_refresh = time.monotonic()
        self._list_req_seq += 1
        req_seq = self._list_req_seq

        def _job() -> None:
            try:
                data = self.client.list_conversations(limit=100, include_archived=self.include_archived)
                self.events.put(("list_ok", (req_seq, data, select_id)))
            except Exception as exc:
                self.events.put(("toast", tr("tui.toast.list_err", exc=exc)))

        threading.Thread(target=_job, daemon=True).start()

    def _async_open_conv(self, conv_id: str, *, restart_sse: bool = True) -> None:
        if not conv_id:
            return
        changed = conv_id != self.active_id
        self.active_id = conv_id
        self.unread_done_ids.discard(conv_id)
        if changed:
            self._stop_sse()
            self.pin_bottom = True
            self.is_running = False
            self.active_tool = ""
            self.run_started_at = 0.0
            self.completed_info = None
            self.pending_approvals = []
            self.active_question = None
            self.pending_feedback_artifact = None
            self.queued_messages = []
            self.has_more = False
            self.min_step = 0

        def _job() -> None:
            try:
                det = self.client.get_detail(conv_id, limit=40, approval_intercept=self.approval_intercept)
                self.events.put(("detail_ok", (det, restart_sse or changed)))
            except Exception as exc:
                self.events.put(("toast", tr("tui.toast.open_err", exc=exc)))

        threading.Thread(target=_job, daemon=True).start()

    def _async_load_older(self) -> None:
        cid = self.active_id
        if not cid or not self.has_more or self._loading_older or self.min_step <= 1:
            if not self.has_more:
                self._set_toast(tr("tui.toast.at_oldest"))
            return
        self._loading_older = True
        before = self.min_step
        self._set_toast(tr("tui.toast.loading_older"), 2.0)

        def _job() -> None:
            try:
                det = self.client.get_detail(cid, limit=40, before_step=before, approval_intercept=self.approval_intercept)
                self.events.put(("older_ok", (cid, det)))
            except Exception as exc:
                self.events.put(("older_err", str(exc)))

        threading.Thread(target=_job, daemon=True).start()

    @staticmethod
    def _question_key(conv_id: str, q: dict[str, Any] | None) -> tuple[str, int, str] | None:
        if not conv_id or not isinstance(q, dict):
            return None
        qs = q.get("questions") or []
        if not qs:
            return None
        step_idx = int(q.get("step_index") or 0)
        first_q = str(qs[0].get("question") or "")[:120] if isinstance(qs[0], dict) else ""
        return (conv_id, step_idx, first_q)

    def _latest_real_step(self) -> int:
        latest = int(self.max_step or 0)
        for m in self.messages:
            if m.get("_optimistic"):
                continue
            st = int(m.get("step_index") or 0)
            if st > latest:
                latest = st
        return latest

    def _is_question_resolved(self, conv_id: str, q: dict[str, Any] | None) -> bool:
        if not isinstance(q, dict) or not q.get("questions"):
            return True
        if q.get("answered"):
            return True
        q_key = self._question_key(conv_id, q)
        if q_key and q_key in self._answered_questions:
            return True
        q_step = int(q.get("step_index") or 0)
        if q_step > 0 and self._latest_real_step() > q_step:
            return True
        return False

    def _normalize_active_question(self, conv_id: str, q: dict[str, Any] | None) -> dict[str, Any] | None:
        if self._is_question_resolved(conv_id, q):
            return None
        return q

    def _sync_message_ask_states(self, conv_id: str) -> None:
        """Mark answered or superseded ask_question cards so they stop rendering as pending."""
        if not conv_id:
            return
        latest = self._latest_real_step()
        for idx, m in enumerate(self.messages):
            ask = m.get("ask_questions")
            if not isinstance(ask, dict) or ask.get("answered"):
                continue
            q_step = int(ask.get("step_index") or m.get("step_index") or 0)
            q_key = self._question_key(conv_id, {**ask, "step_index": q_step})
            superseded = q_step > 0 and latest > q_step
            if superseded or (q_key and q_key in self._answered_questions):
                new_ask = dict(ask)
                new_ask["answered"] = True
                new_msg = dict(m)
                new_msg["ask_questions"] = new_ask
                self.messages[idx] = new_msg

    def mark_question_answered(self, q: dict[str, Any] | None = None) -> tuple[str, int, str] | None:
        """Immediately dismiss active_question and flip its chat history card to answered."""
        target = q or self.active_question
        q_key = self._question_key(self.active_id, target)
        if q_key:
            self._answered_questions.add(q_key)
        self.active_question = None
        self._sync_message_ask_states(self.active_id)
        return q_key

    def _normalize_pending_feedback(self, conv_id: str, art: dict[str, Any] | None) -> dict[str, Any] | None:
        if not isinstance(art, dict):
            return None
        path = str(art.get("path") or art.get("filename") or "")
        if conv_id and path and (conv_id, path) in self._dismissed_feedback_artifacts:
            return None
        return art

    def dismiss_pending_feedback(self, art: dict[str, Any] | None = None) -> tuple[str, str] | None:
        target = art or self.pending_feedback_artifact
        if not isinstance(target, dict) or not self.active_id:
            self.pending_feedback_artifact = None
            return None
        path = str(target.get("path") or target.get("filename") or "")
        key = (self.active_id, path) if path else None
        if key:
            self._dismissed_feedback_artifacts.add(key)
        self.pending_feedback_artifact = None
        return key

    def submit_question_answer(self, q: dict[str, Any], answer_text: str) -> None:
        """Dismiss the interactive question UI immediately and dispatch the formatted answer."""
        if not answer_text.strip():
            return
        handoff = answer_text == "__AGYD_HANDOFF_DESKTOP__"
        q_key = self.mark_question_answered(q)
        if handoff:
            cid = self.active_id
            def _handoff_job() -> None:
                try:
                    self.client.answer_question(cid, handoff_to_desktop=True)
                    self.events.put(("toast", tr("tui.toast.q_handoff")))
                except Exception as exc:
                    self.events.put(("sent_err", (str(exc), q_key, None)))
            threading.Thread(target=_handoff_job, daemon=True).start()
            return
        self._async_send(
            answer_text,
            immediate=self.is_running,
            from_question=True,
            dismissed_q=q_key,
        )

    def _async_send(
        self,
        text: str,
        *,
        immediate: bool = False,
        from_question: bool = False,
        dismissed_q: tuple[str, int, str] | None = None,
    ) -> None:
        cid = self.active_id
        if not cid or not text.strip():
            return
        if dismissed_q is None and self.active_question:
            dismissed_q = self.mark_question_answered()
        dismissed_fb = self.dismiss_pending_feedback() if self.pending_feedback_artifact else None
        opt = {
            "role": "user",
            "text": text,
            "time_label": tr("tui.sending_now") if immediate else tr("tui.sending"),
            "date_label": tr("tui.today"),
            "step_index": self.max_step + 9000,
            "_optimistic": True,
        }
        self.messages.append(opt)
        self.pin_bottom = True
        self.is_running = True
        self.run_started_at = time.monotonic()
        self.completed_info = None
        self.unread_done_ids.discard(cid)
        model = self.selected_model

        def _job() -> None:
            try:
                if from_question:
                    res = self.client.answer_question(cid, answer=text, model=model)
                else:
                    res = self.client.send_message(cid, text, model=model)
                blocking = bool(isinstance(res, dict) and res.get("desktop_question_blocking"))
                self.events.put(("sent_ok", (cid, immediate, from_question, blocking)))
            except Exception as exc:
                self.events.put(("sent_err", (str(exc), dismissed_q, dismissed_fb)))

        threading.Thread(target=_job, daemon=True).start()

    def _flush_next_queued(self) -> None:
        if self.queued_messages and not self.is_running and self.active_id:
            nxt = self.queued_messages.pop(0)
            self._async_send(nxt, immediate=False)

    def _drain_events(self) -> bool:
        dirty = False
        while True:
            try:
                kind, payload = self.events.get_nowait()
            except queue.Empty:
                break
            dirty = True
            if kind == "toast":
                self._set_toast(str(payload))
            elif kind == "list_ok":
                if len(payload) == 3:
                    req_seq, data, wanted = payload
                    if req_seq < self._list_req_seq:
                        continue
                else:
                    data, wanted = payload
                self.bridge = data.get("bridge") or {}
                local_projs = scan_local_projects() if self._is_loopback_hub() else []
                self.projects = merge_projects(data.get("projects") or [], local_projs)
                raw_convs = list(data.get("conversations") or [])
                now_m = time.monotonic()
                if self._pending_hidden_ids:
                    raw_ids = {str(c.get("id") or "") for c in raw_convs if c.get("id")}
                    self._pending_hidden_ids = {
                        cid: exp
                        for cid, exp in self._pending_hidden_ids.items()
                        if exp > now_m and cid in raw_ids
                    }
                    if not self.include_archived and self._pending_hidden_ids:
                        raw_convs = [c for c in raw_convs if str(c.get("id") or "") not in self._pending_hidden_ids]

                all_ids = {str(c.get("id") or "") for c in raw_convs if c.get("id")}
                active_missing = bool(self.active_id) and (self.active_id not in all_ids)
                fallback_after_missing = (
                    self._pick_neighbor_conv_id(self.active_id, valid_ids=all_ids) if active_missing else ""
                )
                anchor_pos = (self.sidebar_idx, self.sidebar_scroll)
                if active_missing:
                    for idx, row in enumerate(self.sidebar_rows):
                        if row["kind"] == "conv" and str(row["conv"].get("id") or "") == self.active_id:
                            anchor_pos = (idx, self.sidebar_scroll)
                            break

                self.conversations = raw_convs
                cur_running = {str(c.get("id") or "") for c in self.conversations if c.get("is_running") and c.get("id")}
                # Prune deleted or re-running conversations from unread done badges
                self.unread_done_ids &= (all_ids - cur_running)
                if self._list_initialized:
                    finished_bg = [
                        c
                        for c in self.conversations
                        if str(c.get("id") or "") in (self._known_running_ids - cur_running)
                        and str(c.get("id") or "") != self.active_id
                    ]
                    if finished_bg:
                        for fc in finished_bg:
                            self.unread_done_ids.add(str(fc["id"]))
                        self._ring_bell()
                        first_title = str(finished_bg[0].get("title") or finished_bg[0].get("id", "")[:8])
                        if len(finished_bg) == 1:
                            self._set_toast(tr("tui.toast.bg_done_one", title=first_title), 8.0)
                        else:
                            self._set_toast(tr("tui.toast.bg_done_many", n=len(finished_bg), total=len(self.unread_done_ids)), 8.0)
                self._known_running_ids = cur_running
                self._list_initialized = True

                target = wanted or (fallback_after_missing if active_missing else self.active_id) or self.initial_conv_id
                if target and target not in all_ids:
                    target = ""
                if not target and self.conversations:
                    # Prefer pending approval -> last remembered conversation -> running -> newest
                    saved_cid = self.client.config.last_conv_id
                    saved_match = next((c for c in self.conversations if c.get("id") == saved_cid), None) if saved_cid else None
                    prio = next(
                        (c for c in self.conversations if int(c.get("pending_approval_count") or 0) > 0),
                        saved_match or next((c for c in self.conversations if c.get("is_running")), self.conversations[0]),
                    )
                    target = str(prio["id"])

                keep_cid = target if (wanted or active_missing) else ""
                self._rebuild_sidebar(keep_conv_id=keep_cid, anchor_pos=anchor_pos)
                if target and (target != self.active_id or not self.detail):
                    if active_missing and target != self.active_id:
                        self._prepare_conv_switch(target)
                    self._async_open_conv(target)
                    self._rebuild_sidebar(keep_conv_id=target, anchor_pos=anchor_pos)
                elif not target and active_missing and self.bridge.get("connected", True) is not False:
                    self._clear_active_conversation()
            elif kind == "detail_ok":
                det, should_start_sse = payload
                if det.get("id") != self.active_id:
                    continue
                self.detail = det
                self.messages = list(det.get("messages") or [])
                self.steps = list(det.get("steps") or [])
                self.artifacts = list(det.get("artifacts") or [])
                self.models = list(det.get("models") or self.models)
                # Inherit this conversation's own Desktop model unless explicitly overridden in this session.
                cid = str(det.get("id") or "")
                conv_model = str(det.get("model") or "").strip()
                if cid in self.conv_model_overrides:
                    self.selected_model = self.conv_model_overrides[cid]
                elif conv_model:
                    self.selected_model = conv_model
                else:
                    self.selected_model = self.remembered_model
                if cid and cid != self.client.config.last_conv_id:
                    self._persist_ui_state()
                prev_apr = self.pending_approvals[0]["id"] if self.pending_approvals else ""
                self.pending_approvals = list(det.get("pending_approvals") or [])
                if self.pending_approvals and self.pending_approvals[0]["id"] != prev_apr:
                    curses.beep()
                self.max_step = int(det.get("max_step") or 0)
                self.min_step = int(det.get("min_step") or 0)
                self.has_more = bool(det.get("has_more"))
                self.active_question = self._normalize_active_question(cid, det.get("active_question"))
                self.pending_feedback_artifact = self._normalize_pending_feedback(
                    cid, det.get("pending_feedback_artifact")
                )
                self._sync_message_ask_states(cid)
                if self._is_loopback_hub():
                    pkey = read_desktop_permission_preset()
                    self.desktop_preset_short = DESKTOP_PERMISSION_PRESETS.get(pkey, ("Turbo", ""))[0]
                was_same_running = (not should_start_sse) and self.is_running and (cid == self.active_id)
                self.mobile_approval_enabled = bool(det.get("mobile_approval_enabled", self.approval_intercept))
                self.is_running = bool(det.get("is_running"))
                self.active_tool = str(det.get("active_tool") or "")
                if self.is_running:
                    if self.run_started_at <= 0.0:
                        self.run_started_at = time.monotonic()
                    self.completed_info = None
                elif self.completed_info is not None and self.completed_info.get("conv_id") == cid:
                    self.completed_info["is_error"] = bool(self.messages and self.messages[-1].get("role") == "error")
                if should_start_sse:
                    self._start_sse(self.active_id, self.max_step)
                if was_same_running and not self.is_running:
                    if self.queued_messages:
                        self._set_toast(tr("tui.toast.auto_flush"), 3.0)
                        self._flush_next_queued()
                    else:
                        self._on_active_run_finished(cid)
                elif not self.is_running:
                    self._flush_next_queued()
            elif kind == "older_ok":
                cid, det = payload
                self._loading_older = False
                if cid != self.active_id:
                    continue
                older_msgs = list(det.get("messages") or [])
                if older_msgs:
                    existing_keys = {(m.get("step_index"), m.get("role")) for m in self.messages}
                    fresh = [m for m in older_msgs if (m.get("step_index"), m.get("role")) not in existing_keys]
                    self.messages = fresh + self.messages
                    self.min_step = int(det.get("min_step") or self.min_step)
                    self.has_more = bool(det.get("has_more"))
                    self.pin_bottom = False
                    self._set_toast(tr("tui.toast.loaded_older", n=len(fresh)), 2.0)
                else:
                    self.has_more = False
            elif kind == "image_ready":
                # Triggers clean re-render once an inline image finishes decoding off-thread.
                pass
            elif kind == "older_err":
                self._loading_older = False
                self._set_toast(tr("tui.toast.older_err", err=payload), 3.5)
            elif kind == "sse":
                self._apply_sse(*payload)
            elif kind == "sent_ok":
                blocking = False
                if len(payload) == 4:
                    _, immediate, from_question, blocking = payload
                elif len(payload) == 3:
                    _, immediate, from_question = payload
                else:
                    _, immediate = payload
                    from_question = False
                for m in self.messages:
                    if m.get("_optimistic"):
                        m["time_label"] = tr("tui.sent_now") if immediate else tr("tui.sent")
                if blocking:
                    self._set_toast(tr("tui.toast.q_desktop_blocking"), 6.0)
                elif from_question:
                    self._set_toast(tr("tui.toast.q_submitted"), 4.5)
                else:
                    self._set_toast(tr("tui.toast.injected") if immediate else tr("tui.toast.sent_desktop"), 2.5)
            elif kind == "sent_err":
                if isinstance(payload, tuple):
                    err_msg, dismissed_q, dismissed_fb = payload
                else:
                    err_msg, dismissed_q, dismissed_fb = str(payload), None, None
                self.messages = [m for m in self.messages if not m.get("_optimistic")]
                self.is_running = False
                if dismissed_q:
                    self._answered_questions.discard(dismissed_q)
                    if self.active_id:
                        self._async_open_conv(self.active_id, restart_sse=False)
                if dismissed_fb:
                    self._dismissed_feedback_artifacts.discard(dismissed_fb)
                self._set_toast(tr("tui.toast.send_err", err=err_msg), 4.5)
        return dirty

    def _apply_sse(self, cid: str, evt: str, data: dict[str, Any]) -> None:
        if cid != self.active_id:
            return
        if evt == "state":
            was_running = self.is_running
            prev_apr = self.pending_approvals[0]["id"] if self.pending_approvals else ""
            self.is_running = bool(data.get("is_running"))
            self.active_tool = str(data.get("active_tool") or "")
            if "steps" in data:
                self.steps = list(data.get("steps") or [])
            if "artifacts" in data:
                self.artifacts = list(data.get("artifacts") or [])
            if "pending_approvals" in data:
                self.pending_approvals = list(data.get("pending_approvals") or [])
            if "active_question" in data:
                self.active_question = self._normalize_active_question(cid, data.get("active_question"))
                self._sync_message_ask_states(cid)
            if "pending_feedback_artifact" in data:
                self.pending_feedback_artifact = self._normalize_pending_feedback(
                    cid, data.get("pending_feedback_artifact")
                )
            if "mobile_approval_enabled" in data:
                self.mobile_approval_enabled = bool(data.get("mobile_approval_enabled"))
            if not was_running and self.is_running:
                self.run_started_at = time.monotonic()
                self.completed_info = None
            if self.pending_approvals and self.pending_approvals[0]["id"] != prev_apr:
                self._ring_bell()
                self._set_toast(tr("tui.toast.new_apr"), 6.0)
            if was_running and not self.is_running:
                if self.queued_messages:
                    self._set_toast(tr("tui.toast.auto_flush"), 3.0)
                    self._async_open_conv(self.active_id, restart_sse=False)
                    self._async_fetch_list()
                    self._flush_next_queued()
                else:
                    self._on_active_run_finished(cid)
                    # Refresh messages without killing SSE socket unnecessarily!
                    self._async_open_conv(self.active_id, restart_sse=False)
                    self._async_fetch_list()
        elif evt == "delta":
            incoming = data.get("messages") or []
            if any(m.get("role") == "user" for m in incoming):
                self.messages = [m for m in self.messages if not m.get("_optimistic")]
            # Drop stale trailing live "tools" placeholder when new messages arrive
            if incoming and self.messages and self.messages[-1].get("role") == "tools":
                self.messages.pop()
            for m in incoming:
                st = int(m.get("step_index") or 0)
                role = m.get("role")
                replaced = False
                if st > 0:
                    for idx, ex in enumerate(self.messages):
                        if ex.get("step_index") == st and ex.get("role") == role:
                            self.messages[idx] = m
                            replaced = True
                            break
                if not replaced:
                    self.messages.append(m)
            new_max = int(data.get("max_step") or self.max_step)
            if new_max > self.max_step:
                self.max_step = new_max
            self.active_question = self._normalize_active_question(cid, self.active_question)
            self._sync_message_ask_states(cid)

    def _main(self, stdscr: curses.window) -> None:
        if hasattr(curses, "set_escdelay"):
            curses.set_escdelay(25)
        curses.raw()
        curses.nonl()  # Distinguish Enter (\r) from Ctrl-J (\n) for multi-line input!
        curses.mousemask(curses.ALL_MOUSE_EVENTS)
        if hasattr(curses, "mouseinterval"):
            curses.mouseinterval(0)
        try:
            pal = apply_theme(self.theme_name)
            self.theme_name = pal.name
            stdscr.keypad(True)
            stdscr.timeout(90)
            stdscr.refresh()
            sys.stdout.write(_BRACKETED_PASTE_ON + _EXT_KEYS_ON + _MOUSE_ON_SEQ)
            sys.stdout.flush()
            self._async_fetch_list(self.initial_conv_id)

            while self._running:
                self._drain_events()
                if time.monotonic() - self._last_list_refresh > 8.0:
                    self._async_fetch_list()
                self._sync_term_title()
                render_tui(stdscr, self)
                ev, val = read_term_event(stdscr, default_timeout=90)
                if ev == "NONE":
                    continue
                self._handle_event(stdscr, ev, val)
        finally:
            try:
                sys.stdout.write(_BRACKETED_PASTE_OFF + _EXT_KEYS_OFF + _MOUSE_OFF_SEQ + "\x1b]0;agyd\x07")
                sys.stdout.flush()
            except Exception:
                pass
            curses.nl()
            curses.noraw()

    def _handle_mouse_coords(self, stdscr: curses.window, mx: int, my: int, mkind: str) -> None:
        # Mouse wheel scrolling routed to hovered pane (sidebar vs chat)
        sidebar_w = self.layout_info.get("sidebar_w", 0)
        body_top = self.layout_info.get("body_top", 1)
        body_bot = self.layout_info.get("body_bot", 20)
        if mkind == "wheel_up":
            if sidebar_w and mx < sidebar_w and body_top <= my < body_bot:
                vis_rows = max(1, int(self.layout_info.get("sidebar_vis_rows") or max(1, body_bot - body_top - 1)))
                self.sidebar_scroll = max(0, self.sidebar_scroll - 3)
                self.sidebar_idx = max(0, min(self.sidebar_idx - 3, self.sidebar_scroll + vis_rows - 1))
            else:
                self.pin_bottom = False
                self.chat_scroll = max(0, self.chat_scroll - 3)
            return
        if mkind == "wheel_down":
            if sidebar_w and mx < sidebar_w and body_top <= my < body_bot:
                total_r = len(self.sidebar_rows)
                vis_rows = max(1, int(self.layout_info.get("sidebar_vis_rows") or max(1, body_bot - body_top - 1)))
                max_scroll = max(0, total_r - vis_rows)
                self.sidebar_scroll = min(max_scroll, self.sidebar_scroll + 3)
                max_idx = max(0, total_r - 1)
                self.sidebar_idx = max(self.sidebar_scroll, min(max_idx, self.sidebar_idx + 3))
            else:
                self.chat_scroll = min(self.chat_max_scroll, self.chat_scroll + 3)
                if self.chat_scroll >= self.chat_max_scroll:
                    self.pin_bottom = True
            return

        if mkind != "left":
            return

        # Check registered hit zones (last registered wins for overlapping zones)
        sh, _ = stdscr.getmaxyx()
        for zy, zx1, zx2, action, payload in reversed(self.hit_zones):
            if my == zy and zx1 <= mx <= zx2:
                drop_up = zy >= max(4, sh - 8)
                anchor = (zy if drop_up else zy + 1, zx1, drop_up)
                self._dispatch_hit(stdscr, action, payload, mx, my, anchor=anchor)
                return

    def _dispatch_hit(
        self,
        stdscr: curses.window,
        action: str,
        payload: Any,
        mx: int,
        my: int,
        *,
        anchor: tuple[int, int, bool] | None = None,
    ) -> None:
        if action == "jump_next_done":
            target_cid = ""
            for c in self.conversations:
                cid = str(c.get("id") or "")
                if cid in self.unread_done_ids:
                    target_cid = cid
                    break
            if not target_cid and self.unread_done_ids:
                target_cid = next(iter(self.unread_done_ids))
            if target_cid:
                self.unread_done_ids.discard(target_cid)
                self._async_open_conv(target_cid)
                self._rebuild_sidebar(keep_conv_id=target_cid)
                self.focus = "input"
        elif action == "select_conv":
            row_i, cid = payload
            self.sidebar_idx = row_i
            self._async_open_conv(cid)
            self._rebuild_sidebar(keep_conv_id=cid)
            self.focus = "input"
        elif action == "toggle_group":
            row_i, gid = payload
            self.sidebar_idx = row_i
            self.focus = "sidebar"
            if gid in self.collapsed_groups:
                self.collapsed_groups.remove(gid)
            else:
                self.collapsed_groups.add(gid)
            self._rebuild_sidebar()
            self._persist_ui_state()
        elif action == "new_conv_in_project":
            action_new_conversation(self, stdscr, preselected_project_id=str(payload or ""))
        elif action == "add_project":
            action_add_project(self, stdscr)
        elif action == "new_conv":
            action_new_conversation(self, stdscr, anchor=anchor)
        elif action == "refresh_list":
            self._async_fetch_list()
            self._set_toast(tr("tui.toast.refreshed"), 2.0)
        elif action == "clear_filter":
            self.sidebar_filter = ""
            self._rebuild_sidebar()
        elif action == "diff":
            action_diff(self, stdscr, anchor=anchor)
        elif action == "artifacts":
            action_artifacts(self, stdscr, anchor=anchor)
        elif action == "model":
            action_pick_model(self, stdscr, anchor=anchor)
        elif action == "theme":
            action_pick_theme(self, stdscr, anchor=anchor)
        elif action == "perm_menu":
            action_permission_menu(self, stdscr, anchor=anchor)
        elif action == "view_menu":
            action_view_menu(self, stdscr, anchor=anchor)
        elif action == "copy_menu":
            action_copy_menu(self, stdscr, anchor=anchor)
        elif action == "copy_target":
            ckey = str(payload or "")
            item = self.copy_targets.get(ckey)
            if item:
                action_copy_text(self, item[0], item[1])
        elif action == "img_preview":
            raw_target = str(payload or "")
            if raw_target:
                sh, sw = stdscr.getmaxyx()
                max_c = max(20, int(sw * 0.86) - 6)
                max_r = max(8, int(sh * 0.84) - 5)
                with self._image_lock:
                    grid = self.image_cache.get_grid(raw_target, max_cols=max_c, max_rows=max_r)
                if grid is not None:
                    title = Path(raw_target.split("#", 1)[0].split("?", 1)[0]).name or "Image"
                    run_image_modal(stdscr, title, grid)
                else:
                    self._set_toast(tr("tui.toast.img_not_ready"), 2.5)
        elif action == "toggle_select_mode":
            self._toggle_select_mode()
        elif action == "quick_menu":
            action_quick_menu(self, stdscr, anchor=anchor)
        elif action == "toggle_approval_mode":
            action_toggle_approval_mode(self)
        elif action == "toggle_thoughts":
            self.show_thoughts = not self.show_thoughts
            self._persist_ui_state()
            self._set_toast(tr("tui.toast.thoughts_on") if self.show_thoughts else tr("tui.toast.thoughts_off"), 2.0)
        elif action == "toggle_thought_item":
            mkey = str(payload or "")
            if mkey:
                if self.show_thoughts:
                    self.show_thoughts = False
                    self.expanded_thoughts.discard(mkey)
                elif mkey in self.expanded_thoughts:
                    self.expanded_thoughts.remove(mkey)
                else:
                    self.expanded_thoughts.add(mkey)
        elif action == "toggle_todo":
            self.show_todo_expanded = not self.show_todo_expanded
            self._persist_ui_state()
        elif action == "toggle_archived":
            self.include_archived = not self.include_archived
            self._persist_ui_state()
            self._set_toast(tr("tui.toast.archived_on") if self.include_archived else tr("tui.toast.archived_off"), 2.0)
            self._async_fetch_list()
        elif action == "open_palette":
            action_quick_menu(self, stdscr, anchor=anchor)
        elif action == "open_question":
            action_question(self, stdscr)
        elif action == "load_older":
            self._async_load_older()
        elif action == "apr_allow":
            resolve_pending_approval(self, "allow")
        elif action == "apr_always":
            resolve_pending_approval(self, "allow", always_allow=True)
        elif action == "apr_deny":
            resolve_pending_approval(self, "deny")
        elif action == "apr_reason":
            action_approval_deny_with_reason(self, stdscr)
        elif action == "apr_modal":
            action_approval(self, stdscr)
        elif action == "queue_send_now":
            if self.queued_messages:
                nxt = self.queued_messages.pop(0)
                self._async_send(nxt, immediate=True)
        elif action == "queue_edit":
            if self.queued_messages:
                popped = self.queued_messages.pop(0)
                self.input_buf.set_text(popped)
                self.focus = "input"
        elif action == "queue_cancel":
            if self.queued_messages:
                self.queued_messages.pop(0)
                self._set_toast(tr("tui.toast.queue_cleared"), 2.0)
        elif action == "send_now":
            action_send_now(self)
        elif action == "send_input":
            self._submit_input(stdscr, force_immediate=False)
        elif action == "focus_input":
            self.focus = "input"
            vis_row = int(payload or 0)
            pfx_w = self.input_layout.get("prefix_w", 3)
            start_r = self.input_layout.get("start_row", 0)
            self.input_buf.set_cursor_from_click(vis_row, max(0, mx - pfx_w), start_r)

    def _submit_input(self, stdscr: curses.window, *, force_immediate: bool = False) -> None:
        if not force_immediate and self.input_buf.trailing_backslash_continue():
            return
        text = self.input_buf.text.strip()
        self.input_buf.clear()
        if not text:
            if force_immediate and self.queued_messages:
                action_send_now(self)
            return
        if text == "/":
            chosen = run_picker_modal(stdscr, tr("tui.palette.short"), slash_options())
            if chosen:
                execute_command_or_send(self, stdscr, chosen)
            return
        execute_command_or_send(self, stdscr, text, force_immediate=force_immediate)

    def _handle_event(self, stdscr: curses.window, ev: str, val: Any) -> None:
        if ev == "MOUSE":
            mx, my, mkind = val
            self._handle_mouse_coords(stdscr, mx, my, mkind)
            return
        if ev in ("ALT_ENTER", "SHIFT_ENTER"):
            self.focus = "input"
            self.input_buf.insert_newline()
            return
        if ev == "CTRL_ENTER":
            self._submit_input(stdscr, force_immediate=True)
            return
        if ev == "ALT_UP":
            self.pin_bottom = False
            self.chat_scroll = max(0, self.chat_scroll - 5)
            return
        if ev == "ALT_DOWN":
            self.chat_scroll = min(self.chat_max_scroll, self.chat_scroll + 5)
            if self.chat_scroll >= self.chat_max_scroll:
                self.pin_bottom = True
            return
        if ev == "PASTE":
            self.focus = "input"
            self.input_buf.insert_text(str(val or ""))
            return
        if ev == "ESC":
            if self.select_mode:
                self._toggle_select_mode(False)
            elif self.focus == "sidebar":
                if self.sidebar_filter:
                    self.sidebar_filter = ""
                    self._rebuild_sidebar()
                else:
                    self.focus = "input"
            return
        if ev != "KEY":
            return
        key = val
        if key == curses.KEY_RESIZE:
            curses.update_lines_cols()
            return
        if key in ("\x11", "\x03"):  # Ctrl-Q / Ctrl-C
            self._running = False
            return

        if key == "\t":  # Tab
            if self.show_sidebar:
                self.focus = "sidebar" if self.focus == "input" else "input"
            return
        if key == "\x02":  # Ctrl-B toggle sidebar
            self.show_sidebar = not self.show_sidebar
            if not self.show_sidebar:
                self.focus = "input"
            self._persist_ui_state()
            return
        if key == "\x0e":  # Ctrl-N new conversation
            action_new_conversation(self, stdscr)
            return
        if key == "\x10":  # Ctrl-P add folder as project
            action_add_project(self, stdscr)
            return
        if key == "\x04":  # Ctrl-D Git diff
            action_diff(self, stdscr)
            return
        if key == "\x01":  # Ctrl-A Artifacts
            action_artifacts(self, stdscr)
            return
        if key == "\x0f":  # Ctrl-O Model picker
            action_pick_model(self, stdscr)
            return
        if key == "\x07":  # Ctrl-G Send immediately (mid-run steer / flush queue)
            action_send_now(self)
            return
        if key == "\x14":  # Ctrl-T Toggle expanded TODO checklist card
            self.show_todo_expanded = not self.show_todo_expanded
            self._persist_ui_state()
            return
        if key == "\x12":  # Ctrl-R Toggle global thought process & tool details
            self.show_thoughts = not self.show_thoughts
            self._persist_ui_state()
            self._set_toast(tr("tui.toast.thoughts_on") if self.show_thoughts else tr("tui.toast.thoughts_off"), 2.0)
            return
        if key == "\x0b":  # Ctrl-K Toggle Turbo pass-through vs Terminal manual approval
            action_toggle_approval_mode(self)
            return
        if key == curses.KEY_F1:  # F1 Command Palette
            chosen = run_picker_modal(stdscr, tr("tui.palette.full"), slash_options())
            if chosen:
                execute_command_or_send(self, stdscr, chosen)
            return
        if key == curses.KEY_F3:  # F3 Toggle native drag-select mode (releases mouse tracking)
            self._toggle_select_mode()
            return
        if key in ("\x19", curses.KEY_F2):  # Ctrl-Y / F2 Approval or Question modal
            if self.pending_approvals:
                action_approval(self, stdscr)
            elif self.active_question and not self.active_question.get("answered"):
                action_question(self, stdscr)
            elif self.pending_feedback_artifact:
                action_artifacts(self, stdscr)
            else:
                self._set_toast(tr("tui.toast.no_modal"))
            return
        if key == curses.KEY_PPAGE:
            self.pin_bottom = False
            self.chat_scroll = max(0, self.chat_scroll - 12)
            if self.chat_scroll == 0 and self.has_more:
                self._async_load_older()
            return
        if key == curses.KEY_NPAGE:
            self.chat_scroll = min(self.chat_max_scroll, self.chat_scroll + 12)
            if self.chat_scroll >= self.chat_max_scroll:
                self.pin_bottom = True
            return

        if self.focus == "sidebar":
            self._handle_sidebar_key(stdscr, key)
        else:
            self._handle_input_key(stdscr, key)

    def _handle_sidebar_key(self, stdscr: curses.window, key: Any) -> None:
        if key in ("\x0c",):  # Ctrl-L -> focus input (Neovim window nav)
            self.focus = "input"
            return
        if key == "/":
            action_filter_sidebar(self, stdscr)
            return
        if key in ("a",):
            action_add_project(self, stdscr)
            return
        if key == "A":
            self.include_archived = not self.include_archived
            self._persist_ui_state()
            self._set_toast(tr("tui.toast.archived_on") if self.include_archived else tr("tui.toast.archived_off"))
            self._async_fetch_list()
            return
        if key in ("r", "R"):
            self._async_fetch_list()
            self._set_toast(tr("tui.toast.refreshed"))
            return

        if not self.sidebar_rows:
            if key in ("n", "N"):
                action_new_conversation(self, stdscr)
            return

        item = self.sidebar_rows[self.sidebar_idx]
        if key in (curses.KEY_UP, "k"):
            self.sidebar_idx = (self.sidebar_idx - 1) % len(self.sidebar_rows)
        elif key in (curses.KEY_DOWN, "j"):
            self.sidebar_idx = (self.sidebar_idx + 1) % len(self.sidebar_rows)
        elif key in (curses.KEY_LEFT, "h"):
            gid = item["group_id"]
            if item["kind"] == "group" and not item["collapsed"]:
                self.collapsed_groups.add(gid)
                self._rebuild_sidebar()
                self._persist_ui_state()
            elif item["kind"] == "conv":
                # Jump to parent group header
                for idx in range(self.sidebar_idx - 1, -1, -1):
                    if self.sidebar_rows[idx]["kind"] == "group" and self.sidebar_rows[idx]["group_id"] == gid:
                        self.sidebar_idx = idx
                        break
        elif key in (curses.KEY_RIGHT, "l"):
            if item["kind"] == "group":
                self.collapsed_groups.discard(item["group_id"])
                self._rebuild_sidebar()
                self._persist_ui_state()
            else:
                self.focus = "input"
        elif key in ("\r", "\n", curses.KEY_ENTER, " "):
            if item["kind"] == "group":
                gid = item["group_id"]
                if gid in self.collapsed_groups:
                    self.collapsed_groups.remove(gid)
                else:
                    self.collapsed_groups.add(gid)
                self._rebuild_sidebar()
                self._persist_ui_state()
            else:
                cid = str(item["conv"]["id"])
                self._async_open_conv(cid)
                self.focus = "input"
        elif key in ("n", "N"):
            pid = str(item.get("project_id") or "")
            action_new_conversation(self, stdscr, preselected_project_id=pid if pid else None)
        elif key in ("p", "P") and item["kind"] == "conv":
            conv = item["conv"]
            nxt = not bool(conv.get("pinned"))
            try:
                self.client.update_conversation(str(conv["id"]), pinned=nxt)
                self._set_toast(tr("tui.toast.pinned") if nxt else tr("tui.toast.unpinned"))
                self._async_fetch_list()
            except AgydAPIError as exc:
                self._set_toast(str(exc))
        elif key in ("x", "X") and item["kind"] == "conv":
            conv = item["conv"]
            self.archive_conversation(str(conv["id"]), archived=not bool(conv.get("archived")))

    def _handle_input_key(self, stdscr: curses.window, key: Any) -> None:
        if key == "\n":  # Ctrl-J inserts newline cleanly (Enter is \r under curses.nonl())
            self.input_buf.insert_newline()
            return
        if key in ("\r", curses.KEY_ENTER):
            self._submit_input(stdscr, force_immediate=False)
            return
        if key in (curses.KEY_BACKSPACE, "\x7f", "\b", 127):
            self.input_buf.backspace()
            return
        if key == curses.KEY_DC:
            self.input_buf.delete_forward()
            return
        if key == "\x17":  # Ctrl-W delete word back
            self.input_buf.delete_word_back()
            return
        if key == curses.KEY_LEFT:
            self.input_buf.move_left()
            return
        if key == curses.KEY_RIGHT:
            self.input_buf.move_right()
            return
        if key == curses.KEY_UP:
            self.input_buf.move_up()
            return
        if key == curses.KEY_DOWN:
            self.input_buf.move_down()
            return
        if key == curses.KEY_HOME:
            self.input_buf.move_home()
            return
        if key in (curses.KEY_END, "\x05"):  # End / Ctrl-E
            if self.input_buf.is_empty:
                self.pin_bottom = True
            else:
                self.input_buf.move_end()
            return
        if key == "\x15":  # Ctrl-U clear line or buffer
            self.input_buf.clear_line_or_all()
            return
        if key == "\x0c":  # Ctrl-L redraw
            stdscr.clear()
            return
        if isinstance(key, str) and key.isprintable():
            self.input_buf.insert_text(key)
