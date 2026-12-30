extends CharacterBody3D

@export var move_speed: float = 6.0
@export var sprint_multiplier: float = 1.65
@export var acceleration: float = 32.0
@export var deceleration: float = 24.0
@export var jump_velocity: float = 6.5
@export var max_stamina: float = 100.0
@export var stamina_drain_per_sec: float = 28.0
@export var stamina_regen_per_sec: float = 20.0

var _stamina: float = 100.0
var _gravity: float = 9.8

@onready var _hud_label: Label = get_node_or_null("../HUD/Label") as Label


func _ready() -> void:
	_stamina = max_stamina
	_gravity = float(ProjectSettings.get_setting("physics/3d/default_gravity", 9.8))
	if OS.get_environment("GODOT_LIVEMCP_TEST_EMIT_LOGS") == "1":
		push_warning("GodotLiveMCP test warning")
		push_error("GodotLiveMCP test error")
	_update_hud()


func _physics_process(delta: float) -> void:
	if not is_on_floor():
		velocity.y -= _gravity * delta

	if Input.is_action_just_pressed("jump") and is_on_floor():
		velocity.y = jump_velocity

	var input_dir: Vector2 = Input.get_vector("move_left", "move_right", "move_forward", "move_back")
	var direction: Vector3 = Vector3(input_dir.x, 0.0, input_dir.y)
	if direction.length_squared() > 1.0:
		direction = direction.normalized()

	var is_moving: bool = direction.length_squared() > 0.0001
	var wants_sprint: bool = Input.is_action_pressed("sprint") and is_moving and _stamina > 0.0
	var target_speed: float = move_speed
	if wants_sprint:
		target_speed *= sprint_multiplier
		_stamina = maxf(0.0, _stamina - stamina_drain_per_sec * delta)
	else:
		_stamina = minf(max_stamina, _stamina + stamina_regen_per_sec * delta)

	var target_velocity: Vector3 = direction * target_speed
	var rate: float = acceleration if is_moving else deceleration
	velocity.x = move_toward(velocity.x, target_velocity.x, rate * delta)
	velocity.z = move_toward(velocity.z, target_velocity.z, rate * delta)

	move_and_slide()
	_update_hud()


func get_agent_telemetry() -> Dictionary:
	return {
		"position": global_position,
		"velocity": velocity,
		"on_floor": is_on_floor(),
		"stamina": _stamina,
	}


func teleport_to(pos: Vector3) -> void:
	global_position = pos
	velocity = Vector3.ZERO
	_update_hud()


func _update_hud() -> void:
	if _hud_label == null:
		return
	_hud_label.text = (
		"Godot LiveMCP 3D Demo\n"
		+ "Pos: (%.2f, %.2f, %.2f) | Vel: (%.2f, %.2f, %.2f)\n" % [
			global_position.x,
			global_position.y,
			global_position.z,
			velocity.x,
			velocity.y,
			velocity.z,
		]
		+ "On floor: %s | Stamina: %.0f\n" % [str(is_on_floor()), _stamina]
		+ "Controls: WASD move, Space jump, Shift sprint"
	)
