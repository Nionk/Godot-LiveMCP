@tool
extends EditorPlugin

const AUTOLOAD_NAME: String = "GodotLiveMCP"
const AUTOLOAD_PATH: String = "res://addons/godot_livemcp/runtime/bridge_entry.gd"


func _enter_tree() -> void:
	_register_project_settings()
	if not ProjectSettings.has_setting("autoload/" + AUTOLOAD_NAME):
		add_autoload_singleton(AUTOLOAD_NAME, AUTOLOAD_PATH)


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
		15,
		TYPE_INT,
		PROPERTY_HINT_RANGE,
		"1,30,1"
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
