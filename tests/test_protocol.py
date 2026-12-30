from __future__ import annotations

import json
import struct

import pytest

from godot_livemcp.protocol import (
    GAV1_HEADER_SIZE,
    GAV1_MAGIC,
    Gav1Frame,
    ProtocolError,
    decode_gav1,
    encode_gav1,
    make_jsonrpc_request,
    parse_jsonrpc_message,
)


def _sample_frame(jpeg_bytes: bytes = b"\xff\xd8\xff\xe0testjpeg\xff\xd9") -> Gav1Frame:
    return Gav1Frame(
        frame_id=42,
        timestamp_ms=1767072000123,
        physics_tick=9001,
        width=640,
        height=360,
        meta={
            "view_source": "detached_3d",
            "camera_mode": "orbit_3d",
            "preset": "three_quarter",
            "paused": False,
            "active_actions": ["move_forward", "sprint"],
        },
        jpeg_bytes=jpeg_bytes,
    )


def test_gav1_round_trip() -> None:
    original = _sample_frame()
    encoded = encode_gav1(original)

    assert encoded[:4] == GAV1_MAGIC
    assert GAV1_HEADER_SIZE == 32
    assert len(encoded) > GAV1_HEADER_SIZE + len(original.jpeg_bytes)

    decoded = decode_gav1(encoded)
    assert decoded == original


@pytest.mark.parametrize(
    ("name", "payload"),
    [
        ("empty", b""),
        ("short_header", b"GAV1" + b"\x00" * 10),
        (
            "bad_magic",
            struct.pack("<4sIQQHHI", b"BAD!", 1, 2, 3, 64, 64, 2) + b"{}" + b"\xff\xd8",
        ),
        (
            "meta_len_exceeds_payload",
            struct.pack("<4sIQQHHI", b"GAV1", 1, 2, 3, 64, 64, 50) + b"{}\xff\xd8",
        ),
        (
            "meta_len_unbounded_header_claim",
            struct.pack("<4sIQQHHI", b"GAV1", 1, 2, 3, 64, 64, 0xFFFFFFFF) + b"{}\xff\xd8",
        ),
        (
            "empty_jpeg_payload",
            struct.pack("<4sIQQHHI", b"GAV1", 1, 2, 3, 64, 64, 2) + b"{}",
        ),
        (
            "invalid_utf8_meta",
            struct.pack("<4sIQQHHI", b"GAV1", 1, 2, 3, 64, 64, 2) + b"\xff\xfe" + b"\xff\xd8",
        ),
        (
            "invalid_json_meta",
            struct.pack("<4sIQQHHI", b"GAV1", 1, 2, 3, 64, 64, 3) + b"{x}" + b"\xff\xd8",
        ),
        (
            "non_dict_json_meta",
            struct.pack("<4sIQQHHI", b"GAV1", 1, 2, 3, 64, 64, 5) + b"[1,2]" + b"\xff\xd8",
        ),
    ],
)
def test_gav1_rejects_corrupt_frames(name: str, payload: bytes) -> None:
    with pytest.raises(ProtocolError):
        decode_gav1(payload)


def test_gav1_encode_rejects_empty_jpeg() -> None:
    with pytest.raises(ProtocolError):
        encode_gav1(_sample_frame(jpeg_bytes=b""))


def test_jsonrpc_request_and_parse() -> None:
    req_with_params = make_jsonrpc_request(7, "view.set", {"preset": "front"})
    parsed = parse_jsonrpc_message(req_with_params)
    assert parsed == {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "view.set",
        "params": {"preset": "front"},
    }

    req_no_params = make_jsonrpc_request(8, "telemetry.get", None)
    parsed_no_params = parse_jsonrpc_message(req_no_params)
    assert parsed_no_params == {"jsonrpc": "2.0", "id": 8, "method": "telemetry.get"}
    assert "params" not in parsed_no_params

    response = json.dumps({"jsonrpc": "2.0", "id": 7, "result": {"ok": True}})
    assert parse_jsonrpc_message(response)["result"] == {"ok": True}

    notification = json.dumps(
        {"jsonrpc": "2.0", "method": "event.log", "params": {"message": "ready"}}
    )
    assert parse_jsonrpc_message(notification)["method"] == "event.log"

    for bad_raw in (
        "",
        "not json",
        "[1, 2, 3]",
        json.dumps({"id": 1, "method": "x"}),
        json.dumps({"jsonrpc": "1.0", "id": 1, "method": "x"}),
        json.dumps({"jsonrpc": "2.0", "id": 1}),
    ):
        with pytest.raises(ProtocolError):
            parse_jsonrpc_message(bad_raw)
