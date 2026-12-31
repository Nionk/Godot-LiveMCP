# Godot LiveMCP Wire Protocol Specification

Protocol version: `1` (schema revision `2` - backward-compatible additive extensions advertised via `capabilities`)

This document specifies the exact wire contracts implemented by `addons/godot_livemcp/` and `server/src/godot_livemcp/`.

## 1. Session Discovery Manifest

Each debug Godot instance running `agent_bridge.gd` writes a JSON manifest file named `<pid>.json` inside the per-user sessions directory:

| OS | Directory |
| --- | --- |
| Windows | `%LOCALAPPDATA%\godot-livemcp\sessions\` (fallback: `OS.get_cache_dir()` in GDScript, `~/AppData/Local` in Python) |
| macOS | `~/Library/Caches/godot-livemcp/sessions/` |
| Linux | `$XDG_RUNTIME_DIR/godot-livemcp/sessions/` (fallback: `~/.cache/godot-livemcp/sessions/`) |

The editor status dock (`addons/godot_livemcp/editor/dock.gd`) also honors the `GODOT_LIVEMCP_SESSIONS_DIR` environment variable if set.

Manifests are written atomically: serialize JSON to `<pid>.json.tmp`, flush and close, then rename to `<pid>.json`. The addon removes both files during `_exit_tree` and `NOTIFICATION_WM_CLOSE_REQUEST`. Companion discovery (`discovery.py`) skips malformed JSON or non-matching `schema_version`, checks PID liveness, and prunes dead-PID `.json` files when `prune_stale=True`.

### Manifest Fields (`schema_version: 1`, 14 fields)

| # | Field | Type | Notes |
| --- | --- | --- | --- |
| 1 | `schema_version` | `int` | Always `1`. |
| 2 | `pid` | `int` | Godot OS process ID (`> 0`). |
| 3 | `port` | `int` | Bound localhost WebSocket port (`1..65535`). |
| 4 | `token` | `string` | Non-empty session auth token (from `GODOT_LIVEMCP_TOKEN` or 32 random bytes hex-encoded). Stripped by `godot_list_sessions`. |
| 5 | `project_name` | `string` | Value of `application/config/name`. |
| 6 | `project_path` | `string` | Normalized absolute path to `res://` using forward slashes. |
| 7 | `godot_version` | `string` | Engine version string, e.g. `"4.7.2.stable"`. |
| 8 | `renderer` | `string` | Active rendering method (e.g. `"gl_compatibility"`, `"forward_plus"`, `"mobile"`, or `"unknown"`). |
| 9 | `headless` | `bool` | `true` when `DisplayServer.get_name() == "headless"`. |
| 10 | `status` | `string` | `"listening"`, `"connected"`, or `"viewer_active"`. |
| 11 | `connected_client_name` | `string \| null` | Active authenticated client name, or `null` when idle. |
| 12 | `viewer_url` | `string \| null` | Sanitized localhost Live Web Viewer URL (`http://127.0.0.1:<port>/`, never containing `viewer_token`), or `null`. |
| 13 | `started_at_ms` | `int` | Unix epoch timestamp in milliseconds when the manifest was created. |
| 14 | `updated_at_ms` | `int` | Unix epoch timestamp in milliseconds of the last status update. |

## 2. Godot Runtime WebSocket Transport and Handshake

### Listener Settings (`ws_server.gd`)

- Bind host: `127.0.0.1` only.
- Preferred port: `GODOT_LIVEMCP_PORT` env var if valid int, else `ProjectSettings["godot_livemcp/network/port"]` (default `18765`). Falls back to ephemeral port `0` if busy.
- `WebSocketPeer` limits:
  - `outbound_buffer_size`: `16777216` bytes (16 MiB)
  - `inbound_buffer_size`: `1048576` bytes (1 MiB)
  - `max_queued_packets`: `128`
- Immediate socket flush: `ws_server.gd` invokes `peer.poll()` immediately after `send_text`, `send_gav1_packet`, and `send_gav2_packet`, and `agent_bridge.gd` polls in both `_process()` and `_physics_process()` to minimize low-FPS RPC quantization.
- Stream backpressure: `can_send_frame()` returns `false` when `get_current_outbound_buffered_amount() >= 524288` (512 KiB). Stream frames and pending log notifications are held/dropped instead of queueing unboundedly.
- Handshake limits: `AUTH_TIMEOUT_MS = 2000` (2.0 s), `MAX_PENDING_PEERS = 16`, `CLOSE_GRACE_MS = 500`, auth rate-limit cooldown after `5` consecutive failed attempts (`2..10 s`).

### Close Codes

| Code | Meaning |
| --- | --- |
| `1000` | Normal server shutdown. |
| `4001` | Authentication failure: timeout, binary first packet, invalid JSON-RPC, non-`auth` first method, invalid token, `PROTOCOL_VERSION_MISMATCH`, or `SESSION_BUSY` without `force_takeover`. |
| `4002` | Active session replaced by a new client presenting a valid token and `force_takeover: true`. |

### First-Frame `auth` Handshake

The first packet sent after opening `ws://127.0.0.1:<port>` must be a UTF-8 JSON-RPC 2.0 text request:

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "auth",
  "params": {
    "token": "<64-char hex session token>",
    "client_name": "godot-livemcp",
    "protocol_version": 1,
    "force_takeover": false,
    "viewer_url": "http://127.0.0.1:8765/"
  }
}
```

- `token` (`string`, required): compared in constant time against the session token.
- `protocol_version` (`int`, optional, default `1`): exact integer match required (`1`).
- `client_name` (`string`, optional, default `"unknown"`).
- `force_takeover` (`bool`, optional, default `false`): when `true` and another client is connected, closes the previous peer with `4002` and triggers `client_disconnected` cleanup (releasing held inputs and clearing peek state).
- `viewer_url` (`string | null`, optional): sanitized localhost base URL published to the session manifest (no query token).

Success response:

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "result": {
    "authenticated": true,
    "godot_version": "4.7.2.stable",
    "renderer": "gl_compatibility",
    "headless": false,
    "project_name": "Godot LiveMCP Demo",
    "capabilities": {
      "protocol_version": 1,
      "schema_revision": 2,
      "sim_clock": true,
      "pause_arbiter": true,
      "exact_capture_sync": true,
      "binary_rpc_frames": true,
      "engine_logger": true,
      "async_readback": false,
      "allow_call_method": false,
      "allow_warp_mouse": false
    }
  }
}
```

Sending `auth` again on an already authenticated connection returns JSON-RPC error `-32600` (`"Already authenticated"`).

## 3. JSON-RPC 2.0 Methods

All requests use `{"jsonrpc": "2.0", "id": <id>, "method": "<name>", "params": { ... }}`. `params` must be a JSON object (defaults to `{}` when omitted).

### Simulation Clock, Pause Semantics, and Frame Sync Contract (Schema Revision 2)

Every simulation-bearing RPC (`ping`, `telemetry.snapshot`, `time.control`, `scene.reload`, `view.capture_once`, `view.capture_multi`, `input.run_sequence`) and `GAV1` frame metadata exposes unambiguous clock and pause fields:

| Field | Type | Semantics |
| --- | --- | --- |
| `sim_tick` | `int` | Authoritative game-simulation tick counter driven by an internal `PROCESS_MODE_PAUSABLE` `SimClock` node. Increments strictly when `SceneTree.paused == false`; stays frozen while paused. |
| `engine_physics_tick` | `int` | Raw `Engine.get_physics_frames()` counter (continues incrementing even when `SceneTree.paused == true`). |
| `physics_tick` | `int` | Legacy compatibility field (engine physics tick; prefer `sim_tick` for game simulation reasoning). |
| `render_frame` | `int` | `Engine.get_frames_drawn()` at the moment the frame/snapshot was captured. |
| `sim_paused` | `bool` | Authoritative `SceneTree.paused` state. |
| `agent_paused` | `bool` | Companion `PauseGate.paused` state (added by MCP server layer). |
| `paused` | `bool` | Legacy alias **strictly equal to `sim_paused`** across all RPC and MCP tool outputs (never overwritten with `agent_paused`). |
| `physics_interpolation_enabled` | `bool` | Whether `SceneTree.physics_interpolation` is active. |
| `physics_interpolation_fraction` | `float` | `Engine.get_physics_interpolation_fraction()` at capture/sample time. |

#### Frame Synchronization Modes (`capture_sync`)

- `"exact_freeze"`: Acquires a temporary `PauseArbiter` freeze lock before rendering, captures on `RenderingServer.frame_post_draw`, stamps `requested_sim_tick`, `captured_sim_tick`, `engine_physics_tick`, `render_frame`, and `sync_guarantee: "exact"`, then releases only its own freeze lock (preserving any concurrent user `pause`). Default for `view.capture_multi(freeze_tick=true)`, `time.control("step_ticks", capture_after=true)`, and explicit `"capture"` steps in `input.run_sequence`.
- `"best_effort"`: Captures on `RenderingServer.frame_post_draw` without pausing `SceneTree`, stamping `captured_sim_tick`, `engine_physics_tick`, and `render_frame` at actual readback start (never deferred to async completion) with `sync_guarantee: "best_effort"`. Default for live viewer `GAV1` streaming and non-frozen captures.

#### Exact `step_ticks(N)` Contract

`time.control("step_ticks", ticks=N)` unpauses `SceneTree`, allows **all `N` `_physics_process` callbacks AND all `N` `PhysicsServer3D/2D` steps** to execute completely, and re-pauses via a `-32768` priority pre-physics gate / post-physics `_process()` barrier before tick `N + 1` can begin. Consequently both `CharacterBody` and `RigidBody` advance by exactly `N` physics steps (`ended_sim_tick - started_sim_tick == N`).

### Connection and Streaming

| Method | Params | Result |
| --- | --- | --- |
| `auth` | `token`, `protocol_version?`, `client_name?`, `viewer_url?`, `force_takeover?` | Auth metadata and `capabilities` object (handshake only). |
| `ping` | `{}` | `{ "pong": true, "sim_tick": int, "engine_physics_tick": int, "physics_tick": int, "render_frame": int, "sim_paused": bool, "paused": bool, "timestamp_ms": int }` |
| `app.quit` | `{}` | `{ "ok": true, "quitting": true }` (cleanly removes manifest and calls `SceneTree.quit(0)`; used by companion for fast managed shutdown). |
| `stream.set_enabled` | `enabled` (`bool`), `fps?` (`1..60`, default setting `30`), `jpeg_quality?` (`0.3..0.95`, default setting `0.75`) | `{ "stream_enabled": bool, "fps": int }` (stays `false` in `--headless`). |

### View Rig and Capture

View config keys supported by `view.set_config`, `view.set_peek`, and `view_override`:

- `view_source`: `"main"`, `"detached_3d"`, `"detached_2d"`
- `camera_mode`: `"game_camera"` (main), `"free_3d"` / `"orbit_3d"` (detached_3d), `"free_2d"` / `"follow_2d"` (detached_2d)
- `preset` (3D orbit, Godot `-Z` forward convention): `"front"` (`yaw=180`, camera at `-Z` facing character front), `"back"` (`yaw=0`, camera at `+Z` behind character), `"side_right"` (`yaw=90`, `+X`), `"side_left"` (`yaw=-90`, `-X`), `"top"` (`yaw=0`, `pitch=89.5`), `"three_quarter"` (`yaw=145`, `pitch=28`, front-right), `"low_angle"` (`yaw=155`, `pitch=-6`, front low-angle)
- `target_path` (`string | null`), `target_pos` (`[x,y,z]`), `position` (`[x,y,z]` or `[x,y]`), `rotation_deg`, `look_at`, `yaw_deg`, `pitch_deg` (`-90..90`), `distance` (`>= 0.1`), `offset` (`[x,y,z]`), `follow_target_yaw` (`bool`), `auto_frame` (`bool`: automatic AABB centering/distance in `detached_3d` `orbit_3d`), `auto_frame_margin` (`1.05..3.0`, default `1.35`)
- `projection`: `"perspective"` or `"orthogonal"`, `fov` (`1..179`), `ortho_size` (`>= 0.1`, alias `size`), `near` (`>= 0.001`), `far` (`>= near + 0.1`), `cull_mask` (`int | null`), `zoom` (number or `[zx, zy]`)
- `aspect_preset`: `"landscape_sd"` (`640x360`), `"landscape_md"` (`854x480`), `"landscape_hd"` (`1280x720`), `"portrait_md"` (`540x960`), `"portrait_hd"` (`720x1280`), `"square"` (`720x720`)
- `width`, `height`: clamped to `160..1920`
- `reset` (`bool`): resets config to defaults before applying partial keys

| Method | Params | Result |
| --- | --- | --- |
| `view.capture_once` | `view_override?` (`object`), `jpeg_quality?` (`0.3..0.95`), `capture_sync?` (`"best_effort"` \| `"exact_freeze"`, default `"best_effort"`) | `{ "frame_id", "width", "height", "timestamp_ms", "sim_tick", "requested_sim_tick", "captured_sim_tick", "engine_physics_tick", "physics_tick", "render_frame", "sync_guarantee", "sim_paused", "paused", "physics_interpolation_enabled", "physics_interpolation_fraction", "meta", "jpeg_base64" }`. Immediately returns `-32020` in `--headless`. |
| `view.capture_multi` | `views` (`object[]`, `1..4` view overrides with optional `label`), `jpeg_quality?` (`0.3..0.95`), `freeze_tick?` (`bool`, default `true`) | `{ "frames": object[], "view_count": int, "frozen_tick": bool, "frozen_sim_tick": int, "frozen_physics_tick": int, "sim_paused": bool, "paused": bool, "sync_guarantee": "exact" \| "best_effort" }`. Acquires a `PauseArbiter` freeze lock when `freeze_tick=true` and releases only its own lock after all views render. |
| `view.set_config` | Partial view config object | `{ "ok": true, "peek_active", "agent_view_config", "human_peek_config", "effective_config", "camera_inheritance"?, "canvas_layer_note"? }` |
| `view.set_peek` | Partial view config object | Same shape as `view.set_config`, with `peek_active: true`. Leaves `agent_view_config` intact. |
| `view.clear_peek` | `{}` | Same shape as `view.set_config`, with `peek_active: false`. |
| `scene.reload` | `scene_path?` (safe `res://*.tscn` or `res://*.scn`), `unpause?` (`bool`, default `true`), `wait_frames?` (`0..30`, default `2`) | `{ "ok": true, "reloaded": true, "scene_path", "scene_name", "paused", "physics_tick", "released_inputs" }`. Cancels held inputs before reloading. |

### Input and Time Control

| Method | Params | Result |
| --- | --- | --- |
| `input.list_actions` | `{}` | `{ "game_actions": string[], "builtin_ui_actions": string[] }` |
| `input.send` | `kind` (`action`, `key`, `mouse_move`, `mouse_button`, `mouse_click`, `mouse_drag`, `mouse_wheel`), `mode?` (`press`, `release`, `tap`, `hold`, `double_tap`), `action?`, `key?`, `strength?` (`0..1`), `duration_ticks?` (`1..6000`), `duration_ms?` (`1..120000`), `position?` (`[x,y]`), `norm_pos?` (`[0..1,0..1]`), `world_pos?` (`[x,y,z]` or `[x,y]`), `from?`/`from_norm?`/`from_world?`, `to?`/`to_norm?`/`to_world?`, `delta?` (`[dx,dy]`), `button?` (`left`, `right`, `middle`, `wheel_up`, `wheel_down`, or `1..5`), `warp_mouse?` (`bool`), `wait?` (`bool`, default `true`) | `{ "ok": true, "completed": bool, "cancelled"?: true, "started_tick": int, "ended_tick": int \| null, "active_actions": string[], "resolved_position"?: [x, y] }` |
| `input.run_sequence` | `steps` (array, max `256`; step `type` or alias `kind` is any input kind, `"capture"`, `"burst"` (`frames`/`count`, `every_ticks`/`interval_ticks`, `label`), `"marker"` (`label`), or `"wait"`), `capture_interval_ticks?`, `capture_interval_ms?`, `max_captures?` (`0..16`, default `9`), `pause_after?` (`bool`, default `false`), `auto_resume?` (`bool`, default `false`), `capture_sync?` (`"exact_freeze"` \| `"best_effort"`, default `"best_effort"` for burst/interval, `"exact_freeze"` for explicit capture steps when requested), `record_telemetry?` (`"none"` \| `"on_capture"` \| `"per_tick"`, default `"none"`), `track_nodes?` (`string[]` or `{node_path: string[]}`), `telemetry_interval_ticks?` (`1..600`, default `1`), `max_telemetry_samples?` (`1..600`, default `240`), `include_performance?` (`bool`, default `false`) | `{ "ok": true, "sim_paused": bool, "paused": bool, "sim_tick": int, "started_sim_tick": int, "ended_sim_tick": int, "engine_physics_tick": int, "started_while_paused": bool, "cancelled"?: true, "timeline": object[], "frames": object[], "telemetry_samples"?: object[], "telemetry_truncated"?: bool, "capture_errors"?: object[] }`. Returns `-32042` (`SIM_PAUSED`) if `SceneTree.paused == true` with non-empty steps unless `auto_resume=true`. |
| `input.cancel_all` | `{}` | `{ "released": string[] }`. Releases all held actions, keys, and mouse buttons and cancels active timed tasks/sequences. Also invoked automatically on disconnect. |
| `time.control` | `command`: `"pause"`, `"resume"`, `"set_time_scale"` (`time_scale`: finite `> 0`, clamped `0.05..10.0`), or `"step_ticks"` (`ticks`: int `1..600`, `capture_after?`: bool default `true`) | `{ "sim_paused": bool, "paused": bool, "time_scale": float, "sim_tick": int, "engine_physics_tick": int, "physics_tick": int, "render_frame": int, "always_process_node_count"?: int, "started_sim_tick"?: int, "ended_sim_tick"?: int, "started_tick"?: int, "ended_tick"?: int, "stepped_ticks"?: int, "frame"?: object, "frame_error"?: object }` |

### Telemetry, Physics, Debug, and Logs

| Method | Params | Result |
| --- | --- | --- |
| `telemetry.scene_tree` | `root_path?` (default `"/root"`), `max_depth?` (`0..32`, default `4`), `max_nodes?` (`1..2000`, default `250`), `class_filter?`, `group_filter?` | `{ "root": node \| null, "node_count": int, "truncated": bool }` |
| `telemetry.inspect_node` | `node_path` (`string`, required), `properties?` (`string[] \| null`; supports dotted/indexed paths like `stats.hp`, `legs[0].phase`), `object_depth?` (`0..2`, default `0`: expands nested `Resource`/`RefCounted` objects with cycle guard) | `{ "path", "type", "groups", "properties" }` with Variant-safe JSON serialization (depth cap `6`, collection cap `100`). |
| `telemetry.snapshot` | `include_performance?` (default `true`), `include_custom?` (default `true`), `snapshot_at_physics_end?` (default `true`) | `{ "physics_tick", "timestamp_ms", "performance", "custom_monitors", "custom_providers" }` |
| `telemetry.physics_query` | `space` (`"3d"` or `"2d"`), `query_type` (`"raycast"` / `"sphere"` in 3D, `"raycast"` / `"circle"` in 2D), `origin`, `target?` (raycast), `radius?` (sphere/circle), `collision_mask?` (default `0xFFFFFFFF`), `exclude_paths?`, `collide_with_areas?` (default `false`), `collide_with_bodies?` (default `true`), `max_results?` (`1..64`, default `32`) | `{ "hit": bool, "results": object[] }` executed on the next physics tick. |
| `debug.call_method` | `node_path` (`string`), `method` (`string`), `args?` (`any[]`) | `{ "result": <serialized Variant> }`. Requires `godot_livemcp/security/allow_call_method = true`. Accepts raw JSON or typed dicts with `"__type"` (`Vector2`, `Vector2i`, `Vector3`, `Vector3i`, `Vector4`, `Vector4i`, `Quaternion`, `Color`, `Rect2`, `Rect2i`, `AABB`, `Basis`, `Transform2D`, `Transform3D`, `NodePath`, `StringName`). |
| `logs.get` | `since_id?` (default `0`), `level?` (`"all"`, `"info"`, `"warning"`, `"error"`), `limit?` (`1..500`, default `100`), `contains?` (`string`: case-insensitive substring filter) | `{ "engine_logger": bool, "last_id": int, "entries": object[], "counts": { "info": int, "warning": int, "error": int } }` (ring buffer capacity `500`, backtrace capped at `4` frames / `4096` chars). |

### Server-Initiated Notification

When a Godot 4.5+ `Logger` is active and an authenticated client is open with `can_send_frame() == true`, up to 16 entries per `_process` tick are emitted as JSON-RPC notifications:

```json
{
  "jsonrpc": "2.0",
  "method": "event.log",
  "params": {
    "id": 12,
    "timestamp_ms": 1767103600000,
    "level": "warning",
    "message": "Example warning",
    "function": "_ready",
    "file": "res://demo/main_3d.gd",
    "line": 22,
    "backtrace": "..."
  }
}
```

## 4. Error Codes

Standard JSON-RPC 2.0 codes:

| Code | Meaning | Source |
| --- | --- | --- |
| `-32700` | Parse error (invalid JSON-RPC payload) | `ws_server.gd` |
| `-32600` | Invalid request (for example calling `auth` after authenticating) | `ws_server.gd` |
| `-32601` | Method not found | `ws_server.gd` |
| `-32602` | Invalid params | `ws_server.gd`, `log_capture.gd` |

Addon application codes:

| Code | `data.code` | Source | Meaning |
| --- | --- | --- | --- |
| `-32001` | `AUTH_REQUIRED` / `AUTH_FAILED` | `ws_server.gd` | Missing or invalid first-frame `auth` request or token. |
| `-32010` | `SESSION_BUSY` | `ws_server.gd` | Another client is connected and `force_takeover` is `false`. `data` includes `connected_client_name`. |
| `-32011` | `PROTOCOL_VERSION_MISMATCH` | `ws_server.gd` | `protocol_version` is not integer `1`. |
| `-32020` | `HEADLESS_RENDERING_UNAVAILABLE` | `view_rig.gd` | Capture requested while running with `--headless`. |
| `-32021` | `CAPTURE_FAILED` | `view_rig.gd` | Readback timeout, SubViewport unavailable, or JPEG encode failure. |
| `-32022` | `INVALID_VIEW_CONFIG` | `view_rig.gd` | Invalid `view_source`, `camera_mode`, `preset`, `projection`, `aspect_preset`, or `cull_mask`. |
| `-32030` | `PERMISSION_DENIED` | `input_driver.gd`, `telemetry.gd` | `warp_mouse=true` while `allow_warp_mouse=false`, or `debug.call_method` while `allow_call_method=false`. |
| `-32031` | `INVALID_INPUT` | `input_driver.gd` | Unsupported input kind/mode/button/key/action or invalid sequence step. |
| `-32032` | `INPUT_BUSY` | `input_driver.gd` | Another `input.run_sequence` is already running. |
| `-32040` | `INVALID_TIME_PARAMS` | `time_controller.gd` | Unknown `time.control` command, invalid `time_scale`, or `ticks` outside `1..600`. |
| `-32041` | `TIME_BUSY` / `TIME_STEP_CANCELLED` | `time_controller.gd` | Concurrent `step_ticks` request, or active step cancelled by `pause`/`resume`. |
| `-32042` | `SIM_PAUSED` | `input_driver.gd` | `input.run_sequence` called with non-empty steps while `SceneTree.paused == true` and `auto_resume == false`. |
| `-32050` | `NODE_NOT_FOUND` | `telemetry.gd` | Target `node_path` or `root_path` does not exist. |
| `-32051` | `METHOD_NOT_FOUND` | `telemetry.gd` | Target node does not implement the requested method. |
| `-32052` | `INVALID_TELEMETRY_PARAMS` | `telemetry.gd` | Invalid telemetry, node inspection, physics query, or method argument params. |
| `-32053` | `PHYSICS_UNAVAILABLE` | `telemetry.gd` | SceneTree or 3D/2D `direct_space_state` is unavailable. |

## 5. `GAV1` Binary Frame Layout

Live stream frames are transmitted as WebSocket binary messages using the little-endian `GAV1` format (`struct.Struct("<4sIQQHHI")`, fixed **32-byte header**):

| Byte Offset | Size | Struct Type | Field | Description |
| --- | --- | --- | --- | --- |
| `0..3` | 4 | `4s` | `magic` | ASCII `"GAV1"` (`0x47 0x41 0x56 0x31`). |
| `4..7` | 4 | `u32` | `frame_id` | Monotonic frame counter (wrapped to 32-bit unsigned). |
| `8..15` | 8 | `u64` | `timestamp_ms` | Unix epoch timestamp in milliseconds. |
| `16..23` | 8 | `u64` | `physics_tick` | `Engine.get_physics_frames()` at capture time. |
| `24..25` | 2 | `u16` | `width` | Encoded JPEG width in pixels (`0..65535`). |
| `26..27` | 2 | `u16` | `height` | Encoded JPEG height in pixels (`0..65535`). |
| `28..31` | 4 | `u32` | `meta_len` | UTF-8 JSON metadata length in bytes (`<= 1048576`). |
| `32 .. 32+meta_len-1` | `meta_len` | UTF-8 JSON | `meta` | JSON object containing frame metadata. |
| `32+meta_len .. end` | `>= 1` | bytes | `jpeg_bytes` | Raw JPEG image payload. |

Safety limits enforced by `protocol.py`:

- `MAX_META_BYTES = 1048576` (1 MiB)
- `MAX_FRAME_BYTES = 16777216` (16 MiB)
- Invalid magic, short header, oversized metadata/frame, missing JPEG bytes, invalid UTF-8, or non-object JSON metadata all raise `ProtocolError`.

Typical `meta` object fields generated by `view_rig.gd`:

`view_source`, `camera_mode`, `preset`, `aspect_preset`, `width`, `height`, `fps_actual`, `sim_paused`, `paused`, `sim_tick`, `render_frame`, `sync_guarantee`, `physics_interpolation_enabled`, `physics_interpolation_fraction`, `time_scale`, `active_actions`, `camera_pose`, `window_minimized`, `peek_active`, and (for `detached_2d`) `canvas_layer_note`.

### `GAV2` Binary RPC Frame Layout

When the client negotiates `"supports_binary_rpc_frames": true` in `auth`, agent capture RPCs (`view.capture_once`, `view.capture_multi`, `time.control("step_ticks", capture_after=true)`, `input.run_sequence`) transmit raw JPEG bytes as `GAV2` WebSocket binary packets (`struct.Struct("<4sIIQQHHI")`, fixed **36-byte header**) immediately before sending the compact JSON-RPC result (which references `"binary_frame_slot": <slot_index>` instead of inlining `jpeg_base64`):

| Byte Offset | Size | Struct Type | Field | Description |
| --- | --- | --- | --- | --- |
| `0..3` | 4 | `4s` | `magic` | ASCII `"GAV2"` (`0x47 0x41 0x56 0x32`). |
| `4..7` | 4 | `u32` | `req_id` | Integer JSON-RPC request ID this frame belongs to. |
| `8..11` | 4 | `u32` | `slot_index` | 0-based frame slot index within the RPC response. |
| `12..19` | 8 | `u64` | `timestamp_ms` | Unix epoch timestamp in milliseconds. |
| `20..27` | 8 | `u64` | `physics_tick` | Engine physics tick. |
| `28..29` | 2 | `u16` | `width` | Encoded JPEG width in pixels. |
| `30..31` | 2 | `u16` | `height` | Encoded JPEG height in pixels. |
| `32..35` | 4 | `u32` | `meta_len` | Optional UTF-8 JSON metadata length (`0..1048576`). |
| `36 .. 36+meta_len-1` | `meta_len` | UTF-8 JSON | `meta` | Optional JSON object (empty when `meta_len == 0`). |
| `36+meta_len .. end` | `>= 1` | bytes | `jpeg_bytes` | Raw JPEG payload (no base64). |

## 6. Companion Live Web Server API

The companion server (`web_server.py`) binds strictly to `127.0.0.1` (default port `8765`, ephemeral `0` fallback on collision) and generates a fresh 64-character hex `viewer_token` per process.

### Host, Origin, and Auth Enforcement

- Every endpoint checks `Host` against `{"127.0.0.1:<port>", "localhost:<port>"}` and (when present) `Origin` against `{"http://127.0.0.1:<port>", "http://localhost:<port>"}`. Mismatches return HTTP `403`.
- Protected HTTP endpoints accept either `Authorization: Bearer <viewer_token>` or `?token=<viewer_token>`, compared with `hmac.compare_digest`. Failures return HTTP `401`.
- Static assets set `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`.

### HTTP Endpoints

| Endpoint | Method | Auth | Description |
| --- | --- | --- | --- |
| `/` | `GET` | Host/Origin | Serves `viewer/index.html`. |
| `/{asset_path}` | `GET` | Host/Origin | Serves files strictly confined inside `viewer/` (`tokens.json`, `tokens.css`, `styles.css`, `app.js`). Traversal returns `403`. |
| `/api/snapshot` | `GET` | Required | Returns the latest buffered JPEG (or triggers `view.capture_once`) as `image/jpeg` with `X-Frame-Id`. Returns `404` when disconnected with an empty buffer, `503` on capture failure. |
| `/api/clip` | `POST` | Required | JSON body `{ "format": "webp" \| "gif", "fps": 1..30, "seconds": 0.1..clip_max_seconds, "use_recording": bool }`. Encodes buffered or recorded frames with Pillow (no ffmpeg) and returns `image/webp` or `image/gif` with `X-Clip-Frames` and `Content-Disposition: attachment; filename="godot-clip.<fmt>"`. |
| `/stream.mjpg` | `GET` | Required unless `--public-mjpg` | Multipart MJPEG stream (`multipart/x-mixed-replace; boundary=frame`) with drop-oldest queue size `2`. |
| `/ws/viewer` | `GET` (WS) | Required | Authenticated bidirectional viewer WebSocket (see below). |

### `/ws/viewer` Authentication and Messages

Authentication succeeds via:
1. `Authorization: Bearer <viewer_token>` header, or
2. `?token=<viewer_token>` query parameter, or
3. First-frame JSON text message `{"type": "auth", "token": "<viewer_token>"}` within `2.0` seconds (failure closes with WebSocket code `4001`).

On auth success, the server sends:

```json
{
  "type": "auth_ok",
  "connected": true,
  "headless": false,
  "project_name": "Godot LiveMCP Demo",
  "renderer": "gl_compatibility",
  "godot_version": "4.7.2.stable",
  "paused": false,
  "peek_active": false,
  "stream_fps": 30,
  "recording": false,
  "clip_fps": 10,
  "clip_max_seconds": 10,
  "activity": [],
  "logs": [],
  "telemetry": null
}
```

Inbound client JSON messages (`type`):

| `type` | Additional Fields | Behavior |
| --- | --- | --- |
| `ping` | none | Replies `{"type": "pong"}`. |
| `camera_peek` | `config` (`object`) | Calls `view.set_peek`, marks `PauseGate.peek_active = true`, broadcasts `event.viewer_status`. |
| `return_to_agent_view` | none | Calls `view.clear_peek`, sets `PauseGate.peek_active = false`, broadcasts `event.viewer_status`. |
| `pause_agent` | none | Pauses `PauseGate`, calls `input.cancel_all`, broadcasts `event.viewer_status`. |
| `resume_agent` | none | Resumes `PauseGate`, broadcasts `event.viewer_status`. |
| `record_start` | none | Clears recording buffer and begins capturing up to `clip_fps * clip_max_seconds` frames. |
| `record_stop` | none | Stops recording and broadcasts `event.recording_status` with `ready`. |
| `request_telemetry` | none | Queries `telemetry.snapshot` (`snapshot_at_physics_end: false`) and replies with `event.telemetry`. |
| `request_logs` | none | Queries `logs.get` (falling back to process logs + history) and replies with `event.logs_snapshot`. |
| `set_stream_fps` | `fps` (`int`, `1..60`) | Updates live viewer stream FPS, applies `stream.set_enabled(true, fps=...)` when connected, and broadcasts `event.viewer_status` with `stream_fps`. |

Outbound server messages:

- Binary WebSocket frames: raw `GAV1` packets forwarded directly from Godot (per-client drop-oldest queue size `2`).
- Text JSON envelopes: `{"type": "pong"}`, `{"type": "error", "error": "<message>"}`, and `{"type": "event", "event": {"method": "<name>", "params": { ... }}}` for:
  - `event.session_info`
  - `event.connection_status`
  - `event.viewer_status`
  - `event.activity`
  - `event.telemetry`
  - `event.log`
  - `event.logs_snapshot`
  - `event.recording_status`

When the last `/ws/viewer` and `/stream.mjpg` client disconnects, the companion sends `stream.set_enabled(false)` to Godot so idle capture drops back to `0` FPS.

## Telemetry and Renderer Enhancements (Stage 3)

- `telemetry.snapshot` accepts optional `track_nodes` (array of node paths or map of `node_path -> property[]`). Default node extractors cover `RigidBody3D/2D`, `CharacterBody3D/2D`, `Area3D/2D`, `AnimationPlayer`, `AnimationTree`, `Node3D/2D`, and `Control`. Missing nodes and missing properties are reported explicitly in `missing_nodes` and `missing_properties` (never silently dropped).
- `telemetry.inspect_node` reports unresolved requested properties in `missing_properties` and supports a strict allowlist of read-only getters (`is_on_floor`, `is_on_wall`, `is_on_ceiling`, `is_playing`, `get_current_node`, `get_slide_collision_count`, `get_real_velocity`, `get_floor_normal`, `get_overlapping_bodies`, `get_overlapping_areas`).
- `input.run_sequence` accepts `include_custom` (default `true`) and `telemetry_diff_mode` (`"full"` or `"delta"`). In `"delta"` mode, sample 0 is a full baseline and subsequent per-tick samples emit only clock fields plus changed keys.
- `view.capture_once` and detached streams report `meta.readback_mode` (`"rd_async"` or `"sync_texture"`), support `B8G8R8A8` / HDR-linear async readbacks on Forward+ and Mobile, and use cadence-driven `SubViewport.UPDATE_ONCE` (reporting `subviewport_renders` in `stream.set_enabled`).

## Agent Ergonomics and Reproducible Experiments (Stage 4)

- `agent.observe` (exposed via `godot_observe`): composite single-tick observation acquiring a `PauseArbiter` freeze lock (`capture_sync="exact_freeze"` by default) so optional frame(s), `telemetry`, `track_nodes`, `logs`, and `physics_queries[]` all correspond to the same frozen `sim_tick`.
- `telemetry.scene_tree` accepts `compact` (`bool`, default `true` in MCP `godot_scene_tree`) to omit empty `groups`, empty `children`, and `visible: null`.
- `telemetry.inspect_node` accepts `scope` (`"script"` | `"transform"` | `"all"`, default `"script"`), keeping default node inspection compact by excluding engine editor properties unless `scope="all"`.
- `view.set_config` returns `camera_pose` and `auto_frame_bounds` (when `auto_frame` was computed); `godot_set_view` also accepts `capture=true` to configure and capture in one call.
- `input.run_sequence` splits execution across `_PrePhysicsInputNode` (`process_physics_priority = -500`, `PROCESS_MODE_PAUSABLE`) for input injection and `AgentBridge._physics_process` (`+1000`) for captures/telemetry so `at_tick: 0` and `at_tick: K` share identical 0-tick phase relative to game `_physics_process()`. Tick-scheduled steps sort strictly by `(at_tick, orig_index, sub_index)`. `release_inputs_after` (default `true`) guarantees all sequence-pressed actions/keys/mouse buttons are released on completion.
- `scene.reload` accepts `seed`, `reset_time_scale` (default `true`), and `wait_physics_ticks` (default `1`), verifies scene replacement via `instance_id`, invokes global `seed()` plus `set_agent_seed(seed)` on nodes in group `agent_reproducible`, and refreshes detached camera inheritance.
- Reproducibility boundaries: the bridge guarantees deterministic input tick ordering, input cleanup, RNG seeding hooks, and `time_scale` reset; arbitrary Godot projects can still diverge across runs if game code uses unseeded local `RandomNumberGenerator`, wall-clock time, variable-FPS `_process(delta)` gameplay logic, multithreaded physics nondeterminism, or external I/O.

## Smart Cameras and Motion Analysis (Stage 5)

- `view.set_config` / `view_override` support `avoid_occlusion` (`"off"` | `"pull_in"` | `"reposition"`), `forward_axis` (`"-z"` | `"+z"` | `"+x"` | `"-x"` | `"velocity"`), `forward_yaw_offset_deg`, `yaw_source_path`, `target_bone` (`Skeleton3D` bone pose anchor), `exclude_particles` (default `true`), 3D `auto_frame` up to 1024 nodes with 8-corner perspective/orthogonal projection (`bounds_truncated`, `visited_nodes`), 2D `auto_frame` (`Sprite2D`/`Control`/`CollisionShape2D`/`Polygon2D`), and automatic camera inheritance refresh on scene changes.
- `camera_pose` reports `occluded`, `occluder_path`, `occluder_distance`, `adjusted`, and `adjusted_from_preset` (when repositioned).
- `view.capture_burst` executes multi-frame bursts (2..16 frames) in a single Godot RPC with `interval_ticks` or `interval_ms`, optional `track_nodes`, and `capture_sync` (`"exact_freeze"` | `"best_effort"`), transmitting frames as `GAV2` binary packets.
- Companion `SequenceFrameCache` retains full-resolution frames from the latest `godot_run_sequence` / `godot_capture_burst`, accessible via `godot_look(from_last_sequence_frame=idx)` (zero Godot RPCs) and `godot_look(export_clip={"format": "webp"|"gif", "fps": 10, "path": "..."})`. Contact sheets stamp readable timestamps (`t=<sim_tick> +<dt>s`) on every tile.

## Declarative Event Watchpoints (Stage 6)

- `input.run_sequence` / `godot_run_sequence` accepts optional `stop_on` (single condition dict, array of conditions, or composite `{"mode": "any"|"all", "conditions": [...], "pause_on_trigger": true, "capture_on_trigger": true, "pre_trigger_frames": 0..4, "post_trigger_ticks": 0..10}`).
- Supported declarative condition types (zero `eval` / `Expression.execute`):
  - `property_changed` (`node_path`, `property`, optional `min_delta`)
  - `property_threshold` (`node_path`, `property`, `op`: `<` | `<=` | `>` | `>=` | `==` | `!=` | `is_nan`, `value`)
  - `node_added` / `node_removed` (optional `node_path`, `parent_path`, `name_pattern`, `class_name`, `group`)
  - `log_event` (optional `level`: `all` | `info` | `warning` | `error`, optional `contains`)
  - `signal_emitted` (`node_path`, `signal_name`, optional `args_match`)
  - `physics_state` (`node_path`, `condition`: `left_floor` | `landed` | `wall_hit` | `ceiling_hit` | `entered_area` | `exited_area` | `speed_gt` | `sleeping_changed`, optional `threshold`)
- Forbidden keys (`eval`, `expression`, `code`, `script`, `exec`) or invalid conditions return `-32043` (`INVALID_WATCHPOINT`); targeting `/root/GodotLiveMCP` returns `-32030` (`PERMISSION_DENIED`).
- On trigger, sequence inputs are released immediately, all signal/tree subscriptions are disconnected cleanly, simulation pauses at the exact post-physics-step boundary when `pause_on_trigger=true`, and the response includes `triggered`, `triggered_watchpoint`, `trigger_telemetry`, `trigger_logs`, and optional pre/trigger/post frames.
