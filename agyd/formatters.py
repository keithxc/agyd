"""CJK display-width helpers, chat line renderer, and answer formatters for agyd."""

from __future__ import annotations

import functools
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any

from .i18n import tr
from .markdown import ImageRenderer, RichLine, Span, render_blocks_rich


def char_width(ch: str) -> int:
    if not ch or ord(ch) < 32 or ord(ch) == 127:
        return 0
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def display_width(text: str) -> int:
    return sum(char_width(ch) for ch in (text or ""))


def truncate_width(text: str, max_cols: int, ellipsis: str = "…") -> str:
    if max_cols <= 0:
        return ""
    clean = (text or "").replace("\r", "").replace("\n", " ")
    if display_width(clean) <= max_cols:
        return clean
    ell_w = display_width(ellipsis)
    limit = max(0, max_cols - ell_w)
    out: list[str] = []
    cur = 0
    for ch in clean:
        w = char_width(ch)
        if cur + w > limit:
            break
        out.append(ch)
        cur += w
    return "".join(out) + (ellipsis if max_cols >= ell_w else "")


def wrap_cjk(text: str, max_cols: int) -> list[str]:
    """Wrap arbitrary UTF-8/CJK text cleanly to terminal column width."""
    width = max(8, max_cols)
    result: list[str] = []
    for raw_line in (text or "").replace("\r\n", "\n").split("\n"):
        if not raw_line:
            result.append("")
            continue
        buf: list[str] = []
        cols = 0
        for ch in raw_line:
            if ch == "\t":
                ch = "  "
            w = display_width(ch)
            if cols + w > width and buf:
                result.append("".join(buf))
                buf = [ch]
                cols = w
            else:
                buf.append(ch)
                cols += w
        result.append("".join(buf))
    return result or [""]


_FRAC_SEC_RE = re.compile(r"\.(\d{6})\d+")


@functools.lru_cache(maxsize=512)
def _parse_iso_utc(raw: str) -> datetime | None:
    s = raw.strip()
    if not s:
        return None
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    s = _FRAC_SEC_RE.sub(r".\1", s)
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_relative_age(raw: Any, *, now: datetime | None = None) -> str:
    """Format an ISO-8601 timestamp or Unix epoch as compact Desktop-style age (12s, 4min, 3h, 6d, 2mo, 1y)."""
    dt: datetime | None = None
    if isinstance(raw, (int, float)):
        ts = float(raw)
        if ts > 1e12:
            ts /= 1000.0
        if ts <= 0:
            return ""
        try:
            dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return ""
    elif isinstance(raw, str):
        dt = _parse_iso_utc(raw)
    if dt is None:
        return ""
    ref = now if now is not None else datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    else:
        ref = ref.astimezone(timezone.utc)
    secs = max(0, int((ref - dt).total_seconds()))
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}min"
    if secs < 86400:
        return f"{secs // 3600}h"
    days = secs // 86400
    if days < 30:
        return f"{days}d"
    if days < 365:
        return f"{days // 30}mo"
    return f"{days // 365}y"


def format_question_answers(
    questions: list[dict[str, Any]],
    selections: dict[int, list[str]],
    custom_inputs: dict[int, str],
) -> str:
    """Format user selections from ask_question into a crisp AGY reply."""
    lines: list[str] = []
    for idx, q in enumerate(questions):
        picked = [
            opt.replace("(Recommended)", "").strip()
            for opt in selections.get(idx, [])
            if str(opt).strip()
        ]
        custom = (custom_inputs.get(idx) or "").strip()
        if custom:
            picked.append(custom)
        if not picked:
            continue
        joined = tr("fmt.choice_sep").join(picked)
        if len(questions) == 1:
            lines.append(tr("fmt.i_choose", joined=joined))
        else:
            lines.append(f"{idx + 1}. {q.get('question', '')} -> {joined}")
    return "\n".join(lines)


def _render_blocks(
    blocks: list[dict[str, Any]],
    fallback_text: str,
    width: int,
    *,
    copy_targets: dict[str, tuple[str, str]] | None = None,
    msg_prefix: str = "",
    image_renderer: ImageRenderer | None = None,
) -> list[RichLine]:
    return render_blocks_rich(
        blocks,
        fallback_text,
        width,
        copy_targets=copy_targets,
        msg_prefix=msg_prefix,
        image_renderer=image_renderer,
    )


def render_chat_rows(
    messages: list[dict[str, Any]],
    width: int,
    *,
    show_thoughts: bool = False,
    expanded_thoughts: set[str] | None = None,
    copy_targets: dict[str, tuple[str, str]] | None = None,
    image_renderer: ImageRenderer | None = None,
) -> list[RichLine]:
    """Convert AGY transcript messages into styled `(tag, plain, spans)` rows for the TUI viewport."""
    out: list[RichLine] = []
    inner_w = max(16, width - 2)
    last_date = ""
    exp_set = expanded_thoughts or set()

    def _emit_flat(tag: str, text: str, style: str = "") -> None:
        out.append((tag, text, [(style or tag, text)] if style else []))

    def _emit_thought_block(
        msg_key: str,
        *,
        title_prefix: str,
        tools: list[str],
        tool_cnt: int,
        tool_details: list[dict[str, Any]],
        thinking: str,
        live: bool = False,
    ) -> None:
        is_open = show_thoughts or (msg_key in exp_set)
        arrow = "▾" if is_open else "▸"
        parts: list[str] = []
        if thinking:
            parts.append(tr("fmt.thinking"))
        if tool_cnt > 0:
            t_lbl = tr("fmt.tool_calls_one") if tool_cnt == 1 else tr("fmt.tool_calls", count=tool_cnt)
            t_str = t_lbl + (f" ({', '.join(tools[:4])})" if tools else "")
            parts.append(t_str)
        label = " · ".join(parts) if parts else tr("fmt.processing")
        hint = tr("fmt.click_collapse") if is_open else tr("fmt.click_expand")
        tag = f"thought_toggle:{msg_key}"
        _emit_flat(tag, truncate_width(f"  {arrow} {title_prefix}{label}{hint}", inner_w))
        if is_open:
            for det in tool_details[:10]:
                line = f"    │ ⚙ {det.get('name', '')}: {det.get('summary', '')}"
                _emit_flat("thought_body", truncate_width(line, inner_w))
            if thinking:
                if tool_details:
                    _emit_flat("muted", "    │ " + "┄" * min(36, max(8, inner_w - 8)))
                for wl in wrap_cjk(thinking[:2400], max(10, inner_w - 6)):
                    _emit_flat("thought_body", "    │ " + wl)
            if live and not tool_details and not thinking:
                _emit_flat("thought_body", tr("fmt.thinking_live"))

    for idx_m, msg in enumerate(messages):
        role = str(msg.get("role") or "")
        step_id = int(msg.get("step_index") or idx_m)
        msg_key = f"{role}:{step_id}"
        if role == "tools":
            tools = msg.get("tools") or []
            tool_cnt = int(msg.get("tool_count") or len(tools))
            tool_details = msg.get("tool_details") or []
            thinking = str(msg.get("thinking") or "").strip()
            arts = msg.get("artifacts") or []
            if tool_cnt > 0 or thinking:
                live_lbl = tr("fmt.in_progress")
                tlabel = str(msg.get("time_label") or live_lbl)
                _emit_thought_block(
                    msg_key,
                    title_prefix=f"💭 {tlabel} · ",
                    tools=tools,
                    tool_cnt=tool_cnt,
                    tool_details=tool_details,
                    thinking=thinking,
                    live=(tlabel in (live_lbl, "进行中", "進行中", "Running")),
                )
            for art in arts:
                fname = str(art.get("filename") or "artifact.md")
                art_path = str(art.get("path") or "").strip()
                req_fb = bool(art.get("request_feedback"))
                badge = tr("fmt.art_pending") if req_fb else tr("fmt.art_preview")
                art_tag = f"artifact:{art_path}" if art_path else "artifact"
                _emit_flat(art_tag, truncate_width(f"  📄 {fname}{badge}", inner_w))
            continue
        date_lbl = str(msg.get("date_label") or "")
        if date_lbl and date_lbl != last_date:
            last_date = date_lbl
            pad = max(2, (inner_w - display_width(date_lbl) - 4) // 2)
            _emit_flat("muted", " " * pad + f"── {date_lbl} ──")

        tlabel = str(msg.get("time_label") or "")
        if role == "user":
            u_text = str(msg.get("text") or "")
            ukey = f"user:{step_id}:{idx_m}"
            hdr = f"▸ {tr('fmt.you')}  {tlabel}".strip()
            if copy_targets is not None and u_text.strip():
                copy_targets[ukey] = (tr("fmt.my_msg"), u_text)
                _emit_flat(f"copy_user:{ukey}", f"{hdr}  {tr('fmt.btn_copy')}")
            else:
                _emit_flat("user_hdr", hdr)
            for wl in wrap_cjk(u_text, max(10, inner_w - 2)):
                _emit_flat("user_body", "  " + wl)
            _emit_flat("body", "")
            continue

        if role == "error":
            code = msg.get("error_code")
            err_hdr = tr("fmt.err_hdr")
            hdr = f"{err_hdr} ({code})  {tlabel}" if code else f"{err_hdr}  {tlabel}"
            _emit_flat("error", hdr)
            for wl in wrap_cjk(str(msg.get("text") or tr("fmt.unknown_err")), max(10, inner_w - 2)):
                _emit_flat("error", "  " + wl)
            _emit_flat("muted", tr("fmt.retry_hint"))
            _emit_flat("body", "")
            continue

        # Assistant turn
        model_lbl = str(msg.get("model") or "")
        hdr_bits = ["◆ AGY"]
        if model_lbl:
            hdr_bits.append(f"[{model_lbl}]")
        if tlabel:
            hdr_bits.append(tlabel)
        text = str(msg.get("text") or "")
        blocks = msg.get("blocks") or []
        akey = f"agy:{step_id}:{idx_m}"
        if copy_targets is not None and text.strip():
            copy_targets[akey] = (tr("fmt.agy_reply"), text)
            _emit_flat(f"copy_agy:{akey}", " ".join(hdr_bits) + f"  {tr('fmt.btn_copy')}")
        else:
            _emit_flat("agy_hdr", " ".join(hdr_bits))

        tool_cnt = int(msg.get("tool_count") or 0)
        tools = msg.get("tools") or []
        tool_details = msg.get("tool_details") or []
        thinking = str(msg.get("thinking") or "").strip()
        if tool_cnt > 0 or thinking:
            _emit_thought_block(
                msg_key,
                title_prefix="💭 ",
                tools=tools,
                tool_cnt=tool_cnt,
                tool_details=tool_details,
                thinking=thinking,
                live=False,
            )

        if text or blocks:
            for tag, ln, spans in _render_blocks(
                blocks,
                text,
                max(12, inner_w - 2),
                copy_targets=copy_targets,
                msg_prefix=akey,
                image_renderer=image_renderer,
            ):
                indented_spans: list[Span] = [("body", "  ")] + list(spans) if spans else []
                out.append((tag, "  " + ln, indented_spans))

        for art in msg.get("artifacts") or []:
            fname = str(art.get("filename") or "artifact.md")
            art_path = str(art.get("path") or "").strip()
            req_fb = bool(art.get("request_feedback"))
            badge = tr("fmt.art_pending") if req_fb else tr("fmt.art_preview")
            art_tag = f"artifact:{art_path}" if art_path else "artifact"
            _emit_flat(art_tag, truncate_width(f"  📄 {fname}{badge}", inner_w))
            if art.get("summary"):
                _emit_flat("muted", truncate_width(f"     {art['summary']}", inner_w))

        ask = msg.get("ask_questions")
        if isinstance(ask, dict) and ask.get("questions"):
            answered = bool(ask.get("answered"))
            is_live = bool(ask.get("interactive")) and not bool(ask.get("desktop_blocking"))
            tag = "muted" if answered else "ask_card"
            if answered:
                label = tr("fmt.ask_answered")
            elif is_live:
                label = tr("fmt.ask_pending")
            else:
                label = tr("fmt.ask_desktop_only")
            _emit_flat(tag, truncate_width(f"  {label}", inner_w))
            for qi, q in enumerate(ask["questions"], start=1):
                _emit_flat(tag, truncate_width(f"     {qi}. {q.get('question', '')}", inner_w))
                for oi, opt in enumerate(q.get("options") or [], start=1):
                    _emit_flat("muted", truncate_width(f"        ({oi}) {opt}", inner_w))

        _emit_flat("body", "")

    return out


def render_chat_lines(
    messages: list[dict[str, Any]],
    width: int,
    *,
    show_thoughts: bool = False,
    expanded_thoughts: set[str] | None = None,
    copy_targets: dict[str, tuple[str, str]] | None = None,
    image_renderer: ImageRenderer | None = None,
) -> list[tuple[str, str]]:
    """Backward-compatible wrapper returning plain `(tag, line)` pairs for tests & simple consumers."""
    return [
        (tag, plain)
        for tag, plain, _ in render_chat_rows(
            messages,
            width,
            show_thoughts=show_thoughts,
            expanded_thoughts=expanded_thoughts,
            copy_targets=copy_targets,
            image_renderer=image_renderer,
        )
    ]
