from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from PIL import Image, ImageStat
from playwright.async_api import async_playwright

from godot_livemcp.config import GodotNotFoundError, ServerConfig
from godot_livemcp.discovery import is_pid_alive
from godot_livemcp.frame_buffer import FrameRingBuffer
from godot_livemcp.godot_client import (
    GodotClientError,
    GodotRpcError,
    GodotSessionManager,
)
from godot_livemcp.mcp_server import create_mcp_server
from godot_livemcp.pause_gate import PauseGate
from godot_livemcp.protocol import decode_gav1
from godot_livemcp.web_server import ViewerWebServer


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


def _kill_pid_tree(pid: int | None) -> None:
    if pid is None or pid <= 0 or not is_pid_alive(pid):
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        import signal

        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and is_pid_alive(pid):
            time.sleep(0.05)
        if is_pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def _tool_blocks(res: Any) -> list[Any]:
    return list(res.content if hasattr(res, "content") else res)


class _ErrorStubSession:
    def __init__(self) -> None:
        self.connected = True
        self.stream_calls: list[tuple[bool, int]] = []
        self._session_info: dict[str, Any] = {
            "project_name": "Stub",
            "godot_version": "4.7.2.stable",
            "renderer": "gl_compatibility",
            "headless": False,
            "connected": True,
        }

    @property
    def is_connected(self) -> bool:
        return self.connected

    @property
    def session_info(self) -> dict[str, Any] | None:
        return dict(self._session_info)

    def set_frame_callback(self, _cb: Any) -> None:
        pass

    def set_event_callback(self, _cb: Any) -> None:
        pass

    def set_viewer_url(self, _url: str | None) -> None:
        pass

    def get_process_logs(self, since_id: int = 0) -> list[dict[str, Any]]:
        _ = since_id
        return []

    async def set_stream_enabled(
        self,
        enabled: bool,
        fps: int = 30,
        jpeg_quality: float = 0.75,
    ) -> None:
        _ = jpeg_quality
        self.stream_calls.append((bool(enabled), int(fps)))

    async def launch(self, **_kwargs: Any) -> dict[str, Any]:
        raise GodotNotFoundError("Could not locate a Godot 4.4+ executable")

    async def connect(self, **_kwargs: Any) -> dict[str, Any]:
        raise GodotClientError("No matching live Godot LiveMCP session found")

    async def rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        _ = (params, timeout)
        if method == "input.run_sequence":
            raise GodotRpcError(
                -32031,
                "INVALID_INPUT: Step 0 has unknown type 'bogus'",
                {"code": "INVALID_INPUT"},
            )
        if method == "debug.call_method":
            raise GodotRpcError(
                -32030,
                "PERMISSION_DENIED: debug.call_method requires allow_call_method = true",
                {"code": "PERMISSION_DENIED"},
            )
        if method == "view.capture_once":
            raise GodotRpcError(
                -32020,
                "HEADLESS_RENDERING_UNAVAILABLE: Viewport capture is unavailable in headless mode",
                {"code": "HEADLESS_RENDERING_UNAVAILABLE"},
            )
        return {"ok": True}


async def test_mcp_tools_propagate_rpc_and_client_errors_as_tool_error() -> None:
    session = _ErrorStubSession()
    frame_buffer = FrameRingBuffer()
    pause_gate = PauseGate()
    web_server = ViewerWebServer(ServerConfig(viewer_port=0), session, frame_buffer, pause_gate)  # type: ignore[arg-type]
    mcp = create_mcp_server(session, web_server, frame_buffer, pause_gate)  # type: ignore[arg-type]

    with pytest.raises(ToolError) as seq_exc:
        await mcp.call_tool("godot_run_sequence", {"steps": [{"type": "wait", "duration_ticks": 1}]})
    assert "INVALID_INPUT" in str(seq_exc.value)
    assert "-32031" in str(seq_exc.value)
    assert "bogus" in str(seq_exc.value)

    with pytest.raises(ToolError) as call_exc:
        await mcp.call_tool("godot_call_method", {"node_path": "/root", "method": "foo"})
    assert "PERMISSION_DENIED" in str(call_exc.value)
    assert "-32030" in str(call_exc.value)

    with pytest.raises(ToolError) as look_exc:
        await mcp.call_tool("godot_look", {})
    assert "HEADLESS_RENDERING_UNAVAILABLE" in str(look_exc.value)
    assert "-32020" in str(look_exc.value)

    with pytest.raises(ToolError) as launch_exc:
        await mcp.call_tool("godot_launch", {"project_path": "C:/nonexistent"})
    assert "Could not locate a Godot 4.4+ executable" in str(launch_exc.value)

    with pytest.raises(ToolError) as conn_exc:
        await mcp.call_tool("godot_connect", {})
    assert "No matching live Godot LiveMCP session found" in str(conn_exc.value)


async def test_stdio_tool_call_surfaces_rpc_error_text(
    repo_root: Path,
    godot_bin: Path,
    tmp_path: Path,
) -> None:
    env = os.environ.copy()
    env["LOCALAPPDATA"] = str(tmp_path)
    env["XDG_RUNTIME_DIR"] = str(tmp_path)
    env["HOME"] = str(tmp_path)
    env.pop("GODOT_LIVEMCP_DISABLE", None)
    env.pop("GODOT_LIVEMCP_TOKEN", None)
    env.pop("GODOT_LIVEMCP_PORT", None)

    proc = await asyncio.create_subprocess_exec(
        "uv",
        "run",
        "godot-livemcp",
        "--viewer-port",
        "0",
        cwd=str(repo_root),
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    launched_pid: int | None = None

    async def send(payload: dict[str, Any]) -> None:
        assert proc.stdin is not None
        proc.stdin.write((json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8"))
        await proc.stdin.drain()

    async def recv(expected_id: int, timeout: float = 25.0) -> dict[str, Any]:
        assert proc.stdout is not None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            raw = await asyncio.wait_for(
                proc.stdout.readline(),
                timeout=max(0.1, deadline - time.monotonic()),
            )
            assert raw
            msg = json.loads(raw.decode("utf-8"))
            if msg.get("id") == expected_id:
                return msg
        raise AssertionError(f"Timed out waiting for id={expected_id}")

    try:
        await send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest-err", "version": "0.1.0"},
                },
            }
        )
        await recv(1)
        await send({"jsonrpc": "2.0", "method": "notifications/initialized"})

        await send(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "godot_launch",
                    "arguments": {
                        "project_path": str(repo_root),
                        "godot_path": str(godot_bin),
                        "headless": True,
                    },
                },
            }
        )
        launch_resp = await recv(2, timeout=30.0)
        launched_pid = json.loads(launch_resp["result"]["content"][0]["text"])["pid"]

        # Trigger a real Godot RPC error over stdio (headless godot_look -> -32020).
        await send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "godot_look", "arguments": {}},
            }
        )
        err_resp = await recv(3, timeout=10.0)
        assert err_resp["result"].get("isError") is True
        err_text = err_resp["result"]["content"][0]["text"]
        assert "HEADLESS_RENDERING_UNAVAILABLE" in err_text, (
            f"Stdio tool error swallowed RPC message: {err_text!r}"
        )

        # Trigger invalid sequence step error -> must contain INVALID_INPUT details.
        await send(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "godot_run_sequence",
                    "arguments": {"steps": [{"type": "wait"}]},
                },
            }
        )
        seq_err_resp = await recv(4, timeout=10.0)
        assert seq_err_resp["result"].get("isError") is True
        seq_err_text = seq_err_resp["result"]["content"][0]["text"]
        assert "INVALID_INPUT" in seq_err_text, (
            f"Stdio sequence error swallowed RPC message: {seq_err_text!r}"
        )

        await send(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "godot_stop", "arguments": {"force_kill": False}},
            }
        )
        await recv(5, timeout=15.0)
    finally:
        if proc.returncode is None:
            _kill_pid_tree(proc.pid)
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                pass
        if launched_pid is not None and is_pid_alive(launched_pid):
            _kill_pid_tree(launched_pid)
        if proc.stderr is not None:
            try:
                await asyncio.wait_for(proc.stderr.read(), timeout=2.0)
            except asyncio.TimeoutError:
                pass


async def test_mcp_tool_schemas_document_sequence_steps_and_enums() -> None:
    session = _ErrorStubSession()
    frame_buffer = FrameRingBuffer()
    pause_gate = PauseGate()
    web_server = ViewerWebServer(ServerConfig(viewer_port=0), session, frame_buffer, pause_gate)  # type: ignore[arg-type]
    mcp = create_mcp_server(session, web_server, frame_buffer, pause_gate)  # type: ignore[arg-type]

    tools = {t.name: t for t in await mcp.list_tools()}

    seq_schema = tools["godot_run_sequence"].input_schema
    seq_props = seq_schema["properties"]
    for key in (
        "steps",
        "capture_interval_ticks",
        "capture_interval_ms",
        "max_captures",
        "pause_after",
        "record_telemetry",
        "telemetry_interval_ticks",
        "max_telemetry_samples",
        "include_performance",
    ):
        assert key in seq_props, f"Missing {key!r} in godot_run_sequence schema"

    seq_schema_str = json.dumps(seq_schema)
    for field_name in (
        "at_tick",
        "delay_ms",
        "duration_ticks",
        "duration_ms",
        "action",
        "view_override",
        "label",
        "on_capture",
        "per_tick",
    ):
        assert field_name in seq_schema_str, (
            f"godot_run_sequence JSON schema does not document {field_name!r}: {seq_schema_str}"
        )

    set_view_str = json.dumps(tools["godot_set_view"].input_schema)
    for token in ("detached_3d", "detached_2d", "orbit_3d", "three_quarter", "portrait_md"):
        assert token in set_view_str, f"godot_set_view schema missing enum token {token!r}"

    input_str = json.dumps(tools["godot_input"].input_schema)
    for token in ("mouse_drag", "double_tap", "hold"):
        assert token in input_str, f"godot_input schema missing enum token {token!r}"

    time_str = json.dumps(tools["godot_time_control"].input_schema)
    for token in ("step_ticks", "set_time_scale"):
        assert token in time_str, f"godot_time_control schema missing enum token {token!r}"

    phys_str = json.dumps(tools["godot_physics_query"].input_schema)
    for token in ("raycast", "sphere", "circle"):
        assert token in phys_str, f"godot_physics_query schema missing enum token {token!r}"

    logs_str = json.dumps(tools["godot_logs"].input_schema)
    for token in ("warning", "error"):
        assert token in logs_str, f"godot_logs schema missing enum token {token!r}"


async def test_orbit_presets_match_godot_neg_z_forward_convention(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_sessions_dir(monkeypatch, tmp_path)
    manager = GodotSessionManager(ServerConfig(), FrameRingBuffer())
    managed_pid: int | None = None
    try:
        await manager.launch(
            project_path=str(repo_root),
            scene="res://demo/main_3d.tscn",
            godot_path=str(godot_bin),
            headless=False,
        )
        managed_pid = manager.managed_pid

        # Player starts at (0, 0.9, 0) facing Godot forward (-Z).
        async def pose_for(preset: str) -> list[float]:
            await manager.rpc(
                "view.set_config",
                {
                    "view_source": "detached_3d",
                    "camera_mode": "orbit_3d",
                    "target_path": "/root/Main3D/Player",
                    "preset": preset,
                    "distance": 5.0,
                    "aspect_preset": "landscape_sd",
                },
                timeout=5.0,
            )
            cap = await manager.rpc("view.capture_once", {"jpeg_quality": 0.6}, timeout=10.0)
            return list(cap["meta"]["camera_pose"]["position"])

        front_pos = await pose_for("front")
        back_pos = await pose_for("back")
        right_pos = await pose_for("side_right")
        left_pos = await pose_for("side_left")
        tq_pos = await pose_for("three_quarter")
        low_pos = await pose_for("low_angle")

        # Under Godot -Z forward: front camera sits on -Z looking toward +Z (character face).
        assert front_pos[2] < -3.0, f"preset 'front' should place camera on -Z side, got {front_pos}"
        assert abs(front_pos[0]) < 0.5, f"preset 'front' should be centered on X, got {front_pos}"

        # back camera sits on +Z looking toward -Z (behind character).
        assert back_pos[2] > 3.0, f"preset 'back' should place camera on +Z side, got {back_pos}"
        assert abs(back_pos[0]) < 0.5, f"preset 'back' should be centered on X, got {back_pos}"

        # side_right on +X, side_left on -X.
        assert right_pos[0] > 3.0, f"preset 'side_right' should sit on +X, got {right_pos}"
        assert left_pos[0] < -3.0, f"preset 'side_left' should sit on -X, got {left_pos}"

        # three_quarter sits front-right (+X, -Z, elevated).
        assert tq_pos[0] > 1.5 and tq_pos[2] < -2.0 and tq_pos[1] > 2.0, (
            f"preset 'three_quarter' should be front-right (+X, -Z, +Y), got {tq_pos}"
        )

        # low_angle sits front-side (-Z) below target center.
        assert low_pos[2] < -3.0 and low_pos[1] < 0.9, (
            f"preset 'low_angle' should be on -Z side and low, got {low_pos}"
        )
    finally:
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)


async def test_run_sequence_pause_after_and_kind_alias(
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

        # Use 'kind' alias on a step and pause_after=True while jumping and moving.
        seq_res = await mcp.call_tool(
            "godot_run_sequence",
            {
                "steps": [
                    {"at_tick": 0, "kind": "action", "action": "move_right", "mode": "press"},
                    {"at_tick": 0, "type": "action", "action": "jump", "mode": "tap", "duration_ticks": 2},
                    {"type": "wait", "duration_ticks": 12},
                    {"type": "action", "action": "move_right", "mode": "release"},
                ],
                "capture_interval_ticks": 6,
                "max_captures": 4,
                "pause_after": True,
            },
        )
        blocks = _tool_blocks(seq_res)
        assert len(blocks) == 2
        assert blocks[0].type == "image"
        summary = json.loads(blocks[1].text)
        assert summary["ok"] is True
        assert summary["paused"] is True
        assert summary["started_while_paused"] is False

        # Verify world stays completely frozen after pause_after=True.
        t1 = await manager.rpc("telemetry.snapshot", {"snapshot_at_physics_end": False}, timeout=5.0)
        p1 = t1["custom_providers"]["/root/Main3D/Player"]["position"]
        assert p1["x"] > 0.2, f"Player should have moved right before freezing: {p1}"

        await asyncio.sleep(0.35)
        t2 = await manager.rpc("telemetry.snapshot", {"snapshot_at_physics_end": False}, timeout=5.0)
        p2 = t2["custom_providers"]["/root/Main3D/Player"]["position"]
        assert abs(p2["x"] - p1["x"]) < 0.001 and abs(p2["y"] - p1["y"]) < 0.001, (
            f"World kept moving after pause_after=True: {p1} -> {p2}"
        )

        # Running another non-empty sequence while paused without auto_resume must raise SIM_PAUSED.
        with pytest.raises(ToolError, match="SIM_PAUSED"):
            await mcp.call_tool(
                "godot_run_sequence",
                {"steps": [{"type": "wait", "duration_ticks": 2}]},
            )

        # With auto_resume=True, it resumes cleanly and flags started_while_paused=True.
        seq2 = await mcp.call_tool(
            "godot_run_sequence",
            {"steps": [{"type": "wait", "duration_ticks": 2}], "auto_resume": True, "pause_after": True},
        )
        summary2 = json.loads(_tool_blocks(seq2)[0].text)
        assert summary2["started_while_paused"] is True
        assert summary2["paused"] is True

        # Resuming lets the player fall/decelerate again.
        res_resume = await manager.rpc("time.control", {"command": "resume"}, timeout=5.0)
        assert res_resume["paused"] is False
    finally:
        await server.stop()
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)


async def test_run_sequence_records_synchronized_agent_telemetry(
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

        # 1. record_telemetry="on_capture": every captured frame has custom_providers telemetry.
        res_on_cap = await mcp.call_tool(
            "godot_run_sequence",
            {
                "steps": [
                    {"at_tick": 0, "type": "action", "action": "move_right", "mode": "press"},
                    {"type": "wait", "duration_ticks": 18},
                    {"type": "action", "action": "move_right", "mode": "release"},
                ],
                "capture_interval_ticks": 6,
                "max_captures": 4,
                "record_telemetry": "on_capture",
            },
        )
        blocks_cap = _tool_blocks(res_on_cap)
        assert len(blocks_cap) == 2
        summary_cap = json.loads(blocks_cap[1].text)
        assert summary_cap["ok"] is True
        frames_cap = summary_cap["frames"]
        assert len(frames_cap) >= 3
        xs: list[float] = []
        for frame in frames_cap:
            assert "telemetry" in frame, f"Missing telemetry on captured frame: {frame}"
            tel = frame["telemetry"]
            assert "custom_providers" in tel
            assert "/root/Main3D/Player" in tel["custom_providers"]
            assert "performance" not in tel or tel["performance"] == {}
            xs.append(float(tel["custom_providers"]["/root/Main3D/Player"]["position"]["x"]))
        assert xs[-1] > xs[0] + 0.2, f"Expected player X progression across frames: {xs}"

        # 2. record_telemetry="per_tick": bounded time-series across ticks.
        res_per_tick = await mcp.call_tool(
            "godot_run_sequence",
            {
                "steps": [
                    {"at_tick": 0, "type": "action", "action": "move_left", "mode": "press"},
                    {"type": "wait", "duration_ticks": 12},
                    {"type": "action", "action": "move_left", "mode": "release"},
                ],
                "record_telemetry": "per_tick",
                "telemetry_interval_ticks": 2,
                "max_telemetry_samples": 50,
            },
        )
        summary_pt = json.loads(_tool_blocks(res_per_tick)[0].text)
        assert summary_pt["ok"] is True
        samples = summary_pt["telemetry_samples"]
        assert len(samples) >= 6, f"Expected >= 6 per_tick telemetry samples, got {len(samples)}"
        assert summary_pt["telemetry_truncated"] is False
        ticks = [int(s["physics_tick"]) for s in samples]
        assert ticks == sorted(ticks) and ticks[-1] > ticks[0]
        assert "/root/Main3D/Player" in samples[0]["custom_providers"]

        # 3. Cap enforcement with max_telemetry_samples=3 -> telemetry_truncated=True.
        res_capped = await mcp.call_tool(
            "godot_run_sequence",
            {
                "steps": [{"type": "wait", "duration_ticks": 10}],
                "record_telemetry": "per_tick",
                "telemetry_interval_ticks": 1,
                "max_telemetry_samples": 3,
            },
        )
        summary_capped = json.loads(_tool_blocks(res_capped)[0].text)
        assert len(summary_capped["telemetry_samples"]) == 3
        assert summary_capped["telemetry_truncated"] is True
    finally:
        await server.stop()
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)


async def test_stream_fps_upgrade_60fps_cap_main_downscale_and_monotonic_frames(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_sessions_dir(monkeypatch, tmp_path)
    buffer = FrameRingBuffer(max_frames=200, max_bytes=32 * 1024 * 1024)
    raw_packets: list[bytes] = []
    manager = GodotSessionManager(ServerConfig(), buffer)
    manager.set_frame_callback(raw_packets.append)
    managed_pid: int | None = None
    try:
        await manager.launch(
            project_path=str(repo_root),
            scene="res://demo/main_3d.tscn",
            godot_path=str(godot_bin),
            headless=False,
        )
        managed_pid = manager.managed_pid

        # 1. Default stream.set_enabled uses 30 FPS and accepts up to 60 FPS.
        default_res = await manager.rpc("stream.set_enabled", {"enabled": True}, timeout=5.0)
        assert default_res["stream_enabled"] is True
        assert default_res["fps"] == 30, f"Expected default stream FPS 30, got {default_res}"

        high_res = await manager.rpc("stream.set_enabled", {"enabled": True, "fps": 60}, timeout=5.0)
        assert high_res["fps"] == 60, f"Expected stream FPS 60 (not capped at 30), got {high_res}"

        # 2. Main stream downscales 1280x720 to stream_max_width (960x540), while manual capture stays native 1280x720.
        raw_packets.clear()
        t_start = time.monotonic()
        await asyncio.sleep(1.2)
        elapsed = time.monotonic() - t_start
        main_frames = [decode_gav1(pkt) for pkt in raw_packets]
        main_fps = len(main_frames) / elapsed
        assert len(main_frames) >= 20, (
            f"Expected high-throughput main stream (>= 20 frames in 1.2s, ~{main_fps:.1f} FPS), got {len(main_frames)}"
        )
        assert main_frames[-1].width == 960 and main_frames[-1].height == 540, (
            f"Expected main stream downscale to 960x540, got {main_frames[-1].width}x{main_frames[-1].height}"
        )
        frame_ids = [f.frame_id for f in main_frames]
        assert frame_ids == sorted(frame_ids) and len(set(frame_ids)) == len(frame_ids), (
            "Stream frame_ids must remain strictly monotonic under pipelined encoding"
        )

        # Manual godot_look / view.capture_once must still capture full native 1280x720.
        manual_cap = await manager.rpc("view.capture_once", {"jpeg_quality": 0.75}, timeout=10.0)
        assert manual_cap["width"] == 1280 and manual_cap["height"] == 720

        # 3. Detached 3D stream at 60 FPS also achieves >= 20 frames in 1.2s with monotonic frame_ids.
        await manager.rpc(
            "view.set_config",
            {
                "view_source": "detached_3d",
                "camera_mode": "orbit_3d",
                "target_path": "/root/Main3D/Player",
                "preset": "three_quarter",
                "aspect_preset": "landscape_md",
            },
            timeout=5.0,
        )
        await asyncio.sleep(0.2)
        raw_packets.clear()
        t_det = time.monotonic()
        await asyncio.sleep(1.2)
        det_elapsed = time.monotonic() - t_det
        det_frames = [decode_gav1(pkt) for pkt in raw_packets]
        det_fps = len(det_frames) / det_elapsed
        assert len(det_frames) >= 20, (
            f"Expected high-throughput detached_3d stream (>= 20 frames in 1.2s, ~{det_fps:.1f} FPS), got {len(det_frames)}"
        )
        assert det_frames[-1].width == 854 and det_frames[-1].height == 480
        with Image.open(io.BytesIO(det_frames[-1].jpeg_bytes)) as img:
            stat = ImageStat.Stat(img.convert("RGB"))
            assert sum(stat.stddev) / 3.0 > 1.0
        det_ids = [f.frame_id for f in det_frames]
        assert det_ids == sorted(det_ids) and len(set(det_ids)) == len(det_ids)

        # 4. Disabling stream returns cleanly to 0 FPS idle.
        await manager.set_stream_enabled(False)
        await asyncio.sleep(0.25)
        count_after_stop = len(raw_packets)
        await asyncio.sleep(0.5)
        assert len(raw_packets) == count_after_stop
    finally:
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)


async def test_viewer_fps_selector_control_and_ws_protocol() -> None:
    session = _ErrorStubSession()
    frame_buffer = FrameRingBuffer()
    pause_gate = PauseGate()
    web_server = ViewerWebServer(ServerConfig(viewer_port=0), session, frame_buffer, pause_gate)  # type: ignore[arg-type]
    await web_server.start()
    base = f"http://127.0.0.1:{web_server.port}"
    token = web_server.viewer_token
    try:
        async with aiohttp.ClientSession() as client:
            async with client.ws_connect(
                f"{base}/ws/viewer?token={token}",
                headers={"Origin": base},
            ) as ws:
                auth_ok = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
                assert auth_ok["type"] == "auth_ok"
                assert auth_ok["stream_fps"] == 30

                await ws.send_json({"type": "set_stream_fps", "fps": 60})
                ev = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
                assert ev["type"] == "event"
                assert ev["event"]["method"] == "event.viewer_status"
                assert ev["event"]["params"]["stream_fps"] == 60
                assert (True, 60) in session.stream_calls

        async with async_playwright() as p:
            browser = await p.chromium.launch(channel="chrome", headless=True)
            page = await browser.new_page(viewport={"width": 1280, "height": 800})
            try:
                await page.goto(web_server.viewer_url, wait_until="networkidle")
                btn_60 = page.locator('[data-stream-fps="60"]')
                btn_15 = page.locator('[data-stream-fps="15"]')
                await btn_60.wait_for(state="visible", timeout=5_000)
                assert await btn_60.get_attribute("aria-checked") == "true"

                await btn_15.click()
                await page.wait_for_function(
                    "() => document.querySelector('[data-stream-fps=\"15\"]')?.getAttribute('aria-checked') === 'true'",
                    timeout=5_000,
                )
                assert (True, 15) in session.stream_calls
            finally:
                await browser.close()
    finally:
        await web_server.stop()
