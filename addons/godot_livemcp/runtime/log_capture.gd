extends RefCounted

const MAX_ENTRIES: int = 500
const DEFAULT_LIMIT: int = 100
const MAX_LIMIT: int = 500
const MAX_BACKTRACE_FRAMES: int = 4
const MAX_BACKTRACE_CHARS: int = 4096
const ERR_INVALID_PARAMS: int = -32602

var _logger: Object = null
var _engine_logger_active: bool = false
var _started: bool = false


static func is_supported() -> bool:
	return ClassDB.class_exists("Logger") and OS.has_method("add_logger")


func start() -> bool:
	if _started:
		return _engine_logger_active
	_started = true

	if not is_supported():
		_engine_logger_active = false
		return false

	var has_script_backtrace: bool = ClassDB.class_exists("ScriptBacktrace")
	var script: GDScript = GDScript.new()
	script.source_code = _build_dynamic_logger_source(has_script_backtrace)
	var err: Error = script.reload()
	if err != OK:
		_engine_logger_active = false
		return false

	var instance: Variant = script.new()
	if instance == null or not (instance is Object):
		_engine_logger_active = false
		return false

	var logger_obj: Object = instance as Object
	OS.call("add_logger", logger_obj)
	_logger = logger_obj
	_engine_logger_active = true
	return true


func is_engine_logger_active() -> bool:
	return _engine_logger_active


func get_last_id() -> int:
	if not _engine_logger_active or _logger == null:
		return 0
	return int(_logger.call("get_last_id"))


func get_logs(params: Dictionary) -> Dictionary:
	var since_id: int = 0
	var raw_since_id: Variant = params.get("since_id", 0)
	if raw_since_id is int or raw_since_id is float:
		since_id = maxi(0, int(raw_since_id))
	elif raw_since_id != null:
		return _err_result("INVALID_PARAMS: 'since_id' must be an integer")

	var level: String = "all"
	var raw_level: Variant = params.get("level", "all")
	if raw_level is String:
		var normalized: String = (raw_level as String).strip_edges().to_lower()
		if not normalized.is_empty():
			level = normalized
	elif raw_level != null:
		return _err_result("INVALID_PARAMS: 'level' must be a string")

	if level != "all" and level != "info" and level != "warning" and level != "error":
		return _err_result("INVALID_PARAMS: 'level' must be one of 'all', 'info', 'warning', 'error'")

	var limit: int = DEFAULT_LIMIT
	var raw_limit: Variant = params.get("limit", DEFAULT_LIMIT)
	if raw_limit is int or raw_limit is float:
		limit = clampi(int(raw_limit), 1, MAX_LIMIT)
	elif raw_limit != null:
		return _err_result("INVALID_PARAMS: 'limit' must be an integer")

	var contains_text: String = ""
	var raw_contains: Variant = params.get("contains", "")
	if raw_contains is String:
		contains_text = (raw_contains as String).strip_edges()
	elif raw_contains != null:
		return _err_result("INVALID_PARAMS: 'contains' must be a string")

	if not _engine_logger_active or _logger == null:
		return {
			"ok": true,
			"result": {
				"engine_logger": false,
				"last_id": 0,
				"entries": [],
				"counts": {"info": 0, "warning": 0, "error": 0},
			},
		}

	var snapshot: Dictionary = _logger.call("get_entries", since_id, level, limit, contains_text) as Dictionary
	return {
		"ok": true,
		"result": {
			"engine_logger": true,
			"last_id": int(snapshot.get("last_id", since_id)),
			"entries": snapshot.get("entries", []),
			"counts": snapshot.get("counts", {"info": 0, "warning": 0, "error": 0}),
		},
	}


func drain_pending_notifications(max_count: int = 16) -> Array[Dictionary]:
	if not _engine_logger_active or _logger == null or max_count <= 0:
		return []
	var drained: Variant = _logger.call("drain_pending", max_count)
	if drained is Array:
		var typed: Array[Dictionary] = []
		for item: Variant in (drained as Array):
			if item is Dictionary:
				typed.append(item as Dictionary)
		return typed
	return []


func shutdown() -> void:
	if _logger != null:
		_logger.call("mark_shutting_down")
		if OS.has_method("remove_logger"):
			OS.call("remove_logger", _logger)
		_logger.call("clear_buffers")
		_logger = null
	_engine_logger_active = false
	_started = false


static func _err_result(message: String) -> Dictionary:
	return {
		"ok": false,
		"error": {
			"code": ERR_INVALID_PARAMS,
			"message": message,
			"data": {"code": "INVALID_PARAMS"},
		},
	}


static func _build_dynamic_logger_source(has_script_backtrace: bool) -> String:
	var backtrace_param: String = "Array[ScriptBacktrace]" if has_script_backtrace else "Array"
	var bt_loop: String = ""
	if has_script_backtrace:
		bt_loop = "\n".join(PackedStringArray([
			"\tvar out_function: String = function",
			"\tvar out_file: String = file",
			"\tvar out_line: int = line",
			"\tvar bt_lines: PackedStringArray = PackedStringArray()",
			"\tvar bt_count: int = mini(script_backtraces.size(), MAX_BACKTRACE_FRAMES)",
			"\tvar promote_caller: bool = file.ends_with(\"variant_utility.cpp\") and (function == \"push_warning\" or function == \"push_error\")",
			"\tvar promoted: bool = false",
			"\tfor i: int in range(bt_count):",
			"\t\tvar bt: ScriptBacktrace = script_backtraces[i]",
			"\t\tif bt != null and not bt.is_empty():",
			"\t\t\tif promote_caller and not promoted and bt.get_frame_count() > 0:",
			"\t\t\t\tvar caller_file: String = bt.get_frame_file(0)",
			"\t\t\t\tif not caller_file.is_empty():",
			"\t\t\t\t\tout_file = caller_file",
			"\t\t\t\t\tout_function = bt.get_frame_function(0)",
			"\t\t\t\t\tout_line = bt.get_frame_line(0)",
			"\t\t\t\t\tpromoted = true",
			"\t\t\tvar formatted: String = bt.format(0, 2).strip_edges()",
			"\t\t\tif not formatted.is_empty():",
			"\t\t\t\tbt_lines.append(formatted)",
			"\tvar backtrace_text: String = \"\\n\".join(bt_lines).left(MAX_BACKTRACE_CHARS)",
		]))
	else:
		bt_loop = "\n".join(PackedStringArray([
			"\tvar out_function: String = function",
			"\tvar out_file: String = file",
			"\tvar out_line: int = line",
			"\tvar backtrace_text: String = \"\"",
		]))

	return "\n".join(PackedStringArray([
		"extends Logger",
		"",
		"const MAX_ENTRIES: int = %d" % MAX_ENTRIES,
		"const MAX_BACKTRACE_FRAMES: int = %d" % MAX_BACKTRACE_FRAMES,
		"const MAX_BACKTRACE_CHARS: int = %d" % MAX_BACKTRACE_CHARS,
		"",
		"var _mutex: Mutex = Mutex.new()",
		"var _entries: Array[Dictionary] = []",
		"var _entries_head: int = 0",
		"var _entries_count: int = 0",
		"var _pending: Array[Dictionary] = []",
		"var _pending_head: int = 0",
		"var _pending_count: int = 0",
		"var _next_id: int = 1",
		"var _last_id: int = 0",
		"var _shutting_down: bool = false",
		"",
		"func _init() -> void:",
		"\t_entries.resize(MAX_ENTRIES)",
		"\t_pending.resize(MAX_ENTRIES)",
		"",
		"func _push_entry_locked(entry: Dictionary) -> void:",
		"\tif _entries_count < MAX_ENTRIES:",
		"\t\t_entries[(_entries_head + _entries_count) % MAX_ENTRIES] = entry",
		"\t\t_entries_count += 1",
		"\telse:",
		"\t\t_entries[_entries_head] = entry",
		"\t\t_entries_head = (_entries_head + 1) % MAX_ENTRIES",
		"\tif _pending_count < MAX_ENTRIES:",
		"\t\t_pending[(_pending_head + _pending_count) % MAX_ENTRIES] = entry",
		"\t\t_pending_count += 1",
		"\telse:",
		"\t\t_pending[_pending_head] = entry",
		"\t\t_pending_head = (_pending_head + 1) % MAX_ENTRIES",
		"",
		"@warning_ignore(\"unused_parameter\")",
		"func _log_error(",
		"\tfunction: String,",
		"\tfile: String,",
		"\tline: int,",
		"\tcode: String,",
		"\trationale: String,",
		"\teditor_notify: bool,",
		"\terror_type: int,",
		"\tscript_backtraces: %s" % backtrace_param,
		") -> void:",
		"\tvar msg: String = rationale.strip_edges()",
		"\tvar code_trimmed: String = code.strip_edges()",
		"\tif msg.is_empty():",
		"\t\tmsg = code_trimmed",
		"\telif not code_trimmed.is_empty() and code_trimmed != msg:",
		"\t\tmsg = \"%s (%s)\" % [msg, code_trimmed]",
		"\tvar level: String = \"warning\" if error_type == 1 else \"error\"",
		bt_loop,
		"\tvar ts_ms: int = int(Time.get_unix_time_from_system() * 1000.0)",
		"\t_mutex.lock()",
		"\tif _shutting_down:",
		"\t\t_mutex.unlock()",
		"\t\treturn",
		"\tvar entry_id: int = _next_id",
		"\t_next_id += 1",
		"\t_last_id = entry_id",
		"\tvar entry: Dictionary = {",
		"\t\t\"id\": entry_id,",
		"\t\t\"timestamp_ms\": ts_ms,",
		"\t\t\"level\": level,",
		"\t\t\"message\": msg,",
		"\t\t\"function\": out_function,",
		"\t\t\"file\": out_file,",
		"\t\t\"line\": out_line,",
		"\t\t\"backtrace\": backtrace_text,",
		"\t}",
		"\t_push_entry_locked(entry)",
		"\t_mutex.unlock()",
		"",
		"func _log_message(message: String, error: bool) -> void:",
		"\tvar msg: String = message.trim_suffix(\"\\n\").trim_suffix(\"\\r\")",
		"\tif msg.is_empty():",
		"\t\treturn",
		"\tvar level: String = \"error\" if error else \"info\"",
		"\tvar ts_ms: int = int(Time.get_unix_time_from_system() * 1000.0)",
		"\t_mutex.lock()",
		"\tif _shutting_down:",
		"\t\t_mutex.unlock()",
		"\t\treturn",
		"\tvar entry_id: int = _next_id",
		"\t_next_id += 1",
		"\t_last_id = entry_id",
		"\tvar entry: Dictionary = {",
		"\t\t\"id\": entry_id,",
		"\t\t\"timestamp_ms\": ts_ms,",
		"\t\t\"level\": level,",
		"\t\t\"message\": msg,",
		"\t\t\"function\": \"\",",
		"\t\t\"file\": \"\",",
		"\t\t\"line\": 0,",
		"\t\t\"backtrace\": \"\",",
		"\t}",
		"\t_push_entry_locked(entry)",
		"\t_mutex.unlock()",
		"",
		"func get_entries(since_id: int, level: String, limit: int, contains_text: String = \"\") -> Dictionary:",
		"\t_mutex.lock()",
		"\tvar needle: String = contains_text.strip_edges().to_lower()",
		"\tvar counts: Dictionary = {\"info\": 0, \"warning\": 0, \"error\": 0}",
		"\tvar matches: Array[Dictionary] = []",
		"\tfor idx: int in range(_entries_count):",
		"\t\tvar item: Dictionary = _entries[(_entries_head + idx) % MAX_ENTRIES]",
		"\t\tif int(item[\"id\"]) <= since_id:",
		"\t\t\tcontinue",
		"\t\tif not needle.is_empty():",
		"\t\t\tvar msg_match: bool = str(item[\"message\"]).to_lower().contains(needle)",
		"\t\t\tvar file_match: bool = str(item[\"file\"]).to_lower().contains(needle)",
		"\t\t\tvar fn_match: bool = str(item[\"function\"]).to_lower().contains(needle)",
		"\t\t\tif not msg_match and not file_match and not fn_match:",
		"\t\t\t\tcontinue",
		"\t\tvar item_level: String = str(item[\"level\"])",
		"\t\tif counts.has(item_level):",
		"\t\t\tcounts[item_level] = int(counts[item_level]) + 1",
		"\t\tif level != \"all\" and item_level != level:",
		"\t\t\tcontinue",
		"\t\tmatches.append(item)",
		"\tvar out: Array[Dictionary] = []",
		"\tvar page_last_id: int = _last_id",
		"\tif matches.size() > limit:",
		"\t\tif since_id > 0:",
		"\t\t\tfor i: int in range(limit):",
		"\t\t\t\tout.append(matches[i].duplicate())",
		"\t\t\tpage_last_id = int(out[out.size() - 1][\"id\"])",
		"\t\telse:",
		"\t\t\tvar start_idx: int = matches.size() - limit",
		"\t\t\tfor i: int in range(start_idx, matches.size()):",
		"\t\t\t\tout.append(matches[i].duplicate())",
		"\telse:",
		"\t\tfor item: Dictionary in matches:",
		"\t\t\tout.append(item.duplicate())",
		"\t_mutex.unlock()",
		"\treturn {\"last_id\": page_last_id, \"entries\": out, \"counts\": counts}",
		"",
		"func drain_pending(max_count: int) -> Array[Dictionary]:",
		"\tif _pending_count <= 0:",
		"\t\treturn []",
		"\t_mutex.lock()",
		"\tvar out: Array[Dictionary] = []",
		"\tvar count: int = mini(max_count, _pending_count)",
		"\tfor _i: int in range(count):",
		"\t\tvar item: Dictionary = _pending[_pending_head]",
		"\t\t_pending[_pending_head] = {}",
		"\t\t_pending_head = (_pending_head + 1) % MAX_ENTRIES",
		"\t\t_pending_count -= 1",
		"\t\tout.append(item.duplicate())",
		"\t_mutex.unlock()",
		"\treturn out",
		"",
		"func get_last_id() -> int:",
		"\treturn _last_id",
		"",
		"func mark_shutting_down() -> void:",
		"\t_mutex.lock()",
		"\t_shutting_down = true",
		"\t_mutex.unlock()",
		"",
		"func clear_buffers() -> void:",
		"\t_mutex.lock()",
		"\t_entries_head = 0",
		"\t_entries_count = 0",
		"\t_pending_head = 0",
		"\t_pending_count = 0",
		"\t_entries.clear()",
		"\t_pending.clear()",
		"\t_mutex.unlock()",
	]))
