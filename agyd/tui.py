"""Full-screen split-pane Curses TUI synced in real time with mm4 Antigravity Desktop & Larum."""

from __future__ import annotations

import curses
import locale
import queue
import threading
import time
from typing import Any

from .client import AgydAPIError, AgydClient
from .tui_actions import (
    SLASH_OPTIONS,
    action_approval,
    action_artifacts,
    action_diff,
    action_new_conversation,
    action_pick_model,
    action_question,
    execute_command_or_send,
)
from .tui_popups import run_picker_modal
from .tui_render import init_colors, render_tui


class AgydTUI:
    def __init__(self, client: AgydClient, *, initial_conv_id: str = "") -> None:
        self.client = client
        self.initial_conv_id = initial_conv_id
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.bridge: dict[str, Any] = {}
        self.projects: list[dict[str, str]] = []
        self.models: list[dict[str, str]] = []
        self.conversations: list[dict[str, Any]] = []
        self.active_id: str = ""
        self.sidebar_idx: int = 0
        self.include_archived = False

        self.detail: dict[str, Any] = {}
        self.messages: list[dict[str, Any]] = []
        self.steps: list[dict[str, str]] = []
        self.artifacts: list[dict[str, Any]] = []
        self.pending_approvals: list[dict[str, Any]] = []
        self.active_question: dict[str, Any] | None = None
        self.mobile_approval_enabled = True
        self.is_running = False
        self.active_tool = ""
        self.max_step = 0
        self.selected_model = client.config.default_model

        self.focus = "input"  # "input" | "sidebar"
        self.show_sidebar = True
        self.show_thoughts = False
        self.chat_scroll = 0
        self.pin_bottom = True
        self.input_buf: list[str] = []
        self.input_cursor = 0
        self.toast = ""
        self.toast_until = 0.0
        self._sse_stop: threading.Event | None = None
        self._sse_thread: threading.Thread | None = None
        self._running = True

    def run(self) -> int:
        locale.setlocale(locale.LC_ALL, "")
        try:
            curses.wrapper(self._main)
            return 0
        finally:
            self._stop_sse()

    def _set_toast(self, msg: str, seconds: float = 3.0) -> None:
        self.toast = msg
        self.toast_until = time.monotonic() + seconds

    def _stop_sse(self) -> None:
        if self._sse_stop is not None:
            self._sse_stop.set()
            self._sse_stop = None

    def _start_sse(self, conv_id: str, after_step: int) -> None:
        self._stop_sse()
        if not conv_id:
            return
        stop = threading.Event()
        self._sse_stop = stop

        def _worker() -> None:
            cursor = after_step
            while not stop.is_set():
                try:
                    for evt, payload in self.client.stream_events(conv_id, after_step=cursor, stop_event=stop):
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
                    time.sleep(1.5)

        th = threading.Thread(target=_worker, daemon=True)
        self._sse_thread = th
        th.start()

    def _async_fetch_list(self, select_id: str = "") -> None:
        def _job() -> None:
            try:
                data = self.client.list_conversations(limit=40, include_archived=self.include_archived)
                self.events.put(("list_ok", (data, select_id)))
            except Exception as exc:
                self.events.put(("toast", f"拉取列表失败: {exc}"))

        threading.Thread(target=_job, daemon=True).start()

    def _async_open_conv(self, conv_id: str) -> None:
        if not conv_id:
            return
        self.active_id = conv_id
        self.pin_bottom = True

        def _job() -> None:
            try:
                det = self.client.get_detail(conv_id, limit=40)
                self.events.put(("detail_ok", det))
            except Exception as exc:
                self.events.put(("toast", f"加载对话失败: {exc}"))

        threading.Thread(target=_job, daemon=True).start()

    def _async_send(self, text: str) -> None:
        cid = self.active_id
        if not cid or not text.strip():
            return
        opt = {
            "role": "user",
            "text": text,
            "time_label": "发送中…",
            "date_label": "今天",
            "step_index": self.max_step + 9000,
            "_optimistic": True,
        }
        self.messages.append(opt)
        self.pin_bottom = True
        self.is_running = True
        model = self.selected_model

        def _job() -> None:
            try:
                self.client.send_message(cid, text, model=model)
                self.events.put(("sent_ok", cid))
            except Exception as exc:
                self.events.put(("sent_err", str(exc)))

        threading.Thread(target=_job, daemon=True).start()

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
                data, wanted = payload
                self.bridge = data.get("bridge") or {}
                self.projects = data.get("projects") or []
                self.conversations = data.get("conversations") or []
                target = wanted or self.active_id or self.initial_conv_id
                if target and any(c.get("id") == target for c in self.conversations):
                    self.sidebar_idx = next(i for i, c in enumerate(self.conversations) if c.get("id") == target)
                    if target != self.active_id or not self.detail:
                        self._async_open_conv(target)
                elif self.conversations:
                    self.sidebar_idx = min(self.sidebar_idx, len(self.conversations) - 1)
                    if not self.active_id:
                        self._async_open_conv(str(self.conversations[0]["id"]))
            elif kind == "detail_ok":
                det = payload
                if det.get("id") != self.active_id:
                    continue
                self.detail = det
                self.messages = list(det.get("messages") or [])
                self.steps = list(det.get("steps") or [])
                self.artifacts = list(det.get("artifacts") or [])
                self.models = list(det.get("models") or self.models)
                prev_apr = self.pending_approvals[0]["id"] if self.pending_approvals else ""
                self.pending_approvals = list(det.get("pending_approvals") or [])
                if self.pending_approvals and self.pending_approvals[0]["id"] != prev_apr:
                    curses.beep()
                self.active_question = det.get("active_question")
                self.mobile_approval_enabled = bool(det.get("mobile_approval_enabled", True))
                self.is_running = bool(det.get("is_running"))
                self.active_tool = str(det.get("active_tool") or "")
                self.max_step = int(det.get("max_step") or 0)
                self._start_sse(self.active_id, self.max_step)
            elif kind == "sse":
                self._apply_sse(*payload)
            elif kind == "sent_ok":
                for m in self.messages:
                    if m.get("_optimistic"):
                        m["time_label"] = "已送达"
                self._set_toast("已发送到 mm4 桌面 AGY", 2.0)
            elif kind == "sent_err":
                self.messages = [m for m in self.messages if not m.get("_optimistic")]
                self.is_running = False
                self._set_toast(f"发送失败: {payload}", 4.5)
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
                self.active_question = data.get("active_question")
            if "mobile_approval_enabled" in data:
                self.mobile_approval_enabled = bool(data.get("mobile_approval_enabled"))
            if self.pending_approvals and self.pending_approvals[0]["id"] != prev_apr:
                curses.beep()
                self._set_toast("⚠ 收到 AGY 操作确认请求，按 Ctrl-Y 处理", 5.0)
            if was_running and not self.is_running:
                self._async_open_conv(self.active_id)
                self._async_fetch_list()
        elif evt == "delta":
            incoming = data.get("messages") or []
            if any(m.get("role") == "user" for m in incoming):
                self.messages = [m for m in self.messages if not m.get("_optimistic")]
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

    def _main(self, stdscr: curses.window) -> None:
        if hasattr(curses, "set_escdelay"):
            curses.set_escdelay(25)
        curses.raw()  # Disable IXON/VDSUSP/VDISCARD so Ctrl-Q/Ctrl-Y/Ctrl-O reach the TUI
        try:
            init_colors()
            stdscr.keypad(True)
            stdscr.timeout(90)
            self._async_fetch_list(self.initial_conv_id)

            while self._running:
                self._drain_events()
                render_tui(stdscr, self)
                try:
                    key = stdscr.get_wch()
                except curses.error:
                    continue
                self._handle_key(stdscr, key)
        finally:
            curses.noraw()

    def _handle_key(self, stdscr: curses.window, key: Any) -> None:
        if key in ("\x11", "\x03"):  # Ctrl-Q / Ctrl-C
            self._running = False
            return
        if key == "\t":  # Tab
            if self.show_sidebar:
                self.focus = "sidebar" if self.focus == "input" else "input"
            return
        if key == "\x02":  # Ctrl-B
            self.show_sidebar = not self.show_sidebar
            if not self.show_sidebar:
                self.focus = "input"
            return
        if key == "\x0e":  # Ctrl-N
            action_new_conversation(self, stdscr)
            return
        if key == "\x04":  # Ctrl-D
            action_diff(self, stdscr)
            return
        if key == "\x01":  # Ctrl-A
            action_artifacts(self, stdscr)
            return
        if key == "\x0f":  # Ctrl-O
            action_pick_model(self, stdscr)
            return
        if key == "\x19":  # Ctrl-Y
            if self.pending_approvals:
                action_approval(self, stdscr)
            elif self.active_question and not self.active_question.get("answered"):
                action_question(self, stdscr)
            else:
                self._set_toast("当前无待确认或待选择弹窗")
            return
        if key == curses.KEY_PPAGE:
            self.pin_bottom = False
            self.chat_scroll = max(0, self.chat_scroll - 12)
            return
        if key == curses.KEY_NPAGE:
            self.chat_scroll += 12
            return
        if key == curses.KEY_END:
            self.pin_bottom = True
            return

        if self.focus == "sidebar":
            self._handle_sidebar_key(stdscr, key)
        else:
            self._handle_input_key(stdscr, key)

    def _handle_sidebar_key(self, stdscr: curses.window, key: Any) -> None:
        if not self.conversations:
            if key in ("n", "N"):
                action_new_conversation(self, stdscr)
            elif key in ("r", "R"):
                self._async_fetch_list()
            return
        if key in (curses.KEY_UP, "k"):
            self.sidebar_idx = (self.sidebar_idx - 1) % len(self.conversations)
        elif key in (curses.KEY_DOWN, "j"):
            self.sidebar_idx = (self.sidebar_idx + 1) % len(self.conversations)
        elif key in ("\n", "\r", curses.KEY_ENTER):
            cid = str(self.conversations[self.sidebar_idx]["id"])
            self._async_open_conv(cid)
            self.focus = "input"
        elif key in ("n", "N"):
            action_new_conversation(self, stdscr)
        elif key in ("r", "R"):
            self._async_fetch_list()
            self._set_toast("已刷新桌面会话列表")
        elif key in ("p", "P"):
            conv = self.conversations[self.sidebar_idx]
            nxt = not bool(conv.get("pinned"))
            try:
                self.client.update_conversation(str(conv["id"]), pinned=nxt)
                self._set_toast("已置顶" if nxt else "已取消置顶")
                self._async_fetch_list()
            except AgydAPIError as exc:
                self._set_toast(str(exc))
        elif key in ("x", "X"):
            conv = self.conversations[self.sidebar_idx]
            try:
                self.client.update_conversation(str(conv["id"]), archived=not bool(conv.get("archived")))
                self._set_toast("已切换归档状态")
                self._async_fetch_list()
            except AgydAPIError as exc:
                self._set_toast(str(exc))
        elif key in ("\x1b", 27):
            self.focus = "input"

    def _handle_input_key(self, stdscr: curses.window, key: Any) -> None:
        if key in ("\n", "\r", curses.KEY_ENTER):
            text = "".join(self.input_buf).strip()
            self.input_buf.clear()
            self.input_cursor = 0
            if not text:
                return
            if text == "/":
                chosen = run_picker_modal(stdscr, "快捷命令", SLASH_OPTIONS)
                if chosen:
                    execute_command_or_send(self, stdscr, chosen)
                return
            execute_command_or_send(self, stdscr, text)
            return
        if key in (curses.KEY_BACKSPACE, "\x7f", "\b", 127):
            if self.input_cursor > 0:
                self.input_buf.pop(self.input_cursor - 1)
                self.input_cursor -= 1
            return
        if key == curses.KEY_LEFT:
            self.input_cursor = max(0, self.input_cursor - 1)
            return
        if key == curses.KEY_RIGHT:
            self.input_cursor = min(len(self.input_buf), self.input_cursor + 1)
            return
        if key == "\x15":  # Ctrl-U clear line
            self.input_buf.clear()
            self.input_cursor = 0
            return
        if isinstance(key, str) and key.isprintable():
            self.input_buf.insert(self.input_cursor, key)
            self.input_cursor += 1
