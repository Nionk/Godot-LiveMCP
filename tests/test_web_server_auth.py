from __future__ import annotations

import asyncio
import base64
import io
import json
import socket
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from PIL import Image

from godot_livemcp.config import ServerConfig
from godot_livemcp.discovery import SessionManifest
from godot_livemcp.frame_buffer import FrameRingBuffer
from godot_livemcp.pause_gate import PauseGate
from godot_livemcp.protocol import Gav1Frame, decode_gav1, encode_gav1
from godot_livemcp.mcp_server import create_mcp_server
from godot_livemcp.web_server import ViewerWebServer


def _make_jpeg(color: tuple[int, int, int] = (32, 120, 210), size: tuple[int, int] = (64, 48)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def _make_frame(frame_id: int = 1, color: tuple[int, int, int] = (32, 120, 210)) -> Gav1Frame:
    jpeg = _make_jpeg(color=color)
    return Gav1Frame(
        frame_id=frame_id,
        timestamp_ms=1000 + frame_id * 33,
        physics_tick=frame_id * 2,
        width=64,
        height=48,
        meta={"view_source": "main", "camera_mode": "game_camera"},
        jpeg_bytes=jpeg,
    )


class FakeSessionManager:
    def __init__(self, *, connected: bool = True) -> None:
        self.connected = connected
        self.stream_calls: list[bool] = []
        self.viewer_url: str | None = None
        self.on_frame: Any = None
        self.on_event: Any = None
        self.rpc_result: dict[str, Any] = {}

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
        return dict(self.rpc_result)

    async def launch(self, **kwargs: Any) -> dict[str, Any]:
        self.connected = True
        return {"connected": True, "viewer_url": self.viewer_url}

    async def connect(self, **kwargs: Any) -> dict[str, Any]:
        self.connected = True
        return {"connected": True, "viewer_url": self.viewer_url}

    async def stop(self, force_kill: bool = False) -> dict[str, Any]:
        self.connected = False
        return {"stopped": True, "connected": False}


async def _start_server(
    *,
    viewer_port: int = 0,
    public_mjpg: bool = False,
    connected: bool = True,
) -> tuple[ViewerWebServer, FakeSessionManager, FrameRingBuffer, PauseGate]:
    config = ServerConfig(viewer_port=viewer_port, public_mjpg=public_mjpg)
    frame_buffer = FrameRingBuffer()
    pause_gate = PauseGate()
    session = FakeSessionManager(connected=connected)
    server = ViewerWebServer(config, session, frame_buffer, pause_gate)  # type: ignore[arg-type]
    await server.start()
    return server, session, frame_buffer, pause_gate


async def test_ws_and_api_reject_missing_or_wrong_token_and_bad_origin() -> None:
    server, _session, frame_buffer, _pause_gate = await _start_server()
    frame_buffer.push(_make_frame(1))
    base = f"http://127.0.0.1:{server.port}"
    token = server.viewer_token
    evil_origin = {"Origin": "https://evil.example"}

    try:
        async with aiohttp.ClientSession() as client:
            for path in ("/api/snapshot", "/stream.mjpg"):
                async with client.get(f"{base}{path}") as resp:
                    assert resp.status == 401
                async with client.get(f"{base}{path}?token=wrong") as resp:
                    assert resp.status == 401
                async with client.get(
                    f"{base}{path}",
                    headers={"Authorization": "Bearer wrong"},
                ) as resp:
                    assert resp.status == 401
                async with client.get(
                    f"{base}{path}?token={token}",
                    headers=evil_origin,
                ) as resp:
                    assert resp.status == 403

            async with client.post(f"{base}/api/clip") as resp:
                assert resp.status == 401
            async with client.post(f"{base}/api/clip?token=wrong") as resp:
                assert resp.status == 401
            async with client.post(
                f"{base}/api/clip",
                headers={"Authorization": f"Bearer {token}", **evil_origin},
            ) as resp:
                assert resp.status == 403

            # Plain HTTP request without token or WS upgrade must be rejected with 401.
            async with client.get(f"{base}/ws/viewer") as resp:
                assert resp.status == 401

            # Wrong query token on /ws/viewer returns 401 before upgrade.
            with pytest.raises(aiohttp.WSServerHandshakeError) as exc_wrong:
                async with client.ws_connect(f"{base}/ws/viewer?token=wrong"):
                    pass
            assert exc_wrong.value.status == 401

            # Evil Origin on /ws/viewer returns 403 even with valid token.
            with pytest.raises(aiohttp.WSServerHandshakeError) as exc_origin:
                async with client.ws_connect(
                    f"{base}/ws/viewer?token={token}",
                    headers=evil_origin,
                ):
                    pass
            assert exc_origin.value.status == 403

            # Evil Host header on /ws/viewer returns 403.
            with pytest.raises(aiohttp.WSServerHandshakeError) as exc_host:
                async with client.ws_connect(
                    f"{base}/ws/viewer?token={token}",
                    headers={"Host": f"evil.example:{server.port}"},
                ):
                    pass
            assert exc_host.value.status == 403

            # Missing query token + pre-auth command closes with 4001.
            async with client.ws_connect(f"{base}/ws/viewer") as ws:
                await ws.send_json({"type": "ping"})
                msg = await asyncio.wait_for(ws.receive(), timeout=2.0)
                assert msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED)
                assert ws.close_code == 4001

            # Missing query token + wrong first-frame auth closes with 4001.
            async with client.ws_connect(f"{base}/ws/viewer") as ws:
                await ws.send_json({"type": "auth", "token": "bad-token"})
                msg = await asyncio.wait_for(ws.receive(), timeout=2.0)
                assert msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED)
                assert ws.close_code == 4001

            # Static traversal must not leak repository files.
            async with client.get(f"{base}/../pyproject.toml") as resp:
                assert resp.status in (403, 404)

            # Null byte path must return 400/403 (never 500).
            async with client.get(f"{base}/%00") as resp:
                assert resp.status in (400, 403, 404)

            # /api/clip must reject bool and non-finite numeric parameters with 400 (never 500).
            for raw_body in (
                '{"fps": true}',
                '{"seconds": true}',
                '{"fps": Infinity}',
                '{"seconds": NaN}',
                '{"fps": "Infinity"}',
            ):
                async with client.post(
                    f"{base}/api/clip",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                    },
                    data=raw_body,
                ) as resp:
                    assert resp.status == 400, f"Expected 400 for {raw_body}, got {resp.status}"

            async with client.get(f"{base}/") as resp:
                assert resp.status == 200
                text = await resp.text()
                assert "<canvas" in text
    finally:
        await server.stop()


async def test_ws_accepts_query_or_first_frame_auth_token() -> None:
    server, session, frame_buffer, _pause_gate = await _start_server()
    frame = _make_frame(7)
    frame_buffer.push(frame)
    raw_frame = encode_gav1(frame)
    base = f"http://127.0.0.1:{server.port}"
    token = server.viewer_token

    try:
        assert session.viewer_url == f"http://127.0.0.1:{server.port}/"
        assert server.viewer_token not in (session.viewer_url or "")

        async with aiohttp.ClientSession() as client:
            async with client.get(
                f"{base}/api/snapshot",
                headers={"Authorization": f"Bearer {token}"},
            ) as snap_resp:
                assert snap_resp.status == 200
                assert snap_resp.content_type == "image/jpeg"
                assert await snap_resp.read() == frame.jpeg_bytes

            async with client.post(
                f"{base}/api/clip",
                headers={"Authorization": f"Bearer {token}"},
                json={"format": "webp", "fps": 10, "seconds": 1},
            ) as clip_resp:
                assert clip_resp.status == 200
                assert clip_resp.content_type == "image/webp"
                clip_bytes = await clip_resp.read()
                assert clip_bytes[:4] == b"RIFF"

            async with client.ws_connect(
                f"{base}/ws/viewer?token={token}",
                headers={"Origin": f"http://127.0.0.1:{server.port}"},
            ) as ws_query:
                ok_msg = await asyncio.wait_for(ws_query.receive_json(), timeout=2.0)
                assert ok_msg["type"] == "auth_ok"
                assert session.stream_calls == [True]

                async with client.ws_connect(
                    f"http://localhost:{server.port}/ws/viewer",
                    headers={"Origin": f"http://localhost:{server.port}"},
                ) as ws_frame:
                    await ws_frame.send_json({"type": "auth", "token": token})
                    ok_msg2 = await asyncio.wait_for(ws_frame.receive_json(), timeout=2.0)
                    assert ok_msg2["type"] == "auth_ok"
                    assert session.stream_calls == [True]

                    server.broadcast_frame(raw_frame)
                    bin1 = await asyncio.wait_for(ws_query.receive(), timeout=2.0)
                    bin2 = await asyncio.wait_for(ws_frame.receive(), timeout=2.0)
                    assert bin1.type == aiohttp.WSMsgType.BINARY
                    assert bin2.type == aiohttp.WSMsgType.BINARY
                    assert bin1.data == raw_frame
                    assert bin2.data == raw_frame

                # First WS is still open, so streaming remains enabled.
                await asyncio.sleep(0.05)
                assert session.stream_calls == [True]

            # All clients disconnected: 0 FPS idle.
            deadline = asyncio.get_running_loop().time() + 2.0
            while session.stream_calls != [True, False] and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.02)
            assert session.stream_calls == [True, False]
    finally:
        await server.stop()


async def test_public_mjpg_flag_allows_unauthenticated_stream() -> None:
    server, session, frame_buffer, _pause_gate = await _start_server(public_mjpg=True)
    frame1 = _make_frame(1, color=(20, 180, 90))
    frame2 = _make_frame(2, color=(220, 60, 40))
    frame_buffer.push(frame1)
    base = f"http://127.0.0.1:{server.port}"

    try:
        async with aiohttp.ClientSession() as client:
            # Origin validation still applies even with public_mjpg=True.
            async with client.get(
                f"{base}/stream.mjpg",
                headers={"Origin": "https://evil.example"},
            ) as resp:
                assert resp.status == 403

            # WebSocket and API routes remain token-protected.
            async with client.get(f"{base}/api/snapshot") as resp:
                assert resp.status == 401
            async with client.post(f"{base}/api/clip") as resp:
                assert resp.status == 401
            with pytest.raises(aiohttp.WSServerHandshakeError) as exc_wrong:
                async with client.ws_connect(f"{base}/ws/viewer?token=wrong"):
                    pass
            assert exc_wrong.value.status == 401

            async with client.ws_connect(f"{base}/ws/viewer") as ws:
                await ws.send_json({"type": "ping"})
                msg = await asyncio.wait_for(ws.receive(), timeout=2.0)
                assert ws.close_code == 4001 or msg.type in (
                    aiohttp.WSMsgType.CLOSE,
                    aiohttp.WSMsgType.CLOSED,
                )

            # Unauthenticated /stream.mjpg works on localhost.
            async with client.get(f"{base}/stream.mjpg") as stream_resp:
                assert stream_resp.status == 200
                assert "multipart/x-mixed-replace" in stream_resp.headers["Content-Type"]
                chunk1 = await asyncio.wait_for(stream_resp.content.read(4096), timeout=2.0)
                assert b"--frame\r\n" in chunk1
                assert b"Content-Type: image/jpeg" in chunk1
                assert session.stream_calls == [True]

                server.broadcast_frame(encode_gav1(frame2))
                await asyncio.sleep(0.05)

            deadline = asyncio.get_running_loop().time() + 2.0
            while session.stream_calls != [True, False] and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.02)
            assert session.stream_calls == [True, False]
    finally:
        await server.stop()


async def test_viewer_port_fallback_when_busy() -> None:
    blocker: socket.socket | None = None
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 8765))
        sock.listen(1)
        blocker = sock
    except OSError:
        # Port 8765 is already occupied by another process on the host.
        sock.close()

    server: ViewerWebServer | None = None
    try:
        server, _session, _frame_buffer, _pause_gate = await _start_server(viewer_port=8765)
        assert server.port != 8765
        assert server.port > 0
        assert server.viewer_url == f"http://127.0.0.1:{server.port}/?token={server.viewer_token}"
        async with aiohttp.ClientSession() as client:
            async with client.get(f"http://127.0.0.1:{server.port}/") as resp:
                assert resp.status == 200
    finally:
        if server is not None:
            await server.stop()
        if blocker is not None:
            blocker.close()


async def test_godot_look_returns_image_and_metadata_and_sessions_hide_token(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    server, session, frame_buffer, pause_gate = await _start_server()
    jpeg = _make_jpeg(color=(10, 90, 200))
    session.rpc_result = {
        "frame_id": 42,
        "width": 64,
        "height": 48,
        "timestamp_ms": 123456,
        "physics_tick": 99,
        "meta": {"view_source": "main", "camera_mode": "game_camera"},
        "jpeg_base64": base64.b64encode(jpeg).decode("ascii"),
    }

    fake_manifest = SessionManifest(
        schema_version=1,
        pid=1234,
        port=18765,
        token="super-secret-session-token",
        project_name="Demo",
        project_path=str(tmp_path),
        godot_version="4.7.2.stable",
        renderer="gl_compatibility",
        headless=False,
        status="listening",
        connected_client_name=None,
        viewer_url=None,
        started_at_ms=1,
        updated_at_ms=2,
        manifest_path=tmp_path / "1234.json",
    )
    monkeypatch.setattr(
        "godot_livemcp.mcp_server.list_live_sessions",
        lambda prune_stale=True: [fake_manifest],
    )

    try:
        mcp = create_mcp_server(session, server, frame_buffer, pause_gate)  # type: ignore[arg-type]
        look_res = await mcp.call_tool("godot_look", {"jpeg_quality": 0.8})
        blocks = look_res.content if hasattr(look_res, "content") else look_res
        assert len(blocks) == 2
        assert blocks[0].type == "image"
        assert blocks[0].mime_type == "image/jpeg"
        assert base64.b64decode(blocks[0].data) == jpeg
        assert blocks[1].type == "text"
        meta = json.loads(blocks[1].text)
        assert meta["frame_id"] == 42
        assert "jpeg_base64" not in meta
        assert frame_buffer.latest() is not None

        list_res = await mcp.call_tool("godot_list_sessions", {})
        list_blocks = list_res.content if hasattr(list_res, "content") else list_res
        payload = json.loads(list_blocks[0].text)
        assert payload["count"] == 1
        assert "token" not in payload["sessions"][0]
        assert "super-secret-session-token" not in list_blocks[0].text
    finally:
        await server.stop()


async def test_disconnect_during_reconnect_keeps_stream_disabled_0fps() -> None:
    server, session, _frame_buffer, _pause_gate = await _start_server(connected=True)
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
                assert session.stream_calls == [True]

                # Simulate Godot dropping connection while viewer is still attached.
                session.connected = False
                server.broadcast_event(
                    {"method": "event.connection_status", "params": {"status": "reconnecting"}}
                )
                ev = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
                assert ev["type"] == "event"

            # Last viewer disconnected while Godot is disconnected: disable must still fire.
            deadline = asyncio.get_running_loop().time() + 2.0
            while session.stream_calls != [True, False] and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.02)
            assert session.stream_calls == [True, False]
            assert server.has_stream_clients is False

            # When Godot reconnects with zero viewers attached, reconcile must keep stream False.
            session.connected = True
            server.broadcast_event(
                {"method": "event.connection_status", "params": {"status": "connected"}}
            )
            deadline = asyncio.get_running_loop().time() + 2.0
            while len(session.stream_calls) < 3 and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.02)
            assert session.stream_calls == [True, False, False]
    finally:
        await server.stop()


async def test_ws_burst_drops_oldest_frames_with_bounded_queue_and_tasks() -> None:
    server, _session, _frame_buffer, _pause_gate = await _start_server(connected=True)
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
                assert len(server._ws_clients) == 1
                client_state = next(iter(server._ws_clients.values()))

                orig_send_bytes = client_state.ws.send_bytes
                in_flight = asyncio.Event()
                release = asyncio.Event()
                paused_once = False

                async def gated_send_bytes(data: bytes) -> None:
                    nonlocal paused_once
                    if not paused_once:
                        paused_once = True
                        in_flight.set()
                        await release.wait()
                    await orig_send_bytes(data)

                client_state.ws.send_bytes = gated_send_bytes  # type: ignore[method-assign]

                server.broadcast_frame(encode_gav1(_make_frame(1)))
                await asyncio.wait_for(in_flight.wait(), timeout=2.0)

                for frame_id in range(2, 21):
                    server.broadcast_frame(encode_gav1(_make_frame(frame_id)))

                assert len(server._bg_tasks) == 0
                assert len(client_state.frame_queue) == 2
                queued_ids = [decode_gav1(raw).frame_id for raw in client_state.frame_queue]
                assert queued_ids == [19, 20]

                release.set()

                received_ids: list[int] = []
                for _ in range(3):
                    msg = await asyncio.wait_for(ws.receive(), timeout=2.0)
                    assert msg.type == aiohttp.WSMsgType.BINARY
                    received_ids.append(decode_gav1(msg.data).frame_id)
                assert received_ids == [1, 19, 20]
    finally:
        await server.stop()
