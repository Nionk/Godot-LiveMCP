from __future__ import annotations

import io

import pytest
from PIL import Image

from godot_livemcp.frame_buffer import (
    FrameRingBuffer,
    export_clip,
    stitch_contact_sheet,
)
from godot_livemcp.protocol import Gav1Frame


def _make_jpeg(
    color: tuple[int, int, int], size: tuple[int, int] = (120, 80)
) -> bytes:
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _make_frame(
    frame_id: int,
    color: tuple[int, int, int],
    *,
    timestamp_ms: int | None = None,
    physics_tick: int | None = None,
    size: tuple[int, int] = (120, 80),
) -> Gav1Frame:
    jpeg = _make_jpeg(color, size=size)
    return Gav1Frame(
        frame_id=frame_id,
        timestamp_ms=1000 + frame_id * 150 if timestamp_ms is None else timestamp_ms,
        physics_tick=100 + frame_id * 10 if physics_tick is None else physics_tick,
        width=size[0],
        height=size[1],
        meta={"view_source": "main"},
        jpeg_bytes=jpeg,
    )


def test_ring_buffer_evicts_by_count_and_bytes() -> None:
    buf = FrameRingBuffer(max_frames=3, max_bytes=1000)
    assert buf.latest() is None
    assert buf.recent(5) == []
    assert buf.total_bytes == 0

    for i in range(5):
        buf.push(
            Gav1Frame(
                frame_id=i,
                timestamp_ms=i * 100,
                physics_tick=i,
                width=10,
                height=10,
                meta={},
                jpeg_bytes=b"x" * 100,
            )
        )

    assert len(buf) == 3
    assert [f.frame_id for f in buf.recent(10)] == [2, 3, 4]
    assert [f.frame_id for f in buf.recent(2)] == [3, 4]
    assert buf.recent(0) == []
    assert buf.latest() is not None
    assert buf.latest().frame_id == 4
    assert buf.total_bytes == 300

    byte_buf = FrameRingBuffer(max_frames=10, max_bytes=450)
    for i in range(4):
        byte_buf.push(
            Gav1Frame(
                frame_id=i,
                timestamp_ms=i * 100,
                physics_tick=i,
                width=10,
                height=10,
                meta={},
                jpeg_bytes=b"y" * 200,
            )
        )
    assert [f.frame_id for f in byte_buf.recent(10)] == [2, 3]
    assert byte_buf.total_bytes == 400

    # A single frame larger than max_bytes must not breach total_bytes cap.
    byte_buf.push(
        Gav1Frame(
            frame_id=99,
            timestamp_ms=999,
            physics_tick=99,
            width=10,
            height=10,
            meta={},
            jpeg_bytes=b"z" * 600,
        )
    )
    assert byte_buf.total_bytes == 0
    assert byte_buf.latest() is None


def test_stitch_contact_sheet_2x2_and_3x3_produces_jpeg() -> None:
    colors = [
        (220, 40, 40),
        (40, 200, 40),
        (40, 80, 220),
        (220, 200, 40),
        (200, 60, 200),
        (40, 200, 200),
        (230, 120, 40),
        (140, 140, 140),
        (80, 40, 160),
        (250, 250, 250),
    ]
    frames = [_make_frame(i, colors[i], size=(120, 80)) for i in range(10)]

    sheet_4 = stitch_contact_sheet(frames[:4])
    img_4 = Image.open(io.BytesIO(sheet_4))
    assert img_4.format == "JPEG"
    assert img_4.size[0] >= 240
    assert img_4.size[1] >= 160
    # Top-left corner carries a high-contrast dark label badge over the red tile.
    badge_pixel = img_4.getpixel((12, 12))
    assert sum(badge_pixel) < 200

    sheet_9 = stitch_contact_sheet(frames[:9])
    img_9 = Image.open(io.BytesIO(sheet_9))
    assert img_9.format == "JPEG"
    assert img_9.size[0] >= 360
    assert img_9.size[1] >= 240

    # Extra frames beyond 9 are clamped to a 3x3 sheet.
    sheet_10 = stitch_contact_sheet(frames, labels=[f"L{i}" for i in range(10)])
    img_10 = Image.open(io.BytesIO(sheet_10))
    assert img_10.format == "JPEG"
    assert img_10.size == img_9.size

    with pytest.raises(ValueError):
        stitch_contact_sheet([])


def test_export_clip_animated_webp_and_gif_without_ffmpeg() -> None:
    frames = [
        _make_frame(0, (220, 40, 40), size=(96, 64)),
        _make_frame(1, (40, 220, 40), size=(96, 64)),
        _make_frame(2, (40, 40, 220), size=(96, 64)),
    ]

    webp_bytes, webp_mime = export_clip(frames, fmt="webp", fps=10)
    assert webp_mime == "image/webp"
    webp_img = Image.open(io.BytesIO(webp_bytes))
    assert webp_img.format == "WEBP"
    assert getattr(webp_img, "is_animated", False) is True
    assert webp_img.n_frames == 3

    gif_bytes, gif_mime = export_clip(frames, fmt="gif", fps=5)
    assert gif_mime == "image/gif"
    gif_img = Image.open(io.BytesIO(gif_bytes))
    assert gif_img.format == "GIF"
    assert getattr(gif_img, "is_animated", False) is True
    assert gif_img.n_frames == 3

    with pytest.raises(ValueError):
        export_clip([], fmt="webp", fps=10)

    with pytest.raises(ValueError):
        export_clip(frames, fmt="mp4", fps=10)

    with pytest.raises(ValueError):
        export_clip(frames, fmt="webp", fps=0)
