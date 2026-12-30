@tool
extends EditorExportPlugin

const PLUGIN_NAME: String = "GodotLiveMCPExportStripper"
const ADDON_PREFIX: String = "res://addons/godot_livemcp/"
const KEEP_IN_RELEASE: Array[String] = [
	"res://addons/godot_livemcp/runtime/bridge_entry.gd",
	"res://addons/godot_livemcp/runtime/bridge_entry.gd.uid",
]


func _get_name() -> String:
	return PLUGIN_NAME


static func should_skip_export_file(path: String, features: PackedStringArray) -> bool:
	if features.has("debug"):
		return false
	if not path.begins_with(ADDON_PREFIX):
		return false
	if path in KEEP_IN_RELEASE:
		return false
	return true


func _export_file(path: String, _type: String, features: PackedStringArray) -> void:
	if should_skip_export_file(path, features):
		skip()
