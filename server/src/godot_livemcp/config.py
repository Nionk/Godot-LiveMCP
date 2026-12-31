from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

_VERSION_RE = re.compile(r"(?:^|[^0-9])v?(\d+)\.(\d+)(?:\.(\d+))?")
_GODOT_BIN_ENV = "GODOT_BIN"
_APP_DIR_NAME = "godot-livemcp"
_CONFIG_FILENAME = "config.json"
_DISALLOWED_BINARY_SUFFIXES = frozenset({
    ".bat",
    ".cmd",
    ".ps1",
    ".py",
    ".pyw",
    ".vbs",
    ".vbe",
    ".js",
    ".jse",
    ".wsf",
    ".wsh",
    ".sh",
    ".bash",
    ".zsh",
    ".msi",
    ".com",
})
_SAFE_LAUNCH_FLAGS_NO_VALUE = frozenset({
    "--verbose",
    "--debug-collisions",
    "--debug-navigation",
    "--debug-paths",
    "--disable-render-loop",
    "--single-window",
    "--maximized",
    "--fullscreen",
    "--windowed",
    "--always-on-top",
    "--no-window",
    "--headless",
    "--quiet",
})
_SAFE_LAUNCH_FLAGS_WITH_VALUE = frozenset({
    "--max-fps",
    "--fixed-fps",
    "--rendering-method",
    "--rendering-driver",
    "--display-driver",
    "--audio-driver",
    "--resolution",
    "--position",
    "--screen",
    "--time-scale",
    "--locale",
    "--gpu-index",
})
_VERIFIED_GODOT_CACHE: dict[tuple[str, int, int], str] = {}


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
    allow_unsafe_launch_args: bool = False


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


def _is_plausible_godot_binary_name(path: Path) -> bool:
    name = path.name.lower()
    if not name or "godot" not in name:
        return False
    if path.suffix.lower() in _DISALLOWED_BINARY_SUFFIXES:
        return False
    return True


def verify_godot_binary(path: Path) -> str:
    """Verify that `path` is an authentic Godot 4.4+ executable (cached by mtime/size)."""
    if not path.is_file():
        raise GodotNotFoundError(f"Godot executable does not exist: {path}")
    if not _is_plausible_godot_binary_name(path):
        raise GodotNotFoundError(
            f"SECURITY_ERROR: Executable does not appear to be a Godot binary: {path}"
        )
    resolved = path.resolve()
    try:
        st = resolved.stat()
        cache_key = (str(resolved), st.st_mtime_ns, st.st_size)
    except OSError as exc:
        raise GodotNotFoundError(f"Failed to stat Godot executable {path}: {exc}") from exc

    cached = _VERIFIED_GODOT_CACHE.get(cache_key)
    if cached is not None:
        return cached

    try:
        proc = subprocess.run(
            [str(resolved), "--version"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GodotNotFoundError(
            f"Failed to verify Godot executable {resolved} via --version: {exc}"
        ) from exc

    output = f"{proc.stdout}\n{proc.stderr}".strip()
    match = _VERSION_RE.search(output)
    if proc.returncode != 0 or match is None:
        raise GodotNotFoundError(
            f"SECURITY_ERROR: Binary {resolved} failed Godot --version verification "
            f"(rc={proc.returncode}, output={output[:120]!r})"
        )
    major = int(match.group(1))
    minor = int(match.group(2))
    if (major, minor) < (4, 4):
        raise GodotNotFoundError(
            f"Godot 4.4+ is required, but {resolved} reported version {output[:60]!r}"
        )

    version_str = output.splitlines()[0].strip() if output else f"{major}.{minor}"
    _VERIFIED_GODOT_CACHE[cache_key] = version_str
    return version_str


def validate_launch_scene(scene: str | None) -> str | None:
    """Validate optional launch scene as a safe res://*.tscn or res://*.scn path."""
    if scene is None:
        return None
    trimmed = scene.strip()
    if not trimmed:
        return None
    if not trimmed.startswith("res://"):
        raise ValueError(
            f"SECURITY_ERROR: 'scene' must start with 'res://' (got {scene!r})"
        )
    if "\\" in trimmed or ".." in trimmed or any(ord(ch) < 32 or ord(ch) == 127 for ch in trimmed):
        raise ValueError(
            f"SECURITY_ERROR: 'scene' contains forbidden path traversal or control characters: {scene!r}"
        )
    lower = trimmed.lower()
    if not (lower.endswith(".tscn") or lower.endswith(".scn")):
        raise ValueError(
            f"SECURITY_ERROR: 'scene' must point to a .tscn or .scn file (got {scene!r})"
        )
    return trimmed


def validate_launch_extra_args(
    extra_args: list[str] | None,
    *,
    allow_unsafe: bool = False,
) -> list[str]:
    """Validate extra Godot CLI arguments against a strict safety allowlist."""
    if not extra_args:
        return []
    cleaned = [str(arg) for arg in extra_args]
    if allow_unsafe:
        return cleaned

    validated: list[str] = []
    idx = 0
    while idx < len(cleaned):
        token = cleaned[idx]
        if not token or any(ord(ch) < 32 or ord(ch) == 127 for ch in token):
            raise ValueError(f"SECURITY_ERROR: Invalid control character in extra_args[{idx}]")
        if "=" in token:
            flag, val = token.split("=", 1)
            if flag in _SAFE_LAUNCH_FLAGS_WITH_VALUE and val:
                validated.append(token)
                idx += 1
                continue
            raise ValueError(
                f"SECURITY_ERROR: Disallowed launch argument {token!r}. "
                "Only safe display/rendering/FPS flags are allowed unless --allow-unsafe-launch-args is set."
            )
        if token in _SAFE_LAUNCH_FLAGS_NO_VALUE:
            validated.append(token)
            idx += 1
            continue
        if token in _SAFE_LAUNCH_FLAGS_WITH_VALUE:
            if idx + 1 >= len(cleaned) or cleaned[idx + 1].startswith("-"):
                raise ValueError(f"SECURITY_ERROR: Launch flag {token!r} requires a value")
            val_token = cleaned[idx + 1]
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in val_token):
                raise ValueError(f"SECURITY_ERROR: Invalid control character in value for {token!r}")
            validated.append(token)
            validated.append(val_token)
            idx += 2
            continue
        raise ValueError(
            f"SECURITY_ERROR: Disallowed launch argument {token!r}. "
            "Only safe display/rendering/FPS flags are allowed unless --allow-unsafe-launch-args is set."
        )
    return validated


def find_godot_binary(
    explicit_path: str | None = None,
    config_dir: Path | None = None,
) -> Path:
    """Locate a Godot 4.4+ binary using the documented discovery chain.

    Resolution order:
      1. Explicit `explicit_path` argument (fails loudly if missing or non-Godot).
      2. `GODOT_BIN` environment variable (fails loudly if missing).
      3. Cached `config.json` in `config_dir` or default user config directory.
      4. `PATH` lookup and OS standard installation paths (preferring
         `*_console.exe` on Windows).
    """
    if explicit_path is not None and explicit_path.strip():
        candidate = Path(explicit_path.strip())
        if candidate.is_file():
            if not _is_plausible_godot_binary_name(candidate):
                raise GodotNotFoundError(
                    f"SECURITY_ERROR: Explicit godot_path does not appear to be a Godot executable: {candidate}. "
                    "Pass a valid Godot 4.4+ executable path or set GODOT_BIN."
                )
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
