# Godot LiveMCP Addon

Godot LiveMCP is a pure GDScript runtime bridge addon for Godot 4.4+ that lets MCP-compatible AI assistants see, control, inspect, and debug a running game over an authenticated localhost WebSocket, alongside a human-facing Live Web Viewer.

## Key Features

- **Main and detached camera vision**: capture the live main viewport or spin up detached `SubViewport` rigs (`detached_3d` free/orbit with Godot `-Z` presets and `auto_frame` AABB framing, `detached_2d` free/follow), plus same-tick multi-view contact sheets and 16:9, 9:16 portrait, and 1:1 square presets.
- **Tick-accurate input, scene reload, and sequences**: inject `InputMap` actions, keys, and resolution-independent mouse events (pixels, `norm_pos`, or camera-projected `world_pos`), safely reload/switch `res://` scenes, and run multi-step sequences with `burst`/`marker` steps, `pause_after`, `track_nodes`, and synchronized telemetry.
- **Time control**: pause, resume, adjust `Engine.time_scale` (`0.05` to `10.0`), or step deterministic physics ticks (`1` to `600`).
- **Live telemetry and physics**: inspect bounded SceneTree snapshots, Variant-safe node properties (with `object_depth` 0..2 and dotted/indexed path expressions), `Performance` monitors, custom `"agent_telemetry"` providers, and 3D/2D raycast or sphere/circle overlap queries.
- **Structured engine logs**: dynamically loads Godot 4.5+ `Logger` and `ScriptBacktrace` APIs with substring search and per-level counts (falling back cleanly to stdout/stderr process logs on Godot 4.4).
- **Editor bottom-panel dock**: view active session PID, port, and connected MCP client, copy MCP client JSON config, open the Live Web Viewer, and toggle opt-in security flags.
- **Release export safety**: keeps a tiny inert `bridge_entry.gd` stub in Release builds and automatically strips every other addon script during non-debug exports.

## Requirements

- Godot Engine **4.4+** (validated on `4.7.2.stable` GL Compatibility)
- Python **3.12+** with `uv` / `uvx` to run the companion MCP server (`godot-livemcp`)

## Installation

1. Copy `addons/godot_livemcp/` into your Godot project's `addons/godot_livemcp/` directory (or install it from the Godot Asset Library).
2. Open the project in Godot and navigate to **Project > Project Settings > Plugins**.
3. Enable **Godot LiveMCP**.
4. Enabling the plugin automatically registers:
   - Autoload singleton `GodotLiveMCP` pointing to `res://addons/godot_livemcp/runtime/bridge_entry.gd`
   - Bottom panel tab **LiveMCP**
   - Release export stripper plugin (`export_stripper.gd`)
   - Project settings under `godot_livemcp/`

## Quickstart

1. Configure your MCP client (Antigravity, Claude Code, Cursor, or Windsurf) to launch the companion server (directly from GitHub before PyPI release, or with `"args": ["godot-livemcp"]` once published to PyPI):

   ```json
   {
     "mcpServers": {
       "godot-livemcp": {
         "command": "uvx",
         "args": [
           "--from",
           "git+https://github.com/Nionk/Godot-LiveMCP.git",
           "godot-livemcp"
         ]
       }
     }
   }
   ```

   You can also copy the standard PyPI JSON snippet directly from the **Copy MCP Config** button in the **LiveMCP** editor dock.

2. Run your game from Godot with **F5** (or ask your AI client to call `godot_launch` with your project path).
3. In your AI client, call `godot_list_sessions` and `godot_connect` to attach to the running F5 session, or open the Live Web Viewer via `godot_open_viewer` or the **Open Web Viewer** button in the dock.

## Zero-Coupling Telemetry Hook

Game scripts can expose custom telemetry without referencing any addon class or script. Add the node to the `"agent_telemetry"` group and implement `get_agent_telemetry()`:

```gdscript
extends CharacterBody3D

var stamina: float = 100.0

func _ready() -> void:
    add_to_group("agent_telemetry")

func get_agent_telemetry() -> Dictionary:
    return {
        "position": global_position,
        "velocity": velocity,
        "on_floor": is_on_floor(),
        "stamina": stamina,
    }
```

Alternatively, if you want to register a provider dynamically in debug builds without modifying scene groups, call `GodotLiveMCP.register_telemetry("key", callable)`. In Release builds that call is a zero-cost no-op.

## Project Settings and Defaults

All settings are registered under **Project > Project Settings > Godot Livemcp**:

| Setting | Type | Default | Description |
| --- | --- | --- | --- |
| `godot_livemcp/network/port` | `int` | `18765` | Preferred `127.0.0.1` WebSocket port (falls back to ephemeral port if busy). |
| `godot_livemcp/network/auto_start_in_debug` | `bool` | `true` | Starts the runtime bridge automatically in debug builds. |
| `godot_livemcp/security/allow_call_method` | `bool` | `false` | Allows `debug.call_method` RPC calls. Keep `false` unless explicitly needed. |
| `godot_livemcp/security/allow_warp_mouse` | `bool` | `false` | Allows OS cursor warping via `Input.warp_mouse`. |
| `godot_livemcp/capture/default_fps` | `int` | `30` | Default viewer stream FPS (`1` to `60`). |
| `godot_livemcp/capture/stream_max_width` | `int` | `960` | Maximum width in pixels for live `main` viewport streaming (`0` keeps native resolution; manual `godot_look` is unaffected). |
| `godot_livemcp/capture/default_jpeg_quality` | `float` | `0.75` | Default JPEG quality (`0.3` to `0.95`). |
| `godot_livemcp/capture/force_draw_when_unfocused` | `bool` | `false` | Forces viewport draw when unfocused so captures keep updating. |

## Security Defaults

- The runtime WebSocket server binds strictly to `127.0.0.1` (never `0.0.0.0`).
- Every client must authenticate on its first message using a JSON-RPC 2.0 `auth` request carrying the per-session random 32-byte hex token within `2.0` seconds, or the socket is closed with code `4001`.
- Mutating debug actions `allow_call_method` and `allow_warp_mouse` default to `false`.
- Held virtual inputs are automatically released on client disconnect or `input.cancel_all`.
- Set environment variable `GODOT_LIVEMCP_DISABLE=1` to keep the bridge disabled for a specific debug run.

## Release Export Safety

When exporting without the `"debug"` feature tag (standard Release export):

- `export_stripper.gd` skips every file under `res://addons/godot_livemcp/` except `runtime/bridge_entry.gd` (and `runtime/bridge_entry.gd.uid`).
- `bridge_entry.gd` detects `not OS.is_debug_build()`, disables all `_process`, `_physics_process`, and input callbacks, and returns `false` from `is_active()`.
- Helper methods (`register_telemetry`, `unregister_telemetry`, `get_virtual_mouse_position`) become safe no-ops, keeping Release exports clean and free of runtime overhead.

## Headless Mode

When launched with `--headless`, the bridge starts normally for telemetry, physics queries, scene tree inspection, input, and time control. Viewport capture RPCs immediately return error code `-32020` (`HEADLESS_RENDERING_UNAVAILABLE`) without stalling on `RenderingServer.frame_post_draw`.

## License

MIT License. Copyright (c) 2026 Nionk. See `LICENSE` in this directory for the full license text.
