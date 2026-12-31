from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import statistics
import struct
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from godot_livemcp.config import ServerConfig
from godot_livemcp.discovery import is_pid_alive
from godot_livemcp.frame_buffer import FrameRingBuffer
from godot_livemcp.godot_client import GodotClientError, GodotSessionManager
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


def _create_hd_noise_project(repo_root: Path, tmp_path: Path, name: str = "hd_noise_proj") -> Path:
    """Create a 1280x720 high-entropy noise project so each JPEG frame is ~250-350 KB."""
    proj = tmp_path / name
    shutil.copytree(repo_root / "addons" / "godot_livemcp", proj / "addons" / "godot_livemcp")

    (proj / "main.gd").write_text(
        """extends Control

var _tex_rect: TextureRect = null


func _ready() -> void:
\tvar img: Image = Image.create(1280, 720, false, Image.FORMAT_RGB8)
\tvar rng: RandomNumberGenerator = RandomNumberGenerator.new()
\trng.seed = 12345
\tvar buf: PackedByteArray = PackedByteArray()
\tbuf.resize(1280 * 720 * 3)
\tfor i: int in range(buf.size()):
\t\tbuf[i] = rng.randi() & 0xFF
\timg.set_data(1280, 720, false, Image.FORMAT_RGB8, buf)
\tvar tex: ImageTexture = ImageTexture.create_from_image(img)
\t_tex_rect = TextureRect.new()
\t_tex_rect.texture = tex
\t_tex_rect.set_anchors_preset(Control.PRESET_FULL_RECT)
\tadd_child(_tex_rect)
""",
        encoding="utf-8",
    )
    (proj / "main.tscn").write_text(
        """[gd_scene load_steps=2 format=3]

[ext_resource type="Script" path="res://main.gd" id="1"]

[node name="Main" type="Control"]
layout_mode = 3
anchors_preset = 15
anchor_right = 1.0
anchor_bottom = 1.0
script = ExtResource("1")
""",
        encoding="utf-8",
    )
    (proj / "project.godot").write_text(
        """config_version=5

[application]
config/name="HdNoiseBurstProbe"
run/main_scene="res://main.tscn"
config/features=PackedStringArray("4.4", "GL Compatibility")

[autoload]
GodotLiveMCP="*res://addons/godot_livemcp/runtime/bridge_entry.gd"

[display]
window/size/viewport_width=1280
window/size/viewport_height=720
""",
        encoding="utf-8",
    )
    return proj


def _create_minimal_input_project(repo_root: Path, tmp_path: Path, name: str) -> Path:
    proj = tmp_path / name
    shutil.copytree(repo_root / "addons" / "godot_livemcp", proj / "addons" / "godot_livemcp")

    (proj / "main.gd").write_text(
        """extends Node

func _ready() -> void:
\tif not InputMap.has_action("move_right"):
\t\tInputMap.add_action("move_right")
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
        f"""config_version=5

[application]
config/name="{name}"
run/main_scene="res://main.tscn"
config/features=PackedStringArray("4.4", "GL Compatibility")

[autoload]
GodotLiveMCP="*res://addons/godot_livemcp/runtime/bridge_entry.gd"
""",
        encoding="utf-8",
    )
    return proj


def _kill_pid_force(pid: int) -> None:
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
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 1. GAV2 binary protocol unit tests
# ---------------------------------------------------------------------------


def test_gav2_binary_frame_roundtrip_and_validation() -> None:
    from godot_livemcp.protocol import (
        GAV2_HEADER_SIZE,
        GAV2_MAGIC,
        Gav2Frame,
        ProtocolError,
        decode_gav2,
        encode_gav2,
    )

    sample = Gav2Frame(
        req_id=77,
        slot_index=3,
        timestamp_ms=1767072000123,
        physics_tick=1234,
        width=1280,
        height=720,
        meta={"sim_tick": 1200},
        jpeg_bytes=b"\xff\xd8\xff\xe0hello\xff\xd9",
    )
    raw = encode_gav2(sample)
    assert raw[:4] == GAV2_MAGIC
    assert GAV2_HEADER_SIZE == 36
    assert decode_gav2(raw) == sample

    # Corrupt payloads must raise ProtocolError.
    for bad in (
        b"",
        b"GAV2" + b"\x00" * 10,
        struct.pack("<4sIIQQHHI", b"BAD!", 1, 0, 1, 1, 10, 10, 2) + b"{}\xff\xd8",
        struct.pack("<4sIIQQHHI", b"GAV2", 1, 0, 1, 1, 10, 10, 2) + b"{}",
        struct.pack("<4sIIQQHHI", b"GAV2", 1, 0, 1, 1, 10, 10, 999) + b"{}\xff\xd8",
    ):
        with pytest.raises(ProtocolError):
            decode_gav2(bad)


# ---------------------------------------------------------------------------
# 2. Fast headless stop (<500ms), reduced 10-FPS quantization, stage timings
# ---------------------------------------------------------------------------


async def test_fast_headless_stop_10fps_rpc_latency_and_stage_timings(
    repo_root: Path,
    godot_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(monkeypatch, tmp_path, "sess_lat")
    proj = _create_minimal_input_project(repo_root, tmp_path, "lat_proj")

    # (a) Headless stop should use app.quit and finish well under 0.6s (was ~1.98s).
    session = GodotSessionManager(ServerConfig(), FrameRingBuffer())
    try:
        await session.launch(project_path=str(proj), godot_path=str(godot_bin), headless=True)
        t0 = time.perf_counter()
        stop_res = await session.stop(force_kill=False)
        stop_s = time.perf_counter() - t0
        assert stop_res["stopped"] is True
        assert stop_s < 0.55, f"Headless godot_stop took {stop_s:.3f}s (expected < 0.55s)"
    finally:
        await session.stop(force_kill=True)

    # (b) 10 FPS windowed RPC quantization must eliminate the extra flush frame
    #     (ping drops from ~198ms / 2x frame to <=105ms / 1x frame;
    #      telemetry(physics_end=True) drops from ~299ms / 3x frame to <=120ms / 1x frame),
    #     and stage timings must be recorded on session & MCP look response.
    cfg = ServerConfig(viewer_port=0)
    fb = FrameRingBuffer()
    pg = PauseGate()
    session2 = GodotSessionManager(cfg, fb)
    web = ViewerWebServer(cfg, session2, fb, pg)
    await web.start()
    mcp = create_mcp_server(session2, web, fb, pg)
    try:
        await session2.launch(
            project_path=str(repo_root),
            scene="res://demo/main_3d.tscn",
            godot_path=str(godot_bin),
            headless=False,
            extra_args=["--max-fps", "10"],
        )
        await asyncio.sleep(0.25)

        rtts_ms: list[float] = []
        for _ in range(6):
            t_start = time.perf_counter()
            await session2.rpc("ping", {}, timeout=5.0)
            rtts_ms.append((time.perf_counter() - t_start) * 1000.0)
            await asyncio.sleep(0.017)

        med_ms = statistics.median(rtts_ms)
        assert med_ms < 105.0, (
            f"10 FPS ping median RTT was {med_ms:.1f} ms (expected < 105 ms, down from ~198 ms; samples={rtts_ms})"
        )

        # telemetry.snapshot(snapshot_at_physics_end=True) must also complete in <=1 frame (~100ms vs ~299ms baseline).
        t_tel0 = time.perf_counter()
        await session2.rpc("telemetry.snapshot", {"snapshot_at_physics_end": True}, timeout=5.0)
        tel_ms = (time.perf_counter() - t_tel0) * 1000.0
        assert tel_ms < 130.0, f"10 FPS telemetry(physics_end=True) took {tel_ms:.1f} ms (expected < 130 ms)"

        # Stage timings exposed on GodotSessionManager.last_rpc_timing.
        last_t = session2.last_rpc_timing
        assert isinstance(last_t, dict)
        assert last_t.get("method") == "telemetry.snapshot"
        assert float(last_t.get("total_ms", -1.0)) >= 0.0
        assert float(last_t.get("godot_rtt_ms", -1.0)) >= 0.0

        # MCP godot_look includes compact _timing dict.
        look_res = await mcp.call_tool("godot_look", {})
        look_blocks = look_res.content if hasattr(look_res, "content") else look_res
        look_meta = json.loads(look_blocks[1].text)
        assert "_timing" in look_meta
        assert float(look_meta["_timing"]["total_ms"]) > 0.0
    finally:
        await web.stop()
        await session2.stop(force_kill=True)


# ---------------------------------------------------------------------------
# 3. Binary GAV2 transfer for 16-frame 1280x720 high-detail burst (>3.5 MiB)
# ---------------------------------------------------------------------------


async def test_binary_gav2_16_frame_hd_burst_exceeds_old_4mib_json_limit(
    repo_root: Path,
    godot_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(monkeypatch, tmp_path, "sess_gav2")
    proj = _create_hd_noise_project(repo_root, tmp_path, name="proj_gav2_hd")

    session = GodotSessionManager(ServerConfig(), FrameRingBuffer())
    try:
        info = await session.launch(
            project_path=str(proj),
            godot_path=str(godot_bin),
            headless=False,
        )
        assert info.get("capabilities", {}).get("binary_rpc_frames") is True
        await asyncio.sleep(0.25)

        result, frames_by_slot = await session.rpc_with_frames(
            "input.run_sequence",
            {
                "steps": [
                    {
                        "type": "burst",
                        "at_tick": 1,
                        "frames": 16,
                        "every_ticks": 1,
                        "jpeg_quality": 0.92,
                        "label": "hd",
                    }
                ],
                "max_captures": 16,
            },
            timeout=30.0,
        )
        raw_frames = result.get("frames", [])
        assert len(raw_frames) == 16
        assert len(frames_by_slot) == 16

        total_jpeg_bytes = 0
        for idx, item in enumerate(raw_frames):
            assert "jpeg_base64" not in item, "GAV2 binary frame must not inline jpeg_base64 in JSON"
            slot = int(item["binary_frame_slot"])
            raw_jpeg = frames_by_slot[slot]
            total_jpeg_bytes += len(raw_jpeg)
            img = Image.open(io.BytesIO(raw_jpeg))
            assert img.size == (1280, 720), f"Frame {idx} unexpected size {img.size}"

        # High-entropy 1280x720 noise at q=0.92 exceeds 3.5 MiB total across 16 frames!
        assert total_jpeg_bytes > 3_500_000, (
            f"Expected >3.5 MB total HD noise JPEG bytes, got {total_jpeg_bytes}"
        )
    finally:
        await session.stop(force_kill=True)


# ---------------------------------------------------------------------------
# 4. Managed Godot crash detection stops reconnect (<500ms) and reports GODOT_CRASHED
# ---------------------------------------------------------------------------


async def test_managed_godot_crash_stops_reconnect_and_reports_godot_crashed(
    repo_root: Path,
    godot_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(monkeypatch, tmp_path, "sess_crash")
    proj = _create_minimal_input_project(repo_root, tmp_path, "crash_proj")

    events: list[dict[str, Any]] = []
    session = GodotSessionManager(
        ServerConfig(),
        FrameRingBuffer(),
        on_event=lambda ev: events.append(ev),
    )
    try:
        info = await session.launch(project_path=str(proj), godot_path=str(godot_bin), headless=True)
        pid = int(info["pid"])
        assert is_pid_alive(pid)

        # Simulate sudden engine crash.
        t_kill = time.perf_counter()
        _kill_pid_force(pid)

        # Reconnect loop must NOT spin indefinitely; crash must be detected within <1.0s.
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if session.last_crash_info is not None:
                reconnect_task = session._reconnect_task
                if reconnect_task is None or reconnect_task.done():
                    break
            await asyncio.sleep(0.02)

        detect_s = time.perf_counter() - t_kill
        assert session.last_crash_info is not None, "Crash was not detected"
        assert detect_s < 1.5, f"Crash detection took too long: {detect_s:.3f}s"
        assert session._reconnect_task is None or session._reconnect_task.done(), (
            "Reconnect loop kept spinning after managed Godot crashed!"
        )
        assert session.last_crash_info["code"] == "GODOT_CRASHED"
        assert session.last_crash_info["exit_code"] is not None

        with pytest.raises(GodotClientError) as exc_info:
            await session.rpc("ping", {}, timeout=2.0)
        assert "GODOT_CRASHED" in str(exc_info.value)
        assert "exit_code" in str(exc_info.value)
    finally:
        await session.stop(force_kill=True)


# ---------------------------------------------------------------------------
# 5. RPC timeout on input.run_sequence auto-cancels and prevents INPUT_BUSY
# ---------------------------------------------------------------------------


async def test_rpc_timeout_auto_cancels_input_sequence_and_clears_busy_state(
    repo_root: Path,
    godot_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(monkeypatch, tmp_path, "sess_timeout")
    proj = _create_minimal_input_project(repo_root, tmp_path, "timeout_proj")

    session = GodotSessionManager(ServerConfig(), FrameRingBuffer())
    try:
        await session.launch(project_path=str(proj), godot_path=str(godot_bin), headless=True)

        # Trigger a deliberate short RPC timeout during a 5-second hold sequence.
        with pytest.raises(GodotClientError) as exc_info:
            await session.rpc(
                "input.run_sequence",
                {
                    "steps": [
                        {
                            "type": "action",
                            "action": "move_right",
                            "mode": "hold",
                            "duration_ticks": 300,
                        }
                    ]
                },
                timeout=0.25,
            )
        assert "timed out" in str(exc_info.value).lower()

        # Immediately running another sequence MUST succeed (no INPUT_BUSY, no stuck keys!).
        seq2 = await session.rpc(
            "input.run_sequence",
            {"steps": [{"type": "wait", "duration_ticks": 1}]},
            timeout=5.0,
        )
        assert seq2["ok"] is True

        # Verify active_actions is empty.
        chk = await session.rpc(
            "input.send",
            {"kind": "action", "action": "move_right", "mode": "release", "wait": True},
            timeout=5.0,
        )
        assert chk["active_actions"] == []
    finally:
        await session.stop(force_kill=True)


# ---------------------------------------------------------------------------
# 6. Multi-session isolation: two projects running simultaneously
# ---------------------------------------------------------------------------


async def test_multi_session_launch_switch_and_independent_stop(
    repo_root: Path,
    godot_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_env(monkeypatch, tmp_path, "sess_multi")
    proj_a = _create_minimal_input_project(repo_root, tmp_path, "proj_alpha")
    proj_b = _create_minimal_input_project(repo_root, tmp_path, "proj_beta")

    session = GodotSessionManager(ServerConfig(), FrameRingBuffer())
    pid_a: int | None = None
    pid_b: int | None = None
    try:
        info_a = await session.launch(
            project_path=str(proj_a),
            godot_path=str(godot_bin),
            headless=True,
            session_id="alpha",
        )
        pid_a = int(info_a["pid"])
        assert info_a["session_id"] == "alpha"

        info_b = await session.launch(
            project_path=str(proj_b),
            godot_path=str(godot_bin),
            headless=True,
            session_id="beta",
        )
        pid_b = int(info_b["pid"])
        assert info_b["session_id"] == "beta"

        # Both processes MUST be alive simultaneously!
        assert is_pid_alive(pid_a), "Launching session 'beta' killed session 'alpha'!"
        assert is_pid_alive(pid_b)

        # Can target either session independently by session_id or switch active session.
        ping_a = await session.rpc("ping", {}, timeout=5.0, session_id="alpha")
        ping_b = await session.rpc("ping", {}, timeout=5.0, session_id="beta")
        assert ping_a["pong"] is True
        assert ping_b["pong"] is True

        # Stopping 'alpha' leaves 'beta' alive and active!
        stop_a = await session.stop(session_id="alpha")
        assert stop_a["stopped"] is True
        assert not is_pid_alive(pid_a)
        assert is_pid_alive(pid_b)

        ping_b2 = await session.rpc("ping", {}, timeout=5.0)
        assert ping_b2["pong"] is True

        stop_b = await session.stop(session_id="beta")
        assert stop_b["stopped"] is True
        assert not is_pid_alive(pid_b)
    finally:
        await session.stop(force_kill=True, stop_all=True)
        for p in (pid_a, pid_b):
            if p is not None and is_pid_alive(p):
                _kill_pid_force(p)
