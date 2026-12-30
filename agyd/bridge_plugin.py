#!/usr/bin/env python3
"""Standalone Antigravity Desktop plugin (`agyd-bridge`): Sidecar + Hooks + Installer.

Zero third-party dependencies. Can be invoked directly by Antigravity Desktop's
sidecar & hook runners without needing PYTHONPATH:
  - `python3 /path/to/agyd/bridge_plugin.py sidecar`
  - `python3 /path/to/agyd/bridge_plugin.py hook`
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

# Ensure standalone invocation via direct file path works under any system Python
_PKG_ROOT = str(Path(__file__).resolve().parent.parent)
if _PKG_ROOT not in sys.path:
    sys.path.insert(0, _PKG_ROOT)

DEFAULT_DAEMON_HOST = "127.0.0.1"
DEFAULT_DAEMON_PORT = 8790
DEFAULT_BRIDGE_HOST = "127.0.0.1"
DEFAULT_BRIDGE_PORT = 18791
PLUGIN_NAME = "agyd-bridge"
MAX_BRIDGE_BODY_BYTES = 2 * 1024 * 1024  # 2 MiB (no 4000-char ceiling)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def resolve_state_dir() -> Path:
    override = os.environ.get("AGYD_STATE_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / "agyd"
    return Path.home() / ".local" / "state" / "agyd"


def resolve_bridge_state_path() -> Path:
    override = os.environ.get("AGYD_BRIDGE_STATE", "").strip()
    if override:
        return Path(override).expanduser()
    return resolve_state_dir() / "bridge.json"


def resolve_plugin_dir(plugins_root: Path | None = None) -> Path:
    root = plugins_root or (Path.home() / ".gemini" / "config" / "plugins")
    return root / PLUGIN_NAME


def load_or_create_bridge_state(
    *,
    state_path: Path | None = None,
    port: int | None = None,
    daemon_url: str | None = None,
) -> dict[str, Any]:
    """Read or atomically initialize `0600` local bridge state + 256-bit loopback secret."""
    path = state_path or resolve_bridge_state_path()
    existing: dict[str, Any] = {}
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                existing = data
        except Exception:
            existing = {}

    secret = str(existing.get("secret") or "").strip()
    changed = False
    if len(secret) < 32:
        secret = secrets.token_urlsafe(32)
        existing["secret"] = secret
        changed = True
    if not existing.get("host"):
        existing["host"] = DEFAULT_BRIDGE_HOST
        changed = True
    if port is not None:
        if existing.get("port") != int(port):
            existing["port"] = int(port)
            changed = True
    elif not existing.get("port"):
        existing["port"] = int(os.environ.get("AGYD_BRIDGE_PORT", str(DEFAULT_BRIDGE_PORT)))
        changed = True
    if daemon_url:
        clean_d = daemon_url.strip().rstrip("/")
        if existing.get("daemon_url") != clean_d:
            existing["daemon_url"] = clean_d
            changed = True
    elif not existing.get("daemon_url"):
        existing["daemon_url"] = os.environ.get("AGYD_DAEMON_URL", f"http://{DEFAULT_DAEMON_HOST}:{DEFAULT_DAEMON_PORT}").rstrip("/")
        changed = True

    if changed or not path.is_file():
        write_bridge_state(existing, state_path=path)
    return existing


def write_bridge_state(payload: dict[str, Any], *, state_path: Path | None = None) -> None:
    path = state_path or resolve_bridge_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def verify_bridge_secret(token: str, *, state_path: Path | None = None) -> bool:
    if not token:
        return False
    state = load_or_create_bridge_state(state_path=state_path)
    secret = str(state.get("secret") or "").strip()
    return bool(secret) and hmac.compare_digest(token.strip(), secret)


def _choose_python_bin() -> str:
    """Prefer a stable Python 3 interpreter that exists outside ephemeral shells."""
    if sys.executable and Path(sys.executable).is_file():
        return sys.executable
    return shutil.which("python3") or "/usr/bin/python3"


def install_bridge_plugin(
    *,
    plugins_root: Path | None = None,
    state_path: Path | None = None,
    daemon_url: str | None = None,
    bridge_port: int | None = None,
    python_bin: str | None = None,
) -> dict[str, Any]:
    """Install standalone `agyd-bridge` Antigravity Desktop plugin (Sidecar + PreToolUse Hooks)."""
    from agyd import __version__

    plugin_dir = resolve_plugin_dir(plugins_root)
    sidecar_dir = plugin_dir / "sidecars" / "bridge"
    sidecar_dir.mkdir(parents=True, exist_ok=True)

    script_path = str(Path(__file__).resolve())
    py_exe = (python_bin or "").strip() or _choose_python_bin()
    state = load_or_create_bridge_state(
        state_path=state_path,
        port=bridge_port,
        daemon_url=daemon_url,
    )

    plugin_manifest = {
        "name": PLUGIN_NAME,
        "displayName": "agyd Antigravity Bridge",
        "version": __version__,
        "description": "Standalone loopback sidecar & hooks connecting agyd daemon/TUI with Antigravity Desktop.",
    }
    (plugin_dir / "plugin.json").write_text(json.dumps(plugin_manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    sidecar_manifest = {
        "display_name": "agyd Antigravity Bridge",
        "description": "Loopback sidecar bridging agyd daemon with Antigravity Desktop ConversationService and agentapi.",
        "command": py_exe,
        "args": [script_path, "sidecar"],
        "restart_policy": "always",
    }
    (sidecar_dir / "sidecar.json").write_text(json.dumps(sidecar_manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    hook_cmd = f'"{py_exe}" "{script_path}" hook' if (" " in py_exe or " " in script_path) else f"{py_exe} {script_path} hook"
    hooks_manifest = {
        "agyd-bridge-hook": {
            "SessionStart": [
                {"type": "command", "command": hook_cmd, "timeout": 5},
            ],
            "PreToolUse": [
                {
                    "matcher": "ask_question|ask_user_question",
                    "hooks": [{"type": "command", "command": hook_cmd, "timeout": 600}],
                },
                {
                    "matcher": "run_command|write_file|edit_file|manage_task|manage_subagents|schedule|mcp_.*|browser_.*",
                    "hooks": [{"type": "command", "command": hook_cmd, "timeout": 180}],
                },
            ],
            "PostToolUse": [
                {
                    "matcher": ".*",
                    "hooks": [{"type": "command", "command": hook_cmd, "timeout": 5}],
                },
            ],
            "Stop": [
                {"type": "command", "command": hook_cmd, "timeout": 5},
            ],
        }
    }
    (plugin_dir / "hooks.json").write_text(json.dumps(hooks_manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return {
        "ok": True,
        "plugin_dir": str(plugin_dir),
        "state_path": str(state_path or resolve_bridge_state_path()),
        "bridge_port": int(state.get("port") or DEFAULT_BRIDGE_PORT),
        "daemon_url": str(state.get("daemon_url") or f"http://{DEFAULT_DAEMON_HOST}:{DEFAULT_DAEMON_PORT}"),
        "python": py_exe,
    }


def uninstall_bridge_plugin(*, plugins_root: Path | None = None) -> bool:
    """Remove `~/.gemini/config/plugins/agyd-bridge` cleanly."""
    plugin_dir = resolve_plugin_dir(plugins_root)
    if plugin_dir.exists():
        shutil.rmtree(plugin_dir)
        return True
    return False


# ── Sidecar runtime (launched by Antigravity Desktop) ───────────────────────


def _agentapi_prefix() -> list[str]:
    exe = (os.environ.get("ANTIGRAVITY_AGENTAPI_EXE") or "").strip()
    if exe and Path(exe).is_file():
        return [exe, "agentapi"]
    found = shutil.which("agentapi")
    return [found] if found else []


def _run_help(prefix: list[str], *sub: str) -> str:
    if not prefix:
        return ""
    try:
        proc = subprocess.run([*prefix, *sub, "--help"], capture_output=True, text=True, timeout=5, check=False)
        return ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[:2000]
    except Exception as exc:
        return f"error: {exc}"


def _probe_capabilities() -> dict[str, Any]:
    prefix = _agentapi_prefix()
    send_help = _run_help(prefix, "send-message") if prefix else ""
    new_help = _run_help(prefix, "new-conversation") if prefix else ""
    ls_addr = (os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
    ls_csrf = (os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
    return {
        "has_agentapi": bool(prefix),
        "agentapi_cmd": " ".join(prefix),
        "send_supports_as_user": "--as-user" in send_help,
        "send_supports_image": "--image" in send_help,
        "new_supports_model": "--model" in new_help,
        "has_ls_env": bool(ls_addr and ls_csrf),
    }


def _call_ls_conversation_service(method: str, body: dict[str, Any], timeout: float = 8.0) -> dict[str, Any]:
    addr = (os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
    csrf = (os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
    if not addr or not csrf:
        return {"ok": False, "source": "unavailable", "error": "LS environment not injected"}
    req = urllib.request.Request(
        f"http://{addr}/product.v1.ConversationService/{method}",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf,
        },
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace") or "{}")
            return {"ok": True, "source": "conversation_service", "data": data}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        return {"ok": False, "source": "conversation_service", "error": f"HTTP {exc.code}: {detail}"}
    except Exception as exc:
        return {"ok": False, "source": "conversation_service", "error": str(exc)}


def _exec_agentapi(args: list[str], timeout: float = 25.0) -> dict[str, Any]:
    prefix = _agentapi_prefix()
    if not prefix:
        return {"ok": False, "error": "agentapi not found in Sidecar PATH or ANTIGRAVITY_AGENTAPI_EXE"}
    try:
        proc = subprocess.run([*prefix, *args], capture_output=True, text=True, timeout=timeout, check=False)
        return {
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "stdout": (proc.stdout or "").strip()[:2000],
            "stderr": (proc.stderr or "").strip()[:1000],
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


class _SidecarRuntime:
    def __init__(self, secret: str, caps: dict[str, Any], port: int) -> None:
        self.secret = secret
        self.caps = caps
        self.port = port
        self.started_at = _now_iso()
        self.lock = threading.Lock()


def _make_sidecar_handler(rt: _SidecarRuntime) -> type[BaseHTTPRequestHandler]:
    class SidecarHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            sys.stderr.write(f"[agyd-bridge] {fmt % args}\n")

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _authorized(self) -> bool:
            token = (self.headers.get("X-Agyd-Bridge-Secret") or "").strip()
            return bool(token) and hmac.compare_digest(token, rt.secret)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return {}
            if length > MAX_BRIDGE_BODY_BYTES:
                raise ValueError("Payload too large")
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}

        def do_GET(self) -> None:
            if not self._authorized():
                self._send_json(401, {"ok": False, "error": "Unauthorized"})
                return
            if self.path == "/status":
                self._send_json(
                    200,
                    {"ok": True, "pid": os.getpid(), "port": rt.port, "started_at": rt.started_at, **rt.caps},
                )
                return
            self._send_json(404, {"ok": False, "error": "Not found"})

        def do_POST(self) -> None:
            if not self._authorized():
                self._send_json(401, {"ok": False, "error": "Unauthorized"})
                return
            try:
                body = self._read_json()
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return

            if self.path == "/conversations/list":
                page_size = min(200, max(1, int(body.get("pageSize") or 60)))
                res = _call_ls_conversation_service(
                    "ListConversations",
                    {"pageSize": page_size, "includeArchived": bool(body.get("includeArchived", False))},
                )
                self._send_json(200, res)
                return

            if self.path == "/conversations/get":
                cid = str(body.get("conversationId") or "").strip()
                if not cid:
                    self._send_json(400, {"ok": False, "error": "conversationId required"})
                    return
                self._send_json(200, _call_ls_conversation_service("GetConversation", {"conversationId": cid}))
                return

            if self.path == "/conversations/metadata":
                cid = str(body.get("conversationId") or "").strip()
                if not cid:
                    self._send_json(400, {"ok": False, "error": "conversationId required"})
                    return
                res = _exec_agentapi(["get-conversation-metadata", cid], timeout=5.0)
                if res.get("ok"):
                    try:
                        res["metadata"] = json.loads(res.get("stdout") or "{}")
                    except Exception:
                        res["metadata"] = {}
                self._send_json(200, res)
                return

            if self.path == "/conversations/update":
                cid = str(body.get("conversationId") or "").strip()
                ann = body.get("annotations")
                if not cid or not isinstance(ann, dict):
                    self._send_json(400, {"ok": False, "error": "conversationId and annotations required"})
                    return
                self._send_json(
                    200,
                    _call_ls_conversation_service("UpdateConversation", {"conversationId": cid, "annotations": ann}),
                )
                return

            if self.path == "/conversations/delete":
                cid = str(body.get("conversationId") or "").strip()
                if not cid:
                    self._send_json(400, {"ok": False, "error": "conversationId required"})
                    return
                self._send_json(200, _call_ls_conversation_service("DeleteConversation", {"conversationId": cid}))
                return

            if self.path == "/conversations/send":
                cid = str(body.get("conversationId") or "").strip()
                prompt = str(body.get("prompt") or "").strip()
                model = str(body.get("model") or "").strip()
                images = [str(p).strip() for p in (body.get("imagePaths") or []) if str(p).strip()]
                if not cid or (not prompt and not images):
                    self._send_json(400, {"ok": False, "error": "conversationId and prompt required"})
                    return
                with rt.lock:
                    args = ["send-message"]
                    if rt.caps.get("send_supports_as_user"):
                        args.append("--as-user")
                        if model:
                            args.append(f"--model={model}")
                    if images and rt.caps.get("send_supports_image"):
                        for img in images:
                            args.extend(["--image", img])
                    args.extend([cid, prompt])
                    res = _exec_agentapi(args)
                    if not res.get("ok") and (model or rt.caps.get("send_supports_as_user") or rt.caps.get("send_supports_image")):
                        if model and rt.caps.get("send_supports_as_user"):
                            res = _exec_agentapi(["send-message", "--as-user", cid, prompt])
                        if not res.get("ok"):
                            res = _exec_agentapi(["send-message", cid, prompt])
                res["conversation_id"] = cid
                self._send_json(200 if res.get("ok") else 502, res)
                return

            if self.path == "/conversations/create":
                prompt = str(body.get("prompt") or "").strip()
                title = str(body.get("title") or "").strip()
                project_id = str(body.get("projectId") or "").strip()
                model = str(body.get("model") or "").strip()
                if not prompt:
                    self._send_json(400, {"ok": False, "error": "prompt required"})
                    return
                if rt.caps.get("has_ls_env"):
                    req_body: dict[str, Any] = {"prompt": [{"text": prompt}]}
                    if project_id:
                        req_body["projectId"] = project_id
                    if title:
                        req_body["title"] = title
                    if model:
                        req_body["model"] = model
                    ls_res = _call_ls_conversation_service("CreateConversation", req_body, timeout=15.0)
                    if ls_res.get("ok"):
                        conv = (ls_res.get("data") or {}).get("conversation") or {}
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "source": "conversation_service",
                                "conversation": conv,
                                "conversation_id": conv.get("id", ""),
                            },
                        )
                        return
                with rt.lock:
                    args = ["new-conversation"]
                    if model and rt.caps.get("new_supports_model"):
                        args.append(f"--model={model}")
                    args.extend(["--", prompt])
                    res = _exec_agentapi(args)
                self._send_json(200 if res.get("ok") else 502, res)
                return

            self._send_json(404, {"ok": False, "error": "Not found"})

    return SidecarHandler


def run_sidecar() -> int:
    state = load_or_create_bridge_state()
    port = int(os.environ.get("AGYD_BRIDGE_PORT") or state.get("port") or DEFAULT_BRIDGE_PORT)
    secret = str(state["secret"])
    caps = _probe_capabilities()
    rt = _SidecarRuntime(secret, caps, port)
    server = ThreadingHTTPServer((DEFAULT_BRIDGE_HOST, port), _make_sidecar_handler(rt))
    state.update(
        {
            "host": DEFAULT_BRIDGE_HOST,
            "port": port,
            "secret": secret,
            "pid": os.getpid(),
            "started_at": rt.started_at,
            **caps,
        }
    )
    write_bridge_state(state)
    sys.stderr.write(
        f"[agyd-bridge] Listening on {DEFAULT_BRIDGE_HOST}:{port} "
        f"(agentapi={caps['has_agentapi']}, ls_env={caps['has_ls_env']})\n"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


# ── Hook forwarder runtime (invoked by hooks.json) ──────────────────────────


def _extract_last_reply(transcript_path: str, max_chars: int = 420) -> str:
    if not transcript_path:
        return ""
    path = Path(transcript_path)
    if not path.is_file():
        return ""
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > 96 * 1024:
                fh.seek(size - 96 * 1024)
                fh.readline()
            tail = fh.read().decode("utf-8", "replace")
        for line in reversed(tail.splitlines()):
            line = line.strip()
            if not line or '"PLANNER_RESPONSE"' not in line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if obj.get("type") == "PLANNER_RESPONSE":
                text = str(obj.get("content") or "").strip()
                if text:
                    return text[:max_chars]
    except Exception:
        return ""
    return ""


def run_hook_forwarder() -> int:
    """Forward Antigravity Desktop lifecycle & PreToolUse hooks to local `agyd serve` (fail-open)."""
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            return 0
        evt = json.loads(raw)
        if not isinstance(evt, dict):
            return 0
        tpath = str(evt.get("transcriptPath") or "")
        if "antigravity-cli" in tpath or "antigravity-ide" in tpath:
            return 0

        state_path = resolve_bridge_state_path()
        if not state_path.is_file():
            return 0
        state = json.loads(state_path.read_text(encoding="utf-8"))
        secret = str(state.get("secret") or "").strip()
        daemon_url = (
            os.environ.get("AGYD_DAEMON_URL", "").strip()
            or str(state.get("daemon_url") or "").strip()
            or f"http://{DEFAULT_DAEMON_HOST}:{DEFAULT_DAEMON_PORT}"
        ).rstrip("/")
        if not secret:
            return 0

        hook_name = str(evt.get("hookEventName") or "")
        conv_id = str(evt.get("conversationId") or "").strip()
        root_id = str(evt.get("rootConversationId") or conv_id).strip()
        if not conv_id:
            return 0

        tool_call = evt.get("toolCall") if isinstance(evt.get("toolCall"), dict) else {}
        tool_name = str(tool_call.get("name") or evt.get("toolName") or evt.get("tool_name") or "")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        if hook_name == "PreToolUse":
            pre_timeout = int(os.environ.get("AGYD_APPROVAL_TIMEOUT", "160"))
            ask_timeout = int(os.environ.get("AGYD_QUESTION_TIMEOUT", "570"))
            wait_timeout = (
                ask_timeout
                if tool_name.strip().lower() in ("ask_question", "ask_user_question", "cortex_step_type_ask_question")
                else pre_timeout
            )
            raw_args = tool_call.get("args")
            if not isinstance(raw_args, dict):
                raw_args = evt.get("toolInput") if isinstance(evt.get("toolInput"), dict) else {}
            pre_payload: dict[str, Any] = {
                "conversation_id": conv_id,
                "root_conversation_id": root_id,
                "is_subagent": bool(root_id and root_id != conv_id),
                "tool_name": tool_name,
                "tool_args": raw_args,
                "step_idx": int(evt.get("stepIdx") or 0),
                "timeout_sec": wait_timeout,
            }
            req = urllib.request.Request(
                f"{daemon_url}/api/v1/agy/hook/pre-tool",
                data=json.dumps(pre_payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Agyd-Bridge-Secret": secret},
                method="POST",
            )
            with opener.open(req, timeout=wait_timeout + 15) as resp:
                decision_obj = json.loads(resp.read().decode("utf-8", "replace") or "{}")
            if isinstance(decision_obj, dict):
                decision = str(decision_obj.get("decision") or "").strip()
                if decision in ("allow", "deny", "ask", "force_ask"):
                    out: dict[str, Any] = {"decision": decision}
                    reason = str(decision_obj.get("reason") or "").strip()
                    if reason:
                        out["reason"] = reason
                    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
                    sys.stdout.flush()
            return 0

        payload: dict[str, Any] = {
            "event": hook_name,
            "conversation_id": conv_id,
            "root_conversation_id": root_id,
            "is_subagent": bool(root_id and root_id != conv_id),
            "workspace_paths": evt.get("workspacePaths") or [],
            "transcript_path": tpath,
            "artifact_dir": str(evt.get("artifactDirectoryPath") or ""),
            "model_name": str(evt.get("modelName") or ""),
            "last_user_input": str(evt.get("lastUserInput") or "")[:400],
            "tool_name": tool_name,
        }
        if hook_name == "Stop" and not payload["is_subagent"]:
            payload["last_reply_excerpt"] = _extract_last_reply(tpath)

        req = urllib.request.Request(
            f"{daemon_url}/api/v1/agy/hook",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Agyd-Bridge-Secret": secret},
            method="POST",
        )
        with opener.open(req, timeout=1.5):
            pass
    except Exception:
        # Strictly fail-open: never block Antigravity Desktop if daemon is stopped
        pass
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args[0] if args else ""
    if cmd == "sidecar":
        return run_sidecar()
    if cmd == "hook":
        return run_hook_forwarder()
    if cmd == "install":
        info = install_bridge_plugin()
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0
    sys.stderr.write("Usage: bridge_plugin.py {sidecar|hook|install}\n")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
