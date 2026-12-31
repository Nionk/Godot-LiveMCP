extends RefCounted

const SessionDiscovery := preload("res://addons/godot_livemcp/runtime/session_discovery.gd")

const ERR_PERMISSION_DENIED: int = -32030
const ERR_NODE_NOT_FOUND: int = -32050
const ERR_METHOD_NOT_FOUND_ON_NODE: int = -32051
const ERR_INVALID_TELEMETRY_PARAMS: int = -32052
const ERR_PHYSICS_UNAVAILABLE: int = -32053

const MAX_SERIALIZE_DEPTH: int = 6
const MAX_OBJECT_DEPTH: int = 2
const MAX_NESTED_OBJECT_PROPS: int = 32
const MAX_TRACKED_NODES: int = 16
const MAX_TRACKED_PROPS_PER_NODE: int = 16
const MAX_COLLECTION_ITEMS: int = 100
const DEFAULT_SCENE_TREE_MAX_DEPTH: int = 4
const MAX_SCENE_TREE_MAX_DEPTH: int = 32
const DEFAULT_SCENE_TREE_MAX_NODES: int = 250
const MAX_SCENE_TREE_MAX_NODES: int = 2000
const DEFAULT_COLLISION_MASK: int = 0xFFFFFFFF
const DEFAULT_MAX_QUERY_RESULTS: int = 32
const MAX_QUERY_RESULTS: int = 64
const AGENT_TELEMETRY_GROUP: StringName = &"agent_telemetry"
const INTERNAL_BRIDGE_ROOT: String = "/root/GodotLiveMCP"
const CALL_METHOD_DENYLIST: Array[String] = [
	"set_script",
	"free",
	"queue_free",
	"propagate_call",
	"call",
	"call_deferred",
	"callv",
	"call_group",
	"call_group_flags",
	"set",
	"set_deferred",
	"set_indexed",
	"set_meta",
	"eval",
]
const SAFE_READONLY_GETTERS: Array[String] = [
	"is_on_floor",
	"is_on_wall",
	"is_on_ceiling",
	"is_playing",
	"get_current_node",
	"get_slide_collision_count",
	"get_real_velocity",
	"get_floor_normal",
	"get_overlapping_bodies",
	"get_overlapping_areas",
]
const MAX_PROP_CACHE_ENTRIES: int = 512

static var _prop_list_cache: Dictionary = {}

var _owner: Node = null
var _sim_tick_provider: Callable = Callable()
var _providers: Dictionary = {}
var _pending_physics_queries: Array[Dictionary] = []
var _pending_snapshots: Array[Dictionary] = []
var _deferred_snapshots: Array[Dictionary] = []
var _deferred_flush_scheduled: bool = false
var _shutting_down: bool = false


func _init(owner: Node, sim_tick_provider: Callable = Callable()) -> void:
	_owner = owner
	_sim_tick_provider = sim_tick_provider


func set_sim_tick_provider(sim_tick_provider: Callable) -> void:
	_sim_tick_provider = sim_tick_provider


func _get_sim_tick() -> int:
	if _sim_tick_provider.is_valid():
		return int(_sim_tick_provider.call())
	return Engine.get_physics_frames()


func register_provider(key: String, provider: Callable) -> void:
	if key.is_empty() or not provider.is_valid():
		return
	_providers[key] = provider


func unregister_provider(key: String) -> void:
	_providers.erase(key)


func get_providers() -> Dictionary:
	return _providers.duplicate()


func on_physics_tick() -> void:
	if _shutting_down or _owner == null or not is_instance_valid(_owner):
		_pending_physics_queries.clear()
		_pending_snapshots.clear()
		_deferred_snapshots.clear()
		return

	if not _pending_physics_queries.is_empty():
		var queries: Array[Dictionary] = _pending_physics_queries.duplicate()
		_pending_physics_queries.clear()
		for query_req: Dictionary in queries:
			_execute_physics_query(query_req)

	if not _pending_snapshots.is_empty():
		for snap_req: Dictionary in _pending_snapshots:
			_deferred_snapshots.append(snap_req)
		_pending_snapshots.clear()
		if not _deferred_flush_scheduled:
			_deferred_flush_scheduled = true
			Callable(self, "_flush_deferred_snapshots").call_deferred()


func on_client_disconnected() -> void:
	_pending_physics_queries.clear()
	_pending_snapshots.clear()
	_deferred_snapshots.clear()


func shutdown() -> void:
	_shutting_down = true
	_pending_physics_queries.clear()
	_pending_snapshots.clear()
	_deferred_snapshots.clear()
	_providers.clear()
	_prop_list_cache.clear()
	_owner = null


func scene_tree(params: Dictionary) -> Dictionary:
	var tree: SceneTree = _get_tree()
	if tree == null:
		return _err_result(ERR_INVALID_TELEMETRY_PARAMS, "INVALID_TELEMETRY_PARAMS: SceneTree is unavailable", "INVALID_TELEMETRY_PARAMS")

	var raw_root_path: Variant = params.get("root_path", "/root")
	var root_path: String = "/root"
	if raw_root_path is String:
		var trimmed: String = (raw_root_path as String).strip_edges()
		if not trimmed.is_empty():
			root_path = trimmed
	elif raw_root_path != null:
		return _err_result(ERR_INVALID_TELEMETRY_PARAMS, "INVALID_TELEMETRY_PARAMS: 'root_path' must be a string", "INVALID_TELEMETRY_PARAMS")

	var include_internal: bool = _to_bool(params.get("include_internal", false), false)
	if not include_internal and _is_internal_bridge_path(root_path):
		return _err_result(
			ERR_PERMISSION_DENIED,
			"PERMISSION_DENIED: Access to internal GodotLiveMCP runtime nodes is forbidden",
			"PERMISSION_DENIED"
		)

	var root_node: Node = _resolve_node(tree, root_path)
	if root_node == null:
		return _err_result(ERR_NODE_NOT_FOUND, "NODE_NOT_FOUND: Node '%s' does not exist" % root_path, "NODE_NOT_FOUND")
	if not include_internal and _is_internal_bridge_node(root_node):
		return _err_result(
			ERR_PERMISSION_DENIED,
			"PERMISSION_DENIED: Access to internal GodotLiveMCP runtime nodes is forbidden",
			"PERMISSION_DENIED"
		)

	var max_depth: int = clampi(_to_int(params.get("max_depth", DEFAULT_SCENE_TREE_MAX_DEPTH), DEFAULT_SCENE_TREE_MAX_DEPTH), 0, MAX_SCENE_TREE_MAX_DEPTH)
	var max_nodes: int = clampi(_to_int(params.get("max_nodes", DEFAULT_SCENE_TREE_MAX_NODES), DEFAULT_SCENE_TREE_MAX_NODES), 1, MAX_SCENE_TREE_MAX_NODES)

	var class_filter: String = ""
	var raw_class: Variant = params.get("class_filter", "")
	if raw_class is String:
		class_filter = (raw_class as String).strip_edges()

	var group_filter: String = ""
	var raw_group: Variant = params.get("group_filter", "")
	if raw_group is String:
		group_filter = (raw_group as String).strip_edges()

	var compact: bool = _to_bool(params.get("compact", false), false)

	var state: Dictionary = {
		"count": 0,
		"truncated": false,
		"has_filter": (not class_filter.is_empty()) or (not group_filter.is_empty()),
		"include_internal": include_internal,
		"compact": compact,
	}
	var root_entry: Variant = _traverse_scene_tree(root_node, 0, max_depth, max_nodes, class_filter, group_filter, state)
	return _ok_result({
		"root": root_entry,
		"node_count": int(state["count"]),
		"truncated": bool(state["truncated"]),
		"compact": compact,
	})


func inspect_node(params: Dictionary) -> Dictionary:
	var tree: SceneTree = _get_tree()
	if tree == null:
		return _err_result(ERR_INVALID_TELEMETRY_PARAMS, "INVALID_TELEMETRY_PARAMS: SceneTree is unavailable", "INVALID_TELEMETRY_PARAMS")

	var raw_path: Variant = params.get("node_path", "")
	if not (raw_path is String) or (raw_path as String).strip_edges().is_empty():
		return _err_result(ERR_INVALID_TELEMETRY_PARAMS, "INVALID_TELEMETRY_PARAMS: 'node_path' must be a non-empty string", "INVALID_TELEMETRY_PARAMS")
	var node_path: String = (raw_path as String).strip_edges()
	if _is_internal_bridge_path(node_path):
		return _err_result(
			ERR_PERMISSION_DENIED,
			"PERMISSION_DENIED: Access to internal GodotLiveMCP runtime nodes is forbidden",
			"PERMISSION_DENIED"
		)

	var node: Node = _resolve_node(tree, node_path)
	if node == null:
		return _err_result(ERR_NODE_NOT_FOUND, "NODE_NOT_FOUND: Node '%s' does not exist" % node_path, "NODE_NOT_FOUND")
	if _is_internal_bridge_node(node):
		return _err_result(
			ERR_PERMISSION_DENIED,
			"PERMISSION_DENIED: Access to internal GodotLiveMCP runtime nodes is forbidden",
			"PERMISSION_DENIED"
		)

	var object_depth: int = clampi(_to_int(params.get("object_depth", 0), 0), 0, MAX_OBJECT_DEPTH)
	var scope: String = "script"
	var raw_scope: Variant = params.get("scope", null)
	if raw_scope != null:
		if not (raw_scope is String):
			return _err_result(ERR_INVALID_TELEMETRY_PARAMS, "INVALID_TELEMETRY_PARAMS: 'scope' must be 'script', 'transform', or 'all'", "INVALID_TELEMETRY_PARAMS")
		scope = (raw_scope as String).strip_edges().to_lower()
		if scope != "script" and scope != "transform" and scope != "all":
			return _err_result(ERR_INVALID_TELEMETRY_PARAMS, "INVALID_TELEMETRY_PARAMS: Unsupported scope '%s' (expected 'script', 'transform', or 'all')" % scope, "INVALID_TELEMETRY_PARAMS")
	var requested_props: Variant = params.get("properties", null)
	var props_out: Dictionary = {}
	var missing_props: Array[String] = []

	if requested_props is Array and not (requested_props as Array).is_empty():
		var prop_list: Array = requested_props as Array
		var limit: int = mini(prop_list.size(), MAX_COLLECTION_ITEMS)
		for i: int in range(limit):
			var raw_prop: Variant = prop_list[i]
			if not (raw_prop is String):
				continue
			var prop_name: String = (raw_prop as String).strip_edges()
			if prop_name.is_empty():
				continue
			if not prop_name.contains(".") and not prop_name.contains("["):
				if _object_has_property(node, prop_name):
					props_out[prop_name] = serialize_variant(node.get(prop_name), 0, object_depth, {})
				else:
					var getter_res: Dictionary = _try_readonly_getter(node, prop_name)
					if bool(getter_res.get("found", false)):
						props_out[prop_name] = serialize_variant(getter_res["value"], 0, object_depth, {})
					else:
						missing_props.append(prop_name)
			else:
				var resolved: Dictionary = _resolve_property_path(node, prop_name)
				if bool(resolved.get("found", false)):
					props_out[prop_name] = serialize_variant(resolved["value"], 0, object_depth, {})
				else:
					missing_props.append(prop_name)
		if prop_list.size() > MAX_COLLECTION_ITEMS:
			props_out["__truncated"] = true
			props_out["__omitted"] = prop_list.size() - MAX_COLLECTION_ITEMS
	elif requested_props != null and not (requested_props is Array):
		return _err_result(ERR_INVALID_TELEMETRY_PARAMS, "INVALID_TELEMETRY_PARAMS: 'properties' must be an array of strings or null", "INVALID_TELEMETRY_PARAMS")
	else:
		_populate_default_properties(node, props_out, object_depth, scope)

	var inspect_result: Dictionary = {
		"path": String(node.get_path()) if node.is_inside_tree() else node_path,
		"type": node.get_class(),
		"groups": _get_public_groups(node),
		"properties": props_out,
	}
	if not missing_props.is_empty():
		inspect_result["missing_properties"] = missing_props
	return _ok_result(inspect_result)


func request_snapshot(params: Dictionary, callback: Callable) -> void:
	var tree: SceneTree = _get_tree()
	if tree == null:
		if callback.is_valid():
			callback.call(false, _make_error(ERR_INVALID_TELEMETRY_PARAMS, "INVALID_TELEMETRY_PARAMS: SceneTree is unavailable", "INVALID_TELEMETRY_PARAMS"))
		return

	var include_performance: bool = _to_bool(params.get("include_performance", true), true)
	var include_custom: bool = _to_bool(params.get("include_custom", true), true)
	var at_physics_end: bool = _to_bool(params.get("snapshot_at_physics_end", true), true)
	var parsed_track: Dictionary = parse_track_nodes(params.get("track_nodes", null))
	if not bool(parsed_track.get("ok", false)):
		if callback.is_valid():
			callback.call(false, parsed_track["error"] as Dictionary)
		return
	var compiled_track: Array[Dictionary] = compile_track_nodes(parsed_track["nodes"] as Dictionary)

	if not at_physics_end:
		if callback.is_valid():
			callback.call(true, _collect_snapshot(tree, include_performance, include_custom, compiled_track))
		return

	_pending_snapshots.append({
		"include_performance": include_performance,
		"include_custom": include_custom,
		"compiled_track": compiled_track,
		"callback": callback,
	})


func collect_snapshot_now(
	include_performance: bool = false,
	include_custom: bool = true,
	track_nodes: Variant = {}
) -> Dictionary:
	var tree: SceneTree = _get_tree()
	if tree == null:
		return {}
	var compiled_track: Array = []
	if track_nodes is Array:
		compiled_track = track_nodes as Array
	elif track_nodes is Dictionary and not (track_nodes as Dictionary).is_empty():
		compiled_track = compile_track_nodes(track_nodes as Dictionary)
	var snap: Dictionary = _collect_snapshot(tree, include_performance, include_custom, compiled_track)
	if not include_performance:
		snap.erase("performance")
	if not include_custom:
		snap.erase("custom_monitors")
		snap.erase("custom_providers")
	return snap


static func parse_track_nodes(raw: Variant) -> Dictionary:
	if raw == null:
		return {"ok": true, "nodes": {}}
	var out: Dictionary = {}
	if raw is Array:
		var arr: Array = raw as Array
		var limit: int = mini(arr.size(), MAX_TRACKED_NODES)
		for i: int in range(limit):
			if not (arr[i] is String):
				return _err_result(
					ERR_INVALID_TELEMETRY_PARAMS,
					"INVALID_TELEMETRY_PARAMS: 'track_nodes' array elements must be node path strings",
					"INVALID_TELEMETRY_PARAMS"
				)
			var p: String = (arr[i] as String).strip_edges()
			if not p.is_empty():
				out[p] = []
		return {"ok": true, "nodes": out}
	if raw is Dictionary:
		var d: Dictionary = raw as Dictionary
		var keys: Array = d.keys()
		var k_limit: int = mini(keys.size(), MAX_TRACKED_NODES)
		for i: int in range(k_limit):
			var k: String = str(keys[i]).strip_edges()
			if k.is_empty():
				continue
			var v: Variant = d[keys[i]]
			if v == null:
				out[k] = []
			elif v is Array:
				var props: Array[String] = []
				var varr: Array = v as Array
				var p_limit: int = mini(varr.size(), MAX_TRACKED_PROPS_PER_NODE)
				for j: int in range(p_limit):
					if not (varr[j] is String):
						return _err_result(
							ERR_INVALID_TELEMETRY_PARAMS,
							"INVALID_TELEMETRY_PARAMS: 'track_nodes' property expressions must be strings",
							"INVALID_TELEMETRY_PARAMS"
						)
					var expr: String = (varr[j] as String).strip_edges()
					if not expr.is_empty():
						props.append(expr)
				out[k] = props
			else:
				return _err_result(
					ERR_INVALID_TELEMETRY_PARAMS,
					"INVALID_TELEMETRY_PARAMS: 'track_nodes' dictionary values must be arrays of property strings",
					"INVALID_TELEMETRY_PARAMS"
				)
		return {"ok": true, "nodes": out}
	return _err_result(
		ERR_INVALID_TELEMETRY_PARAMS,
		"INVALID_TELEMETRY_PARAMS: 'track_nodes' must be an array of paths or a map of path -> properties",
		"INVALID_TELEMETRY_PARAMS"
	)


static func compile_track_nodes(track_nodes: Dictionary) -> Array[Dictionary]:
	var plan: Array[Dictionary] = []
	if track_nodes.is_empty():
		return plan
	var keys: Array = track_nodes.keys()
	var node_limit: int = mini(keys.size(), MAX_TRACKED_NODES)
	for i: int in range(node_limit):
		var node_path: String = str(keys[i]).strip_edges()
		if node_path.is_empty():
			continue
		var raw_props: Variant = track_nodes[keys[i]]
		var prop_list: Array = raw_props as Array if (raw_props is Array) else []
		var compiled_props: Array[Dictionary] = []
		var p_limit: int = mini(prop_list.size(), MAX_TRACKED_PROPS_PER_NODE)
		for p_idx: int in range(p_limit):
			var expr: String = str(prop_list[p_idx]).strip_edges()
			if expr.is_empty():
				continue
			var is_simple: bool = not expr.contains(".") and not expr.contains("[")
			compiled_props.append({
				"expr": expr,
				"expr_sn": StringName(expr),
				"simple": is_simple,
				"verified_node_id": 0,
				"tokens": [] if is_simple else _parse_property_path(expr),
			})
		plan.append({
			"path": node_path,
			"denied": _is_internal_bridge_path(node_path),
			"cached_id": 0,
			"safe_id": 0,
			"props": compiled_props,
		})
	return plan


func _sample_compiled_track_nodes(tree: SceneTree, compiled_plan: Array) -> Dictionary:
	var tracked_out: Dictionary = {}
	var missing_nodes: Array[String] = []
	var missing_props_map: Dictionary = {}

	for entry_v: Variant in compiled_plan:
		var entry: Dictionary = entry_v as Dictionary
		var node_path: String = str(entry["path"])
		if bool(entry["denied"]):
			tracked_out[node_path] = {"__denied": true, "error": "PERMISSION_DENIED"}
			continue

		var node: Node = null
		var cached_id: int = int(entry["cached_id"])
		if cached_id != 0:
			var inst: Object = instance_from_id(cached_id)
			if inst != null and is_instance_valid(inst) and inst is Node and (inst as Node).is_inside_tree():
				node = inst as Node
		if node == null:
			node = _resolve_node(tree, node_path)
			if node != null and is_instance_valid(node):
				cached_id = node.get_instance_id()
				entry["cached_id"] = cached_id
			else:
				entry["cached_id"] = 0
				entry["safe_id"] = 0

		if node == null:
			tracked_out[node_path] = {"__missing": true}
			missing_nodes.append(node_path)
			continue
		if int(entry["safe_id"]) != cached_id:
			if _is_internal_bridge_node(node):
				entry["denied"] = true
				tracked_out[node_path] = {"__denied": true, "error": "PERMISSION_DENIED"}
				continue
			entry["safe_id"] = cached_id

		var compiled_props: Array = entry["props"] as Array
		var node_data: Dictionary = {}
		if compiled_props.is_empty():
			_extract_default_tracked_node(node, node_data)
		else:
			var node_missing: Array[String] = []
			for p_item: Variant in compiled_props:
				var p_spec: Dictionary = p_item as Dictionary
				var expr: String = str(p_spec["expr"])
				if bool(p_spec["simple"]):
					var expr_sn: StringName = p_spec["expr_sn"] as StringName
					if int(p_spec["verified_node_id"]) == cached_id:
						node_data[expr] = serialize_variant(node.get(expr_sn), 0, 1)
					elif _object_has_property(node, expr):
						p_spec["verified_node_id"] = cached_id
						node_data[expr] = serialize_variant(node.get(expr_sn), 0, 1)
					else:
						var getter_res: Dictionary = _try_readonly_getter(node, expr)
						if bool(getter_res.get("found", false)):
							node_data[expr] = serialize_variant(getter_res["value"], 0, 1)
						else:
							node_missing.append(expr)
				else:
					var tokens: Array = p_spec["tokens"] as Array
					var resolved: Dictionary = _resolve_compiled_tokens(node, tokens)
					if bool(resolved.get("found", false)):
						node_data[expr] = serialize_variant(resolved["value"], 0, 1)
					else:
						node_missing.append(expr)
			if not node_missing.is_empty():
				node_data["missing_properties"] = node_missing
				missing_props_map[node_path] = node_missing
		tracked_out[node_path] = node_data

	return {
		"tracked_nodes": tracked_out,
		"missing_nodes": missing_nodes,
		"missing_properties": missing_props_map,
	}


static func _extract_default_tracked_node(node: Node, node_data: Dictionary) -> void:
	if node is RigidBody3D:
		var rb3: RigidBody3D = node as RigidBody3D
		node_data["global_position"] = _ser_vec3(rb3.global_position)
		node_data["rotation_degrees"] = _ser_vec3(rb3.rotation_degrees)
		node_data["linear_velocity"] = _ser_vec3(rb3.linear_velocity)
		node_data["angular_velocity"] = _ser_vec3(rb3.angular_velocity)
		node_data["sleeping"] = rb3.sleeping
		node_data["freeze"] = rb3.freeze
	elif node is RigidBody2D:
		var rb2: RigidBody2D = node as RigidBody2D
		node_data["global_position"] = _ser_vec2(rb2.global_position)
		node_data["rotation_degrees"] = _safe_float(rb2.rotation_degrees)
		node_data["linear_velocity"] = _ser_vec2(rb2.linear_velocity)
		node_data["angular_velocity"] = _safe_float(rb2.angular_velocity)
		node_data["sleeping"] = rb2.sleeping
		node_data["freeze"] = rb2.freeze
	elif node is CharacterBody3D:
		var cb3: CharacterBody3D = node as CharacterBody3D
		node_data["global_position"] = _ser_vec3(cb3.global_position)
		node_data["rotation_degrees"] = _ser_vec3(cb3.rotation_degrees)
		node_data["velocity"] = _ser_vec3(cb3.velocity)
		node_data["real_velocity"] = _ser_vec3(cb3.get_real_velocity())
		node_data["on_floor"] = cb3.is_on_floor()
		node_data["on_wall"] = cb3.is_on_wall()
		node_data["on_ceiling"] = cb3.is_on_ceiling()
		node_data["floor_normal"] = _ser_vec3(cb3.get_floor_normal())
		node_data["slide_collision_count"] = cb3.get_slide_collision_count()
	elif node is CharacterBody2D:
		var cb2: CharacterBody2D = node as CharacterBody2D
		node_data["global_position"] = _ser_vec2(cb2.global_position)
		node_data["rotation_degrees"] = _safe_float(cb2.rotation_degrees)
		node_data["velocity"] = _ser_vec2(cb2.velocity)
		node_data["real_velocity"] = _ser_vec2(cb2.get_real_velocity())
		node_data["on_floor"] = cb2.is_on_floor()
		node_data["on_wall"] = cb2.is_on_wall()
		node_data["on_ceiling"] = cb2.is_on_ceiling()
		node_data["floor_normal"] = _ser_vec2(cb2.get_floor_normal())
		node_data["slide_collision_count"] = cb2.get_slide_collision_count()
	elif node is Area3D:
		var a3: Area3D = node as Area3D
		node_data["global_position"] = _ser_vec3(a3.global_position)
		node_data["rotation_degrees"] = _ser_vec3(a3.rotation_degrees)
		node_data["monitoring"] = a3.monitoring
		node_data["monitorable"] = a3.monitorable
		node_data["overlapping_bodies_count"] = a3.get_overlapping_bodies().size()
		node_data["overlapping_areas_count"] = a3.get_overlapping_areas().size()
	elif node is Area2D:
		var a2: Area2D = node as Area2D
		node_data["global_position"] = _ser_vec2(a2.global_position)
		node_data["rotation_degrees"] = _safe_float(a2.rotation_degrees)
		node_data["monitoring"] = a2.monitoring
		node_data["monitorable"] = a2.monitorable
		node_data["overlapping_bodies_count"] = a2.get_overlapping_bodies().size()
		node_data["overlapping_areas_count"] = a2.get_overlapping_areas().size()
	elif node is AnimationPlayer:
		var ap: AnimationPlayer = node as AnimationPlayer
		var cur_anim: String = ap.current_animation
		node_data["current_animation"] = cur_anim
		node_data["assigned_animation"] = ap.assigned_animation
		node_data["is_playing"] = ap.is_playing()
		node_data["speed_scale"] = _safe_float(ap.speed_scale)
		if not cur_anim.is_empty():
			node_data["current_animation_position"] = _safe_float(ap.current_animation_position)
			node_data["current_animation_length"] = _safe_float(ap.current_animation_length)
		else:
			node_data["current_animation_position"] = 0.0
			node_data["current_animation_length"] = 0.0
	elif node is AnimationTree:
		var at: AnimationTree = node as AnimationTree
		node_data["active"] = at.active
		var pb: Variant = at.get("parameters/playback")
		if pb is AnimationNodeStateMachinePlayback:
			var sm: AnimationNodeStateMachinePlayback = pb as AnimationNodeStateMachinePlayback
			node_data["playback_current_node"] = String(sm.get_current_node())
			node_data["playback_is_playing"] = sm.is_playing()
	elif node is Node3D:
		var n3: Node3D = node as Node3D
		node_data["global_position"] = _ser_vec3(n3.global_position)
		node_data["rotation_degrees"] = _ser_vec3(n3.rotation_degrees)
		if _object_has_property(n3, "velocity"):
			node_data["velocity"] = serialize_variant(n3.get("velocity"), 0)
	elif node is Node2D:
		var n2: Node2D = node as Node2D
		node_data["global_position"] = _ser_vec2(n2.global_position)
		node_data["rotation_degrees"] = _safe_float(n2.rotation_degrees)
		if _object_has_property(n2, "velocity"):
			node_data["velocity"] = serialize_variant(n2.get("velocity"), 0)
	elif node is Control:
		var ctrl: Control = node as Control
		node_data["global_position"] = _ser_vec2(ctrl.global_position)
		node_data["size"] = _ser_vec2(ctrl.size)
		node_data["visible"] = ctrl.visible
	else:
		node_data["type"] = node.get_class()


func parse_physics_query_params(params: Dictionary) -> Dictionary:
	var raw_space: Variant = params.get("space", "")
	if not (raw_space is String):
		return _err_result(ERR_INVALID_TELEMETRY_PARAMS, "INVALID_TELEMETRY_PARAMS: 'space' must be '3d' or '2d'", "INVALID_TELEMETRY_PARAMS")
	var space: String = (raw_space as String).strip_edges().to_lower()
	if space != "3d" and space != "2d":
		return _err_result(ERR_INVALID_TELEMETRY_PARAMS, "INVALID_TELEMETRY_PARAMS: 'space' must be '3d' or '2d'", "INVALID_TELEMETRY_PARAMS")

	var raw_qtype: Variant = params.get("query_type", "")
	if not (raw_qtype is String):
		return _err_result(ERR_INVALID_TELEMETRY_PARAMS, "INVALID_TELEMETRY_PARAMS: 'query_type' is required", "INVALID_TELEMETRY_PARAMS")
	var query_type: String = (raw_qtype as String).strip_edges().to_lower()
	var valid_qtype: bool = (space == "3d" and (query_type == "raycast" or query_type == "sphere")) or (space == "2d" and (query_type == "raycast" or query_type == "circle"))
	if not valid_qtype:
		return _err_result(
			ERR_INVALID_TELEMETRY_PARAMS,
			"INVALID_TELEMETRY_PARAMS: Invalid query_type '%s' for space '%s'" % [query_type, space],
			"INVALID_TELEMETRY_PARAMS"
		)

	var parsed_origin: Dictionary = _parse_vector_for_space(params.get("origin", null), space)
	if not bool(parsed_origin.get("ok", false)):
		return _err_result(ERR_INVALID_TELEMETRY_PARAMS, "INVALID_TELEMETRY_PARAMS: Invalid 'origin' for %s query" % space, "INVALID_TELEMETRY_PARAMS")

	var target_val: Variant = null
	var radius_val: float = 0.0
	if query_type == "raycast":
		var parsed_target: Dictionary = _parse_vector_for_space(params.get("target", null), space)
		if not bool(parsed_target.get("ok", false)):
			return _err_result(ERR_INVALID_TELEMETRY_PARAMS, "INVALID_TELEMETRY_PARAMS: Invalid 'target' for %s raycast" % space, "INVALID_TELEMETRY_PARAMS")
		target_val = parsed_target["value"]
	else:
		var raw_radius: Variant = params.get("radius", null)
		if not _is_finite_number(raw_radius) or float(raw_radius) <= 0.0:
			return _err_result(ERR_INVALID_TELEMETRY_PARAMS, "INVALID_TELEMETRY_PARAMS: 'radius' must be a finite number > 0", "INVALID_TELEMETRY_PARAMS")
		radius_val = float(raw_radius)

	var raw_mask: Variant = params.get("collision_mask", DEFAULT_COLLISION_MASK)
	if not _is_exact_int(raw_mask) or int(raw_mask) < 0:
		return _err_result(ERR_INVALID_TELEMETRY_PARAMS, "INVALID_TELEMETRY_PARAMS: 'collision_mask' must be a non-negative integer", "INVALID_TELEMETRY_PARAMS")
	var collision_mask: int = int(raw_mask)

	var exclude_paths: Array[String] = []
	var raw_exclude: Variant = params.get("exclude_paths", [])
	if raw_exclude is Array:
		for item: Variant in (raw_exclude as Array):
			if item is String:
				var path_str: String = (item as String).strip_edges()
				if not path_str.is_empty():
					exclude_paths.append(path_str)
	elif raw_exclude != null:
		return _err_result(ERR_INVALID_TELEMETRY_PARAMS, "INVALID_TELEMETRY_PARAMS: 'exclude_paths' must be an array of strings", "INVALID_TELEMETRY_PARAMS")

	var collide_with_areas: bool = _to_bool(params.get("collide_with_areas", false), false)
	var collide_with_bodies: bool = _to_bool(params.get("collide_with_bodies", true), true)
	var max_results: int = clampi(_to_int(params.get("max_results", DEFAULT_MAX_QUERY_RESULTS), DEFAULT_MAX_QUERY_RESULTS), 1, MAX_QUERY_RESULTS)

	return _ok_result({
		"space": space,
		"query_type": query_type,
		"origin": parsed_origin["value"],
		"target": target_val,
		"radius": radius_val,
		"collision_mask": collision_mask,
		"exclude_paths": exclude_paths,
		"collide_with_areas": collide_with_areas,
		"collide_with_bodies": collide_with_bodies,
		"max_results": max_results,
	})


func execute_physics_query_now(req: Dictionary) -> Dictionary:
	var out: Dictionary = {"ok": false, "payload": {}}
	var req_copy: Dictionary = req.duplicate(false)
	req_copy["callback"] = func(ok: bool, payload: Dictionary) -> void:
		out["ok"] = ok
		out["payload"] = payload
	_execute_physics_query(req_copy)
	return out


func request_physics_query(params: Dictionary, callback: Callable) -> void:
	var tree: SceneTree = _get_tree()
	if tree == null:
		if callback.is_valid():
			callback.call(false, _make_error(ERR_PHYSICS_UNAVAILABLE, "PHYSICS_UNAVAILABLE: SceneTree is unavailable", "PHYSICS_UNAVAILABLE"))
		return

	var parsed: Dictionary = parse_physics_query_params(params)
	if not bool(parsed.get("ok", false)):
		if callback.is_valid():
			callback.call(false, parsed["error"] as Dictionary)
		return
	var req: Dictionary = parsed["result"] as Dictionary
	req["callback"] = callback
	_pending_physics_queries.append(req)


func call_method(params: Dictionary) -> Dictionary:
	var allowed_raw: Variant = ProjectSettings.get_setting("godot_livemcp/security/allow_call_method", false)
	var allowed: bool = (allowed_raw is bool) and (allowed_raw as bool)
	if not allowed:
		return _err_result(
			ERR_PERMISSION_DENIED,
			"PERMISSION_DENIED: debug.call_method requires godot_livemcp/security/allow_call_method = true",
			"PERMISSION_DENIED"
		)

	var tree: SceneTree = _get_tree()
	if tree == null:
		return _err_result(ERR_INVALID_TELEMETRY_PARAMS, "INVALID_TELEMETRY_PARAMS: SceneTree is unavailable", "INVALID_TELEMETRY_PARAMS")

	var raw_path: Variant = params.get("node_path", "")
	if not (raw_path is String) or (raw_path as String).strip_edges().is_empty():
		return _err_result(ERR_INVALID_TELEMETRY_PARAMS, "INVALID_TELEMETRY_PARAMS: 'node_path' must be a non-empty string", "INVALID_TELEMETRY_PARAMS")
	var node_path: String = (raw_path as String).strip_edges()
	if _is_internal_bridge_path(node_path):
		return _err_result(
			ERR_PERMISSION_DENIED,
			"PERMISSION_DENIED: Calling methods on internal GodotLiveMCP runtime nodes is forbidden",
			"PERMISSION_DENIED"
		)

	var raw_method: Variant = params.get("method", "")
	if not (raw_method is String) or (raw_method as String).strip_edges().is_empty():
		return _err_result(ERR_INVALID_TELEMETRY_PARAMS, "INVALID_TELEMETRY_PARAMS: 'method' must be a non-empty string", "INVALID_TELEMETRY_PARAMS")
	var method_name: String = (raw_method as String).strip_edges()
	if CALL_METHOD_DENYLIST.has(method_name):
		return _err_result(
			ERR_PERMISSION_DENIED,
			"PERMISSION_DENIED: Method '%s' is blocked by security denylist" % method_name,
			"PERMISSION_DENIED"
		)

	var raw_args: Variant = params.get("args", [])
	if raw_args == null:
		raw_args = []
	if not (raw_args is Array):
		return _err_result(ERR_INVALID_TELEMETRY_PARAMS, "INVALID_TELEMETRY_PARAMS: 'args' must be an array", "INVALID_TELEMETRY_PARAMS")
	var arg_array: Array = raw_args as Array

	var node: Node = _resolve_node(tree, node_path)
	if node == null:
		return _err_result(ERR_NODE_NOT_FOUND, "NODE_NOT_FOUND: Node '%s' does not exist" % node_path, "NODE_NOT_FOUND")
	if _is_internal_bridge_node(node):
		return _err_result(
			ERR_PERMISSION_DENIED,
			"PERMISSION_DENIED: Calling methods on internal GodotLiveMCP runtime nodes is forbidden",
			"PERMISSION_DENIED"
		)

	if not node.has_method(method_name):
		return _err_result(
			ERR_METHOD_NOT_FOUND_ON_NODE,
			"METHOD_NOT_FOUND: Node '%s' has no method '%s'" % [node_path, method_name],
			"METHOD_NOT_FOUND"
		)

	var coerced: Dictionary = _coerce_method_args(node, method_name, arg_array)
	if not bool(coerced.get("ok", false)):
		return coerced

	var call_args: Array = coerced["args"] as Array
	var ret_val: Variant = node.callv(method_name, call_args)
	return _ok_result({"result": serialize_variant(ret_val, 0)})


func _flush_deferred_snapshots() -> void:
	_deferred_flush_scheduled = false
	if _shutting_down or _owner == null or not is_instance_valid(_owner):
		_deferred_snapshots.clear()
		return
	var tree: SceneTree = _get_tree()
	if tree == null:
		_deferred_snapshots.clear()
		return
	var batch: Array[Dictionary] = _deferred_snapshots.duplicate()
	_deferred_snapshots.clear()
	for snap_req: Dictionary in batch:
		var cb: Callable = snap_req.get("callback", Callable()) as Callable
		if not cb.is_valid():
			continue
		var payload: Dictionary = _collect_snapshot(
			tree,
			bool(snap_req.get("include_performance", true)),
			bool(snap_req.get("include_custom", true)),
			snap_req.get("compiled_track", []) as Array[Dictionary]
		)
		cb.call(true, payload)


func _collect_snapshot(
	tree: SceneTree,
	include_performance: bool,
	include_custom: bool,
	compiled_track: Array = []
) -> Dictionary:
	var perf_out: Dictionary = {}
	if include_performance:
		perf_out["FPS"] = _safe_float(Performance.get_monitor(Performance.TIME_FPS))
		perf_out["TIME_PROCESS"] = _safe_float(Performance.get_monitor(Performance.TIME_PROCESS))
		perf_out["TIME_PHYSICS_PROCESS"] = _safe_float(Performance.get_monitor(Performance.TIME_PHYSICS_PROCESS))
		perf_out["MEMORY_STATIC"] = _safe_float(Performance.get_monitor(Performance.MEMORY_STATIC))
		perf_out["RENDER_TOTAL_DRAW_CALLS_IN_FRAME"] = _safe_float(Performance.get_monitor(Performance.RENDER_TOTAL_DRAW_CALLS_IN_FRAME))
		perf_out["PHYSICS_3D_ACTIVE_OBJECTS"] = _safe_float(Performance.get_monitor(Performance.PHYSICS_3D_ACTIVE_OBJECTS))
		perf_out["PHYSICS_2D_ACTIVE_OBJECTS"] = _safe_float(Performance.get_monitor(Performance.PHYSICS_2D_ACTIVE_OBJECTS))

	var custom_monitors: Dictionary = {}
	var custom_providers: Dictionary = {}
	if include_custom:
		for monitor_sn: StringName in Performance.get_custom_monitor_names():
			custom_monitors[String(monitor_sn)] = serialize_variant(Performance.get_custom_monitor(monitor_sn), 0)

		var stale_keys: Array[String] = []
		var provider_keys: Array = _providers.keys()
		for raw_key: Variant in provider_keys:
			var key: String = str(raw_key)
			var provider_cb: Callable = _providers[raw_key] as Callable
			if not provider_cb.is_valid():
				stale_keys.append(key)
				continue
			custom_providers[key] = serialize_variant(provider_cb.call(), 0)
		for stale_key: String in stale_keys:
			_providers.erase(stale_key)

		for node: Node in tree.get_nodes_in_group(AGENT_TELEMETRY_GROUP):
			if not is_instance_valid(node) or not node.has_method("get_agent_telemetry"):
				continue
			var node_key: String = String(node.get_path()) if node.is_inside_tree() else String(node.name)
			var raw_data: Variant = node.call("get_agent_telemetry")
			custom_providers[node_key] = serialize_variant(raw_data, 0)

	var engine_tick: int = Engine.get_physics_frames()
	var sim_paused: bool = tree != null and tree.paused
	var interp_enabled: bool = false
	if tree != null and "physics_interpolation" in tree:
		interp_enabled = bool(tree.get("physics_interpolation"))
	var snap: Dictionary = {
		"sim_tick": _get_sim_tick(),
		"engine_physics_tick": engine_tick,
		"physics_tick": engine_tick,
		"render_frame": Engine.get_frames_drawn(),
		"sim_paused": sim_paused,
		"paused": sim_paused,
		"physics_interpolation_enabled": interp_enabled,
		"physics_interpolation_fraction": Engine.get_physics_interpolation_fraction(),
		"timestamp_ms": SessionDiscovery.now_ms(),
		"performance": perf_out,
		"custom_monitors": custom_monitors,
		"custom_providers": custom_providers,
	}
	if not compiled_track.is_empty():
		var sampled: Dictionary = _sample_compiled_track_nodes(tree, compiled_track)
		snap["tracked_nodes"] = sampled["tracked_nodes"]
		var miss_nodes: Array = sampled["missing_nodes"] as Array
		if not miss_nodes.is_empty():
			snap["missing_nodes"] = miss_nodes
		var miss_props: Dictionary = sampled["missing_properties"] as Dictionary
		if not miss_props.is_empty():
			snap["missing_properties"] = miss_props
	return snap


func _execute_physics_query(req: Dictionary) -> void:
	var cb: Callable = req.get("callback", Callable()) as Callable
	var tree: SceneTree = _get_tree()
	if tree == null or tree.root == null:
		if cb.is_valid():
			cb.call(false, _make_error(ERR_PHYSICS_UNAVAILABLE, "PHYSICS_UNAVAILABLE: SceneTree root is unavailable", "PHYSICS_UNAVAILABLE"))
		return

	var space: String = str(req["space"])
	var query_type: String = str(req["query_type"])
	var collision_mask: int = int(req["collision_mask"])
	var exclude_paths: Array[String] = req["exclude_paths"] as Array[String]
	var collide_with_areas: bool = bool(req["collide_with_areas"])
	var collide_with_bodies: bool = bool(req["collide_with_bodies"])
	var max_results: int = int(req["max_results"])

	if space == "3d":
		var world_3d: World3D = tree.root.find_world_3d()
		if world_3d == null or world_3d.direct_space_state == null:
			if cb.is_valid():
				cb.call(false, _make_error(ERR_PHYSICS_UNAVAILABLE, "PHYSICS_UNAVAILABLE: 3D physics space is unavailable", "PHYSICS_UNAVAILABLE"))
			return
		var space_3d: PhysicsDirectSpaceState3D = world_3d.direct_space_state
		var exclude_rids_3d: Array[RID] = _resolve_exclude_rids_3d(tree, exclude_paths)
		if query_type == "raycast":
			var ray_3d: PhysicsRayQueryParameters3D = PhysicsRayQueryParameters3D.create(
				req["origin"] as Vector3,
				req["target"] as Vector3,
				collision_mask,
				exclude_rids_3d
			)
			ray_3d.collide_with_areas = collide_with_areas
			ray_3d.collide_with_bodies = collide_with_bodies
			var hit_3d: Dictionary = space_3d.intersect_ray(ray_3d)
			var results_3d: Array[Dictionary] = []
			if not hit_3d.is_empty():
				results_3d.append(_format_ray_hit_3d(hit_3d))
			if cb.is_valid():
				cb.call(true, {"hit": not results_3d.is_empty(), "results": results_3d})
			return

		var sphere: SphereShape3D = SphereShape3D.new()
		sphere.radius = float(req["radius"])
		var shape_q3d: PhysicsShapeQueryParameters3D = PhysicsShapeQueryParameters3D.new()
		shape_q3d.shape = sphere
		shape_q3d.transform = Transform3D(Basis.IDENTITY, req["origin"] as Vector3)
		shape_q3d.collision_mask = collision_mask
		shape_q3d.exclude = exclude_rids_3d
		shape_q3d.collide_with_areas = collide_with_areas
		shape_q3d.collide_with_bodies = collide_with_bodies
		var raw_hits_3d: Array[Dictionary] = space_3d.intersect_shape(shape_q3d, max_results)
		var sphere_results: Array[Dictionary] = []
		for item: Dictionary in raw_hits_3d:
			sphere_results.append(_format_shape_hit(item))
		if cb.is_valid():
			cb.call(true, {"hit": not sphere_results.is_empty(), "results": sphere_results})
		return

	var world_2d: World2D = tree.root.find_world_2d()
	if world_2d == null or world_2d.direct_space_state == null:
		if cb.is_valid():
			cb.call(false, _make_error(ERR_PHYSICS_UNAVAILABLE, "PHYSICS_UNAVAILABLE: 2D physics space is unavailable", "PHYSICS_UNAVAILABLE"))
		return
	var space_2d: PhysicsDirectSpaceState2D = world_2d.direct_space_state
	var exclude_rids_2d: Array[RID] = _resolve_exclude_rids_2d(tree, exclude_paths)
	if query_type == "raycast":
		var ray_2d: PhysicsRayQueryParameters2D = PhysicsRayQueryParameters2D.create(
			req["origin"] as Vector2,
			req["target"] as Vector2,
			collision_mask,
			exclude_rids_2d
		)
		ray_2d.collide_with_areas = collide_with_areas
		ray_2d.collide_with_bodies = collide_with_bodies
		var hit_2d: Dictionary = space_2d.intersect_ray(ray_2d)
		var results_2d: Array[Dictionary] = []
		if not hit_2d.is_empty():
			results_2d.append(_format_ray_hit_2d(hit_2d))
		if cb.is_valid():
			cb.call(true, {"hit": not results_2d.is_empty(), "results": results_2d})
		return

	var circle: CircleShape2D = CircleShape2D.new()
	circle.radius = float(req["radius"])
	var shape_q2d: PhysicsShapeQueryParameters2D = PhysicsShapeQueryParameters2D.new()
	shape_q2d.shape = circle
	shape_q2d.transform = Transform2D(0.0, req["origin"] as Vector2)
	shape_q2d.collision_mask = collision_mask
	shape_q2d.exclude = exclude_rids_2d
	shape_q2d.collide_with_areas = collide_with_areas
	shape_q2d.collide_with_bodies = collide_with_bodies
	var raw_hits_2d: Array[Dictionary] = space_2d.intersect_shape(shape_q2d, max_results)
	var circle_results: Array[Dictionary] = []
	for item: Dictionary in raw_hits_2d:
		circle_results.append(_format_shape_hit(item))
	if cb.is_valid():
		cb.call(true, {"hit": not circle_results.is_empty(), "results": circle_results})


func _format_ray_hit_3d(hit: Dictionary) -> Dictionary:
	var out: Dictionary = _format_collider_base(hit)
	out["position"] = serialize_variant(hit.get("position", Vector3.ZERO), 0)
	out["normal"] = serialize_variant(hit.get("normal", Vector3.ZERO), 0)
	out["face_index"] = int(hit.get("face_index", -1))
	return out


func _format_ray_hit_2d(hit: Dictionary) -> Dictionary:
	var out: Dictionary = _format_collider_base(hit)
	out["position"] = serialize_variant(hit.get("position", Vector2.ZERO), 0)
	out["normal"] = serialize_variant(hit.get("normal", Vector2.ZERO), 0)
	return out


func _format_shape_hit(hit: Dictionary) -> Dictionary:
	return _format_collider_base(hit)


func _format_collider_base(hit: Dictionary) -> Dictionary:
	var raw_collider: Variant = hit.get("collider", null)
	var collider_path: String = ""
	var collider_name: String = ""
	var collider_class: String = ""
	var collision_layer: Variant = null

	if raw_collider is Object and is_instance_valid(raw_collider):
		var obj: Object = raw_collider as Object
		collider_class = obj.get_class()
		if obj is Node:
			var n: Node = obj as Node
			collider_name = String(n.name)
			if n.is_inside_tree():
				collider_path = String(n.get_path())
		if obj is CollisionObject3D:
			collision_layer = (obj as CollisionObject3D).collision_layer
		elif obj is CollisionObject2D:
			collision_layer = (obj as CollisionObject2D).collision_layer

	return {
		"collider_path": collider_path,
		"collider_name": collider_name,
		"collider_class": collider_class,
		"collider_id": int(hit.get("collider_id", 0)),
		"collision_layer": collision_layer,
		"shape": int(hit.get("shape", 0)),
		"rid": serialize_variant(hit.get("rid", RID()), 0),
	}


func _resolve_exclude_rids_3d(tree: SceneTree, paths: Array[String]) -> Array[RID]:
	var rids: Array[RID] = []
	for path: String in paths:
		var node: Node = _resolve_node(tree, path)
		if node is CollisionObject3D:
			rids.append((node as CollisionObject3D).get_rid())
	return rids


func _resolve_exclude_rids_2d(tree: SceneTree, paths: Array[String]) -> Array[RID]:
	var rids: Array[RID] = []
	for path: String in paths:
		var node: Node = _resolve_node(tree, path)
		if node is CollisionObject2D:
			rids.append((node as CollisionObject2D).get_rid())
	return rids


func _traverse_scene_tree(
	node: Node,
	depth: int,
	max_depth: int,
	max_nodes: int,
	class_filter: String,
	group_filter: String,
	state: Dictionary
) -> Variant:
	var has_filter: bool = bool(state["has_filter"])
	var self_matches: bool = true
	if has_filter:
		self_matches = _node_matches_filters(node, class_filter, group_filter)
		if self_matches:
			if int(state["count"]) >= max_nodes:
				state["truncated"] = true
				return null
			state["count"] = int(state["count"]) + 1
	else:
		if int(state["count"]) >= max_nodes:
			state["truncated"] = true
			return null
		state["count"] = int(state["count"]) + 1

	var child_entries: Array[Dictionary] = []
	if depth < max_depth:
		var child_count: int = node.get_child_count()
		for i: int in range(child_count):
			if int(state["count"]) >= max_nodes:
				state["truncated"] = true
				break
			var child: Node = node.get_child(i)
			if child == null or not is_instance_valid(child):
				continue
			if not bool(state.get("include_internal", false)) and _is_internal_bridge_node(child):
				continue
			var child_entry: Variant = _traverse_scene_tree(child, depth + 1, max_depth, max_nodes, class_filter, group_filter, state)
			if child_entry is Dictionary:
				child_entries.append(child_entry as Dictionary)

	if has_filter and not self_matches and child_entries.is_empty():
		return null

	var groups: Array[String] = _get_public_groups(node)
	var vis: Variant = _get_node_visibility(node)
	var entry: Dictionary = {
		"name": String(node.name),
		"path": String(node.get_path()) if node.is_inside_tree() else "",
		"type": node.get_class(),
		"child_count": node.get_child_count(),
	}
	if bool(state.get("compact", false)):
		if not groups.is_empty():
			entry["groups"] = groups
		if vis != null:
			entry["visible"] = vis
		if not child_entries.is_empty():
			entry["children"] = child_entries
	else:
		entry["groups"] = groups
		entry["visible"] = vis
		entry["children"] = child_entries
	return entry


func _populate_default_properties(node: Node, out: Dictionary, object_depth: int = 0, scope: String = "script") -> void:
	var priority_names: Array[String] = []
	if node is Node3D:
		priority_names.append_array(["position", "rotation_degrees", "scale", "global_position", "global_transform", "visible"])
	elif node is Node2D:
		priority_names.append_array(["position", "rotation_degrees", "scale", "global_position", "global_transform", "visible"])
	elif node is Control:
		priority_names.append_array(["position", "size", "global_position", "visible"])
	if node is CharacterBody3D or node is CharacterBody2D:
		priority_names.append("velocity")
	elif node is RigidBody3D or node is RigidBody2D:
		priority_names.append_array(["linear_velocity", "angular_velocity", "sleeping"])

	for prop_name: String in priority_names:
		if out.size() >= MAX_COLLECTION_ITEMS:
			break
		if prop_name in node:
			out[prop_name] = serialize_variant(node.get(prop_name), 0, object_depth, {})

	if scope == "transform":
		return

	var include_editor: bool = (scope == "all")
	var prop_infos: Array[Dictionary] = node.get_property_list()
	var omitted: int = 0
	for info: Dictionary in prop_infos:
		var name_val: String = str(info.get("name", ""))
		if name_val.is_empty() or out.has(name_val):
			continue
		var usage: int = int(info.get("usage", 0))
		if (usage & PROPERTY_USAGE_INTERNAL) != 0:
			continue
		if (usage & PROPERTY_USAGE_CATEGORY) != 0 or (usage & PROPERTY_USAGE_GROUP) != 0 or (usage & PROPERTY_USAGE_SUBGROUP) != 0:
			continue
		var is_script_var: bool = (usage & PROPERTY_USAGE_SCRIPT_VARIABLE) != 0
		var is_interesting: bool = is_script_var or (include_editor and (usage & PROPERTY_USAGE_EDITOR) != 0)
		if not is_interesting:
			continue
		if out.size() >= MAX_COLLECTION_ITEMS:
			omitted += 1
			continue
		out[name_val] = serialize_variant(node.get(name_val), 0, object_depth, {})
	if omitted > 0:
		out["__truncated"] = true
		out["__omitted"] = omitted


func _coerce_method_args(node: Node, method_name: String, raw_args: Array) -> Dictionary:
	var matched_info: Dictionary = _find_method_info(node, method_name, raw_args.size())
	if not matched_info.is_empty():
		var flags: int = int(matched_info.get("flags", 0))
		var is_vararg: bool = (flags & METHOD_FLAG_VARARG) != 0
		var sig_args: Array = matched_info.get("args", []) as Array
		var default_args: Array = matched_info.get("default_args", []) as Array
		var min_args: int = maxi(0, sig_args.size() - default_args.size())
		if not is_vararg and (raw_args.size() < min_args or raw_args.size() > sig_args.size()):
			return _err_result(
				ERR_INVALID_TELEMETRY_PARAMS,
				"INVALID_TELEMETRY_PARAMS: Method '%s' expects %d..%d args, got %d" % [method_name, min_args, sig_args.size(), raw_args.size()],
				"INVALID_TELEMETRY_PARAMS"
			)
		var out_args: Array = []
		for i: int in range(raw_args.size()):
			var expected_type: int = TYPE_NIL
			if i < sig_args.size():
				var arg_info: Dictionary = sig_args[i] as Dictionary
				expected_type = int(arg_info.get("type", TYPE_NIL))
			var conv: Dictionary = _deserialize_arg(raw_args[i], expected_type)
			if not bool(conv.get("ok", false)):
				return _err_result(
					ERR_INVALID_TELEMETRY_PARAMS,
					"INVALID_TELEMETRY_PARAMS: Argument %d for '%s' could not be converted: %s" % [i, method_name, str(conv.get("reason", "invalid value"))],
					"INVALID_TELEMETRY_PARAMS"
				)
			out_args.append(conv["value"])
		return {"ok": true, "args": out_args}

	var fallback_args: Array = []
	for i: int in range(raw_args.size()):
		var conv_fb: Dictionary = _deserialize_arg(raw_args[i], TYPE_NIL)
		if not bool(conv_fb.get("ok", false)):
			return _err_result(
				ERR_INVALID_TELEMETRY_PARAMS,
				"INVALID_TELEMETRY_PARAMS: Argument %d for '%s' could not be converted" % [i, method_name],
				"INVALID_TELEMETRY_PARAMS"
			)
		fallback_args.append(conv_fb["value"])
	return {"ok": true, "args": fallback_args}


static func _find_method_info(node: Node, method_name: String, arg_count: int) -> Dictionary:
	var first_match: Dictionary = {}
	for info: Dictionary in node.get_method_list():
		if str(info.get("name", "")) != method_name:
			continue
		if first_match.is_empty():
			first_match = info
		var flags: int = int(info.get("flags", 0))
		if (flags & METHOD_FLAG_VARARG) != 0:
			return info
		var sig_args: Array = info.get("args", []) as Array
		var default_args: Array = info.get("default_args", []) as Array
		var min_args: int = maxi(0, sig_args.size() - default_args.size())
		if arg_count >= min_args and arg_count <= sig_args.size():
			return info
	return first_match


static func serialize_variant(
	value: Variant,
	depth: int = 0,
	object_depth: int = 0,
	visited: Dictionary = {}
) -> Variant:
	var vtype: int = typeof(value)
	match vtype:
		TYPE_NIL:
			return null
		TYPE_BOOL:
			return value as bool
		TYPE_INT:
			return value as int
		TYPE_FLOAT:
			return _safe_float(value as float)
		TYPE_STRING:
			return value as String
		TYPE_STRING_NAME:
			return String(value as StringName)
		TYPE_NODE_PATH:
			return String(value as NodePath)
		TYPE_VECTOR2:
			return _ser_vec2(value as Vector2)
		TYPE_VECTOR2I:
			var v2i: Vector2i = value as Vector2i
			return {"x": v2i.x, "y": v2i.y}
		TYPE_VECTOR3:
			return _ser_vec3(value as Vector3)
		TYPE_VECTOR3I:
			var v3i: Vector3i = value as Vector3i
			return {"x": v3i.x, "y": v3i.y, "z": v3i.z}
		TYPE_VECTOR4:
			return _ser_vec4(value as Vector4)
		TYPE_VECTOR4I:
			var v4i: Vector4i = value as Vector4i
			return {"x": v4i.x, "y": v4i.y, "z": v4i.z, "w": v4i.w}
		TYPE_RECT2:
			var r2: Rect2 = value as Rect2
			return {"position": _ser_vec2(r2.position), "size": _ser_vec2(r2.size)}
		TYPE_RECT2I:
			var r2i: Rect2i = value as Rect2i
			return {"position": {"x": r2i.position.x, "y": r2i.position.y}, "size": {"x": r2i.size.x, "y": r2i.size.y}}
		TYPE_TRANSFORM2D:
			var t2: Transform2D = value as Transform2D
			return {"x": _ser_vec2(t2.x), "y": _ser_vec2(t2.y), "origin": _ser_vec2(t2.origin)}
		TYPE_BASIS:
			var b: Basis = value as Basis
			return {"x": _ser_vec3(b.x), "y": _ser_vec3(b.y), "z": _ser_vec3(b.z)}
		TYPE_TRANSFORM3D:
			var t3: Transform3D = value as Transform3D
			return {
				"basis": {"x": _ser_vec3(t3.basis.x), "y": _ser_vec3(t3.basis.y), "z": _ser_vec3(t3.basis.z)},
				"origin": _ser_vec3(t3.origin),
			}
		TYPE_QUATERNION:
			var q: Quaternion = value as Quaternion
			return {"x": _safe_float(q.x), "y": _safe_float(q.y), "z": _safe_float(q.z), "w": _safe_float(q.w)}
		TYPE_AABB:
			var box: AABB = value as AABB
			return {"position": _ser_vec3(box.position), "size": _ser_vec3(box.size)}
		TYPE_PLANE:
			var pl: Plane = value as Plane
			return {"normal": _ser_vec3(pl.normal), "d": _safe_float(pl.d)}
		TYPE_PROJECTION:
			var pr: Projection = value as Projection
			return {"x": _ser_vec4(pr.x), "y": _ser_vec4(pr.y), "z": _ser_vec4(pr.z), "w": _ser_vec4(pr.w)}
		TYPE_COLOR:
			var c: Color = value as Color
			return {
				"r": _safe_float(c.r),
				"g": _safe_float(c.g),
				"b": _safe_float(c.b),
				"a": _safe_float(c.a),
				"html": "#" + c.to_html(true),
			}
		TYPE_RID:
			return {"__type": "RID", "id": (value as RID).get_id()}
		TYPE_CALLABLE:
			var cb: Callable = value as Callable
			return {"__type": "Callable", "method": String(cb.get_method()), "valid": cb.is_valid()}
		TYPE_SIGNAL:
			var sig: Signal = value as Signal
			return {"__type": "Signal", "name": String(sig.get_name())}
		TYPE_ARRAY:
			return _ser_array(value as Array, depth, object_depth, visited)
		TYPE_DICTIONARY:
			return _ser_dictionary(value as Dictionary, depth, object_depth, visited)
		TYPE_PACKED_BYTE_ARRAY:
			return _ser_packed_array(value as PackedByteArray, "PackedByteArray", depth)
		TYPE_PACKED_INT32_ARRAY:
			return _ser_packed_array(value as PackedInt32Array, "PackedInt32Array", depth)
		TYPE_PACKED_INT64_ARRAY:
			return _ser_packed_array(value as PackedInt64Array, "PackedInt64Array", depth)
		TYPE_PACKED_FLOAT32_ARRAY:
			return _ser_packed_array(value as PackedFloat32Array, "PackedFloat32Array", depth)
		TYPE_PACKED_FLOAT64_ARRAY:
			return _ser_packed_array(value as PackedFloat64Array, "PackedFloat64Array", depth)
		TYPE_PACKED_STRING_ARRAY:
			return _ser_packed_array(value as PackedStringArray, "PackedStringArray", depth)
		TYPE_PACKED_VECTOR2_ARRAY:
			return _ser_packed_array(value as PackedVector2Array, "PackedVector2Array", depth)
		TYPE_PACKED_VECTOR3_ARRAY:
			return _ser_packed_array(value as PackedVector3Array, "PackedVector3Array", depth)
		TYPE_PACKED_COLOR_ARRAY:
			return _ser_packed_array(value as PackedColorArray, "PackedColorArray", depth)
		TYPE_PACKED_VECTOR4_ARRAY:
			return _ser_packed_array(value as PackedVector4Array, "PackedVector4Array", depth)
		TYPE_OBJECT:
			if value == null or not is_instance_valid(value):
				return null
			if value is Node:
				var n: Node = value as Node
				return {
					"__type": "Node",
					"class": n.get_class(),
					"name": String(n.name),
					"path": String(n.get_path()) if n.is_inside_tree() else "",
				}
			var obj: Object = value as Object
			var obj_id: int = obj.get_instance_id()
			var summary: Dictionary = {}
			if value is Resource:
				var res: Resource = value as Resource
				summary = {
					"__type": "Resource",
					"class": res.get_class(),
					"resource_path": res.resource_path,
				}
			else:
				summary = {
					"__type": "Object",
					"class": obj.get_class(),
					"instance_id": obj_id,
				}
			if visited.has(obj_id):
				summary["__circular_ref"] = true
				summary["instance_id"] = obj_id
				return summary
			if object_depth > 0 and depth < MAX_SERIALIZE_DEPTH:
				var next_visited: Dictionary = visited.duplicate()
				next_visited[obj_id] = true
				summary["properties"] = _serialize_object_properties(obj, depth + 1, object_depth - 1, next_visited)
			return summary
		_:
			return str(value)


static func _ser_vec2(v: Vector2) -> Dictionary:
	return {"x": _safe_float(v.x), "y": _safe_float(v.y)}


static func _ser_vec3(v: Vector3) -> Dictionary:
	return {"x": _safe_float(v.x), "y": _safe_float(v.y), "z": _safe_float(v.z)}


static func _ser_vec4(v: Vector4) -> Dictionary:
	return {"x": _safe_float(v.x), "y": _safe_float(v.y), "z": _safe_float(v.z), "w": _safe_float(v.w)}


static func _ser_array(
	arr: Array,
	depth: int,
	object_depth: int = 0,
	visited: Dictionary = {}
) -> Variant:
	if depth >= MAX_SERIALIZE_DEPTH:
		return {"__truncated": true, "reason": "max_depth", "type": "Array", "size": arr.size()}
	var items: Array = []
	var limit: int = mini(arr.size(), MAX_COLLECTION_ITEMS)
	for i: int in range(limit):
		items.append(serialize_variant(arr[i], depth + 1, object_depth, visited))
	if arr.size() > MAX_COLLECTION_ITEMS:
		return {"items": items, "__truncated": true, "reason": "max_items", "total": arr.size()}
	return items


static func _ser_packed_array(arr: Variant, type_label: String, depth: int) -> Variant:
	var total: int = arr.size()
	if depth >= MAX_SERIALIZE_DEPTH:
		return {"__truncated": true, "reason": "max_depth", "type": type_label, "size": total}
	var items: Array = []
	var limit: int = mini(total, MAX_COLLECTION_ITEMS)
	for i: int in range(limit):
		items.append(serialize_variant(arr[i], depth + 1))
	if total > MAX_COLLECTION_ITEMS:
		return {"items": items, "__truncated": true, "reason": "max_items", "total": total}
	return items


static func _ser_dictionary(
	dict: Dictionary,
	depth: int,
	object_depth: int = 0,
	visited: Dictionary = {}
) -> Dictionary:
	if depth >= MAX_SERIALIZE_DEPTH:
		return {"__truncated": true, "reason": "max_depth", "type": "Dictionary", "size": dict.size()}
	var out: Dictionary = {}
	var keys: Array = dict.keys()
	var limit: int = mini(keys.size(), MAX_COLLECTION_ITEMS)
	for i: int in range(limit):
		var key: Variant = keys[i]
		out[str(key)] = serialize_variant(dict[key], depth + 1, object_depth, visited)
	if keys.size() > MAX_COLLECTION_ITEMS:
		out["__truncated"] = true
		out["__omitted"] = keys.size() - MAX_COLLECTION_ITEMS
	return out


static func _serialize_object_properties(
	obj: Object,
	depth: int,
	object_depth: int,
	visited: Dictionary
) -> Dictionary:
	var out: Dictionary = {}
	var prop_infos: Array[Dictionary] = obj.get_property_list()
	var script_names: Array[String] = []
	var editor_names: Array[String] = []
	for info: Dictionary in prop_infos:
		var pname: String = str(info.get("name", ""))
		if pname.is_empty() or pname == "script" or pname == "resource_local_to_scene":
			continue
		var usage: int = int(info.get("usage", 0))
		if (usage & PROPERTY_USAGE_INTERNAL) != 0:
			continue
		if (usage & PROPERTY_USAGE_CATEGORY) != 0 or (usage & PROPERTY_USAGE_GROUP) != 0 or (usage & PROPERTY_USAGE_SUBGROUP) != 0:
			continue
		if (usage & PROPERTY_USAGE_SCRIPT_VARIABLE) != 0:
			script_names.append(pname)
		elif (usage & PROPERTY_USAGE_EDITOR) != 0:
			editor_names.append(pname)

	var ordered: Array[String] = []
	ordered.append_array(script_names)
	ordered.append_array(editor_names)

	var omitted: int = 0
	for pname: String in ordered:
		if out.has(pname):
			continue
		if out.size() >= MAX_NESTED_OBJECT_PROPS:
			omitted += 1
			continue
		out[pname] = serialize_variant(obj.get(pname), depth, object_depth, visited)
	if omitted > 0:
		out["__truncated"] = true
		out["__omitted"] = omitted
	return out


static func _object_has_property(obj: Object, prop_name: String) -> bool:
	if obj == null or not is_instance_valid(obj):
		return false
	var script_val: Variant = obj.get_script()
	var cache_key: String = obj.get_class()
	if script_val is Script:
		cache_key = "%s#%d" % [cache_key, (script_val as Script).get_instance_id()]
	var prop_set: Dictionary = {}
	if _prop_list_cache.has(cache_key):
		prop_set = _prop_list_cache[cache_key] as Dictionary
	else:
		if _prop_list_cache.size() >= MAX_PROP_CACHE_ENTRIES:
			_prop_list_cache.clear()
		for info: Dictionary in obj.get_property_list():
			var pname: String = str(info.get("name", ""))
			if pname.is_empty():
				continue
			var usage: int = int(info.get("usage", 0))
			if (usage & PROPERTY_USAGE_CATEGORY) != 0 or (usage & PROPERTY_USAGE_GROUP) != 0 or (usage & PROPERTY_USAGE_SUBGROUP) != 0:
				continue
			prop_set[pname] = true
		_prop_list_cache[cache_key] = prop_set
	if prop_set.has(prop_name):
		return true
	return prop_name in obj and not obj.has_method(prop_name)


static func _try_readonly_getter(obj: Object, method_name: String) -> Dictionary:
	if obj == null or not is_instance_valid(obj):
		return {"found": false, "value": null}
	if not SAFE_READONLY_GETTERS.has(method_name) or not obj.has_method(method_name):
		return {"found": false, "value": null}
	var ret: Variant = obj.call(method_name)
	if method_name == "get_overlapping_bodies" or method_name == "get_overlapping_areas":
		if ret is Array:
			var paths: Array[String] = []
			for item: Variant in (ret as Array):
				if item is Node and is_instance_valid(item):
					var n: Node = item as Node
					paths.append(String(n.get_path()) if n.is_inside_tree() else String(n.name))
			return {"found": true, "value": paths}
	return {"found": true, "value": ret}


static func _parse_property_path(expr: String) -> Array[Dictionary]:
	var tokens: Array[Dictionary] = []
	var n: int = expr.length()
	var i: int = 0
	while i < n:
		var ch: String = expr[i]
		if ch == ".":
			i += 1
			continue
		if ch == "[":
			var close_idx: int = expr.find("]", i + 1)
			if close_idx == -1:
				return []
			var raw_idx: String = expr.substr(i + 1, close_idx - i - 1).strip_edges()
			if raw_idx.is_empty():
				return []
			if (raw_idx.begins_with("\"") and raw_idx.ends_with("\"")) or (raw_idx.begins_with("'") and raw_idx.ends_with("'")):
				raw_idx = raw_idx.substr(1, raw_idx.length() - 2)
			tokens.append({"kind": "index", "raw": raw_idx})
			i = close_idx + 1
			continue
		var start: int = i
		while i < n and expr[i] != "." and expr[i] != "[":
			i += 1
		var field: String = expr.substr(start, i - start).strip_edges()
		if not field.is_empty():
			tokens.append({"kind": "field", "name": field})
	return tokens


static func _resolve_property_path(root: Variant, expr: String) -> Dictionary:
	var tokens: Array[Dictionary] = _parse_property_path(expr)
	return _resolve_compiled_tokens(root, tokens)


static func _resolve_compiled_tokens(root: Variant, tokens: Array) -> Dictionary:
	if tokens.is_empty():
		return {"found": false, "value": null}
	var cur: Variant = root
	for tok_v: Variant in tokens:
		var tok: Dictionary = tok_v as Dictionary
		var kind: String = str(tok["kind"])
		if kind == "index":
			var raw_idx: String = str(tok["raw"])
			var step_idx: Dictionary = _step_index_access(cur, raw_idx)
			if not bool(step_idx.get("found", false)):
				return {"found": false, "value": null}
			cur = step_idx["value"]
		else:
			var fname: String = str(tok["name"])
			var step_fld: Dictionary = _step_field_access(cur, fname)
			if not bool(step_fld.get("found", false)):
				return {"found": false, "value": null}
			cur = step_fld["value"]
	return {"found": true, "value": cur}


static func _step_index_access(cur: Variant, raw_idx: String) -> Dictionary:
	var vt: int = typeof(cur)
	if vt == TYPE_DICTIONARY:
		var d: Dictionary = cur as Dictionary
		if d.has(raw_idx):
			return {"found": true, "value": d[raw_idx]}
		if raw_idx.is_valid_int():
			var ikey: int = raw_idx.to_int()
			if d.has(ikey):
				return {"found": true, "value": d[ikey]}
		return {"found": false, "value": null}
	if not raw_idx.is_valid_int():
		return {"found": false, "value": null}
	var idx: int = raw_idx.to_int()
	if vt == TYPE_ARRAY:
		var arr: Array = cur as Array
		if idx < 0:
			idx = arr.size() + idx
		if idx >= 0 and idx < arr.size():
			return {"found": true, "value": arr[idx]}
		return {"found": false, "value": null}
	if vt in [
		TYPE_PACKED_BYTE_ARRAY,
		TYPE_PACKED_INT32_ARRAY,
		TYPE_PACKED_INT64_ARRAY,
		TYPE_PACKED_FLOAT32_ARRAY,
		TYPE_PACKED_FLOAT64_ARRAY,
		TYPE_PACKED_STRING_ARRAY,
		TYPE_PACKED_VECTOR2_ARRAY,
		TYPE_PACKED_VECTOR3_ARRAY,
		TYPE_PACKED_COLOR_ARRAY,
		TYPE_PACKED_VECTOR4_ARRAY,
	]:
		var sz: int = cur.size()
		if idx < 0:
			idx = sz + idx
		if idx >= 0 and idx < sz:
			return {"found": true, "value": cur[idx]}
		return {"found": false, "value": null}
	return {"found": false, "value": null}


static func _step_field_access(cur: Variant, fname: String) -> Dictionary:
	var vt: int = typeof(cur)
	if vt == TYPE_OBJECT:
		if cur == null or not is_instance_valid(cur):
			return {"found": false, "value": null}
		var obj: Object = cur as Object
		if _object_has_property(obj, fname):
			return {"found": true, "value": obj.get(fname)}
		return _try_readonly_getter(obj, fname)
	if vt == TYPE_DICTIONARY:
		var d: Dictionary = cur as Dictionary
		if d.has(fname):
			return {"found": true, "value": d[fname]}
		return {"found": false, "value": null}
	match vt:
		TYPE_VECTOR2:
			var v2: Vector2 = cur as Vector2
			if fname == "x": return {"found": true, "value": v2.x}
			if fname == "y": return {"found": true, "value": v2.y}
		TYPE_VECTOR2I:
			var v2i: Vector2i = cur as Vector2i
			if fname == "x": return {"found": true, "value": v2i.x}
			if fname == "y": return {"found": true, "value": v2i.y}
		TYPE_VECTOR3:
			var v3: Vector3 = cur as Vector3
			if fname == "x": return {"found": true, "value": v3.x}
			if fname == "y": return {"found": true, "value": v3.y}
			if fname == "z": return {"found": true, "value": v3.z}
		TYPE_VECTOR3I:
			var v3i: Vector3i = cur as Vector3i
			if fname == "x": return {"found": true, "value": v3i.x}
			if fname == "y": return {"found": true, "value": v3i.y}
			if fname == "z": return {"found": true, "value": v3i.z}
		TYPE_VECTOR4:
			var v4: Vector4 = cur as Vector4
			if fname == "x": return {"found": true, "value": v4.x}
			if fname == "y": return {"found": true, "value": v4.y}
			if fname == "z": return {"found": true, "value": v4.z}
			if fname == "w": return {"found": true, "value": v4.w}
		TYPE_QUATERNION:
			var q: Quaternion = cur as Quaternion
			if fname == "x": return {"found": true, "value": q.x}
			if fname == "y": return {"found": true, "value": q.y}
			if fname == "z": return {"found": true, "value": q.z}
			if fname == "w": return {"found": true, "value": q.w}
		TYPE_COLOR:
			var c: Color = cur as Color
			if fname == "r": return {"found": true, "value": c.r}
			if fname == "g": return {"found": true, "value": c.g}
			if fname == "b": return {"found": true, "value": c.b}
			if fname == "a": return {"found": true, "value": c.a}
		TYPE_RECT2:
			var r2: Rect2 = cur as Rect2
			if fname == "position": return {"found": true, "value": r2.position}
			if fname == "size": return {"found": true, "value": r2.size}
		TYPE_AABB:
			var aabb: AABB = cur as AABB
			if fname == "position": return {"found": true, "value": aabb.position}
			if fname == "size": return {"found": true, "value": aabb.size}
		TYPE_TRANSFORM3D:
			var t3: Transform3D = cur as Transform3D
			if fname == "origin": return {"found": true, "value": t3.origin}
			if fname == "basis": return {"found": true, "value": t3.basis}
		TYPE_BASIS:
			var b: Basis = cur as Basis
			if fname == "x": return {"found": true, "value": b.x}
			if fname == "y": return {"found": true, "value": b.y}
			if fname == "z": return {"found": true, "value": b.z}
		TYPE_TRANSFORM2D:
			var t2: Transform2D = cur as Transform2D
			if fname == "origin": return {"found": true, "value": t2.origin}
			if fname == "x": return {"found": true, "value": t2.x}
			if fname == "y": return {"found": true, "value": t2.y}
	return {"found": false, "value": null}


static func _deserialize_arg(raw_value: Variant, expected_type: int) -> Dictionary:
	if raw_value is Dictionary and (raw_value as Dictionary).has("__type"):
		return _deserialize_typed_dict(raw_value as Dictionary)

	match expected_type:
		TYPE_VECTOR2:
			return _parse_vector2(raw_value)
		TYPE_VECTOR2I:
			return _parse_vector2i(raw_value)
		TYPE_VECTOR3:
			return _parse_vector3(raw_value)
		TYPE_VECTOR3I:
			return _parse_vector3i(raw_value)
		TYPE_VECTOR4:
			return _parse_vector4(raw_value)
		TYPE_VECTOR4I:
			return _parse_vector4i(raw_value)
		TYPE_QUATERNION:
			return _parse_quaternion(raw_value)
		TYPE_COLOR:
			return _parse_color(raw_value)
		TYPE_RECT2:
			return _parse_rect2(raw_value)
		TYPE_RECT2I:
			return _parse_rect2i(raw_value)
		TYPE_AABB:
			return _parse_aabb(raw_value)
		TYPE_BASIS:
			return _parse_basis(raw_value)
		TYPE_TRANSFORM2D:
			return _parse_transform2d(raw_value)
		TYPE_TRANSFORM3D:
			return _parse_transform3d(raw_value)
		TYPE_NODE_PATH:
			if raw_value is String:
				return {"ok": true, "value": NodePath(raw_value as String)}
			return {"ok": false, "reason": "expected NodePath string"}
		TYPE_STRING_NAME:
			if raw_value is String:
				return {"ok": true, "value": StringName(raw_value as String)}
			return {"ok": false, "reason": "expected StringName string"}
		TYPE_INT:
			if _is_exact_int(raw_value):
				return {"ok": true, "value": int(raw_value)}
			return {"ok": false, "reason": "expected integer"}
		TYPE_FLOAT:
			if _is_finite_number(raw_value):
				return {"ok": true, "value": float(raw_value)}
			return {"ok": false, "reason": "expected finite number"}
		TYPE_BOOL:
			if raw_value is bool:
				return {"ok": true, "value": raw_value as bool}
			return {"ok": false, "reason": "expected boolean"}
		TYPE_STRING:
			if raw_value is String:
				return {"ok": true, "value": raw_value as String}
			return {"ok": false, "reason": "expected string"}
		_:
			return {"ok": true, "value": raw_value}


static func _deserialize_typed_dict(d: Dictionary) -> Dictionary:
	var type_name: String = str(d.get("__type", ""))
	match type_name:
		"Vector2":
			return _parse_vector2(d)
		"Vector2i":
			return _parse_vector2i(d)
		"Vector3":
			return _parse_vector3(d)
		"Vector3i":
			return _parse_vector3i(d)
		"Vector4":
			return _parse_vector4(d)
		"Vector4i":
			return _parse_vector4i(d)
		"Quaternion":
			return _parse_quaternion(d)
		"Color":
			return _parse_color(d)
		"Rect2":
			return _parse_rect2(d)
		"Rect2i":
			return _parse_rect2i(d)
		"AABB":
			return _parse_aabb(d)
		"Basis":
			return _parse_basis(d)
		"Transform2D":
			return _parse_transform2d(d)
		"Transform3D":
			return _parse_transform3d(d)
		"NodePath":
			return {"ok": true, "value": NodePath(str(d.get("value", "")))}
		"StringName":
			return {"ok": true, "value": StringName(str(d.get("value", "")))}
		_:
			return {"ok": true, "value": d}


static func _parse_vector_for_space(raw: Variant, space: String) -> Dictionary:
	if space == "3d":
		return _parse_vector3(raw)
	return _parse_vector2(raw)


static func _parse_vector2(raw: Variant) -> Dictionary:
	if raw is Array:
		var arr: Array = raw as Array
		if arr.size() == 2 and _is_finite_number(arr[0]) and _is_finite_number(arr[1]):
			return {"ok": true, "value": Vector2(float(arr[0]), float(arr[1]))}
		return {"ok": false, "reason": "expected [x, y]"}
	if raw is Dictionary:
		var d: Dictionary = raw as Dictionary
		if d.has("x") and d.has("y") and _is_finite_number(d["x"]) and _is_finite_number(d["y"]):
			return {"ok": true, "value": Vector2(float(d["x"]), float(d["y"]))}
		return {"ok": false, "reason": "expected {x, y}"}
	return {"ok": false, "reason": "expected Vector2"}


static func _parse_vector2i(raw: Variant) -> Dictionary:
	var base: Dictionary = _parse_vector2(raw)
	if not bool(base.get("ok", false)):
		return base
	var v: Vector2 = base["value"] as Vector2
	return {"ok": true, "value": Vector2i(int(round(v.x)), int(round(v.y)))}


static func _parse_vector3(raw: Variant) -> Dictionary:
	if raw is Array:
		var arr: Array = raw as Array
		if arr.size() == 3 and _is_finite_number(arr[0]) and _is_finite_number(arr[1]) and _is_finite_number(arr[2]):
			return {"ok": true, "value": Vector3(float(arr[0]), float(arr[1]), float(arr[2]))}
		return {"ok": false, "reason": "expected [x, y, z]"}
	if raw is Dictionary:
		var d: Dictionary = raw as Dictionary
		if d.has("x") and d.has("y") and d.has("z") and _is_finite_number(d["x"]) and _is_finite_number(d["y"]) and _is_finite_number(d["z"]):
			return {"ok": true, "value": Vector3(float(d["x"]), float(d["y"]), float(d["z"]))}
		return {"ok": false, "reason": "expected {x, y, z}"}
	return {"ok": false, "reason": "expected Vector3"}


static func _parse_vector3i(raw: Variant) -> Dictionary:
	var base: Dictionary = _parse_vector3(raw)
	if not bool(base.get("ok", false)):
		return base
	var v: Vector3 = base["value"] as Vector3
	return {"ok": true, "value": Vector3i(int(round(v.x)), int(round(v.y)), int(round(v.z)))}


static func _parse_vector4(raw: Variant) -> Dictionary:
	if raw is Array:
		var arr: Array = raw as Array
		if arr.size() == 4 and _is_finite_number(arr[0]) and _is_finite_number(arr[1]) and _is_finite_number(arr[2]) and _is_finite_number(arr[3]):
			return {"ok": true, "value": Vector4(float(arr[0]), float(arr[1]), float(arr[2]), float(arr[3]))}
		return {"ok": false, "reason": "expected [x, y, z, w]"}
	if raw is Dictionary:
		var d: Dictionary = raw as Dictionary
		if d.has("x") and d.has("y") and d.has("z") and d.has("w") and _is_finite_number(d["x"]) and _is_finite_number(d["y"]) and _is_finite_number(d["z"]) and _is_finite_number(d["w"]):
			return {"ok": true, "value": Vector4(float(d["x"]), float(d["y"]), float(d["z"]), float(d["w"]))}
		return {"ok": false, "reason": "expected {x, y, z, w}"}
	return {"ok": false, "reason": "expected Vector4"}


static func _parse_vector4i(raw: Variant) -> Dictionary:
	var base: Dictionary = _parse_vector4(raw)
	if not bool(base.get("ok", false)):
		return base
	var v: Vector4 = base["value"] as Vector4
	return {"ok": true, "value": Vector4i(int(round(v.x)), int(round(v.y)), int(round(v.z)), int(round(v.w)))}


static func _parse_quaternion(raw: Variant) -> Dictionary:
	var base: Dictionary = _parse_vector4(raw)
	if not bool(base.get("ok", false)):
		return {"ok": false, "reason": "expected Quaternion"}
	var v: Vector4 = base["value"] as Vector4
	return {"ok": true, "value": Quaternion(v.x, v.y, v.z, v.w)}


static func _parse_color(raw: Variant) -> Dictionary:
	if raw is String:
		return {"ok": true, "value": Color.from_string(raw as String, Color.WHITE)}
	if raw is Array:
		var arr: Array = raw as Array
		if arr.size() == 3 and _is_finite_number(arr[0]) and _is_finite_number(arr[1]) and _is_finite_number(arr[2]):
			return {"ok": true, "value": Color(float(arr[0]), float(arr[1]), float(arr[2]), 1.0)}
		if arr.size() == 4 and _is_finite_number(arr[0]) and _is_finite_number(arr[1]) and _is_finite_number(arr[2]) and _is_finite_number(arr[3]):
			return {"ok": true, "value": Color(float(arr[0]), float(arr[1]), float(arr[2]), float(arr[3]))}
		return {"ok": false, "reason": "expected Color [r, g, b, (a)]"}
	if raw is Dictionary:
		var d: Dictionary = raw as Dictionary
		if d.has("html") and d["html"] is String:
			return {"ok": true, "value": Color.from_string(d["html"] as String, Color.WHITE)}
		if d.has("r") and d.has("g") and d.has("b") and _is_finite_number(d["r"]) and _is_finite_number(d["g"]) and _is_finite_number(d["b"]):
			var a: float = float(d["a"]) if d.has("a") and _is_finite_number(d["a"]) else 1.0
			return {"ok": true, "value": Color(float(d["r"]), float(d["g"]), float(d["b"]), a)}
	return {"ok": false, "reason": "expected Color"}


static func _parse_rect2(raw: Variant) -> Dictionary:
	if raw is Array:
		var arr: Array = raw as Array
		if arr.size() == 4 and _is_finite_number(arr[0]) and _is_finite_number(arr[1]) and _is_finite_number(arr[2]) and _is_finite_number(arr[3]):
			return {"ok": true, "value": Rect2(float(arr[0]), float(arr[1]), float(arr[2]), float(arr[3]))}
	if raw is Dictionary:
		var d: Dictionary = raw as Dictionary
		var p_pos: Dictionary = _parse_vector2(d.get("position", null))
		var p_size: Dictionary = _parse_vector2(d.get("size", null))
		if bool(p_pos.get("ok", false)) and bool(p_size.get("ok", false)):
			return {"ok": true, "value": Rect2(p_pos["value"] as Vector2, p_size["value"] as Vector2)}
	return {"ok": false, "reason": "expected Rect2"}


static func _parse_rect2i(raw: Variant) -> Dictionary:
	var base: Dictionary = _parse_rect2(raw)
	if not bool(base.get("ok", false)):
		return {"ok": false, "reason": "expected Rect2i"}
	var r: Rect2 = base["value"] as Rect2
	return {"ok": true, "value": Rect2i(int(round(r.position.x)), int(round(r.position.y)), int(round(r.size.x)), int(round(r.size.y)))}


static func _parse_aabb(raw: Variant) -> Dictionary:
	if raw is Dictionary:
		var d: Dictionary = raw as Dictionary
		var p_pos: Dictionary = _parse_vector3(d.get("position", null))
		var p_size: Dictionary = _parse_vector3(d.get("size", null))
		if bool(p_pos.get("ok", false)) and bool(p_size.get("ok", false)):
			return {"ok": true, "value": AABB(p_pos["value"] as Vector3, p_size["value"] as Vector3)}
	return {"ok": false, "reason": "expected AABB"}


static func _parse_basis(raw: Variant) -> Dictionary:
	if raw is Dictionary:
		var d: Dictionary = raw as Dictionary
		var px: Dictionary = _parse_vector3(d.get("x", null))
		var py: Dictionary = _parse_vector3(d.get("y", null))
		var pz: Dictionary = _parse_vector3(d.get("z", null))
		if bool(px.get("ok", false)) and bool(py.get("ok", false)) and bool(pz.get("ok", false)):
			return {"ok": true, "value": Basis(px["value"] as Vector3, py["value"] as Vector3, pz["value"] as Vector3)}
	return {"ok": false, "reason": "expected Basis"}


static func _parse_transform2d(raw: Variant) -> Dictionary:
	if raw is Dictionary:
		var d: Dictionary = raw as Dictionary
		var px: Dictionary = _parse_vector2(d.get("x", null))
		var py: Dictionary = _parse_vector2(d.get("y", null))
		var po: Dictionary = _parse_vector2(d.get("origin", null))
		if bool(px.get("ok", false)) and bool(py.get("ok", false)) and bool(po.get("ok", false)):
			return {"ok": true, "value": Transform2D(px["value"] as Vector2, py["value"] as Vector2, po["value"] as Vector2)}
	return {"ok": false, "reason": "expected Transform2D"}


static func _parse_transform3d(raw: Variant) -> Dictionary:
	if raw is Dictionary:
		var d: Dictionary = raw as Dictionary
		var pb: Dictionary = _parse_basis(d.get("basis", null))
		var po: Dictionary = _parse_vector3(d.get("origin", null))
		if bool(pb.get("ok", false)) and bool(po.get("ok", false)):
			return {"ok": true, "value": Transform3D(pb["value"] as Basis, po["value"] as Vector3)}
	return {"ok": false, "reason": "expected Transform3D"}


func _resolve_node(tree: SceneTree, path: String) -> Node:
	if path == "/root":
		return tree.root
	if path.begins_with("/"):
		return tree.root.get_node_or_null(NodePath(path))
	if tree.current_scene != null:
		var rel: Node = tree.current_scene.get_node_or_null(NodePath(path))
		if rel != null:
			return rel
	return tree.root.get_node_or_null(NodePath(path))


func _get_tree() -> SceneTree:
	if _owner == null or not is_instance_valid(_owner):
		return null
	return _owner.get_tree()


static func _node_matches_filters(node: Node, class_filter: String, group_filter: String) -> bool:
	if not class_filter.is_empty():
		var class_match: bool = node.is_class(class_filter)
		if not class_match:
			var script_val: Variant = node.get_script()
			if script_val is Script:
				var gname: String = String((script_val as Script).get_global_name())
				class_match = (gname == class_filter)
		if not class_match:
			return false
	if not group_filter.is_empty() and not node.is_in_group(StringName(group_filter)):
		return false
	return true


static func _get_public_groups(node: Node) -> Array[String]:
	var groups: Array[String] = []
	for g: StringName in node.get_groups():
		var gs: String = String(g)
		if not gs.begins_with("_"):
			groups.append(gs)
	groups.sort()
	return groups


static func _get_node_visibility(node: Node) -> Variant:
	if node is Node3D:
		return (node as Node3D).visible
	if node is CanvasItem:
		return (node as CanvasItem).visible
	if node is CanvasLayer:
		return (node as CanvasLayer).visible
	if node is Window:
		return (node as Window).visible
	return null


static func _safe_float(value: float) -> Variant:
	if is_finite(value):
		return value
	return null


static func _is_finite_number(value: Variant) -> bool:
	if value is bool:
		return false
	if value is int or value is float:
		return is_finite(float(value))
	return false


static func _is_exact_int(value: Variant) -> bool:
	if value is bool:
		return false
	if value is int:
		return true
	if value is float:
		var f: float = value as float
		return is_finite(f) and floor(f) == f
	return false


static func _to_int(value: Variant, fallback: int) -> int:
	if _is_exact_int(value):
		return int(value)
	return fallback


static func _to_bool(value: Variant, fallback: bool) -> bool:
	if value is bool:
		return value as bool
	return fallback


static func _ok_result(payload: Dictionary) -> Dictionary:
	return {"ok": true, "result": payload}


static func _err_result(code: int, message: String, rpc_code: String) -> Dictionary:
	return {"ok": false, "error": _make_error(code, message, rpc_code)}


static func _make_error(code: int, message: String, rpc_code: String) -> Dictionary:
	return {
		"code": code,
		"message": message,
		"data": {"code": rpc_code},
	}


static func _is_internal_bridge_path(raw_path: String) -> bool:
	var trimmed: String = raw_path.strip_edges().replace("\\", "/")
	while trimmed.ends_with("/") and trimmed.length() > 1:
		trimmed = trimmed.substr(0, trimmed.length() - 1)
	if trimmed == INTERNAL_BRIDGE_ROOT or trimmed.begins_with(INTERNAL_BRIDGE_ROOT + "/"):
		return true
	if trimmed == "GodotLiveMCP" or trimmed.begins_with("GodotLiveMCP/"):
		return true
	return false


func _is_internal_bridge_node(node: Node) -> bool:
	if node == null or not is_instance_valid(node):
		return false
	if _owner != null and is_instance_valid(_owner):
		if node == _owner or _owner.is_ancestor_of(node):
			return true
		var owner_parent: Node = _owner.get_parent()
		if owner_parent != null and is_instance_valid(owner_parent) and String(owner_parent.name) == "GodotLiveMCP":
			if node == owner_parent or owner_parent.is_ancestor_of(node):
				return true
	if node.is_inside_tree():
		return _is_internal_bridge_path(String(node.get_path()))
	return false
