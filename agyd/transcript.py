"""Local Antigravity Desktop `transcript.jsonl` reader for full conversation history & pagination.

When `agyd` runs on the same host as Antigravity Desktop (loopback Hub), the Hub API
may only return the latest Language Server step window (for example a single active
`tools` bubble during a 60+ tool turn, or the last ~10 messages with `has_more=False`).
Antigravity Desktop continuously writes the authoritative step log to:
  ~/.gemini/antigravity/brain/<conversation-id>/.system_generated/logs/transcript.jsonl
(with companion `transcript_full.jsonl` for rare truncated fields).

This module reads that log lazily with a fast pre-filter and stat-based LRU cache so
`agyd` can backfill recent history immediately and paginate cleanly all the way to step 0.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from .i18n import tr

_DEFAULT_BRAIN_ROOT = Path.home() / ".gemini" / "antigravity" / "brain"

_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_WRAPPER_TAG_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|EPHEMERAL_MESSAGE|CONTEXT_SUMMARY)>.*?"
    r"</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|EPHEMERAL_MESSAGE|CONTEXT_SUMMARY)>",
    re.DOTALL,
)

# Bounded LRU cache: conv_id -> (mtime_ns, size, parsed_messages)
_CACHE: dict[str, tuple[int, int, list[dict[str, Any]]]] = {}
_CACHE_MAX = 16


def _transcript_paths(conv_id: str, brain_root: Path | None = None) -> tuple[Path, Path]:
    root = brain_root or _DEFAULT_BRAIN_ROOT
    logs_dir = root / conv_id / ".system_generated" / "logs"
    return logs_dir / "transcript.jsonl", logs_dir / "transcript_full.jsonl"


def _clean_user_request(raw: str) -> str:
    """Extract clean user prompt text from Antigravity `<USER_REQUEST>` wrapper tags."""
    s = (raw or "").strip()
    if not s:
        return ""
    m = _USER_REQ_RE.search(s)
    if m:
        return m.group(1).strip()
    cleaned = _WRAPPER_TAG_RE.sub("", s).strip()
    return cleaned


def _format_ts_labels(iso_ts: str) -> tuple[str, str]:
    """Return `(time_label, date_label)` in local timezone from an ISO-8601 UTC timestamp."""
    raw = (iso_ts or "").strip()
    if not raw:
        return ("", "")
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone()
    except ValueError:
        return ("", "")
    now = datetime.now().astimezone()
    time_lbl = dt.strftime("%H:%M")
    if dt.date() == now.date():
        date_lbl = tr("tui.today")
    else:
        date_lbl = dt.strftime("%Y-%m-%d")
    return (time_lbl, date_lbl)


def _summarize_tool_call(tc: dict[str, Any]) -> dict[str, str]:
    name = str(tc.get("name") or "tool")
    args = tc.get("args")
    summary = ""
    if isinstance(args, dict):
        for key in ("toolSummary", "CommandLine", "Path", "Query", "query", "Description", "focus"):
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                s = val.strip().strip('"').replace("\n", " ")
                summary = s[:110]
                break
    return {"tool": name, "summary": summary}


def _extract_artifacts_from_tool_calls(tool_calls: list[Any]) -> list[dict[str, Any]]:
    arts: list[dict[str, Any]] = []
    seen: set[str] = set()
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        name = str(tc.get("name") or "")
        if name not in ("write_file", "edit_file"):
            continue
        args = tc.get("args")
        if not isinstance(args, dict):
            continue
        meta = args.get("ArtifactMetadata")
        raw_path = str(args.get("Path") or "").strip().strip('"')
        if not raw_path or not isinstance(meta, dict):
            continue
        if raw_path in seen:
            continue
        seen.add(raw_path)
        arts.append(
            {
                "path": raw_path,
                "filename": Path(raw_path).name or "artifact.md",
                "summary": str(meta.get("Summary") or "").strip().strip('"')[:240],
                "user_facing": bool(meta.get("UserFacing", True)),
                "request_feedback": False,
            }
        )
    return arts


def load_transcript_messages(conv_id: str, *, brain_root: Path | None = None) -> list[dict[str, Any]]:
    """Parse local Antigravity `transcript.jsonl` into `agyd`-compatible message dicts."""
    cid = str(conv_id or "").strip()
    if not cid or "/" in cid or "\\" in cid or ".." in cid:
        return []
    compact_path, full_path = _transcript_paths(cid, brain_root=brain_root)
    try:
        st = compact_path.stat()
    except OSError:
        return []

    cache_key = f"{compact_path}"
    cached = _CACHE.get(cache_key)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]

    try:
        raw_lines = compact_path.read_text("utf-8", errors="replace").splitlines()
    except OSError:
        return []

    full_lines: list[str] | None = None

    def _get_full_content(line_idx: int, fallback: str) -> str:
        nonlocal full_lines
        if full_lines is None:
            try:
                full_lines = full_path.read_text("utf-8", errors="replace").splitlines() if full_path.exists() else []
            except OSError:
                full_lines = []
        if 0 <= line_idx < len(full_lines):
            try:
                full_obj = json.loads(full_lines[line_idx])
                c = full_obj.get("content")
                if isinstance(c, str) and c:
                    return c
            except Exception:
                pass
        return fallback

    msgs: list[dict[str, Any]] = []
    pending_tools: list[str] = []
    pending_tool_details: list[dict[str, str]] = []
    pending_thinking: list[str] = []
    pending_arts: list[dict[str, Any]] = []
    pending_step = 0
    pending_ts = ""

    def _flush_pending_as_tools() -> None:
        nonlocal pending_tools, pending_tool_details, pending_thinking, pending_arts, pending_step, pending_ts
        if not pending_tools and not pending_thinking and not pending_arts:
            return
        tlbl, dlbl = _format_ts_labels(pending_ts)
        msgs.append(
            {
                "role": "tools",
                "step_index": pending_step,
                "tools": list(pending_tools),
                "tool_count": len(pending_tools),
                "tool_details": list(pending_tool_details[-24:]),
                "thinking": pending_thinking[-1] if pending_thinking else "",
                "artifacts": list(pending_arts),
                "time_label": tlbl,
                "date_label": dlbl,
                "_from_transcript": True,
            }
        )
        pending_tools = []
        pending_tool_details = []
        pending_thinking = []
        pending_arts = []
        pending_step = 0
        pending_ts = ""

    for idx, line in enumerate(raw_lines):
        # Fast substring pre-filter skips ~70% of lines (heavy GENERIC tool output rows)
        if '"USER_INPUT"' not in line and '"PLANNER_RESPONSE"' not in line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        etype = obj.get("type")
        step_idx = int(obj.get("step_index") if obj.get("step_index") is not None else idx)
        trunc = obj.get("truncated_fields") or []
        created_at = str(obj.get("created_at") or "")

        if etype == "USER_INPUT":
            _flush_pending_as_tools()
            raw_content = str(obj.get("content") or "")
            if "content" in trunc:
                raw_content = _get_full_content(idx, raw_content)
            text = _clean_user_request(raw_content)
            if not text:
                continue
            tlbl, dlbl = _format_ts_labels(created_at)
            msgs.append(
                {
                    "role": "user",
                    "step_index": step_idx,
                    "text": text,
                    "time_label": tlbl,
                    "date_label": dlbl,
                    "_from_transcript": True,
                }
            )
            continue

        if etype == "PLANNER_RESPONSE":
            raw_content = str(obj.get("content") or "")
            if "content" in trunc:
                raw_content = _get_full_content(idx, raw_content)
            text = raw_content.strip()
            thinking = str(obj.get("thinking") or "").strip()
            if thinking:
                pending_thinking.append(thinking)
            tcalls = obj.get("tool_calls")
            if isinstance(tcalls, list) and tcalls:
                for tc in tcalls:
                    if isinstance(tc, dict):
                        tname = str(tc.get("name") or "tool")
                        pending_tools.append(tname)
                        pending_tool_details.append(_summarize_tool_call(tc))
                pending_arts.extend(_extract_artifacts_from_tool_calls(tcalls))
            pending_step = step_idx
            pending_ts = created_at

            if text:
                tlbl, dlbl = _format_ts_labels(created_at)
                msgs.append(
                    {
                        "role": "assistant",
                        "step_index": step_idx,
                        "text": text,
                        "model": str(obj.get("model") or ""),
                        "thinking": pending_thinking[-1] if pending_thinking else "",
                        "tools": list(pending_tools),
                        "tool_count": len(pending_tools),
                        "tool_details": list(pending_tool_details[-24:]),
                        "artifacts": list(pending_arts),
                        "time_label": tlbl,
                        "date_label": dlbl,
                        "_from_transcript": True,
                    }
                )
                pending_tools = []
                pending_tool_details = []
                pending_thinking = []
                pending_arts = []
                pending_step = 0
                pending_ts = ""

    _flush_pending_as_tools()

    if len(_CACHE) >= _CACHE_MAX:
        oldest_key = next(iter(_CACHE))
        _CACHE.pop(oldest_key, None)
    _CACHE[cache_key] = (st.st_mtime_ns, st.st_size, msgs)
    return msgs


def _min_step_of(msgs: list[dict[str, Any]]) -> int:
    steps = [int(m["step_index"]) for m in msgs if m.get("step_index") is not None]
    return min(steps) if steps else 0


def merge_hub_with_local_transcript(
    conv_id: str,
    hub_msgs: list[dict[str, Any]],
    *,
    hub_min_step: int,
    hub_has_more: bool,
    target_min_msgs: int = 30,
    brain_root: Path | None = None,
) -> tuple[list[dict[str, Any]], int, bool]:
    """Backfill missing recent history & accurate `has_more` from local `transcript.jsonl`.

    Handles both cases:
    1. Running conversation where Hub only returns a synthetic `[{'role': 'tools', 'step_index': 1}]`
       window (all earlier user/assistant turns were pushed out of the Hub step window).
    2. Long conversation where Hub returns only the tail (e.g. 9 messages, `min_step=1449`,
       `has_more=False`) even though `transcript.jsonl` holds steps `0..1448`.
    """
    t_msgs = load_transcript_messages(conv_id, brain_root=brain_root)
    if not t_msgs:
        return (list(hub_msgs), hub_min_step, hub_has_more)

    real_hub_steps = [
        int(m.get("step_index") or 0)
        for m in hub_msgs
        if m.get("role") in ("user", "assistant", "error") and m.get("step_index") is not None
    ]

    if not real_hub_steps:
        # Hub only has a trailing live `tools` bubble (or is empty) — backfill recent transcript turns!
        base = list(t_msgs)
        if hub_msgs and hub_msgs[-1].get("role") == "tools" and base and base[-1].get("role") == "tools":
            base.pop()
        take = base[-target_min_msgs:] if len(base) > target_min_msgs else base
        merged = [dict(m) for m in take] + list(hub_msgs)
        eff_min = _min_step_of(take) if take else hub_min_step
        eff_more = (len(base) > len(take)) or hub_has_more
        return (merged, eff_min, eff_more)

    cutoff = min(real_hub_steps)
    earlier = [m for m in t_msgs if int(m.get("step_index") or 0) < cutoff]
    if not earlier:
        return (list(hub_msgs), min(hub_min_step, cutoff) if hub_min_step else cutoff, hub_has_more)

    need = max(0, target_min_msgs - len(hub_msgs))
    if need > 0:
        backfill = earlier[-need:]
        merged = [dict(m) for m in backfill] + list(hub_msgs)
        eff_min = _min_step_of(backfill)
        eff_more = (len(earlier) > len(backfill)) or hub_has_more
        return (merged, eff_min, eff_more)

    eff_min = min(hub_min_step, cutoff) if hub_min_step else cutoff
    return (list(hub_msgs), eff_min, True)


def load_transcript_page_before(
    conv_id: str,
    *,
    before_step: int,
    limit: int = 40,
    brain_root: Path | None = None,
) -> dict[str, Any] | None:
    """Return a Hub-compatible older-history page strictly before `before_step` from local transcript."""
    t_msgs = load_transcript_messages(conv_id, brain_root=brain_root)
    if not t_msgs:
        return None
    earlier = [m for m in t_msgs if int(m.get("step_index") or 0) < before_step]
    if not earlier:
        return {"messages": [], "min_step": before_step, "has_more": False}
    page = [dict(m) for m in earlier[-max(1, limit) :]]
    new_min = _min_step_of(page)
    has_more = len(earlier) > len(page)
    return {
        "messages": page,
        "min_step": new_min,
        "has_more": has_more,
    }
