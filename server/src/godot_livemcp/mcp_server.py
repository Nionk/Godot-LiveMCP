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

    @mcp.tool(structured_output=False)
    async def godot_look(
        width: int | None = None,
        height: int | None = None,
        jpeg_quality: float = 0.75,
    ) -> list[Any]:
        """Capture a single main viewport JPEG frame and return image plus metadata."""
        params: dict[str, Any] = {
            "jpeg_quality": max(0.3, min(0.95, float(jpeg_quality))),
        }
        if width is not None and height is not None:
            params["view_override"] = {"width": int(width), "height": int(height)}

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
