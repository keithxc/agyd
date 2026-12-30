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
from .diaglog import log_event, resolve_log_path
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
from .term_gfx import (
    TerminalGraphicsCaps,
    detect_terminal_graphics,
    encode_erase_rects,
    encode_iterm2_place,
    encode_kitty_clear,
    encode_kitty_place,
    encode_kitty_transmit,
    encode_sixel_place,
    fit_image_cells,
    prepare_png_bytes,
)
from .theme import apply_theme, detect_neovim_theme
from .transcript import load_transcript_page_before, merge_hub_with_local_transcript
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
    action_open_markdown,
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
from .tui_popups import (
    coalesce_wheel_events,
    read_term_event,
    run_image_modal,
    run_picker_modal,
    set_before_modal_hook,
)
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
        self._known_pending_q_ids: set[str] = set()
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
        self.gfx_caps: TerminalGraphicsCaps = detect_terminal_graphics(probe_tty=False)
        self._frame_img_seq: int = 0
        self._img_version: int = 0
        self._last_gfx_slots: tuple[tuple[Any, ...], ...] = ()
        self._gfx_dirty: bool = False
        self._gfx_force_clearok: bool = False
        self._gfx_scroll_until: float = 0.0
        self._gfx_awaiting_settle: bool = False
        self._gfx_encode_pending: set[tuple[Any, ...]] = set()
        self._kitty_uploaded_ids: set[int] = set()
        self.chat_scroll = 0
        self.chat_max_scroll = 0
        self.pin_bottom = True
        self._last_chat_row_count = 0
        self._pending_prepend_prev_rows = 0
        self._extra_image_dirs: list[Path] = []
        self.input_buf = MultiLineInput()
        self._last_paste_at: float = 0.0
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
        # Probe native terminal graphics (Kitty/iTerm2/Sixel + cell pixel size) cleanly before curses init
        self.gfx_caps = detect_terminal_graphics(probe_tty=True)
        try:
            curses.wrapper(self._main)
            return 0
        finally:
            self._stop_sse()

    def _image_base_dirs(self) -> list[Path]:
        dirs: list[Path] = []
        for ed in reversed(getattr(self, "_extra_image_dirs", []) or []):
            if ed.is_dir() and ed not in dirs:
                dirs.append(ed)
        ws_path = str(self.detail.get("workspace_path") or "").strip()
        if ws_path:
            p = Path(ws_path).expanduser()
            if p.is_dir() and p not in dirs:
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
            from .media import decode_image_bytes, resolve_local_image_path

            raw_bytes: bytes | None = None
            suffix = Path(target.split("?", 1)[0]).suffix.lower() or ".png"
            local = resolve_local_image_path(target, base_dirs)
            if local is not None:
                try:
                    raw_bytes = local.read_bytes()
                    suffix = local.suffix.lower() or suffix
                except Exception:
                    raw_bytes = None
            elif target.startswith("/api/"):
                try:
                    raw_bytes = self.client.fetch_bytes(target)
                except Exception:
                    raw_bytes = None
            decoded = decode_image_bytes(raw_bytes, max_px=640, suffix=suffix) if raw_bytes else None
            with self._image_lock:
                self.image_cache.store_decoded(target, decoded, raw_bytes=raw_bytes if decoded is not None else None)
            # Pre-warm inline Retina PNG off-thread so Kitty/iTerm2 render is 0ms instant on arrival!
            if decoded is not None and self.gfx_caps.protocol in ("kitty", "iterm2"):
                png_entry = prepare_png_bytes(raw_bytes, decoded, max_px=1080)
                if png_entry is not None:
                    with self._image_lock:
                        self.image_cache.put_native_cached((target, "kitty_png", 1080), png_entry)
            with self._image_lock:
                self._img_version += 1
            self._gfx_dirty = True
            self.events.put(("image_ready", target))

        threading.Thread(target=_job, daemon=True).start()

    def render_inline_image(
        self,
        target: str,
        caption: str,
        width: int,
        *,
        allow_native: bool = True,
        max_cols: int | None = None,
        max_rows: int | None = None,
    ) -> list[RichLine]:
        """Render an embedded image inline using native HD graphics (Kitty/iTerm2/Sixel) or 2x2 Quadrant fallback."""
        raw = (target or "").strip()
        if not raw:
            return []
        clean_name = Path(raw.split("#", 1)[0].split("?", 1)[0]).name or caption or "image"
        lbl_name = caption if (caption and caption != clean_name) else clean_name
        if self.select_mode:
            txt = f"[🖼 {lbl_name}]"
            return [("muted", txt, [("muted", txt)])]

        use_native = allow_native and self.gfx_caps.is_native
        eff_cols = max(14, max_cols if max_cols is not None else min(width - 4, 76))
        eff_rows = max(4, max_rows if max_rows is not None else 20)
        with self._image_lock:
            loaded = self.image_cache.is_loaded(raw)
            dims = self.image_cache.get_source_dims(raw) if loaded else None
            grid = (
                None
                if use_native
                else (self.image_cache.get_grid(raw, max_cols=eff_cols, max_rows=eff_rows) if loaded else None)
            )

        if not loaded:
            self._async_load_image(raw)
            load_s = tr("tui.img.loading")
            txt = f"╭─ 🖼 {lbl_name}{load_s}"
            return [("accent", txt, [("code_bar", "╭─ "), ("accent", f"🖼 {lbl_name}"), ("muted", load_s)])]

        if dims is None or (not use_native and grid is None):
            txt = tr("tui.img.failed", name=lbl_name)
            return [("muted", txt, [("muted", txt)])]

        src_w, src_h = dims
        tag = f"img_preview:{raw}"
        proto_s = f" [{self.gfx_caps.badge}]" if use_native else ""
        hdr_spans: list[Span] = [
            ("code_bar", "╭─ "),
            ("accent", f"🖼 {lbl_name}"),
            ("muted", f" {src_w}×{src_h}{proto_s}"),
            ("green", tr("tui.img.zoom")),
        ]
        out: list[RichLine] = [(tag, "".join(t for _, t in hdr_spans), hdr_spans)]

        if use_native:
            cols, rows = fit_image_cells(
                src_w,
                src_h,
                max_cols=eff_cols,
                max_rows=eff_rows,
                cell_w_px=self.gfx_caps.cell_w_px,
                cell_h_px=self.gfx_caps.cell_h_px,
            )
            slot_id = self._frame_img_seq
            self._frame_img_seq += 1
            blank_line = " " * cols
            for sr in range(rows):
                slot_tag = f"img_slot:{slot_id}:{sr}:{rows}:{cols}:{raw}"
                line_spans: list[Span] = [("code_bar", "│ "), ("body", blank_line)]
                out.append((slot_tag, "│ " + blank_line, line_spans))
            bot = "╰" + "─" * min(max(8, cols + 2), max(8, width - 2))
            out.append(("code_bar", bot, [("code_bar", bot)]))
            return out

        assert grid is not None
        for row_spans in grid.span_rows:
            line_spans = [("code_bar", "│ ")] + list(row_spans)
            out.append((tag, "".join(t for _, t in line_spans), line_spans))
        bot = "╰" + "─" * min(max(8, grid.cols + 2), max(8, width - 2))
        out.append(("code_bar", bot, [("code_bar", bot)]))
        return out

    def _emit_native_image_payload(
        self,
        target: str,
        *,
        row: int,
        col: int,
        cols: int,
        vis_rows: int,
        clip_top: int,
        total_rows: int,
        placement_id: int,
        allow_async: bool = False,
        max_px: int = 1080,
    ) -> tuple[str, bool]:
        """Build native terminal escape sequence for one image slice.

        Returns `(escape_seq, is_ready)`. When `allow_async=True` and encoding is not yet cached,
        dispatches encoding on a background thread and returns `("", False)` so the UI never stutters.
        """
        proto = self.gfx_caps.protocol
        in_tmux = self.gfx_caps.in_tmux
        with self._image_lock:
            raw_bytes = self.image_cache.get_raw_bytes(target)
            decoded = self.image_cache.get_decoded(target)
            kitty_id = self.image_cache.get_kitty_id(target)
        if raw_bytes is None and decoded is None:
            return ("", True)

        crop_top = max(0.0, min(0.99, clip_top / float(max(1, total_rows))))
        crop_bot = max(crop_top + 0.01, min(1.0, (clip_top + vis_rows) / float(max(1, total_rows))))
        is_cropped = clip_top > 0 or vis_rows < total_rows

        def _spawn_encode(cache_key: tuple[Any, ...], builder: Callable[[], Any]) -> None:
            with self._image_lock:
                if cache_key in self._gfx_encode_pending:
                    return
                self._gfx_encode_pending.add(cache_key)

            def _job() -> None:
                val: Any = None
                try:
                    val = builder()
                except Exception:
                    val = None
                with self._image_lock:
                    self._gfx_encode_pending.discard(cache_key)
                    if val is not None:
                        self.image_cache.put_native_cached(cache_key, val)
                    self._img_version += 1
                self._gfx_dirty = True
                self.events.put(("image_ready", target))

            threading.Thread(target=_job, daemon=True).start()

        if proto == "kitty":
            png_key = (target, "kitty_png", max_px)
            # Separate Kitty ID for full-res lightbox so inline 1080px cache & lightbox 2048px don't collide
            eff_kitty_id = kitty_id if max_px <= 1200 else (kitty_id + 30000)
            with self._image_lock:
                png_entry = self.image_cache.get_native_cached(png_key)
            if png_entry is None:
                if allow_async:
                    _spawn_encode(png_key, lambda: prepare_png_bytes(raw_bytes, decoded, max_px=max_px))
                    return ("", False)
                png_entry = prepare_png_bytes(raw_bytes, decoded, max_px=max_px)
                if png_entry is None:
                    return ("", True)
                with self._image_lock:
                    self.image_cache.put_native_cached(png_key, png_entry)
            png_bytes, pw, ph = png_entry
            out_parts: list[str] = []
            if eff_kitty_id not in self._kitty_uploaded_ids:
                out_parts.append(encode_kitty_transmit(eff_kitty_id, png_bytes, in_tmux=in_tmux))
                self._kitty_uploaded_ids.add(eff_kitty_id)
            if is_cropped:
                sy = max(0, min(ph - 1, int(round(ph * crop_top))))
                sh = max(1, min(ph - sy, int(round(ph * (crop_bot - crop_top)))))
                out_parts.append(
                    encode_kitty_place(
                        eff_kitty_id,
                        placement_id,
                        row=row,
                        col=col,
                        cols=cols,
                        rows=vis_rows,
                        src_x=0,
                        src_y=sy,
                        src_w=pw,
                        src_h=sh,
                        in_tmux=in_tmux,
                    )
                )
            else:
                out_parts.append(
                    encode_kitty_place(
                        eff_kitty_id,
                        placement_id,
                        row=row,
                        col=col,
                        cols=cols,
                        rows=vis_rows,
                        in_tmux=in_tmux,
                    )
                )
            return ("".join(out_parts), True)

        if proto == "iterm2":
            it_key = (target, "iterm2", max_px, clip_top, vis_rows, total_rows)
            with self._image_lock:
                png_entry = self.image_cache.get_native_cached(it_key)
            if png_entry is None:
                if allow_async:
                    _spawn_encode(
                        it_key,
                        lambda: prepare_png_bytes(
                            raw_bytes,
                            decoded,
                            max_px=max_px,
                            crop_top_frac=crop_top,
                            crop_bot_frac=crop_bot,
                        ),
                    )
                    return ("", False)
                png_entry = prepare_png_bytes(
                    raw_bytes,
                    decoded,
                    max_px=max_px,
                    crop_top_frac=crop_top,
                    crop_bot_frac=crop_bot,
                )
                if png_entry is None:
                    return ("", True)
                with self._image_lock:
                    self.image_cache.put_native_cached(it_key, png_entry)
            png_bytes, _, _ = png_entry
            return (
                encode_iterm2_place(
                    png_bytes,
                    row=row,
                    col=col,
                    cols=cols,
                    rows=vis_rows,
                    preserve_aspect=not is_cropped,
                    in_tmux=in_tmux,
                ),
                True,
            )

        if proto == "sixel":
            px_w = cols * self.gfx_caps.cell_w_px
            px_h = vis_rows * self.gfx_caps.cell_h_px
            sx_key = (target, "sixel", px_w, px_h, clip_top, vis_rows, total_rows)
            with self._image_lock:
                cached_seq = self.image_cache.get_native_cached(sx_key)
            if cached_seq is None:
                def _build_sixel() -> str:
                    seq = encode_sixel_place(
                        raw_bytes,
                        decoded,
                        row=0,
                        col=0,
                        target_w=px_w,
                        target_h=px_h,
                        crop_top_frac=crop_top,
                        crop_bot_frac=crop_bot,
                        in_tmux=in_tmux,
                    )
                    return seq[6:] if seq.startswith("\x1b[1;1H") else seq

                if allow_async:
                    _spawn_encode(sx_key, _build_sixel)
                    return ("", False)
                cached_seq = _build_sixel()
                with self._image_lock:
                    self.image_cache.put_native_cached(sx_key, cached_seq)
            if not cached_seq:
                return ("", True)
            return (f"\x1b[{row + 1};{col + 1}H" + cached_seq, True)

        return ("", True)

    def _erase_last_slots(self, win: curses.window | None = None) -> None:
        """Immediately erase all previously drawn native graphics rects with zero screen flash."""
        proto = self.gfx_caps.protocol
        if proto == "kitty":
            try:
                sys.stdout.write("\x1b7" + encode_kitty_clear(free_data=False, in_tmux=self.gfx_caps.in_tmux) + "\x1b8")
                sys.stdout.flush()
            except Exception:
                pass
        elif proto in ("iterm2", "sixel") and self._last_gfx_slots:
            max_h = max_w = 0
            if win is not None:
                try:
                    max_h, max_w = win.getmaxyx()
                except Exception:
                    pass
            rects = [(int(s[1]), int(s[2]), int(s[3]), int(s[5])) for s in self._last_gfx_slots]
            erase_seq = encode_erase_rects(rects, pad_rows=2, pad_cols=2, max_h=max_h, max_w=max_w)
            if erase_seq:
                try:
                    sys.stdout.write("\x1b7" + erase_seq + "\x1b8")
                    sys.stdout.flush()
                except Exception:
                    pass

    def _clear_native_graphics(self, *, free_data: bool = False) -> None:
        if self.gfx_caps.protocol == "kitty":
            try:
                sys.stdout.write(encode_kitty_clear(free_data=free_data, in_tmux=self.gfx_caps.in_tmux))
                sys.stdout.flush()
            except Exception:
                pass
            if free_data:
                self._kitty_uploaded_ids.clear()
        elif self._last_gfx_slots:
            self._erase_last_slots()

    def _reset_page_graphics(self, *, clearok: bool = True) -> None:
        """Guarantee zero ghost pixels when switching conversations, archiving, or closing overlays."""
        if not self.gfx_caps.is_native:
            return
        self._erase_last_slots()
        self._last_gfx_slots = ()
        self._gfx_dirty = True
        self._gfx_awaiting_settle = False
        self._gfx_scroll_until = 0.0
        if clearok:
            self._gfx_force_clearok = True

    def _on_chat_scrolled(self, win: curses.window | None = None) -> None:
        """Keep scrolling silky-smooth: lockstep 45B moves for uploaded Kitty images; settle debounce for Sixel/iTerm2."""
        if not self.gfx_caps.is_native:
            return
        if self.gfx_caps.protocol == "kitty":
            # If all visible images are already uploaded in terminal RAM, move them in lockstep (zero blink, 45B/frame)!
            with self._image_lock:
                all_uploaded = bool(self._last_gfx_slots) and all(
                    self.image_cache.get_kitty_id(str(s[0])) in self._kitty_uploaded_ids
                    for s in self._last_gfx_slots
                )
            if all_uploaded:
                self._gfx_scroll_until = 0.0
                self._gfx_awaiting_settle = False
                return
            self._gfx_scroll_until = time.monotonic() + 0.06
            self._gfx_awaiting_settle = True
            return

        # Sixel / iTerm2 must re-transmit image bytes on move: erase immediately and redraw once scroll settles!
        self._gfx_scroll_until = time.monotonic() + 0.15
        self._gfx_awaiting_settle = True
        if self._last_gfx_slots:
            self._erase_last_slots(win)
            self._last_gfx_slots = ()
            self._gfx_dirty = True
            if win is not None:
                try:
                    win.touchwin()
                except Exception:
                    pass

    def _suspend_native_graphics(self, stdscr: curses.window) -> None:
        """Clear active native image overlays before any popup/dropdown opens so they never bleed through."""
        if not self.gfx_caps.is_native:
            return
        had_slots = bool(self._last_gfx_slots)
        self._erase_last_slots()
        self._last_gfx_slots = ()
        self._gfx_dirty = True
        if had_slots:
            try:
                stdscr.clearok(True)
                stdscr.touchwin()
                stdscr.refresh()
            except Exception:
                pass

    def _sync_native_graphics(self, win: curses.window | None, slots: list[dict[str, Any]]) -> None:
        """Flicker-free, scroll-debounced, off-thread differential sync of visible native HD images."""
        if not self.gfx_caps.is_native:
            if self._last_gfx_slots:
                self._clear_native_graphics(free_data=False)
                self._last_gfx_slots = ()
            return

        now = time.monotonic()
        if now < self._gfx_scroll_until:
            if self._last_gfx_slots:
                self._erase_last_slots()
                self._last_gfx_slots = ()
                self._gfx_dirty = True
            self._gfx_awaiting_settle = bool(slots)
            return
        self._gfx_awaiting_settle = False

        sig = tuple(
            (
                str(s["target"]),
                int(s["row"]),
                int(s["col"]),
                int(s["cols"]),
                int(s["clip_top"]),
                int(s["vis_rows"]),
                int(s["total_rows"]),
            )
            for s in slots
        )
        if sig == self._last_gfx_slots and not self._gfx_dirty:
            return

        had_prev = bool(self._last_gfx_slots)
        proto = self.gfx_caps.protocol
        if proto in ("iterm2", "sixel") and had_prev:
            # Explicitly overwrite previous Sixel/iTerm2 cells with spaces before repainting borders/text
            self._erase_last_slots(win)
            if win is not None:
                try:
                    win.touchwin()
                    win.refresh()
                except Exception:
                    pass

        if not slots:
            if proto == "kitty" and (had_prev or self._gfx_dirty):
                self._clear_native_graphics(free_data=False)
            self._last_gfx_slots = ()
            self._gfx_dirty = False
            return

        out_parts: list[str] = ["\x1b7"]
        if proto == "kitty":
            out_parts.append(encode_kitty_clear(free_data=False, in_tmux=self.gfx_caps.in_tmux))
        all_ready = True
        drawn_sig: list[tuple[Any, ...]] = []
        for pidx, s in enumerate(slots, start=1):
            chunk, ready = self._emit_native_image_payload(
                str(s["target"]),
                row=int(s["row"]),
                col=int(s["col"]),
                cols=int(s["cols"]),
                vis_rows=int(s["vis_rows"]),
                clip_top=int(s["clip_top"]),
                total_rows=int(s["total_rows"]),
                placement_id=pidx,
                allow_async=True,
            )
            if not ready:
                all_ready = False
            elif chunk:
                out_parts.append(chunk)
                drawn_sig.append(sig[pidx - 1])
        out_parts.append("\x1b8")

        try:
            if len(out_parts) > 2:
                sys.stdout.write("".join(out_parts))
                sys.stdout.flush()
        except Exception:
            pass
        self._last_gfx_slots = tuple(drawn_sig)
        self._gfx_dirty = not all_ready

    def open_image_lightbox(self, stdscr: curses.window, raw_target: str) -> None:
        """Open the full-screen HD image lightbox for any chat or Markdown artifact image."""
        if not raw_target:
            return
        sh, sw = stdscr.getmaxyx()
        max_c = max(20, int(sw * 0.86) - 6)
        max_r = max(8, int(sh * 0.84) - 5)
        with self._image_lock:
            dims = self.image_cache.get_source_dims(raw_target)
            grid = self.image_cache.get_grid(raw_target, max_cols=max_c, max_rows=max_r)
        if dims is None and grid is None:
            self._set_toast(tr("tui.toast.img_not_ready"), 2.5)
            return
        title = Path(raw_target.split("#", 1)[0].split("?", 1)[0]).name or "Image"
        native_draw = None
        native_clear = None
        lightbox_rect: list[tuple[int, int, int, int]] = []
        if self.gfx_caps.is_native and dims is not None:
            src_w, src_h = dims

            def _draw_lightbox(box_y: int, box_x: int, box_w: int, box_h: int) -> bool:
                cols, rows = fit_image_cells(
                    src_w,
                    src_h,
                    max_cols=box_w,
                    max_rows=box_h,
                    cell_w_px=self.gfx_caps.cell_w_px,
                    cell_h_px=self.gfx_caps.cell_h_px,
                )
                top_pad = max(0, (box_h - rows) // 2)
                left_pad = max(0, (box_w - cols) // 2)
                r0, c0 = box_y + top_pad, box_x + left_pad
                payload_seq, _ = self._emit_native_image_payload(
                    raw_target,
                    row=r0,
                    col=c0,
                    cols=cols,
                    vis_rows=rows,
                    clip_top=0,
                    total_rows=rows,
                    placement_id=999,
                    allow_async=False,
                    max_px=2048,
                )
                if not payload_seq:
                    return False
                lightbox_rect[:] = [(r0, c0, cols, rows)]
                try:
                    sys.stdout.write("\x1b7" + payload_seq + "\x1b8")
                    sys.stdout.flush()
                    return True
                except Exception:
                    return False

            def _clear_lightbox() -> None:
                if self.gfx_caps.protocol == "kitty":
                    self._clear_native_graphics(free_data=False)
                elif lightbox_rect:
                    try:
                        sys.stdout.write("\x1b7" + encode_erase_rects(lightbox_rect) + "\x1b8")
                        sys.stdout.flush()
                    except Exception:
                        pass
                lightbox_rect.clear()

            native_draw = _draw_lightbox
            native_clear = _clear_lightbox

        run_image_modal(
            stdscr,
            title,
            grid,
            native_draw=native_draw,
            native_clear=native_clear,
            src_dims=dims,
            proto_badge=self.gfx_caps.badge,
        )
        self._reset_page_graphics(clearok=True)

    def cycle_image_protocol(self, stdscr: curses.window) -> None:
        """Cycle image renderer mode (Kitty HD -> iTerm2 HD -> Sixel HD -> Quad) from the View menu."""
        order = ("kitty", "iterm2", "sixel", "quad")
        cur = self.gfx_caps.protocol
        nxt = order[(order.index(cur) + 1) % len(order)] if cur in order else "kitty"
        self._clear_native_graphics(free_data=True)
        self.gfx_caps = TerminalGraphicsCaps(
            protocol=nxt,
            cell_w_px=self.gfx_caps.cell_w_px,
            cell_h_px=self.gfx_caps.cell_h_px,
            in_tmux=self.gfx_caps.in_tmux,
            terminal_name=self.gfx_caps.terminal_name,
            auto_detected=self.gfx_caps.auto_detected,
        )
        self._last_gfx_slots = ()
        self._gfx_dirty = True
        try:
            stdscr.touchwin()
        except Exception:
            pass
        self._set_toast(tr("tui.toast.img_proto", proto=self.gfx_caps.badge), 3.0)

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
        self._reset_page_graphics(clearok=True)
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
        self._last_chat_row_count = 0
        self._pending_prepend_prev_rows = 0

    def _prepare_conv_switch(self, next_conv_id: str) -> None:
        """Immediately vacate stale archived/deleted right-pane messages while the next conversation loads."""
        nxt_meta = next((c for c in self.conversations if str(c.get("id") or "") == next_conv_id), {})
        self._stop_sse()
        self._reset_page_graphics(clearok=True)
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
        self._last_chat_row_count = 0
        self._pending_prepend_prev_rows = 0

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
                log_event("ERROR", "list", f"list_conversations failed: {exc}", exc=exc)
                self.events.put(("toast", tr("tui.toast.list_err", exc=exc)))

        threading.Thread(target=_job, daemon=True).start()

    def _async_open_conv(self, conv_id: str, *, restart_sse: bool = True) -> None:
        if not conv_id:
            return
        changed = conv_id != self.active_id
        self.active_id = conv_id
        self.unread_done_ids.discard(conv_id)
        if changed:
            self._prepare_conv_switch(conv_id)

        def _job() -> None:
            try:
                det = self.client.get_detail(conv_id, limit=40, approval_intercept=self.approval_intercept)
                self.events.put(("detail_ok", (det, restart_sse or changed)))
            except Exception as exc:
                log_event("ERROR", "open", f"get_detail conv={conv_id[:12]} failed: {exc}", exc=exc)
                self.events.put(("toast", tr("tui.toast.open_err", exc=exc)))

        threading.Thread(target=_job, daemon=True).start()

    def _async_load_older(self) -> None:
        cid = self.active_id
        if not cid or not self.has_more or self._loading_older or self.min_step <= 0:
            if not self.has_more:
                self._set_toast(tr("tui.toast.at_oldest"))
            return
        self._loading_older = True
        before = self.min_step
        use_local = self._is_loopback_hub()
        self._set_toast(tr("tui.toast.loading_older"), 2.0)

        def _job() -> None:
            try:
                if use_local:
                    local_page = load_transcript_page_before(cid, before_step=before, limit=40)
                    if local_page is not None and local_page.get("messages"):
                        self.events.put(("older_ok", (cid, local_page)))
                        return
                det = self.client.get_detail(cid, limit=40, before_step=before, approval_intercept=self.approval_intercept)
                self.events.put(("older_ok", (cid, det)))
            except Exception as exc:
                log_event("ERROR", "history", f"load_older conv={cid[:12]} before={before} failed: {exc}", exc=exc)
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

    def _latest_assistant_step(self) -> int:
        latest = 0
        for m in self.messages:
            if m.get("_optimistic"):
                continue
            if m.get("role") == "assistant":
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
        if q.get("interactive") and not q.get("desktop_blocking"):
            return False
        q_step = int(q.get("step_index") or 0)
        # Only a later assistant turn (not a queued user message) proves a blocking ask_question finished
        if q_step > 0 and self._latest_assistant_step() > q_step:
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
        latest_asst = self._latest_assistant_step()
        for idx, m in enumerate(self.messages):
            ask = m.get("ask_questions")
            if not isinstance(ask, dict):
                continue
            q_step = int(ask.get("step_index") or m.get("step_index") or 0)
            q_key = self._question_key(conv_id, {**ask, "step_index": q_step})
            is_live = bool(ask.get("interactive")) and not bool(ask.get("desktop_blocking"))
            superseded = q_step > 0 and latest_asst > q_step and not is_live
            should_be_answered = bool(ask.get("answered")) or superseded or bool(q_key and q_key in self._answered_questions)
            if should_be_answered and not ask.get("answered"):
                new_ask = dict(ask)
                new_ask["answered"] = True
                new_msg = dict(m)
                new_msg["ask_questions"] = new_ask
                self.messages[idx] = new_msg

    def _restore_question_unanswered(
        self,
        q_key: tuple[str, int, str] | None,
        orig_q: dict[str, Any] | None,
        *,
        mark_desktop_blocking: bool = False,
    ) -> None:
        """Roll back an optimistic question dismissal when Hub rejects/404s or Desktop is already blocking."""
        if q_key:
            self._answered_questions.discard(q_key)
        restored: dict[str, Any] | None = None
        if isinstance(orig_q, dict) and orig_q.get("questions"):
            restored = dict(orig_q)
            restored["answered"] = False
            if mark_desktop_blocking:
                restored["interactive"] = False
                restored["desktop_blocking"] = True
            self.active_question = restored
        for idx, m in enumerate(self.messages):
            ask = m.get("ask_questions")
            if not isinstance(ask, dict):
                continue
            q_step = int(ask.get("step_index") or m.get("step_index") or 0)
            mk = self._question_key(self.active_id, {**ask, "step_index": q_step})
            if q_key and mk == q_key:
                new_ask = dict(ask)
                new_ask["answered"] = False
                if mark_desktop_blocking:
                    new_ask["interactive"] = False
                    new_ask["desktop_blocking"] = True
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
        """Submit an ask_question answer ONLY when live PreToolUse interception is active."""
        if not answer_text.strip():
            return
        handoff = answer_text == "__AGYD_HANDOFF_DESKTOP__"
        is_live = bool(q.get("interactive")) and not bool(q.get("desktop_blocking"))
        if not handoff and not is_live:
            self._set_toast(tr("tui.toast.q_desktop_only"), 6.0)
            return
        orig_q = dict(q)
        q_key = self.mark_question_answered(q)
        if handoff:
            cid = self.active_id
            def _handoff_job() -> None:
                try:
                    self.client.answer_question(cid, handoff_to_desktop=True)
                    self.events.put(("toast", tr("tui.toast.q_handoff")))
                except Exception as exc:
                    log_event("ERROR", "ask", f"handoff conv={cid[:12]} failed: {exc}", exc=exc)
                    self.events.put(("sent_err", (str(exc), "", q_key, None, orig_q)))
            threading.Thread(target=_handoff_job, daemon=True).start()
            return
        self._async_send(
            answer_text,
            immediate=self.is_running,
            from_question=True,
            dismissed_q=q_key,
            question_obj=orig_q,
        )

    def _save_oversized_prompt_file(self, conv_id: str, text: str) -> Path | None:
        """Persist a long pasted prompt into the conversation scratch folder so AGY can read_file it losslessly."""
        ts = time.strftime("%Y%m%d-%H%M%S")
        candidates: list[Path] = []
        if conv_id and "/" not in conv_id and "\\" not in conv_id and ".." not in conv_id:
            brain_dir = Path.home() / ".gemini" / "antigravity" / "brain" / conv_id
            if brain_dir.is_dir():
                candidates.append(brain_dir / "scratch" / f"paste-{ts}.txt")
        candidates.append(resolve_log_path().parent / "pastes" / f"{conv_id[:12] or 'msg'}-{ts}.txt")
        for target in candidates:
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
                return target
            except OSError:
                continue
        return None

    @staticmethod
    def _build_oversized_wrapper(text: str, saved_path: Path, max_length: int) -> str:
        """Build a bounded prompt (<= max_length) referencing the full saved scratch file plus head/tail excerpt."""
        n_chars = len(text)
        n_lines = text.count("\n") + 1
        header = (
            f"[Long pasted input ({n_chars} chars, {n_lines} lines) exceeded Hub API {max_length}-char limit.\n"
            f"Full lossless content saved to: {saved_path}\n"
            f"Please call read_file on that path to inspect the complete text. Excerpt below:]\n\n"
        )
        sep = "\n\n... [middle omitted; see full file above] ...\n\n"
        budget = max(200, max_length - len(header) - len(sep) - 40)
        head_len = int(budget * 0.65)
        tail_len = max(80, budget - head_len)
        wrapped = f"{header}{text[:head_len].rstrip()}{sep}{text[-tail_len:].lstrip()}"
        if len(wrapped) > max_length:
            wrapped = wrapped[: max_length - 1]
        return wrapped

    def _async_send(
        self,
        text: str,
        *,
        immediate: bool = False,
        from_question: bool = False,
        dismissed_q: tuple[str, int, str] | None = None,
        question_obj: dict[str, Any] | None = None,
    ) -> None:
        cid = self.active_id
        if not cid or not text.strip():
            return
        if dismissed_q is None and self.active_question and self.active_question.get("interactive") and not self.active_question.get("desktop_blocking"):
            question_obj = dict(self.active_question)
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
        can_local_attach = self._is_loopback_hub()

        def _dispatch_once(payload_text: str) -> dict[str, Any]:
            if from_question:
                return self.client.answer_question(cid, answer=payload_text, model=model)
            return self.client.send_message(cid, payload_text, model=model)

        def _job() -> None:
            saved_notice = ""
            try:
                try:
                    res = _dispatch_once(text)
                except AgydAPIError as api_exc:
                    if (
                        api_exc.status_code == 422
                        and api_exc.max_length
                        and len(text) > api_exc.max_length
                        and can_local_attach
                    ):
                        saved = self._save_oversized_prompt_file(cid, text)
                        if saved is not None:
                            wrapped = self._build_oversized_wrapper(text, saved, api_exc.max_length)
                            log_event(
                                "WARN",
                                "send",
                                f"conv={cid[:12]} prompt {len(text)}>{api_exc.max_length} chars; saved full text to {saved} and retrying",
                            )
                            res = _dispatch_once(wrapped)
                            saved_notice = saved.name
                        else:
                            raise
                    else:
                        raise
                blocking = bool(isinstance(res, dict) and res.get("desktop_question_blocking"))
                resolved_q = bool(res.get("resolved_question", not blocking)) if isinstance(res, dict) else (not blocking)
                self.events.put(("sent_ok", (cid, immediate, from_question, blocking or (from_question and not resolved_q), saved_notice, dismissed_q, question_obj)))
            except Exception as exc:
                log_event(
                    "ERROR",
                    "send",
                    f"conv={cid[:12]} immediate={immediate} from_q={from_question} model={model or '<default>'} failed: {exc}",
                    detail=f"prompt_len={len(text)}\nprompt_preview={text[:300]}",
                    exc=exc,
                )
                self.events.put(("sent_err", (str(exc), "" if from_question else text, dismissed_q, dismissed_fb, question_obj)))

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
                cur_pending_q = {
                    str(c.get("id") or "")
                    for c in self.conversations
                    if c.get("has_pending_question") and c.get("id")
                }
                if self._list_initialized:
                    new_bg_q = [
                        c
                        for c in self.conversations
                        if str(c.get("id") or "") in (cur_pending_q - self._known_pending_q_ids)
                        and str(c.get("id") or "") != self.active_id
                    ]
                    if new_bg_q:
                        self._ring_bell()
                        first_q_title = str(new_bg_q[0].get("title") or new_bg_q[0].get("id", "")[:8])
                        self._set_toast(tr("tui.toast.bg_q_one", title=first_q_title), 8.0)
                self._known_pending_q_ids = cur_pending_q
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
                cid = str(det.get("id") or "")
                prev_msgs = list(self.messages) if not should_start_sse else []
                prev_min = int(self.min_step) if (not should_start_sse and prev_msgs) else None
                prev_has_more = bool(self.has_more) if (not should_start_sse and prev_msgs) else False
                self.detail = det
                hub_msgs = list(det.get("messages") or [])
                raw_min = int(det["min_step"]) if det.get("min_step") is not None else 0
                raw_more = bool(det.get("has_more"))
                if self._is_loopback_hub() and cid:
                    merged_msgs, merged_min, merged_more = merge_hub_with_local_transcript(
                        cid,
                        hub_msgs,
                        hub_min_step=raw_min,
                        hub_has_more=raw_more,
                    )
                else:
                    merged_msgs, merged_min, merged_more = hub_msgs, raw_min, raw_more
                # Preserve already-loaded older messages across background refreshes of the same conversation
                if prev_msgs and prev_min is not None and prev_min < merged_min:
                    new_keys = {(m.get("step_index"), m.get("role")) for m in merged_msgs}
                    kept_older = [
                        m
                        for m in prev_msgs
                        if not m.get("_optimistic")
                        and m.get("step_index") is not None
                        and int(m.get("step_index") or 0) < merged_min
                        and (m.get("step_index"), m.get("role")) not in new_keys
                    ]
                    if kept_older:
                        merged_msgs = kept_older + merged_msgs
                        merged_min = prev_min
                        merged_more = prev_has_more
                self.messages = merged_msgs
                self.steps = list(det.get("steps") or [])
                self.artifacts = list(det.get("artifacts") or [])
                self.models = list(det.get("models") or self.models)
                # Inherit this conversation's own Desktop model unless explicitly overridden in this session.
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
                self.max_step = max(
                    int(det.get("max_step") or 0),
                    max((int(m.get("step_index") or 0) for m in self.messages if not m.get("_optimistic")), default=0),
                )
                self.min_step = merged_min
                self.has_more = merged_more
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
                    if fresh:
                        self._pending_prepend_prev_rows = self._last_chat_row_count
                        self.messages = fresh + self.messages
                    if det.get("min_step") is not None:
                        self.min_step = int(det["min_step"])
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
                saved_notice = ""
                dismissed_q = None
                orig_q = None
                if len(payload) == 7:
                    _, immediate, from_question, blocking, saved_notice, dismissed_q, orig_q = payload
                elif len(payload) == 5:
                    _, immediate, from_question, blocking, saved_notice = payload
                elif len(payload) == 4:
                    _, immediate, from_question, blocking = payload
                elif len(payload) == 3:
                    _, immediate, from_question = payload
                else:
                    _, immediate = payload
                    from_question = False
                for m in self.messages:
                    if m.get("_optimistic"):
                        m["time_label"] = tr("tui.sent_now") if immediate else tr("tui.sent")
                if blocking and from_question:
                    # Do NOT keep a fake "✓ Answer submitted" card when Desktop is still blocking!
                    self._restore_question_unanswered(dismissed_q, orig_q, mark_desktop_blocking=True)
                    self._set_toast(tr("tui.toast.q_desktop_blocking"), 7.0)
                elif saved_notice:
                    self._set_toast(tr("tui.toast.sent_oversized", fname=saved_notice), 5.0)
                elif blocking:
                    self._set_toast(tr("tui.toast.q_desktop_blocking"), 6.0)
                elif from_question:
                    self._set_toast(tr("tui.toast.q_submitted"), 4.5)
                else:
                    self._set_toast(tr("tui.toast.injected") if immediate else tr("tui.toast.sent_desktop"), 2.5)
            elif kind == "sent_err":
                failed_text = ""
                orig_q = None
                if isinstance(payload, tuple) and len(payload) == 5:
                    err_msg, failed_text, dismissed_q, dismissed_fb, orig_q = payload
                elif isinstance(payload, tuple) and len(payload) == 4:
                    err_msg, failed_text, dismissed_q, dismissed_fb = payload
                elif isinstance(payload, tuple) and len(payload) == 3:
                    err_msg, dismissed_q, dismissed_fb = payload
                else:
                    err_msg, dismissed_q, dismissed_fb = str(payload), None, None
                self.messages = [m for m in self.messages if not m.get("_optimistic")]
                self.is_running = False
                if failed_text and failed_text.strip():
                    if self.input_buf.is_empty:
                        self.input_buf.set_text(failed_text)
                    elif not self.input_buf.history or self.input_buf.history[-1] != failed_text:
                        self.input_buf.history.append(failed_text)
                if dismissed_q:
                    self._restore_question_unanswered(
                        dismissed_q,
                        orig_q,
                        mark_desktop_blocking=("404" in err_msg or "Desktop" in err_msg or "桌面" in err_msg),
                    )
                    if self.active_id:
                        self._async_open_conv(self.active_id, restart_sse=False)
                if dismissed_fb:
                    self._dismissed_feedback_artifacts.discard(dismissed_fb)
                self._set_toast(tr("tui.toast.send_err", err=err_msg), 7.0)
        return dirty

    def _apply_sse(self, cid: str, evt: str, data: dict[str, Any]) -> None:
        if cid != self.active_id:
            return
        if evt == "state":
            was_running = self.is_running
            prev_apr = self.pending_approvals[0]["id"] if self.pending_approvals else ""
            prev_q_aid = (
                str(self.active_question.get("approval_id") or "")
                if isinstance(self.active_question, dict) and self.active_question.get("interactive")
                else ""
            )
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
            new_q_aid = (
                str(self.active_question.get("approval_id") or "")
                if isinstance(self.active_question, dict)
                and self.active_question.get("interactive")
                and not self.active_question.get("desktop_blocking")
                else ""
            )
            if self.pending_approvals and self.pending_approvals[0]["id"] != prev_apr:
                self._ring_bell()
                self._set_toast(tr("tui.toast.new_apr"), 6.0)
            elif new_q_aid and new_q_aid != prev_q_aid:
                self._ring_bell()
                self._set_toast(tr("tui.toast.new_q"), 6.0)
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
            set_before_modal_hook(lambda: self._suspend_native_graphics(stdscr))
            sys.stdout.write(_BRACKETED_PASTE_ON + _EXT_KEYS_ON + _MOUSE_ON_SEQ)
            sys.stdout.flush()
            log_event(
                "INFO",
                "session",
                f"agyd started url={self.client.config.base_url} gfx={self.gfx_caps.protocol}({self.gfx_caps.badge})",
            )
            self._async_fetch_list(self.initial_conv_id)

            while self._running:
                self._drain_events()
                if time.monotonic() - self._last_list_refresh > 8.0:
                    self._async_fetch_list()
                self._sync_term_title()
                render_tui(stdscr, self)
                poll_ms = 50 if self._gfx_awaiting_settle else 90
                stdscr.timeout(poll_ms)
                ev, val = read_term_event(stdscr, default_timeout=poll_ms)
                if ev == "NONE":
                    continue
                self._handle_event(stdscr, ev, val)
        finally:
            set_before_modal_hook(None)
            self._clear_native_graphics(free_data=True)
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
                ticks = coalesce_wheel_events(stdscr, "wheel_up", default_timeout=50 if self._gfx_awaiting_settle else 90)
                self.pin_bottom = False
                prev_s = self.chat_scroll
                self.chat_scroll = max(0, self.chat_scroll - 3 * ticks)
                if self.chat_scroll != prev_s:
                    self._on_chat_scrolled(stdscr)
                elif prev_s == 0 and self.has_more and not self._loading_older:
                    self._async_load_older()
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
                ticks = coalesce_wheel_events(stdscr, "wheel_down", default_timeout=50 if self._gfx_awaiting_settle else 90)
                prev_s = self.chat_scroll
                self.chat_scroll = min(self.chat_max_scroll, self.chat_scroll + 3 * ticks)
                if self.chat_scroll >= self.chat_max_scroll:
                    self.pin_bottom = True
                if self.chat_scroll != prev_s:
                    self._on_chat_scrolled(stdscr)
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
        elif action == "open_md":
            action_open_markdown(self, stdscr, str(payload or ""))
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
            self.open_image_lightbox(stdscr, str(payload or ""))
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
            prev_s = self.chat_scroll
            self.chat_scroll = max(0, self.chat_scroll - 5)
            if self.chat_scroll != prev_s:
                self._on_chat_scrolled(stdscr)
            return
        if ev == "ALT_DOWN":
            prev_s = self.chat_scroll
            self.chat_scroll = min(self.chat_max_scroll, self.chat_scroll + 5)
            if self.chat_scroll >= self.chat_max_scroll:
                self.pin_bottom = True
            if self.chat_scroll != prev_s:
                self._on_chat_scrolled(stdscr)
            return
        if ev == "PASTE":
            self.focus = "input"
            pasted_s = str(val or "")
            if pasted_s:
                self.input_buf.insert_text(pasted_s)
                self._last_paste_at = time.monotonic()
                n_lines = pasted_s.replace("\r\n", "\n").replace("\r", "\n").count("\n") + 1
                if n_lines >= 2:
                    self._set_toast(tr("tui.toast.pasted_lines", n=n_lines), 3.0)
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
            self._clear_native_graphics(free_data=False)
            self._last_gfx_slots = ()
            self._gfx_dirty = True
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
            prev_s = self.chat_scroll
            self.chat_scroll = max(0, self.chat_scroll - 12)
            if self.chat_scroll != prev_s:
                self._on_chat_scrolled(stdscr)
            if self.chat_scroll == 0 and self.has_more:
                self._async_load_older()
            return
        if key == curses.KEY_NPAGE:
            prev_s = self.chat_scroll
            self.chat_scroll = min(self.chat_max_scroll, self.chat_scroll + 12)
            if self.chat_scroll >= self.chat_max_scroll:
                self.pin_bottom = True
            if self.chat_scroll != prev_s:
                self._on_chat_scrolled(stdscr)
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
            # Guard against a stray trailing CR arriving milliseconds after a chunked SSH paste
            if self._last_paste_at > 0.0 and (time.monotonic() - self._last_paste_at) < 0.16:
                self.input_buf.insert_newline()
                self._last_paste_at = time.monotonic()
                return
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
            self._clear_native_graphics(free_data=False)
            self._last_gfx_slots = ()
            self._gfx_dirty = True
            return
        if isinstance(key, str) and key.isprintable():
            self.input_buf.insert_text(key)
