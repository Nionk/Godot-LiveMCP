from __future__ import annotations

import asyncio
import base64
import binascii
import hmac
import json
import logging
import mimetypes
import os
import shutil
import subprocess
import webbrowser
from pathlib import Path
from typing import Any, Coroutine

from aiohttp import WSMsgType, web

from godot_livemcp.config import ServerConfig, generate_token
from godot_livemcp.frame_buffer import FrameRingBuffer, export_clip
from godot_livemcp.godot_client import GodotClientError, GodotRpcError, GodotSessionManager
from godot_livemcp.pause_gate import PauseGate
from godot_livemcp.protocol import MAX_FRAME_BYTES, ProtocolError, decode_gav1

logger = logging.getLogger(__name__)

_AUTH_TIMEOUT_S = 2.0
_WS_CLOSE_UNAUTHORIZED = 4001
_MJPG_BOUNDARY = "frame"
_MJPG_QUEUE_SIZE = 2
_MJPG_POLL_INTERVAL_S = 0.1
_VIEWER_DIR = Path(__file__).resolve().parent / "viewer"
_APP_BROWSER_CANDIDATES = (
    "chrome",
    "google-chrome",
    "chromium",
    "chromium-browser",
    "msedge",
    "brave",
    "brave-browser",
)


class ViewerWebServer:
    """Embedded localhost aiohttp Live Web Viewer server with strict auth."""

    def __init__(
        self,
        config: ServerConfig,
        session: GodotSessionManager,
        frame_buffer: FrameRingBuffer,
        pause_gate: PauseGate,
    ) -> None:
        self._config = config
        self._session = session
        self._frame_buffer = frame_buffer
        self._pause_gate = pause_gate
        self._viewer_token = generate_token()
        self._host = config.viewer_host or "127.0.0.1"
        self._port = 0

        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._ws_clients: set[web.WebSocketResponse] = set()
        self._mjpg_clients: set[asyncio.Queue[bytes | None]] = set()
        self._stream_active_requested = False
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._latest_raw_frame: bytes | None = None
        self._stopping = False

    @property
    def viewer_token(self) -> str:
        return self._viewer_token

    @property
    def port(self) -> int:
        return self._port

    @property
    def viewer_url(self) -> str:
        if self._port <= 0:
            return ""
        return f"http://127.0.0.1:{self._port}/?token={self._viewer_token}"

    @property
    def has_stream_clients(self) -> bool:
        return bool(self._ws_clients or self._mjpg_clients)

    async def start(self) -> str:
        if self._runner is not None and self._port > 0:
            return self.viewer_url

        self._stopping = False
        app = web.Application(client_max_size=MAX_FRAME_BYTES)
        app.router.add_get("/", self._handle_index)
        app.router.add_get("/ws/viewer", self._handle_ws_viewer)
        app.router.add_get("/api/snapshot", self._handle_snapshot)
        app.router.add_post("/api/clip", self._handle_clip)
        app.router.add_get("/stream.mjpg", self._handle_stream_mjpg)
        app.router.add_get("/{asset_path:.+}", self._handle_static)

        runner = web.AppRunner(app, access_log=None)
        await runner.setup()

        preferred_port = int(self._config.viewer_port)
        reuse_address: bool | None = False if os.name == "nt" else None
        site: web.TCPSite
        try:
            site = web.TCPSite(
                runner,
                self._host,
                preferred_port,
                reuse_address=reuse_address,
            )
            await site.start()
        except OSError as exc:
            if preferred_port == 0:
                await runner.cleanup()
                raise
            logger.warning(
                "Viewer port %s busy (%s); falling back to ephemeral port",
                preferred_port,
                exc,
            )
            site = web.TCPSite(
                runner,
                self._host,
                0,
                reuse_address=reuse_address,
            )
            try:
                await site.start()
            except BaseException:
                await runner.cleanup()
                raise

        actual_port = self._extract_bound_port(site)
        self._runner = runner
        self._site = site
        self._port = actual_port

        self._session.set_frame_callback(self.broadcast_frame)
        self._session.set_event_callback(self.broadcast_event)
        self._session.set_viewer_url(self.viewer_url)
        logger.info("Live Web Viewer listening on http://%s:%d/", self._host, self._port)
        return self.viewer_url

    async def stop(self) -> None:
        self._stopping = True
        self._stream_active_requested = False

        self._session.set_viewer_url(None)
        self._session.set_frame_callback(None)
        self._session.set_event_callback(None)

        ws_clients = list(self._ws_clients)
        self._ws_clients.clear()
        for ws in ws_clients:
            if not ws.closed:
                try:
                    await ws.close(code=1001, message=b"Server shutting down")
                except Exception:
                    pass

        mjpg_clients = list(self._mjpg_clients)
        self._mjpg_clients.clear()
        for queue in mjpg_clients:
            self._enqueue_drop_oldest(queue, None)

        tasks = list(self._bg_tasks)
        self._bg_tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        runner = self._runner
        self._runner = None
        self._site = None
        self._port = 0
        if runner is not None:
            try:
                await runner.cleanup()
            except Exception:
                pass

    def broadcast_frame(self, frame_bytes: bytes) -> None:
        self._latest_raw_frame = frame_bytes
        for ws in list(self._ws_clients):
            if ws.closed:
                self._ws_clients.discard(ws)
                continue
            self._schedule_task(self._send_ws_bytes(ws, frame_bytes))

        if self._mjpg_clients:
            try:
                decoded = decode_gav1(frame_bytes)
            except ProtocolError as exc:
                logger.warning("Skipping corrupt GAV1 frame for MJPG stream: %s", exc)
                return
            for queue in list(self._mjpg_clients):
                self._enqueue_drop_oldest(queue, decoded.jpeg_bytes)

    def broadcast_event(self, event: dict[str, Any]) -> None:
        if isinstance(event, dict) and event.get("method") == "event.connection_status":
            params = event.get("params")
            if (
                isinstance(params, dict)
                and params.get("status") == "connected"
                and self.has_stream_clients
                and not self._stopping
            ):
                self._schedule_task(self.sync_stream_state())

        payload = json.dumps({"type": "event", "event": event}, separators=(",", ":"))
        for ws in list(self._ws_clients):
            if ws.closed:
                self._ws_clients.discard(ws)
                continue
            self._schedule_task(self._send_ws_text(ws, payload))

    async def sync_stream_state(self) -> None:
        desired = self.has_stream_clients
        self._stream_active_requested = desired
        if not self._session.is_connected:
            return
        await self._safe_set_stream_enabled(desired)

    def open_in_browser(self) -> dict[str, Any]:
        url = self.viewer_url
        if not url:
            return {
                "opened": False,
                "method": "none",
                "url": "",
                "error": "Viewer web server is not running",
            }

        browser = _find_app_browser()
        if browser is not None:
            try:
                subprocess.Popen(
                    [str(browser), f"--app={url}"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return {
                    "opened": True,
                    "method": "app_window",
                    "browser": str(browser),
                    "url": url,
                }
            except OSError as exc:
                logger.warning("Failed to launch browser app window (%s): %s", browser, exc)

        opened = bool(webbrowser.open(url, new=1))
        return {
            "opened": opened,
            "method": "webbrowser",
            "url": url,
        }

    def _extract_bound_port(self, site: web.TCPSite) -> int:
        server = getattr(site, "_server", None)
        sockets = getattr(server, "sockets", None) if server is not None else None
        if not sockets:
            raise RuntimeError("Failed to determine bound port for ViewerWebServer")
        return int(sockets[0].getsockname()[1])

    def _allowed_hosts(self) -> set[str]:
        return {
            f"127.0.0.1:{self._port}",
            f"localhost:{self._port}",
        }

    def _allowed_origins(self) -> set[str]:
        return {
            f"http://127.0.0.1:{self._port}",
            f"http://localhost:{self._port}",
        }

    def _validate_host_and_origin(self, request: web.Request) -> web.Response | None:
        host = request.headers.get("Host", "").strip().lower()
        if host not in self._allowed_hosts():
            return web.json_response({"error": "Invalid Host header"}, status=403)

        origin = request.headers.get("Origin")
        if origin is not None:
            if origin.strip().lower() not in self._allowed_origins():
                return web.json_response({"error": "Invalid Origin header"}, status=403)
        return None

    def _extract_bearer_token(self, request: web.Request) -> tuple[bool, str | None]:
        auth_header = request.headers.get("Authorization")
        if auth_header is None:
            return False, None
        parts = auth_header.strip().split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return True, None
        return True, parts[1].strip()

    def _token_matches(self, candidate: str | None) -> bool:
        if not isinstance(candidate, str) or not candidate:
            return False
        return hmac.compare_digest(candidate, self._viewer_token)

    def _check_http_auth(self, request: web.Request) -> web.Response | None:
        has_auth_header, bearer_token = self._extract_bearer_token(request)
        if has_auth_header:
            if not self._token_matches(bearer_token):
                return web.json_response({"error": "Unauthorized"}, status=401)
            return None

        query_token = request.query.get("token")
        if not self._token_matches(query_token):
            return web.json_response({"error": "Unauthorized"}, status=401)
        return None

    async def _handle_index(self, request: web.Request) -> web.StreamResponse:
        denied = self._validate_host_and_origin(request)
        if denied is not None:
            return denied

        index_path = _VIEWER_DIR / "index.html"
        if not index_path.is_file():
            return web.json_response({"error": "Viewer asset not found"}, status=404)
        return web.Response(
            body=index_path.read_bytes(),
            content_type="text/html",
            charset="utf-8",
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def _handle_static(self, request: web.Request) -> web.StreamResponse:
        denied = self._validate_host_and_origin(request)
        if denied is not None:
            return denied

        raw_rel = request.match_info.get("asset_path", "")
        if not raw_rel or raw_rel.startswith("/"):
            return web.json_response({"error": "Not found"}, status=404)

        viewer_root = _VIEWER_DIR.resolve()
        candidate = (viewer_root / raw_rel).resolve()
        if not candidate.is_relative_to(viewer_root):
            return web.json_response({"error": "Forbidden"}, status=403)
        if not candidate.is_file():
            return web.json_response({"error": "Not found"}, status=404)

        content_type, _ = mimetypes.guess_type(str(candidate))
        if candidate.suffix.lower() == ".js":
            content_type = "application/javascript"
        elif not content_type:
            content_type = "application/octet-stream"

        return web.Response(
            body=candidate.read_bytes(),
            content_type=content_type,
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def _handle_ws_viewer(self, request: web.Request) -> web.StreamResponse:
        denied = self._validate_host_and_origin(request)
        if denied is not None:
            return denied

        authenticated = False
        has_auth_header, bearer_token = self._extract_bearer_token(request)
        if has_auth_header:
            if not self._token_matches(bearer_token):
                return web.json_response({"error": "Unauthorized"}, status=401)
            authenticated = True
        elif "token" in request.query:
            if not self._token_matches(request.query.get("token")):
                return web.json_response({"error": "Unauthorized"}, status=401)
            authenticated = True

        if not authenticated and request.headers.get("Upgrade", "").strip().lower() != "websocket":
            return web.json_response({"error": "Unauthorized"}, status=401)

        ws = web.WebSocketResponse(max_msg_size=MAX_FRAME_BYTES)
        await ws.prepare(request)

        if not authenticated:
            if not await self._await_first_frame_auth(ws):
                if not ws.closed:
                    await ws.close(code=_WS_CLOSE_UNAUTHORIZED, message=b"Unauthorized")
                return ws

        await ws.send_json(
            {
                "type": "auth_ok",
                "connected": self._session.is_connected,
                "paused": self._pause_gate.paused,
                "peek_active": self._pause_gate.peek_active,
            }
        )

        self._ws_clients.add(ws)
        try:
            await self._on_stream_client_added()
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    self._handle_ws_text_message(ws, msg.data)
                elif msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                    break
        finally:
            self._ws_clients.discard(ws)
            if not self._stopping:
                await self._on_stream_client_removed()
        return ws

    async def _await_first_frame_auth(self, ws: web.WebSocketResponse) -> bool:
        try:
            msg = await asyncio.wait_for(ws.receive(), timeout=_AUTH_TIMEOUT_S)
        except asyncio.TimeoutError:
            return False
        if msg.type != WSMsgType.TEXT:
            return False
        try:
            data = json.loads(msg.data)
        except (TypeError, json.JSONDecodeError):
            return False
        if not isinstance(data, dict) or data.get("type") != "auth":
            return False
        return self._token_matches(data.get("token"))

    def _handle_ws_text_message(self, ws: web.WebSocketResponse, raw: str) -> None:
        try:
            data = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return
        if not isinstance(data, dict):
            return
        if data.get("type") == "ping":
            self._schedule_task(self._send_ws_text(ws, json.dumps({"type": "pong"})))

    async def _handle_snapshot(self, request: web.Request) -> web.StreamResponse:
        denied = self._validate_host_and_origin(request)
        if denied is not None:
            return denied
        unauthorized = self._check_http_auth(request)
        if unauthorized is not None:
            return unauthorized

        frame = self._frame_buffer.latest()
        if frame is not None:
            return web.Response(
                body=frame.jpeg_bytes,
                content_type="image/jpeg",
                headers={
                    "Cache-Control": "no-store",
                    "X-Content-Type-Options": "nosniff",
                    "X-Frame-Id": str(frame.frame_id),
                },
            )

        if not self._session.is_connected:
            return web.json_response({"error": "No frame available"}, status=404)

        try:
            result = await self._session.rpc("view.capture_once", timeout=5.0)
        except (GodotClientError, GodotRpcError) as exc:
            return web.json_response({"error": str(exc)}, status=503)

        jpeg_b64 = result.get("jpeg_base64")
        if not isinstance(jpeg_b64, str) or not jpeg_b64:
            return web.json_response({"error": "Godot returned empty snapshot"}, status=503)
        try:
            jpeg_bytes = base64.b64decode(jpeg_b64)
        except (binascii.Error, ValueError):
            return web.json_response({"error": "Godot returned invalid JPEG data"}, status=503)

        return web.Response(
            body=jpeg_bytes,
            content_type="image/jpeg",
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Id": str(result.get("frame_id", 0)),
            },
        )

    async def _handle_clip(self, request: web.Request) -> web.StreamResponse:
        denied = self._validate_host_and_origin(request)
        if denied is not None:
            return denied
        unauthorized = self._check_http_auth(request)
        if unauthorized is not None:
            return unauthorized

        body: dict[str, Any] = {}
        raw_body = await request.read()
        if raw_body.strip():
            try:
                parsed = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return web.json_response({"error": "Invalid JSON body"}, status=400)
            if not isinstance(parsed, dict):
                return web.json_response({"error": "JSON body must be an object"}, status=400)
            body = parsed

        fmt = str(body.get("format", "webp")).lower().strip()
        if fmt not in ("webp", "gif"):
            return web.json_response(
                {"error": "Unsupported clip format (expected 'webp' or 'gif')"},
                status=400,
            )

        try:
            fps = max(1, min(30, int(body.get("fps", self._config.clip_fps))))
            seconds = max(
                0.1,
                min(
                    float(self._config.clip_max_seconds),
                    float(body.get("seconds", min(3.0, float(self._config.clip_max_seconds)))),
                ),
            )
        except (TypeError, ValueError):
            return web.json_response({"error": "Invalid fps or seconds parameter"}, status=400)

        frame_count = max(1, int(round(fps * seconds)))
        frames = self._frame_buffer.recent(frame_count)
        if not frames:
            return web.json_response({"error": "No frames buffered for clip export"}, status=404)

        try:
            clip_bytes, content_type = await asyncio.to_thread(export_clip, frames, fmt, fps)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

        return web.Response(
            body=clip_bytes,
            content_type=content_type,
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Disposition": f'attachment; filename="godot-clip.{fmt}"',
            },
        )

    async def _handle_stream_mjpg(self, request: web.Request) -> web.StreamResponse:
        denied = self._validate_host_and_origin(request)
        if denied is not None:
            return denied

        if not self._config.public_mjpg:
            unauthorized = self._check_http_auth(request)
            if unauthorized is not None:
                return unauthorized

        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": f"multipart/x-mixed-replace; boundary={_MJPG_BOUNDARY}",
                "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                "Pragma": "no-cache",
                "X-Content-Type-Options": "nosniff",
            },
        )
        await response.prepare(request)

        queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=_MJPG_QUEUE_SIZE)
        self._mjpg_clients.add(queue)
        try:
            await self._on_stream_client_added()
            latest = self._frame_buffer.latest()
            if latest is not None:
                self._enqueue_drop_oldest(queue, latest.jpeg_bytes)

            while not self._stopping:
                if _is_request_disconnected(request):
                    break
                try:
                    jpeg_bytes = await asyncio.wait_for(
                        queue.get(),
                        timeout=_MJPG_POLL_INTERVAL_S,
                    )
                except asyncio.TimeoutError:
                    continue
                if jpeg_bytes is None:
                    break
                header = (
                    f"--{_MJPG_BOUNDARY}\r\n"
                    "Content-Type: image/jpeg\r\n"
                    f"Content-Length: {len(jpeg_bytes)}\r\n\r\n"
                ).encode("ascii")
                await response.write(header + jpeg_bytes + b"\r\n")
        except (ConnectionResetError, ConnectionError, asyncio.CancelledError, web.HTTPException):
            pass
        finally:
            self._mjpg_clients.discard(queue)
            if not self._stopping:
                await self._on_stream_client_removed()
        return response

    async def _on_stream_client_added(self) -> None:
        if self.has_stream_clients and not self._stream_active_requested:
            self._stream_active_requested = True
            if self._session.is_connected:
                await self._safe_set_stream_enabled(True)

    async def _on_stream_client_removed(self) -> None:
        if not self.has_stream_clients and self._stream_active_requested:
            self._stream_active_requested = False
            if self._session.is_connected:
                await self._safe_set_stream_enabled(False)

    async def _safe_set_stream_enabled(self, enabled: bool) -> None:
        try:
            await self._session.set_stream_enabled(enabled)
        except (GodotClientError, GodotRpcError) as exc:
            logger.debug("set_stream_enabled(%s) failed: %s", enabled, exc)

    def _enqueue_drop_oldest(
        self,
        queue: asyncio.Queue[bytes | None],
        item: bytes | None,
    ) -> None:
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            queue.put_nowait(item)
        except asyncio.QueueFull:
            pass

    def _schedule_task(self, coro: Coroutine[Any, Any, Any]) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._on_bg_task_done)

    def _on_bg_task_done(self, task: asyncio.Task[Any]) -> None:
        self._bg_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.debug("Viewer background task failed: %s", exc)

    async def _send_ws_bytes(self, ws: web.WebSocketResponse, data: bytes) -> None:
        if ws.closed:
            self._ws_clients.discard(ws)
            return
        try:
            await ws.send_bytes(data)
        except Exception:
            self._ws_clients.discard(ws)

    async def _send_ws_text(self, ws: web.WebSocketResponse, text: str) -> None:
        if ws.closed:
            self._ws_clients.discard(ws)
            return
        try:
            await ws.send_str(text)
        except Exception:
            self._ws_clients.discard(ws)


def _is_request_disconnected(request: web.Request) -> bool:
    transport = request.transport
    if transport is None or transport.is_closing():
        return True
    protocol = request.protocol
    if protocol is not None and protocol.transport is None:
        return True
    return False


def _find_app_browser() -> Path | None:
    for name in _APP_BROWSER_CANDIDATES:
        found = shutil.which(name)
        if found:
            return Path(found)

    if os.name == "nt":
        roots: list[Path] = []
        for env_key, fallback in (
            ("ProgramFiles", r"C:\Program Files"),
            ("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        ):
            raw = os.environ.get(env_key, fallback).strip()
            if raw:
                roots.append(Path(raw))
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            roots.append(Path(local_app_data))

        rel_paths = (
            Path("Google/Chrome/Application/chrome.exe"),
            Path("Microsoft/Edge/Application/msedge.exe"),
            Path("BraveSoftware/Brave-Browser/Application/brave.exe"),
            Path("Chromium/Application/chrome.exe"),
        )
        for root in roots:
            for rel in rel_paths:
                candidate = root / rel
                if candidate.is_file():
                    return candidate
    return None
