"""Local Antigravity Desktop `transcript.jsonl` parser for full history, pagination & daemon state.

Reads Antigravity Desktop's authoritative step log at:
  ~/.gemini/antigravity/brain/<conversation-id>/.system_generated/logs/transcript.jsonl
(and companion `transcript_full.jsonl` only for rare lines with truncated `content`).

Used both directly by the standalone `agyd serve` daemon and as a local history backfill
cache in `AgydTUI`.
"""

from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .approvals import extract_ask_questions, summarize_tool_call
from .i18n import tr

_DEFAULT_BRAIN_ROOT = Path.home() / ".gemini" / "antigravity" / "brain"

_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_WRAPPER_TAG_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|EPHEMERAL_MESSAGE|CONTEXT_SUMMARY)>.*?"
    r"</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|EPHEMERAL_MESSAGE|CONTEXT_SUMMARY)>",
    re.DOTALL,
)
_CONV_ID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

_CACHE_LOCK = threading.Lock()
# Bounded LRU cache: str(compact_path) -> (mtime_ns, size, parsed_dict)
_CACHE: dict[str, tuple[int, int, dict[str, Any]]] = {}
_CACHE_MAX = 24


def _transcript_paths(conv_id: str, brain_root: Path | None = None) -> tuple[Path, Path]:
    root = brain_root or _DEFAULT_BRAIN_ROOT
    logs_dir = root / conv_id / ".system_generated" / "logs"
    return logs_dir / "transcript.jsonl", logs_dir / "transcript_full.jsonl"


def clean_user_request(raw: str) -> str:
    """Extract clean user prompt text from Antigravity `<USER_REQUEST>` wrapper tags."""
    s = (raw or "").strip()
    if not s:
        return ""
    m = _USER_REQ_RE.search(s)
    if m:
        return m.group(1).strip()
    return _WRAPPER_TAG_RE.sub("", s).strip()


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
    date_lbl = tr("tui.today") if dt.date() == now.date() else dt.strftime("%Y-%m-%d")
    return (time_lbl, date_lbl)


def _summarize_tool_call(tc: dict[str, Any]) -> dict[str, str]:
    name = str(tc.get("name") or "tool")
    args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
    info = summarize_tool_call(name, args)
    return {"name": name, "tool": name, "summary": info["summary"]}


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
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except Exception:
                meta = None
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
                "request_feedback": bool(meta.get("RequestFeedback", False)),
            }
        )
    return arts


def _extract_steps_from_tool_call(args: dict[str, Any] | None) -> list[dict[str, str]]:
    if not isinstance(args, dict):
        return []
    raw_steps = args.get("steps")
    if isinstance(raw_steps, str):
        try:
            raw_steps = json.loads(raw_steps)
        except Exception:
            return []
    if not isinstance(raw_steps, list):
        return []
    out: list[dict[str, str]] = []
    for item in raw_steps:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        status = str(item.get("status") or "pending").strip().lower()
        if title:
            out.append({"title": title, "status": status})
    return out


def _parse_transcript_cached(conv_id: str, *, brain_root: Path | None = None) -> dict[str, Any]:
    empty: dict[str, Any] = {
        "messages": [],
        "steps": [],
        "artifacts": [],
        "pending_feedback_artifact": None,
        "active_question": None,
        "active_tool": "",
        "model": "",
        "first_user": "",
        "max_step": 0,
    }
    cid = str(conv_id or "").strip()
    if not cid or "/" in cid or "\\" in cid or ".." in cid:
        return empty
    compact_path, full_path = _transcript_paths(cid, brain_root=brain_root)
    try:
        st = compact_path.stat()
    except OSError:
        return empty

    cache_key = str(compact_path)
    with _CACHE_LOCK:
        cached = _CACHE.get(cache_key)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2]

    try:
        raw_lines = compact_path.read_text("utf-8", errors="replace").splitlines()
    except OSError:
        return empty

    full_lines: list[str] | None = None

    def _get_full_obj(line_idx: int) -> dict[str, Any] | None:
        nonlocal full_lines
        if full_lines is None:
            try:
                full_lines = full_path.read_text("utf-8", errors="replace").splitlines() if full_path.exists() else []
            except OSError:
                full_lines = []
        if 0 <= line_idx < len(full_lines):
            try:
                full_obj = json.loads(full_lines[line_idx])
                if isinstance(full_obj, dict):
                    return full_obj
            except Exception:
                pass
        return None

    def _get_full_content(line_idx: int, fallback: str) -> str:
        full_obj = _get_full_obj(line_idx)
        if full_obj:
            c = full_obj.get("content")
            if isinstance(c, str) and c:
                return c
        return fallback

    msgs: list[dict[str, Any]] = []
    pending_tools: list[str] = []
    pending_tool_details: list[dict[str, str]] = []
    pending_thinking: list[str] = []
    pending_arts: list[dict[str, Any]] = []
    pending_ask_qs: list[dict[str, Any]] = []
    pending_step = 0
    pending_ts = ""

    latest_steps: list[dict[str, str]] = []
    all_artifacts_by_path: dict[str, dict[str, Any]] = {}
    pending_feedback_artifact: dict[str, Any] | None = None
    active_question: dict[str, Any] | None = None
    last_model = ""
    first_user = ""
    last_tool = ""
    max_step = 0

    def _mark_prior_questions_answered() -> None:
        nonlocal active_question
        active_question = None
        for m in reversed(msgs):
            ask = m.get("ask_questions")
            if isinstance(ask, dict) and not ask.get("answered"):
                ask["answered"] = True

    def _flush_pending_as_tools() -> None:
        nonlocal pending_tools, pending_tool_details, pending_thinking, pending_arts, pending_ask_qs, pending_step, pending_ts, active_question
        if not pending_tools and not pending_thinking and not pending_arts and not pending_ask_qs:
            return
        tlbl, dlbl = _format_ts_labels(pending_ts)
        ask_payload: dict[str, Any] | None = None
        if pending_ask_qs:
            ask_payload = {"step_index": pending_step, "questions": list(pending_ask_qs), "answered": False}
            active_question = dict(ask_payload)
        msgs.append(
            {
                "role": "tools",
                "step_index": pending_step,
                "tools": list(pending_tools),
                "tool_count": len(pending_tools),
                "tool_details": list(pending_tool_details[-24:]),
                "thinking": pending_thinking[-1] if pending_thinking else "",
                "artifacts": list(pending_arts),
                "ask_questions": ask_payload,
                "time_label": tlbl,
                "date_label": dlbl,
                "_from_transcript": True,
            }
        )
        pending_tools = []
        pending_tool_details = []
        pending_thinking = []
        pending_arts = []
        pending_ask_qs = []
        pending_step = 0
        pending_ts = ""

    for idx, line in enumerate(raw_lines):
        if (
            '"USER_INPUT"' not in line
            and '"PLANNER_RESPONSE"' not in line
            and '"GENERIC"' not in line
            and '"ERROR_MESSAGE"' not in line
        ):
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        etype = obj.get("type")
        step_idx = int(obj.get("step_index") if obj.get("step_index") is not None else idx)
        if step_idx > max_step:
            max_step = step_idx
        trunc = obj.get("truncated_fields") or []
        created_at = str(obj.get("created_at") or "")

        if etype == "USER_INPUT":
            _flush_pending_as_tools()
            raw_content = str(obj.get("content") or "")
            if "content" in trunc:
                raw_content = _get_full_content(idx, raw_content)
            text = clean_user_request(raw_content)
            if not text:
                continue
            if not first_user:
                first_user = text
            _mark_prior_questions_answered()
            pending_feedback_artifact = None
            for m in reversed(msgs):
                for art in m.get("artifacts") or []:
                    if isinstance(art, dict) and art.get("request_feedback"):
                        art["request_feedback"] = False
            for art in all_artifacts_by_path.values():
                if art.get("request_feedback"):
                    art["request_feedback"] = False
            tlbl, dlbl = _format_ts_labels(created_at)
            msgs.append(
                {
                    "role": "user",
                    "step_index": step_idx,
                    "text": text,
                    "created_at": created_at,
                    "time_label": tlbl,
                    "date_label": dlbl,
                    "_from_transcript": True,
                }
            )
            continue

        if etype == "GENERIC":
            if active_question is not None and step_idx > int(active_question.get("step_index") or 0):
                _mark_prior_questions_answered()
            raw_content = str(obj.get("content") or "")
            if "content" in trunc:
                raw_content = _get_full_content(idx, raw_content)
            if "REMOTE_ASK_QUESTION_ANSWERED:" in raw_content:
                marker_tail = raw_content.split("and proceed immediately:\n", 1)
                ans_text = (marker_tail[1] if len(marker_tail) == 2 else "").strip()
                if ans_text:
                    tlbl, dlbl = _format_ts_labels(created_at)
                    msgs.append(
                        {
                            "role": "user",
                            "step_index": step_idx,
                            "text": ans_text,
                            "created_at": created_at,
                            "time_label": tlbl,
                            "date_label": dlbl,
                            "_from_transcript": True,
                        }
                    )
            continue

        if etype == "ERROR_MESSAGE":
            err_text = str(obj.get("error") or obj.get("content") or "").strip()
            if err_text:
                tlbl, dlbl = _format_ts_labels(created_at)
                msgs.append(
                    {
                        "role": "error",
                        "step_index": step_idx,
                        "text": err_text[:1000],
                        "error_code": int(obj.get("error_code") or 0),
                        "created_at": created_at,
                        "time_label": tlbl,
                        "date_label": dlbl,
                        "_from_transcript": True,
                    }
                )
                last_tool = ""
            continue

        if etype == "PLANNER_RESPONSE":
            # A new model response after a previous ask_question proves that ask_question completed
            if active_question is not None and step_idx > int(active_question.get("step_index") or 0):
                _mark_prior_questions_answered()

            m_str = str(obj.get("model") or "").strip()
            if m_str:
                last_model = m_str

            raw_content = str(obj.get("content") or "")
            if "content" in trunc:
                raw_content = _get_full_content(idx, raw_content)
            text = raw_content.strip()
            thinking = str(obj.get("thinking") or "").strip()
            if thinking:
                pending_thinking.append(thinking)

            tcalls = obj.get("tool_calls")
            if isinstance(tcalls, list) and tcalls:
                if trunc and any(
                    isinstance(tc, dict) and tc.get("name") in ("ask_question", "update_steps", "write_file", "edit_file")
                    for tc in tcalls
                ):
                    full_obj = _get_full_obj(idx)
                    if full_obj and isinstance(full_obj.get("tool_calls"), list):
                        tcalls = full_obj["tool_calls"]
                for tc in tcalls:
                    if not isinstance(tc, dict):
                        continue
                    tname = str(tc.get("name") or "tool")
                    targs = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                    last_tool = tname
                    pending_tools.append(tname)
                    pending_tool_details.append(_summarize_tool_call(tc))
                    if tname == "update_steps":
                        parsed_steps = _extract_steps_from_tool_call(targs)
                        if parsed_steps:
                            latest_steps = parsed_steps
                    elif tname == "ask_question":
                        qs = extract_ask_questions(targs)
                        if qs:
                            pending_ask_qs = qs
                new_arts = _extract_artifacts_from_tool_calls(tcalls)
                for art in new_arts:
                    all_artifacts_by_path[art["path"]] = art
                    if art.get("request_feedback"):
                        pending_feedback_artifact = dict(art)
                pending_arts.extend(new_arts)

            pending_step = step_idx
            pending_ts = created_at

            has_feedback_art = any(a.get("request_feedback") for a in pending_arts)
            if text or pending_ask_qs or has_feedback_art:
                tlbl, dlbl = _format_ts_labels(created_at)
                ask_payload = (
                    {"step_index": step_idx, "questions": list(pending_ask_qs), "answered": False}
                    if pending_ask_qs
                    else None
                )
                if ask_payload is not None:
                    active_question = dict(ask_payload)
                msgs.append(
                    {
                        "role": "assistant",
                        "step_index": step_idx,
                        "text": text,
                        "model": m_str or last_model,
                        "thinking": pending_thinking[-1] if pending_thinking else "",
                        "tools": list(pending_tools),
                        "tool_count": len(pending_tools),
                        "tool_details": list(pending_tool_details[-24:]),
                        "artifacts": list(pending_arts),
                        "ask_questions": ask_payload,
                        "created_at": created_at,
                        "time_label": tlbl,
                        "date_label": dlbl,
                        "_from_transcript": True,
                    }
                )
                pending_tools = []
                pending_tool_details = []
                pending_thinking = []
                pending_arts = []
                pending_ask_qs = []
                pending_step = 0
                pending_ts = ""

    _flush_pending_as_tools()

    # Also include top-level markdown artifact files saved directly under brain/<cid>/*.md
    conv_dir = (brain_root or _DEFAULT_BRAIN_ROOT) / cid
    if conv_dir.is_dir():
        try:
            for md_file in sorted(conv_dir.glob("*.md"), key=lambda p: p.stat().st_mtime):
                p_str = str(md_file)
                if p_str not in all_artifacts_by_path and md_file.is_file():
                    all_artifacts_by_path[p_str] = {
                        "path": p_str,
                        "filename": md_file.name,
                        "summary": "",
                        "user_facing": True,
                        "request_feedback": False,
                    }
        except OSError:
            pass

    parsed_result: dict[str, Any] = {
        "messages": msgs,
        "steps": latest_steps,
        "artifacts": list(all_artifacts_by_path.values()),
        "pending_feedback_artifact": pending_feedback_artifact,
        "active_question": active_question,
        "active_tool": last_tool,
        "model": last_model,
        "first_user": first_user,
        "max_step": max_step,
    }

    with _CACHE_LOCK:
        if len(_CACHE) >= _CACHE_MAX:
            oldest_key = next(iter(_CACHE))
            _CACHE.pop(oldest_key, None)
        _CACHE[cache_key] = (st.st_mtime_ns, st.st_size, parsed_result)
    return parsed_result


def load_transcript_messages(conv_id: str, *, brain_root: Path | None = None) -> list[dict[str, Any]]:
    """Parse local Antigravity `transcript.jsonl` into `agyd`-compatible message dicts."""
    return list(_parse_transcript_cached(conv_id, brain_root=brain_root)["messages"])


def _min_step_of(msgs: list[dict[str, Any]]) -> int:
    steps = [int(m["step_index"]) for m in msgs if m.get("step_index") is not None]
    return min(steps) if steps else 0


def parse_transcript_detail(
    conv_id: str,
    *,
    max_messages: int = 40,
    after_step: int = 0,
    before_step: int = 0,
    brain_root: Path | None = None,
) -> dict[str, Any]:
    """Return paginated conversation detail directly from local `transcript.jsonl`."""
    parsed = _parse_transcript_cached(conv_id, brain_root=brain_root)
    all_msgs = list(parsed["messages"])
    limit = max(1, int(max_messages or 40))

    if after_step > 0:
        sliced = [dict(m) for m in all_msgs if int(m.get("step_index") or 0) > after_step]
        has_more = False
    elif before_step > 0:
        earlier = [m for m in all_msgs if int(m.get("step_index") or 0) < before_step]
        sliced = [dict(m) for m in earlier[-limit:]]
        has_more = len(earlier) > len(sliced)
    else:
        sliced = [dict(m) for m in all_msgs[-limit:]]
        has_more = len(all_msgs) > len(sliced)

    min_s = _min_step_of(sliced) if sliced else (before_step if before_step > 0 else 0)
    return {
        "messages": sliced,
        "min_step": min_s,
        "max_step": int(parsed["max_step"] or 0),
        "has_more": has_more,
        "steps": [dict(s) for s in parsed["steps"]],
        "artifacts": [dict(a) for a in parsed["artifacts"]],
        "pending_feedback_artifact": dict(parsed["pending_feedback_artifact"]) if parsed["pending_feedback_artifact"] else None,
        "active_question": dict(parsed["active_question"]) if parsed["active_question"] else None,
        "active_tool": str(parsed["active_tool"] or ""),
        "model": str(parsed["model"] or ""),
        "first_user": str(parsed["first_user"] or ""),
    }


def scan_brain_conversations(brain_root: Path | None = None, *, limit: int = 100) -> list[dict[str, Any]]:
    """Fast mtime-sorted discovery of Antigravity Desktop conversations under `~/.gemini/antigravity/brain`."""
    root = brain_root or _DEFAULT_BRAIN_ROOT
    if not root.is_dir():
        return []
    candidates: list[tuple[float, str, Path]] = []
    try:
        for entry in root.iterdir():
            if not entry.is_dir() or not _CONV_ID_RE.match(entry.name):
                continue
            tpath = entry / ".system_generated" / "logs" / "transcript.jsonl"
            try:
                st = tpath.stat()
            except OSError:
                continue
            candidates.append((st.st_mtime, entry.name, tpath))
    except OSError:
        return []

    candidates.sort(key=lambda item: item[0], reverse=True)
    out: list[dict[str, Any]] = []
    for mtime, cid, tpath in candidates[: max(1, limit)]:
        first_user = ""
        last_model = ""
        last_tool = ""
        last_reply = ""
        try:
            size = tpath.stat().st_size
            with tpath.open("rb") as fh:
                head = fh.read(min(size, 12288)).decode("utf-8", "replace")
                for line in head.splitlines():
                    if '"USER_INPUT"' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if obj.get("type") == "USER_INPUT":
                        u = clean_user_request(str(obj.get("content") or ""))
                        if u:
                            first_user = u
                            break
                if size > 12288:
                    fh.seek(max(0, size - 24576))
                    fh.readline()
                    tail = fh.read().decode("utf-8", "replace")
                else:
                    tail = head
                for line in reversed(tail.splitlines()):
                    if '"PLANNER_RESPONSE"' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if obj.get("type") == "PLANNER_RESPONSE":
                        if not last_model and obj.get("model"):
                            last_model = str(obj.get("model"))
                        if not last_reply and str(obj.get("content") or "").strip():
                            last_reply = str(obj.get("content")).strip()[:260]
                        if not last_tool and isinstance(obj.get("tool_calls"), list) and obj["tool_calls"]:
                            tc = obj["tool_calls"][-1]
                            if isinstance(tc, dict):
                                last_tool = str(tc.get("name") or "")
                        if last_model and last_reply:
                            break
        except OSError:
            pass
        title = first_user.splitlines()[0][:64] if first_user else cid[:8]
        out.append(
            {
                "id": cid,
                "title": title,
                "summary": first_user[:160],
                "model": last_model,
                "last_tool": last_tool,
                "last_reply_excerpt": last_reply,
                "transcript_path": str(tpath),
                "updated_at": datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat(),
            }
        )
    return out


def merge_hub_with_local_transcript(
    conv_id: str,
    hub_msgs: list[dict[str, Any]],
    *,
    hub_min_step: int,
    hub_has_more: bool,
    target_min_msgs: int = 30,
    brain_root: Path | None = None,
) -> tuple[list[dict[str, Any]], int, bool]:
    """Backfill missing recent history & accurate `has_more` from local `transcript.jsonl`."""
    t_msgs = load_transcript_messages(conv_id, brain_root=brain_root)
    if not t_msgs:
        return (list(hub_msgs), hub_min_step, hub_has_more)

    real_hub_steps = [
        int(m.get("step_index") or 0)
        for m in hub_msgs
        if m.get("role") in ("user", "assistant", "error") and m.get("step_index") is not None
    ]

    if not real_hub_steps:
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
