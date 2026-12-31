extends RefCounted

const Telemetry := preload("res://addons/godot_livemcp/runtime/telemetry.gd")
const WatchpointEngine := preload("res://addons/godot_livemcp/runtime/watchpoint_engine.gd")

const ERR_PERMISSION_DENIED: int = -32030
const ERR_INVALID_INPUT: int = -32031
const ERR_INPUT_BUSY: int = -32032
const ERR_SIM_PAUSED: int = -32042

const MAX_SEQUENCE_CAPTURES: int = 16
const MAX_SEQUENCE_STEPS: int = 256
const MAX_DURATION_TICKS: int = 6000
const MAX_DURATION_MS: int = 120000
const DEFAULT_TAP_TICKS: int = 2
const DEFAULT_HOLD_TICKS: int = 10
const DEFAULT_DOUBLE_TAP_GAP_TICKS: int = 4
const DEFAULT_DRAG_TICKS: int = 8
const MAX_TELEMETRY_SAMPLES_CAP: int = 600
const DEFAULT_MAX_TELEMETRY_SAMPLES: int = 240
const MAX_TRACKED_NODES: int = 16
const MAX_TRACKED_PROPS_PER_NODE: int = 16
const VALID_TELEMETRY_MODES: PackedStringArray = ["none", "on_capture", "per_tick"]
const VALID_TELEMETRY_DIFF_MODES: PackedStringArray = ["full", "delta"]

const VALID_KINDS: PackedStringArray = [
	"action",
	"key",
	"mouse_move",
	"mouse_button",
	"mouse_click",
	"mouse_drag",
	"mouse_wheel",
]
const VALID_MODES: PackedStringArray = ["press", "release", "tap", "hold", "double_tap"]
const VALID_STEP_TYPES: PackedStringArray = [
	"action",
	"key",
	"mouse_move",
	"mouse_button",
	"mouse_click",
	"mouse_drag",
	"mouse_wheel",
	"capture",
	"burst",
	"marker",
	"wait",
]

var _owner: Node = null
var _capture_provider: Callable = Callable()
var _telemetry_provider: Callable = Callable()
var _sim_tick_provider: Callable = Callable()
var _pause_arbiter: Object = null
var _log_capture: Object = null
var _watchpoints: WatchpointEngine = null
var _has_pre_physics_hook: bool = false
var _active_seq_freeze_locks: Array[String] = []

var _held_actions: Dictionary = {}
var _held_keys: Dictionary = {}
var _held_mouse_buttons: Dictionary = {}
var _virtual_mouse_position: Vector2 = Vector2.ZERO
var _mouse_entered_sent: bool = false

var _active_tasks: Array[Dictionary] = []
var _active_sequence: Dictionary = {}
var _sequence_generation: int = 0
var _next_task_id: int = 1


func _init(owner: Node, capture_provider: Callable = Callable()) -> void:
	_owner = owner
	_capture_provider = capture_provider


func set_capture_provider(capture_provider: Callable) -> void:
	_capture_provider = capture_provider


func set_telemetry_provider(telemetry_provider: Callable) -> void:
	_telemetry_provider = telemetry_provider


func set_sim_tick_provider(provider: Callable) -> void:
	_sim_tick_provider = provider


func set_pause_arbiter(arbiter: Object) -> void:
	_pause_arbiter = arbiter


func set_has_pre_physics_hook(enabled: bool) -> void:
	_has_pre_physics_hook = enabled


func set_log_capture(log_capture: Object) -> void:
	_log_capture = log_capture


func _disarm_watchpoints() -> void:
	if _watchpoints != null:
		_watchpoints.disarm()


func _get_sim_tick() -> int:
	if _sim_tick_provider.is_valid():
		return int(_sim_tick_provider.call())
	return Engine.get_physics_frames()


func _release_all_sequence_freeze_locks() -> void:
	if _pause_arbiter != null and _pause_arbiter.has_method("release_freeze_lock"):
		for lock_id: String in _active_seq_freeze_locks:
			_pause_arbiter.call("release_freeze_lock", lock_id)
	_active_seq_freeze_locks.clear()


func get_virtual_mouse_position() -> Vector2:
	return _virtual_mouse_position


func get_active_actions() -> Array[String]:
	var active: Array[String] = []
	var action_keys: Array = _held_actions.keys()
	action_keys.sort()
	for action_name: Variant in action_keys:
		active.append(str(action_name))

	var key_labels: Array[String] = []
	for key_id: Variant in _held_keys.keys():
		key_labels.append("key:%s" % str(_held_keys[key_id]))
	key_labels.sort()
	for key_label: String in key_labels:
		active.append(key_label)

	var btn_keys: Array = _held_mouse_buttons.keys()
	btn_keys.sort()
	for btn_raw: Variant in btn_keys:
		active.append("mouse:%s" % _mouse_button_label(int(btn_raw)))
	return active


func list_actions() -> Dictionary:
	var game_actions: Array[String] = []
	var builtin_ui_actions: Array[String] = []
	for action_sn: StringName in InputMap.get_actions():
		var action_name: String = String(action_sn)
		if action_name.begins_with("ui_"):
			builtin_ui_actions.append(action_name)
		else:
			game_actions.append(action_name)
	game_actions.sort()
	builtin_ui_actions.sort()
	return {
		"game_actions": game_actions,
		"builtin_ui_actions": builtin_ui_actions,
	}


func cancel_all(drop_callbacks: bool = false) -> Array[String]:
	_sequence_generation += 1
	var released: Array[String] = []

	var pending_tasks: Array[Dictionary] = _active_tasks.duplicate()
	_active_tasks.clear()

	if not _active_sequence.is_empty():
		var seq: Dictionary = _active_sequence
		_active_sequence = {}
		_disarm_watchpoints()
		_release_all_sequence_freeze_locks()
		if not drop_callbacks:
			var seq_cb: Callable = seq.get("callback", Callable()) as Callable
			if seq_cb.is_valid():
				var cancel_tree: SceneTree = _get_tree()
				var cancel_paused: bool = cancel_tree != null and cancel_tree.paused
				var cancel_eng_tick: int = Engine.get_physics_frames()
				var cancel_sim_tick: int = _get_sim_tick()
				var cancel_res: Dictionary = {
					"ok": true,
					"cancelled": true,
					"sim_paused": cancel_paused,
					"paused": cancel_paused,
					"sim_tick": cancel_sim_tick,
					"started_sim_tick": int(seq.get("started_sim_tick", cancel_sim_tick)),
					"ended_sim_tick": cancel_sim_tick,
					"engine_physics_tick": cancel_eng_tick,
					"started_while_paused": bool(seq.get("started_while_paused", false)),
					"timeline": seq.get("timeline", []),
					"frames": _compact_frames(seq.get("frames", []) as Array),
				}
				if str(seq.get("record_telemetry", "none")) == "per_tick":
					cancel_res["telemetry_samples"] = seq.get("telemetry_samples", [])
					cancel_res["telemetry_truncated"] = bool(seq.get("telemetry_truncated", false))
				seq_cb.call(true, cancel_res)

	var action_keys: Array = _held_actions.keys().duplicate()
	for action_name: Variant in action_keys:
		var name_str: String = str(action_name)
		_inject_action(name_str, false, 0.0)
		released.append(name_str)

	var key_ids: Array = _held_keys.keys().duplicate()
	for key_id_raw: Variant in key_ids:
		var kc: Key = int(key_id_raw) as Key
		var key_label: String = str(_held_keys[key_id_raw])
		_inject_key(key_label, kc, false)
		released.append("key:%s" % key_label)

	var btn_keys: Array = _held_mouse_buttons.keys().duplicate()
	for btn_raw: Variant in btn_keys:
		var btn: MouseButton = int(btn_raw) as MouseButton
		var last_pos: Vector2 = _held_mouse_buttons.get(btn_raw, _virtual_mouse_position) as Vector2
		_inject_mouse_button(btn, last_pos, false, false, false)
		released.append("mouse:%s" % _mouse_button_label(btn))

	Input.flush_buffered_events()

	if not drop_callbacks:
		var end_tick: int = Engine.get_physics_frames()
		for task: Dictionary in pending_tasks:
			var cb: Callable = task.get("callback", Callable()) as Callable
			if cb.is_valid():
				cb.call(true, {
					"ok": true,
					"completed": false,
					"cancelled": true,
					"started_tick": int(task.get("started_tick", end_tick)),
					"ended_tick": end_tick,
					"active_actions": get_active_actions(),
				})

	released.sort()
	return released


func send(params: Dictionary, callback: Callable) -> void:
	var prepared: Dictionary = _prepare_input_spec(params)
	if not bool(prepared.get("ok", false)):
		if callback.is_valid():
			callback.call(false, prepared["error"] as Dictionary)
		return

	var spec: Dictionary = prepared["spec"] as Dictionary
	var warp_err: Dictionary = _check_warp_permission(bool(spec.get("warp_mouse", false)))
	if not warp_err.is_empty():
		if callback.is_valid():
			callback.call(false, warp_err)
		return

	var kind: String = str(spec["kind"])
	var mode: String = str(spec["mode"])
	var want_wait: bool = true
	var raw_wait: Variant = params.get("wait", true)
	if raw_wait is bool:
		want_wait = raw_wait as bool
	var start_tick: int = Engine.get_physics_frames()

	var is_timed: bool = _is_timed_input(kind, mode)
	if not is_timed:
		_execute_instant_input(spec)
		if callback.is_valid():
			var instant_res: Dictionary = {
				"ok": true,
				"completed": true,
				"started_tick": start_tick,
				"ended_tick": Engine.get_physics_frames(),
				"active_actions": get_active_actions(),
			}
			_attach_resolved_position(instant_res, spec)
			callback.call(true, instant_res)
		return

	var task_cb: Callable = callback if want_wait else Callable()
	_start_timed_task(spec, task_cb, false)
	if not want_wait and callback.is_valid():
		var async_res: Dictionary = {
			"ok": true,
			"completed": false,
			"started_tick": start_tick,
			"ended_tick": null,
			"active_actions": get_active_actions(),
		}
		_attach_resolved_position(async_res, spec)
		callback.call(true, async_res)


func run_sequence(params: Dictionary, callback: Callable) -> void:
	if not _active_sequence.is_empty():
		if callback.is_valid():
			callback.call(false, _make_error(
				ERR_INPUT_BUSY,
				"INPUT_BUSY: Another input sequence is already running",
				"INPUT_BUSY"
			))
		return

	var raw_steps: Variant = params.get("steps", null)
	if not (raw_steps is Array):
		if callback.is_valid():
			callback.call(false, _make_error(
				ERR_INVALID_INPUT,
				"INVALID_INPUT: 'steps' must be an array of step objects",
				"INVALID_INPUT"
			))
		return

	var step_list: Array = raw_steps as Array
	if step_list.size() > MAX_SEQUENCE_STEPS:
		if callback.is_valid():
			callback.call(false, _make_error(
				ERR_INVALID_INPUT,
				"INVALID_INPUT: Sequence exceeds max %d steps" % MAX_SEQUENCE_STEPS,
				"INVALID_INPUT"
			))
		return

	var capture_interval_ticks: int = maxi(0, _to_int(params.get("capture_interval_ticks", 0), 0))
	var capture_interval_ms: int = maxi(0, _to_int(params.get("capture_interval_ms", 0), 0))
	var max_captures: int = clampi(_to_int(params.get("max_captures", 9), 9), 0, MAX_SEQUENCE_CAPTURES)

	var pause_after: bool = false
	var raw_pause_after: Variant = params.get("pause_after", false)
	if raw_pause_after is bool:
		pause_after = raw_pause_after as bool

	var auto_resume: bool = false
	var raw_auto_resume: Variant = params.get("auto_resume", false)
	if raw_auto_resume is bool:
		auto_resume = raw_auto_resume as bool

	var release_inputs_after: bool = true
	var raw_release_after: Variant = params.get("release_inputs_after", true)
	if raw_release_after is bool:
		release_inputs_after = raw_release_after as bool

	var capture_sync: String = "best_effort"
	var raw_capture_sync: Variant = params.get("capture_sync", null)
	if raw_capture_sync != null:
		if not (raw_capture_sync is String):
			if callback.is_valid():
				callback.call(false, _make_error(
					ERR_INVALID_INPUT,
					"INVALID_INPUT: 'capture_sync' must be 'exact_freeze' or 'best_effort'",
					"INVALID_INPUT"
				))
			return
		capture_sync = (raw_capture_sync as String).strip_edges().to_lower()
		if capture_sync != "exact_freeze" and capture_sync != "best_effort":
			if callback.is_valid():
				callback.call(false, _make_error(
					ERR_INVALID_INPUT,
					"INVALID_INPUT: Unsupported capture_sync '%s' (expected 'exact_freeze' or 'best_effort')" % capture_sync,
					"INVALID_INPUT"
				))
			return

	var record_telemetry: String = "none"
	var raw_tel_mode: Variant = params.get("record_telemetry", "none")
	if raw_tel_mode != null:
		if not (raw_tel_mode is String):
			if callback.is_valid():
				callback.call(false, _make_error(
					ERR_INVALID_INPUT,
					"INVALID_INPUT: 'record_telemetry' must be 'none', 'on_capture', or 'per_tick'",
					"INVALID_INPUT"
				))
			return
		record_telemetry = (raw_tel_mode as String).strip_edges().to_lower()
		if not VALID_TELEMETRY_MODES.has(record_telemetry):
			if callback.is_valid():
				callback.call(false, _make_error(
					ERR_INVALID_INPUT,
					"INVALID_INPUT: Unsupported record_telemetry '%s' (expected 'none', 'on_capture', or 'per_tick')" % record_telemetry,
					"INVALID_INPUT"
				))
			return

	var tracked_parse: Dictionary = _parse_track_nodes(params.get("track_nodes", null))
	if not bool(tracked_parse.get("ok", false)):
		if callback.is_valid():
			callback.call(false, tracked_parse["error"] as Dictionary)
		return
	var track_nodes_map: Dictionary = tracked_parse["nodes"] as Dictionary
	if not track_nodes_map.is_empty() and record_telemetry == "none":
		record_telemetry = "on_capture"

	var telemetry_interval_ticks: int = clampi(_to_int(params.get("telemetry_interval_ticks", 1), 1), 1, 600)
	var max_telemetry_samples: int = clampi(
		_to_int(params.get("max_telemetry_samples", DEFAULT_MAX_TELEMETRY_SAMPLES), DEFAULT_MAX_TELEMETRY_SAMPLES),
		1,
		MAX_TELEMETRY_SAMPLES_CAP
	)
	var include_performance: bool = false
	var raw_inc_perf: Variant = params.get("include_performance", false)
	if raw_inc_perf is bool:
		include_performance = raw_inc_perf as bool

	var include_custom: bool = true
	var raw_inc_custom: Variant = params.get("include_custom", true)
	if raw_inc_custom is bool:
		include_custom = raw_inc_custom as bool

	var telemetry_diff_mode: String = "full"
	var raw_diff_mode: Variant = params.get("telemetry_diff_mode", "full")
	if raw_diff_mode != null:
		if not (raw_diff_mode is String):
			if callback.is_valid():
				callback.call(false, _make_error(
					ERR_INVALID_INPUT,
					"INVALID_INPUT: 'telemetry_diff_mode' must be 'full' or 'delta'",
					"INVALID_INPUT"
				))
			return
		telemetry_diff_mode = (raw_diff_mode as String).strip_edges().to_lower()
		if not VALID_TELEMETRY_DIFF_MODES.has(telemetry_diff_mode):
			if callback.is_valid():
				callback.call(false, _make_error(
					ERR_INVALID_INPUT,
					"INVALID_INPUT: Unsupported telemetry_diff_mode '%s' (expected 'full' or 'delta')" % telemetry_diff_mode,
					"INVALID_INPUT"
				))
			return

	var wp_parse: Dictionary = WatchpointEngine.parse_config(params.get("stop_on", null))
	if not bool(wp_parse.get("ok", false)):
		if callback.is_valid():
			callback.call(false, wp_parse["error"] as Dictionary)
		return
	var wp_config: Dictionary = wp_parse.get("config", {}) as Dictionary

	var tree: SceneTree = _get_tree()
	var started_while_paused: bool = tree != null and tree.paused

	if step_list.is_empty():
		if pause_after:
			if _pause_arbiter != null and _pause_arbiter.has_method("set_user_paused"):
				_pause_arbiter.call("set_user_paused", true)
			elif tree != null:
				tree.paused = true
		if callback.is_valid():
			var empty_paused: bool = tree != null and tree.paused
			var empty_sim_tick: int = _get_sim_tick()
			var empty_eng_tick: int = Engine.get_physics_frames()
			var empty_res: Dictionary = {
				"ok": true,
				"sim_paused": empty_paused,
				"paused": empty_paused,
				"sim_tick": empty_sim_tick,
				"started_sim_tick": empty_sim_tick,
				"ended_sim_tick": empty_sim_tick,
				"engine_physics_tick": empty_eng_tick,
				"started_while_paused": started_while_paused,
				"active_actions": get_active_actions(),
				"timeline": [],
				"frames": [],
			}
			if record_telemetry == "per_tick":
				empty_res["telemetry_samples"] = []
				empty_res["telemetry_truncated"] = false
				empty_res["telemetry_diff_mode"] = telemetry_diff_mode
			callback.call(true, empty_res)
		return

	if started_while_paused:
		if not auto_resume:
			if callback.is_valid():
				callback.call(false, _make_error(
					ERR_SIM_PAUSED,
					"SIM_PAUSED: SceneTree is currently paused; call time.control('resume') or pass auto_resume=true",
					"SIM_PAUSED"
				))
			return
		if _pause_arbiter != null and _pause_arbiter.has_method("set_user_paused"):
			_pause_arbiter.call("set_user_paused", false)
		elif tree != null:
			tree.paused = false

	var compiled: Dictionary = _compile_sequence_steps(step_list)
	if not bool(compiled.get("ok", false)):
		if callback.is_valid():
			callback.call(false, compiled["error"] as Dictionary)
		return

	var has_watchpoints: bool = not wp_config.is_empty()
	if has_watchpoints:
		if _watchpoints == null:
			_watchpoints = WatchpointEngine.new(_owner)
		var arm_res: Dictionary = _watchpoints.arm(wp_config, tree, _log_capture)
		if not bool(arm_res.get("ok", false)):
			if callback.is_valid():
				callback.call(false, arm_res["error"] as Dictionary)
			return
	else:
		_disarm_watchpoints()

	var compiled_steps: Array[Dictionary] = compiled["steps"] as Array[Dictionary]
	var min_end_tick: int = int(compiled["min_end_tick"])
	var min_end_ms: int = int(compiled["min_end_ms"])
	var now_tick: int = Engine.get_physics_frames()
	var now_sim_tick: int = _get_sim_tick()
	var now_ms: int = Time.get_ticks_msec()

	_sequence_generation += 1
	_active_sequence = {
		"generation": _sequence_generation,
		"started_first_tick": not _has_pre_physics_hook,
		"started_tick": now_tick,
		"started_sim_tick": now_sim_tick,
		"ended_sim_tick": now_sim_tick,
		"started_ms": now_ms,
		"elapsed_ticks": 0,
		"steps": compiled_steps,
		"next_step_idx": 0,
		"due_captures": [],
		"min_end_tick": min_end_tick,
		"min_end_ms": min_end_ms,
		"active_subtasks": 0,
		"steps_done": false,
		"awaiting_pause_after": false,
		"pause_after": pause_after,
		"release_inputs_after": release_inputs_after,
		"pressed_actions": {},
		"pressed_keys": {},
		"pressed_mouse_buttons": {},
		"paused_applied": false,
		"started_while_paused": started_while_paused,
		"capture_sync": capture_sync,
		"record_telemetry": record_telemetry,
		"track_nodes": track_nodes_map,
		"compiled_track_nodes": Telemetry.compile_track_nodes(track_nodes_map),
		"active_marker": "",
		"active_marker_used": false,
		"telemetry_interval_ticks": telemetry_interval_ticks,
		"max_telemetry_samples": max_telemetry_samples,
		"include_performance": include_performance,
		"include_custom": include_custom,
		"telemetry_diff_mode": telemetry_diff_mode,
		"last_telemetry_state": {},
		"next_telemetry_tick": 0,
		"telemetry_samples": [],
		"telemetry_truncated": false,
		"capture_interval_ticks": capture_interval_ticks,
		"capture_interval_ms": capture_interval_ms,
		"next_capture_tick": 0,
		"next_capture_ms": 0,
		"max_captures": max_captures,
		"captures_requested": 0,
		"pending_captures": 0,
		"has_watchpoints": has_watchpoints,
		"triggered": false,
		"triggered_watchpoint": {},
		"trigger_telemetry": {},
		"trigger_logs": [],
		"post_trigger_remaining": 0,
		"post_trigger_pause": true,
		"post_trigger_capture": true,
		"pre_trigger_max": int(wp_config.get("pre_trigger_frames", 0)),
		"pre_trigger_buffer": [],
		"pre_trigger_in_flight": false,
		"pre_trigger_next_tick": 0,
		"timeline": [],
		"frames": [],
		"capture_errors": [],
		"callback": callback,
	}

	if not _has_pre_physics_hook:
		_advance_pre_physics_sequence(0, 0)
		_advance_post_physics_sequence(0, 0)
		_maybe_finalize_sequence()


func on_pre_physics_tick() -> void:
	var tree: SceneTree = _get_tree()
	if tree != null and tree.paused:
		return
	_advance_active_tasks()
	if not _active_sequence.is_empty():
		if bool(_active_sequence.get("steps_done", false)):
			return
		var elapsed_ticks: int = 0
		var elapsed_ms: int = 0
		if not bool(_active_sequence.get("started_first_tick", false)):
			_active_sequence["started_first_tick"] = true
			_active_sequence["started_tick"] = Engine.get_physics_frames()
			_active_sequence["started_sim_tick"] = _get_sim_tick()
			_active_sequence["started_ms"] = Time.get_ticks_msec()
			_active_sequence["elapsed_ticks"] = 0
		else:
			elapsed_ticks = int(_active_sequence["elapsed_ticks"]) + 1
			_active_sequence["elapsed_ticks"] = elapsed_ticks
			elapsed_ms = Time.get_ticks_msec() - int(_active_sequence["started_ms"])
		_advance_pre_physics_sequence(elapsed_ticks, elapsed_ms)


func on_physics_tick() -> void:
	var tree: SceneTree = _get_tree()
	if tree != null and tree.paused:
		return
	if not _has_pre_physics_hook:
		_advance_active_tasks()
	if not _active_sequence.is_empty():
		if bool(_active_sequence.get("steps_done", false)):
			return
		if not bool(_active_sequence.get("started_first_tick", false)):
			return
		var elapsed_ticks: int = int(_active_sequence["elapsed_ticks"])
		var elapsed_ms: int = Time.get_ticks_msec() - int(_active_sequence["started_ms"])
		if not _has_pre_physics_hook:
			elapsed_ticks += 1
			_active_sequence["elapsed_ticks"] = elapsed_ticks
			_advance_pre_physics_sequence(elapsed_ticks, elapsed_ms)
		_advance_post_physics_sequence(elapsed_ticks, elapsed_ms)
		_maybe_finalize_sequence()


func _advance_active_tasks() -> void:
	if _active_tasks.is_empty():
		return
	var now_ms: int = Time.get_ticks_msec()
	var idx: int = 0
	while idx < _active_tasks.size():
		var task: Dictionary = _active_tasks[idx]
		if bool(task.get("skip_next_pre_tick", false)):
			task["skip_next_pre_tick"] = false
			idx += 1
			continue
		var finished: bool = _tick_task(task, now_ms)
		if finished:
			_active_tasks.remove_at(idx)
			var is_subtask: bool = bool(task.get("sequence_subtask", false))
			if is_subtask and not _active_sequence.is_empty():
				var sub_gen: int = int(task.get("sequence_generation", -1))
				if sub_gen == int(_active_sequence.get("generation", -2)):
					_active_sequence["active_subtasks"] = maxi(0, int(_active_sequence["active_subtasks"]) - 1)
			var cb: Callable = task.get("callback", Callable()) as Callable
			if cb.is_valid():
				var done_res: Dictionary = {
					"ok": true,
					"completed": true,
					"started_tick": int(task["started_tick"]),
					"ended_tick": Engine.get_physics_frames(),
					"active_actions": get_active_actions(),
				}
				_attach_resolved_position(done_res, task.get("spec", {}) as Dictionary)
				cb.call(true, done_res)
			continue
		idx += 1


func _tick_task(task: Dictionary, now_ms: int) -> bool:
	var task_type: String = str(task["task_type"])
	task["phase_ticks"] = int(task["phase_ticks"]) + 1
	var phase_ticks: int = int(task["phase_ticks"])
	var use_ms: bool = bool(task.get("use_ms", false))
	var phase_ms: int = now_ms - int(task["phase_started_ms"])

	if task_type == "hold":
		var target_ticks: int = int(task["duration_ticks"])
		var target_ms: int = int(task["duration_ms"])
		var reached: bool = (phase_ms >= target_ms) if use_ms else (phase_ticks >= target_ticks)
		if not reached:
			return false
		_release_spec(task["spec"] as Dictionary)
		return true

	if task_type == "double_tap":
		var stage: int = int(task["stage"])
		var tap_ticks: int = int(task["tap_ticks"])
		var gap_ticks: int = int(task["gap_ticks"])
		var tap_ms: int = int(task["tap_ms"])
		var gap_ms: int = int(task["gap_ms"])
		if stage == 0:
			var done0: bool = (phase_ms >= tap_ms) if use_ms else (phase_ticks >= tap_ticks)
			if not done0:
				return false
			_release_spec(task["spec"] as Dictionary)
			task["stage"] = 1
			task["phase_ticks"] = 0
			task["phase_started_ms"] = now_ms
			return false
		elif stage == 1:
			var done1: bool = (phase_ms >= gap_ms) if use_ms else (phase_ticks >= gap_ticks)
			if not done1:
				return false
			_press_spec(task["spec"] as Dictionary, true)
			task["stage"] = 2
			task["phase_ticks"] = 0
			task["phase_started_ms"] = now_ms
			return false
		else:
			var done2: bool = (phase_ms >= tap_ms) if use_ms else (phase_ticks >= tap_ticks)
			if not done2:
				return false
			_release_spec(task["spec"] as Dictionary)
			return true

	if task_type == "drag":
		var total_ticks: int = int(task["duration_ticks"])
		var total_ms: int = int(task["duration_ms"])
		var t: float = 1.0
		if use_ms and total_ms > 0:
			t = clampf(float(phase_ms) / float(total_ms), 0.0, 1.0)
		elif total_ticks > 0:
			t = clampf(float(phase_ticks) / float(total_ticks), 0.0, 1.0)
		var start_pos: Vector2 = task["start_pos"] as Vector2
		var end_pos: Vector2 = task["end_pos"] as Vector2
		var next_pos: Vector2 = start_pos.lerp(end_pos, t)
		var rel: Vector2 = next_pos - _virtual_mouse_position
		var drag_spec: Dictionary = task["spec"] as Dictionary
		_inject_mouse_motion(next_pos, rel, bool(drag_spec.get("warp_mouse", false)))
		if t < 1.0:
			return false
		_inject_mouse_button(
			int(drag_spec["button"]) as MouseButton,
			end_pos,
			false,
			false,
			bool(drag_spec.get("warp_mouse", false))
		)
		return true

	return true


func _advance_pre_physics_sequence(elapsed_ticks: int, elapsed_ms: int) -> void:
	if _active_sequence.is_empty():
		return
	var seq: Dictionary = _active_sequence
	if bool(seq.get("triggered", false)):
		return
	var steps: Array[Dictionary] = seq["steps"] as Array[Dictionary]
	var timeline: Array = seq["timeline"] as Array
	var due_captures: Array = seq["due_captures"] as Array
	var cur_tick: int = Engine.get_physics_frames()

	while int(seq["next_step_idx"]) < steps.size():
		var idx: int = int(seq["next_step_idx"])
		var step: Dictionary = steps[idx]
		var ready: bool = false
		if bool(step["use_ms"]):
			ready = elapsed_ms >= int(step["at_ms"])
		else:
			ready = elapsed_ticks >= int(step["at_tick"])
		if not ready:
			break

		seq["next_step_idx"] = idx + 1
		var step_type: String = str(step["type"])
		var event_entry: Dictionary = {
			"step_index": int(step["orig_index"]),
			"type": step_type,
			"physics_tick": cur_tick,
			"elapsed_ticks": elapsed_ticks,
			"elapsed_ms": elapsed_ms,
		}
		if step_type == "capture":
			due_captures.append({"step": step, "event_entry": event_entry})
			timeline.append(event_entry)
		elif step_type == "marker":
			var m_label: String = str(step.get("label", ""))
			if m_label.is_empty():
				m_label = "marker_%d" % int(step["orig_index"])
			seq["active_marker"] = m_label
			seq["active_marker_used"] = false
			event_entry["label"] = m_label
			timeline.append(event_entry)
		elif step_type == "wait":
			timeline.append(event_entry)
		else:
			var spec: Dictionary = step["spec"] as Dictionary
			var kind: String = str(spec["kind"])
			var mode: String = str(spec["mode"])
			event_entry["kind"] = kind
			event_entry["mode"] = mode
			if spec.has("action"):
				event_entry["action"] = str(spec["action"])
			if spec.has("key"):
				event_entry["key"] = str(spec["key"])
			if _is_timed_input(kind, mode):
				_start_timed_task(spec, Callable(), true)
			else:
				_execute_instant_input(spec)
				if mode == "press":
					_record_sequence_pressed_input(seq, spec)
			timeline.append(event_entry)


func _advance_post_physics_sequence(elapsed_ticks: int, elapsed_ms: int) -> void:
	if _active_sequence.is_empty():
		return
	var seq: Dictionary = _active_sequence
	var steps: Array[Dictionary] = seq["steps"] as Array[Dictionary]
	var due_captures: Array = seq["due_captures"] as Array
	var cur_tick: int = Engine.get_physics_frames()

	# Post-trigger countdown path (if watchpoint already fired with post_trigger_ticks > 0).
	if bool(seq.get("triggered", false)):
		var rem: int = int(seq.get("post_trigger_remaining", 0))
		if rem > 0:
			rem -= 1
			seq["post_trigger_remaining"] = rem
			if rem <= 0:
				if bool(seq.get("post_trigger_capture", true)) and DisplayServer.get_name() != "headless":
					_trigger_sequence_capture(seq, "post_trigger t=%d" % _get_sim_tick(), {}, 0.75, true)
				_finish_watchpoint_stop(seq, bool(seq.get("post_trigger_pause", true)))
		return

	# Watchpoint evaluation (0 ms idle when has_watchpoints == false).
	if bool(seq.get("has_watchpoints", false)) and _watchpoints != null and _watchpoints.is_armed():
		var wp_tree: SceneTree = _get_tree()
		var wp_hit: Dictionary = _watchpoints.evaluate_tick(wp_tree, _get_sim_tick(), cur_tick, elapsed_ticks)
		if not wp_hit.is_empty():
			var pause_on_trig: bool = _watchpoints.get_pause_on_trigger()
			var cap_on_trig: bool = _watchpoints.get_capture_on_trigger()
			var post_ticks: int = _watchpoints.get_post_trigger_ticks()
			var trig_logs: Array = _watchpoints.collect_trigger_logs(50)
			_watchpoints.disarm()

			seq["triggered"] = true
			seq["triggered_watchpoint"] = wp_hit
			seq["trigger_telemetry"] = _collect_sequence_telemetry(seq, elapsed_ticks, false)
			seq["trigger_logs"] = trig_logs
			_release_sequence_inputs(seq)
			_cancel_sequence_subtasks(seq)

			# Prepend any pre-trigger rolling frames before the trigger capture.
			var pre_buf: Array = seq.get("pre_trigger_buffer", []) as Array
			if not pre_buf.is_empty():
				var f_arr: Array = seq["frames"] as Array
				for pre_item: Variant in pre_buf:
					if pre_item is Dictionary:
						f_arr.append(pre_item as Dictionary)
				pre_buf.clear()

			if cap_on_trig and DisplayServer.get_name() != "headless":
				_trigger_sequence_capture(seq, "trigger t=%d" % _get_sim_tick(), {}, 0.75, true)

			if post_ticks > 0:
				seq["post_trigger_remaining"] = post_ticks
				seq["post_trigger_pause"] = pause_on_trig
				seq["post_trigger_capture"] = cap_on_trig
			else:
				_finish_watchpoint_stop(seq, pause_on_trig)
			return

		# Pre-trigger rolling frame buffer (when requested and graphical).
		var pre_max: int = int(seq.get("pre_trigger_max", 0))
		if pre_max > 0 and DisplayServer.get_name() != "headless" and not bool(seq.get("pre_trigger_in_flight", false)):
			if elapsed_ticks >= int(seq.get("pre_trigger_next_tick", 0)):
				seq["pre_trigger_next_tick"] = elapsed_ticks + 2
				_capture_pre_trigger_frame(seq, pre_max)

	if not due_captures.is_empty():
		var batch: Array = due_captures.duplicate()
		due_captures.clear()
		for item_v: Variant in batch:
			var item: Dictionary = item_v as Dictionary
			var step: Dictionary = item["step"] as Dictionary
			var event_entry: Dictionary = item["event_entry"] as Dictionary
			var label: String = str(step.get("label", ""))
			if label.is_empty():
				label = "step_%d_t=%d" % [int(step["orig_index"]), cur_tick]
			var cap_ok: bool = _trigger_sequence_capture(
				seq,
				label,
				step.get("view_override", {}) as Dictionary,
				float(step.get("jpeg_quality", 0.75))
			)
			event_entry["label"] = label
			event_entry["captured"] = cap_ok
			if not cap_ok:
				event_entry["skipped"] = "max_captures_reached"

	# Interval captures (at most one per tick to avoid duplicate captures).
	var interval_ticks: int = int(seq["capture_interval_ticks"])
	var interval_ms: int = int(seq["capture_interval_ms"])
	var max_caps: int = int(seq["max_captures"])
	if int(seq["captures_requested"]) < max_caps:
		var trigger_interval: bool = false
		if interval_ticks > 0 and elapsed_ticks >= int(seq["next_capture_tick"]):
			trigger_interval = true
			seq["next_capture_tick"] = elapsed_ticks + interval_ticks
		elif interval_ms > 0 and elapsed_ms >= int(seq["next_capture_ms"]):
			trigger_interval = true
			seq["next_capture_ms"] = elapsed_ms + interval_ms
		if trigger_interval:
			var int_label: String = "t=%d" % cur_tick
			var active_marker: String = str(seq.get("active_marker", ""))
			if not active_marker.is_empty() and not bool(seq.get("active_marker_used", false)):
				int_label = "%s t=%d" % [active_marker, cur_tick]
				seq["active_marker_used"] = true
			_trigger_sequence_capture(seq, int_label, {}, 0.75)

	# Per-tick synchronized telemetry sampling when requested.
	if str(seq.get("record_telemetry", "none")) == "per_tick" and elapsed_ticks >= int(seq["next_telemetry_tick"]):
		seq["next_telemetry_tick"] = elapsed_ticks + int(seq["telemetry_interval_ticks"])
		var samples: Array = seq["telemetry_samples"] as Array
		if samples.size() < int(seq["max_telemetry_samples"]):
			var sample: Dictionary = _collect_sequence_telemetry(seq, elapsed_ticks, true)
			if not sample.is_empty():
				samples.append(sample)
		else:
			seq["telemetry_truncated"] = true

	var all_steps_fired: bool = int(seq["next_step_idx"]) >= steps.size()
	var past_min_end: bool = elapsed_ticks >= int(seq["min_end_tick"]) and elapsed_ms >= int(seq["min_end_ms"])
	var no_subtasks: bool = int(seq["active_subtasks"]) <= 0
	if all_steps_fired and past_min_end and no_subtasks:
		_disarm_watchpoints()
		if bool(seq.get("release_inputs_after", true)):
			_release_sequence_inputs(seq)
		seq["steps_done"] = true
		seq["ended_sim_tick"] = _get_sim_tick()
		if bool(seq.get("pause_after", false)) and not bool(seq.get("paused_applied", false)):
			seq["paused_applied"] = true
			if _pause_arbiter != null and _pause_arbiter.has_method("request_user_pause_after_physics_step"):
				var seq_gen: int = int(seq["generation"])
				seq["awaiting_pause_after"] = true
				_pause_arbiter.call(
					"request_user_pause_after_physics_step",
					func() -> void:
						if _active_sequence.is_empty() or int(_active_sequence.get("generation", -1)) != seq_gen:
							return
						_active_sequence["awaiting_pause_after"] = false
						_active_sequence["ended_sim_tick"] = _get_sim_tick()
						_maybe_finalize_sequence()
				)
			else:
				var pause_tree: SceneTree = _get_tree()
				if pause_tree != null:
					pause_tree.paused = true


func _record_sequence_pressed_input(seq: Dictionary, spec: Dictionary) -> void:
	var kind: String = str(spec.get("kind", ""))
	if kind == "action" and spec.has("action"):
		var pa: Dictionary = seq["pressed_actions"] as Dictionary
		pa[str(spec["action"])] = true
	elif kind == "key" and spec.has("keycode"):
		var pk: Dictionary = seq["pressed_keys"] as Dictionary
		pk[int(spec["keycode"])] = str(spec.get("key", ""))
	elif kind == "mouse_button" or kind == "mouse_click":
		var pm: Dictionary = seq["pressed_mouse_buttons"] as Dictionary
		pm[int(spec.get("button", MOUSE_BUTTON_LEFT))] = bool(spec.get("warp_mouse", false))


func _release_sequence_inputs(seq: Dictionary) -> void:
	var pa: Dictionary = seq.get("pressed_actions", {}) as Dictionary
	for action_name: Variant in pa.keys():
		var name_str: String = str(action_name)
		if _held_actions.has(name_str):
			_inject_action(name_str, false, 0.0)
	pa.clear()

	var pk: Dictionary = seq.get("pressed_keys", {}) as Dictionary
	for key_raw: Variant in pk.keys():
		var key_id: int = int(key_raw)
		if _held_keys.has(key_id):
			_inject_key(str(pk[key_raw]), key_id as Key, false)
	pk.clear()

	var pm: Dictionary = seq.get("pressed_mouse_buttons", {}) as Dictionary
	for btn_raw: Variant in pm.keys():
		var btn_id: int = int(btn_raw)
		if _held_mouse_buttons.has(btn_id):
			var pos: Vector2 = _held_mouse_buttons[btn_id] as Vector2
			_inject_mouse_button(btn_id as MouseButton, pos, false, false, false)
	pm.clear()


func _finish_watchpoint_stop(seq: Dictionary, pause_on_trigger: bool) -> void:
	seq["steps_done"] = true
	seq["ended_sim_tick"] = _get_sim_tick()
	if pause_on_trigger and not bool(seq.get("paused_applied", false)):
		seq["paused_applied"] = true
		if _pause_arbiter != null and _pause_arbiter.has_method("request_user_pause_after_physics_step"):
			var seq_gen: int = int(seq["generation"])
			seq["awaiting_pause_after"] = true
			_pause_arbiter.call(
				"request_user_pause_after_physics_step",
				func() -> void:
					if _active_sequence.is_empty() or int(_active_sequence.get("generation", -1)) != seq_gen:
						return
					_active_sequence["awaiting_pause_after"] = false
					_active_sequence["ended_sim_tick"] = _get_sim_tick()
					_maybe_finalize_sequence()
			)
		else:
			var pause_tree: SceneTree = _get_tree()
			if pause_tree != null:
				pause_tree.paused = true


func _cancel_sequence_subtasks(seq: Dictionary) -> void:
	var seq_gen: int = int(seq.get("generation", -1))
	var idx: int = _active_tasks.size() - 1
	while idx >= 0:
		var t: Dictionary = _active_tasks[idx]
		if bool(t.get("sequence_subtask", false)) and int(t.get("sequence_generation", -2)) == seq_gen:
			_release_spec(t["spec"] as Dictionary)
			_active_tasks.remove_at(idx)
		idx -= 1
	seq["active_subtasks"] = 0


func _capture_pre_trigger_frame(seq: Dictionary, pre_max: int) -> void:
	if not _capture_provider.is_valid():
		return
	var seq_gen: int = int(seq["generation"])
	var req_sim: int = _get_sim_tick()
	var req_eng: int = Engine.get_physics_frames()
	var req_ms: int = _now_unix_ms()
	seq["pre_trigger_in_flight"] = true
	var done_pre: Callable = func(ok: bool, payload: Dictionary) -> void:
		if _active_sequence.is_empty() or int(_active_sequence.get("generation", -1)) != seq_gen:
			return
		_active_sequence["pre_trigger_in_flight"] = false
		if not ok or bool(_active_sequence.get("triggered", false)):
			return
		var f_entry: Dictionary = {
			"label": "pre t=%d" % req_sim,
			"frame_id": int(payload.get("frame_id", 0)),
			"width": int(payload.get("width", 0)),
			"height": int(payload.get("height", 0)),
			"sim_tick": int(payload.get("sim_tick", req_sim)),
			"requested_sim_tick": req_sim,
			"captured_sim_tick": int(payload.get("captured_sim_tick", payload.get("sim_tick", req_sim))),
			"engine_physics_tick": int(payload.get("engine_physics_tick", payload.get("physics_tick", req_eng))),
			"physics_tick": int(payload.get("physics_tick", req_eng)),
			"render_frame": int(payload.get("render_frame", Engine.get_frames_drawn())),
			"sync_guarantee": str(payload.get("sync_guarantee", "best_effort")),
			"timestamp_ms": int(payload.get("timestamp_ms", req_ms)),
		}
		if payload.has("jpeg_bytes"):
			f_entry["jpeg_bytes"] = payload["jpeg_bytes"]
		else:
			f_entry["jpeg_base64"] = str(payload.get("jpeg_base64", ""))
		var pre_buf: Array = _active_sequence["pre_trigger_buffer"] as Array
		pre_buf.append(f_entry)
		while pre_buf.size() > pre_max:
			pre_buf.pop_front()
	var arg_count: int = _capture_provider.get_argument_count()
	if arg_count >= 5:
		_capture_provider.call(done_pre, {}, 0.7, "best_effort", false)
	elif arg_count == 4:
		_capture_provider.call(done_pre, {}, 0.7, "best_effort")
	else:
		_capture_provider.call(done_pre, {}, 0.7)


func _trigger_sequence_capture(
	seq: Dictionary,
	label: String,
	view_override: Dictionary,
	jpeg_quality: float,
	bypass_limit: bool = false
) -> bool:
	if not bypass_limit and int(seq["captures_requested"]) >= int(seq["max_captures"]):
		return false
	if not _capture_provider.is_valid():
		return false

	var seq_gen: int = int(seq["generation"])
	var requested_tick: int = Engine.get_physics_frames()
	var requested_sim_tick: int = _get_sim_tick()
	var requested_ms: int = _now_unix_ms()
	var cap_sync: String = str(seq.get("capture_sync", "best_effort"))
	var tel_mode: String = str(seq.get("record_telemetry", "none"))
	var elapsed_at_req: int = int(seq.get("elapsed_ticks", 0))
	var clamped_q: float = clampf(jpeg_quality, 0.3, 0.95)
	var frames_arr: Array = seq["frames"] as Array
	var slot_index: int = frames_arr.size()
	frames_arr.append(null)
	seq["captures_requested"] = int(seq["captures_requested"]) + 1
	seq["pending_captures"] = int(seq["pending_captures"]) + 1

	var start_capture: Callable = func(lock_id: String, already_frozen: bool, pre_tel: Dictionary) -> void:
		if _active_sequence.is_empty() or int(_active_sequence.get("generation", -1)) != seq_gen:
			if not lock_id.is_empty() and _pause_arbiter != null and _pause_arbiter.has_method("release_freeze_lock"):
				_pause_arbiter.call("release_freeze_lock", lock_id)
				_active_seq_freeze_locks.erase(lock_id)
			return
		var frame_telemetry: Dictionary = pre_tel
		if frame_telemetry.is_empty() and (tel_mode == "on_capture" or tel_mode == "per_tick"):
			frame_telemetry = _collect_sequence_telemetry(_active_sequence, elapsed_at_req)
		var actual_req_sim: int = _get_sim_tick() if already_frozen else requested_sim_tick
		var done_cb: Callable = func(ok: bool, payload: Dictionary) -> void:
			if not lock_id.is_empty():
				if _pause_arbiter != null and _pause_arbiter.has_method("release_freeze_lock"):
					_pause_arbiter.call("release_freeze_lock", lock_id)
				_active_seq_freeze_locks.erase(lock_id)
			if _active_sequence.is_empty() or int(_active_sequence.get("generation", -1)) != seq_gen:
				return
			var cur_seq: Dictionary = _active_sequence
			cur_seq["pending_captures"] = maxi(0, int(cur_seq["pending_captures"]) - 1)
			var cur_frames: Array = cur_seq["frames"] as Array
			if ok:
				if slot_index >= 0 and slot_index < cur_frames.size():
					var frame_entry: Dictionary = {
						"label": label,
						"frame_id": int(payload.get("frame_id", 0)),
						"width": int(payload.get("width", 0)),
						"height": int(payload.get("height", 0)),
						"sim_tick": int(payload.get("sim_tick", actual_req_sim)),
						"requested_sim_tick": actual_req_sim,
						"captured_sim_tick": int(payload.get("captured_sim_tick", payload.get("sim_tick", actual_req_sim))),
						"engine_physics_tick": int(payload.get("engine_physics_tick", payload.get("physics_tick", requested_tick))),
						"physics_tick": int(payload.get("physics_tick", requested_tick)),
						"render_frame": int(payload.get("render_frame", Engine.get_frames_drawn())),
						"sync_guarantee": str(payload.get("sync_guarantee", "exact" if already_frozen else "best_effort")),
						"physics_interpolation_enabled": bool(payload.get("physics_interpolation_enabled", false)),
						"physics_interpolation_fraction": float(payload.get("physics_interpolation_fraction", 0.0)),
						"timestamp_ms": int(payload.get("timestamp_ms", requested_ms)),
					}
					if payload.has("jpeg_bytes"):
						frame_entry["jpeg_bytes"] = payload["jpeg_bytes"]
					else:
						frame_entry["jpeg_base64"] = str(payload.get("jpeg_base64", ""))
					if payload.has("_timing"):
						frame_entry["_timing"] = payload["_timing"]
					if not frame_telemetry.is_empty():
						frame_entry["telemetry"] = frame_telemetry
					cur_frames[slot_index] = frame_entry
			else:
				var errors_arr: Array = cur_seq["capture_errors"] as Array
				errors_arr.append({
					"label": label,
					"sim_tick": actual_req_sim,
					"physics_tick": requested_tick,
					"timestamp_ms": requested_ms,
					"code": int(payload.get("code", -32021)),
					"message": str(payload.get("message", "CAPTURE_FAILED")),
					"data": payload.get("data", null),
				})
			_maybe_finalize_sequence()

		var arg_count: int = _capture_provider.get_argument_count()
		if arg_count >= 5:
			_capture_provider.call(done_cb, view_override, clamped_q, cap_sync, already_frozen)
		elif arg_count == 4:
			_capture_provider.call(done_cb, view_override, clamped_q, cap_sync)
		else:
			_capture_provider.call(done_cb, view_override, clamped_q)

	if cap_sync == "exact_freeze" and _pause_arbiter != null and _pause_arbiter.has_method("acquire_freeze_lock_after_physics_step"):
		var lock_id: String = "seq_cap_%d_%d" % [seq_gen, slot_index]
		_active_seq_freeze_locks.append(lock_id)
		_pause_arbiter.call(
			"acquire_freeze_lock_after_physics_step",
			lock_id,
			func() -> void:
				start_capture.call(lock_id, true, {})
		)
		return true

	var immediate_tel: Dictionary = {}
	if tel_mode == "on_capture" or tel_mode == "per_tick":
		immediate_tel = _collect_sequence_telemetry(seq, elapsed_at_req)
	start_capture.call("", false, immediate_tel)
	return true


func _maybe_finalize_sequence() -> void:
	if _active_sequence.is_empty():
		return
	if not bool(_active_sequence.get("steps_done", false)):
		return
	if bool(_active_sequence.get("awaiting_pause_after", false)):
		return
	if int(_active_sequence.get("pending_captures", 0)) > 0:
		return

	var seq: Dictionary = _active_sequence
	_active_sequence = {}
	_disarm_watchpoints()
	_release_all_sequence_freeze_locks()
	var cb: Callable = seq.get("callback", Callable()) as Callable
	if not cb.is_valid():
		return

	var final_tree: SceneTree = _get_tree()
	var final_paused: bool = final_tree != null and final_tree.paused
	var final_sim_tick: int = _get_sim_tick()
	var final_eng_tick: int = Engine.get_physics_frames()
	var result: Dictionary = {
		"ok": true,
		"sim_paused": final_paused,
		"paused": final_paused,
		"sim_tick": final_sim_tick,
		"started_sim_tick": int(seq.get("started_sim_tick", final_sim_tick)),
		"ended_sim_tick": int(seq.get("ended_sim_tick", final_sim_tick)),
		"engine_physics_tick": final_eng_tick,
		"started_while_paused": bool(seq.get("started_while_paused", false)),
		"active_actions": get_active_actions(),
		"timeline": seq.get("timeline", []),
		"frames": _compact_frames(seq.get("frames", []) as Array),
	}
	if str(seq.get("record_telemetry", "none")) == "per_tick":
		result["telemetry_samples"] = seq.get("telemetry_samples", [])
		result["telemetry_truncated"] = bool(seq.get("telemetry_truncated", false))
		result["telemetry_diff_mode"] = str(seq.get("telemetry_diff_mode", "full"))
	var cap_errors: Array = seq.get("capture_errors", []) as Array
	if not cap_errors.is_empty():
		result["capture_errors"] = cap_errors
	if bool(seq.get("has_watchpoints", false)):
		result["triggered"] = bool(seq.get("triggered", false))
		if bool(seq.get("triggered", false)):
			result["triggered_watchpoint"] = seq.get("triggered_watchpoint", {})
			result["trigger_telemetry"] = seq.get("trigger_telemetry", {})
			result["trigger_logs"] = seq.get("trigger_logs", [])
	cb.call(true, result)


func _collect_sequence_telemetry(seq: Dictionary, elapsed_ticks: int, apply_delta: bool = false) -> Dictionary:
	if not _telemetry_provider.is_valid():
		return {}
	var inc_perf: bool = bool(seq.get("include_performance", false))
	var inc_custom: bool = bool(seq.get("include_custom", true))
	var compiled_tracked: Variant = seq.get("compiled_track_nodes", seq.get("track_nodes", {}))
	var raw: Variant = _telemetry_provider.call(inc_perf, inc_custom, compiled_tracked)
	if not (raw is Dictionary):
		return {}
	var snap: Dictionary = raw as Dictionary
	snap["elapsed_ticks"] = elapsed_ticks
	if not apply_delta or str(seq.get("telemetry_diff_mode", "full")) != "delta":
		return snap
	var prev_state: Dictionary = seq.get("last_telemetry_state", {}) as Dictionary
	if prev_state.is_empty():
		seq["last_telemetry_state"] = snap
		return snap
	var delta_snap: Dictionary = _compute_telemetry_delta(prev_state, snap)
	seq["last_telemetry_state"] = snap
	return delta_snap


static func _compute_telemetry_delta(prev_snap: Dictionary, cur_snap: Dictionary) -> Dictionary:
	var out: Dictionary = {
		"sim_tick": cur_snap.get("sim_tick", 0),
		"engine_physics_tick": cur_snap.get("engine_physics_tick", 0),
		"physics_tick": cur_snap.get("physics_tick", 0),
		"render_frame": cur_snap.get("render_frame", 0),
		"sim_paused": cur_snap.get("sim_paused", false),
		"paused": cur_snap.get("paused", false),
		"elapsed_ticks": cur_snap.get("elapsed_ticks", 0),
		"timestamp_ms": cur_snap.get("timestamp_ms", 0),
	}
	if cur_snap.has("tracked_nodes"):
		var cur_tn: Dictionary = cur_snap["tracked_nodes"] as Dictionary
		var prev_tn: Dictionary = prev_snap.get("tracked_nodes", {}) as Dictionary
		var delta_tn: Dictionary = {}
		for node_path: Variant in cur_tn.keys():
			var cur_node_v: Variant = cur_tn[node_path]
			if not prev_tn.has(node_path):
				delta_tn[node_path] = cur_node_v
			elif cur_node_v is Dictionary and prev_tn[node_path] is Dictionary:
				var node_diff: Dictionary = _diff_flat_dict(prev_tn[node_path] as Dictionary, cur_node_v as Dictionary)
				if not node_diff.is_empty():
					delta_tn[node_path] = node_diff
			elif not _variant_equal(prev_tn[node_path], cur_node_v):
				delta_tn[node_path] = cur_node_v
		out["tracked_nodes"] = delta_tn
	for section_key: String in ["performance", "custom_monitors", "custom_providers", "missing_properties"]:
		if cur_snap.has(section_key):
			var cur_sec: Variant = cur_snap[section_key]
			var prev_sec: Variant = prev_snap.get(section_key, {})
			if cur_sec is Dictionary and prev_sec is Dictionary:
				var sec_diff: Dictionary = _diff_flat_dict(prev_sec as Dictionary, cur_sec as Dictionary)
				if not sec_diff.is_empty():
					out[section_key] = sec_diff
			elif not _variant_equal(prev_sec, cur_sec):
				out[section_key] = cur_sec
	if cur_snap.has("missing_nodes") and not _variant_equal(prev_snap.get("missing_nodes", []), cur_snap["missing_nodes"]):
		out["missing_nodes"] = cur_snap["missing_nodes"]
	return out


static func _diff_flat_dict(prev_d: Dictionary, cur_d: Dictionary) -> Dictionary:
	var diff: Dictionary = {}
	for k: Variant in cur_d.keys():
		if not prev_d.has(k) or not _variant_equal(prev_d[k], cur_d[k]):
			diff[k] = cur_d[k]
	return diff


static func _variant_equal(a: Variant, b: Variant) -> bool:
	var ta: int = typeof(a)
	var tb: int = typeof(b)
	if ta != tb:
		return false
	if ta == TYPE_DICTIONARY:
		var da: Dictionary = a as Dictionary
		var db: Dictionary = b as Dictionary
		if da.size() != db.size():
			return false
		for k: Variant in da.keys():
			if not db.has(k) or not _variant_equal(da[k], db[k]):
				return false
		return true
	if ta == TYPE_ARRAY:
		var aa: Array = a as Array
		var ab: Array = b as Array
		if aa.size() != ab.size():
			return false
		for i: int in range(aa.size()):
			if not _variant_equal(aa[i], ab[i]):
				return false
		return true
	return a == b


func _get_tree() -> SceneTree:
	if _owner == null or not is_instance_valid(_owner):
		return null
	return _owner.get_tree()


static func _compact_frames(raw_frames: Array) -> Array[Dictionary]:
	var out: Array[Dictionary] = []
	for item: Variant in raw_frames:
		if item is Dictionary:
			out.append(item as Dictionary)
	return out


func _start_timed_task(spec: Dictionary, callback: Callable, is_subtask: bool) -> void:
	var kind: String = str(spec["kind"])
	var mode: String = str(spec["mode"])
	var now_tick: int = Engine.get_physics_frames()
	var now_ms: int = Time.get_ticks_msec()
	var has_ms: bool = bool(spec.get("use_ms", false))
	var duration_ticks: int = int(spec.get("duration_ticks", DEFAULT_TAP_TICKS))
	var duration_ms: int = int(spec.get("duration_ms", 0))

	var task: Dictionary = {
		"id": _next_task_id,
		"spec": spec,
		"started_tick": now_tick,
		"phase_ticks": 0,
		"phase_started_ms": now_ms,
		"use_ms": has_ms,
		"duration_ticks": maxi(1, duration_ticks),
		"duration_ms": maxi(1, duration_ms),
		"callback": callback,
		"sequence_subtask": is_subtask,
		"sequence_generation": int(_active_sequence.get("generation", -1)) if is_subtask else -1,
		"skip_next_pre_tick": (not is_subtask) and _has_pre_physics_hook,
	}
	_next_task_id += 1

	if kind == "mouse_drag":
		var start_pos: Vector2 = spec["from_pos"] as Vector2 if bool(spec.get("has_from", false)) else _virtual_mouse_position
		var end_pos: Vector2 = spec["to_pos"] as Vector2 if bool(spec.get("has_to", false)) else (start_pos + (spec["delta"] as Vector2))
		task["task_type"] = "drag"
		task["start_pos"] = start_pos
		task["end_pos"] = end_pos
		if not spec.has("duration_ticks") and not has_ms:
			task["duration_ticks"] = DEFAULT_DRAG_TICKS
		_inject_mouse_motion(start_pos, start_pos - _virtual_mouse_position, bool(spec.get("warp_mouse", false)))
		_inject_mouse_button(int(spec["button"]) as MouseButton, start_pos, true, false, bool(spec.get("warp_mouse", false)))
	elif mode == "double_tap":
		task["task_type"] = "double_tap"
		task["stage"] = 0
		task["tap_ticks"] = maxi(1, int(spec.get("duration_ticks", DEFAULT_TAP_TICKS)))
		task["gap_ticks"] = DEFAULT_DOUBLE_TAP_GAP_TICKS
		task["tap_ms"] = maxi(1, int(spec.get("duration_ms", 40)))
		task["gap_ms"] = 60
		_press_spec(spec, false)
	else:
		task["task_type"] = "hold"
		_press_spec(spec, false)

	_active_tasks.append(task)
	if is_subtask and not _active_sequence.is_empty():
		_active_sequence["active_subtasks"] = int(_active_sequence["active_subtasks"]) + 1


func _execute_instant_input(spec: Dictionary) -> void:
	var kind: String = str(spec["kind"])
	var mode: String = str(spec["mode"])
	if kind == "mouse_move":
		var next_pos: Vector2 = spec["position"] as Vector2 if bool(spec.get("has_position", false)) else (_virtual_mouse_position + (spec["delta"] as Vector2))
		var rel: Vector2 = spec["delta"] as Vector2 if bool(spec.get("has_delta", false)) and not bool(spec.get("has_position", false)) else (next_pos - _virtual_mouse_position)
		_inject_mouse_motion(next_pos, rel, bool(spec.get("warp_mouse", false)))
		return
	if kind == "mouse_wheel":
		var wheel_btn: MouseButton = int(spec["button"]) as MouseButton
		var pos: Vector2 = spec["position"] as Vector2 if bool(spec.get("has_position", false)) else _virtual_mouse_position
		_inject_mouse_button(wheel_btn, pos, true, false, bool(spec.get("warp_mouse", false)))
		_inject_mouse_button(wheel_btn, pos, false, false, bool(spec.get("warp_mouse", false)))
		return
	if mode == "press":
		_press_spec(spec, false)
	elif mode == "release":
		_release_spec(spec)


func _press_spec(spec: Dictionary, is_double: bool) -> void:
	var kind: String = str(spec["kind"])
	if kind == "action":
		_inject_action(str(spec["action"]), true, float(spec.get("strength", 1.0)))
	elif kind == "key":
		_inject_key(str(spec["key"]), int(spec["keycode"]) as Key, true)
	elif kind == "mouse_button" or kind == "mouse_click":
		var pos: Vector2 = spec["position"] as Vector2 if bool(spec.get("has_position", false)) else _virtual_mouse_position
		_inject_mouse_button(int(spec["button"]) as MouseButton, pos, true, is_double, bool(spec.get("warp_mouse", false)))


func _release_spec(spec: Dictionary) -> void:
	var kind: String = str(spec["kind"])
	if kind == "action":
		_inject_action(str(spec["action"]), false, 0.0)
	elif kind == "key":
		_inject_key(str(spec["key"]), int(spec["keycode"]) as Key, false)
	elif kind == "mouse_button" or kind == "mouse_click":
		var pos: Vector2 = spec["position"] as Vector2 if bool(spec.get("has_position", false)) else _virtual_mouse_position
		_inject_mouse_button(int(spec["button"]) as MouseButton, pos, false, false, bool(spec.get("warp_mouse", false)))


func _inject_action(action_name: String, pressed: bool, strength: float) -> void:
	var ev: InputEventAction = InputEventAction.new()
	ev.action = StringName(action_name)
	ev.pressed = pressed
	ev.strength = clampf(strength, 0.0, 1.0) if pressed else 0.0
	if pressed:
		_held_actions[action_name] = ev.strength
	else:
		_held_actions.erase(action_name)
	Input.parse_input_event(ev)
	Input.flush_buffered_events()


func _inject_key(key_name: String, keycode: Key, pressed: bool) -> void:
	var ev: InputEventKey = InputEventKey.new()
	ev.keycode = keycode
	ev.physical_keycode = keycode
	ev.pressed = pressed
	ev.echo = false
	var key_id: int = int(keycode)
	if pressed:
		_held_keys[key_id] = _canonical_key_label(keycode, key_name)
	else:
		_held_keys.erase(key_id)
	Input.parse_input_event(ev)
	Input.flush_buffered_events()


static func _canonical_key_label(keycode: Key, fallback_name: String) -> String:
	var os_name: String = OS.get_keycode_string(keycode).strip_edges()
	if not os_name.is_empty():
		return os_name
	return fallback_name.strip_edges()


func _ensure_mouse_entered() -> void:
	if _mouse_entered_sent:
		return
	_mouse_entered_sent = true
	var root_vp: Viewport = _get_root_viewport()
	if root_vp != null:
		root_vp.notification(Viewport.NOTIFICATION_VP_MOUSE_ENTER)


func _inject_mouse_motion(pos: Vector2, relative: Vector2, warp_mouse: bool) -> void:
	_ensure_mouse_entered()
	if warp_mouse:
		Input.warp_mouse(pos)
	var ev: InputEventMouseMotion = InputEventMouseMotion.new()
	ev.position = pos
	ev.global_position = pos
	ev.relative = relative
	ev.button_mask = _current_mouse_button_mask()
	_set_virtual_mouse_position(pos)
	Input.parse_input_event(ev)
	Input.flush_buffered_events()


func _inject_mouse_button(
	button: MouseButton,
	pos: Vector2,
	pressed: bool,
	double_click: bool,
	warp_mouse: bool
) -> void:
	_ensure_mouse_entered()
	if warp_mouse:
		Input.warp_mouse(pos)
	_set_virtual_mouse_position(pos)
	var is_wheel: bool = button == MOUSE_BUTTON_WHEEL_UP or button == MOUSE_BUTTON_WHEEL_DOWN
	if not is_wheel:
		if pressed:
			_held_mouse_buttons[button] = pos
		else:
			_held_mouse_buttons.erase(button)
	var ev: InputEventMouseButton = InputEventMouseButton.new()
	ev.button_index = button
	ev.position = pos
	ev.global_position = pos
	ev.pressed = pressed
	ev.double_click = double_click
	ev.button_mask = _current_mouse_button_mask()
	Input.parse_input_event(ev)
	Input.flush_buffered_events()


func _set_virtual_mouse_position(pos: Vector2) -> void:
	_virtual_mouse_position = pos
	if _owner != null and is_instance_valid(_owner) and _owner.has_method("set_virtual_mouse_position"):
		_owner.call("set_virtual_mouse_position", pos)


func _current_mouse_button_mask() -> MouseButtonMask:
	var mask: int = 0
	if _held_mouse_buttons.has(MOUSE_BUTTON_LEFT):
		mask |= MOUSE_BUTTON_MASK_LEFT
	if _held_mouse_buttons.has(MOUSE_BUTTON_RIGHT):
		mask |= MOUSE_BUTTON_MASK_RIGHT
	if _held_mouse_buttons.has(MOUSE_BUTTON_MIDDLE):
		mask |= MOUSE_BUTTON_MASK_MIDDLE
	return mask as MouseButtonMask


func _get_root_viewport() -> Viewport:
	if _owner == null or not is_instance_valid(_owner):
		return null
	var tree: SceneTree = _owner.get_tree()
	if tree != null:
		return tree.root
	return _owner.get_viewport()


func _compile_sequence_steps(raw_steps: Array) -> Dictionary:
	var compiled: Array[Dictionary] = []
	var cursor_tick: int = 0
	var cursor_ms: float = 0.0
	var cursor_use_ms: bool = false
	var tps: float = maxf(1.0, float(Engine.physics_ticks_per_second))
	var min_end_tick: int = 0
	var min_end_ms: int = 0

	for i: int in range(raw_steps.size()):
		var raw: Variant = raw_steps[i]
		if not (raw is Dictionary):
			return {"ok": false, "error": _make_error(
				ERR_INVALID_INPUT,
				"INVALID_INPUT: Step %d must be an object" % i,
				"INVALID_INPUT"
			)}
		var step_dict: Dictionary = raw as Dictionary
		var raw_step_type: Variant = step_dict.get("type", null)
		if not (raw_step_type is String) or (raw_step_type as String).strip_edges().is_empty():
			raw_step_type = step_dict.get("kind", "")
		var step_type: String = str(raw_step_type).strip_edges()
		if not VALID_STEP_TYPES.has(step_type):
			return {"ok": false, "error": _make_error(
				ERR_INVALID_INPUT,
				"INVALID_INPUT: Step %d has unknown type '%s'" % [i, step_type],
				"INVALID_INPUT"
			)}

		var use_ms: bool = cursor_use_ms
		var at_tick: int = cursor_tick
		var at_ms: int = 0
		var has_at_tick: bool = step_dict.has("at_tick") and _is_number(step_dict["at_tick"])
		var has_delay_ms: bool = step_dict.has("delay_ms") and _is_number(step_dict["delay_ms"])
		if has_at_tick:
			at_tick = maxi(0, int(step_dict["at_tick"]))
			cursor_tick = at_tick
			cursor_ms = float(at_tick) * (1000.0 / tps)
			cursor_use_ms = false
			use_ms = false
			at_ms = int(round(cursor_ms))
		elif has_delay_ms:
			var delay_val: float = maxf(0.0, float(step_dict["delay_ms"]))
			cursor_ms += delay_val
			cursor_use_ms = true
			use_ms = true
			at_ms = int(round(cursor_ms))
			at_tick = int(round(cursor_ms * tps / 1000.0))
			cursor_tick = at_tick
		elif step_type == "wait":
			var has_wait_ticks: bool = step_dict.has("duration_ticks") and _is_number(step_dict["duration_ticks"])
			var has_wait_ms: bool = step_dict.has("duration_ms") and _is_number(step_dict["duration_ms"])
			if has_wait_ticks:
				var wait_ticks: int = maxi(0, int(step_dict["duration_ticks"]))
				cursor_tick += wait_ticks
				cursor_ms += float(wait_ticks) * (1000.0 / tps)
				cursor_use_ms = false
				use_ms = false
				at_tick = cursor_tick
				at_ms = int(round(cursor_ms))
			elif has_wait_ms:
				var wait_ms: float = maxf(0.0, float(step_dict["duration_ms"]))
				cursor_ms += wait_ms
				cursor_use_ms = true
				use_ms = true
				at_ms = int(round(cursor_ms))
				at_tick = int(round(cursor_ms * tps / 1000.0))
				cursor_tick = at_tick
			else:
				return {"ok": false, "error": _make_error(
					ERR_INVALID_INPUT,
					"INVALID_INPUT: Step %d ('wait') requires 'at_tick', 'delay_ms', 'duration_ticks', or 'duration_ms'" % i,
					"INVALID_INPUT"
				)}
		else:
			at_ms = int(round(cursor_ms))
			at_tick = cursor_tick if not cursor_use_ms else int(round(cursor_ms * tps / 1000.0))

		var entry: Dictionary = {
			"orig_index": i,
			"type": step_type,
			"use_ms": use_ms,
			"at_tick": at_tick,
			"at_ms": at_ms,
		}

		if use_ms:
			min_end_ms = maxi(min_end_ms, at_ms)
		else:
			min_end_tick = maxi(min_end_tick, at_tick)

		if step_type == "burst":
			var raw_frames: Variant = step_dict.get("frames", step_dict.get("count", 4))
			var burst_frames: int = clampi(_to_int(raw_frames, 4), 1, MAX_SEQUENCE_CAPTURES)
			var raw_every: Variant = step_dict.get("every_ticks", step_dict.get("interval_ticks", 2))
			var every_ticks: int = clampi(_to_int(raw_every, 2), 1, 600)
			var base_label: String = str(step_dict.get("label", "")).strip_edges()
			if base_label.is_empty():
				base_label = "burst"
			var raw_bov: Variant = step_dict.get("view_override", null)
			var burst_ov: Dictionary = raw_bov as Dictionary if (raw_bov is Dictionary) else {}
			var burst_q: float = float(step_dict.get("jpeg_quality", 0.75)) if _is_number(step_dict.get("jpeg_quality", null)) else 0.75
			for k: int in range(burst_frames):
				var offset_ticks: int = k * every_ticks
				var cap_tick: int = at_tick + offset_ticks
				var cap_ms: int = at_ms + int(round(float(offset_ticks) * (1000.0 / tps)))
				var cap_entry: Dictionary = {
					"orig_index": i,
					"sub_index": k,
					"type": "capture",
					"use_ms": use_ms,
					"at_tick": cap_tick,
					"at_ms": cap_ms,
					"label": "%s #%d" % [base_label, k + 1],
					"view_override": burst_ov,
					"jpeg_quality": burst_q,
				}
				if use_ms:
					min_end_ms = maxi(min_end_ms, cap_ms)
				else:
					min_end_tick = maxi(min_end_tick, cap_tick)
				compiled.append(cap_entry)
			continue

		if step_type == "capture":
			entry["label"] = str(step_dict.get("label", ""))
			var raw_ov: Variant = step_dict.get("view_override", null)
			entry["view_override"] = raw_ov as Dictionary if (raw_ov is Dictionary) else {}
			entry["jpeg_quality"] = float(step_dict.get("jpeg_quality", 0.75)) if _is_number(step_dict.get("jpeg_quality", null)) else 0.75
		elif step_type == "marker":
			entry["label"] = str(step_dict.get("label", "")).strip_edges()
		elif step_type != "wait":
			var spec_dict: Dictionary = step_dict.duplicate(true)
			spec_dict["kind"] = step_type
			var prepared: Dictionary = _prepare_input_spec(spec_dict)
			if not bool(prepared.get("ok", false)):
				return prepared
			var spec: Dictionary = prepared["spec"] as Dictionary
			var warp_err: Dictionary = _check_warp_permission(bool(spec.get("warp_mouse", false)))
			if not warp_err.is_empty():
				return {"ok": false, "error": warp_err}
			entry["spec"] = spec

		compiled.append(entry)

	compiled.sort_custom(func(a: Dictionary, b: Dictionary) -> bool:
		var a_ms: bool = bool(a.get("use_ms", false))
		var b_ms: bool = bool(b.get("use_ms", false))
		if not a_ms and not b_ms:
			var tick_a: int = int(a["at_tick"])
			var tick_b: int = int(b["at_tick"])
			if tick_a != tick_b:
				return tick_a < tick_b
		else:
			var ta: int = int(a["at_ms"])
			var tb: int = int(b["at_ms"])
			if ta != tb:
				return ta < tb
		var oa: int = int(a["orig_index"])
		var ob: int = int(b["orig_index"])
		if oa != ob:
			return oa < ob
		return int(a.get("sub_index", 0)) < int(b.get("sub_index", 0))
	)
	return {
		"ok": true,
		"steps": compiled,
		"min_end_tick": min_end_tick,
		"min_end_ms": min_end_ms,
	}


func _prepare_input_spec(params: Dictionary) -> Dictionary:
	var kind: String = str(params.get("kind", "")).strip_edges()
	if not VALID_KINDS.has(kind):
		return {"ok": false, "error": _make_error(
			ERR_INVALID_INPUT,
			"INVALID_INPUT: Unsupported input kind '%s'" % kind,
			"INVALID_INPUT"
		)}

	var raw_mode: Variant = params.get("mode", null)
	var mode: String = "tap"
	if raw_mode is String and not (raw_mode as String).strip_edges().is_empty():
		mode = (raw_mode as String).strip_edges()
	if not VALID_MODES.has(mode):
		return {"ok": false, "error": _make_error(
			ERR_INVALID_INPUT,
			"INVALID_INPUT: Unsupported input mode '%s'" % mode,
			"INVALID_INPUT"
		)}

	var warp_mouse: bool = false
	var raw_warp: Variant = params.get("warp_mouse", false)
	if raw_warp is bool:
		warp_mouse = raw_warp as bool

	var spec: Dictionary = {
		"kind": kind,
		"mode": mode,
		"warp_mouse": warp_mouse,
	}

	var has_ticks: bool = params.has("duration_ticks") and _is_number(params["duration_ticks"])
	var has_ms: bool = params.has("duration_ms") and _is_number(params["duration_ms"])
	if has_ticks:
		spec["duration_ticks"] = clampi(int(params["duration_ticks"]), 1, MAX_DURATION_TICKS)
		spec["use_ms"] = false
	elif has_ms:
		spec["duration_ms"] = clampi(int(params["duration_ms"]), 1, MAX_DURATION_MS)
		spec["use_ms"] = true
	else:
		spec["duration_ticks"] = DEFAULT_HOLD_TICKS if mode == "hold" else DEFAULT_TAP_TICKS
		spec["use_ms"] = false

	if kind == "action":
		var action_name: String = str(params.get("action", "")).strip_edges()
		if action_name.is_empty():
			return {"ok": false, "error": _make_error(
				ERR_INVALID_INPUT,
				"INVALID_INPUT: 'action' is required for kind='action'",
				"INVALID_INPUT"
			)}
		if not InputMap.has_action(StringName(action_name)):
			return {"ok": false, "error": _make_error(
				ERR_INVALID_INPUT,
				"INVALID_INPUT: Unknown input action '%s'" % action_name,
				"INVALID_INPUT"
			)}
		spec["action"] = action_name
		spec["strength"] = clampf(float(params.get("strength", 1.0)), 0.0, 1.0) if _is_number(params.get("strength", null)) else 1.0
	elif kind == "key":
		var key_name: String = str(params.get("key", "")).strip_edges()
		if key_name.is_empty():
			return {"ok": false, "error": _make_error(
				ERR_INVALID_INPUT,
				"INVALID_INPUT: 'key' is required for kind='key'",
				"INVALID_INPUT"
			)}
		var kc: Key = _resolve_key(key_name)
		if kc == KEY_NONE:
			return {"ok": false, "error": _make_error(
				ERR_INVALID_INPUT,
				"INVALID_INPUT: Unknown key '%s'" % key_name,
				"INVALID_INPUT"
			)}
		spec["key"] = key_name
		spec["keycode"] = kc
	elif kind == "mouse_move":
		var move_pt: Dictionary = _resolve_mouse_point(
			params.get("position", null),
			params.get("norm_pos", null),
			params.get("world_pos", null)
		)
		if not bool(move_pt.get("ok", false)):
			return move_pt
		var has_pos: bool = bool(move_pt.get("has", false))
		var has_delta: bool = _is_vec2_array(params.get("delta", null))
		if not has_pos and not has_delta:
			return {"ok": false, "error": _make_error(
				ERR_INVALID_INPUT,
				"INVALID_INPUT: 'mouse_move' requires 'position', 'norm_pos', 'world_pos', or 'delta'",
				"INVALID_INPUT"
			)}
		spec["has_position"] = has_pos
		spec["has_delta"] = has_delta
		spec["position"] = move_pt["value"] as Vector2
		spec["delta"] = _to_vec2(params.get("delta", null))
		if bool(move_pt.get("resolved", false)):
			spec["has_resolved_position"] = true
			spec["resolved_position"] = move_pt["value"] as Vector2
	elif kind == "mouse_button" or kind == "mouse_click":
		var btn: MouseButton = _parse_mouse_button(params.get("button", "left"))
		if btn == MOUSE_BUTTON_NONE:
			return {"ok": false, "error": _make_error(
				ERR_INVALID_INPUT,
				"INVALID_INPUT: Unsupported mouse button '%s'" % str(params.get("button", "")),
				"INVALID_INPUT"
			)}
		var btn_pt: Dictionary = _resolve_mouse_point(
			params.get("position", null),
			params.get("norm_pos", null),
			params.get("world_pos", null)
		)
		if not bool(btn_pt.get("ok", false)):
			return btn_pt
		spec["button"] = btn
		spec["has_position"] = bool(btn_pt.get("has", false))
		spec["position"] = btn_pt["value"] as Vector2
		if bool(btn_pt.get("resolved", false)):
			spec["has_resolved_position"] = true
			spec["resolved_position"] = btn_pt["value"] as Vector2
	elif kind == "mouse_drag":
		var drag_btn: MouseButton = _parse_mouse_button(params.get("button", "left"))
		if drag_btn == MOUSE_BUTTON_NONE:
			return {"ok": false, "error": _make_error(
				ERR_INVALID_INPUT,
				"INVALID_INPUT: Unsupported mouse button '%s'" % str(params.get("button", "")),
				"INVALID_INPUT"
			)}
		var from_pt: Dictionary = _resolve_mouse_point(
			params.get("from", null),
			params.get("from_norm", null),
			params.get("from_world", null)
		)
		if not bool(from_pt.get("ok", false)):
			return from_pt
		var raw_to: Variant = params.get("to", null)
		if raw_to == null:
			raw_to = params.get("position", null)
		var raw_to_norm: Variant = params.get("to_norm", null)
		if raw_to_norm == null:
			raw_to_norm = params.get("norm_pos", null)
		var raw_to_world: Variant = params.get("to_world", null)
		if raw_to_world == null:
			raw_to_world = params.get("world_pos", null)
		var to_pt: Dictionary = _resolve_mouse_point(raw_to, raw_to_norm, raw_to_world)
		if not bool(to_pt.get("ok", false)):
			return to_pt
		var has_to: bool = bool(to_pt.get("has", false))
		var has_delta: bool = _is_vec2_array(params.get("delta", null))
		if not has_to and not has_delta:
			return {"ok": false, "error": _make_error(
				ERR_INVALID_INPUT,
				"INVALID_INPUT: 'mouse_drag' requires 'position'/'to'/'to_norm'/'to_world' or 'delta'",
				"INVALID_INPUT"
			)}
		spec["button"] = drag_btn
		spec["has_from"] = bool(from_pt.get("has", false))
		spec["from_pos"] = from_pt["value"] as Vector2
		spec["has_to"] = has_to
		spec["to_pos"] = to_pt["value"] as Vector2
		spec["delta"] = _to_vec2(params.get("delta", null))
		if bool(to_pt.get("resolved", false)):
			spec["has_resolved_position"] = true
			spec["resolved_position"] = to_pt["value"] as Vector2
		elif bool(from_pt.get("resolved", false)):
			spec["has_resolved_position"] = true
			spec["resolved_position"] = from_pt["value"] as Vector2
		if not has_ticks and not has_ms:
			spec["duration_ticks"] = DEFAULT_DRAG_TICKS
	elif kind == "mouse_wheel":
		var wheel_btn: MouseButton = MOUSE_BUTTON_NONE
		if params.has("button") and params["button"] != null:
			wheel_btn = _parse_mouse_button(params["button"])
		elif _is_vec2_array(params.get("delta", null)):
			var d: Vector2 = _to_vec2(params.get("delta", null))
			wheel_btn = MOUSE_BUTTON_WHEEL_UP if d.y >= 0.0 else MOUSE_BUTTON_WHEEL_DOWN
		else:
			wheel_btn = MOUSE_BUTTON_WHEEL_UP
		if wheel_btn != MOUSE_BUTTON_WHEEL_UP and wheel_btn != MOUSE_BUTTON_WHEEL_DOWN:
			return {"ok": false, "error": _make_error(
				ERR_INVALID_INPUT,
				"INVALID_INPUT: 'mouse_wheel' requires wheel_up/wheel_down or delta",
				"INVALID_INPUT"
			)}
		var wheel_pt: Dictionary = _resolve_mouse_point(
			params.get("position", null),
			params.get("norm_pos", null),
			params.get("world_pos", null)
		)
		if not bool(wheel_pt.get("ok", false)):
			return wheel_pt
		spec["button"] = wheel_btn
		spec["has_position"] = bool(wheel_pt.get("has", false))
		spec["position"] = wheel_pt["value"] as Vector2
		if bool(wheel_pt.get("resolved", false)):
			spec["has_resolved_position"] = true
			spec["resolved_position"] = wheel_pt["value"] as Vector2

	return {"ok": true, "spec": spec}


static func _is_timed_input(kind: String, mode: String) -> bool:
	if kind == "mouse_drag":
		return true
	if kind == "mouse_move" or kind == "mouse_wheel":
		return false
	return mode == "tap" or mode == "hold" or mode == "double_tap"


static func _check_warp_permission(warp_mouse: bool) -> Dictionary:
	if not warp_mouse:
		return {}
	if bool(ProjectSettings.get_setting("godot_livemcp/security/allow_warp_mouse", false)):
		return {}
	return _make_error(
		ERR_PERMISSION_DENIED,
		"PERMISSION_DENIED: OS cursor warping is disabled (godot_livemcp/security/allow_warp_mouse is false)",
		"PERMISSION_DENIED"
	)


static func _resolve_key(key_name: String) -> Key:
	var trimmed: String = key_name.strip_edges()
	var kc: Key = OS.find_keycode_from_string(trimmed)
	if kc != KEY_NONE:
		return kc
	match trimmed.to_lower():
		"space", "spacebar":
			return KEY_SPACE
		"enter", "return":
			return KEY_ENTER
		"esc", "escape":
			return KEY_ESCAPE
		"shift":
			return KEY_SHIFT
		"ctrl", "control":
			return KEY_CTRL
		"alt":
			return KEY_ALT
		"tab":
			return KEY_TAB
		"backspace":
			return KEY_BACKSPACE
		"up":
			return KEY_UP
		"down":
			return KEY_DOWN
		"left":
			return KEY_LEFT
		"right":
			return KEY_RIGHT
		_:
			return KEY_NONE


static func _parse_mouse_button(raw: Variant) -> MouseButton:
	if raw is int or (raw is float and is_finite(float(raw))):
		var code: int = int(raw)
		match code:
			1:
				return MOUSE_BUTTON_LEFT
			2:
				return MOUSE_BUTTON_RIGHT
			3:
				return MOUSE_BUTTON_MIDDLE
			4:
				return MOUSE_BUTTON_WHEEL_UP
			5:
				return MOUSE_BUTTON_WHEEL_DOWN
			_:
				return MOUSE_BUTTON_NONE
	if raw is String:
		match (raw as String).strip_edges().to_lower():
			"left", "primary":
				return MOUSE_BUTTON_LEFT
			"right", "secondary":
				return MOUSE_BUTTON_RIGHT
			"middle":
				return MOUSE_BUTTON_MIDDLE
			"wheel_up", "scroll_up":
				return MOUSE_BUTTON_WHEEL_UP
			"wheel_down", "scroll_down":
				return MOUSE_BUTTON_WHEEL_DOWN
	return MOUSE_BUTTON_NONE


static func _mouse_button_label(button: int) -> String:
	match button:
		MOUSE_BUTTON_LEFT:
			return "left"
		MOUSE_BUTTON_RIGHT:
			return "right"
		MOUSE_BUTTON_MIDDLE:
			return "middle"
		MOUSE_BUTTON_WHEEL_UP:
			return "wheel_up"
		MOUSE_BUTTON_WHEEL_DOWN:
			return "wheel_down"
		_:
			return str(button)


static func _is_number(value: Variant) -> bool:
	return (value is int or value is float) and not (value is bool) and is_finite(float(value))


static func _to_int(value: Variant, fallback: int) -> int:
	if _is_number(value):
		return int(value)
	return fallback


static func _is_vec2_array(value: Variant) -> bool:
	if not (value is Array):
		return false
	var arr: Array = value as Array
	return arr.size() >= 2 and _is_number(arr[0]) and _is_number(arr[1])


static func _to_vec2(value: Variant) -> Vector2:
	if _is_vec2_array(value):
		var arr: Array = value as Array
		return Vector2(float(arr[0]), float(arr[1]))
	return Vector2.ZERO


static func _now_unix_ms() -> int:
	return int(round(Time.get_unix_time_from_system() * 1000.0))


static func _attach_resolved_position(payload: Dictionary, spec: Dictionary) -> void:
	if bool(spec.get("has_resolved_position", false)):
		var rp: Vector2 = spec.get("resolved_position", Vector2.ZERO) as Vector2
		payload["resolved_position"] = [rp.x, rp.y]


func _resolve_mouse_point(raw_pos: Variant, raw_norm: Variant, raw_world: Variant) -> Dictionary:
	if raw_norm != null:
		if not _is_vec2_array(raw_norm):
			return {"ok": false, "error": _make_error(
				ERR_INVALID_INPUT,
				"INVALID_INPUT: 'norm_pos' must be [nx, ny] numbers",
				"INVALID_INPUT"
			)}
		var root_vp: Viewport = _get_root_viewport()
		if root_vp == null:
			return {"ok": false, "error": _make_error(
				ERR_INVALID_INPUT,
				"INVALID_INPUT: Root viewport is unavailable for norm_pos",
				"INVALID_INPUT"
			)}
		var vp_size: Vector2 = root_vp.get_visible_rect().size
		var nvec: Vector2 = _to_vec2(raw_norm)
		var px: Vector2 = Vector2(nvec.x * vp_size.x, nvec.y * vp_size.y)
		return {"ok": true, "has": true, "value": px, "resolved": true}

	if raw_world != null:
		if not (raw_world is Array):
			return {"ok": false, "error": _make_error(
				ERR_INVALID_INPUT,
				"INVALID_INPUT: 'world_pos' must be [x, y, z] or [x, y]",
				"INVALID_INPUT"
			)}
		var warr: Array = raw_world as Array
		var root_vp_w: Viewport = _get_root_viewport()
		if root_vp_w == null:
			return {"ok": false, "error": _make_error(
				ERR_INVALID_INPUT,
				"INVALID_INPUT: Root viewport is unavailable for world_pos",
				"INVALID_INPUT"
			)}
		if warr.size() == 3 and _is_number(warr[0]) and _is_number(warr[1]) and _is_number(warr[2]):
			var cam3d: Camera3D = root_vp_w.get_camera_3d()
			if cam3d == null:
				return {"ok": false, "error": _make_error(
					ERR_INVALID_INPUT,
					"INVALID_INPUT: No active 3D camera on main viewport for world_pos",
					"INVALID_INPUT"
				)}
			var pt3: Vector3 = Vector3(float(warr[0]), float(warr[1]), float(warr[2]))
			if cam3d.is_position_behind(pt3):
				return {"ok": false, "error": _make_error(
					ERR_INVALID_INPUT,
					"INVALID_INPUT: world_pos is behind the active 3D camera",
					"INVALID_INPUT"
				)}
			var projected3: Vector2 = cam3d.unproject_position(pt3)
			return {"ok": true, "has": true, "value": projected3, "resolved": true}
		if warr.size() == 2 and _is_number(warr[0]) and _is_number(warr[1]):
			var pt2: Vector2 = Vector2(float(warr[0]), float(warr[1]))
			var projected2: Vector2 = root_vp_w.get_canvas_transform() * pt2
			return {"ok": true, "has": true, "value": projected2, "resolved": true}
		return {"ok": false, "error": _make_error(
			ERR_INVALID_INPUT,
			"INVALID_INPUT: 'world_pos' must be [x, y, z] or [x, y] of finite numbers",
			"INVALID_INPUT"
		)}

	if raw_pos != null:
		if not _is_vec2_array(raw_pos):
			return {"ok": false, "error": _make_error(
				ERR_INVALID_INPUT,
				"INVALID_INPUT: 'position' must be [x, y] numbers",
				"INVALID_INPUT"
			)}
		return {"ok": true, "has": true, "value": _to_vec2(raw_pos), "resolved": false}

	return {"ok": true, "has": false, "value": Vector2.ZERO, "resolved": false}


static func _parse_track_nodes(raw: Variant) -> Dictionary:
	var out: Dictionary = {}
	if raw == null:
		return {"ok": true, "nodes": out}
	if raw is Array:
		var arr: Array = raw as Array
		var limit: int = mini(arr.size(), MAX_TRACKED_NODES)
		for i: int in range(limit):
			var item: Variant = arr[i]
			if not (item is String):
				return {"ok": false, "error": _make_error(
					ERR_INVALID_INPUT,
					"INVALID_INPUT: 'track_nodes' array elements must be node path strings",
					"INVALID_INPUT"
				)}
			var p: String = (item as String).strip_edges()
			if not p.is_empty():
				out[p] = []
		return {"ok": true, "nodes": out}
	if raw is Dictionary:
		var d: Dictionary = raw as Dictionary
		var keys: Array = d.keys()
		var k_limit: int = mini(keys.size(), MAX_TRACKED_NODES)
		for i: int in range(k_limit):
			var node_path: String = str(keys[i]).strip_edges()
			if node_path.is_empty():
				continue
			var prop_val: Variant = d[keys[i]]
			var props: Array[String] = []
			if prop_val is Array:
				var p_arr: Array = prop_val as Array
				var p_limit: int = mini(p_arr.size(), MAX_TRACKED_PROPS_PER_NODE)
				for j: int in range(p_limit):
					if p_arr[j] is String:
						var expr: String = (p_arr[j] as String).strip_edges()
						if not expr.is_empty():
							props.append(expr)
			elif prop_val != null:
				return {"ok": false, "error": _make_error(
					ERR_INVALID_INPUT,
					"INVALID_INPUT: 'track_nodes' values must be arrays of property path strings",
					"INVALID_INPUT"
				)}
			out[node_path] = props
		return {"ok": true, "nodes": out}
	return {"ok": false, "error": _make_error(
		ERR_INVALID_INPUT,
		"INVALID_INPUT: 'track_nodes' must be an array of node paths or a map of node_path -> property list",
		"INVALID_INPUT"
	)}


static func _make_error(code: int, message: String, rpc_code: String) -> Dictionary:
	return {
		"code": code,
		"message": message,
		"data": {"code": rpc_code},
	}
