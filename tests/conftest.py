from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

DEFAULT_WINDOWS_GODOT_BIN = Path(
    r"C:\Program Files\Godot_v4.7.2-stable_win64.exe\Godot_v4.7.2-stable_win64_console.exe"
)


@pytest.fixture(scope="session")
def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def godot_bin() -> Path:
    env_value = os.environ.get("GODOT_BIN", "").strip()
    if env_value:
        candidate = Path(env_value)
        if candidate.is_file():
            return candidate
        raise FileNotFoundError(f"GODOT_BIN points to a missing executable: {candidate}")

    if DEFAULT_WINDOWS_GODOT_BIN.is_file():
        return DEFAULT_WINDOWS_GODOT_BIN

    for name in ("godot", "godot4", "godot_console", "godot4_console"):
        found = shutil.which(name)
        if found:
            return Path(found)

    raise FileNotFoundError(
        "Could not locate Godot 4.4+ executable. Set GODOT_BIN to the Godot console binary."
    )
