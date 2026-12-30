from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path


def _run_godot_script(
    godot_bin: Path,
    project_dir: Path,
    script_arg: str,
    env: dict[str, str] | None = None,
    timeout: int = 30,
) -> tuple[subprocess.CompletedProcess[str], str]:
    proc = subprocess.run(
        [str(godot_bin), "--headless", "--path", str(project_dir), "-s", script_arg],
        cwd=project_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    combined = f"{proc.stdout}\n{proc.stderr}"
    return proc, combined


def _assert_clean_output(combined: str, context: str) -> None:
    for marker in ("SCRIPT ERROR", "ERROR:", "WARNING:", "Parse Error"):
        assert marker not in combined, f"{context} emitted {marker!r}:\n{combined}"


def test_export_stripper_skips_runtime_in_release_keeps_bridge_entry_and_keeps_all_in_debug(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
) -> None:
    stripper_path = repo_root / "addons" / "godot_livemcp" / "export_stripper.gd"
    assert stripper_path.is_file(), f"Missing export stripper: {stripper_path}"

    probe_path = tmp_path / "probe_export_stripper.gd"
    probe_path.write_text(
        """extends SceneTree

var _checked: bool = false

func _process(_delta: float) -> bool:
\tif _checked:
\t\treturn true
\t_checked = true

\tvar script_res: GDScript = load("res://addons/godot_livemcp/export_stripper.gd") as GDScript
\tif script_res == null:
\t\tpush_error("Failed to load export_stripper.gd")
\t\tquit(1)
\t\treturn true

\tvar release_features: PackedStringArray = PackedStringArray(["template", "windows"])
\tvar empty_features: PackedStringArray = PackedStringArray()
\tvar debug_features: PackedStringArray = PackedStringArray(["debug", "windows"])
\tvar debug_only: PackedStringArray = PackedStringArray(["debug"])

\tvar expected_release: Dictionary = {
\t\t"res://addons/godot_livemcp/runtime/bridge_entry.gd": false,
\t\t"res://addons/godot_livemcp/runtime/bridge_entry.gd.uid": false,
\t\t"res://addons/godot_livemcp/runtime/agent_bridge.gd": true,
\t\t"res://addons/godot_livemcp/runtime/ws_server.gd": true,
\t\t"res://addons/godot_livemcp/runtime/session_discovery.gd": true,
\t\t"res://addons/godot_livemcp/plugin.gd": true,
\t\t"res://addons/godot_livemcp/export_stripper.gd": true,
\t\t"res://addons/godot_livemcp/editor/dock.gd": true,
\t\t"res://demo/main_3d.gd": false,
\t\t"res://addons/godot_livemcp_other/tool.gd": false,
\t}

\tfor path_key: String in expected_release.keys():
\t\tvar expected: bool = bool(expected_release[path_key])
\t\tvar actual_rel: bool = bool(script_res.call("should_skip_export_file", path_key, release_features))
\t\tif actual_rel != expected:
\t\t\tpush_error("Release mismatch for " + path_key + ": got " + str(actual_rel))
\t\t\tquit(1)
\t\t\treturn true
\t\tvar actual_empty: bool = bool(script_res.call("should_skip_export_file", path_key, empty_features))
\t\tif actual_empty != expected:
\t\t\tpush_error("Empty-features mismatch for " + path_key + ": got " + str(actual_empty))
\t\t\tquit(1)
\t\t\treturn true
\t\tvar actual_dbg: bool = bool(script_res.call("should_skip_export_file", path_key, debug_features))
\t\tif actual_dbg:
\t\t\tpush_error("Debug mismatch for " + path_key + ": expected false")
\t\t\tquit(1)
\t\t\treturn true
\t\tvar actual_dbg_only: bool = bool(script_res.call("should_skip_export_file", path_key, debug_only))
\t\tif actual_dbg_only:
\t\t\tpush_error("Debug-only mismatch for " + path_key + ": expected false")
\t\t\tquit(1)
\t\t\treturn true

\tprint("EXPORT_STRIPPER_OK")
\tquit(0)
\treturn true
""",
        encoding="utf-8",
    )

    env = os.environ.copy()
    env["GODOT_LIVEMCP_DISABLE"] = "1"
    proc, combined = _run_godot_script(godot_bin, repo_root, str(probe_path), env=env)
    assert proc.returncode == 0, f"Export stripper probe failed:\n{combined}"
    assert "EXPORT_STRIPPER_OK" in proc.stdout, f"Missing marker:\n{combined}"
    _assert_clean_output(combined, "export_stripper probe")

    # Verify real EditorExportPlugin instantiation and full plugin mount/unmount inside Godot Editor.
    editor_proj = tmp_path / "editor_probe_proj"
    addon_dst = editor_proj / "addons" / "godot_livemcp"
    (addon_dst / "runtime").mkdir(parents=True, exist_ok=True)
    (addon_dst / "editor").mkdir(parents=True, exist_ok=True)
    for rel in (
        "plugin.cfg",
        "plugin.gd",
        "export_stripper.gd",
        "editor/dock.gd",
        "runtime/bridge_entry.gd",
    ):
        shutil.copy2(repo_root / "addons" / "godot_livemcp" / rel, addon_dst / rel)

    probe_addon = editor_proj / "addons" / "probe_stripper"
    probe_addon.mkdir(parents=True, exist_ok=True)
    (probe_addon / "plugin.cfg").write_text(
        """[plugin]

name="Probe Stripper"
description="Temp probe"
author="Test"
version="0.1.0"
script="probe_plugin.gd"
""",
        encoding="utf-8",
    )
    (probe_addon / "probe_plugin.gd").write_text(
        """@tool
extends EditorPlugin

func _enter_tree() -> void:
\tvar script_res: GDScript = load("res://addons/godot_livemcp/export_stripper.gd") as GDScript
\tif script_res == null:
\t\tpush_error("Failed to load export_stripper.gd in editor")
\t\treturn
\tvar stripper: EditorExportPlugin = script_res.new() as EditorExportPlugin
\tif stripper == null:
\t\tpush_error("Failed to instantiate EditorExportPlugin in editor")
\t\treturn
\tvar plugin_name: String = str(stripper.call("_get_name"))
\tif plugin_name != "GodotLiveMCPExportStripper":
\t\tpush_error("Unexpected exporter name: " + plugin_name)
\t\treturn
\tvar rel_skip: bool = bool(stripper.call("should_skip_export_file", "res://addons/godot_livemcp/plugin.gd", PackedStringArray(["template"])))
\tvar keep_stub: bool = bool(stripper.call("should_skip_export_file", "res://addons/godot_livemcp/runtime/bridge_entry.gd", PackedStringArray(["template"])))
\tif not rel_skip or keep_stub:
\t\tpush_error("Unexpected instance skip results")
\t\treturn
\tprint("EDITOR_STRIPPER_INSTANCE_OK")
""",
        encoding="utf-8",
    )
    (editor_proj / "project.godot").write_text(
        """config_version=5

[application]
config/name="Editor Stripper Probe"
config/features=PackedStringArray("4.4", "GL Compatibility")

[editor_plugins]
enabled=PackedStringArray("res://addons/godot_livemcp/plugin.cfg", "res://addons/probe_stripper/plugin.cfg")
""",
        encoding="utf-8",
    )
    ed_proc = subprocess.run(
        [str(godot_bin), "--headless", "--editor", "--quit", "--path", str(editor_proj)],
        cwd=editor_proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    ed_combined = f"{ed_proc.stdout}\n{ed_proc.stderr}"
    assert ed_proc.returncode == 0, f"Editor probe failed:\n{ed_combined}"
    assert "EDITOR_STRIPPER_INSTANCE_OK" in ed_proc.stdout, f"Missing editor instance marker:\n{ed_combined}"
    _assert_clean_output(ed_combined, "editor stripper probe")


def test_release_stub_is_inert_and_forwarding_helpers_noop_safely(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
) -> None:
    release_proj = tmp_path / "release_proj"
    stub_dir = release_proj / "addons" / "godot_livemcp" / "runtime"
    stub_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(
        repo_root / "addons" / "godot_livemcp" / "runtime" / "bridge_entry.gd",
        stub_dir / "bridge_entry.gd",
    )

    assert not (stub_dir / "agent_bridge.gd").exists()

    (release_proj / "project.godot").write_text(
        """config_version=5

[application]
config/name="Release Stub Test"
config/features=PackedStringArray("4.4", "GL Compatibility")

[autoload]
GodotLiveMCP="*res://addons/godot_livemcp/runtime/bridge_entry.gd"
""",
        encoding="utf-8",
    )

    (release_proj / "probe_release.gd").write_text(
        """extends SceneTree

var _checked: bool = false

func _process(_delta: float) -> bool:
\tif _checked:
\t\treturn true
\t_checked = true

\tvar stub: Node = root.get_node_or_null("GodotLiveMCP")
\tif stub == null:
\t\tpush_error("GodotLiveMCP autoload missing")
\t\tquit(1)
\t\treturn true
\tif stub.is_active():
\t\tpush_error("Expected stub.is_active() == false")
\t\tquit(1)
\t\treturn true
\tif stub.is_processing():
\t\tpush_error("Expected is_processing() == false")
\t\tquit(1)
\t\treturn true
\tif stub.is_physics_processing():
\t\tpush_error("Expected is_physics_processing() == false")
\t\tquit(1)
\t\treturn true
\tif stub.is_processing_input():
\t\tpush_error("Expected is_processing_input() == false")
\t\tquit(1)
\t\treturn true
\tif stub.is_processing_unhandled_input():
\t\tpush_error("Expected is_processing_unhandled_input() == false")
\t\tquit(1)
\t\treturn true
\tif stub.get_child_count() != 0:
\t\tpush_error("Expected zero child nodes under stub")
\t\tquit(1)
\t\treturn true

\tstub.register_telemetry("x", func() -> Dictionary: return {"ok": true})
\tstub.unregister_telemetry("x")
\tvar mouse_pos: Vector2 = stub.get_virtual_mouse_position()
\tif mouse_pos != Vector2.ZERO:
\t\tpush_error("Expected Vector2.ZERO, got " + str(mouse_pos))
\t\tquit(1)
\t\treturn true

\tprint("RELEASE_STUB_OK")
\tquit(0)
\treturn true
""",
        encoding="utf-8",
    )

    env = os.environ.copy()
    env.pop("GODOT_LIVEMCP_DISABLE", None)
    proc, combined = _run_godot_script(godot_bin, release_proj, "res://probe_release.gd", env=env)
    assert proc.returncode == 0, f"Release stub probe failed:\n{combined}"
    assert "RELEASE_STUB_OK" in proc.stdout, f"Missing marker:\n{combined}"
    _assert_clean_output(combined, "release stub probe")


def test_editor_dock_mcp_config_json_and_zero_warnings(
    godot_bin: Path,
    repo_root: Path,
    tmp_path: Path,
) -> None:
    dock_path = repo_root / "addons" / "godot_livemcp" / "editor" / "dock.gd"
    assert dock_path.is_file(), f"Missing editor dock: {dock_path}"

    sessions_dir = tmp_path / "custom_sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    (sessions_dir / "corrupt.json").write_text("{not valid json", encoding="utf-8")
    (sessions_dir / "123.json.tmp").write_text("{}", encoding="utf-8")

    project_godot_before = (repo_root / "project.godot").read_text(encoding="utf-8")

    probe_path = tmp_path / "probe_dock.gd"
    probe_path.write_text(
        """extends SceneTree

var _step: int = 0
var _dock: Control = null
var _sessions_dir: String = ""

func _find_button(node: Node, label_text: String) -> Button:
\tif node is Button and (node as Button).text == label_text:
\t\treturn node as Button
\tfor child: Node in node.get_children():
\t\tvar found: Button = _find_button(child, label_text)
\t\tif found != null:
\t\t\treturn found
\treturn null

func _has_label_text(node: Node, target: String) -> bool:
\tif node is Label and (node as Label).text == target:
\t\treturn true
\tfor child: Node in node.get_children():
\t\tif _has_label_text(child, target):
\t\t\treturn true
\treturn false

func _write_json(path: String, payload: Dictionary) -> void:
\tvar f: FileAccess = FileAccess.open(path, FileAccess.WRITE)
\tf.store_string(JSON.stringify(payload))
\tf.close()

func _process(_delta: float) -> bool:
\tif _step == 0:
\t\t_step = 1
\t\tvar script_res: GDScript = load("res://addons/godot_livemcp/editor/dock.gd") as GDScript
\t\tif script_res == null:
\t\t\tpush_error("Failed to load dock.gd")
\t\t\tquit(1)
\t\t\treturn true
\t\t_dock = script_res.new() as Control
\t\troot.add_child(_dock)
\t\treturn false

\tvar json_text: String = str(_dock.call("build_mcp_config_json"))
\tprint("MCP_CONFIG_BEGIN")
\tprint(json_text)
\tprint("MCP_CONFIG_END")

\t_sessions_dir = OS.get_environment("GODOT_LIVEMCP_SESSIONS_DIR")
\tvar resolved: String = str(_dock.call("resolve_sessions_dir"))
\tif resolved != _sessions_dir:
\t\tpush_error("resolve_sessions_dir mismatch: " + resolved + " vs " + _sessions_dir)
\t\tquit(1)
\t\treturn true

\tif not _has_label_text(_dock, "Applies on next game launch"):
\t\tpush_error("Missing Applies on next game launch hint label")
\t\tquit(1)
\t\treturn true

\tvar viewer_btn: Button = _find_button(_dock, "Open Web Viewer")
\tif viewer_btn == null:
\t\tpush_error("Missing Open Web Viewer button")
\t\tquit(1)
\t\treturn true
\tvar copy_btn: Button = _find_button(_dock, "Copy MCP Config")
\tif copy_btn == null:
\t\tpush_error("Missing Copy MCP Config button")
\t\tquit(1)
\t\treturn true

\t_dock.call("refresh_status")
\tif not _has_label_text(_dock, "Idle"):
\t\tpush_error("Expected Idle status with only corrupt/tmp manifests")
\t\tquit(1)
\t\treturn true
\tif not viewer_btn.disabled:
\t\tpush_error("Open Web Viewer should be disabled when Idle")
\t\tquit(1)
\t\treturn true

\tvar my_pid: int = OS.get_process_id()
\tvar proj_path: String = ProjectSettings.globalize_path("res://").replace("\\\\", "/")
\tif OS.get_name() == "Windows":
\t\tproj_path = proj_path.to_upper()

\t_write_json(_sessions_dir.path_join("old.json"), {
\t\t"schema_version": 1,
\t\t"pid": my_pid,
\t\t"port": 18760,
\t\t"project_path": proj_path,
\t\t"status": "connected",
\t\t"connected_client_name": "old-client",
\t\t"viewer_url": "http://127.0.0.1:8765/?token=old",
\t\t"updated_at_ms": 100,
\t})
\t_write_json(_sessions_dir.path_join("other.json"), {
\t\t"schema_version": 1,
\t\t"pid": my_pid,
\t\t"port": 19999,
\t\t"project_path": "C:/some/other/project",
\t\t"status": "viewer_active",
\t\t"connected_client_name": "other-client",
\t\t"viewer_url": "http://127.0.0.1:9999/?token=other",
\t\t"updated_at_ms": 9999,
\t})
\t_write_json(_sessions_dir.path_join("dead.json"), {
\t\t"schema_version": 1,
\t\t"pid": 999999,
\t\t"port": 18769,
\t\t"project_path": proj_path,
\t\t"status": "viewer_active",
\t\t"connected_client_name": "dead-client",
\t\t"viewer_url": "http://127.0.0.1:8769/?token=dead",
\t\t"updated_at_ms": 5000,
\t})
\t_write_json(_sessions_dir.path_join("new_evil_url.json"), {
\t\t"schema_version": 1,
\t\t"pid": my_pid,
\t\t"port": 18765,
\t\t"project_path": proj_path,
\t\t"status": "connected",
\t\t"connected_client_name": "pytest-client",
\t\t"viewer_url": "https://evil.example.com/?token=x",
\t\t"updated_at_ms": 200,
\t})
\t_dock.call("refresh_status")
\tif not _has_label_text(_dock, "Connected: pytest-client"):
\t\tpush_error("Expected Connected: pytest-client status")
\t\tquit(1)
\t\treturn true
\tif not viewer_btn.disabled:
\t\tpush_error("Open Web Viewer must reject non-localhost URL")
\t\tquit(1)
\t\treturn true

\t_write_json(_sessions_dir.path_join("viewer_ok.json"), {
\t\t"schema_version": 1,
\t\t"pid": my_pid,
\t\t"port": 18765,
\t\t"project_path": proj_path,
\t\t"status": "viewer_active",
\t\t"connected_client_name": "pytest-client",
\t\t"viewer_url": "http://localhost:8765/?token=ok",
\t\t"updated_at_ms": 300,
\t})
\t_dock.call("refresh_status")
\tif not _has_label_text(_dock, "Viewer Active"):
\t\tpush_error("Expected Viewer Active status")
\t\tquit(1)
\t\treturn true
\tif viewer_btn.disabled:
\t\tpush_error("Open Web Viewer should be enabled for http://localhost: URL")
\t\tquit(1)
\t\treturn true

\troot.remove_child(_dock)
\t_dock.free()
\t_dock = null
\tprint("DOCK_OK")
\tquit(0)
\treturn true
""",
        encoding="utf-8",
    )

    env = os.environ.copy()
    env["GODOT_LIVEMCP_DISABLE"] = "1"
    env["GODOT_LIVEMCP_SESSIONS_DIR"] = str(sessions_dir)
    proc, combined = _run_godot_script(godot_bin, repo_root, str(probe_path), env=env)
    assert proc.returncode == 0, f"Dock probe failed:\n{combined}"
    assert "DOCK_OK" in proc.stdout, f"Missing DOCK_OK:\n{combined}"
    _assert_clean_output(combined, "dock probe")

    begin_idx = proc.stdout.index("MCP_CONFIG_BEGIN") + len("MCP_CONFIG_BEGIN")
    end_idx = proc.stdout.index("MCP_CONFIG_END")
    parsed_cfg = json.loads(proc.stdout[begin_idx:end_idx].strip())
    assert parsed_cfg["mcpServers"]["godot-livemcp"]["command"] == "uvx"
    assert parsed_cfg["mcpServers"]["godot-livemcp"]["args"] == ["godot-livemcp"]

    assert (repo_root / "project.godot").read_text(encoding="utf-8") == project_godot_before

    addon_scripts = sorted(
        p.relative_to(repo_root).as_posix()
        for p in (repo_root / "addons" / "godot_livemcp").rglob("*.gd")
    )
    assert len(addon_scripts) >= 12
    for rel in addon_scripts:
        res_path = f"res://{rel}"
        check_proc = subprocess.run(
            [str(godot_bin), "--headless", "--path", str(repo_root), "--check-only", "--script", res_path],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        check_combined = f"{check_proc.stdout}\n{check_proc.stderr}"
        assert check_proc.returncode == 0, f"--check-only failed for {res_path}:\n{check_combined}"
        _assert_clean_output(check_combined, f"--check-only {res_path}")
