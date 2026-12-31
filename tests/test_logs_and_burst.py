from __future__ import annotations

import asyncio
import base64
import io
import json
import sys
import time
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from PIL import Image, ImageStat

from godot_livemcp.config import ServerConfig
from godot_livemcp.discovery import is_pid_alive
from godot_livemcp.frame_buffer import FrameRingBuffer
from godot_livemcp.godot_client import GodotSessionManager
from godot_livemcp.mcp_server import create_mcp_server
from godot_livemcp.pause_gate import PauseGate
from godot_livemcp.web_server import ViewerWebServer

EXPECTED_MCP_TOOLS = {
    "godot_launch",
    "godot_list_sessions",
    "godot_connect",
    "godot_stop",
    "godot_reload_scene",
    "godot_open_viewer",
    "godot_set_view",
    "godot_observe",
    "godot_look",
    "godot_list_actions",
    "godot_input",
    "godot_run_sequence",
    "godot_time_control",
    "godot_scene_tree",
    "godot_inspect_node",
    "godot_telemetry",
    "godot_physics_query",
    "godot_call_method",
    "godot_logs",
    "godot_capture_burst",
}


def _isolate_sessions_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("GODOT_LIVEMCP_DISABLE", raising=False)
    monkeypatch.delenv("GODOT_LIVEMCP_TOKEN", raising=False)
    monkeypatch.delenv("GODOT_LIVEMCP_PORT", raising=False)
    if sys.platform == "darwin":
        return tmp_path / "Library" / "Caches" / "godot-livemcp" / "sessions"
    return tmp_path / "godot-livemcp" / "sessions"


def _wait_for_pid_exit(pid: int | None, timeout: float = 5.0) -> bool:
    if pid is None or pid <= 0:
        return True
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_pid_alive(pid):
            return True
        time.sleep(0.05)
    return not is_pid_alive(pid)


def _tool_blocks(res: Any) -> list[Any]:
    return list(res.content) if hasattr(res, "content") else list(res)


def _decode_rgb_jpeg(jpeg_bytes: bytes) -> Image.Image:
    with Image.open(io.BytesIO(jpeg_bytes)) as img:
        return img.convert("RGB")


def _assert_non_blank(img: Image.Image, label: str = "frame") -> None:
    stat = ImageStat.Stat(img)
    avg_stddev = sum(stat.stddev) / len(stat.stddev)
    assert avg_stddev > 1.0, f"{label} looks blank (stddev={stat.stddev})"


async def test_dynamic_logger_captures_warning_and_error_without_recursion(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_sessions_dir(monkeypatch, tmp_path)
    monkeypatch.setenv("GODOT_LIVEMCP_TEST_EMIT_LOGS", "1")

    frame_buffer = FrameRingBuffer()
    pause_gate = PauseGate()
    manager = GodotSessionManager(ServerConfig(), frame_buffer)
    server = ViewerWebServer(ServerConfig(viewer_port=0), manager, frame_buffer, pause_gate)
    log_events: list[dict[str, Any]] = []
    managed_pid: int | None = None
    try:
        await server.start()
        orig_broadcast = server.broadcast_event

        def _record_event(event: dict[str, Any]) -> None:
            if isinstance(event, dict) and event.get("method") == "event.log":
                params = event.get("params")
                if isinstance(params, dict):
                    log_events.append(params)
            orig_broadcast(event)

        # Attach listener right after server.start() sets the event callback.
        manager.set_event_callback(_record_event)

        info = await manager.launch(
            project_path=str(repo_root),
            scene="res://demo/main_3d.tscn",
            godot_path=str(godot_bin),
            headless=True,
        )
        managed_pid = manager.managed_pid
        assert info["capabilities"]["engine_logger"] is True

        mcp = create_mcp_server(manager, server, frame_buffer, pause_gate)
        pause_gate.pause()

        # Wait briefly for Main3D._ready() warnings/errors and event.log push.
        deadline = time.monotonic() + 3.0
        payload: dict[str, Any] = {}
        while time.monotonic() < deadline:
            res = await mcp.call_tool(
                "godot_logs",
                {"since_id": 0, "level": "all", "limit": 100},
            )
            payload = json.loads(_tool_blocks(res)[0].text)
            entries = payload.get("entries", [])
            has_warn = any("GodotLiveMCP test warning" in e.get("message", "") for e in entries)
            has_err = any("GodotLiveMCP test error" in e.get("message", "") for e in entries)
            has_ev_warn = any("GodotLiveMCP test warning" in e.get("message", "") for e in log_events)
            has_ev_err = any("GodotLiveMCP test error" in e.get("message", "") for e in log_events)
            if has_warn and has_err and has_ev_warn and has_ev_err:
                break
            await asyncio.sleep(0.05)

        assert payload["engine_logger"] is True
        assert isinstance(payload["last_id"], int) and payload["last_id"] > 0
        entries = payload["entries"]

        warn_matches = [e for e in entries if "GodotLiveMCP test warning" in e.get("message", "")]
        err_matches = [e for e in entries if "GodotLiveMCP test error" in e.get("message", "")]
        assert len(warn_matches) >= 1, f"Missing warning entry in logs: {entries!r}"
        assert len(err_matches) >= 1, f"Missing error entry in logs: {entries!r}"

        warn_entry = warn_matches[0]
        assert warn_entry["level"] == "warning"
        assert warn_entry["file"].replace("\\", "/").endswith("demo/main_3d.gd")
        assert isinstance(warn_entry["line"], int) and warn_entry["line"] > 0
        assert isinstance(warn_entry["function"], str) and warn_entry["function"] == "_ready"
        assert isinstance(warn_entry["timestamp_ms"], int) and warn_entry["timestamp_ms"] > 0
        assert isinstance(warn_entry["backtrace"], str)

        err_entry = err_matches[0]
        assert err_entry["level"] == "error"
        assert err_entry["file"].replace("\\", "/").endswith("demo/main_3d.gd")
        assert isinstance(err_entry["line"], int) and err_entry["line"] > 0
        assert isinstance(err_entry["function"], str) and err_entry["function"] == "_ready"
        assert isinstance(err_entry["backtrace"], str)
        assert "main_3d.gd" in err_entry["backtrace"]

        # Verify event.log server push notifications arrived for both entries.
        assert any("GodotLiveMCP test warning" in e.get("message", "") for e in log_events)
        assert any("GodotLiveMCP test error" in e.get("message", "") for e in log_events)

        # Verify level filtering.
        only_warnings = await manager.rpc(
            "logs.get",
            {"since_id": 0, "level": "warning", "limit": 100},
            timeout=5.0,
        )
        assert only_warnings["engine_logger"] is True
        assert any("GodotLiveMCP test warning" in e["message"] for e in only_warnings["entries"])
        assert all(e["level"] == "warning" for e in only_warnings["entries"])

        only_errors = await manager.rpc(
            "logs.get",
            {"since_id": 0, "level": "error", "limit": 100},
            timeout=5.0,
        )
        assert any("GodotLiveMCP test error" in e["message"] for e in only_errors["entries"])
        assert all(e["level"] == "error" for e in only_errors["entries"])

        # Verify since_id pagination.
        last_id = payload["last_id"]
        empty_page = await manager.rpc(
            "logs.get",
            {"since_id": last_id, "level": "all", "limit": 100},
            timeout=5.0,
        )
        assert empty_page["entries"] == []
        assert empty_page["last_id"] == last_id

        min_id = min(e["id"] for e in entries)
        after_first = await manager.rpc(
            "logs.get",
            {"since_id": min_id, "level": "all", "limit": 100},
            timeout=5.0,
        )
        assert all(e["id"] > min_id for e in after_first["entries"])
        if len(entries) >= 2:
            assert len(after_first["entries"]) >= 1

        # Verify Godot remained responsive (no logger recursion crash).
        ping = await manager.rpc("ping", timeout=3.0)
        assert ping["pong"] is True
    finally:
        await server.stop()
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)


async def test_godot_capture_burst_returns_2x2_labeled_jpeg_contact_sheet(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_sessions_dir(monkeypatch, tmp_path)
    frame_buffer = FrameRingBuffer()
    pause_gate = PauseGate()
    manager = GodotSessionManager(ServerConfig(), frame_buffer)
    server = ViewerWebServer(ServerConfig(viewer_port=0), manager, frame_buffer, pause_gate)
    managed_pid: int | None = None
    try:
        await server.start()
        await manager.launch(
            project_path=str(repo_root),
            scene="res://demo/main_3d.tscn",
            godot_path=str(godot_bin),
            headless=False,
        )
        managed_pid = manager.managed_pid

        mcp = create_mcp_server(manager, server, frame_buffer, pause_gate)
        pause_gate.pause()

        res = await mcp.call_tool(
            "godot_capture_burst",
            {"count": 4, "interval_ms": 80},
        )
        blocks = _tool_blocks(res)
        assert len(blocks) == 2, f"Expected [ImageContent, TextContent], got {blocks!r}"
        assert blocks[0].type == "image"
        assert blocks[0].mime_type == "image/jpeg"
        assert blocks[1].type == "text"

        meta = json.loads(blocks[1].text)
        assert meta["frame_count"] == 4
        assert meta["cols"] == 2
        assert meta["rows"] == 2
        assert meta["grid"] == "2x2"
        assert meta["agent_paused"] is True
        assert meta["sim_paused"] is False
        assert meta["paused"] is False
        assert len(meta["frames"]) == 4
        assert "jpeg_base64" not in blocks[1].text

        tile_w = meta["frames"][0]["width"]
        tile_h = meta["frames"][0]["height"]
        assert tile_w > 0 and tile_h > 0
        expected_w = 2 * tile_w + 3 * 4
        expected_h = 2 * tile_h + 3 * 4

        sheet_bytes = base64.b64decode(blocks[0].data)
        sheet_img = _decode_rgb_jpeg(sheet_bytes)
        assert sheet_img.size == (expected_w, expected_h)
        _assert_non_blank(sheet_img, "burst_contact_sheet")
    finally:
        await server.stop()
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)


async def test_stream_mjpg_delivers_valid_multipart_jpeg_frames(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_sessions_dir(monkeypatch, tmp_path)
    frame_buffer = FrameRingBuffer()
    pause_gate = PauseGate()
    manager = GodotSessionManager(ServerConfig(), frame_buffer)
    server = ViewerWebServer(ServerConfig(viewer_port=0), manager, frame_buffer, pause_gate)
    managed_pid: int | None = None
    try:
        await server.start()
        await manager.launch(
            project_path=str(repo_root),
            scene="res://demo/main_3d.tscn",
            godot_path=str(godot_bin),
            headless=False,
        )
        managed_pid = manager.managed_pid

        url = f"http://127.0.0.1:{server.port}/stream.mjpg?token={server.viewer_token}"
        parsed_frames: list[bytes] = []
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as http:
            async with http.get(url) as resp:
                assert resp.status == 200
                ctype = resp.headers.get("Content-Type", "")
                assert "multipart/x-mixed-replace" in ctype
                assert "boundary=frame" in ctype

                deadline = time.monotonic() + 8.0
                while len(parsed_frames) < 2 and time.monotonic() < deadline:
                    boundary_line = await asyncio.wait_for(resp.content.readline(), timeout=5.0)
                    assert boundary_line.strip() == b"--frame", f"Unexpected boundary: {boundary_line!r}"
                    headers: dict[str, str] = {}
                    while True:
                        hline = await asyncio.wait_for(resp.content.readline(), timeout=5.0)
                        if hline in (b"\r\n", b"\n", b""):
                            break
                        key, val = hline.decode("ascii").split(":", 1)
                        headers[key.strip().lower()] = val.strip()
                    assert headers.get("content-type") == "image/jpeg"
                    content_length = int(headers["content-length"])
                    assert content_length > 0
                    jpeg_bytes = await asyncio.wait_for(
                        resp.content.readexactly(content_length),
                        timeout=5.0,
                    )
                    # Consume trailing CRLF after chunk payload.
                    trailing = await asyncio.wait_for(resp.content.readline(), timeout=5.0)
                    assert trailing in (b"\r\n", b"\n")
                    parsed_frames.append(jpeg_bytes)

        assert len(parsed_frames) >= 2
        for idx, jpeg_bytes in enumerate(parsed_frames):
            img = _decode_rgb_jpeg(jpeg_bytes)
            assert img.size[0] > 0 and img.size[1] > 0
            _assert_non_blank(img, f"mjpg_frame_{idx}")
    finally:
        await server.stop()
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)


async def test_godot_logs_4_4_fallback_and_all_18_tools_registered() -> None:
    frame_buffer = FrameRingBuffer()
    pause_gate = PauseGate()
    manager = GodotSessionManager(ServerConfig(), frame_buffer)
    server = ViewerWebServer(ServerConfig(viewer_port=0), manager, frame_buffer, pause_gate)

    # Seed Companion process logs simulating Godot 4.4 stdout/stderr fallback.
    manager._append_process_log("stdout", "info", "Godot Engine v4.4.stable")
    manager._append_process_log("stderr", "error", "WARNING: legacy fallback line")
    manager._append_process_log("stderr", "error", "ERROR: legacy error line")

    mcp = create_mcp_server(manager, server, frame_buffer, pause_gate)
    tools = await mcp.list_tools()
    tool_names = {tool.name for tool in tools}
    assert tool_names == EXPECTED_MCP_TOOLS
    assert len(tool_names) == len(EXPECTED_MCP_TOOLS)

    # Disconnected fallback reads Companion process logs cleanly.
    res = await mcp.call_tool("godot_logs", {"since_id": 0, "level": "error", "limit": 10})
    payload = json.loads(_tool_blocks(res)[0].text)
    assert payload["engine_logger"] is False
    assert payload["source"] == "process_logs"
    assert len(payload["entries"]) == 2
    assert all(e["level"] == "error" for e in payload["entries"])

    # Connected Godot 4.4 (engine_logger=False) also merges process logs.
    class _Fake44Session(GodotSessionManager):
        @property
        def is_connected(self) -> bool:
            return True

        async def rpc(
            self,
            method: str,
            params: dict[str, Any] | None = None,
            timeout: float = 10.0,
        ) -> dict[str, Any]:
            assert method == "logs.get"
            return {"engine_logger": False, "last_id": 0, "entries": []}

    fake_session = _Fake44Session(ServerConfig(), frame_buffer)
    fake_session._append_process_log("stdout", "info", "Godot 4.4 ready")
    fake_session._append_process_log("stderr", "error", "Godot 4.4 boom")
    mcp_44 = create_mcp_server(fake_session, server, frame_buffer, pause_gate)
    res_44 = await mcp_44.call_tool("godot_logs", {"since_id": 0, "level": "all", "limit": 10})
    payload_44 = json.loads(_tool_blocks(res_44)[0].text)
    assert payload_44["engine_logger"] is False
    assert payload_44["source"] == "process_logs"
    assert [e["message"] for e in payload_44["entries"]] == ["Godot 4.4 ready", "Godot 4.4 boom"]
    assert payload_44["last_id"] == 2
