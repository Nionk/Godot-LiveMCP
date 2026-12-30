from __future__ import annotations

import base64
import json
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

from mcp.server.mcpserver import Image, MCPServer
from mcp.types import TextContent

from godot_livemcp import __version__
from godot_livemcp.discovery import SessionManifest, list_live_sessions
from godot_livemcp.frame_buffer import FrameRingBuffer
from godot_livemcp.godot_client import GodotSessionManager
from godot_livemcp.pause_gate import PauseGate
from godot_livemcp.protocol import Gav1Frame
from godot_livemcp.web_server import ViewerWebServer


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


def create_mcp_server(
    session: GodotSessionManager,
    web_server: ViewerWebServer,
    frame_buffer: FrameRingBuffer,
    pause_gate: PauseGate,
    *,
    lifespan: Callable[[MCPServer[Any]], AbstractAsyncContextManager[Any]] | None = None,
) -> MCPServer:
    """Create the Phase 0 Godot LiveMCP server using mcp 2.x MCPServer."""
    mcp = MCPServer(
        name="godot-livemcp",
        version=__version__,
        log_level="WARNING",
        lifespan=lifespan,
    )

    @mcp.tool()
    async def godot_launch(
        project_path: str,
        scene: str | None = None,
        godot_path: str | None = None,
        headless: bool = False,
        extra_args: list[str] | None = None,
    ) -> dict[str, Any]:
        """Launch a Godot 4.4+ project and attach the authenticated live bridge."""
        info = await session.launch(
            project_path=project_path,
            scene=scene,
            godot_path=godot_path,
            headless=headless,
            extra_args=extra_args,
        )
        await web_server.sync_stream_state()
        info["viewer_url"] = web_server.viewer_url
        return info

    @mcp.tool()
    async def godot_list_sessions() -> dict[str, Any]:
        """List live local Godot LiveMCP sessions without exposing auth tokens."""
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
        info = await session.connect(
            project_path=project_path,
            pid=pid,
            port=port,
            force_takeover=force_takeover,
        )
        await web_server.sync_stream_state()
        info["viewer_url"] = web_server.viewer_url
        return info

    @mcp.tool()
    async def godot_stop(force_kill: bool = False) -> dict[str, Any]:
        """Disconnect and stop the managed Godot instance (or detach from F5)."""
        return await session.stop(force_kill=force_kill)

    @mcp.tool()
    async def godot_open_viewer() -> dict[str, Any]:
        """Open the authenticated Live Web Viewer in a local browser window."""
        return web_server.open_in_browser()

    @mcp.tool()
    async def godot_set_view(
        view_source: str | None = None,
        camera_mode: str | None = None,
        preset: str | None = None,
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
        projection: str | None = None,
        fov: float | None = None,
        ortho_size: float | None = None,
        near: float | None = None,
        far: float | None = None,
        cull_mask: int | None = None,
        zoom: float | list[float] | None = None,
        aspect_preset: str | None = None,
        width: int | None = None,
        height: int | None = None,
        reset: bool = False,
    ) -> dict[str, Any]:
        """Configure the agent camera view source, mode, orbit preset, projection, and aspect ratio."""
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
        return await session.rpc("view.set_config", config, timeout=5.0)

    @mcp.tool(structured_output=False)
    async def godot_look(
        width: int | None = None,
        height: int | None = None,
        jpeg_quality: float = 0.75,
        view_override: dict[str, Any] | None = None,
    ) -> list[Any]:
        """Capture a single viewport JPEG frame (with optional temporary view override)."""
        params: dict[str, Any] = {
            "jpeg_quality": max(0.3, min(0.95, float(jpeg_quality))),
        }
        override: dict[str, Any] = {}
        if isinstance(view_override, dict):
            override.update(view_override)
        if width is not None and height is not None:
            override["width"] = int(width)
            override["height"] = int(height)
        if override:
            params["view_override"] = override

        result = await session.rpc("view.capture_once", params, timeout=10.0)
        jpeg_b64 = result.get("jpeg_base64")
        if not isinstance(jpeg_b64, str) or not jpeg_b64:
            raise RuntimeError("Godot returned an empty JPEG capture payload")
        jpeg_bytes = base64.b64decode(jpeg_b64)

        frame_meta = result.get("meta")
        meta_dict = frame_meta if isinstance(frame_meta, dict) else {}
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

    return mcp
