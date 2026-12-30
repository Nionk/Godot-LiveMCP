extends Node

const SessionDiscovery := preload("res://addons/godot_livemcp/runtime/session_discovery.gd")
const WsServer := preload("res://addons/godot_livemcp/runtime/ws_server.gd")
const ViewRig := preload("res://addons/godot_livemcp/runtime/view_rig.gd")
const InputDriver := preload("res://addons/godot_livemcp/runtime/input_driver.gd")
const TimeController := preload("res://addons/godot_livemcp/runtime/time_controller.gd")
const Telemetry := preload("res://addons/godot_livemcp/runtime/telemetry.gd")
const LogCapture := preload("res://addons/godot_livemcp/runtime/log_capture.gd")

const DEFAULT_PORT: int = 18765

var _discovery: SessionDiscovery = null
var _ws_server: WsServer = null
var _view_rig: ViewRig = null
var _input_driver: InputDriver = null
var _time_controller: TimeController = null
var _telemetry: Telemetry = null
var _log_capture: LogCapture = null
var _telemetry_providers: Dictionary = {}
var _virtual_mouse_position: Vector2 = Vector2.ZERO
var _active: bool = false
var _connected_client_name: Variant = null
var _viewer_url: Variant = null
var _viewer_active: bool = false
var _manifest_status: String = "listening"
var _manifest_dirty: bool = false
var _cleaned_up: bool = false
var _client_generation: int = 0
var _pending_scene_reload: Dictionary = {}
var _pending_multi_capture: Dictionary = {}


func _ready() -> void:
	process_mode = Node.PROCESS_MODE_ALWAYS
	process_physics_priority = 1000

	var preferred_port: int = _resolve_preferred_port()
	var token: String = SessionDiscovery.get_or_generate_token()

	_ws_server = WsServer.new()
	_ws_server.client_authenticated.connect(_on_client_authenticated)
	_ws_server.client_disconnected.connect(_on_client_disconnected)
	_ws_server.register_handler("ping", _handle_ping)
	_ws_server.register_handler("stream.set_enabled", _handle_stream_set_enabled)
	_ws_server.register_handler("view.capture_once", _handle_view_capture_once)
	_ws_server.register_handler("view.capture_multi", _handle_view_capture_multi)
	_ws_server.register_handler("view.set_config", _handle_view_set_config)
	_ws_server.register_handler("view.set_peek", _handle_view_set_peek)
	_ws_server.register_handler("view.clear_peek", _handle_view_clear_peek)
	_ws_server.register_handler("scene.reload", _handle_scene_reload)
	_ws_server.register_handler("input.list_actions", _handle_input_list_actions)
	_ws_server.register_handler("input.send", _handle_input_send)
	_ws_server.register_handler("input.run_sequence", _handle_input_run_sequence)
	_ws_server.register_handler("input.cancel_all", _handle_input_cancel_all)
	_ws_server.register_handler("time.control", _handle_time_control)
	_ws_server.register_handler("telemetry.scene_tree", _handle_telemetry_scene_tree)
	_ws_server.register_handler("telemetry.inspect_node", _handle_telemetry_inspect_node)
	_ws_server.register_handler("telemetry.snapshot", _handle_telemetry_snapshot)
	_ws_server.register_handler("telemetry.physics_query", _handle_telemetry_physics_query)
	_ws_server.register_handler("debug.call_method", _handle_debug_call_method)
	_ws_server.register_handler("logs.get", _handle_logs_get)

	_view_rig = ViewRig.new(self, _ws_server)
	_input_driver = InputDriver.new(self, _capture_for_subsystem)
	_time_controller = TimeController.new(self, _capture_for_subsystem)
	_telemetry = Telemetry.new(self)
	for key: Variant in _telemetry_providers.keys():
		_telemetry.register_provider(str(key), _telemetry_providers[key] as Callable)
	_input_driver.set_telemetry_provider(_telemetry.collect_snapshot_now)
	_view_rig.set_active_actions_provider(_input_driver.get_active_actions)

	var bound_port: int = _ws_server.start(preferred_port, token, _build_auth_metadata)
	if bound_port <= 0:
		_input_driver.cancel_all(true)
		_input_driver = null
		_time_controller = null
		_telemetry.shutdown()
		_telemetry = null
		_view_rig.shutdown()
		_view_rig = null
		_ws_server = null
		return

	_discovery = SessionDiscovery.new()
	var write_err: Error = _discovery.write_initial(bound_port, token)
	if write_err != OK:
		_input_driver.cancel_all(true)
		_input_driver = null
		_time_controller = null
		_telemetry.shutdown()
		_telemetry = null
		_view_rig.shutdown()
		_view_rig = null
		_ws_server.stop()
		_ws_server = null
		_discovery.remove_manifest()
		_discovery = null
		return

	_log_capture = LogCapture.new()
	_log_capture.start()
	_active = true


func _process(_delta: float) -> void:
	if _ws_server != null:
		_ws_server.poll()
	if _view_rig != null:
		_view_rig.poll()
	if _log_capture != null and _ws_server != null and _ws_server.has_active_client() and _ws_server.can_send_frame():
		_flush_pending_logs()
	_poll_pending_scene_reload()
	_flush_manifest_if_dirty()


func _physics_process(_delta: float) -> void:
	if _input_driver != null:
		_input_driver.on_physics_tick()
	if _time_controller != null:
		_time_controller.on_physics_tick()
	if _telemetry != null:
		_telemetry.on_physics_tick()


func _notification(what: int) -> void:
	if what == NOTIFICATION_WM_CLOSE_REQUEST:
		_cleanup()


func _exit_tree() -> void:
	_cleanup()


func is_active() -> bool:
	return _active


func get_ws_server() -> WsServer:
	return _ws_server


func get_view_rig() -> ViewRig:
	return _view_rig


func get_session_discovery() -> SessionDiscovery:
	return _discovery


func register_telemetry(key: String, provider: Callable) -> void:
	if key.is_empty() or not provider.is_valid():
		return
	_telemetry_providers[key] = provider
	if _telemetry != null:
		_telemetry.register_provider(key, provider)


func unregister_telemetry(key: String) -> void:
	_telemetry_providers.erase(key)
	if _telemetry != null:
		_telemetry.unregister_provider(key)


func get_telemetry_providers() -> Dictionary:
	if _telemetry != null:
		return _telemetry.get_providers()
	return _telemetry_providers.duplicate()


func set_virtual_mouse_position(pos: Vector2) -> void:
	_virtual_mouse_position = pos


func get_virtual_mouse_position() -> Vector2:
	if _input_driver != null:
		return _input_driver.get_virtual_mouse_position()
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
			"engine_logger": _log_capture.is_engine_logger_active() if _log_capture != null else LogCapture.is_supported(),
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


func _handle_stream_set_enabled(req_id: Variant, params: Dictionary) -> void:
	if _ws_server == null or _view_rig == null:
		return
	var enabled: bool = false
	var raw_enabled: Variant = params.get("enabled", false)
	if raw_enabled is bool:
		enabled = raw_enabled as bool

	var fps: int = int(ProjectSettings.get_setting("godot_livemcp/capture/default_fps", ViewRig.DEFAULT_FPS))
	var raw_fps: Variant = params.get("fps", null)
	if raw_fps is int or raw_fps is float:
		fps = int(raw_fps)

	var quality: float = float(ProjectSettings.get_setting("godot_livemcp/capture/default_jpeg_quality", ViewRig.DEFAULT_JPEG_QUALITY))
	var raw_quality: Variant = params.get("jpeg_quality", null)
	if raw_quality is float or raw_quality is int:
		quality = float(raw_quality)

	_view_rig.set_stream_enabled(enabled, fps, quality)
	var actual_enabled: bool = _view_rig.is_stream_enabled()
	set_viewer_active(actual_enabled)
	_ws_server.send_result(req_id, {
		"stream_enabled": actual_enabled,
		"fps": _view_rig.get_stream_fps(),
	})


func _handle_view_capture_once(req_id: Variant, params: Dictionary) -> void:
	if _ws_server == null or _view_rig == null:
		return
	var view_override: Dictionary = {}
	var raw_override: Variant = params.get("view_override", null)
	if raw_override is Dictionary:
		view_override = raw_override as Dictionary

	var quality: float = float(ProjectSettings.get_setting("godot_livemcp/capture/default_jpeg_quality", ViewRig.DEFAULT_JPEG_QUALITY))
	var raw_quality: Variant = params.get("jpeg_quality", null)
	if raw_quality is float or raw_quality is int:
		quality = float(raw_quality)

	var req_generation: int = _client_generation
	_view_rig.capture_agent_frame(
		func(ok: bool, payload: Dictionary) -> void:
			if _ws_server == null or req_generation != _client_generation or not _ws_server.has_active_client():
				return
			if ok:
				_ws_server.send_result(req_id, payload)
			else:
				var code: int = int(payload.get("code", ViewRig.ERR_CAPTURE_FAILED))
				var message: String = str(payload.get("message", "CAPTURE_FAILED"))
				var data: Variant = payload.get("data", null)
				_ws_server.send_error(req_id, code, message, data),
		view_override,
		quality
	)


func _handle_view_capture_multi(req_id: Variant, params: Dictionary) -> void:
	if _ws_server == null or _view_rig == null:
		return
	if ViewRig.is_headless():
		_ws_server.send_error(
			req_id,
			ViewRig.ERR_HEADLESS_RENDERING,
			"HEADLESS_RENDERING_UNAVAILABLE: Viewport capture is unavailable in headless mode",
			{"code": "HEADLESS_RENDERING_UNAVAILABLE"}
		)
		return
	if not _pending_multi_capture.is_empty():
		_ws_server.send_error(
			req_id,
			ViewRig.ERR_CAPTURE_FAILED,
			"CAPTURE_FAILED: A multi-view capture is already in progress",
			{"code": "CAPTURE_FAILED"}
		)
		return

	var raw_views: Variant = params.get("views", null)
	if not (raw_views is Array):
		_ws_server.send_error(
			req_id,
			ViewRig.ERR_INVALID_VIEW_CONFIG,
			"INVALID_VIEW_CONFIG: 'views' must be a non-empty array of 1..4 view objects",
			{"code": "INVALID_VIEW_CONFIG"}
		)
		return
	var view_arr: Array = raw_views as Array
	if view_arr.is_empty() or view_arr.size() > 4:
		_ws_server.send_error(
			req_id,
			ViewRig.ERR_INVALID_VIEW_CONFIG,
			"INVALID_VIEW_CONFIG: 'views' must contain between 1 and 4 view entries",
			{"code": "INVALID_VIEW_CONFIG"}
		)
		return

	var specs: Array[Dictionary] = []
	for idx: int in range(view_arr.size()):
		var item: Variant = view_arr[idx]
		if not (item is Dictionary):
			_ws_server.send_error(
				req_id,
				ViewRig.ERR_INVALID_VIEW_CONFIG,
				"INVALID_VIEW_CONFIG: views[%d] must be an object" % idx,
				{"code": "INVALID_VIEW_CONFIG"}
			)
			return
		var view_dict: Dictionary = (item as Dictionary).duplicate(true)
		var label: String = str(view_dict.get("label", "")).strip_edges()
		view_dict.erase("label")
		if label.is_empty():
			var preset_val: Variant = view_dict.get("preset", null)
			if preset_val is String and not (preset_val as String).is_empty():
				label = preset_val as String
			else:
				label = str(view_dict.get("view_source", "view_%d" % (idx + 1)))
		specs.append({"label": label, "override": view_dict})

	var quality: float = float(ProjectSettings.get_setting("godot_livemcp/capture/default_jpeg_quality", ViewRig.DEFAULT_JPEG_QUALITY))
	var raw_quality: Variant = params.get("jpeg_quality", null)
	if raw_quality is float or raw_quality is int:
		quality = clampf(float(raw_quality), ViewRig.MIN_JPEG_QUALITY, ViewRig.MAX_JPEG_QUALITY)

	var freeze_tick: bool = true
	var raw_freeze: Variant = params.get("freeze_tick", true)
	if raw_freeze is bool:
		freeze_tick = raw_freeze as bool

	var tree: SceneTree = get_tree()
	var was_paused: bool = tree != null and tree.paused
	var applied_freeze: bool = false
	if freeze_tick and tree != null and not was_paused:
		tree.paused = true
		applied_freeze = true
	var frozen_tick_num: int = Engine.get_physics_frames()

	_pending_multi_capture = {
		"req_id": req_id,
		"generation": _client_generation,
		"specs": specs,
		"index": 0,
		"frames": [],
		"quality": quality,
		"freeze_tick": freeze_tick,
		"frozen_physics_tick": frozen_tick_num,
		"was_paused": was_paused,
		"applied_freeze": applied_freeze,
	}
	_capture_next_multi_view()


func _capture_next_multi_view() -> void:
	if _pending_multi_capture.is_empty():
		return
	var state: Dictionary = _pending_multi_capture
	var specs: Array[Dictionary] = state["specs"] as Array[Dictionary]
	var idx: int = int(state["index"])
	var req_gen: int = int(state["generation"])
	if idx >= specs.size():
		_finish_multi_capture(true, {})
		return

	var spec: Dictionary = specs[idx]
	var label: String = str(spec["label"])
	var override_dict: Dictionary = spec["override"] as Dictionary
	var quality: float = float(state["quality"])

	_view_rig.capture_agent_frame(
		func(ok: bool, payload: Dictionary) -> void:
			if _pending_multi_capture.is_empty() or int(_pending_multi_capture.get("generation", -1)) != req_gen:
				return
			if not ok:
				_finish_multi_capture(false, payload)
				return
			var frame_copy: Dictionary = payload.duplicate(true)
			frame_copy["label"] = label
			if bool(_pending_multi_capture.get("freeze_tick", false)):
				frame_copy["physics_tick"] = int(_pending_multi_capture.get("frozen_physics_tick", frame_copy.get("physics_tick", 0)))
			var frames_arr: Array = _pending_multi_capture["frames"] as Array
			frames_arr.append(frame_copy)
			_pending_multi_capture["index"] = idx + 1
			_capture_next_multi_view(),
		override_dict,
		quality
	)


func _finish_multi_capture(ok: bool, error_payload: Dictionary) -> void:
	if _pending_multi_capture.is_empty():
		return
	var state: Dictionary = _pending_multi_capture
	_pending_multi_capture = {}

	if bool(state.get("applied_freeze", false)):
		var tree: SceneTree = get_tree()
		if tree != null:
			tree.paused = bool(state.get("was_paused", false))

	var req_gen: int = int(state.get("generation", -1))
	if _ws_server == null or req_gen != _client_generation or not _ws_server.has_active_client():
		return

	var req_id: Variant = state["req_id"]
	if ok:
		var frames: Array = state["frames"] as Array
		_ws_server.send_result(req_id, {
			"frames": frames,
			"view_count": frames.size(),
			"frozen_tick": bool(state.get("freeze_tick", true)),
			"frozen_physics_tick": int(state.get("frozen_physics_tick", 0)),
		})
	else:
		var code: int = int(error_payload.get("code", ViewRig.ERR_CAPTURE_FAILED))
		var message: String = str(error_payload.get("message", "CAPTURE_FAILED"))
		var data: Variant = error_payload.get("data", null)
		_ws_server.send_error(req_id, code, message, data)


func _cancel_pending_multi_capture() -> void:
	if _pending_multi_capture.is_empty():
		return
	var state: Dictionary = _pending_multi_capture
	_pending_multi_capture = {}
	if bool(state.get("applied_freeze", false)):
		var tree: SceneTree = get_tree()
		if tree != null:
			tree.paused = bool(state.get("was_paused", false))


func _handle_scene_reload(req_id: Variant, params: Dictionary) -> void:
	if _ws_server == null:
		return
	var tree: SceneTree = get_tree()
	if tree == null:
		_ws_server.send_error(req_id, WsServer.ERR_INVALID_PARAMS, "INVALID_PARAMS: SceneTree is unavailable", {"code": "INVALID_PARAMS"})
		return
	if not _pending_scene_reload.is_empty():
		_ws_server.send_error(req_id, TimeController.ERR_TIME_BUSY, "SCENE_BUSY: A scene reload is already in progress", {"code": "SCENE_BUSY"})
		return

	var scene_path: String = ""
	var raw_scene: Variant = params.get("scene_path", null)
	if raw_scene != null:
		if not (raw_scene is String):
			_ws_server.send_error(req_id, WsServer.ERR_INVALID_PARAMS, "INVALID_SCENE_PATH: 'scene_path' must be a string", {"code": "INVALID_SCENE_PATH"})
			return
		scene_path = (raw_scene as String).strip_edges()
		if not scene_path.is_empty():
			if not scene_path.begins_with("res://") or scene_path.contains("..") or (not scene_path.ends_with(".tscn") and not scene_path.ends_with(".scn")):
				_ws_server.send_error(
					req_id,
					WsServer.ERR_INVALID_PARAMS,
					"INVALID_SCENE_PATH: 'scene_path' must be a safe res://*.tscn or res://*.scn path",
					{"code": "INVALID_SCENE_PATH"}
				)
				return
			if not ResourceLoader.exists(scene_path):
				_ws_server.send_error(
					req_id,
					Telemetry.ERR_NODE_NOT_FOUND,
					"SCENE_NOT_FOUND: Scene '%s' does not exist" % scene_path,
					{"code": "SCENE_NOT_FOUND"}
				)
				return

	var unpause: bool = true
	var raw_unpause: Variant = params.get("unpause", true)
	if raw_unpause is bool:
		unpause = raw_unpause as bool

	var wait_frames: int = 2
	var raw_wait: Variant = params.get("wait_frames", 2)
	if raw_wait is int or raw_wait is float:
		wait_frames = clampi(int(raw_wait), 0, 30)

	var released: Array[String] = []
	if _input_driver != null:
		released = _input_driver.cancel_all(false)
	if _time_controller != null:
		_time_controller.on_client_disconnected()
	if unpause:
		tree.paused = false

	var err: Error = OK
	if scene_path.is_empty():
		err = tree.reload_current_scene()
	else:
		err = tree.change_scene_to_file(scene_path)

	if err != OK:
		_ws_server.send_error(
			req_id,
			WsServer.ERR_INVALID_PARAMS,
			"SCENE_RELOAD_FAILED: %s" % error_string(err),
			{"code": "SCENE_RELOAD_FAILED"}
		)
		return

	_pending_scene_reload = {
		"req_id": req_id,
		"generation": _client_generation,
		"wait_frames": maxi(1, wait_frames),
		"frames_seen": 0,
		"started_ms": Time.get_ticks_msec(),
		"released_inputs": released,
	}


func _poll_pending_scene_reload() -> void:
	if _pending_scene_reload.is_empty():
		return
	var req_gen: int = int(_pending_scene_reload.get("generation", -1))
	if _ws_server == null or req_gen != _client_generation or not _ws_server.has_active_client():
		_pending_scene_reload = {}
		return

	_pending_scene_reload["frames_seen"] = int(_pending_scene_reload["frames_seen"]) + 1
	var tree: SceneTree = get_tree()
	var current: Node = tree.current_scene if tree != null else null
	var waited: int = int(_pending_scene_reload["frames_seen"])
	var target: int = int(_pending_scene_reload["wait_frames"])
	var elapsed: int = Time.get_ticks_msec() - int(_pending_scene_reload["started_ms"])

	if current != null and waited >= target:
		var req_id: Variant = _pending_scene_reload["req_id"]
		var released: Array = _pending_scene_reload.get("released_inputs", []) as Array
		_pending_scene_reload = {}
		_ws_server.send_result(req_id, {
			"ok": true,
			"reloaded": true,
			"scene_path": current.scene_file_path,
			"scene_name": String(current.name),
			"paused": tree != null and tree.paused,
			"physics_tick": Engine.get_physics_frames(),
			"released_inputs": released,
		})
		return

	if elapsed >= 5000:
		var fail_id: Variant = _pending_scene_reload["req_id"]
		_pending_scene_reload = {}
		_ws_server.send_error(
			fail_id,
			WsServer.ERR_INVALID_PARAMS,
			"SCENE_RELOAD_TIMEOUT: Timed out waiting for reloaded scene to become ready",
			{"code": "SCENE_RELOAD_TIMEOUT"}
		)


func _handle_view_set_config(req_id: Variant, params: Dictionary) -> void:
	if _ws_server == null or _view_rig == null:
		return
	var res: Dictionary = _view_rig.set_agent_view_config(params)
	if bool(res.get("ok", false)):
		_ws_server.send_result(req_id, res)
		return
	var err_obj: Dictionary = res.get("error", {}) as Dictionary
	_ws_server.send_error(
		req_id,
		int(err_obj.get("code", ViewRig.ERR_INVALID_VIEW_CONFIG)),
		str(err_obj.get("message", "INVALID_VIEW_CONFIG")),
		err_obj.get("data", null)
	)


func _handle_view_set_peek(req_id: Variant, params: Dictionary) -> void:
	if _ws_server == null or _view_rig == null:
		return
	var res: Dictionary = _view_rig.set_peek_config(params)
	if bool(res.get("ok", false)):
		_ws_server.send_result(req_id, res)
		return
	var err_obj: Dictionary = res.get("error", {}) as Dictionary
	_ws_server.send_error(
		req_id,
		int(err_obj.get("code", ViewRig.ERR_INVALID_VIEW_CONFIG)),
		str(err_obj.get("message", "INVALID_VIEW_CONFIG")),
		err_obj.get("data", null)
	)


func _handle_view_clear_peek(req_id: Variant, _params: Dictionary) -> void:
	if _ws_server == null or _view_rig == null:
		return
	var res: Dictionary = _view_rig.clear_peek()
	_ws_server.send_result(req_id, res)


func _capture_for_subsystem(
	callback: Callable,
	view_override: Dictionary = {},
	jpeg_quality: float = ViewRig.DEFAULT_JPEG_QUALITY
) -> void:
	if _view_rig == null:
		if callback.is_valid():
			callback.call(false, {
				"code": ViewRig.ERR_CAPTURE_FAILED,
				"message": "CAPTURE_FAILED: View rig is unavailable",
				"data": {"code": "CAPTURE_FAILED"},
			})
		return
	_view_rig.capture_agent_frame(callback, view_override, jpeg_quality)


func _handle_input_list_actions(req_id: Variant, _params: Dictionary) -> void:
	if _ws_server == null or _input_driver == null:
		return
	_ws_server.send_result(req_id, _input_driver.list_actions())


func _handle_input_send(req_id: Variant, params: Dictionary) -> void:
	if _ws_server == null or _input_driver == null:
		return
	var req_generation: int = _client_generation
	_input_driver.send(
		params,
		func(ok: bool, payload: Dictionary) -> void:
			_send_async_rpc_reply(req_id, req_generation, ok, payload, InputDriver.ERR_INVALID_INPUT, "INVALID_INPUT")
	)


func _handle_input_run_sequence(req_id: Variant, params: Dictionary) -> void:
	if _ws_server == null or _input_driver == null:
		return
	var req_generation: int = _client_generation
	_input_driver.run_sequence(
		params,
		func(ok: bool, payload: Dictionary) -> void:
			_send_async_rpc_reply(req_id, req_generation, ok, payload, InputDriver.ERR_INVALID_INPUT, "INVALID_INPUT")
	)


func _handle_input_cancel_all(req_id: Variant, _params: Dictionary) -> void:
	if _ws_server == null or _input_driver == null:
		return
	var released: Array[String] = _input_driver.cancel_all(false)
	_ws_server.send_result(req_id, {"released": released})


func _handle_time_control(req_id: Variant, params: Dictionary) -> void:
	if _ws_server == null or _time_controller == null:
		return
	var req_generation: int = _client_generation
	_time_controller.execute(
		params,
		func(ok: bool, payload: Dictionary) -> void:
			_send_async_rpc_reply(req_id, req_generation, ok, payload, TimeController.ERR_INVALID_TIME_PARAMS, "INVALID_TIME_PARAMS")
	)


func _handle_telemetry_scene_tree(req_id: Variant, params: Dictionary) -> void:
	if _ws_server == null or _telemetry == null:
		return
	_send_telemetry_sync_reply(req_id, _telemetry.scene_tree(params))


func _handle_telemetry_inspect_node(req_id: Variant, params: Dictionary) -> void:
	if _ws_server == null or _telemetry == null:
		return
	_send_telemetry_sync_reply(req_id, _telemetry.inspect_node(params))


func _handle_telemetry_snapshot(req_id: Variant, params: Dictionary) -> void:
	if _ws_server == null or _telemetry == null:
		return
	var req_generation: int = _client_generation
	_telemetry.request_snapshot(
		params,
		func(ok: bool, payload: Dictionary) -> void:
			_send_async_rpc_reply(req_id, req_generation, ok, payload, Telemetry.ERR_INVALID_TELEMETRY_PARAMS, "INVALID_TELEMETRY_PARAMS")
	)


func _handle_telemetry_physics_query(req_id: Variant, params: Dictionary) -> void:
	if _ws_server == null or _telemetry == null:
		return
	var req_generation: int = _client_generation
	_telemetry.request_physics_query(
		params,
		func(ok: bool, payload: Dictionary) -> void:
			_send_async_rpc_reply(req_id, req_generation, ok, payload, Telemetry.ERR_INVALID_TELEMETRY_PARAMS, "INVALID_TELEMETRY_PARAMS")
	)


func _handle_debug_call_method(req_id: Variant, params: Dictionary) -> void:
	if _ws_server == null or _telemetry == null:
		return
	_send_telemetry_sync_reply(req_id, _telemetry.call_method(params))


func _handle_logs_get(req_id: Variant, params: Dictionary) -> void:
	if _ws_server == null:
		return
	if _log_capture == null:
		_ws_server.send_result(req_id, {
			"engine_logger": false,
			"last_id": 0,
			"entries": [],
		})
		return
	var outcome: Dictionary = _log_capture.get_logs(params)
	if bool(outcome.get("ok", false)):
		_ws_server.send_result(req_id, outcome["result"])
		return
	var err_obj: Dictionary = outcome.get("error", {}) as Dictionary
	_ws_server.send_error(
		req_id,
		int(err_obj.get("code", WsServer.ERR_INVALID_PARAMS)),
		str(err_obj.get("message", "INVALID_PARAMS")),
		err_obj.get("data", null)
	)


func _flush_pending_logs() -> void:
	var entries: Array[Dictionary] = _log_capture.drain_pending_notifications(16)
	for entry: Dictionary in entries:
		_ws_server.send_notification("event.log", entry)


func _send_telemetry_sync_reply(req_id: Variant, outcome: Dictionary) -> void:
	if _ws_server == null:
		return
	if bool(outcome.get("ok", false)):
		_ws_server.send_result(req_id, outcome["result"])
		return
	var err_obj: Dictionary = outcome.get("error", {}) as Dictionary
	_ws_server.send_error(
		req_id,
		int(err_obj.get("code", Telemetry.ERR_INVALID_TELEMETRY_PARAMS)),
		str(err_obj.get("message", "INVALID_TELEMETRY_PARAMS")),
		err_obj.get("data", null)
	)


func _send_async_rpc_reply(
	req_id: Variant,
	req_generation: int,
	ok: bool,
	payload: Dictionary,
	fallback_code: int,
	fallback_message: String
) -> void:
	if _ws_server == null or req_generation != _client_generation or not _ws_server.has_active_client():
		return
	if ok:
		_ws_server.send_result(req_id, payload)
	else:
		var code: int = int(payload.get("code", fallback_code))
		var message: String = str(payload.get("message", fallback_message))
		var data: Variant = payload.get("data", null)
		_ws_server.send_error(req_id, code, message, data)


func _on_client_authenticated(client_name: String, viewer_url: Variant) -> void:
	_client_generation += 1
	_connected_client_name = client_name
	_viewer_url = viewer_url
	_viewer_active = false
	_manifest_status = "connected"
	_manifest_dirty = true


func _on_client_disconnected() -> void:
	_client_generation += 1
	_pending_scene_reload = {}
	_cancel_pending_multi_capture()
	if _input_driver != null:
		_input_driver.cancel_all(true)
	if _time_controller != null:
		_time_controller.on_client_disconnected()
	if _telemetry != null:
		_telemetry.on_client_disconnected()
	if _view_rig != null:
		_view_rig.on_client_disconnected()
	set_viewer_active(false)
	_connected_client_name = null
	_viewer_url = null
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
	_pending_scene_reload = {}
	_cancel_pending_multi_capture()
	if _log_capture != null:
		_log_capture.shutdown()
		_log_capture = null
	if _input_driver != null:
		_input_driver.cancel_all(true)
		_input_driver = null
	if _time_controller != null:
		_time_controller.on_client_disconnected()
		_time_controller = null
	if _telemetry != null:
		_telemetry.shutdown()
		_telemetry = null
	if _view_rig != null:
		_view_rig.shutdown()
		_view_rig = null
	if _ws_server != null:
		_ws_server.stop()
		_ws_server = null
	if _discovery != null:
		_discovery.remove_manifest()
		_discovery = null
