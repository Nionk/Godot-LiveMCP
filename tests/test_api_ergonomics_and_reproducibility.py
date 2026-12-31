from __future__ import annotations

import asyncio
import io
import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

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


def _create_ergonomics_project(repo_root: Path, tmp_path: Path, name: str) -> Path:
    proj = tmp_path / name
    shutil.copytree(repo_root / "addons" / "godot_livemcp", proj / "addons" / "godot_livemcp")

    (proj / "player.gd").write_text(
        """extends CharacterBody3D

var custom_hp: int = 100
var custom_tag: String = "hero"
var last_strength: float = 0.0


func _physics_process(_delta: float) -> void:
\tlast_strength = Input.get_action_strength("move_right")
""",
        encoding="utf-8",
    )

    (proj / "main.gd").write_text(
        """extends Node3D

const PLAYER_SCRIPT := preload("res://player.gd")


func _ready() -> void:
\tif not InputMap.has_action("move_right"):
\t\tInputMap.add_action("move_right")

\tvar floor_body: StaticBody3D = StaticBody3D.new()
\tfloor_body.name = "Floor"
\tvar floor_cs: CollisionShape3D = CollisionShape3D.new()
\tvar floor_box: BoxShape3D = BoxShape3D.new()
\tfloor_box.size = Vector3(20.0, 1.0, 20.0)
\tfloor_cs.shape = floor_box
\tfloor_body.add_child(floor_cs)
\tfloor_body.position = Vector3(0.0, -0.5, 0.0)
\tadd_child(floor_body)

\tfor i: int in range(3):
\t\tvar box_b: StaticBody3D = StaticBody3D.new()
\t\tbox_b.name = "Pillar%d" % i
\t\tbox_b.position = Vector3(0.0, 0.5, float(i) * 0.2)
\t\tvar cs: CollisionShape3D = CollisionShape3D.new()
\t\tvar bs: BoxShape3D = BoxShape3D.new()
\t\tbs.size = Vector3(0.5, 0.5, 0.5)
\t\tcs.shape = bs
\t\tbox_b.add_child(cs)
\t\tadd_child(box_b)

\tvar player: CharacterBody3D = CharacterBody3D.new()
\tplayer.set_script(PLAYER_SCRIPT)
\tplayer.name = "Player"
\tplayer.position = Vector3(0.0, 1.0, 0.0)
\tvar mesh_inst: MeshInstance3D = MeshInstance3D.new()
\tmesh_inst.name = "Mesh"
\tvar bm: BoxMesh = BoxMesh.new()
\tbm.size = Vector3(1.0, 1.8, 1.0)
\tmesh_inst.mesh = bm
\tvar mat: StandardMaterial3D = StandardMaterial3D.new()
\tmat.shading_mode = BaseMaterial3D.SHADING_MODE_UNSHADED
\tmat.albedo_color = Color(0.1, 0.85, 0.2)
\tmesh_inst.material_override = mat
\tplayer.add_child(mesh_inst)
\tadd_child(player)

\tvar cam: Camera3D = Camera3D.new()
\tcam.name = "Camera3D"
\tcam.position = Vector3(0.0, 2.0, 6.0)
\tcam.look_at_from_position(Vector3(0.0, 2.0, 6.0), Vector3(0.0, 1.0, 0.0), Vector3.UP)
\tcam.current = true
\tadd_child(cam)

\tprint("ERGONOMICS_READY_LOG")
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
config/name="ErgonomicsProbe"
run/main_scene="res://main.tscn"
config/features=PackedStringArray("4.4", "GL Compatibility")

[autoload]
GodotLiveMCP="*res://addons/godot_livemcp/runtime/bridge_entry.gd"

[display]
window/size/viewport_width=640
window/size/viewport_height=360
""",
        encoding="utf-8",
    )
    return proj


def _create_reproducible_project(repo_root: Path, tmp_path: Path, name: str) -> Path:
    proj = tmp_path / name
    shutil.copytree(repo_root / "addons" / "godot_livemcp", proj / "addons" / "godot_livemcp")

    (proj / "main.gd").write_text(
        """extends Node

var local_tick: int = 0
var x_pos: float = 0.0
var rng_sum: float = 0.0
var move_first_tick: int = -1
var jump_first_tick: int = -1
var move_active_ticks: int = 0
var _rng: RandomNumberGenerator = RandomNumberGenerator.new()


func _ready() -> void:
\tadd_to_group("agent_reproducible")
\tif not InputMap.has_action("move_right"):
\t\tInputMap.add_action("move_right")
\tif not InputMap.has_action("jump"):
\t\tInputMap.add_action("jump")
\t_rng.seed = 1


func set_agent_seed(seed_value: int) -> void:
\t_rng.seed = seed_value


func _physics_process(_delta: float) -> void:
\tlocal_tick += 1
\tif Input.is_action_pressed("move_right"):
\t\tif move_first_tick == -1:
\t\t\tmove_first_tick = local_tick
\t\tmove_active_ticks += 1
\t\tx_pos += 1.0
\tif Input.is_action_pressed("jump"):
\t\tif jump_first_tick == -1:
\t\t\tjump_first_tick = local_tick
\trng_sum += _rng.randf() + randf()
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
config/name="ReproProbe"
run/main_scene="res://main.tscn"
config/features=PackedStringArray("4.4", "GL Compatibility")

[autoload]
GodotLiveMCP="*res://addons/godot_livemcp/runtime/bridge_entry.gd"
""",
        encoding="utf-8",
    )
    return proj


@pytest.mark.asyncio
async def test_mcp_tool_count_and_schema_budget() -> None:
    fb = FrameRingBuffer()
    pg = PauseGate()
    mgr = GodotSessionManager(ServerConfig(), fb)
    web = ViewerWebServer(ServerConfig(viewer_port=0), mgr, fb, pg)
    mcp = create_mcp_server(mgr, web, fb, pg)

    tools = await mcp.list_tools()
    by_name = {t.name: t for t in tools}

    assert len(tools) <= 20, f"Expected <= 20 MCP tools, got {len(tools)}: {sorted(by_name)}"
    assert "godot_observe" in by_name

    seq_schema_bytes = len(json.dumps(by_name["godot_run_sequence"].input_schema, separators=(",", ":")))
    total_schema_bytes = sum(
        len(json.dumps(t.input_schema, separators=(",", ":"))) for t in tools
    )
    assert seq_schema_bytes < 4500, f"godot_run_sequence schema too large: {seq_schema_bytes} bytes"
    assert total_schema_bytes <= 16000, f"Total MCP schema too large: {total_schema_bytes} bytes"

    # Verify new Stage 4 parameters exist in schemas.
    assert "bootstrap" in by_name["godot_launch"].input_schema["properties"]
    assert "bootstrap" in by_name["godot_connect"].input_schema["properties"]
    assert "capture" in by_name["godot_set_view"].input_schema["properties"]
    assert "strength" in by_name["godot_input"].input_schema["properties"]
    assert "max_results" in by_name["godot_physics_query"].input_schema["properties"]
    assert "compact" in by_name["godot_scene_tree"].input_schema["properties"]
    assert "scope" in by_name["godot_inspect_node"].input_schema["properties"]
    assert "release_inputs_after" in by_name["godot_run_sequence"].input_schema["properties"]
    assert "save_trace_as" in by_name["godot_run_sequence"].input_schema["properties"]
    assert "compare_with_trace" in by_name["godot_run_sequence"].input_schema["properties"]
    reload_props = by_name["godot_reload_scene"].input_schema["properties"]
    assert "seed" in reload_props
    assert "reset_time_scale" in reload_props
    assert "wait_physics_ticks" in reload_props


@pytest.mark.asyncio
async def test_bootstrap_observe_set_view_capture_and_compact_apis(
    repo_root: Path,
    godot_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(monkeypatch, tmp_path, "ergo")
    proj = _create_ergonomics_project(repo_root, tmp_path, "ergo_proj")

    fb = FrameRingBuffer()
    pg = PauseGate()
    mgr = GodotSessionManager(ServerConfig(), fb)
    web = ViewerWebServer(ServerConfig(viewer_port=0), mgr, fb, pg)
    await web.start()
    mcp = create_mcp_server(mgr, web, fb, pg)

    try:
        # 1. godot_launch with bootstrap=True returns session + actions + compact scene_tree + clock in 1 call.
        launch_raw = await mcp.call_tool(
            "godot_launch",
            {
                "project_path": str(proj),
                "scene": "res://main.tscn",
                "godot_path": str(godot_bin),
                "headless": False,
                "bootstrap": True,
            },
        )
        launch_info = json.loads(_tool_blocks(launch_raw)[0].text)
        assert "bootstrap" in launch_info
        boot = launch_info["bootstrap"]
        assert "move_right" in boot["actions"]["game_actions"]
        assert boot["scene_tree"]["node_count"] >= 3
        assert isinstance(boot["sim_tick"], int)
        assert boot["sim_paused"] is False

        # 2. godot_set_view returns camera_pose, auto_frame_bounds, and optional immediate capture!
        sv_raw = await mcp.call_tool(
            "godot_set_view",
            {
                "view_source": "detached_3d",
                "camera_mode": "orbit_3d",
                "target_path": "/root/Main/Player",
                "preset": "front",
                "auto_frame": True,
                "width": 320,
                "height": 180,
                "capture": True,
            },
        )
        sv_blocks = _tool_blocks(sv_raw)
        assert len(sv_blocks) == 2
        assert sv_blocks[0].type == "image"
        sv_payload = json.loads(sv_blocks[1].text)
        assert sv_payload["ok"] is True
        assert "camera_pose" in sv_payload and "position" in sv_payload["camera_pose"]
        assert "auto_frame_bounds" in sv_payload and "center" in sv_payload["auto_frame_bounds"]
        assert sv_payload["auto_frame_bounds"]["distance"] > 0.0
        assert "frame" in sv_payload and sv_payload["frame"]["width"] == 320

        # 3. Single composite godot_observe captures frozen-tick frame + telemetry + track_nodes + logs + physics_queries.
        obs_raw = await mcp.call_tool(
            "godot_observe",
            {
                "include_frame": True,
                "capture_sync": "exact_freeze",
                "include_telemetry": True,
                "track_nodes": ["/root/Main/Player"],
                "logs_since_id": 0,
                "physics_queries": [
                    {
                        "space": "3d",
                        "query_type": "raycast",
                        "origin": [0.0, 3.0, 0.0],
                        "target": [0.0, -3.0, 0.0],
                    }
                ],
            },
        )
        obs_blocks = _tool_blocks(obs_raw)
        assert len(obs_blocks) == 2
        assert obs_blocks[0].type == "image"
        obs = json.loads(obs_blocks[1].text)
        assert obs["ok"] is True
        assert obs["sync_guarantee"] == "exact"
        assert obs["frame"]["captured_sim_tick"] == obs["telemetry"]["sim_tick"]
        assert "/root/Main/Player" in obs["telemetry"]["tracked_nodes"]
        assert obs["logs"]["engine_logger"] is True
        assert any("ERGONOMICS_READY_LOG" in e["message"] for e in obs["logs"]["entries"])
        assert len(obs["physics_queries"]) == 1
        assert obs["physics_queries"][0]["hit"] is True

        # 3b. Regression: godot_observe merges view_override + preset views even when active view is "main".
        await mcp.call_tool("godot_set_view", {"view_source": "main"})
        expected_presets = ["front", "side_right", "top", "three_quarter"]
        obs_multi_raw = await mcp.call_tool(
            "godot_observe",
            {
                "include_frame": True,
                "views": expected_presets,
                "view_override": {
                    "view_source": "detached_3d",
                    "camera_mode": "orbit_3d",
                    "target_path": "/root/Main/Player",
                    "auto_frame": True,
                    "width": 320,
                    "height": 180,
                },
                "include_telemetry": True,
            },
        )
        obs_multi_blocks = _tool_blocks(obs_multi_raw)
        assert len(obs_multi_blocks) == 2
        assert obs_multi_blocks[0].type == "image"
        obs_multi = json.loads(obs_multi_blocks[1].text)
        assert obs_multi["ok"] is True
        assert obs_multi["view_count"] == 4
        assert len(obs_multi["frames"]) == 4
        for frame_info, preset_name in zip(obs_multi["frames"], expected_presets, strict=True):
            assert frame_info["label"] == preset_name
            meta = frame_info["meta"]
            assert meta["view_source"] == "detached_3d", f"Expected detached_3d for {preset_name}, got {meta}"
            assert meta["camera_mode"] == "orbit_3d", f"Expected orbit_3d for {preset_name}, got {meta}"
            assert meta["preset"] == preset_name, f"Expected preset={preset_name}, got {meta}"

        # Also verify mixing "main" with a detached_3d preset under a detached_3d view_override.
        obs_mix_raw = await mcp.call_tool(
            "godot_observe",
            {
                "include_frame": True,
                "views": ["main", "front"],
                "view_override": {
                    "view_source": "detached_3d",
                    "camera_mode": "orbit_3d",
                    "target_path": "/root/Main/Player",
                    "auto_frame": True,
                    "width": 320,
                    "height": 180,
                },
                "include_telemetry": False,
            },
        )
        obs_mix_blocks = _tool_blocks(obs_mix_raw)
        assert len(obs_mix_blocks) == 2
        obs_mix = json.loads(obs_mix_blocks[1].text)
        assert obs_mix["ok"] is True
        assert len(obs_mix["frames"]) == 2
        assert obs_mix["frames"][0]["meta"]["view_source"] == "main"
        assert obs_mix["frames"][0]["meta"]["camera_mode"] == "game_camera"
        assert obs_mix["frames"][0]["meta"]["preset"] is None
        assert obs_mix["frames"][1]["meta"]["view_source"] == "detached_3d"
        assert obs_mix["frames"][1]["meta"]["camera_mode"] == "orbit_3d"
        assert obs_mix["frames"][1]["meta"]["preset"] == "front"

        # 4. godot_scene_tree compact=True omits empty groups/children/visible:null and shrinks payload.
        tree_compact_raw = await mcp.call_tool(
            "godot_scene_tree",
            {"root_path": "/root/Main", "max_depth": 4, "compact": True},
        )
        tree_full_raw = await mcp.call_tool(
            "godot_scene_tree",
            {"root_path": "/root/Main", "max_depth": 4, "compact": False},
        )
        compact_txt = _tool_blocks(tree_compact_raw)[0].text
        full_txt = _tool_blocks(tree_full_raw)[0].text
        assert len(compact_txt) < len(full_txt)
        compact_tree = json.loads(compact_txt)
        assert "groups" not in compact_tree["root"]

        # 5. godot_inspect_node scope="transform" | "script" | "all".
        insp_tr = json.loads(
            _tool_blocks(
                await mcp.call_tool(
                    "godot_inspect_node",
                    {"node_path": "/root/Main/Player", "scope": "transform"},
                )
            )[0].text
        )
        insp_sc = json.loads(
            _tool_blocks(
                await mcp.call_tool(
                    "godot_inspect_node",
                    {"node_path": "/root/Main/Player", "scope": "script"},
                )
            )[0].text
        )
        insp_all = json.loads(
            _tool_blocks(
                await mcp.call_tool(
                    "godot_inspect_node",
                    {"node_path": "/root/Main/Player", "scope": "all"},
                )
            )[0].text
        )
        assert "global_position" in insp_tr["properties"]
        assert "custom_hp" not in insp_tr["properties"]
        assert insp_sc["properties"]["custom_hp"] == 100
        assert insp_sc["properties"]["custom_tag"] == "hero"
        assert len(insp_sc["properties"]) < len(insp_all["properties"])

        # 6. godot_input forwards analog strength, and godot_physics_query forwards max_results.
        await mcp.call_tool(
            "godot_input",
            {"kind": "action", "action": "move_right", "mode": "press", "strength": 0.4},
        )
        await asyncio.sleep(0.08)
        str_insp = json.loads(
            _tool_blocks(
                await mcp.call_tool(
                    "godot_inspect_node",
                    {"node_path": "/root/Main/Player", "properties": ["last_strength"]},
                )
            )[0].text
        )
        assert str_insp["properties"]["last_strength"] == pytest.approx(0.4, abs=0.05)
        await mcp.call_tool(
            "godot_input",
            {"kind": "action", "action": "move_right", "mode": "release"},
        )

        pq_one = json.loads(
            _tool_blocks(
                await mcp.call_tool(
                    "godot_physics_query",
                    {
                        "space": "3d",
                        "query_type": "sphere",
                        "origin": [0.0, 0.5, 0.2],
                        "radius": 2.0,
                        "max_results": 1,
                    },
                )
            )[0].text
        )
        assert pq_one["hit"] is True
        assert len(pq_one["results"]) == 1
    finally:
        await mgr.stop()
        await web.stop()


@pytest.mark.asyncio
async def test_reproducible_experiments_phase_release_seed_and_trace_compare(
    repo_root: Path,
    godot_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(monkeypatch, tmp_path, "repro")
    proj = _create_reproducible_project(repo_root, tmp_path, "repro_proj")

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

        # 1. Verify unified pre-physics (-500) phase for at_tick=0 and at_tick=5 + release_inputs_after=True.
        seq_res = json.loads(
            _tool_blocks(
                await mcp.call_tool(
                    "godot_run_sequence",
                    {
                        "steps": [
                            {"at_tick": 0, "type": "action", "action": "move_right", "mode": "press"},
                            {"at_tick": 5, "type": "action", "action": "jump", "mode": "press"},
                            {"at_tick": 10, "type": "wait"},
                        ],
                        "release_inputs_after": True,
                        "record_telemetry": "per_tick",
                        "track_nodes": {"/root/Main": ["move_first_tick", "jump_first_tick", "x_pos"]},
                    },
                )
            )[-1].text
        )
        assert seq_res["ok"] is True
        assert seq_res.get("active_actions") == []

        insp = json.loads(
            _tool_blocks(
                await mcp.call_tool(
                    "godot_inspect_node",
                    {
                        "node_path": "/root/Main",
                        "properties": ["move_first_tick", "jump_first_tick"],
                    },
                )
            )[0].text
        )
        move_t = int(insp["properties"]["move_first_tick"])
        jump_t = int(insp["properties"]["jump_first_tick"])
        assert move_t > 0 and jump_t > 0
        # Exact 5-tick phase consistency between at_tick=0 and at_tick=5!
        assert (jump_t - move_t) == 5, f"Expected exact 5-tick phase delta, got move={move_t}, jump={jump_t}"

        # Also check that sample[0] (post-physics of at_tick=0) already reflects move_right pressed on tick 0!
        first_sample = seq_res["telemetry_samples"][0]["tracked_nodes"]["/root/Main"]
        assert first_sample["move_first_tick"] == move_t

        # 2. Reload determinism: seed, reset_time_scale, wait_physics_ticks, instance_id check, and A/B trace compare.
        await mcp.call_tool("godot_time_control", {"command": "set_time_scale", "time_scale": 2.0})

        rel1 = json.loads(
            _tool_blocks(
                await mcp.call_tool(
                    "godot_reload_scene",
                    {"seed": 42, "reset_time_scale": True, "wait_physics_ticks": 2, "pause_after": True},
                )
            )[0].text
        )
        assert rel1["ok"] is True
        assert rel1["sim_paused"] is True
        assert rel1["time_scale"] == pytest.approx(1.0)
        assert rel1["seed_applied"] == 42
        id1 = rel1["scene_instance_id"]
        assert isinstance(id1, int) and id1 != 0

        steps = [
            {"at_tick": 0, "type": "action", "action": "move_right", "mode": "hold", "duration_ticks": 8},
            {"at_tick": 12, "type": "wait"},
        ]
        run1 = json.loads(
            _tool_blocks(
                await mcp.call_tool(
                    "godot_run_sequence",
                    {
                        "steps": steps,
                        "auto_resume": True,
                        "record_telemetry": "per_tick",
                        "include_custom": False,
                        "track_nodes": {"/root/Main": ["x_pos", "rng_sum"]},
                        "save_trace_as": "seed42_base",
                    },
                )
            )[-1].text
        )
        assert run1["ok"] is True
        assert run1.get("trace_saved_as") == "seed42_base"

        # Second run with identical seed=42 must match with 0.0 delta!
        rel2 = json.loads(
            _tool_blocks(
                await mcp.call_tool(
                    "godot_reload_scene",
                    {"seed": 42, "reset_time_scale": True, "wait_physics_ticks": 2, "pause_after": True},
                )
            )[0].text
        )
        assert rel2["scene_instance_id"] != id1

        run2 = json.loads(
            _tool_blocks(
                await mcp.call_tool(
                    "godot_run_sequence",
                    {
                        "steps": steps,
                        "auto_resume": True,
                        "record_telemetry": "per_tick",
                        "include_custom": False,
                        "track_nodes": {"/root/Main": ["x_pos", "rng_sum"]},
                        "compare_with_trace": "seed42_base",
                    },
                )
            )[-1].text
        )
        cmp_same = run2["trace_comparison"]
        assert cmp_same["baseline_name"] == "seed42_base"
        assert cmp_same["matched"] is True, f"Expected deterministic match, got {cmp_same}"
        assert cmp_same["first_divergent_tick"] is None

        # Third run with different seed=99 must detect divergence immediately!
        await mcp.call_tool(
            "godot_reload_scene",
            {"seed": 99, "reset_time_scale": True, "wait_physics_ticks": 2, "pause_after": True},
        )
        run3 = json.loads(
            _tool_blocks(
                await mcp.call_tool(
                    "godot_run_sequence",
                    {
                        "steps": steps,
                        "auto_resume": True,
                        "record_telemetry": "per_tick",
                        "include_custom": False,
                        "track_nodes": {"/root/Main": ["x_pos", "rng_sum"]},
                        "compare_with_trace": "seed42_base",
                    },
                )
            )[-1].text
        )
        cmp_diff = run3["trace_comparison"]
        assert cmp_diff["matched"] is False
        assert cmp_diff["first_divergent_tick"] == 0
        assert any("rng_sum" in k and v > 0.0 for k, v in cmp_diff["max_delta_by_metric"].items())
    finally:
        await mgr.stop()
        await web.stop()
