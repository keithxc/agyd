"""CJK display-width helpers, chat line renderer, and answer formatters for agyd."""

from __future__ import annotations

import unicodedata
from typing import Any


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
        joined = "；".join(picked)
        if len(questions) == 1:
            lines.append(f"我选择：{joined}")
        else:
            lines.append(f"{idx + 1}. {q.get('question', '')} -> {joined}")
    return "\n".join(lines)


def _render_blocks(blocks: list[dict[str, Any]], fallback_text: str, width: int) -> list[tuple[str, str]]:
    lines: list[tuple[str, str]] = []
    if not blocks:
        for wl in wrap_cjk(fallback_text, width):
            lines.append(("body", wl))
        return lines

    for blk in blocks:
        kind = str(blk.get("kind") or "paragraph")
        text = str(blk.get("text") or "")
        if kind == "heading":
            lvl = int(blk.get("level") or 3)
            prefix = "#" * min(3, max(1, lvl)) + " "
            for wl in wrap_cjk(prefix + text, width):
                lines.append(("heading", wl))
        elif kind == "hr":
            lines.append(("muted", "─" * min(width, 48)))
        elif kind == "quote":
            for wl in wrap_cjk(text, max(8, width - 3)):
                lines.append(("muted", "│ " + wl))
        elif kind == "list":
            ordered = bool(blk.get("ordered"))
            for i, item in enumerate(blk.get("items") or [], start=1):
                bullet = f"{i}. " if ordered else "• "
                wrapped = wrap_cjk(str(item), max(8, width - len(bullet)))
                for j, wl in enumerate(wrapped):
                    pad = bullet if j == 0 else (" " * len(bullet))
                    lines.append(("body", pad + wl))
        elif kind == "code":
            lang = str(blk.get("lang") or "code")
            lines.append(("code_bar", f"┌─ {lang} " + "─" * max(2, min(36, width - len(lang) - 5))))
            for cl in text.splitlines()[:120]:
                for wl in wrap_cjk(cl, max(8, width - 3)):
                    lines.append(("code", "│ " + wl))
            lines.append(("code_bar", "└" + "─" * max(4, min(40, width - 2))))
        elif kind == "images":
            imgs = blk.get("items") or []
            if imgs:
                lines.append(("accent", f"[附图 ×{len(imgs)} — 可在手机 Larum 或桌面查看]"))
        else:
            for wl in wrap_cjk(text, width):
                lines.append(("body", wl))
    return lines


def render_chat_lines(
    messages: list[dict[str, Any]],
    width: int,
    *,
    show_thoughts: bool = False,
) -> list[tuple[str, str]]:
    """Convert AGY transcript messages into styled `(tag, line)` rows for the TUI viewport."""
    out: list[tuple[str, str]] = []
    inner_w = max(16, width - 2)
    last_date = ""

    for msg in messages:
        role = str(msg.get("role") or "")
        if role == "tools":
            continue
        date_lbl = str(msg.get("date_label") or "")
        if date_lbl and date_lbl != last_date:
            last_date = date_lbl
            pad = max(2, (inner_w - display_width(date_lbl) - 4) // 2)
            out.append(("muted", " " * pad + f"── {date_lbl} ──"))

        tlabel = str(msg.get("time_label") or "")
        if role == "user":
            hdr = f"▸ 你  {tlabel}".strip()
            out.append(("user_hdr", hdr))
            for wl in wrap_cjk(str(msg.get("text") or ""), max(10, inner_w - 2)):
                out.append(("user_body", "  " + wl))
            out.append(("body", ""))
            continue

        if role == "error":
            code = msg.get("error_code")
            hdr = f"✖ 执行出错 ({code})  {tlabel}" if code else f"✖ 执行出错  {tlabel}"
            out.append(("error", hdr))
            for wl in wrap_cjk(str(msg.get("text") or "未知错误"), max(10, inner_w - 2)):
                out.append(("error", "  " + wl))
            out.append(("muted", "  [输入 /retry 重试上一条]"))
            out.append(("body", ""))
            continue

        # Assistant turn
        model_lbl = str(msg.get("model") or "")
        hdr_bits = ["◆ AGY"]
        if model_lbl:
            hdr_bits.append(f"[{model_lbl}]")
        if tlabel:
            hdr_bits.append(tlabel)
        out.append(("agy_hdr", " ".join(hdr_bits)))

        tool_cnt = int(msg.get("tool_count") or 0)
        tools = msg.get("tools") or []
        tool_details = msg.get("tool_details") or []
        thinking = str(msg.get("thinking") or "").strip()
        if tool_cnt > 0 or thinking:
            summary = f"  ⚡ Thought · {tool_cnt} 次工具" + (f" ({', '.join(tools[:4])})" if tools else "")
            if not show_thoughts:
                summary += "  [/thought 展开]"
            out.append(("muted", truncate_width(summary, inner_w)))
            if show_thoughts:
                for det in tool_details[:8]:
                    line = f"    • {det.get('name', '')}: {det.get('summary', '')}"
                    out.append(("muted", truncate_width(line, inner_w)))
                if thinking:
                    for wl in wrap_cjk(thinking[:400], max(10, inner_w - 4)):
                        out.append(("muted", "    " + wl))

        text = str(msg.get("text") or "")
        blocks = msg.get("blocks") or []
        if text or blocks:
            for tag, ln in _render_blocks(blocks, text, max(12, inner_w - 2)):
                out.append((tag, "  " + ln))

        for art in msg.get("artifacts") or []:
            fname = str(art.get("filename") or "artifact.md")
            req_fb = bool(art.get("request_feedback"))
            badge = " [待批准 · Ctrl-A / /artifacts]" if req_fb else " [Ctrl-A 预览]"
            out.append(("accent", truncate_width(f"  📄 {fname}{badge}", inner_w)))
            if art.get("summary"):
                out.append(("muted", truncate_width(f"     {art['summary']}", inner_w)))

        ask = msg.get("ask_questions")
        if isinstance(ask, dict) and ask.get("questions"):
            answered = bool(ask.get("answered"))
            tag = "muted" if answered else "warn"
            label = "✓ 已回复选择" if answered else "❓ AGY 等待你选择 · 按 Ctrl-Y 或输入 /ask 弹窗选择"
            out.append((tag, truncate_width(f"  {label}", inner_w)))
            for qi, q in enumerate(ask["questions"], start=1):
                out.append((tag, truncate_width(f"     {qi}. {q.get('question', '')}", inner_w)))
                for oi, opt in enumerate(q.get("options") or [], start=1):
                    out.append(("muted", truncate_width(f"        ({oi}) {opt}", inner_w)))

        out.append(("body", ""))

    return out
