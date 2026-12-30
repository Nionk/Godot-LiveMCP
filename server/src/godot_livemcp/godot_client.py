from __future__ import annotations

import asyncio
import inspect
import logging
import os
import signal
import subprocess
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable

import aiohttp

from godot_livemcp.config import ServerConfig, find_godot_binary, generate_token
from godot_livemcp.discovery import (
    SessionManifest,
    is_pid_alive,
    list_live_sessions,
    select_session,
)
from godot_livemcp.frame_buffer import FrameRingBuffer
from godot_livemcp.protocol import (
    MAX_FRAME_BYTES,
    ProtocolError,
    decode_gav1,
    make_jsonrpc_request,
    parse_jsonrpc_message,
)

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
_WS_HOST = "127.0.0.1"
_MAX_PROCESS_LOGS = 500
_BACKOFF_INITIAL_S = 0.25
_BACKOFF_MAX_S = 2.0
_GRACEFUL_STOP_TIMEOUT_S = 1.5
_FORCE_STOP_TIMEOUT_S = 3.0


class GodotClientError(RuntimeError):
    """Raised on Godot connection, launch, or transport failures."""


class GodotRpcError(GodotClientError):
    """Raised when Godot responds with a JSON-RPC 2.0 error object."""

    def __init__(
        self,
        code: int,
        message: str,
        data: Any = None,
    ) -> None:
        self.code = code
        self.message = message
        self.data = data
        self.rpc_code = _extract_rpc_code(message, data)
        super().__init__(f"[{code}] {message}")


def _extract_rpc_code(message: str, data: Any) -> str | None:
    if isinstance(data, dict):
        raw_code = data.get("code")
        if isinstance(raw_code, str) and raw_code:
            return raw_code
    if ":" in message:
        prefix = message.split(":", 1)[0].strip()
        if prefix and prefix.replace("_", "").isupper():
            return prefix
    return None


def _now_ms() -> int:
    return int(time.time() * 1000)


def _is_windows() -> bool:
    return os.name == "nt"


def _taskkill_sync(pid: int, force: bool) -> int:
    cmd = ["taskkill", "/PID", str(pid)]
    if force:
        cmd.extend(["/T", "/F"])
    result = subprocess.run(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return result.returncode


def _kill_pid_posix(pid: int, force: bool) -> None:
    sig = signal.SIGKILL if force else signal.SIGTERM
    try:
        os.kill(pid, sig)
    except OSError:
        pass


async def _wait_for_pids_exit(pids: list[int], timeout: float) -> list[int]:
    deadline = time.monotonic() + timeout
    remaining = [pid for pid in pids if is_pid_alive(pid)]
    while remaining and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
        remaining = [pid for pid in remaining if is_pid_alive(pid)]
    return remaining


class GodotSessionManager:
    """Manages launching/attaching Godot, authenticated JSON-RPC, GAV1 streaming, and logs."""

    def __init__(
        self,
        config: ServerConfig,
        frame_buffer: FrameRingBuffer,
        on_event: Callable[[dict[str, Any]], Any] | None = None,
        on_frame: Callable[[bytes], Any] | None = None,
        client_name: str = "godot-livemcp",
    ) -> None:
        self._config = config
        self._frame_buffer = frame_buffer
        self._on_event = on_event
        self._on_frame = on_frame
        self._client_name = client_name

        self._viewer_url: str | None = None
        self._ws_session: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._reconnect_task: asyncio.Task[None] | None = None

        self._pending_rpcs: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._next_req_id: int = 1
        self._stopping: bool = False
        self._connected: bool = False
        self._auto_reconnect: bool = True
        self._ever_connected: bool = False

        self._managed_proc: asyncio.subprocess.Process | None = None
        self._managed_wrapper_pid: int | None = None
        self._managed_godot_pid: int | None = None
        self._launch_token: str | None = None
        self._stdout_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None

        self._external_pid: int | None = None
        self._target_port: int | None = None
        self._target_token: str | None = None
        self._target_project_path: str | None = None
        self._session_info: dict[str, Any] | None = None

        self._stream_enabled: bool = False
        self._stream_fps: int = max(1, min(60, int(config.default_stream_fps)))
        self._stream_quality: float = 0.75

        self._process_logs: deque[dict[str, Any]] = deque(maxlen=_MAX_PROCESS_LOGS)
        self._next_log_id: int = 1

    def set_frame_callback(self, cb: Callable[[bytes], Any] | None) -> None:
        self._on_frame = cb

    def set_event_callback(self, cb: Callable[[dict[str, Any]], Any] | None) -> None:
        self._on_event = cb

    def set_viewer_url(self, url: str | None) -> None:
        self._viewer_url = url

    @property
    def is_connected(self) -> bool:
        return (
            self._connected
            and self._ws is not None
            and not self._ws.closed
        )

    @property
    def managed_pid(self) -> int | None:
        if self._managed_proc is None and self._managed_godot_pid is None:
            return None
        if self._managed_godot_pid is not None:
            return self._managed_godot_pid
        return self._managed_wrapper_pid

    @property
    def session_info(self) -> dict[str, Any] | None:
        if self._session_info is None:
            return None
        info = dict(self._session_info)
        info["connected"] = self.is_connected
        return info

    def get_process_logs(self, since_id: int = 0) -> list[dict[str, Any]]:
        if since_id <= 0:
            return list(self._process_logs)
        return [entry for entry in self._process_logs if entry["id"] > since_id]

    async def launch(
        self,
        project_path: str,
        scene: str | None = None,
        godot_path: str | None = None,
        headless: bool = False,
        extra_args: list[str] | None = None,
        startup_timeout: float = 20.0,
    ) -> dict[str, Any]:
        await self.stop(force_kill=False)

        resolved_project = Path(project_path).resolve()
        if resolved_project.is_file() and resolved_project.name == "project.godot":
            resolved_project = resolved_project.parent
        if not resolved_project.is_dir():
            raise GodotClientError(f"Project directory does not exist: {resolved_project}")

        bin_path = find_godot_binary(godot_path)
        token = generate_token()
        env = os.environ.copy()
        env.pop("GODOT_LIVEMCP_DISABLE", None)
        env["GODOT_LIVEMCP_TOKEN"] = token
        env["GODOT_LIVEMCP_PORT"] = "0"

        cmd: list[str] = [str(bin_path), "--path", str(resolved_project)]
        if headless:
            cmd.append("--headless")
        if scene:
            cmd.append(scene)
        if extra_args:
            cmd.extend(extra_args)

        self._process_logs.clear()
        self._next_log_id = 1
        self._stopping = False
        self._stream_enabled = False

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(resolved_project),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._managed_proc = proc
        self._managed_wrapper_pid = proc.pid
        self._managed_godot_pid = None
        self._launch_token = token
        self._external_pid = None
        self._target_project_path = str(resolved_project)

        # Immediately drain stdout/stderr so Windows pipe buffers never stall Godot.
        self._stdout_task = asyncio.create_task(
            self._drain_pipe(proc.stdout, "stdout", "info")
        )
        self._stderr_task = asyncio.create_task(
            self._drain_pipe(proc.stderr, "stderr", "error")
        )

        try:
            manifest = await self._wait_for_launch_manifest(
                proc=proc,
                expected_token=token,
                timeout=startup_timeout,
            )
            self._managed_godot_pid = manifest.pid
            info = await self._open_and_authenticate(
                port=manifest.port,
                token=token,
                manifest=manifest,
                force_takeover=True,
                managed=True,
                timeout=10.0,
            )
            return info
        except BaseException:
            await self.stop(force_kill=True)
            raise

    async def connect(
        self,
        project_path: str | None = None,
        pid: int | None = None,
        port: int | None = None,
        token: str | None = None,
        force_takeover: bool = False,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        await self.stop(force_kill=False)

        manifest: SessionManifest | None = None
        target_port = port
        target_token = token
        if target_port is not None:
            if not target_token:
                for candidate in list_live_sessions(prune_stale=True):
                    if candidate.port == target_port:
                        manifest = candidate
                        target_token = candidate.token
                        break
            if not target_token:
                raise GodotClientError(
                    f"Connecting by explicit port ({target_port}) requires a session token "
                    "or a matching live session manifest."
                )
        else:
            sessions = list_live_sessions(prune_stale=True)
            manifest = select_session(sessions, project_path=project_path, pid=pid)
            if manifest is None:
                raise GodotClientError(
                    "No matching live Godot LiveMCP session found. "
                    "Launch the game from the Godot Editor (F5) or use launch()."
                )
            target_port = manifest.port
            target_token = manifest.token

        self._stopping = False
        self._stream_enabled = False
        self._managed_proc = None
        self._managed_wrapper_pid = None
        self._managed_godot_pid = None
        self._launch_token = None
        self._external_pid = manifest.pid if manifest is not None else pid
        self._target_project_path = (
            manifest.project_path if manifest is not None else project_path
        )

        return await self._open_and_authenticate(
            port=target_port,
            token=target_token,
            manifest=manifest,
            force_takeover=force_takeover,
            managed=False,
            timeout=timeout,
        )

    async def stop(self, force_kill: bool = False) -> dict[str, Any]:
        self._stopping = True
        self._stream_enabled = False

        reconnect_task = self._reconnect_task
        self._reconnect_task = None
        if reconnect_task is not None and not reconnect_task.done():
            reconnect_task.cancel()
            try:
                await reconnect_task
            except (asyncio.CancelledError, Exception):
                pass

        await self._close_transport()

        had_managed = (
            self._managed_proc is not None
            or self._managed_godot_pid is not None
            or self._managed_wrapper_pid is not None
        )
        managed_pid = self.managed_pid
        external_pid = self._external_pid
        killed = False

        if had_managed:
            await self._terminate_managed_process(force_kill=force_kill)
            killed = True
        elif force_kill and external_pid is not None and is_pid_alive(external_pid):
            await self._terminate_pids([external_pid], force_kill=True)
            killed = True

        self._managed_proc = None
        self._managed_wrapper_pid = None
        self._managed_godot_pid = None
        self._launch_token = None
        self._external_pid = None
        self._target_port = None
        self._target_token = None
        self._target_project_path = None
        self._ever_connected = False
        self._session_info = None

        return {
            "stopped": True,
            "killed": killed,
            "managed": had_managed,
            "pid": managed_pid if had_managed else external_pid,
            "connected": False,
        }

    async def rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        if not self.is_connected or self._ws is None:
            raise GodotClientError("Not connected to a Godot session")

        req_id = self._allocate_req_id()
        payload = make_jsonrpc_request(req_id, method, params)
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_rpcs[req_id] = future

        try:
            await self._ws.send_str(payload)
            return await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError as exc:
            self._pending_rpcs.pop(req_id, None)
            raise GodotClientError(
                f"RPC '{method}' timed out after {timeout:.2f}s"
            ) from exc
        except Exception:
            self._pending_rpcs.pop(req_id, None)
            raise

    async def set_stream_enabled(
        self,
        enabled: bool,
        fps: int | None = None,
        jpeg_quality: float | None = None,
    ) -> None:
        self._stream_enabled = bool(enabled)
        if fps is not None:
            self._stream_fps = max(1, min(60, int(fps)))
        if jpeg_quality is not None:
            self._stream_quality = max(0.3, min(0.95, float(jpeg_quality)))
        if not self.is_connected:
            return
        await self.rpc(
            "stream.set_enabled",
            {
                "enabled": self._stream_enabled,
                "fps": self._stream_fps,
                "jpeg_quality": self._stream_quality,
            },
        )

    def _allocate_req_id(self) -> int:
        req_id = self._next_req_id
        self._next_req_id += 1
        return req_id

    async def _wait_for_launch_manifest(
        self,
        proc: asyncio.subprocess.Process,
        expected_token: str,
        timeout: float,
    ) -> SessionManifest:
        deadline = time.monotonic() + timeout
        exited_at: float | None = None
        while time.monotonic() < deadline:
            sessions = list_live_sessions(prune_stale=True)
            for manifest in sessions:
                if manifest.token == expected_token:
                    return manifest

            if proc.returncode is not None:
                if exited_at is None:
                    exited_at = time.monotonic()
                elif time.monotonic() - exited_at >= 0.5:
                    recent = "\n".join(
                        f"[{entry['stream']}] {entry['message']}"
                        for entry in list(self._process_logs)[-20:]
                    )
                    raise GodotClientError(
                        f"Godot exited before writing session manifest "
                        f"(returncode={proc.returncode}).\n{recent}"
                    )
            await asyncio.sleep(0.05)

        recent = "\n".join(
            f"[{entry['stream']}] {entry['message']}"
            for entry in list(self._process_logs)[-20:]
        )
        raise GodotClientError(
            f"Timed out waiting {timeout:.1f}s for Godot session manifest.\n{recent}"
        )

    async def _open_and_authenticate(
        self,
        port: int,
        token: str,
        manifest: SessionManifest | None,
        force_takeover: bool,
        managed: bool,
        timeout: float,
    ) -> dict[str, Any]:
        await self._close_transport()

        ws_url = f"ws://{_WS_HOST}:{port}"
        session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout))
        try:
            ws = await session.ws_connect(
                ws_url,
                heartbeat=None,
                max_msg_size=MAX_FRAME_BYTES,
            )
            req_id = self._allocate_req_id()
            auth_params: dict[str, Any] = {
                "token": token,
                "client_name": self._client_name,
                "protocol_version": PROTOCOL_VERSION,
                "force_takeover": bool(force_takeover),
            }
            if self._viewer_url:
                auth_params["viewer_url"] = self._viewer_url

            await ws.send_str(make_jsonrpc_request(req_id, "auth", auth_params))
            reply_msg = await asyncio.wait_for(ws.receive(), timeout=timeout)
            if reply_msg.type != aiohttp.WSMsgType.TEXT:
                raise GodotClientError(
                    f"Unexpected auth response frame type: {reply_msg.type!r}"
                )

            parsed = parse_jsonrpc_message(reply_msg.data)
            if "error" in parsed:
                err_obj = parsed["error"]
                raise GodotRpcError(
                    code=int(err_obj.get("code", -32001)),
                    message=str(err_obj.get("message", "Authentication failed")),
                    data=err_obj.get("data"),
                )
            auth_result = parsed.get("result")
            if not isinstance(auth_result, dict) or not auth_result.get("authenticated"):
                raise GodotClientError(f"Unexpected auth result payload: {auth_result!r}")
        except BaseException:
            await session.close()
            raise

        self._ws_session = session
        self._ws = ws
        self._connected = True
        self._ever_connected = True
        self._target_port = port
        self._target_token = token

        info: dict[str, Any] = {
            "pid": manifest.pid if manifest is not None else self._external_pid,
            "port": port,
            "project_name": (
                manifest.project_name
                if manifest is not None
                else str(auth_result.get("project_name", ""))
            ),
            "project_path": (
                manifest.project_path
                if manifest is not None
                else self._target_project_path
            ),
            "godot_version": str(
                auth_result.get(
                    "godot_version",
                    manifest.godot_version if manifest is not None else "",
                )
            ),
            "renderer": str(
                auth_result.get(
                    "renderer",
                    manifest.renderer if manifest is not None else "",
                )
            ),
            "headless": bool(
                auth_result.get(
                    "headless",
                    manifest.headless if manifest is not None else False,
                )
            ),
            "capabilities": auth_result.get("capabilities", {}),
            "managed": managed,
            "viewer_url": self._viewer_url,
            "connected": True,
        }
        self._session_info = info
        self._reader_task = asyncio.create_task(self._reader_loop(ws))
        return dict(info)

    async def _close_transport(self) -> None:
        self._connected = False
        reader_task = self._reader_task
        self._reader_task = None

        ws = self._ws
        self._ws = None
        if ws is not None and not ws.closed:
            try:
                await ws.close()
            except Exception:
                pass

        if (
            reader_task is not None
            and not reader_task.done()
            and reader_task is not asyncio.current_task()
        ):
            reader_task.cancel()
            try:
                await reader_task
            except (asyncio.CancelledError, Exception):
                pass

        ws_session = self._ws_session
        self._ws_session = None
        if ws_session is not None and not ws_session.closed:
            try:
                await ws_session.close()
            except Exception:
                pass

        self._fail_pending_rpcs(GodotClientError("WebSocket connection closed"))

    def _fail_pending_rpcs(self, exc: Exception) -> None:
        pending = list(self._pending_rpcs.values())
        self._pending_rpcs.clear()
        for future in pending:
            if not future.done():
                future.set_exception(exc)

    async def _reader_loop(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        try:
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.BINARY:
                    raw = bytes(msg.data)
                    try:
                        frame = decode_gav1(raw)
                    except ProtocolError as exc:
                        logger.warning("Dropping corrupt GAV1 frame: %s", exc)
                        continue
                    self._frame_buffer.push(frame)
                    if self._on_frame is not None:
                        await self._invoke_callback(self._on_frame, raw)
                elif msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        parsed = parse_jsonrpc_message(msg.data)
                    except ProtocolError as exc:
                        logger.warning("Dropping invalid JSON-RPC message: %s", exc)
                        continue
                    if "method" in parsed:
                        if self._on_event is not None:
                            await self._invoke_callback(self._on_event, parsed)
                    else:
                        req_id = parsed.get("id")
                        if isinstance(req_id, int):
                            future = self._pending_rpcs.pop(req_id, None)
                            if future is not None and not future.done():
                                if "error" in parsed:
                                    err_obj = parsed["error"]
                                    future.set_exception(
                                        GodotRpcError(
                                            code=int(err_obj.get("code", -32000)),
                                            message=str(
                                                err_obj.get("message", "RPC error")
                                            ),
                                            data=err_obj.get("data"),
                                        )
                                    )
                                else:
                                    result = parsed.get("result")
                                    future.set_result(
                                        result if isinstance(result, dict) else {"value": result}
                                    )
                elif msg.type in (
                    aiohttp.WSMsgType.CLOSE,
                    aiohttp.WSMsgType.CLOSING,
                    aiohttp.WSMsgType.CLOSED,
                    aiohttp.WSMsgType.ERROR,
                ):
                    break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Godot WebSocket reader loop exited: %s", exc)
        finally:
            if self._ws is ws:
                self._connected = False
                self._fail_pending_rpcs(GodotClientError("WebSocket connection closed"))
                if not self._stopping and self._auto_reconnect and self._ever_connected:
                    if self._reconnect_task is None or self._reconnect_task.done():
                        self._reconnect_task = asyncio.create_task(self._reconnect_loop())

    async def _reconnect_loop(self) -> None:
        if self._on_event is not None:
            await self._invoke_callback(
                self._on_event,
                {"method": "event.connection_status", "params": {"status": "reconnecting"}},
            )

        delay = _BACKOFF_INITIAL_S
        while not self._stopping:
            await asyncio.sleep(delay)
            if self._stopping:
                return

            candidate: SessionManifest | None = None
            target_port = self._target_port
            target_token = self._target_token
            managed = self._managed_proc is not None or self._managed_godot_pid is not None

            sessions = list_live_sessions(prune_stale=True)
            if self._launch_token:
                # Never hijack an unrelated F5 session when managing a launched instance.
                for manifest in sessions:
                    if manifest.token == self._launch_token:
                        candidate = manifest
                        break
            elif self._target_project_path:
                candidate = select_session(
                    sessions,
                    project_path=self._target_project_path,
                )

            if candidate is not None:
                target_port = candidate.port
                target_token = candidate.token
                if managed:
                    self._managed_godot_pid = candidate.pid
                else:
                    self._external_pid = candidate.pid

            if target_port is None or not target_token:
                delay = min(delay * 2.0, _BACKOFF_MAX_S)
                continue

            try:
                await self._open_and_authenticate(
                    port=target_port,
                    token=target_token,
                    manifest=candidate,
                    force_takeover=False,
                    managed=managed,
                    timeout=3.0,
                )
                if self._stream_enabled:
                    await self.set_stream_enabled(
                        True,
                        fps=self._stream_fps,
                        jpeg_quality=self._stream_quality,
                    )
                if self._on_event is not None:
                    await self._invoke_callback(
                        self._on_event,
                        {
                            "method": "event.connection_status",
                            "params": {"status": "connected"},
                        },
                    )
                return
            except Exception as exc:
                logger.debug("Reconnect attempt failed: %s", exc)
                delay = min(delay * 2.0, _BACKOFF_MAX_S)

    async def _terminate_managed_process(self, force_kill: bool) -> None:
        pids: list[int] = []
        if self._managed_godot_pid is not None and self._managed_godot_pid > 0:
            pids.append(self._managed_godot_pid)
        if (
            self._managed_wrapper_pid is not None
            and self._managed_wrapper_pid > 0
            and self._managed_wrapper_pid not in pids
        ):
            pids.append(self._managed_wrapper_pid)

        if pids:
            await self._terminate_pids(pids, force_kill=force_kill)

        proc = self._managed_proc
        if proc is not None and proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    pass

        for task in (self._stdout_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
        tasks_to_gather = [t for t in (self._stdout_task, self._stderr_task) if t is not None]
        if tasks_to_gather:
            await asyncio.gather(*tasks_to_gather, return_exceptions=True)
        self._stdout_task = None
        self._stderr_task = None

    async def _terminate_pids(self, pids: list[int], force_kill: bool) -> None:
        live = [pid for pid in pids if is_pid_alive(pid)]
        if not live:
            return

        if _is_windows():
            if not force_kill:
                any_graceful_accepted = False
                for pid in live:
                    rc = await asyncio.to_thread(_taskkill_sync, pid, False)
                    if rc == 0:
                        any_graceful_accepted = True
                if any_graceful_accepted:
                    live = await _wait_for_pids_exit(live, _GRACEFUL_STOP_TIMEOUT_S)
            for pid in live:
                if is_pid_alive(pid):
                    await asyncio.to_thread(_taskkill_sync, pid, True)
            await _wait_for_pids_exit(live, _FORCE_STOP_TIMEOUT_S)
            return

        for pid in live:
            _kill_pid_posix(pid, force=force_kill)
        remaining = await _wait_for_pids_exit(
            live,
            _FORCE_STOP_TIMEOUT_S if force_kill else _GRACEFUL_STOP_TIMEOUT_S,
        )
        if remaining and not force_kill:
            for pid in remaining:
                _kill_pid_posix(pid, force=True)
            await _wait_for_pids_exit(remaining, _FORCE_STOP_TIMEOUT_S)

    async def _drain_pipe(
        self,
        stream: asyncio.StreamReader | None,
        stream_name: str,
        level: str,
    ) -> None:
        if stream is None:
            return
        try:
            while True:
                try:
                    raw = await stream.readline()
                except (asyncio.LimitOverrunError, ValueError):
                    chunk = await stream.read(4096)
                    if not chunk:
                        break
                    self._append_process_log(
                        stream_name,
                        level,
                        chunk.decode("utf-8", errors="replace").rstrip("\r\n"),
                    )
                    continue
                if not raw:
                    break
                text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                self._append_process_log(stream_name, level, text)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Process pipe drain (%s) stopped: %s", stream_name, exc)

    def _append_process_log(self, stream_name: str, level: str, message: str) -> None:
        log_id = self._next_log_id
        self._next_log_id += 1
        self._process_logs.append(
            {
                "id": log_id,
                "timestamp_ms": _now_ms(),
                "stream": stream_name,
                "level": level,
                "message": message,
            }
        )

    async def _invoke_callback(
        self,
        callback: Callable[[Any], Any],
        arg: Any,
    ) -> None:
        try:
            result = callback(arg)
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger.exception("Callback raised an exception")
