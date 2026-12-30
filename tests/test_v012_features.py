from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import shutil
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from PIL import Image, ImageStat

from godot_livemcp.config import ServerConfig
from godot_livemcp.discovery import is_pid_alive
from godot_livemcp.frame_buffer import FrameRingBuffer, stitch_contact_sheet
from godot_livemcp.godot_client import GodotSessionManager
from godot_livemcp.mcp_server import create_mcp_server
from godot_livemcp.pause_gate import PauseGate
from godot_livemcp.protocol import Gav1Frame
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


def _tool_blocks(res: Any) -> list[Any]:
    return list(res.content if hasattr(res, "content") else res)


def _decode_rgb_jpeg(jpeg_bytes: bytes) -> Image.Image:
    with Image.open(io.BytesIO(jpeg_bytes)) as img:
        return img.convert("RGB")


def _assert_non_blank(img: Image.Image, label: str = "frame") -> None:
    stat = ImageStat.Stat(img)
    avg_stddev = sum(stat.stddev) / len(stat.stddev)
    assert avg_stddev > 1.0, f"{label} looks blank (stddev={stat.stddev})"


def _build_nested_inspect_probe_project(repo_root: Path, proj_dir: Path) -> Path:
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
                'config/name="LiveMCP Inspect Probe"',
                'run/main_scene="res://probe.tscn"',
                'config/features=PackedStringArray("4.4", "GL Compatibility")',
                "",
                "[autoload]",
                'GodotLiveMCP="*res://addons/godot_livemcp/runtime/bridge_entry.gd"',
                "",
                "[rendering]",
                'renderer/rendering_method="gl_compatibility"',
                'renderer/rendering_method.mobile="gl_compatibility"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    (proj_dir / "probe_stats.gd").write_text(
        "\n".join(
            [
                "extends Resource",
                "class_name ProbeStats",
                "",
                "@export var hp: int = 75",
                "@export var armor: float = 12.5",
                "var self_ref: Resource = null",
                "var meta: Dictionary = {\"rank\": \"alpha\", \"tags\": [\"boss\", \"dragon\"]}",
                "",
            ]
        ),
        encoding="utf-8",
    )
    (proj_dir / "probe_leg.gd").write_text(
        "\n".join(
            [
                "extends RefCounted",
                "class_name ProbeLeg",
                "",
                "var name: String = \"\"",
                "var phase: float = 0.0",
                "var grounded: bool = true",
                "",
                "func _init(p_name: String, p_phase: float, p_grounded: bool) -> void:",
                "\tname = p_name",
                "\tphase = p_phase",
                "\tgrounded = p_grounded",
                "",
            ]
        ),
        encoding="utf-8",
    )
    (proj_dir / "probe.gd").write_text(
        "\n".join(
            [
                "extends Node3D",
                "",
                'const ProbeStatsScript := preload("res://probe_stats.gd")',
                'const ProbeLegScript := preload("res://probe_leg.gd")',
                "",
                "var stats: Resource = null",
                "var legs: Array = []",
                "",
                "func _ready() -> void:",
                "\tposition = Vector3(3.5, 1.25, -2.0)",
                "\tstats = ProbeStatsScript.new()",
                "\tstats.self_ref = stats",
                '\tlegs = [ProbeLegScript.new("front_left", 0.5, true), ProbeLegScript.new("front_right", 0.85, false)]',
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
                '[node name="Probe" type="Node3D"]',
                'script = ExtResource("1_probe")',
                "",
            ]
        ),
        encoding="utf-8",
    )
    return proj_dir


def test_stitch_contact_sheet_supports_up_to_16_frames_with_width_cap() -> None:
    frames: list[Gav1Frame] = []
    for idx in range(16):
        img = Image.new("RGB", (640, 360), ((idx * 17) % 255, (idx * 37) % 255, 120))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=80)
        frames.append(
            Gav1Frame(
                frame_id=idx + 1,
                timestamp_ms=1000 + idx * 50,
                physics_tick=idx * 2,
                width=640,
                height=360,
                meta={},
                jpeg_bytes=buf.getvalue(),
            )
        )

    sheet_12 = stitch_contact_sheet(frames[:12], max_frames=12, max_sheet_width=1920)
    img_12 = _decode_rgb_jpeg(sheet_12)
    assert img_12.size[0] <= 1920
    assert img_12.size[0] > 900
    assert img_12.size[1] > 500

    sheet_16 = stitch_contact_sheet(frames, max_frames=16, max_sheet_width=1920)
    img_16 = _decode_rgb_jpeg(sheet_16)
    assert img_16.size[0] <= 1920
    assert img_16.size[1] > img_12.size[1]


async def test_godot_reload_scene_resets_state_switches_scene_and_respects_pause_gate(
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
        mcp = create_mcp_server(manager, server, frame_buffer, pause_gate)

        # Move player away from origin and pause SceneTree.
        await mcp.call_tool(
            "godot_input",
            {"kind": "action", "action": "move_right", "mode": "hold", "duration_ticks": 15},
        )
        await mcp.call_tool("godot_time_control", {"command": "pause"})
        moved = json.loads(
            _tool_blocks(await mcp.call_tool("godot_telemetry", {"snapshot_at_physics_end": False}))[0].text
        )
        assert moved["custom_providers"]["/root/Main3D/Player"]["position"]["x"] > 0.3

        # Soft Pause must block godot_reload_scene cleanly.
        pause_gate.pause()
        blocked = json.loads(_tool_blocks(await mcp.call_tool("godot_reload_scene", {}))[0].text)
        assert blocked["status"] == "paused_by_user"
        pause_gate.resume()

        # Reload current scene resets position back to origin and unpauses by default.
        reloaded = json.loads(_tool_blocks(await mcp.call_tool("godot_reload_scene", {}))[0].text)
        assert reloaded["ok"] is True
        assert reloaded["reloaded"] is True
        assert reloaded["paused"] is False
        assert reloaded["scene_path"].endswith("main_3d.tscn")

        reset_tel = json.loads(
            _tool_blocks(await mcp.call_tool("godot_telemetry", {"snapshot_at_physics_end": False}))[0].text
        )
        assert abs(reset_tel["custom_providers"]["/root/Main3D/Player"]["position"]["x"]) < 0.05

        # Switch to 2D scene via safe res:// path.
        switched = json.loads(
            _tool_blocks(
                await mcp.call_tool("godot_reload_scene", {"scene_path": "res://demo/main_2d.tscn"})
            )[0].text
        )
        assert switched["ok"] is True
        assert switched["scene_path"] == "res://demo/main_2d.tscn"
        assert switched["scene_name"] == "Main2D"

        # Invalid/unsafe scene paths must raise ToolError.
        with pytest.raises(ToolError) as bad_exc:
            await mcp.call_tool("godot_reload_scene", {"scene_path": "../secret.tscn"})
        assert "INVALID" in str(bad_exc.value).upper()

        with pytest.raises(ToolError) as missing_exc:
            await mcp.call_tool("godot_reload_scene", {"scene_path": "res://demo/missing.tscn"})
        assert "NOT_FOUND" in str(missing_exc.value).upper() or "INVALID" in str(missing_exc.value).upper()
    finally:
        await server.stop()
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)


async def test_godot_look_multi_view_captures_same_tick_contact_sheet(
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

        # Trigger movement (non-blocking) then capture 4 views on the exact same frozen tick.
        await mcp.call_tool(
            "godot_input",
            {"kind": "action", "action": "move_right", "mode": "hold", "duration_ticks": 30, "wait": False},
        )
        await asyncio.sleep(0.08)

        res = await mcp.call_tool(
            "godot_look",
            {
                "views": ["front", "side_right", "top", "three_quarter"],
                "view_override": {
                    "target_path": "/root/Main3D/Player",
                    "distance": 5.0,
                    "aspect_preset": "landscape_sd",
                },
                "freeze_tick": True,
            },
        )
        blocks = _tool_blocks(res)
        assert len(blocks) == 2
        assert blocks[0].type == "image"
        assert blocks[0].mime_type == "image/jpeg"

        meta = json.loads(blocks[1].text)
        assert meta["view_count"] == 4
        assert meta["grid"] == "2x2"
        assert meta["frozen_tick"] is True
        frames = meta["frames"]
        assert len(frames) == 4

        ticks = {int(f["physics_tick"]) for f in frames}
        assert len(ticks) == 1, f"All views must share the same frozen physics_tick, got {ticks}"
        assert meta["frozen_physics_tick"] == next(iter(ticks))

        by_label = {f["label"]: f["meta"]["camera_pose"]["position"] for f in frames}
        assert by_label["front"][2] < -2.5
        assert by_label["side_right"][0] > 2.5
        assert by_label["top"][1] > 4.0
        assert by_label["three_quarter"][0] > 1.0 and by_label["three_quarter"][2] < -1.5
        # Verify target world X did not drift while move_right was held across captures.
        assert abs(by_label["top"][0] - by_label["front"][0]) < 0.01, (
            f"Target drifted between frozen multi-view frames: front={by_label['front']}, top={by_label['top']}"
        )

        sheet_img = _decode_rgb_jpeg(base64.b64decode(blocks[0].data))
        _assert_non_blank(sheet_img, "multi_view_contact_sheet")

        # Verify SceneTree was restored to unpaused after capture.
        await asyncio.sleep(0.15)
        t1 = await manager.rpc("ping", timeout=3.0)
        await asyncio.sleep(0.15)
        t2 = await manager.rpc("ping", timeout=3.0)
        assert t2["physics_tick"] > t1["physics_tick"]
    finally:
        await server.stop()
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)


async def test_run_sequence_track_nodes_burst_marker_and_12_captures(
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

        await mcp.call_tool(
            "godot_set_view",
            {"view_source": "main", "aspect_preset": "landscape_sd"},
        )

        # 1. Burst step + marker + track_nodes + max_captures=12.
        res = await mcp.call_tool(
            "godot_run_sequence",
            {
                "steps": [
                    {"at_tick": 0, "type": "action", "action": "move_right", "mode": "press"},
                    {"type": "marker", "label": "launch_arc"},
                    {"type": "action", "action": "jump", "mode": "tap", "duration_ticks": 2},
                    {"type": "burst", "frames": 10, "every_ticks": 2, "label": "arc"},
                    {"type": "wait", "duration_ticks": 22},
                    {"type": "action", "action": "move_right", "mode": "release"},
                ],
                "max_captures": 12,
                "track_nodes": ["/root/Main3D/Player"],
            },
        )
        blocks = _tool_blocks(res)
        assert len(blocks) == 2
        assert blocks[0].type == "image"
        summary = json.loads(blocks[1].text)
        assert summary["ok"] is True
        assert summary["frame_count"] == 10
        labels = [f["label"] for f in summary["frames"]]
        assert labels[0] == "arc #1"
        assert labels[-1] == "arc #10"

        # Marker appears in timeline.
        marker_events = [e for e in summary["timeline"] if e.get("type") == "marker"]
        assert len(marker_events) == 1
        assert marker_events[0]["label"] == "launch_arc"

        # track_nodes auto-enables telemetry capture on frames with tracked_nodes populated.
        tracked_xs: list[float] = []
        for frame in summary["frames"]:
            tel = frame.get("telemetry", {})
            tracked = tel.get("tracked_nodes", {})
            assert "/root/Main3D/Player" in tracked
            node_data = tracked["/root/Main3D/Player"]
            assert "global_position" in node_data
            assert "velocity" in node_data
            tracked_xs.append(float(node_data["global_position"]["x"]))
        assert tracked_xs[-1] > tracked_xs[0] + 0.1

        sheet_img = _decode_rgb_jpeg(base64.b64decode(blocks[0].data))
        assert sheet_img.size[0] <= 1920
        _assert_non_blank(sheet_img, "burst_10_sheet")

        # 2. Marker tags interval captures when capture_interval_ticks is used.
        res_marker = await mcp.call_tool(
            "godot_run_sequence",
            {
                "steps": [
                    {"at_tick": 0, "type": "marker", "label": "turn_start"},
                    {"type": "wait", "duration_ticks": 10},
                ],
                "capture_interval_ticks": 5,
                "max_captures": 4,
            },
        )
        summary_m = json.loads(_tool_blocks(res_marker)[1].text)
        assert any("turn_start" in f["label"] for f in summary_m["frames"])
    finally:
        await server.stop()
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)


async def test_inspect_node_object_depth_circular_guard_and_path_expressions(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_sessions_dir(monkeypatch, tmp_path)
    probe_dir = _build_nested_inspect_probe_project(repo_root, tmp_path / "inspect_probe")
    frame_buffer = FrameRingBuffer()
    pause_gate = PauseGate()
    manager = GodotSessionManager(ServerConfig(), frame_buffer)
    server = ViewerWebServer(ServerConfig(viewer_port=0), manager, frame_buffer, pause_gate)
    managed_pid: int | None = None
    try:
        await server.start()
        await manager.launch(
            project_path=str(probe_dir),
            scene="res://probe.tscn",
            godot_path=str(godot_bin),
            headless=True,
        )
        managed_pid = manager.managed_pid
        mcp = create_mcp_server(manager, server, frame_buffer, pause_gate)

        # Default object_depth=0 keeps Resource/RefCounted compact.
        shallow = json.loads(
            _tool_blocks(
                await mcp.call_tool(
                    "godot_inspect_node",
                    {"node_path": "/root/Probe", "properties": ["stats", "legs"]},
                )
            )[0].text
        )
        assert shallow["properties"]["stats"]["__type"] == "Resource"
        assert "properties" not in shallow["properties"]["stats"]

        # object_depth=2 expands Resource and RefCounted safely with cycle detection.
        deep = json.loads(
            _tool_blocks(
                await mcp.call_tool(
                    "godot_inspect_node",
                    {
                        "node_path": "/root/Probe",
                        "properties": ["stats", "legs"],
                        "object_depth": 2,
                    },
                )
            )[0].text
        )
        stats_obj = deep["properties"]["stats"]
        assert stats_obj["properties"]["hp"] == 75
        assert abs(stats_obj["properties"]["armor"] - 12.5) < 0.01
        assert stats_obj["properties"]["self_ref"]["__circular_ref"] is True

        legs_arr = deep["properties"]["legs"]
        assert len(legs_arr) == 2
        assert legs_arr[0]["properties"]["name"] == "front_left"
        assert abs(legs_arr[0]["properties"]["phase"] - 0.5) < 0.01

        # Dotted + indexed path expressions read nested fields directly.
        dotted = json.loads(
            _tool_blocks(
                await mcp.call_tool(
                    "godot_inspect_node",
                    {
                        "node_path": "/root/Probe",
                        "properties": [
                            "stats.hp",
                            "stats.meta.rank",
                            "stats.meta.tags[1]",
                            "legs[0].phase",
                            "legs[1].name",
                            "global_position.x",
                        ],
                    },
                )
            )[0].text
        )
        p = dotted["properties"]
        assert p["stats.hp"] == 75
        assert p["stats.meta.rank"] == "alpha"
        assert p["stats.meta.tags[1]"] == "dragon"
        assert abs(p["legs[0].phase"] - 0.5) < 0.01
        assert p["legs[1].name"] == "front_right"
        assert abs(p["global_position.x"] - 3.5) < 0.05
    finally:
        await server.stop()
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)


async def test_resolution_independent_mouse_norm_pos_and_world_pos(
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

        # Normalized coordinates on 1280x720 window -> (640, 180).
        move_res = json.loads(
            _tool_blocks(
                await mcp.call_tool(
                    "godot_input",
                    {"kind": "mouse_move", "norm_pos": [0.5, 0.25]},
                )
            )[0].text
        )
        assert move_res["ok"] is True
        assert abs(move_res["resolved_position"][0] - 640.0) < 2.0
        assert abs(move_res["resolved_position"][1] - 180.0) < 2.0

        # Normalized drag from (0.25, 0.5) to (0.75, 0.5).
        drag_res = json.loads(
            _tool_blocks(
                await mcp.call_tool(
                    "godot_input",
                    {
                        "kind": "mouse_drag",
                        "from_norm": [0.25, 0.5],
                        "to_norm": [0.75, 0.5],
                        "duration_ticks": 4,
                    },
                )
            )[0].text
        )
        assert drag_res["ok"] is True
        assert drag_res["completed"] is True
        assert abs(drag_res["resolved_position"][0] - 960.0) < 2.0

        # 3D world_pos projection onto main viewport (player is at ~(0, 0.9, 0), visible in camera).
        click_3d = json.loads(
            _tool_blocks(
                await mcp.call_tool(
                    "godot_input",
                    {"kind": "mouse_click", "world_pos": [0.0, 0.9, 0.0]},
                )
            )[0].text
        )
        assert click_3d["ok"] is True
        rx, ry = click_3d["resolved_position"]
        assert 100.0 < rx < 1180.0 and 50.0 < ry < 670.0

        # Point behind 3D camera must return a clear ToolError.
        with pytest.raises(ToolError) as behind_exc:
            await mcp.call_tool(
                "godot_input",
                {"kind": "mouse_click", "world_pos": [0.0, 2.0, 50.0]},
            )
        assert "behind" in str(behind_exc.value).lower() or "INVALID_INPUT" in str(behind_exc.value)

        # Switch to 2D scene and test 2D world_pos projection.
        await mcp.call_tool("godot_reload_scene", {"scene_path": "res://demo/main_2d.tscn"})
        move_2d = json.loads(
            _tool_blocks(
                await mcp.call_tool(
                    "godot_input",
                    {"kind": "mouse_move", "world_pos": [640.0, 360.0]},
                )
            )[0].text
        )
        assert move_2d["ok"] is True
        assert 0.0 <= move_2d["resolved_position"][0] <= 1280.0
        assert 0.0 <= move_2d["resolved_position"][1] <= 720.0
    finally:
        await server.stop()
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)


async def test_detached_3d_auto_frame_centers_and_scales_to_target_aabb(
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

        await mcp.call_tool(
            "godot_set_view",
            {
                "view_source": "detached_3d",
                "camera_mode": "orbit_3d",
                "target_path": "/root/Main3D/Player",
                "preset": "front",
                "auto_frame": True,
                "auto_frame_margin": 1.3,
                "aspect_preset": "landscape_sd",
            },
        )
        look1 = _tool_blocks(await mcp.call_tool("godot_look", {}))
        meta1 = json.loads(look1[1].text)
        pose1 = meta1["meta"]["camera_pose"]
        bounds1 = pose1.get("auto_frame_bounds")
        assert isinstance(bounds1, dict)
        assert bounds1["radius"] > 0.3
        dist1 = float(bounds1["distance"])
        assert dist1 > 1.0
        assert pose1["position"][2] < -1.0
        _assert_non_blank(_decode_rgb_jpeg(base64.b64decode(look1[0].data)), "auto_frame_tight")

        # Larger margin pulls camera proportionally further back.
        await mcp.call_tool(
            "godot_set_view",
            {"auto_frame": True, "auto_frame_margin": 2.2},
        )
        look2 = _tool_blocks(await mcp.call_tool("godot_look", {}))
        meta2 = json.loads(look2[1].text)
        dist2 = float(meta2["meta"]["camera_pose"]["auto_frame_bounds"]["distance"])
        assert dist2 > dist1 * 1.4
    finally:
        await server.stop()
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)


async def test_godot_logs_substring_filter_and_level_counts(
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
        mcp = create_mcp_server(manager, server, frame_buffer, pause_gate)

        deadline = time.monotonic() + 3.0
        all_logs: dict[str, Any] = {}
        while time.monotonic() < deadline:
            all_logs = json.loads(
                _tool_blocks(await mcp.call_tool("godot_logs", {"since_id": 0, "level": "all"}))[0].text
            )
            counts = all_logs.get("counts", {})
            if counts.get("warning", 0) >= 1 and counts.get("error", 0) >= 1:
                break
            await asyncio.sleep(0.05)

        assert all_logs["counts"]["warning"] >= 1
        assert all_logs["counts"]["error"] >= 1
        assert "info" in all_logs["counts"]

        # Case-insensitive substring filter narrows entries and updates counts.
        filtered = json.loads(
            _tool_blocks(
                await mcp.call_tool(
                    "godot_logs",
                    {"since_id": 0, "level": "all", "contains": "TEST WARNING"},
                )
            )[0].text
        )
        assert len(filtered["entries"]) >= 1
        assert all("test warning" in e["message"].lower() for e in filtered["entries"])
        assert filtered["counts"]["warning"] >= 1
        assert filtered["counts"]["error"] == 0
    finally:
        await server.stop()
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)

    # Also test process_logs fallback (Godot 4.4 / disconnected) with contains + counts.
    fb_mgr = GodotSessionManager(ServerConfig(), FrameRingBuffer())
    fb_mgr._append_process_log("stdout", "info", "Boot complete")
    fb_mgr._append_process_log("stderr", "error", "Shader compile FAILED")
    fb_mgr._append_process_log("stderr", "warning", "Deprecated API call")
    fb_server = ViewerWebServer(ServerConfig(viewer_port=0), fb_mgr, FrameRingBuffer(), PauseGate())
    fb_mcp = create_mcp_server(fb_mgr, fb_server, FrameRingBuffer(), PauseGate())
    fb_res = json.loads(
        _tool_blocks(await fb_mcp.call_tool("godot_logs", {"contains": "shader"}))[0].text
    )
    assert len(fb_res["entries"]) == 1
    assert fb_res["entries"][0]["message"] == "Shader compile FAILED"
    assert fb_res["counts"] == {"info": 0, "warning": 0, "error": 1}
