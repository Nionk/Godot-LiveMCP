from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import math
import mimetypes
import os
import secrets
import shutil
import subprocess
import time
import webbrowser
from collections import deque
from pathlib import Path
from typing import Any, Coroutine

from aiohttp import WSMsgType, web

from godot_livemcp.config import ServerConfig, generate_token
from godot_livemcp.frame_buffer import FrameRingBuffer, export_clip
from godot_livemcp.godot_client import GodotClientError, GodotRpcError, GodotSessionManager
from godot_livemcp.pause_gate import PauseGate
from godot_livemcp.protocol import MAX_FRAME_BYTES, Gav1Frame, ProtocolError, decode_gav1

logger = logging.getLogger(__name__)

_AUTH_TIMEOUT_S = 2.0
_WS_CLOSE_UNAUTHORIZED = 4001
_MJPG_BOUNDARY = "frame"
_MJPG_QUEUE_SIZE = 2
_MJPG_POLL_INTERVAL_S = 0.1
_WS_FRAME_QUEUE_SIZE = 2
_WS_TEXT_QUEUE_SIZE = 64
_MAX_ACTIVITY_HISTORY = 100
_MAX_LOG_HISTORY = 200
_TELEMETRY_INITIAL_DELAY_S = 0.6
_TELEMETRY_POLL_INTERVAL_S = 1.0
_SESSION_COOKIE_NAME = "godot_livemcp_session"
_LOGIN_CODE_TTL_S = 60.0
_MAX_LOGIN_CODES = 16
_MAX_SESSION_COOKIES = 32
_VIEWER_CSP = (
    "default-src 'self'; "
    "img-src 'self' data: blob:; "
    "connect-src 'self' ws://127.0.0.1:* ws://localhost:*; "
    "style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; "
    "object-src 'none'; "
    "frame-ancestors 'none'"
)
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


class _WsClientState:
    """Per-client bounded send queues driven by a single ordered writer task."""

    __slots__ = ("ws", "frame_queue", "text_queue", "wakeup", "closed", "writer_task")

    def __init__(self, ws: web.WebSocketResponse) -> None:
        self.ws = ws
        self.frame_queue: deque[bytes] = deque(maxlen=_WS_FRAME_QUEUE_SIZE)
        self.text_queue: deque[str] = deque(maxlen=_WS_TEXT_QUEUE_SIZE)
        self.wakeup: asyncio.Event = asyncio.Event()
        self.closed: bool = False
        self.writer_task: asyncio.Task[None] | None = None

    def enqueue_frame(self, data: bytes) -> None:
        if self.closed or self.ws.closed:
            return
        self.frame_queue.append(data)
        self.wakeup.set()

    def enqueue_text(self, text: str) -> None:
        if self.closed or self.ws.closed:
            return
        self.text_queue.append(text)
        self.wakeup.set()

    def close_queue(self) -> None:
        self.closed = True
        self.frame_queue.clear()
        self.text_queue.clear()
        self.wakeup.set()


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
        self._login_codes: dict[str, float] = {}
        self._session_cookies: deque[str] = deque(maxlen=_MAX_SESSION_COOKIES)
        self._host = config.viewer_host or "127.0.0.1"
        self._port = 0

        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._ws_clients: dict[web.WebSocketResponse, _WsClientState] = {}
        self._mjpg_clients: set[asyncio.Queue[bytes | None]] = set()
        self._stream_active_requested = False
        self._stream_fps: int = max(1, min(60, int(config.default_stream_fps)))
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._stopping = False
        self._peek_lock = asyncio.Lock()
        self._pause_lock = asyncio.Lock()

        self._activity_history: deque[dict[str, Any]] = deque(maxlen=_MAX_ACTIVITY_HISTORY)
        self._next_activity_id: int = 1
        self._log_history: deque[dict[str, Any]] = deque(maxlen=_MAX_LOG_HISTORY)
        self._latest_telemetry: dict[str, Any] | None = None
        self._telemetry_task: asyncio.Task[None] | None = None

        self._recording: bool = False
        self._recording_started_at: float = 0.0
        self._last_recorded_at: float = 0.0
        self._recording_frames: list[Gav1Frame] = []
        self._recording_max_frames: int = max(
            1, int(config.clip_fps) * int(config.clip_max_seconds)
        )
        self._recording_min_interval_s: float = 1.0 / max(1, int(config.clip_fps))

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
    def viewer_public_url(self) -> str:
        if self._port <= 0:
            return ""
        return f"http://127.0.0.1:{self._port}/"

    def issue_login_url(self) -> str:
        """Issue a single-use short-lived localhost login URL (?code=...) without exposing viewer_token."""
        if self._port <= 0:
            return ""
        now = time.monotonic()
        expired = [code for code, exp in self._login_codes.items() if exp <= now]
        for code in expired:
            self._login_codes.pop(code, None)
        while len(self._login_codes) >= _MAX_LOGIN_CODES:
            oldest_key = next(iter(self._login_codes))
            self._login_codes.pop(oldest_key, None)
        code = secrets.token_hex(16)
        self._login_codes[code] = now + _LOGIN_CODE_TTL_S
        return f"http://127.0.0.1:{self._port}/?code={code}"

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
        self._session.set_viewer_url(self.viewer_public_url)
        logger.info("Live Web Viewer listening on http://%s:%d/", self._host, self._port)
        return self.viewer_public_url

    async def stop(self) -> None:
        self._stopping = True
        self._stream_active_requested = False
        self._recording = False

        telemetry_task = self._telemetry_task
        self._telemetry_task = None
        if telemetry_task is not None and not telemetry_task.done():
            telemetry_task.cancel()

        self._session.set_viewer_url(None)
        self._session.set_frame_callback(None)
        self._session.set_event_callback(None)

        ws_clients = list(self._ws_clients.values())
        self._ws_clients.clear()
        writer_tasks: list[asyncio.Task[None]] = []
        for client in ws_clients:
            client.close_queue()
            if not client.ws.closed:
                try:
                    await client.ws.close(code=1001, message=b"Server shutting down")
                except Exception:
                    pass
            if client.writer_task is not None and not client.writer_task.done():
                client.writer_task.cancel()
                writer_tasks.append(client.writer_task)

        mjpg_clients = list(self._mjpg_clients)
        self._mjpg_clients.clear()
        for queue in mjpg_clients:
            self._enqueue_drop_oldest(queue, None)

        tasks = list(self._bg_tasks)
        self._bg_tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        all_tasks: list[asyncio.Task[Any]] = [*tasks, *writer_tasks]
        if telemetry_task is not None:
            all_tasks.append(telemetry_task)
        if all_tasks:
            await asyncio.gather(*all_tasks, return_exceptions=True)

        runner = self._runner
        self._runner = None
        self._site = None
        self._port = 0
        if runner is not None:
            try:
                await runner.cleanup()
            except Exception:
                pass

    def record_activity(
        self,
        tool_name: str,
        args_summary: str,
        duration_ms: float,
        status: str = "ok",
        timing: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "id": self._next_activity_id,
            "timestamp_ms": int(time.time() * 1000),
            "tool": str(tool_name),
            "args_summary": str(args_summary)[:240],
            "duration_ms": round(max(0.0, float(duration_ms)), 1),
            "status": str(status),
        }
        if isinstance(timing, dict) and timing:
            entry["timing"] = dict(timing)
        self._next_activity_id += 1
        self._activity_history.append(entry)
        self._enqueue_event({"method": "event.activity", "params": entry})
        return entry

    def update_telemetry(self, snapshot: dict[str, Any]) -> None:
        if not isinstance(snapshot, dict):
            return
        if not any(k in snapshot for k in ("performance", "custom_providers", "physics_tick")):
            return
        self._latest_telemetry = dict(snapshot)
        self._enqueue_event({"method": "event.telemetry", "params": self._latest_telemetry})

    def broadcast_frame(self, frame_bytes: bytes) -> None:
        for ws, client in list(self._ws_clients.items()):
            if client.closed or ws.closed:
                client.close_queue()
                self._ws_clients.pop(ws, None)
                continue
            client.enqueue_frame(frame_bytes)

        decoded: Gav1Frame | None = None
        if self._recording:
            now = time.monotonic()
            elapsed = now - self._recording_started_at
            if (
                elapsed >= float(self._config.clip_max_seconds)
                or len(self._recording_frames) >= self._recording_max_frames
            ):
                self._stop_recording_state(auto_stopped=True)
            elif (
                not self._recording_frames
                or (now - self._last_recorded_at) >= self._recording_min_interval_s
            ):
                try:
                    decoded = decode_gav1(frame_bytes)
                except ProtocolError as exc:
                    logger.warning("Skipping corrupt GAV1 frame during recording: %s", exc)
                else:
                    self._recording_frames.append(decoded)
                    self._last_recorded_at = now
                    if len(self._recording_frames) >= self._recording_max_frames:
                        self._stop_recording_state(auto_stopped=True)

        if self._mjpg_clients:
            if decoded is None:
                try:
                    decoded = decode_gav1(frame_bytes)
                except ProtocolError as exc:
                    logger.warning("Skipping corrupt GAV1 frame for MJPG stream: %s", exc)
                    return
            for queue in list(self._mjpg_clients):
                self._enqueue_drop_oldest(queue, decoded.jpeg_bytes)

    def broadcast_event(self, event: dict[str, Any]) -> None:
        reset_peek_event: dict[str, Any] | None = None
        if isinstance(event, dict):
            method = event.get("method")
            params = event.get("params")
            if method == "event.log" and isinstance(params, dict):
                self._log_history.append(dict(params))
            elif method == "event.telemetry" and isinstance(params, dict):
                self._latest_telemetry = dict(params)
            elif method == "event.session_info":
                if self._pause_gate.peek_active:
                    self._pause_gate.set_peek(False)
                    reset_peek_event = {
                        "method": "event.viewer_status",
                        "params": {
                            "paused": self._pause_gate.paused,
                            "peek_active": self._pause_gate.peek_active,
                        },
                    }
            elif method == "event.connection_status":
                status = params.get("status") if isinstance(params, dict) else None
                if status in ("disconnected", "reconnecting", "connected") and self._pause_gate.peek_active:
                    self._pause_gate.set_peek(False)
                    reset_peek_event = {
                        "method": "event.viewer_status",
                        "params": {
                            "paused": self._pause_gate.paused,
                            "peek_active": self._pause_gate.peek_active,
                        },
                    }
                if status == "connected" and not self._stopping:
                    self._schedule_task(self.sync_stream_state())

        self._enqueue_event(event)
        if reset_peek_event is not None:
            self._enqueue_event(reset_peek_event)

    def _enqueue_event(self, event: dict[str, Any]) -> None:
        payload = json.dumps({"type": "event", "event": event}, separators=(",", ":"))
        for ws, client in list(self._ws_clients.items()):
            if client.closed or ws.closed:
                client.close_queue()
                self._ws_clients.pop(ws, None)
                continue
            client.enqueue_text(payload)

    async def sync_stream_state(self) -> None:
        desired = self.has_stream_clients
        self._stream_active_requested = desired
        if not self._session.is_connected:
            return
        await self._safe_set_stream_enabled(desired)

    def open_in_browser(self) -> dict[str, Any]:
        public_url = self.viewer_public_url
        if not public_url:
            return {
                "opened": False,
                "method": "none",
                "url": "",
                "error": "Viewer web server is not running",
            }

        login_url = self.issue_login_url()
        browser = _find_app_browser()
        if browser is not None:
            try:
                subprocess.Popen(
                    [str(browser), f"--app={login_url}"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return {
                    "opened": True,
                    "method": "app_window",
                    "browser": str(browser),
                    "url": public_url,
                }
            except OSError as exc:
                logger.warning("Failed to launch browser app window (%s): %s", browser, exc)

        opened = bool(webbrowser.open(login_url, new=1))
        return {
            "opened": opened,
            "method": "webbrowser",
            "url": public_url,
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

    def _has_valid_session_cookie(self, request: web.Request) -> bool:
        raw_cookie = request.cookies.get(_SESSION_COOKIE_NAME)
        if not isinstance(raw_cookie, str) or not raw_cookie:
            return False
        for known in self._session_cookies:
            if hmac.compare_digest(raw_cookie, known):
                return True
        return False

    def _consume_login_code(self, candidate: str | None) -> bool:
        if not isinstance(candidate, str) or not candidate:
            return False
        now = time.monotonic()
        matched_key: str | None = None
        for code, exp in list(self._login_codes.items()):
            if exp <= now:
                self._login_codes.pop(code, None)
                continue
            if hmac.compare_digest(candidate, code):
                matched_key = code
        if matched_key is None:
            return False
        self._login_codes.pop(matched_key, None)
        return True

    def _dock_auth_matches(self, candidate: str | None) -> bool:
        if not isinstance(candidate, str) or not candidate:
            return False
        active_tok = getattr(self._session, "active_session_token", None)
        if not isinstance(active_tok, str) or not active_tok:
            return False
        expected = hashlib.sha256(f"godot-livemcp-dock:{active_tok}".encode("utf-8")).hexdigest()
        return hmac.compare_digest(candidate.strip().lower(), expected)

    def _issue_session_cookie_redirect(self) -> web.Response:
        session_cookie = secrets.token_hex(32)
        self._session_cookies.append(session_cookie)
        resp = web.Response(
            status=302,
            headers={
                "Location": "/",
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
            },
        )
        resp.set_cookie(
            _SESSION_COOKIE_NAME,
            session_cookie,
            httponly=True,
            samesite="Strict",
            path="/",
        )
        return resp

    def _check_http_auth(self, request: web.Request) -> web.Response | None:
        has_auth_header, bearer_token = self._extract_bearer_token(request)
        if has_auth_header:
            if not self._token_matches(bearer_token):
                return web.json_response({"error": "Unauthorized"}, status=401)
            return None

        if self._has_valid_session_cookie(request):
            return None

        query_token = request.query.get("token")
        if not self._token_matches(query_token):
            return web.json_response({"error": "Unauthorized"}, status=401)
        return None

    async def _handle_index(self, request: web.Request) -> web.StreamResponse:
        denied = self._validate_host_and_origin(request)
        if denied is not None:
            return denied

        if "code" in request.query:
            if self._consume_login_code(request.query.get("code")):
                return self._issue_session_cookie_redirect()
        elif "dock_auth" in request.query:
            if self._dock_auth_matches(request.query.get("dock_auth")):
                return self._issue_session_cookie_redirect()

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
                "Content-Security-Policy": _VIEWER_CSP,
                "X-Frame-Options": "DENY",
                "Referrer-Policy": "no-referrer",
            },
        )

    async def _handle_static(self, request: web.Request) -> web.StreamResponse:
        denied = self._validate_host_and_origin(request)
        if denied is not None:
            return denied

        raw_rel = request.match_info.get("asset_path", "")
        if not raw_rel or raw_rel.startswith("/"):
            return web.json_response({"error": "Not found"}, status=404)

        try:
            viewer_root = _VIEWER_DIR.resolve()
            candidate = (viewer_root / raw_rel).resolve()
            if not candidate.is_relative_to(viewer_root):
                return web.json_response({"error": "Forbidden"}, status=403)
            if not candidate.is_file():
                return web.json_response({"error": "Not found"}, status=404)
        except ValueError:
            return web.json_response({"error": "Invalid asset path"}, status=400)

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
        elif self._has_valid_session_cookie(request):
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

        raw_session_info = getattr(self._session, "session_info", None)
        session_info = raw_session_info if isinstance(raw_session_info, dict) else {}
        await ws.send_json(
            {
                "type": "auth_ok",
                "connected": self._session.is_connected,
                "headless": bool(session_info.get("headless", False)),
                "project_name": str(session_info.get("project_name", "")),
                "renderer": str(session_info.get("renderer", "")),
                "godot_version": str(session_info.get("godot_version", "")),
                "paused": self._pause_gate.paused,
                "peek_active": self._pause_gate.peek_active,
                "stream_fps": self._stream_fps,
                "recording": self._recording,
                "clip_fps": self._config.clip_fps,
                "clip_max_seconds": self._config.clip_max_seconds,
                "activity": list(self._activity_history),
                "logs": list(self._log_history),
                "telemetry": self._latest_telemetry,
            }
        )

        client = _WsClientState(ws)
        client.writer_task = asyncio.create_task(self._ws_writer_loop(client))
        self._ws_clients[ws] = client
        self._ensure_telemetry_poller()
        try:
            await self._on_stream_client_added()
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    self._handle_ws_text_message(client, msg.data)
                elif msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                    break
        finally:
            self._ws_clients.pop(ws, None)
            if not self._ws_clients:
                self._stop_telemetry_poller()
            client.close_queue()
            if client.writer_task is not None and not client.writer_task.done():
                client.writer_task.cancel()
                try:
                    await client.writer_task
                except (asyncio.CancelledError, Exception):
                    pass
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

    def _handle_ws_text_message(self, client: _WsClientState, raw: str) -> None:
        try:
            data = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return
        if not isinstance(data, dict):
            return
        msg_type = data.get("type")
        if msg_type == "ping":
            client.enqueue_text(json.dumps({"type": "pong"}))
        elif msg_type == "camera_peek":
            raw_cfg = data.get("config")
            config = raw_cfg if isinstance(raw_cfg, dict) else {}
            self._schedule_task(self._handle_camera_peek(client, config))
        elif msg_type == "return_to_agent_view":
            self._schedule_task(self._handle_return_to_agent_view(client))
        elif msg_type == "pause_agent":
            self._schedule_task(self._handle_pause_agent(client))
        elif msg_type == "resume_agent":
            self._schedule_task(self._handle_resume_agent(client))
        elif msg_type == "record_start":
            self._start_recording_state()
        elif msg_type == "record_stop":
            self._stop_recording_state(auto_stopped=False)
        elif msg_type == "request_telemetry":
            self._schedule_task(self._handle_request_telemetry(client))
        elif msg_type == "request_logs":
            self._schedule_task(self._handle_request_logs(client))
        elif msg_type == "set_stream_fps":
            self._schedule_task(self._handle_set_stream_fps(client, data.get("fps")))

    def _start_recording_state(self) -> None:
        self._recording_frames = []
        self._recording = True
        self._recording_started_at = time.monotonic()
        self._last_recorded_at = 0.0
        self.broadcast_event(
            {
                "method": "event.recording_status",
                "params": {
                    "recording": True,
                    "frame_count": 0,
                    "duration_s": 0.0,
                    "fps": self._config.clip_fps,
                    "max_seconds": self._config.clip_max_seconds,
                    "auto_stopped": False,
                    "ready": False,
                },
            }
        )

    def _stop_recording_state(self, *, auto_stopped: bool) -> None:
        was_recording = self._recording
        self._recording = False
        duration_s = (
            round(max(0.0, time.monotonic() - self._recording_started_at), 2)
            if self._recording_started_at > 0.0
            else 0.0
        )
        if not self._recording_frames:
            latest = self._frame_buffer.latest()
            if latest is not None:
                self._recording_frames.append(latest)
        if not was_recording and not self._recording_frames:
            return
        self.broadcast_event(
            {
                "method": "event.recording_status",
                "params": {
                    "recording": False,
                    "frame_count": len(self._recording_frames),
                    "duration_s": duration_s,
                    "fps": self._config.clip_fps,
                    "max_seconds": self._config.clip_max_seconds,
                    "auto_stopped": bool(auto_stopped),
                    "ready": len(self._recording_frames) > 0,
                },
            }
        )

    def _ensure_telemetry_poller(self) -> None:
        if self._stopping:
            return
        if self._telemetry_task is None or self._telemetry_task.done():
            self._telemetry_task = asyncio.create_task(self._telemetry_poll_loop())

    def _stop_telemetry_poller(self) -> None:
        task = self._telemetry_task
        self._telemetry_task = None
        if task is not None and not task.done():
            task.cancel()

    async def _telemetry_poll_loop(self) -> None:
        try:
            await asyncio.sleep(_TELEMETRY_INITIAL_DELAY_S)
            while not self._stopping and self._ws_clients:
                if self._session.is_connected:
                    try:
                        snap = await self._session.rpc(
                            "telemetry.snapshot",
                            {
                                "include_performance": True,
                                "include_custom": True,
                                "snapshot_at_physics_end": False,
                            },
                            timeout=3.0,
                        )
                    except (GodotClientError, GodotRpcError):
                        snap = None
                    except Exception:
                        snap = None
                    if isinstance(snap, dict):
                        self.update_telemetry(snap)
                await asyncio.sleep(_TELEMETRY_POLL_INTERVAL_S)
        except asyncio.CancelledError:
            raise

    async def _handle_request_telemetry(self, client: _WsClientState) -> None:
        if not self._session.is_connected:
            if self._latest_telemetry is not None:
                payload = json.dumps(
                    {
                        "type": "event",
                        "event": {"method": "event.telemetry", "params": self._latest_telemetry},
                    },
                    separators=(",", ":"),
                )
                client.enqueue_text(payload)
            return
        try:
            snap = await self._session.rpc(
                "telemetry.snapshot",
                {
                    "include_performance": True,
                    "include_custom": True,
                    "snapshot_at_physics_end": False,
                },
                timeout=3.0,
            )
        except (GodotClientError, GodotRpcError):
            return
        if isinstance(snap, dict) and any(
            k in snap for k in ("performance", "custom_providers", "physics_tick")
        ):
            self._latest_telemetry = dict(snap)
            payload = json.dumps(
                {
                    "type": "event",
                    "event": {"method": "event.telemetry", "params": self._latest_telemetry},
                },
                separators=(",", ":"),
            )
            client.enqueue_text(payload)

    async def _handle_request_logs(self, client: _WsClientState) -> None:
        entries: list[dict[str, Any]] = []
        if self._session.is_connected:
            try:
                res = await self._session.rpc(
                    "logs.get",
                    {"since_id": 0, "level": "all", "limit": 100},
                    timeout=3.0,
                )
                raw_entries = res.get("entries") if isinstance(res, dict) else None
                if isinstance(raw_entries, list) and raw_entries:
                    entries = [e for e in raw_entries if isinstance(e, dict)]
            except (GodotClientError, GodotRpcError):
                entries = []

        if not entries:
            get_proc_logs = getattr(self._session, "get_process_logs", None)
            if callable(get_proc_logs):
                proc_raw = get_proc_logs(since_id=0)
                if isinstance(proc_raw, list):
                    entries = [e for e in proc_raw[-100:] if isinstance(e, dict)]

        if self._log_history:
            seen_ids = {int(e.get("id", -1)) for e in entries if "id" in e}
            for item in self._log_history:
                item_id = int(item.get("id", -1)) if "id" in item else -1
                if item_id < 0 or item_id not in seen_ids:
                    entries.append(dict(item))
                    if item_id >= 0:
                        seen_ids.add(item_id)

        payload = json.dumps(
            {
                "type": "event",
                "event": {"method": "event.logs_snapshot", "params": {"entries": entries[-200:]}},
            },
            separators=(",", ":"),
        )
        client.enqueue_text(payload)

    async def _handle_set_stream_fps(self, client: _WsClientState, raw_fps: Any) -> None:
        if isinstance(raw_fps, bool) or not isinstance(raw_fps, (int, float)):
            client.enqueue_text(json.dumps({"type": "error", "error": "Invalid stream fps value"}))
            return
        fps_val = int(raw_fps)
        if fps_val < 1 or fps_val > 60:
            client.enqueue_text(json.dumps({"type": "error", "error": "Stream fps must be between 1 and 60"}))
            return
        self._stream_fps = fps_val
        if self.has_stream_clients and self._session.is_connected:
            await self._safe_set_stream_enabled(True)
        self.broadcast_event(
            {
                "method": "event.viewer_status",
                "params": {
                    "paused": self._pause_gate.paused,
                    "peek_active": self._pause_gate.peek_active,
                    "stream_fps": self._stream_fps,
                },
            }
        )

    async def _handle_pause_agent(self, client: _WsClientState) -> None:
        async with self._pause_lock:
            self._pause_gate.pause()
            if self._session.is_connected:
                try:
                    await self._session.rpc("input.cancel_all", {}, timeout=5.0)
                except (GodotClientError, GodotRpcError) as exc:
                    client.enqueue_text(json.dumps({"type": "error", "error": str(exc)}))
            self.broadcast_event(
                {
                    "method": "event.viewer_status",
                    "params": {
                        "paused": self._pause_gate.paused,
                        "peek_active": self._pause_gate.peek_active,
                    },
                }
            )

    async def _handle_resume_agent(self, _client: _WsClientState) -> None:
        async with self._pause_lock:
            self._pause_gate.resume()
            self.broadcast_event(
                {
                    "method": "event.viewer_status",
                    "params": {
                        "paused": self._pause_gate.paused,
                        "peek_active": self._pause_gate.peek_active,
                    },
                }
            )

    async def _handle_camera_peek(
        self,
        client: _WsClientState,
        config: dict[str, Any],
    ) -> None:
        async with self._peek_lock:
            if not self._session.is_connected:
                client.enqueue_text(
                    json.dumps({"type": "error", "error": "Not connected to a Godot session"})
                )
                return
            try:
                result = await self._session.rpc("view.set_peek", config, timeout=5.0)
            except (GodotClientError, GodotRpcError) as exc:
                client.enqueue_text(json.dumps({"type": "error", "error": str(exc)}))
                return
            self._pause_gate.set_peek(True)
            self.broadcast_event(
                {
                    "method": "event.viewer_status",
                    "params": {
                        "paused": self._pause_gate.paused,
                        "peek_active": self._pause_gate.peek_active,
                        "peek_config": result.get("human_peek_config"),
                        "effective_config": result.get("effective_config"),
                    },
                }
            )

    async def _handle_return_to_agent_view(self, client: _WsClientState) -> None:
        async with self._peek_lock:
            result: dict[str, Any] = {}
            if self._session.is_connected:
                try:
                    result = await self._session.rpc("view.clear_peek", {}, timeout=5.0)
                except (GodotClientError, GodotRpcError) as exc:
                    client.enqueue_text(json.dumps({"type": "error", "error": str(exc)}))
                    return
            self._pause_gate.set_peek(False)
            self.broadcast_event(
                {
                    "method": "event.viewer_status",
                    "params": {
                        "paused": self._pause_gate.paused,
                        "peek_active": self._pause_gate.peek_active,
                        "effective_config": result.get("effective_config"),
                    },
                }
            )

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
            rpc_with_frames = getattr(self._session, "rpc_with_frames", None)
            if callable(rpc_with_frames):
                result, frames_by_slot = await rpc_with_frames("view.capture_once", None, timeout=5.0)
            else:
                result = await self._session.rpc("view.capture_once", timeout=5.0)
                frames_by_slot = {}
        except (GodotClientError, GodotRpcError) as exc:
            return web.json_response({"error": str(exc)}, status=503)

        slot = result.get("binary_frame_slot")
        if isinstance(slot, int) and slot in frames_by_slot:
            jpeg_bytes = frames_by_slot[slot]
        else:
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

        raw_fps = body.get("fps", self._config.clip_fps)
        raw_seconds = body.get("seconds", min(3.0, float(self._config.clip_max_seconds)))
        if isinstance(raw_fps, bool) or isinstance(raw_seconds, bool):
            return web.json_response({"error": "Invalid fps or seconds parameter"}, status=400)
        try:
            fps_val = float(raw_fps)
            if isinstance(raw_fps, str):
                int(raw_fps)
            seconds_val = float(raw_seconds)
            if not math.isfinite(fps_val) or not math.isfinite(seconds_val):
                raise ValueError("Non-finite parameter")
            fps = max(1, min(30, int(fps_val)))
            seconds = max(0.1, min(float(self._config.clip_max_seconds), seconds_val))
        except (TypeError, ValueError, OverflowError):
            return web.json_response({"error": "Invalid fps or seconds parameter"}, status=400)

        use_recording = bool(body.get("use_recording", False))
        if use_recording and self._recording_frames:
            frames = list(self._recording_frames)
        else:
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
                "X-Clip-Frames": str(len(frames)),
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
            # Always propagate disable even while disconnected so reconnect stays at 0 FPS.
            await self._safe_set_stream_enabled(False)

    async def _safe_set_stream_enabled(self, enabled: bool) -> None:
        try:
            await self._session.set_stream_enabled(enabled, fps=self._stream_fps)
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

    async def _ws_writer_loop(self, client: _WsClientState) -> None:
        try:
            while not client.closed and not self._stopping and not client.ws.closed:
                while client.text_queue or client.frame_queue:
                    if client.closed or self._stopping or client.ws.closed:
                        return
                    if client.text_queue:
                        text = client.text_queue.popleft()
                        await client.ws.send_str(text)
                    else:
                        frame = client.frame_queue.popleft()
                        await client.ws.send_bytes(frame)
                client.wakeup.clear()
                if client.closed or self._stopping or client.ws.closed:
                    return
                if client.text_queue or client.frame_queue:
                    continue
                await client.wakeup.wait()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Viewer WS writer closed: %s", exc)
        finally:
            client.close_queue()
            self._ws_clients.pop(client.ws, None)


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
