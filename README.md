# Godot LiveMCP

Godot LiveMCP is a live visual runtime MCP bridge and companion web viewer for Godot 4.4+. It lets AI coding assistants launch or attach to a running Godot game, capture main or detached 3D/2D camera views, inject tick-accurate inputs, control physics time, query the live SceneTree and physics worlds, read structured Godot 4.5+ engine logs, and collaborate safely with a human using a localhost Live Web Viewer.

## Architecture

```text
AI MCP Client (Antigravity / Claude Code / Cursor / Windsurf)
    |
    | MCP (stdio or streamable-http)
    v
Python Companion Server (`godot-livemcp` via `uvx`)
    |-- MCPServer (19 tools, zero stdout pollution in stdio mode)
    |-- FrameRingBuffer + Pillow contact-sheet / WebP / GIF exporter (no ffmpeg)
    |-- PauseGate (human Soft Pause / Take-Over independent from Camera Peek)
    |-- Embedded Live Web Viewer (`aiohttp` on 127.0.0.1:8765, ephemeral fallback)
    |
    | Authenticated WebSocket on 127.0.0.1:<port>
    | JSON-RPC 2.0 text + GAV1/GAV2 little-endian binary JPEG frames
    v
Godot 4.4+ Runtime Bridge Addon (`addons/godot_livemcp`)
    |-- bridge_entry.gd (tiny inert Release stub; dynamically loads bridge in debug)
    |-- agent_bridge.gd (PROCESS_MODE_ALWAYS coordinator, SimClock, PrePhysicsGate)
    |-- ws_server.gd (auth handshake + rate-limit, 16 MiB outbound, immediate poll flush)
    |-- session_discovery.gd (atomic PID session manifest writer)
    |-- view_rig.gd (main + detached 3D/2D SubViewport, dual Agent/Peek configs)
    |-- input_driver.gd (tick-accurate actions, keys, 3-tier mouse, sequences)
    |-- time_controller.gd (pause, resume, time_scale, deterministic step_ticks)
    |-- telemetry.gd (SceneTree, Variant inspector, physics queries, providers)
    |-- log_capture.gd (dynamic Godot 4.5+ Logger + ScriptBacktrace)
    |-- editor/dock.gd (LiveMCP bottom-panel status dock)
    |-- export_stripper.gd (strips everything except bridge_entry.gd in Release)
```

## Quickstart

### 1. Install and enable the Godot addon

1. Copy `addons/godot_livemcp/` into your Godot 4.4+ project (or install **Godot LiveMCP** from the Godot Asset Library).
2. Enable **Godot LiveMCP** in **Project > Project Settings > Plugins**.
3. The plugin registers the `GodotLiveMCP` autoload singleton, the **LiveMCP** bottom-panel dock, the Release export stripper, and `godot_livemcp/*` project settings.

### 2. Configure your MCP client

For fastest startup (`< 1-2 s` per session; avoids `20-40 s` cold `uvx --from git+...` git fetch/build overhead), install once with `uv tool install`:

```powershell
uv tool install git+https://github.com/Nionk/Godot-LiveMCP.git
```

Then register `"command": "godot-livemcp"` in your MCP config. Alternatively, run directly via `uvx` without pre-installing:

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

Once published to PyPI, `"args": ["godot-livemcp"]` also works. See [docs/clients.md](docs/clients.md) for copy-paste configs for Antigravity, Claude Code, Cursor, and Windsurf, plus local repository development setup, CLI flags, and `GODOT_BIN`.

The MCP server automatically sends built-in `instructions` during `initialize` so connected AI agents immediately know the workflow and Soft Pause rules. For deeper agent recipes and a drop-in Agent Skill, see [docs/agent-guide.md](docs/agent-guide.md) and [docs/skills/godot-livemcp/SKILL.md](docs/skills/godot-livemcp/SKILL.md).

### 3. Launch or attach

- **Managed launch (`godot_launch`)**: ask your assistant to call `godot_launch` with your project path. The companion finds Godot 4.4+ (via `godot_path`, `GODOT_BIN`, cached config, `PATH`, or OS install paths), launches it with a fresh per-launch token on an ephemeral port, waits for the session manifest, and authenticates automatically.
- **F5 editor attach (`godot_list_sessions` + `godot_connect`)**: press **F5** in the Godot Editor, then ask your assistant to call `godot_list_sessions` and `godot_connect`. Auth tokens are never returned in MCP tool outputs.
- **Open the Live Web Viewer (`godot_open_viewer`)**: opens the authenticated localhost viewer (`http://127.0.0.1:8765/?token=...`) in a Chromium app window (or default browser), or click **Open Web Viewer** in the **LiveMCP** editor dock.

## MCP Tools (19 Total)

### Session, Scene, and Viewer (6)

| Tool | Purpose |
| --- | --- |
| `godot_launch` | Launch a Godot 4.4+ project (optional scene, `godot_path`, `headless`, `extra_args`) and authenticate the live bridge. |
| `godot_list_sessions` | List live local Godot LiveMCP session manifests (with dead PIDs pruned and auth tokens stripped). |
| `godot_connect` | Attach to a running session (such as an editor F5 run) by `project_path`, `pid`, or `port` with optional `force_takeover`. |
| `godot_stop` | Disconnect from an F5 session or stop a managed launched Godot instance (`force_kill` option). |
| `godot_reload_scene` | Reload the current scene (or switch to a safe `res://*.tscn` / `.scn` scene) and cancel held inputs for repeatable A/B tests. Blocked while paused by the user. |
| `godot_open_viewer` | Open the authenticated Live Web Viewer in a local browser window. |

### Vision and Camera Rig (3)

| Tool | Purpose |
| --- | --- |
| `godot_set_view` | Configure `view_source` (`main`, `detached_3d`, `detached_2d`), `camera_mode`, orbit `preset` (Godot `-Z` forward: `front` faces `-Z`, `back` sits behind at `+Z`), pose, `auto_frame` + `auto_frame_margin` (automatic AABB framing for `detached_3d`), projection (`perspective`/`orthogonal`), FOV/ortho size, zoom, and aspect preset (`landscape_sd`, `landscape_md`, `landscape_hd`, `portrait_md`, `portrait_hd`, `square`). |
| `godot_look` | Capture a single JPEG frame, or `1..4` `views` on the same frozen tick (`freeze_tick=true`) stitched into one labeled contact sheet, returning `ImageContent` plus metadata JSON. |
| `godot_capture_burst` | Capture `2..9` frames spaced by `interval_ms` and return a labeled Pillow-stitched JPEG contact sheet plus metadata. |

### Input and Time Control (4)

| Tool | Purpose |
| --- | --- |
| `godot_list_actions` | List project `game_actions` separately from built-in `ui_*` actions. |
| `godot_input` | Inject tick-accurate `action`, `key`, `mouse_move`, `mouse_button`, `mouse_click`, `mouse_drag`, or `mouse_wheel` events with `press`, `release`, `tap`, `hold`, or `double_tap` modes and pixel, normalized (`norm_pos`), or projected world (`world_pos`) mouse coordinates. Blocked while paused by the user. |
| `godot_run_sequence` | Execute an ordered multi-step input sequence with typed step schema (`type` or alias `kind`, including `capture`, `burst`, `marker`, `wait`), up to `16` contact-sheet captures (auto-capped sheet width), `pause_after` freeze on the final tick, `track_nodes`, and synchronized `record_telemetry` (`none`, `on_capture`, `per_tick`). Blocked while paused by the user. |
| `godot_time_control` | Run `pause`, `resume`, `set_time_scale` (`0.05..10.0`), or deterministic `step_ticks` (`1..600`, optional `capture_after`). Blocked while paused by the user. |

### Telemetry, SceneTree, Physics, and Logs (6)

| Tool | Purpose |
| --- | --- |
| `godot_scene_tree` | Return a bounded, filterable SceneTree snapshot (`root_path`, `max_depth`, `class_filter`, `group_filter`, `max_nodes`). |
| `godot_inspect_node` | Inspect a live node's properties using Variant-safe JSON serialization, optional `object_depth` (`0..2` with circular-ref guard for `Resource`/`RefCounted`), and read-only dotted/indexed paths (`stats.hp`, `legs[0].phase`). |
| `godot_telemetry` | Collect `Performance` monitors, custom monitors, registered `GodotLiveMCP.register_telemetry` callbacks, and `"agent_telemetry"` group providers (optionally aligned at physics tick end). |
| `godot_physics_query` | Run a 3D (`raycast`/`sphere`) or 2D (`raycast`/`circle`) physics query on the next physics tick with mask, exclusion paths, area/body toggles, and bounded results. |
| `godot_call_method` | Invoke a method on a live node with Variant argument coercion. Requires `godot_livemcp/security/allow_call_method = true` and unpaused agent state. |
| `godot_logs` | Read structured Godot 4.5+ `Logger` entries (`since_id`, `level`, `contains`, `limit`) with per-level `counts` (`info`, `warning`, `error`) and automatic fallback to captured process stdout/stderr on Godot 4.4. |

## Live Web Viewer

The companion serves a zero-build, token-driven dark studio viewer from `server/src/godot_livemcp/viewer/`:

- **Real-time GAV1 viewport stage**: displays binary JPEG frames over `/ws/viewer` (up to 60 FPS with 15/30/60 selector and 2-slot pipelined encoding) with resolution, source mode, actual FPS, active held-input keycaps, and empty/headless status states.
- **Camera Peek (non-destructive)**: switch between Main, Detached 3D (with orbit presets, drag-to-orbit, and scroll-to-zoom), Detached 2D, and 16:9 / 9:16 / 1:1 aspect ratios without altering the AI agent's own camera configuration. Return anytime with **Return to Agent View**.
- **Soft Pause / Take-Over**: clicking **Pause Agent** immediately sends `input.cancel_all` to release held virtual inputs and blocks mutating MCP tools (`godot_input`, `godot_run_sequence`, `godot_time_control`, `godot_call_method`) while keeping read-only inspection active.
- **Snapshots and clips (no ffmpeg)**: download the latest JPEG via `/api/snapshot` or record and export animated WebP/GIF clips via Pillow through `/api/clip`.
- **Inspector drawer**: live tabs for Agent Activity (recent MCP calls with timing and status), Runtime Telemetry (engine metrics, custom `"agent_telemetry"` providers, stream metadata), and Engine Logs (custom accessible ARIA listbox level filter and clipboard copy).

## Security and Release Safety

- **Localhost binding only**: both Godot's WebSocket server (`18765` default) and the Live Web Viewer (`8765` default) bind strictly to `127.0.0.1`, falling back to ephemeral port `0` on collision.
- **Mandatory authentication**: Godot requires a JSON-RPC `auth` first frame with the random 32-byte hex session token within `2.0` seconds (WS close `4001` on failure). The viewer requires its per-process `viewer_token` and validates `Host` and `Origin` headers (`403` on mismatch). `/stream.mjpg` requires auth unless `--public-mjpg` is explicitly passed.
- **Safe defaults**: `godot_livemcp/security/allow_call_method` and `godot_livemcp/security/allow_warp_mouse` both default to `false`.
- **Stuck-input protection**: disconnecting from Godot or pausing the agent triggers `input.cancel_all` to release every tracked action, key, and mouse button.
- **Clean Release exports**: `export_stripper.gd` omits every addon file except `runtime/bridge_entry.gd` (and `.uid`) when `"debug"` is absent from export features. `bridge_entry.gd` disables all processing and acts as a zero-CPU inert stub.

## Documentation

- [MCP Client Setup and CLI Guide](docs/clients.md): copy-paste configs (GitHub `uvx`, PyPI `uvx`, and local clone) for Antigravity, Claude Code, Cursor, and Windsurf, CLI flags, and `GODOT_BIN` discovery.
- [Agent Playbook](docs/agent-guide.md): operational guide and JSON recipes for AI agents (continuous movement, 3D/2D camera zoom, 9:16 checks, deterministic `step_ticks`, `paused_by_user` protocol, and `CLAUDE.md`/`GEMINI.md` snippet).
- [Drop-in Agent Skill](docs/skills/godot-livemcp/SKILL.md): ready-to-copy `SKILL.md` for Antigravity and Claude Code skill directories.
- [Wire Protocol Specification](docs/protocol.md): session discovery manifest schema, WebSocket auth handshake, all JSON-RPC 2.0 methods and error codes, `GAV1`/`GAV2` binary frame layout, and Companion Web Server HTTP/WS API.
- [Addon README](addons/godot_livemcp/README.md): standalone guide packaged inside the Godot Asset Library archive.

## Local Development and Verification

Prerequisites: Python 3.12+, `uv`, Godot 4.4+ (set `GODOT_BIN` if not auto-detected).

```powershell
# Install dependencies (including pytest, pytest-asyncio, playwright)
uv sync --extra dev

# Run the full test suite (unit, Godot runtime integration, viewer UI, packaging)
uv run pytest -v

# Build and validate the Godot Asset Library archive (no stray dist/ artifact)
uv run python scripts/package_addon.py --verify-only

# Build a clean addon zip in dist/godot-livemcp-addon-v0.2.0.zip
uv run python scripts/package_addon.py

# Build the Python wheel (includes viewer static assets)
uv build --wheel
```

The repository root contains a Godot demo project (`project.godot`, `demo/main_3d.tscn`, `demo/main_2d.tscn`). `.gitattributes` marks everything outside `addons/godot_livemcp/` as `export-ignore`, so `git archive` produces a clean Godot Asset Library zip containing only the addon.

## License

MIT License. Copyright (c) 2026 Nionk. See [addons/godot_livemcp/LICENSE](addons/godot_livemcp/LICENSE).
