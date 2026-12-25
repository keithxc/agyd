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


def _render_blocks(
    blocks: list[dict[str, Any]],
    fallback_text: str,
    width: int,
    *,
    copy_targets: dict[str, tuple[str, str]] | None = None,
    msg_prefix: str = "",
) -> list[tuple[str, str]]:
    lines: list[tuple[str, str]] = []
    if not blocks:
        for wl in wrap_cjk(fallback_text, width):
            lines.append(("body", wl))
        return lines

    code_idx = 0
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
            code_idx += 1
            lang = str(blk.get("lang") or "code")
            ckey = f"{msg_prefix}:code:{code_idx}"
            if copy_targets is not None and text.strip():
                copy_targets[ckey] = (f"代码块 ({lang})", text)
                copy_lbl = " [复制代码]"
                bar_tag = f"copy_code:{ckey}"
            else:
                copy_lbl = ""
                bar_tag = "code_bar"
            dash_n = max(2, min(32, width - len(lang) - display_width(copy_lbl) - 6))
            lines.append((bar_tag, f"╭─ {lang} " + "─" * dash_n + copy_lbl))
            for cl in text.splitlines()[:120]:
                for wl in wrap_cjk(cl, max(8, width - 3)):
                    lines.append(("code", "│ " + wl))
            lines.append(("code_bar", "╰" + "─" * max(4, min(44, width - 2))))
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
    expanded_thoughts: set[str] | None = None,
    copy_targets: dict[str, tuple[str, str]] | None = None,
) -> list[tuple[str, str]]:
    """Convert AGY transcript messages into styled `(tag, line)` rows for the TUI viewport."""
    out: list[tuple[str, str]] = []
    inner_w = max(16, width - 2)
    last_date = ""
    exp_set = expanded_thoughts or set()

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
            parts.append("思考过程")
        if tool_cnt > 0:
            t_str = f"{tool_cnt} 次工具" + (f" ({', '.join(tools[:4])})" if tools else "")
            parts.append(t_str)
        label = " · ".join(parts) if parts else "处理中"
        hint = " [点击收起]" if is_open else " [点击展开 / ^R]"
        tag = f"thought_toggle:{msg_key}"
        out.append((tag, truncate_width(f"  {arrow} {title_prefix}{label}{hint}", inner_w)))
        if is_open:
            for det in tool_details[:10]:
                line = f"    │ ⚙ {det.get('name', '')}: {det.get('summary', '')}"
                out.append(("thought_body", truncate_width(line, inner_w)))
            if thinking:
                if tool_details:
                    out.append(("muted", "    │ " + "┄" * min(36, max(8, inner_w - 8))))
                for wl in wrap_cjk(thinking[:2400], max(10, inner_w - 6)):
                    out.append(("thought_body", "    │ " + wl))
            if live and not tool_details and not thinking:
                out.append(("thought_body", "    │ 正在思考…"))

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
                tlabel = str(msg.get("time_label") or "进行中")
                _emit_thought_block(
                    msg_key,
                    title_prefix=f"💭 {tlabel} · ",
                    tools=tools,
                    tool_cnt=tool_cnt,
                    tool_details=tool_details,
                    thinking=thinking,
                    live=(tlabel == "进行中"),
                )
            for art in arts:
                fname = str(art.get("filename") or "artifact.md")
                req_fb = bool(art.get("request_feedback"))
                badge = " [待批准 · 点此或 ^A]" if req_fb else " [点此或 ^A 预览]"
                out.append(("artifact", truncate_width(f"  📄 {fname}{badge}", inner_w)))
            continue
        date_lbl = str(msg.get("date_label") or "")
        if date_lbl and date_lbl != last_date:
            last_date = date_lbl
            pad = max(2, (inner_w - display_width(date_lbl) - 4) // 2)
            out.append(("muted", " " * pad + f"── {date_lbl} ──"))

        tlabel = str(msg.get("time_label") or "")
        if role == "user":
            u_text = str(msg.get("text") or "")
            ukey = f"user:{step_id}:{idx_m}"
            hdr = f"▸ 你  {tlabel}".strip()
            if copy_targets is not None and u_text.strip():
                copy_targets[ukey] = ("我的消息", u_text)
                out.append((f"copy_user:{ukey}", f"{hdr}  [复制]"))
            else:
                out.append(("user_hdr", hdr))
            for wl in wrap_cjk(u_text, max(10, inner_w - 2)):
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
        text = str(msg.get("text") or "")
        blocks = msg.get("blocks") or []
        akey = f"agy:{step_id}:{idx_m}"
        if copy_targets is not None and text.strip():
            copy_targets[akey] = ("AGY 回复", text)
            out.append((f"copy_agy:{akey}", " ".join(hdr_bits) + "  [复制]"))
        else:
            out.append(("agy_hdr", " ".join(hdr_bits)))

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
            for tag, ln in _render_blocks(
                blocks, text, max(12, inner_w - 2), copy_targets=copy_targets, msg_prefix=akey
            ):
                out.append((tag, "  " + ln))

        for art in msg.get("artifacts") or []:
            fname = str(art.get("filename") or "artifact.md")
            req_fb = bool(art.get("request_feedback"))
            badge = " [待批准 · 点此或 ^A]" if req_fb else " [点此或 ^A 预览]"
            out.append(("artifact", truncate_width(f"  📄 {fname}{badge}", inner_w)))
            if art.get("summary"):
                out.append(("muted", truncate_width(f"     {art['summary']}", inner_w)))

        ask = msg.get("ask_questions")
        if isinstance(ask, dict) and ask.get("questions"):
            answered = bool(ask.get("answered"))
            tag = "muted" if answered else "ask_card"
            label = "✓ 已回复选择" if answered else "❓ AGY 等待你选择 · 点此或按 ^Y / /ask 弹窗选择"
            out.append((tag, truncate_width(f"  {label}", inner_w)))
            for qi, q in enumerate(ask["questions"], start=1):
                out.append((tag, truncate_width(f"     {qi}. {q.get('question', '')}", inner_w)))
                for oi, opt in enumerate(q.get("options") or [], start=1):
                    out.append(("muted", truncate_width(f"        ({oi}) {opt}", inner_w)))

        out.append(("body", ""))

    return out
