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
from aiohttp import web
import pytest
from PIL import Image, ImageStat

from godot_livemcp.config import ServerConfig
from godot_livemcp.discovery import is_pid_alive
from godot_livemcp.frame_buffer import FrameRingBuffer
from godot_livemcp.godot_client import GodotRpcError, GodotSessionManager
from godot_livemcp.protocol import MAX_FRAME_BYTES, decode_gav1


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


def _wait_for_manifest(sessions_dir: Path, timeout: float = 20.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if sessions_dir.is_dir():
            for path in sorted(sessions_dir.glob("*.json")):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if (
                    isinstance(data, dict)
                    and isinstance(data.get("pid"), int)
                    and not isinstance(data.get("pid"), bool)
                    and path.name == f"{data['pid']}.json"
                ):
                    return data
        time.sleep(0.05)
    raise AssertionError(f"Timed out waiting for session manifest in {sessions_dir}")


def _wait_for_pid_exit(pid: int | None, timeout: float = 5.0) -> bool:
    if pid is None or pid <= 0:
        return True
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_pid_alive(pid):
            return True
        time.sleep(0.05)
    return not is_pid_alive(pid)


async def test_headless_capture_returns_error_without_deadlock(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_sessions_dir(monkeypatch, tmp_path)
    buffer = FrameRingBuffer()
    manager = GodotSessionManager(ServerConfig(), buffer)
    managed_pid: int | None = None
    try:
        info = await manager.launch(
            project_path=str(repo_root),
            godot_path=str(godot_bin),
            headless=True,
        )
        managed_pid = manager.managed_pid
        assert manager.is_connected is True
        assert managed_pid is not None and managed_pid > 0
        assert info["headless"] is True

        started = time.monotonic()
        with pytest.raises(GodotRpcError) as exc_info:
            await manager.rpc("view.capture_once", timeout=2.0)
        elapsed = time.monotonic() - started

        assert elapsed < 2.0, f"Headless capture blocked too long: {elapsed:.2f}s"
        assert exc_info.value.code == -32020
        assert exc_info.value.rpc_code == "HEADLESS_RENDERING_UNAVAILABLE"
        assert "HEADLESS_RENDERING_UNAVAILABLE" in str(exc_info.value)

        ping = await manager.rpc("ping", timeout=2.0)
        assert ping["pong"] is True
        assert isinstance(ping["physics_tick"], int)
    finally:
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0), (
            f"Managed headless Godot PID {managed_pid} remained alive after stop()"
        )


async def test_windowed_launch_captures_non_blank_main_jpeg_and_streams_gav1(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_sessions_dir(monkeypatch, tmp_path)
    buffer = FrameRingBuffer()
    raw_packets: list[bytes] = []
    events: list[dict[str, Any]] = []

    manager = GodotSessionManager(ServerConfig(), buffer)
    manager.set_frame_callback(raw_packets.append)
    manager.set_event_callback(events.append)

    managed_pid: int | None = None
    try:
        info = await manager.launch(
            project_path=str(repo_root),
            godot_path=str(godot_bin),
            headless=False,
        )
        managed_pid = manager.managed_pid
        assert manager.is_connected is True
        assert info["headless"] is False
        assert managed_pid is not None and is_pid_alive(managed_pid)

        # Idle stream must stay at 0 FPS before enabling.
        await asyncio.sleep(0.3)
        assert len(buffer) == 0
        assert len(raw_packets) == 0

        capture = await manager.rpc(
            "view.capture_once",
            {"jpeg_quality": 0.75},
            timeout=10.0,
        )
        assert isinstance(capture["frame_id"], int) and capture["frame_id"] > 0
        assert capture["width"] > 0 and capture["height"] > 0
        assert isinstance(capture["timestamp_ms"], int)
        assert isinstance(capture["physics_tick"], int)
        assert isinstance(capture["meta"], dict)
        assert capture["meta"]["view_source"] == "main"
        assert "window_minimized" in capture["meta"]

        jpeg_bytes = base64.b64decode(capture["jpeg_base64"])
        with Image.open(io.BytesIO(jpeg_bytes)) as img:
            rgb = img.convert("RGB")
            assert rgb.size == (capture["width"], capture["height"])
            stat = ImageStat.Stat(rgb)
            avg_stddev = sum(stat.stddev) / len(stat.stddev)
            assert avg_stddev > 1.0, f"Captured frame looks blank (stddev={stat.stddev})"

        # Enable streaming at 10 FPS and collect at least 3 GAV1 frames.
        await manager.set_stream_enabled(True, fps=10)
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline and len(buffer) < 3:
            await asyncio.sleep(0.05)

        assert len(buffer) >= 3, f"Expected >= 3 streamed GAV1 frames, got {len(buffer)}"
        assert len(raw_packets) >= 3
        decoded = decode_gav1(raw_packets[-1])
        assert decoded.width > 0 and decoded.height > 0
        assert decoded.meta["view_source"] == "main"
        assert "active_actions" in decoded.meta
        assert "camera_pose" in decoded.meta
        with Image.open(io.BytesIO(decoded.jpeg_bytes)) as stream_img:
            stream_stat = ImageStat.Stat(stream_img.convert("RGB"))
            assert sum(stream_stat.stddev) / 3.0 > 1.0

        # Disable streaming and confirm return to 0 FPS idle.
        await manager.set_stream_enabled(False)
        await asyncio.sleep(0.35)
        count_after_disable = len(buffer)
        await asyncio.sleep(0.6)
        assert len(buffer) == count_after_disable, (
            f"Frames continued arriving after disabling stream: "
            f"{count_after_disable} -> {len(buffer)}"
        )
    finally:
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0), (
            f"Managed windowed Godot PID {managed_pid} remained alive after stop()"
        )


async def test_f5_attach_connect_and_stop_does_not_kill_external_process(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions_dir = _isolate_sessions_dir(monkeypatch, tmp_path)
    env = os.environ.copy()
    env.pop("GODOT_LIVEMCP_DISABLE", None)
    env.pop("GODOT_LIVEMCP_TOKEN", None)
    env["GODOT_LIVEMCP_PORT"] = "0"

    log_dir = tmp_path / "f5_logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    out_file = (log_dir / "stdout.log").open("w", encoding="utf-8")
    err_file = (log_dir / "stderr.log").open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [str(godot_bin), "--path", str(repo_root)],
        cwd=repo_root,
        env=env,
        stdout=out_file,
        stderr=err_file,
    )
    external_godot_pid: int | None = None
    manager = GodotSessionManager(ServerConfig(), FrameRingBuffer())
    try:
        manifest = _wait_for_manifest(sessions_dir, timeout=20.0)
        external_godot_pid = manifest["pid"]
        assert is_pid_alive(external_godot_pid)

        info = await manager.connect(project_path=str(repo_root))
        assert manager.is_connected is True
        assert manager.managed_pid is None
        assert info["pid"] == external_godot_pid

        ping = await manager.rpc("ping", timeout=3.0)
        assert ping["pong"] is True

        capture = await manager.rpc("view.capture_once", timeout=10.0)
        jpeg_bytes = base64.b64decode(capture["jpeg_base64"])
        with Image.open(io.BytesIO(jpeg_bytes)) as img:
            assert img.size[0] > 0 and img.size[1] > 0

        stop_result = await manager.stop(force_kill=False)
        assert stop_result["killed"] is False
        assert manager.is_connected is False
        await asyncio.sleep(0.3)
        assert is_pid_alive(external_godot_pid), (
            "stop(force_kill=False) killed an externally launched F5 Godot process"
        )
    finally:
        await manager.stop(force_kill=False)
        _kill_pid_tree(external_godot_pid)
        _kill_pid_tree(proc.pid)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        out_file.close()
        err_file.close()
        assert _wait_for_pid_exit(external_godot_pid, timeout=5.0)


async def test_stdout_stderr_captured_from_managed_launch(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_sessions_dir(monkeypatch, tmp_path)
    monkeypatch.setenv("GODOT_LIVEMCP_TEST_EMIT_LOGS", "1")
    manager = GodotSessionManager(ServerConfig(), FrameRingBuffer())
    managed_pid: int | None = None
    try:
        await manager.launch(
            project_path=str(repo_root),
            godot_path=str(godot_bin),
            headless=True,
        )
        managed_pid = manager.managed_pid

        deadline = time.monotonic() + 3.0
        logs: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            logs = manager.get_process_logs(since_id=0)
            joined = "\n".join(entry["message"] for entry in logs)
            if "Godot Engine" in joined and "GodotLiveMCP test error" in joined:
                break
            await asyncio.sleep(0.05)

        assert len(logs) > 0, "Expected startup output logs from managed Godot console process"
        stdout_text = "\n".join(e["message"] for e in logs if e["stream"] == "stdout")
        stderr_text = "\n".join(e["message"] for e in logs if e["stream"] == "stderr")
        assert "Godot Engine" in stdout_text, f"Missing Godot banner in stdout logs: {logs!r}"
        assert "GodotLiveMCP test warning" in stderr_text or "GodotLiveMCP test error" in stderr_text, (
            f"Missing Godot stderr output in logs: {logs!r}"
        )

        last_id = max(entry["id"] for entry in logs)
        assert manager.get_process_logs(since_id=last_id) == []
    finally:
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)


async def test_launch_cancellation_cleans_up_process_and_drain_tasks(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions_dir = _isolate_sessions_dir(monkeypatch, tmp_path)
    manager = GodotSessionManager(ServerConfig(), FrameRingBuffer())
    launch_task = asyncio.create_task(
        manager.launch(
            project_path=str(repo_root),
            godot_path=str(godot_bin),
            headless=True,
        )
    )
    wrapper_pid: int | None = None
    manifest_pid: int | None = None
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and manager._managed_wrapper_pid is None:
            await asyncio.sleep(0.01)
        wrapper_pid = manager._managed_wrapper_pid
        assert wrapper_pid is not None and wrapper_pid > 0

        launch_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await launch_task

        if sessions_dir.is_dir():
            for path in sessions_dir.glob("*.json"):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(data, dict) and isinstance(data.get("pid"), int):
                        manifest_pid = data["pid"]
                except (OSError, json.JSONDecodeError):
                    pass

        assert manager._managed_proc is None
        assert manager._stdout_task is None
        assert manager._stderr_task is None
        assert _wait_for_pid_exit(wrapper_pid, timeout=5.0), (
            f"Wrapper PID {wrapper_pid} leaked after launch() cancellation"
        )
        assert _wait_for_pid_exit(manifest_pid, timeout=5.0), (
            f"Godot PID {manifest_pid} leaked after launch() cancellation"
        )
    finally:
        if not launch_task.done():
            launch_task.cancel()
            try:
                await launch_task
            except (asyncio.CancelledError, Exception):
                pass
        await manager.stop(force_kill=True)
        _kill_pid_tree(manifest_pid)
        _kill_pid_tree(wrapper_pid)


async def test_open_and_authenticate_cancellation_closes_client_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth_received = asyncio.Event()
    created_sessions: list[aiohttp.ClientSession] = []
    real_client_session = aiohttp.ClientSession

    def _tracking_session(*args: Any, **kwargs: Any) -> aiohttp.ClientSession:
        sess = real_client_session(*args, **kwargs)
        created_sessions.append(sess)
        return sess

    monkeypatch.setattr(aiohttp, "ClientSession", _tracking_session)

    async def ws_handler(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.receive()
        auth_received.set()
        await asyncio.sleep(10.0)
        return ws

    app = web.Application()
    app.router.add_get("/", ws_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    assert site._server is not None
    port = site._server.sockets[0].getsockname()[1]

    manager = GodotSessionManager(ServerConfig(), FrameRingBuffer())
    auth_task = asyncio.create_task(
        manager._open_and_authenticate(
            port=port,
            token="test-token",
            manifest=None,
            force_takeover=False,
            managed=False,
            timeout=10.0,
        )
    )
    try:
        await asyncio.wait_for(auth_received.wait(), timeout=3.0)
        auth_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await auth_task

        assert len(created_sessions) == 1
        assert created_sessions[0].closed is True, (
            "aiohttp.ClientSession leaked when _open_and_authenticate() was cancelled"
        )
    finally:
        await manager.stop()
        await runner.cleanup()


async def test_ws_connect_enforces_max_frame_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded_max_msg_sizes: list[int | None] = []
    real_ws_connect = aiohttp.ClientSession.ws_connect

    async def _recording_ws_connect(
        self: aiohttp.ClientSession,
        *args: Any,
        **kwargs: Any,
    ) -> aiohttp.ClientWebSocketResponse:
        recorded_max_msg_sizes.append(kwargs.get("max_msg_size"))
        return await real_ws_connect(self, *args, **kwargs)

    monkeypatch.setattr(aiohttp.ClientSession, "ws_connect", _recording_ws_connect)

    async def ws_handler(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        msg = await ws.receive_json()
        await ws.send_json(
            {
                "jsonrpc": "2.0",
                "id": msg["id"],
                "result": {"authenticated": True, "godot_version": "4.7.2.stable"},
            }
        )
        await ws.receive()
        return ws

    app = web.Application()
    app.router.add_get("/", ws_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    assert site._server is not None
    port = site._server.sockets[0].getsockname()[1]

    manager = GodotSessionManager(ServerConfig(), FrameRingBuffer())
    try:
        info = await manager._open_and_authenticate(
            port=port,
            token="test-token",
            manifest=None,
            force_takeover=False,
            managed=False,
            timeout=5.0,
        )
        assert info["port"] == port
        assert recorded_max_msg_sizes == [MAX_FRAME_BYTES]
        assert MAX_FRAME_BYTES == 16 * 1024 * 1024
    finally:
        await manager.stop()
        await runner.cleanup()


async def test_stale_capture_response_dropped_across_force_takeover(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions_dir = _isolate_sessions_dir(monkeypatch, tmp_path)
    env = os.environ.copy()
    env.pop("GODOT_LIVEMCP_DISABLE", None)
    env.pop("GODOT_LIVEMCP_TOKEN", None)
    env["GODOT_LIVEMCP_PORT"] = "0"

    log_dir = tmp_path / "takeover_logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    out_file = (log_dir / "stdout.log").open("w", encoding="utf-8")
    err_file = (log_dir / "stderr.log").open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [str(godot_bin), "--path", str(repo_root)],
        cwd=repo_root,
        env=env,
        stdout=out_file,
        stderr=err_file,
    )
    godot_pid: int | None = None
    try:
        manifest = _wait_for_manifest(sessions_dir, timeout=20.0)
        godot_pid = manifest["pid"]
        url = f"ws://127.0.0.1:{manifest['port']}"
        token = manifest["token"]

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            ws1 = await session.ws_connect(url, max_msg_size=MAX_FRAME_BYTES)
            await ws1.send_json(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "auth",
                    "params": {
                        "token": token,
                        "client_name": "client-a",
                        "protocol_version": 1,
                    },
                }
            )
            r1 = await asyncio.wait_for(ws1.receive_json(), timeout=3.0)
            assert r1["result"]["authenticated"] is True

            # Pre-open ws2 so takeover lands immediately after ws1 queues captures.
            ws2 = await session.ws_connect(url, max_msg_size=MAX_FRAME_BYTES)
            for req_id in range(101, 106):
                await ws1.send_json(
                    {"jsonrpc": "2.0", "id": req_id, "method": "view.capture_once"}
                )
            await ws2.send_json(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "auth",
                    "params": {
                        "token": token,
                        "client_name": "client-b",
                        "protocol_version": 1,
                        "force_takeover": True,
                    },
                }
            )
            r2 = await asyncio.wait_for(ws2.receive_json(), timeout=3.0)
            assert r2["result"]["authenticated"] is True

            # Send ping with id=200 and ensure none of client-a's stale capture IDs leak onto ws2.
            await ws2.send_json({"jsonrpc": "2.0", "id": 200, "method": "ping"})
            deadline = time.monotonic() + 0.6
            received_ids: list[Any] = []
            while time.monotonic() < deadline:
                remaining = max(0.05, deadline - time.monotonic())
                try:
                    msg = await asyncio.wait_for(ws2.receive(), timeout=remaining)
                except asyncio.TimeoutError:
                    break
                if msg.type == aiohttp.WSMsgType.TEXT:
                    payload = json.loads(msg.data)
                    received_ids.append(payload.get("id"))
                    assert payload.get("id") not in range(101, 106), (
                        f"Stale client-a capture leaked to client-b: {payload!r}"
                    )
                    assert "jpeg_base64" not in str(payload), (
                        f"Stale JPEG payload leaked to client-b: {payload!r}"
                    )
            assert 200 in received_ids

            await ws2.close()
            await ws1.close()
    finally:
        _kill_pid_tree(godot_pid)
        _kill_pid_tree(proc.pid)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        out_file.close()
        err_file.close()
        assert _wait_for_pid_exit(godot_pid, timeout=5.0)
