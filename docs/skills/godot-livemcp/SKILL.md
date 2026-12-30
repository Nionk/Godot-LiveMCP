---
name: godot-livemcp
description: Use when testing, inspecting, controlling, or debugging a live Godot 4.4+ game through the Godot LiveMCP MCP server (launching or attaching to F5 runs, viewing detached 3D/2D cameras or 9:16 layouts, injecting tick-accurate input sequences, stepping physics ticks, reading telemetry/physics queries, or triaging runtime logs).
---

# Godot LiveMCP Skill

Use the `godot-livemcp` MCP tools to observe, drive, and diagnose a running Godot 4.4+ game with human-in-the-loop oversight.

## Session Startup

1. Call `godot_list_sessions` first.
   - If a session for the target project is already running (for example launched via **F5** in the Godot Editor), call `godot_connect(project_path=...)`.
   - Otherwise call `godot_launch(project_path=..., scene=..., headless=False)` when visual frames are needed, or `headless=True` when only telemetry, scene tree, physics queries, input logic, or logs are needed.
2. Call `godot_open_viewer()` when the user wants to watch the live stream, use Camera Peek, or keep Pause/Take-Over controls on screen.
3. Call `godot_list_actions()` and `godot_scene_tree(max_depth=4)` before sending input so you use real action names and verified node paths.

## Vision and Camera Selection

- Use `godot_set_view` to choose the right view without altering the game's own camera:
  - `view_source="main"`: game camera plus all `CanvasLayer` HUD and UI overlays.
  - `view_source="detached_3d"`: `orbit_3d` (Godot `-Z` forward presets: `front` faces `-Z`, `back` sits behind at `+Z`, `side_right` at `+X`, `side_left` at `-X`, `top`, `three_quarter` front-right, `low_angle`; adjustable `distance`, `fov`, and `auto_frame=true` for AABB framing) or `free_3d`.
  - `view_source="detached_2d"`: `follow_2d` or `free_2d` with adjustable `zoom`.
  - `aspect_preset`: `landscape_sd` (`640x360`), `landscape_md` (`854x480`), `landscape_hd` (`1280x720`), `portrait_md` (`540x960` 9:16), `portrait_hd` (`720x1280`), `square` (`720x720`), or custom `width`/`height` (`160..1920`).
- **Save vision tokens:** use `godot_look(views=["front", "side_right", "top", "three_quarter"], view_override=..., freeze_tick=true)` for same-tick multi-angle sheets, and prefer `godot_run_sequence` with `burst`/`marker` steps, `track_nodes`, `capture_interval_ticks`, `max_captures` up to `16`, `pause_after=true`, and `record_telemetry="on_capture"` or `"per_tick"` rather than repeated `godot_look` calls.
- Never call `godot_look` repeatedly on a `headless=True` session (headless returns `-32020 HEADLESS_RENDERING_UNAVAILABLE` immediately without blocking).

## Input, Physics, and Telemetry Loop

1. Always verify state changes numerically alongside screenshots:
   - `godot_telemetry()` for `Performance` metrics and custom `"agent_telemetry"` group providers (captured cleanly at physics tick end).
   - `godot_inspect_node(node_path=..., properties=["stats.hp", "legs[0].phase"], object_depth=1)` for nested `Resource`/`RefCounted` fields.
   - `godot_physics_query(...)` for 3D/2D raycast and sphere/circle checks.
   - `godot_logs(since_id=..., level=..., contains=...)` for structured Godot 4.5+ `Logger` errors/warnings with `counts` and GDScript backtraces (automatic stdout/stderr fallback on 4.4).
2. Prefer timed `godot_input` (`mode="hold"` or `"tap"` with default `wait=true`, using `norm_pos` or `world_pos` for resolution-independent mouse clicks/drags) or `godot_run_sequence` over raw `press`/`release`. If you send `mode="press"`, always follow with `mode="release"`.
3. For repeatable A/B tests, call `godot_reload_scene()` (or switch to a safe `res://*.tscn` scene) instead of restarting Godot or enabling `allow_call_method`.
4. For frame-exact physics bugs, use `godot_time_control`:
   - `pause` -> `step_ticks(ticks=N, capture_after=True)` -> inspect `godot_telemetry` / `godot_inspect_node` -> `resume`.

## Human Soft Pause and Security Rules

- If any mutating tool (`godot_input`, `godot_run_sequence`, `godot_time_control`, `godot_reload_scene`, `godot_call_method`) returns `status="paused_by_user"`, stop calling mutating tools immediately. Read-only inspection tools remain available; notify the user and wait until they click **Resume Agent** in the Live Web Viewer.
- `godot_call_method` and `warp_mouse=true` are opt-in (`false` by default in Godot Project Settings / LiveMCP dock). If Godot returns `PERMISSION_DENIED` (`-32030`), ask the user to enable the setting in the **LiveMCP** dock and restart the game.
- When finished with a `godot_launch`-managed session, call `godot_stop()` to clean up the game process. For an F5 editor session, `godot_stop(force_kill=False)` detaches cleanly without killing the developer's running game.
