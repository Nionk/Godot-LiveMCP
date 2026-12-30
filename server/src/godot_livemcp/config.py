from __future__ import annotations

import json
import os
import re
import shutil
import sys
import secrets
from dataclasses import dataclass
from pathlib import Path

_VERSION_RE = re.compile(r"(?:^|[^0-9])v?(\d+)\.(\d+)(?:\.(\d+))?")
_GODOT_BIN_ENV = "GODOT_BIN"
_APP_DIR_NAME = "godot-livemcp"
_CONFIG_FILENAME = "config.json"


class GodotNotFoundError(RuntimeError):
    """Raised when no usable Godot 4.4+ executable can be located."""


@dataclass(slots=True)
class ServerConfig:
    """Runtime configuration defaults for the Godot LiveMCP companion server."""

    viewer_host: str = "127.0.0.1"
    viewer_port: int = 8765
    public_mjpg: bool = False
    default_stream_fps: int = 30
    ring_buffer_frames: int = 120
    ring_buffer_max_bytes: int = 16 * 1024 * 1024
    clip_fps: int = 10
    clip_max_seconds: int = 10


def _is_windows() -> bool:
    return sys.platform == "win32" or os.name == "nt"


def get_config_dir() -> Path:
    """Return the per-user configuration directory for godot-livemcp."""
    if _is_windows():
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        base = (
            Path(local_app_data)
            if local_app_data
            else Path.home() / "AppData" / "Local"
        )
        return base / _APP_DIR_NAME

    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / _APP_DIR_NAME

    xdg_config = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg_config) if xdg_config else Path.home() / ".config"
    return base / _APP_DIR_NAME


def get_sessions_dir() -> Path:
    """Return the per-user runtime directory containing session manifests."""
    if _is_windows():
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        base = (
            Path(local_app_data)
            if local_app_data
            else Path.home() / "AppData" / "Local"
        )
        return base / _APP_DIR_NAME / "sessions"

    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / _APP_DIR_NAME / "sessions"

    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    base = Path(xdg_runtime) if xdg_runtime else Path.home() / ".cache"
    return base / _APP_DIR_NAME / "sessions"


def generate_token() -> str:
    """Generate a cryptographically random 64-character lowercase hex token."""
    return secrets.token_hex(32)


def _is_console_exe(path: Path) -> bool:
    return path.name.lower().endswith("_console.exe")


def _prefer_console_sibling(path: Path) -> Path:
    if not _is_windows() or _is_console_exe(path):
        return path
    if path.suffix.lower() != ".exe":
        return path
    sibling = path.with_name(f"{path.stem}_console.exe")
    if sibling.is_file():
        return sibling
    return path


def _version_sort_key(name: str) -> tuple[int, int, int]:
    match = _VERSION_RE.search(name)
    if match is None:
        return (0, 0, 0)
    major = int(match.group(1))
    minor = int(match.group(2))
    patch = int(match.group(3)) if match.group(3) is not None else 0
    return (-major, -minor, -patch)


def _windows_search_roots() -> list[Path]:
    roots: list[Path] = []
    for env_key, fallback in (
        ("ProgramFiles", r"C:\Program Files"),
        ("ProgramFiles(x86)", r"C:\Program Files (x86)"),
    ):
        value = os.environ.get(env_key, fallback).strip()
        if value:
            roots.append(Path(value))

    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        roots.append(Path(local_app_data) / "Programs")
    return roots


def _iter_godot_files(entry: Path, max_depth: int) -> list[Path]:
    results: list[Path] = []
    if entry.is_file():
        if _is_windows_godot_exe(entry):
            results.append(entry)
        return results

    if not entry.is_dir() or max_depth < 0:
        return results

    # Scan up to max_depth subdirectories to cover nested zip extractions.
    stack: list[tuple[Path, int]] = [(entry, 0)]
    while stack:
        current, depth = stack.pop()
        try:
            children = list(current.iterdir())
        except OSError:
            continue
        for child in children:
            try:
                if child.is_file():
                    if _is_windows_godot_exe(child):
                        results.append(child)
                elif child.is_dir() and depth < max_depth:
                    stack.append((child, depth + 1))
            except OSError:
                continue
    return results


def _is_windows_godot_exe(path: Path) -> bool:
    name = path.name.lower()
    return name.endswith(".exe") and "godot" in name


def _os_search_paths() -> list[Path]:
    if _is_windows():
        candidates: list[Path] = []
        for root in _windows_search_roots():
            if not root.is_dir():
                continue
            try:
                entries = list(root.glob("Godot*"))
            except OSError:
                continue
            for entry in entries:
                candidates.extend(_iter_godot_files(entry, max_depth=2))

        candidates.sort(
            key=lambda p: (
                0 if _is_console_exe(p) else 1,
                _version_sort_key(p.name),
                p.name.lower(),
            )
        )
        return candidates

    if sys.platform == "darwin":
        return [
            Path("/Applications/Godot.app/Contents/MacOS/Godot"),
            Path.home() / "Applications" / "Godot.app" / "Contents" / "MacOS" / "Godot",
        ]

    return [
        Path("/usr/local/bin/godot4"),
        Path("/usr/local/bin/godot"),
        Path("/usr/bin/godot4"),
        Path("/usr/bin/godot"),
        Path.home() / ".local" / "bin" / "godot4",
        Path.home() / ".local" / "bin" / "godot",
    ]


def _read_cached_godot_path(config_dir: Path | None) -> Path | None:
    base_dir = config_dir if config_dir is not None else get_config_dir()
    cache_file = base_dir / _CONFIG_FILENAME
    if not cache_file.is_file():
        return None
    try:
        data = json.loads(cache_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None

    for key in ("godot_path", "godot_bin"):
        raw = data.get(key)
        if isinstance(raw, str) and raw.strip():
            candidate = Path(raw.strip())
            if candidate.is_file():
                return candidate
    return None


def find_godot_binary(
    explicit_path: str | None = None,
    config_dir: Path | None = None,
) -> Path:
    """Locate a Godot 4.4+ binary using the documented discovery chain.

    Resolution order:
      1. Explicit `explicit_path` argument (fails loudly if missing).
      2. `GODOT_BIN` environment variable (fails loudly if missing).
      3. Cached `config.json` in `config_dir` or default user config directory.
      4. `PATH` lookup and OS standard installation paths (preferring
         `*_console.exe` on Windows).
    """
    if explicit_path is not None and explicit_path.strip():
        candidate = Path(explicit_path.strip())
        if candidate.is_file():
            return candidate
        raise GodotNotFoundError(
            f"Explicit godot_path does not exist or is not a file: {candidate}. "
            "Pass a valid Godot 4.4+ executable path or set GODOT_BIN."
        )

    env_value = os.environ.get(_GODOT_BIN_ENV, "").strip()
    if env_value:
        candidate = Path(env_value)
        if candidate.is_file():
            return candidate
        raise GodotNotFoundError(
            f"{_GODOT_BIN_ENV} points to a missing executable: {candidate}. "
            f"Update {_GODOT_BIN_ENV} or pass godot_path explicitly."
        )

    cached = _read_cached_godot_path(config_dir)
    if cached is not None:
        return cached

    names = (
        ("godot_console", "godot4_console", "godot", "godot4")
        if _is_windows()
        else ("godot4", "godot", "godot4_console", "godot_console")
    )
    for name in names:
        found = shutil.which(name)
        if found:
            candidate = _prefer_console_sibling(Path(found))
            if candidate.is_file():
                return candidate

    for candidate in _os_search_paths():
        if candidate.is_file():
            return candidate

    raise GodotNotFoundError(
        "Could not locate a Godot 4.4+ executable. Pass godot_path explicitly, "
        f"set {_GODOT_BIN_ENV}, or store godot_path in "
        f"{(config_dir if config_dir is not None else get_config_dir()) / _CONFIG_FILENAME}."
    )
