from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from godot_livemcp.config import ServerConfig
from godot_livemcp.frame_buffer import FrameRingBuffer
from godot_livemcp.godot_client import GodotRpcError, GodotSessionManager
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


def _create_watchpoints_project(repo_root: Path, tmp_path: Path, name: str) -> Path:
    proj = tmp_path / name
    shutil.copytree(repo_root / "addons" / "godot_livemcp", proj / "addons" / "godot_livemcp")

    (proj / "main.gd").write_text(
        """extends Node3D

signal milestone(level: int)
signal ping_sig()

var counter: int = 0
var spawned_node: Node3D = null
var walker: CharacterBody3D = null
var connection_count: int = 0


func _ready() -> void:
\tif not InputMap.has_action("step_events"):
\t\tInputMap.add_action("step_events")
\tif not InputMap.has_action("walk_off"):
\t\tInputMap.add_action("walk_off")

\tvar floor_body: StaticBody3D = StaticBody3D.new()
\tfloor_body.name = "Floor"
\tvar fcs: CollisionShape3D = CollisionShape3D.new()
\tvar fbs: BoxShape3D = BoxShape3D.new()
\tfbs.size = Vector3(2.0, 1.0, 4.0)
\tfcs.shape = fbs
\tfloor_body.add_child(fcs)
\tfloor_body.position = Vector3(0.0, -0.5, 0.0)
\tadd_child(floor_body)

\twalker = CharacterBody3D.new()
\twalker.name = "Walker"
\twalker.position = Vector3(0.0, 0.55, 0.0)
\tvar wcs: CollisionShape3D = CollisionShape3D.new()
\tvar wbs: BoxShape3D = BoxShape3D.new()
\twbs.size = Vector3(0.6, 1.0, 0.6)
\twcs.shape = wbs
\twalker.add_child(wcs)
\tvar wmesh: MeshInstance3D = MeshInstance3D.new()
\tvar wbm: BoxMesh = BoxMesh.new()
\twbm.size = Vector3(0.6, 1.0, 0.6)
\twmesh.mesh = wbm
\tvar wmat: StandardMaterial3D = StandardMaterial3D.new()
\twmat.shading_mode = BaseMaterial3D.SHADING_MODE_UNSHADED
\twmat.albedo_color = Color(0.15, 0.85, 0.3)
\twmesh.material_override = wmat
\twalker.add_child(wmesh)
\tadd_child(walker)

\tvar cam: Camera3D = Camera3D.new()
\tcam.name = "Cam"
\tcam.position = Vector3(0.0, 2.0, 6.0)
\tcam.look_at_from_position(Vector3(0.0, 2.0, 6.0), Vector3(0.0, 0.5, 0.0), Vector3.UP)
\tcam.current = true
\tadd_child(cam)


func _physics_process(_delta: float) -> void:
\tconnection_count = get_signal_connection_list("ping_sig").size()
\tif Input.is_action_pressed("step_events"):
\t\tcounter += 1
\t\tif counter == 12:
\t\t\tmilestone.emit(42)
\t\tif counter == 15 and spawned_node == null:
\t\t\tspawned_node = Node3D.new()
\t\t\tspawned_node.name = "SpawnedEnemy"
\t\t\tspawned_node.add_to_group("enemies")
\t\t\tadd_child(spawned_node)
\t\tif counter == 20 and spawned_node != null and is_instance_valid(spawned_node):
\t\t\tremove_child(spawned_node)
\t\t\tspawned_node.queue_free()
\t\t\tspawned_node = null
\t\tif counter == 25:
\t\t\tpush_error("WATCHPOINT_BOOM_EVENT")
\t\tif counter % 3 == 0:
\t\t\tping_sig.emit()

\tif walker != null:
\t\tvar vx: float = 12.0 if Input.is_action_pressed("walk_off") else 0.0
\t\twalker.velocity = Vector3(vx, -5.0, 0.0)
\t\twalker.move_and_slide()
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
config/name="WatchpointsProbe"
run/main_scene="res://main.tscn"
config/features=PackedStringArray("4.4", "GL Compatibility")

[autoload]
GodotLiveMCP="*res://addons/godot_livemcp/runtime/bridge_entry.gd"

[display]
window/size/viewport_width=320
window/size/viewport_height=180
""",
        encoding="utf-8",
    )
    return proj


@pytest.mark.asyncio
async def test_watchpoint_validation_rejects_eval_and_internal_nodes(
    repo_root: Path,
    godot_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(monkeypatch, tmp_path, "wp_val")
    proj = _create_watchpoints_project(repo_root, tmp_path, "wp_val_proj")

    fb = FrameRingBuffer()
    mgr = GodotSessionManager(ServerConfig(), fb)
    try:
        await mgr.launch(
            project_path=str(proj),
            scene="res://main.tscn",
            godot_path=str(godot_bin),
            headless=True,
        )

        # 1. Eval / expression / unknown watchpoint types must be rejected with INVALID_WATCHPOINT (-32043).
        for bad_wp in (
            {"type": "eval", "code": "1 + 1"},
            {"type": "expression", "expression": "counter > 5"},
            {"type": "property_changed", "node_path": "/root/Main", "property": "counter", "eval": "true"},
            {"type": "property_threshold", "node_path": "/root/Main", "property": "counter", "op": "exec", "value": 1},
        ):
            with pytest.raises(GodotRpcError) as exc_info:
                await mgr.rpc(
                    "input.run_sequence",
                    {
                        "steps": [{"type": "wait", "duration_ticks": 5}],
                        "stop_on": bad_wp,
                    },
                    timeout=5.0,
                )
            assert exc_info.value.code == -32043, f"Expected -32043 for {bad_wp}, got {exc_info.value}"

        # 2. Internal GodotLiveMCP node paths must be rejected with PERMISSION_DENIED (-32030).
        with pytest.raises(GodotRpcError) as perm_exc:
            await mgr.rpc(
                "input.run_sequence",
                {
                    "steps": [{"type": "wait", "duration_ticks": 5}],
                    "stop_on": {
                        "type": "property_changed",
                        "node_path": "/root/GodotLiveMCP/AgentBridge",
                        "property": "_active",
                    },
                },
                timeout=5.0,
            )
        assert perm_exc.value.code == -32030
    finally:
        await mgr.stop()


@pytest.mark.asyncio
async def test_watchpoints_all_six_types_and_exact_pause(
    repo_root: Path,
    godot_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(monkeypatch, tmp_path, "wp_all")
    proj = _create_watchpoints_project(repo_root, tmp_path, "wp_all_proj")

    fb = FrameRingBuffer()
    pg = PauseGate()
    mgr = GodotSessionManager(ServerConfig(), fb)
    web = ViewerWebServer(ServerConfig(viewer_port=0), mgr, fb, pg)
    await web.start()
    mcp = create_mcp_server(mgr, web, fb, pg)

    async def _run_wp(steps: list[dict[str, Any]], stop_on: Any, *, auto_resume: bool = True) -> dict[str, Any]:
        raw = await mcp.call_tool(
            "godot_run_sequence",
            {
                "steps": steps,
                "auto_resume": auto_resume,
                "stop_on": stop_on,
                "track_nodes": {"/root/Main": ["counter"]},
            },
        )
        return json.loads(_tool_blocks(raw)[-1].text)

    try:
        await mgr.launch(
            project_path=str(proj),
            scene="res://main.tscn",
            godot_path=str(godot_bin),
            headless=True,
        )
        hold_step = [
            {"at_tick": 0, "type": "action", "action": "step_events", "mode": "press"},
            {"at_tick": 120, "type": "wait"},
        ]

        # 1. property_changed (triggers immediately when counter goes 0 -> 1, pauses on exact tick!).
        r_chg = await _run_wp(
            hold_step,
            {"type": "property_changed", "node_path": "/root/Main", "property": "counter", "pause_on_trigger": True},
        )
        assert r_chg["triggered"] is True
        assert r_chg["sim_paused"] is True
        assert r_chg["active_actions"] == []
        tw = r_chg["triggered_watchpoint"]
        assert tw["type"] == "property_changed"
        assert tw["old_value"] == 0 and tw["new_value"] == 1
        assert r_chg["ended_sim_tick"] == tw["sim_tick"]
        # Verify simulation actually stayed frozen!
        await asyncio.sleep(0.1)
        p_check = await mgr.rpc("ping", {}, timeout=5.0)
        assert p_check["sim_tick"] == tw["sim_tick"]

        # 2. property_threshold (counter >= 10, exact tick counter == 10).
        r_thr = await _run_wp(
            hold_step,
            {"type": "property_threshold", "node_path": "/root/Main", "property": "counter", "op": ">=", "value": 10},
        )
        assert r_thr["triggered"] is True
        assert r_thr["sim_paused"] is True
        assert r_thr["triggered_watchpoint"]["type"] == "property_threshold"
        assert r_thr["triggered_watchpoint"]["value"] == 10
        assert r_thr["ended_sim_tick"] == r_thr["triggered_watchpoint"]["sim_tick"]

        # 3. signal_emitted (milestone emitted at counter == 12 with arg [42]).
        r_sig = await _run_wp(
            hold_step,
            {"type": "signal_emitted", "node_path": "/root/Main", "signal_name": "milestone", "args_match": [42]},
        )
        assert r_sig["triggered"] is True
        assert r_sig["triggered_watchpoint"]["type"] == "signal_emitted"
        assert r_sig["triggered_watchpoint"]["signal_name"] == "milestone"
        assert r_sig["trigger_telemetry"]["tracked_nodes"]["/root/Main"]["counter"] == 12

        # 4. node_added (SpawnedEnemy in group "enemies" added at counter == 15).
        r_add = await _run_wp(
            hold_step,
            {"type": "node_added", "group": "enemies", "name_pattern": "Spawned*"},
        )
        assert r_add["triggered"] is True
        assert r_add["triggered_watchpoint"]["type"] == "node_added"
        assert r_add["triggered_watchpoint"]["node_name"] == "SpawnedEnemy"
        assert r_add["trigger_telemetry"]["tracked_nodes"]["/root/Main"]["counter"] == 15

        # 5. node_removed (SpawnedEnemy removed at counter == 20).
        r_rem = await _run_wp(
            hold_step,
            {"type": "node_removed", "name_pattern": "SpawnedEnemy"},
        )
        assert r_rem["triggered"] is True
        assert r_rem["triggered_watchpoint"]["type"] == "node_removed"
        assert r_rem["triggered_watchpoint"]["node_name"] == "SpawnedEnemy"
        assert r_rem["trigger_telemetry"]["tracked_nodes"]["/root/Main"]["counter"] == 20

        # 6. log_event (push_error("WATCHPOINT_BOOM_EVENT") at counter == 25).
        r_log = await _run_wp(
            hold_step,
            {"type": "log_event", "level": "error", "contains": "WATCHPOINT_BOOM"},
        )
        assert r_log["triggered"] is True
        assert r_log["triggered_watchpoint"]["type"] == "log_event"
        assert "WATCHPOINT_BOOM" in r_log["triggered_watchpoint"]["message"]
        assert any("WATCHPOINT_BOOM" in e["message"] for e in r_log.get("trigger_logs", []))

        # 7. physics_state (Walker walks off floor -> left_floor!).
        await mcp.call_tool("godot_time_control", {"command": "resume"})
        await asyncio.sleep(0.15)  # let Walker settle onto floor first
        r_phys = await _run_wp(
            [
                {"at_tick": 0, "type": "action", "action": "walk_off", "mode": "press"},
                {"at_tick": 120, "type": "wait"},
            ],
            {"type": "physics_state", "node_path": "/root/Main/Walker", "condition": "left_floor"},
        )
        assert r_phys["triggered"] is True
        assert r_phys["sim_paused"] is True
        assert r_phys["triggered_watchpoint"]["type"] == "physics_state"
        assert r_phys["triggered_watchpoint"]["condition"] == "left_floor"
    finally:
        await mgr.stop()
        await web.stop()


@pytest.mark.asyncio
async def test_watchpoint_pre_post_frames_and_zero_signal_leaks(
    repo_root: Path,
    godot_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(monkeypatch, tmp_path, "wp_frames")
    proj = _create_watchpoints_project(repo_root, tmp_path, "wp_frames_proj")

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
            headless=False,
        )

        # 1. Pre-trigger + trigger + post-trigger frames on watchpoint hit.
        res_raw = await mcp.call_tool(
            "godot_run_sequence",
            {
                "steps": [
                    {"at_tick": 0, "type": "action", "action": "step_events", "mode": "press"},
                    {"at_tick": 60, "type": "wait"},
                ],
                "stop_on": {
                    "type": "property_threshold",
                    "node_path": "/root/Main",
                    "property": "counter",
                    "op": ">=",
                    "value": 10,
                    "pause_on_trigger": True,
                    "pre_trigger_frames": 2,
                    "post_trigger_ticks": 2,
                },
            },
        )
        blocks = _tool_blocks(res_raw)
        assert len(blocks) == 2
        assert blocks[0].type == "image"
        summary = json.loads(blocks[1].text)
        assert summary["triggered"] is True
        assert summary["sim_paused"] is True
        assert summary["frame_count"] >= 2
        labels = [f["label"] for f in summary["frames"]]
        assert any("trigger" in lbl for lbl in labels), f"Expected trigger frame label in {labels}"

        # 2. 50 repeated signal_emitted runs (mix of triggered and untriggered) must leave 0 leaked connections!
        for i in range(50):
            if i % 2 == 0:
                # Triggers quickly on ping_sig (every 3 ticks)
                steps = [
                    {"at_tick": 0, "type": "action", "action": "step_events", "mode": "press"},
                    {"at_tick": 15, "type": "wait"},
                ]
            else:
                # Completes without triggering (no step_events pressed -> no ping_sig)
                steps = [{"type": "wait", "duration_ticks": 1}]
            await mgr.rpc(
                "input.run_sequence",
                {
                    "steps": steps,
                    "auto_resume": True,
                    "stop_on": {
                        "type": "signal_emitted",
                        "node_path": "/root/Main",
                        "signal_name": "ping_sig",
                        "pause_on_trigger": False,
                        "capture_on_trigger": False,
                    },
                },
                timeout=10.0,
            )

        await asyncio.sleep(0.05)
        insp = await mgr.rpc(
            "telemetry.inspect_node",
            {"node_path": "/root/Main", "properties": ["connection_count"]},
            timeout=5.0,
        )
        assert insp["properties"]["connection_count"] == 0, (
            f"Signal connection leak detected after 50 watchpoint runs: {insp['properties']['connection_count']}"
        )
    finally:
        await mgr.stop()
        await web.stop()
