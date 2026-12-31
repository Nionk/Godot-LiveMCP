from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import shutil
import subprocess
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
from godot_livemcp.godot_client import GodotRpcError, GodotSessionManager
from godot_livemcp.mcp_server import create_mcp_server
from godot_livemcp.pause_gate import PauseGate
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


def _tool_text(res: Any) -> str:
    blocks = res.content if hasattr(res, "content") else res
    return blocks[0].text


def _tool_blocks(res: Any) -> list[Any]:
    return list(res.content if hasattr(res, "content") else res)


async def _capture_camera_pos(manager: GodotSessionManager) -> list[float]:
    cap = await manager.rpc("view.capture_once", {"jpeg_quality": 0.6}, timeout=10.0)
    return list(cap["meta"]["camera_pose"]["position"])


def _build_mouse_probe_project(repo_root: Path, proj_dir: Path) -> Path:
    proj_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        repo_root / "addons" / "godot_livemcp",
        proj_dir / "addons" / "godot_livemcp",
        dirs_exist_ok=True,
    )
    (proj_dir / "project.godot").write_text(
        "\n".join(
            [
                "config_version=5",
                "",
                "[application]",
                'config/name="LiveMCP Mouse Probe"',
                'run/main_scene="res://probe.tscn"',
                'config/features=PackedStringArray("4.4", "GL Compatibility")',
                "",
                "[autoload]",
                'GodotLiveMCP="*res://addons/godot_livemcp/runtime/bridge_entry.gd"',
                "",
                "[display]",
                "window/size/viewport_width=640",
                "window/size/viewport_height=480",
                "",
                "[rendering]",
                'renderer/rendering_method="gl_compatibility"',
                'renderer/rendering_method.mobile="gl_compatibility"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    (proj_dir / "probe.gd").write_text(
        "\n".join(
            [
                "extends Node",
                "",
                "var _last_pos: Vector2 = Vector2(-1.0, -1.0)",
                "",
                "func _process(_delta: float) -> void:",
                "\tvar pos: Vector2 = GodotLiveMCP.get_virtual_mouse_position()",
                "\tif pos != _last_pos:",
                "\t\t_last_pos = pos",
                '\t\tprint("VMOUSE:%.1f,%.1f" % [pos.x, pos.y])',
                "",
            ]
        ),
        encoding="utf-8",
    )
    (proj_dir / "probe.tscn").write_text(
        "\n".join(
            [
                "[gd_scene load_steps=2 format=3]",
                "",
                '[ext_resource type="Script" path="res://probe.gd" id="1_probe"]',
                "",
                '[node name="Probe" type="Node"]',
                'script = ExtResource("1_probe")',
                "",
            ]
        ),
        encoding="utf-8",
    )
    return proj_dir


async def test_list_actions_separates_game_and_builtin_ui(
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
            headless=True,
        )
        managed_pid = manager.managed_pid

        actions = await manager.rpc("input.list_actions", {}, timeout=5.0)
        game_actions = actions["game_actions"]
        builtin_ui = actions["builtin_ui_actions"]

        assert "move_forward" in game_actions
        assert "jump" in game_actions
        assert "sprint" in game_actions
        assert "ui_accept" in builtin_ui
        assert "ui_accept" not in game_actions
        assert "move_forward" not in builtin_ui

        # Read-only godot_list_actions stays allowed even when PauseGate is paused.
        mcp = create_mcp_server(manager, server, frame_buffer, pause_gate)
        pause_gate.pause()
        list_res = await mcp.call_tool("godot_list_actions", {})
        payload = json.loads(_tool_text(list_res))
        assert "move_forward" in payload["game_actions"]
        assert "ui_accept" in payload["builtin_ui_actions"]

        # Mutating tools must be blocked while paused.
        blocked_input = json.loads(
            _tool_text(
                await mcp.call_tool(
                    "godot_input",
                    {"kind": "action", "action": "move_forward", "mode": "tap"},
                )
            )
        )
        assert blocked_input["status"] == "paused_by_user"
        assert blocked_input["paused"] is True

        blocked_seq = json.loads(
            _tool_text(
                await mcp.call_tool(
                    "godot_run_sequence",
                    {"steps": [{"at_tick": 0, "type": "wait"}]},
                )
            )
        )
        assert blocked_seq["status"] == "paused_by_user"

        blocked_time = json.loads(
            _tool_text(
                await mcp.call_tool(
                    "godot_time_control",
                    {"command": "pause"},
                )
            )
        )
        assert blocked_time["status"] == "paused_by_user"
    finally:
        await server.stop()
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)


async def test_blocking_input_hold_moves_player_3d_and_2d(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_sessions_dir(monkeypatch, tmp_path)

    # 3D movement check
    manager_3d = GodotSessionManager(ServerConfig(), FrameRingBuffer())
    pid_3d: int | None = None
    try:
        await manager_3d.launch(
            project_path=str(repo_root),
            scene="res://demo/main_3d.tscn",
            godot_path=str(godot_bin),
            headless=False,
        )
        pid_3d = manager_3d.managed_pid

        await manager_3d.rpc(
            "view.set_config",
            {
                "view_source": "detached_3d",
                "camera_mode": "orbit_3d",
                "target_path": "/root/Main3D/Player",
                "preset": "front",
                "distance": 6.0,
                "aspect_preset": "landscape_sd",
            },
            timeout=5.0,
        )
        pos_before_3d = await _capture_camera_pos(manager_3d)
        res_3d = await manager_3d.rpc(
            "input.send",
            {
                "kind": "action",
                "action": "move_forward",
                "mode": "hold",
                "duration_ticks": 20,
                "wait": True,
            },
            timeout=10.0,
        )
        assert res_3d["ok"] is True
        assert res_3d["completed"] is True
        assert res_3d["ended_tick"] - res_3d["started_tick"] >= 20
        assert res_3d["active_actions"] == []

        pos_after_3d = await _capture_camera_pos(manager_3d)
        delta_z = pos_after_3d[2] - pos_before_3d[2]
        assert delta_z < -0.3, f"3D player did not move forward along -Z: {pos_before_3d} -> {pos_after_3d}"
    finally:
        await manager_3d.stop()
        assert _wait_for_pid_exit(pid_3d, timeout=5.0)

    # 2D movement check (action + key physical_keycode binding)
    manager_2d = GodotSessionManager(ServerConfig(), FrameRingBuffer())
    pid_2d: int | None = None
    try:
        await manager_2d.launch(
            project_path=str(repo_root),
            scene="res://demo/main_2d.tscn",
            godot_path=str(godot_bin),
            headless=False,
        )
        pid_2d = manager_2d.managed_pid

        await manager_2d.rpc(
            "view.set_config",
            {
                "view_source": "detached_2d",
                "camera_mode": "follow_2d",
                "target_path": "/root/Main2D/Player2D",
                "aspect_preset": "landscape_sd",
            },
            timeout=5.0,
        )
        pos_before_2d = await _capture_camera_pos(manager_2d)
        res_2d = await manager_2d.rpc(
            "input.send",
            {
                "kind": "action",
                "action": "move_right",
                "mode": "hold",
                "duration_ticks": 20,
                "wait": True,
            },
            timeout=10.0,
        )
        assert res_2d["ok"] is True
        assert res_2d["completed"] is True
        assert res_2d["ended_tick"] - res_2d["started_tick"] >= 20
        assert res_2d["active_actions"] == []

        pos_after_2d = await _capture_camera_pos(manager_2d)
        delta_x = pos_after_2d[0] - pos_before_2d[0]
        assert delta_x > 20.0, f"2D player did not move right along +X: {pos_before_2d} -> {pos_after_2d}"

        # Verify physical_keycode injection triggers move_left ("A") in 2D.
        res_key = await manager_2d.rpc(
            "input.send",
            {
                "kind": "key",
                "key": "A",
                "mode": "hold",
                "duration_ticks": 20,
                "wait": True,
            },
            timeout=10.0,
        )
        assert res_key["ok"] is True
        assert res_key["completed"] is True
        assert res_key["active_actions"] == []

        pos_after_key = await _capture_camera_pos(manager_2d)
        delta_key_x = pos_after_key[0] - pos_after_2d[0]
        assert delta_key_x < -15.0, f"2D player did not move left via key 'A': {pos_after_2d} -> {pos_after_key}"
    finally:
        await manager_2d.stop()
        assert _wait_for_pid_exit(pid_2d, timeout=5.0)


async def test_run_sequence_with_inline_captures_produces_contact_sheet(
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
        seq_res = await mcp.call_tool(
            "godot_run_sequence",
            {
                "steps": [
                    {"at_tick": 0, "type": "action", "action": "jump", "mode": "tap", "duration_ticks": 2},
                    {"at_tick": 0, "type": "action", "action": "move_forward", "mode": "hold", "duration_ticks": 20},
                    {"at_tick": 10, "type": "capture", "label": "mid_jump"},
                ],
                "capture_interval_ticks": 6,
                "max_captures": 9,
            },
        )
        blocks = _tool_blocks(seq_res)
        assert len(blocks) == 2, f"Expected [ImageContent, TextContent], got {blocks!r}"
        assert blocks[0].type == "image"
        assert blocks[0].mime_type == "image/jpeg"
        assert blocks[1].type == "text"

        sheet_bytes = base64.b64decode(blocks[0].data)
        sheet_img = _decode_rgb_jpeg(sheet_bytes)
        _assert_non_blank(sheet_img, "sequence contact sheet")

        summary = json.loads(blocks[1].text)
        assert summary["ok"] is True
        assert len(summary["frames"]) >= 3
        assert len(summary["timeline"]) >= 3
        labels = [frame["label"] for frame in summary["frames"]]
        assert "mid_jump" in labels
    finally:
        await server.stop()
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)


async def test_time_control_pause_and_deterministic_step_ticks(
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

        await manager.rpc(
            "view.set_config",
            {
                "view_source": "detached_3d",
                "camera_mode": "orbit_3d",
                "target_path": "/root/Main3D/Player",
                "preset": "front",
                "distance": 6.0,
                "aspect_preset": "landscape_sd",
            },
            timeout=5.0,
        )

        pause_res = await manager.rpc("time.control", {"command": "pause"}, timeout=5.0)
        assert pause_res["paused"] is True

        # Bridge stays alive under PROCESS_MODE_ALWAYS.
        ping_res = await manager.rpc("ping", {}, timeout=2.0)
        assert ping_res["pong"] is True

        # Held input must not advance game movement while paused.
        press_res = await manager.rpc(
            "input.send",
            {"kind": "action", "action": "move_forward", "mode": "press"},
            timeout=5.0,
        )
        assert "move_forward" in press_res["active_actions"]

        pos_paused_start = await _capture_camera_pos(manager)
        await asyncio.sleep(0.3)
        pos_paused_later = await _capture_camera_pos(manager)
        assert abs(pos_paused_later[2] - pos_paused_start[2]) < 0.01, (
            f"Player moved while SceneTree was paused: {pos_paused_start} -> {pos_paused_later}"
        )

        step_res = await manager.rpc(
            "time.control",
            {"command": "step_ticks", "ticks": 10, "capture_after": True},
            timeout=10.0,
        )
        assert step_res["paused"] is True
        assert step_res["stepped_ticks"] == 10
        assert step_res["ended_tick"] - step_res["started_tick"] == 10
        assert "frame" in step_res
        frame_img = _decode_rgb_jpeg(base64.b64decode(step_res["frame"]["jpeg_base64"]))
        _assert_non_blank(frame_img, "step_ticks capture_after")

        pos_after_step = await _capture_camera_pos(manager)
        assert pos_after_step[2] - pos_paused_later[2] < -0.1, (
            f"Player did not advance during step_ticks(10): {pos_paused_later} -> {pos_after_step}"
        )

        # Must remain paused after step_ticks completes.
        await asyncio.sleep(0.25)
        pos_post_step_wait = await _capture_camera_pos(manager)
        assert abs(pos_post_step_wait[2] - pos_after_step[2]) < 0.01, (
            f"Player kept moving after step_ticks re-paused: {pos_after_step} -> {pos_post_step_wait}"
        )

        await manager.rpc("input.cancel_all", {}, timeout=5.0)

        scale_res = await manager.rpc(
            "time.control",
            {"command": "set_time_scale", "time_scale": 2.0},
            timeout=5.0,
        )
        assert abs(scale_res["time_scale"] - 2.0) < 0.001

        with pytest.raises(GodotRpcError) as exc_info:
            await manager.rpc(
                "time.control",
                {"command": "set_time_scale", "time_scale": 0.0},
                timeout=5.0,
            )
        assert exc_info.value.code == -32040

        resume_res = await manager.rpc("time.control", {"command": "resume"}, timeout=5.0)
        assert resume_res["paused"] is False
    finally:
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)


async def test_mouse_isolated_and_warp_mouse_blocked_by_default(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_sessions_dir(monkeypatch, tmp_path)

    # Default repo project has allow_warp_mouse=false -> PERMISSION_DENIED (-32030).
    manager = GodotSessionManager(ServerConfig(), FrameRingBuffer())
    managed_pid: int | None = None
    try:
        await manager.launch(
            project_path=str(repo_root),
            scene="res://demo/main_3d.tscn",
            godot_path=str(godot_bin),
            headless=True,
        )
        managed_pid = manager.managed_pid

        with pytest.raises(GodotRpcError) as exc_info:
            await manager.rpc(
                "input.send",
                {
                    "kind": "mouse_move",
                    "position": [320, 240],
                    "warp_mouse": True,
                },
                timeout=5.0,
            )
        assert exc_info.value.code == -32030
        assert exc_info.value.rpc_code == "PERMISSION_DENIED"
    finally:
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)

    # Verify GodotLiveMCP.get_virtual_mouse_position() tracks isolated mouse_move.
    probe_dir = _build_mouse_probe_project(repo_root, tmp_path / "mouse_probe")
    probe_manager = GodotSessionManager(ServerConfig(), FrameRingBuffer())
    probe_pid: int | None = None
    try:
        await probe_manager.launch(
            project_path=str(probe_dir),
            scene="res://probe.tscn",
            godot_path=str(godot_bin),
            headless=True,
        )
        probe_pid = probe_manager.managed_pid

        move_res = await probe_manager.rpc(
            "input.send",
            {"kind": "mouse_move", "position": [321, 234]},
            timeout=5.0,
        )
        assert move_res["ok"] is True

        deadline = time.monotonic() + 3.0
        saw_pos = False
        while time.monotonic() < deadline:
            logs = probe_manager.get_process_logs(since_id=0)
            if any("VMOUSE:321.0,234.0" in entry["message"] for entry in logs):
                saw_pos = True
                break
            await asyncio.sleep(0.05)
        assert saw_pos is True, (
            f"GodotLiveMCP.get_virtual_mouse_position() did not update to (321, 234): "
            f"{probe_manager.get_process_logs(since_id=0)!r}"
        )

        btn_res = await probe_manager.rpc(
            "input.send",
            {"kind": "mouse_button", "button": "left", "mode": "press", "position": [321, 234]},
            timeout=5.0,
        )
        assert any("mouse" in item for item in btn_res["active_actions"])

        cancel_res = await probe_manager.rpc("input.cancel_all", {}, timeout=5.0)
        assert any("mouse" in item for item in cancel_res["released"])
    finally:
        await probe_manager.stop()
        assert _wait_for_pid_exit(probe_pid, timeout=5.0)


async def test_disconnect_and_pause_release_held_inputs(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions_dir = _isolate_sessions_dir(monkeypatch, tmp_path)

    # Part A: Human Pause Agent via ViewerWebServer calls input.cancel_all.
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

        await manager.rpc(
            "view.set_config",
            {
                "view_source": "detached_3d",
                "camera_mode": "orbit_3d",
                "target_path": "/root/Main3D/Player",
                "preset": "front",
                "distance": 6.0,
                "aspect_preset": "landscape_sd",
            },
            timeout=5.0,
        )

        press_res = await manager.rpc(
            "input.send",
            {"kind": "action", "action": "move_forward", "mode": "press"},
            timeout=5.0,
        )
        assert "move_forward" in press_res["active_actions"]

        cap_held = await manager.rpc("view.capture_once", {"jpeg_quality": 0.6}, timeout=10.0)
        assert "move_forward" in cap_held["meta"]["active_actions"]

        base = f"http://127.0.0.1:{server.port}"
        token = server.viewer_token
        async with aiohttp.ClientSession() as client:
            async with client.ws_connect(
                f"{base}/ws/viewer?token={token}",
                headers={"Origin": base},
            ) as ws:
                ok_msg = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
                assert ok_msg["type"] == "auth_ok"

                await ws.send_json({"type": "pause_agent"})
                deadline = time.monotonic() + 3.0
                got_paused_event = False
                while time.monotonic() < deadline:
                    msg = await asyncio.wait_for(ws.receive(), timeout=2.0)
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        payload = json.loads(msg.data)
                        if (
                            payload.get("type") == "event"
                            and payload.get("event", {}).get("method") == "event.viewer_status"
                            and payload["event"]["params"]["paused"] is True
                        ):
                            got_paused_event = True
                            break
                assert got_paused_event is True
                assert pause_gate.paused is True

                cap_released = await manager.rpc("view.capture_once", {"jpeg_quality": 0.6}, timeout=10.0)
                assert cap_released["meta"]["active_actions"] == []

                # Player must decelerate to rest after pause_agent releases move_forward.
                await asyncio.sleep(0.5)
                rest_pos_1 = await _capture_camera_pos(manager)
                await asyncio.sleep(0.25)
                rest_pos_2 = await _capture_camera_pos(manager)
                assert abs(rest_pos_2[2] - rest_pos_1[2]) < 0.02, (
                    f"Player kept sliding after Pause Agent: {rest_pos_1} -> {rest_pos_2}"
                )

                await ws.send_json({"type": "resume_agent"})
                deadline = time.monotonic() + 3.0
                got_resumed_event = False
                while time.monotonic() < deadline:
                    msg = await asyncio.wait_for(ws.receive(), timeout=2.0)
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        payload = json.loads(msg.data)
                        if (
                            payload.get("type") == "event"
                            and payload.get("event", {}).get("method") == "event.viewer_status"
                            and payload["event"]["params"]["paused"] is False
                        ):
                            got_resumed_event = True
                            break
                assert got_resumed_event is True
                assert pause_gate.paused is False
    finally:
        await server.stop()
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)

    # Part B: Abrupt WS disconnect auto-releases all held inputs.
    env = os.environ.copy()
    env.pop("GODOT_LIVEMCP_DISABLE", None)
    env.pop("GODOT_LIVEMCP_TOKEN", None)
    env["GODOT_LIVEMCP_PORT"] = "0"
    log_dir = tmp_path / "disconnect_logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    out_file = (log_dir / "stdout.log").open("w", encoding="utf-8")
    err_file = (log_dir / "stderr.log").open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [str(godot_bin), "--path", str(repo_root), "res://demo/main_3d.tscn"],
        cwd=repo_root,
        env=env,
        stdout=out_file,
        stderr=err_file,
    )
    godot_pid: int | None = None
    try:
        manifest = _wait_for_manifest(sessions_dir, timeout=20.0)
        godot_pid = manifest["pid"]
        ws_url = f"ws://127.0.0.1:{manifest['port']}"
        token = manifest["token"]

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as sess:
            ws1 = await sess.ws_connect(ws_url)
            await ws1.send_json(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "auth",
                    "params": {"token": token, "client_name": "drop-a", "protocol_version": 1},
                }
            )
            r_auth = await asyncio.wait_for(ws1.receive_json(), timeout=3.0)
            assert r_auth["result"]["authenticated"] is True

            await ws1.send_json(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "view.set_config",
                    "params": {
                        "view_source": "detached_3d",
                        "camera_mode": "orbit_3d",
                        "target_path": "/root/Main3D/Player",
                        "preset": "front",
                        "distance": 6.0,
                        "aspect_preset": "landscape_sd",
                    },
                }
            )
            await asyncio.wait_for(ws1.receive_json(), timeout=3.0)

            await ws1.send_json(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "input.send",
                    "params": {"kind": "action", "action": "move_forward", "mode": "press"},
                }
            )
            r_press = await asyncio.wait_for(ws1.receive_json(), timeout=3.0)
            assert "move_forward" in r_press["result"]["active_actions"]

            # Abruptly drop ws1 without calling cancel_all.
            await ws1.close()
            await asyncio.sleep(0.25)

            ws2 = await sess.ws_connect(ws_url)
            await ws2.send_json(
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "auth",
                    "params": {"token": token, "client_name": "drop-b", "protocol_version": 1, "force_takeover": True},
                }
            )
            r_auth2 = await asyncio.wait_for(ws2.receive_json(), timeout=3.0)
            assert r_auth2["result"]["authenticated"] is True

            await ws2.send_json({"jsonrpc": "2.0", "id": 11, "method": "view.capture_once"})
            cap_after_drop = await asyncio.wait_for(ws2.receive_json(), timeout=10.0)
            assert cap_after_drop["result"]["meta"]["active_actions"] == []

            await asyncio.sleep(0.4)
            await ws2.send_json({"jsonrpc": "2.0", "id": 12, "method": "view.capture_once"})
            p1 = (await asyncio.wait_for(ws2.receive_json(), timeout=10.0))["result"]["meta"]["camera_pose"]["position"]
            await asyncio.sleep(0.25)
            await ws2.send_json({"jsonrpc": "2.0", "id": 13, "method": "view.capture_once"})
            p2 = (await asyncio.wait_for(ws2.receive_json(), timeout=10.0))["result"]["meta"]["camera_pose"]["position"]
            assert abs(p2[2] - p1[2]) < 0.02, f"Player kept moving after WS disconnect: {p1} -> {p2}"

            await ws2.close()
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


async def test_mcp_time_control_step_ticks_returns_image_content(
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
        res = await mcp.call_tool(
            "godot_time_control",
            {"command": "step_ticks", "ticks": 5, "capture_after": True},
        )
        blocks = _tool_blocks(res)
        assert len(blocks) == 2, f"Expected [ImageContent, TextContent], got {blocks!r}"
        assert blocks[0].type == "image"
        assert blocks[0].mime_type == "image/jpeg"
        assert blocks[1].type == "text"

        img = _decode_rgb_jpeg(base64.b64decode(blocks[0].data))
        _assert_non_blank(img, "godot_time_control step_ticks")

        payload_text = blocks[1].text
        assert "jpeg_base64" not in payload_text
        payload = json.loads(payload_text)
        assert payload["paused"] is True
        assert payload["stepped_ticks"] == 5
        assert isinstance(payload["frame"], dict)
        assert "jpeg_base64" not in payload["frame"]
        assert frame_buffer.latest() is not None
    finally:
        await server.stop()
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)


async def test_key_case_insensitive_release_leaves_no_stuck_keys(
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
            headless=True,
        )
        managed_pid = manager.managed_pid

        press_a = await manager.rpc(
            "input.send",
            {"kind": "key", "key": "a", "mode": "press"},
            timeout=5.0,
        )
        assert press_a["active_actions"] == ["key:A"]

        release_upper_a = await manager.rpc(
            "input.send",
            {"kind": "key", "key": "A", "mode": "release"},
            timeout=5.0,
        )
        assert release_upper_a["active_actions"] == []

        press_ctrl = await manager.rpc(
            "input.send",
            {"kind": "key", "key": "ctrl", "mode": "press"},
            timeout=5.0,
        )
        assert press_ctrl["active_actions"] == ["key:Ctrl"]

        release_control = await manager.rpc(
            "input.send",
            {"kind": "key", "key": "Control", "mode": "release"},
            timeout=5.0,
        )
        assert release_control["active_actions"] == []

        cancel_res = await manager.rpc("input.cancel_all", {}, timeout=5.0)
        assert cancel_res["released"] == []
    finally:
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)


def test_time_controller_busy_and_cancel_during_capture_after(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
) -> None:
    harness = tmp_path / "time_controller_harness.gd"
    harness.write_text(
        "\n".join(
            [
                "extends SceneTree",
                "",
                'const TimeController := preload("res://addons/godot_livemcp/runtime/time_controller.gd")',
                "",
                "var _pending_cap_cb: Callable = Callable()",
                "var _capture_calls: int = 0",
                "var _owner: Node = null",
                "var _ran: bool = false",
                "",
                "func _mock_capture(cb: Callable, _ov: Dictionary, _q: float) -> void:",
                "\t_capture_calls += 1",
                "\t_pending_cap_cb = cb",
                "",
                "func _check(cond: bool, msg: String) -> void:",
                "\tif not cond:",
                '\t\tprinterr("FAIL: " + msg)',
                "\t\tquit(1)",
                "",
                "func _initialize() -> void:",
                "\t_owner = Node.new()",
                "\t_owner.process_mode = Node.PROCESS_MODE_ALWAYS",
                "\troot.add_child(_owner)",
                "",
                "func _process(_delta: float) -> bool:",
                "\tif _ran:",
                "\t\treturn true",
                "\t_ran = true",
                "\tvar tc: TimeController = TimeController.new(_owner, _mock_capture)",
                "",
                "\t# Case 1: pause during capture_after readback + concurrent step_ticks rejection.",
                "\tvar step1_calls: Array[Dictionary] = []",
                '\ttc.execute({"command": "step_ticks", "ticks": 2, "capture_after": true}, func(ok: bool, payload: Dictionary) -> void:',
                '\t\tstep1_calls.append({"ok": ok, "payload": payload})',
                "\t)",
                "\t_check(not paused, 'step_ticks should unpause')",
                "\ttc.on_physics_tick()",
                "\ttc.on_physics_tick()",
                "\t_check(not paused, 'step_ticks must stay unpaused through tick N PhysicsServer.step()')",
                "\ttc.on_pre_physics_tick()",
                "\t_check(paused, 'step_ticks should re-pause on pre-physics gate after tick N')",
                "\t_check(_capture_calls == 1, 'capture should be called once')",
                "\t_check(tc.is_stepping(), 'is_stepping should stay true while awaiting capture')",
                "\t_check(step1_calls.is_empty(), 'step1 should await capture callback')",
                "",
                "\tvar step2_calls: Array[Dictionary] = []",
                '\ttc.execute({"command": "step_ticks", "ticks": 2, "capture_after": true}, func(ok: bool, payload: Dictionary) -> void:',
                '\t\tstep2_calls.append({"ok": ok, "payload": payload})',
                "\t)",
                "\t_check(step2_calls.size() == 1, 'concurrent step_ticks must respond immediately')",
                "\t_check(not bool(step2_calls[0]['ok']), 'concurrent step_ticks must fail')",
                "\t_check(int(step2_calls[0]['payload']['code']) == TimeController.ERR_TIME_BUSY, 'concurrent step_ticks must return ERR_TIME_BUSY')",
                "\t_check(paused, 'concurrent step_ticks must not unpause during capture readback')",
                "\t_check(_capture_calls == 1, 'concurrent step_ticks must not start a second capture')",
                "",
                "\tvar pause_calls: Array[Dictionary] = []",
                '\ttc.execute({"command": "pause"}, func(ok: bool, payload: Dictionary) -> void:',
                '\t\tpause_calls.append({"ok": ok, "payload": payload})',
                "\t)",
                "\t_check(pause_calls.size() == 1 and bool(pause_calls[0]['ok']), 'pause should succeed')",
                "\t_check(step1_calls.size() == 1, 'pause during capture_after must flush awaiting step_ticks')",
                "\t_check(not bool(step1_calls[0]['ok']), 'flushed step1 must fail')",
                "\t_check(int(step1_calls[0]['payload']['code']) == TimeController.ERR_TIME_BUSY, 'flushed step1 must return ERR_TIME_BUSY')",
                "\t_check(str(step1_calls[0]['payload']['data']['code']) == 'TIME_STEP_CANCELLED', 'flushed step1 must report TIME_STEP_CANCELLED')",
                "\t_check(not tc.is_stepping(), 'is_stepping should clear after cancel')",
                "\t_pending_cap_cb.call(true, {'frame_id': 99})",
                "\t_check(step1_calls.size() == 1, 'late capture callback must be ignored')",
                "",
                "\t# Case 2: resume during capture_after readback.",
                "\tvar step3_calls: Array[Dictionary] = []",
                '\ttc.execute({"command": "step_ticks", "ticks": 1, "capture_after": true}, func(ok: bool, payload: Dictionary) -> void:',
                '\t\tstep3_calls.append({"ok": ok, "payload": payload})',
                "\t)",
                "\ttc.on_physics_tick()",
                "\ttc.on_pre_physics_tick()",
                "\t_check(paused and tc.is_stepping(), 'step3 awaiting capture while paused')",
                "\tvar resume_calls: Array[Dictionary] = []",
                '\ttc.execute({"command": "resume"}, func(ok: bool, payload: Dictionary) -> void:',
                '\t\tresume_calls.append({"ok": ok, "payload": payload})',
                "\t)",
                "\t_check(resume_calls.size() == 1 and bool(resume_calls[0]['ok']), 'resume should succeed')",
                "\t_check(not paused, 'resume should unpause')",
                "\t_check(step3_calls.size() == 1 and not bool(step3_calls[0]['ok']), 'resume must flush awaiting step3')",
                "\t_check(str(step3_calls[0]['payload']['data']['code']) == 'TIME_STEP_CANCELLED', 'step3 must report TIME_STEP_CANCELLED')",
                "\t_pending_cap_cb.call(true, {'frame_id': 100})",
                "\t_check(step3_calls.size() == 1, 'late capture callback after resume must be ignored')",
                "",
                "\t# Case 3: disconnect during capture_after drops silently.",
                "\tvar step4_calls: Array[Dictionary] = []",
                '\ttc.execute({"command": "step_ticks", "ticks": 1, "capture_after": true}, func(ok: bool, payload: Dictionary) -> void:',
                '\t\tstep4_calls.append({"ok": ok, "payload": payload})',
                "\t)",
                "\ttc.on_physics_tick()",
                "\ttc.on_pre_physics_tick()",
                "\t_check(paused and tc.is_stepping(), 'step4 awaiting capture')",
                "\ttc.on_client_disconnected()",
                "\t_check(paused, 'disconnect must leave tree paused')",
                "\t_check(not tc.is_stepping(), 'disconnect must clear awaiting state')",
                "\t_check(step4_calls.is_empty(), 'disconnect must drop callback silently')",
                "\t_pending_cap_cb.call(true, {'frame_id': 101})",
                "\t_check(step4_calls.is_empty(), 'late capture callback after disconnect must be ignored')",
                "",
                '\tprint("TIME_CONTROLLER_HARNESS_OK")',
                "\tquit(0)",
                "\treturn true",
                "",
            ]
        ),
        encoding="utf-8",
    )
    proc = subprocess.run(
        [str(godot_bin), "--headless", "--path", str(repo_root), "--script", str(harness)],
        cwd=repo_root,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    combined = f"{proc.stdout}\n{proc.stderr}"
    assert proc.returncode == 0, f"TimeController harness failed:\n{combined}"
    assert "TIME_CONTROLLER_HARNESS_OK" in proc.stdout, f"Missing OK marker:\n{combined}"
    assert "FAIL:" not in combined, f"Harness assertion failed:\n{combined}"


async def test_sequence_wait_duration_ticks_ms_and_mouse_drag_null_to(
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
            headless=True,
        )
        managed_pid = manager.managed_pid

        # 1. Bare wait without timing fields must be rejected.
        with pytest.raises(GodotRpcError) as exc_wait:
            await manager.rpc("input.run_sequence", {"steps": [{"type": "wait"}]}, timeout=5.0)
        assert "wait" in str(exc_wait.value).lower()

        # 2. wait with duration_ticks advances the next step by >= 12 physics ticks.
        res_ticks = await manager.rpc(
            "input.run_sequence",
            {
                "steps": [
                    {"type": "action", "action": "move_forward", "mode": "press"},
                    {"type": "wait", "duration_ticks": 12},
                    {"type": "action", "action": "move_forward", "mode": "release"},
                ]
            },
            timeout=10.0,
        )
        assert res_ticks["ok"] is True
        tl_ticks = res_ticks["timeline"]
        assert len(tl_ticks) == 3
        tick_delta = int(tl_ticks[2]["physics_tick"]) - int(tl_ticks[0]["physics_tick"])
        assert tick_delta >= 12, f"Expected >= 12 ticks elapsed after wait, got {tick_delta}: {tl_ticks}"

        # 3. wait with duration_ms advances the next step by >= 150 ms.
        res_ms = await manager.rpc(
            "input.run_sequence",
            {
                "steps": [
                    {"type": "action", "action": "move_left", "mode": "press"},
                    {"type": "wait", "duration_ms": 150},
                    {"type": "action", "action": "move_left", "mode": "release"},
                ]
            },
            timeout=10.0,
        )
        assert res_ms["ok"] is True
        tl_ms = res_ms["timeline"]
        assert len(tl_ms) == 3
        ms_delta = int(tl_ms[2]["elapsed_ms"]) - int(tl_ms[0]["elapsed_ms"])
        assert ms_delta >= 150, f"Expected >= 150ms elapsed after wait, got {ms_delta}: {tl_ms}"

        # 4. mouse_drag with explicit "to": null falls back to "position".
        drag_res = await manager.rpc(
            "input.send",
            {
                "kind": "mouse_drag",
                "from": [10.0, 10.0],
                "to": None,
                "position": [120.0, 80.0],
                "duration_ticks": 3,
                "wait": True,
            },
            timeout=10.0,
        )
        assert drag_res["ok"] is True
        assert drag_res["completed"] is True
        assert drag_res["active_actions"] == []
    finally:
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)

