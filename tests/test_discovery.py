from __future__ import annotations

import json
import os
from pathlib import Path

from godot_livemcp.discovery import is_pid_alive, list_live_sessions, select_session


def _write_manifest(
    directory: Path,
    filename: str,
    *,
    pid: int,
    port: int,
    project_path: str,
    started_at_ms: int,
    updated_at_ms: int | None = None,
    project_name: str = "Demo Project",
) -> Path:
    path = directory / filename
    payload = {
        "schema_version": 1,
        "pid": pid,
        "port": port,
        "token": "a" * 64,
        "project_name": project_name,
        "project_path": project_path,
        "godot_version": "4.7.2.stable",
        "renderer": "gl_compatibility",
        "headless": False,
        "status": "listening",
        "connected_client_name": None,
        "viewer_url": None,
        "started_at_ms": started_at_ms,
        "updated_at_ms": started_at_ms if updated_at_ms is None else updated_at_ms,
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_discovery_lists_valid_and_selects_by_project_or_newest(tmp_path: Path) -> None:
    current_pid = os.getpid()
    _write_manifest(
        tmp_path,
        "older.json",
        pid=current_pid,
        port=18765,
        project_path="C:/Projects/Alpha",
        started_at_ms=1000,
        project_name="Alpha",
    )
    _write_manifest(
        tmp_path,
        "newer.json",
        pid=current_pid,
        port=18766,
        project_path="C:/Projects/Beta",
        started_at_ms=2000,
        project_name="Beta",
    )

    sessions = list_live_sessions(tmp_path, prune_stale=False)
    assert len(sessions) == 2
    assert sessions[0].project_name == "Beta"
    assert sessions[1].project_name == "Alpha"

    # Default selects the newest session.
    newest = select_session(sessions)
    assert newest is not None
    assert newest.port == 18766

    # Match by project_path across slash styles.
    alpha = select_session(sessions, project_path="C:\\Projects\\Alpha\\")
    assert alpha is not None
    assert alpha.port == 18765

    # Match by explicit pid (tie-breaking on newest).
    by_pid = select_session(sessions, pid=current_pid)
    assert by_pid is not None
    assert by_pid.port == 18766

    assert select_session(sessions, project_path="C:/Projects/Missing") is None
    assert select_session(sessions, pid=999999999) is None
    assert select_session([]) is None


def test_discovery_skips_corrupt_and_prunes_dead_pids(tmp_path: Path) -> None:
    current_pid = os.getpid()
    dead_pid = 99999999

    assert is_pid_alive(current_pid) is True
    assert is_pid_alive(dead_pid) is False
    assert is_pid_alive(0) is False
    assert is_pid_alive(-5) is False

    corrupt_path = tmp_path / "corrupt.json"
    corrupt_path.write_text("{half-written", encoding="utf-8")

    non_dict_path = tmp_path / "list.json"
    non_dict_path.write_text("[1, 2, 3]", encoding="utf-8")

    bad_schema_path = tmp_path / "bad_schema.json"
    bad_schema_path.write_text(
        json.dumps({"schema_version": 99, "pid": current_pid}), encoding="utf-8"
    )

    dead_path = _write_manifest(
        tmp_path,
        f"{dead_pid}.json",
        pid=dead_pid,
        port=18770,
        project_path="C:/Projects/Dead",
        started_at_ms=500,
    )
    live_path = _write_manifest(
        tmp_path,
        f"{current_pid}.json",
        pid=current_pid,
        port=18771,
        project_path="C:/Projects/Live",
        started_at_ms=3000,
        project_name="Live",
    )
    tmp_in_flight = tmp_path / "12345.json.tmp"
    tmp_in_flight.write_text("partial", encoding="utf-8")

    # Without pruning, dead manifest stays on disk.
    sessions_no_prune = list_live_sessions(tmp_path, prune_stale=False)
    assert [s.manifest_path for s in sessions_no_prune] == [live_path]
    assert dead_path.exists()

    # With pruning, dead manifest is removed while corrupt/tmp files are skipped safely.
    sessions = list_live_sessions(tmp_path, prune_stale=True)
    assert len(sessions) == 1
    assert sessions[0].pid == current_pid
    assert sessions[0].port == 18771
    assert sessions[0].project_name == "Live"
    assert sessions[0].manifest_path == live_path
    assert not dead_path.exists()
    assert corrupt_path.exists()
    assert tmp_in_flight.exists()
