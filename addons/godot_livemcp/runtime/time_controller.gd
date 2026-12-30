extends RefCounted

const ERR_INVALID_TIME_PARAMS: int = -32040
const ERR_TIME_BUSY: int = -32041

const MIN_TIME_SCALE: float = 0.05
const MAX_TIME_SCALE: float = 10.0
const MAX_STEP_TICKS: int = 600

var _owner: Node = null
var _capture_provider: Callable = Callable()

var _stepping: bool = false
var _awaiting_capture: bool = false
var _step_remaining: int = 0
var _step_target: int = 0
var _step_start_tick: int = 0
var _step_capture_after: bool = false
var _step_callback: Callable = Callable()
var _step_generation: int = 0


func _init(owner: Node, capture_provider: Callable = Callable()) -> void:
	_owner = owner
	_capture_provider = capture_provider


func set_capture_provider(capture_provider: Callable) -> void:
	_capture_provider = capture_provider


func is_stepping() -> bool:
	return _stepping or _awaiting_capture


func execute(params: Dictionary, callback: Callable) -> void:
	var tree: SceneTree = _get_tree()
	if tree == null:
		if callback.is_valid():
			callback.call(false, _make_error(
				ERR_INVALID_TIME_PARAMS,
				"INVALID_TIME_PARAMS: SceneTree is unavailable",
				"INVALID_TIME_PARAMS"
			))
		return

	var command: String = str(params.get("command", "")).strip_edges()
	match command:
		"pause":
			_cancel_pending_step()
			tree.paused = true
			if callback.is_valid():
				callback.call(true, {
					"paused": true,
					"time_scale": Engine.time_scale,
					"physics_tick": Engine.get_physics_frames(),
				})
		"resume":
			_cancel_pending_step()
			tree.paused = false
			if callback.is_valid():
				callback.call(true, {
					"paused": false,
					"time_scale": Engine.time_scale,
					"physics_tick": Engine.get_physics_frames(),
				})
		"set_time_scale":
			var raw_scale: Variant = params.get("time_scale", null)
			if not _is_valid_positive_number(raw_scale):
				if callback.is_valid():
					callback.call(false, _make_error(
						ERR_INVALID_TIME_PARAMS,
						"INVALID_TIME_PARAMS: 'time_scale' must be a finite number > 0",
						"INVALID_TIME_PARAMS"
					))
				return
			Engine.time_scale = clampf(float(raw_scale), MIN_TIME_SCALE, MAX_TIME_SCALE)
			if callback.is_valid():
				callback.call(true, {
					"paused": tree.paused,
					"time_scale": Engine.time_scale,
					"physics_tick": Engine.get_physics_frames(),
				})
		"step_ticks":
			if _stepping or _awaiting_capture:
				if callback.is_valid():
					callback.call(false, _make_error(
						ERR_TIME_BUSY,
						"TIME_BUSY: A step_ticks operation is already in progress",
						"TIME_BUSY"
					))
				return
			var raw_ticks: Variant = params.get("ticks", 1)
			if not _is_exact_int(raw_ticks):
				if callback.is_valid():
					callback.call(false, _make_error(
						ERR_INVALID_TIME_PARAMS,
						"INVALID_TIME_PARAMS: 'ticks' must be an integer between 1 and %d" % MAX_STEP_TICKS,
						"INVALID_TIME_PARAMS"
					))
				return
			var ticks: int = int(raw_ticks)
			if ticks < 1 or ticks > MAX_STEP_TICKS:
				if callback.is_valid():
					callback.call(false, _make_error(
						ERR_INVALID_TIME_PARAMS,
						"INVALID_TIME_PARAMS: 'ticks' must be between 1 and %d" % MAX_STEP_TICKS,
						"INVALID_TIME_PARAMS"
					))
				return
			var capture_after: bool = true
			var raw_capture: Variant = params.get("capture_after", true)
			if raw_capture is bool:
				capture_after = raw_capture as bool

			_step_generation += 1
			_stepping = true
			_step_target = ticks
			_step_remaining = ticks
			_step_start_tick = Engine.get_physics_frames()
			_step_capture_after = capture_after
			_step_callback = callback
			tree.paused = false
		_:
			if callback.is_valid():
				callback.call(false, _make_error(
					ERR_INVALID_TIME_PARAMS,
					"INVALID_TIME_PARAMS: Unknown time.control command '%s'" % command,
					"INVALID_TIME_PARAMS"
				))


func on_physics_tick() -> void:
	if not _stepping:
		return
	_step_remaining -= 1
	if _step_remaining > 0:
		return

	_stepping = false
	var tree: SceneTree = _get_tree()
	if tree != null:
		tree.paused = true

	var end_tick: int = Engine.get_physics_frames()
	var result: Dictionary = {
		"paused": true,
		"time_scale": Engine.time_scale,
		"physics_tick": end_tick,
		"started_tick": _step_start_tick,
		"ended_tick": end_tick,
		"stepped_ticks": _step_target,
	}

	var cb: Callable = _step_callback
	var want_capture: bool = _step_capture_after
	var req_gen: int = _step_generation
	_step_callback = Callable()
	_step_capture_after = false

	if not want_capture or not _capture_provider.is_valid():
		if cb.is_valid():
			cb.call(true, result)
		return

	_awaiting_capture = true
	_step_callback = cb
	_capture_provider.call(
		func(ok: bool, payload: Dictionary) -> void:
			if req_gen != _step_generation:
				return
			_awaiting_capture = false
			var done_cb: Callable = _step_callback
			_step_callback = Callable()
			if ok:
				result["frame"] = payload
			else:
				result["frame_error"] = payload
			if done_cb.is_valid():
				done_cb.call(true, result),
		{},
		0.75
	)


func on_client_disconnected() -> void:
	if _stepping:
		var tree: SceneTree = _get_tree()
		if tree != null:
			tree.paused = true
	_step_generation += 1
	_stepping = false
	_awaiting_capture = false
	_step_remaining = 0
	_step_target = 0
	_step_capture_after = false
	_step_callback = Callable()


func _cancel_pending_step() -> void:
	_step_generation += 1
	if not _stepping and not _awaiting_capture:
		return
	_stepping = false
	_awaiting_capture = false
	_step_remaining = 0
	_step_target = 0
	_step_capture_after = false
	var cb: Callable = _step_callback
	_step_callback = Callable()
	if cb.is_valid():
		cb.call(false, _make_error(
			ERR_TIME_BUSY,
			"TIME_STEP_CANCELLED: Active step_ticks was cancelled by another time command",
			"TIME_STEP_CANCELLED"
		))


func _get_tree() -> SceneTree:
	if _owner == null or not is_instance_valid(_owner):
		return null
	return _owner.get_tree()


static func _is_valid_positive_number(value: Variant) -> bool:
	if not (value is int or value is float) or (value is bool):
		return false
	var f: float = float(value)
	return is_finite(f) and f > 0.0


static func _is_exact_int(value: Variant) -> bool:
	if value is bool:
		return false
	if value is int:
		return true
	if value is float:
		var f: float = value as float
		return is_finite(f) and floor(f) == f
	return false


static func _make_error(code: int, message: String, rpc_code: String) -> Dictionary:
	return {
		"code": code,
		"message": message,
		"data": {"code": rpc_code},
	}
