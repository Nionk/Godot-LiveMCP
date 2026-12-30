extends Node

const SessionDiscovery := preload("res://addons/godot_livemcp/runtime/session_discovery.gd")
const WsServer := preload("res://addons/godot_livemcp/runtime/ws_server.gd")

const DEFAULT_PORT: int = 18765

var _discovery: SessionDiscovery = null
var _ws_server: WsServer = null
var _telemetry_providers: Dictionary = {}
var _virtual_mouse_position: Vector2 = Vector2.ZERO
var _active: bool = false
var _connected_client_name: Variant = null
var _viewer_url: Variant = null
var _viewer_active: bool = false
var _manifest_status: String = "listening"
var _manifest_dirty: bool = false
var _cleaned_up: bool = false


func _ready() -> void:
	process_mode = Node.PROCESS_MODE_ALWAYS

	var preferred_port: int = _resolve_preferred_port()
	var token: String = SessionDiscovery.get_or_generate_token()

	_ws_server = WsServer.new()
	_ws_server.client_authenticated.connect(_on_client_authenticated)
	_ws_server.client_disconnected.connect(_on_client_disconnected)
	_ws_server.register_handler("ping", _handle_ping)

	var bound_port: int = _ws_server.start(preferred_port, token, _build_auth_metadata)
	if bound_port <= 0:
		_ws_server = null
		return

	_discovery = SessionDiscovery.new()
	var write_err: Error = _discovery.write_initial(bound_port, token)
	if write_err != OK:
		_ws_server.stop()
		_ws_server = null
		_discovery.remove_manifest()
		_discovery = null
		return

	_active = true


func _process(_delta: float) -> void:
	if _ws_server != null:
		_ws_server.poll()
	_flush_manifest_if_dirty()


func _notification(what: int) -> void:
	if what == NOTIFICATION_WM_CLOSE_REQUEST:
		_cleanup()


func _exit_tree() -> void:
	_cleanup()


func is_active() -> bool:
	return _active


func get_ws_server() -> WsServer:
	return _ws_server


func get_session_discovery() -> SessionDiscovery:
	return _discovery


func register_telemetry(key: String, provider: Callable) -> void:
	if key.is_empty() or not provider.is_valid():
		return
	_telemetry_providers[key] = provider


func unregister_telemetry(key: String) -> void:
	_telemetry_providers.erase(key)


func get_telemetry_providers() -> Dictionary:
	return _telemetry_providers.duplicate()


func set_virtual_mouse_position(pos: Vector2) -> void:
	_virtual_mouse_position = pos


func get_virtual_mouse_position() -> Vector2:
	return _virtual_mouse_position


func set_viewer_active(active: bool) -> void:
	_viewer_active = active
	if _discovery == null or _ws_server == null or not _ws_server.has_active_client():
		return
	_manifest_status = "viewer_active" if _viewer_active else "connected"
	_manifest_dirty = true


func _resolve_preferred_port() -> int:
	var configured: int = int(ProjectSettings.get_setting("godot_livemcp/network/port", DEFAULT_PORT))
	var env_port: String = OS.get_environment("GODOT_LIVEMCP_PORT").strip_edges()
	if not env_port.is_empty() and env_port.is_valid_int():
		configured = env_port.to_int()
	if configured < 0 or configured > 65535:
		return 0
	return configured


func _build_auth_metadata() -> Dictionary:
	return {
		"authenticated": true,
		"godot_version": SessionDiscovery.get_godot_version_string(),
		"renderer": SessionDiscovery.get_renderer_name(),
		"headless": DisplayServer.get_name() == "headless",
		"project_name": str(ProjectSettings.get_setting("application/config/name", "")),
		"capabilities": {
			"protocol_version": WsServer.PROTOCOL_VERSION,
			"engine_logger": ClassDB.class_exists("Logger") and OS.has_method("add_logger"),
			"async_readback": RenderingServer.get_rendering_device() != null,
			"allow_call_method": bool(ProjectSettings.get_setting("godot_livemcp/security/allow_call_method", false)),
			"allow_warp_mouse": bool(ProjectSettings.get_setting("godot_livemcp/security/allow_warp_mouse", false)),
		},
	}


func _handle_ping(req_id: Variant, _params: Dictionary) -> void:
	if _ws_server == null:
		return
	_ws_server.send_result(req_id, {
		"pong": true,
		"physics_tick": Engine.get_physics_frames(),
		"timestamp_ms": SessionDiscovery.now_ms(),
	})


func _on_client_authenticated(client_name: String, viewer_url: Variant) -> void:
	_connected_client_name = client_name
	_viewer_url = viewer_url
	_viewer_active = false
	_manifest_status = "connected"
	_manifest_dirty = true


func _on_client_disconnected() -> void:
	_connected_client_name = null
	_viewer_url = null
	_viewer_active = false
	_manifest_status = "listening"
	_manifest_dirty = true


func _flush_manifest_if_dirty() -> void:
	if not _manifest_dirty or _discovery == null:
		return
	var err: Error = _discovery.update_status(_manifest_status, _connected_client_name, _viewer_url)
	if err == OK:
		_manifest_dirty = false


func _cleanup() -> void:
	if _cleaned_up:
		return
	_cleaned_up = true
	_active = false
	if _ws_server != null:
		_ws_server.stop()
		_ws_server = null
	if _discovery != null:
		_discovery.remove_manifest()
		_discovery = null
