from __future__ import annotations

import asyncio
import base64
import io
import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from godot_livemcp.config import ServerConfig
from godot_livemcp.frame_buffer import FrameRingBuffer
from godot_livemcp.godot_client import GodotRpcError, GodotSessionManager
from godot_livemcp.mcp_server import create_mcp_server
from godot_livemcp.pause_gate import PauseGate
from godot_livemcp.web_server import ViewerWebServer


def _create_optical_sync_project(
    repo_root: Path,
    tmp_path: Path,
    *,
    name: str = "sync_proj",
    physics_tps: int = 60,
    physics_interpolation: bool = False,
) -> Path:
    proj = tmp_path / name
    shutil.copytree(repo_root / "addons" / "godot_livemcp", proj / "addons" / "godot_livemcp")

    (proj / "main.gd").write_text(
        """extends Node3D

var sim_tick: int = 0
var _bits: Array[StandardMaterial3D] = []
var _mover: CharacterBody3D = null
var _ball: RigidBody3D = null
var _always_counter: int = 0


func _ready() -> void:
\tvar cam: Camera3D = Camera3D.new()
\tcam.name = "MainCamera"
\tcam.position = Vector3(0.0, 2.0, 8.0)
\tcam.look_at_from_position(Vector3(0.0, 2.0, 8.0), Vector3(0.0, 1.0, 0.0), Vector3.UP)
\tcam.current = true
\tadd_child(cam)

\tvar light: DirectionalLight3D = DirectionalLight3D.new()
\tlight.rotation_degrees = Vector3(-45.0, 30.0, 0.0)
\tadd_child(light)

\t# 10-bit optical tick strip (unshaded high-contrast cubes, visible from main & detached_3d).
\tvar strip: Node3D = Node3D.new()
\tstrip.name = "BitStrip"
\tstrip.position = Vector3(0.0, 2.2, 0.0)
\tadd_child(strip)
\tfor i: int in range(10):
\t\tvar mi: MeshInstance3D = MeshInstance3D.new()
\t\tmi.name = "Bit%d" % i
\t\tvar box: BoxMesh = BoxMesh.new()
\t\tbox.size = Vector3(0.55, 0.8, 0.25)
\t\tmi.mesh = box
\t\tmi.position = Vector3((float(i) - 4.5) * 0.72, 0.0, 0.0)
\t\tvar mat: StandardMaterial3D = StandardMaterial3D.new()
\t\tmat.shading_mode = BaseMaterial3D.SHADING_MODE_UNSHADED
\t\tmat.albedo_color = Color(0.05, 0.05, 0.05)
\t\tmi.material_override = mat
\t\tstrip.add_child(mi)
\t\t_bits.append(mat)

\t_mover = CharacterBody3D.new()
\t_mover.name = "Mover"
\t_mover.position = Vector3(0.0, 0.5, 0.0)
\tvar m_shape: CollisionShape3D = CollisionShape3D.new()
\tvar m_box: BoxShape3D = BoxShape3D.new()
\tm_box.size = Vector3(0.5, 0.5, 0.5)
\tm_shape.shape = m_box
\t_mover.add_child(m_shape)
\tvar m_mesh: MeshInstance3D = MeshInstance3D.new()
\tm_mesh.mesh = BoxMesh.new()
\t_mover.add_child(m_mesh)
\tadd_child(_mover)

\t_ball = RigidBody3D.new()
\t_ball.name = "Ball"
\t_ball.position = Vector3(4.5, 5.0, 0.0)
\t_ball.linear_damp_mode = RigidBody3D.DAMP_MODE_REPLACE
\t_ball.linear_damp = 0.0
\t_ball.gravity_scale = 1.0
\tvar b_shape: CollisionShape3D = CollisionShape3D.new()
\tvar b_sphere: SphereShape3D = SphereShape3D.new()
\tb_sphere.radius = 0.35
\tb_shape.shape = b_sphere
\t_ball.add_child(b_shape)
\tvar b_mesh: MeshInstance3D = MeshInstance3D.new()
\tb_mesh.mesh = SphereMesh.new()
\t_ball.add_child(b_mesh)
\tadd_child(_ball)

\t# Diagnostic PROCESS_MODE_ALWAYS child node to verify detection.
\tvar always_node: Node = Node.new()
\talways_node.name = "AlwaysHeartbeat"
\talways_node.process_mode = Node.PROCESS_MODE_ALWAYS
\tadd_child(always_node)

\tadd_to_group("agent_telemetry")
\t_update_bit_strip()


func _physics_process(delta: float) -> void:
\tsim_tick += 1
\t_mover.velocity = Vector3(6.0, 0.0, 0.0)
\t_mover.move_and_slide()
\t_update_bit_strip()


func _update_bit_strip() -> void:
\tfor i: int in range(_bits.size()):
\t\tvar bit_on: bool = ((sim_tick >> i) & 1) == 1
\t\t_bits[i].albedo_color = Color(0.98, 0.98, 0.98) if bit_on else Color(0.04, 0.04, 0.04)


func get_agent_telemetry() -> Dictionary:
\treturn {
\t\t"game_sim_tick": sim_tick,
\t\t"mover_x": _mover.global_position.x,
\t\t"ball_y": _ball.global_position.y,
\t\t"ball_vy": _ball.linear_velocity.y,
\t}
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

    interp_line = "common/physics_interpolation=true\n" if physics_interpolation else ""
    (proj / "project.godot").write_text(
        f"""config_version=5

[application]
config/name="SyncPauseProbe"
run/main_scene="res://main.tscn"
config/features=PackedStringArray("4.4", "GL Compatibility")

[autoload]
GodotLiveMCP="*res://addons/godot_livemcp/runtime/bridge_entry.gd"

[display]
window/size/viewport_width=640
window/size/viewport_height=360

[physics]
common/physics_ticks_per_second={physics_tps}
{interp_line}""",
        encoding="utf-8",
    )
    return proj


def _decode_bitstrip_from_jpeg(jpeg_bytes: bytes) -> int:
    """Decode the 10-bit optical BitStrip directly from rendered JPEG pixels."""
    img = Image.open(io.BytesIO(jpeg_bytes)).convert("RGB")
    w, h = img.size
    # Project world points along BitStrip: camera at (0,2,8) looking at (0,1,0), FOV 75 deg.
    # For both main camera and detached_3d back/front camera at (0, 2.2, 8.0), locate strip row by scanning bright/dark contrast band.
    # Sample horizontally across the middle-upper strip band using known camera projection for main (0,2,8)->(0,1,0):
    # Wait: let's sample at exact projected screen coords for MainCamera (FOV 75, aspect w/h, cam=(0,2,8), look=(0,1,0)).
    import math

    cam_pos = (0.0, 2.0, 8.0)
    target = (0.0, 1.0, 0.0)
    fwd = (target[0] - cam_pos[0], target[1] - cam_pos[1], target[2] - cam_pos[2])
    fl = math.sqrt(sum(c * c for c in fwd))
    fwd = tuple(c / fl for c in fwd)
    up_ref = (0.0, 1.0, 0.0)
    # right = fwd x up_ref
    right = (
        fwd[1] * up_ref[2] - fwd[2] * up_ref[1],
        fwd[2] * up_ref[0] - fwd[0] * up_ref[2],
        fwd[0] * up_ref[1] - fwd[1] * up_ref[0],
    )
    rl = math.sqrt(sum(c * c for c in right))
    right = tuple(c / rl for c in right)
    # cam_up = right x fwd
    cam_up = (
        right[1] * fwd[2] - right[2] * fwd[1],
        right[2] * fwd[0] - right[0] * fwd[2],
        right[0] * fwd[1] - right[1] * fwd[0],
    )
    fov_y = math.radians(75.0)
    tan_half_y = math.tan(fov_y * 0.5)
    aspect = float(w) / float(h)

    value = 0
    for bit_i in range(10):
        wx = (float(bit_i) - 4.5) * 0.72
        wy = 2.2
        wz = 0.0
        rel = (wx - cam_pos[0], wy - cam_pos[1], wz - cam_pos[2])
        cx = rel[0] * right[0] + rel[1] * right[1] + rel[2] * right[2]
        cy = rel[0] * cam_up[0] + rel[1] * cam_up[1] + rel[2] * cam_up[2]
        cz = rel[0] * fwd[0] + rel[1] * fwd[1] + rel[2] * fwd[2]
        ndc_x = cx / (cz * tan_half_y * aspect)
        ndc_y = cy / (cz * tan_half_y)
        px = int(round((ndc_x * 0.5 + 0.5) * (w - 1)))
        py = int(round((0.5 - ndc_y * 0.5) * (h - 1)))
        # Average 5x5 patch around projected cube center to be JPEG-artifact immune.
        total_lum = 0.0
        count = 0
        for dy in range(-2, 3):
            for dx in range(-2, 3):
                sx = max(0, min(w - 1, px + dx))
                sy = max(0, min(h - 1, py + dy))
                r, g, b = img.getpixel((sx, sy))
                total_lum += (r + g + b) / 3.0
                count += 1
        avg_lum = total_lum / max(1, count)
        if avg_lum > 128.0:
            value |= 1 << bit_i
    return value


def _isolate_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, subdir: str) -> None:
    sdir = tmp_path / subdir
    sdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("LOCALAPPDATA", str(sdir))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(sdir))
    monkeypatch.setenv("HOME", str(sdir))
    monkeypatch.delenv("GODOT_LIVEMCP_DISABLE", raising=False)


# ---------------------------------------------------------------------------
# Test 1: pause_after + sim_tick frozen + consistent paused/sim_paused/agent_paused
# ---------------------------------------------------------------------------


async def test_pause_after_freezes_sim_tick_and_consistent_paused_flag_across_all_tools(
    repo_root: Path,
    godot_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(monkeypatch, tmp_path, "sess_pause")
    proj = _create_optical_sync_project(repo_root, tmp_path, name="proj_pause")

    cfg = ServerConfig(viewer_port=0)
    fb = FrameRingBuffer()
    pg = PauseGate()
    session = GodotSessionManager(cfg, fb)
    server = ViewerWebServer(cfg, session, fb, pg)
    await server.start()
    mcp = create_mcp_server(session, server, fb, pg)

    try:
        await session.launch(project_path=str(proj), godot_path=str(godot_bin), headless=False)
        await asyncio.sleep(0.25)

        seq_res = await mcp.call_tool(
            "godot_run_sequence",
            {
                "steps": [{"type": "wait", "duration_ticks": 6}],
                "pause_after": True,
                "record_telemetry": "per_tick",
            },
        )
        blocks = seq_res.content if hasattr(seq_res, "content") else seq_res
        summary = json.loads(blocks[-1].text)
        assert summary["ok"] is True
        assert summary["sim_paused"] is True
        assert summary["paused"] is True
        assert summary["agent_paused"] is False
        assert isinstance(summary["sim_tick"], int) and summary["sim_tick"] > 0

        # Check telemetry immediately and after 350ms: sim_tick must stay frozen while engine_physics_tick grows.
        t1_res = await mcp.call_tool("godot_telemetry", {"snapshot_at_physics_end": False})
        t1 = json.loads((t1_res.content if hasattr(t1_res, "content") else t1_res)[0].text)
        assert t1["sim_paused"] is True
        assert t1["paused"] is True

        await asyncio.sleep(0.35)

        t2_res = await mcp.call_tool("godot_telemetry", {"snapshot_at_physics_end": False})
        t2 = json.loads((t2_res.content if hasattr(t2_res, "content") else t2_res)[0].text)
        assert t2["sim_paused"] is True
        assert t2["paused"] is True
        assert t2["sim_tick"] == t1["sim_tick"], (
            f"sim_tick drifted while paused: {t1['sim_tick']} -> {t2['sim_tick']}"
        )
        assert t2["engine_physics_tick"] > t1["engine_physics_tick"], (
            "Expected engine_physics_tick to keep advancing while paused"
        )

        # godot_look and godot_capture_burst must report sim_paused=True, paused=True, agent_paused=False!
        look_res = await mcp.call_tool("godot_look", {})
        look_blocks = look_res.content if hasattr(look_res, "content") else look_res
        look_meta = json.loads(look_blocks[1].text)
        assert look_meta["sim_paused"] is True
        assert look_meta["paused"] is True
        assert look_meta["agent_paused"] is False
        assert look_meta["sim_tick"] == t1["sim_tick"]

        burst_res = await mcp.call_tool("godot_capture_burst", {"count": 2, "interval_ms": 20})
        burst_blocks = burst_res.content if hasattr(burst_res, "content") else burst_res
        burst_meta = json.loads(burst_blocks[1].text)
        assert burst_meta["sim_paused"] is True
        assert burst_meta["paused"] is True
        assert burst_meta["agent_paused"] is False

        # Running a non-empty sequence while paused without auto_resume must return SIM_PAUSED error.
        with pytest.raises(GodotRpcError) as paused_err:
            await session.rpc(
                "input.run_sequence",
                {"steps": [{"type": "wait", "duration_ticks": 3}]},
            )
        assert paused_err.value.code == -32042
        assert paused_err.value.rpc_code == "SIM_PAUSED"

        # With auto_resume=True, sequence resumes and advances sim_tick.
        resumed_seq = await session.rpc(
            "input.run_sequence",
            {"steps": [{"type": "wait", "duration_ticks": 4}], "auto_resume": True, "pause_after": True},
        )
        assert resumed_seq["ok"] is True
        assert resumed_seq["sim_tick"] > t1["sim_tick"]
        assert resumed_seq["sim_paused"] is True
    finally:
        await server.stop()
        await session.stop(force_kill=True)


# ---------------------------------------------------------------------------
# Test 2: step_ticks(1) and step_ticks(3) advance CharacterBody3D AND RigidBody3D
#         at both 60 FPS and 15 FPS, with exact optical BitStrip capture_after!
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("max_fps", [60, 15])
async def test_step_ticks_advances_character_and_rigid_body_and_captures_exact_tick(
    max_fps: int,
    repo_root: Path,
    godot_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(monkeypatch, tmp_path, f"sess_step_{max_fps}")
    proj = _create_optical_sync_project(repo_root, tmp_path, name=f"proj_step_{max_fps}")

    session = GodotSessionManager(ServerConfig(), FrameRingBuffer())
    try:
        await session.launch(
            project_path=str(proj),
            godot_path=str(godot_bin),
            headless=False,
            extra_args=["--max-fps", str(max_fps)],
        )
        await asyncio.sleep(0.3)

        pause_res = await session.rpc("time.control", {"command": "pause"})
        assert pause_res["sim_paused"] is True
        assert pause_res["paused"] is True
        assert pause_res["always_process_node_count"] >= 1

        t0 = await session.rpc("telemetry.snapshot", {"snapshot_at_physics_end": False})
        p0 = t0["custom_providers"]["/root/Main"]
        sim0 = int(t0["sim_tick"])
        game0 = int(p0["game_sim_tick"])
        assert sim0 == game0

        # Step exactly 1 tick.
        s1 = await session.rpc("time.control", {"command": "step_ticks", "ticks": 1, "capture_after": True})
        assert s1["sim_paused"] is True
        assert s1["paused"] is True
        assert s1["ended_sim_tick"] - s1["started_sim_tick"] == 1
        assert s1["stepped_ticks"] == 1

        t1 = await session.rpc("telemetry.snapshot", {"snapshot_at_physics_end": False})
        p1 = t1["custom_providers"]["/root/Main"]
        assert int(p1["game_sim_tick"]) - game0 == 1
        assert abs((float(p1["mover_x"]) - float(p0["mover_x"])) - 0.1) < 1e-3
        # CRITICAL: RigidBody3D MUST have actually stepped 1 physics tick under gravity!
        ball_dy_1 = float(p1["ball_y"]) - float(p0["ball_y"])
        ball_dvy_1 = float(p1["ball_vy"]) - float(p0["ball_vy"])
        assert ball_dy_1 < -0.001, f"RigidBody3D did not fall on step_ticks(1) at {max_fps} FPS: dy={ball_dy_1}"
        assert abs(ball_dvy_1 - (-9.8 / 60.0)) < 0.02, f"Unexpected RigidBody3D dvy on step_ticks(1): {ball_dvy_1}"

        # Optical BitStrip decoded from capture_after frame must match ended_sim_tick with 0 drift!
        frame1 = s1["frame"]
        assert frame1["sync_guarantee"] == "exact"
        assert int(frame1["captured_sim_tick"]) == int(s1["ended_sim_tick"])
        pix_tick_1 = _decode_bitstrip_from_jpeg(base64.b64decode(frame1["jpeg_base64"]))
        assert pix_tick_1 == int(p1["game_sim_tick"]), (
            f"step_ticks(1) optical mismatch at {max_fps} FPS: pixel={pix_tick_1} vs game={p1['game_sim_tick']}"
        )

        # Step 3 more ticks.
        s3 = await session.rpc("time.control", {"command": "step_ticks", "ticks": 3, "capture_after": True})
        assert s3["ended_sim_tick"] - s3["started_sim_tick"] == 3
        t3 = await session.rpc("telemetry.snapshot", {"snapshot_at_physics_end": False})
        p3 = t3["custom_providers"]["/root/Main"]
        assert int(p3["game_sim_tick"]) - int(p1["game_sim_tick"]) == 3
        assert abs((float(p3["mover_x"]) - float(p1["mover_x"])) - 0.3) < 1e-3
        ball_dvy_3 = float(p3["ball_vy"]) - float(p1["ball_vy"])
        assert abs(ball_dvy_3 - (-9.8 * 3.0 / 60.0)) < 0.05, f"Unexpected RigidBody3D dvy on step_ticks(3): {ball_dvy_3}"

        pix_tick_3 = _decode_bitstrip_from_jpeg(base64.b64decode(s3["frame"]["jpeg_base64"]))
        assert pix_tick_3 == int(p3["game_sim_tick"]), (
            f"step_ticks(3) optical mismatch at {max_fps} FPS: pixel={pix_tick_3} vs game={p3['game_sim_tick']}"
        )

        # Wait 300ms and verify world stays completely frozen.
        await asyncio.sleep(0.3)
        t_after = await session.rpc("telemetry.snapshot", {"snapshot_at_physics_end": False})
        p_after = t_after["custom_providers"]["/root/Main"]
        assert int(t_after["sim_tick"]) == int(t3["sim_tick"])
        assert abs(float(p_after["ball_y"]) - float(p3["ball_y"])) < 1e-6
    finally:
        await session.stop(force_kill=True)


# ---------------------------------------------------------------------------
# Test 3: capture_multi(freeze_tick=True) + concurrent pause race
# ---------------------------------------------------------------------------


async def test_capture_multi_and_concurrent_pause_preserves_paused_state(
    repo_root: Path,
    godot_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(monkeypatch, tmp_path, "sess_race")
    proj = _create_optical_sync_project(repo_root, tmp_path, name="proj_race")

    session = GodotSessionManager(ServerConfig(), FrameRingBuffer())
    try:
        await session.launch(project_path=str(proj), godot_path=str(godot_bin), headless=False)
        await asyncio.sleep(0.25)

        multi_task = asyncio.create_task(
            session.rpc(
                "view.capture_multi",
                {
                    "views": [
                        {"view_source": "detached_3d", "camera_mode": "orbit_3d", "preset": "front", "label": "front"},
                        {"view_source": "detached_3d", "camera_mode": "orbit_3d", "preset": "side_right", "label": "side"},
                        {"view_source": "detached_3d", "camera_mode": "orbit_3d", "preset": "top", "label": "top"},
                        {"view_source": "detached_3d", "camera_mode": "orbit_3d", "preset": "three_quarter", "label": "tq"},
                    ],
                    "freeze_tick": True,
                },
                timeout=15.0,
            )
        )
        await asyncio.sleep(0.01)
        pause_res = await session.rpc("time.control", {"command": "pause"})
        multi_res = await multi_task

        assert pause_res["sim_paused"] is True
        assert multi_res["frozen_tick"] is True
        assert multi_res["sync_guarantee"] == "exact"

        # After capture_multi finishes, user's pause MUST still hold!
        t1 = await session.rpc("telemetry.snapshot", {"snapshot_at_physics_end": False})
        assert t1["sim_paused"] is True
        await asyncio.sleep(0.25)
        t2 = await session.rpc("telemetry.snapshot", {"snapshot_at_physics_end": False})
        assert t2["sim_paused"] is True
        assert t2["sim_tick"] == t1["sim_tick"], (
            f"capture_multi clobbered concurrent pause: sim_tick {t1['sim_tick']} -> {t2['sim_tick']}"
        )
    finally:
        await session.stop(force_kill=True)


# ---------------------------------------------------------------------------
# Test 4: Exact-freeze vs best-effort optical sync at 15 FPS, detached_3d burst,
#         and physics_interpolation=true
# ---------------------------------------------------------------------------


async def test_optical_frame_telemetry_sync_15fps_detached_burst_and_interpolation(
    repo_root: Path,
    godot_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # (a) 15 FPS / 60 TPS: exact_freeze gives 0-tick optical drift; best_effort reports honest metadata.
    _isolate_env(monkeypatch, tmp_path, "sess_sync15")
    proj15 = _create_optical_sync_project(repo_root, tmp_path, name="proj_sync15", physics_tps=60)
    session = GodotSessionManager(ServerConfig(), FrameRingBuffer())
    try:
        await session.launch(
            project_path=str(proj15),
            godot_path=str(godot_bin),
            headless=False,
            extra_args=["--max-fps", "15"],
        )
        await asyncio.sleep(0.35)

        exact_seq = await session.rpc(
            "input.run_sequence",
            {
                "steps": [
                    {"type": "capture", "at_tick": 2, "label": "c1"},
                    {"type": "capture", "at_tick": 6, "label": "c2"},
                    {"type": "capture", "at_tick": 10, "label": "c3"},
                ],
                "capture_sync": "exact_freeze",
                "record_telemetry": "on_capture",
            },
            timeout=20.0,
        )
        frames = exact_seq["frames"]
        assert len(frames) == 3
        for idx, f in enumerate(frames):
            assert f["sync_guarantee"] == "exact"
            tel_game_tick = int(f["telemetry"]["custom_providers"]["/root/Main"]["game_sim_tick"])
            tel_sim_tick = int(f["telemetry"]["sim_tick"])
            cap_sim_tick = int(f["captured_sim_tick"])
            pix_tick = _decode_bitstrip_from_jpeg(base64.b64decode(f["jpeg_base64"]))
            assert pix_tick == tel_game_tick == tel_sim_tick == cap_sim_tick, (
                f"15 FPS exact_freeze frame #{idx} drift: pix={pix_tick}, cap={cap_sim_tick}, "
                f"tel_sim={tel_sim_tick}, tel_game={tel_game_tick}"
            )

        # Best-effort single capture at 15 FPS: must honestly mark best_effort and stamp render_frame & captured_sim_tick accurately.
        be = await session.rpc("view.capture_once", {"capture_sync": "best_effort"}, timeout=10.0)
        assert be["sync_guarantee"] == "best_effort"
        assert isinstance(be["render_frame"], int) and be["render_frame"] > 0
        be_pix = _decode_bitstrip_from_jpeg(base64.b64decode(be["jpeg_base64"]))
        assert abs(be_pix - int(be["captured_sim_tick"])) <= 1, (
            f"best_effort captured_sim_tick stale: pix={be_pix} vs captured_sim_tick={be['captured_sim_tick']}"
        )
    finally:
        await session.stop(force_kill=True)

    # (b) detached_3d burst(every_ticks=1) with exact_freeze at 60 FPS: 0-tick optical drift on all 4 frames!
    _isolate_env(monkeypatch, tmp_path, "sess_det_burst")
    session2 = GodotSessionManager(ServerConfig(), FrameRingBuffer())
    try:
        await session2.launch(
            project_path=str(proj15),
            godot_path=str(godot_bin),
            headless=False,
            extra_args=["--max-fps", "60"],
        )
        await asyncio.sleep(0.25)
        await session2.rpc(
            "view.set_config",
            {
                "view_source": "detached_3d",
                "camera_mode": "free_3d",
                "position": [0.0, 2.0, 8.0],
                "look_at": [0.0, 1.0, 0.0],
                "fov": 75.0,
                "width": 640,
                "height": 360,
            },
        )
        det_seq = await session2.rpc(
            "input.run_sequence",
            {
                "steps": [
                    {"type": "burst", "at_tick": 2, "frames": 4, "every_ticks": 1, "label": "b"},
                ],
                "capture_sync": "exact_freeze",
                "record_telemetry": "on_capture",
            },
            timeout=20.0,
        )
        det_frames = det_seq["frames"]
        assert len(det_frames) == 4
        for idx, f in enumerate(det_frames):
            assert f["sync_guarantee"] == "exact"
            tel_game_tick = int(f["telemetry"]["custom_providers"]["/root/Main"]["game_sim_tick"])
            cap_sim_tick = int(f["captured_sim_tick"])
            pix_tick = _decode_bitstrip_from_jpeg(base64.b64decode(f["jpeg_base64"]))
            assert pix_tick == tel_game_tick == cap_sim_tick, (
                f"detached_3d exact_freeze burst frame #{idx} drift: pix={pix_tick}, cap={cap_sim_tick}, tel={tel_game_tick}"
            )
    finally:
        await session2.stop(force_kill=True)

    # (c) physics_interpolation=true (30 TPS / 60 FPS): reports interpolation fields honestly & exact step_ticks capture.
    _isolate_env(monkeypatch, tmp_path, "sess_interp")
    proj_interp = _create_optical_sync_project(
        repo_root,
        tmp_path,
        name="proj_interp",
        physics_tps=30,
        physics_interpolation=True,
    )
    session3 = GodotSessionManager(ServerConfig(), FrameRingBuffer())
    try:
        await session3.launch(
            project_path=str(proj_interp),
            godot_path=str(godot_bin),
            headless=False,
            extra_args=["--max-fps", "60"],
        )
        await asyncio.sleep(0.3)

        cap_i = await session3.rpc("view.capture_once", {"capture_sync": "exact_freeze"}, timeout=10.0)
        assert cap_i["physics_interpolation_enabled"] is True
        assert 0.0 <= float(cap_i["physics_interpolation_fraction"]) <= 1.0

        await session3.rpc("time.control", {"command": "pause"})
        st = await session3.rpc("time.control", {"command": "step_ticks", "ticks": 2, "capture_after": True})
        assert st["ended_sim_tick"] - st["started_sim_tick"] == 2
        st_pix = _decode_bitstrip_from_jpeg(base64.b64decode(st["frame"]["jpeg_base64"]))
        assert st_pix == int(st["ended_sim_tick"])
    finally:
        await session3.stop(force_kill=True)
