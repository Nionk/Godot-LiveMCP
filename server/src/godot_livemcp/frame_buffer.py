from __future__ import annotations

import io
from collections import deque

from PIL import Image, ImageDraw, ImageFont, ImageOps

from godot_livemcp.protocol import Gav1Frame

_SHEET_BG = (18, 20, 26)
_BADGE_BG = (10, 12, 16)
_BADGE_FG = (244, 246, 250)
_TILE_GUTTER = 4
_BADGE_MARGIN = 8
_BADGE_PAD_X = 6
_BADGE_PAD_Y = 3
_BADGE_FONT_SIZE = 14
_DEFAULT_CONTACT_SHEET_FRAMES = 9
_MAX_CONTACT_SHEET_FRAMES = 16


def _load_badge_font(size: int = _BADGE_FONT_SIZE) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def format_tile_label(
    idx: int,
    frame: Gav1Frame,
    t0_ms: int,
    custom_label: str | None = None,
) -> str:
    """Format a contact-sheet tile label that always preserves sim_tick and +dt."""
    meta = frame.meta if isinstance(frame.meta, dict) else {}
    tick = int(meta.get("sim_tick", frame.physics_tick))
    delta_s = (frame.timestamp_ms - t0_ms) / 1000.0
    sign = "+" if delta_s >= 0 else ""
    ts_part = f"t={tick} {sign}{delta_s:.2f}s"
    if custom_label:
        cleaned = custom_label.strip()
        if cleaned:
            if "t=" in cleaned and ("+0." in cleaned or "s" in cleaned.split()[-1]):
                return cleaned
            return f"{cleaned} | {ts_part}"
    return f"#{idx + 1} {ts_part}"


class SequenceFrameCache:
    """Bounded LRU cache of recent sequence/burst full-resolution frames for frame inspection and clip export."""

    def __init__(
        self,
        max_sequences: int = 8,
        max_bytes: int = 16 * 1024 * 1024,
    ) -> None:
        self.max_sequences = max(1, int(max_sequences))
        self.max_bytes = max(1, int(max_bytes))
        self._entries: deque[tuple[str, list[Gav1Frame], list[str], int]] = deque()
        self._total_bytes = 0

    def store(
        self,
        frames: list[Gav1Frame],
        labels: list[str] | None = None,
        source: str = "sequence",
    ) -> None:
        if not frames:
            return
        copied_frames = list(frames)
        copied_labels = list(labels) if labels is not None else [""] * len(copied_frames)
        entry_bytes = sum(len(f.jpeg_bytes) for f in copied_frames)
        self._entries.append((source, copied_frames, copied_labels, entry_bytes))
        self._total_bytes += entry_bytes
        while len(self._entries) > 1 and (
            len(self._entries) > self.max_sequences or self._total_bytes > self.max_bytes
        ):
            _, _, _, evicted_bytes = self._entries.popleft()
            self._total_bytes -= evicted_bytes

    def latest(self) -> tuple[str, list[Gav1Frame], list[str]] | None:
        if not self._entries:
            return None
        source, frames, labels, _ = self._entries[-1]
        return source, frames, labels

    def get_frame(self, index: int) -> tuple[Gav1Frame, str, int, str] | None:
        latest_entry = self.latest()
        if latest_entry is None:
            return None
        source, frames, labels = latest_entry
        if index < 0 or index >= len(frames):
            return None
        label = labels[index] if index < len(labels) else ""
        return frames[index], label, len(frames), source


class FrameRingBuffer:
    """Bounded in-memory ring buffer enforcing both frame-count and byte caps."""

    def __init__(
        self,
        max_frames: int = 120,
        max_bytes: int = 16 * 1024 * 1024,
    ) -> None:
        if max_frames < 1:
            raise ValueError("max_frames must be >= 1")
        if max_bytes < 1:
            raise ValueError("max_bytes must be >= 1")
        self.max_frames = max_frames
        self.max_bytes = max_bytes
        self._frames: deque[Gav1Frame] = deque()
        self._total_bytes = 0

    @property
    def total_bytes(self) -> int:
        return self._total_bytes

    def __len__(self) -> int:
        return len(self._frames)

    def push(self, frame: Gav1Frame) -> None:
        frame_size = len(frame.jpeg_bytes)
        self._frames.append(frame)
        self._total_bytes += frame_size

        while self._frames and (
            len(self._frames) > self.max_frames
            or self._total_bytes > self.max_bytes
        ):
            evicted = self._frames.popleft()
            self._total_bytes -= len(evicted.jpeg_bytes)

    def latest(self) -> Gav1Frame | None:
        if not self._frames:
            return None
        return self._frames[-1]

    def recent(self, count: int) -> list[Gav1Frame]:
        if count <= 0 or not self._frames:
            return []
        if count >= len(self._frames):
            return list(self._frames)
        return list(self._frames)[-count:]


def _decode_rgb(jpeg_bytes: bytes) -> Image.Image:
    with Image.open(io.BytesIO(jpeg_bytes)) as img:
        return img.convert("RGB")


def _fit_tile(img: Image.Image, target_size: tuple[int, int]) -> Image.Image:
    if img.size == target_size:
        return img
    return ImageOps.pad(
        img,
        target_size,
        method=Image.Resampling.BILINEAR,
        color=_SHEET_BG,
    )


def _grid_dimensions(count: int) -> tuple[int, int]:
    if count <= 1:
        return 1, 1
    if count == 2:
        return 2, 1
    if count <= 4:
        return 2, 2
    if count <= 6:
        return 3, 2
    if count <= 9:
        return 3, 3
    if count <= 12:
        return 4, 3
    return 4, 4


def stitch_contact_sheet(
    frames: list[Gav1Frame],
    labels: list[str] | None = None,
    *,
    max_frames: int = _DEFAULT_CONTACT_SHEET_FRAMES,
    max_sheet_width: int | None = None,
) -> bytes:
    """Stitch 1..16 frames into a labeled JPEG contact sheet."""
    if not frames:
        raise ValueError("At least one frame is required to stitch a contact sheet")

    clamped_max = max(1, min(_MAX_CONTACT_SHEET_FRAMES, int(max_frames)))
    selected = list(frames)[:clamped_max]
    selected_labels = labels[: len(selected)] if labels is not None else None

    decoded = [_decode_rgb(frame.jpeg_bytes) for frame in selected]
    tile_w, tile_h = decoded[0].size
    cols, rows = _grid_dimensions(len(decoded))

    if max_sheet_width is not None and max_sheet_width > 0:
        avail_w = max(120 * cols, int(max_sheet_width) - (cols + 1) * _TILE_GUTTER)
        max_tile_w = avail_w // cols
        if tile_w > max_tile_w and tile_w > 0:
            scale = max_tile_w / float(tile_w)
            tile_w = max(120, int(round(tile_w * scale)))
            tile_h = max(68, int(round(tile_h * scale)))

    sheet_w = cols * tile_w + (cols + 1) * _TILE_GUTTER
    sheet_h = rows * tile_h + (rows + 1) * _TILE_GUTTER
    canvas = Image.new("RGB", (sheet_w, sheet_h), _SHEET_BG)
    draw = ImageDraw.Draw(canvas)
    font = _load_badge_font(_BADGE_FONT_SIZE)
    t0_ms = selected[0].timestamp_ms

    for idx, (frame, img) in enumerate(zip(selected, decoded)):
        tile = _fit_tile(img, (tile_w, tile_h))
        col = idx % cols
        row = idx // cols
        x = _TILE_GUTTER + col * (tile_w + _TILE_GUTTER)
        y = _TILE_GUTTER + row * (tile_h + _TILE_GUTTER)
        canvas.paste(tile, (x, y))

        raw_custom = (
            selected_labels[idx]
            if selected_labels is not None and idx < len(selected_labels)
            else None
        )
        label = format_tile_label(idx, frame, t0_ms, raw_custom)

        bbox = draw.textbbox((0, 0), label, font=font)
        text_w = bbox[2] - bbox[0]
        text_h = bbox[3] - bbox[1]
        bx0 = x + _BADGE_MARGIN
        by0 = y + _BADGE_MARGIN
        bx1 = bx0 + text_w + _BADGE_PAD_X * 2
        by1 = by0 + text_h + _BADGE_PAD_Y * 2
        draw.rectangle((bx0, by0, bx1, by1), fill=_BADGE_BG)
        draw.text(
            (bx0 + _BADGE_PAD_X, by0 + _BADGE_PAD_Y - bbox[1]),
            label,
            fill=_BADGE_FG,
            font=font,
        )

    out = io.BytesIO()
    canvas.save(out, format="JPEG", quality=85)
    return out.getvalue()


def export_clip(
    frames: list[Gav1Frame],
    fmt: str = "webp",
    fps: int = 10,
) -> tuple[bytes, str]:
    """Export frames as an animated WebP or GIF using Pillow without ffmpeg."""
    if not frames:
        raise ValueError("At least one frame is required to export a clip")
    if fps < 1:
        raise ValueError("fps must be >= 1")

    normalized_fmt = fmt.lower().strip()
    if normalized_fmt not in ("webp", "gif"):
        raise ValueError(f"Unsupported clip format: {fmt!r} (expected 'webp' or 'gif')")

    decoded = [_decode_rgb(frame.jpeg_bytes) for frame in frames]
    target_size = decoded[0].size
    images = [_fit_tile(img, target_size) for img in decoded]
    duration_ms = max(1, round(1000 / fps))

    out = io.BytesIO()
    if normalized_fmt == "webp":
        images[0].save(
            out,
            format="WEBP",
            save_all=True,
            append_images=images[1:],
            duration=duration_ms,
            loop=0,
            quality=80,
        )
        return out.getvalue(), "image/webp"

    paletted = [
        img.convert("P", palette=Image.Palette.ADAPTIVE, colors=256)
        for img in images
    ]
    paletted[0].save(
        out,
        format="GIF",
        save_all=True,
        append_images=paletted[1:],
        duration=duration_ms,
        loop=0,
        optimize=False,
    )
    return out.getvalue(), "image/gif"
