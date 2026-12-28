"""Zero-dependency HTTP+JSON and W3C SSE streaming client for AGY Desktop Hub APIs."""

from __future__ import annotations

import http.client
import json
import socket
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Iterator

from . import __version__
from .config import AgydConfig
from .i18n import tr
from .projects import create_local_project


class AgydAPIError(RuntimeError):
    """Raised when the AGY Desktop Hub returns an HTTP or connectivity error."""

    def __init__(self, message: str, status_code: int = 0) -> None:
        super().__init__(message)
        self.status_code = status_code


class AgydClient:
    """Thread-safe REST + SSE client against an AGY Desktop Hub (`/api/v1/agy/...`)."""

    def __init__(self, config: AgydConfig) -> None:
        self.config = config
        # Bypass host HTTP proxies so loopback & Tailscale IPs connect directly.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _headers(self, *, accept: str = "application/json", content_type: str = "") -> dict[str, str]:
        hdrs = {
            "Accept": accept,
            "User-Agent": f"agyd/{__version__}",
            "X-Larum-Demo": "0",
            "X-Larum-Node-Id": self.config.node_id,
        }
        if self.config.api_token:
            hdrs["X-Larum-Token"] = self.config.api_token
        if content_type:
            hdrs["Content-Type"] = content_type
        return hdrs

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        url = f"{self.config.base_url}/{path.lstrip('/')}"
        if query:
            clean_q = {k: str(v) for k, v in query.items() if v is not None and v != ""}
            if clean_q:
                url = f"{url}?{urllib.parse.urlencode(clean_q)}"
        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            url,
            data=raw_body,
            headers=self._headers(content_type="application/json" if raw_body is not None else ""),
            method=method,
        )
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                data = json.loads(raw) if raw.strip() else {}
                return data if isinstance(data, dict) else {"data": data}
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                err_raw = exc.read().decode("utf-8", "replace")
                err_obj = json.loads(err_raw)
                detail = str(err_obj.get("detail") or err_obj.get("error") or err_raw[:240])
            except Exception:
                detail = f"HTTP {exc.code}"
            raise AgydAPIError(f"HTTP {exc.code}: {detail}", status_code=exc.code) from exc
        except Exception as exc:
            raise AgydAPIError(tr("client.connect_err", url=self.config.base_url, exc=exc)) from exc

    def status(self) -> dict[str, Any]:
        return self._request_json("GET", "api/v1/agy/status", timeout=5.0)

    def models(self) -> list[dict[str, str]]:
        res = self._request_json("GET", "api/v1/agy/models", timeout=5.0)
        items = res.get("models")
        return items if isinstance(items, list) else []

    def list_conversations(self, *, limit: int = 100, include_archived: bool = False) -> dict[str, Any]:
        q: dict[str, Any] = {"limit": limit}
        if include_archived:
            q["include_archived"] = "true"
        return self._request_json("GET", "api/v1/agy/conversations", query=q, timeout=8.0)

    def create_project(self, path: str, *, name: str = "", create_dir: bool = False) -> dict[str, Any]:
        """Register a folder as an Antigravity Desktop project via Hub API (with local loopback fallback)."""
        body: dict[str, Any] = {"path": path, "name": name, "create_dir": bool(create_dir)}
        try:
            return self._request_json("POST", "api/v1/agy/projects", body=body, timeout=10.0)
        except AgydAPIError as exc:
            parsed = urllib.parse.urlparse(self.config.base_url)
            if exc.status_code == 404 and parsed.hostname in ("127.0.0.1", "localhost", "::1"):
                try:
                    return create_local_project(path, name=name, create_dir=create_dir)
                except ValueError as verr:
                    raise AgydAPIError(str(verr), status_code=400) from verr
            raise

    def get_detail(
        self,
        conv_id: str,
        *,
        limit: int = 40,
        after_step: int = 0,
        before_step: int = 0,
        approval_intercept: bool = False,
    ) -> dict[str, Any]:
        escaped = urllib.parse.quote(conv_id, safe="")
        q: dict[str, Any] = {"limit": limit, "approval_intercept": 1 if approval_intercept else 0}
        if after_step > 0:
            q["after_step"] = after_step
        if before_step > 0:
            q["before_step"] = before_step
        return self._request_json("GET", f"api/v1/agy/conversations/{escaped}", query=q, timeout=10.0)

    def get_diff(self, conv_id: str, *, scope: str = "") -> dict[str, Any]:
        escaped = urllib.parse.quote(conv_id, safe="")
        return self._request_json("GET", f"api/v1/agy/conversations/{escaped}/diff", query={"scope": scope}, timeout=12.0)

    def get_artifact(self, conv_id: str, path: str) -> dict[str, Any]:
        escaped = urllib.parse.quote(conv_id, safe="")
        return self._request_json(
            "GET", f"api/v1/agy/conversations/{escaped}/artifact", query={"path": path}, timeout=10.0
        )

    def send_message(
        self,
        conv_id: str,
        prompt: str,
        *,
        quote_text: str = "",
        model: str = "",
    ) -> dict[str, Any]:
        escaped = urllib.parse.quote(conv_id, safe="")
        body: dict[str, Any] = {"prompt": prompt}
        if quote_text:
            body["quote_text"] = quote_text
        if model:
            body["model"] = model
        return self._request_json("POST", f"api/v1/agy/conversations/{escaped}/send", body=body, timeout=25.0)

    def answer_question(
        self,
        conv_id: str,
        *,
        answer: str = "",
        handoff_to_desktop: bool = False,
        model: str = "",
    ) -> dict[str, Any]:
        escaped = urllib.parse.quote(conv_id, safe="")
        body: dict[str, Any] = {"answer": answer, "handoff_to_desktop": bool(handoff_to_desktop)}
        try:
            return self._request_json(
                "POST", f"api/v1/agy/conversations/{escaped}/answer-question", body=body, timeout=25.0
            )
        except AgydAPIError as exc:
            if exc.status_code == 404 and not handoff_to_desktop and answer.strip():
                return self.send_message(conv_id, answer, model=model)
            raise

    def create_conversation(
        self,
        prompt: str,
        *,
        title: str = "",
        project_id: str = "",
        model: str = "",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"prompt": prompt}
        if title:
            body["title"] = title
        if project_id:
            body["project_id"] = project_id
        if model:
            body["model"] = model
        return self._request_json("POST", "api/v1/agy/conversations/new", body=body, timeout=25.0)

    def update_conversation(
        self,
        conv_id: str,
        *,
        title: str | None = None,
        pinned: bool | None = None,
        starred: bool | None = None,
        archived: bool | None = None,
    ) -> dict[str, Any]:
        escaped = urllib.parse.quote(conv_id, safe="")
        body: dict[str, Any] = {}
        if title is not None:
            body["title"] = title
        if pinned is not None:
            body["pinned"] = pinned
        if starred is not None:
            body["starred"] = starred
        if archived is not None:
            body["archived"] = archived
        return self._request_json("POST", f"api/v1/agy/conversations/{escaped}/update", body=body, timeout=10.0)

    def delete_conversation(self, conv_id: str) -> dict[str, Any]:
        escaped = urllib.parse.quote(conv_id, safe="")
        return self._request_json("POST", f"api/v1/agy/conversations/{escaped}/delete", body={}, timeout=10.0)

    def resolve_approval(
        self,
        approval_id: str,
        *,
        decision: str,
        reason: str = "",
        always_allow_tool: bool = False,
    ) -> dict[str, Any]:
        escaped = urllib.parse.quote(approval_id, safe="")
        body: dict[str, Any] = {
            "decision": decision,
            "always_allow_tool": always_allow_tool,
        }
        if reason:
            body["reason"] = reason
        return self._request_json("POST", f"api/v1/agy/approvals/{escaped}/resolve", body=body, timeout=10.0)

    def set_approval_mode(self, conv_id: str, enabled: bool) -> dict[str, Any]:
        escaped = urllib.parse.quote(conv_id, safe="")
        return self._request_json(
            "POST", f"api/v1/agy/conversations/{escaped}/approval-mode", body={"enabled": enabled}, timeout=8.0
        )

    def stream_events(
        self,
        conv_id: str,
        *,
        after_step: int = 0,
        approval_intercept: bool = False,
        stop_event: threading.Event | None = None,
        on_open: Callable[[Callable[[], None]], None] | None = None,
        timeout: float = 80.0,
    ) -> Iterator[tuple[str, dict[str, Any]]]:
        """Stream W3C SSE frames `(event_name, json_payload)` with instant socket close on stop."""
        escaped = urllib.parse.quote(conv_id, safe="")
        parsed = urllib.parse.urlparse(self.config.base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        prefix = parsed.path.rstrip("/")
        ai_flag = 1 if approval_intercept else 0
        target = f"{prefix}/api/v1/agy/conversations/{escaped}/events?after_step={max(0, after_step)}&approval_intercept={ai_flag}"
        conn: http.client.HTTPConnection = (
            http.client.HTTPSConnection(host, port, timeout=timeout)
            if parsed.scheme == "https"
            else http.client.HTTPConnection(host, port, timeout=timeout)
        )

        def _force_close() -> None:
            sock = getattr(conn, "sock", None)
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
                try:
                    sock.close()
                except Exception:
                    pass
            try:
                conn.close()
            except Exception:
                pass

        if on_open is not None:
            on_open(_force_close)
        try:
            conn.request("GET", target, headers=self._headers(accept="text/event-stream"))
            resp = conn.getresponse()
            if resp.status >= 400:
                detail = resp.read(240).decode("utf-8", "replace")
                raise AgydAPIError(f"HTTP {resp.status}: {detail}", status_code=resp.status)
            event_name = ""
            data_lines: list[str] = []
            while True:
                if stop_event is not None and stop_event.is_set():
                    break
                raw_line = resp.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", "replace").rstrip("\r\n")
                if not line:
                    if data_lines:
                        raw_payload = "\n".join(data_lines)
                        evt = event_name or "message"
                        event_name = ""
                        data_lines = []
                        try:
                            obj = json.loads(raw_payload)
                            if isinstance(obj, dict):
                                yield evt, obj
                        except Exception:
                            pass
                    else:
                        event_name = ""
                    continue
                if line.startswith(":"):
                    continue
                if line.startswith("event:"):
                    event_name = line[6:].strip()
                elif line.startswith("data:"):
                    val = line[5:]
                    if val.startswith(" "):
                        val = val[1:]
                    data_lines.append(val)
        finally:
            _force_close()

    def fetch_bytes(self, path_or_url: str, *, timeout: float = 8.0, max_bytes: int = 25 * 1024 * 1024) -> bytes | None:
        """Download binary asset (e.g. `/api/v1/agy/uploads/...`) from the Hub with auth headers."""
        raw = (path_or_url or "").strip()
        if not raw:
            return None
        url = raw if raw.startswith(("http://", "https://")) else f"{self.config.base_url}/{raw.lstrip('/')}"
        req = urllib.request.Request(url, headers=self._headers(accept="*/*"), method="GET")
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                data = resp.read(max_bytes + 1)
                return data if len(data) <= max_bytes else None
        except Exception:
            return None
