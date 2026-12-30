from __future__ import annotations

import os
import subprocess
from pathlib import Path


def test_package_imports_and_gdignore_present(repo_root: Path) -> None:
    import godot_livemcp

    assert godot_livemcp.__version__ == "0.1.0"
    for folder in ("server", "tests", "docs"):
        assert (repo_root / folder / ".gdignore").is_file(), f"Missing {folder}/.gdignore"
    assert (repo_root / "project.godot").is_file()
    assert (repo_root / ".gitattributes").is_file()
    assert (repo_root / ".gitignore").is_file()


def test_gitattributes_exports_only_addon(repo_root: Path) -> None:
    ignored_paths = [
        "demo/main_3d.tscn",
        "demo/main_2d.tscn",
        "server/src/godot_livemcp/__init__.py",
        "tests/conftest.py",
        "docs/protocol.md",
        "project.godot",
        "pyproject.toml",
        ".gitignore",
        ".gitattributes",
        "README.md",
        "godot_agent_bridge_research.md",
        "addons/other_plugin/foo.gd",
        "uv.lock",
    ]
    exported_paths = [
        "addons",
        "addons/",
        "addons/godot_livemcp",
        "addons/godot_livemcp/",
        "addons/godot_livemcp/plugin.cfg",
        "addons/godot_livemcp/runtime/bridge_entry.gd",
    ]

    for rel in ignored_paths:
        proc = subprocess.run(
            ["git", "check-attr", "export-ignore", "--", rel],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
        )
        assert proc.stdout.strip().endswith(": set"), f"Expected export-ignore set for {rel}, got: {proc.stdout!r}"

    for rel in exported_paths:
        proc = subprocess.run(
            ["git", "check-attr", "export-ignore", "--", rel],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
        )
        assert proc.stdout.strip().endswith(": unset"), f"Expected export-ignore unset for {rel}, got: {proc.stdout!r}"


def test_project_godot_configuration(repo_root: Path) -> None:
    project_file = repo_root / "project.godot"
    assert project_file.is_file()
    content = project_file.read_text(encoding="utf-8")

    assert 'run/main_scene="res://demo/main_3d.tscn"' in content
    assert 'renderer/rendering_method="gl_compatibility"' in content
    for action in ("move_forward", "move_back", "move_left", "move_right", "jump", "sprint"):
        assert f"{action}=" in content, f"Missing InputMap action {action} in project.godot"


def _run_godot_headless(
    godot_bin: Path,
    repo_root: Path,
    scene: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = [str(godot_bin), "--headless", "--path", str(repo_root)]
    if scene is not None:
        cmd.append(scene)
    cmd.append("--quit")

    env = os.environ.copy()
    env.pop("GODOT_LIVEMCP_TEST_EMIT_LOGS", None)
    if extra_env:
        env.update(extra_env)

    return subprocess.run(
        cmd,
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _assert_clean_godot_output(proc: subprocess.CompletedProcess[str], label: str) -> None:
    combined = f"{proc.stdout}\n{proc.stderr}"
    assert proc.returncode == 0, f"{label} exited with {proc.returncode}:\n{combined}"
    for marker in ("SCRIPT ERROR", "ERROR:", "WARNING:", "Parse Error"):
        assert marker not in combined, f"{label} emitted {marker!r}:\n{combined}"


def test_godot_demo_scripts_parse_cleanly(godot_bin: Path, repo_root: Path) -> None:
    main_3d_scene = repo_root / "demo" / "main_3d.tscn"
    main_2d_scene = repo_root / "demo" / "main_2d.tscn"
    assert main_3d_scene.is_file()
    assert main_2d_scene.is_file()

    proc_3d = _run_godot_headless(godot_bin, repo_root)
    _assert_clean_godot_output(proc_3d, "main_3d.tscn")

    proc_2d = _run_godot_headless(godot_bin, repo_root, scene="res://demo/main_2d.tscn")
    _assert_clean_godot_output(proc_2d, "main_2d.tscn")


def test_demo_3d_emits_test_logs_only_when_env_set(godot_bin: Path, repo_root: Path) -> None:
    proc = _run_godot_headless(
        godot_bin,
        repo_root,
        extra_env={"GODOT_LIVEMCP_TEST_EMIT_LOGS": "1"},
    )
    combined = f"{proc.stdout}\n{proc.stderr}"
    assert proc.returncode == 0, f"main_3d with log env exited with {proc.returncode}:\n{combined}"
    assert "GodotLiveMCP test warning" in combined
    assert "GodotLiveMCP test error" in combined
    assert "SCRIPT ERROR" not in combined
