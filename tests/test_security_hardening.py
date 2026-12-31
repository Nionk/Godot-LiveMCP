from __future__ import annotations

import asyncio
import base64
import hashlib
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
from PIL import Image

from godot_livemcp.config import GodotNotFoundError, ServerConfig, find_godot_binary
from godot_livemcp.discovery import SessionManifest, is_pid_alive, list_live_sessions
from godot_livemcp.frame_buffer import FrameRingBuffer
from godot_livemcp.godot_client import (
    GodotClientError,
    GodotRpcError,
    GodotSessionManager,
)
from godot_livemcp.mcp_server import create_mcp_server
from godot_livemcp.pause_gate import PauseGate
from godot_livemcp.protocol import Gav1Frame
from godot_livemcp.web_server import ViewerWebServer


def _make_jpeg(color: tuple[int, int, int] = (20, 120, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 24), color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def _make_frame() -> Gav1Frame:
    return Gav1Frame(
        frame_id=1,
        timestamp_ms=1000,
        physics_tick=1,
        width=32,
        height=24,
        meta={"view_source": "main"},
        jpeg_bytes=_make_jpeg(),
    )


def _create_security_probe_project(
    repo_root: Path,
    tmp_path: Path,
    *,
    allow_call_method: bool = False,
) -> Path:
    import shutil

    proj = tmp_path / "sec_probe_proj"
    shutil.copytree(repo_root / "addons" / "godot_livemcp", proj / "addons" / "godot_livemcp")

    (proj / "main.gd").write_text(
        """extends Node

var safe_value: int = 42

func ping_safe(x: int) -> int:
\treturn x + 1
""",
        encoding="utf-8",
    )
    (proj / "main.tscn").write_text(
        """[gd_scene load_steps=2 format=3]

[ext_resource type="Script" path="res://main.gd" id="1"]

[node name="Main" type="Node"]
script = ExtResource("1")
""",
        encoding="utf-8",
    )
    allow_line = "security/allow_call_method=true\n" if allow_call_method else ""
    (proj / "project.godot").write_text(
        f"""config_version=5

[application]
config/name="SecurityProbe"
run/main_scene="res://main.tscn"
config/features=PackedStringArray("4.4", "GL Compatibility")

[autoload]
GodotLiveMCP="*res://addons/godot_livemcp/runtime/bridge_entry.gd"

[godot_livemcp]
{allow_line}""",
        encoding="utf-8",
    )
    return proj


# ---------------------------------------------------------------------------
# SEC-1: godot_launch binary, scene, and extra_args validation
# ---------------------------------------------------------------------------


def test_find_godot_binary_rejects_arbitrary_non_godot_executable() -> None:
    with pytest.raises(GodotNotFoundError):
        find_godot_binary(sys.executable)


async def test_launch_rejects_arbitrary_binary_unsafe_scene_and_unsafe_extra_args(
    repo_root: Path,
    godot_bin: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawned = False

    async def _fail_if_spawned(*args: Any, **kwargs: Any) -> Any:
        nonlocal spawned
        spawned = True
        raise AssertionError("create_subprocess_exec must not be called for rejected inputs")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fail_if_spawned)

    session = GodotSessionManager(ServerConfig(), FrameRingBuffer())
    try:
        # Arbitrary binary (Python interpreter) must be rejected before spawn.
        with pytest.raises((GodotNotFoundError, GodotClientError)):
            await session.launch(project_path=str(repo_root), godot_path=sys.executable)
        assert not spawned

        # Unsafe scene paths must be rejected before spawn.
        for bad_scene in (
            "res://../escape.tscn",
            "C:/temp/evil.tscn",
            "res://demo/main_3d.gd",
            "res://demo\\main_3d.tscn",
        ):
            with pytest.raises(GodotClientError):
                await session.launch(
                    project_path=str(repo_root),
                    godot_path=str(godot_bin),
                    scene=bad_scene,
                )
            assert not spawned

        # Dangerous extra_args must be rejected by default.
        for bad_args in (
            ["--script", "evil.gd"],
            ["-s", "evil.gd"],
            ["--main-pack", "evil.pck"],
            ["--editor"],
            ["--user-data-dir", "C:/tmp/x"],
            ["--unknown-flag"],
            ["positional_arg"],
        ):
            with pytest.raises(GodotClientError):
                await session.launch(
                    project_path=str(repo_root),
                    godot_path=str(godot_bin),
                    extra_args=bad_args,
                )
            assert not spawned
    finally:
        await session.stop()


# ---------------------------------------------------------------------------
# SEC-3 & SEC-5 (HTTP/CSP): viewer_token hidden from MCP, one-time code, CSP
# ---------------------------------------------------------------------------


class _FakeSession:
    def __init__(self, active_token: str = "a" * 64) -> None:
        self.connected = True
        self.viewer_url: str | None = None
        self.active_session_token: str | None = active_token
        self.rpc_result: dict[str, Any] = {}

    @property
    def is_connected(self) -> bool:
        return self.connected

    def set_frame_callback(self, cb: Any) -> None:
        pass

    def set_event_callback(self, cb: Any) -> None:
        pass

    def set_viewer_url(self, url: str | None) -> None:
        self.viewer_url = url

    async def set_stream_enabled(self, enabled: bool, fps: int = 30, jpeg_quality: float = 0.75) -> None:
        pass

    async def rpc(self, method: str, params: dict[str, Any] | None = None, timeout: float = 10.0) -> dict[str, Any]:
        return dict(self.rpc_result)

    async def launch(self, **kwargs: Any) -> dict[str, Any]:
        return {"connected": True, "viewer_url": self.viewer_url}

    async def connect(self, **kwargs: Any) -> dict[str, Any]:
        return {"connected": True, "viewer_url": self.viewer_url}

    async def stop(self, force_kill: bool = False) -> dict[str, Any]:
        return {"stopped": True, "connected": False}


async def test_viewer_token_never_leaks_in_mcp_outputs_and_onetime_code_and_csp_work(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cfg = ServerConfig(viewer_port=0)
    fb = FrameRingBuffer()
    fb.push(_make_frame())
    pg = PauseGate()
    session = _FakeSession(active_token="b" * 64)
    server = ViewerWebServer(cfg, session, fb, pg)  # type: ignore[arg-type]
    await server.start()

    try:
        token = server.viewer_token
        public_url = f"http://127.0.0.1:{server.port}/"

        # Manifest / session viewer_url must be sanitized (no viewer_token).
        assert session.viewer_url == public_url
        assert token not in (session.viewer_url or "")

        # Prepare fake RPC payloads for MCP tools.
        jpeg_b64 = base64.b64encode(_make_jpeg()).decode("ascii")
        session.rpc_result = {
            "frame_id": 1,
            "width": 32,
            "height": 24,
            "timestamp_ms": 1000,
            "physics_tick": 1,
            "meta": {"view_source": "main"},
            "jpeg_base64": jpeg_b64,
            "frames": [
                {
                    "frame_id": 1,
                    "width": 32,
                    "height": 24,
                    "timestamp_ms": 1000,
                    "physics_tick": 1,
                    "label": "f1",
                    "jpeg_base64": jpeg_b64,
                }
            ],
            "frame": {
                "frame_id": 1,
                "width": 32,
                "height": 24,
                "timestamp_ms": 1000,
                "physics_tick": 1,
                "jpeg_base64": jpeg_b64,
            },
            "ok": True,
            "paused": False,
        }

        # Manifest with a legacy tokenized viewer_url must still be scrubbed by godot_list_sessions.
        fake_manifest = SessionManifest(
            schema_version=1,
            pid=9999,
            port=18765,
            token="c" * 64,
            project_name="Demo",
            project_path=str(tmp_path),
            godot_version="4.7.2.stable",
            renderer="gl_compatibility",
            headless=False,
            status="connected",
            connected_client_name="test",
            viewer_url=f"http://127.0.0.1:{server.port}/?token={token}",
            started_at_ms=1,
            updated_at_ms=2,
            manifest_path=tmp_path / "9999.json",
        )
        monkeypatch.setattr(
            "godot_livemcp.mcp_server.list_live_sessions",
            lambda prune_stale=True: [fake_manifest],
        )

        opened_urls: list[str] = []
        monkeypatch.setattr("godot_livemcp.web_server._find_app_browser", lambda: None)
        monkeypatch.setattr(
            "godot_livemcp.web_server.webbrowser.open",
            lambda url, new=1: opened_urls.append(url) or True,
        )

        mcp = create_mcp_server(session, server, fb, pg)  # type: ignore[arg-type]

        for tool_name, tool_args in (
            ("godot_list_sessions", {}),
            ("godot_launch", {"project_path": str(tmp_path)}),
            ("godot_connect", {}),
            ("godot_look", {}),
            ("godot_run_sequence", {"steps": [{"type": "wait", "duration_ticks": 1}]}),
            ("godot_time_control", {"command": "step_ticks", "ticks": 1, "capture_after": True}),
            ("godot_capture_burst", {"count": 2, "interval_ms": 0}),
            ("godot_open_viewer", {}),
        ):
            res = await mcp.call_tool(tool_name, tool_args)
            blocks = res.content if hasattr(res, "content") else res
            text_blob = "\n".join(getattr(b, "text", "") for b in blocks if getattr(b, "type", "") == "text")
            assert token not in text_blob, f"{tool_name} leaked viewer_token!"
            assert "?token=" not in text_blob, f"{tool_name} leaked ?token= query!"
            assert "?code=" not in text_blob, f"{tool_name} leaked ?code= query!"

        # Browser must have been opened with a one-time ?code= URL (NOT ?token=).
        assert len(opened_urls) == 1
        login_url = opened_urls[0]
        assert login_url.startswith(f"{public_url}?code=")
        assert token not in login_url

        # Test one-time code exchange -> HttpOnly; SameSite=Strict cookie + 302 redirect,
        # cookie authenticates /api/snapshot & /ws/viewer, and second use of code fails.
        base = f"http://127.0.0.1:{server.port}"
        async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as client:
            async with client.get(login_url, allow_redirects=False) as resp:
                assert resp.status == 302
                assert resp.headers.get("Location") == "/"
                set_cookie = resp.headers.get("Set-Cookie", "")
                assert "godot_livemcp_session=" in set_cookie
                assert "HttpOnly" in set_cookie
                assert "SameSite=Strict" in set_cookie

            # Now cookie jar in `client` has the session cookie -> /api/snapshot and /ws/viewer succeed.
            async with client.get(f"{base}/api/snapshot") as snap_resp:
                assert snap_resp.status == 200
                assert snap_resp.content_type == "image/jpeg"

            async with client.ws_connect(f"{base}/ws/viewer", headers={"Origin": base}) as ws:
                ok_msg = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
                assert ok_msg["type"] == "auth_ok"

            # Reusing the same one-time code in a fresh client must NOT set a cookie.
            async with aiohttp.ClientSession() as client2:
                async with client2.get(login_url, allow_redirects=False) as replay_resp:
                    assert replay_resp.status == 200 or "Set-Cookie" not in replay_resp.headers
                    assert "godot_livemcp_session=" not in replay_resp.headers.get("Set-Cookie", "")

            # CSP and security headers must be present on GET /.
            async with client.get(f"{base}/") as idx_resp:
                assert idx_resp.status == 200
                csp = idx_resp.headers.get("Content-Security-Policy", "")
                assert "default-src 'self'" in csp
                assert "script-src 'self'" in csp
                assert "object-src 'none'" in csp
                assert idx_resp.headers.get("X-Frame-Options") == "DENY"
                assert idx_resp.headers.get("Referrer-Policy") == "no-referrer"

            # Dock auth handoff using sha256("godot-livemcp-dock:" + session.active_session_token).
            digest = hashlib.sha256(f"godot-livemcp-dock:{session.active_session_token}".encode("utf-8")).hexdigest()
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as dock_client:
                async with dock_client.get(f"{base}/?dock_auth={digest}", allow_redirects=False) as dock_resp:
                    assert dock_resp.status == 302
                    assert "godot_livemcp_session=" in dock_resp.headers.get("Set-Cookie", "")
                async with dock_client.get(f"{base}/api/snapshot") as dock_snap:
                    assert dock_snap.status == 200

            async with aiohttp.ClientSession() as bad_dock_client:
                async with bad_dock_client.get(f"{base}/?dock_auth=wrong", allow_redirects=False) as bad_resp:
                    assert "godot_livemcp_session=" not in bad_resp.headers.get("Set-Cookie", "")
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# SEC-2, SEC-4, SEC-5 (Godot live runtime): isolation, call_method denylist,
# external F5 ownership, and auth rate-limiting
# ---------------------------------------------------------------------------


async def test_internal_bridge_isolation_call_method_denylist_and_auth_rate_limit(
    repo_root: Path,
    godot_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proj = _create_security_probe_project(repo_root, tmp_path, allow_call_method=True)
    sessions_root = tmp_path / "sessions_home"
    sessions_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("LOCALAPPDATA", str(sessions_root))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(sessions_root))
    monkeypatch.setenv("HOME", str(sessions_root))
    monkeypatch.delenv("GODOT_LIVEMCP_DISABLE", raising=False)

    session = GodotSessionManager(ServerConfig(), FrameRingBuffer())
    try:
        info = await session.launch(
            project_path=str(proj),
            godot_path=str(godot_bin),
            headless=True,
        )
        port = int(info["port"])
        manifests = list_live_sessions(prune_stale=True)
        secret_token = next(m.token for m in manifests if m.pid == info["pid"])

        # 1. inspect_node on /root/GodotLiveMCP and /root/GodotLiveMCP/AgentBridge must return PERMISSION_DENIED.
        for forbidden_path in ("/root/GodotLiveMCP", "/root/GodotLiveMCP/AgentBridge"):
            with pytest.raises(GodotRpcError) as exc_info:
                await session.rpc(
                    "telemetry.inspect_node",
                    {
                        "node_path": forbidden_path,
                        "properties": ["_ws_server._expected_token", "_discovery._manifest_data.token"],
                    },
                )
            assert exc_info.value.code == -32030
            assert secret_token not in str(exc_info.value)

        # 2. scene_tree("/root") must hide GodotLiveMCP by default; targeting it directly must deny.
        tree_res = await session.rpc("telemetry.scene_tree", {"root_path": "/root", "max_depth": 3})
        tree_json = json.dumps(tree_res)
        assert "GodotLiveMCP" not in tree_json

        with pytest.raises(GodotRpcError) as tree_exc:
            await session.rpc("telemetry.scene_tree", {"root_path": "/root/GodotLiveMCP"})
        assert tree_exc.value.code == -32030

        # 3. track_nodes targeting /root/GodotLiveMCP/AgentBridge must be denied and leak 0 chars of token.
        seq_res = await session.rpc(
            "input.run_sequence",
            {
                "steps": [{"type": "wait", "duration_ticks": 1}],
                "record_telemetry": "per_tick",
                "track_nodes": {
                    "/root/GodotLiveMCP/AgentBridge": ["_ws_server._expected_token"],
                },
            },
        )
        seq_blob = json.dumps(seq_res)
        assert secret_token not in seq_blob
        samples = seq_res.get("telemetry_samples", [])
        assert samples
        bridge_entry = samples[0]["tracked_nodes"]["/root/GodotLiveMCP/AgentBridge"]
        assert bridge_entry.get("__denied") is True

        # 4. debug.call_method on /root/GodotLiveMCP/* must be denied even with allow_call_method=true.
        with pytest.raises(GodotRpcError) as cm_bridge:
            await session.rpc(
                "debug.call_method",
                {"node_path": "/root/GodotLiveMCP/AgentBridge", "method": "get_name", "args": []},
            )
        assert cm_bridge.value.code == -32030

        # 5. debug.call_method must block dangerous methods on normal nodes while allowing safe ones.
        for bad_method in ("set_script", "free", "queue_free", "propagate_call", "call", "call_deferred", "callv"):
            with pytest.raises(GodotRpcError) as cm_bad:
                await session.rpc(
                    "debug.call_method",
                    {"node_path": "/root/Main", "method": bad_method, "args": []},
                )
            assert cm_bad.value.code == -32030

        safe_res = await session.rpc(
            "debug.call_method",
            {"node_path": "/root/Main", "method": "ping_safe", "args": [41]},
        )
        assert safe_res["result"] == 42

        # 6. Auth rate-limiting: 5 failed attempts trigger cooldown on the 6th attempt.
        async with aiohttp.ClientSession() as http:
            rate_limited = False
            for attempt in range(7):
                async with http.ws_connect(f"ws://127.0.0.1:{port}") as ws:
                    await ws.send_str(
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": attempt + 1,
                                "method": "auth",
                                "params": {"token": "0" * 64, "client_name": "attacker", "protocol_version": 1},
                            }
                        )
                    )
                    msg = await asyncio.wait_for(ws.receive(), timeout=2.0)
                    assert msg.type == aiohttp.WSMsgType.TEXT
                    parsed = json.loads(msg.data)
                    err_msg = str(parsed.get("error", {}).get("message", ""))
                    if "AUTH_RATE_LIMITED" in err_msg:
                        rate_limited = True
                        break
            assert rate_limited, "Expected AUTH_RATE_LIMITED after consecutive failed auth attempts"
    finally:
        await session.stop(force_kill=True)


async def test_godot_stop_force_kill_never_kills_external_f5_process(
    repo_root: Path,
    godot_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proj = _create_security_probe_project(repo_root, tmp_path, allow_call_method=False)
    sessions_root = tmp_path / "f5_home"
    sessions_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("LOCALAPPDATA", str(sessions_root))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(sessions_root))
    monkeypatch.setenv("HOME", str(sessions_root))

    env = os.environ.copy()
    env["LOCALAPPDATA"] = str(sessions_root)
    env["XDG_RUNTIME_DIR"] = str(sessions_root)
    env["HOME"] = str(sessions_root)
    env.pop("GODOT_LIVEMCP_DISABLE", None)

    # Spawn an independent external Godot process (simulating Editor F5).
    ext_proc = subprocess.Popen(
        [str(godot_bin), "--headless", "--path", str(proj)],
        cwd=str(proj),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    session = GodotSessionManager(ServerConfig(), FrameRingBuffer())
    try:
        # Wait for external manifest to appear.
        deadline = time.monotonic() + 15.0
        ext_manifest: SessionManifest | None = None
        while time.monotonic() < deadline:
            live = list_live_sessions(prune_stale=True)
            if live:
                ext_manifest = live[0]
                break
            await asyncio.sleep(0.05)
        assert ext_manifest is not None, "External F5 Godot did not publish manifest"
        ext_pid = ext_manifest.pid

        await session.connect(pid=ext_pid)
        assert session.is_connected

        # Even with force_kill=True, stop() MUST only detach and NEVER kill the external F5 process!
        stop_res = await session.stop(force_kill=True)
        assert stop_res["stopped"] is True
        assert stop_res["killed"] is False
        assert stop_res["managed"] is False
        assert stop_res["owned"] is False
        await asyncio.sleep(0.25)
        assert is_pid_alive(ext_pid), "godot_stop(force_kill=True) killed external F5 process!"
    finally:
        await session.stop(force_kill=False)
        if ext_proc.poll() is None:
            ext_proc.terminate()
            try:
                ext_proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                ext_proc.kill()
                ext_proc.wait(timeout=3.0)
