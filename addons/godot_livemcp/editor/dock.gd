@tool
extends VBoxContainer

const SETTING_ALLOW_CALL_METHOD: String = "godot_livemcp/security/allow_call_method"
const SETTING_ALLOW_WARP_MOUSE: String = "godot_livemcp/security/allow_warp_mouse"
const APP_DIR_NAME: String = "godot-livemcp"
const SESSIONS_SUBDIR: String = "sessions"
const POLL_INTERVAL_SEC: float = 1.0
const FULL_RESCAN_INTERVAL_MS: int = 5000
const SCHEMA_VERSION: int = 1
const LOCAL_VIEWER_PREFIXES: Array[String] = [
	"http://127.0.0.1:",
	"http://localhost:",
]

var _ui_built: bool = false
var _syncing_controls: bool = false
var _poll_timer: Timer = null
var _status_label: Label = null
var _meta_label: Label = null
var _hint_label: Label = null
var _allow_call_method_check: CheckBox = null
var _allow_warp_mouse_check: CheckBox = null
var _copy_config_button: Button = null
var _open_viewer_button: Button = null
var _current_viewer_url: String = ""
var _current_session_token: String = ""
var _last_dir_signature: String = ""
var _cached_manifest_pid: int = 0
var _last_full_scan_ms: int = 0


func _ready() -> void:
	_build_ui()
	_sync_security_controls()
	refresh_status()

	_poll_timer = Timer.new()
	_poll_timer.name = "PollTimer"
	_poll_timer.wait_time = POLL_INTERVAL_SEC
	_poll_timer.one_shot = false
	_poll_timer.autostart = false
	_poll_timer.timeout.connect(_on_poll_timeout)
	add_child(_poll_timer)
	_poll_timer.start()


func _exit_tree() -> void:
	if _poll_timer != null and is_instance_valid(_poll_timer):
		_poll_timer.stop()
		if _poll_timer.timeout.is_connected(_on_poll_timeout):
			_poll_timer.timeout.disconnect(_on_poll_timeout)
		_poll_timer.queue_free()
	_poll_timer = null


func _on_poll_timeout() -> void:
	var sessions_dir: String = resolve_sessions_dir()
	var sig: String = _compute_sessions_signature(sessions_dir)
	var now_ms: int = Time.get_ticks_msec()
	var cached_pid_alive: bool = _cached_manifest_pid <= 0 or OS.is_process_running(_cached_manifest_pid)
	if sig == _last_dir_signature and cached_pid_alive and (now_ms - _last_full_scan_ms) < FULL_RESCAN_INTERVAL_MS:
		return
	refresh_status()


func build_mcp_config_json() -> String:
	var config: Dictionary = {
		"mcpServers": {
			"godot-livemcp": {
				"command": "uvx",
				"args": ["godot-livemcp"],
			},
		},
	}
	return JSON.stringify(config, "  ")


func resolve_sessions_dir() -> String:
	var env_override: String = OS.get_environment("GODOT_LIVEMCP_SESSIONS_DIR").strip_edges()
	if not env_override.is_empty():
		return env_override

	var os_name: String = OS.get_name()
	if os_name == "Windows":
		var local_app_data: String = OS.get_environment("LOCALAPPDATA").strip_edges()
		var win_base: String = local_app_data if not local_app_data.is_empty() else OS.get_cache_dir()
		return win_base.path_join(APP_DIR_NAME).path_join(SESSIONS_SUBDIR)

	if os_name == "macOS":
		var mac_home: String = OS.get_environment("HOME").strip_edges()
		if not mac_home.is_empty():
			return mac_home.path_join("Library").path_join("Caches").path_join(APP_DIR_NAME).path_join(SESSIONS_SUBDIR)
		return OS.get_cache_dir().path_join(APP_DIR_NAME).path_join(SESSIONS_SUBDIR)

	var xdg_runtime: String = OS.get_environment("XDG_RUNTIME_DIR").strip_edges()
	if not xdg_runtime.is_empty():
		return xdg_runtime.path_join(APP_DIR_NAME).path_join(SESSIONS_SUBDIR)

	var home: String = OS.get_environment("HOME").strip_edges()
	if not home.is_empty():
		return home.path_join(".cache").path_join(APP_DIR_NAME).path_join(SESSIONS_SUBDIR)

	return OS.get_cache_dir().path_join(APP_DIR_NAME).path_join(SESSIONS_SUBDIR)


func refresh_status() -> void:
	_build_ui()
	_sync_security_controls()

	var sessions_dir: String = resolve_sessions_dir()
	_last_dir_signature = _compute_sessions_signature(sessions_dir)
	_last_full_scan_ms = Time.get_ticks_msec()

	var manifest: Dictionary = _find_latest_live_manifest()
	if manifest.is_empty():
		_cached_manifest_pid = 0
		_status_label.text = "Idle"
		_meta_label.text = "No active debug session for this project."
		_current_viewer_url = ""
		_current_session_token = ""
		_open_viewer_button.disabled = true
		return

	var pid: int = int(manifest.get("pid", 0))
	_cached_manifest_pid = pid
	var port: int = int(manifest.get("port", 0))
	var status_value: String = str(manifest.get("status", "listening"))
	var client_raw: Variant = manifest.get("connected_client_name", null)
	var client_name: String = (client_raw as String).strip_edges() if client_raw is String else ""

	if status_value == "viewer_active":
		_status_label.text = "Viewer Active"
	elif status_value == "connected":
		if client_name.is_empty():
			_status_label.text = "Connected: MCP client"
		else:
			_status_label.text = "Connected: %s" % client_name
	else:
		_status_label.text = "Listening on :%d" % port

	if not client_name.is_empty():
		_meta_label.text = "PID %d | Port %d | Client: %s" % [pid, port, client_name]
	else:
		_meta_label.text = "PID %d | Port %d" % [pid, port]

	var viewer_url_raw: Variant = manifest.get("viewer_url", null)
	var token_raw: Variant = manifest.get("token", "")
	_current_session_token = (token_raw as String).strip_edges() if token_raw is String else ""
	if _is_safe_viewer_url(viewer_url_raw):
		_current_viewer_url = viewer_url_raw as String
		_open_viewer_button.disabled = false
	else:
		_current_viewer_url = ""
		_open_viewer_button.disabled = true


func _build_ui() -> void:
	if _ui_built:
		return
	_ui_built = true

	name = "LiveMCPDock"

	var header: HBoxContainer = HBoxContainer.new()
	header.name = "HeaderRow"
	header.add_theme_constant_override("separation", 12)
	add_child(header)

	var title_label: Label = Label.new()
	title_label.name = "TitleLabel"
	title_label.text = "Godot LiveMCP"
	header.add_child(title_label)

	_status_label = Label.new()
	_status_label.name = "StatusLabel"
	_status_label.text = "Idle"
	_status_label.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	header.add_child(_status_label)

	_copy_config_button = Button.new()
	_copy_config_button.name = "CopyMcpConfigButton"
	_copy_config_button.text = "Copy MCP Config"
	_copy_config_button.pressed.connect(_on_copy_mcp_config_pressed)
	header.add_child(_copy_config_button)

	_open_viewer_button = Button.new()
	_open_viewer_button.name = "OpenWebViewerButton"
	_open_viewer_button.text = "Open Web Viewer"
	_open_viewer_button.disabled = true
	_open_viewer_button.pressed.connect(_on_open_viewer_pressed)
	header.add_child(_open_viewer_button)

	_meta_label = Label.new()
	_meta_label.name = "MetaLabel"
	_meta_label.text = "No active debug session for this project."
	add_child(_meta_label)

	var separator: HSeparator = HSeparator.new()
	add_child(separator)

	var security_row: HBoxContainer = HBoxContainer.new()
	security_row.name = "SecurityRow"
	security_row.add_theme_constant_override("separation", 16)
	add_child(security_row)

	_allow_call_method_check = CheckBox.new()
	_allow_call_method_check.name = "AllowCallMethodCheckBox"
	_allow_call_method_check.text = "Allow call_method"
	_allow_call_method_check.toggled.connect(
		func(pressed: bool) -> void:
			_on_security_toggled(pressed, SETTING_ALLOW_CALL_METHOD)
	)
	security_row.add_child(_allow_call_method_check)

	_allow_warp_mouse_check = CheckBox.new()
	_allow_warp_mouse_check.name = "AllowWarpMouseCheckBox"
	_allow_warp_mouse_check.text = "Allow warp_mouse"
	_allow_warp_mouse_check.toggled.connect(
		func(pressed: bool) -> void:
			_on_security_toggled(pressed, SETTING_ALLOW_WARP_MOUSE)
	)
	security_row.add_child(_allow_warp_mouse_check)

	_hint_label = Label.new()
	_hint_label.name = "SecurityHintLabel"
	_hint_label.text = "Applies on next game launch"
	_hint_label.size_flags_horizontal = Control.SIZE_EXPAND_FILL
	security_row.add_child(_hint_label)


func _sync_security_controls() -> void:
	if _allow_call_method_check == null or _allow_warp_mouse_check == null:
		return
	_syncing_controls = true
	_allow_call_method_check.button_pressed = bool(
		ProjectSettings.get_setting(SETTING_ALLOW_CALL_METHOD, false)
	)
	_allow_warp_mouse_check.button_pressed = bool(
		ProjectSettings.get_setting(SETTING_ALLOW_WARP_MOUSE, false)
	)
	_syncing_controls = false


func _on_security_toggled(pressed: bool, setting_key: String) -> void:
	if _syncing_controls:
		return
	ProjectSettings.set_setting(setting_key, pressed)
	var save_err: Error = ProjectSettings.save()
	if save_err != OK:
		push_warning(
			"GodotLiveMCP: Failed to save ProjectSettings for %s: %s"
			% [setting_key, error_string(save_err)]
		)


func _on_copy_mcp_config_pressed() -> void:
	DisplayServer.clipboard_set(build_mcp_config_json())
	if _meta_label != null:
		_meta_label.text = "Copied MCP config JSON to clipboard."


func _on_open_viewer_pressed() -> void:
	if not _is_safe_viewer_url(_current_viewer_url):
		return
	var target_url: String = _current_viewer_url
	if not target_url.contains("?") and not _current_session_token.is_empty():
		var ctx: HashingContext = HashingContext.new()
		if ctx.start(HashingContext.HASH_SHA256) == OK:
			ctx.update(("godot-livemcp-dock:" + _current_session_token).to_utf8_buffer())
			var digest: String = ctx.finish().hex_encode()
			if not target_url.ends_with("/"):
				target_url += "/"
			target_url += "?dock_auth=" + digest
	OS.shell_open(target_url)


func _compute_sessions_signature(sessions_dir: String) -> String:
	var dir: DirAccess = DirAccess.open(sessions_dir)
	if dir == null:
		return ""
	var parts: PackedStringArray = PackedStringArray()
	dir.list_dir_begin()
	var entry: String = dir.get_next()
	while not entry.is_empty():
		if not dir.current_is_dir() and entry.ends_with(".json"):
			var full_path: String = sessions_dir.path_join(entry)
			var mtime: int = FileAccess.get_modified_time(full_path)
			parts.append("%s:%d" % [entry, mtime])
		entry = dir.get_next()
	dir.list_dir_end()
	parts.sort()
	return "|".join(parts)


func _find_latest_live_manifest() -> Dictionary:
	var sessions_dir: String = resolve_sessions_dir()
	var dir: DirAccess = DirAccess.open(sessions_dir)
	if dir == null:
		return {}

	var target_project: String = _normalize_project_path(ProjectSettings.globalize_path("res://"))
	var best: Dictionary = {}
	var best_updated_ms: int = -1
	var best_started_ms: int = -1
	var best_pid: int = -1

	dir.list_dir_begin()
	var entry: String = dir.get_next()
	while not entry.is_empty():
		if not dir.current_is_dir() and entry.ends_with(".json"):
			var candidate: Dictionary = _read_valid_manifest(
				sessions_dir.path_join(entry),
				target_project
			)
			if not candidate.is_empty():
				var updated_ms: int = int(candidate.get("updated_at_ms", 0))
				var started_ms: int = int(candidate.get("started_at_ms", 0))
				var pid: int = int(candidate.get("pid", 0))
				var is_newer: bool = (
					best.is_empty()
					or updated_ms > best_updated_ms
					or (updated_ms == best_updated_ms and started_ms > best_started_ms)
					or (
						updated_ms == best_updated_ms
						and started_ms == best_started_ms
						and pid > best_pid
					)
				)
				if is_newer:
					best = candidate
					best_updated_ms = updated_ms
					best_started_ms = started_ms
					best_pid = pid
		entry = dir.get_next()
	dir.list_dir_end()
	return best


func _read_valid_manifest(file_path: String, target_project: String) -> Dictionary:
	var file: FileAccess = FileAccess.open(file_path, FileAccess.READ)
	if file == null:
		return {}
	var text: String = file.get_as_text()
	file.close()
	if text.strip_edges().is_empty():
		return {}

	var parser: JSON = JSON.new()
	if parser.parse(text) != OK:
		return {}
	var parsed: Variant = parser.data
	if not (parsed is Dictionary):
		return {}

	var data: Dictionary = parsed as Dictionary
	var schema_val: Variant = data.get("schema_version", null)
	if not _is_strict_json_int(schema_val) or int(schema_val) != SCHEMA_VERSION:
		return {}

	var pid_val: Variant = data.get("pid", null)
	if not _is_strict_json_int(pid_val):
		return {}
	var pid: int = int(pid_val)
	if pid <= 0 or not OS.is_process_running(pid):
		return {}

	var port_val: Variant = data.get("port", null)
	if not _is_strict_json_int(port_val):
		return {}
	var port: int = int(port_val)
	if port < 1 or port > 65535:
		return {}

	var project_raw: Variant = data.get("project_path", null)
	if not (project_raw is String):
		return {}
	if _normalize_project_path(project_raw as String) != target_project:
		return {}

	var updated_val: Variant = data.get("updated_at_ms", null)
	if not _is_strict_json_int(updated_val):
		return {}

	var status_raw: Variant = data.get("status", null)
	if not (status_raw is String):
		return {}

	return data


func _is_strict_json_int(value: Variant) -> bool:
	var kind: int = typeof(value)
	if kind == TYPE_INT:
		return true
	if kind == TYPE_FLOAT:
		var f: float = value as float
		return is_finite(f) and floor(f) == f
	return false


func _normalize_project_path(raw: String) -> String:
	var normalized: String = raw.strip_edges().replace("\\", "/")
	while normalized.length() > 1 and normalized.ends_with("/") and not (normalized.length() == 3 and normalized[1] == ":"):
		normalized = normalized.substr(0, normalized.length() - 1)
	if OS.get_name() == "Windows":
		return normalized.to_lower()
	return normalized


func _is_safe_viewer_url(raw_url: Variant) -> bool:
	if not (raw_url is String):
		return false
	var url: String = (raw_url as String)
	for i: int in range(url.length()):
		var code: int = url.unicode_at(i)
		if code <= 32 or code == 127:
			return false
	var matched_prefix: String = ""
	for prefix: String in LOCAL_VIEWER_PREFIXES:
		if url.begins_with(prefix):
			matched_prefix = prefix
			break
	if matched_prefix.is_empty():
		return false

	var remainder: String = url.substr(matched_prefix.length())
	var port_end: int = remainder.length()
	for sep: String in ["/", "?", "#"]:
		var idx: int = remainder.find(sep)
		if idx != -1 and idx < port_end:
			port_end = idx
	var port_text: String = remainder.substr(0, port_end)
	if port_text.is_empty():
		return false
	for i: int in range(port_text.length()):
		var ch: int = port_text.unicode_at(i)
		if ch < 48 or ch > 57:
			return false
	var port_num: int = port_text.to_int()
	if port_num < 1 or port_num > 65535:
		return false
	return true
