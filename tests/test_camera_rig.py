from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import sys
import time
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from PIL import Image, ImageChops, ImageStat

from godot_livemcp.config import ServerConfig
from godot_livemcp.discovery import is_pid_alive
from godot_livemcp.frame_buffer import FrameRingBuffer
from godot_livemcp.godot_client import GodotSessionManager
from godot_livemcp.mcp_server import create_mcp_server
from godot_livemcp.pause_gate import PauseGate
from godot_livemcp.protocol import Gav1Frame, decode_gav1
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


def _decode_rgb_jpeg(jpeg_bytes: bytes) -> Image.Image:
    with Image.open(io.BytesIO(jpeg_bytes)) as img:
        return img.convert("RGB")


def _assert_non_blank(img: Image.Image, label: str = "frame") -> None:
    stat = ImageStat.Stat(img)
    avg_stddev = sum(stat.stddev) / len(stat.stddev)
    assert avg_stddev > 1.0, f"{label} looks blank (stddev={stat.stddev})"


def _mean_abs_diff(img_a: Image.Image, img_b: Image.Image) -> float:
    diff = ImageChops.difference(img_a, img_b)
    stat = ImageStat.Stat(diff)
    return sum(stat.mean) / len(stat.mean)


async def test_detached_3d_portrait_9_16_and_orbit_presets(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_sessions_dir(monkeypatch, tmp_path)
    manager = GodotSessionManager(ServerConfig(), FrameRingBuffer())
    managed_pid: int | None = None
    try:
        info = await manager.launch(
            project_path=str(repo_root),
            scene="res://demo/main_3d.tscn",
            godot_path=str(godot_bin),
            headless=False,
        )
        managed_pid = manager.managed_pid
        assert info["headless"] is False

        main_capture = await manager.rpc("view.capture_once", timeout=10.0)
        main_cam_pose = main_capture["meta"]["camera_pose"]
        assert "cull_mask" in main_cam_pose

        set_side = await manager.rpc(
            "view.set_config",
            {
                "view_source": "detached_3d",
                "aspect_preset": "portrait_md",
                "camera_mode": "orbit_3d",
                "target_path": "/root/Main3D/Player",
                "preset": "side_right",
                "distance": 6.0,
            },
            timeout=5.0,
        )
        assert set_side["effective_config"]["view_source"] == "detached_3d"
        assert set_side["effective_config"]["width"] == 540
        assert set_side["effective_config"]["height"] == 960
        assert set_side["camera_inheritance"]["cull_mask_matched"] is True
        assert set_side["camera_inheritance"]["environment_matched"] is True
        assert set_side["camera_inheritance"]["attributes_matched"] is True
        assert set_side["camera_inheritance"]["cull_mask"] == main_cam_pose["cull_mask"]

        side_capture = await manager.rpc("view.capture_once", timeout=10.0)
        assert side_capture["width"] == 540
        assert side_capture["height"] == 960
        assert side_capture["meta"]["view_source"] == "detached_3d"
        assert side_capture["meta"]["camera_mode"] == "orbit_3d"
        assert side_capture["meta"]["preset"] == "side_right"
        assert side_capture["meta"]["camera_pose"]["cull_mask"] == main_cam_pose["cull_mask"]
        assert side_capture["meta"]["camera_pose"]["environment_matched"] is True

        side_bytes = base64.b64decode(side_capture["jpeg_base64"])
        side_img = _decode_rgb_jpeg(side_bytes)
        assert side_img.size == (540, 960)
        _assert_non_blank(side_img, "detached_3d side_right")
        side_hash = hashlib.sha256(side_bytes).hexdigest()

        await manager.rpc(
            "view.set_config",
            {"preset": "top"},
            timeout=5.0,
        )
        top_capture = await manager.rpc("view.capture_once", timeout=10.0)
        assert top_capture["width"] == 540
        assert top_capture["height"] == 960
        assert top_capture["meta"]["preset"] == "top"

        top_bytes = base64.b64decode(top_capture["jpeg_base64"])
        top_img = _decode_rgb_jpeg(top_bytes)
        assert top_img.size == (540, 960)
        _assert_non_blank(top_img, "detached_3d top")
        top_hash = hashlib.sha256(top_bytes).hexdigest()
        assert top_hash != side_hash
        assert _mean_abs_diff(side_img, top_img) > 1.0
    finally:
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)


async def test_detached_2d_free_and_follow(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_sessions_dir(monkeypatch, tmp_path)
    manager = GodotSessionManager(ServerConfig(), FrameRingBuffer())
    managed_pid: int | None = None
    try:
        info = await manager.launch(
            project_path=str(repo_root),
            scene="res://demo/main_2d.tscn",
            godot_path=str(godot_bin),
            headless=False,
        )
        managed_pid = manager.managed_pid
        assert info["headless"] is False

        await manager.rpc(
            "view.set_config",
            {
                "view_source": "detached_2d",
                "camera_mode": "free_2d",
                "position": [640.0, 360.0],
                "zoom": 1.0,
                "aspect_preset": "landscape_sd",
            },
            timeout=5.0,
        )
        free_capture = await manager.rpc("view.capture_once", timeout=10.0)
        assert free_capture["width"] == 640
        assert free_capture["height"] == 360
        assert free_capture["meta"]["view_source"] == "detached_2d"
        assert free_capture["meta"]["camera_mode"] == "free_2d"
        assert "canvas_layer_note" in free_capture["meta"]
        assert "CanvasLayer" in free_capture["meta"]["canvas_layer_note"]

        free_bytes = base64.b64decode(free_capture["jpeg_base64"])
        free_img = _decode_rgb_jpeg(free_bytes)
        assert free_img.size == (640, 360)
        _assert_non_blank(free_img, "detached_2d free_2d")

        await manager.rpc(
            "view.set_config",
            {
                "view_source": "detached_2d",
                "camera_mode": "follow_2d",
                "target_path": "/root/Main2D/Player2D",
                "zoom": 1.5,
            },
            timeout=5.0,
        )
        follow_capture = await manager.rpc("view.capture_once", timeout=10.0)
        assert follow_capture["width"] == 640
        assert follow_capture["height"] == 360
        assert follow_capture["meta"]["view_source"] == "detached_2d"
        assert follow_capture["meta"]["camera_mode"] == "follow_2d"
        assert "canvas_layer_note" in follow_capture["meta"]
        cam_pos = follow_capture["meta"]["camera_pose"]["position"]
        assert abs(cam_pos[0] - 420.0) < 2.0
        assert abs(cam_pos[1] - 360.0) < 2.0
        assert abs(follow_capture["meta"]["camera_pose"]["zoom"][0] - 1.5) < 0.01

        follow_bytes = base64.b64decode(follow_capture["jpeg_base64"])
        follow_img = _decode_rgb_jpeg(follow_bytes)
        assert follow_img.size == (640, 360)
        _assert_non_blank(follow_img, "detached_2d follow_2d")
        assert _mean_abs_diff(free_img, follow_img) > 1.0
    finally:
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)


async def test_independent_peek_isolates_agent_look_from_human_stream(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_sessions_dir(monkeypatch, tmp_path)
    buffer = FrameRingBuffer()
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

        await manager.rpc(
            "view.set_config",
            {
                "view_source": "detached_3d",
                "aspect_preset": "portrait_md",
                "camera_mode": "orbit_3d",
                "target_path": "/root/Main3D/Player",
                "preset": "side_right",
            },
            timeout=5.0,
        )
        peek_res = await manager.rpc(
            "view.set_peek",
            {
                "view_source": "detached_3d",
                "aspect_preset": "landscape_sd",
                "camera_mode": "orbit_3d",
                "target_path": "/root/Main3D/Player",
                "preset": "front",
            },
            timeout=5.0,
        )
        assert peek_res["peek_active"] is True

        await manager.set_stream_enabled(True, fps=10)
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline and len(raw_packets) < 2:
            await asyncio.sleep(0.05)
        assert len(raw_packets) >= 2
        for raw in raw_packets:
            frame = decode_gav1(raw)
            assert (frame.width, frame.height) == (640, 360)
            assert frame.meta["peek_active"] is True

        before_look_idx = len(raw_packets)
        agent_capture = await manager.rpc("view.capture_once", timeout=10.0)
        assert agent_capture["width"] == 540
        assert agent_capture["height"] == 960
        assert agent_capture["meta"]["preset"] == "side_right"
        agent_img = _decode_rgb_jpeg(base64.b64decode(agent_capture["jpeg_base64"]))
        assert agent_img.size == (540, 960)
        _assert_non_blank(agent_img, "off-stream agent capture")

        # Keep streaming and confirm zero 540x960 frames leaked onto the human stream.
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline and len(raw_packets) < before_look_idx + 2:
            await asyncio.sleep(0.05)
        assert len(raw_packets) >= before_look_idx + 2
        for raw in raw_packets[before_look_idx:]:
            frame = decode_gav1(raw)
            assert (frame.width, frame.height) == (640, 360), (
                f"Off-stream agent frame leaked into human stream: {frame.width}x{frame.height}"
            )
            assert frame.meta["preset"] == "front"

        clear_res = await manager.rpc("view.clear_peek", {}, timeout=5.0)
        assert clear_res["peek_active"] is False

        after_clear_idx = len(raw_packets)
        deadline = time.monotonic() + 6.0
        snapped_back = False
        while time.monotonic() < deadline:
            if len(raw_packets) > after_clear_idx:
                latest = decode_gav1(raw_packets[-1])
                if (latest.width, latest.height) == (540, 960) and latest.meta["peek_active"] is False:
                    snapped_back = True
                    break
            await asyncio.sleep(0.05)
        assert snapped_back is True, "Live stream did not snap back to 540x960 after view.clear_peek"
    finally:
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)


async def test_resolution_clamping_160_to_1920(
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

        low_cfg = await manager.rpc(
            "view.set_config",
            {"view_source": "detached_3d", "width": 32, "height": 10},
            timeout=5.0,
        )
        assert low_cfg["effective_config"]["width"] == 160
        assert low_cfg["effective_config"]["height"] == 160

        low_cap = await manager.rpc("view.capture_once", timeout=10.0)
        assert (low_cap["width"], low_cap["height"]) == (160, 160)
        low_img = _decode_rgb_jpeg(base64.b64decode(low_cap["jpeg_base64"]))
        assert low_img.size == (160, 160)
        _assert_non_blank(low_img, "clamped 160x160")

        high_cfg = await manager.rpc(
            "view.set_config",
            {"view_source": "detached_3d", "width": 4096, "height": 3000},
            timeout=5.0,
        )
        assert high_cfg["effective_config"]["width"] == 1920
        assert high_cfg["effective_config"]["height"] == 1920

        high_cap = await manager.rpc("view.capture_once", timeout=15.0)
        assert (high_cap["width"], high_cap["height"]) == (1920, 1920)
        high_img = _decode_rgb_jpeg(base64.b64decode(high_cap["jpeg_base64"]))
        assert high_img.size == (1920, 1920)
        _assert_non_blank(high_img, "clamped 1920x1920")
    finally:
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)


class _RecordingSession:
    def __init__(self) -> None:
        self.connected = True
        self.viewer_url: str | None = None
        self.on_frame: Any = None
        self.on_event: Any = None
        self.rpc_calls: list[tuple[str, dict[str, Any] | None]] = []
        self.stream_calls: list[bool] = []
        self.next_result: dict[str, Any] = {}

    @property
    def is_connected(self) -> bool:
        return self.connected

    def set_frame_callback(self, cb: Any) -> None:
        self.on_frame = cb

    def set_event_callback(self, cb: Any) -> None:
        self.on_event = cb

    def set_viewer_url(self, url: str | None) -> None:
        self.viewer_url = url

    async def set_stream_enabled(
        self,
        enabled: bool,
        fps: int = 15,
        jpeg_quality: float = 0.75,
    ) -> None:
        self.stream_calls.append(bool(enabled))

    async def rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        self.rpc_calls.append((method, params))
        if method == "view.set_peek":
            return {"peek_active": True, "human_peek_config": params or {}}
        if method == "view.clear_peek":
            return {"peek_active": False}
        return dict(self.next_result)


async def test_web_server_camera_peek_and_return_to_agent_view() -> None:
    session = _RecordingSession()
    frame_buffer = FrameRingBuffer()
    pause_gate = PauseGate()
    server = ViewerWebServer(ServerConfig(viewer_port=0), session, frame_buffer, pause_gate)  # type: ignore[arg-type]
    await server.start()
    base = f"http://127.0.0.1:{server.port}"
    token = server.viewer_token
    try:
        async with aiohttp.ClientSession() as client:
            async with client.ws_connect(
                f"{base}/ws/viewer?token={token}",
                headers={"Origin": base},
            ) as ws:
                ok_msg = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
                assert ok_msg["type"] == "auth_ok"
                assert ok_msg["peek_active"] is False

                peek_cfg = {"view_source": "detached_3d", "preset": "top"}
                await ws.send_json({"type": "camera_peek", "config": peek_cfg})
                peek_ev = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
                assert peek_ev["type"] == "event"
                assert peek_ev["event"]["method"] == "event.viewer_status"
                assert peek_ev["event"]["params"]["peek_active"] is True
                assert pause_gate.peek_active is True
                assert ("view.set_peek", peek_cfg) in session.rpc_calls

                await ws.send_json({"type": "return_to_agent_view"})
                clear_ev = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
                assert clear_ev["type"] == "event"
                assert clear_ev["event"]["method"] == "event.viewer_status"
                assert clear_ev["event"]["params"]["peek_active"] is False
                assert pause_gate.peek_active is False
                assert ("view.clear_peek", {}) in session.rpc_calls
    finally:
        await server.stop()


async def test_mcp_set_view_and_look_view_override() -> None:
    session = _RecordingSession()
    frame_buffer = FrameRingBuffer()
    pause_gate = PauseGate()
    server = ViewerWebServer(ServerConfig(viewer_port=0), session, frame_buffer, pause_gate)  # type: ignore[arg-type]
    await server.start()
    try:
        buf = io.BytesIO()
        Image.new("RGB", (32, 32), (20, 100, 180)).save(buf, format="JPEG", quality=80)
        jpeg_bytes = buf.getvalue()
        session.next_result = {
            "frame_id": 1,
            "width": 32,
            "height": 32,
            "timestamp_ms": 100,
            "physics_tick": 5,
            "meta": {"view_source": "detached_3d", "preset": "top"},
            "jpeg_base64": base64.b64encode(jpeg_bytes).decode("ascii"),
        }
        mcp = create_mcp_server(session, server, frame_buffer, pause_gate)  # type: ignore[arg-type]

        set_res = await mcp.call_tool(
            "godot_set_view",
            {
                "view_source": "detached_3d",
                "aspect_preset": "portrait_md",
                "camera_mode": "orbit_3d",
                "target_path": "/root/Main3D/Player",
                "preset": "side_right",
            },
        )
        set_blocks = set_res.content if hasattr(set_res, "content") else set_res
        assert set_blocks
        assert session.rpc_calls[-1] == (
            "view.set_config",
            {
                "view_source": "detached_3d",
                "aspect_preset": "portrait_md",
                "camera_mode": "orbit_3d",
                "target_path": "/root/Main3D/Player",
                "preset": "side_right",
            },
        )

        look_res = await mcp.call_tool(
            "godot_look",
            {
                "width": 320,
                "height": 180,
                "view_override": {"view_source": "detached_3d", "preset": "top"},
            },
        )
        look_blocks = look_res.content if hasattr(look_res, "content") else look_res
        assert len(look_blocks) == 2
        assert look_blocks[0].type == "image"
        assert session.rpc_calls[-1] == (
            "view.capture_once",
            {
                "jpeg_quality": 0.75,
                "view_override": {
                    "view_source": "detached_3d",
                    "preset": "top",
                    "width": 320,
                    "height": 180,
                },
            },
        )
    finally:
        await server.stop()


async def test_pause_gate_peek_resets_on_connection_disconnect() -> None:
    session = _RecordingSession()
    frame_buffer = FrameRingBuffer()
    pause_gate = PauseGate()
    server = ViewerWebServer(ServerConfig(viewer_port=0), session, frame_buffer, pause_gate)  # type: ignore[arg-type]
    await server.start()
    base = f"http://127.0.0.1:{server.port}"
    token = server.viewer_token
    try:
        async with aiohttp.ClientSession() as client:
            async with client.ws_connect(
                f"{base}/ws/viewer?token={token}",
                headers={"Origin": base},
            ) as ws:
                ok_msg = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
                assert ok_msg["type"] == "auth_ok"
                assert ok_msg["peek_active"] is False

                await ws.send_json({"type": "camera_peek", "config": {"preset": "top"}})
                peek_ev = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
                assert peek_ev["event"]["method"] == "event.viewer_status"
                assert peek_ev["event"]["params"]["peek_active"] is True
                assert pause_gate.peek_active is True

                session.connected = False
                server.broadcast_event(
                    {"method": "event.connection_status", "params": {"status": "disconnected"}}
                )
                conn_ev = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
                assert conn_ev["event"]["method"] == "event.connection_status"
                assert conn_ev["event"]["params"]["status"] == "disconnected"

                status_ev = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
                assert status_ev["event"]["method"] == "event.viewer_status"
                assert status_ev["event"]["params"]["peek_active"] is False
                assert pause_gate.peek_active is False

            # A newly connected viewer tab must see peek_active: False.
            async with client.ws_connect(
                f"{base}/ws/viewer?token={token}",
                headers={"Origin": base},
            ) as ws2:
                ok_msg2 = await asyncio.wait_for(ws2.receive_json(), timeout=2.0)
                assert ok_msg2["type"] == "auth_ok"
                assert ok_msg2["peek_active"] is False
    finally:
        await server.stop()


class _SlowOrderedSession(_RecordingSession):
    def __init__(self) -> None:
        super().__init__()
        self.active_rpcs = 0
        self.max_concurrent_rpcs = 0
        self.call_order: list[str] = []

    async def rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        self.active_rpcs += 1
        self.max_concurrent_rpcs = max(self.max_concurrent_rpcs, self.active_rpcs)
        self.call_order.append(f"start:{method}")
        self.rpc_calls.append((method, params))
        try:
            if method == "view.set_peek":
                # Make set_peek slower than clear_peek so unserialized calls finish out of order.
                await asyncio.sleep(0.08)
                return {"peek_active": True, "human_peek_config": params or {}}
            if method == "view.clear_peek":
                await asyncio.sleep(0.01)
                return {"peek_active": False}
            return dict(self.next_result)
        finally:
            self.call_order.append(f"end:{method}")
            self.active_rpcs -= 1


async def test_camera_peek_and_return_to_agent_view_are_serialized() -> None:
    session = _SlowOrderedSession()
    frame_buffer = FrameRingBuffer()
    pause_gate = PauseGate()
    server = ViewerWebServer(ServerConfig(viewer_port=0), session, frame_buffer, pause_gate)  # type: ignore[arg-type]
    await server.start()
    base = f"http://127.0.0.1:{server.port}"
    token = server.viewer_token
    try:
        async with aiohttp.ClientSession() as client:
            async with client.ws_connect(
                f"{base}/ws/viewer?token={token}",
                headers={"Origin": base},
            ) as ws:
                ok_msg = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
                assert ok_msg["type"] == "auth_ok"

                await ws.send_json({"type": "camera_peek", "config": {"preset": "top"}})
                await ws.send_json({"type": "return_to_agent_view"})

                ev1 = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
                ev2 = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
                assert ev1["event"]["method"] == "event.viewer_status"
                assert ev2["event"]["method"] == "event.viewer_status"
                assert ev1["event"]["params"]["peek_active"] is True
                assert ev2["event"]["params"]["peek_active"] is False
                assert pause_gate.peek_active is False
                assert session.max_concurrent_rpcs == 1
                assert session.call_order == [
                    "start:view.set_peek",
                    "end:view.set_peek",
                    "start:view.clear_peek",
                    "end:view.clear_peek",
                ]
    finally:
        await server.stop()


async def test_pause_gate_peek_resets_on_session_info() -> None:
    session = _RecordingSession()
    frame_buffer = FrameRingBuffer()
    pause_gate = PauseGate()
    server = ViewerWebServer(ServerConfig(viewer_port=0), session, frame_buffer, pause_gate)  # type: ignore[arg-type]
    await server.start()
    base = f"http://127.0.0.1:{server.port}"
    token = server.viewer_token
    try:
        async with aiohttp.ClientSession() as client:
            async with client.ws_connect(
                f"{base}/ws/viewer?token={token}",
                headers={"Origin": base},
            ) as ws:
                ok_msg = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
                assert ok_msg["type"] == "auth_ok"

                for payload in (
                    {"connected": False, "headless": False, "project_name": "", "renderer": "", "godot_version": ""},
                    {"connected": True, "headless": True, "project_name": "Demo", "renderer": "headless", "godot_version": "4.7.2"},
                ):
                    await ws.send_json({"type": "camera_peek", "config": {"preset": "top"}})
                    peek_ev = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
                    assert peek_ev["event"]["method"] == "event.viewer_status"
                    assert peek_ev["event"]["params"]["peek_active"] is True
                    assert pause_gate.peek_active is True

                    server.broadcast_event({"method": "event.session_info", "params": payload})
                    info_ev = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
                    assert info_ev["event"]["method"] == "event.session_info"
                    status_ev = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
                    assert status_ev["event"]["method"] == "event.viewer_status"
                    assert status_ev["event"]["params"]["peek_active"] is False
                    assert pause_gate.peek_active is False
    finally:
        await server.stop()


async def test_off_stream_look_and_time_control_do_not_pollute_frame_buffer() -> None:
    session = _RecordingSession()
    frame_buffer = FrameRingBuffer()
    pause_gate = PauseGate()
    server = ViewerWebServer(ServerConfig(viewer_port=0), session, frame_buffer, pause_gate)  # type: ignore[arg-type]
    await server.start()
    try:
        buf_seed = io.BytesIO()
        Image.new("RGB", (32, 32), (10, 20, 30)).save(buf_seed, format="JPEG", quality=80)
        seed_frame = Gav1Frame(
            frame_id=100,
            timestamp_ms=1000,
            physics_tick=10,
            width=32,
            height=32,
            meta={"view_source": "main", "peek_active": True},
            jpeg_bytes=buf_seed.getvalue(),
        )
        frame_buffer.push(seed_frame)

        buf_off = io.BytesIO()
        Image.new("RGB", (32, 32), (220, 40, 60)).save(buf_off, format="JPEG", quality=80)
        off_jpeg_b64 = base64.b64encode(buf_off.getvalue()).decode("ascii")
        mcp = create_mcp_server(session, server, frame_buffer, pause_gate)  # type: ignore[arg-type]

        # 1. godot_look with view_override must NOT overwrite shared frame_buffer (even when peek is False).
        session.next_result = {
            "frame_id": 201,
            "width": 32,
            "height": 32,
            "timestamp_ms": 2000,
            "physics_tick": 20,
            "meta": {"view_source": "detached_3d", "preset": "top"},
            "jpeg_base64": off_jpeg_b64,
        }
        look_ov_res = await mcp.call_tool(
            "godot_look",
            {"view_override": {"view_source": "detached_3d", "preset": "top"}},
        )
        look_ov_blocks = look_ov_res.content if hasattr(look_ov_res, "content") else look_ov_res
        assert len(look_ov_blocks) == 2
        assert look_ov_blocks[0].type == "image"
        latest = frame_buffer.latest()
        assert latest is not None and latest.frame_id == 100

        # 2. godot_look without view_override during human Camera Peek must NOT overwrite frame_buffer.
        pause_gate.set_peek(True)
        session.next_result = {
            "frame_id": 202,
            "width": 32,
            "height": 32,
            "timestamp_ms": 2100,
            "physics_tick": 21,
            "meta": {"view_source": "main"},
            "jpeg_base64": off_jpeg_b64,
        }
        look_peek_res = await mcp.call_tool("godot_look", {})
        look_peek_blocks = look_peek_res.content if hasattr(look_peek_res, "content") else look_peek_res
        assert len(look_peek_blocks) == 2
        assert look_peek_blocks[0].type == "image"
        latest = frame_buffer.latest()
        assert latest is not None and latest.frame_id == 100

        # 3. godot_time_control capture_after during human Camera Peek must NOT overwrite frame_buffer.
        session.next_result = {
            "ok": True,
            "paused": True,
            "physics_tick": 25,
            "frame": {
                "frame_id": 203,
                "width": 32,
                "height": 32,
                "timestamp_ms": 2500,
                "physics_tick": 25,
                "meta": {"view_source": "main"},
                "jpeg_base64": off_jpeg_b64,
            },
        }
        tc_res = await mcp.call_tool(
            "godot_time_control",
            {"command": "step_ticks", "ticks": 4, "capture_after": True},
        )
        tc_blocks = tc_res.content if hasattr(tc_res, "content") else tc_res
        assert len(tc_blocks) == 2
        assert tc_blocks[0].type == "image"
        latest = frame_buffer.latest()
        assert latest is not None and latest.frame_id == 100

        # 4. After peek clears, normal godot_look (no override) updates frame_buffer as before.
        pause_gate.set_peek(False)
        session.next_result = {
            "frame_id": 204,
            "width": 32,
            "height": 32,
            "timestamp_ms": 2600,
            "physics_tick": 26,
            "meta": {"view_source": "main"},
            "jpeg_base64": off_jpeg_b64,
        }
        await mcp.call_tool("godot_look", {})
        latest = frame_buffer.latest()
        assert latest is not None and latest.frame_id == 204
    finally:
        await server.stop()
