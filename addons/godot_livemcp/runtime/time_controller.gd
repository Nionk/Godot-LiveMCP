extends RefCounted

const ERR_INVALID_TIME_PARAMS: int = -32040
const ERR_TIME_BUSY: int = -32041

const MIN_TIME_SCALE: float = 0.05
const MAX_TIME_SCALE: float = 10.0
const MAX_STEP_TICKS: int = 600
const MAX_ALWAYS_SCAN_NODES: int = 2000

var _owner: Node = null
var _capture_provider: Callable = Callable()
var _sim_tick_provider: Callable = Callable()
var _has_pre_physics_gate: bool = false

# PauseArbiter state: separates explicit user/agent pause from temporary freeze locks.
var _user_paused: bool = false
var _freeze_locks: Dictionary = {}
var _pending_freeze_requests: Array[Dictionary] = []
var _pending_user_pause_after_step: bool = false
var _pending_user_pause_callbacks: Array[Callable] = []
var _pending_pause_command_callbacks: Array[Callable] = []

var _stepping: bool = false
var _pending_unpause_for_step: bool = false
var _pending_pause_after_step: bool = false
var _awaiting_capture: bool = false
var _step_remaining: int = 0
var _step_target: int = 0
var _step_start_tick: int = 0
var _step_start_sim_tick: int = 0
var _step_end_tick: int = 0
var _step_end_sim_tick: int = 0
var _step_capture_after: bool = false
var _step_callback: Callable = Callable()
var _step_generation: int = 0


func _init(
	owner: Node,
	capture_provider: Callable = Callable(),
	sim_tick_provider: Callable = Callable()
) -> void:
	_owner = owner
	_capture_provider = capture_provider
	_sim_tick_provider = sim_tick_provider


func set_capture_provider(capture_provider: Callable) -> void:
	_capture_provider = capture_provider


func set_sim_tick_provider(sim_tick_provider: Callable) -> void:
	_sim_tick_provider = sim_tick_provider


func set_has_pre_physics_gate(enabled: bool) -> void:
	_has_pre_physics_gate = enabled


func get_sim_tick() -> int:
	if _sim_tick_provider.is_valid():
		return int(_sim_tick_provider.call())
	return Engine.get_physics_frames()


func is_sim_paused() -> bool:
	var tree: SceneTree = _get_tree()
	return tree != null and tree.paused


func is_user_paused() -> bool:
	return _user_paused


func has_freeze_locks() -> bool:
	return not _freeze_locks.is_empty()


func is_stepping() -> bool:
	return _stepping or _pending_unpause_for_step or _pending_pause_after_step or _awaiting_capture


func set_user_paused(paused_val: bool) -> void:
	_user_paused = paused_val
	_pending_user_pause_after_step = false
	_pending_user_pause_callbacks.clear()
	_reconcile_pause()


func acquire_freeze_lock(lock_id: String) -> void:
	if lock_id.is_empty():
		return
	var tree: SceneTree = _get_tree()
	if _freeze_locks.is_empty() and not _stepping and not _pending_pause_after_step and tree != null:
		_user_paused = tree.paused
	_freeze_locks[lock_id] = true
	_reconcile_pause()


func acquire_freeze_lock_after_physics_step(lock_id: String, on_frozen: Callable) -> void:
	if lock_id.is_empty():
		return
	_pending_freeze_requests.append({
		"lock_id": lock_id,
		"callback": on_frozen,
	})


func release_freeze_lock(lock_id: String) -> void:
	_freeze_locks.erase(lock_id)
	for i: int in range(_pending_freeze_requests.size() - 1, -1, -1):
		if str(_pending_freeze_requests[i].get("lock_id", "")) == lock_id:
			_pending_freeze_requests.remove_at(i)
	_reconcile_pause()


func request_user_pause_after_physics_step(on_paused: Callable = Callable()) -> void:
	_pending_user_pause_after_step = true
	if on_paused.is_valid():
		_pending_user_pause_callbacks.append(on_paused)


func cancel_all_for_scene_reload(unpause: bool) -> void:
	_cancel_pending_step_with_code("SCENE_RELOADED", "SCENE_RELOADED: Active step_ticks cancelled by scene reload")
	_freeze_locks.clear()
	_pending_freeze_requests.clear()
	_pending_user_pause_after_step = false
	_pending_user_pause_callbacks.clear()
	_flush_cancelled_pause_commands()
	if unpause:
		_user_paused = false
	_reconcile_pause()


func _reconcile_pause() -> void:
	var tree: SceneTree = _get_tree()
	if tree == null:
		return
	if _stepping or _pending_pause_after_step:
		tree.paused = false
		return
	tree.paused = _user_paused or (not _freeze_locks.is_empty())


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
			var was_paused: bool = tree.paused
			_cancel_pending_step()
			_user_paused = true
			if not was_paused and _has_pre_physics_gate and _freeze_locks.is_empty():
				# Wait for PrePhysicsGate (-32768) so the last unpaused tick's PhysicsServer.step()
				# flushes RigidBody transforms/velocities via flush_queries() before pausing.
				_pending_user_pause_after_step = true
				if callback.is_valid():
					_pending_pause_command_callbacks.append(callback)
			else:
				_pending_user_pause_after_step = false
				_pending_user_pause_callbacks.clear()
				_reconcile_pause()
				if callback.is_valid():
					var eng_tick: int = Engine.get_physics_frames()
					callback.call(true, {
						"sim_paused": tree.paused,
						"paused": tree.paused,
						"time_scale": Engine.time_scale,
						"sim_tick": get_sim_tick(),
						"engine_physics_tick": eng_tick,
						"physics_tick": eng_tick,
						"render_frame": Engine.get_frames_drawn(),
						"always_process_node_count": count_always_process_nodes(tree),
					})
		"resume":
			_cancel_pending_step()
			_user_paused = false
			_pending_user_pause_after_step = false
			_pending_user_pause_callbacks.clear()
			_flush_cancelled_pause_commands()
			_reconcile_pause()
			if callback.is_valid():
				var eng_tick_r: int = Engine.get_physics_frames()
				callback.call(true, {
					"sim_paused": tree.paused,
					"paused": tree.paused,
					"time_scale": Engine.time_scale,
					"sim_tick": get_sim_tick(),
					"engine_physics_tick": eng_tick_r,
					"physics_tick": eng_tick_r,
					"render_frame": Engine.get_frames_drawn(),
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
				var eng_tick_s: int = Engine.get_physics_frames()
				callback.call(true, {
					"sim_paused": tree.paused,
					"paused": tree.paused,
					"time_scale": Engine.time_scale,
					"sim_tick": get_sim_tick(),
					"engine_physics_tick": eng_tick_s,
					"physics_tick": eng_tick_s,
					"render_frame": Engine.get_frames_drawn(),
				})
		"step_ticks":
			if is_stepping():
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
			_pending_pause_after_step = false
			_step_target = ticks
			_step_remaining = ticks
			_step_start_tick = Engine.get_physics_frames()
			_step_start_sim_tick = get_sim_tick()
			_step_capture_after = capture_after
			_step_callback = callback
			_user_paused = true
			if tree.paused and _has_pre_physics_gate and Engine.is_in_physics_frame():
				# Never unpause mid-physics-tick: doing so would execute PhysicsServer.step()
				# for the current paused tick where _physics_process never ran on game nodes.
				_stepping = false
				_pending_unpause_for_step = true
			else:
				_pending_unpause_for_step = false
				_stepping = true
				tree.paused = false
		_:
			if callback.is_valid():
				callback.call(false, _make_error(
					ERR_INVALID_TIME_PARAMS,
					"INVALID_TIME_PARAMS: Unknown time.control command '%s'" % command,
					"INVALID_TIME_PARAMS"
				))


func on_pre_physics_tick() -> void:
	# Runs at physics priority -32768 (PROCESS_MODE_ALWAYS), right AFTER the previous tick's
	# PhysicsServer3D/2D.step() + sync() + flush_queries(), and BEFORE SimClock or any game node
	# runs on the next tick.
	if _pending_unpause_for_step:
		_pending_unpause_for_step = false
		_stepping = true
		_step_start_tick = maxi(0, Engine.get_physics_frames() - 1)
		_step_start_sim_tick = get_sim_tick()
		var step_tree: SceneTree = _get_tree()
		if step_tree != null:
			step_tree.paused = false
		return

	var did_step_pause: bool = false
	if _pending_pause_after_step:
		_pending_pause_after_step = false
		_user_paused = true
		_reconcile_pause()
		did_step_pause = true

	var freeze_callbacks: Array[Callable] = []
	if not _pending_freeze_requests.is_empty():
		var tree: SceneTree = _get_tree()
		if _freeze_locks.is_empty() and not _stepping and tree != null:
			_user_paused = tree.paused
		var batch: Array[Dictionary] = _pending_freeze_requests.duplicate()
		_pending_freeze_requests.clear()
		for req: Dictionary in batch:
			var lock_id: String = str(req.get("lock_id", ""))
			if not lock_id.is_empty():
				_freeze_locks[lock_id] = true
			var cb: Callable = req.get("callback", Callable()) as Callable
			if cb.is_valid():
				freeze_callbacks.append(cb)
		_reconcile_pause()

	var pause_callbacks: Array[Callable] = []
	var pause_cmd_callbacks: Array[Callable] = []
	if _pending_user_pause_after_step:
		_pending_user_pause_after_step = false
		_user_paused = true
		_reconcile_pause()
		pause_callbacks = _pending_user_pause_callbacks.duplicate()
		_pending_user_pause_callbacks.clear()
		pause_cmd_callbacks = _pending_pause_command_callbacks.duplicate()
		_pending_pause_command_callbacks.clear()

	if did_step_pause:
		_complete_step_after_pause()

	for fcb: Callable in freeze_callbacks:
		if fcb.is_valid():
			fcb.call()

	for pcb: Callable in pause_callbacks:
		if pcb.is_valid():
			pcb.call()

	if not pause_cmd_callbacks.is_empty():
		var p_tree: SceneTree = _get_tree()
		var p_eng_tick: int = Engine.get_physics_frames()
		var p_payload: Dictionary = {
			"sim_paused": p_tree != null and p_tree.paused,
			"paused": p_tree != null and p_tree.paused,
			"time_scale": Engine.time_scale,
			"sim_tick": get_sim_tick(),
			"engine_physics_tick": p_eng_tick,
			"physics_tick": p_eng_tick,
			"render_frame": Engine.get_frames_drawn(),
			"always_process_node_count": count_always_process_nodes(p_tree) if p_tree != null else 0,
		}
		for ccb: Callable in pause_cmd_callbacks:
			if ccb.is_valid():
				ccb.call(true, p_payload.duplicate(true))


func on_physics_tick() -> void:
	if not _stepping:
		return
	_step_remaining -= 1
	if _step_remaining > 0:
		return

	# Do NOT set tree.paused = true here! Setting tree.paused = true inside _physics_process
	# calls PhysicsServer3D/2D.set_active(false) BEFORE PhysicsServer.step() runs for tick N,
	# skipping RigidBody integration on tick N. Defer pausing to on_pre_physics_tick() (-32768)
	# right after tick N's PhysicsServer.step() + flush_queries() finish.
	_stepping = false
	_pending_pause_after_step = true
	_step_end_tick = Engine.get_physics_frames()
	_step_end_sim_tick = get_sim_tick()


func _complete_step_after_pause() -> void:
	var tree: SceneTree = _get_tree()
	var end_engine_tick: int = _step_end_tick if _step_end_tick > 0 else Engine.get_physics_frames()
	var end_sim_tick: int = _step_end_sim_tick if _step_end_sim_tick >= _step_start_sim_tick else get_sim_tick()
	var result: Dictionary = {
		"sim_paused": true,
		"paused": true,
		"time_scale": Engine.time_scale,
		"sim_tick": end_sim_tick,
		"engine_physics_tick": end_engine_tick,
		"physics_tick": end_engine_tick,
		"render_frame": Engine.get_frames_drawn(),
		"started_sim_tick": _step_start_sim_tick,
		"ended_sim_tick": end_sim_tick,
		"started_tick": _step_start_tick,
		"ended_tick": end_engine_tick,
		"stepped_ticks": _step_target,
	}
	if tree != null:
		result["always_process_node_count"] = count_always_process_nodes(tree)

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
	var cap_cb: Callable = func(ok: bool, payload: Dictionary) -> void:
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
			done_cb.call(true, result)

	var arg_count: int = _capture_provider.get_argument_count()
	if arg_count >= 5:
		_capture_provider.call(cap_cb, {}, 0.75, "exact_freeze", true)
	elif arg_count == 4:
		_capture_provider.call(cap_cb, {}, 0.75, "exact_freeze")
	else:
		_capture_provider.call(cap_cb, {}, 0.75)


func on_client_disconnected() -> void:
	var was_stepping: bool = _stepping or _pending_unpause_for_step or _pending_pause_after_step
	_step_generation += 1
	_stepping = false
	_pending_unpause_for_step = false
	_pending_pause_after_step = false
	_awaiting_capture = false
	_step_remaining = 0
	_step_target = 0
	_step_capture_after = false
	_step_callback = Callable()
	_freeze_locks.clear()
	_pending_freeze_requests.clear()
	_pending_user_pause_after_step = false
	_pending_user_pause_callbacks.clear()
	_pending_pause_command_callbacks.clear()
	if was_stepping:
		_user_paused = true
	_reconcile_pause()


func _flush_cancelled_pause_commands() -> void:
	if _pending_pause_command_callbacks.is_empty():
		return
	var cbs: Array[Callable] = _pending_pause_command_callbacks.duplicate()
	_pending_pause_command_callbacks.clear()
	for cb: Callable in cbs:
		if cb.is_valid():
			cb.call(false, _make_error(
				ERR_TIME_BUSY,
				"TIME_STEP_CANCELLED: Pending pause was superseded by resume",
				"TIME_STEP_CANCELLED"
			))


func _cancel_pending_step() -> void:
	_cancel_pending_step_with_code(
		"TIME_STEP_CANCELLED",
		"TIME_STEP_CANCELLED: Active step_ticks was cancelled by another time command"
	)


func _cancel_pending_step_with_code(rpc_code: String, message: String) -> void:
	_step_generation += 1
	if not _stepping and not _pending_unpause_for_step and not _pending_pause_after_step and not _awaiting_capture:
		return
	_stepping = false
	_pending_unpause_for_step = false
	_pending_pause_after_step = false
	_awaiting_capture = false
	_step_remaining = 0
	_step_target = 0
	_step_capture_after = false
	var cb: Callable = _step_callback
	_step_callback = Callable()
	if cb.is_valid():
		cb.call(false, _make_error(ERR_TIME_BUSY, message, rpc_code))


func count_always_process_nodes(tree: SceneTree) -> int:
	if tree == null or tree.root == null:
		return 0
	var count: int = 0
	var visited: int = 0
	var queue: Array[Node] = [tree.root]
	while not queue.is_empty() and visited < MAX_ALWAYS_SCAN_NODES:
		var node: Node = queue.pop_front() as Node
		if node == null or not is_instance_valid(node):
			continue
		visited += 1
		if node != tree.root:
			if _is_internal_bridge_node(node):
				continue
			if node.process_mode == Node.PROCESS_MODE_ALWAYS:
				count += 1
		for i: int in range(node.get_child_count()):
			var child: Node = node.get_child(i)
			if child != null and is_instance_valid(child):
				queue.append(child)
	return count


func _is_internal_bridge_node(node: Node) -> bool:
	if _owner != null and is_instance_valid(_owner):
		if node == _owner or _owner.is_ancestor_of(node):
			return true
		var owner_parent: Node = _owner.get_parent()
		if owner_parent != null and is_instance_valid(owner_parent) and String(owner_parent.name) == "GodotLiveMCP":
			if node == owner_parent or owner_parent.is_ancestor_of(node):
				return true
	return String(node.name) == "GodotLiveMCP"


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
