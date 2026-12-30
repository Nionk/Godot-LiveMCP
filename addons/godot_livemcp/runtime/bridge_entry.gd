extends Node

const BRIDGE_SCRIPT_PATH: String = "res://addons/godot_livemcp/runtime/agent_bridge.gd"

var _bridge: Node = null


func _ready() -> void:
	set_process(false)
	set_physics_process(false)
	set_process_input(false)
	set_process_unhandled_input(false)

	if not OS.is_debug_build():
		return
	if OS.get_environment("GODOT_LIVEMCP_DISABLE") == "1":
		return
	if not bool(ProjectSettings.get_setting("godot_livemcp/network/auto_start_in_debug", true)):
		return
	if not ResourceLoader.exists(BRIDGE_SCRIPT_PATH):
		return

	var loaded: Resource = load(BRIDGE_SCRIPT_PATH)
	var bridge_script: GDScript = loaded as GDScript
	if bridge_script == null:
		return

	var instance: Variant = bridge_script.new()
	if instance is Node:
		var bridge_node: Node = instance as Node
		bridge_node.name = "AgentBridge"
		_bridge = bridge_node
		add_child(_bridge)


func is_active() -> bool:
	if _bridge == null or not is_instance_valid(_bridge):
		return false
	if not _bridge.has_method("is_active"):
		return false
	return bool(_bridge.call("is_active"))


func register_telemetry(key: String, provider: Callable) -> void:
	if _bridge == null or not is_instance_valid(_bridge):
		return
	if _bridge.has_method("register_telemetry"):
		_bridge.call("register_telemetry", key, provider)


func unregister_telemetry(key: String) -> void:
	if _bridge == null or not is_instance_valid(_bridge):
		return
	if _bridge.has_method("unregister_telemetry"):
		_bridge.call("unregister_telemetry", key)


func get_virtual_mouse_position() -> Vector2:
	if _bridge == null or not is_instance_valid(_bridge):
		return Vector2.ZERO
	if not _bridge.has_method("get_virtual_mouse_position"):
		return Vector2.ZERO
	var pos: Variant = _bridge.call("get_virtual_mouse_position")
	if pos is Vector2:
		return pos as Vector2
	return Vector2.ZERO
