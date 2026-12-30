extends CharacterBody2D

@export var move_speed: float = 280.0
@export var sprint_multiplier: float = 1.6
@export var acceleration: float = 1800.0
@export var deceleration: float = 1400.0
@export var max_stamina: float = 100.0
@export var stamina_drain_per_sec: float = 28.0
@export var stamina_regen_per_sec: float = 20.0

var _stamina: float = 100.0

@onready var _hud_label: Label = get_node_or_null("../HUD/Label") as Label


func _ready() -> void:
	_stamina = max_stamina
	_update_hud()


func _physics_process(delta: float) -> void:
	var input_dir: Vector2 = Input.get_vector("move_left", "move_right", "move_forward", "move_back")
	if input_dir.length_squared() > 1.0:
		input_dir = input_dir.normalized()

	var is_moving: bool = input_dir.length_squared() > 0.0001
	var wants_sprint: bool = Input.is_action_pressed("sprint") and is_moving and _stamina > 0.0
	var target_speed: float = move_speed
	if wants_sprint:
		target_speed *= sprint_multiplier
		_stamina = maxf(0.0, _stamina - stamina_drain_per_sec * delta)
	else:
		_stamina = minf(max_stamina, _stamina + stamina_regen_per_sec * delta)

	var target_velocity: Vector2 = input_dir * target_speed
	var rate: float = acceleration if is_moving else deceleration
	velocity = velocity.move_toward(target_velocity, rate * delta)

	move_and_slide()
	_update_hud()


func get_agent_telemetry() -> Dictionary:
	return {
		"position": global_position,
		"velocity": velocity,
		"stamina": _stamina,
	}


func _update_hud() -> void:
	if _hud_label == null:
		return
	_hud_label.text = (
		"Godot LiveMCP 2D Demo\n"
		+ "Pos: (%.1f, %.1f) | Vel: (%.1f, %.1f)\n" % [
			global_position.x,
			global_position.y,
			velocity.x,
			velocity.y,
		]
		+ "Stamina: %.0f\n" % [_stamina]
		+ "Controls: WASD move, Shift sprint"
	)
