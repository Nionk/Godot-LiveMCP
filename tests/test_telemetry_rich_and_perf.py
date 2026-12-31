from __future__ import annotations

import asyncio
import json
import shutil
import statistics
from pathlib import Path
from typing import Any

import pytest

from godot_livemcp.config import ServerConfig
from godot_livemcp.frame_buffer import FrameRingBuffer
from godot_livemcp.godot_client import GodotSessionManager
from godot_livemcp.mcp_server import create_mcp_server
from godot_livemcp.pause_gate import PauseGate
from godot_livemcp.web_server import ViewerWebServer


def _isolate_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, subdir: str) -> None:
    sdir = tmp_path / subdir
    sdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("LOCALAPPDATA", str(sdir))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(sdir))
    monkeypatch.setenv("HOME", str(sdir))
    monkeypatch.delenv("GODOT_LIVEMCP_DISABLE", raising=False)


def _tool_blocks(result: Any) -> list[Any]:
    if hasattr(result, "content"):
        return list(result.content)
    if isinstance(result, tuple):
        return list(result[0])
    return list(result)


def _create_rich_telemetry_project(repo_root: Path, tmp_path: Path, name: str) -> Path:
    proj = tmp_path / name
    shutil.copytree(repo_root / "addons" / "godot_livemcp", proj / "addons" / "godot_livemcp")

    (proj / "main.gd").write_text(
        """extends Node3D

var ball: RigidBody3D
var mover: CharacterBody3D
var zone: Area3D
var anim: AnimationPlayer
var custom_calls: int = 0


func _ready() -> void:
\tadd_to_group("agent_telemetry")

\tvar floor_body: StaticBody3D = StaticBody3D.new()
\tfloor_body.name = "Floor"
\tvar floor_cs: CollisionShape3D = CollisionShape3D.new()
\tvar floor_shape: BoxShape3D = BoxShape3D.new()
\tfloor_shape.size = Vector3(20.0, 1.0, 20.0)
\tfloor_cs.shape = floor_shape
\tfloor_body.add_child(floor_cs)
\tfloor_body.position = Vector3(0.0, -0.5, 0.0)
\tadd_child(floor_body)

\tball = RigidBody3D.new()
\tball.name = "Ball"
\tball.position = Vector3(3.0, 4.0, 0.0)
\tball.angular_velocity = Vector3(0.0, 2.5, 0.0)
\tvar ball_cs: CollisionShape3D = CollisionShape3D.new()
\tvar sphere: SphereShape3D = SphereShape3D.new()
\tsphere.radius = 0.5
\tball_cs.shape = sphere
\tball.add_child(ball_cs)
\tadd_child(ball)

\tmover = CharacterBody3D.new()
\tmover.name = "Mover"
\tmover.position = Vector3(0.0, 0.55, 0.0)
\tvar mover_cs: CollisionShape3D = CollisionShape3D.new()
\tvar mover_shape: BoxShape3D = BoxShape3D.new()
\tmover_shape.size = Vector3(1.0, 1.0, 1.0)
\tmover_cs.shape = mover_shape
\tmover.add_child(mover_cs)
\tadd_child(mover)

\tzone = Area3D.new()
\tzone.name = "Zone"
\tzone.position = Vector3(0.0, 0.55, 0.0)
\tvar zone_cs: CollisionShape3D = CollisionShape3D.new()
\tvar zone_shape: BoxShape3D = BoxShape3D.new()
\tzone_shape.size = Vector3(2.0, 2.0, 2.0)
\tzone_cs.shape = zone_shape
\tzone.add_child(zone_cs)
\tadd_child(zone)

\tanim = AnimationPlayer.new()
\tanim.name = "Anim"
\tadd_child(anim)
\tvar lib: AnimationLibrary = AnimationLibrary.new()
\tvar clip: Animation = Animation.new()
\tclip.length = 2.0
\tclip.loop_mode = Animation.LOOP_LINEAR
\tlib.add_animation(&"idle", clip)
\tanim.add_animation_library(&"", lib)
\tanim.play("idle")


func _physics_process(_delta: float) -> void:
\tif mover != null:
\t\tmover.velocity = Vector3(0.0, -5.0, 0.0)
\t\tmover.move_and_slide()


func get_agent_telemetry() -> Dictionary:
\tcustom_calls += 1
\treturn {"custom_calls": custom_calls}
""",
        encoding="utf-8",
    )
    (proj / "main.tscn").write_text(
        """[gd_scene load_steps=2 format=3]

[ext_resource type="Script" path="res://main.gd" id="1"]

[node name="Main" type="Node3D"]
script = ExtResource("1")
""",
        encoding="utf-8",
    )
    (proj / "project.godot").write_text(
        """config_version=5

[application]
config/name="RichTelemetryProbe"
run/main_scene="res://main.tscn"
config/features=PackedStringArray("4.4", "GL Compatibility")

[autoload]
GodotLiveMCP="*res://addons/godot_livemcp/runtime/bridge_entry.gd"
""",
        encoding="utf-8",
    )
    return proj


def _create_perf_telemetry_project(repo_root: Path, tmp_path: Path, name: str) -> Path:
    proj = tmp_path / name
    shutil.copytree(repo_root / "addons" / "godot_livemcp", proj / "addons" / "godot_livemcp")

    (proj / "tracked_item.gd").write_text(
        """extends Node3D

var score: int = 0
var label: String = "static_label"
var is_moving: bool = false


func _physics_process(delta: float) -> void:
\tif is_moving:
\t\tposition.x += 1.0 * delta
\t\tscore += 1
""",
        encoding="utf-8",
    )
    (proj / "main.gd").write_text(
        """extends Node3D

const ITEM_SCRIPT := preload("res://tracked_item.gd")
var custom_provider_hits: int = 0


func _ready() -> void:
\tadd_to_group("agent_telemetry")
\tfor i: int in range(10):
\t\tvar item: Node3D = Node3D.new()
\t\titem.set_script(ITEM_SCRIPT)
\t\titem.name = "Item%d" % i
\t\titem.position = Vector3(float(i), 0.0, 0.0)
\t\titem.set("label", "item_%d" % i)
\t\titem.set("is_moving", i < 2)
\t\tadd_child(item)


func get_agent_telemetry() -> Dictionary:
\tcustom_provider_hits += 1
\treturn {"hits": custom_provider_hits, "blob": "custom_payload_data"}
""",
        encoding="utf-8",
    )
    (proj / "main.tscn").write_text(
        """[gd_scene load_steps=2 format=3]

[ext_resource type="Script" path="res://main.gd" id="1"]

[node name="Main" type="Node3D"]
script = ExtResource("1")
""",
        encoding="utf-8",
    )
    (proj / "project.godot").write_text(
        """config_version=5

[application]
config/name="PerfTelemetryProbe"
run/main_scene="res://main.tscn"
config/features=PackedStringArray("4.4", "GL Compatibility")

[autoload]
GodotLiveMCP="*res://addons/godot_livemcp/runtime/bridge_entry.gd"
""",
        encoding="utf-8",
    )
    return proj


def _create_log_flood_project(repo_root: Path, tmp_path: Path, name: str) -> Path:
    proj = tmp_path / name
    shutil.copytree(repo_root / "addons" / "godot_livemcp", proj / "addons" / "godot_livemcp")

    (proj / "main.gd").write_text(
        """extends Node

func _ready() -> void:
\tfor i: int in range(650):
\t\tprint("RING_LOG_%04d" % i)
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
    (proj / "project.godot").write_text(
        """config_version=5

[application]
config/name="LogFloodProbe"
run/main_scene="res://main.tscn"
config/features=PackedStringArray("4.4", "GL Compatibility")

[autoload]
GodotLiveMCP="*res://addons/godot_livemcp/runtime/bridge_entry.gd"
""",
        encoding="utf-8",
    )
    return proj


@pytest.mark.asyncio
async def test_rich_track_nodes_extractors_and_missing_diagnostics(
    repo_root: Path,
    godot_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(monkeypatch, tmp_path, "rich_tel")
    proj = _create_rich_telemetry_project(repo_root, tmp_path, "rich_tel_proj")

    fb = FrameRingBuffer()
    pg = PauseGate()
    mgr = GodotSessionManager(ServerConfig(), fb)
    web = ViewerWebServer(ServerConfig(viewer_port=0), mgr, fb, pg)
    await web.start()
    mcp = create_mcp_server(mgr, web, fb, pg)

    try:
        await mgr.launch(
            project_path=str(proj),
            scene="res://main.tscn",
            godot_path=str(godot_bin),
            headless=True,
        )
        # Let physics settle for a few ticks so RigidBody falls, CharacterBody lands, Area overlaps.
        await asyncio.sleep(0.25)

        # 1. godot_telemetry supports track_nodes directly with rich default extractors.
        tel_raw = await mcp.call_tool(
            "godot_telemetry",
            {
                "include_performance": False,
                "include_custom": True,
                "track_nodes": [
                    "/root/Main/Ball",
                    "/root/Main/Mover",
                    "/root/Main/Zone",
                    "/root/Main/Anim",
                    "/root/Main/DoesNotExist",
                ],
            },
        )
        tel = json.loads(_tool_blocks(tel_raw)[0].text)
        tracked = tel["tracked_nodes"]

        ball = tracked["/root/Main/Ball"]
        assert "linear_velocity" in ball
        assert "angular_velocity" in ball
        assert "sleeping" in ball
        assert "freeze" in ball
        assert ball["linear_velocity"]["y"] < -0.1
        assert abs(ball["angular_velocity"]["y"]) > 0.5

        mover = tracked["/root/Main/Mover"]
        assert mover["on_floor"] is True
        assert "on_wall" in mover
        assert "on_ceiling" in mover
        assert "floor_normal" in mover
        assert "slide_collision_count" in mover
        assert "real_velocity" in mover

        zone = tracked["/root/Main/Zone"]
        assert zone["monitoring"] is True
        assert zone["monitorable"] is True
        assert isinstance(zone["overlapping_bodies_count"], int)
        assert zone["overlapping_bodies_count"] >= 1
        assert "overlapping_areas_count" in zone

        anim = tracked["/root/Main/Anim"]
        assert anim["current_animation"] == "idle"
        assert anim["is_playing"] is True
        assert anim["current_animation_length"] == pytest.approx(2.0, abs=0.05)
        assert anim["current_animation_position"] >= 0.0
        assert "speed_scale" in anim

        assert tracked["/root/Main/DoesNotExist"]["__missing"] is True
        assert "/root/Main/DoesNotExist" in tel.get("missing_nodes", [])

        # 2. Missing properties are reported explicitly (no silent drops) in inspect_node and track_nodes.
        insp_raw = await mcp.call_tool(
            "godot_inspect_node",
            {
                "node_path": "/root/Main/Ball",
                "properties": ["linear_velocity", "does_not_exist", "bad[0].path"],
            },
        )
        insp = json.loads(_tool_blocks(insp_raw)[0].text)
        assert "linear_velocity" in insp["properties"]
        assert "does_not_exist" not in insp["properties"]
        assert insp.get("missing_properties") == ["does_not_exist", "bad[0].path"]

        tel_missing_raw = await mcp.call_tool(
            "godot_telemetry",
            {
                "include_performance": False,
                "include_custom": False,
                "track_nodes": {
                    "/root/Main/Ball": ["linear_velocity.y", "no_such_prop"],
                },
            },
        )
        tel_missing = json.loads(_tool_blocks(tel_missing_raw)[0].text)
        assert "no_such_prop" in tel_missing["tracked_nodes"]["/root/Main/Ball"].get("missing_properties", [])
        assert "no_such_prop" in tel_missing.get("missing_properties", {}).get("/root/Main/Ball", [])

        # 3. Safe read-only getter allowlist works in path expressions; non-allowlisted methods are rejected.
        getters_raw = await mcp.call_tool(
            "godot_inspect_node",
            {
                "node_path": "/root/Main/Mover",
                "properties": ["is_on_floor", "get_slide_collision_count", "queue_free"],
            },
        )
        getters = json.loads(_tool_blocks(getters_raw)[0].text)
        assert getters["properties"]["is_on_floor"] is True
        assert isinstance(getters["properties"]["get_slide_collision_count"], int)
        assert "queue_free" not in getters["properties"]
        assert "queue_free" in getters.get("missing_properties", [])

        zone_getters_raw = await mcp.call_tool(
            "godot_inspect_node",
            {
                "node_path": "/root/Main/Zone",
                "properties": ["get_overlapping_bodies"],
            },
        )
        zone_getters = json.loads(_tool_blocks(zone_getters_raw)[0].text)
        overlap_paths = zone_getters["properties"]["get_overlapping_bodies"]
        assert isinstance(overlap_paths, list)
        assert any("/root/Main/Mover" in str(p) for p in overlap_paths)
    finally:
        await mgr.stop()
        await web.stop()


@pytest.mark.asyncio
async def test_per_tick_telemetry_performance_and_delta_mode(
    repo_root: Path,
    godot_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(monkeypatch, tmp_path, "perf_tel")
    proj = _create_perf_telemetry_project(repo_root, tmp_path, "perf_tel_proj")

    fb = FrameRingBuffer()
    pg = PauseGate()
    mgr = GodotSessionManager(ServerConfig(), fb)
    web = ViewerWebServer(ServerConfig(viewer_port=0), mgr, fb, pg)
    await web.start()
    mcp = create_mcp_server(mgr, web, fb, pg)

    try:
        await mgr.launch(
            project_path=str(proj),
            scene="res://main.tscn",
            godot_path=str(godot_bin),
            headless=True,
        )
        track_map = {
            f"/root/Main/Item{i}": ["global_position", "rotation_degrees", "score", "label"]
            for i in range(10)
        }

        # Run 60 ticks in FULL mode with include_performance=True, include_custom=False.
        full_raw = await mcp.call_tool(
            "godot_run_sequence",
            {
                "steps": [{"type": "wait", "duration_ticks": 60}],
                "record_telemetry": "per_tick",
                "telemetry_interval_ticks": 1,
                "include_performance": True,
                "include_custom": False,
                "telemetry_diff_mode": "full",
                "track_nodes": track_map,
            },
        )
        full_text = _tool_blocks(full_raw)[-1].text
        full_payload = json.loads(full_text)
        full_samples = full_payload["telemetry_samples"]
        assert len(full_samples) >= 50

        # include_custom=False must skip custom_providers.
        assert not full_samples[0].get("custom_providers")

        # TIME_PHYSICS_PROCESS median must be < 1.0 ms and mean < 2.0 ms (down from 2.85-5.00 ms baseline).
        phys_ms = [
            float(s["performance"]["TIME_PHYSICS_PROCESS"]) * 1000.0
            for s in full_samples[5:]
            if isinstance(s.get("performance"), dict) and s["performance"].get("TIME_PHYSICS_PROCESS") is not None
        ]
        assert phys_ms, "Expected TIME_PHYSICS_PROCESS samples"
        med_phys_ms = statistics.median(phys_ms)
        avg_phys_ms = statistics.mean(phys_ms)
        assert med_phys_ms < 1.0, f"per_tick TIME_PHYSICS_PROCESS median too high: {med_phys_ms:.3f} ms"
        assert avg_phys_ms < 2.0, f"per_tick TIME_PHYSICS_PROCESS mean too high: {avg_phys_ms:.3f} ms"

        # Run 60 ticks in DELTA mode with same 10 nodes (8 static, 2 moving).
        delta_raw = await mcp.call_tool(
            "godot_run_sequence",
            {
                "steps": [{"type": "wait", "duration_ticks": 60}],
                "record_telemetry": "per_tick",
                "telemetry_interval_ticks": 1,
                "include_performance": False,
                "include_custom": False,
                "telemetry_diff_mode": "delta",
                "track_nodes": track_map,
            },
        )
        delta_text = _tool_blocks(delta_raw)[-1].text
        delta_payload = json.loads(delta_text)
        delta_samples = delta_payload["telemetry_samples"]
        assert len(delta_samples) >= 50
        assert delta_payload.get("telemetry_diff_mode") == "delta"

        # Sample 0 is full baseline with all 10 tracked nodes.
        assert len(delta_samples[0]["tracked_nodes"]) == 10
        # Subsequent samples only include changed nodes (Item0 and Item1), omitting static Item2..Item9.
        later_tracked = delta_samples[10]["tracked_nodes"]
        assert "/root/Main/Item0" in later_tracked
        assert "/root/Main/Item1" in later_tracked
        assert "/root/Main/Item5" not in later_tracked
        assert "label" not in later_tracked["/root/Main/Item0"]
        assert "score" in later_tracked["/root/Main/Item0"]

        # Compare serialized size of telemetry_samples: delta must be >= 60% smaller than full (without perf).
        full_no_perf_samples = [{k: v for k, v in s.items() if k != "performance"} for s in full_samples]
        full_size = len(json.dumps(full_no_perf_samples))
        delta_size = len(json.dumps(delta_samples))
        reduction = 1.0 - (delta_size / float(full_size))
        assert reduction >= 0.60, f"Expected >= 60% delta size reduction, got {reduction * 100:.1f}% ({delta_size} vs {full_size})"
    finally:
        await mgr.stop()
        await web.stop()


@pytest.mark.asyncio
async def test_log_capture_ring_buffer_ordering_and_overflow(
    repo_root: Path,
    godot_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(monkeypatch, tmp_path, "ring_log")
    proj = _create_log_flood_project(repo_root, tmp_path, "ring_log_proj")

    fb = FrameRingBuffer()
    pg = PauseGate()
    mgr = GodotSessionManager(ServerConfig(), fb)
    web = ViewerWebServer(ServerConfig(viewer_port=0), mgr, fb, pg)
    await web.start()

    try:
        await mgr.launch(
            project_path=str(proj),
            scene="res://main.tscn",
            godot_path=str(godot_bin),
            headless=True,
        )
        await asyncio.sleep(0.15)
        logs = await mgr.rpc("logs.get", {"since_id": 0, "level": "all", "limit": 500}, timeout=5.0)
        assert logs["engine_logger"] is True
        entries = logs["entries"]
        ring_msgs = [e["message"] for e in entries if "RING_LOG_" in e["message"]]
        assert len(ring_msgs) >= 400
        assert "RING_LOG_0649" in ring_msgs[-1]
        # Verify strictly ascending IDs in ring buffer output.
        ids = [int(e["id"]) for e in entries]
        assert ids == sorted(ids)
        assert len(set(ids)) == len(ids)
    finally:
        await mgr.stop()
        await web.stop()
