from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from godot_livemcp.config import ServerConfig
from godot_livemcp.frame_buffer import FrameRingBuffer
from godot_livemcp.godot_client import GodotSessionManager
from godot_livemcp.mcp_server import create_mcp_server
from godot_livemcp.pause_gate import PauseGate
from godot_livemcp.web_server import ViewerWebServer


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="godot-livemcp",
        description="Godot LiveMCP companion MCP server and Live Web Viewer",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default="stdio",
        help="MCP transport protocol (default: stdio)",
    )
    parser.add_argument(
        "--mcp-port",
        type=int,
        default=8000,
        help="Port for streamable-http MCP transport (default: 8000)",
    )
    parser.add_argument(
        "--viewer-port",
        type=int,
        default=8765,
        help="Preferred localhost port for the Live Web Viewer (default: 8765)",
    )
    parser.add_argument(
        "--public-mjpg",
        action="store_true",
        default=False,
        help="Allow unauthenticated read-only localhost access to /stream.mjpg",
    )
    parser.add_argument(
        "--log-file",
        type=str,
        default=None,
        help="Optional log file path (default: stderr only)",
    )
    parser.add_argument(
        "--allow-unsafe-launch-args",
        action="store_true",
        default=False,
        help="Allow arbitrary extra_args in godot_launch (disables CLI flag allowlist)",
    )
    return parser


def _configure_logging(log_file: str | None) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if log_file:
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )
    logging.getLogger("aiohttp.access").setLevel(logging.CRITICAL)
    logging.getLogger("aiohttp.access").propagate = False


async def _run_server(args: argparse.Namespace) -> None:
    config = ServerConfig(
        viewer_port=args.viewer_port,
        public_mjpg=bool(args.public_mjpg),
        allow_unsafe_launch_args=bool(args.allow_unsafe_launch_args),
    )
    frame_buffer = FrameRingBuffer(
        max_frames=config.ring_buffer_frames,
        max_bytes=config.ring_buffer_max_bytes,
    )
    pause_gate = PauseGate()
    session = GodotSessionManager(config, frame_buffer)
    web_server = ViewerWebServer(config, session, frame_buffer, pause_gate)
    mcp = create_mcp_server(session, web_server, frame_buffer, pause_gate)

    await web_server.start()
    try:
        if args.transport == "stdio":
            await mcp.run_stdio_async()
        else:
            await mcp.run_streamable_http_async(
                host="127.0.0.1",
                port=args.mcp_port,
            )
    finally:
        await session.stop(force_kill=False)
        await web_server.stop()


def main(argv: list[str] | None = None) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)
    _configure_logging(args.log_file)
    try:
        asyncio.run(_run_server(args))
    except KeyboardInterrupt:
        pass
