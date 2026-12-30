from __future__ import annotations

import asyncio
import json
import math
import shutil
import sys
import time
from pathlib import Path
from typing import Any

import pytest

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


def _tool_text(res: Any) -> str:
    blocks = res.content if hasattr(res, "content") else res
    return blocks[0].text


def _find_nodes_by_name(node: dict[str, Any] | None, target_name: str) -> list[dict[str, Any]]:
    if not isinstance(node, dict):
        return []
    found: list[dict[str, Any]] = []
    if node.get("name") == target_name:
        found.append(node)
    for child in node.get("children", []):
        found.extend(_find_nodes_by_name(child, target_name))
    return found


def _build_custom_telemetry_probe_project(repo_root: Path, proj_dir: Path) -> Path:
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
                'config/name="LiveMCP Telemetry Probe"',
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
    (proj_dir / "probe.gd").write_text(
        "\n".join(
            [
                "extends Node3D",
                "",
                "var vec2_val: Vector2 = Vector2(1.5, -2.5)",
                "var vec2i_val: Vector2i = Vector2i(3, -4)",
                "var vec3i_val: Vector3i = Vector3i(5, 6, 7)",
                "var vec4_val: Vector4 = Vector4(1.0, 2.0, 3.0, 4.0)",
                "var vec4i_val: Vector4i = Vector4i(1, 2, 3, 4)",
                "var rect_val: Rect2 = Rect2(1.0, 2.0, 3.0, 4.0)",
                "var recti_val: Rect2i = Rect2i(10, 20, 30, 40)",
                "var quat_val: Quaternion = Quaternion.IDENTITY",
                "var aabb_val: AABB = AABB(Vector3(-1, -2, -3), Vector3(2, 4, 6))",
                "var color_val: Color = Color(0.25, 0.5, 0.75, 1.0)",
                "var path_val: NodePath = NodePath(\"../Other\")",
                "var name_val: StringName = &\"probe_name\"",
                "var rid_val: RID = RID()",
                "var nan_val: float = NAN",
                "var inf_val: float = INF",
                "var transform2d_val: Transform2D = Transform2D.IDENTITY",
                "var basis_val: Basis = Basis.IDENTITY",
                "var packed_floats: PackedFloat32Array = PackedFloat32Array()",
                "var big_array: Array = []",
                "var big_dict: Dictionary = {}",
                "var deep_dict: Dictionary = {}",
                "",
                "func _ready() -> void:",
                "\tfor i: int in range(120):",
                "\t\tbig_array.append(i)",
                "\t\tbig_dict[\"k_%d\" % i] = i",
                "\t\tpacked_floats.append(float(i))",
                "\tvar cur: Dictionary = {\"leaf\": true}",
                "\tfor d: int in range(10):",
                "\t\tcur = {\"level\": d, \"next\": cur}",
                "\tdeep_dict = cur",
                '\tGodotLiveMCP.register_telemetry("probe_custom", _provide_telemetry)',
                '\tGodotLiveMCP.register_telemetry("probe_removed", func() -> Dictionary: return {"gone": true})',
                '\tGodotLiveMCP.unregister_telemetry("probe_removed")',
                "",
                "func _provide_telemetry() -> Dictionary:",
                "\treturn {",
                '\t\t"score": 42,',
                '\t\t"origin": Vector3(1.0, 2.0, 3.0),',
                '\t\t"nan_metric": NAN,',
                "\t}",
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


def _build_allow_call_method_project(repo_root: Path, proj_dir: Path) -> Path:
    proj_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        repo_root / "addons" / "godot_livemcp",
        proj_dir / "addons" / "godot_livemcp",
        dirs_exist_ok=True,
    )
    shutil.copytree(
        repo_root / "demo",
        proj_dir / "demo",
        dirs_exist_ok=True,
    )
    project_text = (repo_root / "project.godot").read_text(encoding="utf-8")
    project_text += "\n[godot_livemcp]\n\nsecurity/allow_call_method=true\n"
    (proj_dir / "project.godot").write_text(project_text, encoding="utf-8")
    return proj_dir


async def test_scene_tree_filtering_and_max_nodes_truncation(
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
        pause_gate.pause()

        # Read-only godot_scene_tree remains available while Soft Pause is active.
        filtered = json.loads(
            _tool_text(
                await mcp.call_tool(
                    "godot_scene_tree",
                    {"root_path": "/root", "max_depth": 4, "group_filter": "agent_telemetry"},
                )
            )
        )
        assert filtered["truncated"] is False
        assert filtered["node_count"] >= 1
        players = _find_nodes_by_name(filtered["root"], "Player")
        assert len(players) == 1
        assert players[0]["path"] == "/root/Main3D/Player"
        assert "agent_telemetry" in players[0]["groups"]

        by_class = await manager.rpc(
            "telemetry.scene_tree",
            {"root_path": "/root/Main3D", "max_depth": 4, "class_filter": "StaticBody3D"},
            timeout=5.0,
        )
        assert _find_nodes_by_name(by_class["root"], "Floor")
        assert _find_nodes_by_name(by_class["root"], "Wall")
        assert not _find_nodes_by_name(by_class["root"], "Player")

        truncated = await manager.rpc(
            "telemetry.scene_tree",
            {"root_path": "/root/Main3D", "max_depth": 4, "max_nodes": 3},
            timeout=5.0,
        )
        assert truncated["node_count"] == 3
        assert truncated["truncated"] is True

        # Filtered traversal with nested matching nodes must enforce max_nodes pre-order.
        node3d_classes = {
            "Node3D",
            "DirectionalLight3D",
            "Camera3D",
            "StaticBody3D",
            "CharacterBody3D",
            "MeshInstance3D",
            "CollisionShape3D",
        }

        def _count_matching_nodes(node: dict[str, Any] | None) -> int:
            if not isinstance(node, dict):
                return 0
            total = 1 if node.get("type") in node3d_classes else 0
            for child in node.get("children", []):
                total += _count_matching_nodes(child)
            return total

        for limit in (2, 3, 4):
            filtered_trunc = await manager.rpc(
                "telemetry.scene_tree",
                {
                    "root_path": "/root/Main3D",
                    "max_depth": 4,
                    "class_filter": "Node3D",
                    "max_nodes": limit,
                },
                timeout=5.0,
            )
            actual_matches = _count_matching_nodes(filtered_trunc["root"])
            assert actual_matches <= limit
            assert filtered_trunc["node_count"] == actual_matches
            assert filtered_trunc["node_count"] == limit
            assert filtered_trunc["truncated"] is True

        with pytest.raises(GodotRpcError) as exc_info:
            await manager.rpc(
                "telemetry.scene_tree",
                {"root_path": "/root/DoesNotExist"},
                timeout=5.0,
            )
        assert exc_info.value.code == -32050
    finally:
        await server.stop()
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)


async def test_inspect_node_variant_serialization(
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
        inspected = json.loads(
            _tool_text(
                await mcp.call_tool(
                    "godot_inspect_node",
                    {
                        "node_path": "/root/Main3D/Player",
                        "properties": ["position", "global_transform", "velocity", "collision_layer"],
                    },
                )
            )
        )
        assert inspected["path"] == "/root/Main3D/Player"
        assert inspected["type"] == "CharacterBody3D"
        assert "agent_telemetry" in inspected["groups"]
        props = inspected["properties"]
        assert set(props["position"].keys()) == {"x", "y", "z"}
        assert "basis" in props["global_transform"]
        assert "origin" in props["global_transform"]
        assert set(props["global_transform"]["origin"].keys()) == {"x", "y", "z"}
        assert set(props["global_transform"]["basis"].keys()) == {"x", "y", "z"}
        assert set(props["velocity"].keys()) == {"x", "y", "z"}
        assert props["collision_layer"] == 4

        # Full default inspection also succeeds and serializes non-JSON types cleanly.
        default_inspect = await manager.rpc(
            "telemetry.inspect_node",
            {"node_path": "/root/Main3D/Player"},
            timeout=5.0,
        )
        assert "position" in default_inspect["properties"]
        assert "global_transform" in default_inspect["properties"]
    finally:
        await server.stop()
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)

    # Probe project tests all Variant types, NaN/Inf, depth cap (6), and item cap (100).
    probe_dir = _build_custom_telemetry_probe_project(repo_root, tmp_path / "variant_probe")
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

        probe_res = await probe_manager.rpc(
            "telemetry.inspect_node",
            {
                "node_path": "/root/Probe",
                "properties": [
                    "vec2_val",
                    "vec2i_val",
                    "vec3i_val",
                    "vec4_val",
                    "vec4i_val",
                    "rect_val",
                    "recti_val",
                    "quat_val",
                    "aabb_val",
                    "color_val",
                    "path_val",
                    "name_val",
                    "rid_val",
                    "nan_val",
                    "inf_val",
                    "transform2d_val",
                    "basis_val",
                    "packed_floats",
                    "big_array",
                    "big_dict",
                    "deep_dict",
                ],
            },
            timeout=5.0,
        )
        # Round-trip strictly via standard JSON (rejects NaN/Inf tokens).
        strict_json = json.dumps(probe_res, allow_nan=False)
        parsed = json.loads(strict_json)
        p = parsed["properties"]
        assert p["vec2_val"] == {"x": 1.5, "y": -2.5}
        assert p["vec2i_val"] == {"x": 3, "y": -4}
        assert p["vec3i_val"] == {"x": 5, "y": 6, "z": 7}
        assert p["vec4_val"] == {"x": 1.0, "y": 2.0, "z": 3.0, "w": 4.0}
        assert p["vec4i_val"] == {"x": 1, "y": 2, "z": 3, "w": 4}
        assert "position" in p["rect_val"] and "size" in p["rect_val"]
        assert "position" in p["recti_val"] and "size" in p["recti_val"]
        assert set(p["quat_val"].keys()) == {"x", "y", "z", "w"}
        assert "position" in p["aabb_val"] and "size" in p["aabb_val"]
        assert {"r", "g", "b", "a"}.issubset(p["color_val"].keys())
        assert p["path_val"] == "../Other"
        assert p["name_val"] == "probe_name"
        assert p["rid_val"]["__type"] == "RID"
        assert p["nan_val"] is None
        assert p["inf_val"] is None
        assert set(p["transform2d_val"].keys()) == {"x", "y", "origin"}
        assert set(p["basis_val"].keys()) == {"x", "y", "z"}
        assert p["packed_floats"]["__truncated"] is True
        assert len(p["packed_floats"]["items"]) == 100
        assert p["big_array"]["__truncated"] is True
        assert len(p["big_array"]["items"]) == 100
        assert p["big_dict"]["__truncated"] is True

        # Verify depth cap triggered before reaching leaf at depth 10.
        cur: Any = p["deep_dict"]
        depth = 0
        while isinstance(cur, dict) and "next" in cur:
            cur = cur["next"]
            depth += 1
        assert depth <= 6
        assert isinstance(cur, dict) and cur.get("__truncated") is True
    finally:
        await probe_manager.stop()
        assert _wait_for_pid_exit(probe_pid, timeout=5.0)


async def test_telemetry_performance_and_custom_agent_telemetry_group(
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
        pause_gate.pause()
        snap = json.loads(
            _tool_text(
                await mcp.call_tool(
                    "godot_telemetry",
                    {
                        "include_performance": True,
                        "include_custom": True,
                        "snapshot_at_physics_end": True,
                    },
                )
            )
        )
        assert isinstance(snap["physics_tick"], int)
        assert isinstance(snap["timestamp_ms"], int)
        perf = snap["performance"]
        assert "FPS" in perf
        assert "TIME_PHYSICS_PROCESS" in perf
        assert "TIME_PROCESS" in perf
        assert "MEMORY_STATIC" in perf
        assert "RENDER_TOTAL_DRAW_CALLS_IN_FRAME" in perf
        assert "PHYSICS_3D_ACTIVE_OBJECTS" in perf
        assert "PHYSICS_2D_ACTIVE_OBJECTS" in perf

        providers = snap["custom_providers"]
        assert "/root/Main3D/Player" in providers
        player_data = providers["/root/Main3D/Player"]
        assert set(player_data.keys()) >= {"position", "velocity", "on_floor", "stamina"}
        assert set(player_data["position"].keys()) == {"x", "y", "z"}
        assert isinstance(player_data["on_floor"], bool)
        assert math.isfinite(player_data["stamina"])

        # Immediate snapshot (snapshot_at_physics_end=False) skips performance when asked.
        light_snap = await manager.rpc(
            "telemetry.snapshot",
            {"include_performance": False, "include_custom": True, "snapshot_at_physics_end": False},
            timeout=5.0,
        )
        assert light_snap["performance"] == {}
        assert "/root/Main3D/Player" in light_snap["custom_providers"]
    finally:
        await server.stop()
        await manager.stop()
        assert _wait_for_pid_exit(managed_pid, timeout=5.0)

    # Verify GodotLiveMCP.register_telemetry / unregister_telemetry forwarding.
    probe_dir = _build_custom_telemetry_probe_project(repo_root, tmp_path / "telemetry_reg_probe")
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

        probe_snap = await probe_manager.rpc(
            "telemetry.snapshot",
            {"include_performance": True, "include_custom": True, "snapshot_at_physics_end": True},
            timeout=5.0,
        )
        json.dumps(probe_snap, allow_nan=False)
        providers = probe_snap["custom_providers"]
        assert "probe_custom" in providers
        assert providers["probe_custom"]["score"] == 42
        assert providers["probe_custom"]["origin"] == {"x": 1.0, "y": 2.0, "z": 3.0}
        assert providers["probe_custom"]["nan_metric"] is None
        assert "probe_removed" not in providers
    finally:
        await probe_manager.stop()
        assert _wait_for_pid_exit(probe_pid, timeout=5.0)


async def test_physics_query_3d_raycast_and_sphere_and_2d_raycast(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_sessions_dir(monkeypatch, tmp_path)

    # 3D scene queries
    frame_buffer = FrameRingBuffer()
    pause_gate = PauseGate()
    manager_3d = GodotSessionManager(ServerConfig(), frame_buffer)
    server_3d = ViewerWebServer(ServerConfig(viewer_port=0), manager_3d, frame_buffer, pause_gate)
    pid_3d: int | None = None
    try:
        await server_3d.start()
        await manager_3d.launch(
            project_path=str(repo_root),
            scene="res://demo/main_3d.tscn",
            godot_path=str(godot_bin),
            headless=True,
        )
        pid_3d = manager_3d.managed_pid

        mcp = create_mcp_server(manager_3d, server_3d, frame_buffer, pause_gate)

        # Let physics space sync at least one tick.
        await asyncio.sleep(0.15)

        floor_hit = json.loads(
            _tool_text(
                await mcp.call_tool(
                    "godot_physics_query",
                    {
                        "space": "3d",
                        "query_type": "raycast",
                        "origin": [2.0, 3.0, 0.0],
                        "target": [2.0, -2.0, 0.0],
                        "collision_mask": 0xFFFFFFFF,
                    },
                )
            )
        )
        assert floor_hit["hit"] is True
        assert floor_hit["results"][0]["collider_name"] == "Floor"
        assert floor_hit["results"][0]["collision_layer"] == 1
        assert abs(floor_hit["results"][0]["position"]["y"]) < 0.05

        wall_hit = await manager_3d.rpc(
            "telemetry.physics_query",
            {
                "space": "3d",
                "query_type": "raycast",
                "origin": [0.0, 1.25, -1.0],
                "target": [0.0, 1.25, -6.0],
                "collision_mask": 2,
                "exclude_paths": ["/root/Main3D/Player"],
            },
            timeout=5.0,
        )
        assert wall_hit["hit"] is True
        assert wall_hit["results"][0]["collider_name"] == "Wall"
        assert wall_hit["results"][0]["collision_layer"] == 2

        sphere_hit = await manager_3d.rpc(
            "telemetry.physics_query",
            {
                "space": "3d",
                "query_type": "sphere",
                "origin": [0.0, 0.5, 0.0],
                "radius": 1.2,
                "collision_mask": 0xFFFFFFFF,
            },
            timeout=5.0,
        )
        assert sphere_hit["hit"] is True
        hit_names = {entry["collider_name"] for entry in sphere_hit["results"]}
        assert "Floor" in hit_names
        assert "Player" in hit_names

        # Works while SceneTree itself is paused (agent_bridge uses PROCESS_MODE_ALWAYS).
        await manager_3d.rpc("time.control", {"command": "pause"}, timeout=5.0)
        paused_ray = await manager_3d.rpc(
            "telemetry.physics_query",
            {
                "space": "3d",
                "query_type": "raycast",
                "origin": [2.0, 3.0, 0.0],
                "target": [2.0, -2.0, 0.0],
            },
            timeout=5.0,
        )
        assert paused_ray["hit"] is True
        assert paused_ray["results"][0]["collider_name"] == "Floor"
    finally:
        await server_3d.stop()
        await manager_3d.stop()
        assert _wait_for_pid_exit(pid_3d, timeout=5.0)

    # 2D scene queries
    manager_2d = GodotSessionManager(ServerConfig(), FrameRingBuffer())
    pid_2d: int | None = None
    try:
        await manager_2d.launch(
            project_path=str(repo_root),
            scene="res://demo/main_2d.tscn",
            godot_path=str(godot_bin),
            headless=True,
        )
        pid_2d = manager_2d.managed_pid
        await asyncio.sleep(0.15)

        ray_2d = await manager_2d.rpc(
            "telemetry.physics_query",
            {
                "space": "2d",
                "query_type": "raycast",
                "origin": [500.0, 360.0],
                "target": [900.0, 360.0],
                "collision_mask": 0xFFFFFFFF,
            },
            timeout=5.0,
        )
        assert ray_2d["hit"] is True
        assert ray_2d["results"][0]["collider_name"] == "Obstacle2D"
        assert ray_2d["results"][0]["collision_layer"] == 2

        circle_2d = await manager_2d.rpc(
            "telemetry.physics_query",
            {
                "space": "2d",
                "query_type": "circle",
                "origin": [760.0, 360.0],
                "radius": 40.0,
                "collision_mask": 2,
            },
            timeout=5.0,
        )
        assert circle_2d["hit"] is True
        assert circle_2d["results"][0]["collider_name"] == "Obstacle2D"
    finally:
        await manager_2d.stop()
        assert _wait_for_pid_exit(pid_2d, timeout=5.0)


async def test_call_method_denied_by_default_and_allowed_when_opted_in(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_sessions_dir(monkeypatch, tmp_path)

    # Default repo project has allow_call_method=false -> PERMISSION_DENIED (-32030).
    manager_default = GodotSessionManager(ServerConfig(), FrameRingBuffer())
    pid_default: int | None = None
    try:
        await manager_default.launch(
            project_path=str(repo_root),
            scene="res://demo/main_3d.tscn",
            godot_path=str(godot_bin),
            headless=True,
        )
        pid_default = manager_default.managed_pid

        with pytest.raises(GodotRpcError) as exc_info:
            await manager_default.rpc(
                "debug.call_method",
                {
                    "node_path": "/root/Main3D/Player",
                    "method": "teleport_to",
                    "args": [[2.0, 3.0, 4.0]],
                },
                timeout=5.0,
            )
        assert exc_info.value.code == -32030
        assert exc_info.value.rpc_code == "PERMISSION_DENIED"
    finally:
        await manager_default.stop()
        assert _wait_for_pid_exit(pid_default, timeout=5.0)

    # Temporary project copy with godot_livemcp/security/allow_call_method=true.
    optin_dir = _build_allow_call_method_project(repo_root, tmp_path / "allow_call_method_proj")
    frame_buffer = FrameRingBuffer()
    pause_gate = PauseGate()
    manager_optin = GodotSessionManager(ServerConfig(), frame_buffer)
    server_optin = ViewerWebServer(ServerConfig(viewer_port=0), manager_optin, frame_buffer, pause_gate)
    pid_optin: int | None = None
    try:
        await server_optin.start()
        await manager_optin.launch(
            project_path=str(optin_dir),
            scene="res://demo/main_3d.tscn",
            godot_path=str(godot_bin),
            headless=True,
        )
        pid_optin = manager_optin.managed_pid

        mcp = create_mcp_server(manager_optin, server_optin, frame_buffer, pause_gate)

        # Soft Pause must block godot_call_method before hitting Godot.
        pause_gate.pause()
        blocked = json.loads(
            _tool_text(
                await mcp.call_tool(
                    "godot_call_method",
                    {
                        "node_path": "/root/Main3D/Player",
                        "method": "teleport_to",
                        "args": [[2.0, 3.0, 4.0]],
                    },
                )
            )
        )
        assert blocked["status"] == "paused_by_user"
        assert blocked["paused"] is True
        pause_gate.resume()

        # Coercion from [x, y, z] list via get_method_list().
        call_res = json.loads(
            _tool_text(
                await mcp.call_tool(
                    "godot_call_method",
                    {
                        "node_path": "/root/Main3D/Player",
                        "method": "teleport_to",
                        "args": [[2.0, 3.0, -1.5]],
                    },
                )
            )
        )
        assert "result" in call_res
        inspected = await manager_optin.rpc(
            "telemetry.inspect_node",
            {"node_path": "/root/Main3D/Player", "properties": ["global_position"]},
            timeout=5.0,
        )
        pos = inspected["properties"]["global_position"]
        assert abs(pos["x"] - 2.0) < 0.05
        assert abs(pos["z"] - (-1.5)) < 0.05

        # Also test explicit {"x", "y", "z"} dict coercion and return-value serialization.
        await manager_optin.rpc(
            "debug.call_method",
            {
                "node_path": "/root/Main3D/Player",
                "method": "teleport_to",
                "args": [{"x": -3.0, "y": 4.0, "z": 1.0}],
            },
            timeout=5.0,
        )
        tel_ret = await manager_optin.rpc(
            "debug.call_method",
            {
                "node_path": "/root/Main3D/Player",
                "method": "get_agent_telemetry",
                "args": [],
            },
            timeout=5.0,
        )
        assert abs(tel_ret["result"]["position"]["x"] - (-3.0)) < 0.05
        assert abs(tel_ret["result"]["position"]["z"] - 1.0) < 0.05

        # Missing method returns structured error.
        with pytest.raises(GodotRpcError) as missing_exc:
            await manager_optin.rpc(
                "debug.call_method",
                {"node_path": "/root/Main3D/Player", "method": "no_such_method", "args": []},
                timeout=5.0,
            )
        assert missing_exc.value.code == -32051
    finally:
        await server_optin.stop()
        await manager_optin.stop()
        assert _wait_for_pid_exit(pid_optin, timeout=5.0)
