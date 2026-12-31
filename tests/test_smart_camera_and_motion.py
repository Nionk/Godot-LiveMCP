from __future__ import annotations

import io
import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from godot_livemcp.config import ServerConfig
from godot_livemcp.frame_buffer import FrameRingBuffer, stitch_contact_sheet
from godot_livemcp.godot_client import GodotSessionManager
from godot_livemcp.mcp_server import create_mcp_server
from godot_livemcp.pause_gate import PauseGate
from godot_livemcp.protocol import Gav1Frame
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


def _decode_image_block(block: Any) -> Image.Image:
    import base64

    raw = base64.b64decode(block.data)
    return Image.open(io.BytesIO(raw)).convert("RGB")


def _create_occlusion_project(repo_root: Path, tmp_path: Path, name: str) -> Path:
    proj = tmp_path / name
    shutil.copytree(repo_root / "addons" / "godot_livemcp", proj / "addons" / "godot_livemcp")

    (proj / "main.gd").write_text(
        """extends Node3D


func _ready() -> void:
\tvar env_node: WorldEnvironment = WorldEnvironment.new()
\tvar env: Environment = Environment.new()
\tenv.background_mode = Environment.BG_COLOR
\tenv.background_color = Color(0.1, 0.1, 0.15)
\tenv_node.environment = env
\tadd_child(env_node)

\t# Green character with collider at (0, 1, 0)
\tvar player: CharacterBody3D = CharacterBody3D.new()
\tplayer.name = "Player"
\tplayer.position = Vector3(0.0, 1.0, 0.0)
\tvar pcs: CollisionShape3D = CollisionShape3D.new()
\tvar pbs: BoxShape3D = BoxShape3D.new()
\tpbs.size = Vector3(1.0, 1.8, 1.0)
\tpcs.shape = pbs
\tplayer.add_child(pcs)
\tvar pmesh: MeshInstance3D = MeshInstance3D.new()
\tvar pbm: BoxMesh = BoxMesh.new()
\tpbm.size = Vector3(1.0, 1.8, 1.0)
\tpmesh.mesh = pbm
\tvar pmat: StandardMaterial3D = StandardMaterial3D.new()
\tpmat.shading_mode = BaseMaterial3D.SHADING_MODE_UNSHADED
\tpmat.albedo_color = Color(0.05, 0.92, 0.1)
\tpmesh.material_override = pmat
\tplayer.add_child(pmesh)
\tadd_child(player)

\t# Solid red wall at z = -2.0 directly blocking preset="front" (camera at z = -6.0)
\tvar wall: StaticBody3D = StaticBody3D.new()
\twall.name = "BlockingWall"
\twall.position = Vector3(0.0, 1.0, -2.0)
\tvar wcs: CollisionShape3D = CollisionShape3D.new()
\tvar wbs: BoxShape3D = BoxShape3D.new()
\twbs.size = Vector3(4.0, 3.0, 0.4)
\twcs.shape = wbs
\twall.add_child(wcs)
\tvar wmesh: MeshInstance3D = MeshInstance3D.new()
\tvar wbm: BoxMesh = BoxMesh.new()
\twbm.size = Vector3(4.0, 3.0, 0.4)
\twmesh.mesh = wbm
\tvar wmat: StandardMaterial3D = StandardMaterial3D.new()
\twmat.shading_mode = BaseMaterial3D.SHADING_MODE_UNSHADED
\twmat.albedo_color = Color(0.95, 0.05, 0.05)
\twmesh.material_override = wmat
\twall.add_child(wmesh)
\tadd_child(wall)

\tvar cam: Camera3D = Camera3D.new()
\tcam.name = "MainCam"
\tcam.position = Vector3(0.0, 4.0, 8.0)
\tcam.look_at_from_position(Vector3(0.0, 4.0, 8.0), Vector3(0.0, 1.0, 0.0), Vector3.UP)
\tcam.current = true
\tadd_child(cam)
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
config/name="OcclusionProbe"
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


def _create_rig_axis_bone_and_2d_project(repo_root: Path, tmp_path: Path, name: str) -> Path:
    proj = tmp_path / name
    shutil.copytree(repo_root / "addons" / "godot_livemcp", proj / "addons" / "godot_livemcp")

    (proj / "main_3d.gd").write_text(
        """extends Node3D


func _ready() -> void:
\tvar env_node: WorldEnvironment = WorldEnvironment.new()
\tvar env: Environment = Environment.new()
\tenv.background_mode = Environment.BG_COLOR
\tenv.background_color = Color(0.08, 0.08, 0.12)
\tenv_node.environment = env
\tadd_child(env_node)

\t# 1. ComplexRig with 150 child MeshInstance3D nodes (last 15 at x = +12.0) + giant GPUParticles3D
\tvar rig: Node3D = Node3D.new()
\trig.name = "ComplexRig"
\tvar small_box: BoxMesh = BoxMesh.new()
\tsmall_box.size = Vector3(0.4, 0.4, 0.4)
\tfor i: int in range(150):
\t\tvar mi: MeshInstance3D = MeshInstance3D.new()
\t\tmi.name = "Part%03d" % i
\t\tmi.mesh = small_box
\t\tmi.position = Vector3(12.0 if i >= 135 else 0.0, 0.0, 0.0)
\t\trig.add_child(mi)
\tvar particles: GPUParticles3D = GPUParticles3D.new()
\tparticles.name = "BigParticles"
\tparticles.visibility_aabb = AABB(Vector3(-100.0, -100.0, -100.0), Vector3(200.0, 200.0, 200.0))
\trig.add_child(particles)
\tadd_child(rig)

\t# 2. EastChar facing +X: green face on +X side, red face on -X side, plus Skeleton3D with Head bone at y=3
\tvar east: Node3D = Node3D.new()
\teast.name = "EastChar"
\teast.position = Vector3(0.0, 0.0, 20.0)

\tvar front_mi: MeshInstance3D = MeshInstance3D.new()
\tfront_mi.name = "FrontFace"
\tfront_mi.position = Vector3(0.55, 0.0, 0.0)
\tvar fbm: BoxMesh = BoxMesh.new()
\tfbm.size = Vector3(0.2, 2.0, 2.0)
\tfront_mi.mesh = fbm
\tvar fmat: StandardMaterial3D = StandardMaterial3D.new()
\tfmat.shading_mode = BaseMaterial3D.SHADING_MODE_UNSHADED
\tfmat.albedo_color = Color(0.05, 0.92, 0.1)
\tfront_mi.material_override = fmat
\teast.add_child(front_mi)

\tvar back_mi: MeshInstance3D = MeshInstance3D.new()
\tback_mi.name = "BackFace"
\tback_mi.position = Vector3(-0.55, 0.0, 0.0)
\tvar bbm: BoxMesh = BoxMesh.new()
\tbbm.size = Vector3(0.2, 2.0, 2.0)
\tback_mi.mesh = bbm
\tvar bmat: StandardMaterial3D = StandardMaterial3D.new()
\tbmat.shading_mode = BaseMaterial3D.SHADING_MODE_UNSHADED
\tbmat.albedo_color = Color(0.95, 0.05, 0.05)
\tback_mi.material_override = bmat
\teast.add_child(back_mi)

\tvar skel: Skeleton3D = Skeleton3D.new()
\tskel.name = "Skeleton3D"
\tvar root_idx: int = skel.add_bone("Root")
\tvar head_idx: int = skel.add_bone("Head")
\tskel.set_bone_parent(head_idx, root_idx)
\tskel.set_bone_rest(root_idx, Transform3D.IDENTITY)
\tskel.set_bone_rest(head_idx, Transform3D(Basis.IDENTITY, Vector3(0.0, 3.0, 0.0)))
\tskel.reset_bone_poses()
\teast.add_child(skel)
\tadd_child(east)

\tvar cam: Camera3D = Camera3D.new()
\tcam.name = "Cam3D"
\tcam.position = Vector3(0.0, 2.0, 10.0)
\tcam.current = true
\tadd_child(cam)
""",
        encoding="utf-8",
    )
    (proj / "main_3d.tscn").write_text(
        """[gd_scene load_steps=2 format=3]

[ext_resource type="Script" path="res://main_3d.gd" id="1"]

[node name="Main3D" type="Node3D"]
script = ExtResource("1")
""",
        encoding="utf-8",
    )

    (proj / "main_2d.gd").write_text(
        """extends Node2D


func _ready() -> void:
\tvar hero: Node2D = Node2D.new()
\thero.name = "Hero"
\thero.position = Vector2(500.0, 300.0)

\tvar spr: Sprite2D = Sprite2D.new()
\tspr.name = "BodySprite"
\tvar img: Image = Image.create(200, 100, false, Image.FORMAT_RGB8)
\timg.fill(Color(0.1, 0.9, 0.2))
\tspr.texture = ImageTexture.create_from_image(img)
\thero.add_child(spr)
\tadd_child(hero)
""",
        encoding="utf-8",
    )
    (proj / "main_2d.tscn").write_text(
        """[gd_scene load_steps=2 format=3]

[ext_resource type="Script" path="res://main_2d.gd" id="1"]

[node name="Main2D" type="Node2D"]
script = ExtResource("1")
""",
        encoding="utf-8",
    )

    (proj / "project.godot").write_text(
        """config_version=5

[application]
config/name="SmartCameraProbe"
run/main_scene="res://main_3d.tscn"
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


def _create_motion_project(repo_root: Path, tmp_path: Path, name: str) -> Path:
    proj = tmp_path / name
    shutil.copytree(repo_root / "addons" / "godot_livemcp", proj / "addons" / "godot_livemcp")

    (proj / "main.gd").write_text(
        """extends Node3D

var mover: MeshInstance3D


func _ready() -> void:
\tmover = MeshInstance3D.new()
\tmover.name = "Mover"
\tvar bm: BoxMesh = BoxMesh.new()
\tbm.size = Vector3(1.0, 1.0, 1.0)
\tmover.mesh = bm
\tvar mat: StandardMaterial3D = StandardMaterial3D.new()
\tmat.shading_mode = BaseMaterial3D.SHADING_MODE_UNSHADED
\tmat.albedo_color = Color(0.2, 0.85, 0.9)
\tmover.material_override = mat
\tadd_child(mover)

\tvar cam: Camera3D = Camera3D.new()
\tcam.name = "Cam"
\tcam.position = Vector3(0.0, 1.0, 6.0)
\tcam.look_at_from_position(Vector3(0.0, 1.0, 6.0), Vector3.ZERO, Vector3.UP)
\tcam.current = true
\tadd_child(cam)


func _physics_process(_delta: float) -> void:
\tif mover != null:
\t\tmover.position.x += 0.1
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
config/name="MotionProbe"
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


@pytest.mark.asyncio
async def test_occlusion_detection_pull_in_and_reposition(
    repo_root: Path,
    godot_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(monkeypatch, tmp_path, "occ")
    proj = _create_occlusion_project(repo_root, tmp_path, "occ_proj")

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

        # 1. avoid_occlusion="off": detects blocking wall and reports occluder_path, center pixel is RED.
        off_blocks = _tool_blocks(
            await mcp.call_tool(
                "godot_set_view",
                {
                    "view_source": "detached_3d",
                    "camera_mode": "orbit_3d",
                    "target_path": "/root/Main/Player",
                    "preset": "front",
                    "distance": 6.0,
                    "avoid_occlusion": "off",
                    "width": 320,
                    "height": 180,
                    "capture": True,
                },
            )
        )
        assert len(off_blocks) == 2
        off_img = _decode_image_block(off_blocks[0])
        off_meta = json.loads(off_blocks[1].text)
        pose_off = off_meta["camera_pose"]
        assert pose_off["occluded"] is True
        assert pose_off["occluder_path"] == "/root/Main/BlockingWall"
        assert pose_off["occluder_distance"] is not None and pose_off["occluder_distance"] > 0.0
        r, g, b = off_img.getpixel((160, 90))
        assert r > 150 and g < 60, f"Expected red blocking wall when avoid_occlusion=off, got {(r, g, b)}"

        # 2. avoid_occlusion="pull_in": pulls camera in front of wall so green Player is visible.
        pull_blocks = _tool_blocks(
            await mcp.call_tool(
                "godot_set_view",
                {
                    "view_source": "detached_3d",
                    "camera_mode": "orbit_3d",
                    "target_path": "/root/Main/Player",
                    "preset": "front",
                    "distance": 6.0,
                    "avoid_occlusion": "pull_in",
                    "width": 320,
                    "height": 180,
                    "capture": True,
                },
            )
        )
        pull_img = _decode_image_block(pull_blocks[0])
        pull_meta = json.loads(pull_blocks[1].text)
        assert pull_meta["camera_pose"]["adjusted"] is True
        assert pull_meta["camera_pose"]["position"][2] > -2.0
        rp, gp, bp = pull_img.getpixel((160, 90))
        assert gp > 140 and gp > rp + 50, f"Expected green player after pull_in, got {(rp, gp, bp)}"

        # 3. avoid_occlusion="reposition": finds unobstructed preset alternative so green Player is visible.
        repo_blocks = _tool_blocks(
            await mcp.call_tool(
                "godot_set_view",
                {
                    "view_source": "detached_3d",
                    "camera_mode": "orbit_3d",
                    "target_path": "/root/Main/Player",
                    "preset": "front",
                    "distance": 6.0,
                    "avoid_occlusion": "reposition",
                    "width": 320,
                    "height": 180,
                    "capture": True,
                },
            )
        )
        repo_img = _decode_image_block(repo_blocks[0])
        repo_meta = json.loads(repo_blocks[1].text)
        pose_repo = repo_meta["camera_pose"]
        assert pose_repo["occluded"] is False
        assert pose_repo["adjusted"] is True
        assert pose_repo.get("adjusted_from_preset") == "front"
        rr, gr, br = repo_img.getpixel((160, 90))
        assert gr > 140 and gr > rr + 50, f"Expected green player after reposition, got {(rr, gr, br)}"
    finally:
        await mgr.stop()
        await web.stop()


@pytest.mark.asyncio
async def test_auto_frame_150_nodes_forward_axis_bone_and_2d(
    repo_root: Path,
    godot_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(monkeypatch, tmp_path, "cam_rig")
    proj = _create_rig_axis_bone_and_2d_project(repo_root, tmp_path, "cam_rig_proj")

    fb = FrameRingBuffer()
    pg = PauseGate()
    mgr = GodotSessionManager(ServerConfig(), fb)
    web = ViewerWebServer(ServerConfig(viewer_port=0), mgr, fb, pg)
    await web.start()
    mcp = create_mcp_server(mgr, web, fb, pg)

    try:
        await mgr.launch(
            project_path=str(proj),
            scene="res://main_3d.tscn",
            godot_path=str(godot_bin),
            headless=False,
        )

        # 1. auto_frame on 150-node rig (beyond old 128 cap) + excludes giant GPUParticles3D.
        rig_res = json.loads(
            _tool_blocks(
                await mcp.call_tool(
                    "godot_set_view",
                    {
                        "view_source": "detached_3d",
                        "camera_mode": "orbit_3d",
                        "target_path": "/root/Main3D/ComplexRig",
                        "preset": "front",
                        "auto_frame": True,
                        "exclude_particles": True,
                    },
                )
            )[0].text
        )
        bounds = rig_res["auto_frame_bounds"]
        assert bounds["size"][0] == pytest.approx(12.4, abs=0.2)
        assert bounds["size"][0] < 50.0, "Giant GPUParticles3D should be excluded by default"
        assert bounds["bounds_truncated"] is False
        assert bounds["visited_nodes"] >= 150

        # 2. forward_axis="+x": front sees GREEN +X face, back sees RED -X face!
        front_blocks = _tool_blocks(
            await mcp.call_tool(
                "godot_set_view",
                {
                    "view_source": "detached_3d",
                    "camera_mode": "orbit_3d",
                    "target_path": "/root/Main3D/EastChar",
                    "preset": "front",
                    "forward_axis": "+x",
                    "distance": 4.0,
                    "auto_frame": False,
                    "width": 320,
                    "height": 180,
                    "capture": True,
                },
            )
        )
        front_img = _decode_image_block(front_blocks[0])
        rf, gf, bf = front_img.getpixel((160, 90))
        assert gf > 140 and gf > rf + 50, f"Expected green front (+X) face, got {(rf, gf, bf)}"

        back_blocks = _tool_blocks(
            await mcp.call_tool(
                "godot_set_view",
                {
                    "view_source": "detached_3d",
                    "camera_mode": "orbit_3d",
                    "target_path": "/root/Main3D/EastChar",
                    "preset": "back",
                    "forward_axis": "+x",
                    "distance": 4.0,
                    "auto_frame": False,
                    "width": 320,
                    "height": 180,
                    "capture": True,
                },
            )
        )
        back_img = _decode_image_block(back_blocks[0])
        rb, gb, bb = back_img.getpixel((160, 90))
        assert rb > 150 and gb < 60, f"Expected red back (-X) face, got {(rb, gb, bb)}"

        # 3. target_bone="Head" targets Skeleton3D bone at y=3.0.
        bone_res = json.loads(
            _tool_blocks(
                await mcp.call_tool(
                    "godot_set_view",
                    {
                        "view_source": "detached_3d",
                        "camera_mode": "orbit_3d",
                        "target_path": "/root/Main3D/EastChar",
                        "target_bone": "Head",
                        "preset": "front",
                        "pitch_deg": 0.0,
                        "distance": 2.0,
                    },
                )
            )[0].text
        )
        assert bone_res["camera_pose"]["position"][1] == pytest.approx(3.0, abs=0.15)
        assert bone_res["camera_pose"].get("target_bone") == "Head"

        # 4. 2D auto_frame on Sprite2D (200x100 at 500, 300).
        await mcp.call_tool("godot_reload_scene", {"scene_path": "res://main_2d.tscn"})
        res_2d = json.loads(
            _tool_blocks(
                await mcp.call_tool(
                    "godot_set_view",
                    {
                        "view_source": "detached_2d",
                        "camera_mode": "follow_2d",
                        "target_path": "/root/Main2D/Hero",
                        "auto_frame": True,
                        "width": 640,
                        "height": 360,
                    },
                )
            )[0].text
        )
        pose_2d = res_2d["camera_pose"]
        assert pose_2d["position"][0] == pytest.approx(500.0, abs=2.0)
        assert pose_2d["position"][1] == pytest.approx(300.0, abs=2.0)
        assert pose_2d["zoom"][0] > 1.5
        assert res_2d["auto_frame_bounds"]["size"][0] == pytest.approx(200.0, abs=2.0)
    finally:
        await mgr.stop()
        await web.stop()


@pytest.mark.asyncio
async def test_single_rpc_capture_burst_fullres_cache_and_export_clip(
    repo_root: Path,
    godot_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(monkeypatch, tmp_path, "motion")
    proj = _create_motion_project(repo_root, tmp_path, "motion_proj")

    fb = FrameRingBuffer()
    pg = PauseGate()
    mgr = GodotSessionManager(ServerConfig(), fb)
    web = ViewerWebServer(ServerConfig(viewer_port=0), mgr, fb, pg)
    await web.start()
    mcp = create_mcp_server(mgr, web, fb, pg)

    rpc_methods_called: list[str] = []
    orig_rpc_with_frames = mgr.rpc_with_frames

    async def _spy_rpc_with_frames(method: str, params: dict[str, Any] | None = None, timeout: float = 10.0) -> Any:
        rpc_methods_called.append(method)
        return await orig_rpc_with_frames(method, params, timeout=timeout)

    monkeypatch.setattr(mgr, "rpc_with_frames", _spy_rpc_with_frames)

    try:
        await mgr.launch(
            project_path=str(proj),
            scene="res://main.tscn",
            godot_path=str(godot_bin),
            headless=False,
        )

        # 1. godot_capture_burst executes in a SINGLE Godot RPC (view.capture_burst) with interval_ticks + track_nodes.
        rpc_methods_called.clear()
        burst_blocks = _tool_blocks(
            await mcp.call_tool(
                "godot_capture_burst",
                {
                    "count": 4,
                    "interval_ticks": 3,
                    "capture_sync": "exact_freeze",
                    "track_nodes": ["/root/Main/Mover"],
                },
            )
        )
        assert rpc_methods_called == ["view.capture_burst"], f"Expected 1 RPC view.capture_burst, got {rpc_methods_called}"
        assert len(burst_blocks) == 2
        assert burst_blocks[0].type == "image"
        burst_meta = json.loads(burst_blocks[1].text)
        assert burst_meta["frame_count"] == 4
        sim_ticks = [int(f["captured_sim_tick"]) for f in burst_meta["frames"]]
        assert sim_ticks[1] - sim_ticks[0] == 3
        assert sim_ticks[2] - sim_ticks[1] == 3
        assert all(
            "/root/Main/Mover" in f.get("telemetry", {}).get("tracked_nodes", {})
            for f in burst_meta["frames"]
        )

        # 2. Retrieve full-resolution frame #2 from cache with ZERO Godot RPCs!
        rpc_methods_called.clear()
        cached_blocks = _tool_blocks(
            await mcp.call_tool("godot_look", {"from_last_sequence_frame": 2})
        )
        assert rpc_methods_called == [], f"Expected 0 Godot RPCs for cached frame, got {rpc_methods_called}"
        assert len(cached_blocks) == 2
        assert cached_blocks[0].type == "image"
        cached_meta = json.loads(cached_blocks[1].text)
        assert cached_meta["from_cache"] is True
        assert cached_meta["frame_index"] == 2
        cached_img = _decode_image_block(cached_blocks[0])
        assert cached_img.size == (640, 360)

        # 3. Export animated WebP clip to disk without stuffing base64 into context!
        clip_path = tmp_path / "out_clip.webp"
        clip_blocks = _tool_blocks(
            await mcp.call_tool(
                "godot_look",
                {
                    "export_clip": {
                        "format": "webp",
                        "fps": 10,
                        "path": str(clip_path),
                    }
                },
            )
        )
        assert len(clip_blocks) == 1
        clip_meta = json.loads(clip_blocks[0].text)
        assert clip_meta["exported"] is True
        assert clip_meta["frame_count"] == 4
        assert clip_path.is_file() and clip_path.stat().st_size > 200
        with Image.open(clip_path) as anim_img:
            assert getattr(anim_img, "n_frames", 1) == 4
    finally:
        await mgr.stop()
        await web.stop()


def test_contact_sheet_always_includes_timestamp_with_custom_labels() -> None:
    buf = io.BytesIO()
    Image.new("RGB", (320, 180), (40, 60, 80)).save(buf, format="JPEG", quality=85)
    jb = buf.getvalue()
    frames = [
        Gav1Frame(1, 1000, 10, 320, 180, {"sim_tick": 10}, jb),
        Gav1Frame(2, 1250, 25, 320, 180, {"sim_tick": 25}, jb),
    ]
    from godot_livemcp.frame_buffer import format_tile_label

    lbl0 = format_tile_label(0, frames[0], 1000, "jump_start")
    lbl1 = format_tile_label(1, frames[1], 1000, "apex")
    assert "jump_start" in lbl0 and "t=10" in lbl0 and "+0.00s" in lbl0
    assert "apex" in lbl1 and "t=25" in lbl1 and "+0.25s" in lbl1

    sheet = stitch_contact_sheet(frames, ["jump_start", "apex"])
    assert len(sheet) > 500
