"""Silex-inspired 2x2 Quadrant (`quad`) inline image renderer for agyd terminal TUI.

Works universally across SSH, tmux, Windows Terminal, iTerm2, Ghostty, WezTerm, and macOS Terminal
using pure UTF-8 quadrant block glyphs (▘ ▝ ▀ ▖ ▌ ▞ ▛) + xterm-256 perceptual RGB quantization.
Decodes PNG/JPEG/WebP/GIF/BMP via Pillow (if present), macOS `sips`, or `ffmpeg` — zero hard deps.
"""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
import tempfile
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

# 8 unique 2-partitions of a 2x2 quadrant cell (bits: 0=TL, 1=TR, 2=BL, 3=BR)
_QUAD_GLYPHS = (" ", "▘", "▝", "▀", "▖", "▌", "▞", "▛")

# Standard xterm-256 6x6x6 cube channel levels
_CUBE_LEVELS = (0, 95, 135, 175, 215, 255)


@dataclass(frozen=True)
class DecodedImage:
    width: int
    height: int
    rgb: bytes  # row-major RGB24 (width * height * 3 bytes)
    src_width: int = 0
    src_height: int = 0


@dataclass(frozen=True)
class RenderedImageGrid:
    src_width: int
    src_height: int
    cols: int
    rows: int
    # Each visual row is a list of merged pixel spans: ("px:<fg256>:<bg256>", text)
    span_rows: list[list[tuple[str, str]]]


def _perceptual_dist2(r1: int, g1: int, b1: int, r2: int, g2: int, b2: int) -> int:
    """BT.601 integer perceptual squared RGB distance (3R + 6G + 1B, from Silex cli_mosaic.cpp)."""
    dr = r1 - r2
    dg = g1 - g2
    db = b1 - b2
    return 3 * dr * dr + 6 * dg * dg + db * db


def rgb_to_xterm256(r: int, g: int, b: int) -> int:
    """Map an 8-bit RGB triple to the perceptually closest xterm-256 color index (16..255)."""
    # Nearest 6x6x6 cube point
    ri = 0 if r < 48 else (1 if r < 115 else min(5, (r - 35) // 40))
    gi = 0 if g < 48 else (1 if g < 115 else min(5, (g - 35) // 40))
    bi = 0 if b < 48 else (1 if b < 115 else min(5, (b - 35) // 40))
    cr, cg, cb = _CUBE_LEVELS[ri], _CUBE_LEVELS[gi], _CUBE_LEVELS[bi]
    cube_idx = 16 + 36 * ri + 6 * gi + bi
    cube_err = _perceptual_dist2(r, g, b, cr, cg, cb)

    # Nearest 24-step grayscale ramp (232..255: gray = 8 + 10*k)
    lum = (3 * r + 6 * g + b) // 10
    gk = max(0, min(23, (lum - 8 + 5) // 10))
    gv = 8 + 10 * gk
    gray_idx = 232 + gk
    gray_err = _perceptual_dist2(r, g, b, gv, gv, gv)

    return gray_idx if gray_err < cube_err else cube_idx


def _solve_quadrant_cell(
    p0: tuple[int, int, int],
    p1: tuple[int, int, int],
    p2: tuple[int, int, int],
    p3: tuple[int, int, int],
) -> tuple[str, int, int]:
    """Find the globally optimal 2-color quadrant glyph `(char, fg256, bg256)` for 4 RGB samples."""
    pts = (p0, p1, p2, p3)
    best_err = 1 << 60
    best_mask = 0
    best_fg = p0
    best_bg = p0

    for mask in range(8):
        fg_r = fg_g = fg_b = fg_n = 0
        bg_r = bg_g = bg_b = bg_n = 0
        for bit in range(4):
            pr, pg, pb = pts[bit]
            if mask & (1 << bit):
                fg_r += pr
                fg_g += pg
                fg_b += pb
                fg_n += 1
            else:
                bg_r += pr
                bg_g += pg
                bg_b += pb
                bg_n += 1
        bg = (bg_r // bg_n, bg_g // bg_n, bg_b // bg_n) if bg_n else (0, 0, 0)
        fg = (fg_r // fg_n, fg_g // fg_n, fg_b // fg_n) if fg_n else bg

        err = 0
        for bit in range(4):
            pr, pg, pb = pts[bit]
            tr, tg, tb = fg if (mask & (1 << bit)) else bg
            err += _perceptual_dist2(pr, pg, pb, tr, tg, tb)

        if mask == 0 and err <= 80:
            best_mask = 0
            best_fg = bg
            best_bg = bg
            break
        if err < best_err:
            best_err = err
            best_mask = mask
            best_fg = fg
            best_bg = bg

    return _QUAD_GLYPHS[best_mask], rgb_to_xterm256(*best_fg), rgb_to_xterm256(*best_bg)


def _decode_bmp_rgb24(data: bytes) -> DecodedImage | None:
    """Minimal zero-dependency parser for uncompressed 24-bit or 32-bit BMP (used by macOS sips)."""
    if len(data) < 54 or data[:2] != b"BM":
        return None
    pixel_offset = struct.unpack_from("<I", data, 10)[0]
    width, raw_h = struct.unpack_from("<ii", data, 18)
    bpp = struct.unpack_from("<H", data, 28)[0]
    compression = struct.unpack_from("<I", data, 30)[0]
    if width <= 0 or raw_h == 0 or compression not in (0, 3) or bpp not in (24, 32):
        return None
    height = abs(raw_h)
    top_down = raw_h < 0
    bytes_per_px = bpp // 8
    row_stride = ((width * bytes_per_px + 3) // 4) * 4
    if pixel_offset + row_stride * height > len(data):
        return None

    out = bytearray(width * height * 3)
    dst_i = 0
    for y in range(height):
        src_y = y if top_down else (height - 1 - y)
        row_off = pixel_offset + src_y * row_stride
        for x in range(width):
            px_off = row_off + x * bytes_per_px
            b = data[px_off]
            g = data[px_off + 1]
            r = data[px_off + 2]
            if bytes_per_px == 4:
                a = data[px_off + 3]
                if a < 255:
                    # Composite alpha over TokyoNight dark canvas (#1a1b26)
                    inv = 255 - a
                    r = (r * a + 26 * inv) // 255
                    g = (g * a + 27 * inv) // 255
                    b = (b * a + 38 * inv) // 255
            out[dst_i] = r
            out[dst_i + 1] = g
            out[dst_i + 2] = b
            dst_i += 3
    return DecodedImage(width=width, height=height, rgb=bytes(out))


def _decode_with_pillow(raw_bytes: bytes, max_px: int) -> DecodedImage | None:
    try:
        import io
        from PIL import Image  # type: ignore[import-not-found]
    except Exception:
        return None
    try:
        with Image.open(io.BytesIO(raw_bytes)) as im:
            src_w, src_h = im.size
            if src_w <= 0 or src_h <= 0:
                return None
            im = im.convert("RGBA")
            if max(src_w, src_h) > max_px:
                im.thumbnail((max_px, max_px), getattr(Image, "Resampling", Image).LANCZOS)
            bg = Image.new("RGBA", im.size, (26, 27, 38, 255))
            comp = Image.alpha_composite(bg, im).convert("RGB")
            return DecodedImage(
                width=comp.width,
                height=comp.height,
                rgb=comp.tobytes(),
                src_width=src_w,
                src_height=src_h,
            )
    except Exception:
        return None


def _decode_with_sips(raw_bytes: bytes, max_px: int, suffix: str = ".png") -> DecodedImage | None:
    sips = shutil.which("sips")
    if not sips:
        return None
    tmp_in = tmp_out = ""
    try:
        with tempfile.NamedTemporaryFile(prefix="agyd_img_", suffix=suffix or ".png", delete=False) as fin:
            fin.write(raw_bytes)
            tmp_in = fin.name
        tmp_out = tmp_in + ".bmp"
        proc = subprocess.run(
            [sips, "-s", "format", "bmp", "-Z", str(max_px), tmp_in, "--out", tmp_out],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=4.0,
            check=False,
        )
        if proc.returncode != 0 or not os.path.isfile(tmp_out):
            return None
        return _decode_bmp_rgb24(Path(tmp_out).read_bytes())
    except Exception:
        return None
    finally:
        for p in (tmp_in, tmp_out):
            if p:
                try:
                    os.unlink(p)
                except OSError:
                    pass


def _decode_with_ffmpeg(raw_bytes: bytes, max_px: int) -> DecodedImage | None:
    ff = shutil.which("ffmpeg")
    if not ff:
        return None
    try:
        # Decode into a single BMP frame on stdout so we get exact dimensions + RGB pixels cleanly
        proc = subprocess.run(
            [
                ff,
                "-v", "error",
                "-i", "pipe:0",
                "-frames:v", "1",
                "-vf", f"scale='min({max_px},iw)':'min({max_px},ih)':force_original_aspect_ratio=decrease",
                "-f", "image2pipe",
                "-vcodec", "bmp",
                "pipe:1",
            ],
            input=raw_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=4.0,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            return _decode_bmp_rgb24(proc.stdout)
    except Exception:
        pass
    return None


def decode_image_bytes(raw_bytes: bytes, *, max_px: int = 240, suffix: str = ".png") -> DecodedImage | None:
    """Decode PNG/JPEG/WebP/GIF/BMP into a compact RGB24 buffer using available local decoders."""
    if not raw_bytes or len(raw_bytes) > 25 * 1024 * 1024:
        return None
    if raw_bytes[:2] == b"BM":
        bmp = _decode_bmp_rgb24(raw_bytes)
        if bmp is not None:
            return bmp
    img = _decode_with_pillow(raw_bytes, max_px)
    if img is not None:
        return img
    img = _decode_with_sips(raw_bytes, max_px, suffix=suffix)
    if img is not None:
        return img
    return _decode_with_ffmpeg(raw_bytes, max_px)


def render_quadrant_grid(
    img: DecodedImage,
    *,
    max_cols: int = 56,
    max_rows: int = 16,
    src_width: int = 0,
    src_height: int = 0,
) -> RenderedImageGrid:
    """Downsample RGB24 image into a 2x2 Quadrant (`quad`) grid preserving visual aspect ratio."""
    w = max(1, img.width)
    h = max(1, img.height)
    max_c = max(8, min(120, max_cols))
    max_r = max(4, min(48, max_rows))

    # Terminal cells are ~1:2 (width:height), so height_in_cells = cols * (h/w) * 0.5
    aspect_cells = (h / float(w)) * 0.5
    cols = max_c
    rows = max(2, int(round(cols * aspect_cells)))
    if rows > max_r:
        rows = max_r
        cols = max(4, int(round(rows / max(0.05, aspect_cells))))
    cols = min(cols, max_c)
    rows = min(rows, max_r)

    grid_w = cols * 2
    grid_h = rows * 2
    rgb = img.rgb

    def _sample(gx: int, gy: int) -> tuple[int, int, int]:
        x0 = min(w - 1, (gx * w) // grid_w)
        x1 = max(x0 + 1, min(w, ((gx + 1) * w + grid_w - 1) // grid_w))
        y0 = min(h - 1, (gy * h) // grid_h)
        y1 = max(y0 + 1, min(h, ((gy + 1) * h + grid_h - 1) // grid_h))
        sx_step = max(1, (x1 - x0) // 3)
        sy_step = max(1, (y1 - y0) // 3)
        rs = gs = bs = cnt = 0
        for sy in range(y0, y1, sy_step):
            row_base = sy * w * 3
            for sx in range(x0, x1, sx_step):
                off = row_base + sx * 3
                rs += rgb[off]
                gs += rgb[off + 1]
                bs += rgb[off + 2]
                cnt += 1
        if cnt <= 0:
            return (26, 27, 38)
        return (rs // cnt, gs // cnt, bs // cnt)

    span_rows: list[list[tuple[str, str]]] = []
    for cy in range(rows):
        gy = cy * 2
        row_spans: list[tuple[str, str]] = []
        for cx in range(cols):
            gx = cx * 2
            ch, fg256, bg256 = _solve_quadrant_cell(
                _sample(gx, gy),
                _sample(gx + 1, gy),
                _sample(gx, gy + 1),
                _sample(gx + 1, gy + 1),
            )
            style_key = f"px:{fg256}:{bg256}"
            if row_spans and row_spans[-1][0] == style_key:
                row_spans[-1] = (style_key, row_spans[-1][1] + ch)
            else:
                row_spans.append((style_key, ch))
        span_rows.append(row_spans)

    return RenderedImageGrid(
        src_width=src_width or img.src_width or img.width,
        src_height=src_height or img.src_height or img.height,
        cols=cols,
        rows=rows,
        span_rows=span_rows,
    )


def resolve_local_image_path(target: str, base_dirs: list[Path] | None = None) -> Path | None:
    """Resolve `file://`, absolute, or workspace-relative image paths safely."""
    raw = (target or "").strip()
    if not raw or raw.startswith(("http://", "https://", "/api/")):
        return None
    if raw.startswith("file://"):
        parsed = urllib.parse.urlparse(raw)
        raw = urllib.parse.unquote(parsed.path)
    else:
        raw = urllib.parse.unquote(raw.split("#", 1)[0].split("?", 1)[0])
    p = Path(raw).expanduser()
    if p.is_absolute():
        return p if p.is_file() else None
    for bd in base_dirs or []:
        cand = (bd / p).resolve()
        if cand.is_file():
            return cand
    return None


class ImagePreviewCache:
    """Thread-safe bounded cache of high-res raw images, decoded RGB buffers & rendered grids."""

    def __init__(self, max_decoded: int = 24, max_grids: int = 48, max_native: int = 48) -> None:
        self._max_decoded = max_decoded
        self._max_grids = max_grids
        self._max_native = max_native
        self._decoded: dict[str, DecodedImage | None] = {}
        self._raw_bytes: dict[str, bytes] = {}
        self._kitty_ids: dict[str, int] = {}
        self._next_kitty_id: int = 100
        self._grids: dict[tuple[str, int, int], RenderedImageGrid] = {}
        self._native: dict[tuple[Any, ...], Any] = {}
        self._pending: set[str] = set()

    def is_loaded(self, target: str) -> bool:
        return target in self._decoded

    def is_pending(self, target: str) -> bool:
        return target in self._pending

    def mark_pending(self, target: str) -> bool:
        if target in self._decoded or target in self._pending:
            return False
        self._pending.add(target)
        return True

    def get_decoded(self, target: str) -> DecodedImage | None:
        return self._decoded.get(target)

    def get_raw_bytes(self, target: str) -> bytes | None:
        return self._raw_bytes.get(target)

    def get_source_dims(self, target: str) -> tuple[int, int] | None:
        img = self._decoded.get(target)
        if img is None:
            return None
        return (img.src_width or img.width, img.src_height or img.height)

    def get_kitty_id(self, target: str) -> int:
        kid = self._kitty_ids.get(target)
        if kid is None:
            kid = self._next_kitty_id
            self._next_kitty_id = 100 if self._next_kitty_id >= 60000 else (self._next_kitty_id + 1)
            self._kitty_ids[target] = kid
        return kid

    def get_native_cached(self, key: tuple[Any, ...]) -> Any:
        return self._native.get(key)

    def put_native_cached(self, key: tuple[Any, ...], value: Any) -> None:
        if len(self._native) >= self._max_native and key not in self._native:
            self._native.pop(next(iter(self._native)), None)
        self._native[key] = value

    def store_decoded(self, target: str, img: DecodedImage | None, *, raw_bytes: bytes | None = None) -> None:
        self._pending.discard(target)
        if len(self._decoded) >= self._max_decoded and target not in self._decoded:
            oldest = next(iter(self._decoded))
            self._decoded.pop(oldest, None)
            self._raw_bytes.pop(oldest, None)
            self._kitty_ids.pop(oldest, None)
            for gk in [k for k in self._grids if k[0] == oldest]:
                self._grids.pop(gk, None)
            for nk in [k for k in self._native if k and k[0] == oldest]:
                self._native.pop(nk, None)
        self._decoded[target] = img
        if raw_bytes is not None and len(raw_bytes) <= 12 * 1024 * 1024:
            self._raw_bytes[target] = raw_bytes
        elif img is None:
            self._raw_bytes.pop(target, None)

    def get_grid(self, target: str, max_cols: int, max_rows: int) -> RenderedImageGrid | None:
        img = self._decoded.get(target)
        if img is None:
            return None
        # Quantize max_cols slightly to avoid re-rendering on 1-column resizes
        q_cols = max(8, (max_cols // 2) * 2)
        key = (target, q_cols, max_rows)
        cached = self._grids.get(key)
        if cached is not None:
            return cached
        grid = render_quadrant_grid(img, max_cols=q_cols, max_rows=max_rows)
        if len(self._grids) >= self._max_grids:
            self._grids.pop(next(iter(self._grids)), None)
        self._grids[key] = grid
        return grid

    def load_sync(
        self,
        target: str,
        *,
        base_dirs: list[Path] | None = None,
        fetch_remote: Callable[[str], bytes | None] | None = None,
        max_px: int = 240,
    ) -> DecodedImage | None:
        """Load & decode an image from local disk or Hub API, caching high-res bytes + RGB buffer."""
        raw: bytes | None = None
        suffix = Path(target.split("?", 1)[0]).suffix.lower() or ".png"
        local = resolve_local_image_path(target, base_dirs)
        if local is not None:
            try:
                raw = local.read_bytes()
                suffix = local.suffix.lower() or suffix
            except Exception:
                raw = None
        elif target.startswith("/api/") and fetch_remote is not None:
            try:
                raw = fetch_remote(target)
            except Exception:
                raw = None
        decoded = decode_image_bytes(raw, max_px=max_px, suffix=suffix) if raw else None
        self.store_decoded(target, decoded, raw_bytes=raw if decoded is not None else None)
        return decoded
