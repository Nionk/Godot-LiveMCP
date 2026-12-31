extends RefCounted

const SessionDiscovery := preload("res://addons/godot_livemcp/runtime/session_discovery.gd")
const WsServer := preload("res://addons/godot_livemcp/runtime/ws_server.gd")

const ERR_HEADLESS_RENDERING: int = -32020
const ERR_CAPTURE_FAILED: int = -32021
const ERR_INVALID_VIEW_CONFIG: int = -32022

const DEFAULT_FPS: int = 30
const MIN_FPS: int = 1
const MAX_FPS: int = 60
const DEFAULT_STREAM_MAX_WIDTH: int = 960
const MAX_STREAM_ENCODE_JOBS: int = 2
const TIMER_PHASE_TOLERANCE_MS: float = 2.0
const DEFAULT_JPEG_QUALITY: float = 0.75
const MIN_JPEG_QUALITY: float = 0.3
const MAX_JPEG_QUALITY: float = 0.95
const MIN_CAPTURE_DIM: int = 160
const MAX_CAPTURE_DIM: int = 1920
const DEFAULT_DETACHED_WIDTH: int = 854
const DEFAULT_DETACHED_HEIGHT: int = 480
const MIN_WARMUP_FRAMES: int = 2
const CAPTURE_TIMEOUT_MS: int = 5000
const MINIMIZED_READBACK_DELAY_MS: int = 250
const FORCE_DRAW_INTERVAL_MS: int = 33

const CANVAS_LAYER_NOTE: String = "CanvasLayer overlays remain on main viewport"

const ASPECT_PRESETS: Dictionary = {
	"landscape_sd": Vector2i(640, 360),
	"landscape_md": Vector2i(854, 480),
	"landscape_hd": Vector2i(1280, 720),
	"portrait_md": Vector2i(540, 960),
	"portrait_hd": Vector2i(720, 1280),
	"square": Vector2i(720, 720),
}

# Godot -Z forward convention: front places camera at -Z looking at the character's face,
# back sits behind at +Z, side_right at +X, side_left at -X, three_quarter at front-right (+X, -Z).
const ORBIT_PRESETS: Dictionary = {
	"front": {"yaw_deg": 180.0, "pitch_deg": 10.0},
	"back": {"yaw_deg": 0.0, "pitch_deg": 10.0},
	"side_right": {"yaw_deg": 90.0, "pitch_deg": 10.0},
	"side_left": {"yaw_deg": -90.0, "pitch_deg": 10.0},
	"top": {"yaw_deg": 0.0, "pitch_deg": 89.5},
	"three_quarter": {"yaw_deg": 145.0, "pitch_deg": 28.0},
	"low_angle": {"yaw_deg": 155.0, "pitch_deg": -6.0},
}

const VALID_VIEW_SOURCES: PackedStringArray = ["main", "detached_3d", "detached_2d"]
const VALID_CAMERA_MODES_3D: PackedStringArray = ["free_3d", "orbit_3d"]
const VALID_CAMERA_MODES_2D: PackedStringArray = ["free_2d", "follow_2d"]
const VALID_PROJECTIONS: PackedStringArray = ["perspective", "orthogonal"]
const VALID_AVOID_OCCLUSION: PackedStringArray = ["off", "pull_in", "reposition"]
const VALID_FORWARD_AXES: PackedStringArray = ["-z", "+z", "+x", "-x", "velocity"]
const MAX_AUTO_FRAME_NODES: int = 1024

const GAV1_MAGIC_G: int = 0x47
const GAV1_MAGIC_A: int = 0x41
const GAV1_MAGIC_V: int = 0x56
const GAV1_MAGIC_1: int = 0x31
const GAV2_MAGIC_2: int = 0x32


class EncodeJob extends RefCounted:
	var image: Image = null
	var quality: float = DEFAULT_JPEG_QUALITY
	var target_width: int = 0
	var target_height: int = 0
	var result_buffer: PackedByteArray = PackedByteArray()
	var width: int = 0
	var height: int = 0
	var error_code: int = OK
	var task_id: int = -1
	var frame_id: int = 0
	var timestamp_ms: int = 0
	var created_ms: int = 0
	var encode_ms: float = 0.0
	var physics_tick: int = 0
	var sim_tick: int = 0
	var requested_sim_tick: int = 0
	var captured_sim_tick: int = 0
	var render_frame: int = 0
	var sync_guarantee: String = "best_effort"
	var sim_paused: bool = false
	var physics_interpolation_enabled: bool = false
	var physics_interpolation_fraction: float = 0.0
	var config_generation: int = 0
	var swap_rb: bool = false
	var is_hdr_linear: bool = false
	var readback_mode: String = "sync_texture"
	var meta: Dictionary = {}
	var callback: Callable = Callable()


var _owner: Node = null
var _ws_server: WsServer = null
var _active_actions_provider: Callable = Callable()
var _sim_tick_provider: Callable = Callable()
var _pause_arbiter: Object = null
var _post_draw_counter: int = 0
var _post_draw_connected: bool = false
var _next_freeze_lock_id: int = 1

var _stream_enabled: bool = false
var _stream_fps: int = DEFAULT_FPS
var _stream_quality: float = DEFAULT_JPEG_QUALITY
var _stream_interval_ms: float = 1000.0 / float(DEFAULT_FPS)
var _next_stream_capture_ms_f: float = 0.0
var _last_stream_drawn_frame: int = -1
var _last_stream_sent_ms: int = 0
var _last_force_draw_ms: int = 0
var _fps_actual: float = 0.0

var _frame_id_counter: int = 0
var _stream_config_generation: int = 0
var _agent_rd_generation: int = 0
var _stream_rd_generation: int = 0
var _shutting_down: bool = false

var _stream_jobs: Array[EncodeJob] = []
var _agent_jobs: Array[EncodeJob] = []
var _pending_captures: Array[Dictionary] = []

var _agent_view_config: Dictionary = _make_default_config()
var _human_peek_config: Dictionary = _make_default_config()
var _peek_active: bool = false

var _sub_viewport_3d: SubViewport = null
var _camera_3d: Camera3D = null
var _inherited_cull_mask: int = 0xFFFFF
var _has_inherited_cull_mask: bool = false
var _inherited_environment: Environment = null
var _inherited_attributes: CameraAttributes = null
var _last_auto_frame_bounds: Dictionary = {}
var _last_occlusion_status: Dictionary = {}
var _last_target_bone: String = ""
var _last_scene_instance_id: int = 0

var _sub_viewport_2d: SubViewport = null
var _camera_2d: Camera2D = null

var _agent_render_entry: Dictionary = {}
var _agent_rd_in_flight: bool = false
var _agent_rd_started_ms: int = 0
var _agent_main_rd_entry: Dictionary = {}
var _agent_main_rd_in_flight: bool = false
var _agent_main_rd_started_ms: int = 0
var _agent_main_rd_generation: int = 0

var _stream_vp_armed: bool = false
var _stream_vp_source: String = ""
var _stream_vp_size: Vector2i = Vector2i.ZERO
var _stream_vp_wait_frame: int = 0
var _stream_vp_generation: int = -1
var _stream_vp_armed_ms: int = 0
var _stream_vp_config: Dictionary = {}
var _stream_vp_pose: Dictionary = {}
var _stream_vp_render_pending: bool = false
var _stream_vp_target_post_draw: int = 0
var _stream_subviewport_renders: int = 0
var _stream_rd_in_flight: bool = false
var _stream_rd_started_ms: int = 0
var _stream_rd_source: String = ""


func _init(owner: Node, ws_server: WsServer) -> void:
	_owner = owner
	_ws_server = ws_server
	if not is_headless():
		if not RenderingServer.frame_post_draw.is_connected(_on_frame_post_draw):
			RenderingServer.frame_post_draw.connect(_on_frame_post_draw)
			_post_draw_connected = true


func set_sim_tick_provider(provider: Callable) -> void:
	_sim_tick_provider = provider


func set_pause_arbiter(arbiter: Object) -> void:
	_pause_arbiter = arbiter


func _get_sim_tick() -> int:
	if _sim_tick_provider.is_valid():
		return int(_sim_tick_provider.call())
	return Engine.get_physics_frames()


func _is_tree_paused() -> bool:
	if _owner != null and is_instance_valid(_owner):
		var tree: SceneTree = _owner.get_tree()
		if tree != null:
			return tree.paused
	return false


func _is_physics_interpolation_enabled() -> bool:
	if _owner != null and is_instance_valid(_owner):
		var tree: SceneTree = _owner.get_tree()
		if tree != null and "physics_interpolation" in tree:
			return bool(tree.get("physics_interpolation"))
	return false


func _build_capture_stamp(entry: Dictionary) -> Dictionary:
	var cur_sim: int = _get_sim_tick()
	var cur_eng: int = Engine.get_physics_frames()
	var req_sim: int = int(entry.get("requested_sim_tick", cur_sim))
	var guarantee: String = str(entry.get("sync_guarantee", "best_effort"))
	return {
		"sim_tick": cur_sim,
		"requested_sim_tick": req_sim,
		"captured_sim_tick": cur_sim,
		"engine_physics_tick": cur_eng,
		"physics_tick": cur_eng,
		"render_frame": Engine.get_frames_drawn(),
		"sync_guarantee": guarantee,
		"sim_paused": _is_tree_paused(),
		"physics_interpolation_enabled": _is_physics_interpolation_enabled(),
		"physics_interpolation_fraction": Engine.get_physics_interpolation_fraction(),
		"timestamp_ms": SessionDiscovery.now_ms(),
	}


func _release_entry_freeze_lock(entry: Dictionary) -> void:
	var lock_id: String = str(entry.get("freeze_lock_id", ""))
	if lock_id.is_empty():
		return
	entry["freeze_lock_id"] = ""
	if _pause_arbiter != null and _pause_arbiter.has_method("release_freeze_lock"):
		_pause_arbiter.call("release_freeze_lock", lock_id)


static func is_headless() -> bool:
	return DisplayServer.get_name() == "headless"


func is_stream_enabled() -> bool:
	return _stream_enabled


func is_peek_active() -> bool:
	return _peek_active


func get_stream_fps() -> int:
	return _stream_fps


func get_stream_quality() -> float:
	return _stream_quality


func get_stream_subviewport_renders() -> int:
	return _stream_subviewport_renders


func get_agent_view_config() -> Dictionary:
	return _public_config(_agent_view_config)


func get_human_peek_config() -> Dictionary:
	return _public_config(_human_peek_config)


func get_effective_stream_config() -> Dictionary:
	return _public_config(_get_effective_stream_config_ref())


func set_active_actions_provider(provider: Callable) -> void:
	_active_actions_provider = provider


func set_stream_enabled(
	enabled: bool,
	fps: int = DEFAULT_FPS,
	jpeg_quality: float = DEFAULT_JPEG_QUALITY
) -> void:
	_stream_fps = clampi(fps, MIN_FPS, MAX_FPS)
	_stream_quality = clampf(jpeg_quality, MIN_JPEG_QUALITY, MAX_JPEG_QUALITY)
	_stream_interval_ms = 1000.0 / float(_stream_fps)

	if not enabled or is_headless():
		_stream_enabled = false
		_next_stream_capture_ms_f = 0.0
		_fps_actual = 0.0
		_last_stream_sent_ms = 0
		_disarm_stream_viewport()
		if _agent_render_entry.is_empty():
			_set_all_subviewports_disabled()
		return

	_stream_enabled = true
	_next_stream_capture_ms_f = 0.0
	_last_stream_drawn_frame = -1
	_stream_subviewport_renders = 0


func set_agent_view_config(partial: Dictionary) -> Dictionary:
	var prev_source: String = str(_agent_view_config.get("view_source", "main"))
	var merge_res: Dictionary = _merge_view_config(_agent_view_config, partial)
	if not bool(merge_res.get("ok", false)):
		return merge_res

	var next_cfg: Dictionary = merge_res["config"] as Dictionary
	var next_source: String = str(next_cfg.get("view_source", "main"))
	var should_reset_3d: bool = bool(partial.get("reset", false)) or (
		next_source == "detached_3d" and prev_source != "detached_3d"
	)

	_agent_view_config = next_cfg

	if not _peek_active:
		_stream_config_generation += 1
		_disarm_stream_viewport()
		_last_stream_drawn_frame = -1
		_next_stream_capture_ms_f = 0.0
		if next_source == "detached_3d":
			if should_reset_3d:
				_capture_main_camera_inheritance()
			var vp3: SubViewport = _ensure_subviewport_3d(false)
			if vp3 != null:
				vp3.size = _resolve_detached_size(_agent_view_config)
				_apply_camera_3d_config(_agent_view_config, should_reset_3d)
			if not _stream_enabled and _agent_render_entry.is_empty():
				_disable_subviewport(_sub_viewport_3d)
		elif next_source == "detached_2d":
			var vp2: SubViewport = _ensure_subviewport_2d(false)
			if vp2 != null:
				vp2.size = _resolve_detached_size(_agent_view_config)
				_apply_camera_2d_config(_agent_view_config)
			if not _stream_enabled and _agent_render_entry.is_empty():
				_disable_subviewport(_sub_viewport_2d)
		elif _agent_render_entry.is_empty():
			_set_all_subviewports_disabled()
	else:
		# Human peek is active: only prepare inheritance metadata without altering the live stream SubViewport.
		if next_source == "detached_3d":
			if should_reset_3d:
				_capture_main_camera_inheritance()
			if _sub_viewport_3d == null and _ensure_subviewport_3d(false) != null:
				_disable_subviewport(_sub_viewport_3d)
		elif next_source == "detached_2d":
			if _sub_viewport_2d == null and _ensure_subviewport_2d(false) != null:
				_disable_subviewport(_sub_viewport_2d)

	return _build_view_state_response(should_reset_3d)


func set_peek_config(partial: Dictionary) -> Dictionary:
	var base: Dictionary = _human_peek_config if _peek_active else _agent_view_config
	var prev_source: String = str(base.get("view_source", "main"))
	var merge_res: Dictionary = _merge_view_config(base, partial)
	if not bool(merge_res.get("ok", false)):
		return merge_res

	var next_cfg: Dictionary = merge_res["config"] as Dictionary
	var next_source: String = str(next_cfg.get("view_source", "main"))
	var should_reset_3d: bool = bool(partial.get("reset", false)) or (
		next_source == "detached_3d" and prev_source != "detached_3d"
	)

	_human_peek_config = next_cfg
	_peek_active = true
	_stream_config_generation += 1
	_disarm_stream_viewport()
	_last_stream_drawn_frame = -1
	_next_stream_capture_ms_f = 0.0

	if _agent_render_entry.is_empty():
		if next_source == "detached_3d":
			if should_reset_3d:
				_capture_main_camera_inheritance()
			if _ensure_subviewport_3d(false) != null:
				_apply_camera_3d_config(_human_peek_config, should_reset_3d)
			if not _stream_enabled:
				_disable_subviewport(_sub_viewport_3d)
		elif next_source == "detached_2d":
			if _ensure_subviewport_2d(false) != null:
				_apply_camera_2d_config(_human_peek_config)
			if not _stream_enabled:
				_disable_subviewport(_sub_viewport_2d)
		else:
			_set_all_subviewports_disabled()

	return _build_view_state_response(should_reset_3d)


func clear_peek() -> Dictionary:
	_peek_active = false
	_stream_config_generation += 1
	_disarm_stream_viewport()
	_last_stream_drawn_frame = -1
	_next_stream_capture_ms_f = 0.0

	var target_source: String = str(_agent_view_config.get("view_source", "main"))
	if _agent_render_entry.is_empty():
		if target_source == "detached_3d":
			if _ensure_subviewport_3d(false) != null:
				_apply_camera_3d_config(_agent_view_config, false)
			if not _stream_enabled:
				_disable_subviewport(_sub_viewport_3d)
			_disable_subviewport(_sub_viewport_2d)
		elif target_source == "detached_2d":
			if _ensure_subviewport_2d(false) != null:
				_apply_camera_2d_config(_agent_view_config)
			if not _stream_enabled:
				_disable_subviewport(_sub_viewport_2d)
			_disable_subviewport(_sub_viewport_3d)
		else:
			_set_all_subviewports_disabled()

	return _build_view_state_response(false)


func on_client_disconnected() -> void:
	_agent_rd_generation += 1
	_agent_main_rd_generation += 1
	_stream_rd_generation += 1
	_stream_config_generation += 1
	_stream_enabled = false
	_peek_active = false
	_next_stream_capture_ms_f = 0.0
	_fps_actual = 0.0
	_last_stream_sent_ms = 0
	_last_stream_drawn_frame = -1
	for entry: Dictionary in _pending_captures:
		_release_entry_freeze_lock(entry)
	_pending_captures.clear()
	if not _agent_render_entry.is_empty():
		_release_entry_freeze_lock(_agent_render_entry)
	_agent_render_entry = {}
	_agent_rd_in_flight = false
	_agent_rd_started_ms = 0
	if not _agent_main_rd_entry.is_empty():
		_release_entry_freeze_lock(_agent_main_rd_entry)
	_agent_main_rd_entry = {}
	_agent_main_rd_in_flight = false
	_agent_main_rd_started_ms = 0
	_stream_rd_in_flight = false
	_stream_rd_started_ms = 0
	_stream_rd_source = ""
	_disarm_stream_viewport()
	_set_all_subviewports_disabled()


func disable_subviewports() -> void:
	_set_all_subviewports_disabled()


func capture_agent_frame(
	callback: Callable,
	view_override: Dictionary = {},
	jpeg_quality: float = DEFAULT_JPEG_QUALITY,
	capture_sync: String = "best_effort",
	already_frozen: bool = false
) -> void:
	if not callback.is_valid():
		return

	# Check headless first so RenderingServer.frame_post_draw is never touched.
	if is_headless():
		callback.call(false, {
			"code": ERR_HEADLESS_RENDERING,
			"message": "HEADLESS_RENDERING_UNAVAILABLE: Viewport capture is unavailable in headless mode",
			"data": {"code": "HEADLESS_RENDERING_UNAVAILABLE"},
		})
		return

	if _owner == null or not is_instance_valid(_owner):
		callback.call(false, {
			"code": ERR_CAPTURE_FAILED,
			"message": "CAPTURE_FAILED: View rig owner is unavailable",
			"data": {"code": "CAPTURE_FAILED"},
		})
		return

	var norm_sync: String = capture_sync.strip_edges().to_lower()
	if norm_sync.is_empty():
		norm_sync = "best_effort"
	if norm_sync != "exact_freeze" and norm_sync != "best_effort":
		callback.call(false, {
			"code": ERR_INVALID_VIEW_CONFIG,
			"message": "INVALID_VIEW_CONFIG: 'capture_sync' must be 'exact_freeze' or 'best_effort'",
			"data": {"code": "INVALID_VIEW_CONFIG"},
		})
		return

	var capture_cfg: Dictionary = _agent_view_config.duplicate(true)
	var reset_override: bool = false
	if not view_override.is_empty():
		var prev_source: String = str(capture_cfg.get("view_source", "main"))
		var merge_res: Dictionary = _merge_view_config(capture_cfg, view_override)
		if not bool(merge_res.get("ok", false)):
			var err_obj: Dictionary = merge_res.get("error", {}) as Dictionary
			callback.call(false, err_obj)
			return
		capture_cfg = merge_res["config"] as Dictionary
		var next_source: String = str(capture_cfg.get("view_source", "main"))
		reset_override = bool(view_override.get("reset", false)) or (
			next_source == "detached_3d" and prev_source != "detached_3d"
		)

	var clamped_quality: float = clampf(jpeg_quality, MIN_JPEG_QUALITY, MAX_JPEG_QUALITY)
	var current_drawn: int = Engine.get_frames_drawn()
	var target_size: Vector2i = _parse_config_target_size(capture_cfg)

	var freeze_lock_id: String = ""
	if norm_sync == "exact_freeze" and not already_frozen and _pause_arbiter != null and _pause_arbiter.has_method("acquire_freeze_lock"):
		freeze_lock_id = "view_exact_%d" % _next_freeze_lock_id
		_next_freeze_lock_id += 1
		_pause_arbiter.call("acquire_freeze_lock", freeze_lock_id)

	var req_sim_tick: int = _get_sim_tick()
	var guarantee: String = "exact" if (norm_sync == "exact_freeze" or already_frozen) else "best_effort"
	var entry: Dictionary = {
		"callback": callback,
		"quality": clamped_quality,
		"config": capture_cfg,
		"reset_3d": reset_override,
		"target_width": target_size.x,
		"target_height": target_size.y,
		"min_frame": maxi(MIN_WARMUP_FRAMES, current_drawn + 1),
		"target_post_draw": _post_draw_counter + 1,
		"started_ms": Time.get_ticks_msec(),
		"requested_sim_tick": req_sim_tick,
		"sync_guarantee": guarantee,
		"freeze_lock_id": freeze_lock_id,
	}

	var source: String = str(capture_cfg.get("view_source", "main"))
	if source != "main" and _agent_render_entry.is_empty() and not (_stream_rd_in_flight and _stream_rd_source == source):
		_arm_agent_detached_capture(entry, source, Time.get_ticks_msec())
	else:
		_pending_captures.append(entry)


func poll() -> void:
	var now_ms: int = Time.get_ticks_msec()
	_poll_stream_jobs(now_ms)
	_poll_agent_jobs()

	if is_headless():
		_fail_all_pending_headless()
		return

	_sync_scene_camera_inheritance()
	_maybe_force_draw_when_unfocused(now_ms)
	_poll_agent_render(now_ms)
	_poll_pending_captures(now_ms)
	_poll_stream_trigger(now_ms)


func shutdown() -> void:
	_shutting_down = true
	if _post_draw_connected and RenderingServer.frame_post_draw.is_connected(_on_frame_post_draw):
		RenderingServer.frame_post_draw.disconnect(_on_frame_post_draw)
	_post_draw_connected = false
	_agent_rd_generation += 1
	_agent_main_rd_generation += 1
	_stream_rd_generation += 1
	_stream_config_generation += 1
	_stream_enabled = false
	_peek_active = false
	_next_stream_capture_ms_f = 0.0
	_fps_actual = 0.0
	_last_stream_sent_ms = 0
	for entry: Dictionary in _pending_captures:
		_release_entry_freeze_lock(entry)
	_pending_captures.clear()
	if not _agent_render_entry.is_empty():
		_release_entry_freeze_lock(_agent_render_entry)
	_agent_render_entry = {}
	_agent_rd_in_flight = false
	_agent_rd_started_ms = 0
	if not _agent_main_rd_entry.is_empty():
		_release_entry_freeze_lock(_agent_main_rd_entry)
	_agent_main_rd_entry = {}
	_agent_main_rd_in_flight = false
	_agent_main_rd_started_ms = 0
	_stream_rd_in_flight = false
	_stream_rd_started_ms = 0
	_stream_rd_source = ""
	_disarm_stream_viewport()

	for s_job: EncodeJob in _stream_jobs:
		if s_job.task_id >= 0:
			WorkerThreadPool.wait_for_task_completion(s_job.task_id)
	_stream_jobs.clear()

	for job: EncodeJob in _agent_jobs:
		if job.task_id >= 0:
			WorkerThreadPool.wait_for_task_completion(job.task_id)
	_agent_jobs.clear()

	if _sub_viewport_3d != null and is_instance_valid(_sub_viewport_3d):
		_sub_viewport_3d.render_target_update_mode = SubViewport.UPDATE_DISABLED
		_sub_viewport_3d.queue_free()
	_sub_viewport_3d = null
	_camera_3d = null

	if _sub_viewport_2d != null and is_instance_valid(_sub_viewport_2d):
		_sub_viewport_2d.render_target_update_mode = SubViewport.UPDATE_DISABLED
		_sub_viewport_2d.queue_free()
	_sub_viewport_2d = null
	_camera_2d = null


static func build_gav1_packet(
	frame_id: int,
	timestamp_ms: int,
	physics_tick: int,
	width: int,
	height: int,
	meta: Dictionary,
	jpeg_bytes: PackedByteArray
) -> PackedByteArray:
	var meta_bytes: PackedByteArray = JSON.stringify(meta).to_utf8_buffer()
	if meta_bytes.is_empty():
		meta_bytes = "{}".to_utf8_buffer()

	var buf: StreamPeerBuffer = StreamPeerBuffer.new()
	buf.big_endian = false
	buf.put_u8(GAV1_MAGIC_G)
	buf.put_u8(GAV1_MAGIC_A)
	buf.put_u8(GAV1_MAGIC_V)
	buf.put_u8(GAV1_MAGIC_1)
	buf.put_u32(frame_id & 0xFFFFFFFF)
	buf.put_u64(timestamp_ms)
	buf.put_u64(physics_tick)
	buf.put_u16(clampi(width, 0, 65535))
	buf.put_u16(clampi(height, 0, 65535))
	buf.put_u32(meta_bytes.size())
	buf.put_data(meta_bytes)
	buf.put_data(jpeg_bytes)
	return buf.data_array


static func build_gav2_packet(
	req_id: int,
	slot_index: int,
	timestamp_ms: int,
	physics_tick: int,
	width: int,
	height: int,
	meta: Dictionary,
	jpeg_bytes: PackedByteArray
) -> PackedByteArray:
	var meta_bytes: PackedByteArray = JSON.stringify(meta).to_utf8_buffer()
	if meta_bytes.is_empty():
		meta_bytes = "{}".to_utf8_buffer()

	var buf: StreamPeerBuffer = StreamPeerBuffer.new()
	buf.big_endian = false
	buf.put_u8(GAV1_MAGIC_G)
	buf.put_u8(GAV1_MAGIC_A)
	buf.put_u8(GAV1_MAGIC_V)
	buf.put_u8(GAV2_MAGIC_2)
	buf.put_u32(req_id & 0xFFFFFFFF)
	buf.put_u32(slot_index & 0xFFFFFFFF)
	buf.put_u64(timestamp_ms)
	buf.put_u64(physics_tick)
	buf.put_u16(clampi(width, 0, 65535))
	buf.put_u16(clampi(height, 0, 65535))
	buf.put_u32(meta_bytes.size())
	buf.put_data(meta_bytes)
	buf.put_data(jpeg_bytes)
	return buf.data_array


static func _encode_job_worker(job: EncodeJob) -> void:
	var t0_usec: int = Time.get_ticks_usec()
	if job.image == null or job.image.is_empty():
		job.error_code = ERR_INVALID_DATA
		return

	var img: Image = job.image
	if job.swap_rb and img.get_format() == Image.FORMAT_RGBA8:
		var swapped: PackedByteArray = img.get_data()
		var nbytes: int = swapped.size()
		var px: int = 0
		while px + 3 < nbytes:
			var r_val: int = swapped[px]
			swapped[px] = swapped[px + 2]
			swapped[px + 2] = r_val
			px += 4
		img = Image.create_from_data(img.get_width(), img.get_height(), false, Image.FORMAT_RGBA8, swapped)

	if job.target_width > 0 and job.target_height > 0:
		if img.get_width() != job.target_width or img.get_height() != job.target_height:
			img.resize(job.target_width, job.target_height, Image.INTERPOLATE_BILINEAR)

	if job.is_hdr_linear and (img.get_format() == Image.FORMAT_RGBAH or img.get_format() == Image.FORMAT_RGBAF):
		img.linear_to_srgb()

	if img.get_format() != Image.FORMAT_RGB8:
		img.convert(Image.FORMAT_RGB8)

	var encoded: PackedByteArray = img.save_jpg_to_buffer(job.quality)
	if encoded.is_empty():
		job.error_code = ERR_CANT_CREATE
		job.image = null
		return

	job.width = img.get_width()
	job.height = img.get_height()
	job.result_buffer = encoded
	job.encode_ms = float(Time.get_ticks_usec() - t0_usec) / 1000.0
	job.error_code = OK
	job.image = null


func _poll_stream_jobs(now_ms: int) -> void:
	while not _stream_jobs.is_empty():
		var job: EncodeJob = _stream_jobs[0]
		if job.task_id >= 0 and not WorkerThreadPool.is_task_completed(job.task_id):
			return

		_stream_jobs.remove_at(0)
		if job.task_id >= 0:
			WorkerThreadPool.wait_for_task_completion(job.task_id)

		if not _stream_enabled or job.error_code != OK or job.result_buffer.is_empty():
			continue
		if job.config_generation != _stream_config_generation:
			continue
		if _ws_server == null or not _ws_server.can_send_frame():
			continue

		if _last_stream_sent_ms > 0 and now_ms > _last_stream_sent_ms:
			var delta_ms: float = float(now_ms - _last_stream_sent_ms)
			var instant_fps: float = 1000.0 / delta_ms
			if _fps_actual <= 0.0:
				_fps_actual = instant_fps
			else:
				_fps_actual = lerpf(_fps_actual, instant_fps, 0.25)
		_last_stream_sent_ms = now_ms

		job.meta["width"] = job.width
		job.meta["height"] = job.height
		job.meta["fps_actual"] = snappedf(_fps_actual, 0.1)

		var packet: PackedByteArray = build_gav1_packet(
			job.frame_id,
			job.timestamp_ms,
			job.physics_tick,
			job.width,
			job.height,
			job.meta,
			job.result_buffer
		)
		_ws_server.send_gav1_packet(packet)


func _poll_agent_jobs() -> void:
	var idx: int = _agent_jobs.size() - 1
	while idx >= 0:
		var job: EncodeJob = _agent_jobs[idx]
		if job.task_id >= 0 and not WorkerThreadPool.is_task_completed(job.task_id):
			idx -= 1
			continue

		_agent_jobs.remove_at(idx)
		if job.task_id >= 0:
			WorkerThreadPool.wait_for_task_completion(job.task_id)

		if job.callback.is_valid():
			if job.error_code == OK and not job.result_buffer.is_empty():
				job.meta["width"] = job.width
				job.meta["height"] = job.height
				var use_binary: bool = _ws_server != null and _ws_server.client_supports_binary_rpc()
				var payload: Dictionary = {
					"frame_id": job.frame_id,
					"width": job.width,
					"height": job.height,
					"timestamp_ms": job.timestamp_ms,
					"sim_tick": job.sim_tick,
					"requested_sim_tick": job.requested_sim_tick,
					"captured_sim_tick": job.captured_sim_tick,
					"engine_physics_tick": job.physics_tick,
					"physics_tick": job.physics_tick,
					"render_frame": job.render_frame,
					"sync_guarantee": job.sync_guarantee,
					"sim_paused": job.sim_paused,
					"paused": job.sim_paused,
					"physics_interpolation_enabled": job.physics_interpolation_enabled,
					"physics_interpolation_fraction": job.physics_interpolation_fraction,
					"meta": job.meta,
					"_timing": {
						"encode_ms": snappedf(job.encode_ms, 0.1),
						"readback_to_done_ms": snappedf(float(maxi(0, Time.get_ticks_msec() - job.created_ms)), 0.1),
					},
				}
				if use_binary:
					payload["jpeg_bytes"] = job.result_buffer
				else:
					payload["jpeg_base64"] = Marshalls.raw_to_base64(job.result_buffer)
				job.callback.call(true, payload)
			else:
				job.callback.call(false, {
					"code": ERR_CAPTURE_FAILED,
					"message": "CAPTURE_FAILED: Failed to encode JPEG frame",
					"data": {"code": "CAPTURE_FAILED", "error": job.error_code},
				})
		idx -= 1


func _on_frame_post_draw() -> void:
	if _shutting_down or is_headless():
		return
	_post_draw_counter += 1
	if _owner == null or not is_instance_valid(_owner):
		return

	# 1. Complete ready detached agent capture immediately after its render pass finishes.
	if not _agent_render_entry.is_empty() and not _agent_rd_in_flight:
		var source: String = str(_agent_render_entry.get("source", ""))
		var vp: SubViewport = _get_subviewport_for_source(source)
		if vp != null and is_instance_valid(vp):
			var target_pd: int = int(_agent_render_entry.get("target_post_draw", _post_draw_counter))
			if _post_draw_counter < target_pd:
				vp.render_target_update_mode = SubViewport.UPDATE_ONCE
			else:
				var expected_size: Vector2i = _agent_render_entry["expected_size"] as Vector2i
				var entry: Dictionary = _agent_render_entry
				entry["capture_stamp"] = _build_capture_stamp(entry)
				if not _try_start_rd_async_readback(vp, expected_size, true, entry):
					var img: Image = _read_viewport_image(vp)
					if img != null and not img.is_empty() and (
						expected_size == Vector2i.ZERO or (img.get_width() == expected_size.x and img.get_height() == expected_size.y)
					):
						_agent_render_entry = {}
						_restore_stream_viewport_after_agent(source)
						_release_entry_freeze_lock(entry)
						_finish_agent_capture_with_image(entry, img)

	# 2. Complete ready main-viewport agent captures right after main viewport finished drawing.
	if not _pending_captures.is_empty():
		var root_vp: Viewport = _get_root_viewport()
		if root_vp != null:
			var i: int = 0
			while i < _pending_captures.size():
				var p_entry: Dictionary = _pending_captures[i]
				var p_cfg: Dictionary = p_entry["config"] as Dictionary
				if str(p_cfg.get("view_source", "main")) != "main":
					i += 1
					continue
				var p_target_pd: int = int(p_entry.get("target_post_draw", _post_draw_counter))
				if _post_draw_counter < p_target_pd or Engine.get_frames_drawn() < MIN_WARMUP_FRAMES:
					i += 1
					continue
				if not _agent_main_rd_in_flight:
					p_entry["pose"] = _read_camera_pose_for_config(p_cfg)
					p_entry["capture_stamp"] = _build_capture_stamp(p_entry)
					if _try_start_rd_async_readback_main(root_vp, p_entry):
						_pending_captures.remove_at(i)
						continue
				var main_img: Image = _read_viewport_image(root_vp)
				if main_img != null and not main_img.is_empty():
					_pending_captures.remove_at(i)
					p_entry["pose"] = _read_camera_pose_for_config(p_cfg)
					p_entry["capture_stamp"] = _build_capture_stamp(p_entry)
					p_entry["readback_mode"] = "sync_texture"
					_release_entry_freeze_lock(p_entry)
					_finish_agent_capture_with_image(p_entry, main_img)
					continue
				i += 1

	# 3. Complete cadence-triggered detached SubViewport stream render right after draw.
	if _stream_enabled and _stream_vp_armed and _stream_vp_render_pending and not _stream_rd_in_flight:
		if _agent_render_entry.is_empty() and _stream_jobs.size() < MAX_STREAM_ENCODE_JOBS:
			var svp: SubViewport = _get_subviewport_for_source(_stream_vp_source)
			if svp != null and is_instance_valid(svp):
				if _post_draw_counter < _stream_vp_target_post_draw:
					svp.render_target_update_mode = SubViewport.UPDATE_ONCE
					_stream_subviewport_renders += 1
				else:
					_complete_detached_stream_readback(svp, Time.get_ticks_msec())


func _poll_agent_render(now_ms: int) -> void:
	if _agent_render_entry.is_empty():
		return

	if _agent_rd_in_flight:
		var rd_started_ms: int = int(_agent_render_entry["started_ms"])
		if (now_ms - _agent_rd_started_ms) >= CAPTURE_TIMEOUT_MS or (now_ms - rd_started_ms) >= CAPTURE_TIMEOUT_MS:
			_agent_rd_generation += 1
			_agent_rd_in_flight = false
			_agent_rd_started_ms = 0
			var timed_out_rd: Dictionary = _agent_render_entry
			var rd_source: String = str(timed_out_rd.get("source", ""))
			_agent_render_entry = {}
			_restore_stream_viewport_after_agent(rd_source)
			_fail_capture_entry(timed_out_rd, "CAPTURE_FAILED: Timed out waiting for async readback", _is_window_minimized())
		return

	var drawn_frames: int = Engine.get_frames_drawn()
	var minimized: bool = _is_window_minimized()
	var min_frame: int = int(_agent_render_entry["min_frame"])
	var started_ms: int = int(_agent_render_entry["started_ms"])
	var armed_ms: int = int(_agent_render_entry["armed_ms"])
	var expected_size: Vector2i = _agent_render_entry["expected_size"] as Vector2i
	var source: String = str(_agent_render_entry["source"])
	var vp: SubViewport = _get_subviewport_for_source(source)

	if vp == null or not is_instance_valid(vp):
		var fail_entry: Dictionary = _agent_render_entry
		_agent_render_entry = {}
		_restore_stream_viewport_after_agent(source)
		_fail_capture_entry(fail_entry, "CAPTURE_FAILED: Detached SubViewport became unavailable", minimized)
		return

	var ready_to_read: bool = (
		minimized and drawn_frames >= MIN_WARMUP_FRAMES and (now_ms - armed_ms) >= MINIMIZED_READBACK_DELAY_MS
	) or (not _post_draw_connected and drawn_frames >= min_frame)
	if ready_to_read:
		var entry: Dictionary = _agent_render_entry
		entry["capture_stamp"] = _build_capture_stamp(entry)
		if _try_start_rd_async_readback(vp, expected_size, true, entry):
			return
		var img: Image = _read_viewport_image(vp)
		if img != null and not img.is_empty() and (
			expected_size == Vector2i.ZERO or (img.get_width() == expected_size.x and img.get_height() == expected_size.y)
		):
			_agent_render_entry = {}
			_restore_stream_viewport_after_agent(source)
			_release_entry_freeze_lock(entry)
			_finish_agent_capture_with_image(entry, img)
			return

	if (now_ms - started_ms) >= CAPTURE_TIMEOUT_MS:
		var timed_out: Dictionary = _agent_render_entry
		_agent_render_entry = {}
		_restore_stream_viewport_after_agent(source)
		_fail_capture_entry(timed_out, "CAPTURE_FAILED: Timed out waiting for detached viewport frame", minimized)


func _poll_pending_captures(now_ms: int) -> void:
	if _agent_main_rd_in_flight:
		var main_started_ms: int = int(_agent_main_rd_entry.get("started_ms", _agent_main_rd_started_ms))
		if (now_ms - _agent_main_rd_started_ms) >= CAPTURE_TIMEOUT_MS or (now_ms - main_started_ms) >= CAPTURE_TIMEOUT_MS:
			_agent_main_rd_generation += 1
			_agent_main_rd_in_flight = false
			_agent_main_rd_started_ms = 0
			var timed_out_main: Dictionary = _agent_main_rd_entry
			_agent_main_rd_entry = {}
			_fail_capture_entry(timed_out_main, "CAPTURE_FAILED: Timed out waiting for main async readback", _is_window_minimized())

	if _pending_captures.is_empty():
		return

	var drawn_frames: int = Engine.get_frames_drawn()
	var minimized: bool = _is_window_minimized()
	var i: int = 0
	while i < _pending_captures.size():
		var entry: Dictionary = _pending_captures[i]
		var started_ms: int = int(entry["started_ms"])
		var elapsed_ms: int = now_ms - started_ms
		var cfg: Dictionary = entry["config"] as Dictionary
		var source: String = str(cfg.get("view_source", "main"))

		if source == "main":
			var min_frame: int = int(entry["min_frame"])
			var ready_to_try: bool = (
				minimized and drawn_frames >= MIN_WARMUP_FRAMES and elapsed_ms >= MINIMIZED_READBACK_DELAY_MS
			) or (not _post_draw_connected and drawn_frames >= min_frame)
			if ready_to_try:
				var root_vp: Viewport = _get_root_viewport()
				if root_vp != null:
					if not _agent_main_rd_in_flight:
						entry["pose"] = _read_camera_pose_for_config(cfg)
						entry["capture_stamp"] = _build_capture_stamp(entry)
						if _try_start_rd_async_readback_main(root_vp, entry):
							_pending_captures.remove_at(i)
							continue
					var main_img: Image = _read_viewport_image(root_vp)
					if main_img != null and not main_img.is_empty():
						_pending_captures.remove_at(i)
						entry["pose"] = _read_camera_pose_for_config(cfg)
						entry["capture_stamp"] = _build_capture_stamp(entry)
						entry["readback_mode"] = "sync_texture"
						_release_entry_freeze_lock(entry)
						_finish_agent_capture_with_image(entry, main_img)
						continue
		else:
			if _agent_render_entry.is_empty():
				if _stream_rd_in_flight and _stream_rd_source == source:
					if elapsed_ms >= CAPTURE_TIMEOUT_MS:
						_pending_captures.remove_at(i)
						_fail_capture_entry(entry, "CAPTURE_FAILED: Timed out waiting for stream readback", minimized)
						continue
					i += 1
					continue
				_pending_captures.remove_at(i)
				_arm_agent_detached_capture(entry, source, now_ms)
				continue

		if elapsed_ms >= CAPTURE_TIMEOUT_MS:
			_pending_captures.remove_at(i)
			_fail_capture_entry(entry, "CAPTURE_FAILED: Timed out waiting for viewport frame", minimized)
			continue
		i += 1


func _arm_agent_detached_capture(entry: Dictionary, source: String, now_ms: int) -> void:
	var cfg: Dictionary = entry["config"] as Dictionary
	var reset_3d: bool = bool(entry.get("reset_3d", false))
	var target_size: Vector2i = _resolve_detached_size(cfg)

	# Pause stream updates on this SubViewport while rendering off-stream for the agent.
	if _stream_vp_source == source:
		_disarm_stream_viewport()

	var created: bool = false
	var vp: SubViewport = null
	if source == "detached_3d":
		created = (_sub_viewport_3d == null or not is_instance_valid(_sub_viewport_3d))
		if reset_3d or created:
			_capture_main_camera_inheritance()
		vp = _ensure_subviewport_3d(false)
	else:
		created = (_sub_viewport_2d == null or not is_instance_valid(_sub_viewport_2d))
		vp = _ensure_subviewport_2d(false)

	if vp == null:
		_fail_capture_entry(entry, "CAPTURE_FAILED: Could not allocate detached SubViewport", _is_window_minimized())
		return

	var size_changed: bool = vp.size != target_size
	if size_changed:
		vp.size = target_size

	if source == "detached_3d":
		_apply_camera_3d_config(cfg, reset_3d or created)
	else:
		_apply_camera_2d_config(cfg)

	vp.render_target_update_mode = SubViewport.UPDATE_ONCE
	var warmup: int = 2 if (created or size_changed) else 1
	entry["source"] = source
	entry["expected_size"] = target_size
	entry["armed_ms"] = now_ms
	entry["min_frame"] = maxi(MIN_WARMUP_FRAMES, Engine.get_frames_drawn() + warmup)
	entry["target_post_draw"] = _post_draw_counter + warmup
	entry["pose"] = _read_camera_pose_for_config(cfg)
	entry["target_width"] = target_size.x
	entry["target_height"] = target_size.y
	_agent_render_entry = entry


func _restore_stream_viewport_after_agent(agent_source: String) -> void:
	var stream_cfg: Dictionary = _get_effective_stream_config_ref()
	var stream_source: String = str(stream_cfg.get("view_source", "main"))
	if not _stream_enabled or stream_source != agent_source:
		_disable_subviewport(_get_subviewport_for_source(agent_source))
		return
	_arm_stream_viewport(stream_cfg, stream_source, Time.get_ticks_msec())


func _poll_stream_rd_timeout(now_ms: int) -> void:
	if not _stream_rd_in_flight:
		return
	if (now_ms - _stream_rd_started_ms) >= CAPTURE_TIMEOUT_MS:
		_stream_rd_generation += 1
		_stream_rd_in_flight = false
		_stream_rd_started_ms = 0
		_stream_rd_source = ""
		_disarm_stream_viewport()


func _is_stream_cadence_due(now_ms: int) -> bool:
	if _stream_fps >= MAX_FPS:
		return true
	if _next_stream_capture_ms_f <= 0.0:
		return true
	return (float(now_ms) + TIMER_PHASE_TOLERANCE_MS) >= _next_stream_capture_ms_f


func _advance_stream_cadence(now_ms: int) -> void:
	if _stream_fps >= MAX_FPS:
		_next_stream_capture_ms_f = 0.0
		return
	var now_f: float = float(now_ms)
	if _next_stream_capture_ms_f <= 0.0 or (now_f - _next_stream_capture_ms_f) > _stream_interval_ms:
		_next_stream_capture_ms_f = now_f + _stream_interval_ms
	else:
		_next_stream_capture_ms_f += _stream_interval_ms


func _poll_stream_trigger(now_ms: int) -> void:
	_poll_stream_rd_timeout(now_ms)
	if not _stream_enabled:
		return
	if _stream_jobs.size() >= MAX_STREAM_ENCODE_JOBS or _stream_rd_in_flight:
		return
	if _ws_server == null or not _ws_server.can_send_frame():
		return

	var cfg: Dictionary = _get_effective_stream_config_ref()
	var source: String = str(cfg.get("view_source", "main"))

	if source == "main":
		if _agent_render_entry.is_empty():
			_set_all_subviewports_disabled()
		if not _is_stream_cadence_due(now_ms):
			return
		var drawn_frames: int = Engine.get_frames_drawn()
		if drawn_frames < MIN_WARMUP_FRAMES:
			return
		if drawn_frames == _last_stream_drawn_frame and not _is_window_minimized():
			return

		var root_vp: Viewport = _get_root_viewport()
		if root_vp == null:
			return
		var pose: Dictionary = _read_camera_pose_for_config(cfg)
		if _try_start_rd_async_readback(
			root_vp,
			Vector2i.ZERO,
			false,
			{},
			"main",
			cfg.duplicate(true),
			pose,
			_stream_config_generation,
			Vector2i.ZERO
		):
			_last_stream_drawn_frame = drawn_frames
			_advance_stream_cadence(now_ms)
			return
		var img: Image = _read_viewport_image(root_vp)
		if img == null or img.is_empty():
			return

		var target_size: Vector2i = _resolve_main_stream_target_size(cfg, img.get_width(), img.get_height())
		_submit_stream_encode_job(img, cfg, pose, target_size, _stream_config_generation, now_ms, drawn_frames)
		return

	# Detached 3D or 2D stream: never touch the SubViewport while an agent capture owns it.
	if not _agent_render_entry.is_empty() and str(_agent_render_entry.get("source", "")) == source:
		return

	if not _stream_vp_armed or _stream_vp_source != source or _stream_vp_generation != _stream_config_generation:
		_arm_stream_viewport(cfg, source, now_ms)
		return

	var vp: SubViewport = _get_subviewport_for_source(source)
	if vp == null or not is_instance_valid(vp):
		_disarm_stream_viewport()
		return

	var current_drawn: int = Engine.get_frames_drawn()
	var minimized: bool = _is_window_minimized()

	if _stream_vp_render_pending:
		var fallback_ready: bool = (
			minimized and current_drawn >= MIN_WARMUP_FRAMES and (now_ms - _stream_vp_armed_ms) >= MINIMIZED_READBACK_DELAY_MS
		) or (not _post_draw_connected and current_drawn >= _stream_vp_wait_frame)
		if fallback_ready:
			_complete_detached_stream_readback(vp, now_ms)
		elif (now_ms - _stream_vp_armed_ms) >= CAPTURE_TIMEOUT_MS:
			_stream_vp_render_pending = false
		return

	if not _is_stream_cadence_due(now_ms):
		return

	# Cadence is due: sync detached camera pose and trigger exactly one SubViewport render.
	if source == "detached_3d":
		_apply_camera_3d_config(cfg, false)
	else:
		_apply_camera_2d_config(cfg)

	vp.render_target_update_mode = SubViewport.UPDATE_ONCE
	_stream_subviewport_renders += 1
	_stream_vp_render_pending = true
	_stream_vp_target_post_draw = _post_draw_counter + 1
	_stream_vp_wait_frame = maxi(MIN_WARMUP_FRAMES, current_drawn + 1)
	_stream_vp_armed_ms = now_ms
	_stream_vp_config = cfg.duplicate(true)
	_stream_vp_pose = _read_camera_pose_for_config(cfg)


func _complete_detached_stream_readback(vp: SubViewport, now_ms: int) -> void:
	_stream_vp_render_pending = false
	var current_drawn: int = Engine.get_frames_drawn()
	var live_cfg: Dictionary = _stream_vp_config if not _stream_vp_config.is_empty() else _get_effective_stream_config_ref().duplicate(true)
	var live_pose: Dictionary = _stream_vp_pose if not _stream_vp_pose.is_empty() else _read_camera_pose_for_config(live_cfg)
	if _try_start_rd_async_readback(
		vp,
		_stream_vp_size,
		false,
		{},
		_stream_vp_source,
		live_cfg,
		live_pose,
		_stream_vp_generation,
		_stream_vp_size
	):
		_last_stream_drawn_frame = current_drawn
		_advance_stream_cadence(now_ms)
		return

	var vp_img: Image = _read_viewport_image(vp)
	if vp_img == null or vp_img.is_empty():
		return
	if vp_img.get_width() != _stream_vp_size.x or vp_img.get_height() != _stream_vp_size.y:
		return

	_submit_stream_encode_job(vp_img, live_cfg, live_pose, _stream_vp_size, _stream_vp_generation, now_ms, current_drawn)


func _arm_stream_viewport(cfg: Dictionary, source: String, now_ms: int) -> void:
	var target_size: Vector2i = _resolve_detached_size(cfg)
	var created: bool = false
	var vp: SubViewport = null
	if source == "detached_3d":
		_disable_subviewport(_sub_viewport_2d)
		created = (_sub_viewport_3d == null or not is_instance_valid(_sub_viewport_3d))
		if created:
			_capture_main_camera_inheritance()
		vp = _ensure_subviewport_3d(false)
	else:
		_disable_subviewport(_sub_viewport_3d)
		created = (_sub_viewport_2d == null or not is_instance_valid(_sub_viewport_2d))
		vp = _ensure_subviewport_2d(false)

	if vp == null:
		return

	var size_changed: bool = vp.size != target_size
	if size_changed:
		vp.size = target_size

	if source == "detached_3d":
		_apply_camera_3d_config(cfg, created)
	else:
		_apply_camera_2d_config(cfg)

	# Cadence-driven UPDATE_ONCE avoids rendering SubViewport on every uncapped game frame.
	vp.render_target_update_mode = SubViewport.UPDATE_ONCE
	_stream_subviewport_renders += 1
	var warmup: int = 2 if (created or size_changed) else 1
	_stream_vp_armed = true
	_stream_vp_render_pending = true
	_stream_vp_target_post_draw = _post_draw_counter + warmup
	_stream_vp_source = source
	_stream_vp_size = target_size
	_stream_vp_wait_frame = maxi(MIN_WARMUP_FRAMES, Engine.get_frames_drawn() + warmup)
	_stream_vp_generation = _stream_config_generation
	_stream_vp_armed_ms = now_ms
	_stream_vp_config = cfg.duplicate(true)
	_stream_vp_pose = _read_camera_pose_for_config(cfg)


func _disarm_stream_viewport() -> void:
	_stream_vp_armed = false
	_stream_vp_render_pending = false
	_stream_vp_target_post_draw = 0
	_stream_vp_source = ""
	_stream_vp_size = Vector2i.ZERO
	_stream_vp_wait_frame = 0
	_stream_vp_generation = -1
	_stream_vp_armed_ms = 0
	_stream_vp_config = {}
	_stream_vp_pose = {}


func _submit_stream_encode_job(
	img: Image,
	cfg: Dictionary,
	pose: Dictionary,
	target_size: Vector2i,
	config_generation: int,
	now_ms: int,
	drawn_frames: int
) -> void:
	var job: EncodeJob = _create_encode_job(
		img,
		_stream_quality,
		target_size.x,
		target_size.y,
		cfg,
		pose,
		config_generation,
		Callable()
	)
	if job == null:
		return
	_stream_jobs.append(job)
	_last_stream_drawn_frame = drawn_frames
	_advance_stream_cadence(now_ms)


func _finish_agent_capture_with_image(entry: Dictionary, img: Image) -> void:
	var cb: Callable = entry["callback"] as Callable
	var cfg: Dictionary = entry["config"] as Dictionary
	var pose: Dictionary = entry.get("pose", {}) as Dictionary
	var stamp: Dictionary = entry.get("capture_stamp", {}) as Dictionary
	var job: EncodeJob = _create_encode_job(
		img,
		float(entry["quality"]),
		int(entry["target_width"]),
		int(entry["target_height"]),
		cfg,
		pose,
		0,
		cb,
		stamp,
		bool(entry.get("swap_rb", false)),
		bool(entry.get("is_hdr_linear", false)),
		str(entry.get("readback_mode", "sync_texture"))
	)
	if job != null:
		_agent_jobs.append(job)


func _fail_capture_entry(entry: Dictionary, message: String, minimized: bool) -> void:
	_release_entry_freeze_lock(entry)
	var fail_cb: Callable = entry.get("callback", Callable()) as Callable
	if fail_cb.is_valid():
		fail_cb.call(false, {
			"code": ERR_CAPTURE_FAILED,
			"message": message,
			"data": {"code": "CAPTURE_FAILED", "window_minimized": minimized},
		})


func _create_encode_job(
	img: Image,
	quality: float,
	target_width: int,
	target_height: int,
	cfg: Dictionary,
	pose: Dictionary,
	config_generation: int,
	callback: Callable,
	capture_stamp: Dictionary = {},
	swap_rb: bool = false,
	is_hdr_linear: bool = false,
	readback_mode: String = "sync_texture"
) -> EncodeJob:
	_frame_id_counter = (_frame_id_counter + 1) & 0xFFFFFFFF
	var job: EncodeJob = EncodeJob.new()
	job.image = img
	job.quality = quality
	job.target_width = target_width
	job.target_height = target_height
	job.frame_id = _frame_id_counter
	job.created_ms = Time.get_ticks_msec()
	var cur_sim: int = _get_sim_tick()
	var cur_eng: int = Engine.get_physics_frames()
	var cur_paused: bool = _is_tree_paused()
	job.timestamp_ms = int(capture_stamp.get("timestamp_ms", SessionDiscovery.now_ms()))
	job.physics_tick = int(capture_stamp.get("engine_physics_tick", cur_eng))
	job.sim_tick = int(capture_stamp.get("sim_tick", cur_sim))
	job.requested_sim_tick = int(capture_stamp.get("requested_sim_tick", job.sim_tick))
	job.captured_sim_tick = int(capture_stamp.get("captured_sim_tick", job.sim_tick))
	job.render_frame = int(capture_stamp.get("render_frame", Engine.get_frames_drawn()))
	job.sync_guarantee = str(capture_stamp.get("sync_guarantee", "best_effort"))
	job.sim_paused = bool(capture_stamp.get("sim_paused", cur_paused))
	job.physics_interpolation_enabled = bool(capture_stamp.get("physics_interpolation_enabled", _is_physics_interpolation_enabled()))
	job.physics_interpolation_fraction = float(capture_stamp.get("physics_interpolation_fraction", Engine.get_physics_interpolation_fraction()))
	job.config_generation = config_generation
	job.swap_rb = swap_rb
	job.is_hdr_linear = is_hdr_linear
	job.readback_mode = readback_mode
	job.callback = callback
	job.meta = _build_meta(img.get_width(), img.get_height(), cfg, pose, job)

	var task_id: int = WorkerThreadPool.add_task(
		_encode_job_worker.bind(job),
		false,
		"livemcp_jpeg_encode"
	)
	if task_id < 0:
		if callback.is_valid():
			callback.call(false, {
				"code": ERR_CAPTURE_FAILED,
				"message": "CAPTURE_FAILED: Could not schedule JPEG encode task",
				"data": {"code": "CAPTURE_FAILED"},
			})
		return null

	job.task_id = task_id
	return job


func _try_start_rd_async_readback_main(vp: Viewport, entry: Dictionary) -> bool:
	var rd: RenderingDevice = RenderingServer.get_rendering_device()
	if rd == null:
		return false
	var tex_rid: RID = RenderingServer.viewport_get_texture(vp.get_viewport_rid())
	if not tex_rid.is_valid():
		return false
	var rd_tex: RID = RenderingServer.texture_get_rd_texture(tex_rid)
	if not rd_tex.is_valid():
		return false
	var rd_fmt: RDTextureFormat = rd.texture_get_format(rd_tex)
	if rd_fmt == null:
		return false
	var img_fmt: Image.Format = _map_rd_format_to_image_format(rd_fmt.format)
	if img_fmt == Image.FORMAT_MAX:
		return false
	var width: int = int(rd_fmt.width)
	var height: int = int(rd_fmt.height)
	var bytes_per_pixel: int = _bytes_per_pixel(img_fmt)
	if bytes_per_pixel <= 0 or width <= 0 or height <= 0:
		return false
	var expected_bytes: int = width * height * bytes_per_pixel
	var is_bgra: bool = _is_rd_format_bgra(rd_fmt.format)
	var is_hdr: bool = _is_rd_format_hdr_linear(rd_fmt.format)

	var req_gen: int = _agent_main_rd_generation
	_agent_main_rd_in_flight = true
	_agent_main_rd_started_ms = Time.get_ticks_msec()
	_agent_main_rd_entry = entry
	entry["swap_rb"] = is_bgra
	entry["is_hdr_linear"] = is_hdr
	entry["readback_mode"] = "rd_async"

	var err_m: Error = rd.texture_get_data_async(
		rd_tex,
		0,
		func(raw_data: PackedByteArray) -> void:
			if _shutting_down or req_gen != _agent_main_rd_generation:
				return
			_agent_main_rd_in_flight = false
			_agent_main_rd_started_ms = 0
			_agent_main_rd_entry = {}
			_release_entry_freeze_lock(entry)
			if raw_data.size() != expected_bytes:
				_fail_capture_entry(entry, "CAPTURE_FAILED: Main async readback size mismatch", _is_window_minimized())
				return
			var img_m: Image = Image.create_from_data(width, height, false, img_fmt, raw_data)
			if img_m == null or img_m.is_empty():
				_fail_capture_entry(entry, "CAPTURE_FAILED: Main async readback produced empty image", _is_window_minimized())
				return
			_finish_agent_capture_with_image(entry, img_m)
	)
	if err_m != OK:
		_agent_main_rd_in_flight = false
		_agent_main_rd_started_ms = 0
		_agent_main_rd_entry = {}
		entry["readback_mode"] = "sync_texture"
		return false
	return true


func _try_start_rd_async_readback(
	vp: Viewport,
	expected_size: Vector2i,
	is_agent: bool,
	agent_entry: Dictionary,
	stream_source: String = "",
	stream_cfg: Dictionary = {},
	stream_pose: Dictionary = {},
	stream_gen: int = -1,
	stream_target_size: Vector2i = Vector2i.ZERO
) -> bool:
	var rd: RenderingDevice = RenderingServer.get_rendering_device()
	if rd == null:
		return false

	var tex_rid: RID = RenderingServer.viewport_get_texture(vp.get_viewport_rid())
	if not tex_rid.is_valid():
		return false
	var rd_tex: RID = RenderingServer.texture_get_rd_texture(tex_rid)
	if not rd_tex.is_valid():
		return false
	var rd_fmt: RDTextureFormat = rd.texture_get_format(rd_tex)
	if rd_fmt == null:
		return false
	var img_fmt: Image.Format = _map_rd_format_to_image_format(rd_fmt.format)
	if img_fmt == Image.FORMAT_MAX:
		return false
	var width: int = int(rd_fmt.width)
	var height: int = int(rd_fmt.height)
	if expected_size != Vector2i.ZERO and (width != expected_size.x or height != expected_size.y):
		return false
	var bytes_per_pixel: int = _bytes_per_pixel(img_fmt)
	if bytes_per_pixel <= 0:
		return false
	var expected_bytes: int = width * height * bytes_per_pixel
	var is_bgra: bool = _is_rd_format_bgra(rd_fmt.format)
	var is_hdr: bool = _is_rd_format_hdr_linear(rd_fmt.format)

	if is_agent:
		var req_agent_gen: int = _agent_rd_generation
		_agent_rd_in_flight = true
		_agent_rd_started_ms = Time.get_ticks_msec()
		var agent_source: String = str(agent_entry.get("source", ""))
		agent_entry["swap_rb"] = is_bgra
		agent_entry["is_hdr_linear"] = is_hdr
		agent_entry["readback_mode"] = "rd_async"
		var err_a: Error = rd.texture_get_data_async(
			rd_tex,
			0,
			func(raw_data: PackedByteArray) -> void:
				if _shutting_down or req_agent_gen != _agent_rd_generation:
					return
				_agent_rd_in_flight = false
				_agent_rd_started_ms = 0
				_agent_render_entry = {}
				_restore_stream_viewport_after_agent(agent_source)
				_release_entry_freeze_lock(agent_entry)
				if raw_data.size() != expected_bytes:
					_fail_capture_entry(agent_entry, "CAPTURE_FAILED: Async readback size mismatch", _is_window_minimized())
					return
				var img_a: Image = Image.create_from_data(width, height, false, img_fmt, raw_data)
				if img_a == null or img_a.is_empty():
					_fail_capture_entry(agent_entry, "CAPTURE_FAILED: Async readback produced empty image", _is_window_minimized())
					return
				_finish_agent_capture_with_image(agent_entry, img_a)
		)
		if err_a != OK:
			_agent_rd_in_flight = false
			_agent_rd_started_ms = 0
			agent_entry["readback_mode"] = "sync_texture"
			return false
		return true

	var req_stream_gen: int = _stream_rd_generation
	_stream_rd_in_flight = true
	_stream_rd_started_ms = Time.get_ticks_msec()
	var effective_source: String = stream_source if not stream_source.is_empty() else _stream_vp_source
	_stream_rd_source = effective_source
	var armed_cfg: Dictionary = stream_cfg if not stream_cfg.is_empty() else _stream_vp_config
	var armed_pose: Dictionary = stream_pose if not stream_pose.is_empty() else _stream_vp_pose
	var armed_gen: int = stream_gen if stream_gen >= 0 else _stream_vp_generation
	var armed_size: Vector2i = stream_target_size
	if armed_size == Vector2i.ZERO:
		if effective_source == "main":
			armed_size = _resolve_main_stream_target_size(armed_cfg, width, height)
		else:
			armed_size = _stream_vp_size
	var stream_stamp: Dictionary = _build_capture_stamp({"sync_guarantee": "best_effort"})
	var err_s: Error = rd.texture_get_data_async(
		rd_tex,
		0,
		func(raw_data: PackedByteArray) -> void:
			if _shutting_down or req_stream_gen != _stream_rd_generation:
				return
			_stream_rd_in_flight = false
			_stream_rd_started_ms = 0
			_stream_rd_source = ""
			if not _stream_enabled or armed_gen != _stream_config_generation:
				return
			if raw_data.size() != expected_bytes:
				return
			var img_s: Image = Image.create_from_data(width, height, false, img_fmt, raw_data)
			if img_s == null or img_s.is_empty():
				return
			var job_s: EncodeJob = _create_encode_job(
				img_s,
				_stream_quality,
				armed_size.x,
				armed_size.y,
				armed_cfg,
				armed_pose,
				armed_gen,
				Callable(),
				stream_stamp,
				is_bgra,
				is_hdr,
				"rd_async"
			)
			if job_s != null:
				_stream_jobs.append(job_s)
	)
	if err_s != OK:
		_stream_rd_in_flight = false
		_stream_rd_started_ms = 0
		_stream_rd_source = ""
		return false
	return true


static func _map_rd_format_to_image_format(rd_format: RenderingDevice.DataFormat) -> Image.Format:
	match rd_format:
		RenderingDevice.DATA_FORMAT_R8G8B8A8_UNORM, RenderingDevice.DATA_FORMAT_R8G8B8A8_SRGB:
			return Image.FORMAT_RGBA8
		RenderingDevice.DATA_FORMAT_B8G8R8A8_UNORM, RenderingDevice.DATA_FORMAT_B8G8R8A8_SRGB:
			return Image.FORMAT_RGBA8
		RenderingDevice.DATA_FORMAT_R8G8B8_UNORM, RenderingDevice.DATA_FORMAT_R8G8B8_SRGB:
			return Image.FORMAT_RGB8
		RenderingDevice.DATA_FORMAT_R16G16B16A16_SFLOAT:
			return Image.FORMAT_RGBAH
		RenderingDevice.DATA_FORMAT_R32G32B32A32_SFLOAT:
			return Image.FORMAT_RGBAF
		_:
			return Image.FORMAT_MAX


static func _is_rd_format_bgra(rd_format: RenderingDevice.DataFormat) -> bool:
	return rd_format == RenderingDevice.DATA_FORMAT_B8G8R8A8_UNORM or rd_format == RenderingDevice.DATA_FORMAT_B8G8R8A8_SRGB


static func _is_rd_format_hdr_linear(rd_format: RenderingDevice.DataFormat) -> bool:
	return rd_format == RenderingDevice.DATA_FORMAT_R16G16B16A16_SFLOAT or rd_format == RenderingDevice.DATA_FORMAT_R32G32B32A32_SFLOAT


static func _bytes_per_pixel(img_format: Image.Format) -> int:
	match img_format:
		Image.FORMAT_RGB8:
			return 3
		Image.FORMAT_RGBA8:
			return 4
		Image.FORMAT_RGBAH:
			return 8
		Image.FORMAT_RGBAF:
			return 16
		_:
			return 0


func _read_viewport_image(viewport: Viewport) -> Image:
	if viewport == null or not is_instance_valid(viewport):
		return null
	var tex: ViewportTexture = viewport.get_texture()
	if tex == null:
		return null
	return tex.get_image()


func _maybe_force_draw_when_unfocused(now_ms: int) -> void:
	if not _stream_enabled:
		return
	var enabled: bool = bool(ProjectSettings.get_setting("godot_livemcp/capture/force_draw_when_unfocused", false))
	if not enabled:
		return
	if DisplayServer.window_can_draw():
		return
	if (now_ms - _last_force_draw_ms) < FORCE_DRAW_INTERVAL_MS:
		return
	_last_force_draw_ms = now_ms
	if RenderingServer.has_changed():
		RenderingServer.force_draw()


func _get_root_viewport() -> Viewport:
	if _owner == null or not is_instance_valid(_owner):
		return null
	var tree: SceneTree = _owner.get_tree()
	if tree != null:
		return tree.root
	return _owner.get_viewport()


func _get_main_camera_3d() -> Camera3D:
	var root_vp: Viewport = _get_root_viewport()
	if root_vp == null:
		return null
	return root_vp.get_camera_3d()


func _sync_scene_camera_inheritance() -> void:
	if _owner == null or not is_instance_valid(_owner):
		return
	var tree: SceneTree = _owner.get_tree()
	if tree == null or tree.current_scene == null or not is_instance_valid(tree.current_scene):
		return
	var cur_id: int = tree.current_scene.get_instance_id()
	if cur_id != 0 and cur_id != _last_scene_instance_id:
		_last_scene_instance_id = cur_id
		refresh_main_camera_inheritance()


func refresh_main_camera_inheritance() -> void:
	_capture_main_camera_inheritance()
	if _camera_3d != null and is_instance_valid(_camera_3d):
		_camera_3d.environment = _inherited_environment
		_camera_3d.attributes = _inherited_attributes
		if _has_inherited_cull_mask:
			_camera_3d.cull_mask = _inherited_cull_mask


func _capture_main_camera_inheritance() -> void:
	var main_cam: Camera3D = _get_main_camera_3d()
	if main_cam == null:
		return
	_inherited_cull_mask = main_cam.cull_mask
	_has_inherited_cull_mask = true
	_inherited_environment = main_cam.environment
	_inherited_attributes = main_cam.attributes


func _ensure_subviewport_3d(enable_once: bool) -> SubViewport:
	if _sub_viewport_3d != null and is_instance_valid(_sub_viewport_3d):
		if enable_once:
			_sub_viewport_3d.render_target_update_mode = SubViewport.UPDATE_ONCE
		return _sub_viewport_3d
	if _owner == null or not is_instance_valid(_owner):
		return null
	var root_vp: Viewport = _get_root_viewport()
	if root_vp == null:
		return null

	_capture_main_camera_inheritance()

	var vp: SubViewport = SubViewport.new()
	vp.name = "LiveMCPSubViewport3D"
	vp.world_3d = root_vp.world_3d
	vp.size = Vector2i(DEFAULT_DETACHED_WIDTH, DEFAULT_DETACHED_HEIGHT)
	vp.handle_input_locally = false
	vp.gui_disable_input = true
	vp.audio_listener_enable_2d = false
	vp.audio_listener_enable_3d = false
	vp.render_target_update_mode = SubViewport.UPDATE_ONCE if enable_once else SubViewport.UPDATE_DISABLED
	_owner.add_child(vp)

	var cam: Camera3D = Camera3D.new()
	cam.name = "LiveMCPDetachedCamera3D"
	cam.current = true
	if _has_inherited_cull_mask:
		cam.cull_mask = _inherited_cull_mask
	cam.environment = _inherited_environment
	cam.attributes = _inherited_attributes
	vp.add_child(cam)
	cam.make_current()

	_sub_viewport_3d = vp
	_camera_3d = cam
	return vp


func _ensure_subviewport_2d(enable_once: bool) -> SubViewport:
	if _sub_viewport_2d != null and is_instance_valid(_sub_viewport_2d):
		if enable_once:
			_sub_viewport_2d.render_target_update_mode = SubViewport.UPDATE_ONCE
		return _sub_viewport_2d
	if _owner == null or not is_instance_valid(_owner):
		return null
	var root_vp: Viewport = _get_root_viewport()
	if root_vp == null:
		return null

	var vp: SubViewport = SubViewport.new()
	vp.name = "LiveMCPSubViewport2D"
	vp.world_2d = root_vp.world_2d
	vp.disable_3d = true
	vp.size = Vector2i(DEFAULT_DETACHED_WIDTH, DEFAULT_DETACHED_HEIGHT)
	vp.handle_input_locally = false
	vp.gui_disable_input = true
	vp.audio_listener_enable_2d = false
	vp.audio_listener_enable_3d = false
	vp.render_target_update_mode = SubViewport.UPDATE_ONCE if enable_once else SubViewport.UPDATE_DISABLED
	_owner.add_child(vp)

	var cam: Camera2D = Camera2D.new()
	cam.name = "LiveMCPDetachedCamera2D"
	cam.enabled = true
	cam.ignore_rotation = false
	vp.add_child(cam)
	cam.make_current()

	_sub_viewport_2d = vp
	_camera_2d = cam
	return vp


func _get_subviewport_for_source(source: String) -> SubViewport:
	if source == "detached_3d":
		return _sub_viewport_3d
	if source == "detached_2d":
		return _sub_viewport_2d
	return null


static func _disable_subviewport(vp: SubViewport) -> void:
	if vp != null and is_instance_valid(vp):
		vp.render_target_update_mode = SubViewport.UPDATE_DISABLED


func _set_all_subviewports_disabled() -> void:
	_disable_subviewport(_sub_viewport_3d)
	_disable_subviewport(_sub_viewport_2d)


func _apply_camera_3d_config(cfg: Dictionary, reset_inherited: bool) -> void:
	if _camera_3d == null or not is_instance_valid(_camera_3d):
		return

	_sync_scene_camera_inheritance()
	if reset_inherited:
		_capture_main_camera_inheritance()
		_camera_3d.environment = _inherited_environment
		_camera_3d.attributes = _inherited_attributes
		if _has_inherited_cull_mask:
			_camera_3d.cull_mask = _inherited_cull_mask

	var explicit_cull_mask: Variant = cfg.get("cull_mask", null)
	if explicit_cull_mask != null:
		_camera_3d.cull_mask = int(explicit_cull_mask)
	elif _has_inherited_cull_mask:
		_camera_3d.cull_mask = _inherited_cull_mask

	var proj: String = str(cfg.get("projection", "perspective"))
	if proj == "orthogonal":
		_camera_3d.projection = Camera3D.PROJECTION_ORTHOGONAL
		_camera_3d.size = maxf(0.1, float(cfg.get("ortho_size", 10.0)))
	else:
		_camera_3d.projection = Camera3D.PROJECTION_PERSPECTIVE
		_camera_3d.fov = clampf(float(cfg.get("fov", 60.0)), 1.0, 179.0)

	_camera_3d.near = maxf(0.001, float(cfg.get("near", 0.05)))
	_camera_3d.far = maxf(_camera_3d.near + 0.1, float(cfg.get("far", 4000.0)))

	var cam_mode: String = str(cfg.get("camera_mode", "orbit_3d"))
	var offset_vec: Vector3 = _to_vector3(cfg.get("offset", null), Vector3.ZERO)
	_last_auto_frame_bounds = {}
	_last_occlusion_status = {}
	_last_target_bone = ""

	if cam_mode == "free_3d":
		var pos_val: Variant = cfg.get("position", null)
		if pos_val != null:
			_camera_3d.global_position = _to_vector3(pos_val, _camera_3d.global_position)
		else:
			var main_cam: Camera3D = _get_main_camera_3d()
			if main_cam != null and reset_inherited:
				_camera_3d.global_position = main_cam.global_position
				_camera_3d.global_rotation = main_cam.global_rotation

		var look_val: Variant = cfg.get("look_at", null)
		var rot_val: Variant = cfg.get("rotation_deg", null)
		if look_val != null:
			var look_target: Vector3 = _to_vector3(look_val, Vector3.ZERO) + offset_vec
			_safe_look_at(_camera_3d, look_target, 0.0)
			_last_occlusion_status = _check_camera_occlusion_3d(look_target, _camera_3d.global_position, [])
			_last_occlusion_status["adjusted"] = false
			_last_occlusion_status["mode"] = str(cfg.get("avoid_occlusion", "off"))
		elif rot_val != null:
			_camera_3d.global_rotation_degrees = _to_vector3(rot_val, _camera_3d.global_rotation_degrees)
	else:
		var target_node: Node3D = _resolve_node_3d(cfg.get("target_path", null))
		var target_anchor: Vector3 = Vector3.ZERO
		var bone_resolved: bool = false
		var raw_bone: Variant = cfg.get("target_bone", null)
		var bone_name: String = (raw_bone as String).strip_edges() if (raw_bone is String) else ""
		if target_node != null:
			if not bone_name.is_empty():
				var bone_res: Dictionary = _resolve_bone_world_position(target_node, bone_name)
				if bool(bone_res.get("found", false)):
					target_anchor = bone_res["position"] as Vector3
					bone_resolved = true
					_last_target_bone = bone_name
				else:
					target_anchor = target_node.global_position
			else:
				target_anchor = target_node.global_position
		elif cfg.get("target_pos", null) != null:
			target_anchor = _to_vector3(cfg.get("target_pos", null), Vector3.ZERO)
		var target_world: Vector3 = target_anchor + offset_vec

		var yaw_deg: float = float(cfg.get("yaw_deg", 180.0))
		var forward_axis: String = str(cfg.get("forward_axis", "-z"))
		var yaw_source: Node3D = _resolve_node_3d(cfg.get("yaw_source_path", null))
		if yaw_source == null:
			yaw_source = target_node
		if forward_axis == "velocity":
			var vel_yaw: Dictionary = _compute_velocity_yaw_deg(yaw_source)
			if bool(vel_yaw.get("valid", false)):
				yaw_deg += float(vel_yaw["yaw_deg"])
		else:
			yaw_deg += _forward_axis_yaw_offset_deg(forward_axis)
			var use_source_yaw: bool = bool(cfg.get("follow_target_yaw", false)) or (cfg.get("yaw_source_path", null) != null)
			if use_source_yaw and yaw_source != null:
				yaw_deg += rad_to_deg(yaw_source.global_rotation.y)
		yaw_deg += float(cfg.get("forward_yaw_offset_deg", 0.0))

		var pitch_deg: float = clampf(float(cfg.get("pitch_deg", 10.0)), -90.0, 90.0)
		var distance: float = maxf(0.1, float(cfg.get("distance", 6.0)))

		if bool(cfg.get("auto_frame", false)) and target_node != null and not bone_resolved:
			var exclude_particles: bool = bool(cfg.get("exclude_particles", true))
			var bounds_res: Dictionary = _compute_node_3d_visual_bounds(target_node, exclude_particles)
			if bool(bounds_res.get("valid", false)):
				var bounds_aabb: AABB = bounds_res["aabb"] as AABB
				var bounds_center: Vector3 = bounds_aabb.get_center()
				var radius: float = maxf(0.25, bounds_aabb.size.length() * 0.5)
				var margin: float = clampf(float(cfg.get("auto_frame_margin", 1.35)), 1.05, 3.0)
				target_world = bounds_center + offset_vec
				var vp_size: Vector2i = _sub_viewport_3d.size if (_sub_viewport_3d != null and is_instance_valid(_sub_viewport_3d)) else _resolve_detached_size(cfg)
				var aspect: float = maxf(0.2, float(vp_size.x) / maxf(1.0, float(vp_size.y)))
				var cam_dir: Vector3 = _orbit_direction(yaw_deg, pitch_deg)
				var cam_x: Vector3 = Vector3.UP.cross(cam_dir)
				if cam_x.length_squared() < 0.0001:
					cam_x = Vector3.RIGHT
				else:
					cam_x = cam_x.normalized()
				var cam_y: Vector3 = cam_dir.cross(cam_x).normalized()
				if proj == "orthogonal":
					var max_cx: float = 0.25
					var max_cy: float = 0.25
					for c_i: int in range(8):
						var rel_c: Vector3 = bounds_aabb.get_endpoint(c_i) - bounds_center
						max_cx = maxf(max_cx, absf(rel_c.dot(cam_x)))
						max_cy = maxf(max_cy, absf(rel_c.dot(cam_y)))
					_camera_3d.size = maxf(0.5, maxf(max_cy * 2.0, (max_cx * 2.0) / aspect) * margin)
					distance = maxf(distance, radius * 2.5 + 1.0)
				else:
					var tan_v: float = maxf(0.08, tan(deg_to_rad(_camera_3d.fov * 0.5)))
					var tan_h: float = maxf(0.08, tan_v * aspect)
					var req_dist: float = 0.2
					for c_i: int in range(8):
						var rel_c: Vector3 = bounds_aabb.get_endpoint(c_i) - bounds_center
						var cx: float = absf(rel_c.dot(cam_x))
						var cy: float = absf(rel_c.dot(cam_y))
						var cz: float = rel_c.dot(cam_dir)
						var needed: float = cz + maxf(cy / tan_v, cx / tan_h) * margin
						req_dist = maxf(req_dist, needed)
					distance = maxf(0.2, req_dist)
				_last_auto_frame_bounds = {
					"center": [bounds_center.x, bounds_center.y, bounds_center.z],
					"size": [bounds_aabb.size.x, bounds_aabb.size.y, bounds_aabb.size.z],
					"radius": radius,
					"distance": distance,
					"margin": margin,
					"bounds_truncated": bool(bounds_res.get("truncated", false)),
					"visited_nodes": int(bounds_res.get("visited_nodes", 0)),
				}

		var exclude_rids: Array[RID] = _collect_target_collision_rids_3d(target_node)
		var avoid_mode: String = str(cfg.get("avoid_occlusion", "off"))
		var final_yaw_deg: float = yaw_deg
		var final_pitch_deg: float = pitch_deg
		var final_pos: Vector3 = target_world + _orbit_direction(final_yaw_deg, final_pitch_deg) * distance
		var occ: Dictionary = _check_camera_occlusion_3d(target_world, final_pos, exclude_rids)
		occ["adjusted"] = false
		occ["mode"] = avoid_mode

		if bool(occ.get("occluded", false)):
			var orig_occluder: Variant = occ.get("occluder_path", null)
			var orig_hit_pos: Vector3 = occ.get("_hit_position", final_pos) as Vector3
			if avoid_mode == "reposition":
				var candidates: Array = [
					[0.0, 25.0],
					[35.0, 10.0],
					[-35.0, 10.0],
					[90.0, 10.0],
					[-90.0, 10.0],
					[0.0, 55.0],
					[135.0, 15.0],
					[-135.0, 15.0],
					[180.0, 15.0],
				]
				var found_clear: bool = false
				for cand: Variant in candidates:
					var c_arr: Array = cand as Array
					var c_yaw: float = yaw_deg + float(c_arr[0])
					var c_pitch: float = clampf(pitch_deg + float(c_arr[1]), -85.0, 88.0)
					var c_pos: Vector3 = target_world + _orbit_direction(c_yaw, c_pitch) * distance
					var c_occ: Dictionary = _check_camera_occlusion_3d(target_world, c_pos, exclude_rids)
					if not bool(c_occ.get("occluded", false)):
						final_yaw_deg = c_yaw
						final_pitch_deg = c_pitch
						final_pos = c_pos
						occ = c_occ
						occ["adjusted"] = true
						occ["adjusted_strategy"] = "reposition"
						occ["adjusted_from_preset"] = cfg.get("preset", null)
						occ["original_occluder_path"] = orig_occluder
						occ["final_yaw_deg"] = final_yaw_deg
						occ["final_pitch_deg"] = final_pitch_deg
						occ["mode"] = avoid_mode
						found_clear = true
						break
				if not found_clear:
					var pull_dir: Vector3 = orig_hit_pos - target_world
					var pull_len: float = pull_dir.length()
					if pull_len > 0.05:
						final_pos = target_world + pull_dir.normalized() * maxf(0.35, pull_len * 0.85)
					occ = _check_camera_occlusion_3d(target_world, final_pos, exclude_rids)
					occ["adjusted"] = true
					occ["adjusted_strategy"] = "pull_in_fallback"
					occ["adjusted_from_preset"] = cfg.get("preset", null)
					occ["original_occluder_path"] = orig_occluder
					occ["mode"] = avoid_mode
			elif avoid_mode == "pull_in":
				var pull_vec: Vector3 = orig_hit_pos - target_world
				var hit_len: float = pull_vec.length()
				if hit_len > 0.05:
					final_pos = target_world + pull_vec.normalized() * maxf(0.35, hit_len * 0.85)
				occ = _check_camera_occlusion_3d(target_world, final_pos, exclude_rids)
				occ["adjusted"] = true
				occ["adjusted_strategy"] = "pull_in"
				occ["original_occluder_path"] = orig_occluder
				occ["mode"] = avoid_mode

		occ.erase("_hit_position")
		_last_occlusion_status = occ
		_camera_3d.global_position = final_pos
		_safe_look_at(_camera_3d, target_world, deg_to_rad(final_yaw_deg))

	_camera_3d.make_current()


func _apply_camera_2d_config(cfg: Dictionary) -> void:
	if _camera_2d == null or not is_instance_valid(_camera_2d):
		return

	_last_auto_frame_bounds = {}
	_last_occlusion_status = {}
	_last_target_bone = ""

	var cam_mode: String = str(cfg.get("camera_mode", "free_2d"))
	var offset_vec: Vector2 = _to_vector2(cfg.get("offset", null), Vector2.ZERO)
	var target_node_raw: Node = _resolve_node(cfg.get("target_path", null))
	var zoom_vec: Vector2 = _to_zoom_vector(cfg.get("zoom", 1.0))

	if cam_mode == "follow_2d":
		var target_node: Node2D = target_node_raw as Node2D if (target_node_raw is Node2D) else null
		var anchor: Vector2 = Vector2.ZERO
		if target_node != null:
			anchor = target_node.global_position
		elif target_node_raw is Control:
			anchor = (target_node_raw as Control).get_global_rect().get_center()
		elif cfg.get("target_pos", null) != null:
			anchor = _to_vector2(cfg.get("target_pos", null), Vector2.ZERO)
		elif cfg.get("position", null) != null:
			anchor = _to_vector2(cfg.get("position", null), Vector2.ZERO)
		_camera_2d.global_position = anchor + offset_vec
	else:
		var pos_val: Variant = cfg.get("position", null)
		if pos_val != null:
			_camera_2d.global_position = _to_vector2(pos_val, Vector2.ZERO) + offset_vec
		elif cfg.get("target_pos", null) != null:
			_camera_2d.global_position = _to_vector2(cfg.get("target_pos", null), Vector2.ZERO) + offset_vec
		else:
			var root_vp: Viewport = _get_root_viewport()
			var main_cam2d: Camera2D = root_vp.get_camera_2d() if root_vp != null else null
			if main_cam2d != null:
				_camera_2d.global_position = main_cam2d.global_position + offset_vec

	if bool(cfg.get("auto_frame", false)) and target_node_raw != null:
		var b2d: Dictionary = _compute_node_2d_visual_bounds(target_node_raw)
		if bool(b2d.get("valid", false)):
			var rect: Rect2 = b2d["rect"] as Rect2
			var center2: Vector2 = rect.get_center()
			var margin2: float = clampf(float(cfg.get("auto_frame_margin", 1.35)), 1.05, 3.0)
			var vp2_size: Vector2i = _sub_viewport_2d.size if (_sub_viewport_2d != null and is_instance_valid(_sub_viewport_2d)) else _resolve_detached_size(cfg)
			var zx: float = float(vp2_size.x) / maxf(1.0, rect.size.x * margin2)
			var zy: float = float(vp2_size.y) / maxf(1.0, rect.size.y * margin2)
			var z_fit: float = clampf(minf(zx, zy), 0.05, 10.0)
			zoom_vec = Vector2(z_fit, z_fit)
			_camera_2d.global_position = center2 + offset_vec
			_last_auto_frame_bounds = {
				"center": [center2.x, center2.y],
				"size": [rect.size.x, rect.size.y],
				"zoom": z_fit,
				"margin": margin2,
				"bounds_truncated": bool(b2d.get("truncated", false)),
				"visited_nodes": int(b2d.get("visited_nodes", 0)),
			}

	_camera_2d.zoom = zoom_vec

	var rot_val: Variant = cfg.get("rotation_deg", null)
	if rot_val is int or rot_val is float:
		_camera_2d.global_rotation_degrees = float(rot_val)
	elif rot_val is Array and not (rot_val as Array).is_empty():
		var rot_arr: Array = rot_val as Array
		_camera_2d.global_rotation_degrees = float(rot_arr[0])
	else:
		_camera_2d.global_rotation_degrees = 0.0

	_camera_2d.enabled = true
	_camera_2d.ignore_rotation = false
	_camera_2d.make_current()


static func _orbit_direction(yaw_deg: float, pitch_deg: float) -> Vector3:
	var yaw_rad: float = deg_to_rad(yaw_deg)
	var pitch_rad: float = deg_to_rad(pitch_deg)
	var cos_pitch: float = cos(pitch_rad)
	return Vector3(
		sin(yaw_rad) * cos_pitch,
		sin(pitch_rad),
		cos(yaw_rad) * cos_pitch
	)


static func _forward_axis_yaw_offset_deg(axis: String) -> float:
	match axis:
		"+z":
			return 180.0
		"+x":
			return -90.0
		"-x":
			return 90.0
		_:
			return 0.0


static func _compute_velocity_yaw_deg(node: Node3D) -> Dictionary:
	if node == null or not is_instance_valid(node):
		return {"valid": false, "yaw_deg": 0.0}
	var vel: Vector3 = Vector3.ZERO
	if node is CharacterBody3D:
		vel = (node as CharacterBody3D).velocity
	elif node is RigidBody3D:
		vel = (node as RigidBody3D).linear_velocity
	elif "velocity" in node and node.get("velocity") is Vector3:
		vel = node.get("velocity") as Vector3
	elif "linear_velocity" in node and node.get("linear_velocity") is Vector3:
		vel = node.get("linear_velocity") as Vector3
	if Vector2(vel.x, vel.z).length() < 0.05:
		return {"valid": false, "yaw_deg": 0.0}
	return {"valid": true, "yaw_deg": rad_to_deg(atan2(-vel.x, -vel.z))}


static func _resolve_bone_world_position(root: Node3D, bone_name: String) -> Dictionary:
	var queue: Array[Node] = [root]
	var visited: int = 0
	while not queue.is_empty() and visited < 64:
		var cur: Node = queue.pop_front() as Node
		if cur == null or not is_instance_valid(cur):
			continue
		visited += 1
		if cur is Skeleton3D:
			var skel: Skeleton3D = cur as Skeleton3D
			var b_idx: int = skel.find_bone(bone_name)
			if b_idx >= 0:
				var world_xf: Transform3D = skel.global_transform * skel.get_bone_global_pose(b_idx)
				return {"found": true, "position": world_xf.origin}
		for c_idx: int in range(cur.get_child_count()):
			var ch: Node = cur.get_child(c_idx)
			if ch != null and is_instance_valid(ch):
				queue.append(ch)
	return {"found": false, "position": Vector3.ZERO}


static func _collect_target_collision_rids_3d(root: Node3D) -> Array[RID]:
	var rids: Array[RID] = []
	if root == null or not is_instance_valid(root):
		return rids
	var queue: Array[Node] = [root]
	var visited: int = 0
	while not queue.is_empty() and visited < 128:
		var cur: Node = queue.pop_front() as Node
		if cur == null or not is_instance_valid(cur):
			continue
		visited += 1
		if cur is CollisionObject3D:
			rids.append((cur as CollisionObject3D).get_rid())
		for c_idx: int in range(cur.get_child_count()):
			var ch: Node = cur.get_child(c_idx)
			if ch != null and is_instance_valid(ch):
				queue.append(ch)
	return rids


func _check_camera_occlusion_3d(target_world: Vector3, cam_pos: Vector3, exclude_rids: Array[RID]) -> Dictionary:
	var result: Dictionary = {
		"occluded": false,
		"occluder_path": null,
		"occluder_distance": null,
	}
	var root_vp: Viewport = _get_root_viewport()
	if root_vp == null:
		return result
	var world_3d: World3D = root_vp.find_world_3d()
	if world_3d == null or world_3d.direct_space_state == null:
		return result
	if target_world.distance_squared_to(cam_pos) < 0.0001:
		return result

	var ray: PhysicsRayQueryParameters3D = PhysicsRayQueryParameters3D.create(
		target_world,
		cam_pos,
		0xFFFFFFFF,
		exclude_rids
	)
	ray.collide_with_bodies = true
	ray.collide_with_areas = false
	var hit: Dictionary = world_3d.direct_space_state.intersect_ray(ray)
	if hit.is_empty():
		return result

	var hit_pos: Vector3 = hit.get("position", cam_pos) as Vector3
	var collider: Variant = hit.get("collider", null)
	var occ_path: Variant = null
	if collider is Node and is_instance_valid(collider):
		var n: Node = collider as Node
		occ_path = String(n.get_path()) if n.is_inside_tree() else String(n.name)
	result["occluded"] = true
	result["occluder_path"] = occ_path
	result["occluder_distance"] = snappedf(target_world.distance_to(hit_pos), 0.001)
	result["_hit_position"] = hit_pos
	return result


func _resolve_node_3d(raw_path: Variant) -> Node3D:
	var node: Node = _resolve_node(raw_path)
	if node is Node3D:
		return node as Node3D
	return null


func _resolve_node_2d(raw_path: Variant) -> Node2D:
	var node: Node = _resolve_node(raw_path)
	if node is Node2D:
		return node as Node2D
	return null


func _resolve_node(raw_path: Variant) -> Node:
	if not (raw_path is String):
		return null
	var path_str: String = (raw_path as String).strip_edges()
	if path_str.is_empty():
		return null
	var root_vp: Viewport = _get_root_viewport()
	if root_vp == null:
		return null
	var node_path: NodePath = NodePath(path_str)
	if root_vp.has_node(node_path):
		return root_vp.get_node(node_path)
	var tree: SceneTree = _owner.get_tree() if (_owner != null and is_instance_valid(_owner)) else null
	if tree != null and tree.current_scene != null and tree.current_scene.has_node(node_path):
		return tree.current_scene.get_node(node_path)
	return null


static func _safe_look_at(cam: Camera3D, target: Vector3, fallback_yaw_rad: float = 0.0) -> void:
	var to_target: Vector3 = target - cam.global_position
	if to_target.length_squared() < 0.000001:
		return
	var dir: Vector3 = to_target.normalized()
	var up: Vector3 = Vector3.UP
	if absf(dir.dot(Vector3.UP)) > 0.99:
		up = Vector3(-sin(fallback_yaw_rad), 0.0, -cos(fallback_yaw_rad))
		if up.length_squared() < 0.000001:
			up = Vector3.FORWARD
		else:
			up = up.normalized()
	cam.look_at(target, up)


func _build_meta(width: int, height: int, cfg: Dictionary, camera_pose: Dictionary, job: EncodeJob = null) -> Dictionary:
	var paused: bool = job.sim_paused if job != null else _is_tree_paused()

	var active_actions: Array[String] = []
	if _active_actions_provider.is_valid():
		var supplied: Variant = _active_actions_provider.call()
		if supplied is Array:
			for item: Variant in supplied as Array:
				active_actions.append(str(item))

	var view_source: String = str(cfg.get("view_source", "main"))
	var meta: Dictionary = {
		"view_source": view_source,
		"camera_mode": str(cfg.get("camera_mode", "game_camera")),
		"preset": cfg.get("preset", null),
		"aspect_preset": cfg.get("aspect_preset", null),
		"width": width,
		"height": height,
		"fps_actual": snappedf(_fps_actual, 0.1) if _stream_enabled else 0.0,
		"sim_paused": paused,
		"paused": paused,
		"sim_tick": job.sim_tick if job != null else _get_sim_tick(),
		"render_frame": job.render_frame if job != null else Engine.get_frames_drawn(),
		"sync_guarantee": job.sync_guarantee if job != null else "best_effort",
		"physics_interpolation_enabled": job.physics_interpolation_enabled if job != null else _is_physics_interpolation_enabled(),
		"physics_interpolation_fraction": job.physics_interpolation_fraction if job != null else Engine.get_physics_interpolation_fraction(),
		"time_scale": Engine.time_scale,
		"active_actions": active_actions,
		"camera_pose": camera_pose,
		"window_minimized": _is_window_minimized(),
		"peek_active": _peek_active,
		"readback_mode": job.readback_mode if job != null else "sync_texture",
	}
	if view_source == "detached_2d":
		meta["canvas_layer_note"] = CANVAS_LAYER_NOTE
	return meta


func _read_camera_pose_for_config(cfg: Dictionary) -> Dictionary:
	var source: String = str(cfg.get("view_source", "main"))
	if source == "detached_3d" and _camera_3d != null and is_instance_valid(_camera_3d):
		return _read_camera_3d_pose(_camera_3d, true)
	if source == "detached_2d" and _camera_2d != null and is_instance_valid(_camera_2d):
		return _read_camera_2d_pose(_camera_2d)

	var root_vp: Viewport = _get_root_viewport()
	if root_vp == null:
		return {}
	var cam3d: Camera3D = root_vp.get_camera_3d()
	if cam3d != null:
		return _read_camera_3d_pose(cam3d, false)
	var cam2d: Camera2D = root_vp.get_camera_2d()
	if cam2d != null:
		return _read_camera_2d_pose(cam2d)
	return {}


func _read_camera_3d_pose(cam3d: Camera3D, include_inheritance: bool) -> Dictionary:
	var pos3: Vector3 = cam3d.global_position
	var rot3: Vector3 = cam3d.global_rotation_degrees
	var proj_name: String = "orthogonal" if cam3d.projection == Camera3D.PROJECTION_ORTHOGONAL else "perspective"
	var pose: Dictionary = {
		"position": [pos3.x, pos3.y, pos3.z],
		"rotation_deg": [rot3.x, rot3.y, rot3.z],
		"projection": proj_name,
		"fov": cam3d.fov,
		"ortho_size": cam3d.size,
		"near": cam3d.near,
		"far": cam3d.far,
		"cull_mask": cam3d.cull_mask,
		"has_environment": cam3d.environment != null,
		"has_attributes": cam3d.attributes != null,
	}
	if include_inheritance:
		var main_cam: Camera3D = _get_main_camera_3d()
		pose["cull_mask_matched"] = main_cam != null and cam3d.cull_mask == main_cam.cull_mask
		pose["environment_matched"] = main_cam != null and cam3d.environment == main_cam.environment
		pose["attributes_matched"] = main_cam != null and cam3d.attributes == main_cam.attributes
		if not _last_auto_frame_bounds.is_empty():
			pose["auto_frame_bounds"] = _last_auto_frame_bounds.duplicate(true)
		if not _last_target_bone.is_empty():
			pose["target_bone"] = _last_target_bone
		if not _last_occlusion_status.is_empty():
			for occ_k: Variant in _last_occlusion_status.keys():
				pose[occ_k] = _last_occlusion_status[occ_k]
	return pose


static func _compute_node_3d_visual_bounds(root: Node3D, exclude_particles: bool = true) -> Dictionary:
	var queue: Array[Node] = [root]
	var visited_count: int = 0
	var has_bounds: bool = false
	var merged: AABB = AABB()

	while not queue.is_empty() and visited_count < MAX_AUTO_FRAME_NODES:
		var cur: Node = queue.pop_front() as Node
		if cur == null or not is_instance_valid(cur):
			continue
		visited_count += 1
		if cur is VisualInstance3D:
			if exclude_particles and (cur is GPUParticles3D or cur is CPUParticles3D):
				pass
			else:
				var vis: VisualInstance3D = cur as VisualInstance3D
				if vis.visible:
					var local_box: AABB = vis.get_aabb()
					if local_box.size.length_squared() > 0.000001:
						var xf: Transform3D = vis.global_transform
						for corner_idx: int in range(8):
							var world_pt: Vector3 = xf * local_box.get_endpoint(corner_idx)
							if not has_bounds:
								merged = AABB(world_pt, Vector3.ZERO)
								has_bounds = true
							else:
								merged = merged.expand(world_pt)
		for c_idx: int in range(cur.get_child_count()):
			var child: Node = cur.get_child(c_idx)
			if child != null and is_instance_valid(child):
				queue.append(child)

	return {
		"valid": has_bounds,
		"aabb": merged,
		"truncated": not queue.is_empty(),
		"visited_nodes": visited_count,
	}


static func _compute_node_2d_visual_bounds(root: Node) -> Dictionary:
	var queue: Array[Node] = [root]
	var visited_count: int = 0
	var has_bounds: bool = false
	var merged: Rect2 = Rect2()

	while not queue.is_empty() and visited_count < MAX_AUTO_FRAME_NODES:
		var cur: Node = queue.pop_front() as Node
		if cur == null or not is_instance_valid(cur):
			continue
		visited_count += 1
		var world_rect: Rect2 = Rect2()
		var got_rect: bool = false
		if cur is Sprite2D:
			var spr: Sprite2D = cur as Sprite2D
			if spr.visible and spr.texture != null:
				var lr: Rect2 = spr.get_rect()
				world_rect = _transform_rect2(spr.global_transform, lr)
				got_rect = true
		elif cur is Control:
			var ctrl: Control = cur as Control
			if ctrl.visible:
				world_rect = ctrl.get_global_rect()
				got_rect = world_rect.size.length_squared() > 0.001
		elif cur is CollisionShape2D:
			var cs2: CollisionShape2D = cur as CollisionShape2D
			if cs2.shape != null:
				var sr: Rect2 = cs2.shape.get_rect()
				world_rect = _transform_rect2(cs2.global_transform, sr)
				got_rect = true
		elif cur is Polygon2D:
			var poly: Polygon2D = cur as Polygon2D
			if poly.visible and poly.polygon.size() > 0:
				var pts: PackedVector2Array = poly.polygon
				var p0: Vector2 = poly.global_transform * pts[0]
				var pr: Rect2 = Rect2(p0, Vector2.ZERO)
				for pt: Vector2 in pts:
					pr = pr.expand(poly.global_transform * pt)
				world_rect = pr
				got_rect = true
		if got_rect and world_rect.size.length_squared() > 0.001:
			if not has_bounds:
				merged = world_rect
				has_bounds = true
			else:
				merged = merged.merge(world_rect)
		for c_idx: int in range(cur.get_child_count()):
			var ch: Node = cur.get_child(c_idx)
			if ch != null and is_instance_valid(ch):
				queue.append(ch)

	return {
		"valid": has_bounds,
		"rect": merged,
		"truncated": not queue.is_empty(),
		"visited_nodes": visited_count,
	}


static func _transform_rect2(xf: Transform2D, local_rect: Rect2) -> Rect2:
	var c0: Vector2 = xf * local_rect.position
	var c1: Vector2 = xf * Vector2(local_rect.end.x, local_rect.position.y)
	var c2: Vector2 = xf * local_rect.end
	var c3: Vector2 = xf * Vector2(local_rect.position.x, local_rect.end.y)
	var r: Rect2 = Rect2(c0, Vector2.ZERO)
	r = r.expand(c1)
	r = r.expand(c2)
	r = r.expand(c3)
	return r


static func _read_camera_2d_pose(cam2d: Camera2D) -> Dictionary:
	var pos2: Vector2 = cam2d.global_position
	var zoom2: Vector2 = cam2d.zoom
	return {
		"position": [pos2.x, pos2.y],
		"rotation_deg": rad_to_deg(cam2d.global_rotation),
		"zoom": [zoom2.x, zoom2.y],
	}


func _build_camera_inheritance_report() -> Dictionary:
	var main_cam: Camera3D = _get_main_camera_3d()
	if _camera_3d == null or not is_instance_valid(_camera_3d):
		return {
			"available": false,
			"cull_mask": _inherited_cull_mask if _has_inherited_cull_mask else (main_cam.cull_mask if main_cam != null else 0),
			"has_environment": _inherited_environment != null,
			"has_attributes": _inherited_attributes != null,
			"cull_mask_matched": main_cam != null and _has_inherited_cull_mask and _inherited_cull_mask == main_cam.cull_mask,
			"environment_matched": main_cam != null and _inherited_environment == main_cam.environment,
			"attributes_matched": main_cam != null and _inherited_attributes == main_cam.attributes,
		}
	return {
		"available": true,
		"cull_mask": _camera_3d.cull_mask,
		"has_environment": _camera_3d.environment != null,
		"has_attributes": _camera_3d.attributes != null,
		"cull_mask_matched": main_cam != null and _camera_3d.cull_mask == main_cam.cull_mask,
		"environment_matched": main_cam != null and _camera_3d.environment == main_cam.environment,
		"attributes_matched": main_cam != null and _camera_3d.attributes == main_cam.attributes,
	}


func _build_view_state_response(_reset_occurred: bool) -> Dictionary:
	var effective_ref: Dictionary = _get_effective_stream_config_ref()
	var resp: Dictionary = {
		"ok": true,
		"peek_active": _peek_active,
		"agent_view_config": _public_config(_agent_view_config),
		"human_peek_config": _public_config(_human_peek_config),
		"effective_config": _public_config(effective_ref),
		"camera_pose": _read_camera_pose_for_config(effective_ref),
	}
	if not _last_auto_frame_bounds.is_empty():
		resp["auto_frame_bounds"] = _last_auto_frame_bounds.duplicate(true)
	if not _last_occlusion_status.is_empty():
		resp["occlusion_status"] = _last_occlusion_status.duplicate(true)
	if str(effective_ref.get("view_source", "main")) == "detached_3d" or str(_agent_view_config.get("view_source", "main")) == "detached_3d":
		resp["camera_inheritance"] = _build_camera_inheritance_report()
	if str(effective_ref.get("view_source", "main")) == "detached_2d":
		resp["canvas_layer_note"] = CANVAS_LAYER_NOTE
	return resp


func _get_effective_stream_config_ref() -> Dictionary:
	return _human_peek_config if _peek_active else _agent_view_config


func _is_window_minimized() -> bool:
	if is_headless():
		return false
	return DisplayServer.window_get_mode() == DisplayServer.WINDOW_MODE_MINIMIZED


func _fail_all_pending_headless() -> void:
	if _pending_captures.is_empty():
		return
	var pending: Array[Dictionary] = _pending_captures.duplicate()
	_pending_captures.clear()
	for entry: Dictionary in pending:
		var cb: Callable = entry["callback"] as Callable
		if cb.is_valid():
			cb.call(false, {
				"code": ERR_HEADLESS_RENDERING,
				"message": "HEADLESS_RENDERING_UNAVAILABLE: Viewport capture is unavailable in headless mode",
				"data": {"code": "HEADLESS_RENDERING_UNAVAILABLE"},
			})


static func _make_default_config() -> Dictionary:
	return {
		"view_source": "main",
		"camera_mode": "game_camera",
		"preset": null,
		"target_path": null,
		"target_pos": null,
		"position": null,
		"rotation_deg": null,
		"look_at": null,
		"yaw_deg": 180.0,
		"pitch_deg": 10.0,
		"distance": 6.0,
		"offset": [0.0, 0.0, 0.0],
		"follow_target_yaw": false,
		"auto_frame": false,
		"auto_frame_margin": 1.35,
		"exclude_particles": true,
		"avoid_occlusion": "off",
		"forward_axis": "-z",
		"forward_yaw_offset_deg": 0.0,
		"yaw_source_path": null,
		"target_bone": null,
		"projection": "perspective",
		"fov": 60.0,
		"ortho_size": 10.0,
		"near": 0.05,
		"far": 4000.0,
		"cull_mask": null,
		"zoom": 1.0,
		"aspect_preset": null,
		"width": null,
		"height": null,
	}


static func _public_config(cfg: Dictionary) -> Dictionary:
	return cfg.duplicate(true)


static func _make_invalid_config_error(message: String) -> Dictionary:
	return {
		"ok": false,
		"error": {
			"code": ERR_INVALID_VIEW_CONFIG,
			"message": "INVALID_VIEW_CONFIG: %s" % message,
			"data": {"code": "INVALID_VIEW_CONFIG"},
		},
	}


static func _merge_view_config(base: Dictionary, partial: Dictionary) -> Dictionary:
	var next: Dictionary = base.duplicate(true)
	if bool(partial.get("reset", false)):
		next = _make_default_config()

	var source: String = str(next.get("view_source", "main"))
	if partial.has("view_source") and partial["view_source"] != null:
		var raw_source: Variant = partial["view_source"]
		if not (raw_source is String) or not VALID_VIEW_SOURCES.has(raw_source as String):
			return _make_invalid_config_error("Invalid view_source: %s" % str(raw_source))
		source = raw_source as String
		next["view_source"] = source

	var explicit_mode: bool = partial.has("camera_mode") and partial["camera_mode"] != null
	if source == "main":
		if explicit_mode and str(partial["camera_mode"]) != "game_camera":
			return _make_invalid_config_error("camera_mode must be 'game_camera' when view_source is 'main'")
		next["camera_mode"] = "game_camera"
		next["preset"] = null
	elif source == "detached_3d":
		if explicit_mode:
			var raw_mode3: Variant = partial["camera_mode"]
			if not (raw_mode3 is String) or not VALID_CAMERA_MODES_3D.has(raw_mode3 as String):
				return _make_invalid_config_error("Invalid 3D camera_mode: %s" % str(raw_mode3))
			next["camera_mode"] = raw_mode3 as String
		elif not VALID_CAMERA_MODES_3D.has(str(next.get("camera_mode", ""))):
			if partial.get("preset", null) != null or partial.get("target_path", null) != null or partial.get("target_pos", null) != null:
				next["camera_mode"] = "orbit_3d"
			else:
				next["camera_mode"] = "free_3d"
	else:
		if explicit_mode:
			var raw_mode2: Variant = partial["camera_mode"]
			if not (raw_mode2 is String) or not VALID_CAMERA_MODES_2D.has(raw_mode2 as String):
				return _make_invalid_config_error("Invalid 2D camera_mode: %s" % str(raw_mode2))
			next["camera_mode"] = raw_mode2 as String
		elif not VALID_CAMERA_MODES_2D.has(str(next.get("camera_mode", ""))):
			if partial.get("target_path", null) != null:
				next["camera_mode"] = "follow_2d"
			else:
				next["camera_mode"] = "free_2d"

	if partial.has("preset"):
		var raw_preset: Variant = partial["preset"]
		if raw_preset == null:
			next["preset"] = null
		elif not (raw_preset is String) or not ORBIT_PRESETS.has(raw_preset as String):
			return _make_invalid_config_error("Invalid orbit preset: %s" % str(raw_preset))
		else:
			var preset_name: String = raw_preset as String
			next["preset"] = preset_name
			var preset_vals: Dictionary = ORBIT_PRESETS[preset_name] as Dictionary
			if not partial.has("yaw_deg") or partial["yaw_deg"] == null:
				next["yaw_deg"] = float(preset_vals["yaw_deg"])
			if not partial.has("pitch_deg") or partial["pitch_deg"] == null:
				next["pitch_deg"] = float(preset_vals["pitch_deg"])
			if source == "detached_3d" and not explicit_mode:
				next["camera_mode"] = "orbit_3d"

	if partial.has("target_path"):
		next["target_path"] = partial["target_path"] if (partial["target_path"] is String) else null
	if partial.has("target_pos"):
		next["target_pos"] = partial["target_pos"]
	if partial.has("position"):
		next["position"] = partial["position"]

	var has_rot: bool = partial.has("rotation_deg")
	var has_look: bool = partial.has("look_at")
	if has_rot:
		next["rotation_deg"] = partial["rotation_deg"]
		if partial["rotation_deg"] != null and not has_look:
			next["look_at"] = null
	if has_look:
		next["look_at"] = partial["look_at"]
		if partial["look_at"] != null and not has_rot:
			next["rotation_deg"] = null

	if partial.has("yaw_deg") and _is_number(partial["yaw_deg"]):
		next["yaw_deg"] = float(partial["yaw_deg"])
		if not partial.has("preset"):
			next["preset"] = null
	if partial.has("pitch_deg") and _is_number(partial["pitch_deg"]):
		next["pitch_deg"] = clampf(float(partial["pitch_deg"]), -90.0, 90.0)
		if not partial.has("preset"):
			next["preset"] = null
	if partial.has("distance") and _is_number(partial["distance"]):
		next["distance"] = maxf(0.1, float(partial["distance"]))
	if partial.has("offset"):
		next["offset"] = partial["offset"]
	if partial.has("follow_target_yaw") and partial["follow_target_yaw"] is bool:
		next["follow_target_yaw"] = partial["follow_target_yaw"] as bool
	if partial.has("auto_frame") and partial["auto_frame"] is bool:
		next["auto_frame"] = partial["auto_frame"] as bool
	if partial.has("auto_frame_margin") and _is_number(partial["auto_frame_margin"]):
		next["auto_frame_margin"] = clampf(float(partial["auto_frame_margin"]), 1.05, 3.0)
	if partial.has("exclude_particles") and partial["exclude_particles"] is bool:
		next["exclude_particles"] = partial["exclude_particles"] as bool
	if partial.has("avoid_occlusion") and partial["avoid_occlusion"] != null:
		var raw_ao: Variant = partial["avoid_occlusion"]
		if not (raw_ao is String) or not VALID_AVOID_OCCLUSION.has((raw_ao as String).strip_edges().to_lower()):
			return _make_invalid_config_error("Invalid avoid_occlusion: %s" % str(raw_ao))
		next["avoid_occlusion"] = (raw_ao as String).strip_edges().to_lower()
	if partial.has("forward_axis") and partial["forward_axis"] != null:
		var raw_fa: Variant = partial["forward_axis"]
		if not (raw_fa is String) or not VALID_FORWARD_AXES.has((raw_fa as String).strip_edges().to_lower()):
			return _make_invalid_config_error("Invalid forward_axis: %s" % str(raw_fa))
		next["forward_axis"] = (raw_fa as String).strip_edges().to_lower()
	if partial.has("forward_yaw_offset_deg") and _is_number(partial["forward_yaw_offset_deg"]):
		next["forward_yaw_offset_deg"] = float(partial["forward_yaw_offset_deg"])
	if partial.has("yaw_source_path"):
		next["yaw_source_path"] = partial["yaw_source_path"] if (partial["yaw_source_path"] is String) else null
	if partial.has("target_bone"):
		next["target_bone"] = partial["target_bone"] if (partial["target_bone"] is String) else null

	if partial.has("projection") and partial["projection"] != null:
		var raw_proj: Variant = partial["projection"]
		if not (raw_proj is String) or not VALID_PROJECTIONS.has(raw_proj as String):
			return _make_invalid_config_error("Invalid projection: %s" % str(raw_proj))
		next["projection"] = raw_proj as String

	if partial.has("fov") and _is_number(partial["fov"]):
		next["fov"] = clampf(float(partial["fov"]), 1.0, 179.0)
	if partial.has("ortho_size") and _is_number(partial["ortho_size"]):
		next["ortho_size"] = maxf(0.1, float(partial["ortho_size"]))
	elif partial.has("size") and _is_number(partial["size"]):
		next["ortho_size"] = maxf(0.1, float(partial["size"]))
	if partial.has("near") and _is_number(partial["near"]):
		next["near"] = maxf(0.001, float(partial["near"]))
	if partial.has("far") and _is_number(partial["far"]):
		next["far"] = maxf(float(next["near"]) + 0.1, float(partial["far"]))

	if partial.has("cull_mask"):
		var raw_mask: Variant = partial["cull_mask"]
		if raw_mask == null:
			next["cull_mask"] = null
		elif _is_number(raw_mask):
			next["cull_mask"] = int(raw_mask)
		else:
			return _make_invalid_config_error("cull_mask must be an integer or null")

	if partial.has("zoom") and partial["zoom"] != null:
		next["zoom"] = partial["zoom"]

	var has_explicit_w: bool = partial.has("width") and _is_number(partial["width"])
	var has_explicit_h: bool = partial.has("height") and _is_number(partial["height"])

	if partial.has("aspect_preset"):
		var raw_ap: Variant = partial["aspect_preset"]
		if raw_ap == null:
			next["aspect_preset"] = null
		elif not (raw_ap is String) or not ASPECT_PRESETS.has(raw_ap as String):
			return _make_invalid_config_error("Invalid aspect_preset: %s" % str(raw_ap))
		else:
			var ap_name: String = raw_ap as String
			var ap_size: Vector2i = ASPECT_PRESETS[ap_name] as Vector2i
			next["aspect_preset"] = ap_name
			if not has_explicit_w:
				next["width"] = ap_size.x
			if not has_explicit_h:
				next["height"] = ap_size.y

	if has_explicit_w:
		next["width"] = clampi(int(partial["width"]), MIN_CAPTURE_DIM, MAX_CAPTURE_DIM)
		if not partial.has("aspect_preset"):
			next["aspect_preset"] = null
	if has_explicit_h:
		next["height"] = clampi(int(partial["height"]), MIN_CAPTURE_DIM, MAX_CAPTURE_DIM)
		if not partial.has("aspect_preset"):
			next["aspect_preset"] = null

	if partial.has("width") and partial["width"] == null and not partial.has("aspect_preset"):
		next["width"] = null
	if partial.has("height") and partial["height"] == null and not partial.has("aspect_preset"):
		next["height"] = null

	return {"ok": true, "config": next}


static func _parse_config_target_size(cfg: Dictionary) -> Vector2i:
	var raw_w: Variant = cfg.get("width", null)
	var raw_h: Variant = cfg.get("height", null)
	if not _is_number(raw_w) or not _is_number(raw_h):
		return Vector2i.ZERO
	return Vector2i(
		clampi(int(raw_w), MIN_CAPTURE_DIM, MAX_CAPTURE_DIM),
		clampi(int(raw_h), MIN_CAPTURE_DIM, MAX_CAPTURE_DIM)
	)


static func _resolve_detached_size(cfg: Dictionary) -> Vector2i:
	var parsed: Vector2i = _parse_config_target_size(cfg)
	if parsed != Vector2i.ZERO:
		return parsed
	return Vector2i(DEFAULT_DETACHED_WIDTH, DEFAULT_DETACHED_HEIGHT)


static func _resolve_main_stream_target_size(cfg: Dictionary, src_w: int, src_h: int) -> Vector2i:
	var explicit: Vector2i = _parse_config_target_size(cfg)
	if explicit != Vector2i.ZERO:
		return explicit
	var max_w: int = int(ProjectSettings.get_setting("godot_livemcp/capture/stream_max_width", DEFAULT_STREAM_MAX_WIDTH))
	if max_w <= 0 or src_w <= max_w or src_w <= 0 or src_h <= 0:
		return Vector2i.ZERO
	var clamped_w: int = clampi(max_w, MIN_CAPTURE_DIM, MAX_CAPTURE_DIM)
	var scaled_h: int = clampi(int(round(float(src_h) * float(clamped_w) / float(src_w))), MIN_CAPTURE_DIM, MAX_CAPTURE_DIM)
	return Vector2i(clamped_w, scaled_h)


static func _is_number(value: Variant) -> bool:
	return (value is int or value is float) and not (value is bool)


static func _to_vector3(value: Variant, fallback: Vector3) -> Vector3:
	if value is Array:
		var arr: Array = value as Array
		if arr.size() >= 3 and _is_number(arr[0]) and _is_number(arr[1]) and _is_number(arr[2]):
			return Vector3(float(arr[0]), float(arr[1]), float(arr[2]))
	return fallback


static func _to_vector2(value: Variant, fallback: Vector2) -> Vector2:
	if value is Array:
		var arr: Array = value as Array
		if arr.size() >= 2 and _is_number(arr[0]) and _is_number(arr[1]):
			return Vector2(float(arr[0]), float(arr[1]))
	return fallback


static func _to_zoom_vector(value: Variant) -> Vector2:
	if _is_number(value):
		var z: float = maxf(0.05, float(value))
		return Vector2(z, z)
	if value is Array:
		var arr: Array = value as Array
		if arr.size() >= 2 and _is_number(arr[0]) and _is_number(arr[1]):
			return Vector2(maxf(0.05, float(arr[0])), maxf(0.05, float(arr[1])))
		if arr.size() == 1 and _is_number(arr[0]):
			var z1: float = maxf(0.05, float(arr[0]))
			return Vector2(z1, z1)
	return Vector2.ONE
