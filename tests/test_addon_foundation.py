from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import aiohttp

from godot_livemcp.discovery import is_pid_alive, list_live_sessions

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_EXPECTED_MANIFEST_KEYS = {
    "schema_version",
    "pid",
    "port",
    "token",
    "project_name",
    "project_path",
    "godot_version",
    "renderer",
    "headless",
    "status",
    "connected_client_name",
    "viewer_url",
    "started_at_ms",
    "updated_at_ms",
}


def _isolated_sessions_env(tmp_path: Path, extra_env: dict[str, str] | None = None) -> tuple[dict[str, str], Path]:
    env = os.environ.copy()
    env.pop("GODOT_LIVEMCP_DISABLE", None)
    env.pop("GODOT_LIVEMCP_TOKEN", None)
    env.pop("GODOT_LIVEMCP_PORT", None)
    env["LOCALAPPDATA"] = str(tmp_path)
    env["XDG_RUNTIME_DIR"] = str(tmp_path)
    env["HOME"] = str(tmp_path)
    if extra_env:
        env.update(extra_env)

    if sys.platform == "darwin":
        sessions_dir = tmp_path / "Library" / "Caches" / "godot-livemcp" / "sessions"
    else:
        sessions_dir = tmp_path / "godot-livemcp" / "sessions"
    return env, sessions_dir


def _spawn_godot_headless(
    godot_bin: Path,
    repo_root: Path,
    env: dict[str, str],
    log_dir: Path,
    extra_args: list[str] | None = None,
) -> tuple[subprocess.Popen[str], Path, Path]:
    log_dir.mkdir(parents=True, exist_ok=True)
    out_path = log_dir / "godot_stdout.log"
    err_path = log_dir / "godot_stderr.log"
    cmd = [str(godot_bin), "--headless", "--path", str(repo_root)]
    if extra_args:
        cmd.extend(extra_args)
    with out_path.open("w", encoding="utf-8") as out_f, err_path.open("w", encoding="utf-8") as err_f:
        proc = subprocess.Popen(
            cmd,
            cwd=repo_root,
            env=env,
            stdout=out_f,
            stderr=err_f,
            text=True,
        )
    return proc, out_path, err_path


def _read_godot_logs(out_path: Path, err_path: Path) -> tuple[str, str]:
    out = out_path.read_text(encoding="utf-8", errors="replace") if out_path.is_file() else ""
    err = err_path.read_text(encoding="utf-8", errors="replace") if err_path.is_file() else ""
    return out, err


def _stop_process(
    proc: subprocess.Popen[str],
    godot_pid: int | None = None,
) -> None:
    if proc.poll() is None:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                check=False,
            )
        else:
            proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

    if os.name == "nt" and godot_pid is not None and godot_pid != proc.pid and is_pid_alive(godot_pid):
        subprocess.run(
            ["taskkill", "/PID", str(godot_pid), "/T", "/F"],
            capture_output=True,
            check=False,
        )


def _wait_for_manifest(
    sessions_dir: Path,
    timeout: float = 15.0,
) -> tuple[Path, dict[str, Any]]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if sessions_dir.is_dir():
            for manifest_path in sorted(sessions_dir.glob("*.json")):
                try:
                    data = json.loads(manifest_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if (
                    isinstance(data, dict)
                    and isinstance(data.get("pid"), int)
                    and not isinstance(data.get("pid"), bool)
                    and manifest_path.name == f"{data['pid']}.json"
                ):
                    return manifest_path, data
        time.sleep(0.05)
    raise AssertionError(f"Timed out waiting for session manifest in {sessions_dir}")


def _wait_for_manifest_status(
    manifest_path: Path,
    expected_status: str,
    expected_client_name: Any = ...,
    timeout: float = 5.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_data: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        if manifest_path.is_file():
            try:
                data = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    last_data = data
                    client_ok = (
                        expected_client_name is ...
                        or data.get("connected_client_name") == expected_client_name
                    )
                    if data.get("status") == expected_status and client_ok:
                        return data
            except (OSError, json.JSONDecodeError):
                pass
        time.sleep(0.05)
    raise AssertionError(
        f"Manifest {manifest_path} did not reach status={expected_status!r} "
        f"(client={expected_client_name!r}); last={last_data!r}"
    )


def test_addon_scripts_zero_warnings_check(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
) -> None:
    env, _ = _isolated_sessions_env(tmp_path, {"GODOT_LIVEMCP_PORT": "0"})
    addon_scripts = [
        "res://addons/godot_livemcp/plugin.gd",
        "res://addons/godot_livemcp/runtime/bridge_entry.gd",
        "res://addons/godot_livemcp/runtime/agent_bridge.gd",
        "res://addons/godot_livemcp/runtime/session_discovery.gd",
        "res://addons/godot_livemcp/runtime/ws_server.gd",
    ]

    for rel in addon_scripts:
        local_path = repo_root / rel.removeprefix("res://")
        assert local_path.is_file(), f"Missing addon script: {local_path}"
        proc = subprocess.run(
            [str(godot_bin), "--headless", "--path", str(repo_root), "--check-only", "--script", rel],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        combined = f"{proc.stdout}\n{proc.stderr}"
        assert proc.returncode == 0, f"--check-only failed for {rel}:\n{combined}"
        for marker in ("SCRIPT ERROR", "ERROR:", "WARNING:", "Parse Error"):
            assert marker not in combined, f"{rel} emitted {marker!r}:\n{combined}"

    run_proc = subprocess.run(
        [str(godot_bin), "--headless", "--path", str(repo_root), "--quit"],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    combined = f"{run_proc.stdout}\n{run_proc.stderr}"
    assert run_proc.returncode == 0, f"Godot --headless --quit failed:\n{combined}"
    assert "SCRIPT ERROR" not in combined, f"SCRIPT ERROR in runtime:\n{combined}"
    assert "ERROR:" not in combined, f"ERROR in runtime:\n{combined}"
    assert "addons/godot_livemcp" not in combined or "WARNING" not in combined, (
        f"WARNING referencing addons/godot_livemcp:\n{combined}"
    )


def test_session_manifest_written_and_cleaned_on_exit(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
) -> None:
    env, sessions_dir = _isolated_sessions_env(tmp_path, {"GODOT_LIVEMCP_PORT": "0"})
    proc, out_path, err_path = _spawn_godot_headless(
        godot_bin,
        repo_root,
        env,
        tmp_path / "logs",
        extra_args=["--max-fps", "30", "--quit-after", "90"],
    )
    godot_pid: int | None = None
    try:
        manifest_path, data = _wait_for_manifest(sessions_dir, timeout=15.0)
        godot_pid = data["pid"]
        assert proc.poll() is None, "Godot exited before manifest was inspected"
        assert set(data.keys()) == _EXPECTED_MANIFEST_KEYS
        assert data["schema_version"] == 1
        assert isinstance(godot_pid, int) and godot_pid > 0
        assert manifest_path.name == f"{godot_pid}.json"
        assert is_pid_alive(godot_pid)
        assert isinstance(data["port"], int) and 1 <= data["port"] <= 65535
        assert isinstance(data["token"], str) and _HEX64_RE.match(data["token"])
        assert data["project_name"] == "Godot LiveMCP Demo"
        assert Path(data["project_path"]).resolve() == repo_root.resolve()
        assert isinstance(data["godot_version"], str) and data["godot_version"].startswith("4.")
        assert isinstance(data["renderer"], str) and len(data["renderer"]) > 0
        assert data["headless"] is True
        assert data["status"] == "listening"
        assert data["connected_client_name"] is None
        assert data["viewer_url"] is None
        assert isinstance(data["started_at_ms"], int) and data["started_at_ms"] > 0
        assert isinstance(data["updated_at_ms"], int) and data["updated_at_ms"] >= data["started_at_ms"]

        discovered = list_live_sessions(sessions_dir=sessions_dir, prune_stale=False)
        assert len(discovered) == 1
        assert discovered[0].pid == godot_pid
        assert discovered[0].port == data["port"]

        proc.wait(timeout=20)
        out, err = _read_godot_logs(out_path, err_path)
        assert proc.returncode == 0, f"Godot clean quit failed:\n{out}\n{err}"
        assert not manifest_path.exists(), f"Manifest was not removed on clean exit: {manifest_path}"
    finally:
        if proc.poll() is None:
            _stop_process(proc, godot_pid=godot_pid)


async def test_ws_auth_rejects_bad_token_preauth_command_and_timeout(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
) -> None:
    env, sessions_dir = _isolated_sessions_env(tmp_path, {"GODOT_LIVEMCP_PORT": "0"})
    proc, _out_path, _err_path = _spawn_godot_headless(godot_bin, repo_root, env, tmp_path / "logs")
    godot_pid: int | None = None
    try:
        manifest_path, data = _wait_for_manifest(sessions_dir, timeout=15.0)
        godot_pid = data["pid"]
        url = f"ws://127.0.0.1:{data['port']}"
        token = data["token"]

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            # (a) Pre-auth command closes with 4001.
            async with session.ws_connect(url) as ws:
                await ws.send_json({"jsonrpc": "2.0", "id": 1, "method": "ping"})
                msg = await asyncio.wait_for(ws.receive(), timeout=3.0)
                if msg.type == aiohttp.WSMsgType.TEXT:
                    payload = json.loads(msg.data)
                    assert "error" in payload
                    close_msg = await asyncio.wait_for(ws.receive(), timeout=3.0)
                    assert close_msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED)
                else:
                    assert msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED)
                assert ws.close_code == 4001

            # (b) Wrong token returns AUTH_FAILED and closes with 4001.
            async with session.ws_connect(url) as ws:
                await ws.send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "auth",
                        "params": {
                            "token": "0" * 64,
                            "client_name": "bad-client",
                            "protocol_version": 1,
                        },
                    }
                )
                reply = await asyncio.wait_for(ws.receive_json(), timeout=3.0)
                assert "error" in reply
                assert "AUTH_FAILED" in reply["error"].get("message", "") or (
                    isinstance(reply["error"].get("data"), dict)
                    and reply["error"]["data"].get("code") == "AUTH_FAILED"
                )
                close_msg = await asyncio.wait_for(ws.receive(), timeout=3.0)
                assert close_msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED)
                assert ws.close_code == 4001

            # (c) Idle socket closes with 4001 after ~2 seconds.
            async with session.ws_connect(url) as ws:
                started = time.monotonic()
                close_msg = await asyncio.wait_for(ws.receive(), timeout=4.5)
                elapsed = time.monotonic() - started
                assert close_msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED)
                assert ws.close_code == 4001
                assert 1.5 <= elapsed <= 3.8, f"Unexpected auth timeout duration: {elapsed:.2f}s"

            # (d) Valid token authenticates, updates manifest, and handles ping.
            viewer_url = "http://127.0.0.1:8765/?token=viewer-test"
            async with session.ws_connect(url) as ws:
                await ws.send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "auth",
                        "params": {
                            "token": token,
                            "client_name": "pytest-client",
                            "protocol_version": 1,
                            "viewer_url": viewer_url,
                        },
                    }
                )
                auth_reply = await asyncio.wait_for(ws.receive_json(), timeout=3.0)
                assert auth_reply["id"] == 3
                result = auth_reply["result"]
                assert result["authenticated"] is True
                assert isinstance(result["godot_version"], str) and result["godot_version"].startswith("4.")
                assert isinstance(result["renderer"], str)
                assert result["headless"] is True
                assert result["project_name"] == "Godot LiveMCP Demo"
                assert isinstance(result["capabilities"], (dict, list))

                connected_manifest = _wait_for_manifest_status(manifest_path, "connected", timeout=3.0)
                assert connected_manifest["connected_client_name"] == "pytest-client"
                assert connected_manifest["viewer_url"] == viewer_url

                await ws.send_json({"jsonrpc": "2.0", "id": 4, "method": "ping"})
                ping_reply = await asyncio.wait_for(ws.receive_json(), timeout=3.0)
                assert ping_reply["id"] == 4
                assert ping_reply["result"]["pong"] is True
                assert isinstance(ping_reply["result"]["physics_tick"], int)
                assert isinstance(ping_reply["result"]["timestamp_ms"], int)

            reset_manifest = _wait_for_manifest_status(manifest_path, "listening", timeout=3.0)
            assert reset_manifest["connected_client_name"] is None
            assert reset_manifest["viewer_url"] is None
    finally:
        _stop_process(proc, godot_pid=godot_pid)


async def test_ws_session_busy_and_force_takeover(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
) -> None:
    env, sessions_dir = _isolated_sessions_env(tmp_path, {"GODOT_LIVEMCP_PORT": "0"})
    proc, _out_path, _err_path = _spawn_godot_headless(godot_bin, repo_root, env, tmp_path / "logs")
    godot_pid: int | None = None
    try:
        manifest_path, data = _wait_for_manifest(sessions_dir, timeout=15.0)
        godot_pid = data["pid"]
        url = f"ws://127.0.0.1:{data['port']}"
        token = data["token"]

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            async with session.ws_connect(url) as ws1:
                await ws1.send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "auth",
                        "params": {
                            "token": token,
                            "client_name": "first-client",
                            "protocol_version": 1,
                        },
                    }
                )
                r1 = await asyncio.wait_for(ws1.receive_json(), timeout=3.0)
                assert r1["result"]["authenticated"] is True
                _wait_for_manifest_status(
                    manifest_path,
                    "connected",
                    expected_client_name="first-client",
                    timeout=3.0,
                )

                # Second client without force_takeover receives SESSION_BUSY (-32010).
                async with session.ws_connect(url) as ws2:
                    await ws2.send_json(
                        {
                            "jsonrpc": "2.0",
                            "id": 2,
                            "method": "auth",
                            "params": {
                                "token": token,
                                "client_name": "second-client",
                                "protocol_version": 1,
                            },
                        }
                    )
                    r2 = await asyncio.wait_for(ws2.receive_json(), timeout=3.0)
                    assert "error" in r2
                    assert r2["error"]["code"] == -32010
                    assert "SESSION_BUSY" in r2["error"]["message"] or (
                        isinstance(r2["error"].get("data"), dict)
                        and r2["error"]["data"].get("code") == "SESSION_BUSY"
                    )

                # Second client with force_takeover=True replaces first client.
                async with session.ws_connect(url) as ws3:
                    await ws3.send_json(
                        {
                            "jsonrpc": "2.0",
                            "id": 3,
                            "method": "auth",
                            "params": {
                                "token": token,
                                "client_name": "takeover-client",
                                "protocol_version": 1,
                                "force_takeover": True,
                            },
                        }
                    )
                    r3 = await asyncio.wait_for(ws3.receive_json(), timeout=3.0)
                    assert r3["result"]["authenticated"] is True

                    close_msg = await asyncio.wait_for(ws1.receive(), timeout=3.0)
                    assert close_msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED)

                    updated = _wait_for_manifest_status(
                        manifest_path,
                        "connected",
                        expected_client_name="takeover-client",
                        timeout=3.0,
                    )
                    assert updated["connected_client_name"] == "takeover-client"

                    await ws3.send_json({"jsonrpc": "2.0", "id": 4, "method": "ping"})
                    ping_reply = await asyncio.wait_for(ws3.receive_json(), timeout=3.0)
                    assert ping_reply["result"]["pong"] is True
    finally:
        _stop_process(proc, godot_pid=godot_pid)


async def test_ws_rapid_disconnect_and_reconnect_without_force_takeover(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
) -> None:
    env, sessions_dir = _isolated_sessions_env(tmp_path, {"GODOT_LIVEMCP_PORT": "0"})
    proc, _out_path, _err_path = _spawn_godot_headless(godot_bin, repo_root, env, tmp_path / "logs")
    godot_pid: int | None = None
    try:
        manifest_path, data = _wait_for_manifest(sessions_dir, timeout=15.0)
        godot_pid = data["pid"]
        url = f"ws://127.0.0.1:{data['port']}"
        token = data["token"]

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            # Pre-open pending socket ws_next before closing ws1 so disconnect and auth arrive together.
            ws1 = await session.ws_connect(url)
            await ws1.send_json(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "auth",
                    "params": {
                        "token": token,
                        "client_name": "rapid-client-0",
                        "protocol_version": 1,
                    },
                }
            )
            r1 = await asyncio.wait_for(ws1.receive_json(), timeout=3.0)
            assert r1["result"]["authenticated"] is True
            _wait_for_manifest_status(
                manifest_path,
                "connected",
                expected_client_name="rapid-client-0",
                timeout=3.0,
            )

            ws_next = await session.ws_connect(url)
            await ws1.close()
            await ws_next.send_json(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "auth",
                    "params": {
                        "token": token,
                        "client_name": "rapid-client-1",
                        "protocol_version": 1,
                    },
                }
            )
            r_next = await asyncio.wait_for(ws_next.receive_json(), timeout=3.0)
            assert "result" in r_next and r_next["result"]["authenticated"] is True, (
                f"Unexpected reply on rapid reconnect: {r_next!r}"
            )
            updated = _wait_for_manifest_status(
                manifest_path,
                "connected",
                expected_client_name="rapid-client-1",
                timeout=3.0,
            )
            assert updated["connected_client_name"] == "rapid-client-1"

            # Repeat immediate close + fresh reconnect without force_takeover.
            prev_ws = ws_next
            for idx in range(2, 6):
                client_name = f"rapid-client-{idx}"
                await prev_ws.close()
                new_ws = await session.ws_connect(url)
                await new_ws.send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": idx + 1,
                        "method": "auth",
                        "params": {
                            "token": token,
                            "client_name": client_name,
                            "protocol_version": 1,
                        },
                    }
                )
                reply = await asyncio.wait_for(new_ws.receive_json(), timeout=3.0)
                assert "result" in reply and reply["result"]["authenticated"] is True, (
                    f"Iteration {idx} got spurious error instead of auth: {reply!r}"
                )
                prev_ws = new_ws

            final_manifest = _wait_for_manifest_status(
                manifest_path,
                "connected",
                expected_client_name="rapid-client-5",
                timeout=3.0,
            )
            assert final_manifest["connected_client_name"] == "rapid-client-5"
            await prev_ws.send_json({"jsonrpc": "2.0", "id": 99, "method": "ping"})
            ping_reply = await asyncio.wait_for(prev_ws.receive_json(), timeout=3.0)
            assert ping_reply["result"]["pong"] is True
            await prev_ws.close()
    finally:
        _stop_process(proc, godot_pid=godot_pid)


def test_ws_port_fallback_when_busy(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
) -> None:
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        busy_port = blocker.getsockname()[1]

        env, sessions_dir = _isolated_sessions_env(tmp_path, {"GODOT_LIVEMCP_PORT": str(busy_port)})
        proc, _out_path, _err_path = _spawn_godot_headless(godot_bin, repo_root, env, tmp_path / "logs")
        godot_pid: int | None = None
        try:
            _, data = _wait_for_manifest(sessions_dir, timeout=15.0)
            godot_pid = data["pid"]
            assert isinstance(data["port"], int) and 1 <= data["port"] <= 65535
            assert data["port"] != busy_port, f"Expected fallback port, got busy port {busy_port}"
        finally:
            _stop_process(proc, godot_pid=godot_pid)
    finally:
        blocker.close()
