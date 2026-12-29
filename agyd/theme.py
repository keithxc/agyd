"""Neovim-inspired 256-color theme engine for agyd (TokyoNight Night default + 5 Neovim presets)."""

from __future__ import annotations

import curses
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ThemePalette:
    name: str
    label: str
    # 256-color indices (fg, bg where -1 = terminal default)
    muted: int
    border: int
    border_focus: int
    accent: int       # primary blue
    cyan: int         # secondary accent
    purple: int       # folders / sidebar mode
    green: int        # running / allow / git add
    amber: int        # warnings / approvals / code
    red: int          # errors / deny / git del
    sel_bg: int       # cursorline selection bg
    active_bg: int    # active conversation subtle bg
    bar_bg: int       # lualine main bar bg
    bar_sub_bg: int   # lualine section B bg
    dark_fg: int      # text on bright pills


THEMES: dict[str, ThemePalette] = {
    "tokyonight-night": ThemePalette(
        name="tokyonight-night",
        label="TokyoNight Night",
        muted=60,
        border=238,
        border_focus=111,
        accent=111,
        cyan=117,
        purple=141,
        green=149,
        amber=179,
        red=204,
        sel_bg=236,
        active_bg=235,
        bar_bg=234,
        bar_sub_bg=236,
        dark_fg=17,
    ),
    "catppuccin": ThemePalette(
        name="catppuccin",
        label="Catppuccin Mocha",
        muted=103,
        border=239,
        border_focus=147,
        accent=111,
        cyan=116,
        purple=183,
        green=151,
        amber=223,
        red=211,
        sel_bg=237,
        active_bg=235,
        bar_bg=234,
        bar_sub_bg=237,
        dark_fg=17,
    ),
    "kanagawa": ThemePalette(
        name="kanagawa",
        label="Kanagawa Wave",
        muted=102,
        border=239,
        border_focus=110,
        accent=110,
        cyan=109,
        purple=139,
        green=107,
        amber=179,
        red=167,
        sel_bg=236,
        active_bg=235,
        bar_bg=234,
        bar_sub_bg=236,
        dark_fg=16,
    ),
    "gruvbox": ThemePalette(
        name="gruvbox",
        label="Gruvbox Dark",
        muted=245,
        border=239,
        border_focus=214,
        accent=109,
        cyan=108,
        purple=175,
        green=142,
        amber=214,
        red=167,
        sel_bg=237,
        active_bg=235,
        bar_bg=235,
        bar_sub_bg=237,
        dark_fg=16,
    ),
    "rose-pine": ThemePalette(
        name="rose-pine",
        label="Rosé Pine",
        muted=103,
        border=238,
        border_focus=183,
        accent=110,
        cyan=152,
        purple=183,
        green=109,
        amber=216,
        red=211,
        sel_bg=236,
        active_bg=235,
        bar_bg=234,
        bar_sub_bg=236,
        dark_fg=17,
    ),
    "everforest": ThemePalette(
        name="everforest",
        label="Everforest Dark",
        muted=108,
        border=239,
        border_focus=143,
        accent=109,
        cyan=108,
        purple=175,
        green=143,
        amber=179,
        red=174,
        sel_bg=237,
        active_bg=235,
        bar_bg=235,
        bar_sub_bg=237,
        dark_fg=16,
    ),
}

# Semantic curses color pair IDs
P_NORMAL = 1
P_MUTED = 2
P_BORDER = 3
P_BORDER_FOCUS = 4
P_ACCENT = 5
P_CYAN = 6
P_PURPLE = 7
P_GREEN = 8
P_AMBER = 9
P_RED = 10
P_SEL_ROW = 11
P_ACTIVE_ROW = 12
P_MODE_INSERT = 13
P_MODE_SIDEBAR = 14
P_MODE_RUNNING = 15
P_MODE_APPROVAL = 16
P_STATUS_MID = 17
P_STATUS_SUB = 18
P_BTN_ALLOW = 19
P_BTN_ALWAYS = 20
P_BTN_DENY = 21
P_BTN_WARN = 22
P_CODE = 23
P_FOLDER = 24
P_INLINE_CODE = 25
P_HIGHLIGHT = 26

_PIXEL_PAIR_BASE = 32
_PIXEL_PAIRS: dict[tuple[int, int], int] = {}
_PIXEL_PAIR_ORDER: list[tuple[int, int]] = []
_PIXEL_NEXT_ID = _PIXEL_PAIR_BASE


def normalize_theme_name(raw: str) -> str:
    low = (raw or "").strip().lower()
    if not low:
        return "tokyonight-night"
    if low in THEMES:
        return low
    for key in THEMES:
        prefix = key.split("-")[0]
        if low.startswith(prefix):
            return key
    return "tokyonight-night"


def detect_neovim_theme() -> str:
    """Read persisted Neovim colorscheme (~/.local/state/nvim/colorscheme) if present."""
    state_file = Path.home() / ".local" / "state" / "nvim" / "colorscheme"
    try:
        if state_file.is_file():
            first = state_file.read_text(encoding="utf-8").splitlines()[0].strip()
            if first:
                return normalize_theme_name(first)
    except Exception:
        pass
    return "tokyonight-night"


def _reset_pixel_pairs() -> None:
    global _PIXEL_NEXT_ID
    _PIXEL_PAIRS.clear()
    _PIXEL_PAIR_ORDER.clear()
    _PIXEL_NEXT_ID = _PIXEL_PAIR_BASE


def get_pixel_pair(fg256: int, bg256: int) -> int:
    """Allocate or reuse a curses color pair for an xterm-256 `(fg, bg)` pixel cell."""
    if getattr(curses, "COLORS", 8) < 256:
        return P_NORMAL
    key = (fg256, bg256)
    existing = _PIXEL_PAIRS.get(key)
    if existing is not None:
        return existing
    max_pairs = min(getattr(curses, "COLOR_PAIRS", 64) - 1, 2048)
    if max_pairs < _PIXEL_PAIR_BASE:
        return P_NORMAL
    global _PIXEL_NEXT_ID
    if _PIXEL_NEXT_ID <= max_pairs:
        pid = _PIXEL_NEXT_ID
        _PIXEL_NEXT_ID += 1
    else:
        # Evict oldest slot once >2000 unique pairs have been used
        oldest = _PIXEL_PAIR_ORDER.pop(0)
        pid = _PIXEL_PAIRS.pop(oldest)
    try:
        curses.init_pair(pid, fg256, bg256)
        _PIXEL_PAIRS[key] = pid
        _PIXEL_PAIR_ORDER.append(key)
        return pid
    except curses.error:
        return P_NORMAL


def resolve_span_attr(style: str) -> int:
    """Map a Markdown span or `px:<fg>:<bg>` style key into a curses attribute int."""
    if style.startswith("px:"):
        parts = style.split(":")
        if len(parts) == 3:
            try:
                pid = get_pixel_pair(int(parts[1]), int(parts[2]))
                return curses.color_pair(pid)
            except ValueError:
                return curses.color_pair(P_NORMAL)
    italic_bit = getattr(curses, "A_ITALIC", 0)
    if style == "bold":
        return curses.color_pair(P_NORMAL) | curses.A_BOLD
    if style == "italic":
        return curses.color_pair(P_NORMAL) | italic_bit
    if style == "ic":
        return curses.color_pair(P_INLINE_CODE)
    if style == "file":
        return curses.color_pair(P_CYAN) | curses.A_BOLD
    if style.startswith("md_file:"):
        return curses.color_pair(P_CYAN) | curses.A_BOLD | curses.A_UNDERLINE
    if style == "link":
        return curses.color_pair(P_ACCENT) | curses.A_UNDERLINE
    if style == "strike":
        return curses.color_pair(P_MUTED) | curses.A_DIM
    if style == "highlight":
        return curses.color_pair(P_HIGHLIGHT) | curses.A_BOLD
    if style == "heading_h1":
        return curses.color_pair(P_CYAN) | curses.A_BOLD
    if style == "heading_h2":
        return curses.color_pair(P_ACCENT) | curses.A_BOLD
    if style == "heading_h3":
        return curses.color_pair(P_PURPLE) | curses.A_BOLD
    if style == "quote_bar":
        return curses.color_pair(P_ACCENT) | curses.A_BOLD
    if style == "quote_body":
        return curses.color_pair(P_MUTED) | italic_bit
    if style == "quote_bold":
        return curses.color_pair(P_NORMAL) | curses.A_BOLD | italic_bit
    if style == "bullet":
        return curses.color_pair(P_ACCENT) | curses.A_BOLD
    if style == "task_done":
        return curses.color_pair(P_GREEN) | curses.A_BOLD
    if style == "task_todo":
        return curses.color_pair(P_CYAN) | curses.A_BOLD
    if style == "table_border":
        return curses.color_pair(P_BORDER_FOCUS)
    if style == "table_hdr":
        return curses.color_pair(P_CYAN) | curses.A_BOLD
    if style == "code":
        return curses.color_pair(P_CODE)
    if style == "code_kw":
        return curses.color_pair(P_PURPLE) | curses.A_BOLD
    if style == "code_str":
        return curses.color_pair(P_GREEN)
    if style == "code_num":
        return curses.color_pair(P_AMBER)
    if style == "code_comment":
        return curses.color_pair(P_MUTED) | italic_bit
    if style == "code_bar":
        return curses.color_pair(P_BORDER_FOCUS)
    if style == "accent":
        return curses.color_pair(P_CYAN) | curses.A_BOLD
    if style == "green":
        return curses.color_pair(P_GREEN) | curses.A_BOLD
    if style == "purple":
        return curses.color_pair(P_PURPLE) | curses.A_BOLD
    if style == "amber":
        return curses.color_pair(P_AMBER) | curses.A_BOLD
    if style == "red":
        return curses.color_pair(P_RED) | curses.A_BOLD
    if style == "muted":
        return curses.color_pair(P_MUTED)
    if style == "user_body":
        return curses.color_pair(P_NORMAL) | curses.A_BOLD
    return curses.color_pair(P_NORMAL)


def apply_theme(theme_name: str = "") -> ThemePalette:
    """Initialize curses color pairs for the active Neovim palette (256-color with 8-color fallback)."""
    resolved = normalize_theme_name(theme_name or detect_neovim_theme())
    pal = THEMES[resolved]
    curses.start_color()
    curses.use_default_colors()
    _reset_pixel_pairs()

    if getattr(curses, "COLORS", 8) >= 256:
        curses.init_pair(P_NORMAL, -1, -1)
        curses.init_pair(P_MUTED, pal.muted, -1)
        curses.init_pair(P_BORDER, pal.border, -1)
        curses.init_pair(P_BORDER_FOCUS, pal.border_focus, -1)
        curses.init_pair(P_ACCENT, pal.accent, -1)
        curses.init_pair(P_CYAN, pal.cyan, -1)
        curses.init_pair(P_PURPLE, pal.purple, -1)
        curses.init_pair(P_GREEN, pal.green, -1)
        curses.init_pair(P_AMBER, pal.amber, -1)
        curses.init_pair(P_RED, pal.red, -1)
        curses.init_pair(P_SEL_ROW, 255, pal.sel_bg)
        curses.init_pair(P_ACTIVE_ROW, pal.cyan, pal.active_bg)
        curses.init_pair(P_MODE_INSERT, pal.dark_fg, pal.accent)
        curses.init_pair(P_MODE_SIDEBAR, pal.dark_fg, pal.purple)
        curses.init_pair(P_MODE_RUNNING, pal.dark_fg, pal.green)
        curses.init_pair(P_MODE_APPROVAL, pal.dark_fg, pal.amber)
        curses.init_pair(P_STATUS_MID, 252, pal.bar_bg)
        curses.init_pair(P_STATUS_SUB, pal.cyan, pal.bar_sub_bg)
        curses.init_pair(P_BTN_ALLOW, pal.dark_fg, pal.green)
        curses.init_pair(P_BTN_ALWAYS, pal.dark_fg, pal.cyan)
        curses.init_pair(P_BTN_DENY, pal.dark_fg, pal.red)
        curses.init_pair(P_BTN_WARN, pal.dark_fg, pal.amber)
        curses.init_pair(P_CODE, pal.amber, -1)
        curses.init_pair(P_FOLDER, pal.purple, -1)
        curses.init_pair(P_INLINE_CODE, pal.cyan, pal.sel_bg)
        curses.init_pair(P_HIGHLIGHT, pal.dark_fg, pal.amber)
    else:
        curses.init_pair(P_NORMAL, -1, -1)
        curses.init_pair(P_MUTED, curses.COLOR_WHITE, -1)
        curses.init_pair(P_BORDER, curses.COLOR_WHITE, -1)
        curses.init_pair(P_BORDER_FOCUS, curses.COLOR_CYAN, -1)
        curses.init_pair(P_ACCENT, curses.COLOR_CYAN, -1)
        curses.init_pair(P_CYAN, curses.COLOR_CYAN, -1)
        curses.init_pair(P_PURPLE, curses.COLOR_MAGENTA, -1)
        curses.init_pair(P_GREEN, curses.COLOR_GREEN, -1)
        curses.init_pair(P_AMBER, curses.COLOR_YELLOW, -1)
        curses.init_pair(P_RED, curses.COLOR_RED, -1)
        curses.init_pair(P_SEL_ROW, curses.COLOR_BLACK, curses.COLOR_CYAN)
        curses.init_pair(P_ACTIVE_ROW, curses.COLOR_CYAN, -1)
        curses.init_pair(P_MODE_INSERT, curses.COLOR_BLACK, curses.COLOR_CYAN)
        curses.init_pair(P_MODE_SIDEBAR, curses.COLOR_BLACK, curses.COLOR_MAGENTA)
        curses.init_pair(P_MODE_RUNNING, curses.COLOR_BLACK, curses.COLOR_GREEN)
        curses.init_pair(P_MODE_APPROVAL, curses.COLOR_BLACK, curses.COLOR_YELLOW)
        curses.init_pair(P_STATUS_MID, curses.COLOR_WHITE, curses.COLOR_BLACK)
        curses.init_pair(P_STATUS_SUB, curses.COLOR_CYAN, curses.COLOR_BLACK)
        curses.init_pair(P_BTN_ALLOW, curses.COLOR_BLACK, curses.COLOR_GREEN)
        curses.init_pair(P_BTN_ALWAYS, curses.COLOR_BLACK, curses.COLOR_CYAN)
        curses.init_pair(P_BTN_DENY, curses.COLOR_WHITE, curses.COLOR_RED)
        curses.init_pair(P_BTN_WARN, curses.COLOR_BLACK, curses.COLOR_YELLOW)
        curses.init_pair(P_CODE, curses.COLOR_YELLOW, -1)
        curses.init_pair(P_FOLDER, curses.COLOR_MAGENTA, -1)
        curses.init_pair(P_INLINE_CODE, curses.COLOR_CYAN, curses.COLOR_BLACK)
        curses.init_pair(P_HIGHLIGHT, curses.COLOR_BLACK, curses.COLOR_YELLOW)

    return pal
