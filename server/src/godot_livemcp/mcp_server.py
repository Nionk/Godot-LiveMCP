from __future__ import annotations

import asyncio
import base64
import json
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import TextContent
from pydantic import BaseModel, ConfigDict, Field

from godot_livemcp import __version__
from godot_livemcp.config import GodotNotFoundError
from godot_livemcp.discovery import SessionManifest, list_live_sessions
from godot_livemcp.frame_buffer import (
    FrameRingBuffer,
    SequenceFrameCache,
    export_clip as render_clip_bytes,
    stitch_contact_sheet,
)
from godot_livemcp.godot_client import (
    GodotClientError,
    GodotRpcError,
    GodotSessionManager,
)
from godot_livemcp.pause_gate import PauseGate
from godot_livemcp.protocol import Gav1Frame
from godot_livemcp.traces import ExperimentTraceStore
from godot_livemcp.web_server import ViewerWebServer

ViewSource = Literal["main", "detached_3d", "detached_2d"]
CameraMode = Literal["game_camera", "free_3d", "orbit_3d", "free_2d", "follow_2d"]
OrbitPreset = Literal[
    "front",
    "back",
    "side_right",
    "side_left",
    "top",
    "three_quarter",
    "low_angle",
]
ProjectionMode = Literal["perspective", "orthogonal"]
AspectPreset = Literal[
    "landscape_sd",
    "landscape_md",
    "landscape_hd",
    "portrait_md",
    "portrait_hd",
    "square",
]
InputKind = Literal[
    "action",
    "key",
    "mouse_move",
    "mouse_button",
    "mouse_click",
    "mouse_drag",
    "mouse_wheel",
]
InputMode = Literal["press", "release", "tap", "hold", "double_tap"]
SequenceStepType = Literal[
    "action",
    "key",
    "mouse_move",
    "mouse_button",
    "mouse_click",
    "mouse_drag",
    "mouse_wheel",
    "capture",
    "burst",
    "marker",
    "wait",
]
_ORBIT_PRESET_SET = frozenset(
    {"front", "back", "side_right", "side_left", "top", "three_quarter", "low_angle"}
)
TelemetryRecordMode = Literal["none", "on_capture", "per_tick"]
TelemetryDiffMode = Literal["full", "delta"]
CaptureSyncMode = Literal["exact_freeze", "best_effort"]
InspectScope = Literal["script", "transform", "all"]
AvoidOcclusionMode = Literal["off", "pull_in", "reposition"]
ForwardAxis = Literal["-z", "+z", "+x", "-x", "velocity"]
TimeCommand = Literal["pause", "resume", "set_time_scale", "step_ticks"]
PhysicsSpace = Literal["3d", "2d"]
PhysicsQueryType = Literal["raycast", "sphere", "circle"]
LogLevel = Literal["all", "info", "warning", "error"]


class SequenceStep(BaseModel):
    """Scheduled step inside godot_run_sequence."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    type: SequenceStepType | None = None
    at_tick: int | None = Field(default=None, ge=0)
    delay_ms: int | float | None = Field(default=None, ge=0)
    action: str | None = None
    key: str | None = None
    mode: InputMode | None = None
    strength: float | None = Field(default=None, ge=0.0, le=1.0)
    duration_ticks: int | None = Field(default=None, ge=1, le=6000)
    duration_ms: int | None = Field(default=None, ge=1, le=120000)
    position: list[float] | None = None
    norm_pos: list[float] | None = None
    world_pos: list[float] | None = None
    from_pos: list[float] | None = Field(default=None, alias="from")
    to: list[float] | None = None
    delta: list[float] | None = None
    button: str | int | None = None
    warp_mouse: bool | None = None
    label: str | None = None
    frames: int | None = Field(default=None, ge=1, le=16)
    every_ticks: int | None = Field(default=None, ge=1, le=600)
    view_override: dict[str, Any] | None = None
    jpeg_quality: float | None = Field(default=None, ge=0.3, le=0.95)


def _estimate_sequence_timeout(steps: list[dict[str, Any]], base_timeout: float = 30.0) -> float:
    max_tick = 0
    cursor_tick = 0
    cursor_ms = 0.0
    max_ms = 0.0
    for step in steps:
        st = str(step.get("type") or step.get("kind") or "")
        at_tick = step.get("at_tick")
        delay_ms = step.get("delay_ms")
        if isinstance(at_tick, (int, float)):
            cursor_tick = max(0, int(at_tick))
            max_tick = max(max_tick, cursor_tick)
        elif isinstance(delay_ms, (int, float)):
            cursor_ms += max(0.0, float(delay_ms))
            max_ms = max(max_ms, cursor_ms)
        dur_ticks = step.get("duration_ticks")
        dur_ms = step.get("duration_ms")
        if isinstance(dur_ticks, (int, float)):
            if st == "wait":
                cursor_tick += max(0, int(dur_ticks))
                max_tick = max(max_tick, cursor_tick)
            else:
                max_tick = max(max_tick, cursor_tick + max(0, int(dur_ticks)))
        if isinstance(dur_ms, (int, float)):
            if st == "wait":
                cursor_ms += max(0.0, float(dur_ms))
                max_ms = max(max_ms, cursor_ms)
            else:
                max_ms = max(max_ms, cursor_ms + max(0.0, float(dur_ms)))
        if st == "burst":
            cnt = int(step.get("frames") or step.get("count") or 4)
            stride = int(step.get("every_ticks") or step.get("interval_ticks") or 2)
            max_tick = max(max_tick, cursor_tick + cnt * stride)
    est_s = max(max_tick / 30.0, max_ms / 1000.0)
    return min(180.0, max(base_timeout, est_s + 15.0))


async def _collect_bootstrap(session: Any, pause_gate: PauseGate) -> dict[str, Any]:
    actions, tree, ping = await asyncio.gather(
        session.rpc("input.list_actions", {}, timeout=5.0),
        session.rpc("telemetry.scene_tree", {"root_path": "/root", "max_depth": 3, "compact": True}, timeout=5.0),
        session.rpc("ping", {}, timeout=5.0),
    )
    sim_paused = bool(ping.get("sim_paused", ping.get("paused", False))) if isinstance(ping, dict) else False
    return {
        "actions": actions,
        "scene_tree": tree,
        "sim_tick": ping.get("sim_tick") if isinstance(ping, dict) else None,
        "engine_physics_tick": ping.get("engine_physics_tick") if isinstance(ping, dict) else None,
        "render_frame": ping.get("render_frame") if isinstance(ping, dict) else None,
        "sim_paused": sim_paused,
        "paused": sim_paused,
        "agent_paused": pause_gate.paused,
    }


def _format_tool_error(exc: Exception) -> str:
    if isinstance(exc, GodotRpcError):
        base = f"[{exc.code}] {exc.message}"
        if isinstance(exc.data, dict):
            extra = {k: v for k, v in exc.data.items() if k != "code"}
            if extra:
                return f"{base} ({json.dumps(extra, separators=(',', ':'))})"
        return base
    return str(exc)


def _burst_grid_dimensions(count: int) -> tuple[int, int]:
    if count <= 1:
        return 1, 1
    if count == 2:
        return 2, 1
    if count <= 4:
        return 2, 2
    if count <= 6:
        return 3, 2
    if count <= 9:
        return 3, 3
    if count <= 12:
        return 4, 3
    return 4, 4


def _normalize_multi_views(
    views: list[str | dict[str, Any]],
    base_override: dict[str, Any],
) -> list[dict[str, Any]]:
    if not views or len(views) > 4:
        raise ValueError("'views' must contain between 1 and 4 entries")
    normalized: list[dict[str, Any]] = []
    for idx, entry in enumerate(views):
        spec = dict(base_override)
        if isinstance(entry, str):
            name = entry.strip()
            if name == "main":
                spec["view_source"] = "main"
                spec["camera_mode"] = "game_camera"
                spec.pop("preset", None)
                spec["label"] = "main"
            elif name in _ORBIT_PRESET_SET:
                spec["view_source"] = "detached_3d"
                spec["camera_mode"] = "orbit_3d"
                spec["preset"] = name
                spec["label"] = name
            else:
                raise ValueError(
                    f"Unsupported view preset {entry!r} at views[{idx}] "
                    "(expected 'main', an orbit preset name, or a view_override dict)"
                )
        elif isinstance(entry, dict):
            spec.update(entry)
            if not spec.get("label"):
                spec["label"] = str(
                    spec.get("preset") or spec.get("view_source") or f"view_{idx + 1}"
                )
        else:
            raise ValueError(f"views[{idx}] must be a preset name string or view_override dict")
        normalized.append(spec)
    return normalized


def _format_process_logs(
    raw_entries: list[dict[str, Any]],
    since_id: int,
    level: str,
    limit: int,
    contains: str = "",
) -> tuple[int, list[dict[str, Any]], dict[str, int]]:
    needle = (contains or "").strip().lower()
    matched_search = [
        entry
        for entry in raw_entries
        if not needle or needle in str(entry.get("message", "")).lower()
    ]
    counts: dict[str, int] = {"info": 0, "warning": 0, "error": 0}
    for entry in matched_search:
        lvl = str(entry.get("level", "info")).lower()
        if lvl in counts:
            counts[lvl] += 1

    filtered = [
        entry
        for entry in matched_search
        if level == "all" or str(entry.get("level", "")).lower() == level
    ]
    last_id = max((int(entry.get("id", 0)) for entry in raw_entries), default=since_id)
    if len(filtered) > limit:
        if since_id > 0:
            selected = filtered[:limit]
            last_id = int(selected[-1]["id"])
        else:
            selected = filtered[-limit:]
    else:
        selected = filtered

    formatted: list[dict[str, Any]] = [
        {
            "id": int(entry.get("id", 0)),
            "timestamp_ms": int(entry.get("timestamp_ms", 0)),
            "level": str(entry.get("level", "info")),
            "message": str(entry.get("message", "")),
            "function": "",
            "file": "",
            "line": 0,
            "backtrace": "",
            "stream": str(entry.get("stream", "process")),
        }
        for entry in selected
    ]
    return last_id, formatted, counts


def _sanitize_viewer_url(raw_url: str | None) -> str | None:
    if not isinstance(raw_url, str) or not raw_url.strip():
        return None
    cleaned = raw_url.strip().split("?", 1)[0].split("#", 1)[0]
    return cleaned or None


def _serialize_session(manifest: SessionManifest) -> dict[str, Any]:
    # Never expose the Godot session auth token or viewer token over MCP tool outputs.
    return {
        "pid": manifest.pid,
        "port": manifest.port,
        "project_name": manifest.project_name,
        "project_path": manifest.project_path,
        "godot_version": manifest.godot_version,
        "renderer": manifest.renderer,
        "headless": manifest.headless,
        "status": manifest.status,
        "connected_client_name": manifest.connected_client_name,
        "viewer_url": _sanitize_viewer_url(manifest.viewer_url),
        "started_at_ms": manifest.started_at_ms,
        "updated_at_ms": manifest.updated_at_ms,
    }


def _summarize_args(params: dict[str, Any]) -> str:
    parts: list[str] = []
    for key, val in params.items():
        if val is None or val == "" or val == []:
            continue
        if "token" in key.lower():
            continue
        if isinstance(val, (dict, list)):
            raw = json.dumps(val, separators=(",", ":"))
            if len(raw) > 48:
                raw = raw[:45] + "..."
            parts.append(f"{key}={raw}")
        else:
            text = str(val)
            if len(text) > 48:
                text = text[:45] + "..."
            parts.append(f"{key}={text}")
    return ", ".join(parts)[:200]


class _ActivityTracker:
    __slots__ = ("status", "timing")

    def __init__(self) -> None:
        self.status = "ok"
        self.timing: dict[str, Any] | None = None


async def _rpc_with_frames(
    session: Any,
    method: str,
    params: dict[str, Any] | None = None,
    timeout: float = 10.0,
) -> tuple[dict[str, Any], dict[int, bytes]]:
    fn = getattr(session, "rpc_with_frames", None)
    if callable(fn):
        return await fn(method, params, timeout=timeout)
    res = await session.rpc(method, params, timeout=timeout)
    return res, {}


def _extract_jpeg_bytes(item: dict[str, Any], frames_by_slot: dict[int, bytes]) -> bytes | None:
    slot = item.get("binary_frame_slot")
    if isinstance(slot, int) and slot in frames_by_slot:
        return frames_by_slot[slot]
    jpeg_b64 = item.get("jpeg_base64")
    if isinstance(jpeg_b64, str) and jpeg_b64:
        return base64.b64decode(jpeg_b64)
    return None


MCP_SERVER_INSTRUCTIONS = """Godot LiveMCP controls and observes a running Godot 4.4+ game over localhost WebSocket with an optional human Live Web Viewer.

Recommended workflow:
1. Connect or launch: call godot_list_sessions first to see if the user already started the game from the Godot Editor (F5). If a matching session exists, call godot_connect; otherwise call godot_launch with the project path (use headless=false for visual inspection or headless=true for fast logic/telemetry checks).
2. Human oversight: call godot_open_viewer when the user wants to watch live, peek from another camera angle, or pause agent control.
3. Discover controls and state: call godot_list_actions, godot_scene_tree, and godot_telemetry before injecting input.
4. Observe efficiently: use godot_set_view for detached_3d (free_3d or orbit_3d with Godot -Z forward presets: front looks at the -Z face, back sits behind at +Z, side_right at +X, side_left at -X, top, three_quarter front-right, low_angle front-low; adjustable distance, fov, and auto_frame=true to frame any target AABB), detached_2d (free_2d/follow_2d, zoom), or aspect_preset (landscape_md, portrait_md 9:16, square). Use godot_look(views=["front", "side_right", "top", "three_quarter"], view_override=...) to capture 2..4 angles on the same frozen tick as one contact sheet. Prefer godot_run_sequence with burst/marker steps, track_nodes, capture_interval_ticks, pause_after=true, and record_telemetry="on_capture" or "per_tick" rather than many single godot_look calls.
5. Deterministic debugging and A/B resets: use godot_reload_scene to reset the current scene (or switch to a safe res://*.tscn) cleanly between runs without enabling godot_call_method; use godot_time_control (pause, step_ticks with capture_after=true, set_time_scale, resume) paired with godot_inspect_node (object_depth=0..2 and dotted/indexed paths like stats.hp or legs[0].phase), godot_physics_query, and godot_logs (with contains filter and level counts).
6. Release held inputs and use resolution-safe mouse coordinates: prefer norm_pos ([0..1, 0..1]) or world_pos ([x, y, z] / [x, y]) for mouse input when viewing downscaled frames; whenever you send godot_input with mode="press", always send a matching mode="release" afterward (or prefer timed mode="hold"/"tap" with default wait=true).
7. Respect human Soft Pause: if any mutating tool returns status="paused_by_user", do NOT retry mutating calls in a loop. Read-only inspection (godot_look, godot_telemetry, godot_scene_tree, godot_inspect_node, godot_physics_query, godot_logs) remains available; inform the user and wait until they click Resume in the Live Web Viewer.
8. Security defaults: godot_call_method and warp_mouse are disabled by default (opt-in in Godot Project Settings / LiveMCP dock). Never attempt to bypass PERMISSION_DENIED errors.
"""


def create_mcp_server(
    session: GodotSessionManager,
    web_server: ViewerWebServer,
    frame_buffer: FrameRingBuffer,
    pause_gate: PauseGate,
    *,
    lifespan: Callable[[MCPServer[Any]], AbstractAsyncContextManager[Any]] | None = None,
) -> MCPServer:
    """Create the Godot LiveMCP server using mcp 2.x MCPServer."""
    trace_store = ExperimentTraceStore()
    seq_cache = SequenceFrameCache()
    mcp = MCPServer(
        name="godot-livemcp",
        title="Godot LiveMCP",
        description="Live runtime visual inspection, input control, telemetry, and web viewer bridge for Godot 4.4+.",
        instructions=MCP_SERVER_INSTRUCTIONS,
        version=__version__,
        log_level="WARNING",
        lifespan=lifespan,
    )

    @asynccontextmanager
    async def _track(tool_name: str, summary_args: dict[str, Any] | None = None) -> AsyncIterator[_ActivityTracker]:
        tracker = _ActivityTracker()
        started = time.monotonic()
        summary = _summarize_args(summary_args or {})
        try:
            yield tracker
        except ToolError:
            tracker.status = "error"
            raise
        except (
            GodotRpcError,
            GodotClientError,
            GodotNotFoundError,
            ValueError,
            RuntimeError,
        ) as exc:
            tracker.status = "error"
            raise ToolError(_format_tool_error(exc)) from exc
        except Exception:
            tracker.status = "error"
            raise
        finally:
            elapsed_ms = (time.monotonic() - started) * 1000.0
            record_fn = getattr(web_server, "record_activity", None)
            if callable(record_fn):
                last_timing = tracker.timing or getattr(session, "last_rpc_timing", None)
                try:
                    record_fn(tool_name, summary, elapsed_ms, tracker.status, timing=last_timing)
                except TypeError:
                    record_fn(tool_name, summary, elapsed_ms, tracker.status)

    @mcp.tool()
    async def godot_launch(
        project_path: str,
        scene: str | None = None,
        godot_path: str | None = None,
        headless: bool = False,
        extra_args: list[str] | None = None,
        session_id: str | None = None,
        bootstrap: bool = False,
    ) -> dict[str, Any]:
        """Launch a Godot 4.4+ project and attach the authenticated live bridge (set bootstrap=true for actions+tree+clock)."""
        async with _track(
            "godot_launch",
            {"scene": scene, "headless": headless, "session_id": session_id, "bootstrap": bootstrap},
        ):
            launch_kwargs: dict[str, Any] = {
                "project_path": project_path,
                "scene": scene,
                "godot_path": godot_path,
                "headless": headless,
                "extra_args": extra_args,
            }
            if session_id is not None:
                launch_kwargs["session_id"] = session_id
            info = await session.launch(**launch_kwargs)
            if web_server.has_stream_clients:
                await web_server.sync_stream_state()
            info["viewer_url"] = web_server.viewer_public_url
            if bootstrap:
                info["bootstrap"] = await _collect_bootstrap(session, pause_gate)
            web_server.broadcast_event(
                {
                    "method": "event.session_info",
                    "params": {
                        "connected": True,
                        "headless": bool(info.get("headless", False)),
                        "project_name": str(info.get("project_name", "")),
                        "renderer": str(info.get("renderer", "")),
                        "godot_version": str(info.get("godot_version", "")),
                    },
                }
            )
            return info

    @mcp.tool()
    async def godot_list_sessions() -> dict[str, Any]:
        """List live local Godot LiveMCP sessions without exposing auth tokens."""
        async with _track("godot_list_sessions"):
            manifests = list_live_sessions(prune_stale=True)
            items = [_serialize_session(manifest) for manifest in manifests]
            return {"sessions": items, "count": len(items)}

    @mcp.tool()
    async def godot_connect(
        project_path: str | None = None,
        pid: int | None = None,
        port: int | None = None,
        force_takeover: bool = False,
        session_id: str | None = None,
        bootstrap: bool = False,
    ) -> dict[str, Any]:
        """Attach to a running Godot LiveMCP session (set bootstrap=true for actions+tree+clock)."""
        async with _track("godot_connect", {"pid": pid, "port": port, "session_id": session_id, "bootstrap": bootstrap}):
            connect_kwargs: dict[str, Any] = {
                "project_path": project_path,
                "pid": pid,
                "port": port,
                "force_takeover": force_takeover,
            }
            if session_id is not None:
                connect_kwargs["session_id"] = session_id
            info = await session.connect(**connect_kwargs)
            if web_server.has_stream_clients:
                await web_server.sync_stream_state()
            info["viewer_url"] = web_server.viewer_public_url
            if bootstrap:
                info["bootstrap"] = await _collect_bootstrap(session, pause_gate)
            web_server.broadcast_event(
                {
                    "method": "event.session_info",
                    "params": {
                        "connected": True,
                        "headless": bool(info.get("headless", False)),
                        "project_name": str(info.get("project_name", "")),
                        "renderer": str(info.get("renderer", "")),
                        "godot_version": str(info.get("godot_version", "")),
                    },
                }
            )
            return info

    @mcp.tool()
    async def godot_stop(
        force_kill: bool = False,
        session_id: str | None = None,
        stop_all: bool = False,
    ) -> dict[str, Any]:
        """Disconnect and stop the managed Godot instance (or detach from F5)."""
        async with _track("godot_stop", {"force_kill": force_kill, "session_id": session_id, "stop_all": stop_all}):
            stop_kwargs: dict[str, Any] = {"force_kill": force_kill}
            if session_id is not None:
                stop_kwargs["session_id"] = session_id
            if stop_all:
                stop_kwargs["stop_all"] = True
            res = await session.stop(**stop_kwargs)
            web_server.broadcast_event(
                {
                    "method": "event.session_info",
                    "params": {
                        "connected": False,
                        "headless": False,
                        "project_name": "",
                        "renderer": "",
                        "godot_version": "",
                    },
                }
            )
            return res

    @mcp.tool()
    async def godot_reload_scene(
        scene_path: Annotated[str | None, Field(description="Optional res://*.tscn or .scn path.")] = None,
        unpause: bool = True,
        wait_frames: Annotated[int, Field(ge=0, le=30)] = 2,
        wait_physics_ticks: Annotated[int, Field(ge=0, le=60)] = 1,
        reset_time_scale: bool = True,
        seed: int | None = None,
        pause_after: bool = False,
    ) -> dict[str, Any]:
        """Reload the active scene (or switch to res://*.tscn), reset time_scale/seed, optionally pause at exact tick."""
        async with _track(
            "godot_reload_scene",
            {"scene_path": scene_path, "unpause": unpause, "seed": seed, "pause_after": pause_after},
        ) as tracker:
            blocked = pause_gate.check_mutating_allowed("godot_reload_scene")
            if blocked is not None:
                tracker.status = "paused_by_user"
                return blocked

            params: dict[str, Any] = {
                "unpause": bool(unpause),
                "wait_frames": max(0, min(30, int(wait_frames))),
                "wait_physics_ticks": max(0, min(60, int(wait_physics_ticks))),
                "reset_time_scale": bool(reset_time_scale),
                "pause_after": bool(pause_after),
            }
            if scene_path is not None and scene_path.strip():
                params["scene_path"] = scene_path.strip()
            if seed is not None:
                params["seed"] = int(seed)
            result = await session.rpc("scene.reload", params, timeout=10.0)
            if isinstance(result, dict):
                sim_paused = bool(result.get("sim_paused", result.get("paused", False)))
                result["sim_paused"] = sim_paused
                result["paused"] = sim_paused
                result["agent_paused"] = pause_gate.paused
            return result

    @mcp.tool()
    async def godot_open_viewer() -> dict[str, Any]:
        """Open the authenticated Live Web Viewer in a local browser window."""
        async with _track("godot_open_viewer"):
            return web_server.open_in_browser()

    @mcp.tool(structured_output=False)
    async def godot_set_view(
        view_source: ViewSource | None = None,
        camera_mode: CameraMode | None = None,
        preset: OrbitPreset | None = None,
        target_path: str | None = None,
        target_pos: list[float] | None = None,
        position: list[float] | None = None,
        rotation_deg: list[float] | float | None = None,
        look_at: list[float] | None = None,
        yaw_deg: float | None = None,
        pitch_deg: float | None = None,
        distance: float | None = None,
        offset: list[float] | None = None,
        follow_target_yaw: bool | None = None,
        auto_frame: bool | None = None,
        auto_frame_margin: Annotated[float | None, Field(ge=1.05, le=3.0)] = None,
        exclude_particles: bool | None = None,
        avoid_occlusion: AvoidOcclusionMode | None = None,
        forward_axis: ForwardAxis | None = None,
        forward_yaw_offset_deg: float | None = None,
        yaw_source_path: str | None = None,
        target_bone: str | None = None,
        projection: ProjectionMode | None = None,
        fov: float | None = None,
        ortho_size: float | None = None,
        near: float | None = None,
        far: float | None = None,
        cull_mask: int | None = None,
        zoom: float | list[float] | None = None,
        aspect_preset: AspectPreset | None = None,
        width: int | None = None,
        height: int | None = None,
        reset: bool = False,
        capture: bool = False,
        jpeg_quality: float = 0.75,
        capture_sync: CaptureSyncMode = "best_effort",
    ) -> list[Any]:
        """Configure the agent camera view (Godot -Z forward presets) and optionally capture immediately."""
        raw_params: dict[str, Any] = {
            "view_source": view_source,
            "camera_mode": camera_mode,
            "preset": preset,
            "target_path": target_path,
            "target_pos": target_pos,
            "position": position,
            "rotation_deg": rotation_deg,
            "look_at": look_at,
            "yaw_deg": yaw_deg,
            "pitch_deg": pitch_deg,
            "distance": distance,
            "offset": offset,
            "follow_target_yaw": follow_target_yaw,
            "auto_frame": auto_frame,
            "auto_frame_margin": auto_frame_margin,
            "exclude_particles": exclude_particles,
            "avoid_occlusion": avoid_occlusion,
            "forward_axis": forward_axis,
            "forward_yaw_offset_deg": forward_yaw_offset_deg,
            "yaw_source_path": yaw_source_path,
            "target_bone": target_bone,
            "projection": projection,
            "fov": fov,
            "ortho_size": ortho_size,
            "near": near,
            "far": far,
            "cull_mask": cull_mask,
            "zoom": zoom,
            "aspect_preset": aspect_preset,
            "width": width,
            "height": height,
        }
        config: dict[str, Any] = {k: v for k, v in raw_params.items() if v is not None}
        if reset:
            config["reset"] = True
        async with _track("godot_set_view", config):
            view_res = await session.rpc("view.set_config", config, timeout=5.0)
            if not capture:
                return [TextContent(type="text", text=json.dumps(view_res))]
            clamped_q = max(0.3, min(0.95, float(jpeg_quality)))
            cap_res, cap_frames = await _rpc_with_frames(
                session,
                "view.capture_once",
                {"jpeg_quality": clamped_q, "capture_sync": capture_sync},
                timeout=10.0,
            )
            jpeg_bytes = _extract_jpeg_bytes(cap_res, cap_frames)
            if not jpeg_bytes:
                raise RuntimeError("Godot returned an empty JPEG capture payload")
            frame_meta = {k: v for k, v in cap_res.items() if k not in ("jpeg_base64", "binary_frame_slot")}
            combined = dict(view_res) if isinstance(view_res, dict) else {"ok": True}
            combined["frame"] = frame_meta
            combined["viewer_url"] = web_server.viewer_public_url
            return [
                Image(data=jpeg_bytes, format="jpeg").to_image_content(),
                TextContent(type="text", text=json.dumps(combined)),
            ]

    @mcp.tool(structured_output=False)
    async def godot_observe(
        include_frame: bool = True,
        views: list[str | dict[str, Any]] | None = None,
        view_override: dict[str, Any] | None = None,
        jpeg_quality: float = 0.75,
        capture_sync: CaptureSyncMode = "exact_freeze",
        include_telemetry: bool = True,
        include_performance: bool = False,
        include_custom: bool = True,
        track_nodes: list[str] | dict[str, list[str]] | None = None,
        logs_since_id: int | None = None,
        log_level: LogLevel = "all",
        log_limit: int = 50,
        physics_queries: list[dict[str, Any]] | None = None,
    ) -> list[Any]:
        """Capture a single consistent frozen-tick observation: frame(s) + telemetry + track_nodes + logs + physics queries."""
        async with _track(
            "godot_observe",
            {
                "include_frame": include_frame,
                "views": len(views) if views is not None else None,
                "capture_sync": capture_sync,
                "logs_since_id": logs_since_id,
                "physics_queries": len(physics_queries) if physics_queries is not None else 0,
            },
        ) as tracker:
            t_start = time.perf_counter()
            clamped_q = max(0.3, min(0.95, float(jpeg_quality)))
            override = dict(view_override) if isinstance(view_override, dict) else {}
            params: dict[str, Any] = {
                "include_frame": bool(include_frame),
                "jpeg_quality": clamped_q,
                "capture_sync": capture_sync,
                "include_telemetry": bool(include_telemetry),
                "include_performance": bool(include_performance),
                "include_custom": bool(include_custom),
            }
            if override:
                params["view_override"] = override
            if views is not None:
                params["views"] = _normalize_multi_views(views, override)
            if track_nodes is not None:
                params["track_nodes"] = track_nodes
            if logs_since_id is not None:
                params["logs_since_id"] = max(0, int(logs_since_id))
                params["log_level"] = log_level
                params["log_limit"] = max(1, min(500, int(log_limit)))
            if physics_queries is not None:
                params["physics_queries"] = list(physics_queries)

            t_rpc0 = time.perf_counter()
            result, obs_frames_by_slot = await _rpc_with_frames(session, "agent.observe", params, timeout=20.0)
            rpc_ms = (time.perf_counter() - t_rpc0) * 1000.0

            sim_paused_obs = bool(result.get("sim_paused", result.get("paused", False)))
            out_payload: dict[str, Any] = {
                k: v for k, v in result.items() if k not in ("frame", "frames")
            }
            out_payload["sim_paused"] = sim_paused_obs
            out_payload["paused"] = sim_paused_obs
            out_payload["agent_paused"] = pause_gate.paused
            out_payload["viewer_url"] = web_server.viewer_public_url

            raw_single = result.get("frame")
            if isinstance(raw_single, dict):
                jpeg_bytes = _extract_jpeg_bytes(raw_single, obs_frames_by_slot)
                frame_meta = {k: v for k, v in raw_single.items() if k not in ("jpeg_base64", "binary_frame_slot")}
                out_payload["frame"] = frame_meta
                timing_obs = {
                    "godot_rtt_ms": round(rpc_ms, 2),
                    "total_ms": round((time.perf_counter() - t_start) * 1000.0, 2),
                }
                tracker.timing = timing_obs
                out_payload["_timing"] = timing_obs
                if jpeg_bytes:
                    return [
                        Image(data=jpeg_bytes, format="jpeg").to_image_content(),
                        TextContent(type="text", text=json.dumps(out_payload)),
                    ]
                return [TextContent(type="text", text=json.dumps(out_payload))]

            raw_multi = result.get("frames")
            if isinstance(raw_multi, list) and raw_multi:
                gav1_frames: list[Gav1Frame] = []
                labels: list[str] = []
                meta_list: list[dict[str, Any]] = []
                for idx, item in enumerate(raw_multi):
                    if not isinstance(item, dict):
                        continue
                    jb = _extract_jpeg_bytes(item, obs_frames_by_slot)
                    if not jb:
                        continue
                    lbl = str(item.get("label") or f"view_{idx + 1}")
                    gav1_frames.append(
                        Gav1Frame(
                            frame_id=int(item.get("frame_id", idx + 1)),
                            timestamp_ms=int(item.get("timestamp_ms", 0)),
                            physics_tick=int(item.get("physics_tick", 0)),
                            width=int(item.get("width", 0)),
                            height=int(item.get("height", 0)),
                            meta=item.get("meta") if isinstance(item.get("meta"), dict) else {},
                            jpeg_bytes=jb,
                        )
                    )
                    labels.append(lbl)
                    meta_list.append({k: v for k, v in item.items() if k not in ("jpeg_base64", "binary_frame_slot")})
                out_payload["frames"] = meta_list
                if gav1_frames:
                    t_s0 = time.perf_counter()
                    sheet_bytes = await asyncio.to_thread(stitch_contact_sheet, gav1_frames, labels, max_frames=4)
                    stitch_ms = (time.perf_counter() - t_s0) * 1000.0
                    timing_obs = {
                        "godot_rtt_ms": round(rpc_ms, 2),
                        "stitch_ms": round(stitch_ms, 2),
                        "total_ms": round((time.perf_counter() - t_start) * 1000.0, 2),
                    }
                    tracker.timing = timing_obs
                    out_payload["_timing"] = timing_obs
                    return [
                        Image(data=sheet_bytes, format="jpeg").to_image_content(),
                        TextContent(type="text", text=json.dumps(out_payload)),
                    ]

            timing_obs = {
                "godot_rtt_ms": round(rpc_ms, 2),
                "total_ms": round((time.perf_counter() - t_start) * 1000.0, 2),
            }
            tracker.timing = timing_obs
            out_payload["_timing"] = timing_obs
            return [TextContent(type="text", text=json.dumps(out_payload))]

    @mcp.tool(structured_output=False)
    async def godot_look(
        width: int | None = None,
        height: int | None = None,
        jpeg_quality: float = 0.75,
        view_override: dict[str, Any] | None = None,
        views: list[str | dict[str, Any]] | None = None,
        freeze_tick: bool = True,
        capture_sync: CaptureSyncMode | None = None,
        from_last_sequence_frame: int | None = None,
        export_clip: dict[str, Any] | None = None,
    ) -> list[Any]:
        """Capture a single frame, 2..4 multi-view contact sheet, inspect a cached full-res frame, or export a clip."""
        async with _track(
            "godot_look",
            {
                "width": width,
                "height": height,
                "jpeg_quality": jpeg_quality,
                "views": len(views) if views is not None else None,
                "from_last_sequence_frame": from_last_sequence_frame,
                "export_clip": bool(export_clip),
            },
        ) as tracker:
            if export_clip is not None:
                if not isinstance(export_clip, dict):
                    raise ValueError("'export_clip' must be a dict with 'path', optional 'format' ('webp'|'gif'), and 'fps'")
                raw_path = str(export_clip.get("path", "")).strip()
                if not raw_path or "\x00" in raw_path:
                    raise ValueError("export_clip['path'] must be a valid non-empty file path")
                out_path = Path(raw_path)
                fmt = str(export_clip.get("format", "")).strip().lower()
                if not fmt:
                    ext = out_path.suffix.lower().lstrip(".")
                    fmt = ext if ext in ("webp", "gif") else "webp"
                if fmt not in ("webp", "gif"):
                    raise ValueError(f"Unsupported clip format {fmt!r} (expected 'webp' or 'gif')")
                fps = max(1, min(30, int(export_clip.get("fps", 10))))
                cached_latest = seq_cache.latest()
                if cached_latest is None:
                    raise RuntimeError("No cached sequence or burst frames available to export")
                source, cached_frames, _ = cached_latest
                clip_bytes, content_type = await asyncio.to_thread(render_clip_bytes, cached_frames, fmt, fps)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                await asyncio.to_thread(out_path.write_bytes, clip_bytes)
                return [
                    TextContent(
                        type="text",
                        text=json.dumps(
                            {
                                "exported": True,
                                "path": str(out_path),
                                "format": fmt,
                                "content_type": content_type,
                                "fps": fps,
                                "frame_count": len(cached_frames),
                                "bytes": len(clip_bytes),
                                "source": source,
                            }
                        ),
                    )
                ]

            if from_last_sequence_frame is not None:
                idx_req = int(from_last_sequence_frame)
                found = seq_cache.get_frame(idx_req)
                if found is None:
                    raise ValueError(f"Cached sequence frame index {idx_req} is unavailable")
                frame, label, total_cached, source = found
                return [
                    Image(data=frame.jpeg_bytes, format="jpeg").to_image_content(),
                    TextContent(
                        type="text",
                        text=json.dumps(
                            {
                                "from_cache": True,
                                "frame_index": idx_req,
                                "total_cached_frames": total_cached,
                                "source": source,
                                "label": label,
                                "frame_id": frame.frame_id,
                                "sim_tick": frame.meta.get("sim_tick", frame.physics_tick),
                                "physics_tick": frame.physics_tick,
                                "width": frame.width,
                                "height": frame.height,
                                "timestamp_ms": frame.timestamp_ms,
                            }
                        ),
                    ),
                ]

            t_tool_start = time.perf_counter()
            clamped_quality = max(0.3, min(0.95, float(jpeg_quality)))
            override: dict[str, Any] = {}
            if isinstance(view_override, dict):
                override.update(view_override)
            if width is not None and height is not None:
                override["width"] = int(width)
                override["height"] = int(height)

            if views is not None:
                normalized_views = _normalize_multi_views(views, override)
                effective_freeze = bool(freeze_tick) and not pause_gate.paused
                t_rpc0 = time.perf_counter()
                multi_res, multi_frames_by_slot = await _rpc_with_frames(
                    session,
                    "view.capture_multi",
                    {
                        "views": normalized_views,
                        "jpeg_quality": clamped_quality,
                        "freeze_tick": effective_freeze,
                    },
                    timeout=20.0,
                )
                rpc_ms = (time.perf_counter() - t_rpc0) * 1000.0
                raw_frames = multi_res.get("frames")
                frame_items = raw_frames if isinstance(raw_frames, list) else []
                gav1_frames: list[Gav1Frame] = []
                labels: list[str] = []
                frame_meta_list: list[dict[str, Any]] = []
                for idx, item in enumerate(frame_items):
                    if not isinstance(item, dict):
                        continue
                    jpeg_bytes = _extract_jpeg_bytes(item, multi_frames_by_slot)
                    if not jpeg_bytes:
                        continue
                    label = str(item.get("label") or f"view_{idx + 1}")
                    gav1_frames.append(
                        Gav1Frame(
                            frame_id=int(item.get("frame_id", idx + 1)),
                            timestamp_ms=int(item.get("timestamp_ms", 0)),
                            physics_tick=int(item.get("physics_tick", 0)),
                            width=int(item.get("width", 0)),
                            height=int(item.get("height", 0)),
                            meta=item.get("meta") if isinstance(item.get("meta"), dict) else {},
                            jpeg_bytes=jpeg_bytes,
                        )
                    )
                    labels.append(label)
                    frame_meta_list.append({k: v for k, v in item.items() if k not in ("jpeg_base64", "binary_frame_slot")})
                if not gav1_frames:
                    raise RuntimeError("Godot returned no frames for multi-view capture")
                cols, rows = _burst_grid_dimensions(len(gav1_frames))
                t_stitch0 = time.perf_counter()
                sheet_bytes = await asyncio.to_thread(
                    stitch_contact_sheet,
                    gav1_frames,
                    labels,
                    max_frames=4,
                )
                stitch_ms = (time.perf_counter() - t_stitch0) * 1000.0
                timing_info = {
                    "godot_rtt_ms": round(rpc_ms, 2),
                    "stitch_ms": round(stitch_ms, 2),
                    "total_ms": round((time.perf_counter() - t_tool_start) * 1000.0, 2),
                }
                tracker.timing = timing_info
                sim_paused_multi = bool(multi_res.get("sim_paused", multi_res.get("paused", False)))
                meta_payload: dict[str, Any] = {
                    "view_count": len(frame_meta_list),
                    "cols": cols,
                    "rows": rows,
                    "grid": f"{cols}x{rows}",
                    "frozen_tick": bool(multi_res.get("frozen_tick", effective_freeze)),
                    "frozen_sim_tick": multi_res.get("frozen_sim_tick"),
                    "frozen_physics_tick": multi_res.get("frozen_physics_tick"),
                    "sim_tick": multi_res.get("sim_tick"),
                    "sync_guarantee": multi_res.get("sync_guarantee", "exact" if effective_freeze else "best_effort"),
                    "frames": frame_meta_list,
                    "viewer_url": web_server.viewer_public_url,
                    "sim_paused": sim_paused_multi,
                    "paused": sim_paused_multi,
                    "agent_paused": pause_gate.paused,
                    "_timing": timing_info,
                }
                return [
                    Image(data=sheet_bytes, format="jpeg").to_image_content(),
                    TextContent(type="text", text=json.dumps(meta_payload)),
                ]

            params: dict[str, Any] = {
                "jpeg_quality": clamped_quality,
            }
            if capture_sync is not None:
                params["capture_sync"] = capture_sync
            if override:
                params["view_override"] = override

            t_rpc0 = time.perf_counter()
            result, frames_by_slot = await _rpc_with_frames(session, "view.capture_once", params, timeout=10.0)
            rpc_ms = (time.perf_counter() - t_rpc0) * 1000.0
            jpeg_bytes = _extract_jpeg_bytes(result, frames_by_slot)
            if not jpeg_bytes:
                raise RuntimeError("Godot returned an empty JPEG capture payload")

            frame_meta = result.get("meta")
            meta_dict = frame_meta if isinstance(frame_meta, dict) else {}
            if not pause_gate.peek_active and not override:
                frame_buffer.push(
                    Gav1Frame(
                        frame_id=int(result.get("frame_id", 0)),
                        timestamp_ms=int(result.get("timestamp_ms", 0)),
                        physics_tick=int(result.get("physics_tick", 0)),
                        width=int(result.get("width", 0)),
                        height=int(result.get("height", 0)),
                        meta=meta_dict,
                        jpeg_bytes=jpeg_bytes,
                    )
                )

            timing_single = {
                "godot_rtt_ms": round(rpc_ms, 2),
                "total_ms": round((time.perf_counter() - t_tool_start) * 1000.0, 2),
            }
            if isinstance(result.get("_timing"), dict):
                timing_single.update(result["_timing"])
            tracker.timing = timing_single

            meta_payload = {k: v for k, v in result.items() if k not in ("jpeg_base64", "binary_frame_slot")}
            sim_paused_single = bool(result.get("sim_paused", result.get("paused", meta_dict.get("sim_paused", meta_dict.get("paused", False)))))
            meta_payload["viewer_url"] = web_server.viewer_public_url
            meta_payload["sim_paused"] = sim_paused_single
            meta_payload["paused"] = sim_paused_single
            meta_payload["agent_paused"] = pause_gate.paused
            meta_payload["_timing"] = timing_single

            return [
                Image(data=jpeg_bytes, format="jpeg").to_image_content(),
                TextContent(type="text", text=json.dumps(meta_payload)),
            ]

    @mcp.tool()
    async def godot_list_actions() -> dict[str, Any]:
        """List game input actions separately from built-in Godot ui_* actions."""
        async with _track("godot_list_actions"):
            return await session.rpc("input.list_actions", {}, timeout=5.0)

    @mcp.tool()
    async def godot_input(
        kind: InputKind,
        action: str | None = None,
        key: str | None = None,
        mode: InputMode | None = None,
        strength: Annotated[float | None, Field(ge=0.0, le=1.0)] = None,
        duration_ticks: int | None = None,
        duration_ms: int | None = None,
        position: list[float] | None = None,
        norm_pos: list[float] | None = None,
        world_pos: list[float] | None = None,
        from_pos: list[float] | None = None,
        to: list[float] | None = None,
        from_norm: list[float] | None = None,
        to_norm: list[float] | None = None,
        from_world: list[float] | None = None,
        to_world: list[float] | None = None,
        button: str | int | None = None,
        delta: list[float] | None = None,
        warp_mouse: bool | None = None,
        wait: bool = True,
    ) -> dict[str, Any]:
        """Inject tick-accurate action, key, or 3-tier mouse input into Godot (supports pixel, norm_pos, or world_pos)."""
        async with _track(
            "godot_input",
            {"kind": kind, "action": action, "key": key, "mode": mode},
        ) as tracker:
            blocked = pause_gate.check_mutating_allowed("godot_input")
            if blocked is not None:
                tracker.status = "paused_by_user"
                return blocked

            raw_params: dict[str, Any] = {
                "kind": kind,
                "action": action,
                "key": key,
                "mode": mode,
                "strength": strength,
                "duration_ticks": duration_ticks,
                "duration_ms": duration_ms,
                "position": position,
                "norm_pos": norm_pos,
                "world_pos": world_pos,
                "from": from_pos,
                "to": to,
                "from_norm": from_norm,
                "to_norm": to_norm,
                "from_world": from_world,
                "to_world": to_world,
                "button": button,
                "delta": delta,
                "warp_mouse": warp_mouse,
                "wait": bool(wait),
            }
            params: dict[str, Any] = {k: v for k, v in raw_params.items() if v is not None}
            timeout = 10.0
            if wait:
                if duration_ms is not None and duration_ms > 0:
                    timeout = max(timeout, (float(duration_ms) / 1000.0) + 10.0)
                if duration_ticks is not None and duration_ticks > 0:
                    timeout = max(timeout, (float(duration_ticks) / 30.0) + 10.0)
            return await session.rpc("input.send", params, timeout=timeout)

    @mcp.tool(structured_output=False)
    async def godot_run_sequence(
        steps: list[SequenceStep],
        capture_interval_ticks: Annotated[int, Field(ge=0)] = 0,
        capture_interval_ms: Annotated[int, Field(ge=0)] = 0,
        max_captures: Annotated[int, Field(ge=0, le=16)] = 9,
        pause_after: bool = False,
        auto_resume: bool = False,
        release_inputs_after: bool = True,
        capture_sync: CaptureSyncMode | None = None,
        record_telemetry: TelemetryRecordMode = "none",
        track_nodes: list[str] | dict[str, list[str]] | None = None,
        telemetry_interval_ticks: Annotated[int, Field(ge=1, le=600)] = 1,
        max_telemetry_samples: Annotated[int, Field(ge=1, le=600)] = 240,
        include_performance: bool = False,
        include_custom: bool = True,
        telemetry_diff_mode: TelemetryDiffMode = "full",
        save_trace_as: str | None = None,
        compare_with_trace: str | None = None,
        stop_on: dict[str, Any] | list[dict[str, Any]] | None = None,
    ) -> list[Any]:
        """Run an ordered input sequence with captures, watchpoints (stop_on), pause_after, track_nodes, and trace diff."""
        async with _track(
            "godot_run_sequence",
            {
                "steps": len(steps),
                "capture_interval_ticks": capture_interval_ticks,
                "pause_after": pause_after,
                "record_telemetry": record_telemetry,
            },
        ) as tracker:
            blocked = pause_gate.check_mutating_allowed("godot_run_sequence")
            if blocked is not None:
                tracker.status = "paused_by_user"
                return [TextContent(type="text", text=json.dumps(blocked))]

            serialized_steps = [
                step.model_dump(by_alias=True, exclude_none=True)
                if isinstance(step, BaseModel)
                else dict(step)
                for step in steps
            ]
            clamped_max = max(0, min(16, int(max_captures)))
            params: dict[str, Any] = {
                "steps": serialized_steps,
                "capture_interval_ticks": max(0, int(capture_interval_ticks)),
                "capture_interval_ms": max(0, int(capture_interval_ms)),
                "max_captures": clamped_max,
                "pause_after": bool(pause_after),
                "auto_resume": bool(auto_resume),
                "release_inputs_after": bool(release_inputs_after),
                "record_telemetry": record_telemetry,
                "telemetry_interval_ticks": max(1, min(600, int(telemetry_interval_ticks))),
                "max_telemetry_samples": max(1, min(600, int(max_telemetry_samples))),
                "include_performance": bool(include_performance),
                "include_custom": bool(include_custom),
                "telemetry_diff_mode": telemetry_diff_mode,
            }
            if capture_sync is not None:
                params["capture_sync"] = capture_sync
            if track_nodes is not None:
                params["track_nodes"] = track_nodes
            if stop_on is not None:
                params["stop_on"] = stop_on
            seq_timeout = _estimate_sequence_timeout(serialized_steps, base_timeout=30.0)
            t_seq_start = time.perf_counter()
            t_rpc0 = time.perf_counter()
            result, seq_frames_by_slot = await _rpc_with_frames(session, "input.run_sequence", params, timeout=seq_timeout)
            rpc_ms = (time.perf_counter() - t_rpc0) * 1000.0

            raw_frames = result.get("frames")
            frame_items = raw_frames if isinstance(raw_frames, list) else []
            gav1_frames: list[Gav1Frame] = []
            labels: list[str] = []
            frame_meta_list: list[dict[str, Any]] = []

            for idx, item in enumerate(frame_items):
                if not isinstance(item, dict):
                    continue
                jpeg_bytes = _extract_jpeg_bytes(item, seq_frames_by_slot)
                if not jpeg_bytes:
                    continue
                physics_tick = int(item.get("physics_tick", 0))
                sim_tick_f = int(item.get("captured_sim_tick", item.get("sim_tick", physics_tick)))
                label = str(item.get("label") or f"#{idx + 1} t={sim_tick_f}")
                gav1_frames.append(
                    Gav1Frame(
                        frame_id=int(item.get("frame_id", idx + 1)),
                        timestamp_ms=int(item.get("timestamp_ms", 0)),
                        physics_tick=physics_tick,
                        width=int(item.get("width", 0)),
                        height=int(item.get("height", 0)),
                        meta={"label": label, "source": "sequence", "sim_tick": sim_tick_f},
                        jpeg_bytes=jpeg_bytes,
                    )
                )
                labels.append(label)
                frame_meta_list.append({k: v for k, v in item.items() if k not in ("jpeg_base64", "binary_frame_slot")})

            sim_paused_seq = bool(result.get("sim_paused", result.get("paused", False)))
            summary: dict[str, Any] = {
                "ok": bool(result.get("ok", True)),
                "timeline": result.get("timeline", []),
                "frames": frame_meta_list,
                "frame_count": len(frame_meta_list),
                "viewer_url": web_server.viewer_public_url,
                "sim_paused": sim_paused_seq,
                "paused": sim_paused_seq,
                "agent_paused": pause_gate.paused,
                "sim_tick": result.get("sim_tick"),
                "started_sim_tick": result.get("started_sim_tick"),
                "ended_sim_tick": result.get("ended_sim_tick"),
                "engine_physics_tick": result.get("engine_physics_tick"),
                "started_while_paused": bool(result.get("started_while_paused", False)),
                "active_actions": list(result.get("active_actions", [])),
            }
            if "telemetry_samples" in result:
                summary["telemetry_samples"] = result["telemetry_samples"]
                summary["telemetry_truncated"] = bool(result.get("telemetry_truncated", False))
                if "telemetry_diff_mode" in result:
                    summary["telemetry_diff_mode"] = result["telemetry_diff_mode"]
            if "cancelled" in result:
                summary["cancelled"] = bool(result["cancelled"])
            if "capture_errors" in result:
                summary["capture_errors"] = result["capture_errors"]
            if "triggered" in result:
                summary["triggered"] = bool(result["triggered"])
            if "triggered_watchpoint" in result:
                summary["triggered_watchpoint"] = result["triggered_watchpoint"]
            if "trigger_telemetry" in result:
                summary["trigger_telemetry"] = result["trigger_telemetry"]
            if "trigger_logs" in result:
                summary["trigger_logs"] = result["trigger_logs"]
            if save_trace_as and save_trace_as.strip():
                trace_store.save(save_trace_as.strip(), summary)
                summary["trace_saved_as"] = save_trace_as.strip()
            if compare_with_trace and compare_with_trace.strip():
                summary["trace_comparison"] = trace_store.compare(compare_with_trace.strip(), summary)

            if not gav1_frames:
                seq_timing = {
                    "godot_rtt_ms": round(rpc_ms, 2),
                    "total_ms": round((time.perf_counter() - t_seq_start) * 1000.0, 2),
                }
                tracker.timing = seq_timing
                summary["_timing"] = seq_timing
                return [TextContent(type="text", text=json.dumps(summary))]

            seq_cache.store(gav1_frames, labels, source="sequence")
            t_stitch0 = time.perf_counter()
            sheet_bytes = await asyncio.to_thread(
                stitch_contact_sheet,
                gav1_frames,
                labels,
                max_frames=max(1, clamped_max),
                max_sheet_width=1920 if len(gav1_frames) > 9 else None,
            )
            stitch_ms = (time.perf_counter() - t_stitch0) * 1000.0
            seq_timing = {
                "godot_rtt_ms": round(rpc_ms, 2),
                "stitch_ms": round(stitch_ms, 2),
                "total_ms": round((time.perf_counter() - t_seq_start) * 1000.0, 2),
            }
            tracker.timing = seq_timing
            summary["_timing"] = seq_timing
            return [
                Image(data=sheet_bytes, format="jpeg").to_image_content(),
                TextContent(type="text", text=json.dumps(summary)),
            ]

    @mcp.tool(structured_output=False)
    async def godot_time_control(
        command: TimeCommand,
        time_scale: float | None = None,
        ticks: int | None = None,
        capture_after: bool | None = None,
    ) -> list[Any]:
        """Pause, resume, scale time, or deterministically step physics ticks."""
        async with _track(
            "godot_time_control",
            {"command": command, "time_scale": time_scale, "ticks": ticks},
        ) as tracker:
            blocked = pause_gate.check_mutating_allowed("godot_time_control")
            if blocked is not None:
                tracker.status = "paused_by_user"
                return [TextContent(type="text", text=json.dumps(blocked))]

            raw_params: dict[str, Any] = {
                "command": command,
                "time_scale": time_scale,
                "ticks": ticks,
                "capture_after": capture_after,
            }
            params: dict[str, Any] = {k: v for k, v in raw_params.items() if v is not None}
            timeout = 15.0
            if ticks is not None and ticks > 0:
                scale_factor = max(0.05, min(1.0, float(time_scale))) if time_scale is not None else 1.0
                timeout = min(180.0, max(timeout, (float(ticks) / (15.0 * scale_factor)) + 15.0))
            result, tc_frames_by_slot = await _rpc_with_frames(session, "time.control", params, timeout=timeout)

            raw_frame = result.get("frame")
            if isinstance(raw_frame, dict):
                jpeg_bytes = _extract_jpeg_bytes(raw_frame, tc_frames_by_slot)
                if jpeg_bytes:
                    frame_meta_raw = raw_frame.get("meta")
                    meta_dict = frame_meta_raw if isinstance(frame_meta_raw, dict) else {}
                    if not pause_gate.peek_active:
                        frame_buffer.push(
                            Gav1Frame(
                                frame_id=int(raw_frame.get("frame_id", 0)),
                                timestamp_ms=int(raw_frame.get("timestamp_ms", 0)),
                                physics_tick=int(raw_frame.get("physics_tick", 0)),
                                width=int(raw_frame.get("width", 0)),
                                height=int(raw_frame.get("height", 0)),
                                meta=meta_dict,
                                jpeg_bytes=jpeg_bytes,
                            )
                        )
                    frame_meta = {k: v for k, v in raw_frame.items() if k not in ("jpeg_base64", "binary_frame_slot")}
                    payload = {k: v for k, v in result.items() if k != "frame"}
                    sim_paused_tc = bool(payload.get("sim_paused", payload.get("paused", False)))
                    payload["sim_paused"] = sim_paused_tc
                    payload["paused"] = sim_paused_tc
                    payload["agent_paused"] = pause_gate.paused
                    payload["frame"] = frame_meta
                    payload["viewer_url"] = web_server.viewer_public_url
                    return [
                        Image(data=jpeg_bytes, format="jpeg").to_image_content(),
                        TextContent(type="text", text=json.dumps(payload)),
                    ]

            if isinstance(result, dict):
                sim_paused_tc2 = bool(result.get("sim_paused", result.get("paused", False)))
                result["sim_paused"] = sim_paused_tc2
                result["paused"] = sim_paused_tc2
                result["agent_paused"] = pause_gate.paused
            return [TextContent(type="text", text=json.dumps(result))]

    @mcp.tool()
    async def godot_scene_tree(
        root_path: str = "/root",
        max_depth: int = 4,
        class_filter: str = "",
        group_filter: str = "",
        max_nodes: int = 250,
        compact: bool = True,
    ) -> dict[str, Any]:
        """Inspect a bounded, filterable snapshot of the live SceneTree (compact=true omits empty fields)."""
        params: dict[str, Any] = {
            "root_path": root_path,
            "max_depth": int(max_depth),
            "class_filter": class_filter,
            "group_filter": group_filter,
            "max_nodes": int(max_nodes),
            "compact": bool(compact),
        }
        async with _track("godot_scene_tree", {"root_path": root_path, "max_depth": max_depth}):
            return await session.rpc("telemetry.scene_tree", params, timeout=5.0)

    @mcp.tool()
    async def godot_inspect_node(
        node_path: str,
        properties: list[str] | None = None,
        object_depth: Annotated[int, Field(ge=0, le=2)] = 0,
        scope: InspectScope = "script",
    ) -> dict[str, Any]:
        """Inspect node properties (supports object_depth 0..2, dotted/indexed paths, and scope='script'|'transform'|'all')."""
        params: dict[str, Any] = {
            "node_path": node_path,
            "object_depth": max(0, min(2, int(object_depth))),
            "scope": scope,
        }
        if properties is not None:
            params["properties"] = properties
        async with _track("godot_inspect_node", {"node_path": node_path, "object_depth": object_depth, "scope": scope}):
            return await session.rpc("telemetry.inspect_node", params, timeout=5.0)

    @mcp.tool()
    async def godot_telemetry(
        include_performance: bool = True,
        include_custom: bool = True,
        snapshot_at_physics_end: bool = True,
        track_nodes: list[str] | dict[str, list[str]] | None = None,
    ) -> dict[str, Any]:
        """Return Performance monitors, custom monitors, agent_telemetry providers, and optional tracked_nodes."""
        params: dict[str, Any] = {
            "include_performance": bool(include_performance),
            "include_custom": bool(include_custom),
            "snapshot_at_physics_end": bool(snapshot_at_physics_end),
        }
        if track_nodes is not None:
            params["track_nodes"] = track_nodes
        async with _track("godot_telemetry", params):
            result = await session.rpc("telemetry.snapshot", params, timeout=5.0)
            if isinstance(result, dict):
                sim_paused_tel = bool(result.get("sim_paused", result.get("paused", False)))
                result["sim_paused"] = sim_paused_tel
                result["paused"] = sim_paused_tel
                result["agent_paused"] = pause_gate.paused
            update_fn = getattr(web_server, "update_telemetry", None)
            if callable(update_fn) and isinstance(result, dict):
                update_fn(result)
            return result

    @mcp.tool()
    async def godot_physics_query(
        space: PhysicsSpace,
        query_type: PhysicsQueryType,
        origin: list[float] | dict[str, float],
        target: list[float] | dict[str, float] | None = None,
        radius: float | None = None,
        collision_mask: int = 0xFFFFFFFF,
        exclude_paths: list[str] | None = None,
        collide_with_areas: bool = False,
        collide_with_bodies: bool = True,
        max_results: Annotated[int, Field(ge=1, le=64)] = 32,
    ) -> dict[str, Any]:
        """Run a 3D or 2D raycast or sphere/circle overlap query on the next physics tick."""
        params: dict[str, Any] = {
            "space": space,
            "query_type": query_type,
            "origin": origin,
            "collision_mask": int(collision_mask),
            "exclude_paths": list(exclude_paths) if exclude_paths is not None else [],
            "collide_with_areas": bool(collide_with_areas),
            "collide_with_bodies": bool(collide_with_bodies),
            "max_results": max(1, min(64, int(max_results))),
        }
        if target is not None:
            params["target"] = target
        if radius is not None:
            params["radius"] = float(radius)
        async with _track("godot_physics_query", {"space": space, "query_type": query_type}):
            return await session.rpc("telemetry.physics_query", params, timeout=5.0)

    @mcp.tool()
    async def godot_call_method(
        node_path: str,
        method: str,
        args: list[Any] | None = None,
    ) -> dict[str, Any]:
        """Invoke a method on a node (requires allow_call_method=true and unpaused agent)."""
        async with _track(
            "godot_call_method",
            {"node_path": node_path, "method": method},
        ) as tracker:
            blocked = pause_gate.check_mutating_allowed("godot_call_method")
            if blocked is not None:
                tracker.status = "paused_by_user"
                return blocked

            params: dict[str, Any] = {
                "node_path": node_path,
                "method": method,
                "args": list(args) if args is not None else [],
            }
            return await session.rpc("debug.call_method", params, timeout=5.0)

    @mcp.tool()
    async def godot_logs(
        since_id: int = 0,
        level: LogLevel = "all",
        limit: int = 100,
        contains: str = "",
    ) -> dict[str, Any]:
        """Fetch structured Godot 4.5+ Logger entries with level counts, substring filter, and 4.4 stdout/stderr fallback."""
        async with _track(
            "godot_logs",
            {"since_id": since_id, "level": level, "limit": limit, "contains": contains},
        ):
            normalized_since_id = max(0, int(since_id))
            normalized_level = (level or "all").strip().lower()
            if normalized_level not in ("all", "info", "warning", "error"):
                raise ValueError(
                    f"Invalid log level {level!r} (expected 'all', 'info', 'warning', or 'error')"
                )
            clamped_limit = max(1, min(500, int(limit)))
            normalized_contains = (contains or "").strip()

            if session.is_connected:
                result = await session.rpc(
                    "logs.get",
                    {
                        "since_id": normalized_since_id,
                        "level": normalized_level,
                        "limit": clamped_limit,
                        "contains": normalized_contains,
                    },
                    timeout=5.0,
                )
                if bool(result.get("engine_logger", False)):
                    counts_raw = result.get("counts")
                    counts = (
                        dict(counts_raw)
                        if isinstance(counts_raw, dict)
                        else {"info": 0, "warning": 0, "error": 0}
                    )
                    return {
                        "engine_logger": True,
                        "last_id": int(result.get("last_id", normalized_since_id)),
                        "entries": list(result.get("entries", [])),
                        "counts": counts,
                        "source": "engine_logger",
                    }
                proc_raw = session.get_process_logs(since_id=normalized_since_id)
                proc_last_id, proc_entries, proc_counts = _format_process_logs(
                    proc_raw,
                    since_id=normalized_since_id,
                    level=normalized_level,
                    limit=clamped_limit,
                    contains=normalized_contains,
                )
                return {
                    "engine_logger": False,
                    "last_id": max(int(result.get("last_id", 0)), proc_last_id),
                    "entries": proc_entries,
                    "counts": proc_counts,
                    "source": "process_logs",
                }

            proc_raw = session.get_process_logs(since_id=normalized_since_id)
            proc_last_id, proc_entries, proc_counts = _format_process_logs(
                proc_raw,
                since_id=normalized_since_id,
                level=normalized_level,
                limit=clamped_limit,
                contains=normalized_contains,
            )
            return {
                "engine_logger": False,
                "last_id": proc_last_id,
                "entries": proc_entries,
                "counts": proc_counts,
                "source": "process_logs",
            }

    @mcp.tool(structured_output=False)
    async def godot_capture_burst(
        count: int = 4,
        interval_ms: int = 150,
        interval_ticks: int = 0,
        view_override: dict[str, Any] | None = None,
        jpeg_quality: float = 0.75,
        capture_sync: CaptureSyncMode = "best_effort",
        track_nodes: list[str] | dict[str, list[str]] | None = None,
    ) -> list[Any]:
        """Capture 2..16 frames in one Godot RPC spaced by interval_ticks or interval_ms with optional track_nodes."""
        async with _track(
            "godot_capture_burst",
            {"count": count, "interval_ms": interval_ms, "interval_ticks": interval_ticks},
        ) as tracker:
            clamped_count = max(2, min(16, int(count)))
            clamped_interval_ms = max(0, min(5000, int(interval_ms)))
            clamped_interval_ticks = max(0, min(600, int(interval_ticks)))
            clamped_quality = max(0.3, min(0.95, float(jpeg_quality)))
            override = dict(view_override) if isinstance(view_override, dict) and view_override else None

            params: dict[str, Any] = {
                "count": clamped_count,
                "interval_ms": clamped_interval_ms,
                "interval_ticks": clamped_interval_ticks,
                "jpeg_quality": clamped_quality,
                "capture_sync": capture_sync,
            }
            if override is not None:
                params["view_override"] = override
            if track_nodes is not None:
                params["track_nodes"] = track_nodes

            est_s = (
                (clamped_count * clamped_interval_ticks) / 30.0
                if clamped_interval_ticks > 0
                else (clamped_count * clamped_interval_ms) / 1000.0
            )
            burst_timeout = min(120.0, max(15.0, est_s + 15.0))
            t_burst0 = time.perf_counter()
            t_rpc0 = time.perf_counter()
            result, b_frames = await _rpc_with_frames(session, "view.capture_burst", params, timeout=burst_timeout)
            rpc_ms = (time.perf_counter() - t_rpc0) * 1000.0

            raw_frames = result.get("frames")
            frame_items = raw_frames if isinstance(raw_frames, list) else []
            gav1_frames: list[Gav1Frame] = []
            frame_meta_list: list[dict[str, Any]] = []
            for idx, item in enumerate(frame_items):
                if not isinstance(item, dict):
                    continue
                jpeg_bytes = _extract_jpeg_bytes(item, b_frames)
                if not jpeg_bytes:
                    continue
                physics_tick = int(item.get("physics_tick", 0))
                sim_tick_f = int(item.get("captured_sim_tick", item.get("sim_tick", physics_tick)))
                frame_meta = item.get("meta")
                meta_dict = dict(frame_meta) if isinstance(frame_meta, dict) else {}
                meta_dict["sim_tick"] = sim_tick_f
                gav1_frames.append(
                    Gav1Frame(
                        frame_id=int(item.get("frame_id", idx + 1)),
                        timestamp_ms=int(item.get("timestamp_ms", 0)),
                        physics_tick=physics_tick,
                        width=int(item.get("width", 0)),
                        height=int(item.get("height", 0)),
                        meta=meta_dict,
                        jpeg_bytes=jpeg_bytes,
                    )
                )
                frame_meta_list.append({k: v for k, v in item.items() if k not in ("jpeg_base64", "binary_frame_slot")})

            if not gav1_frames:
                raise RuntimeError("Godot returned no frames for burst capture")

            seq_cache.store(gav1_frames, None, source="burst")
            cols, rows = _burst_grid_dimensions(len(gav1_frames))
            t_stitch0 = time.perf_counter()
            sheet_bytes = await asyncio.to_thread(
                stitch_contact_sheet,
                gav1_frames,
                max_frames=clamped_count,
                max_sheet_width=1920 if len(gav1_frames) > 9 else None,
            )
            stitch_ms = (time.perf_counter() - t_stitch0) * 1000.0
            sim_paused_burst = bool(result.get("sim_paused", result.get("paused", False)))
            burst_timing = {
                "godot_rtt_ms": round(rpc_ms, 2),
                "stitch_ms": round(stitch_ms, 2),
                "total_ms": round((time.perf_counter() - t_burst0) * 1000.0, 2),
            }
            tracker.timing = burst_timing
            metadata: dict[str, Any] = {
                "frame_count": len(frame_meta_list),
                "interval_ms": clamped_interval_ms,
                "interval_ticks": clamped_interval_ticks,
                "cols": cols,
                "rows": rows,
                "grid": f"{cols}x{rows}",
                "frames": frame_meta_list,
                "viewer_url": web_server.viewer_public_url,
                "sim_paused": sim_paused_burst,
                "paused": sim_paused_burst,
                "agent_paused": pause_gate.paused,
                "sync_guarantee": result.get("sync_guarantee", "best_effort"),
                "_timing": burst_timing,
            }
            return [
                Image(data=sheet_bytes, format="jpeg").to_image_content(),
                TextContent(type="text", text=json.dumps(metadata)),
            ]

    return mcp
