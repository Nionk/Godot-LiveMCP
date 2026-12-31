from __future__ import annotations

import asyncio
import io
import shutil
import statistics
import time
from pathlib import Path

import pytest
from PIL import Image

from godot_livemcp.config import ServerConfig
from godot_livemcp.frame_buffer import FrameRingBuffer
from godot_livemcp.godot_client import GodotClientError, GodotSessionManager


def _isolate_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, subdir: str) -> None:
    sdir = tmp_path / subdir
    sdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("LOCALAPPDATA", str(sdir))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(sdir))
    monkeypatch.setenv("HOME", str(sdir))
    monkeypatch.delenv("GODOT_LIVEMCP_DISABLE", raising=False)


def _create_color_box_project(
    repo_root: Path,
    tmp_path: Path,
    name: str,
    *,
    vsync_disabled: bool = False,
    cube_count: int = 1,
) -> Path:
    proj = tmp_path / name
    shutil.copytree(repo_root / "addons" / "godot_livemcp", proj / "addons" / "godot_livemcp")

    (proj / "main.gd").write_text(
        f"""extends Node3D

var _cubes: Array[MeshInstance3D] = []


func _ready() -> void:
\tvar env_node: WorldEnvironment = WorldEnvironment.new()
\tvar env: Environment = Environment.new()
\tenv.background_mode = Environment.BG_COLOR
\tenv.background_color = Color(0.05, 0.15, 0.85)
\tenv_node.environment = env
\tadd_child(env_node)

\tvar mat: StandardMaterial3D = StandardMaterial3D.new()
\tmat.shading_mode = BaseMaterial3D.SHADING_MODE_UNSHADED
\tmat.albedo_color = Color(0.1, 0.9, 0.15)

\tvar count: int = {cube_count}
\tfor i: int in range(count):
\t\tvar mi: MeshInstance3D = MeshInstance3D.new()
\t\tmi.name = "Box" if i == 0 else "Box%d" % i
\t\tvar bm: BoxMesh = BoxMesh.new()
\t\tbm.size = Vector3(2.0, 2.0, 2.0) if count == 1 else Vector3(0.7, 0.7, 0.7)
\t\tmi.mesh = bm
\t\tmi.material_override = mat
\t\tif count > 1:
\t\t\tvar angle: float = TAU * float(i) / float(count)
\t\t\tmi.position = Vector3(cos(angle) * 2.5, sin(angle) * 1.2, 0.0)
\t\tadd_child(mi)
\t\t_cubes.append(mi)

\tvar cam: Camera3D = Camera3D.new()
\tcam.name = "Camera3D"
\tcam.position = Vector3(0.0, 0.0, 4.5)
\tcam.current = true
\tadd_child(cam)


func _process(delta: float) -> void:
\tif _cubes.size() > 1:
\t\tfor c: MeshInstance3D in _cubes:
\t\t\tc.rotate_y(delta * 1.5)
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
    vsync_line = "window/vsync/vsync_mode=0\n" if vsync_disabled else ""
    (proj / "project.godot").write_text(
        f"""config_version=5

[application]
config/name="RendererMatrixProbe"
run/main_scene="res://main.tscn"
config/features=PackedStringArray("4.4", "GL Compatibility")

[autoload]
GodotLiveMCP="*res://addons/godot_livemcp/runtime/bridge_entry.gd"

[display]
window/size/viewport_width=640
window/size/viewport_height=360
{vsync_line}
""",
        encoding="utf-8",
    )
    return proj


def _assert_green_center_and_blue_corner(jpeg_bytes: bytes, label: str) -> None:
    assert len(jpeg_bytes) > 500, f"{label}: JPEG unexpectedly tiny ({len(jpeg_bytes)} bytes)"
    img = Image.open(io.BytesIO(jpeg_bytes)).convert("RGB")
    w, h = img.size
    assert w >= 160 and h >= 120, f"{label}: unexpected dimensions {w}x{h}"
    cx, cy = w // 2, h // 2
    r_c, g_c, b_c = img.getpixel((cx, cy))
    assert g_c > 120 and g_c > r_c + 40 and g_c > b_c + 40, (
        f"{label}: expected green center box, got RGB=({r_c}, {g_c}, {b_c})"
    )
    r_bg, g_bg, b_bg = img.getpixel((10, 10))
    assert b_bg > 110 and b_bg > r_bg + 40, (
        f"{label}: expected blue background at corner, got RGB=({r_bg}, {g_bg}, {b_bg})"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("renderer", ["gl_compatibility", "forward_plus", "mobile", "headless"])
async def test_capture_across_all_renderers_gl_forward_mobile_headless(
    renderer: str,
    repo_root: Path,
    godot_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(monkeypatch, tmp_path, f"rend_{renderer}")
    proj = _create_color_box_project(repo_root, tmp_path, f"rend_proj_{renderer}")

    fb = FrameRingBuffer()
    mgr = GodotSessionManager(ServerConfig(), fb)
    try:
        if renderer == "headless":
            info = await mgr.launch(
                project_path=str(proj),
                scene="res://main.tscn",
                godot_path=str(godot_bin),
                headless=True,
            )
            assert info["capabilities"]["async_readback"] is False
            with pytest.raises(GodotClientError) as exc_info:
                await mgr.rpc("view.capture_once", {}, timeout=5.0)
            assert exc_info.value.code == -32020
            return

        info = await mgr.launch(
            project_path=str(proj),
            scene="res://main.tscn",
            godot_path=str(godot_bin),
            headless=False,
            extra_args=["--rendering-method", renderer],
        )
        expected_async = renderer in ("forward_plus", "mobile")
        assert info["capabilities"]["async_readback"] is expected_async

        # 1. Capture main viewport (must use async RD readback on forward_plus/mobile).
        main_res, main_frames = await mgr.rpc_with_frames(
            "view.capture_once",
            {"jpeg_quality": 0.9, "capture_sync": "exact_freeze"},
            timeout=10.0,
        )
        slot = main_res.get("binary_frame_slot")
        assert isinstance(slot, int) and slot in main_frames
        _assert_green_center_and_blue_corner(main_frames[slot], f"{renderer}/main")
        if expected_async:
            assert main_res.get("meta", {}).get("readback_mode") == "rd_async"

        # 2. Capture detached_3d viewport looking at the green box.
        det_res, det_frames = await mgr.rpc_with_frames(
            "view.capture_once",
            {
                "jpeg_quality": 0.9,
                "capture_sync": "exact_freeze",
                "view_override": {
                    "view_source": "detached_3d",
                    "camera_mode": "free_3d",
                    "position": [0.0, 0.0, 4.5],
                    "look_at": [0.0, 0.0, 0.0],
                    "width": 640,
                    "height": 360,
                },
            },
            timeout=10.0,
        )
        dslot = det_res.get("binary_frame_slot")
        assert isinstance(dslot, int) and dslot in det_frames
        _assert_green_center_and_blue_corner(det_frames[dslot], f"{renderer}/detached_3d")
    finally:
        await mgr.stop()


@pytest.mark.asyncio
async def test_detached_stream_uses_cadence_update_once(
    repo_root: Path,
    godot_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(monkeypatch, tmp_path, "stream_cadence")
    proj = _create_color_box_project(
        repo_root,
        tmp_path,
        "stream_cadence_proj",
        vsync_disabled=True,
        cube_count=12,
    )

    fb = FrameRingBuffer()
    mgr = GodotSessionManager(ServerConfig(), fb)
    try:
        await mgr.launch(
            project_path=str(proj),
            scene="res://main.tscn",
            godot_path=str(godot_bin),
            headless=False,
        )
        await mgr.rpc(
            "view.set_config",
            {
                "view_source": "detached_3d",
                "camera_mode": "free_3d",
                "position": [0.0, 0.0, 6.0],
                "look_at": [0.0, 0.0, 0.0],
                "width": 640,
                "height": 360,
            },
            timeout=5.0,
        )
        # Measure baseline draw calls while idle.
        await asyncio.sleep(0.2)
        idle_tel = await mgr.rpc("telemetry.snapshot", {"include_performance": True, "include_custom": False}, timeout=5.0)
        idle_draws = float(idle_tel["performance"]["RENDER_TOTAL_DRAW_CALLS_IN_FRAME"])

        # Enable 10 FPS detached_3d stream.
        await mgr.rpc("stream.set_enabled", {"enabled": True, "fps": 10, "jpeg_quality": 0.75}, timeout=5.0)
        t0 = time.monotonic()
        await asyncio.sleep(0.8)
        elapsed = time.monotonic() - t0
        stream_status = await mgr.rpc("stream.set_enabled", {"enabled": False}, timeout=5.0)

        # Verify stream delivered frames at ~10 FPS AND SubViewport was NOT rendered on every game frame.
        latest = fb.latest()
        assert latest is not None
        assert latest.width == 640 and latest.height == 360
        subvp_renders = int(stream_status.get("subviewport_renders", -1))
        assert subvp_renders > 0, f"Expected subviewport_renders counter > 0, got {stream_status}"
        # At 10 FPS for ~0.8s, SubViewport should render ~8-14 times, NOT hundreds of times!
        max_expected_renders = int(elapsed * 20.0) + 6
        assert subvp_renders <= max_expected_renders, (
            f"SubViewport rendered {subvp_renders} times in {elapsed:.2f}s at 10 FPS stream "
            f"(limit {max_expected_renders}); UPDATE_ALWAYS may still be active"
        )
        assert idle_draws >= 1.0
    finally:
        await mgr.stop()
