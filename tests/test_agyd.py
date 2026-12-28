"""Unit & mock-Hub integration tests for agyd (config, CJK wrapping, HTTP/SSE client, CLI)."""

from __future__ import annotations

import json
import stat
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from agyd.cli import main as cli_main
from agyd.client import AgydClient
from agyd.config import AgydConfig, load_config, save_config
from agyd.formatters import (
    display_width,
    format_question_answers,
    render_chat_lines,
    truncate_width,
    wrap_cjk,
)


def test_config_persistence_and_precedence(tmp_path: Path, monkeypatch: Any) -> None:
    cfg_file = tmp_path / "agyd.json"
    monkeypatch.delenv("AGYD_HUB_URL", raising=False)
    monkeypatch.delenv("LARUM_HUB_URL", raising=False)
    monkeypatch.delenv("AGYD_API_TOKEN", raising=False)
    monkeypatch.delenv("LARUM_API_TOKEN", raising=False)

    saved = save_config(hub_url="http://192.0.2.10:8780", api_token="demo-token-123", default_model="gemini-4-neon-high", config_path=cfg_file)
    assert saved.base_url == "http://192.0.2.10:8780"
    assert saved.api_token == "demo-token-123"
    assert saved.default_model == "gemini-4-neon-high"
    assert stat.S_IMODE(cfg_file.stat().st_mode) == 0o600

    override = load_config(hub_url="127.0.0.1:9999/", api_token="cli-override", config_path=cfg_file)
    assert override.base_url == "http://127.0.0.1:9999"
    assert override.api_token == "cli-override"


def test_cjk_width_wrapping_and_formatters() -> None:
    assert display_width("abc") == 3
    assert display_width("你好") == 4
    assert display_width("a你b") == 4
    assert display_width(truncate_width("你好世界这是很长的标题", 8)) <= 8

    wrapped = wrap_cjk("你好世界ABCD测试换行功能", 8)
    assert len(wrapped) >= 2
    assert all(display_width(line) <= 8 for line in wrapped)

    ans_single = format_question_answers(
        [{"question": "Pick option", "options": ["(Recommended) Plan A", "Plan B"]}],
        {0: ["(Recommended) Plan A"]},
        {0: "add tests"},
    )
    assert ans_single == "I choose: Plan A; add tests"

    lines = render_chat_lines(
        [
            {"role": "user", "text": "检查代码", "time_label": "10:00", "date_label": "今天"},
            {
                "role": "assistant",
                "text": "完成",
                "blocks": [{"kind": "heading", "level": 2, "text": "结果"}, {"kind": "code", "lang": "py", "text": "x = 1"}],
                "tools": ["read_file"],
                "tool_details": [{"name": "read_file", "summary": "读取 app.py"}],
                "tool_count": 1,
                "artifacts": [{"path": "/tmp/plan.md", "filename": "plan.md", "summary": "改造计划", "request_feedback": True}],
                "ask_questions": {"answered": False, "questions": [{"question": "继续？", "options": ["是", "否"]}]},
                "time_label": "10:01",
            },
            {"role": "error", "text": "timeout", "error_code": 504, "time_label": "10:02"},
        ],
        width=60,
        show_thoughts=True,
    )
    joined = "\n".join(txt for _, txt in lines)
    assert "读取 app.py" in joined
    assert "plan.md" in joined
    assert "继续？" in joined
    assert "timeout" in joined


def test_client_rest_sse_and_cli_against_mock_hub(capsys: Any) -> None:
    recorded: list[tuple[str, str, dict[str, Any]]] = []

    class MockHub(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            assert self.headers.get("X-Larum-Token") == "test-tok"
            if self.path == "/api/v1/agy/status":
                self._send_json(200, {"sidecar_running": True, "can_send": True, "can_create": True, "hooks_installed": True, "has_ls_env": True})
            elif self.path.startswith("/api/v1/agy/conversations?"):
                self._send_json(
                    200,
                    {
                        "bridge": {"sidecar_running": True, "can_send": True},
                        "projects": [{"id": "proj-1", "name": "demo-app"}],
                        "conversations": [
                            {
                                "id": "conv-1111-2222",
                                "title": "示例桌面任务",
                                "workspace_label": "demo-app",
                                "is_running": False,
                                "pinned": True,
                                "pending_approval_count": 1,
                                "time_label": "刚刚",
                            }
                        ],
                    },
                )
            elif self.path.startswith("/api/v1/agy/conversations/conv-1111-2222/events"):
                body = (
                    ": ping\n\n"
                    "event: state\n"
                    "data: {\"is_running\":true,\"active_tool\":\"run_command\",\"pending_approvals\":[{\"id\":\"apr_1\",\"tool_name\":\"run_command\",\"summary\":\"pytest\"}]}\n\n"
                    "event: delta\n"
                    "data: {\"messages\":[{\"role\":\"assistant\",\"text\":\"单测全部通过\",\"step_index\":5}],\"max_step\":5}\n\n"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/api/v1/agy/conversations/conv-1111-2222/diff"):
                self._send_json(
                    200,
                    {
                        "available": True,
                        "repo_name": "demo-app",
                        "branch": "main",
                        "files_changed": 1,
                        "insertions": 3,
                        "deletions": 1,
                        "file_diffs": [{"path": "a.py", "additions": 3, "deletions": 1, "lines": [{"kind": "add", "text": "+ok"}]}],
                    },
                )
            elif self.path.startswith("/api/v1/agy/conversations/conv-1111-2222/artifact"):
                self._send_json(200, {"filename": "plan.md", "path": "/tmp/plan.md", "content": "# Plan\nOK", "blocks": []})
            elif self.path.startswith("/api/v1/agy/conversations/conv-1111-2222"):
                self._send_json(200, {"id": "conv-1111-2222", "title": "示例桌面任务", "messages": [], "max_step": 4, "is_running": False})
            else:
                self._send_json(404, {"detail": "not found"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            recorded.append(("POST", self.path, body))
            if self.path.endswith("/new"):
                self._send_json(200, {"ok": True, "conversation_id": "conv-new-9999"})
            else:
                self._send_json(200, {"ok": True})

    server = HTTPServer(("127.0.0.1", 0), MockHub)
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        client = AgydClient(AgydConfig(hub_url=base, api_token="test-tok"))

        assert client.status()["can_send"] is True
        assert client.list_conversations()["conversations"][0]["id"] == "conv-1111-2222"
        assert client.get_artifact("conv-1111-2222", "/tmp/plan.md")["filename"] == "plan.md"

        evts = list(client.stream_events("conv-1111-2222", after_step=4))
        assert len(evts) == 2
        assert evts[0][0] == "state" and evts[0][1]["pending_approvals"][0]["id"] == "apr_1"
        assert evts[1][0] == "delta" and evts[1][1]["messages"][0]["text"] == "单测全部通过"

        assert client.resolve_approval("apr_1", decision="allow", always_allow_tool=True)["ok"] is True
        assert client.send_message("conv-1111-2222", "继续推进", model="gemini-4-neon-high")["ok"] is True
        assert client.create_conversation("新建任务", project_id="proj-1")["conversation_id"] == "conv-new-9999"
        assert client.update_conversation("conv-1111-2222", pinned=False, title="新标题")["ok"] is True
        assert client.delete_conversation("conv-1111-2222")["ok"] is True

        # CLI smoke checks
        assert cli_main(["--url", base, "--token", "test-tok", "ls"]) == 0
        out_ls = capsys.readouterr().out
        assert "示例桌面任务" in out_ls

        assert cli_main(["--url", base, "--token", "test-tok", "doctor"]) == 0
        assert cli_main(["--url", base, "--token", "test-tok", "diff", "1"]) == 0
        out_diff = capsys.readouterr().out
        assert "demo-app" in out_diff and "+ok" in out_diff
    finally:
        server.shutdown()
        server.server_close()


def test_multiline_input_history_paste_and_cursor() -> None:
    from agyd.input_buf import MultiLineInput

    buf = MultiLineInput()
    buf.insert_text("第一行")
    buf.insert_newline()
    buf.insert_text("第二行abc")
    assert buf.text == "第一行\n第二行abc"
    assert (buf.row, buf.col) == (1, 6)

    # Cursor movement across lines & backspace merge
    buf.move_left()
    buf.move_left()
    buf.move_up()
    assert buf.row == 0 and buf.col == 3
    buf.move_down()
    buf.move_home()
    buf.backspace()
    assert buf.text == "第一行第二行abc"
    assert buf.row == 0 and buf.col == 3

    # Trailing backslash newline continuation
    buf.clear()
    buf.insert_text("hello\\")
    assert buf.trailing_backslash_continue() is True
    buf.insert_text("world")
    assert buf.text == "hello\nworld"

    # Multi-line bracketed paste preserves newlines
    buf.clear()
    buf.insert_text("a\nb\nc")
    assert buf.lines == ["a", "b", "c"]
    vis, crow, ccol, start_r = buf.visible_slice(20, max_rows=5)
    assert vis == ["a", "b", "c"] and crow == 2 and ccol == 1 and start_r == 0

    # History recall when on top line
    buf.record_history("first cmd")
    buf.record_history("second cmd")
    buf.clear()
    buf.move_up()
    assert buf.text == "second cmd"
    buf.move_up()
    assert buf.text == "first cmd"
    buf.move_down()
    assert buf.text == "second cmd"


def test_project_grouping_folder_creation_and_themes(tmp_path: Path) -> None:
    from agyd.projects import OTHER_GROUP_ID, PINNED_GROUP_ID, build_sidebar_rows, create_local_project, scan_local_projects
    from agyd.theme import THEMES, normalize_theme_name

    # Theme normalization matches standard Neovim colorschemes
    assert normalize_theme_name("tokyonight-storm") == "tokyonight-night"
    assert normalize_theme_name("catppuccin-mocha") == "catppuccin"
    assert normalize_theme_name("kanagawa-wave") == "kanagawa"
    assert len(THEMES) >= 6

    # Local project creation (including create_dir=True) and deduplication
    proj_dir = tmp_path / "projects"
    folder = tmp_path / "new-app"
    created = create_local_project(str(folder), name="new-app", create_dir=True, projects_dir=proj_dir)
    assert created["ok"] is True and created["created"] is True
    assert folder.is_dir()
    pid = created["project"]["id"]
    dup = create_local_project(str(folder), projects_dir=proj_dir)
    assert dup["created"] is False and dup["project"]["id"] == pid

    scanned = scan_local_projects(proj_dir)
    assert any(p["id"] == pid and p["workspace_path"] == str(folder.resolve()) for p in scanned)

    # Sidebar tree groups: Pinned -> Workspace Folders -> Other/Automations
    convs = [
        {"id": "c-pin", "title": "Pinned Task", "project_id": pid, "workspace_label": "new-app", "pinned": True, "updated_at": "2026-12-25T01:00:00Z"},
        {"id": "c-app", "title": "App Work", "project_id": pid, "workspace_label": "new-app", "pinned": False, "is_running": True, "updated_at": "2026-12-25T02:00:00Z"},
        {"id": "c-auto", "title": "Cron Patrol", "project_id": "outside-of-project", "workspace_label": "Outside of Project", "pinned": False, "updated_at": "2026-12-25T00:30:00Z"},
    ]
    rows = build_sidebar_rows(convs, scanned, collapsed_groups={OTHER_GROUP_ID})
    group_ids = [r["group_id"] for r in rows if r["kind"] == "group"]
    assert group_ids == [PINNED_GROUP_ID, pid, OTHER_GROUP_ID]
    visible_conv_ids = [r["conv"]["id"] for r in rows if r["kind"] == "conv"]
    assert "c-pin" in visible_conv_ids and "c-app" in visible_conv_ids and "c-auto" not in visible_conv_ids


def test_running_queue_send_now_and_approval_interception() -> None:
    from agyd.tui import AgydTUI
    from agyd.tui_actions import action_send_now, execute_command_or_send

    sent: list[tuple[str, bool]] = []
    resolved: list[tuple[str, str, bool]] = []

    class DummyClient:
        config = AgydConfig()

        def resolve_approval(self, aid: str, *, decision: str, reason: str = "", always_allow_tool: bool = False) -> dict[str, Any]:
            resolved.append((aid, decision, always_allow_tool))
            return {"ok": True}

    app = AgydTUI(DummyClient())  # type: ignore[arg-type]
    app.active_id = "conv-1"
    app.is_running = True
    app._async_send = lambda text, *, immediate=False: sent.append((text, immediate))  # type: ignore[method-assign]

    # 1) When running, normal submit queues message instead of firing blindly
    execute_command_or_send(app, None, "下一轮做这个")  # type: ignore[arg-type]
    assert app.queued_messages == ["下一轮做这个"]
    assert sent == []

    # 2) Clicking [立即发送] / Ctrl-G immediately dispatches the queued message
    action_send_now(app)
    assert app.queued_messages == []
    assert sent == [("下一轮做这个", True)]

    # 3) Typing 'Y' while approval pending intercepts as Allow instead of sending chat text 'Y'!
    app.pending_approvals = [{"id": "apr_99", "tool_name": "run_command", "summary": "pytest"}]
    execute_command_or_send(app, None, "Y")  # type: ignore[arg-type]
    assert resolved == [("apr_99", "allow", False)]
    assert app.pending_approvals == []
    assert len(sent) == 1

    # 4) Default approval_intercept is False (Turbo pass-through) and toggles cleanly
    assert app.approval_intercept is False


def test_desktop_permission_preset_reader(tmp_path: Path) -> None:
    from agyd.projects import read_desktop_permission_preset

    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"userSettings": {"permissionPreset": "AGENT_PERMISSION_PRESET_TURBO"}}), encoding="utf-8")
    assert read_desktop_permission_preset(cfg) == "AGENT_PERMISSION_PRESET_TURBO"
    cfg.write_text(json.dumps({"userSettings": {"permissionPreset": "AGENT_PERMISSION_PRESET_AUTO"}}), encoding="utf-8")
    assert read_desktop_permission_preset(cfg) == "AGENT_PERMISSION_PRESET_AUTO"


def test_ui_state_memory_and_conversation_model_inheritance(tmp_path: Path) -> None:
    from agyd.tui import AgydTUI

    cfg_path = tmp_path / "agyd.json"
    saved = save_config(
        default_model="gemini-4-neon-xhigh",
        theme="catppuccin",
        approval_intercept=False,
        last_conv_id="conv-prev",
        last_project_id="proj-agyd",
        show_thoughts=True,
        show_todo_expanded=True,
        collapsed_groups=["__other__", "proj-old"],
        config_path=cfg_path,
    )
    assert saved.default_model == "gemini-4-neon-xhigh"
    assert saved.last_conv_id == "conv-prev"
    assert saved.last_project_id == "proj-agyd"
    assert saved.show_thoughts is True and saved.show_todo_expanded is True
    assert set(saved.collapsed_groups or ()) == {"__other__", "proj-old"}

    class DummyClient:
        config = saved

    app = AgydTUI(DummyClient())  # type: ignore[arg-type]
    assert app.remembered_model == "gemini-4-neon-xhigh"
    assert app.theme_name == "catppuccin"
    assert app.show_thoughts is True and app.show_todo_expanded is True
    assert "proj-old" in app.collapsed_groups

    # Opening an existing conversation with its own Desktop model inherits THAT conversation's model
    app.active_id = "conv-carbon"
    app.events.put(
        (
            "detail_ok",
            (
                {
                    "id": "conv-carbon",
                    "title": "Carbon Task",
                    "model": "gemini-4-carbon-high",
                    "model_short": "Gemini Carbon High",
                    "messages": [],
                },
                False,
            ),
        )
    )
    app._drain_events()
    assert app.selected_model == "gemini-4-carbon-high"

    # Opening a conversation with no model falls back to remembered_model
    app.active_id = "conv-empty"
    app.events.put(("detail_ok", ({"id": "conv-empty", "title": "New", "model": "", "messages": []}, False)))
    app._drain_events()
    assert app.selected_model == "gemini-4-neon-xhigh"


def test_osc52_clipboard_and_copy_targets() -> None:
    import base64

    from agyd.clipboard import build_osc52_sequence

    seq = build_osc52_sequence("你好 agyd")
    assert seq.startswith("\x1b]52;c;") and seq.endswith("\x07")
    decoded = base64.b64decode(seq[len("\x1b]52;c;") : -1]).decode("utf-8")
    assert decoded == "你好 agyd"

    tmux_seq = build_osc52_sequence("hi", in_tmux=True)
    assert tmux_seq.startswith("\x1bPtmux;\x1b\x1b]52;c;") and tmux_seq.endswith("\x1b\\")

    targets: dict[str, tuple[str, str]] = {}
    lines = render_chat_lines(
        [
            {"role": "user", "step_index": 1, "text": "写一段代码"},
            {
                "role": "assistant",
                "step_index": 2,
                "text": "如下：\n```py\nprint('ok')\n```",
                "blocks": [{"kind": "code", "lang": "py", "text": "print('ok')"}],
            },
        ],
        width=70,
        copy_targets=targets,
    )
    tags = [t for t, _ in lines]
    assert any(t.startswith("copy_agy:") for t in tags)
    assert any(t.startswith("copy_code:") for t in tags)
    assert any(raw == "print('ok')" for _, raw in targets.values())


def test_sgr_1006_wide_terminal_mouse_parsing() -> None:
    from agyd.tui_popups import read_term_event

    class FakeWin:
        def __init__(self, seq: list[str]) -> None:
            self.seq = list(seq)

        def get_wch(self) -> str:
            if not self.seq:
                raise __import__("curses").error()
            return self.seq.pop(0)

        def nodelay(self, flag: bool) -> None:
            pass

        def timeout(self, ms: int) -> None:
            pass

    # SGR 1006 left click at column 196 (1-indexed), row 1 (top bar right edge!)
    ev, val = read_term_event(FakeWin(list("\x1b[<0;196;1M")))  # type: ignore[arg-type]
    assert ev == "MOUSE" and val == (195, 0, "left")

    # SGR 1006 release is ignored (avoids double-trigger)
    ev2, _ = read_term_event(FakeWin(list("\x1b[<0;196;1m")))  # type: ignore[arg-type]
    assert ev2 == "NONE"

    # SGR 1006 wheel up/down at col 240
    assert read_term_event(FakeWin(list("\x1b[<64;240;18M"))) == ("MOUSE", (239, 17, "wheel_up"))  # type: ignore[arg-type]
    assert read_term_event(FakeWin(list("\x1b[<65;240;18M"))) == ("MOUSE", (239, 17, "wheel_down"))  # type: ignore[arg-type]


def test_live_tools_role_renders_in_chat_lines() -> None:
    msgs = [
        {
            "role": "tools",
            "step_index": 7,
            "tools": ["read_file", "run_command"],
            "tool_count": 2,
            "tool_details": [{"name": "run_command", "summary": "pytest"}],
            "thinking": "Analyzing root cause before applying patch.",
            "artifacts": [{"filename": "plan.md", "request_feedback": True}],
            "time_label": "进行中",
        }
    ]
    collapsed = render_chat_lines(msgs, width=70, show_thoughts=False)
    assert any(tag == "thought_toggle:tools:7" for tag, _ in collapsed)
    assert "Analyzing root cause" not in "\n".join(txt for _, txt in collapsed)

    expanded = render_chat_lines(msgs, width=70, show_thoughts=False, expanded_thoughts={"tools:7"})
    joined = "\n".join(txt for _, txt in expanded)
    assert "进行中" in joined and "run_command" in joined and "plan.md" in joined
    assert "Analyzing root cause" in joined


def test_run_completion_indicators_active_and_background(tmp_path: Path, monkeypatch: Any) -> None:
    import time
    from agyd.projects import build_sidebar_rows
    from agyd.tui import AgydTUI, format_elapsed

    assert format_elapsed(0.2) == "<1s"
    assert format_elapsed(18.7) == "18s"
    assert format_elapsed(125.0) == "2m05s"
    assert format_elapsed(3900.0) == "1h05m"

    client = AgydClient(AgydConfig(hub_url="http://127.0.0.1:8780", config_path=tmp_path / "cfg.json"))
    app = AgydTUI(client)
    bells: list[int] = []
    monkeypatch.setattr(app, "_ring_bell", lambda: bells.append(1))
    monkeypatch.setattr(app, "_async_open_conv", lambda cid, restart_sse=True: app.unread_done_ids.discard(cid))
    monkeypatch.setattr(app, "_async_fetch_list", lambda select_id="": None)

    # 1) Active conversation transitions from running -> done via SSE state
    app.active_id = "conv-active"
    app.is_running = True
    app.run_started_at = time.monotonic() - 14.0
    app.messages = [{"role": "assistant", "text": "已完成修改", "step_index": 3}]
    app._apply_sse("conv-active", "state", {"is_running": False, "active_tool": ""})

    assert app.completed_info is not None
    assert app.completed_info["conv_id"] == "conv-active"
    assert app.completed_info["is_error"] is False
    assert app.completed_info["elapsed_str"].endswith("s")
    assert "finished" in app.toast
    assert len(bells) == 1

    # Calling _on_active_run_finished again immediately does not double-ring
    app._on_active_run_finished("conv-active")
    assert len(bells) == 1

    # 2) Background conversation transitions running -> done across list_ok updates
    proj_list = [{"id": "p1", "name": "agyd", "is_git": True, "is_system": False}]
    app.events.put(
        (
            "list_ok",
            (
                {
                    "bridge": {"can_send": True},
                    "projects": proj_list,
                    "conversations": [
                        {"id": "conv-active", "title": "当前对话", "project_id": "p1", "is_running": False},
                        {"id": "conv-bg", "title": "后台打包任务", "project_id": "p1", "is_running": True},
                    ],
                },
                "",
            ),
        )
    )
    app._drain_events()
    assert app.unread_done_ids == set()

    app.events.put(
        (
            "list_ok",
            (
                {
                    "bridge": {"can_send": True},
                    "projects": proj_list,
                    "conversations": [
                        {"id": "conv-active", "title": "当前对话", "project_id": "p1", "is_running": False},
                        {"id": "conv-bg", "title": "后台打包任务", "project_id": "p1", "is_running": False},
                    ],
                },
                "",
            ),
        )
    )
    app._drain_events()
    assert "conv-bg" in app.unread_done_ids
    assert len(bells) == 2
    assert "Background done" in app.toast

    # Folder group carries done_count so even collapsed folders show ✓1
    rows = build_sidebar_rows(app.conversations, app.projects, set(), active_conv_id="conv-active", done_ids=app.unread_done_ids)
    grp = next(r for r in rows if r["kind"] == "group" and r["group_id"] == "p1")
    assert grp["done_count"] == 1

    # Opening the completed background conversation clears its unread-done badge
    app._async_open_conv("conv-bg")
    assert "conv-bg" not in app.unread_done_ids


def test_silex_markdown_spans_tables_alerts_and_code_highlight() -> None:
    from agyd.markdown import highlight_code_line, parse_inline_spans, render_markdown_document

    spans = parse_inline_spans("Check **bold**, `code`, ~~old~~, ==hi==, [app.py](file:///tmp/app.py), [web](https://example.com)")
    joined_txt = "".join(t for _, t in spans)
    assert "**" not in joined_txt and "`" not in joined_txt and "file://" not in joined_txt
    styles = {st for st, _ in spans}
    assert {"bold", "ic", "strike", "highlight", "file", "link"}.issubset(styles)

    md = (
        "# Title\n\n"
        "> [!WARNING] Watch out\n"
        "> Careful with **pipes**\n\n"
        "- [x] Done task\n"
        "- [ ] Open task\n\n"
        "| Name | Status |\n"
        "| --- | --- |\n"
        "| `agyd` | **OK** |\n\n"
        "```python\n"
        "def run(n=42):\n"
        "    # greet\n"
        "    return 'ok'\n"
        "```\n"
    )
    rows = render_markdown_document(md, width=64, copy_targets={}, msg_prefix="m1")
    all_text = "\n".join(plain for _, plain, _ in rows)
    assert "━━━" in all_text
    assert "⚠ WARNING" in all_text
    assert "☑ Done task" in all_text
    assert "☐ Open task" in all_text
    assert "┌" in all_text and "┼" in all_text and "└" in all_text
    assert "**OK**" not in all_text and "`agyd`" not in all_text

    toks = highlight_code_line("def foo(x=10): # note 'hi'", "python")
    tok_styles = {st for st, _ in toks}
    assert {"code_kw", "code_num", "code_comment"}.issubset(tok_styles)


def test_quadrant_inline_image_decoder_and_markdown_embed(tmp_path: Path) -> None:
    import struct
    from agyd.markdown import render_markdown_document
    from agyd.media import ImagePreviewCache, decode_image_bytes, render_quadrant_grid

    # Construct a minimal 4x4 24-bit top-down BMP: top 2 rows bright red, bottom 2 rows bright blue
    w, h = 4, 4
    row_stride = ((w * 3 + 3) // 4) * 4
    pixel_data = bytearray()
    for y in range(h):
        bgr = bytes([0, 0, 255]) if y < 2 else bytes([255, 0, 0])
        row = bgr * w + b"\x00" * (row_stride - w * 3)
        pixel_data.extend(row)
    file_size = 54 + len(pixel_data)
    bmp_header = struct.pack("<2sIHHI", b"BM", file_size, 0, 0, 54)
    dib_header = struct.pack("<IiiHHIIiiII", 40, w, -h, 1, 24, 0, len(pixel_data), 2835, 2835, 0, 0)
    bmp_bytes = bmp_header + dib_header + bytes(pixel_data)

    img_file = tmp_path / "split.bmp"
    img_file.write_bytes(bmp_bytes)

    decoded = decode_image_bytes(bmp_bytes)
    assert decoded is not None and decoded.width == 4 and decoded.height == 4

    grid = render_quadrant_grid(decoded, max_cols=8, max_rows=2)
    assert grid.rows >= 2 and grid.cols >= 4
    all_styles = [st for r in grid.span_rows for st, _ in r]
    assert all(st.startswith("px:") for st in all_styles)
    assert len(set(all_styles)) >= 2  # Distinct red vs blue xterm-256 cells

    cache = ImagePreviewCache()
    loaded = cache.load_sync(str(img_file))
    assert loaded is not None
    rendered = render_markdown_document(
        f"Look:\n![demo]({img_file})\n",
        width=48,
        image_renderer=lambda u, alt, mw: [
            (f"img_preview:{u}", f"🖼 {alt}", [("accent", f"🖼 {alt}")]),
            *[(f"img_preview:{u}", "".join(t for _, t in r), r) for r in (cache.get_grid(u, 16, 4).span_rows if cache.get_grid(u, 16, 4) else [])],
        ],
    )
    assert any(tag.startswith("img_preview:") for tag, _, _ in rendered)


def test_automations_and_other_folders_are_separated() -> None:
    from agyd.projects import AUTOMATIONS_GROUP_ID, OTHER_GROUP_ID, build_sidebar_rows

    projects = [
        {"id": "p-app", "name": "agyd", "is_git": True, "is_system": False},
        {"id": "p-auto", "name": "daily-x-ops-radar", "is_git": False, "is_system": True},
        {"id": "outside-of-project", "name": "Outside of Project", "is_git": False, "is_system": True},
    ]
    convs = [
        {"id": "c-proj", "title": "Fix TUI", "project_id": "p-app", "updated_at": "2026-12-25T10:00:00Z"},
        {"id": "c-auto1", "title": "X Ops", "project_id": "p-auto", "workspace_label": "daily-x-ops-radar", "updated_at": "2026-12-25T09:00:00Z"},
        {"id": "c-auto2", "title": "Run the scheduled Daily Social Matrix", "project_id": "", "workspace_label": "mygit", "updated_at": "2026-12-25T08:00:00Z"},
        {"id": "c-other", "title": "Quick ad-hoc question", "project_id": "", "workspace_label": "", "updated_at": "2026-12-25T07:00:00Z"},
    ]
    rows = build_sidebar_rows(convs, projects, set())
    groups = {r["group_id"]: r for r in rows if r["kind"] == "group"}
    assert "p-app" in groups
    assert AUTOMATIONS_GROUP_ID in groups and groups[AUTOMATIONS_GROUP_ID]["label"] == "Automations"
    assert groups[AUTOMATIONS_GROUP_ID]["count"] == 2
    assert OTHER_GROUP_ID in groups and groups[OTHER_GROUP_ID]["label"] == "Other"
    assert groups[OTHER_GROUP_ID]["count"] == 1

    auto_cids = [r["conv"]["id"] for r in rows if r["kind"] == "conv" and r["group_id"] == AUTOMATIONS_GROUP_ID]
    other_cids = [r["conv"]["id"] for r in rows if r["kind"] == "conv" and r["group_id"] == OTHER_GROUP_ID]
    assert set(auto_cids) == {"c-auto1", "c-auto2"}
    assert other_cids == ["c-other"]


def test_archive_switches_right_pane_and_keeps_sidebar_scroll_steady(tmp_path: Path, monkeypatch: Any) -> None:
    from agyd.tui import AgydTUI

    client = AgydClient(AgydConfig(hub_url="http://127.0.0.1:8780", config_path=tmp_path / "cfg.json"))
    app = AgydTUI(client)
    app.collapsed_groups = set()
    app.layout_info["sidebar_vis_rows"] = 4
    monkeypatch.setattr(app, "_is_loopback_hub", lambda: False)

    archived_calls: list[tuple[str, bool | None]] = []
    opened: list[str] = []
    fetched: list[str] = []

    monkeypatch.setattr(
        client,
        "update_conversation",
        lambda cid, **kw: archived_calls.append((cid, kw.get("archived"))) or {"ok": True},
    )

    def _fake_open(cid: str, restart_sse: bool = True) -> None:
        opened.append(cid)
        app.active_id = cid

    monkeypatch.setattr(app, "_async_open_conv", _fake_open)
    monkeypatch.setattr(app, "_async_fetch_list", lambda select_id="": fetched.append(select_id))

    app.projects = [
        {"id": "p1", "name": "alpha", "is_git": True, "is_system": False},
        {"id": "p2", "name": "beta", "is_git": True, "is_system": False},
    ]
    app.conversations = [
        {"id": "c1", "title": "A1", "project_id": "p1", "updated_at": "2026-12-25T10:00:00Z"},
        {"id": "c2", "title": "A2", "project_id": "p1", "updated_at": "2026-12-25T09:00:00Z"},
        {"id": "c3", "title": "A3", "project_id": "p1", "updated_at": "2026-12-25T08:00:00Z"},
        {"id": "c4", "title": "B1", "project_id": "p2", "updated_at": "2026-12-25T07:00:00Z"},
        {"id": "c5", "title": "B2", "project_id": "p2", "updated_at": "2026-12-25T06:00:00Z"},
    ]
    # Sidebar rows: [0:p1, 1:c1, 2:c2, 3:c3, 4:p2, 5:c4, 6:c5]
    app.active_id = "c2"
    app.detail = {"id": "c2", "title": "A2"}
    app.messages = [{"role": "user", "text": "stale archived message"}]
    app._rebuild_sidebar(keep_conv_id="c2")
    app.sidebar_scroll = 1
    assert app.sidebar_idx == 2

    # 1) Archiving active c2 switches right pane immediately to next sibling c3 without jumping scroll!
    assert app.archive_conversation("c2", archived=True) is True
    assert archived_calls == [("c2", True)]
    assert app.active_id == "c3"
    assert opened == ["c3"]
    assert app.detail.get("id") == "c3" and app.detail.get("_loading") is True
    assert app.messages == []
    assert app.sidebar_idx == 2
    assert app.sidebar_rows[app.sidebar_idx]["conv"]["id"] == "c3"
    assert app.sidebar_scroll == 1
    assert fetched[-1] == "c3"

    # 2) Archiving a NON-active conversation (c4) from sidebar leaves right pane on c3 and keeps cursor on c5!
    app.sidebar_idx = 4  # [0:p1, 1:c1, 2:c3, 3:p2, 4:c4, 5:c5]
    app.sidebar_scroll = 1
    assert app.sidebar_rows[4]["conv"]["id"] == "c4"
    assert app.archive_conversation("c4", archived=True) is True
    assert app.active_id == "c3"  # Right pane untouched
    assert app.sidebar_rows[app.sidebar_idx]["conv"]["id"] == "c5"
    assert app.sidebar_idx == 4
    assert app.sidebar_scroll == 1
    assert fetched[-1] == ""  # Must NOT yank sidebar selection back to c3 on list_ok

    # 3) Stale list_ok that still includes c2/c4 due to Hub cache lag stays filtered out
    app.events.put(
        (
            "list_ok",
            (
                {
                    "bridge": {"can_send": True},
                    "projects": app.projects,
                    "conversations": [
                        {"id": "c1", "title": "A1", "project_id": "p1", "updated_at": "2026-12-25T10:00:00Z"},
                        {"id": "c2", "title": "A2", "project_id": "p1", "updated_at": "2026-12-25T09:00:00Z"},
                        {"id": "c3", "title": "A3", "project_id": "p1", "updated_at": "2026-12-25T08:00:00Z"},
                        {"id": "c5", "title": "B2", "project_id": "p2", "updated_at": "2026-12-25T06:00:00Z"},
                    ],
                },
                "",
            ),
        )
    )
    app._drain_events()
    assert [c["id"] for c in app.conversations] == ["c1", "c3", "c5"]
    assert app.sidebar_rows[app.sidebar_idx]["conv"]["id"] == "c5"

    # 4) Archiving the ONLY conversation inside a folder (c5 in p2 -> p2 drops to empty_projs)
    #    advances smoothly to nearest visible conversation (c3) instead of jumping to empty_projs
    app.active_id = "c5"
    app._rebuild_sidebar(keep_conv_id="c5")
    assert app.archive_conversation("c5", archived=True) is True
    assert app.active_id == "c3"
    assert app.sidebar_rows[app.sidebar_idx]["conv"]["id"] == "c3"

    # 5) Externally archived active conversation via list_ok automatically switches away or clears right pane
    app.detail = {"id": "c3", "title": "A3"}
    app.messages = [{"role": "assistant", "text": "old"}]
    app.events.put(
        (
            "list_ok",
            (
                {
                    "bridge": {"can_send": True},
                    "projects": app.projects,
                    "conversations": [{"id": "c1", "title": "A1", "project_id": "p1", "updated_at": "2026-12-25T10:00:00Z"}],
                },
                "",
            ),
        )
    )
    app._drain_events()
    assert app.active_id == "c1"

    # 6) Archiving the very last conversation clears the right pane completely
    assert app.archive_conversation("c1", archived=True) is True
    assert app.active_id == ""
    assert app.detail == {}
    assert app.messages == []


def test_active_question_dismisses_on_submit_and_ignores_stale_replays(tmp_path: Path, monkeypatch: Any) -> None:
    from agyd.tui import AgydTUI

    client = AgydClient(AgydConfig(hub_url="http://127.0.0.1:8780", config_path=tmp_path / "cfg.json"))
    app = AgydTUI(client)
    sent_payloads: list[tuple[str, str]] = []
    reopened: list[str] = []

    monkeypatch.setattr(
        client,
        "send_message",
        lambda cid, text, model="": sent_payloads.append((cid, text)) or {"ok": True},
    )
    monkeypatch.setattr(app, "_start_sse", lambda cid, cur: None)
    monkeypatch.setattr(app, "_async_open_conv", lambda cid, restart_sse=True: reopened.append(cid))

    q119 = {
        "step_index": 119,
        "answered": False,
        "questions": [{"question": "Choose a mode?", "options": ["Fast", "Safe"], "is_multi_select": False}],
    }
    app.active_id = "conv-q"
    app.events.put(
        (
            "detail_ok",
            (
                {
                    "id": "conv-q",
                    "title": "Question Test",
                    "max_step": 119,
                    "is_running": True,
                    "active_question": q119,
                    "messages": [
                        {
                            "role": "assistant",
                            "step_index": 119,
                            "text": "Please pick:",
                            "ask_questions": dict(q119),
                        }
                    ],
                },
                False,
            ),
        )
    )
    app._drain_events()
    assert app.active_question is not None
    assert any(t == "ask_card" for t, _ in render_chat_lines(app.messages, width=70))

    # 1) Submitting answer immediately hides bottom bar & flips inline card to answered
    app.submit_question_answer(q119, "1. Choose a mode?: Fast")
    assert app.active_question is None
    assert app.messages[0]["ask_questions"]["answered"] is True
    assert not any(t == "ask_card" for t, _ in render_chat_lines(app.messages, width=70))

    # 2) Replayed SSE state & detail_ok with the same step_index=119 must NOT resurrect it
    app._apply_sse("conv-q", "state", {"is_running": True, "active_question": dict(q119)})
    assert app.active_question is None
    app.events.put(
        (
            "detail_ok",
            (
                {
                    "id": "conv-q",
                    "title": "Question Test",
                    "max_step": 119,
                    "is_running": True,
                    "active_question": dict(q119),
                    "messages": [
                        {
                            "role": "assistant",
                            "step_index": 119,
                            "text": "Please pick:",
                            "ask_questions": dict(q119),
                        }
                    ],
                },
                False,
            ),
        )
    )
    app._drain_events()
    assert app.active_question is None
    assert app.messages[0]["ask_questions"]["answered"] is True

    # 3) A genuinely NEW question at a higher step_index=140 DOES appear
    q140 = {
        "step_index": 140,
        "answered": False,
        "questions": [{"question": "Deploy now?", "options": ["Yes", "No"], "is_multi_select": False}],
    }
    app.max_step = 140
    app._apply_sse("conv-q", "state", {"is_running": True, "active_question": q140})
    assert app.active_question is not None and app.active_question["step_index"] == 140

    # 4) Once a later message arrives via delta (step 142 > 140), q140 is auto-resolved
    app._apply_sse(
        "conv-q",
        "delta",
        {"max_step": 142, "messages": [{"role": "assistant", "step_index": 142, "text": "Continuing…"}]},
    )
    assert app.active_question is None

    # 5) Stale Hub active_question on an already-progressed conversation (step 291 < max_step 293) is suppressed
    q291 = {
        "step_index": 291,
        "answered": False,
        "questions": [{"question": "Old cancelled Q", "options": ["A", "B"], "is_multi_select": False}],
    }
    app.active_id = "conv-old"
    app.events.put(
        (
            "detail_ok",
            (
                {
                    "id": "conv-old",
                    "title": "Progressed Conv",
                    "max_step": 293,
                    "is_running": False,
                    "active_question": q291,
                    "messages": [
                        {"role": "assistant", "step_index": 291, "text": "Q", "ask_questions": dict(q291)},
                        {"role": "assistant", "step_index": 293, "text": "Already moved on"},
                    ],
                },
                False,
            ),
        )
    )
    app._drain_events()
    assert app.active_question is None
    assert app.messages[0]["ask_questions"]["answered"] is True

    # 6) Failed send rolls back dismissed question key so user can retry
    q300 = {
        "step_index": 300,
        "answered": False,
        "questions": [{"question": "Retry Q?", "options": ["OK"], "is_multi_select": False}],
    }
    app.active_id = "conv-retry"
    app.max_step = 300
    app.active_question = q300
    q_key = app.mark_question_answered(q300)
    assert q_key is not None and q_key in app._answered_questions
    app.events.put(("sent_err", ("network timeout", q_key, None)))
    app._drain_events()
    assert q_key not in app._answered_questions
    assert "conv-retry" in reopened


def test_i18n_catalog_parity_and_english_default(tmp_path: Path) -> None:
    import re
    from agyd.i18n import get_lang, set_lang, tr
    from agyd.i18n_en import STRINGS as EN
    from agyd.i18n_zh_cn import STRINGS as ZH_CN
    from agyd.i18n_zh_tw import STRINGS as ZH_TW

    assert set(EN.keys()) == set(ZH_TW.keys()) == set(ZH_CN.keys())
    cjk_re = re.compile(r"[\u4e00-\u9fff]")
    offenders = [k for k, v in EN.items() if cjk_re.search(v)]
    assert offenders == [], f"Unexpected CJK in English catalog: {offenders}"

    prev = get_lang()
    try:
        assert set_lang("en") == "en"
        assert tr("ui.pill.copy") == "Copy▾"
        assert set_lang("zh-TW") == "zh-TW"
        assert tr("ui.pill.copy") == "複製▾"
        assert set_lang("zh-CN") == "zh-CN"
        assert tr("ui.pill.copy") == "复制▾"

        saved = save_config(lang="zh-TW", config_path=tmp_path / "lang.json")
        assert saved.lang == "zh-TW"
        assert load_config(lang="en", config_path=tmp_path / "lang.json").lang == "en"
    finally:
        set_lang(prev)


def test_agyd_submit_question_answer_uses_answer_question_and_handles_blocking() -> None:
    from agyd.config import AgydConfig
    from agyd.tui import AgydTUI

    calls: list[tuple[str, dict]] = []

    class DummyClient:
        config = AgydConfig()

        def answer_question(self, cid: str, *, answer: str = "", handoff_to_desktop: bool = False, model: str = "") -> dict:
            calls.append(("answer_question", {"cid": cid, "answer": answer, "handoff": handoff_to_desktop}))
            if handoff_to_desktop:
                return {"ok": True, "handoff_to_desktop": True}
            return {"ok": True, "desktop_question_blocking": answer == "blocked-case"}

        def send_message(self, cid: str, prompt: str, **kw) -> dict:
            calls.append(("send_message", {"cid": cid, "prompt": prompt}))
            return {"ok": True}

    app = AgydTUI(DummyClient())
    app.active_id = "conv-q-1"
    q = {
        "step_index": 10,
        "answered": False,
        "interactive": True,
        "questions": [
            {"question": "Q1", "options": ["A", "B"], "is_multi_select": False},
            {"question": "Q2", "options": ["C", "D"], "is_multi_select": True},
        ],
    }
    app.active_question = dict(q)
    app.submit_question_answer(q, "__AGYD_HANDOFF_DESKTOP__")
    import time
    deadline = time.monotonic() + 2.0
    while not any(c[0] == "answer_question" and c[1]["handoff"] for c in calls) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert any(c[0] == "answer_question" and c[1]["handoff"] is True for c in calls)

    app.submit_question_answer(q, "blocked-case")
    deadline = time.monotonic() + 2.0
    while app.events.empty() and time.monotonic() < deadline:
        time.sleep(0.02)
    app._drain_events()
    assert any(c[0] == "answer_question" and c[1]["answer"] == "blocked-case" for c in calls)
    assert "桌面" in app.toast or "Desktop" in app.toast


def test_format_relative_age_desktop_style() -> None:
    from datetime import datetime, timezone

    from agyd.formatters import format_relative_age

    now = datetime(2026, 12, 28, 1, 25, 0, tzinfo=timezone.utc)
    assert format_relative_age("2026-12-28T01:25:05Z", now=now) == "0s"
    assert format_relative_age("2026-12-28T01:24:48.123456789Z", now=now) == "11s"
    assert format_relative_age("2026-12-28T01:24:48Z", now=now) == "12s"
    assert format_relative_age("2026-12-28T01:20:59Z", now=now) == "4min"
    assert format_relative_age("2026-12-28T09:20:00+08:00", now=now) == "5min"
    assert format_relative_age("2026-12-27T17:04:03.415121Z", now=now) == "8h"
    assert format_relative_age("2026-12-22T01:00:00Z", now=now) == "6d"
    assert format_relative_age("2026-10-20T00:00:00Z", now=now) == "2mo"
    assert format_relative_age("2025-11-01T00:00:00Z", now=now) == "1y"
    assert format_relative_age(now.timestamp() - 95, now=now) == "1min"
    assert format_relative_age("", now=now) == ""
    assert format_relative_age("not-a-timestamp", now=now) == ""


def test_extended_keyboard_protocols_shift_enter_and_kitty_csi_u() -> None:
    import curses

    from agyd.tui_popups import read_term_event

    class FakeWin:
        def __init__(self, seq: str) -> None:
            self.seq = list(seq)

        def get_wch(self) -> str:
            if not self.seq:
                raise curses.error()
            return self.seq.pop(0)

        def nodelay(self, flag: bool) -> None:
            pass

        def timeout(self, ms: int) -> None:
            pass

    # Kitty CSI-u & xterm modifyOtherKeys Shift+Enter (including NumLock=128 / CapsLock=64 / KP_Enter)
    assert read_term_event(FakeWin("\x1b[13;2u")) == ("SHIFT_ENTER", None)  # type: ignore[arg-type]
    assert read_term_event(FakeWin("\x1b[13;130u")) == ("SHIFT_ENTER", None)  # type: ignore[arg-type]
    assert read_term_event(FakeWin("\x1b[13;66u")) == ("SHIFT_ENTER", None)  # type: ignore[arg-type]
    assert read_term_event(FakeWin("\x1b[57414;2u")) == ("SHIFT_ENTER", None)  # type: ignore[arg-type]
    assert read_term_event(FakeWin("\x1b[27;2;13~")) == ("SHIFT_ENTER", None)  # type: ignore[arg-type]
    assert read_term_event(FakeWin("\x1b[13;2:3u")) == ("NONE", None)  # key release ignored  # type: ignore[arg-type]

    # Ctrl+Enter, Alt+Enter, plain Enter
    assert read_term_event(FakeWin("\x1b[13;5u")) == ("CTRL_ENTER", None)  # type: ignore[arg-type]
    assert read_term_event(FakeWin("\x1b[27;5;13~")) == ("CTRL_ENTER", None)  # type: ignore[arg-type]
    assert read_term_event(FakeWin("\x1b[13;3u")) == ("ALT_ENTER", None)  # type: ignore[arg-type]
    assert read_term_event(FakeWin("\x1b[27;3;13~")) == ("ALT_ENTER", None)  # type: ignore[arg-type]
    assert read_term_event(FakeWin("\x1b[13u")) == ("KEY", "\r")  # type: ignore[arg-type]

    # Kitty flags=1 disambiguated Esc, Ctrl+letter, Shift+Space, Backspace
    assert read_term_event(FakeWin("\x1b[27u")) == ("ESC", None)  # type: ignore[arg-type]
    assert read_term_event(FakeWin("\x1b[113;5u")) == ("KEY", "\x11")  # Ctrl+Q  # type: ignore[arg-type]
    assert read_term_event(FakeWin("\x1b[99;5u")) == ("KEY", "\x03")  # Ctrl+C  # type: ignore[arg-type]
    assert read_term_event(FakeWin("\x1b[106;5u")) == ("KEY", "\n")  # Ctrl+J  # type: ignore[arg-type]
    assert read_term_event(FakeWin("\x1b[27;5;113~")) == ("KEY", "\x11")  # xterm Ctrl+Q  # type: ignore[arg-type]
    assert read_term_event(FakeWin("\x1b[32;2u")) == ("KEY", " ")  # Shift+Space  # type: ignore[arg-type]
    assert read_term_event(FakeWin("\x1b[97:65;2u")) == ("KEY", "A")  # shifted codepoint  # type: ignore[arg-type]
    assert read_term_event(FakeWin("\x1b[127;5u")) == ("KEY", "\x17")  # Ctrl+Backspace  # type: ignore[arg-type]


def test_markdown_table_multiline_wrap_alignment_and_narrow_cards() -> None:
    from agyd.markdown import _disp_width, render_markdown_document

    md = (
        "| 选项 | 做法 | 适用场景 |\n"
        "| :--- | :--- | ---: |\n"
        "| **方案 A（推荐，同仓双引擎）** | 第 1 层提 PR 进 `offline-deb`；第 2 层同仓加 `cix-build` 并支持 `a \\| b`<br>保留双入口 | 团队其他内核/驱动同事也想在 dev 分支直接复用同一套快打链路 |\n"
        "| **方案 B（最小侵入）** | 第 1 层提 PR 进 `offline-deb`（补齐快打脚本） | 同事希望 `ubuntu-source` 仓严格只保留原厂结构 |\n"
    )

    # 1) Normal terminal width: zero truncation ("…"), uniform border width, multi-line cells + row divider
    rows = render_markdown_document(md, width=108)
    plains = [p for _, p, _ in rows]
    joined = "\n".join(plains)
    assert "…" not in joined
    assert "保留双入口" in joined
    assert "a | b" in joined
    # Verify wrapped Chinese text retains every character with zero truncation
    col2_flat = "".join(p.split("│")[3].strip() for p in plains if p.startswith("│"))
    assert "严格只保留原厂结构" in col2_flat
    assert "直接复用同一套快打链路" in col2_flat
    assert "<br>" not in joined
    # Every line in the box table must align to the exact same display column width <= 108
    widths = {_disp_width(p) for p in plains}
    assert len(widths) == 1 and next(iter(widths)) <= 108
    # Multi-line rows get an internal separator between data rows (at least 2 ┼ rows: header + between A & B)
    assert sum(1 for p in plains if "┼" in p) == 2

    # 2) Very narrow width with many columns automatically degrades to stacked cards with zero truncation
    wide_md = (
        "| Col1 | Col2 | Col3 | Col4 | Col5 |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| Alpha | First long explanation | Second detail | Third note | Final status ok |\n"
    )
    card_rows = render_markdown_document(wide_md, width=40)
    card_text = "\n".join(p for _, p, _ in card_rows)
    assert "╭─" in card_text and "╰─" in card_text
    assert "First long explanation" in card_text and "Final status ok" in card_text
    assert "…" not in card_text
    assert all(_disp_width(p) <= 40 for _, p, _ in card_rows)










