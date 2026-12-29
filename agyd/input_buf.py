"""Multi-line UTF-8/CJK input buffer with 2D cursor navigation, history, and bracketed paste."""

from __future__ import annotations

from dataclasses import dataclass, field

from .formatters import char_width, display_width


@dataclass
class MultiLineInput:
    """Editable multi-line text buffer supporting CJK width, 2D cursor, and sent history."""

    lines: list[str] = field(default_factory=lambda: [""])
    row: int = 0
    col: int = 0
    history: list[str] = field(default_factory=list)
    _hist_idx: int = -1
    _hist_draft: str = ""

    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    @property
    def is_empty(self) -> bool:
        return len(self.lines) == 1 and self.lines[0] == ""

    def set_text(self, value: str) -> None:
        parts = (value or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
        self.lines = parts if parts else [""]
        self.row = len(self.lines) - 1
        self.col = len(self.lines[self.row])
        self._hist_idx = -1

    def clear(self) -> None:
        self.lines = [""]
        self.row = 0
        self.col = 0
        self._hist_idx = -1

    def record_history(self, sent_text: str) -> None:
        clean = (sent_text or "").strip()
        if not clean:
            return
        if not self.history or self.history[-1] != clean:
            self.history.append(clean)
            if len(self.history) > 80:
                self.history = self.history[-80:]
        self._hist_idx = -1

    def insert_text(self, chunk: str) -> None:
        """Insert arbitrary text (including multi-line bracketed paste) at cursor."""
        if not chunk:
            return
        norm = chunk.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "  ")
        cur_line = self.lines[self.row]
        before = cur_line[: self.col]
        after = cur_line[self.col :]
        parts = norm.split("\n")
        if len(parts) == 1:
            self.lines[self.row] = before + parts[0] + after
            self.col += len(parts[0])
        else:
            new_rows = [before + parts[0]] + parts[1:-1] + [parts[-1] + after]
            self.lines[self.row : self.row + 1] = new_rows
            self.row += len(parts) - 1
            self.col = len(parts[-1])
        self._hist_idx = -1

    def insert_newline(self) -> None:
        self.insert_text("\n")

    def backspace(self) -> None:
        if self.col > 0:
            line = self.lines[self.row]
            self.lines[self.row] = line[: self.col - 1] + line[self.col :]
            self.col -= 1
        elif self.row > 0:
            prev = self.lines[self.row - 1]
            cur = self.lines.pop(self.row)
            self.row -= 1
            self.col = len(prev)
            self.lines[self.row] = prev + cur
        self._hist_idx = -1

    def delete_forward(self) -> None:
        line = self.lines[self.row]
        if self.col < len(line):
            self.lines[self.row] = line[: self.col] + line[self.col + 1 :]
        elif self.row + 1 < len(self.lines):
            nxt = self.lines.pop(self.row + 1)
            self.lines[self.row] = line + nxt
        self._hist_idx = -1

    def delete_word_back(self) -> None:
        if self.col == 0:
            self.backspace()
            return
        line = self.lines[self.row]
        i = self.col
        while i > 0 and line[i - 1].isspace():
            i -= 1
        while i > 0 and not line[i - 1].isspace():
            i -= 1
        self.lines[self.row] = line[:i] + line[self.col :]
        self.col = i
        self._hist_idx = -1

    def clear_line_or_all(self) -> None:
        if self.lines[self.row]:
            self.lines[self.row] = ""
            self.col = 0
        else:
            self.clear()

    def move_left(self) -> None:
        if self.col > 0:
            self.col -= 1
        elif self.row > 0:
            self.row -= 1
            self.col = len(self.lines[self.row])

    def move_right(self) -> None:
        if self.col < len(self.lines[self.row]):
            self.col += 1
        elif self.row + 1 < len(self.lines):
            self.row += 1
            self.col = 0

    def move_home(self) -> None:
        self.col = 0

    def move_end(self) -> None:
        self.col = len(self.lines[self.row])

    def move_up(self) -> None:
        if self.row > 0:
            self.row -= 1
            self.col = min(self.col, len(self.lines[self.row]))
            return
        # On top line: recall previous sent history if available
        if not self.history:
            return
        if self._hist_idx == -1:
            self._hist_draft = self.text
            self._hist_idx = len(self.history) - 1
        elif self._hist_idx > 0:
            self._hist_idx -= 1
        self._apply_history(self.history[self._hist_idx])

    def move_down(self) -> None:
        if self.row + 1 < len(self.lines):
            self.row += 1
            self.col = min(self.col, len(self.lines[self.row]))
            return
        if self._hist_idx == -1:
            return
        if self._hist_idx + 1 < len(self.history):
            self._hist_idx += 1
            self._apply_history(self.history[self._hist_idx])
        else:
            self._hist_idx = -1
            self._apply_history(self._hist_draft)

    def _apply_history(self, value: str) -> None:
        parts = value.split("\n")
        self.lines = parts if parts else [""]
        self.row = len(self.lines) - 1
        self.col = len(self.lines[self.row])

    def trailing_backslash_continue(self) -> bool:
        """If cursor is at end of line after '\\', strip '\\' and insert newline."""
        line = self.lines[self.row]
        if self.col == len(line) and line.endswith("\\"):
            self.lines[self.row] = line[:-1]
            self.col = len(self.lines[self.row])
            self.insert_newline()
            return True
        return False

    def visible_slice(self, avail_width: int, max_rows: int = 5) -> tuple[list[str], int, int, int]:
        """Return `(rendered_lines, cursor_vis_row, cursor_vis_col, start_row)` for display."""
        w = max(8, avail_width)
        total = len(self.lines)
        vis_h = max(1, min(max_rows, total))
        start_row = max(0, min(self.row - vis_h + 1, total - vis_h))
        if self.row < start_row:
            start_row = self.row

        rendered: list[str] = []
        cursor_vis_row = self.row - start_row
        cursor_vis_col = 0

        for idx in range(start_row, min(total, start_row + vis_h)):
            raw = self.lines[idx]
            if idx == self.row:
                # Horizontal scroll around cursor so cursor is ALWAYS inside [0, w-1].
                prefix_w = display_width(raw[: self.col])
                skip_cols = max(0, prefix_w - (w - 2))
                out_chars: list[str] = []
                seen_cols = 0
                drawn_cols = 0
                cur_x = 0
                for ci, ch in enumerate(raw):
                    cw = char_width(ch)
                    if ci == self.col:
                        cur_x = drawn_cols
                    if seen_cols + cw <= skip_cols:
                        seen_cols += cw
                        continue
                    if drawn_cols + cw > w:
                        break
                    out_chars.append(ch)
                    drawn_cols += cw
                    seen_cols += cw
                if self.col >= len(raw):
                    cur_x = drawn_cols
                rendered.append("".join(out_chars))
                cursor_vis_col = min(w - 1, cur_x)
            else:
                out_chars = []
                drawn_cols = 0
                for ch in raw:
                    cw = char_width(ch)
                    if drawn_cols + cw > w:
                        break
                    out_chars.append(ch)
                    drawn_cols += cw
                rendered.append("".join(out_chars))

        return rendered, cursor_vis_row, cursor_vis_col, start_row

    def set_cursor_from_click(self, vis_row: int, vis_col: int, start_row: int) -> None:
        target_row = max(0, min(len(self.lines) - 1, start_row + vis_row))
        self.row = target_row
        line = self.lines[target_row]
        cols = 0
        pos = 0
        for ci, ch in enumerate(line):
            cw = char_width(ch)
            if cols + cw > vis_col:
                break
            cols += cw
            pos = ci + 1
        self.col = pos
