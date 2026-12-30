from __future__ import annotations

import asyncio
import base64
import json
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import TextContent
from pydantic import BaseModel, ConfigDict, Field

from godot_livemcp import __version__
from godot_livemcp.config import GodotNotFoundError
from godot_livemcp.discovery import SessionManifest, list_live_sessions
from godot_livemcp.frame_buffer import FrameRingBuffer, stitch_contact_sheet
from godot_livemcp.godot_client import (
    GodotClientError,
    GodotRpcError,
    GodotSessionManager,
)
from godot_livemcp.pause_gate import PauseGate
from godot_livemcp.protocol import Gav1Frame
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
TimeCommand = Literal["pause", "resume", "set_time_scale", "step_ticks"]
PhysicsSpace = Literal["3d", "2d"]
PhysicsQueryType = Literal["raycast", "sphere", "circle"]
LogLevel = Literal["all", "info", "warning", "error"]


class SequenceStep(BaseModel):
    """Single scheduled step inside godot_run_sequence."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    type: SequenceStepType | None = Field(
        default=None,
        description=(
            "Step type: 'action', 'key', 'mouse_move', 'mouse_button', "
            "'mouse_click', 'mouse_drag', 'mouse_wheel', 'capture', 'burst', 'marker', or 'wait'."
        ),
    )
    kind: SequenceStepType | None = Field(
        default=None,
        description="Alias for 'type' when matching godot_input syntax.",
    )
    at_tick: int | None = Field(
        default=None,
        ge=0,
        description="Absolute physics tick offset from sequence start.",
    )
    delay_ms: int | float | None = Field(
        default=None,
        ge=0,
        description="Cumulative delay in milliseconds after the previous step.",
    )
    action: str | None = Field(
        default=None,
        description="InputMap action name (required when type='action').",
    )
    key: str | None = Field(
        default=None,
        description="Key name such as 'W', 'Space', or 'Shift' (required when type='key').",
    )
    mode: InputMode | None = Field(
        default=None,
        description="Input actuation mode: 'press', 'release', 'tap', 'hold', or 'double_tap'.",
    )
    strength: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Analog strength 0.0..1.0 for type='action'.",
    )
    duration_ticks: int | None = Field(
        default=None,
        ge=1,
        le=6000,
        description="Duration in physics ticks for tap/hold/double_tap/mouse_drag/wait.",
    )
    duration_ms: int | None = Field(
        default=None,
        ge=1,
        le=120000,
        description="Duration in milliseconds (alternative to duration_ticks).",
    )
    position: list[float] | None = Field(
        default=None,
        description="Viewport pixel [x, y] coordinates for mouse events.",
    )
    norm_pos: list[float] | None = Field(
        default=None,
        description="Resolution-independent normalized [0..1, 0..1] viewport coordinates for mouse events.",
    )
    world_pos: list[float] | None = Field(
        default=None,
        description="World coordinates [x, y, z] (3D) or [x, y] (2D) projected through the active main camera.",
    )
    from_pos: list[float] | None = Field(
        default=None,
        alias="from",
        description="Drag start pixel [x, y] coordinates for type='mouse_drag'.",
    )
    from_norm: list[float] | None = Field(
        default=None,
        description="Drag start normalized [0..1, 0..1] coordinates for type='mouse_drag'.",
    )
    from_world: list[float] | None = Field(
        default=None,
        description="Drag start world [x, y, z] or [x, y] coordinates for type='mouse_drag'.",
    )
    to: list[float] | None = Field(
        default=None,
        description="Drag end pixel [x, y] coordinates for type='mouse_drag'.",
    )
    to_norm: list[float] | None = Field(
        default=None,
        description="Drag end normalized [0..1, 0..1] coordinates for type='mouse_drag'.",
    )
    to_world: list[float] | None = Field(
        default=None,
        description="Drag end world [x, y, z] or [x, y] coordinates for type='mouse_drag'.",
    )
    delta: list[float] | None = Field(
        default=None,
        description="Relative [dx, dy] motion or scroll delta for mouse_move/mouse_drag/mouse_wheel.",
    )
    button: str | int | None = Field(
        default=None,
        description="Mouse button: 'left', 'right', 'middle', 'wheel_up', 'wheel_down', or 1..5.",
    )
    warp_mouse: bool | None = Field(
        default=None,
        description="Warp OS cursor (requires allow_warp_mouse=true in Project Settings).",
    )
    label: str | None = Field(
        default=None,
        description="Contact-sheet tile label (for type='capture', 'burst', or 'marker').",
    )
    frames: int | None = Field(
        default=None,
        ge=1,
        le=16,
        description="Number of burst frames to capture (for type='burst', alias 'count').",
    )
    count: int | None = Field(
        default=None,
        ge=1,
        le=16,
        description="Alias for 'frames' on type='burst'.",
    )
    every_ticks: int | None = Field(
        default=None,
        ge=1,
        le=600,
        description="Physics tick spacing between burst captures (for type='burst', alias 'interval_ticks').",
    )
    interval_ticks: int | None = Field(
        default=None,
        ge=1,
        le=600,
        description="Alias for 'every_ticks' on type='burst'.",
    )
    view_override: dict[str, Any] | None = Field(
        default=None,
        description="Temporary view config dict for a single capture or burst step (e.g. {'preset': 'front'}).",
    )
    jpeg_quality: float | None = Field(
        default=None,
        ge=0.3,
        le=0.95,
        description="JPEG quality 0.3..0.95 for type='capture' or 'burst'.",
    )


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


def _serialize_session(manifest: SessionManifest) -> dict[str, Any]:
    # Never expose the Godot session auth token over MCP tool outputs.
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
        "viewer_url": manifest.viewer_url,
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
    __slots__ = ("status",)

    def __init__(self) -> None:
        self.status = "ok"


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
                record_fn(tool_name, summary, elapsed_ms, tracker.status)

    @mcp.tool()
    async def godot_launch(
        project_path: str,
        scene: str | None = None,
        godot_path: str | None = None,
        headless: bool = False,
        extra_args: list[str] | None = None,
    ) -> dict[str, Any]:
        """Launch a Godot 4.4+ project and attach the authenticated live bridge."""
        async with _track(
            "godot_launch",
            {"scene": scene, "headless": headless},
        ):
            info = await session.launch(
                project_path=project_path,
                scene=scene,
                godot_path=godot_path,
                headless=headless,
                extra_args=extra_args,
            )
            await web_server.sync_stream_state()
            info["viewer_url"] = web_server.viewer_url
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
    ) -> dict[str, Any]:
        """Attach to a running Godot LiveMCP session (such as an F5 editor run)."""
        async with _track("godot_connect", {"pid": pid, "port": port}):
            info = await session.connect(
                project_path=project_path,
                pid=pid,
                port=port,
                force_takeover=force_takeover,
            )
            await web_server.sync_stream_state()
            info["viewer_url"] = web_server.viewer_url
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
    async def godot_stop(force_kill: bool = False) -> dict[str, Any]:
        """Disconnect and stop the managed Godot instance (or detach from F5)."""
        async with _track("godot_stop", {"force_kill": force_kill}):
            res = await session.stop(force_kill=force_kill)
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
        scene_path: Annotated[
            str | None,
            Field(
                description=(
                    "Optional safe res://*.tscn or res://*.scn path to switch scenes. "
                    "Omit to reload the currently active scene."
                )
            ),
        ] = None,
        unpause: Annotated[
            bool,
            Field(description="If true (default), unpause SceneTree before reloading."),
        ] = True,
        wait_frames: Annotated[
            int,
            Field(ge=0, le=30, description="Process frames to wait after reload so the new scene is ready."),
        ] = 2,
    ) -> dict[str, Any]:
        """Reload the active Godot scene (or switch to a safe res:// scene) and cancel held inputs for clean A/B tests."""
        async with _track(
            "godot_reload_scene",
            {"scene_path": scene_path, "unpause": unpause},
        ) as tracker:
            blocked = pause_gate.check_mutating_allowed("godot_reload_scene")
            if blocked is not None:
                tracker.status = "paused_by_user"
                return blocked

            params: dict[str, Any] = {
                "unpause": bool(unpause),
                "wait_frames": max(0, min(30, int(wait_frames))),
            }
            if scene_path is not None and scene_path.strip():
                params["scene_path"] = scene_path.strip()
            return await session.rpc("scene.reload", params, timeout=10.0)

    @mcp.tool()
    async def godot_open_viewer() -> dict[str, Any]:
        """Open the authenticated Live Web Viewer in a local browser window."""
        async with _track("godot_open_viewer"):
            return web_server.open_in_browser()

    @mcp.tool()
    async def godot_set_view(
        view_source: Annotated[
            ViewSource | None,
            Field(description="Camera source: 'main', 'detached_3d', or 'detached_2d'."),
        ] = None,
        camera_mode: Annotated[
            CameraMode | None,
            Field(description="Camera rig mode: 'game_camera', 'free_3d', 'orbit_3d', 'free_2d', or 'follow_2d'."),
        ] = None,
        preset: Annotated[
            OrbitPreset | None,
            Field(
                description=(
                    "3D orbit preset using Godot -Z forward convention: 'front' (camera at -Z facing character front), "
                    "'back' (+Z behind), 'side_right' (+X), 'side_left' (-X), 'top', 'three_quarter' (front-right), 'low_angle'."
                )
            ),
        ] = None,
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
        auto_frame: Annotated[
            bool | None,
            Field(description="If true in detached_3d orbit_3d with target_path, automatically compute center offset and distance from the target's visual AABB."),
        ] = None,
        auto_frame_margin: Annotated[
            float | None,
            Field(ge=1.05, le=3.0, description="Framing margin multiplier when auto_frame=true (1.05..3.0, default 1.35)."),
        ] = None,
        projection: Annotated[
            ProjectionMode | None,
            Field(description="3D camera projection: 'perspective' or 'orthogonal'."),
        ] = None,
        fov: float | None = None,
        ortho_size: float | None = None,
        near: float | None = None,
        far: float | None = None,
        cull_mask: int | None = None,
        zoom: float | list[float] | None = None,
        aspect_preset: Annotated[
            AspectPreset | None,
            Field(description="Aspect preset: 'landscape_sd', 'landscape_md', 'landscape_hd', 'portrait_md' (9:16), 'portrait_hd', or 'square'."),
        ] = None,
        width: int | None = None,
        height: int | None = None,
        reset: bool = False,
    ) -> dict[str, Any]:
        """Configure the agent camera view source, mode, orbit preset (Godot -Z forward), projection, and aspect ratio."""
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
            return await session.rpc("view.set_config", config, timeout=5.0)

    @mcp.tool(structured_output=False)
    async def godot_look(
        width: int | None = None,
        height: int | None = None,
        jpeg_quality: float = 0.75,
        view_override: dict[str, Any] | None = None,
        views: Annotated[
            list[str | dict[str, Any]] | None,
            Field(
                description=(
                    "Optional list of 1..4 views to capture on the same tick and stitch into one labeled contact sheet. "
                    "Each entry can be a preset name ('front', 'back', 'side_right', 'side_left', 'top', 'three_quarter', 'low_angle', 'main') "
                    "or a view_override dict (merged over shared view_override)."
                )
            ),
        ] = None,
        freeze_tick: Annotated[
            bool,
            Field(description="When capturing multiple views, briefly pause SceneTree so all angles share the exact same physics tick."),
        ] = True,
    ) -> list[Any]:
        """Capture a single viewport JPEG frame, or 2..4 views on the same tick stitched into a labeled contact sheet."""
        async with _track(
            "godot_look",
            {
                "width": width,
                "height": height,
                "jpeg_quality": jpeg_quality,
                "views": len(views) if views is not None else None,
            },
        ):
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
                multi_res = await session.rpc(
                    "view.capture_multi",
                    {
                        "views": normalized_views,
                        "jpeg_quality": clamped_quality,
                        "freeze_tick": effective_freeze,
                    },
                    timeout=20.0,
                )
                raw_frames = multi_res.get("frames")
                frame_items = raw_frames if isinstance(raw_frames, list) else []
                gav1_frames: list[Gav1Frame] = []
                labels: list[str] = []
                frame_meta_list: list[dict[str, Any]] = []
                for idx, item in enumerate(frame_items):
                    if not isinstance(item, dict):
                        continue
                    jpeg_b64 = item.get("jpeg_base64")
                    if not isinstance(jpeg_b64, str) or not jpeg_b64:
                        continue
                    jpeg_bytes = base64.b64decode(jpeg_b64)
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
                    frame_meta_list.append({k: v for k, v in item.items() if k != "jpeg_base64"})
                if not gav1_frames:
                    raise RuntimeError("Godot returned no frames for multi-view capture")
                cols, rows = _burst_grid_dimensions(len(gav1_frames))
                sheet_bytes = await asyncio.to_thread(
                    stitch_contact_sheet,
                    gav1_frames,
                    labels,
                    max_frames=4,
                )
                meta_payload: dict[str, Any] = {
                    "view_count": len(frame_meta_list),
                    "cols": cols,
                    "rows": rows,
                    "grid": f"{cols}x{rows}",
                    "frozen_tick": bool(multi_res.get("frozen_tick", effective_freeze)),
                    "frozen_physics_tick": multi_res.get("frozen_physics_tick"),
                    "frames": frame_meta_list,
                    "viewer_url": web_server.viewer_url,
                    "paused": pause_gate.paused,
                }
                return [
                    Image(data=sheet_bytes, format="jpeg").to_image_content(),
                    TextContent(type="text", text=json.dumps(meta_payload)),
                ]

            params: dict[str, Any] = {
                "jpeg_quality": clamped_quality,
            }
            if override:
                params["view_override"] = override

            result = await session.rpc("view.capture_once", params, timeout=10.0)
            jpeg_b64 = result.get("jpeg_base64")
            if not isinstance(jpeg_b64, str) or not jpeg_b64:
                raise RuntimeError("Godot returned an empty JPEG capture payload")
            jpeg_bytes = base64.b64decode(jpeg_b64)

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

            meta_payload = {k: v for k, v in result.items() if k != "jpeg_base64"}
            meta_payload["viewer_url"] = web_server.viewer_url
            meta_payload["paused"] = pause_gate.paused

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
        kind: Annotated[
            InputKind,
            Field(description="Input kind: 'action', 'key', 'mouse_move', 'mouse_button', 'mouse_click', 'mouse_drag', or 'mouse_wheel'."),
        ],
        action: str | None = None,
        key: str | None = None,
        mode: Annotated[
            InputMode | None,
            Field(description="Actuation mode: 'press', 'release', 'tap', 'hold', or 'double_tap'."),
        ] = None,
        duration_ticks: int | None = None,
        duration_ms: int | None = None,
        position: list[float] | None = None,
        norm_pos: Annotated[
            list[float] | None,
            Field(description="Resolution-independent normalized [0..1, 0..1] viewport coordinates for mouse events."),
        ] = None,
        world_pos: Annotated[
            list[float] | None,
            Field(description="World coordinates [x, y, z] (3D) or [x, y] (2D) projected through the active main viewport camera."),
        ] = None,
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
        steps: Annotated[
            list[SequenceStep],
            Field(
                description=(
                    "Ordered sequence steps (max 256). Each step sets 'type' (or alias 'kind'): "
                    "action/key/mouse_*/capture/burst/marker/wait, scheduled by 'at_tick' or cumulative 'delay_ms' "
                    "(or 'duration_ticks'/'duration_ms' on wait steps)."
                )
            ),
        ],
        capture_interval_ticks: Annotated[
            int,
            Field(ge=0, description="Automatically capture a frame every N physics ticks (0 disables)."),
        ] = 0,
        capture_interval_ms: Annotated[
            int,
            Field(ge=0, description="Automatically capture a frame every N milliseconds (0 disables)."),
        ] = 0,
        max_captures: Annotated[
            int,
            Field(ge=0, le=16, description="Maximum number of frames stitched into the contact sheet (0..16, default 9)."),
        ] = 9,
        pause_after: Annotated[
            bool,
            Field(description="If true, pause SceneTree immediately on the final physics tick so the pose stays frozen."),
        ] = False,
        record_telemetry: Annotated[
            TelemetryRecordMode,
            Field(description="Synchronized agent_telemetry recording mode: 'none', 'on_capture', or 'per_tick'."),
        ] = "none",
        track_nodes: Annotated[
            list[str] | dict[str, list[str]] | None,
            Field(
                description=(
                    "Optional node paths (list of paths or map of node_path -> property expressions) sampled automatically "
                    "into telemetry['tracked_nodes'] on every capture/tick without needing custom game telemetry hooks."
                )
            ),
        ] = None,
        telemetry_interval_ticks: Annotated[
            int,
            Field(ge=1, le=600, description="Physics tick stride when record_telemetry='per_tick'."),
        ] = 1,
        max_telemetry_samples: Annotated[
            int,
            Field(ge=1, le=600, description="Maximum per-tick telemetry samples returned when record_telemetry='per_tick'."),
        ] = 240,
        include_performance: Annotated[
            bool,
            Field(description="Include engine Performance monitors in recorded sequence telemetry."),
        ] = False,
    ) -> list[Any]:
        """Run an ordered input sequence with inline capture/burst/marker steps, pause_after freeze, track_nodes, and synchronized telemetry."""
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
                "record_telemetry": record_telemetry,
                "telemetry_interval_ticks": max(1, min(600, int(telemetry_interval_ticks))),
                "max_telemetry_samples": max(1, min(600, int(max_telemetry_samples))),
                "include_performance": bool(include_performance),
            }
            if track_nodes is not None:
                params["track_nodes"] = track_nodes
            result = await session.rpc("input.run_sequence", params, timeout=30.0)

            raw_frames = result.get("frames")
            frame_items = raw_frames if isinstance(raw_frames, list) else []
            gav1_frames: list[Gav1Frame] = []
            labels: list[str] = []
            frame_meta_list: list[dict[str, Any]] = []

            for idx, item in enumerate(frame_items):
                if not isinstance(item, dict):
                    continue
                jpeg_b64 = item.get("jpeg_base64")
                if not isinstance(jpeg_b64, str) or not jpeg_b64:
                    continue
                jpeg_bytes = base64.b64decode(jpeg_b64)
                physics_tick = int(item.get("physics_tick", 0))
                label = str(item.get("label") or f"#{idx + 1} t={physics_tick}")
                gav1_frames.append(
                    Gav1Frame(
                        frame_id=int(item.get("frame_id", idx + 1)),
                        timestamp_ms=int(item.get("timestamp_ms", 0)),
                        physics_tick=physics_tick,
                        width=int(item.get("width", 0)),
                        height=int(item.get("height", 0)),
                        meta={"label": label, "source": "sequence"},
                        jpeg_bytes=jpeg_bytes,
                    )
                )
                labels.append(label)
                frame_meta_list.append({k: v for k, v in item.items() if k != "jpeg_base64"})

            summary: dict[str, Any] = {
                "ok": bool(result.get("ok", True)),
                "timeline": result.get("timeline", []),
                "frames": frame_meta_list,
                "frame_count": len(frame_meta_list),
                "viewer_url": web_server.viewer_url,
                "paused": bool(result.get("paused", False)),
                "agent_paused": pause_gate.paused,
                "started_while_paused": bool(result.get("started_while_paused", False)),
            }
            if "telemetry_samples" in result:
                summary["telemetry_samples"] = result["telemetry_samples"]
                summary["telemetry_truncated"] = bool(result.get("telemetry_truncated", False))
            if "cancelled" in result:
                summary["cancelled"] = bool(result["cancelled"])
            if "capture_errors" in result:
                summary["capture_errors"] = result["capture_errors"]

            if not gav1_frames:
                return [TextContent(type="text", text=json.dumps(summary))]

            sheet_bytes = await asyncio.to_thread(
                stitch_contact_sheet,
                gav1_frames,
                labels,
                max_frames=max(1, clamped_max),
                max_sheet_width=1920 if len(gav1_frames) > 9 else None,
            )
            return [
                Image(data=sheet_bytes, format="jpeg").to_image_content(),
                TextContent(type="text", text=json.dumps(summary)),
            ]

    @mcp.tool(structured_output=False)
    async def godot_time_control(
        command: Annotated[
            TimeCommand,
            Field(description="Time command: 'pause', 'resume', 'set_time_scale', or 'step_ticks'."),
        ],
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
                timeout = max(timeout, (float(ticks) / 30.0) + 10.0)
            result = await session.rpc("time.control", params, timeout=timeout)

            raw_frame = result.get("frame")
            if isinstance(raw_frame, dict):
                jpeg_b64 = raw_frame.get("jpeg_base64")
                if isinstance(jpeg_b64, str) and jpeg_b64:
                    jpeg_bytes = base64.b64decode(jpeg_b64)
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
                    frame_meta = {k: v for k, v in raw_frame.items() if k != "jpeg_base64"}
                    payload = {k: v for k, v in result.items() if k != "frame"}
                    payload["frame"] = frame_meta
                    payload["viewer_url"] = web_server.viewer_url
                    return [
                        Image(data=jpeg_bytes, format="jpeg").to_image_content(),
                        TextContent(type="text", text=json.dumps(payload)),
                    ]

            return [TextContent(type="text", text=json.dumps(result))]

    @mcp.tool()
    async def godot_scene_tree(
        root_path: str = "/root",
        max_depth: int = 4,
        class_filter: str = "",
        group_filter: str = "",
        max_nodes: int = 250,
    ) -> dict[str, Any]:
        """Inspect a bounded, filterable snapshot of the live SceneTree."""
        params: dict[str, Any] = {
            "root_path": root_path,
            "max_depth": int(max_depth),
            "class_filter": class_filter,
            "group_filter": group_filter,
            "max_nodes": int(max_nodes),
        }
        async with _track("godot_scene_tree", {"root_path": root_path, "max_depth": max_depth}):
            return await session.rpc("telemetry.scene_tree", params, timeout=5.0)

    @mcp.tool()
    async def godot_inspect_node(
        node_path: str,
        properties: Annotated[
            list[str] | None,
            Field(
                description=(
                    "Optional property names or read-only dotted/indexed path expressions "
                    "(e.g. 'stats.hp', 'legs[0].phase', 'global_position.x')."
                )
            ),
        ] = None,
        object_depth: Annotated[
            int,
            Field(
                ge=0,
                le=2,
                description="Expansion depth (0..2, default 0) for nested Resource/RefCounted objects with circular reference protection.",
            ),
        ] = 0,
    ) -> dict[str, Any]:
        """Inspect properties of a live node (supports object_depth 0..2 and dotted/indexed path expressions)."""
        params: dict[str, Any] = {
            "node_path": node_path,
            "object_depth": max(0, min(2, int(object_depth))),
        }
        if properties is not None:
            params["properties"] = properties
        async with _track("godot_inspect_node", {"node_path": node_path, "object_depth": object_depth}):
            return await session.rpc("telemetry.inspect_node", params, timeout=5.0)

    @mcp.tool()
    async def godot_telemetry(
        include_performance: bool = True,
        include_custom: bool = True,
        snapshot_at_physics_end: bool = True,
    ) -> dict[str, Any]:
        """Return Performance monitors, custom monitors, and agent_telemetry providers."""
        params: dict[str, Any] = {
            "include_performance": bool(include_performance),
            "include_custom": bool(include_custom),
            "snapshot_at_physics_end": bool(snapshot_at_physics_end),
        }
        async with _track("godot_telemetry", params):
            result = await session.rpc("telemetry.snapshot", params, timeout=5.0)
            update_fn = getattr(web_server, "update_telemetry", None)
            if callable(update_fn) and isinstance(result, dict):
                update_fn(result)
            return result

    @mcp.tool()
    async def godot_physics_query(
        space: Annotated[
            PhysicsSpace,
            Field(description="Physics world space: '3d' or '2d'."),
        ],
        query_type: Annotated[
            PhysicsQueryType,
            Field(description="Query type: 'raycast' or 'sphere' (3d) / 'circle' (2d)."),
        ],
        origin: list[float] | dict[str, float],
        target: list[float] | dict[str, float] | None = None,
        radius: float | None = None,
        collision_mask: int = 0xFFFFFFFF,
        exclude_paths: list[str] | None = None,
        collide_with_areas: bool = False,
        collide_with_bodies: bool = True,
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
        level: Annotated[
            LogLevel,
            Field(description="Log level filter: 'all', 'info', 'warning', or 'error'."),
        ] = "all",
        limit: int = 100,
        contains: Annotated[
            str,
            Field(description="Optional case-insensitive substring filter applied to log messages/file/function."),
        ] = "",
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
        view_override: dict[str, Any] | None = None,
        jpeg_quality: float = 0.75,
    ) -> list[Any]:
        """Capture 2..9 frames spaced by interval_ms and return a labeled contact-sheet."""
        async with _track(
            "godot_capture_burst",
            {"count": count, "interval_ms": interval_ms},
        ):
            clamped_count = max(2, min(9, int(count)))
            clamped_interval_ms = max(0, min(5000, int(interval_ms)))
            clamped_quality = max(0.3, min(0.95, float(jpeg_quality)))
            override = dict(view_override) if isinstance(view_override, dict) and view_override else None

            gav1_frames: list[Gav1Frame] = []
            frame_meta_list: list[dict[str, Any]] = []

            for idx in range(clamped_count):
                if idx > 0 and clamped_interval_ms > 0:
                    await asyncio.sleep(clamped_interval_ms / 1000.0)
                params: dict[str, Any] = {"jpeg_quality": clamped_quality}
                if override is not None:
                    params["view_override"] = override
                result = await session.rpc("view.capture_once", params, timeout=10.0)
                jpeg_b64 = result.get("jpeg_base64")
                if not isinstance(jpeg_b64, str) or not jpeg_b64:
                    raise RuntimeError(f"Godot returned an empty JPEG payload on burst frame {idx + 1}")
                jpeg_bytes = base64.b64decode(jpeg_b64)
                frame_meta = result.get("meta")
                meta_dict = frame_meta if isinstance(frame_meta, dict) else {}
                gav1_frames.append(
                    Gav1Frame(
                        frame_id=int(result.get("frame_id", idx + 1)),
                        timestamp_ms=int(result.get("timestamp_ms", 0)),
                        physics_tick=int(result.get("physics_tick", 0)),
                        width=int(result.get("width", 0)),
                        height=int(result.get("height", 0)),
                        meta=meta_dict,
                        jpeg_bytes=jpeg_bytes,
                    )
                )
                frame_meta_list.append({k: v for k, v in result.items() if k != "jpeg_base64"})

            cols, rows = _burst_grid_dimensions(len(gav1_frames))
            sheet_bytes = await asyncio.to_thread(stitch_contact_sheet, gav1_frames)
            metadata: dict[str, Any] = {
                "frame_count": len(frame_meta_list),
                "interval_ms": clamped_interval_ms,
                "cols": cols,
                "rows": rows,
                "grid": f"{cols}x{rows}",
                "frames": frame_meta_list,
                "viewer_url": web_server.viewer_url,
                "paused": pause_gate.paused,
            }
            return [
                Image(data=sheet_bytes, format="jpeg").to_image_content(),
                TextContent(type="text", text=json.dumps(metadata)),
            ]

    return mcp
