from __future__ import annotations

import json
import struct
from dataclasses import dataclass
from typing import Any

GAV1_MAGIC = b"GAV1"
GAV1_HEADER_STRUCT = struct.Struct("<4sIQQHHI")
GAV1_HEADER_SIZE = GAV1_HEADER_STRUCT.size
GAV2_MAGIC = b"GAV2"
GAV2_HEADER_STRUCT = struct.Struct("<4sIIQQHHI")
GAV2_HEADER_SIZE = GAV2_HEADER_STRUCT.size
MAX_META_BYTES = 1 * 1024 * 1024
MAX_FRAME_BYTES = 16 * 1024 * 1024

_UINT16_MAX = 0xFFFF
_UINT32_MAX = 0xFFFFFFFF
_UINT64_MAX = 0xFFFFFFFFFFFFFFFF


class ProtocolError(Exception):
    """Raised when a GAV1 binary frame or JSON-RPC 2.0 message is invalid."""


@dataclass(slots=True)
class Gav1Frame:
    """Decoded GAV1 binary frame carrying JPEG bytes and synchronized metadata."""

    frame_id: int
    timestamp_ms: int
    physics_tick: int
    width: int
    height: int
    meta: dict[str, Any]
    jpeg_bytes: bytes


@dataclass(slots=True)
class Gav2Frame:
    """Decoded GAV2 binary RPC frame bound to (req_id, slot_index)."""

    req_id: int
    slot_index: int
    timestamp_ms: int
    physics_tick: int
    width: int
    height: int
    meta: dict[str, Any]
    jpeg_bytes: bytes


def _require_uint(value: int, maximum: int, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProtocolError(f"GAV1 field '{field_name}' must be an integer")
    if value < 0 or value > maximum:
        raise ProtocolError(
            f"GAV1 field '{field_name}' out of range: {value} (max {maximum})"
        )
    return value


def encode_gav1(frame: Gav1Frame) -> bytes:
    """Encode a Gav1Frame into little-endian GAV1 binary wire format."""
    if not isinstance(frame.meta, dict):
        raise ProtocolError("GAV1 frame metadata must be a JSON object")
    if not isinstance(frame.jpeg_bytes, (bytes, bytearray, memoryview)):
        raise ProtocolError("GAV1 JPEG payload must be bytes-like")
    jpeg_bytes = bytes(frame.jpeg_bytes)
    if not jpeg_bytes:
        raise ProtocolError("GAV1 JPEG payload must not be empty")

    frame_id = _require_uint(frame.frame_id, _UINT32_MAX, "frame_id")
    timestamp_ms = _require_uint(frame.timestamp_ms, _UINT64_MAX, "timestamp_ms")
    physics_tick = _require_uint(frame.physics_tick, _UINT64_MAX, "physics_tick")
    width = _require_uint(frame.width, _UINT16_MAX, "width")
    height = _require_uint(frame.height, _UINT16_MAX, "height")

    try:
        meta_bytes = json.dumps(
            frame.meta, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ProtocolError(f"GAV1 metadata is not JSON-serializable: {exc}") from exc

    meta_len = len(meta_bytes)
    if meta_len > MAX_META_BYTES:
        raise ProtocolError(
            f"GAV1 metadata exceeds maximum size ({meta_len} > {MAX_META_BYTES})"
        )

    total_len = GAV1_HEADER_SIZE + meta_len + len(jpeg_bytes)
    if total_len > MAX_FRAME_BYTES:
        raise ProtocolError(
            f"GAV1 frame exceeds maximum size ({total_len} > {MAX_FRAME_BYTES})"
        )

    header = GAV1_HEADER_STRUCT.pack(
        GAV1_MAGIC,
        frame_id,
        timestamp_ms,
        physics_tick,
        width,
        height,
        meta_len,
    )
    return header + meta_bytes + jpeg_bytes


def decode_gav1(payload: bytes) -> Gav1Frame:
    """Decode and strictly validate a little-endian GAV1 binary frame."""
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise ProtocolError("GAV1 payload must be bytes-like")

    view = memoryview(payload)
    payload_len = len(view)
    if payload_len < GAV1_HEADER_SIZE:
        raise ProtocolError(
            f"GAV1 payload too short: {payload_len} bytes (expected >= {GAV1_HEADER_SIZE})"
        )
    if payload_len > MAX_FRAME_BYTES:
        raise ProtocolError(
            f"GAV1 payload exceeds maximum size: {payload_len} bytes (max {MAX_FRAME_BYTES})"
        )

    magic, frame_id, timestamp_ms, physics_tick, width, height, meta_len = (
        GAV1_HEADER_STRUCT.unpack_from(view, 0)
    )
    if magic != GAV1_MAGIC:
        raise ProtocolError(f"Invalid GAV1 magic bytes: {magic!r}")
    if meta_len > MAX_META_BYTES:
        raise ProtocolError(
            f"GAV1 metadata length exceeds limit: {meta_len} (max {MAX_META_BYTES})"
        )

    meta_end = GAV1_HEADER_SIZE + meta_len
    if meta_end >= payload_len:
        raise ProtocolError(
            f"GAV1 frame truncated or missing JPEG payload "
            f"(header+meta={meta_end}, payload={payload_len})"
        )

    meta_raw = bytes(view[GAV1_HEADER_SIZE:meta_end])
    try:
        meta_text = meta_raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProtocolError(f"GAV1 metadata is not valid UTF-8: {exc}") from exc

    try:
        meta = json.loads(meta_text)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"GAV1 metadata is not valid JSON: {exc}") from exc

    if not isinstance(meta, dict):
        raise ProtocolError("GAV1 metadata must decode to a JSON object")

    jpeg_bytes = bytes(view[meta_end:])
    return Gav1Frame(
        frame_id=frame_id,
        timestamp_ms=timestamp_ms,
        physics_tick=physics_tick,
        width=width,
        height=height,
        meta=meta,
        jpeg_bytes=jpeg_bytes,
    )


def encode_gav2(frame: Gav2Frame) -> bytes:
    """Encode a Gav2Frame into little-endian GAV2 binary wire format."""
    if not isinstance(frame.meta, dict):
        raise ProtocolError("GAV2 frame metadata must be a JSON object")
    if not isinstance(frame.jpeg_bytes, (bytes, bytearray, memoryview)):
        raise ProtocolError("GAV2 JPEG payload must be bytes-like")
    jpeg_bytes = bytes(frame.jpeg_bytes)
    if not jpeg_bytes:
        raise ProtocolError("GAV2 JPEG payload must not be empty")

    req_id = _require_uint(frame.req_id, _UINT32_MAX, "req_id")
    slot_index = _require_uint(frame.slot_index, _UINT32_MAX, "slot_index")
    timestamp_ms = _require_uint(frame.timestamp_ms, _UINT64_MAX, "timestamp_ms")
    physics_tick = _require_uint(frame.physics_tick, _UINT64_MAX, "physics_tick")
    width = _require_uint(frame.width, _UINT16_MAX, "width")
    height = _require_uint(frame.height, _UINT16_MAX, "height")

    try:
        meta_bytes = json.dumps(
            frame.meta, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ProtocolError(f"GAV2 metadata is not JSON-serializable: {exc}") from exc

    meta_len = len(meta_bytes)
    if meta_len > MAX_META_BYTES:
        raise ProtocolError(
            f"GAV2 metadata exceeds maximum size ({meta_len} > {MAX_META_BYTES})"
        )

    total_len = GAV2_HEADER_SIZE + meta_len + len(jpeg_bytes)
    if total_len > MAX_FRAME_BYTES:
        raise ProtocolError(
            f"GAV2 frame exceeds maximum size ({total_len} > {MAX_FRAME_BYTES})"
        )

    header = GAV2_HEADER_STRUCT.pack(
        GAV2_MAGIC,
        req_id,
        slot_index,
        timestamp_ms,
        physics_tick,
        width,
        height,
        meta_len,
    )
    return header + meta_bytes + jpeg_bytes


def decode_gav2(payload: bytes) -> Gav2Frame:
    """Decode and strictly validate a little-endian GAV2 binary RPC frame."""
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise ProtocolError("GAV2 payload must be bytes-like")

    view = memoryview(payload)
    payload_len = len(view)
    if payload_len < GAV2_HEADER_SIZE:
        raise ProtocolError(
            f"GAV2 payload too short: {payload_len} bytes (expected >= {GAV2_HEADER_SIZE})"
        )
    if payload_len > MAX_FRAME_BYTES:
        raise ProtocolError(
            f"GAV2 payload exceeds maximum size: {payload_len} bytes (max {MAX_FRAME_BYTES})"
        )

    magic, req_id, slot_index, timestamp_ms, physics_tick, width, height, meta_len = (
        GAV2_HEADER_STRUCT.unpack_from(view, 0)
    )
    if magic != GAV2_MAGIC:
        raise ProtocolError(f"Invalid GAV2 magic bytes: {magic!r}")
    if meta_len > MAX_META_BYTES:
        raise ProtocolError(
            f"GAV2 metadata length exceeds limit: {meta_len} (max {MAX_META_BYTES})"
        )

    meta_end = GAV2_HEADER_SIZE + meta_len
    if meta_end >= payload_len:
        raise ProtocolError(
            f"GAV2 frame truncated or missing JPEG payload "
            f"(header+meta={meta_end}, payload={payload_len})"
        )

    meta: dict[str, Any] = {}
    if meta_len > 0:
        meta_raw = bytes(view[GAV2_HEADER_SIZE:meta_end])
        try:
            meta_text = meta_raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ProtocolError(f"GAV2 metadata is not valid UTF-8: {exc}") from exc
        try:
            parsed_meta = json.loads(meta_text)
        except json.JSONDecodeError as exc:
            raise ProtocolError(f"GAV2 metadata is not valid JSON: {exc}") from exc
        if not isinstance(parsed_meta, dict):
            raise ProtocolError("GAV2 metadata must decode to a JSON object")
        meta = parsed_meta

    jpeg_bytes = bytes(view[meta_end:])
    return Gav2Frame(
        req_id=req_id,
        slot_index=slot_index,
        timestamp_ms=timestamp_ms,
        physics_tick=physics_tick,
        width=width,
        height=height,
        meta=meta,
        jpeg_bytes=jpeg_bytes,
    )


def make_jsonrpc_request(
    req_id: int, method: str, params: dict[str, Any] | None = None
) -> str:
    """Serialize a JSON-RPC 2.0 request payload."""
    if isinstance(req_id, bool) or not isinstance(req_id, int):
        raise ProtocolError("JSON-RPC request id must be an integer")
    if not isinstance(method, str) or not method:
        raise ProtocolError("JSON-RPC method must be a non-empty string")
    if params is not None and not isinstance(params, dict):
        raise ProtocolError("JSON-RPC params must be a dict or None")

    message: dict[str, Any] = {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": method,
    }
    if params is not None:
        message["params"] = params
    return json.dumps(message, separators=(",", ":"), ensure_ascii=False)


def parse_jsonrpc_message(raw: str) -> dict[str, Any]:
    """Parse and validate a JSON-RPC 2.0 request, notification, or response."""
    if not isinstance(raw, str) or not raw:
        raise ProtocolError("JSON-RPC message must be a non-empty string")

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"Invalid JSON-RPC JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise ProtocolError("JSON-RPC message must be a JSON object")
    if data.get("jsonrpc") != "2.0":
        raise ProtocolError("JSON-RPC message must specify jsonrpc='2.0'")

    has_method = "method" in data
    has_result = "result" in data
    has_error = "error" in data

    if has_method:
        if not isinstance(data["method"], str) or not data["method"]:
            raise ProtocolError("JSON-RPC method must be a non-empty string")
        if has_result or has_error:
            raise ProtocolError(
                "JSON-RPC request/notification must not include result or error"
            )
        return data

    if has_result == has_error:
        raise ProtocolError(
            "JSON-RPC message must include a method, result, or error field"
        )
    if has_error and not isinstance(data["error"], dict):
        raise ProtocolError("JSON-RPC error field must be a JSON object")
    return data
