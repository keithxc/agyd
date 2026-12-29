"""Native high-definition terminal graphics engine for agyd (Kitty, iTerm2 OSC 1337, Sixel, Quadrant fallback).

Zero hard dependencies:
- Auto-probes terminal capabilities over local TTY or SSH via a single pipelined query
  (Kitty Graphics `a=q`, cell pixel size `CSI 16 t`, `XTVERSION`, and VT340 `DA1` sentinel).
- Renders full-resolution PNG via Kitty Graphics Protocol (`a=t` + `a=p` with GPU source-crop)
  or iTerm2 Inline Images (OSC 1337), adaptive 256-color Sixel (Windows Terminal >=1.22,
  Foot, Konsole, xterm), and gracefully falls back to 2x2 Quadrant glyphs on plain terminals.
"""

from __future__ import annotations

import base64
import fcntl
import io
import os
import re
import select
import struct
import sys
import termios
import time
import tty
import zlib
from dataclasses import dataclass
from typing import Any

from .media import DecodedImage, _CUBE_LEVELS, rgb_to_xterm256

SUPPORTED_PROTOCOLS = ("auto", "kitty", "iterm2", "sixel", "quad")
DEC_SYNC_BEGIN = "\x1b[?2026h"
DEC_SYNC_END = "\x1b[?2026l"

_DA1_RE = re.compile(r"\x1b\[\?([0-9;]+)c")
_CELL_PX_RE = re.compile(r"\x1b\[6;(\d+);(\d+)t")
_XTVERSION_RE = re.compile(r"\x1bP>\|([^\x1b\x07]+?)(?:\x1b\\|\x07)")


@dataclass(frozen=True)
class TerminalGraphicsCaps:
    protocol: str = "quad"  # "kitty" | "iterm2" | "sixel" | "quad"
    cell_w_px: int = 9
    cell_h_px: int = 18
    in_tmux: bool = False
    terminal_name: str = ""
    auto_detected: str = "quad"

    @property
    def is_native(self) -> bool:
        return self.protocol in ("kitty", "iterm2", "sixel")

    @property
    def badge(self) -> str:
        return {
            "kitty": "Kitty HD",
            "iterm2": "iTerm2 HD",
            "sixel": "Sixel HD",
            "quad": "Quad",
        }.get(self.protocol, self.protocol)


def _tmux_wrap(seq: str) -> str:
    """Wrap an escape sequence for tmux DCS passthrough (`allow-passthrough on`)."""
    return "\x1bPtmux;" + seq.replace("\x1b", "\x1b\x1b") + "\x1b\\"


def _ioctl_cell_pixels() -> tuple[int, int] | None:
    """Query `(cell_w_px, cell_h_px)` from TIOCGWINSZ when the terminal reports pixel size."""
    try:
        fd = sys.stdout.fileno()
        buf = fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\x00" * 8)
        rows, cols, xpix, ypix = struct.unpack("HHHH", buf)
        if rows > 0 and cols > 0 and xpix >= cols * 4 and ypix >= rows * 6:
            cw = max(4, min(48, round(xpix / cols)))
            ch = max(8, min(96, round(ypix / rows)))
            return (cw, ch)
    except Exception:
        pass
    return None


def _env_protocol_hint() -> tuple[str, str]:
    """Return `(protocol_hint, terminal_name)` inferred purely from environment variables."""
    term = (os.environ.get("TERM") or "").lower()
    term_prog = (os.environ.get("TERM_PROGRAM") or "").strip()
    term_prog_low = term_prog.lower()

    if os.environ.get("KITTY_WINDOW_ID") or "kitty" in term:
        return ("kitty", term_prog or "kitty")
    if os.environ.get("GHOSTTY_RESOURCES_DIR") or "ghostty" in term or "ghostty" in term_prog_low:
        return ("kitty", term_prog or "ghostty")
    if os.environ.get("WEZTERM_EXECUTABLE") or "wezterm" in term_prog_low:
        return ("kitty", term_prog or "WezTerm")
    if os.environ.get("KONSOLE_VERSION"):
        return ("kitty", "Konsole")
    if os.environ.get("ITERM_SESSION_ID") or "iterm" in term_prog_low:
        return ("iterm2", term_prog or "iTerm2")
    if term_prog_low in ("warpterminal", "tabby", "hyper", "mintty"):
        return ("iterm2", term_prog)
    if "foot" in term or "mlterm" in term:
        return ("sixel", term)
    if os.environ.get("WT_SESSION"):
        return ("sixel", "Windows Terminal")
    return ("quad", term_prog or term)


def parse_probe_responses(
    raw: str,
    *,
    env_proto: str = "quad",
    env_name: str = "",
    cell_px: tuple[int, int] | None = None,
    in_tmux: bool = False,
) -> TerminalGraphicsCaps:
    """Parse pipelined Kitty/CSI-16t/XTVERSION/DA1 replies into TerminalGraphicsCaps."""
    cw, ch = cell_px if cell_px else (9, 18)
    cm = _CELL_PX_RE.search(raw)
    if cm:
        qh, qw = int(cm.group(1)), int(cm.group(2))
        if 4 <= qw <= 48 and 8 <= qh <= 96:
            cw, ch = qw, qh

    term_name = env_name
    xm = _XTVERSION_RE.search(raw)
    if xm:
        term_name = xm.group(1).strip()
    xt_low = term_name.lower()

    has_kitty_ok = bool(re.search(r"\x1b_Gi=31;OK\x1b\\", raw))
    has_sixel_da1 = False
    dm = _DA1_RE.search(raw)
    if dm:
        attrs = [tok.strip() for tok in dm.group(1).split(";") if tok.strip()]
        has_sixel_da1 = "4" in attrs

    if has_kitty_ok or "kitty" in xt_low or "ghostty" in xt_low:
        proto = "kitty"
    elif "wezterm" in xt_low:
        proto = "kitty"
    elif any(k in xt_low for k in ("iterm2", "mintty", "tabby", "warp")):
        proto = "iterm2"
    elif has_sixel_da1:
        proto = "sixel"
    elif env_proto in ("kitty", "iterm2", "sixel"):
        # If DA1 actually replied and did NOT advertise sixel (4), don't assume WT supports sixel
        if dm and env_proto == "sixel" and "windows terminal" in xt_low:
            proto = "quad"
        else:
            proto = env_proto
    else:
        proto = "quad"

    return TerminalGraphicsCaps(
        protocol=proto,
        cell_w_px=cw,
        cell_h_px=ch,
        in_tmux=in_tmux,
        terminal_name=term_name,
        auto_detected=proto,
    )


def _probe_tty_raw(timeout: float = 0.16, *, in_tmux: bool = False) -> str:
    """Send pipelined Kitty + CSI 16 t + XTVERSION + DA1 sentinel queries on raw TTY."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return ""
    term = (os.environ.get("TERM") or "").lower()
    if term in ("", "dumb", "linux"):
        return ""
    fd_in = sys.stdin.fileno()
    fd_out = sys.stdout.fileno()
    try:
        old_attrs = termios.tcgetattr(fd_in)
    except Exception:
        return ""

    kitty_q = "\x1b_Gi=31,s=1,v=1,a=q,t=d,f=24;AAAA\x1b\\"
    if in_tmux:
        kitty_q = _tmux_wrap(kitty_q)
    # DA1 (\x1b[c) MUST be last: terminals reply in FIFO order so DA1 terminates the probe cleanly.
    query = (kitty_q + "\x1b[16t\x1b[>q\x1b[c").encode("ascii")

    buf = bytearray()
    try:
        tty.setraw(fd_in)
        os.write(fd_out, query)
        deadline = time.monotonic() + max(0.05, timeout)
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            r, _, _ = select.select([fd_in], [], [], rem)
            if not r:
                break
            try:
                chunk = os.read(fd_in, 4096)
            except OSError:
                break
            if not chunk:
                break
            buf.extend(chunk)
            if _DA1_RE.search(buf.decode("latin-1", "replace")):
                break
    except Exception:
        pass
    finally:
        try:
            termios.tcsetattr(fd_in, termios.TCSADRAIN, old_attrs)
        except Exception:
            pass
    return buf.decode("latin-1", "replace")


def detect_terminal_graphics(*, probe_tty: bool = True, timeout: float = 0.16) -> TerminalGraphicsCaps:
    """Detect the sharpest supported graphics protocol (Kitty > iTerm2 > Sixel > Quad)."""
    in_tmux = bool(os.environ.get("TMUX"))
    cell_px = _ioctl_cell_pixels()
    env_proto, env_name = _env_protocol_hint()
    raw = _probe_tty_raw(timeout=timeout, in_tmux=in_tmux) if probe_tty else ""
    caps = parse_probe_responses(
        raw,
        env_proto=env_proto,
        env_name=env_name,
        cell_px=cell_px,
        in_tmux=in_tmux,
    )
    override = (os.environ.get("AGYD_IMAGE_PROTOCOL") or "").strip().lower()
    if override in ("kitty", "iterm2", "sixel", "quad"):
        return TerminalGraphicsCaps(
            protocol=override,
            cell_w_px=caps.cell_w_px,
            cell_h_px=caps.cell_h_px,
            in_tmux=caps.in_tmux,
            terminal_name=caps.terminal_name,
            auto_detected=caps.auto_detected,
        )
    return caps


def fit_image_cells(
    src_w: int,
    src_h: int,
    *,
    max_cols: int,
    max_rows: int,
    cell_w_px: int = 9,
    cell_h_px: int = 18,
) -> tuple[int, int]:
    """Compute `(cols, rows)` preserving true pixel aspect ratio for the active terminal font."""
    w = max(1, int(src_w))
    h = max(1, int(src_h))
    cw = max(1, int(cell_w_px))
    ch = max(1, int(cell_h_px))
    max_c = max(6, int(max_cols))
    max_r = max(3, int(max_rows))

    # Avoid blowing up tiny icons beyond ~1.25x native pixel size
    nat_cols = max(8, int(round((w / float(cw)) * 1.15)))
    cols = min(max_c, nat_cols)
    aspect_cells = (h / float(w)) * (cw / float(ch))
    rows = max(2, int(round(cols * aspect_cells)))
    if rows > max_r:
        rows = max_r
        cols = max(4, int(round(rows / max(0.05, aspect_cells))))
    return min(cols, max_c), min(rows, max_r)


def _png_dimensions(raw_bytes: bytes) -> tuple[int, int] | None:
    if len(raw_bytes) >= 24 and raw_bytes[:8] == b"\x89PNG\r\n\x1a\n" and raw_bytes[12:16] == b"IHDR":
        w, h = struct.unpack_from(">II", raw_bytes, 16)
        if w > 0 and h > 0:
            return (w, h)
    return None


def encode_rgb24_as_png(rgb: bytes, width: int, height: int) -> bytes:
    """Pure-Python zero-dependency PNG encoder for RGB24 buffers (fallback when Pillow is absent)."""

    def _chunk(ctype: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(ctype + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", crc)

    stride = width * 3
    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)  # filter type 0 (None)
        off = y * stride
        raw_rows.extend(rgb[off : off + stride])

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=6)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def prepare_png_bytes(
    raw_bytes: bytes | None,
    decoded: DecodedImage | None,
    *,
    max_px: int = 1080,
    crop_top_frac: float = 0.0,
    crop_bot_frac: float = 1.0,
) -> tuple[bytes, int, int] | None:
    """Produce a crisp, SSH-friendly PNG `(png_bytes, width, height)` for Kitty / iTerm2 display."""
    is_cropped = crop_top_frac > 0.001 or crop_bot_frac < 0.999

    # Zero-loss pass-through if original bytes are already a compact PNG within target resolution
    if not is_cropped and raw_bytes and len(raw_bytes) <= 450_000:
        dims = _png_dimensions(raw_bytes)
        if dims and max(dims) <= max_px:
            return (raw_bytes, dims[0], dims[1])

    # High-quality Pillow path (Lanczos resize + optional crisp vertical crop)
    if raw_bytes:
        try:
            from PIL import Image  # type: ignore[import-not-found]

            with Image.open(io.BytesIO(raw_bytes)) as im:
                im = im.convert("RGBA")
                if max(im.size) > max_px:
                    im.thumbnail((max_px, max_px), getattr(Image, "Resampling", Image).LANCZOS)
                if is_cropped:
                    w, h = im.size
                    y0 = max(0, min(h - 1, int(round(h * crop_top_frac))))
                    y1 = max(y0 + 1, min(h, int(round(h * crop_bot_frac))))
                    im = im.crop((0, y0, w, y1))
                buf = io.BytesIO()
                im.save(buf, format="PNG", optimize=False, compress_level=6)
                return (buf.getvalue(), im.width, im.height)
        except Exception:
            pass

    # Pure-Python fallback from DecodedImage RGB24
    if decoded is not None:
        w, h = decoded.width, decoded.height
        rgb = decoded.rgb
        if is_cropped:
            y0 = max(0, min(h - 1, int(round(h * crop_top_frac))))
            y1 = max(y0 + 1, min(h, int(round(h * crop_bot_frac))))
            rgb = rgb[y0 * w * 3 : y1 * w * 3]
            h = y1 - y0
        return (encode_rgb24_as_png(rgb, w, h), w, h)
    return None


def encode_kitty_transmit(img_id: int, png_bytes: bytes, *, in_tmux: bool = False) -> str:
    """Transmit PNG image data into terminal memory (`a=t,f=100,q=2`) in 4096-byte chunks."""
    b64 = base64.b64encode(png_bytes).decode("ascii")
    chunks: list[str] = []
    step = 4096
    n = len(b64)
    for off in range(0, max(1, n), step):
        part = b64[off : off + step]
        more = 1 if (off + step) < n else 0
        if off == 0:
            seq = f"\x1b_Ga=t,f=100,i={img_id},q=2,m={more};{part}\x1b\\"
        else:
            seq = f"\x1b_Gm={more};{part}\x1b\\"
        chunks.append(_tmux_wrap(seq) if in_tmux else seq)
    return "".join(chunks)


def encode_kitty_place(
    img_id: int,
    placement_id: int,
    *,
    row: int,
    col: int,
    cols: int,
    rows: int,
    src_x: int = 0,
    src_y: int = 0,
    src_w: int = 0,
    src_h: int = 0,
    in_tmux: bool = False,
) -> str:
    """Place a previously transmitted Kitty image at `(row, col)` without moving cursor (`C=1`)."""
    params = [f"a=p", f"i={img_id}", f"p={placement_id}", f"c={cols}", f"r={rows}", "C=1", "q=2"]
    if src_w > 0 and src_h > 0:
        params.extend([f"x={src_x}", f"y={src_y}", f"w={src_w}", f"h={src_h}"])
    cmd = f"\x1b_G{','.join(params)};\x1b\\"
    if in_tmux:
        cmd = _tmux_wrap(cmd)
    return f"\x1b[{row + 1};{col + 1}H" + cmd


def encode_kitty_clear(*, free_data: bool = False, in_tmux: bool = False) -> str:
    """Delete active Kitty placements (`d=a` keeps uploaded cache; `d=A` frees terminal RAM)."""
    key = "A" if free_data else "a"
    seq = f"\x1b_Ga=d,d={key},q=2\x1b\\"
    return _tmux_wrap(seq) if in_tmux else seq


def encode_iterm2_place(
    png_bytes: bytes,
    *,
    row: int,
    col: int,
    cols: int,
    rows: int,
    preserve_aspect: bool = True,
    in_tmux: bool = False,
) -> str:
    """Emit an iTerm2 OSC 1337 inline image at `(row, col)` sized to `(cols, rows)`."""
    b64 = base64.b64encode(png_bytes).decode("ascii")
    pa = 1 if preserve_aspect else 0
    osc = f"\x1b]1337;File=inline=1;size={len(png_bytes)};width={cols};height={rows};preserveAspectRatio={pa}:{b64}\x07"
    if in_tmux:
        osc = _tmux_wrap(osc)
    return f"\x1b[{row + 1};{col + 1}H" + osc


def encode_erase_rects(
    rects: list[tuple[int, int, int, int]],
    *,
    pad_rows: int = 1,
    pad_cols: int = 1,
    max_h: int = 0,
    max_w: int = 0,
) -> str:
    """Explicitly overwrite `(row, col, cols, rows)` cells (with slight safety margin) so Sixel/iTerm2 never ghost."""
    if not rects:
        return ""
    parts: list[str] = ["\x1b[0m"]
    for row, col, cols, rows in rects:
        if cols <= 0 or rows <= 0 or row < 0 or col < 0:
            continue
        ecols = cols + max(0, pad_cols)
        erows = rows + max(0, pad_rows)
        if max_w > 0:
            ecols = min(ecols, max(0, max_w - col))
        if max_h > 0:
            erows = min(erows, max(0, max_h - row))
        if ecols <= 0 or erows <= 0:
            continue
        blank = " " * ecols
        for dy in range(erows):
            parts.append(f"\x1b[{row + dy + 1};{col + 1}H{blank}")
    return "".join(parts)


_SIXEL_RLE_RE = re.compile(r"(.)\1{3,}")


def _rle_sixel_bytes(masks: bytearray) -> str:
    """Fast C-regex RLE encoder for a single sixel color row (trimming trailing empty `?`)."""
    trimmed = bytes(masks).rstrip(b"?")
    if not trimmed:
        return ""
    return _SIXEL_RLE_RE.sub(lambda m: f"!{len(m.group(0))}{m.group(1)}", trimmed.decode("ascii"))


def _encode_indexed_sixel(
    indices: bytes,
    width: int,
    height: int,
    palette_rgb: list[tuple[int, int, int]],
) -> str:
    """Single-pass O(W*H) VT340 Sixel encoder (30x faster than per-color scanning)."""
    used_colors = sorted(set(indices))
    parts: list[str] = [f'\x1bP0;1q"1;1;{width};{height}']
    for ci in used_colors:
        if ci < len(palette_rgb):
            r, g, b = palette_rgb[ci]
            parts.append(f"#{ci};2;{(r * 100) // 255};{(g * 100) // 255};{(b * 100) // 255}")

    empty_row = b"?" * width
    for y0 in range(0, height, 6):
        band_h = min(6, height - y0)
        band_masks: dict[int, bytearray] = {}
        for dy in range(band_h):
            bit = 1 << dy
            brow = indices[(y0 + dy) * width : (y0 + dy + 1) * width]
            for x, ci in enumerate(brow):
                arr = band_masks.get(ci)
                if arr is None:
                    arr = bytearray(empty_row)
                    band_masks[ci] = arr
                arr[x] += bit

        first_in_band = True
        for ci in sorted(band_masks):
            rle = _rle_sixel_bytes(band_masks[ci])
            if not rle:
                continue
            if not first_in_band:
                parts.append("$")
            parts.append(f"#{ci}{rle}")
            first_in_band = False
        if y0 + 6 < height:
            parts.append("-")

    parts.append("\x1b\\")
    return "".join(parts)


def encode_sixel_place(
    raw_bytes: bytes | None,
    decoded: DecodedImage | None,
    *,
    row: int,
    col: int,
    target_w: int,
    target_h: int,
    crop_top_frac: float = 0.0,
    crop_bot_frac: float = 1.0,
    in_tmux: bool = False,
) -> str:
    """Render an adaptive 256-color Sixel image at `(row, col)` sized cleanly to `(target_w, target_h)` px."""
    tw = max(12, min(1400, int(target_w)))
    # 2px bottom safety inset prevents 1px font-height rounding from spilling into the border row below
    th = max(12, min(1000, max(12, int(target_h) - 2)))
    is_cropped = crop_top_frac > 0.001 or crop_bot_frac < 0.999
    sixel_seq = ""

    # Fast, crisp C-level Pillow path (Lanczos + FASTOCTREE 256-color, no dither noise -> 2x smaller over SSH & sharper text)
    if raw_bytes:
        try:
            from PIL import Image  # type: ignore[import-not-found]

            with Image.open(io.BytesIO(raw_bytes)) as im:
                im = im.convert("RGBA")
                bg = Image.new("RGBA", im.size, (26, 27, 38, 255))
                rgb_im = Image.alpha_composite(bg, im).convert("RGB")
                if is_cropped:
                    w, h = rgb_im.size
                    y0 = max(0, min(h - 1, int(round(h * crop_top_frac))))
                    y1 = max(y0 + 1, min(h, int(round(h * crop_bot_frac))))
                    rgb_im = rgb_im.crop((0, y0, w, y1))
                resample = getattr(Image, "Resampling", Image).LANCZOS
                rgb_im = rgb_im.resize((tw, th), resample)
                q_method = getattr(getattr(Image, "Quantize", Image), "FASTOCTREE", 2)
                dither_none = getattr(getattr(Image, "Dither", Image), "NONE", 0)
                pal_im = rgb_im.quantize(colors=256, method=q_method, dither=dither_none)
                raw_pal = pal_im.getpalette() or []
                palette_rgb = [
                    (raw_pal[i], raw_pal[i + 1], raw_pal[i + 2])
                    for i in range(0, min(len(raw_pal), 256 * 3), 3)
                ]
                sixel_seq = _encode_indexed_sixel(pal_im.tobytes(), pal_im.width, pal_im.height, palette_rgb)
        except Exception:
            sixel_seq = ""

    # Pure-Python fallback from DecodedImage RGB24 using xterm-256 perceptual palette
    if not sixel_seq and decoded is not None:
        sw, sh = decoded.width, decoded.height
        y_start = int(round(sh * crop_top_frac)) if is_cropped else 0
        y_end = max(y_start + 1, int(round(sh * crop_bot_frac))) if is_cropped else sh
        crop_h = max(1, y_end - y_start)
        # Keep pure-Python fallback snappy (<= 320px wide)
        fw = min(tw, 320)
        fh = max(12, min(th, int(round(th * (fw / float(tw))))))
        rgb = decoded.rgb
        idx_buf = bytearray(fw * fh)
        for y in range(fh):
            sy = min(sh - 1, y_start + (y * crop_h) // fh)
            row_off = sy * sw * 3
            dst_off = y * fw
            for x in range(fw):
                sx = min(sw - 1, (x * sw) // fw)
                p = row_off + sx * 3
                idx_buf[dst_off + x] = rgb_to_xterm256(rgb[p], rgb[p + 1], rgb[p + 2])
        # Build standard xterm-256 RGB palette table
        xpal: list[tuple[int, int, int]] = [(0, 0, 0)] * 256
        for ri in range(6):
            for gi in range(6):
                for bi in range(6):
                    xpal[16 + 36 * ri + 6 * gi + bi] = (_CUBE_LEVELS[ri], _CUBE_LEVELS[gi], _CUBE_LEVELS[bi])
        for k in range(24):
            v = 8 + 10 * k
            xpal[232 + k] = (v, v, v)
        sixel_seq = _encode_indexed_sixel(bytes(idx_buf), fw, fh, xpal)

    if not sixel_seq:
        return ""
    if in_tmux:
        sixel_seq = _tmux_wrap(sixel_seq)
    return f"\x1b[{row + 1};{col + 1}H" + sixel_seq
