@tool
extends EditorPlugin

const AUTOLOAD_NAME: String = "GodotLiveMCP"
const AUTOLOAD_PATH: String = "res://addons/godot_livemcp/runtime/bridge_entry.gd"
const EXPORT_STRIPPER_SCRIPT: Script = preload("res://addons/godot_livemcp/export_stripper.gd")
const DOCK_SCRIPT: Script = preload("res://addons/godot_livemcp/editor/dock.gd")
const DOCK_TITLE: String = "LiveMCP"

var _export_stripper: EditorExportPlugin = null
var _dock: Control = null


func _enter_tree() -> void:
	_register_project_settings()
	if not ProjectSettings.has_setting("autoload/" + AUTOLOAD_NAME):
		add_autoload_singleton(AUTOLOAD_NAME, AUTOLOAD_PATH)

	_export_stripper = EXPORT_STRIPPER_SCRIPT.new() as EditorExportPlugin
	if _export_stripper != null:
		add_export_plugin(_export_stripper)

	_dock = DOCK_SCRIPT.new() as Control
	if _dock != null:
		add_control_to_bottom_panel(_dock, DOCK_TITLE)


func _exit_tree() -> void:
	if _export_stripper != null:
		remove_export_plugin(_export_stripper)
		_export_stripper = null

	if _dock != null:
		remove_control_from_bottom_panel(_dock)
		_dock.queue_free()
		_dock = null


func _enable_plugin() -> void:
	_register_project_settings()
	add_autoload_singleton(AUTOLOAD_NAME, AUTOLOAD_PATH)


func _disable_plugin() -> void:
	remove_autoload_singleton(AUTOLOAD_NAME)


func _register_project_settings() -> void:
	_ensure_setting(
		"godot_livemcp/network/port",
		18765,
		TYPE_INT,
		PROPERTY_HINT_RANGE,
		"0,65535,1"
	)
	_ensure_setting(
		"godot_livemcp/network/auto_start_in_debug",
		true,
		TYPE_BOOL
	)
	_ensure_setting(
		"godot_livemcp/security/allow_call_method",
		false,
		TYPE_BOOL
	)
	_ensure_setting(
		"godot_livemcp/security/allow_warp_mouse",
		false,
		TYPE_BOOL
	)
	_ensure_setting(
		"godot_livemcp/capture/default_fps",
		30,
		TYPE_INT,
		PROPERTY_HINT_RANGE,
		"1,60,1"
	)
	_ensure_setting(
		"godot_livemcp/capture/stream_max_width",
		960,
		TYPE_INT,
		PROPERTY_HINT_RANGE,
		"0,1920,16"
	)
	_ensure_setting(
		"godot_livemcp/capture/default_jpeg_quality",
		0.75,
		TYPE_FLOAT,
		PROPERTY_HINT_RANGE,
		"0.3,0.95,0.01"
	)
	_ensure_setting(
		"godot_livemcp/capture/force_draw_when_unfocused",
		false,
		TYPE_BOOL
	)


func _ensure_setting(
	setting_name: String,
	default_value: Variant,
	prop_type: int,
	hint: int = PROPERTY_HINT_NONE,
	hint_string: String = ""
) -> void:
	if not ProjectSettings.has_setting(setting_name):
		ProjectSettings.set_setting(setting_name, default_value)
	ProjectSettings.set_initial_value(setting_name, default_value)
	ProjectSettings.add_property_info({
		"name": setting_name,
		"type": prop_type,
		"hint": hint,
		"hint_string": hint_string,
	})
	ProjectSettings.set_as_basic(setting_name, true)
