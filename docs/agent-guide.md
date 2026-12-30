# Agent Playbook for Godot LiveMCP

This guide explains how AI coding agents (Antigravity, Claude Code, Cursor, Windsurf, Cline) should operate **Godot LiveMCP** reliably, safely, and with minimal vision token cost.

> **Companion files:**
> - Client MCP config and CLI setup: [docs/clients.md](clients.md)
> - Drop-in Agent Skill (`SKILL.md`): [docs/skills/godot-livemcp/SKILL.md](skills/godot-livemcp/SKILL.md)
> - Wire protocol and error codes: [docs/protocol.md](protocol.md)

---

## 1. Standard Session Loop

Follow this sequence whenever debugging, testing, or verifying a Godot 4.4+ game:

1. **Discover or launch:**
   - Call `godot_list_sessions` first. If the developer already ran the game from the Godot Editor (**F5**), call `godot_connect(project_path=...)` instead of spawning a second instance.
   - If no session is running, call `godot_launch(project_path=..., scene=..., headless=False)` for visual debugging, or `headless=True` for fast non-visual logic, telemetry, and physics checks.
2. **Open the Live Web Viewer when human supervision helps:**
   - Call `godot_open_viewer()` if the user wants to watch live, inspect alternate angles with Camera Peek, or pause/take over control.
3. **Inspect inputs and scene structure before pressing buttons:**
   - Call `godot_list_actions()` to learn the exact `game_actions` (separated from built-in `ui_*` actions).
   - Call `godot_scene_tree(root_path="/root", max_depth=4)` to discover player, camera, and world node paths.
   - Call `godot_telemetry()` to read FPS, physics timings, and any custom `"agent_telemetry"` providers.
4. **Act and verify with combined signals (vision + numbers):**
   - Pair visual captures (`godot_look`, `godot_run_sequence`, `godot_capture_burst`) with `godot_telemetry`, `godot_physics_query`, and `godot_logs`.
   - Always call `godot_stop()` when finished with a `godot_launch`-managed session (for an F5 session, `godot_stop(force_kill=False)` detaches cleanly without killing the developer's editor run).

---

## 2. Token-Efficient Vision Rules

- **Prefer one contact sheet over many `godot_look` calls:** To verify motion arcs (walking, turning, jumping, collisions, particle trails), pass `capture_interval_ticks` or explicit `{"type": "capture"}` steps to `godot_run_sequence` (up to 9 frames stitched into 1 labeled JPEG), or call `godot_capture_burst(count=4, interval_ms=120)` for autonomous scene dynamics.
- **Use `landscape_md` (`854x480`) or `landscape_sd` (`640x360`) for routine checks:** Reserve `landscape_hd` (`1280x720`) or `portrait_hd` (`720x1280`) for fine UI text or shader detail.
- **Choose the right `view_source`:**
  - `main`: includes the game camera AND all `CanvasLayer` HUD/menu overlays.
  - `detached_3d`: clean 3D world from any angle, distance, FOV, or aspect ratio without touching the game's own camera (HUD stays on `main`).
  - `detached_2d`: clean 2D world with independent pan, zoom, and follow target (`CanvasLayer` overlays stay on `main`).
- **Headless awareness:** Under `headless=True`, capture calls immediately return error `-32020` (`HEADLESS_RENDERING_UNAVAILABLE`) without hanging. Do not retry `godot_look` in headless mode; relaunch with `headless=False` if pixels are needed.

---

## 3. Practical Recipes

### Recipe A: Continuous Movement, Steering, and Jump Verification (3D or 2D)

Use `godot_run_sequence` to execute smooth multi-step actions inside Godot's `_physics_process` with zero network jitter and get a labeled contact sheet in a single call:

```json
{
  "tool": "godot_run_sequence",
  "arguments": {
    "steps": [
      {"at_tick": 0, "type": "action", "action": "move_right", "mode": "press"},
      {"type": "wait", "duration_ticks": 15},
      {"type": "action", "action": "sprint", "mode": "press"},
      {"type": "action", "action": "jump", "mode": "tap", "duration_ticks": 3},
      {"type": "wait", "duration_ticks": 20},
      {"type": "action", "action": "sprint", "mode": "release"},
      {"type": "action", "action": "move_right", "mode": "release"}
    ],
    "capture_interval_ticks": 6,
    "max_captures": 6,
    "pause_after": true,
    "record_telemetry": "on_capture"
  }
}
```

- Set `pause_after: true` when you want the physics world to freeze on the exact final tick so you can inspect the pose from other angles (`godot_look(views=["front", "side_right", "top", "three_quarter"], ...)`). Call `godot_time_control(command="resume")` or `godot_reload_scene()` when finished.
- Set `record_telemetry: "on_capture"` or `"per_tick"`, or pass `track_nodes: ["/root/Main3D/Player"]` (or `{"/root/Main3D/Player": ["global_position.x", "velocity"]}`) to automatically record node state on every capture without modifying game scripts.
- Use `{"type": "burst", "frames": 8, "every_ticks": 2, "label": "hit"}` (with `max_captures` up to `16`) to capture a dense window around an impact/landing without wasting frames on the approach, and `{"type": "marker", "label": "turn_start"}` to stamp readable labels onto timeline events and interval captures.
- Step objects accept `type` (or alias `kind`) for `action`, `key`, `mouse_move`, `mouse_button`, `mouse_click`, `mouse_drag`, `mouse_wheel`, `capture`, `burst`, `marker`, or `wait`. For resolution-independent mouse clicks/drags, pass `norm_pos: [0..1, 0..1]` (`from_norm`/`to_norm`) or `world_pos: [x, y, z]` (`[x, y]` in 2D).

For single timed holds with deterministic completion (`wait=true` is the default):

```json
{
  "tool": "godot_input",
  "arguments": {
    "kind": "action",
    "action": "move_forward",
    "mode": "hold",
    "duration_ticks": 25,
    "wait": true
  }
}
```

Rule: if you ever use `mode="press"`, always pair it with `mode="release"` afterward so keys are never left held between steps.

### Recipe B: Inspecting 3D Characters from Close-Up, Far, and Multiple Angles

Use `godot_set_view` with `detached_3d` and `orbit_3d`:

```json
{
  "tool": "godot_set_view",
  "arguments": {
    "view_source": "detached_3d",
    "camera_mode": "orbit_3d",
    "target_path": "/root/Main3D/Player",
    "preset": "three_quarter",
    "distance": 5.5,
    "fov": 60.0,
    "aspect_preset": "landscape_md"
  }
}
```

- **Auto-frame any target by visual AABB:** pass `auto_frame: true` (and optional `auto_frame_margin: 1.35`) in `detached_3d` `orbit_3d` with `target_path` so both tiny props and huge bosses are centered and sized automatically.
- **Same-tick multi-angle sheet in one call:** call `godot_look(views=["front", "side_right", "top", "three_quarter"], view_override={"target_path": "/root/Main3D/Player", "auto_frame": true}, freeze_tick=true)` to capture 2 to 4 views on the exact same frozen tick as one labeled JPEG contact sheet.
- **Zoom in / out by distance:** lower `distance` (e.g. `10.5` -> `5.5` -> `2.1`).
- **Optical telephoto zoom:** lower `fov` (e.g. `60.0` -> `24.0`).
- **Switch angles cleanly (Godot `-Z` forward convention):** `front` places the camera on the `-Z` side looking at the character's front face, `back` sits behind at `+Z`, `side_right` at `+X`, `side_left` at `-X`, `three_quarter` at front-right (`+X, -Z`), `low_angle` at front-low, and `top` overhead (or pass explicit `yaw_deg`, `pitch_deg`, `offset`, `follow_target_yaw=true`).
- **2D camera zoom:** set `view_source="detached_2d"`, `camera_mode="follow_2d"`, `target_path="/root/Main2D/Player2D"`, and vary `zoom` (`0.6` wide -> `1.2` normal -> `2.5` close-up).

### Recipe C: Vertical Mobile `9:16` Layout and Character Check

```json
{
  "tool": "godot_set_view",
  "arguments": {
    "view_source": "detached_3d",
    "camera_mode": "orbit_3d",
    "target_path": "/root/Main3D/Player",
    "preset": "front",
    "distance": 4.2,
    "aspect_preset": "portrait_md"
  }
}
```

`portrait_md` renders `540x960`; `portrait_hd` renders `720x1280`; `square` renders `720x720`; custom `width` and `height` clamp safely to `160..1920`.

### Recipe D: Deterministic Physics Stepping (`step_ticks`)

When diagnosing jitter, tunneling, ground contacts, or animation transitions:

1. Pause the game: `godot_time_control(command="pause")`.
2. Advance exact physics ticks and capture right after:
   ```json
   {
     "tool": "godot_time_control",
     "arguments": {
       "command": "step_ticks",
       "ticks": 5,
       "capture_after": true
     }
   }
   ```
3. Inspect exact coordinates and collisions with `godot_telemetry()` and `godot_physics_query(...)`.
4. Resume when done: `godot_time_control(command="resume")`.

### Recipe E: Runtime Error and Physics Collision Diagnosis

- **Logs, substring filter, and counts (Godot 4.5+ `Logger`, 4.4 stdout/stderr fallback):**
  `godot_logs(since_id=0, level="all", contains="shader", limit=50)` returns `counts: {"info": ..., "warning": ..., "error": ...}` for one-line error status checks (pass `last_id` as `since_id` on subsequent polls).
- **Clean A/B scene reset:**
  `godot_reload_scene()` reloads the active scene (or pass `scene_path="res://..."` to switch scenes safely) and cancels held inputs without requiring `allow_call_method=true`.
- **3D ground or wall check:**
  ```json
  {
    "tool": "godot_physics_query",
    "arguments": {
      "space": "3d",
      "query_type": "raycast",
      "origin": [0.0, 3.0, 0.0],
      "target": [0.0, -2.0, 0.0]
    }
  }
  ```
- **Node state inspection (including nested Resources and path expressions):**
  `godot_inspect_node(node_path="/root/Main3D/Player", properties=["global_position.x", "velocity", "stats.hp", "legs[0].phase"], object_depth=1)`.

---

## 4. Human-in-the-Loop Protocol (Soft Pause and Camera Peek)

The developer may click **Pause Agent** or orbit the camera inside the Live Web Viewer at any time:

- **When `status == "paused_by_user"`:**
  - Mutating tools (`godot_input`, `godot_run_sequence`, `godot_time_control`, `godot_call_method`) immediately return `{"status": "paused_by_user", "paused": true, ...}` and Godot releases all held virtual keys.
  - **Do NOT loop or retry mutating tools.**
  - Read-only tools (`godot_look`, `godot_capture_burst`, `godot_telemetry`, `godot_scene_tree`, `godot_inspect_node`, `godot_physics_query`, `godot_logs`, `godot_list_actions`) still work.
  - Tell the user you saw that control is paused and wait for them to click **Resume Agent** (or reply in chat).
- **When the user uses Camera Peek:**
  - Camera Peek only changes what the human sees in the browser. Your `godot_look`, `godot_capture_burst`, and `godot_set_view` calls stay isolated on your own logical camera configuration.

---

## 5. Security Boundaries and Opt-In Capabilities

- `godot_call_method` requires `godot_livemcp/security/allow_call_method = true` in Godot Project Settings (or checked in the **LiveMCP** editor dock before launching the game).
- `warp_mouse=true` in `godot_input` requires `godot_livemcp/security/allow_warp_mouse = true`.
- If either returns `PERMISSION_DENIED` (`-32030`), ask the user to enable the corresponding toggle in the Godot **LiveMCP** dock and relaunch the game. Never work around or bypass security settings.

---

## Drop-in Snippet for `CLAUDE.md` / `GEMINI.md` / `.cursorrules`

Copy this block into any Godot project's instruction file so agents use Godot LiveMCP effectively:

```markdown
## Runtime Testing with Godot LiveMCP
- Before launching a new game instance, call `godot_list_sessions` and attach via `godot_connect` if the game is already running from F5; otherwise call `godot_launch(project_path=..., headless=False)` for visual checks (`headless=True` for logic/telemetry only).
- Call `godot_open_viewer` when the user wants live observation or Pause/Take-Over controls.
- Discover controls with `godot_list_actions` and node paths with `godot_scene_tree` before injecting input.
- For motion verification, prefer `godot_run_sequence` with `capture_interval_ticks` (one labeled contact sheet) plus `godot_telemetry` and `godot_logs` rather than spamming single `godot_look` calls.
- Use `godot_set_view` (`detached_3d` orbit/free/presets, `detached_2d` follow/zoom, `portrait_md` 9:16) to inspect framing and collisions without altering the game's main camera.
- If a mutating tool returns `status="paused_by_user"`, stop retrying mutating calls, keep inspection read-only, and wait for the user to resume.
```
