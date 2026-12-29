"""Lightweight Silex-inspired Markdown span renderer for agyd terminal TUI.

Provides zero-dependency rich terminal Markdown rendering:
- Inline styled spans (**bold**, *italic*, `code`, ~~strike~~, ==highlight==, [links](url), file:// chips)
- Span-aware word + CJK wrapping (never breaks formatting across soft wraps or splits Latin words)
- Unicode box-drawing tables with CJK-aware column alignment and inline cell formatting
- Task lists (☑ / ☐), hanging-indent bullets/numbers, thick `▎` blockquotes & GitHub alerts
- Lightweight syntax highlighting inside fenced code blocks
"""

from __future__ import annotations

import re
import unicodedata
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from .i18n import tr

# Span = (style_key, text)
Span = tuple[str, str]
# RichLine = (action_tag, plain_text, spans)
RichLine = tuple[str, str, list[Span]]

_ALERT_RE = re.compile(r"^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*(.*)$", re.IGNORECASE)
_ALERT_META: dict[str, tuple[str, str, str]] = {
    "NOTE": ("alert_note", "ℹ NOTE", "accent"),
    "TIP": ("alert_tip", "✦ TIP", "green"),
    "IMPORTANT": ("alert_imp", "◈ IMPORTANT", "purple"),
    "WARNING": ("alert_warn", "⚠ WARNING", "amber"),
    "CAUTION": ("alert_err", "✖ CAUTION", "red"),
}

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)$")
_HR_RE = re.compile(r"^\s*(?:(?:\*\s*){3,}|(?:-\s*){3,}|(?:_\s*){3,})$")
_TASK_RE = re.compile(r"^(\s*)[-*+]\s+\[([ xX])\]\s+(.*)$")
_UL_RE = re.compile(r"^(\s*)[-*+•]\s+(.*)$")
_OL_RE = re.compile(r"^(\s*)(\d+)\.\s+(.*)$")
_QUOTE_RE = re.compile(r"^>\s?(.*)$")
_MD_IMG_RE = re.compile(r"!\[([^\]]*)\]\((?:<([^>]+)>|([^)\s]+))\)")
ImageRenderer = Callable[[str, str, int], list[RichLine]]

_CODE_KEYWORDS = frozenset(
    {
        "def", "class", "return", "import", "from", "as", "if", "elif", "else", "for", "while",
        "try", "except", "finally", "with", "yield", "lambda", "pass", "break", "continue",
        "async", "await", "raise", "assert", "in", "not", "and", "or", "is", "None", "True", "False",
        "const", "let", "var", "function", "export", "default", "interface", "type", "new", "throw",
        "catch", "switch", "case", "null", "undefined", "true", "false",
        "fn", "pub", "struct", "enum", "impl", "trait", "match", "use", "mod", "mut", "self", "Self",
        "int", "void", "bool", "char", "float", "double", "auto", "static", "extern", "include",
        "package", "func", "defer", "go", "chan", "select", "range", "map",
        "then", "fi", "do", "done", "esac", "local", "echo", "exit", "sudo", "ssh", "git",
    }
)
_CODE_TOK_RE = re.compile(
    r"(?P<comment>(?://|#).*$)"
    r"|(?P<str>\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*')"
    r"|(?P<num>\b0x[0-9a-fA-F]+\b|\b\d+(?:\.\d+)?\b)"
    r"|(?P<ident>\b[A-Za-z_][A-Za-z0-9_]*\b)"
)


def _ch_width(ch: str) -> int:
    if not ch or ord(ch) < 32 or ord(ch) == 127:
        return 0
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _disp_width(text: str) -> int:
    return sum(_ch_width(c) for c in (text or ""))


def _push_span(dst: list[Span], style: str, text: str) -> None:
    if not text:
        return
    if dst and dst[-1][0] == style:
        dst[-1] = (style, dst[-1][1] + text)
    else:
        dst.append((style, text))


def extract_local_file_path(url: str) -> str:
    """Decode `file://...`, Hub `*-file://open?path=...`, or plain local paths into a clean path."""
    raw = (url or "").strip()
    if not raw or raw.startswith(("http://", "https://", "mailto:", "conversation://")):
        return ""
    if raw.startswith("file://"):
        path_s = urllib.parse.unquote(raw[7:])
        return path_s.split("#", 1)[0].split("?", 1)[0].strip()
    if "://" in raw:
        try:
            parsed = urllib.parse.urlsplit(raw)
            qs = urllib.parse.parse_qs(parsed.query)
            p_vals = qs.get("path") or qs.get("file") or []
            if p_vals and p_vals[0].strip():
                return p_vals[0].split("#", 1)[0].strip()
        except Exception:
            return ""
        return ""
    return raw.split("#", 1)[0].split("?", 1)[0].strip()


def _is_markdown_target(url: str) -> bool:
    """Return True when a Markdown link target points to a local/artifact `.md` document."""
    cleaned = extract_local_file_path(url)
    return bool(cleaned and cleaned.lower().endswith((".md", ".markdown")))


def _combine_style(base: str, mod: str) -> str:
    """Merge inline emphasis with block base style while keeping curses lookup simple."""
    if mod in ("ic", "file", "link", "strike", "highlight", "muted") or mod.startswith("md_file:"):
        return mod
    if mod == "bold":
        if base in ("heading_h1", "heading_h2", "heading_h3", "bold"):
            return base
        if base == "quote_body":
            return "quote_bold"
        return "bold"
    if mod == "italic":
        if base in ("bold", "heading_h1", "heading_h2", "heading_h3"):
            return base
        return "italic"
    return mod


def parse_inline_spans(text: str, base_style: str = "body", _depth: int = 0) -> list[Span]:
    """Parse inline Markdown into merged `(style, text)` spans (modeled on Silex cli_doc_markdown)."""
    s = text or ""
    out: list[Span] = []
    n = len(s)
    i = 0
    plain_start = 0

    def _flush(to: int) -> None:
        if to > plain_start:
            _push_span(out, base_style, s[plain_start:to])

    while i < n:
        ch = s[i]

        # Image or link: ![alt](url) or [label](url)
        is_img = ch == "!" and i + 1 < n and s[i + 1] == "["
        is_link = (not is_img) and ch == "["
        if is_img or is_link:
            open_idx = i + 2 if is_img else i + 1
            rb = s.find("]", open_idx)
            if rb != -1 and rb + 1 < n and s[rb + 1] == "(":
                rp = s.find(")", rb + 2)
                if rp != -1:
                    _flush(i)
                    label = s[open_idx:rb].strip()
                    url = s[rb + 2 : rp].strip()
                    if is_img:
                        shown = label or Path(url).name or "image"
                        _push_span(out, "muted", f"[IMG: {shown}]")
                    elif _is_markdown_target(url):
                        clean_md = extract_local_file_path(url)
                        shown = label or Path(clean_md).name or clean_md
                        _push_span(out, f"md_file:{clean_md}", shown)
                    elif url.startswith("file://") or ("://" in url and extract_local_file_path(url)):
                        short_path = extract_local_file_path(url)
                        shown = label or Path(short_path).name or short_path
                        _push_span(out, "file", shown)
                    elif url.startswith(("http://", "https://")):
                        shown = label or url
                        _push_span(out, "link", f"{shown} ↗" if label and not label.endswith("↗") else shown)
                    else:
                        _push_span(out, "link", label or url)
                    i = rp + 1
                    plain_start = i
                    continue

        # Inline code: `...`
        if ch == "`":
            close = s.find("`", i + 1)
            if close > i + 1:
                _flush(i)
                _push_span(out, "ic", s[i + 1 : close])
                i = close + 1
                plain_start = i
                continue

        # Bold: **...** or __...__
        if i + 1 < n and ((ch == "*" and s[i + 1] == "*") or (ch == "_" and s[i + 1] == "_")):
            delim = s[i : i + 2]
            close = s.find(delim, i + 2)
            if close > i + 2:
                _flush(i)
                inner = s[i + 2 : close]
                bst = _combine_style(base_style, "bold")
                if _depth < 3:
                    for st, tx in parse_inline_spans(inner, bst, _depth + 1):
                        _push_span(out, st, tx)
                else:
                    _push_span(out, bst, inner)
                i = close + 2
                plain_start = i
                continue

        # Highlight: ==...==
        if i + 1 < n and ch == "=" and s[i + 1] == "=":
            close = s.find("==", i + 2)
            if close > i + 2:
                _flush(i)
                inner = s[i + 2 : close]
                if _depth < 3:
                    for st, tx in parse_inline_spans(inner, "highlight", _depth + 1):
                        _push_span(out, st, tx)
                else:
                    _push_span(out, "highlight", inner)
                i = close + 2
                plain_start = i
                continue

        # Strikethrough: ~~...~~
        if i + 1 < n and ch == "~" and s[i + 1] == "~":
            close = s.find("~~", i + 2)
            if close > i + 2:
                _flush(i)
                inner = s[i + 2 : close]
                if _depth < 3:
                    for st, tx in parse_inline_spans(inner, "strike", _depth + 1):
                        _push_span(out, st, tx)
                else:
                    _push_span(out, "strike", inner)
                i = close + 2
                plain_start = i
                continue

        # Italic: *...* (single asterisk not bordered by space or another asterisk)
        if ch == "*" and i + 1 < n and s[i + 1] not in (" ", "*", "\t"):
            close = s.find("*", i + 1)
            if close > i + 1 and s[close - 1] not in (" ", "\t"):
                _flush(i)
                inner = s[i + 1 : close]
                ist = _combine_style(base_style, "italic")
                if _depth < 3:
                    for st, tx in parse_inline_spans(inner, ist, _depth + 1):
                        _push_span(out, st, tx)
                else:
                    _push_span(out, ist, inner)
                i = close + 1
                plain_start = i
                continue

        i += 1

    _flush(n)
    return out or [(base_style, "")]


def wrap_spans(
    spans: list[Span],
    width: int,
    *,
    first_prefix: list[Span] | None = None,
    cont_prefix: list[Span] | None = None,
    min_width: int = 8,
) -> list[list[Span]]:
    """Wrap styled spans cleanly to column width (Latin words intact, CJK breaks on any glyph)."""
    f_pfx = list(first_prefix or [])
    c_pfx = list(cont_prefix if cont_prefix is not None else f_pfx)
    f_pfx_w = sum(_disp_width(t) for _, t in f_pfx)
    c_pfx_w = sum(_disp_width(t) for _, t in c_pfx)
    first_wrap_w = max(min_width, width - f_pfx_w)
    cont_wrap_w = max(min_width, width - c_pfx_w)
    wrap_w = first_wrap_w

    rows: list[list[Span]] = []
    cur: list[Span] = list(f_pfx)
    cur_w = 0

    def _newline() -> None:
        nonlocal cur, cur_w, wrap_w
        rows.append(cur)
        cur = list(c_pfx)
        cur_w = 0
        wrap_w = cont_wrap_w

    def _emit(style: str, chunk: str, cw: int) -> None:
        nonlocal cur_w
        if cur_w + cw > wrap_w and cur_w > 0:
            _newline()
            if chunk == " ":
                return
        _push_span(cur, style, chunk)
        cur_w += cw

    for style, text in spans:
        if not text:
            continue
        j = 0
        ln = len(text)
        while j < ln:
            ch = text[j]
            if ch == "\n":
                _newline()
                j += 1
                continue
            if ch == "\t":
                _emit(style, "  ", 2)
                j += 1
                continue
            oc = ord(ch)
            # Group contiguous printable ASCII non-space characters so English words don't split mid-word
            if 0x20 < oc < 0x7F:
                end = j + 1
                while end < ln and 0x20 < ord(text[end]) < 0x7F:
                    end += 1
                word = text[j:end]
                ww = end - j
                if ww <= wrap_w:
                    _emit(style, word, ww)
                    j = end
                    continue
            _emit(style, ch, _ch_width(ch))
            j += 1

    rows.append(cur)
    return rows


def highlight_code_line(line: str, lang: str = "") -> list[Span]:
    """Fast zero-dependency syntax tokenizer for code fences."""
    low = (lang or "").strip().lower()
    if low in ("text", "txt", "plain", "diff"):
        return [("code", line)]
    out: list[Span] = []
    pos = 0
    for m in _CODE_TOK_RE.finditer(line):
        if m.start() > pos:
            _push_span(out, "code", line[pos : m.start()])
        kind = m.lastgroup or ""
        tok = m.group(0)
        if kind == "comment":
            # Avoid treating `#include` or URL `#anchor` in non-hash languages unless space/start precedes `#`
            if tok.startswith("#") and m.start() > 0 and line[m.start() - 1] not in (" ", "\t"):
                _push_span(out, "code", tok)
            else:
                _push_span(out, "code_comment", tok)
        elif kind == "str":
            _push_span(out, "code_str", tok)
        elif kind == "num":
            _push_span(out, "code_num", tok)
        elif kind == "ident":
            _push_span(out, "code_kw" if tok in _CODE_KEYWORDS else "code", tok)
        pos = m.end()
    if pos < len(line):
        _push_span(out, "code", line[pos:])
    return out or [("code", "")]


def _is_table_row(trimmed: str) -> bool:
    return len(trimmed) >= 3 and "|" in trimmed


def _is_table_sep(trimmed: str) -> bool:
    if not _is_table_row(trimmed):
        return False
    has_dash = False
    for ch in trimmed:
        if ch == "-":
            has_dash = True
        elif ch not in ("|", ":", " ", "\t"):
            return False
    return has_dash


_BR_TAG_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)


def _split_table_cells(line: str) -> list[str]:
    """Split a Markdown pipe table row while preserving escaped `\\|` and pipes inside inline `` `code` ``."""
    t = line.strip()
    if t.startswith("|"):
        t = t[1:]
    if t.endswith("|") and not t.endswith("\\|"):
        t = t[:-1]
    cells: list[str] = []
    buf: list[str] = []
    in_code = False
    i = 0
    n = len(t)
    while i < n:
        ch = t[i]
        if ch == "\\" and i + 1 < n and t[i + 1] == "|":
            buf.append("|")
            i += 2
            continue
        if ch == "`":
            in_code = not in_code
            buf.append(ch)
            i += 1
            continue
        if ch == "|" and not in_code:
            cells.append("".join(buf).strip())
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    cells.append("".join(buf).strip())
    return cells


def _parse_table_alignments(sep_line: str, num_cols: int) -> list[str]:
    raw_cells = _split_table_cells(sep_line) if sep_line else []
    aligns: list[str] = []
    for ci in range(num_cols):
        c = raw_cells[ci].strip() if ci < len(raw_cells) else ""
        left = c.startswith(":")
        right = c.endswith(":")
        if left and right:
            aligns.append("center")
        elif right:
            aligns.append("right")
        else:
            aligns.append("left")
    return aligns


def _allocate_table_col_widths(nat_widths: list[int], budget: int) -> list[int]:
    """Water-filling column widths: short columns keep natural width, wide columns share remaining budget."""
    num_cols = len(nat_widths)
    if num_cols == 0:
        return []
    if sum(nat_widths) <= budget:
        return list(nat_widths)

    widths = [0] * num_cols
    rem_budget = max(num_cols * 3, budget)
    unfilled = list(range(num_cols))

    while unfilled:
        share = rem_budget / len(unfilled)
        fitting = [ci for ci in unfilled if nat_widths[ci] <= share]
        if not fitting:
            break
        for ci in fitting:
            widths[ci] = nat_widths[ci]
            rem_budget -= nat_widths[ci]
        unfilled = [ci for ci in unfilled if ci not in fitting]

    if unfilled:
        min_each = min(6, max(3, rem_budget // len(unfilled)))
        total_nat = sum(nat_widths[ci] for ci in unfilled) or len(unfilled)
        for ci in unfilled:
            w = max(min_each, int(rem_budget * nat_widths[ci] / total_nat))
            widths[ci] = min(nat_widths[ci], w)

        diff = budget - sum(widths)
        while diff > 0:
            growable = [ci for ci in unfilled if widths[ci] < nat_widths[ci]]
            if not growable:
                break
            growable.sort(key=lambda ci: (nat_widths[ci] - widths[ci]), reverse=True)
            for ci in growable:
                if diff <= 0:
                    break
                widths[ci] += 1
                diff -= 1
        while diff < 0:
            shrinkable = [ci for ci in unfilled if widths[ci] > 3] or [ci for ci in range(num_cols) if widths[ci] > 3]
            if not shrinkable:
                break
            widest = max(shrinkable, key=lambda ci: widths[ci])
            widths[widest] -= 1
            diff += 1

    return widths


def _render_table_cards(parsed_rows: list[list[list[Span]]], width: int) -> list[RichLine]:
    """Adaptive stacked card view when a wide multi-column table won't fit comfortably as a grid."""
    headers = parsed_rows[0]
    data_rows = parsed_rows[1:] if len(parsed_rows) > 1 else [parsed_rows[0]]
    num_cols = len(headers)
    out: list[RichLine] = []
    bar_w = max(8, width - 2)

    for ri, row in enumerate(data_rows, start=1):
        title_txt = "".join(t for _, t in row[0]).strip() if row else ""
        if num_cols >= 2 and title_txt:
            hdr_pfx: list[Span] = [("table_border", "╭─ "), ("table_hdr", f"{ri}. ")]
            wrapped_hdr = wrap_spans(
                list(row[0]),
                width,
                first_prefix=hdr_pfx,
                cont_prefix=[("table_border", "│ ")],
                min_width=4,
            )
            if len(wrapped_hdr) == 1:
                used = sum(_disp_width(t) for _, t in wrapped_hdr[0])
                rem = max(0, width - used - 1)
                if rem >= 2:
                    _push_span(wrapped_hdr[0], "table_border", " " + "─" * (rem - 1))
            out.extend(_emit_rich("table_row", wrapped_hdr))
            start_ci = 1
        else:
            top = "╭" + "─" * bar_w
            out.append(("table_border", top, [("table_border", top)]))
            start_ci = 0

        for ci in range(start_ci, num_cols):
            val_spans = row[ci] if ci < len(row) else []
            if not "".join(t for _, t in val_spans).strip():
                continue
            key_lbl = "".join(t for _, t in headers[ci]).strip() if ci < len(headers) else ""
            first_p: list[Span] = (
                [("table_border", "│ "), ("table_hdr", f"{key_lbl}: ")]
                if key_lbl
                else [("table_border", "│ ")]
            )
            wrapped_val = wrap_spans(
                val_spans,
                width,
                first_prefix=first_p,
                cont_prefix=[("table_border", "│   ")],
                min_width=4,
            )
            out.extend(_emit_rich("table_row", wrapped_val))

        bot = "╰" + "─" * min(bar_w, max(12, width - 2))
        out.append(("table_border", bot, [("table_border", bot)]))
    return out


def _render_table(rows_raw: list[list[str]], width: int, *, sep_line: str = "") -> list[RichLine]:
    """Draw a zero-truncation Unicode box table with multi-line cell wrapping (or stacked cards when cramped)."""
    num_cols = max((len(r) for r in rows_raw), default=0)
    if num_cols == 0:
        return []

    aligns = _parse_table_alignments(sep_line, num_cols)
    parsed_rows: list[list[list[Span]]] = []
    nat_widths = [3] * num_cols
    for ri, row in enumerate(rows_raw):
        base_st = "table_hdr" if ri == 0 else "body"
        parsed_r: list[list[Span]] = []
        for ci in range(num_cols):
            raw_cell = _BR_TAG_RE.sub("\n", row[ci] if ci < len(row) else "")
            sp = parse_inline_spans(raw_cell, base_st)
            parsed_r.append(sp)
            # Natural width is the widest explicit line inside the cell
            cell_lines = "".join(t for _, t in sp).split("\n")
            w = max((_disp_width(ln) for ln in cell_lines), default=0)
            if w > nat_widths[ci]:
                nat_widths[ci] = w
        parsed_rows.append(parsed_r)

    overhead = 1 + num_cols * 3  # │ + (" " + col + " │") * N
    budget = width - overhead
    # If the table won't fit naturally and a grid would crush average column width < 8, switch to stacked cards!
    if num_cols >= 2 and sum(nat_widths) > max(0, budget) and budget < num_cols * 8:
        return _render_table_cards(parsed_rows, width)

    col_widths = _allocate_table_col_widths(nat_widths, max(num_cols * 3, budget))

    # Wrap every cell cleanly to its allocated column width (zero truncation!)
    wrapped_rows: list[list[list[list[Span]]]] = []
    any_multiline_data = False
    for ri, parsed_r in enumerate(parsed_rows):
        wrow: list[list[list[Span]]] = []
        row_h = 1
        for ci in range(num_cols):
            lines_sp = wrap_spans(parsed_r[ci], col_widths[ci], min_width=2)
            wrow.append(lines_sp)
            if len(lines_sp) > row_h:
                row_h = len(lines_sp)
        if ri > 0 and row_h > 1:
            any_multiline_data = True
        wrapped_rows.append(wrow)

    def _border(left: str, mid: str, right: str) -> RichLine:
        seg = left + mid.join("─" * (cw + 2) for cw in col_widths) + right
        return ("table_border", seg, [("table_border", seg)])

    out: list[RichLine] = [_border("┌", "┬", "┐")]
    for ri, wrow in enumerate(wrapped_rows):
        row_h = max(len(cell_lines) for cell_lines in wrow)
        for sub_i in range(row_h):
            line_spans: list[Span] = [("table_border", "│")]
            for ci in range(num_cols):
                cell_line = wrow[ci][sub_i] if sub_i < len(wrow[ci]) else []
                cw = sum(_disp_width(t) for _, t in cell_line)
                pad_rem = max(0, col_widths[ci] - cw)
                al = aligns[ci]
                if al == "right":
                    lpad, rpad = pad_rem + 1, 1
                elif al == "center":
                    lpad = pad_rem // 2 + 1
                    rpad = pad_rem - (pad_rem // 2) + 1
                else:
                    lpad, rpad = 1, pad_rem + 1
                _push_span(line_spans, "body", " " * lpad)
                for st, tx in cell_line:
                    _push_span(line_spans, st, tx)
                _push_span(line_spans, "body", " " * rpad)
                _push_span(line_spans, "table_border", "│")
            plain = "".join(t for _, t in line_spans)
            out.append(("table_row", plain, line_spans))
        if ri == 0 and len(wrapped_rows) > 1:
            out.append(_border("├", "┼", "┤"))
        elif ri > 0 and ri + 1 < len(wrapped_rows) and any_multiline_data:
            out.append(_border("├", "┼", "┤"))
    out.append(_border("└", "┴", "┘"))
    return out


def _emit_rich(tag: str, span_rows: list[list[Span]]) -> list[RichLine]:
    return [(tag, "".join(t for _, t in row), row) for row in span_rows]


def _render_quote_lines(q_lines: list[str], width: int) -> list[RichLine]:
    """Render blockquotes with thick Silex `▎ ` accent bars and GitHub alert callouts."""
    if not q_lines:
        return []
    out: list[RichLine] = []
    bar_style = "quote_bar"
    body_style = "quote_body"
    start_idx = 0

    m = _ALERT_RE.match(q_lines[0].strip())
    if m:
        key = m.group(1).upper()
        _, badge_txt, color_key = _ALERT_META.get(key, ("alert_note", f"ℹ {key}", "accent"))
        bar_style = color_key
        out.append((bar_style, f"▎ {badge_txt}", [(bar_style, f"▎ {badge_txt}")]))
        rem = m.group(2).strip()
        if rem:
            q_lines = [rem] + q_lines[1:]
        else:
            start_idx = 1

    for ql in q_lines[start_idx:]:
        sp = parse_inline_spans(ql, body_style)
        wrapped = wrap_spans(sp, width, first_prefix=[(bar_style, "▎ ")], cont_prefix=[(bar_style, "▎ ")])
        out.extend(_emit_rich("quote", wrapped))
    return out


_FENCE_RE = re.compile(r"^\s*(?:```|~~~)\s*([a-zA-Z0-9_+-]*)\s*$")


def _extract_images_on_line(raw: str) -> list[tuple[str, str]]:
    """Extract `(alt, url)` pairs from Markdown image embeds `![alt](url)` or `![alt](<url>)`."""
    return [(m.group(1).strip(), (m.group(2) or m.group(3) or "").strip()) for m in _MD_IMG_RE.finditer(raw or "")]


def _render_prose_lines(
    raw_lines: list[str],
    width: int,
    *,
    image_renderer: ImageRenderer | None = None,
) -> list[RichLine]:
    """Render raw prose lines (detecting tables, headings, hr, quotes, checklists, and lists)."""
    out: list[RichLine] = []
    i = 0
    n = len(raw_lines)
    while i < n:
        raw = raw_lines[i]
        trimmed = raw.strip()
        if not trimmed:
            i += 1
            continue

        # Markdown pipe table
        if _is_table_row(trimmed) and i + 1 < n and _is_table_sep(raw_lines[i + 1].strip()):
            sep_raw = raw_lines[i + 1].strip()
            tbl_rows = [_split_table_cells(trimmed)]
            j = i + 2
            while j < n and _is_table_row(raw_lines[j].strip()):
                tbl_rows.append(_split_table_cells(raw_lines[j].strip()))
                j += 1
            out.extend(_render_table(tbl_rows, width, sep_line=sep_raw))
            i = j
            continue

        # Horizontal rule
        if _HR_RE.match(raw):
            rule = "─" * min(width, 48)
            out.append(("muted", rule, [("muted", rule)]))
            i += 1
            continue

        # Headings
        hm = _HEADING_RE.match(trimmed)
        if hm:
            lvl = len(hm.group(1))
            htext = hm.group(2).strip()
            h_style = "heading_h1" if lvl == 1 else ("heading_h2" if lvl == 2 else "heading_h3")
            sp = parse_inline_spans(htext, h_style)
            pfx: list[Span] = [] if lvl == 1 else [("muted", "#" * min(3, lvl) + " ")]
            wrapped = wrap_spans(sp, width, first_prefix=pfx, cont_prefix=[("body", " " * sum(_disp_width(t) for _, t in pfx))])
            out.extend(_emit_rich("heading", wrapped))
            if lvl == 1:
                u_len = min(width, max(8, _disp_width("".join(t for _, t in sp))))
                rule = "━" * u_len
                out.append(("heading", rule, [("heading_h1", rule)]))
            i += 1
            continue

        # Blockquote / GitHub Alert
        if _QUOTE_RE.match(trimmed):
            qlines: list[str] = []
            while i < n and _QUOTE_RE.match(raw_lines[i].strip()):
                qm = _QUOTE_RE.match(raw_lines[i].strip())
                qlines.append(qm.group(1) if qm else "")
                i += 1
            out.extend(_render_quote_lines(qlines, width))
            if image_renderer is not None:
                for ql in qlines:
                    for alt, img_url in _extract_images_on_line(ql):
                        out.extend(image_renderer(img_url, alt, width))
            continue

        # Task checklist item: - [x] / - [ ]
        tm = _TASK_RE.match(raw)
        if tm:
            indent_n = min(10, len(tm.group(1).replace("\t", "  ")))
            done = tm.group(2).lower() == "x"
            body_txt = tm.group(3)
            pad = " " * indent_n
            first_p: list[Span] = [("body", pad), ("task_done" if done else "task_todo", "☑ " if done else "☐ ")]
            cont_p: list[Span] = [("body", " " * (indent_n + 2))]
            sp = parse_inline_spans(body_txt, "strike" if done else "body")
            out.extend(_emit_rich("body", wrap_spans(sp, width, first_prefix=first_p, cont_prefix=cont_p)))
            if image_renderer is not None:
                for alt, img_url in _extract_images_on_line(body_txt):
                    out.extend(image_renderer(img_url, alt, width))
            i += 1
            continue

        # Unordered list item
        um = _UL_RE.match(raw)
        if um:
            indent_n = min(10, len(um.group(1).replace("\t", "  ")))
            body_txt = um.group(2)
            bullet = "◦ " if indent_n >= 2 else "• "
            pad = " " * indent_n
            first_p = [("body", pad), ("bullet", bullet)]
            cont_p = [("body", " " * (indent_n + 2))]
            sp = parse_inline_spans(body_txt, "body")
            out.extend(_emit_rich("body", wrap_spans(sp, width, first_prefix=first_p, cont_prefix=cont_p)))
            if image_renderer is not None:
                for alt, img_url in _extract_images_on_line(body_txt):
                    out.extend(image_renderer(img_url, alt, width))
            i += 1
            continue

        # Ordered list item
        om = _OL_RE.match(raw)
        if om:
            indent_n = min(10, len(om.group(1).replace("\t", "  ")))
            num_s = f"{om.group(2)}. "
            body_txt = om.group(3)
            pad = " " * indent_n
            first_p = [("body", pad), ("bullet", num_s)]
            cont_p = [("body", " " * (indent_n + len(num_s)))]
            sp = parse_inline_spans(body_txt, "body")
            out.extend(_emit_rich("body", wrap_spans(sp, width, first_prefix=first_p, cont_prefix=cont_p)))
            if image_renderer is not None:
                for alt, img_url in _extract_images_on_line(body_txt):
                    out.extend(image_renderer(img_url, alt, width))
            i += 1
            continue

        # Carousel slide separator HTML comment
        if trimmed == "<!-- slide -->":
            rule = "─" * min(width, 40)
            out.append(("muted", rule, [("muted", rule)]))
            i += 1
            continue

        # Pure standalone image line: render directly via image_renderer without redundant `[IMG: ...]` stub
        if image_renderer is not None and _MD_IMG_RE.fullmatch(trimmed):
            for alt, img_url in _extract_images_on_line(trimmed):
                out.extend(image_renderer(img_url, alt, width))
            i += 1
            continue

        # Normal inline-formatted paragraph line
        sp = parse_inline_spans(raw, "body")
        out.extend(_emit_rich("body", wrap_spans(sp, width)))
        if image_renderer is not None:
            for alt, img_url in _extract_images_on_line(raw):
                out.extend(image_renderer(img_url, alt, width))
        i += 1

    return out


def _render_code_block(
    code_text: str,
    lang: str,
    width: int,
    *,
    copy_targets: dict[str, tuple[str, str]] | None = None,
    ckey: str = "",
) -> list[RichLine]:
    out: list[RichLine] = []
    lang_lbl = (lang or "code").strip() or "code"
    if copy_targets is not None and code_text.strip() and ckey:
        copy_targets[ckey] = (tr("md.code_block", lang=lang_lbl), code_text)
        copy_lbl = tr("md.copy_code")
        bar_tag = f"copy_code:{ckey}"
    else:
        copy_lbl = ""
        bar_tag = "code_bar"
    dash_n = max(2, min(32, width - _disp_width(lang_lbl) - _disp_width(copy_lbl) - 6))
    top_spans: list[Span] = [("code_bar", "╭─ "), ("accent", lang_lbl), ("code_bar", " " + "─" * dash_n)]
    if copy_lbl:
        top_spans.append(("green", copy_lbl))
    out.append((bar_tag, "".join(t for _, t in top_spans), top_spans))

    for cl in code_text.splitlines()[:120]:
        tok_spans = highlight_code_line(cl, lang_lbl)
        wrapped = wrap_spans(tok_spans, width, first_prefix=[("code_bar", "│ ")], cont_prefix=[("code_bar", "│ ")])
        out.extend(_emit_rich("code", wrapped))

    bot_txt = "╰" + "─" * max(4, min(44, width - 2))
    out.append(("code_bar", bot_txt, [("code_bar", bot_txt)]))
    return out


def render_markdown_document(
    raw_text: str,
    width: int,
    *,
    copy_targets: dict[str, tuple[str, str]] | None = None,
    msg_prefix: str = "",
    image_renderer: ImageRenderer | None = None,
) -> list[RichLine]:
    """Render raw Markdown (fences, tables, headings, alerts, lists, inline styles) into RichLines."""
    lines = (raw_text or "").replace("\r\n", "\n").splitlines()
    out: list[RichLine] = []
    prose_buf: list[str] = []
    in_fence = False
    fence_lang = ""
    fence_buf: list[str] = []
    code_idx = 0

    def _flush_prose() -> None:
        if prose_buf:
            out.extend(_render_prose_lines(prose_buf, width, image_renderer=image_renderer))
            prose_buf.clear()

    in_carousel = False
    for ln in lines:
        s_ln = ln.strip()
        # Unwrap Antigravity ````carousel ... ```` blocks so embedded images render instead of raw code text
        if not in_fence and not in_carousel and s_ln.startswith("````") and s_ln[4:].strip().lower() == "carousel":
            in_carousel = True
            continue
        if not in_fence and in_carousel and s_ln == "````":
            in_carousel = False
            continue
        fm = _FENCE_RE.match(ln)
        if fm:
            if not in_fence:
                _flush_prose()
                in_fence = True
                fence_lang = fm.group(1) or "code"
                fence_buf = []
            else:
                code_idx += 1
                ckey = f"{msg_prefix}:code:{code_idx}" if msg_prefix else ""
                out.extend(
                    _render_code_block(
                        "\n".join(fence_buf),
                        fence_lang,
                        width,
                        copy_targets=copy_targets,
                        ckey=ckey,
                    )
                )
                in_fence = False
                fence_lang = ""
                fence_buf = []
            continue
        if in_fence:
            fence_buf.append(ln)
        else:
            prose_buf.append(ln)

    if in_fence and fence_buf:
        code_idx += 1
        ckey = f"{msg_prefix}:code:{code_idx}" if msg_prefix else ""
        out.extend(_render_code_block("\n".join(fence_buf), fence_lang, width, copy_targets=copy_targets, ckey=ckey))
    else:
        _flush_prose()
    return out


def render_blocks_rich(
    blocks: list[dict[str, Any]],
    fallback_text: str,
    width: int,
    *,
    copy_targets: dict[str, tuple[str, str]] | None = None,
    msg_prefix: str = "",
    image_renderer: ImageRenderer | None = None,
) -> list[RichLine]:
    """Render structured Hub blocks (or raw Markdown fallback) into rich Silex-style terminal lines."""
    if not blocks:
        return render_markdown_document(
            fallback_text,
            width,
            copy_targets=copy_targets,
            msg_prefix=msg_prefix,
            image_renderer=image_renderer,
        )

    out: list[RichLine] = []
    code_idx = 0
    for blk in blocks:
        kind = str(blk.get("kind") or "paragraph")
        text = str(blk.get("text") or "")
        if kind == "heading":
            lvl = max(1, min(6, int(blk.get("level") or 3)))
            out.extend(_render_prose_lines([f"{'#' * lvl} {text}"], width))
        elif kind == "hr":
            rule = "─" * min(width, 48)
            out.append(("muted", rule, [("muted", rule)]))
        elif kind == "quote":
            out.extend(_render_quote_lines(text.splitlines() or [""], width))
        elif kind == "list":
            ordered = bool(blk.get("ordered"))
            for i, item in enumerate(blk.get("items") or [], start=1):
                raw_item = str(item)
                # Preserve task list markers (`[x] ...` / `[ ] ...`) stripped of `- ` by Hub parser
                if not ordered and len(raw_item) >= 4 and raw_item[0] == "[" and raw_item[1] in (" ", "x", "X") and raw_item[2] == "]" and raw_item[3] == " ":
                    done = raw_item[1].lower() == "x"
                    first_p: list[Span] = [("task_done" if done else "task_todo", "☑ " if done else "☐ ")]
                    cont_p: list[Span] = [("body", "  ")]
                    sp = parse_inline_spans(raw_item[4:], "strike" if done else "body")
                    out.extend(_emit_rich("body", wrap_spans(sp, width, first_prefix=first_p, cont_prefix=cont_p)))
                else:
                    bullet = f"{i}. " if ordered else "• "
                    first_p = [("bullet", bullet)]
                    cont_p = [("body", " " * len(bullet))]
                    sp = parse_inline_spans(raw_item, "body")
                    out.extend(_emit_rich("body", wrap_spans(sp, width, first_prefix=first_p, cont_prefix=cont_p)))
        elif kind == "code":
            code_idx += 1
            lang = str(blk.get("lang") or "code")
            ckey = f"{msg_prefix}:code:{code_idx}" if msg_prefix else ""
            out.extend(_render_code_block(text, lang, width, copy_targets=copy_targets, ckey=ckey))
        elif kind == "images":
            imgs = blk.get("items") or []
            if imgs:
                if image_renderer is not None:
                    for idx_i, u in enumerate(imgs, start=1):
                        url_s = str(u or "").strip()
                        if url_s:
                            out.extend(image_renderer(url_s, tr("md.image_caption", idx=idx_i), width))
                else:
                    lbl = tr("md.images_fallback", count=len(imgs))
                    out.append(("accent", lbl, [("accent", lbl)]))
        else:
            # Paragraph blocks may contain Markdown pipe tables, alerts, or multi-line inline Markdown!
            out.extend(_render_prose_lines(text.splitlines(), width, image_renderer=image_renderer))
    return out
