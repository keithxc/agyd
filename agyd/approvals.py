"""Thread-safe in-memory PreToolUse approval & live ask_question coordinator for agyd daemon."""

from __future__ import annotations

import json
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

REMOTE_ASK_QUESTION_MARKER = (
    "REMOTE_ASK_QUESTION_ANSWERED: The user has already answered these ask_question prompts "
    "remotely via agyd. Do NOT call ask_question again for these items; treat the "
    "following as the user's authoritative answers and proceed immediately:"
)

GATED_TOOL_PREFIXES = ("mcp_", "mcp:", "browser_")
GATED_TOOL_NAMES = frozenset(
    {
        "run_command",
        "write_file",
        "edit_file",
        "multi_replace_file_content",
        "replace_file_content",
        "manage_task",
        "manage_subagents",
        "schedule",
    }
)
SAFE_READ_TOOLS = frozenset(
    {
        "read_file",
        "view_file",
        "find_by_name",
        "grep_search",
        "list_dir",
        "search_web",
        "update_steps",
        "ask_question",
    }
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def is_ask_question_tool(name: str) -> bool:
    low = (name or "").strip().lower()
    return low in ("ask_question", "ask_user_question", "cortex_step_type_ask_question")


def extract_ask_questions(tool_args: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Normalize `ask_question` tool arguments into a clean list of question dicts."""
    if not isinstance(tool_args, dict):
        return []
    raw_qs = tool_args.get("questions")
    if isinstance(raw_qs, str):
        try:
            raw_qs = json.loads(raw_qs)
        except Exception:
            return []
    if not isinstance(raw_qs, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_qs:
        if not isinstance(item, dict):
            continue
        q_text = str(item.get("question") or "").strip()
        opts_raw = item.get("options") or []
        opts = [str(o).strip() for o in opts_raw if str(o).strip()] if isinstance(opts_raw, list) else []
        if not q_text:
            continue
        out.append(
            {
                "question": q_text,
                "options": opts,
                "is_multi_select": bool(item.get("is_multi_select") or item.get("isMultiSelect")),
            }
        )
    return out


def summarize_tool_call(name: str, args: dict[str, Any] | None) -> dict[str, str]:
    """Build a concise preview of a tool call without leaking bulky file bodies."""
    tool = (name or "").strip()
    a = args if isinstance(args, dict) else {}
    command_preview = ""
    file_path = ""
    summary = tool

    if tool == "run_command":
        cmd = str(a.get("CommandLine") or a.get("command") or "").strip().strip('"')
        tsum = str(a.get("toolSummary") or "").strip().strip('"')
        command_preview = cmd[:500]
        summary = tsum or (cmd.splitlines()[0][:90] if cmd else "Run command")
    elif tool in ("write_file", "edit_file", "read_file", "view_file", "replace_file_content", "multi_replace_file_content"):
        fp = str(a.get("Path") or a.get("TargetFile") or a.get("AbsolutePath") or "").strip().strip('"')
        file_path = fp
        base = Path(fp).name if fp else ""
        summary = f"{tool} {base}".strip()
    elif tool == "search_web":
        q = str(a.get("query") or "").strip().strip('"')
        summary = f"search_web: {q[:60]}" if q else "search_web"
    elif tool == "schedule":
        summary = f"schedule {str(a.get('CronExpression') or a.get('DurationSeconds') or '')}".strip()
    elif tool == "manage_task":
        summary = f"manage_task {str(a.get('Action') or '')}".strip()
    else:
        brief_vals = [f"{k}={str(v)[:48]}" for k, v in list(a.items())[:3] if v not in (None, "", [], {})]
        summary = f"{tool}({', '.join(brief_vals)})" if brief_vals else tool

    preview_parts = []
    for k, v in list(a.items())[:6]:
        if k in ("Content", "Replacement", "Target") and isinstance(v, str) and len(v) > 120:
            preview_parts.append(f"{k}: ({len(v)} chars)")
        else:
            raw = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
            preview_parts.append(f"{k}: {raw[:140]}")

    return {
        "summary": summary[:140],
        "command_preview": command_preview,
        "file_path": file_path[:300],
        "args_preview": "\n".join(preview_parts)[:600],
    }


def is_gated_tool(name: str) -> bool:
    tool = (name or "").strip()
    if not tool or tool in SAFE_READ_TOOLS:
        return False
    if tool in GATED_TOOL_NAMES:
        return True
    return tool.startswith(GATED_TOOL_PREFIXES)


class _PendingEntry:
    def __init__(self, record: dict[str, Any], expires_monotonic: float) -> None:
        self.record = record
        self.expires_monotonic = expires_monotonic
        self.event = threading.Event()
        self.decision: str = ""
        self.reason: str = ""


class ApprovalCoordinator:
    """In-memory blocking rendezvous between PreToolUse hooks and agyd TUI/API clients."""

    def __init__(
        self,
        *,
        on_change: Callable[[str], None] | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._on_change = on_change
        self._on_event = on_event
        self._pending: dict[str, _PendingEntry] = {}
        self._pending_questions: dict[str, _PendingEntry] = {}
        self._viewer_seen: dict[str, float] = {}
        self._viewer_streams: dict[str, int] = {}
        self._connected_seen: dict[str, float] = {}
        self._connected_streams: dict[str, int] = {}
        self._last_client_seen: float = 0.0
        self._mode_override: dict[str, bool] = {}
        self._session_allow: dict[str, set[str]] = {}

    def _notify(self, conv_id: str) -> None:
        cb = self._on_change
        if cb is not None and conv_id:
            try:
                cb(conv_id)
            except Exception:
                pass

    def _emit_event(self, payload: dict[str, Any]) -> None:
        cb = self._on_event
        if cb is not None:
            try:
                cb(payload)
            except Exception:
                pass

    def touch_active_client(self) -> None:
        """Record interactive remote UI activity (TUI/Web/iOS list poll or detail view)."""
        with self._lock:
            self._last_client_seen = time.monotonic()

    def touch_connected_viewer(self, conv_id: str) -> None:
        now = time.monotonic()
        with self._lock:
            self._last_client_seen = now
            if conv_id:
                self._connected_seen[conv_id] = now

    def register_connected_viewer(self, conv_id: str) -> None:
        if not conv_id:
            return
        now = time.monotonic()
        with self._lock:
            self._connected_streams[conv_id] = self._connected_streams.get(conv_id, 0) + 1
            self._connected_seen[conv_id] = now
            self._last_client_seen = now

    def unregister_connected_viewer(self, conv_id: str, *, grace_sec: float = 6.0) -> None:
        if not conv_id:
            return
        disconnect_ts = time.monotonic()
        with self._lock:
            remaining = max(0, self._connected_streams.get(conv_id, 0) - 1)
            if remaining > 0:
                self._connected_streams[conv_id] = remaining
                return
            self._connected_streams.pop(conv_id, None)
            if grace_sec > 0.0:
                self._connected_seen[conv_id] = disconnect_ts
            else:
                self._connected_seen.pop(conv_id, None)
                if not any(v > 0 for v in self._connected_streams.values()) and not any(v > 0 for v in self._viewer_streams.values()):
                    for qcid in list(self._pending_questions.keys()):
                        self._release_pending_question_locked(qcid, "Remote client disconnected; handing back to Desktop")
                return

        def _deferred_release() -> None:
            time.sleep(grace_sec)
            with self._lock:
                if self._connected_streams.get(conv_id, 0) > 0:
                    return
                self._connected_seen.pop(conv_id, None)
                # Keep pending questions alive if user merely switched tabs inside agyd TUI/Larum!
                if any(v > 0 for v in self._connected_streams.values()) or any(v > 0 for v in self._viewer_streams.values()):
                    return
                if self._last_client_seen > disconnect_ts:
                    return
                for qcid in list(self._pending_questions.keys()):
                    self._release_pending_question_locked(qcid, "Remote client disconnected; handing back to Desktop")

        threading.Thread(target=_deferred_release, daemon=True).start()

    def register_approval_viewer(self, conv_id: str) -> None:
        if not conv_id:
            return
        now = time.monotonic()
        with self._lock:
            self._viewer_streams[conv_id] = self._viewer_streams.get(conv_id, 0) + 1
            self._viewer_seen[conv_id] = now
            self._last_client_seen = now

    def unregister_approval_viewer(self, conv_id: str) -> None:
        if not conv_id:
            return
        with self._lock:
            remaining = max(0, self._viewer_streams.get(conv_id, 0) - 1)
            if remaining > 0:
                self._viewer_streams[conv_id] = remaining
            else:
                self._viewer_streams.pop(conv_id, None)
                self._viewer_seen[conv_id] = time.monotonic()

    def touch_approval_viewer(self, conv_id: str) -> None:
        if not conv_id:
            return
        now = time.monotonic()
        with self._lock:
            self._viewer_seen[conv_id] = now
            self._last_client_seen = now

    def has_connected_viewer(self, conv_id: str, *, viewer_ttl_sec: float = 25.0) -> bool:
        with self._lock:
            if self._connected_streams.get(conv_id, 0) > 0 or self._viewer_streams.get(conv_id, 0) > 0:
                return True
            seen = max(self._connected_seen.get(conv_id, 0.0), self._viewer_seen.get(conv_id, 0.0))
            return seen > 0.0 and (time.monotonic() - seen) <= viewer_ttl_sec

    def has_active_client(self, *, client_ttl_sec: float = 25.0) -> bool:
        """True if ANY interactive agyd/Larum UI client is currently connected (even viewing another thread)."""
        now = time.monotonic()
        with self._lock:
            if any(v > 0 for v in self._connected_streams.values()) or any(v > 0 for v in self._viewer_streams.values()):
                return True
            if self._last_client_seen > 0.0 and (now - self._last_client_seen) <= client_ttl_sec:
                return True
            return any((now - t) <= client_ttl_sec for t in self._connected_seen.values())

    def set_approval_mode(self, conv_id: str, enabled: bool) -> bool:
        with self._lock:
            self._mode_override[conv_id] = bool(enabled)
            if not enabled:
                for entry in list(self._pending.values()):
                    if entry.record.get("conversation_id") == conv_id and not entry.event.is_set():
                        entry.decision = "ask"
                        entry.reason = "Remote approval disabled; handed back to Desktop"
                        entry.event.set()
        self._notify(conv_id)
        return bool(enabled)

    def is_approval_intercept_active(self, conv_id: str, *, viewer_ttl_sec: float = 20.0) -> bool:
        with self._lock:
            if conv_id in self._mode_override:
                return self._mode_override[conv_id]
            if self._viewer_streams.get(conv_id, 0) > 0:
                return True
            seen = self._viewer_seen.get(conv_id, 0.0)
            return seen > 0.0 and (time.monotonic() - seen) <= viewer_ttl_sec

    def _release_pending_question_locked(self, conv_id: str, reason: str) -> None:
        entry = self._pending_questions.get(conv_id)
        if entry and not entry.event.is_set():
            entry.decision = "allow"
            entry.reason = reason
            entry.event.set()

    def get_pending_question(self, conv_id: str) -> dict[str, Any] | None:
        if not conv_id:
            return None
        now = time.monotonic()
        with self._lock:
            entry = self._pending_questions.get(conv_id)
            if not entry or entry.event.is_set() or entry.expires_monotonic <= now:
                return None
            rec = dict(entry.record)
            rec["expires_in_sec"] = max(1, int(entry.expires_monotonic - now))
            return rec

    def resolve_question(
        self,
        conv_id: str,
        *,
        answer_text: str = "",
        handoff_to_desktop: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            entry = self._pending_questions.get(conv_id)
            if not entry or entry.event.is_set():
                raise KeyError("No live ask_question waiting for remote answer")
            aid = str(entry.record.get("approval_id") or "")
            if handoff_to_desktop:
                entry.decision = "allow"
                entry.reason = "User handed ask_question back to Antigravity Desktop"
                entry.event.set()
                res = {"ok": True, "conversation_id": conv_id, "approval_id": aid, "handoff_to_desktop": True}
            else:
                clean = (answer_text or "").strip()
                if not clean:
                    raise ValueError("Answer text must not be empty")
                entry.decision = "deny"
                entry.reason = f"{REMOTE_ASK_QUESTION_MARKER}\n{clean}"
                entry.event.set()
                res = {
                    "ok": True,
                    "conversation_id": conv_id,
                    "approval_id": aid,
                    "resolved_question": True,
                    "desktop_question_blocking": False,
                    "run_state": "RUN_STATE_RUNNING",
                }
        self._notify(conv_id)
        return res

    def overlay_question_state(self, conv_id: str, parsed: dict[str, Any]) -> dict[str, Any] | None:
        """Attach live PreToolUse ask_question state or flag already-blocking Desktop popups."""
        live_q = self.get_pending_question(conv_id)
        msgs = parsed.get("messages")
        if live_q:
            attached = False
            if isinstance(msgs, list):
                for m in reversed(msgs):
                    if isinstance(m, dict) and isinstance(m.get("ask_questions"), dict) and not m["ask_questions"].get("answered"):
                        m["ask_questions"] = dict(live_q)
                        attached = True
                        break
                if not attached:
                    step_idx = int(live_q.get("step_index") or 0) or (int(parsed.get("max_step") or 0) + 1)
                    msgs.append(
                        {
                            "role": "assistant",
                            "text": "",
                            "step_index": step_idx,
                            "tools": ["ask_question"],
                            "tool_count": 1,
                            "tool_details": [{"name": "ask_question", "summary": f"Awaiting {len(live_q.get('questions') or [])} answer(s)"}],
                            "thinking": "",
                            "artifacts": [],
                            "ask_questions": dict(live_q),
                            "model": str(parsed.get("model") or ""),
                            "created_at": str(live_q.get("created_at") or ""),
                            "time_label": "",
                            "date_label": "",
                        }
                    )
                    parsed["max_step"] = max(int(parsed.get("max_step") or 0), step_idx)
            return live_q

        raw_q = parsed.get("active_question")
        if isinstance(raw_q, dict) and not raw_q.get("answered") and raw_q.get("questions"):
            flagged = {**raw_q, "interactive": False, "desktop_blocking": True}
            if isinstance(msgs, list):
                for m in reversed(msgs):
                    if isinstance(m, dict) and isinstance(m.get("ask_questions"), dict) and not m["ask_questions"].get("answered"):
                        m["ask_questions"] = dict(flagged)
                        break
            return flagged
        return None

    def list_pending(self, conv_id: str | None = None) -> list[dict[str, Any]]:
        now = time.monotonic()
        items: list[dict[str, Any]] = []
        with self._lock:
            for entry in list(self._pending.values()):
                if entry.event.is_set() or entry.expires_monotonic <= now:
                    continue
                if conv_id and entry.record.get("conversation_id") != conv_id:
                    continue
                rec = dict(entry.record)
                rec["expires_in_sec"] = max(1, int(entry.expires_monotonic - now))
                items.append(rec)
        items.sort(key=lambda r: str(r.get("created_at") or ""))
        return items

    def pending_question_ids(self) -> set[str]:
        now = time.monotonic()
        with self._lock:
            return {
                cid
                for cid, entry in self._pending_questions.items()
                if not entry.event.is_set() and entry.expires_monotonic > now
            }

    def pending_counts_by_conversation(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for item in self.list_pending():
            cid = str(item.get("conversation_id") or "")
            if cid:
                counts[cid] = counts.get(cid, 0) + 1
        for cid in self.pending_question_ids():
            counts[cid] = counts.get(cid, 0) + 1
        return counts

    def _handle_ask_question_pre_tool(
        self,
        *,
        conv_id: str,
        tool_args: dict[str, Any] | None,
        step_idx: int,
        timeout_sec: float,
    ) -> dict[str, Any]:
        if not self.has_connected_viewer(conv_id) and not self.has_active_client():
            return {}
        questions = extract_ask_questions(tool_args)
        if not questions:
            return {}
        approval_id = f"agydq_{secrets.token_hex(6)}"
        bounded_timeout = max(5.0, min(580.0, float(timeout_sec)))
        record: dict[str, Any] = {
            "approval_id": approval_id,
            "step_index": int(step_idx or 0),
            "questions": questions,
            "answered": False,
            "interactive": True,
            "desktop_blocking": False,
            "created_at": _now_iso(),
        }
        entry = _PendingEntry(record, time.monotonic() + bounded_timeout)
        with self._lock:
            prev = self._pending_questions.get(conv_id)
            if prev and not prev.event.is_set():
                prev.decision = "allow"
                prev.reason = "Superseded by newer ask_question"
                prev.event.set()
            self._pending_questions[conv_id] = entry
        q_title = str(questions[0].get("question") or "Waiting for answer")
        self._emit_event(
            {
                "event": "question",
                "conversation_id": conv_id,
                "approval_id": approval_id,
                "summary": f"AGY question ({len(questions)}): {q_title[:160]}",
                "question_count": len(questions),
                "created_at": record["created_at"],
            }
        )
        self._notify(conv_id)
        resolved = entry.event.wait(timeout=bounded_timeout)
        with self._lock:
            if self._pending_questions.get(conv_id) is entry:
                self._pending_questions.pop(conv_id, None)
        self._notify(conv_id)
        if not resolved or not entry.decision:
            return {"decision": "allow", "reason": "Remote ask_question timed out; handing back to Desktop"}
        out: dict[str, Any] = {"decision": entry.decision}
        if entry.reason:
            out["reason"] = entry.reason
        return out

    def handle_pre_tool_use(
        self,
        *,
        conv_id: str,
        tool_name: str,
        tool_args: dict[str, Any] | None,
        step_idx: int = 0,
        timeout_sec: float = 150.0,
    ) -> dict[str, Any]:
        """Called synchronously by PreToolUse hook; blocks only while an agyd client is actively attached."""
        if not conv_id:
            return {}
        if is_ask_question_tool(tool_name):
            return self._handle_ask_question_pre_tool(
                conv_id=conv_id, tool_args=tool_args, step_idx=step_idx, timeout_sec=timeout_sec
            )
        if not is_gated_tool(tool_name):
            return {}
        if not self.is_approval_intercept_active(conv_id):
            return {}

        with self._lock:
            if tool_name in self._session_allow.get(conv_id, set()):
                return {"decision": "allow", "reason": f"agyd session allow-list permitted {tool_name}"}

        preview = summarize_tool_call(tool_name, tool_args)
        approval_id = f"agydapr_{secrets.token_hex(6)}"
        bounded_timeout = max(1.0, min(240.0, float(timeout_sec)))
        record: dict[str, Any] = {
            "id": approval_id,
            "conversation_id": conv_id,
            "tool_name": tool_name,
            "step_index": int(step_idx or 0),
            "summary": preview["summary"],
            "command_preview": preview["command_preview"],
            "file_path": preview["file_path"],
            "args_preview": preview["args_preview"],
            "created_at": _now_iso(),
        }
        entry = _PendingEntry(record, time.monotonic() + bounded_timeout)
        with self._lock:
            self._pending[approval_id] = entry
        self._emit_event(
            {
                "event": "approval",
                "conversation_id": conv_id,
                "approval_id": approval_id,
                "tool_name": tool_name,
                "summary": preview["summary"],
                "created_at": record["created_at"],
            }
        )
        self._notify(conv_id)
        resolved = entry.event.wait(timeout=bounded_timeout)
        with self._lock:
            self._pending.pop(approval_id, None)
        self._notify(conv_id)
        if not resolved or not entry.decision:
            return {"decision": "ask", "reason": "agyd approval timed out; handed back to Desktop"}
        out: dict[str, Any] = {"decision": entry.decision}
        if entry.reason:
            out["reason"] = entry.reason
        return out

    def resolve(
        self,
        approval_id: str,
        *,
        decision: str,
        reason: str = "",
        always_allow_tool: bool = False,
    ) -> dict[str, Any]:
        clean = (decision or "").strip().lower()
        if clean not in ("allow", "deny", "ask"):
            raise ValueError("decision must be allow, deny, or ask")
        with self._lock:
            entry = self._pending.get(approval_id)
            if not entry or entry.event.is_set():
                raise KeyError("Approval request already resolved or expired")
            conv_id = str(entry.record.get("conversation_id") or "")
            tool_name = str(entry.record.get("tool_name") or "")
            if clean == "allow" and always_allow_tool and conv_id and tool_name:
                self._session_allow.setdefault(conv_id, set()).add(tool_name)
            entry.decision = clean
            entry.reason = (reason or "").strip() or (
                "Approved via agyd" if clean == "allow" else "Denied via agyd"
            )
            entry.event.set()
        self._notify(conv_id)
        return {
            "ok": True,
            "approval_id": approval_id,
            "conversation_id": conv_id,
            "tool_name": tool_name,
            "decision": clean,
            "always_allow_tool": bool(always_allow_tool and clean == "allow"),
        }
