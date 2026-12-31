extends Node

const SessionDiscovery := preload("res://addons/godot_livemcp/runtime/session_discovery.gd")
const WsServer := preload("res://addons/godot_livemcp/runtime/ws_server.gd")
const ViewRig := preload("res://addons/godot_livemcp/runtime/view_rig.gd")
const InputDriver := preload("res://addons/godot_livemcp/runtime/input_driver.gd")
const TimeController := preload("res://addons/godot_livemcp/runtime/time_controller.gd")
const Telemetry := preload("res://addons/godot_livemcp/runtime/telemetry.gd")
const LogCapture := preload("res://addons/godot_livemcp/runtime/log_capture.gd")

const DEFAULT_PORT: int = 18765


class _PrePhysicsGate extends Node:
	var _on_tick: Callable = Callable()

	func _init(on_tick: Callable) -> void:
		name = "LiveMCPPrePhysicsGate"
		process_mode = Node.PROCESS_MODE_ALWAYS
		process_physics_priority = -32768
		_on_tick = on_tick

	func _physics_process(_delta: float) -> void:
		if _on_tick.is_valid():
			_on_tick.call()


class _SimClockNode extends Node:
	var sim_tick: int = 0

	func _init() -> void:
		name = "LiveMCPSimClock"
		process_mode = Node.PROCESS_MODE_PAUSABLE
		process_physics_priority = -1000

	func _physics_process(_delta: float) -> void:
		sim_tick += 1


class _PrePhysicsInputNode extends Node:
	var _on_tick: Callable = Callable()

	func _init(on_tick: Callable) -> void:
		name = "LiveMCPPrePhysicsInput"
		process_mode = Node.PROCESS_MODE_PAUSABLE
		process_physics_priority = -500
		_on_tick = on_tick

	func _physics_process(_delta: float) -> void:
		if _on_tick.is_valid():
			_on_tick.call()


var _discovery: SessionDiscovery = null
var _ws_server: WsServer = null
var _view_rig: ViewRig = null
var _input_driver: InputDriver = null
var _time_controller: TimeController = null
var _telemetry: Telemetry = null
var _log_capture: LogCapture = null
var _pre_physics_gate: _PrePhysicsGate = null
var _sim_clock: _SimClockNode = null
var _pre_physics_input: _PrePhysicsInputNode = null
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
var _pending_observe: Dictionary = {}
var _pending_burst: Dictionary = {}
var _next_observe_lock_id: int = 1
var _next_burst_lock_id: int = 1


func _ready() -> void:
	process_mode = Node.PROCESS_MODE_ALWAYS
	process_physics_priority = 1000

	var preferred_port: int = _resolve_preferred_port()
	var token: String = SessionDiscovery.get_or_generate_token()

	_ws_server = WsServer.new()
	_ws_server.client_authenticated.connect(_on_client_authenticated)
	_ws_server.client_disconnected.connect(_on_client_disconnected)
	_ws_server.register_handler("ping", _handle_ping)
	_ws_server.register_handler("app.quit", _handle_app_quit)
	_ws_server.register_handler("stream.set_enabled", _handle_stream_set_enabled)
	_ws_server.register_handler("view.capture_once", _handle_view_capture_once)
	_ws_server.register_handler("view.capture_multi", _handle_view_capture_multi)
	_ws_server.register_handler("view.capture_burst", _handle_view_capture_burst)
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
	_ws_server.register_handler("agent.observe", _handle_agent_observe)

	_pre_physics_gate = _PrePhysicsGate.new(_on_pre_physics_tick)
	add_child(_pre_physics_gate)
	_sim_clock = _SimClockNode.new()
	add_child(_sim_clock)
	_pre_physics_input = _PrePhysicsInputNode.new(_on_pre_physics_input_tick)
	add_child(_pre_physics_input)

	_view_rig = ViewRig.new(self, _ws_server)
	_input_driver = InputDriver.new(self, _capture_for_subsystem)
	_time_controller = TimeController.new(self, _capture_for_subsystem, get_sim_tick)
	_time_controller.set_has_pre_physics_gate(true)
	_telemetry = Telemetry.new(self, get_sim_tick)
	for key: Variant in _telemetry_providers.keys():
		_telemetry.register_provider(str(key), _telemetry_providers[key] as Callable)
	_input_driver.set_telemetry_provider(_telemetry.collect_snapshot_now)
	_input_driver.set_sim_tick_provider(get_sim_tick)
	_input_driver.set_pause_arbiter(_time_controller)
	_input_driver.set_has_pre_physics_hook(true)
	_view_rig.set_active_actions_provider(_input_driver.get_active_actions)
	_view_rig.set_sim_tick_provider(get_sim_tick)
	_view_rig.set_pause_arbiter(_time_controller)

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
	if _input_driver != null:
		_input_driver.set_log_capture(_log_capture)
	_active = true


func _process(_delta: float) -> void:
	if _ws_server != null:
		_ws_server.poll()
	if _view_rig != null:
		_view_rig.poll()
	if _log_capture != null and _ws_server != null and _ws_server.has_active_client() and _ws_server.can_send_frame():
		_flush_pending_logs()
	_poll_pending_scene_reload()
	_poll_pending_burst_process()
	_flush_manifest_if_dirty()


func _on_pre_physics_tick() -> void:
	if _time_controller != null:
		_time_controller.on_pre_physics_tick()


func _on_pre_physics_input_tick() -> void:
	_check_scene_reload_pre_physics()
	if _input_driver != null:
		_input_driver.on_pre_physics_tick()


func get_sim_tick() -> int:
	if _sim_clock != null and is_instance_valid(_sim_clock):
		return _sim_clock.sim_tick
	return Engine.get_physics_frames()


func _physics_process(_delta: float) -> void:
	if _input_driver != null:
		_input_driver.on_physics_tick()
	if _time_controller != null:
		_time_controller.on_physics_tick()
	if _telemetry != null:
		_telemetry.on_physics_tick()
	_check_scene_reload_post_physics()
	_poll_pending_burst_physics()
	if _ws_server != null:
		_ws_server.poll()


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
			"schema_revision": 2,
			"sim_clock": true,
			"pause_arbiter": true,
			"exact_capture_sync": true,
			"binary_rpc_frames": true,
			"engine_logger": _log_capture.is_engine_logger_active() if _log_capture != null else LogCapture.is_supported(),
			"async_readback": RenderingServer.get_rendering_device() != null,
			"allow_call_method": bool(ProjectSettings.get_setting("godot_livemcp/security/allow_call_method", false)),
			"allow_warp_mouse": bool(ProjectSettings.get_setting("godot_livemcp/security/allow_warp_mouse", false)),
		},
	}


func _handle_ping(req_id: Variant, _params: Dictionary) -> void:
	if _ws_server == null:
		return
	var tree: SceneTree = get_tree()
	var sim_paused: bool = tree != null and tree.paused
	var eng_tick: int = Engine.get_physics_frames()
	_ws_server.send_result(req_id, {
		"pong": true,
		"sim_tick": get_sim_tick(),
		"engine_physics_tick": eng_tick,
		"physics_tick": eng_tick,
		"render_frame": Engine.get_frames_drawn(),
		"sim_paused": sim_paused,
		"paused": sim_paused,
		"timestamp_ms": SessionDiscovery.now_ms(),
	})


func _handle_app_quit(req_id: Variant, _params: Dictionary) -> void:
	if _ws_server != null:
		_ws_server.send_result(req_id, {"ok": true, "quitting": true})
	_cleanup()
	var tree: SceneTree = get_tree()
	if tree != null:
		tree.quit.call_deferred(0)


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
		"subviewport_renders": _view_rig.get_stream_subviewport_renders(),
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

	var capture_sync: String = "best_effort"
	var raw_sync: Variant = params.get("capture_sync", null)
	if raw_sync is String and not (raw_sync as String).strip_edges().is_empty():
		capture_sync = (raw_sync as String).strip_edges().to_lower()

	var req_generation: int = _client_generation
	_view_rig.capture_agent_frame(
		func(ok: bool, payload: Dictionary) -> void:
			if _ws_server == null or req_generation != _client_generation or not _ws_server.has_active_client():
				return
			if ok:
				var out_payload: Dictionary = _prepare_frame_dict_for_rpc(req_id, 0, payload)
				_ws_server.send_result(req_id, out_payload)
			else:
				var code: int = int(payload.get("code", ViewRig.ERR_CAPTURE_FAILED))
				var message: String = str(payload.get("message", "CAPTURE_FAILED"))
				var data: Variant = payload.get("data", null)
				_ws_server.send_error(req_id, code, message, data),
		view_override,
		quality,
		capture_sync,
		false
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

	var lock_id: String = ""
	if freeze_tick and _time_controller != null:
		lock_id = "capture_multi"
		_time_controller.acquire_freeze_lock(lock_id)
	var frozen_tick_num: int = Engine.get_physics_frames()
	var frozen_sim_tick_num: int = get_sim_tick()

	_pending_multi_capture = {
		"req_id": req_id,
		"generation": _client_generation,
		"specs": specs,
		"index": 0,
		"frames": [],
		"quality": quality,
		"freeze_tick": freeze_tick,
		"frozen_physics_tick": frozen_tick_num,
		"frozen_sim_tick": frozen_sim_tick_num,
		"freeze_lock_id": lock_id,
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
	var is_frozen: bool = bool(state.get("freeze_tick", false))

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
				frame_copy["sim_tick"] = int(_pending_multi_capture.get("frozen_sim_tick", frame_copy.get("sim_tick", 0)))
				frame_copy["captured_sim_tick"] = int(_pending_multi_capture.get("frozen_sim_tick", frame_copy.get("captured_sim_tick", 0)))
				frame_copy["sync_guarantee"] = "exact"
			var frames_arr: Array = _pending_multi_capture["frames"] as Array
			frames_arr.append(frame_copy)
			_pending_multi_capture["index"] = idx + 1
			_capture_next_multi_view(),
		override_dict,
		quality,
		"exact_freeze" if is_frozen else "best_effort",
		is_frozen
	)


func _finish_multi_capture(ok: bool, error_payload: Dictionary) -> void:
	if _pending_multi_capture.is_empty():
		return
	var state: Dictionary = _pending_multi_capture
	_pending_multi_capture = {}

	var lock_id: String = str(state.get("freeze_lock_id", ""))
	if not lock_id.is_empty() and _time_controller != null:
		_time_controller.release_freeze_lock(lock_id)

	var req_gen: int = int(state.get("generation", -1))
	if _ws_server == null or req_gen != _client_generation or not _ws_server.has_active_client():
		return

	var req_id: Variant = state["req_id"]
	if ok:
		var raw_frames: Array = state["frames"] as Array
		var out_frames: Array[Dictionary] = []
		for f_idx: int in range(raw_frames.size()):
			if raw_frames[f_idx] is Dictionary:
				out_frames.append(_prepare_frame_dict_for_rpc(req_id, f_idx, raw_frames[f_idx] as Dictionary))
		var tree: SceneTree = get_tree()
		var sim_paused_now: bool = tree != null and tree.paused
		var is_frozen: bool = bool(state.get("freeze_tick", true))
		_ws_server.send_result(req_id, {
			"frames": out_frames,
			"view_count": out_frames.size(),
			"frozen_tick": is_frozen,
			"frozen_sim_tick": int(state.get("frozen_sim_tick", 0)),
			"frozen_physics_tick": int(state.get("frozen_physics_tick", 0)),
			"sim_tick": get_sim_tick(),
			"sim_paused": sim_paused_now,
			"paused": sim_paused_now,
			"sync_guarantee": "exact" if is_frozen else "best_effort",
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
	var lock_id: String = str(state.get("freeze_lock_id", ""))
	if not lock_id.is_empty() and _time_controller != null:
		_time_controller.release_freeze_lock(lock_id)


func _handle_view_capture_burst(req_id: Variant, params: Dictionary) -> void:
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
	if not _pending_burst.is_empty():
		_ws_server.send_error(req_id, ViewRig.ERR_CAPTURE_FAILED, "BURST_BUSY: A burst capture is already in progress", {"code": "BURST_BUSY"})
		return

	var count: int = clampi(int(params.get("count", 4)), 1, 16)
	var interval_ticks: int = clampi(int(params.get("interval_ticks", 0)), 0, 600)
	var interval_ms: int = clampi(int(params.get("interval_ms", 150)), 0, 5000)
	var quality: float = clampf(float(params.get("jpeg_quality", ViewRig.DEFAULT_JPEG_QUALITY)), ViewRig.MIN_JPEG_QUALITY, ViewRig.MAX_JPEG_QUALITY)
	var view_override: Dictionary = params.get("view_override", {}) as Dictionary if (params.get("view_override", null) is Dictionary) else {}
	var capture_sync: String = str(params.get("capture_sync", "best_effort")).strip_edges().to_lower()
	if capture_sync != "exact_freeze" and capture_sync != "best_effort":
		_ws_server.send_error(req_id, ViewRig.ERR_INVALID_VIEW_CONFIG, "INVALID_VIEW_CONFIG: 'capture_sync' must be 'exact_freeze' or 'best_effort'", {"code": "INVALID_VIEW_CONFIG"})
		return

	var compiled_track: Array[Dictionary] = []
	if params.has("track_nodes") and params["track_nodes"] != null:
		var parsed_t: Dictionary = Telemetry.parse_track_nodes(params["track_nodes"])
		if not bool(parsed_t.get("ok", false)):
			var err_t: Dictionary = parsed_t["error"] as Dictionary
			_ws_server.send_error(req_id, int(err_t.get("code", Telemetry.ERR_INVALID_TELEMETRY_PARAMS)), str(err_t.get("message", "INVALID_TELEMETRY_PARAMS")), err_t.get("data", null))
			return
		compiled_track = Telemetry.compile_track_nodes(parsed_t["nodes"] as Dictionary)

	_pending_burst = {
		"req_id": req_id,
		"generation": _client_generation,
		"count": count,
		"interval_ticks": interval_ticks,
		"interval_ms": interval_ms,
		"view_override": view_override,
		"jpeg_quality": quality,
		"capture_sync": capture_sync,
		"compiled_track": compiled_track,
		"frames": [],
		"in_flight": false,
		"freeze_lock_id": "",
		"next_sim_tick": -1,
		"next_time_ms": Time.get_ticks_msec(),
	}
	if interval_ticks == 0:
		_trigger_next_burst_frame()


func _poll_pending_burst_physics() -> void:
	if _pending_burst.is_empty():
		return
	var interval_ticks: int = int(_pending_burst.get("interval_ticks", 0))
	if interval_ticks <= 0:
		return
	if bool(_pending_burst.get("in_flight", false)):
		return
	var tree: SceneTree = get_tree()
	if tree != null and tree.paused:
		return
	var cur_sim: int = get_sim_tick()
	var next_sim: int = int(_pending_burst.get("next_sim_tick", -1))
	if next_sim < 0 or cur_sim >= next_sim:
		_pending_burst["next_sim_tick"] = cur_sim + interval_ticks
		_trigger_next_burst_frame()


func _poll_pending_burst_process() -> void:
	if _pending_burst.is_empty():
		return
	if int(_pending_burst.get("interval_ticks", 0)) > 0:
		return
	if bool(_pending_burst.get("in_flight", false)):
		return
	var now_ms: int = Time.get_ticks_msec()
	if now_ms >= int(_pending_burst.get("next_time_ms", 0)):
		_trigger_next_burst_frame()


func _trigger_next_burst_frame() -> void:
	if _pending_burst.is_empty():
		return
	var req_gen: int = int(_pending_burst.get("generation", -1))
	_pending_burst["in_flight"] = true
	if int(_pending_burst.get("interval_ticks", 0)) == 0:
		_pending_burst["next_time_ms"] = Time.get_ticks_msec() + int(_pending_burst.get("interval_ms", 150))

	var cap_sync: String = str(_pending_burst.get("capture_sync", "best_effort"))
	var compiled_track: Array = _pending_burst.get("compiled_track", []) as Array

	var start_cap: Callable = func(lock_id: String, frozen: bool) -> void:
		if _pending_burst.is_empty() or int(_pending_burst.get("generation", -1)) != req_gen:
			if not lock_id.is_empty() and _time_controller != null:
				_time_controller.release_freeze_lock(lock_id)
			return
		var frozen_sim: int = get_sim_tick()
		var frozen_eng: int = Engine.get_physics_frames()
		var frame_tel: Dictionary = {}
		if not compiled_track.is_empty() and _telemetry != null:
			frame_tel = _telemetry.collect_snapshot_now(false, false, compiled_track)

		_view_rig.capture_agent_frame(
			func(ok: bool, payload: Dictionary) -> void:
				if not lock_id.is_empty() and _time_controller != null:
					_time_controller.release_freeze_lock(lock_id)
				if _pending_burst.is_empty() or int(_pending_burst.get("generation", -1)) != req_gen:
					return
				_pending_burst["freeze_lock_id"] = ""
				_pending_burst["in_flight"] = false
				if not ok:
					_finish_pending_burst(false, payload)
					return
				var f_copy: Dictionary = payload.duplicate(false)
				if frozen:
					f_copy["sim_tick"] = frozen_sim
					f_copy["captured_sim_tick"] = frozen_sim
					f_copy["physics_tick"] = frozen_eng
					f_copy["engine_physics_tick"] = frozen_eng
					f_copy["sync_guarantee"] = "exact"
				if not frame_tel.is_empty():
					f_copy["telemetry"] = frame_tel
				var f_arr: Array = _pending_burst["frames"] as Array
				f_arr.append(f_copy)
				if f_arr.size() >= int(_pending_burst["count"]):
					_finish_pending_burst(true, {}),
			_pending_burst["view_override"] as Dictionary,
			float(_pending_burst["jpeg_quality"]),
			"exact_freeze" if frozen else "best_effort",
			frozen
		)

	if cap_sync == "exact_freeze" and _time_controller != null:
		var lock_id: String = "burst_%d" % _next_burst_lock_id
		_next_burst_lock_id += 1
		_pending_burst["freeze_lock_id"] = lock_id
		_time_controller.acquire_freeze_lock_after_physics_step(
			lock_id,
			func() -> void:
				start_cap.call(lock_id, true)
		)
	else:
		start_cap.call("", false)


func _finish_pending_burst(ok: bool, error_payload: Dictionary) -> void:
	if _pending_burst.is_empty():
		return
	var state: Dictionary = _pending_burst
	_pending_burst = {}
	var lock_id: String = str(state.get("freeze_lock_id", ""))
	if not lock_id.is_empty() and _time_controller != null:
		_time_controller.release_freeze_lock(lock_id)

	var req_gen: int = int(state.get("generation", -1))
	if _ws_server == null or req_gen != _client_generation or not _ws_server.has_active_client():
		return
	var req_id: Variant = state["req_id"]
	if not ok:
		_ws_server.send_error(
			req_id,
			int(error_payload.get("code", ViewRig.ERR_CAPTURE_FAILED)),
			str(error_payload.get("message", "CAPTURE_FAILED")),
			error_payload.get("data", null)
		)
		return

	var raw_frames: Array = state["frames"] as Array
	var out_frames: Array[Dictionary] = []
	for f_i: int in range(raw_frames.size()):
		if raw_frames[f_i] is Dictionary:
			out_frames.append(_prepare_frame_dict_for_rpc(req_id, f_i, raw_frames[f_i] as Dictionary))
	var tree: SceneTree = get_tree()
	var sim_paused_now: bool = tree != null and tree.paused
	_ws_server.send_result(req_id, {
		"ok": true,
		"frames": out_frames,
		"frame_count": out_frames.size(),
		"interval_ticks": int(state.get("interval_ticks", 0)),
		"interval_ms": int(state.get("interval_ms", 0)),
		"sim_tick": get_sim_tick(),
		"sim_paused": sim_paused_now,
		"paused": sim_paused_now,
		"sync_guarantee": "exact" if str(state.get("capture_sync", "best_effort")) == "exact_freeze" else "best_effort",
	})


func _cancel_pending_burst() -> void:
	if _pending_burst.is_empty():
		return
	var state: Dictionary = _pending_burst
	_pending_burst = {}
	var lock_id: String = str(state.get("freeze_lock_id", ""))
	if not lock_id.is_empty() and _time_controller != null:
		_time_controller.release_freeze_lock(lock_id)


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

	var reset_time_scale: bool = true
	var raw_reset_ts: Variant = params.get("reset_time_scale", true)
	if raw_reset_ts is bool:
		reset_time_scale = raw_reset_ts as bool

	var has_seed: bool = false
	var seed_value: int = 0
	var raw_seed: Variant = params.get("seed", null)
	if raw_seed != null:
		if raw_seed is int:
			has_seed = true
			seed_value = int(raw_seed)
		elif raw_seed is float and is_finite(raw_seed as float) and floor(raw_seed as float) == (raw_seed as float):
			has_seed = true
			seed_value = int(raw_seed)
		else:
			_ws_server.send_error(req_id, WsServer.ERR_INVALID_PARAMS, "INVALID_PARAMS: 'seed' must be an integer", {"code": "INVALID_PARAMS"})
			return

	var wait_frames: int = 2
	var raw_wait: Variant = params.get("wait_frames", 2)
	if raw_wait is int or raw_wait is float:
		wait_frames = clampi(int(raw_wait), 0, 30)

	var wait_physics_ticks: int = 1
	var raw_wait_phys: Variant = params.get("wait_physics_ticks", 1)
	if raw_wait_phys is int or raw_wait_phys is float:
		wait_physics_ticks = clampi(int(raw_wait_phys), 0, 60)

	var pause_after: bool = false
	var raw_pause_after: Variant = params.get("pause_after", false)
	if raw_pause_after is bool:
		pause_after = raw_pause_after as bool

	_cancel_pending_multi_capture()
	_cancel_pending_observe()
	_cancel_pending_burst()
	var released: Array[String] = []
	if _input_driver != null:
		released = _input_driver.cancel_all(false)
	if _time_controller != null:
		_time_controller.cancel_all_for_scene_reload(unpause)
	elif unpause:
		tree.paused = false

	if reset_time_scale:
		Engine.time_scale = 1.0
	if has_seed:
		seed(seed_value)

	var old_scene_id: int = tree.current_scene.get_instance_id() if tree.current_scene != null else 0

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
		"wait_physics_ticks": wait_physics_ticks,
		"pause_after": pause_after,
		"pause_requested": false,
		"pause_settled": not pause_after,
		"frames_seen": 0,
		"phys_ticks_seen": 0,
		"old_scene_id": old_scene_id,
		"scene_replaced": false,
		"has_seed": has_seed,
		"seed_value": seed_value,
		"started_ms": Time.get_ticks_msec(),
		"released_inputs": released,
	}


func _mark_scene_replaced_if_ready() -> Node:
	var tree: SceneTree = get_tree()
	var current: Node = tree.current_scene if tree != null else null
	if current == null or not is_instance_valid(current):
		return null
	var old_scene_id: int = int(_pending_scene_reload.get("old_scene_id", 0))
	if not bool(_pending_scene_reload.get("scene_replaced", false)) and (old_scene_id == 0 or current.get_instance_id() != old_scene_id):
		_pending_scene_reload["scene_replaced"] = true
		_pending_scene_reload["phys_ticks_seen"] = 0
		if bool(_pending_scene_reload.get("has_seed", false)):
			var sv: int = int(_pending_scene_reload["seed_value"])
			seed(sv)
			if tree != null:
				for repro_node: Node in tree.get_nodes_in_group(&"agent_reproducible"):
					if is_instance_valid(repro_node) and repro_node.has_method("set_agent_seed"):
						repro_node.call("set_agent_seed", sv)
		if _view_rig != null:
			_view_rig.refresh_main_camera_inheritance()
	return current


func _check_scene_reload_pre_physics() -> void:
	if _pending_scene_reload.is_empty():
		return
	_mark_scene_replaced_if_ready()


func _check_scene_reload_post_physics() -> void:
	if _pending_scene_reload.is_empty():
		return
	var tree: SceneTree = get_tree()
	if tree != null and tree.paused:
		return
	if not bool(_pending_scene_reload.get("scene_replaced", false)):
		return
	_pending_scene_reload["phys_ticks_seen"] = int(_pending_scene_reload.get("phys_ticks_seen", 0)) + 1
	var target_phys: int = int(_pending_scene_reload.get("wait_physics_ticks", 0))
	if int(_pending_scene_reload["phys_ticks_seen"]) >= target_phys and bool(_pending_scene_reload.get("pause_after", false)) and not bool(_pending_scene_reload.get("pause_requested", false)):
		_pending_scene_reload["pause_requested"] = true
		var req_gen: int = int(_pending_scene_reload.get("generation", -1))
		if _time_controller != null:
			_time_controller.request_user_pause_after_physics_step(
				func() -> void:
					if _pending_scene_reload.is_empty() or int(_pending_scene_reload.get("generation", -1)) != req_gen:
						return
					_pending_scene_reload["pause_settled"] = true
					_maybe_finish_scene_reload()
			)
		elif tree != null:
			tree.paused = true
			_pending_scene_reload["pause_settled"] = true


func _poll_pending_scene_reload() -> void:
	if _pending_scene_reload.is_empty():
		return
	var req_gen: int = int(_pending_scene_reload.get("generation", -1))
	if _ws_server == null or req_gen != _client_generation or not _ws_server.has_active_client():
		_pending_scene_reload = {}
		return

	_pending_scene_reload["frames_seen"] = int(_pending_scene_reload["frames_seen"]) + 1
	_mark_scene_replaced_if_ready()

	if bool(_pending_scene_reload.get("scene_replaced", false)) and int(_pending_scene_reload.get("wait_physics_ticks", 0)) == 0:
		if bool(_pending_scene_reload.get("pause_after", false)) and not bool(_pending_scene_reload.get("pause_requested", false)):
			_pending_scene_reload["pause_requested"] = true
			if _time_controller != null:
				_time_controller.set_user_paused(true)
			elif get_tree() != null:
				get_tree().paused = true
			_pending_scene_reload["pause_settled"] = true

	if _maybe_finish_scene_reload():
		return

	var elapsed: int = Time.get_ticks_msec() - int(_pending_scene_reload["started_ms"])
	if elapsed >= 5000:
		var fail_id: Variant = _pending_scene_reload["req_id"]
		_pending_scene_reload = {}
		_ws_server.send_error(
			fail_id,
			WsServer.ERR_INVALID_PARAMS,
			"SCENE_RELOAD_TIMEOUT: Timed out waiting for reloaded scene to become ready",
			{"code": "SCENE_RELOAD_TIMEOUT"}
		)


func _maybe_finish_scene_reload() -> bool:
	if _pending_scene_reload.is_empty():
		return false
	var tree: SceneTree = get_tree()
	var current: Node = tree.current_scene if tree != null else null
	if current == null or not is_instance_valid(current):
		return false
	var replaced: bool = bool(_pending_scene_reload.get("scene_replaced", false))
	var waited: int = int(_pending_scene_reload.get("frames_seen", 0))
	var target_frames: int = int(_pending_scene_reload.get("wait_frames", 1))
	var target_phys: int = int(_pending_scene_reload.get("wait_physics_ticks", 0))
	var phys_waited: int = int(_pending_scene_reload.get("phys_ticks_seen", 0))
	var pause_settled: bool = bool(_pending_scene_reload.get("pause_settled", true))
	var paused_blocks_phys: bool = (tree != null and tree.paused) and not bool(_pending_scene_reload.get("pause_after", false))

	if not (replaced and waited >= target_frames and pause_settled and (paused_blocks_phys or phys_waited >= target_phys)):
		return false

	var req_id: Variant = _pending_scene_reload["req_id"]
	var released: Array = _pending_scene_reload.get("released_inputs", []) as Array
	var applied_seed: bool = bool(_pending_scene_reload.get("has_seed", false))
	var seed_val_out: int = int(_pending_scene_reload.get("seed_value", 0))
	_pending_scene_reload = {}
	var reload_paused: bool = tree != null and tree.paused
	var reload_eng_tick: int = Engine.get_physics_frames()
	var out_payload: Dictionary = {
		"ok": true,
		"reloaded": true,
		"scene_path": current.scene_file_path,
		"scene_name": String(current.name),
		"scene_instance_id": current.get_instance_id(),
		"time_scale": Engine.time_scale,
		"wait_physics_ticks": target_phys,
		"sim_paused": reload_paused,
		"paused": reload_paused,
		"sim_tick": get_sim_tick(),
		"engine_physics_tick": reload_eng_tick,
		"physics_tick": reload_eng_tick,
		"render_frame": Engine.get_frames_drawn(),
		"released_inputs": released,
	}
	if applied_seed:
		out_payload["seed_applied"] = seed_val_out
	_ws_server.send_result(req_id, out_payload)
	return true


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
	jpeg_quality: float = ViewRig.DEFAULT_JPEG_QUALITY,
	capture_sync: String = "best_effort",
	already_frozen: bool = false
) -> void:
	if _view_rig == null:
		if callback.is_valid():
			callback.call(false, {
				"code": ViewRig.ERR_CAPTURE_FAILED,
				"message": "CAPTURE_FAILED: View rig is unavailable",
				"data": {"code": "CAPTURE_FAILED"},
			})
		return
	_view_rig.capture_agent_frame(callback, view_override, jpeg_quality, capture_sync, already_frozen)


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
			if ok and _ws_server != null and req_generation == _client_generation and _ws_server.has_active_client():
				var out_seq: Dictionary = _prepare_sequence_payload_for_rpc(req_id, payload)
				_ws_server.send_result(req_id, out_seq)
				return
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
			if ok and _ws_server != null and req_generation == _client_generation and _ws_server.has_active_client():
				var out_tc: Dictionary = payload
				if payload.has("frame") and payload["frame"] is Dictionary:
					out_tc = payload.duplicate(false)
					out_tc["frame"] = _prepare_frame_dict_for_rpc(req_id, 0, payload["frame"] as Dictionary)
				_ws_server.send_result(req_id, out_tc)
				return
			_send_async_rpc_reply(req_id, req_generation, ok, payload, TimeController.ERR_INVALID_TIME_PARAMS, "INVALID_TIME_PARAMS")
	)


func _prepare_frame_dict_for_rpc(req_id: Variant, slot_index: int, frame_dict: Dictionary) -> Dictionary:
	if not frame_dict.has("jpeg_bytes"):
		return frame_dict
	var out: Dictionary = frame_dict.duplicate(false)
	var raw_bytes: PackedByteArray = out["jpeg_bytes"] as PackedByteArray
	out.erase("jpeg_bytes")
	if _ws_server != null and _ws_server.client_supports_binary_rpc() and (req_id is int):
		var pkt: PackedByteArray = ViewRig.build_gav2_packet(
			int(req_id),
			slot_index,
			int(out.get("timestamp_ms", 0)),
			int(out.get("physics_tick", 0)),
			int(out.get("width", 0)),
			int(out.get("height", 0)),
			{},
			raw_bytes
		)
		if _ws_server.send_gav2_packet(pkt):
			out.erase("jpeg_base64")
			out["binary_frame_slot"] = slot_index
			return out
	out["jpeg_base64"] = Marshalls.raw_to_base64(raw_bytes)
	return out


func _prepare_sequence_payload_for_rpc(req_id: Variant, payload: Dictionary) -> Dictionary:
	var raw_frames_val: Variant = payload.get("frames", null)
	if not (raw_frames_val is Array):
		return payload
	var raw_frames: Array = raw_frames_val as Array
	var out: Dictionary = payload.duplicate(false)
	var out_frames: Array[Dictionary] = []
	for idx: int in range(raw_frames.size()):
		if raw_frames[idx] is Dictionary:
			out_frames.append(_prepare_frame_dict_for_rpc(req_id, idx, raw_frames[idx] as Dictionary))
	out["frames"] = out_frames
	return out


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


func _handle_agent_observe(req_id: Variant, params: Dictionary) -> void:
	if _ws_server == null or _telemetry == null or _view_rig == null:
		return
	if not _pending_observe.is_empty():
		_ws_server.send_error(req_id, ViewRig.ERR_CAPTURE_FAILED, "OBSERVE_BUSY: Another observation is already in progress", {"code": "OBSERVE_BUSY"})
		return

	var include_frame: bool = bool(params.get("include_frame", true))
	var include_telemetry: bool = bool(params.get("include_telemetry", true))
	var include_performance: bool = bool(params.get("include_performance", false))
	var include_custom: bool = bool(params.get("include_custom", true))
	var capture_sync: String = str(params.get("capture_sync", "exact_freeze")).strip_edges().to_lower()
	if capture_sync != "exact_freeze" and capture_sync != "best_effort":
		_ws_server.send_error(req_id, WsServer.ERR_INVALID_PARAMS, "INVALID_PARAMS: 'capture_sync' must be 'exact_freeze' or 'best_effort'", {"code": "INVALID_PARAMS"})
		return

	var quality: float = clampf(float(params.get("jpeg_quality", ViewRig.DEFAULT_JPEG_QUALITY)), ViewRig.MIN_JPEG_QUALITY, ViewRig.MAX_JPEG_QUALITY)
	var view_override: Dictionary = params.get("view_override", {}) as Dictionary if (params.get("view_override", null) is Dictionary) else {}

	var view_specs: Array[Dictionary] = []
	var raw_views: Variant = params.get("views", null)
	if raw_views is Array and not (raw_views as Array).is_empty():
		var arr_v: Array = raw_views as Array
		if arr_v.size() > 4:
			_ws_server.send_error(req_id, ViewRig.ERR_INVALID_VIEW_CONFIG, "INVALID_VIEW_CONFIG: 'views' supports 1..4 entries", {"code": "INVALID_VIEW_CONFIG"})
			return
		for v_idx: int in range(arr_v.size()):
			var item_v: Variant = arr_v[v_idx]
			if not (item_v is Dictionary):
				_ws_server.send_error(req_id, ViewRig.ERR_INVALID_VIEW_CONFIG, "INVALID_VIEW_CONFIG: views[%d] must be an object" % v_idx, {"code": "INVALID_VIEW_CONFIG"})
				return
			var d_v: Dictionary = (item_v as Dictionary).duplicate(true)
			var lbl: String = str(d_v.get("label", "")).strip_edges()
			d_v.erase("label")
			var ov_v: Dictionary = view_override.duplicate(true)
			var nested_ov: Variant = d_v.get("view_override", null)
			d_v.erase("view_override")
			if nested_ov is Dictionary:
				for nk: Variant in (nested_ov as Dictionary).keys():
					ov_v[nk] = (nested_ov as Dictionary)[nk]
			for fk: Variant in d_v.keys():
				ov_v[fk] = d_v[fk]
			if str(ov_v.get("view_source", "")) == "main":
				ov_v["camera_mode"] = "game_camera"
				ov_v.erase("preset")
			if lbl.is_empty():
				var preset_val: Variant = ov_v.get("preset", null)
				if preset_val is String and not (preset_val as String).is_empty():
					lbl = preset_val as String
				else:
					lbl = str(ov_v.get("view_source", "view_%d" % (v_idx + 1)))
			view_specs.append({"label": lbl, "override": ov_v})

	var parsed_track: Dictionary = Telemetry.parse_track_nodes(params.get("track_nodes", null))
	if not bool(parsed_track.get("ok", false)):
		var t_err: Dictionary = parsed_track["error"] as Dictionary
		_ws_server.send_error(req_id, int(t_err.get("code", Telemetry.ERR_INVALID_TELEMETRY_PARAMS)), str(t_err.get("message", "INVALID_TELEMETRY_PARAMS")), t_err.get("data", null))
		return
	var compiled_track: Array[Dictionary] = Telemetry.compile_track_nodes(parsed_track["nodes"] as Dictionary)

	var parsed_queries: Array[Dictionary] = []
	var raw_queries: Variant = params.get("physics_queries", null)
	if raw_queries is Array:
		var q_arr: Array = raw_queries as Array
		var q_lim: int = mini(q_arr.size(), 16)
		for q_i: int in range(q_lim):
			if not (q_arr[q_i] is Dictionary):
				_ws_server.send_error(req_id, Telemetry.ERR_INVALID_TELEMETRY_PARAMS, "INVALID_TELEMETRY_PARAMS: physics_queries[%d] must be an object" % q_i, {"code": "INVALID_TELEMETRY_PARAMS"})
				return
			var pq: Dictionary = _telemetry.parse_physics_query_params(q_arr[q_i] as Dictionary)
			if not bool(pq.get("ok", false)):
				var q_err: Dictionary = pq["error"] as Dictionary
				_ws_server.send_error(req_id, int(q_err.get("code", Telemetry.ERR_INVALID_TELEMETRY_PARAMS)), str(q_err.get("message", "INVALID_TELEMETRY_PARAMS")), q_err.get("data", null))
				return
			parsed_queries.append(pq["result"] as Dictionary)

	var has_logs: bool = params.has("logs_since_id") and params["logs_since_id"] != null
	var logs_params: Dictionary = {}
	if has_logs:
		logs_params = {
			"since_id": int(params.get("logs_since_id", 0)),
			"level": str(params.get("log_level", "all")),
			"limit": int(params.get("log_limit", 50)),
		}

	var req_gen: int = _client_generation
	var obs_state: Dictionary = {
		"req_id": req_id,
		"generation": req_gen,
		"include_frame": include_frame and not ViewRig.is_headless(),
		"view_specs": view_specs,
		"view_override": view_override,
		"jpeg_quality": quality,
		"capture_sync": capture_sync,
		"include_telemetry": include_telemetry or not compiled_track.is_empty(),
		"include_performance": include_performance,
		"include_custom": include_custom,
		"compiled_track": compiled_track,
		"physics_queries": parsed_queries,
		"has_logs": has_logs,
		"logs_params": logs_params,
		"freeze_lock_id": "",
		"is_frozen": false,
		"frames": [],
		"view_index": 0,
	}
	_pending_observe = obs_state

	var begin_observe: Callable = func(frozen: bool) -> void:
		if _pending_observe.is_empty() or int(_pending_observe.get("generation", -1)) != req_gen:
			return
		_pending_observe["is_frozen"] = frozen
		_pending_observe["frozen_sim_tick"] = get_sim_tick()
		_pending_observe["frozen_physics_tick"] = Engine.get_physics_frames()
		_pending_observe["frozen_render_frame"] = Engine.get_frames_drawn()

		var query_results: Array[Dictionary] = []
		for q_req: Dictionary in (_pending_observe["physics_queries"] as Array):
			var q_res: Dictionary = _telemetry.execute_physics_query_now(q_req)
			if bool(q_res.get("ok", false)):
				query_results.append(q_res["payload"] as Dictionary)
			else:
				query_results.append({"hit": false, "error": q_res.get("payload", {})})
		_pending_observe["physics_results"] = query_results

		if bool(_pending_observe["include_telemetry"]):
			_pending_observe["telemetry"] = _telemetry.collect_snapshot_now(
				bool(_pending_observe["include_performance"]),
				bool(_pending_observe["include_custom"]),
				_pending_observe["compiled_track"]
			)

		if bool(_pending_observe["has_logs"]):
			if _log_capture != null:
				var log_out: Dictionary = _log_capture.get_logs(_pending_observe["logs_params"] as Dictionary)
				if bool(log_out.get("ok", false)):
					_pending_observe["logs"] = log_out["result"]
			else:
				_pending_observe["logs"] = {"engine_logger": false, "last_id": 0, "entries": [], "counts": {"info": 0, "warning": 0, "error": 0}}

		if not bool(_pending_observe["include_frame"]):
			_finish_pending_observe(true, {})
			return

		var specs: Array = _pending_observe["view_specs"] as Array
		if not specs.is_empty():
			_capture_next_observe_view()
		else:
			_view_rig.capture_agent_frame(
				func(ok: bool, payload: Dictionary) -> void:
					if _pending_observe.is_empty() or int(_pending_observe.get("generation", -1)) != req_gen:
						return
					if not ok:
						_finish_pending_observe(false, payload)
						return
					var frame_copy: Dictionary = payload.duplicate(false)
					if bool(_pending_observe.get("is_frozen", false)):
						frame_copy["sim_tick"] = int(_pending_observe["frozen_sim_tick"])
						frame_copy["captured_sim_tick"] = int(_pending_observe["frozen_sim_tick"])
						frame_copy["physics_tick"] = int(_pending_observe["frozen_physics_tick"])
						frame_copy["sync_guarantee"] = "exact"
					_pending_observe["single_frame"] = frame_copy
					_finish_pending_observe(true, {}),
				_pending_observe["view_override"] as Dictionary,
				float(_pending_observe["jpeg_quality"]),
				"exact_freeze" if frozen else "best_effort",
				frozen
			)

	if capture_sync == "exact_freeze" and _time_controller != null:
		var lock_id: String = "observe_%d" % _next_observe_lock_id
		_next_observe_lock_id += 1
		_pending_observe["freeze_lock_id"] = lock_id
		_time_controller.acquire_freeze_lock_after_physics_step(
			lock_id,
			func() -> void:
				begin_observe.call(true)
		)
	else:
		begin_observe.call(false)


func _capture_next_observe_view() -> void:
	if _pending_observe.is_empty():
		return
	var req_gen: int = int(_pending_observe.get("generation", -1))
	var specs: Array = _pending_observe["view_specs"] as Array
	var idx: int = int(_pending_observe["view_index"])
	if idx >= specs.size():
		_finish_pending_observe(true, {})
		return
	var spec: Dictionary = specs[idx] as Dictionary
	var frozen: bool = bool(_pending_observe.get("is_frozen", false))
	_view_rig.capture_agent_frame(
		func(ok: bool, payload: Dictionary) -> void:
			if _pending_observe.is_empty() or int(_pending_observe.get("generation", -1)) != req_gen:
				return
			if not ok:
				_finish_pending_observe(false, payload)
				return
			var frame_copy: Dictionary = payload.duplicate(false)
			frame_copy["label"] = str(spec["label"])
			if frozen:
				frame_copy["sim_tick"] = int(_pending_observe["frozen_sim_tick"])
				frame_copy["captured_sim_tick"] = int(_pending_observe["frozen_sim_tick"])
				frame_copy["physics_tick"] = int(_pending_observe["frozen_physics_tick"])
				frame_copy["sync_guarantee"] = "exact"
			(_pending_observe["frames"] as Array).append(frame_copy)
			_pending_observe["view_index"] = idx + 1
			_capture_next_observe_view(),
		spec["override"] as Dictionary,
		float(_pending_observe["jpeg_quality"]),
		"exact_freeze" if frozen else "best_effort",
		frozen
	)


func _finish_pending_observe(ok: bool, error_payload: Dictionary) -> void:
	if _pending_observe.is_empty():
		return
	var state: Dictionary = _pending_observe
	_pending_observe = {}
	var lock_id: String = str(state.get("freeze_lock_id", ""))
	if not lock_id.is_empty() and _time_controller != null:
		_time_controller.release_freeze_lock(lock_id)

	var req_gen: int = int(state.get("generation", -1))
	if _ws_server == null or req_gen != _client_generation or not _ws_server.has_active_client():
		return

	var req_id: Variant = state["req_id"]
	if not ok:
		_ws_server.send_error(
			req_id,
			int(error_payload.get("code", ViewRig.ERR_CAPTURE_FAILED)),
			str(error_payload.get("message", "CAPTURE_FAILED")),
			error_payload.get("data", null)
		)
		return

	var tree: SceneTree = get_tree()
	var sim_paused_now: bool = tree != null and tree.paused
	var is_frozen: bool = bool(state.get("is_frozen", false))
	var out: Dictionary = {
		"ok": true,
		"sim_tick": int(state.get("frozen_sim_tick", get_sim_tick())),
		"engine_physics_tick": int(state.get("frozen_physics_tick", Engine.get_physics_frames())),
		"render_frame": int(state.get("frozen_render_frame", Engine.get_frames_drawn())),
		"sim_paused": sim_paused_now,
		"paused": sim_paused_now,
		"sync_guarantee": "exact" if is_frozen else "best_effort",
	}
	if state.has("telemetry"):
		out["telemetry"] = state["telemetry"]
	if state.has("logs"):
		out["logs"] = state["logs"]
	var phys_res: Array = state.get("physics_results", []) as Array
	if not phys_res.is_empty():
		out["physics_queries"] = phys_res

	if state.has("single_frame"):
		out["frame"] = _prepare_frame_dict_for_rpc(req_id, 0, state["single_frame"] as Dictionary)
	else:
		var multi_frames: Array = state.get("frames", []) as Array
		if not multi_frames.is_empty():
			var prepared_frames: Array[Dictionary] = []
			for f_i: int in range(multi_frames.size()):
				prepared_frames.append(_prepare_frame_dict_for_rpc(req_id, f_i, multi_frames[f_i] as Dictionary))
			out["frames"] = prepared_frames
			out["view_count"] = prepared_frames.size()

	_ws_server.send_result(req_id, out)


func _cancel_pending_observe() -> void:
	if _pending_observe.is_empty():
		return
	var state: Dictionary = _pending_observe
	_pending_observe = {}
	var lock_id: String = str(state.get("freeze_lock_id", ""))
	if not lock_id.is_empty() and _time_controller != null:
		_time_controller.release_freeze_lock(lock_id)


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
	_cancel_pending_observe()
	_cancel_pending_burst()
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
	_cancel_pending_observe()
	_cancel_pending_burst()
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
