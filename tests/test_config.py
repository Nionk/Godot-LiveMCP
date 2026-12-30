from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from godot_livemcp import config
from godot_livemcp.config import (
    GodotNotFoundError,
    ServerConfig,
    find_godot_binary,
    generate_token,
    get_sessions_dir,
)


def test_find_godot_explicit_env_and_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    explicit_exe = tmp_path / "explicit_godot.exe"
    env_exe = tmp_path / "env_godot.exe"
    cache_exe = tmp_path / "cache_godot.exe"
    for path in (explicit_exe, env_exe, cache_exe):
        path.write_bytes(b"binary")

    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    (cfg_dir / "config.json").write_text(
        json.dumps({"godot_path": str(cache_exe)}),
        encoding="utf-8",
    )

    monkeypatch.setenv("GODOT_BIN", str(env_exe))
    assert find_godot_binary(str(explicit_exe), config_dir=cfg_dir) == explicit_exe

    missing_explicit = tmp_path / "does_not_exist.exe"
    with pytest.raises(GodotNotFoundError):
        find_godot_binary(str(missing_explicit), config_dir=cfg_dir)

    assert find_godot_binary(None, config_dir=cfg_dir) == env_exe

    monkeypatch.setenv("GODOT_BIN", str(tmp_path / "missing_env.exe"))
    with pytest.raises(GodotNotFoundError):
        find_godot_binary(None, config_dir=cfg_dir)

    monkeypatch.delenv("GODOT_BIN", raising=False)
    assert find_godot_binary(None, config_dir=cfg_dir) == cache_exe

    (cfg_dir / "config.json").write_text("{corrupt", encoding="utf-8")
    monkeypatch.setattr(config.shutil, "which", lambda _name: None)
    monkeypatch.setattr(config, "_os_search_paths", lambda: [])
    with pytest.raises(GodotNotFoundError):
        find_godot_binary(None, config_dir=cfg_dir)


def test_find_godot_prefers_console_exe_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program_files = tmp_path / "Program Files"
    # Mirror real Windows install layout where the enclosing directory ends in .exe.
    nested_dir = program_files / "Godot_v4.7.2-stable_win64.exe"
    nested_dir.mkdir(parents=True)
    gui_exe = nested_dir / "Godot_v4.7.2-stable_win64.exe"
    console_exe = nested_dir / "Godot_v4.7.2-stable_win64_console.exe"
    gui_exe.write_bytes(b"gui")
    console_exe.write_bytes(b"console")

    empty_cfg = tmp_path / "empty_cfg"
    monkeypatch.delenv("GODOT_BIN", raising=False)
    monkeypatch.setattr(config, "_is_windows", lambda: True)
    monkeypatch.setattr(config.shutil, "which", lambda _name: None)
    monkeypatch.setattr(config, "_windows_search_roots", lambda: [program_files])

    found = find_godot_binary(None, config_dir=empty_cfg)
    assert found == console_exe

    # Also verify a PATH hit on the GUI binary upgrades to a sibling *_console.exe.
    monkeypatch.setattr(
        config.shutil,
        "which",
        lambda name: str(gui_exe) if name == "godot4" else None,
    )
    assert find_godot_binary(None, config_dir=empty_cfg) == console_exe


def test_find_godot_sorts_semver_without_arch_digits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program_files = tmp_path / "Program Files"
    names = [
        "Godot_v4.4.1-stable_win64_console.exe",
        "Godot_v4.7-stable_win64_console.exe",
        "Godot_v4.7.2-stable_win64_console.exe",
        "godot_console.exe",
    ]
    created: dict[str, Path] = {}
    for name in names:
        install_dir = program_files / name.replace("_console", "")
        install_dir.mkdir(parents=True)
        exe = install_dir / name
        exe.write_bytes(b"console")
        created[name] = exe

    empty_cfg = tmp_path / "empty_cfg"
    monkeypatch.delenv("GODOT_BIN", raising=False)
    monkeypatch.setattr(config, "_is_windows", lambda: True)
    monkeypatch.setattr(config.shutil, "which", lambda _name: None)
    monkeypatch.setattr(config, "_windows_search_roots", lambda: [program_files])

    assert (
        find_godot_binary(None, config_dir=empty_cfg)
        == created["Godot_v4.7.2-stable_win64_console.exe"]
    )

    created["Godot_v4.7.2-stable_win64_console.exe"].unlink()
    assert (
        find_godot_binary(None, config_dir=empty_cfg)
        == created["Godot_v4.7-stable_win64_console.exe"]
    )


def test_generate_token_length_64_hex() -> None:
    first = generate_token()
    second = generate_token()

    assert len(first) == 64
    assert len(second) == 64
    assert re.fullmatch(r"[0-9a-f]{64}", first)
    assert re.fullmatch(r"[0-9a-f]{64}", second)
    assert first != second


def test_server_config_defaults_and_sessions_dir() -> None:
    cfg = ServerConfig()
    assert cfg.viewer_host == "127.0.0.1"
    assert cfg.viewer_port == 8765
    assert cfg.public_mjpg is False
    assert cfg.ring_buffer_frames == 120
    assert cfg.ring_buffer_max_bytes == 16 * 1024 * 1024
    assert cfg.clip_fps == 10
    assert cfg.clip_max_seconds == 10

    sessions_dir = get_sessions_dir()
    assert sessions_dir.name == "sessions"
    assert sessions_dir.parent.name == "godot-livemcp"
