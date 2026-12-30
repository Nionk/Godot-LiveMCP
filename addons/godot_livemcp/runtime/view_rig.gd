extends RefCounted

const SessionDiscovery := preload("res://addons/godot_livemcp/runtime/session_discovery.gd")
const WsServer := preload("res://addons/godot_livemcp/runtime/ws_server.gd")

const ERR_HEADLESS_RENDERING: int = -32020
const ERR_CAPTURE_FAILED: int = -32021

const DEFAULT_FPS: int = 15
const MIN_FPS: int = 1
const MAX_FPS: int = 30
const DEFAULT_JPEG_QUALITY: float = 0.75
const MIN_JPEG_QUALITY: float = 0.3
const MAX_JPEG_QUALITY: float = 0.95
const MIN_CAPTURE_DIM: int = 160
const MAX_CAPTURE_DIM: int = 1920
const MIN_WARMUP_FRAMES: int = 2
const CAPTURE_TIMEOUT_MS: int = 5000
const MINIMIZED_READBACK_DELAY_MS: int = 250

const GAV1_MAGIC_G: int = 0x47
const GAV1_MAGIC_A: int = 0x41
const GAV1_MAGIC_V: int = 0x56
const GAV1_MAGIC_1: int = 0x31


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
	var physics_tick: int = 0
	var meta: Dictionary = {}
	var callback: Callable = Callable()


var _owner: Node = null
var _ws_server: WsServer = null
var _active_actions_provider: Callable = Callable()

var _stream_enabled: bool = false
var _stream_fps: int = DEFAULT_FPS
var _stream_quality: float = DEFAULT_JPEG_QUALITY
var _stream_interval_ms: float = 1000.0 / float(DEFAULT_FPS)
var _next_stream_capture_ms: int = 0
var _last_stream_drawn_frame: int = -1
var _last_stream_sent_ms: int = 0
var _fps_actual: float = 0.0

var _frame_id_counter: int = 0
var _stream_job: EncodeJob = null
var _agent_jobs: Array[EncodeJob] = []
var _pending_captures: Array[Dictionary] = []


func _init(owner: Node, ws_server: WsServer) -> void:
	_owner = owner
	_ws_server = ws_server


static func is_headless() -> bool:
	return DisplayServer.get_name() == "headless"


func is_stream_enabled() -> bool:
	return _stream_enabled


func get_stream_fps() -> int:
	return _stream_fps


func get_stream_quality() -> float:
	return _stream_quality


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
		_next_stream_capture_ms = 0
		_fps_actual = 0.0
		_last_stream_sent_ms = 0
		return

	_stream_enabled = true
	_next_stream_capture_ms = 0


func capture_agent_frame(
	callback: Callable,
	view_override: Dictionary = {},
	jpeg_quality: float = DEFAULT_JPEG_QUALITY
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

	var clamped_quality: float = clampf(jpeg_quality, MIN_JPEG_QUALITY, MAX_JPEG_QUALITY)
	var target_size: Vector2i = _parse_target_size(view_override)
	var current_drawn: int = Engine.get_frames_drawn()
	var min_frame: int = maxi(MIN_WARMUP_FRAMES, current_drawn + 1)

	_pending_captures.append({
		"callback": callback,
		"quality": clamped_quality,
		"target_width": target_size.x,
		"target_height": target_size.y,
		"min_frame": min_frame,
		"started_ms": Time.get_ticks_msec(),
	})


func poll() -> void:
	var now_ms: int = Time.get_ticks_msec()
	_poll_stream_job(now_ms)
	_poll_agent_jobs()

	if is_headless():
		_fail_all_pending_headless()
		return

	_poll_pending_captures(now_ms)
	_poll_stream_trigger(now_ms)


func shutdown() -> void:
	_stream_enabled = false
	_next_stream_capture_ms = 0
	_fps_actual = 0.0
	_last_stream_sent_ms = 0
	_pending_captures.clear()

	if _stream_job != null:
		if _stream_job.task_id >= 0:
			WorkerThreadPool.wait_for_task_completion(_stream_job.task_id)
		_stream_job = null

	for job: EncodeJob in _agent_jobs:
		if job.task_id >= 0:
			WorkerThreadPool.wait_for_task_completion(job.task_id)
	_agent_jobs.clear()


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


static func _encode_job_worker(job: EncodeJob) -> void:
	if job.image == null or job.image.is_empty():
		job.error_code = ERR_INVALID_DATA
		return

	var img: Image = job.image
	if job.target_width > 0 and job.target_height > 0:
		if img.get_width() != job.target_width or img.get_height() != job.target_height:
			img.resize(job.target_width, job.target_height, Image.INTERPOLATE_BILINEAR)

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
	job.error_code = OK
	job.image = null


func _poll_stream_job(now_ms: int) -> void:
	if _stream_job == null:
		return
	if _stream_job.task_id >= 0 and not WorkerThreadPool.is_task_completed(_stream_job.task_id):
		return

	var job: EncodeJob = _stream_job
	_stream_job = null
	if job.task_id >= 0:
		WorkerThreadPool.wait_for_task_completion(job.task_id)

	if not _stream_enabled or job.error_code != OK or job.result_buffer.is_empty():
		return
	if _ws_server == null or not _ws_server.can_send_frame():
		return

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
				job.callback.call(true, {
					"frame_id": job.frame_id,
					"width": job.width,
					"height": job.height,
					"timestamp_ms": job.timestamp_ms,
					"physics_tick": job.physics_tick,
					"meta": job.meta,
					"jpeg_base64": Marshalls.raw_to_base64(job.result_buffer),
				})
			else:
				job.callback.call(false, {
					"code": ERR_CAPTURE_FAILED,
					"message": "CAPTURE_FAILED: Failed to encode JPEG frame",
					"data": {"code": "CAPTURE_FAILED", "error": job.error_code},
				})
		idx -= 1


func _poll_pending_captures(now_ms: int) -> void:
	if _pending_captures.is_empty():
		return

	var drawn_frames: int = Engine.get_frames_drawn()
	var minimized: bool = _is_window_minimized()
	var idx: int = _pending_captures.size() - 1
	while idx >= 0:
		var entry: Dictionary = _pending_captures[idx]
		var min_frame: int = int(entry["min_frame"])
		var started_ms: int = int(entry["started_ms"])
		var elapsed_ms: int = now_ms - started_ms
		var ready_to_try: bool = drawn_frames >= min_frame or (
			minimized and drawn_frames >= MIN_WARMUP_FRAMES and elapsed_ms >= MINIMIZED_READBACK_DELAY_MS
		)

		if ready_to_try:
			var img: Image = _read_main_viewport_image()
			if img != null and not img.is_empty():
				_pending_captures.remove_at(idx)
				var cb: Callable = entry["callback"] as Callable
				var job: EncodeJob = _create_encode_job(
					img,
					float(entry["quality"]),
					int(entry["target_width"]),
					int(entry["target_height"]),
					cb
				)
				if job != null:
					_agent_jobs.append(job)
				idx -= 1
				continue

		if elapsed_ms >= CAPTURE_TIMEOUT_MS:
			_pending_captures.remove_at(idx)
			var fail_cb: Callable = entry["callback"] as Callable
			if fail_cb.is_valid():
				fail_cb.call(false, {
					"code": ERR_CAPTURE_FAILED,
					"message": "CAPTURE_FAILED: Timed out waiting for main viewport frame",
					"data": {"code": "CAPTURE_FAILED", "window_minimized": minimized},
				})
		idx -= 1


func _poll_stream_trigger(now_ms: int) -> void:
	if not _stream_enabled:
		return
	if _stream_job != null:
		return
	if _ws_server == null or not _ws_server.can_send_frame():
		return
	if _next_stream_capture_ms > 0 and now_ms < _next_stream_capture_ms:
		return

	var drawn_frames: int = Engine.get_frames_drawn()
	if drawn_frames < MIN_WARMUP_FRAMES:
		return
	if drawn_frames == _last_stream_drawn_frame and not _is_window_minimized():
		return

	var img: Image = _read_main_viewport_image()
	if img == null or img.is_empty():
		return

	var job: EncodeJob = _create_encode_job(
		img,
		_stream_quality,
		0,
		0,
		Callable()
	)
	if job == null:
		return

	_stream_job = job
	_last_stream_drawn_frame = drawn_frames
	_next_stream_capture_ms = now_ms + int(round(_stream_interval_ms))


func _create_encode_job(
	img: Image,
	quality: float,
	target_width: int,
	target_height: int,
	callback: Callable
) -> EncodeJob:
	_frame_id_counter = (_frame_id_counter + 1) & 0xFFFFFFFF
	var job: EncodeJob = EncodeJob.new()
	job.image = img
	job.quality = quality
	job.target_width = target_width
	job.target_height = target_height
	job.frame_id = _frame_id_counter
	job.timestamp_ms = SessionDiscovery.now_ms()
	job.physics_tick = Engine.get_physics_frames()
	job.callback = callback
	job.meta = _build_meta(img.get_width(), img.get_height())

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


func _read_main_viewport_image() -> Image:
	if _owner == null or not is_instance_valid(_owner):
		return null
	var viewport: Viewport = _owner.get_viewport()
	if viewport == null:
		return null
	var tex: ViewportTexture = viewport.get_texture()
	if tex == null:
		return null
	return tex.get_image()


func _build_meta(width: int, height: int) -> Dictionary:
	var paused: bool = false
	if _owner != null and is_instance_valid(_owner):
		var tree: SceneTree = _owner.get_tree()
		if tree != null:
			paused = tree.paused

	var active_actions: Array[String] = []
	if _active_actions_provider.is_valid():
		var supplied: Variant = _active_actions_provider.call()
		if supplied is Array:
			for item: Variant in supplied as Array:
				active_actions.append(str(item))

	return {
		"view_source": "main",
		"camera_mode": "game_camera",
		"preset": null,
		"width": width,
		"height": height,
		"fps_actual": snappedf(_fps_actual, 0.1) if _stream_enabled else 0.0,
		"paused": paused,
		"time_scale": Engine.time_scale,
		"active_actions": active_actions,
		"camera_pose": _read_active_camera_pose(),
		"window_minimized": _is_window_minimized(),
	}


func _read_active_camera_pose() -> Dictionary:
	if _owner == null or not is_instance_valid(_owner):
		return {}
	var viewport: Viewport = _owner.get_viewport()
	if viewport == null:
		return {}

	var cam3d: Camera3D = viewport.get_camera_3d()
	if cam3d != null:
		var pos3: Vector3 = cam3d.global_position
		var rot3: Vector3 = cam3d.global_rotation_degrees
		return {
			"position": [pos3.x, pos3.y, pos3.z],
			"rotation_deg": [rot3.x, rot3.y, rot3.z],
			"fov": cam3d.fov,
		}

	var cam2d: Camera2D = viewport.get_camera_2d()
	if cam2d != null:
		var pos2: Vector2 = cam2d.global_position
		var zoom2: Vector2 = cam2d.zoom
		return {
			"position": [pos2.x, pos2.y],
			"rotation_deg": rad_to_deg(cam2d.global_rotation),
			"zoom": [zoom2.x, zoom2.y],
		}

	return {}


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


static func _parse_target_size(view_override: Dictionary) -> Vector2i:
	var raw_w: Variant = view_override.get("width", null)
	var raw_h: Variant = view_override.get("height", null)
	var w_ok: bool = raw_w is int or raw_w is float
	var h_ok: bool = raw_h is int or raw_h is float
	if not w_ok or not h_ok:
		return Vector2i.ZERO
	var width: int = clampi(int(raw_w), MIN_CAPTURE_DIM, MAX_CAPTURE_DIM)
	var height: int = clampi(int(raw_h), MIN_CAPTURE_DIM, MAX_CAPTURE_DIM)
	return Vector2i(width, height)
