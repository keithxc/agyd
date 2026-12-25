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

    saved = save_config(hub_url="http://100.64.0.9:8780", api_token="demo-token-123", default_model="gemini-4-neon-high", config_path=cfg_file)
    assert saved.base_url == "http://100.64.0.9:8780"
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
        [{"question": "选方案", "options": ["(Recommended) 方案A", "方案B"]}],
        {0: ["(Recommended) 方案A"]},
        {0: "加单测"},
    )
    assert ans_single == "我选择：方案A；加单测"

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
