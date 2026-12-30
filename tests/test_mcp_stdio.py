from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

from godot_livemcp.discovery import is_pid_alive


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


def _parse_tool_json(response: dict[str, Any]) -> dict[str, Any]:
    result = response["result"]
    assert not result.get("isError"), f"Tool call returned error: {result}"
    content = result["content"]
    assert content and content[0]["type"] == "text"
    return json.loads(content[0]["text"])


async def _send_jsonrpc(proc: asyncio.subprocess.Process, payload: dict[str, Any]) -> None:
    assert proc.stdin is not None
    line = json.dumps(payload, separators=(",", ":")) + "\n"
    proc.stdin.write(line.encode("utf-8"))
    await proc.stdin.drain()


async def _read_jsonrpc_response(
    proc: asyncio.subprocess.Process,
    expected_id: int,
    raw_lines: list[str],
    timeout: float = 25.0,
) -> dict[str, Any]:
    assert proc.stdout is not None
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        remaining = max(0.1, deadline - time.monotonic())
        raw = await asyncio.wait_for(proc.stdout.readline(), timeout=remaining)
        assert raw, f"Server closed stdout before responding to id={expected_id}"
        text = raw.decode("utf-8").rstrip("\r\n")
        raw_lines.append(text)
        msg = json.loads(text)
        assert isinstance(msg, dict), f"Non-object JSON line on stdout: {text!r}"
        assert msg.get("jsonrpc") == "2.0", f"Non-JSON-RPC line on stdout: {text!r}"
        if msg.get("id") == expected_id:
            return msg
    raise AssertionError(f"Timed out waiting for JSON-RPC response id={expected_id}")


async def test_stdio_stdout_contains_only_jsonrpc(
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

    raw_stdout_lines: list[str] = []
    launched_pid: int | None = None

    try:
        await _send_jsonrpc(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest-stdio", "version": "0.1.0"},
                },
            },
        )
        init_resp = await _read_jsonrpc_response(proc, 1, raw_stdout_lines, timeout=20.0)
        assert "result" in init_resp
        instructions = init_resp["result"].get("instructions")
        assert isinstance(instructions, str) and len(instructions) >= 120
        for required_token in (
            "godot_launch",
            "godot_connect",
            "godot_open_viewer",
            "godot_run_sequence",
            "paused_by_user",
        ):
            assert required_token in instructions, f"Missing {required_token!r} in MCP instructions"

        await _send_jsonrpc(
            proc,
            {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
            },
        )

        await _send_jsonrpc(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/list",
                "params": {},
            },
        )
        tools_resp = await _read_jsonrpc_response(proc, 2, raw_stdout_lines, timeout=10.0)
        tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
        assert {
            "godot_launch",
            "godot_list_sessions",
            "godot_connect",
            "godot_stop",
            "godot_open_viewer",
            "godot_look",
        }.issubset(tool_names)

        await _send_jsonrpc(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "godot_launch",
                    "arguments": {
                        "project_path": str(repo_root),
                        "godot_path": str(godot_bin),
                        "headless": True,
                    },
                },
            },
        )
        launch_resp = await _read_jsonrpc_response(proc, 3, raw_stdout_lines, timeout=30.0)
        launch_data = _parse_tool_json(launch_resp)
        assert launch_data["connected"] is True
        assert launch_data["headless"] is True
        assert isinstance(launch_data["viewer_url"], str)
        assert launch_data["viewer_url"].startswith("http://127.0.0.1:")
        launched_pid = launch_data["pid"]
        assert isinstance(launched_pid, int) and launched_pid > 0

        await _send_jsonrpc(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "godot_stop",
                    "arguments": {"force_kill": False},
                },
            },
        )
        stop_resp = await _read_jsonrpc_response(proc, 4, raw_stdout_lines, timeout=15.0)
        stop_data = _parse_tool_json(stop_resp)
        assert stop_data["stopped"] is True
        assert stop_data["connected"] is False

        assert proc.stdin is not None
        proc.stdin.close()

        assert proc.stdout is not None
        tail = await asyncio.wait_for(proc.stdout.read(), timeout=10.0)
        for line in tail.decode("utf-8").splitlines():
            raw_stdout_lines.append(line)
            msg = json.loads(line)
            assert isinstance(msg, dict)
            assert msg.get("jsonrpc") == "2.0"

        await asyncio.wait_for(proc.wait(), timeout=10.0)
        assert len(raw_stdout_lines) >= 4
        for line in raw_stdout_lines:
            parsed = json.loads(line)
            assert parsed.get("jsonrpc") == "2.0"

        if launched_pid is not None:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and is_pid_alive(launched_pid):
                time.sleep(0.05)
            assert not is_pid_alive(launched_pid)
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
                _ = await asyncio.wait_for(proc.stderr.read(), timeout=2.0)
            except asyncio.TimeoutError:
                pass
