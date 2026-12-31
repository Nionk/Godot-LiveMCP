from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from godot_livemcp.config import get_sessions_dir

_SCHEMA_VERSION = 1
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5
_KERNEL32: Any = None


def _get_kernel32() -> Any:
    global _KERNEL32
    if _KERNEL32 is not None:
        return _KERNEL32
    import ctypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.GetExitCodeProcess.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_ulong),
    ]
    k32.GetExitCodeProcess.restype = ctypes.c_int
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_int
    _KERNEL32 = k32
    return _KERNEL32


@dataclass(slots=True)
class SessionManifest:
    """Metadata describing a running local Godot LiveMCP debug session."""

    schema_version: int
    pid: int
    port: int
    token: str
    project_name: str
    project_path: str
    godot_version: str
    renderer: str
    headless: bool
    status: str
    connected_client_name: str | None
    viewer_url: str | None
    started_at_ms: int
    updated_at_ms: int
    manifest_path: Path


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def is_pid_alive(pid: int) -> bool:
    """Return True if a process with the given PID is currently alive."""
    if not _is_strict_int(pid) or pid <= 0:
        return False

    if sys.platform == "win32" or os.name == "nt":
        import ctypes

        kernel32 = _get_kernel32()
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ctypes.get_last_error() == _ERROR_ACCESS_DENIED

        try:
            exit_code = ctypes.c_ulong(0)
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)) == 0:
                return False
            return exit_code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _parse_manifest(path: Path) -> SessionManifest | None:
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None

    if not isinstance(data, dict):
        return None
    if data.get("schema_version") != _SCHEMA_VERSION:
        return None

    pid = data.get("pid")
    port = data.get("port")
    token = data.get("token")
    project_name = data.get("project_name")
    project_path = data.get("project_path")
    godot_version = data.get("godot_version")
    renderer = data.get("renderer")
    headless = data.get("headless")
    status = data.get("status")
    started_at_ms = data.get("started_at_ms")
    updated_at_ms = data.get("updated_at_ms")
    connected_client_name = data.get("connected_client_name")
    viewer_url = data.get("viewer_url")

    if not _is_strict_int(pid) or pid <= 0:
        return None
    if not _is_strict_int(port) or not (1 <= port <= 65535):
        return None
    if not isinstance(token, str) or not token:
        return None
    if not all(
        isinstance(value, str)
        for value in (project_name, project_path, godot_version, renderer, status)
    ):
        return None
    if not isinstance(headless, bool):
        return None
    if not _is_strict_int(started_at_ms) or not _is_strict_int(updated_at_ms):
        return None
    if connected_client_name is not None and not isinstance(connected_client_name, str):
        return None
    if viewer_url is not None and not isinstance(viewer_url, str):
        return None

    return SessionManifest(
        schema_version=_SCHEMA_VERSION,
        pid=pid,
        port=port,
        token=token,
        project_name=project_name,
        project_path=project_path,
        godot_version=godot_version,
        renderer=renderer,
        headless=headless,
        status=status,
        connected_client_name=connected_client_name,
        viewer_url=viewer_url,
        started_at_ms=started_at_ms,
        updated_at_ms=updated_at_ms,
        manifest_path=path,
    )


def list_live_sessions(
    sessions_dir: Path | None = None,
    prune_stale: bool = True,
) -> list[SessionManifest]:
    """Scan local session manifests, skip corrupt files, and optionally prune dead PIDs."""
    target_dir = sessions_dir if sessions_dir is not None else get_sessions_dir()
    if not target_dir.is_dir():
        return []

    live: list[SessionManifest] = []
    for path in sorted(target_dir.glob("*.json")):
        manifest = _parse_manifest(path)
        if manifest is None:
            continue
        if not is_pid_alive(manifest.pid):
            if prune_stale:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            continue
        live.append(manifest)

    live.sort(key=lambda s: (s.started_at_ms, s.updated_at_ms, s.pid), reverse=True)
    return live


def _normalize_project_path(raw: str) -> str:
    # Normalize slashes across platforms so C:/a/b and C:\a\b\ match reliably.
    unified = raw.strip().replace("\\", "/")
    normalized = os.path.normpath(unified).replace("\\", "/")
    if len(normalized) > 1:
        normalized = normalized.rstrip("/")
    return normalized.lower() if sys.platform == "win32" or os.name == "nt" else normalized


def select_session(
    sessions: list[SessionManifest],
    project_path: str | None = None,
    pid: int | None = None,
) -> SessionManifest | None:
    """Select a live session by pid, project_path, or newest start timestamp."""
    if not sessions:
        return None

    candidates = sessions
    if pid is not None:
        candidates = [s for s in candidates if s.pid == pid]
    if project_path is not None and project_path.strip():
        target = _normalize_project_path(project_path)
        candidates = [
            s for s in candidates if _normalize_project_path(s.project_path) == target
        ]

    if not candidates:
        return None
    return max(candidates, key=lambda s: (s.started_at_ms, s.updated_at_ms, s.pid))
