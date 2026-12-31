extends RefCounted

const Telemetry := preload("res://addons/godot_livemcp/runtime/telemetry.gd")

const ERR_PERMISSION_DENIED: int = -32030
const ERR_INVALID_WATCHPOINT: int = -32043

const MAX_CONDITIONS: int = 16
const MAX_PRE_TRIGGER_FRAMES: int = 4
const MAX_POST_TRIGGER_TICKS: int = 10

const VALID_TYPES: PackedStringArray = [
	"property_changed",
	"property_threshold",
	"node_added",
	"node_removed",
	"log_event",
	"signal_emitted",
	"physics_state",
]
const VALID_OPS: PackedStringArray = ["<", "<=", ">", ">=", "==", "!=", "is_nan"]
const VALID_LOG_LEVELS: PackedStringArray = ["all", "info", "warning", "error"]
const VALID_PHYSICS_CONDITIONS: PackedStringArray = [
	"left_floor",
	"landed",
	"wall_hit",
	"ceiling_hit",
	"entered_area",
	"exited_area",
	"speed_gt",
	"sleeping_changed",
]
const FORBIDDEN_KEYS: PackedStringArray = ["eval", "expression", "code", "script", "exec"]

var _owner: Node = null
var _armed: bool = false
var _tree: SceneTree = null
var _log_capture: Object = null
var _mode: String = "any"
var _conditions: Array[Dictionary] = []
var _connected_signals: Array[Dictionary] = []
var _tree_added_connected: bool = false
var _tree_removed_connected: bool = false
var _log_start_id: int = 0
var _log_cursor: int = 0
var _pause_on_trigger: bool = true
var _capture_on_trigger: bool = true
var _pre_trigger_frames: int = 0
var _post_trigger_ticks: int = 0


func _init(owner: Node) -> void:
	_owner = owner


func is_armed() -> bool:
	return _armed


func get_pause_on_trigger() -> bool:
	return _pause_on_trigger


func get_capture_on_trigger() -> bool:
	return _capture_on_trigger


func get_pre_trigger_frames() -> int:
	return _pre_trigger_frames


func get_post_trigger_ticks() -> int:
	return _post_trigger_ticks


func get_log_start_id() -> int:
	return _log_start_id


static func parse_config(raw: Variant) -> Dictionary:
	if raw == null:
		return {"ok": true, "config": {}}

	var mode: String = "any"
	var pause_on_trigger: bool = true
	var capture_on_trigger: bool = true
	var pre_trigger_frames: int = 0
	var post_trigger_ticks: int = 0
	var raw_conditions: Array = []

	if raw is Array:
		raw_conditions = raw as Array
	elif raw is Dictionary:
		var d: Dictionary = raw as Dictionary
		for bad_k: String in FORBIDDEN_KEYS:
			if d.has(bad_k):
				return _err_result(
					ERR_INVALID_WATCHPOINT,
					"INVALID_WATCHPOINT: Forbidden key '%s' is not allowed (declarative conditions only)" % bad_k,
					"INVALID_WATCHPOINT"
				)
		if d.has("pause_on_trigger") and d["pause_on_trigger"] is bool:
			pause_on_trigger = d["pause_on_trigger"] as bool
		if d.has("capture_on_trigger") and d["capture_on_trigger"] is bool:
			capture_on_trigger = d["capture_on_trigger"] as bool
		if d.has("pre_trigger_frames") and _is_number(d["pre_trigger_frames"]):
			pre_trigger_frames = clampi(int(d["pre_trigger_frames"]), 0, MAX_PRE_TRIGGER_FRAMES)
		if d.has("post_trigger_ticks") and _is_number(d["post_trigger_ticks"]):
			post_trigger_ticks = clampi(int(d["post_trigger_ticks"]), 0, MAX_POST_TRIGGER_TICKS)
		if d.has("conditions"):
			if not (d["conditions"] is Array):
				return _err_result(ERR_INVALID_WATCHPOINT, "INVALID_WATCHPOINT: 'conditions' must be an array", "INVALID_WATCHPOINT")
			raw_conditions = d["conditions"] as Array
			if d.has("mode") and d["mode"] is String:
				mode = (d["mode"] as String).strip_edges().to_lower()
				if mode != "any" and mode != "all":
					return _err_result(ERR_INVALID_WATCHPOINT, "INVALID_WATCHPOINT: 'mode' must be 'any' or 'all'", "INVALID_WATCHPOINT")
		else:
			raw_conditions = [d]
	else:
		return _err_result(ERR_INVALID_WATCHPOINT, "INVALID_WATCHPOINT: 'stop_on' must be a condition object or array", "INVALID_WATCHPOINT")

	if raw_conditions.is_empty():
		return _err_result(ERR_INVALID_WATCHPOINT, "INVALID_WATCHPOINT: At least one watchpoint condition is required", "INVALID_WATCHPOINT")
	if raw_conditions.size() > MAX_CONDITIONS:
		return _err_result(ERR_INVALID_WATCHPOINT, "INVALID_WATCHPOINT: At most %d watchpoint conditions are allowed" % MAX_CONDITIONS, "INVALID_WATCHPOINT")

	var compiled: Array[Dictionary] = []
	for idx: int in range(raw_conditions.size()):
		var item: Variant = raw_conditions[idx]
		if not (item is Dictionary):
			return _err_result(ERR_INVALID_WATCHPOINT, "INVALID_WATCHPOINT: Condition %d must be an object" % idx, "INVALID_WATCHPOINT")
		var parsed_cond: Dictionary = _parse_single_condition(item as Dictionary, idx)
		if not bool(parsed_cond.get("ok", false)):
			return parsed_cond
		compiled.append(parsed_cond["condition"] as Dictionary)

	return {
		"ok": true,
		"config": {
			"mode": mode,
			"pause_on_trigger": pause_on_trigger,
			"capture_on_trigger": capture_on_trigger,
			"pre_trigger_frames": pre_trigger_frames,
			"post_trigger_ticks": post_trigger_ticks,
			"conditions": compiled,
		},
	}


static func _parse_single_condition(d: Dictionary, idx: int) -> Dictionary:
	for bad_k: String in FORBIDDEN_KEYS:
		if d.has(bad_k):
			return _err_result(
				ERR_INVALID_WATCHPOINT,
				"INVALID_WATCHPOINT: Forbidden key '%s' in condition %d" % [bad_k, idx],
				"INVALID_WATCHPOINT"
			)

	var raw_type: Variant = d.get("type", "")
	if not (raw_type is String):
		return _err_result(ERR_INVALID_WATCHPOINT, "INVALID_WATCHPOINT: Condition %d requires string 'type'" % idx, "INVALID_WATCHPOINT")
	var wp_type: String = (raw_type as String).strip_edges().to_lower()
	if not VALID_TYPES.has(wp_type):
		return _err_result(
			ERR_INVALID_WATCHPOINT,
			"INVALID_WATCHPOINT: Unsupported watchpoint type '%s'" % wp_type,
			"INVALID_WATCHPOINT"
		)

	var wp_name: String = str(d.get("name", "")).strip_edges()
	if wp_name.is_empty():
		wp_name = "%s_%d" % [wp_type, idx]

	for path_key: String in ["node_path", "parent_path"]:
		if d.has(path_key) and d[path_key] is String:
			var p_str: String = (d[path_key] as String).strip_edges()
			if not p_str.is_empty() and Telemetry._is_internal_bridge_path(p_str):
				return _err_result(
					ERR_PERMISSION_DENIED,
					"PERMISSION_DENIED: Watchpoints cannot target internal GodotLiveMCP runtime nodes",
					"PERMISSION_DENIED"
				)

	var cond: Dictionary = {
		"index": idx,
		"name": wp_name,
		"type": wp_type,
		"matched": false,
		"match_payload": {},
	}

	if wp_type == "property_changed":
		var np: String = str(d.get("node_path", "")).strip_edges()
		var prop: String = str(d.get("property", "")).strip_edges()
		if np.is_empty() or prop.is_empty():
			return _err_result(ERR_INVALID_WATCHPOINT, "INVALID_WATCHPOINT: property_changed requires 'node_path' and 'property'", "INVALID_WATCHPOINT")
		var min_delta: float = 0.0
		if d.has("min_delta") and d["min_delta"] != null:
			if not _is_number(d["min_delta"]) or float(d["min_delta"]) < 0.0:
				return _err_result(ERR_INVALID_WATCHPOINT, "INVALID_WATCHPOINT: 'min_delta' must be a number >= 0", "INVALID_WATCHPOINT")
			min_delta = float(d["min_delta"])
		cond["node_path"] = np
		cond["property"] = prop
		cond["tokens"] = Telemetry._parse_property_path(prop)
		cond["min_delta"] = min_delta
		cond["has_baseline"] = false
		cond["baseline"] = null
		cond["cached_id"] = 0

	elif wp_type == "property_threshold":
		var np_t: String = str(d.get("node_path", "")).strip_edges()
		var prop_t: String = str(d.get("property", "")).strip_edges()
		var op: String = str(d.get("op", "")).strip_edges().to_lower()
		if np_t.is_empty() or prop_t.is_empty():
			return _err_result(ERR_INVALID_WATCHPOINT, "INVALID_WATCHPOINT: property_threshold requires 'node_path' and 'property'", "INVALID_WATCHPOINT")
		if not VALID_OPS.has(op):
			return _err_result(ERR_INVALID_WATCHPOINT, "INVALID_WATCHPOINT: Unsupported operator '%s'" % op, "INVALID_WATCHPOINT")
		if op != "is_nan" and not d.has("value"):
			return _err_result(ERR_INVALID_WATCHPOINT, "INVALID_WATCHPOINT: property_threshold requires 'value' for op '%s'" % op, "INVALID_WATCHPOINT")
		cond["node_path"] = np_t
		cond["property"] = prop_t
		cond["tokens"] = Telemetry._parse_property_path(prop_t)
		cond["op"] = op
		cond["value"] = d.get("value", null)
		cond["cached_id"] = 0

	elif wp_type == "node_added" or wp_type == "node_removed":
		cond["node_path"] = str(d.get("node_path", "")).strip_edges()
		cond["parent_path"] = str(d.get("parent_path", "")).strip_edges()
		cond["name_pattern"] = str(d.get("name_pattern", "")).strip_edges()
		cond["class_name"] = str(d.get("class_name", "")).strip_edges()
		cond["group"] = str(d.get("group", "")).strip_edges()

	elif wp_type == "log_event":
		var lvl: String = str(d.get("level", "error")).strip_edges().to_lower()
		if lvl.is_empty():
			lvl = "error"
		if not VALID_LOG_LEVELS.has(lvl):
			return _err_result(ERR_INVALID_WATCHPOINT, "INVALID_WATCHPOINT: Invalid log level '%s'" % lvl, "INVALID_WATCHPOINT")
		cond["level"] = lvl
		cond["contains"] = str(d.get("contains", "")).strip_edges().to_lower()

	elif wp_type == "signal_emitted":
		var np_s: String = str(d.get("node_path", "")).strip_edges()
		var sig_name: String = str(d.get("signal_name", "")).strip_edges()
		if np_s.is_empty() or sig_name.is_empty():
			return _err_result(ERR_INVALID_WATCHPOINT, "INVALID_WATCHPOINT: signal_emitted requires 'node_path' and 'signal_name'", "INVALID_WATCHPOINT")
		var args_match: Array = []
		var has_args_match: bool = false
		if d.has("args_match") and d["args_match"] != null:
			if not (d["args_match"] is Array):
				return _err_result(ERR_INVALID_WATCHPOINT, "INVALID_WATCHPOINT: 'args_match' must be an array", "INVALID_WATCHPOINT")
			args_match = (d["args_match"] as Array).duplicate(true)
			has_args_match = true
		cond["node_path"] = np_s
		cond["signal_name"] = sig_name
		cond["has_args_match"] = has_args_match
		cond["args_match"] = args_match

	elif wp_type == "physics_state":
		var np_p: String = str(d.get("node_path", "")).strip_edges()
		var phys_cond: String = str(d.get("condition", "")).strip_edges().to_lower()
		if np_p.is_empty() or not VALID_PHYSICS_CONDITIONS.has(phys_cond):
			return _err_result(
				ERR_INVALID_WATCHPOINT,
				"INVALID_WATCHPOINT: physics_state requires 'node_path' and valid 'condition'",
				"INVALID_WATCHPOINT"
			)
		var threshold: float = 0.0
		if phys_cond == "speed_gt":
			if not d.has("threshold") or not _is_number(d["threshold"]):
				return _err_result(ERR_INVALID_WATCHPOINT, "INVALID_WATCHPOINT: physics_state 'speed_gt' requires numeric 'threshold'", "INVALID_WATCHPOINT")
			threshold = float(d["threshold"])
		cond["node_path"] = np_p
		cond["condition"] = phys_cond
		cond["threshold"] = threshold
		cond["cached_id"] = 0
		cond["has_prev"] = false
		cond["prev_on_floor"] = false
		cond["prev_sleeping"] = false
		cond["prev_overlap_count"] = 0

	return {"ok": true, "condition": cond}


func arm(config: Dictionary, tree: SceneTree, log_capture: Object) -> Dictionary:
	disarm()
	if config.is_empty():
		return {"ok": true}
	if tree == null:
		return _err_result(ERR_INVALID_WATCHPOINT, "INVALID_WATCHPOINT: SceneTree is unavailable", "INVALID_WATCHPOINT")

	_tree = tree
	_log_capture = log_capture
	_mode = str(config.get("mode", "any"))
	_pause_on_trigger = bool(config.get("pause_on_trigger", true))
	_capture_on_trigger = bool(config.get("capture_on_trigger", true))
	_pre_trigger_frames = int(config.get("pre_trigger_frames", 0))
	_post_trigger_ticks = int(config.get("post_trigger_ticks", 0))
	_conditions = []

	if _log_capture != null and _log_capture.has_method("get_last_id"):
		_log_start_id = int(_log_capture.call("get_last_id"))
	else:
		_log_start_id = 0
	_log_cursor = _log_start_id

	var need_added: bool = false
	var need_removed: bool = false
	var raw_conds: Array = config.get("conditions", []) as Array

	for idx: int in range(raw_conds.size()):
		var cond: Dictionary = (raw_conds[idx] as Dictionary).duplicate(true)
		var wp_type: String = str(cond["type"])

		if wp_type == "node_added":
			need_added = true
		elif wp_type == "node_removed":
			need_removed = true
		elif wp_type == "property_changed":
			var node_c: Node = _resolve_node_safe(tree, str(cond["node_path"]))
			if node_c != null:
				cond["cached_id"] = node_c.get_instance_id()
				var res_c: Dictionary = Telemetry._resolve_compiled_tokens(node_c, cond["tokens"] as Array)
				if bool(res_c.get("found", false)):
					cond["has_baseline"] = true
					cond["baseline"] = Telemetry.serialize_variant(res_c["value"], 0, 1)
		elif wp_type == "physics_state":
			var node_p: Node = _resolve_node_safe(tree, str(cond["node_path"]))
			if node_p != null:
				cond["cached_id"] = node_p.get_instance_id()
				_init_physics_baseline(node_p, cond)
		elif wp_type == "signal_emitted":
			var node_s: Node = _resolve_node_safe(tree, str(cond["node_path"]))
			if node_s == null:
				disarm()
				return _err_result(
					ERR_INVALID_WATCHPOINT,
					"INVALID_WATCHPOINT: Signal target node '%s' not found" % str(cond["node_path"]),
					"INVALID_WATCHPOINT"
				)
			var sig_name: String = str(cond["signal_name"])
			if not node_s.has_signal(sig_name):
				disarm()
				return _err_result(
					ERR_INVALID_WATCHPOINT,
					"INVALID_WATCHPOINT: Node '%s' has no signal '%s'" % [str(cond["node_path"]), sig_name],
					"INVALID_WATCHPOINT"
				)
			var arg_count: int = _get_signal_arg_count(node_s, sig_name)
			if arg_count < 0 or arg_count > 6:
				disarm()
				return _err_result(
					ERR_INVALID_WATCHPOINT,
					"INVALID_WATCHPOINT: Signal '%s' has unsupported argument count %d (max 6)" % [sig_name, arg_count],
					"INVALID_WATCHPOINT"
				)
			var cb: Callable = Callable(self, "_on_watch_signal_%d" % arg_count).bind(idx)
			var cerr: Error = node_s.connect(sig_name, cb)
			if cerr != OK:
				disarm()
				return _err_result(
					ERR_INVALID_WATCHPOINT,
					"INVALID_WATCHPOINT: Failed to connect signal '%s': %s" % [sig_name, error_string(cerr)],
					"INVALID_WATCHPOINT"
				)
			_connected_signals.append({
				"object_id": node_s.get_instance_id(),
				"signal_name": sig_name,
				"callable": cb,
			})

		_conditions.append(cond)

	if need_added and not tree.node_added.is_connected(_on_tree_node_added):
		tree.node_added.connect(_on_tree_node_added)
		_tree_added_connected = true
	if need_removed and not tree.node_removed.is_connected(_on_tree_node_removed):
		tree.node_removed.connect(_on_tree_node_removed)
		_tree_removed_connected = true

	_armed = true
	return {"ok": true}


func disarm() -> void:
	_armed = false
	if _tree != null and is_instance_valid(_tree):
		if _tree_added_connected and _tree.node_added.is_connected(_on_tree_node_added):
			_tree.node_added.disconnect(_on_tree_node_added)
		if _tree_removed_connected and _tree.node_removed.is_connected(_on_tree_node_removed):
			_tree.node_removed.disconnect(_on_tree_node_removed)
	_tree_added_connected = false
	_tree_removed_connected = false

	for conn: Dictionary in _connected_signals:
		var obj_id: int = int(conn.get("object_id", 0))
		var sig_name: String = str(conn.get("signal_name", ""))
		var cb: Callable = conn.get("callable", Callable()) as Callable
		if obj_id != 0 and not sig_name.is_empty() and cb.is_valid():
			var obj: Object = instance_from_id(obj_id)
			if obj != null and is_instance_valid(obj) and obj.is_connected(sig_name, cb):
				obj.disconnect(sig_name, cb)
	_connected_signals.clear()
	_conditions.clear()
	_tree = null
	_log_capture = null


func evaluate_tick(tree: SceneTree, sim_tick: int, engine_tick: int, elapsed_ticks: int) -> Dictionary:
	if not _armed or _conditions.is_empty() or tree == null:
		return {}

	var new_logs: Array = []
	var logs_fetched: bool = false
	var all_matched: bool = true
	var first_match: Dictionary = {}

	for cond: Dictionary in _conditions:
		if not bool(cond["matched"]):
			var wp_type: String = str(cond["type"])
			if wp_type == "property_changed":
				_eval_property_changed(tree, cond)
			elif wp_type == "property_threshold":
				_eval_property_threshold(tree, cond)
			elif wp_type == "physics_state":
				_eval_physics_state(tree, cond)
			elif wp_type == "log_event":
				if not logs_fetched:
					logs_fetched = true
					new_logs = _fetch_new_logs()
				_eval_log_event(cond, new_logs)

		if bool(cond["matched"]):
			if first_match.is_empty():
				first_match = (cond["match_payload"] as Dictionary).duplicate(true)
				first_match["name"] = str(cond["name"])
				first_match["type"] = str(cond["type"])
				first_match["sim_tick"] = sim_tick
				first_match["engine_physics_tick"] = engine_tick
				first_match["elapsed_ticks"] = elapsed_ticks
			if _mode == "any":
				return first_match
		else:
			all_matched = false

	if _mode == "all" and all_matched and not first_match.is_empty():
		var matched_list: Array[Dictionary] = []
		for cond: Dictionary in _conditions:
			var mp: Dictionary = (cond["match_payload"] as Dictionary).duplicate(true)
			mp["name"] = str(cond["name"])
			mp["type"] = str(cond["type"])
			matched_list.append(mp)
		first_match["matched_conditions"] = matched_list
		return first_match

	return {}


func collect_trigger_logs(limit: int = 50) -> Array:
	if _log_capture == null or not _log_capture.has_method("get_logs"):
		return []
	var res: Dictionary = _log_capture.call("get_logs", {
		"since_id": _log_start_id,
		"level": "all",
		"limit": limit,
	}) as Dictionary
	if bool(res.get("ok", false)):
		var payload: Dictionary = res.get("result", {}) as Dictionary
		return payload.get("entries", []) as Array
	return []


func _fetch_new_logs() -> Array:
	if _log_capture == null or not _log_capture.has_method("get_last_id"):
		return []
	var latest_id: int = int(_log_capture.call("get_last_id"))
	if latest_id <= _log_cursor:
		return []
	var res: Dictionary = _log_capture.call("get_logs", {
		"since_id": _log_cursor,
		"level": "all",
		"limit": 100,
	}) as Dictionary
	if not bool(res.get("ok", false)):
		return []
	var payload: Dictionary = res.get("result", {}) as Dictionary
	_log_cursor = int(payload.get("last_id", latest_id))
	return payload.get("entries", []) as Array


func _eval_property_changed(tree: SceneTree, cond: Dictionary) -> void:
	var node: Node = _resolve_cached_node(tree, cond)
	if node == null:
		return
	var res: Dictionary = Telemetry._resolve_compiled_tokens(node, cond["tokens"] as Array)
	if not bool(res.get("found", false)):
		return
	var cur_val: Variant = Telemetry.serialize_variant(res["value"], 0, 1)
	if not bool(cond["has_baseline"]):
		cond["has_baseline"] = true
		cond["baseline"] = cur_val
		return
	var old_val: Variant = cond["baseline"]
	var changed: bool = false
	var min_delta: float = float(cond.get("min_delta", 0.0))
	if _is_number(old_val) and _is_number(cur_val):
		var diff: float = absf(float(cur_val) - float(old_val))
		changed = (diff >= min_delta) if min_delta > 0.0 else (diff > 0.0)
	else:
		changed = not _variant_equal(old_val, cur_val)
	if changed:
		cond["matched"] = true
		cond["match_payload"] = {
			"node_path": str(cond["node_path"]),
			"property": str(cond["property"]),
			"old_value": old_val,
			"new_value": cur_val,
		}


func _eval_property_threshold(tree: SceneTree, cond: Dictionary) -> void:
	var node: Node = _resolve_cached_node(tree, cond)
	if node == null:
		return
	var res: Dictionary = Telemetry._resolve_compiled_tokens(node, cond["tokens"] as Array)
	if not bool(res.get("found", false)):
		return
	var raw_val: Variant = res["value"]
	var op: String = str(cond["op"])
	var threshold: Variant = cond["value"]
	var hit: bool = false
	if op == "is_nan":
		hit = (raw_val is float and is_nan(raw_val as float))
	elif op == "==":
		var ser_eq: Variant = Telemetry.serialize_variant(raw_val, 0, 1)
		if _is_number(ser_eq) and _is_number(threshold):
			hit = absf(float(ser_eq) - float(threshold)) <= 0.000001
		else:
			hit = _variant_equal(ser_eq, threshold)
	elif op == "!=":
		var ser_ne: Variant = Telemetry.serialize_variant(raw_val, 0, 1)
		if _is_number(ser_ne) and _is_number(threshold):
			hit = absf(float(ser_ne) - float(threshold)) > 0.000001
		else:
			hit = not _variant_equal(ser_ne, threshold)
	elif _is_number(raw_val) and _is_number(threshold):
		var a: float = float(raw_val)
		var b: float = float(threshold)
		if op == "<":
			hit = a < b
		elif op == "<=":
			hit = a <= b
		elif op == ">":
			hit = a > b
		elif op == ">=":
			hit = a >= b
	if hit:
		cond["matched"] = true
		cond["match_payload"] = {
			"node_path": str(cond["node_path"]),
			"property": str(cond["property"]),
			"op": op,
			"threshold": threshold,
			"value": Telemetry.serialize_variant(raw_val, 0, 1),
		}


func _eval_log_event(cond: Dictionary, entries: Array) -> void:
	var wanted_level: String = str(cond["level"])
	var needle: String = str(cond["contains"])
	for item_v: Variant in entries:
		if not (item_v is Dictionary):
			continue
		var entry: Dictionary = item_v as Dictionary
		var e_lvl: String = str(entry.get("level", ""))
		if wanted_level != "all" and e_lvl != wanted_level:
			continue
		var msg: String = str(entry.get("message", ""))
		if not needle.is_empty() and not msg.to_lower().contains(needle):
			continue
		cond["matched"] = true
		cond["match_payload"] = {
			"level": e_lvl,
			"message": msg,
			"log_id": int(entry.get("id", 0)),
			"file": str(entry.get("file", "")),
			"line": int(entry.get("line", 0)),
		}
		return


func _init_physics_baseline(node: Node, cond: Dictionary) -> void:
	cond["has_prev"] = true
	if node is CharacterBody3D:
		cond["prev_on_floor"] = (node as CharacterBody3D).is_on_floor()
	elif node is CharacterBody2D:
		cond["prev_on_floor"] = (node as CharacterBody2D).is_on_floor()
	elif node is RigidBody3D:
		cond["prev_sleeping"] = (node as RigidBody3D).sleeping
	elif node is RigidBody2D:
		cond["prev_sleeping"] = (node as RigidBody2D).sleeping
	elif node is Area3D:
		cond["prev_overlap_count"] = (node as Area3D).get_overlapping_bodies().size() + (node as Area3D).get_overlapping_areas().size()
	elif node is Area2D:
		cond["prev_overlap_count"] = (node as Area2D).get_overlapping_bodies().size() + (node as Area2D).get_overlapping_areas().size()


func _eval_physics_state(tree: SceneTree, cond: Dictionary) -> void:
	var node: Node = _resolve_cached_node(tree, cond)
	if node == null:
		return
	if not bool(cond.get("has_prev", false)):
		_init_physics_baseline(node, cond)
		return

	var pcond: String = str(cond["condition"])
	var hit: bool = false
	var extra: Dictionary = {}

	if pcond == "left_floor" or pcond == "landed":
		var now_floor: bool = false
		if node is CharacterBody3D:
			now_floor = (node as CharacterBody3D).is_on_floor()
		elif node is CharacterBody2D:
			now_floor = (node as CharacterBody2D).is_on_floor()
		var prev_floor: bool = bool(cond["prev_on_floor"])
		cond["prev_on_floor"] = now_floor
		if pcond == "left_floor" and prev_floor and not now_floor:
			hit = true
		elif pcond == "landed" and not prev_floor and now_floor:
			hit = true
		extra["on_floor"] = now_floor
	elif pcond == "wall_hit":
		if node is CharacterBody3D:
			hit = (node as CharacterBody3D).is_on_wall()
		elif node is CharacterBody2D:
			hit = (node as CharacterBody2D).is_on_wall()
	elif pcond == "ceiling_hit":
		if node is CharacterBody3D:
			hit = (node as CharacterBody3D).is_on_ceiling()
		elif node is CharacterBody2D:
			hit = (node as CharacterBody2D).is_on_ceiling()
	elif pcond == "entered_area" or pcond == "exited_area":
		var now_cnt: int = 0
		if node is Area3D:
			now_cnt = (node as Area3D).get_overlapping_bodies().size() + (node as Area3D).get_overlapping_areas().size()
		elif node is Area2D:
			now_cnt = (node as Area2D).get_overlapping_bodies().size() + (node as Area2D).get_overlapping_areas().size()
		var prev_cnt: int = int(cond["prev_overlap_count"])
		cond["prev_overlap_count"] = now_cnt
		if pcond == "entered_area" and now_cnt > prev_cnt:
			hit = true
		elif pcond == "exited_area" and now_cnt < prev_cnt:
			hit = true
		extra["overlapping_count"] = now_cnt
	elif pcond == "speed_gt":
		var speed: float = 0.0
		if node is CharacterBody3D:
			speed = (node as CharacterBody3D).velocity.length()
		elif node is CharacterBody2D:
			speed = (node as CharacterBody2D).velocity.length()
		elif node is RigidBody3D:
			speed = (node as RigidBody3D).linear_velocity.length()
		elif node is RigidBody2D:
			speed = (node as RigidBody2D).linear_velocity.length()
		hit = speed > float(cond["threshold"])
		extra["speed"] = snappedf(speed, 0.0001)
		extra["threshold"] = float(cond["threshold"])
	elif pcond == "sleeping_changed":
		var now_sleep: bool = false
		if node is RigidBody3D:
			now_sleep = (node as RigidBody3D).sleeping
		elif node is RigidBody2D:
			now_sleep = (node as RigidBody2D).sleeping
		var prev_sleep: bool = bool(cond["prev_sleeping"])
		cond["prev_sleeping"] = now_sleep
		if now_sleep != prev_sleep:
			hit = true
			extra["sleeping"] = now_sleep

	if hit:
		cond["matched"] = true
		var payload: Dictionary = {
			"node_path": str(cond["node_path"]),
			"condition": pcond,
		}
		for k: Variant in extra.keys():
			payload[k] = extra[k]
		cond["match_payload"] = payload


func _on_tree_node_added(node: Node) -> void:
	if not _armed or node == null or not is_instance_valid(node):
		return
	var node_path: String = String(node.get_path()) if node.is_inside_tree() else String(node.name)
	if Telemetry._is_internal_bridge_path(node_path):
		return
	for cond: Dictionary in _conditions:
		if bool(cond["matched"]) or str(cond["type"]) != "node_added":
			continue
		if _matches_node_filter(node, node_path, cond):
			cond["matched"] = true
			cond["match_payload"] = {
				"node_path": node_path,
				"node_name": String(node.name),
				"node_class": node.get_class(),
			}


func _on_tree_node_removed(node: Node) -> void:
	if not _armed or node == null or not is_instance_valid(node):
		return
	var node_path: String = String(node.get_path()) if node.is_inside_tree() else String(node.name)
	if Telemetry._is_internal_bridge_path(node_path):
		return
	for cond: Dictionary in _conditions:
		if bool(cond["matched"]) or str(cond["type"]) != "node_removed":
			continue
		if _matches_node_filter(node, node_path, cond):
			cond["matched"] = true
			cond["match_payload"] = {
				"node_path": node_path,
				"node_name": String(node.name),
				"node_class": node.get_class(),
			}


static func _matches_node_filter(node: Node, node_path: String, cond: Dictionary) -> bool:
	var req_path: String = str(cond.get("node_path", ""))
	if not req_path.is_empty() and node_path != req_path:
		return false
	var req_parent: String = str(cond.get("parent_path", ""))
	if not req_parent.is_empty():
		var parent: Node = node.get_parent()
		var parent_path: String = String(parent.get_path()) if (parent != null and parent.is_inside_tree()) else ""
		if parent_path != req_parent:
			return false
	var pat: String = str(cond.get("name_pattern", ""))
	if not pat.is_empty():
		var nname: String = String(node.name)
		if pat.contains("*") or pat.contains("?"):
			if not nname.matchn(pat):
				return false
		elif nname != pat:
			return false
	var cls_filter: String = str(cond.get("class_name", ""))
	if not cls_filter.is_empty() and not node.is_class(cls_filter):
		return false
	var grp_filter: String = str(cond.get("group", ""))
	if not grp_filter.is_empty() and not node.is_in_group(StringName(grp_filter)):
		return false
	return true


func _handle_signal_fired(cond_idx: int, args: Array) -> void:
	if not _armed or cond_idx < 0 or cond_idx >= _conditions.size():
		return
	var cond: Dictionary = _conditions[cond_idx]
	if bool(cond["matched"]) or str(cond["type"]) != "signal_emitted":
		return
	var ser_args: Array = []
	for a: Variant in args:
		ser_args.append(Telemetry.serialize_variant(a, 0, 1))
	if bool(cond.get("has_args_match", false)):
		var expected: Array = cond.get("args_match", []) as Array
		if ser_args.size() < expected.size():
			return
		for i: int in range(expected.size()):
			if not _variant_equal(ser_args[i], expected[i]):
				return
	cond["matched"] = true
	cond["match_payload"] = {
		"node_path": str(cond["node_path"]),
		"signal_name": str(cond["signal_name"]),
		"args": ser_args,
	}


func _on_watch_signal_0(cond_idx: int) -> void:
	_handle_signal_fired(cond_idx, [])


func _on_watch_signal_1(a0: Variant, cond_idx: int) -> void:
	_handle_signal_fired(cond_idx, [a0])


func _on_watch_signal_2(a0: Variant, a1: Variant, cond_idx: int) -> void:
	_handle_signal_fired(cond_idx, [a0, a1])


func _on_watch_signal_3(a0: Variant, a1: Variant, a2: Variant, cond_idx: int) -> void:
	_handle_signal_fired(cond_idx, [a0, a1, a2])


func _on_watch_signal_4(a0: Variant, a1: Variant, a2: Variant, a3: Variant, cond_idx: int) -> void:
	_handle_signal_fired(cond_idx, [a0, a1, a2, a3])


func _on_watch_signal_5(a0: Variant, a1: Variant, a2: Variant, a3: Variant, a4: Variant, cond_idx: int) -> void:
	_handle_signal_fired(cond_idx, [a0, a1, a2, a3, a4])


func _on_watch_signal_6(a0: Variant, a1: Variant, a2: Variant, a3: Variant, a4: Variant, a5: Variant, cond_idx: int) -> void:
	_handle_signal_fired(cond_idx, [a0, a1, a2, a3, a4, a5])


static func _get_signal_arg_count(obj: Object, sig_name: String) -> int:
	for info: Dictionary in obj.get_signal_list():
		if str(info.get("name", "")) == sig_name:
			var sig_args: Variant = info.get("args", [])
			if sig_args is Array:
				return (sig_args as Array).size()
			return 0
	return -1


func _resolve_cached_node(tree: SceneTree, cond: Dictionary) -> Node:
	var cid: int = int(cond.get("cached_id", 0))
	if cid != 0:
		var inst: Object = instance_from_id(cid)
		if inst != null and is_instance_valid(inst) and inst is Node and (inst as Node).is_inside_tree():
			return inst as Node
	var node: Node = _resolve_node_safe(tree, str(cond["node_path"]))
	if node != null:
		cond["cached_id"] = node.get_instance_id()
	else:
		cond["cached_id"] = 0
	return node


func _resolve_node_safe(tree: SceneTree, path: String) -> Node:
	if path.is_empty() or Telemetry._is_internal_bridge_path(path):
		return null
	var node: Node = null
	if path == "/root":
		node = tree.root
	elif path.begins_with("/"):
		node = tree.root.get_node_or_null(NodePath(path))
	elif tree.current_scene != null:
		node = tree.current_scene.get_node_or_null(NodePath(path))
	if node == null or not is_instance_valid(node):
		return null
	if _owner != null and is_instance_valid(_owner):
		if node == _owner or _owner.is_ancestor_of(node):
			return null
	if node.is_inside_tree() and Telemetry._is_internal_bridge_path(String(node.get_path())):
		return null
	return node


static func _is_number(value: Variant) -> bool:
	return (value is int or value is float) and not (value is bool)


static func _variant_equal(a: Variant, b: Variant) -> bool:
	if _is_number(a) and _is_number(b):
		return absf(float(a) - float(b)) <= 0.000001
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


static func _err_result(code: int, message: String, rpc_code: String) -> Dictionary:
	return {
		"ok": false,
		"error": {
			"code": code,
			"message": message,
			"data": {"code": rpc_code},
		},
	}
