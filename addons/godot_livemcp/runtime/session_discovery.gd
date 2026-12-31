extends RefCounted

const SCHEMA_VERSION: int = 1
const APP_DIR_NAME: String = "godot-livemcp"
const SESSIONS_SUBDIR: String = "sessions"

var _manifest_path: String = ""
var _tmp_path: String = ""
var _manifest_data: Dictionary = {}
var _written: bool = false


static func get_sessions_dir() -> String:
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


static func now_ms() -> int:
	return int(Time.get_unix_time_from_system() * 1000.0)


static func get_or_generate_token() -> String:
	var env_token: String = OS.get_environment("GODOT_LIVEMCP_TOKEN").strip_edges()
	if not env_token.is_empty():
		return env_token
	var crypto: Crypto = Crypto.new()
	return crypto.generate_random_bytes(32).hex_encode()


static func get_godot_version_string() -> String:
	var info: Dictionary = Engine.get_version_info()
	return "%d.%d.%d.%s" % [
		int(info.get("major", 0)),
		int(info.get("minor", 0)),
		int(info.get("patch", 0)),
		str(info.get("status", "stable")),
	]


static func get_renderer_name() -> String:
	var method: String = str(ProjectSettings.get_setting("rendering/renderer/rendering_method", ""))
	if DisplayServer.get_name() != "headless":
		var current: String = RenderingServer.get_current_rendering_method()
		if not current.is_empty():
			method = current
	if method.is_empty():
		method = "unknown"
	return method


static func get_normalized_project_path() -> String:
	var raw: String = ProjectSettings.globalize_path("res://").replace("\\", "/")
	while raw.length() > 1 and raw.ends_with("/") and not (raw.length() == 3 and raw[1] == ":"):
		raw = raw.substr(0, raw.length() - 1)
	return raw


func write_initial(port: int, token: String) -> Error:
	var pid: int = OS.get_process_id()
	var sessions_dir: String = get_sessions_dir()
	_manifest_path = sessions_dir.path_join("%d.json" % pid)
	_tmp_path = sessions_dir.path_join("%d.json.tmp" % pid)

	var timestamp_ms: int = now_ms()
	_manifest_data = {
		"schema_version": SCHEMA_VERSION,
		"pid": pid,
		"port": port,
		"token": token,
		"project_name": str(ProjectSettings.get_setting("application/config/name", "")),
		"project_path": get_normalized_project_path(),
		"godot_version": get_godot_version_string(),
		"renderer": get_renderer_name(),
		"headless": DisplayServer.get_name() == "headless",
		"status": "listening",
		"connected_client_name": null,
		"viewer_url": null,
		"started_at_ms": timestamp_ms,
		"updated_at_ms": timestamp_ms,
	}
	return _write_atomic()


func update_status(
	status: String,
	connected_client_name: Variant = null,
	viewer_url: Variant = null
) -> Error:
	if _manifest_data.is_empty():
		return ERR_UNCONFIGURED
	_manifest_data["status"] = status
	_manifest_data["connected_client_name"] = connected_client_name
	_manifest_data["viewer_url"] = viewer_url
	_manifest_data["updated_at_ms"] = now_ms()
	return _write_atomic()


func remove_manifest() -> void:
	if not _tmp_path.is_empty() and FileAccess.file_exists(_tmp_path):
		DirAccess.remove_absolute(_tmp_path)
	if not _manifest_path.is_empty() and FileAccess.file_exists(_manifest_path):
		DirAccess.remove_absolute(_manifest_path)
	_written = false


func get_manifest_path() -> String:
	return _manifest_path


func is_written() -> bool:
	return _written


func _write_atomic() -> Error:
	if _manifest_path.is_empty() or _tmp_path.is_empty():
		return ERR_UNCONFIGURED

	var dir_path: String = _manifest_path.get_base_dir()
	var mkdir_err: Error = DirAccess.make_dir_recursive_absolute(dir_path)
	if mkdir_err != OK and mkdir_err != ERR_ALREADY_EXISTS:
		return mkdir_err

	var file: FileAccess = FileAccess.open(_tmp_path, FileAccess.WRITE)
	if file == null:
		return FileAccess.get_open_error()

	var json_text: String = JSON.stringify(_manifest_data, "  ")
	file.store_string(json_text)
	file.flush()
	file.close()

	if OS.get_name() != "Windows":
		FileAccess.set_unix_permissions(_tmp_path, FileAccess.UNIX_READ_OWNER | FileAccess.UNIX_WRITE_OWNER)

	var rename_err: Error = ERR_CANT_CREATE
	for attempt: int in range(3):
		rename_err = DirAccess.rename_absolute(_tmp_path, _manifest_path)
		if rename_err == OK:
			_written = true
			return OK
		if attempt < 2:
			OS.delay_msec(5)

	# Windows fallback if target file was momentarily held open by a concurrent reader.
	var direct_file: FileAccess = FileAccess.open(_manifest_path, FileAccess.WRITE)
	if direct_file != null:
		direct_file.store_string(json_text)
		direct_file.flush()
		direct_file.close()
		if OS.get_name() != "Windows":
			FileAccess.set_unix_permissions(_manifest_path, FileAccess.UNIX_READ_OWNER | FileAccess.UNIX_WRITE_OWNER)
		if FileAccess.file_exists(_tmp_path):
			DirAccess.remove_absolute(_tmp_path)
		_written = true
		return OK
	return rename_err
