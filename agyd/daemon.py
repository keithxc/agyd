"""Standalone zero-dependency HTTP+SSE daemon (`agyd serve`) for Antigravity Desktop.

Eliminates any dependency on external hubs: `agyd` itself is the primary Antigravity
Desktop bridge engine, serving both `agyd` TUI/CLI and external consumers over a clean
versioned `/api/v1/agy/...` REST + W3C SSE API on `127.0.0.1:8790`.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

# Support direct script launch (`python3 /path/to/agyd/daemon.py`) from any cwd
_PKG_ROOT = str(Path(__file__).resolve().parent.parent)
if _PKG_ROOT not in sys.path:
    sys.path.insert(0, _PKG_ROOT)

from agyd import __version__
from agyd.approvals import ApprovalCoordinator, is_ask_question_tool
from agyd.bridge_plugin import (
    DEFAULT_BRIDGE_HOST,
    DEFAULT_BRIDGE_PORT,
    DEFAULT_DAEMON_HOST,
    DEFAULT_DAEMON_PORT,
    load_or_create_bridge_state,
    resolve_bridge_state_path,
    resolve_plugin_dir,
    resolve_state_dir,
    verify_bridge_secret,
)
from agyd.diaglog import log_event
from agyd.formatters import format_relative_age
from agyd.projects import create_local_project, scan_local_projects
from agyd.transcript import _CONV_ID_RE, clean_user_request, parse_transcript_detail, scan_brain_conversations

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_MODEL_LINE_RE = re.compile(r"^([a-zA-Z0-9._-]+)\s{2,}(.+)$")
_MAX_HTTP_BODY_BYTES = 2 * 1024 * 1024  # 2 MiB (no 4000-char prompt limit!)

_CURATED_MODELS: list[dict[str, Any]] = [
    {"id": "", "label": "Default", "short": "Default", "family": "Default", "provider": "auto", "effort": ""},
    {"id": "gemini-4-neon-xhigh", "label": "Gemini Neon (XHigh)", "short": "Gemini Neon XHigh", "family": "Gemini Neon", "provider": "google", "effort": "xhigh"},
    {"id": "gemini-4-neon-high", "label": "Gemini Neon (High)", "short": "Gemini Neon High", "family": "Gemini Neon", "provider": "google", "effort": "high"},
    {"id": "gemini-4-neon-medium", "label": "Gemini Neon (Medium)", "short": "Gemini Neon Medium", "family": "Gemini Neon", "provider": "google", "effort": "medium"},
    {"id": "gemini-4-neon-low", "label": "Gemini Neon (Low)", "short": "Gemini Neon Low", "family": "Gemini Neon", "provider": "google", "effort": "low"},
    {"id": "gemini-4-carbon-high", "label": "Gemini Carbon (High)", "short": "Gemini Carbon High", "family": "Gemini Carbon", "provider": "google", "effort": "high"},
    {"id": "gemini-4-carbon-medium", "label": "Gemini Carbon (Medium)", "short": "Gemini Carbon Medium", "family": "Gemini Carbon", "provider": "google", "effort": "medium"},
    {"id": "gemini-4-carbon-low", "label": "Gemini Carbon (Low)", "short": "Gemini Carbon Low", "family": "Gemini Carbon", "provider": "google", "effort": "low"},
    {"id": "gemini-helium-xhigh", "label": "Gemini Helium (XHigh)", "short": "Gemini Helium XHigh", "family": "Gemini Helium", "provider": "google", "effort": "xhigh"},
    {"id": "gemini-helium-high", "label": "Gemini Helium (High)", "short": "Gemini Helium High", "family": "Gemini Helium", "provider": "google", "effort": "high"},
    {"id": "gemini-helium-medium", "label": "Gemini Helium (Medium)", "short": "Gemini Helium Medium", "family": "Gemini Helium", "provider": "google", "effort": "medium"},
    {"id": "gemini-helium-low", "label": "Gemini Helium (Low)", "short": "Gemini Helium Low", "family": "Gemini Helium", "provider": "google", "effort": "low"},
    {"id": "gemini-4-hydrogen-xhigh", "label": "Gemini Hydrogen (XHigh)", "short": "Gemini Hydrogen XHigh", "family": "Gemini Hydrogen", "provider": "google", "effort": "xhigh"},
    {"id": "gemini-4-hydrogen-high", "label": "Gemini Hydrogen (High)", "short": "Gemini Hydrogen High", "family": "Gemini Hydrogen", "provider": "google", "effort": "high"},
    {"id": "gemini-4-hydrogen-medium", "label": "Gemini Hydrogen (Medium)", "short": "Gemini Hydrogen Medium", "family": "Gemini Hydrogen", "provider": "google", "effort": "medium"},
    {"id": "gemini-4-hydrogen-low", "label": "Gemini Hydrogen (Low)", "short": "Gemini Hydrogen Low", "family": "Gemini Hydrogen", "provider": "google", "effort": "low"},
    {"id": "claude-opus-5-5-high", "label": "Claude Opus 5.5 (High)", "short": "Opus 5.5 High", "family": "Claude Opus 5.5", "provider": "anthropic", "effort": "high"},
    {"id": "claude-sonnet-5-5-high", "label": "Claude Sonnet 5.5 (High)", "short": "Sonnet 5.5 High", "family": "Claude Sonnet 5.5", "provider": "anthropic", "effort": "high"},
]

_MODELS_LOCK = threading.Lock()
_MODELS_CACHE: tuple[float, list[dict[str, Any]]] = (0.0, [])


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _find_agy_bin() -> str | None:
    found = shutil.which("agy")
    if found:
        return found
    for cand in (
        Path.home() / ".local" / "bin" / "agy",
        Path("/opt/homebrew/bin/agy"),
        Path("/usr/local/bin/agy"),
        Path("/run/current-system/sw/bin/agy"),
    ):
        if cand.is_file():
            return str(cand)
    return None


def _format_model_short(model_id: str) -> str:
    mid = (model_id or "").strip()
    if not mid:
        return ""
    for item in _CURATED_MODELS:
        if item["id"] == mid:
            return str(item["short"])
    return mid


def fetch_live_models(*, force_refresh: bool = False) -> list[dict[str, Any]]:
    """Fetch available models from official `agy models` CLI with 5-min TTL cache & curated fallback."""
    global _MODELS_CACHE
    now = time.monotonic()
    with _MODELS_LOCK:
        ts, cached = _MODELS_CACHE
        if not force_refresh and cached and (now - ts) < 300.0:
            return list(cached)
        if not force_refresh and not cached:
            threading.Thread(target=fetch_live_models, kwargs={"force_refresh": True}, daemon=True).start()
            return list(_CURATED_MODELS)

    agy_bin = _find_agy_bin()
    if not agy_bin:
        return list(_CURATED_MODELS)
    try:
        proc = subprocess.run([agy_bin, "models"], capture_output=True, text=True, timeout=12.0, check=False)
        raw = _ANSI_RE.sub("", (proc.stdout or "").replace("\r", "\n"))
        parsed: list[dict[str, Any]] = [dict(_CURATED_MODELS[0])]
        seen = {""}
        for line in raw.splitlines():
            m = _MODEL_LINE_RE.match(line.strip())
            if not m:
                continue
            mid, lbl = m.group(1).strip(), m.group(2).strip()
            if mid in seen or "Fetching" in lbl:
                continue
            seen.add(mid)
            short = _format_model_short(mid) or lbl
            parsed.append({"id": mid, "label": lbl, "short": short})
        if len(parsed) > 2:
            with _MODELS_LOCK:
                _MODELS_CACHE = (time.monotonic(), parsed)
            return list(parsed)
    except Exception:
        pass
    return list(_CURATED_MODELS)


def get_workspace_git_summary(ws_path: str) -> dict[str, Any] | None:
    if not ws_path:
        return None
    p = Path(ws_path).expanduser()
    if not (p / ".git").exists():
        return None
    try:
        br_p = subprocess.run(
            ["git", "-C", str(p), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, timeout=2.0, check=False,
        )
        branch = (br_p.stdout or "").strip()
        st_p = subprocess.run(
            ["git", "-C", str(p), "status", "--porcelain"],
            capture_output=True, text=True, timeout=2.0, check=False,
        )
        dirty_lines = [ln for ln in (st_p.stdout or "").splitlines() if ln.strip()]
        return {"repo_name": p.name, "branch": branch, "dirty_files": len(dirty_lines)}
    except Exception:
        return None


def get_workspace_git_diff(ws_path: str, *, scope: str = "") -> dict[str, Any]:
    empty = {"available": False, "repo_name": "", "branch": "", "files_changed": 0, "insertions": 0, "deletions": 0, "file_diffs": []}
    if not ws_path:
        return empty
    p = Path(ws_path).expanduser()
    if not (p / ".git").exists():
        return empty
    try:
        br_p = subprocess.run(
            ["git", "-C", str(p), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, timeout=2.5, check=False,
        )
        branch = (br_p.stdout or "").strip()
        if scope == "last_commit":
            cmd = ["git", "-C", str(p), "show", "--format=", "--unified=3", "HEAD"]
        else:
            cmd = ["git", "-C", str(p), "diff", "--unified=3", "HEAD"]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=6.0, check=False)
        raw = proc.stdout or ""
        if not raw.strip() and scope != "working" and scope != "last_commit":
            proc = subprocess.run(
                ["git", "-C", str(p), "show", "--format=", "--unified=3", "HEAD"],
                capture_output=True, text=True, timeout=6.0, check=False,
            )
            raw = proc.stdout or ""
        if not raw.strip():
            return {**empty, "repo_name": p.name, "branch": branch}

        file_diffs: list[dict[str, Any]] = []
        cur_file: dict[str, Any] | None = None
        total_ins = 0
        total_del = 0
        for ln in raw.splitlines():
            if ln.startswith("diff --git "):
                parts = ln.split(" b/", 1)
                fpath = parts[1] if len(parts) == 2 else ln[11:]
                cur_file = {"path": fpath, "additions": 0, "deletions": 0, "lines": []}
                file_diffs.append(cur_file)
                continue
            if cur_file is None:
                continue
            if ln.startswith(("index ", "--- ", "+++ ", "new file ", "deleted file ")):
                continue
            if ln.startswith("@@"):
                cur_file["lines"].append({"kind": "hunk", "text": ln})
            elif ln.startswith("+"):
                cur_file["additions"] += 1
                total_ins += 1
                cur_file["lines"].append({"kind": "add", "text": ln})
            elif ln.startswith("-"):
                cur_file["deletions"] += 1
                total_del += 1
                cur_file["lines"].append({"kind": "del", "text": ln})
            else:
                cur_file["lines"].append({"kind": "ctx", "text": ln})
        return {
            "available": bool(file_diffs),
            "repo_name": p.name,
            "branch": branch,
            "files_changed": len(file_diffs),
            "insertions": total_ins,
            "deletions": total_del,
            "file_diffs": file_diffs[:60],
        }
    except Exception:
        return empty


class AgydDaemonService:
    """Core standalone Antigravity Desktop service backing `agyd serve`."""

    def __init__(
        self,
        *,
        brain_dir: Path | None = None,
        projects_dir: Path | None = None,
        plugins_root: Path | None = None,
        bridge_state_path: Path | None = None,
        api_token: str = "",
    ) -> None:
        self.brain_dir = brain_dir or (Path.home() / ".gemini" / "antigravity" / "brain")
        self.projects_dir = projects_dir or (Path.home() / ".gemini" / "config" / "projects")
        self.plugins_root = plugins_root or (Path.home() / ".gemini" / "config" / "plugins")
        self.bridge_state_path = bridge_state_path or resolve_bridge_state_path()
        self.api_token = api_token.strip()
        self._meta_lock = threading.Lock()
        self._conv_meta: dict[str, dict[str, Any]] = {}
        self._sse_cond = threading.Condition()
        self._sse_version = 0
        self._lifecycle_events: deque[dict[str, Any]] = deque(maxlen=128)
        self._lifecycle_seq = 0
        self.approvals = ApprovalCoordinator(on_change=self._bump_sse, on_event=self._push_lifecycle_event)
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _bump_sse(self, _conv_id: str = "") -> None:
        with self._sse_cond:
            self._sse_version += 1
            self._sse_cond.notify_all()

    def _push_lifecycle_event(self, payload: dict[str, Any]) -> None:
        with self._sse_cond:
            self._lifecycle_seq += 1
            rec = {"seq": self._lifecycle_seq, **payload}
            self._lifecycle_events.append(rec)
            self._sse_version += 1
            self._sse_cond.notify_all()

    def get_lifecycle_events_since(self, since_seq: int) -> list[dict[str, Any]]:
        with self._sse_cond:
            return [dict(e) for e in self._lifecycle_events if int(e.get("seq") or 0) > since_seq]

    def current_lifecycle_seq(self) -> int:
        with self._sse_cond:
            return self._lifecycle_seq

    def wait_sse_tick(self, last_version: int, timeout: float = 1.0) -> int:
        with self._sse_cond:
            if self._sse_version == last_version:
                self._sse_cond.wait(timeout=timeout)
            return self._sse_version

    def _sidecar_request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        timeout: float = 4.0,
    ) -> dict[str, Any]:
        state = load_or_create_bridge_state(state_path=self.bridge_state_path)
        secret = str(state.get("secret") or "").strip()
        host = str(state.get("host") or DEFAULT_BRIDGE_HOST)
        port = int(state.get("port") or DEFAULT_BRIDGE_PORT)
        if not secret:
            return {"ok": False, "unreachable": True, "error": "Bridge secret unavailable"}
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            f"http://{host}:{port}{path}",
            data=data,
            headers={"Content-Type": "application/json", "X-Agyd-Bridge-Secret": secret},
            method=method,
        )
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", "replace") or "{}")
        except urllib.error.HTTPError as exc:
            try:
                err_obj = json.loads(exc.read().decode("utf-8", "replace") or "{}")
                if isinstance(err_obj, dict):
                    err_obj.setdefault("ok", False)
                    return err_obj
            except Exception:
                pass
            return {"ok": False, "error": f"Bridge HTTP {exc.code}"}
        except Exception as exc:
            return {"ok": False, "unreachable": True, "error": str(exc)}

    def bridge_status(self) -> dict[str, Any]:
        plugin_dir = resolve_plugin_dir(self.plugins_root)
        sidecar_json = plugin_dir / "sidecars" / "bridge" / "sidecar.json"
        hooks_json = plugin_dir / "hooks.json"
        ping = self._sidecar_request("GET", "/status", timeout=0.9)
        running = bool(ping.get("ok"))
        has_agentapi = bool(ping.get("has_agentapi")) if running else False
        has_ls_env = bool(ping.get("has_ls_env")) if running else False
        return {
            "daemon": "agyd",
            "version": __version__,
            "sidecar_id": "agyd-bridge/bridge",
            "sidecar_installed": sidecar_json.is_file(),
            "sidecar_running": running,
            "has_agentapi": has_agentapi,
            "has_ls_env": has_ls_env,
            "hooks_installed": hooks_json.is_file(),
            "can_send": running and has_agentapi,
            "can_create": running and (has_agentapi or has_ls_env),
            "port": int(ping.get("port") or DEFAULT_BRIDGE_PORT),
            "started_at": str(ping.get("started_at") or ""),
            "error": "" if running else str(ping.get("error") or ""),
        }

    def _upsert_meta(self, conv_id: str, **fields: Any) -> None:
        with self._meta_lock:
            cur = self._conv_meta.setdefault(conv_id, {})
            for k, v in fields.items():
                if v is not None and v != "":
                    cur[k] = v

    def _get_meta(self, conv_id: str) -> dict[str, Any]:
        with self._meta_lock:
            return dict(self._conv_meta.get(conv_id) or {})

    def list_conversations(self, *, limit: int = 100, include_archived: bool = False) -> dict[str, Any]:
        self.approvals.touch_active_client()
        bridge = self.bridge_status()
        projects = scan_local_projects(self.projects_dir)
        proj_names = {str(p["id"]): str(p.get("name") or "") for p in projects}
        merged: dict[str, dict[str, Any]] = {}

        for item in scan_brain_conversations(self.brain_dir, limit=max(limit, 80)):
            merged[item["id"]] = {
                "id": item["id"],
                "title": item["title"],
                "summary": item["summary"],
                "project_id": "",
                "workspace_label": "",
                "model": item["model"],
                "run_state": "RUN_STATE_IDLE",
                "last_user_input": item["summary"],
                "last_tool": item["last_tool"],
                "last_reply_excerpt": item["last_reply_excerpt"],
                "transcript_path": item["transcript_path"],
                "pinned": False,
                "starred": False,
                "archived": False,
                "updated_at": item["updated_at"],
            }

        with self._meta_lock:
            meta_snap = {cid: dict(v) for cid, v in self._conv_meta.items()}
        for cid, row in meta_snap.items():
            cur = merged.get(cid) or {"id": cid, "pinned": False, "starred": False, "archived": False}
            ws = str(row.get("workspace_path") or "")
            cur.update(
                {
                    "title": row.get("title") or cur.get("title") or cid[:8],
                    "summary": row.get("summary") or cur.get("summary") or row.get("last_user_input") or "",
                    "project_id": row.get("project_id") or cur.get("project_id") or "",
                    "workspace_label": Path(ws).name if ws else cur.get("workspace_label", ""),
                    "model": row.get("model_name") or cur.get("model") or "",
                    "run_state": row.get("run_state") or cur.get("run_state") or "RUN_STATE_IDLE",
                    "last_user_input": row.get("last_user_input") or cur.get("last_user_input") or "",
                    "last_tool": row.get("last_tool") or cur.get("last_tool") or "",
                    "last_reply_excerpt": row.get("last_reply_excerpt") or cur.get("last_reply_excerpt") or "",
                    "updated_at": max(str(row.get("updated_at") or ""), str(cur.get("updated_at") or "")),
                }
            )
            merged[cid] = cur

        authoritative_ids: set[str] | None = None
        if bridge["sidecar_running"] and bridge["has_ls_env"]:
            ls_res = self._sidecar_request(
                "POST",
                "/conversations/list",
                {"pageSize": min(200, max(100, limit * 2)), "includeArchived": include_archived},
                timeout=3.5,
            )
            if ls_res.get("ok"):
                authoritative_ids = set()
                for conv in (ls_res.get("data") or {}).get("conversations") or []:
                    cid = str(conv.get("id") or "").strip()
                    if not cid:
                        continue
                    authoritative_ids.add(cid)
                    ann = conv.get("annotations") or {}
                    meta = conv.get("metadata") or {}
                    st = conv.get("state") or {}
                    pid = str(meta.get("projectId") or "")
                    cur = merged.get(cid) or {"id": cid}
                    cur.update(
                        {
                            "title": str(ann.get("title") or st.get("summary") or cur.get("title") or cid[:8]),
                            "summary": str(st.get("summary") or cur.get("summary") or ""),
                            "project_id": pid or cur.get("project_id", ""),
                            "workspace_label": proj_names.get(pid) or cur.get("workspace_label", ""),
                            "run_state": str(st.get("runState") or cur.get("run_state") or "RUN_STATE_IDLE"),
                            "pinned": bool(ann.get("pinned")),
                            "starred": bool(ann.get("starred")),
                            "archived": bool(ann.get("archived")),
                            "updated_at": str(st.get("updateTime") or cur.get("updated_at") or ""),
                        }
                    )
                    merged[cid] = cur

        pending_counts = self.approvals.pending_counts_by_conversation()
        pending_q_ids = self.approvals.pending_question_ids()
        items: list[dict[str, Any]] = []
        for cur in merged.values():
            if authoritative_ids is not None and str(cur.get("id") or "") not in authoritative_ids:
                continue
            if cur.get("archived") and not include_archived:
                continue
            pid = str(cur.get("project_id") or "")
            if pid and not cur.get("workspace_label"):
                cur["workspace_label"] = proj_names.get(pid, "")
            cur["is_running"] = cur.get("run_state") == "RUN_STATE_RUNNING"
            cur["time_label"] = format_relative_age(str(cur.get("updated_at") or ""))
            cur["pending_approval_count"] = int(pending_counts.get(str(cur["id"]), 0))
            cur["has_pending_question"] = str(cur["id"]) in pending_q_ids
            items.append(cur)

        items.sort(
            key=lambda it: (
                1 if it.get("pending_approval_count", 0) > 0 else 0,
                1 if it.get("pinned") else 0,
                1 if it.get("is_running") else 0,
                str(it.get("updated_at") or ""),
            ),
            reverse=True,
        )
        return {
            "bridge": bridge,
            "projects": projects,
            "conversations": items[: max(1, limit)],
        }

    def get_detail(
        self,
        conv_id: str,
        *,
        limit: int = 40,
        after_step: int = 0,
        before_step: int = 0,
        approval_intercept: bool = False,
    ) -> dict[str, Any] | None:
        cid = (conv_id or "").strip()
        if not _CONV_ID_RE.match(cid):
            return None
        self.approvals.touch_connected_viewer(cid)
        if approval_intercept:
            self.approvals.touch_approval_viewer(cid)

        bridge = self.bridge_status()
        projects = scan_local_projects(self.projects_dir)
        proj_by_id = {str(p["id"]): p for p in projects}
        meta_row = self._get_meta(cid)
        parsed = parse_transcript_detail(
            cid,
            max_messages=limit,
            after_step=after_step,
            before_step=before_step,
            brain_root=self.brain_dir,
        )

        ls_conv: dict[str, Any] = {}
        if bridge["sidecar_running"] and bridge["has_ls_env"]:
            ls_res = self._sidecar_request("POST", "/conversations/get", {"conversationId": cid}, timeout=3.0)
            if ls_res.get("ok"):
                data = ls_res.get("data") or {}
                ls_conv = data.get("conversation") or data

        tpath = self.brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
        if not meta_row and not tpath.is_file() and not ls_conv:
            return None

        ann = ls_conv.get("annotations") or {}
        meta = ls_conv.get("metadata") or {}
        st = ls_conv.get("state") or {}
        pid = str(meta.get("projectId") or meta_row.get("project_id") or "")
        proj_info = proj_by_id.get(pid) or {}
        ws = str(meta_row.get("workspace_path") or "") or str(proj_info.get("workspace_path") or "")
        run_state = str(st.get("runState") or meta_row.get("run_state") or "RUN_STATE_IDLE")
        updated_at = str(st.get("updateTime") or meta_row.get("updated_at") or "")
        if not updated_at and tpath.is_file():
            try:
                updated_at = datetime.fromtimestamp(tpath.stat().st_mtime, tz=timezone.utc).isoformat()
            except OSError:
                pass
        title = (
            str(ann.get("title") or "").strip()
            or str(meta_row.get("title") or "").strip()
            or str(st.get("summary") or "").strip()
            or (parsed["first_user"].splitlines()[0][:64] if parsed["first_user"] else cid[:8])
        )
        model_raw = str(meta_row.get("model_name") or parsed["model"] or "")
        is_full = after_step == 0 and before_step == 0
        active_q = self.approvals.overlay_question_state(cid, parsed)
        return {
            "id": cid,
            "title": title,
            "summary": str(st.get("summary") or meta_row.get("summary") or parsed["first_user"]),
            "project_id": pid,
            "workspace_path": ws,
            "workspace_label": str(proj_info.get("name") or (Path(ws).name if ws else "")),
            "model": model_raw,
            "model_short": _format_model_short(model_raw),
            "models": fetch_live_models() if is_full else [],
            "run_state": run_state,
            "is_running": run_state == "RUN_STATE_RUNNING",
            "active_tool": str(meta_row.get("last_tool") or parsed["active_tool"] or ""),
            "updated_at": updated_at,
            "time_label": format_relative_age(updated_at),
            "max_step": parsed["max_step"],
            "min_step": parsed["min_step"],
            "has_more": parsed["has_more"],
            "messages": parsed["messages"],
            "steps": parsed["steps"],
            "artifacts": parsed["artifacts"],
            "active_question": active_q,
            "pending_feedback_artifact": parsed["pending_feedback_artifact"],
            "pending_approvals": self.approvals.list_pending(conv_id=cid),
            "mobile_approval_enabled": self.approvals.is_approval_intercept_active(cid),
            "git_summary": get_workspace_git_summary(ws) if (ws and is_full) else None,
            "pinned": bool(ann.get("pinned")),
            "starred": bool(ann.get("starred")),
            "archived": bool(ann.get("archived")),
            "bridge": bridge,
        }

    def read_artifact(self, conv_id: str, raw_path: str) -> dict[str, Any] | None:
        cleaned = (raw_path or "").strip()
        if not cleaned:
            return None
        cand = Path(cleaned).expanduser()
        if not cand.is_file():
            conv_cand = self.brain_dir / conv_id / cleaned
            if conv_cand.is_file():
                cand = conv_cand
            else:
                return None
        try:
            resolved = cand.resolve()
            raw_bytes = resolved.read_bytes()
            if len(raw_bytes) > _MAX_HTTP_BODY_BYTES:
                content = raw_bytes[:_MAX_HTTP_BODY_BYTES].decode("utf-8", errors="replace") + "\n\n... (truncated)"
            else:
                content = raw_bytes.decode("utf-8", errors="replace")
            return {"filename": resolved.name, "path": str(resolved), "content": content}
        except OSError:
            return None

    def get_diff(self, conv_id: str, *, scope: str = "") -> dict[str, Any]:
        det = self.get_detail(conv_id, limit=1)
        ws = str((det or {}).get("workspace_path") or "")
        return get_workspace_git_diff(ws, scope=scope)

    def send_message(
        self,
        conv_id: str,
        prompt: str,
        *,
        quote_text: str = "",
        model: str = "",
        image_paths: list[str] | None = None,
    ) -> dict[str, Any]:
        cid = (conv_id or "").strip()
        if not _CONV_ID_RE.match(cid):
            raise ValueError("Invalid conversation ID")
        composed = f"> {quote_text.strip()}\n\n{prompt.strip()}".strip() if quote_text.strip() else prompt.strip()
        clean_images = [str(p).strip() for p in (image_paths or []) if str(p).strip()]
        if not composed and not clean_images:
            raise ValueError("Prompt must not be empty")
        if not clean_images and self.approvals.get_pending_question(cid):
            return self.answer_question(cid, answer=composed)

        body: dict[str, Any] = {"conversationId": cid, "prompt": composed}
        if model.strip():
            body["model"] = model.strip()
        if clean_images:
            body["imagePaths"] = clean_images
        res = self._sidecar_request("POST", "/conversations/send", body, timeout=25.0)
        if not res.get("ok"):
            if res.get("unreachable"):
                raise RuntimeError(
                    "agyd-bridge Sidecar is not running: run `agyd setup` and restart Antigravity Desktop "
                    "(or enable `agyd Antigravity Bridge` in Antigravity plugins)."
                )
            raise RuntimeError(str(res.get("stderr") or res.get("error") or "Failed to send message via sidecar"))

        parsed = parse_transcript_detail(cid, max_messages=4, brain_root=self.brain_dir)
        raw_q = parsed.get("active_question")
        desktop_blocking = bool(isinstance(raw_q, dict) and not raw_q.get("answered") and raw_q.get("questions"))
        now = _now_iso()
        self._upsert_meta(cid, run_state="RUN_STATE_RUNNING", last_user_input=prompt[:400], updated_at=now)
        self._bump_sse(cid)
        return {
            "ok": True,
            "conversation_id": cid,
            "run_state": "RUN_STATE_RUNNING",
            "stdout": str(res.get("stdout") or ""),
            "desktop_question_blocking": desktop_blocking,
        }

    def answer_question(self, conv_id: str, *, answer: str = "", handoff_to_desktop: bool = False) -> dict[str, Any]:
        cid = (conv_id or "").strip()
        if not _CONV_ID_RE.match(cid):
            raise ValueError("Invalid conversation ID")
        if self.approvals.get_pending_question(cid):
            res = self.approvals.resolve_question(cid, answer_text=answer, handoff_to_desktop=handoff_to_desktop)
            self._upsert_meta(cid, run_state="RUN_STATE_RUNNING", last_user_input=answer[:400], updated_at=_now_iso())
            return res
        if handoff_to_desktop:
            return {"ok": True, "conversation_id": cid, "handoff_to_desktop": True, "already_on_desktop": True}
        return {
            "ok": True,
            "conversation_id": cid,
            "resolved_question": False,
            "desktop_question_blocking": True,
        }

    def create_conversation(
        self,
        prompt: str,
        *,
        title: str = "",
        project_id: str = "",
        model: str = "",
        image_paths: list[str] | None = None,
    ) -> dict[str, Any]:
        text = (prompt or "").strip()
        clean_images = [str(p).strip() for p in (image_paths or []) if str(p).strip()]
        if not text and not clean_images:
            raise ValueError("Prompt must not be empty")
        body: dict[str, Any] = {"prompt": text, "title": title.strip(), "projectId": project_id.strip(), "model": model.strip()}
        if clean_images:
            body["imagePaths"] = clean_images
        res = self._sidecar_request("POST", "/conversations/create", body, timeout=25.0)
        if not res.get("ok"):
            if res.get("unreachable"):
                raise RuntimeError("agyd-bridge Sidecar is not running: run `agyd setup` and restart Antigravity Desktop.")
            raise RuntimeError(str(res.get("stderr") or res.get("error") or "Failed to create conversation"))
        cid = str(res.get("conversation_id") or "").strip()
        if not cid:
            m = re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", str(res.get("stdout") or ""), re.I)
            if m:
                cid = m.group(0)
        if cid and _CONV_ID_RE.match(cid):
            self._upsert_meta(
                cid,
                title=title.strip() or text.splitlines()[0][:64],
                project_id=project_id.strip(),
                run_state="RUN_STATE_RUNNING",
                last_user_input=text[:400],
                updated_at=_now_iso(),
            )
            self._bump_sse(cid)
        return {"ok": True, "conversation_id": cid, "stdout": str(res.get("stdout") or "")}

    def update_conversation(self, conv_id: str, annotations: dict[str, Any]) -> dict[str, Any]:
        cid = (conv_id or "").strip()
        if not _CONV_ID_RE.match(cid):
            raise ValueError("Invalid conversation ID")
        res = self._sidecar_request("POST", "/conversations/update", {"conversationId": cid, "annotations": annotations}, timeout=8.0)
        if not res.get("ok"):
            raise RuntimeError(str(res.get("error") or "Failed to update conversation (is agyd-bridge Sidecar running?)"))
        if annotations.get("title"):
            self._upsert_meta(cid, title=str(annotations["title"]))
        self._bump_sse(cid)
        return {"ok": True, "conversation_id": cid, "data": res.get("data") or {}}

    def delete_conversation(self, conv_id: str) -> dict[str, Any]:
        cid = (conv_id or "").strip()
        if not _CONV_ID_RE.match(cid):
            raise ValueError("Invalid conversation ID")
        res = self._sidecar_request("POST", "/conversations/delete", {"conversationId": cid}, timeout=8.0)
        if not res.get("ok"):
            raise RuntimeError(str(res.get("error") or "Failed to delete conversation (is agyd-bridge Sidecar running?)"))
        with self._meta_lock:
            self._conv_meta.pop(cid, None)
        self._bump_sse(cid)
        return {"ok": True, "conversation_id": cid}

    def handle_hook_event(self, payload: dict[str, Any]) -> dict[str, Any]:
        event = str(payload.get("event") or "").strip()
        conv_id = str(payload.get("conversation_id") or "").strip()
        root_id = str(payload.get("root_conversation_id") or conv_id).strip()
        is_subagent = bool(payload.get("is_subagent"))
        target_id = root_id if (is_subagent and _CONV_ID_RE.match(root_id)) else conv_id
        if not _CONV_ID_RE.match(target_id):
            return {"ok": False, "ignored": True}

        ws_list = payload.get("workspace_paths") or []
        ws_path = str(ws_list[0]) if isinstance(ws_list, list) and ws_list else ""
        run_state = "RUN_STATE_IDLE" if (event == "Stop" and not is_subagent) else "RUN_STATE_RUNNING"
        tool_name = str(payload.get("tool_name") or "") if run_state == "RUN_STATE_RUNNING" else ""
        excerpt = str(payload.get("last_reply_excerpt") or "").strip()[:420]
        last_input = clean_user_request(str(payload.get("last_user_input") or ""))[:400]
        now = _now_iso()
        self._upsert_meta(
            target_id,
            workspace_path=ws_path,
            model_name=str(payload.get("model_name") or ""),
            run_state=run_state,
            last_user_input=last_input,
            last_tool=tool_name[:60],
            last_reply_excerpt=excerpt,
            updated_at=now,
        )
        self._push_lifecycle_event(
            {
                "event": "hook",
                "hook_event": event,
                "conversation_id": target_id,
                "is_subagent": is_subagent,
                "run_state": run_state,
                "tool_name": tool_name[:60],
                "last_reply_excerpt": excerpt,
                "last_user_input": last_input,
                "workspace_path": ws_path,
                "model_name": str(payload.get("model_name") or ""),
                "created_at": now,
            }
        )
        return {"ok": True, "conversation_id": target_id, "run_state": run_state}

    def handle_pre_tool_use(self, payload: dict[str, Any]) -> dict[str, Any]:
        conv_id = str(payload.get("conversation_id") or "").strip()
        root_id = str(payload.get("root_conversation_id") or conv_id).strip()
        is_subagent = bool(payload.get("is_subagent"))
        target_id = root_id if (is_subagent and _CONV_ID_RE.match(root_id)) else conv_id
        if not _CONV_ID_RE.match(target_id):
            return {}
        tool_name = str(payload.get("tool_name") or "")
        tool_args = payload.get("tool_args") if isinstance(payload.get("tool_args"), dict) else {}
        is_ask = is_ask_question_tool(tool_name)
        active_client = self.approvals.has_active_client()
        if is_ask:
            log_event(
                "INFO",
                "pre_tool",
                f"ask_question received conv={target_id[:12]} active_client={active_client} viewer={self.approvals.has_connected_viewer(target_id)}",
            )
        res = self.approvals.handle_pre_tool_use(
            conv_id=target_id,
            tool_name=tool_name,
            tool_args=tool_args,
            step_idx=int(payload.get("step_idx") or 0),
            timeout_sec=float(payload.get("timeout_sec") or 150.0),
        )
        if is_ask or res:
            log_event(
                "INFO",
                "pre_tool",
                f"conv={target_id[:12]} tool={tool_name} -> decision={res.get('decision', 'passthrough')}",
            )
        return res


class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def create_daemon_server(
    service: AgydDaemonService,
    *,
    host: str = DEFAULT_DAEMON_HOST,
    port: int = DEFAULT_DAEMON_PORT,
) -> ThreadingHTTPServer:
    """Create a configured stdlib HTTP+SSE server for `agyd serve`."""

    class AgydDaemonHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            log_event("INFO", "daemon", f"{self.address_string()} {fmt % args}")

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return {}
            if length > _MAX_HTTP_BODY_BYTES:
                raise ValueError("Payload too large")
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}

        def _check_api_auth(self) -> bool:
            if not service.api_token:
                return True
            tok = (self.headers.get("X-Agyd-Token") or "").strip()
            if not tok:
                auth = (self.headers.get("Authorization") or "").strip()
                if auth.lower().startswith("bearer "):
                    tok = auth[7:].strip()
            return bool(tok) and hmac.compare_digest(tok, service.api_token)

        def _check_hook_auth(self) -> bool:
            client_ip = (self.client_address[0] if self.client_address else "").strip()
            if client_ip not in ("127.0.0.1", "::1", "localhost"):
                self._send_json(403, {"detail": "Loopback only"})
                return False
            secret = (self.headers.get("X-Agyd-Bridge-Secret") or "").strip()
            if not verify_bridge_secret(secret, state_path=service.bridge_state_path):
                self._send_json(401, {"detail": "Invalid bridge secret"})
                return False
            return True

        def _stream_lifecycle_sse(self, since_seq: int) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()

            cursor = since_seq if since_seq >= 0 else service.current_lifecycle_seq()
            last_ver = -1
            last_ping = time.monotonic()
            try:
                self.wfile.write(b": connected\n\n")
                self.wfile.flush()
                while True:
                    events = service.get_lifecycle_events_since(cursor)
                    for evt in events:
                        cursor = max(cursor, int(evt.get("seq") or cursor))
                        frame = f"event: lifecycle\ndata: {json.dumps(evt, ensure_ascii=False)}\n\n".encode("utf-8")
                        self.wfile.write(frame)
                        self.wfile.flush()
                    now = time.monotonic()
                    if now - last_ping >= 15.0:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                        last_ping = now
                    last_ver = service.wait_sse_tick(last_ver, timeout=1.0)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def _stream_sse(self, conv_id: str, after_step: int, approval_intercept: bool) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()

            service.approvals.register_connected_viewer(conv_id)
            if approval_intercept:
                service.approvals.register_approval_viewer(conv_id)
            cur_step = max(0, after_step)
            initialized = after_step > 0
            last_state_sig = ""
            last_ver = -1
            last_ping = time.monotonic()

            def _write_sse(evt_name: str, obj: dict[str, Any]) -> None:
                frame = f"event: {evt_name}\ndata: {json.dumps(obj, ensure_ascii=False)}\n\n".encode("utf-8")
                self.wfile.write(frame)
                self.wfile.flush()

            try:
                while True:
                    det = service.get_detail(
                        conv_id,
                        limit=30,
                        after_step=cur_step if initialized else 0,
                        approval_intercept=approval_intercept,
                    )
                    if det is not None:
                        state_obj = {
                            "is_running": det["is_running"],
                            "active_tool": det["active_tool"],
                            "time_label": det.get("time_label", ""),
                            "workspace_label": det.get("workspace_label", ""),
                            "model": det.get("model", ""),
                            "can_send": bool((det.get("bridge") or {}).get("can_send")),
                            "steps": det["steps"],
                            "artifacts": det["artifacts"],
                            "pending_approvals": det["pending_approvals"],
                            "active_question": det["active_question"],
                            "pending_feedback_artifact": det["pending_feedback_artifact"],
                            "mobile_approval_enabled": det["mobile_approval_enabled"],
                        }
                        sig = json.dumps(state_obj, sort_keys=True, ensure_ascii=False)
                        if sig != last_state_sig:
                            last_state_sig = sig
                            _write_sse("state", state_obj)
                        new_msgs = det.get("messages") or []
                        new_max = int(det.get("max_step") or cur_step)
                        if initialized and new_msgs and new_max > cur_step:
                            _write_sse("delta", {"messages": new_msgs, "max_step": new_max})
                            cur_step = max(cur_step, new_max)
                        elif not initialized:
                            cur_step = max(cur_step, new_max)
                            initialized = True
                    now = time.monotonic()
                    if now - last_ping >= 15.0:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                        last_ping = now
                    last_ver = service.wait_sse_tick(last_ver, timeout=0.9)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                if approval_intercept:
                    service.approvals.unregister_approval_viewer(conv_id)
                service.approvals.unregister_connected_viewer(conv_id)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path.rstrip("/") or "/"
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/health":
                self._send_json(200, {"ok": True, "daemon": "agyd", "version": __version__})
                return
            if not self._check_api_auth():
                self._send_json(401, {"detail": "Unauthorized"})
                return

            if path == "/api/v1/agy/status":
                self._send_json(200, service.bridge_status())
                return
            if path == "/api/v1/agy/events":
                since_raw = (qs.get("since") or ["-1"])[0]
                try:
                    since_seq = int(since_raw)
                except ValueError:
                    since_seq = -1
                self._stream_lifecycle_sse(since_seq)
                return
            if path == "/api/v1/agy/models":
                self._send_json(200, {"models": fetch_live_models()})
                return
            if path == "/api/v1/agy/conversations":
                limit = int((qs.get("limit") or ["100"])[0] or 100)
                inc = str((qs.get("include_archived") or ["false"])[0]).lower() in ("1", "true", "yes")
                self._send_json(200, service.list_conversations(limit=limit, include_archived=inc))
                return

            m_ev = re.match(r"^/api/v1/agy/conversations/([^/]+)/events$", path)
            if m_ev:
                cid = urllib.parse.unquote(m_ev.group(1))
                after_step = int((qs.get("after_step") or ["0"])[0] or 0)
                ai = str((qs.get("approval_intercept") or ["0"])[0]).lower() in ("1", "true")
                self._stream_sse(cid, after_step, ai)
                return

            m_diff = re.match(r"^/api/v1/agy/conversations/([^/]+)/diff$", path)
            if m_diff:
                cid = urllib.parse.unquote(m_diff.group(1))
                scope = str((qs.get("scope") or [""])[0])
                self._send_json(200, service.get_diff(cid, scope=scope))
                return

            m_art = re.match(r"^/api/v1/agy/conversations/([^/]+)/artifact$", path)
            if m_art:
                cid = urllib.parse.unquote(m_art.group(1))
                art_path = str((qs.get("path") or [""])[0])
                doc = service.read_artifact(cid, art_path)
                if not doc:
                    self._send_json(404, {"detail": "Artifact not found"})
                    return
                self._send_json(200, doc)
                return

            m_det = re.match(r"^/api/v1/agy/conversations/([^/]+)$", path)
            if m_det:
                cid = urllib.parse.unquote(m_det.group(1))
                limit = int((qs.get("limit") or ["40"])[0] or 40)
                after_step = int((qs.get("after_step") or ["0"])[0] or 0)
                before_step = int((qs.get("before_step") or ["0"])[0] or 0)
                ai = str((qs.get("approval_intercept") or ["0"])[0]).lower() in ("1", "true")
                det = service.get_detail(
                    cid, limit=limit, after_step=after_step, before_step=before_step, approval_intercept=ai
                )
                if not det:
                    self._send_json(404, {"detail": "Conversation not found"})
                    return
                self._send_json(200, det)
                return

            self._send_json(404, {"detail": "Not Found"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path.rstrip("/") or "/"

            # Internal hook routes use loopback + X-Agyd-Bridge-Secret
            if path == "/api/v1/agy/hook":
                if not self._check_hook_auth():
                    return
                try:
                    body = self._read_json()
                    self._send_json(200, service.handle_hook_event(body))
                except Exception as exc:
                    self._send_json(400, {"detail": str(exc)})
                return

            if path == "/api/v1/agy/hook/pre-tool":
                if not self._check_hook_auth():
                    return
                try:
                    body = self._read_json()
                    self._send_json(200, service.handle_pre_tool_use(body))
                except Exception as exc:
                    self._send_json(400, {"detail": str(exc)})
                return

            if not self._check_api_auth():
                self._send_json(401, {"detail": "Unauthorized"})
                return

            try:
                body = self._read_json()
            except Exception as exc:
                self._send_json(400, {"detail": str(exc)})
                return

            try:
                if path == "/api/v1/agy/projects":
                    res = create_local_project(
                        str(body.get("path") or ""),
                        name=str(body.get("name") or ""),
                        create_dir=bool(body.get("create_dir")),
                        projects_dir=service.projects_dir,
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/v1/agy/conversations/new":
                    raw_imgs = body.get("image_paths") or body.get("imagePaths")
                    res = service.create_conversation(
                        str(body.get("prompt") or ""),
                        title=str(body.get("title") or ""),
                        project_id=str(body.get("project_id") or ""),
                        model=str(body.get("model") or ""),
                        image_paths=raw_imgs if isinstance(raw_imgs, list) else None,
                    )
                    self._send_json(200, res)
                    return

                m_send = re.match(r"^/api/v1/agy/conversations/([^/]+)/send$", path)
                if m_send:
                    cid = urllib.parse.unquote(m_send.group(1))
                    raw_imgs = body.get("image_paths") or body.get("imagePaths")
                    res = service.send_message(
                        cid,
                        str(body.get("prompt") or ""),
                        quote_text=str(body.get("quote_text") or ""),
                        model=str(body.get("model") or ""),
                        image_paths=raw_imgs if isinstance(raw_imgs, list) else None,
                    )
                    self._send_json(200, res)
                    return

                m_ans = re.match(r"^/api/v1/agy/conversations/([^/]+)/answer-question$", path)
                if m_ans:
                    cid = urllib.parse.unquote(m_ans.group(1))
                    res = service.answer_question(
                        cid,
                        answer=str(body.get("answer") or ""),
                        handoff_to_desktop=bool(body.get("handoff_to_desktop")),
                    )
                    self._send_json(200, res)
                    return

                m_upd = re.match(r"^/api/v1/agy/conversations/([^/]+)/update$", path)
                if m_upd:
                    cid = urllib.parse.unquote(m_upd.group(1))
                    ann = {k: v for k, v in body.items() if k in ("title", "pinned", "starred", "archived") and v is not None}
                    self._send_json(200, service.update_conversation(cid, ann))
                    return

                m_del = re.match(r"^/api/v1/agy/conversations/([^/]+)/delete$", path)
                if m_del:
                    cid = urllib.parse.unquote(m_del.group(1))
                    self._send_json(200, service.delete_conversation(cid))
                    return

                m_am = re.match(r"^/api/v1/agy/conversations/([^/]+)/approval-mode$", path)
                if m_am:
                    cid = urllib.parse.unquote(m_am.group(1))
                    enabled = service.approvals.set_approval_mode(cid, bool(body.get("enabled")))
                    self._send_json(200, {"ok": True, "conversation_id": cid, "mobile_approval_enabled": enabled})
                    return

                m_res = re.match(r"^/api/v1/agy/approvals/([^/]+)/resolve$", path)
                if m_res:
                    aid = urllib.parse.unquote(m_res.group(1))
                    res = service.approvals.resolve(
                        aid,
                        decision=str(body.get("decision") or ""),
                        reason=str(body.get("reason") or ""),
                        always_allow_tool=bool(body.get("always_allow_tool")),
                    )
                    self._send_json(200, res)
                    return

                self._send_json(404, {"detail": "Not Found"})
            except ValueError as exc:
                self._send_json(400, {"detail": str(exc)})
            except KeyError as exc:
                self._send_json(404, {"detail": str(exc)})
            except RuntimeError as exc:
                self._send_json(503, {"detail": str(exc)})
            except Exception as exc:
                log_event("ERROR", "daemon", f"POST {path} error: {exc}", exc=exc)
                self._send_json(500, {"detail": str(exc)})

    return _ReusableThreadingHTTPServer((host, port), AgydDaemonHandler)


def _daemon_pid_path() -> Path:
    return resolve_state_dir() / "daemon.pid"


def _daemon_log_path() -> Path:
    return resolve_state_dir() / "daemon.log"


def is_daemon_healthy(base_url: str, *, timeout: float = 0.6) -> bool:
    url = base_url.rstrip("/") + "/health"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(urllib.request.Request(url, method="GET"), timeout=timeout) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8", "replace") or "{}")
                return bool(data.get("ok"))
    except Exception:
        return False
    return False


def ensure_local_daemon(base_url: str, *, wait_sec: float = 3.0, force_port: bool = False) -> bool:
    """Auto-start local `agyd serve` in background when targeting default localhost daemon."""
    if os.environ.get("AGYD_NO_AUTO_DAEMON") == "1":
        return False
    parsed = urllib.parse.urlparse(base_url)
    host = (parsed.hostname or "").strip()
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if parsed.scheme != "http" or host not in ("127.0.0.1", "localhost", "::1"):
        return False
    if not force_port and port != DEFAULT_DAEMON_PORT:
        return False
    if is_daemon_healthy(base_url, timeout=0.45):
        return True

    state_dir = resolve_state_dir()
    state_dir.mkdir(parents=True, exist_ok=True)
    log_path = _daemon_log_path()
    script_path = str(Path(__file__).resolve())
    cmd = [sys.executable, script_path, "--host", "127.0.0.1", "--port", str(port)]
    try:
        with log_path.open("a", encoding="utf-8") as lf:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=lf,
                stderr=lf,
                start_new_session=True,
                close_fds=True,
            )
        _daemon_pid_path().write_text(f"{proc.pid}\n", encoding="utf-8")
    except Exception as exc:
        log_event("ERROR", "daemon", f"Failed to auto-start agyd serve: {exc}", exc=exc)
        return False

    deadline = time.monotonic() + max(0.5, wait_sec)
    while time.monotonic() < deadline:
        if is_daemon_healthy(base_url, timeout=0.35):
            return True
        time.sleep(0.08)
    return False


def stop_local_daemon() -> bool:
    """Stop a background `agyd serve` daemon recorded in daemon.pid."""
    pid_file = _daemon_pid_path()
    if not pid_file.is_file():
        return False
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
        os.kill(pid, signal.SIGTERM)
        pid_file.unlink(missing_ok=True)
        return True
    except Exception:
        pid_file.unlink(missing_ok=True)
        return False


def run_daemon(
    *,
    host: str = DEFAULT_DAEMON_HOST,
    port: int = DEFAULT_DAEMON_PORT,
    api_token: str = "",
) -> int:
    # Ensure bridge.json daemon_url stays synced when running on localhost
    if host in ("127.0.0.1", "localhost", "0.0.0.0"):
        load_or_create_bridge_state(daemon_url=f"http://127.0.0.1:{port}")
    service = AgydDaemonService(api_token=api_token)
    server = create_daemon_server(service, host=host, port=port)
    pid_file = _daemon_pid_path()
    try:
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        pid_file.write_text(f"{os.getpid()}\n", encoding="utf-8")
    except OSError:
        pass
    log_event("INFO", "daemon", f"agyd serve listening on http://{host}:{port} (version={__version__})")
    sys.stderr.write(f"[agyd] Serving Antigravity Desktop API on http://{host}:{port}\n")
    sys.stderr.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        try:
            if pid_file.is_file() and pid_file.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_file.unlink(missing_ok=True)
        except OSError:
            pass
    return 0


def main(argv: list[str] | None = None) -> int:
    import argparse

    p = argparse.ArgumentParser(prog="agyd serve", description="Standalone HTTP+SSE daemon for agyd.")
    p.add_argument("--host", default=os.environ.get("AGYD_DAEMON_HOST", DEFAULT_DAEMON_HOST))
    p.add_argument("--port", type=int, default=int(os.environ.get("AGYD_DAEMON_PORT", str(DEFAULT_DAEMON_PORT))))
    p.add_argument("--token", default=os.environ.get("AGYD_API_TOKEN", ""))
    args = p.parse_args(argv)
    return run_daemon(host=args.host, port=args.port, api_token=args.token)


if __name__ == "__main__":
    raise SystemExit(main())
