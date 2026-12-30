# Godot LiveMCP: System Design Specification (v0.1)

- **Project:** Godot LiveMCP
- **Addon Path / Slug:** `addons/godot_livemcp`
- **Companion Package:** `godot-livemcp` (Python, distributed via `uvx` / PyPI)
- **Author / License:** `Nionk`, MIT License (2026)
- **Repository:** `https://github.com/Nionk/Godot-LiveMCP.git`
- **Target Scope:** Phases 0..3 (Godot Asset Library-ready `v0.1`)
- **Date:** 2026-12-30

---

## 1. Intent and the Why

Existing Godot MCP servers focus on static editor workflows (editing `.tscn`/`.gd` files, starting scenes, or tailing text logs). None of them solve **live visual computer-use in runtime** with human oversight:

1. **Detached visual inspection:** An AI agent debugging movement, physics, animation clipping, camera framing, or mobile aspect ratios needs to look at the running 3D or 2D world from arbitrary angles, projections, and aspect ratios (including vertical `9:16`) without breaking the game's own camera.
2. **Human-in-the-loop observability:** Watching an autonomous agent test a game should feel like a live studio monitor. The developer must see the agent's live view, active inputs, command log, and engine telemetry in real time, and be able to click **Pause / Take-Over** or peek around with the camera at any moment.
3. **Zero-coupling runtime telemetry:** The addon must work out of the box on any Godot 4.4+ game without modifying game code, while allowing complex projects to expose domain-specific physics or gameplay telemetry through a simple convention without importing addon scripts.

Godot LiveMCP bridges this gap as a clean, self-contained **Godot Asset Library** addon paired with a zero-install **Python Companion MCP + Live Web Viewer** server.

---

## 2. Goals, Non-Goals, and Anti-Goals

### Goals (v0.1, Phases 0..3)
- **Pure GDScript addon (`addons/godot_livemcp`):** Compatible with Godot `4.4+` (validated on `4.7.2.stable`), strict typing, zero GDScript warnings, zero external binaries or GDExtensions.
- **Dual connection workflow from Phase 0:** Supports both agent-managed launches (`godot_launch`) and attaching to a game launched manually from the Godot Editor via F5 (`godot_connect` + automatic local session discovery).
- **Universal camera and aspect rig:** `main` (full game viewport with HUD), `detached_3d` (free camera, orbit around node/point, built-in presets), and `detached_2d` (free/follow camera), with on-the-fly resolution and orientation switching including `9:16` portrait.
- **Dual capture pipeline:** Uses `RenderingDevice.texture_get_data_async()` on Forward+/Mobile and throttled `SubViewport` (`UPDATE_ONCE`, 0 FPS when idle) + `WorkerThreadPool` JPEG on GL Compatibility.
- **Tick-accurate input and time control:** `InputMap` actions, key and mouse injection (3-tier mouse model), deterministic multi-step sequences (`godot_run_sequence`), and `godot_time_control` (`pause`, `resume`, `step_ticks`, `time_scale`).
- **Universal + extensible telemetry:** Bounded scene tree inspection, Variant-safe node property inspection, `Performance` built-in and custom monitors, 3D/2D `physics_query`, dynamic Godot `4.5+` `Logger` capture with `4.4` fallback, and zero-coupling `"agent_telemetry"` group + `physics_frame_snapshot`.
- **Companion Python MCP server (`godot-livemcp`):** Built with `FastMCP`, `aiohttp`, and `Pillow` (no `ffmpeg` dependency), exposing ~17 focused MCP tools, an in-memory frame ring buffer, contact-sheet burst capture (`2x2` / `3x3`), and an `/stream.mjpg` endpoint.
- **Live Web Viewer:** Zero-build HTML/CSS/JS studio monitor served by Companion, launched via `godot_open_viewer` in a chromeless `--app` window (with browser fallback), featuring `<canvas>` WebSocket streaming, Soft Pause / Take-Over, Quick Camera Peek, active key HUD, live action/telemetry/log sidebar, Snapshot download, and Clip export.
- **Editor integration and release safety:** Godot Editor dock (live status, security toggles, *Copy MCP Config*, *Open Web Viewer*) and `EditorExportPlugin` stripping runtime modules from release builds without causing startup errors.
- **Verification and packaging:** In-repo 3D + 2D `demo/` project, automated `pytest` + Godot 4.7.2 integration suite, Web Viewer UI/a11y verification, and clean Godot Asset Library packaging.

### Non-Goals (Deferred Beyond v0.1)
- **Phase 4 (Antigravity MCP App):** Embedding the viewer inside the Antigravity side pane is deferred; the WebSocket stream protocol is kept reusable so Phase 4 can attach without changing the Godot addon.
- **Simultaneous Split / PiP dual streams:** v0.1 streams one active view source at a time with instant switching (`main` / `detached_3d` / `detached_2d` / `9:16`) to protect GPU frame budgets in GL Compatibility.
- **Editor file/scene authoring:** Creating or editing `.tscn`/`.gd` files is outside scope.
- **Browser-to-game input forwarding:** During Take-Over, the human plays directly in the Godot window while the browser handles Pause/Resume and Camera Peek.
- **Hard `ffmpeg` dependency:** Clip exports use `Pillow` (animated WebP or GIF) so nothing external needs installation.
- **Touching external projects:** External repositories (such as `ruko`) are not modified as part of this repository.

### Anti-Goals (Failure Conditions Even If Technically Functional)
- Shipping an active WebSocket server, leaving processing active, or producing a startup or runtime autoload error in an exported Release build.
- Allowing unauthenticated browser tabs on localhost to issue commands to either Godot (`ws_server.gd`) or Companion (`web_server.py`) (Cross-Site WebSocket Hijacking).
- Freezing the WebSocket bridge when `get_tree().paused = true`, or deadlocking in `--headless` mode via `await RenderingServer.frame_post_draw`.
- Writing logs to `stdout` in Stdio MCP mode and corrupting JSON-RPC framing.
- Warping the user's real OS mouse cursor without explicit opt-in.
- Leaving held virtual keys stuck when the agent disconnects or when the human pauses the agent.
- Consuming GPU/CPU capture overhead while no viewer or capture request is active.

---

## 3. Constraints and Empirical Baselines

All performance assumptions are grounded in empirical measurements performed on this machine (`Godot 4.7.2.stable.official.ed1daf0bf`, `GL Compatibility`, OpenGL 3.3, AMD Radeon Graphics, Windows) documented in `godot_agent_bridge_research.md`:

- **Capture format:** Godot's CPU JPEG encoder (`save_jpg_to_buffer(0.75)`) runs in ~6.4 ms (`640x360`), ~11.2 ms (`854x480`), ~14.5 ms (`540x960`), and ~24.3 ms (`1280x720`), whereas CPU WebP (`540x960`) takes ~149 ms (~10x slower). Live frames MUST use JPEG encoded on `WorkerThreadPool`; main-thread `get_image()` readback takes ~2.9..5.5 ms.
- **Cold warmup:** The very first readback after launch can take ~200..350 ms due to OpenGL/shader warmup. Initial capture timeouts must allow at least 5 seconds.
- **Headless mode:** Under `--headless` (`DisplayServer.get_name() == "headless"`), `get_image()` returns `null` and `await RenderingServer.frame_post_draw` deadlocks permanently. Capture methods MUST check headless state up front and immediately return error `HEADLESS_RENDERING_UNAVAILABLE`; telemetry, input, and logic tools continue working normally.
- **Minimized window on Windows:** Minimizing the Godot window sets `can_draw() == false` and stalls frame updates. An opt-in setting `force_draw_when_unfocused` can trigger throttled `RenderingServer.force_draw()` when `RenderingServer.has_changed()` is true; the Web Viewer clearly displays a warning when the game window is minimized.
- **WebSocket buffers:** Godot's default `WebSocketPeer.outbound_buffer_size` is 64 KiB, which drops detailed 720p JPEG frames. The addon MUST configure `outbound_buffer_size = 4 MiB`, `inbound_buffer_size = 1 MiB`, and `max_queued_packets = 64`.
- **Godot 4.4 vs 4.5+ `Logger`:** `Logger` and `OS.add_logger()` exist only from Godot 4.5 onward. Static `extends Logger` fails to parse on Godot 4.4. The logger bridge MUST be loaded dynamically only when `ClassDB.class_exists("Logger")`, and logger callbacks MUST NEVER call `push_error()` or `push_warning()` (infinite recursion crash).
- **Virtual mouse on Windows:** `Input.parse_input_event()` works reliably for `InputMap` actions, UI controls, and event-driven cameras without touching the OS cursor, provided a fresh `InputEvent` is allocated per call and `NOTIFICATION_VP_MOUSE_ENTER` is sent to the viewport. However, `Viewport.get_mouse_position()` reads the Windows OS cursor; games polling mouse position are handled via the 3-tier mouse model.
- **Runtime environment:** Local Python `3.12+` (`uv` / `uvx`), no `ffmpeg` in PATH.
- **Web Viewer UI quality rules:** Zero emoji, zero em-dashes or en-dashes, one shared CSS custom-property token layer, no hardcoded colors/spacing/timings, no native `<select>`, no single-side colored border bars, full 8 interactive states, WCAG contrast and keyboard accessibility verified before release.

---

## 4. Architectural Approaches Considered

### Approach A (Selected): Single-Process Companion (`Stdio MCP` + Embedded `aiohttp` Viewer) + File-Based F5 Discovery
- **Structure:** Each AI client starts `uvx godot-livemcp` over Stdio (or optionally `--transport streamable-http`). One Python `asyncio` event loop hosts `FastMCP`, `GodotSessionManager` (WS client + subprocess launcher + F5 discovery scanner), `FrameRingBuffer`, and an embedded `aiohttp` server serving the Live Web Viewer, `/ws/viewer`, and `/stream.mjpg` on `127.0.0.1:8765` (with automatic fallback to a free ephemeral port if 8765 is already bound by another AI session).
- **F5 Discovery:** In debug builds, the Godot addon binds `127.0.0.1:<port>`, generates a random 32-byte hex `session_token` (or reads `GODOT_LIVEMCP_TOKEN` from env under `godot_launch`), and writes a session manifest JSON to a per-user local runtime directory.
- **Why selected:** Zero background daemon management or zombie processes on Windows, zero installation friction via `uvx`, and the Web Viewer survives Godot restarts/crashes (`godot_launch` / scene reload) by reconnecting automatically.
- **Accepted trade-off:** Two simultaneous AI clients do not share a single browser viewer port, and a single running Godot instance accepts one active controller session at a time (a second client receives a clear `SESSION_BUSY` error unless authorized takeover is requested).

### Approach B (Rejected for v0.1): Persistent Local Hub Daemon + Thin Stdio Proxy
- **Structure:** A background daemon holds the Godot WebSocket connection and fixed Web Viewer port while `uvx godot-livemcp` acts as a thin proxy.
- **Trade-off:** Enables multiple AI clients to share one viewer window, but introduces Windows daemon lifecycle management, idle-shutdown races, version mismatches after `uvx` upgrades, and harder debugging. Overkill for `v0.1`.

### Approach C (Rejected): Godot-Hosted Web Viewer + Thin Python MCP Wrapper
- **Structure:** The GDScript addon serves the HTML viewer and MJPEG stream directly.
- **Trade-off:** Violates crash/restart resilience (viewer dies whenever the game restarts or crashes) and pushes frame buffering and contact-sheet image processing into the game process.

---

## 5. System Design

### 5.1. Repository and Asset Library Packaging Layout

```text
Godot-LiveMCP/
├── .gitattributes                       # export-ignore everything except addons/godot_livemcp/
├── .gitignore
├── project.godot                        # Root Godot 4.4+ demo/dev project (main_scene=res://demo/main_3d.tscn)
├── pyproject.toml                       # Python package "godot-livemcp" (uv / uvx)
├── README.md                            # Root repo documentation
├── addons/
│   └── godot_livemcp/                   # Self-contained Godot Asset Library payload
│       ├── plugin.cfg                   # name="Godot LiveMCP", author="Nionk", version="0.1.0"
│       ├── plugin.gd                    # EditorPlugin: autoload, ExportPlugin, ProjectSettings, Dock
│       ├── export_stripper.gd           # EditorExportPlugin: skips runtime modules on Release export
│       ├── icon.svg                     # 16:9 Asset Library showcase icon
│       ├── LICENSE                      # MIT License (2026 Nionk)
│       ├── README.md                    # In-addon usage & quickstart
│       ├── editor/
│       │   └── dock.gd                  # Editor status dock, security toggles, Copy MCP Config
│       └── runtime/
│           ├── bridge_entry.gd          # Minimal inert Release-safe autoload stub (kept in Release)
│           ├── agent_bridge.gd          # Main runtime coordinator (PROCESS_MODE_ALWAYS)
│           ├── session_discovery.gd     # Atomic PID session JSON writer/updater/cleaner
│           ├── ws_server.gd             # TCPServer + WebSocketPeer (127.0.0.1 + auth + GAV1)
│           ├── view_rig.gd              # Dual-config Main/Detached 3D/2D + async/WorkerThreadPool JPG
│           ├── input_driver.gd          # InputMap / key / 3-tier mouse / blocking hold / tick sequence
│           ├── time_controller.gd       # Pause / resume / time_scale / deterministic step_ticks
│           ├── telemetry.gd             # SceneTree, Variant serializer, Performance, physics, custom hook
│           └── log_capture.gd           # Dynamic Godot 4.5+ Logger wrapper (4.4 safe fallback)
├── demo/                                # 3D + 2D verification scenes inside root res:// project
│   ├── main_3d.tscn / main_3d.gd        # 3D arena, controllable rig, HUD, agent_telemetry provider
│   └── main_2d.tscn / main_2d.gd        # 2D arena, controllable rig, HUD, agent_telemetry provider
├── server/
│   ├── .gdignore                        # Prevents Godot Editor from scanning Python sources
│   └── src/
│       └── godot_livemcp/
│           ├── __init__.py
│           ├── cli.py                   # Entry point (stdio default, streamable-http optional, --public-mjpg)
│           ├── config.py                # Godot binary discovery, ports, tokens, env settings
│           ├── protocol.py              # JSON-RPC 2.0 + GAV1 binary frame codec
│           ├── discovery.py             # F5 session manifest scanner + stale-PID cleanup
│           ├── godot_client.py          # Async WS client, reconnect loop, process manager
│           ├── frame_buffer.py          # Ring buffer, Pillow contact-sheet & clip exporter
│           ├── pause_gate.py            # Soft Pause / Take-Over + independent Camera Peek state
│           ├── web_server.py            # Embedded aiohttp viewer (tokenized + Origin/Host checks)
│           ├── mcp_server.py            # FastMCP tool definitions (17 tools)
│           └── viewer/                  # Zero-build static Live Web Viewer (packaged as package data)
│               ├── index.html
│               ├── tokens.css
│               ├── styles.css
│               └── app.js
├── tests/                               # pytest unit + Godot 4.7.2 integration + viewer tests
│   └── .gdignore                        # Prevents Godot Editor from scanning test harness files
└── docs/
    ├── .gdignore                        # Prevents Godot Editor from scanning docs
    ├── superpowers/specs/
    ├── protocol.md                      # Wire protocol & GAV1 frame format reference
    └── clients.md                       # Setup guides for Antigravity, Claude Code, Cursor, Windsurf
```

**Why `project.godot` lives at repository root:** Godot 4 anchors `res://` at `project.godot` and cannot import `../addons/...`. Keeping `project.godot` at the root (with `.gdignore` in `server/`, `tests/`, `docs/` and `export-ignore` in `.gitattributes` for everything outside `addons/godot_livemcp/`) matches standard Godot Asset Library repository practice: F5 runs, Editor Dock, and Windows tests work immediately after `git clone` with zero symlinks and zero duplicated addon files, while Asset Library archives contain strictly `addons/godot_livemcp/`.

### 5.2. Godot Addon Architecture (`addons/godot_livemcp/`)

#### Release-Safe Two-Layer Autoload Pattern
To guarantee zero runtime footprint, zero startup errors, AND zero freed-singleton crashes in Release exports *(engineering call: inert stub instead of `queue_free()`)*:
1. `plugin.gd` registers autoload `GodotLiveMCP` pointing to `res://addons/godot_livemcp/runtime/bridge_entry.gd`.
2. `bridge_entry.gd` (~25 lines, zero static dependencies on any other addon script):
   - In `_ready()`: disables all per-frame callbacks on itself (`set_process(false)`, `set_physics_process(false)`, `set_process_input(false)`, `set_process_unhandled_input(false)`).
   - If `not OS.is_debug_build()` OR `not ResourceLoader.exists("res://addons/godot_livemcp/runtime/agent_bridge.gd")`, returns immediately without creating any children or sockets. The node remains mounted as an inert zero-CPU stub so global singleton references stay valid throughout the game's lifetime.
   - Otherwise, dynamically loads and instantiates `agent_bridge.gd` as a child node.
   - Exposes safe forwarding helpers (`is_active() -> bool`, `register_telemetry(key, callable)`, `unregister_telemetry(key)`, `get_virtual_mouse_position() -> Vector2`) that forward to the child bridge in Debug and safely no-op (returning `false` / `Vector2.ZERO`) in Release.
3. `export_stripper.gd` (`EditorExportPlugin`):
   - In `_export_file(path, type, features)`: when `not features.has("debug")` and `path.begins_with("res://addons/godot_livemcp/")`, calls `skip()` on every file **except** `res://addons/godot_livemcp/runtime/bridge_entry.gd` (and `bridge_entry.gd.uid` if present).
4. Result: Exported Release builds contain no WebSocket server, no capture rig, no input injection, no editor UI, zero per-frame overhead, zero startup errors, and zero crashes if game code calls `GodotLiveMCP.*` helpers.

#### Project Settings and Security Defaults
Registered by `plugin.gd` with sensible defaults:

| Setting Key | Type | Default | Notes |
| :--- | :--- | :--- | :--- |
| `godot_livemcp/network/port` | `int` | `18765` | Preferred localhost port (`0` = ephemeral; auto-fallback to ephemeral if busy) |
| `godot_livemcp/network/auto_start_in_debug` | `bool` | `true` | Starts bridge automatically in debug game runs |
| `godot_livemcp/security/allow_call_method` | `bool` | `false` | Opt-in gate for `godot_call_method` |
| `godot_livemcp/security/allow_warp_mouse` | `bool` | `false` | Opt-in gate for OS cursor warping |
| `godot_livemcp/capture/default_fps` | `int` | `15` | Stream FPS cap when viewer is attached (`1..30`) |
| `godot_livemcp/capture/default_jpeg_quality` | `float` | `0.75` | JPEG quality (`0.3..0.95`) |
| `godot_livemcp/capture/force_draw_when_unfocused` | `bool` | `false` | Opt-in throttled `RenderingServer.force_draw()` when minimized |

Environment variables read only in Debug builds (used by `godot_launch`):
- `GODOT_LIVEMCP_PORT`: overrides preferred bind port.
- `GODOT_LIVEMCP_TOKEN`: pre-shared session token generated by Companion.
- `GODOT_LIVEMCP_DISABLE=1`: disables the bridge for a specific debug launch.
- Security settings (`allow_call_method`, `allow_warp_mouse`) stay controlled by Project Settings (and Editor Dock toggles); `godot_launch` never silently bypasses `allow_call_method=false` or `allow_warp_mouse=false`.

#### Session Discovery (F5 + `godot_launch`)
- Runtime manifest directory:
  - Windows: `%LOCALAPPDATA%/godot-livemcp/sessions/`
  - macOS: `~/Library/Caches/godot-livemcp/sessions/`
  - Linux: `$XDG_RUNTIME_DIR/godot-livemcp/sessions/` (fallback `~/.cache/godot-livemcp/sessions/`)
- On debug startup, `session_discovery.gd`:
  1. Obtains `session_token`: uses `GODOT_LIVEMCP_TOKEN` if set, otherwise generates 32 random bytes (`Crypto.new().generate_random_bytes(32).hex_encode()`).
  2. Binds `TCPServer` strictly to `127.0.0.1` on the configured port (falling back to port `0` if busy, so multiple F5 runs never collide).
  3. Writes `<dir>/<pid>.json.tmp` and renames atomically to `<dir>/<pid>.json` containing:
     ```json
     {
       "schema_version": 1,
       "pid": 12345,
       "port": 18765,
       "token": "<64-hex-chars>",
       "project_name": "Godot LiveMCP Demo",
       "project_path": "C:/.../Godot LiveMCP",
       "godot_version": "4.7.2.stable",
       "renderer": "gl_compatibility",
       "headless": false,
       "status": "listening",
       "connected_client_name": null,
       "viewer_url": null,
       "started_at_ms": 1767072000000,
       "updated_at_ms": 1767072000000
     }
     ```
  4. Atomically updates `status` (`"listening" | "connected" | "viewer_active"`), `connected_client_name`, `viewer_url`, and `updated_at_ms` whenever a client authenticates, toggles viewer streaming, or disconnects *(engineering call: lets the Editor Dock display live status for both F5 and `godot_launch` instances via a single manifest contract)*.
  5. Removes `<dir>/<pid>.json` on `_exit_tree()` / `NOTIFICATION_WM_CLOSE_REQUEST`.
- On Companion side, `discovery.py` scans the directory, checks PID liveness (`os.kill(pid, 0)` on POSIX, `OpenProcess` / `GetExitCodeProcess` on Windows), deletes stale manifests for dead PIDs, and matches by `project_path`, `pid`, or most recently started session.

#### WebSocket Server, Auth, and Wire Protocol
- **Binding:** `127.0.0.1` only.
- **Buffers:** `outbound_buffer_size = 4 * 1024 * 1024`, `inbound_buffer_size = 1 * 1024 * 1024`, `max_queued_packets = 64`.
- **Auth Handshake (CSWSH defense):**
  - Newly upgraded sockets enter `PENDING_AUTH` with a 2.0 second timeout.
  - Only JSON-RPC method `auth` (`{token, client_name, protocol_version: 1, viewer_url?, force_takeover?}`) is allowed before authentication.
  - Invalid token, timeout, or any pre-auth command closes the socket immediately with WS close code `4001`.
  - If another controller is active, reject with JSON-RPC error `SESSION_BUSY` (code `-32010`) unless `force_takeover: true` is supplied with a valid token (cleanly disconnects stale controller).
  - On disconnect of the active controller: immediately stop live streaming (back to 0 FPS idle), cancel any active `run_sequence`, and release all currently held virtual inputs.
- **Text Frames (JSON-RPC 2.0):**
  - Requests/responses for all commands; server push notifications (`event.log`, `event.scene_changed`, `event.viewer_status`).
- **Binary Frames (`GAV1`, little-endian):**
  ```text
  Offset  Size  Field
  0       4     Magic ASCII "GAV1"
  4       4     uint32 frame_id (monotonic)
  8       8     uint64 timestamp_ms (UTC epoch ms)
  16      8     uint64 physics_tick (Engine.get_physics_frames())
  24      2     uint16 width
  26      2     uint16 height
  28      4     uint32 meta_json_len
  32      N     UTF-8 meta_json
  32+N    M     JPEG image bytes
  ```
  - `meta_json` carries synchronized state: `view_source`, `camera_mode`, `preset`, `width`, `height`, `fps_actual`, `paused`, `time_scale`, `active_actions`, `camera_pose` (`position`, `rotation_deg`, `fov`), `window_minimized`.
  - **Drop-oldest backpressure:** Before triggering a stream capture or sending a JPEG frame, check `ws_peer.get_current_outbound_buffered_amount() < 524288` (512 KiB) and verify no `WorkerThreadPool` JPEG job is still in flight. If busy, drop the tick cleanly.

#### Capture and Camera Rig (`view_rig.gd`)
- **View sources:**
  - `main`: captures the root `Viewport` (includes game camera, lighting, and all `CanvasLayer` UI/HUD). Resizes output JPEG smoothly to requested `width x height` (preserving or letterboxing only if needed, or exact `Image.resize` when scaling down).
  - `detached_3d`: lazily allocates an internal `SubViewport` with `world_3d = get_tree().root.world_3d` and an owned `Camera3D`. When entering `detached_3d` (or resetting), copies `cull_mask`, `attributes`, and `environment` from the active main `Camera3D` as defaults so exposure and visibility match the game world.
    - Modes: `free_3d` (`position`, `rotation_deg` or `look_at`, `projection: perspective|orthogonal`, `fov`/`size`, `near`/`far`, `cull_mask`) and `orbit_3d` (`target_path` or `target_pos`, `yaw_deg`, `pitch_deg`, `distance`, `offset`, `follow_target_yaw`, plus presets `side_right`, `side_left`, `front`, `back`, `top`, `three_quarter`, `low_angle`).
  - `detached_2d`: lazily allocates a `SubViewport` with `world_2d = get_tree().root.world_2d` and an owned `Camera2D` (`free_2d` / `follow_2d` with `target_path` or `position`, `zoom`, `rotation_deg`). `meta_json` notes that `CanvasLayer` overlays remain on `main`.
- **Resolution and orientation presets (switchable live):**
  - `landscape_sd` (`640x360`), `landscape_md` (`854x480`), `landscape_hd` (`1280x720`), `portrait_md` (`540x960`), `portrait_hd` (`720x1280`), `square` (`720x720`), or custom `width x height` clamped to `160..1920`.
- **Dual renderer readback:**
  - `RenderingServer.get_rendering_device() != null` (Forward+ / Mobile): asynchronous GPU readback via `RenderingDevice.texture_get_data_async()` -> `Image` -> `WorkerThreadPool` JPEG encode.
  - `RenderingServer.get_rendering_device() == null` (GL Compatibility): `SubViewport.render_target_update_mode = UPDATE_ONCE` on stream tick -> `get_texture().get_image()` -> `WorkerThreadPool` JPEG encode.
- **Dual logical view configs (Agent vs Human Camera Peek):**
  - `view_rig.gd` maintains two independent view configurations: `agent_view_config` and `human_peek_config`, plus `peek_active: bool`.
  - When `peek_active == false`, both the live viewer stream and agent captures use `agent_view_config`.
  - When the human initiates Quick Camera Peek in Live Web Viewer (possible at any time, even without clicking Pause Agent), `peek_active` becomes `true` and the continuous stream switches to `human_peek_config`.
  - While `peek_active == true`: `godot_set_view` updates `agent_view_config` without overriding the human's stream; one-shot `godot_look` and `godot_capture_burst` / inline sequence captures render off-stream using `agent_view_config` (temporarily swapping camera transform/size for that single off-stream capture if sharing a `SubViewport`, restoring `human_peek_config` immediately, and NOT broadcasting that off-stream frame to the human's `<canvas>`). Clicking **Return to Agent View** sets `peek_active = false` and snaps the live stream back to `agent_view_config`.
- **Zero idle cost:** Stream capture runs ONLY while Companion signals `stream_enabled = true` (at least one Web Viewer WS or `/stream.mjpg` client connected, or burst active). Otherwise `SubViewport` stays `UPDATE_DISABLED` (0 FPS). One-shot `godot_look` triggers a single capture without turning on continuous streaming.

#### Input Driver and Time Controller (`input_driver.gd`, `time_controller.gd`)
- `agent_bridge.gd` runs with `process_mode = Node.PROCESS_MODE_ALWAYS` so WS polling, input release, and unpausing never freeze while `SceneTree` is paused.
- **Input allocation rule:** Every injected `InputEvent` is freshly instantiated (`InputEventAction.new()`, `InputEventKey.new()`, `InputEventMouseMotion.new()`, `InputEventMouseButton.new()`), passed to `Input.parse_input_event()`, and followed by `Input.flush_buffered_events()`.
- **Actions & sequences:**
  - Single commands: `press`, `release`, `tap` (press + release after N ticks/ms), `hold` (for N ticks or ms), `double_tap`, `key`, `mouse_move`, `mouse_click`, `mouse_drag`, `mouse_wheel`.
  - **Blocking default for timed inputs *(engineering call)*:** Duration-based `godot_input` operations (`tap`, `hold`, `double_tap`, `mouse_drag`) default to `wait: true`, blocking the JSON-RPC response until the action completes and releases cleanly. This makes sequential agent loops (`godot_input` -> `godot_look`/`godot_telemetry`) and tests deterministic; callers may pass `wait: false` explicitly for non-blocking overlaps.
  - `godot_run_sequence`: ordered step list (`[{at_tick|delay_ms, type, ...}]`) executed deterministically in `_physics_process` inside Godot (no network jitter between ticks). Supports inline `{type: "capture", label?: "..."}` steps as well as optional `capture_interval_ticks` / `capture_interval_ms` (up to 9 frames total) so short motion arcs (jumps, turns, collisions) can be captured cleanly inside a single sequence without LLM latency or an open viewer *(engineering call)*. Companion stitches any returned inline sequence frames into one labeled `Pillow` contact-sheet `ImageContent` alongside the tick timeline.
  - **Safety invariant:** Active held inputs are tracked in a table; on `cancel_sequence`, `pause_agent`, or WS disconnect, all held actions/keys/buttons receive synthetic release events immediately.
- **3-tier mouse model:**
  1. Default isolated: `viewport.notification(Viewport.NOTIFICATION_VP_MOUSE_ENTER)` + `InputEventMouseMotion`/`Button` via `Input.parse_input_event()`. Also updates `GodotLiveMCP.get_virtual_mouse_position()` for games that opt to read it.
  2. Semantic targeting: opt-in `godot_call_method` (e.g., setting a world aim target directly).
  3. Opt-in OS cursor warp: `Input.warp_mouse(pos)` allowed ONLY when `godot_livemcp/security/allow_warp_mouse == true`.
- **Deterministic `step_ticks` (`time_controller.gd`):**
  - Operations: `pause`, `resume`, `set_time_scale(scale)`, `step_ticks(count, capture_after=true)`.
  - `step_ticks(N)` order: apply any queued pre-step inputs -> set `get_tree().paused = false` -> count exactly `N` `_physics_process` ticks -> set `get_tree().paused = true` -> request one render frame (`UPDATE_ONCE`) -> return post-step tick count, telemetry snapshot, and optional frame.

#### Telemetry and Dynamic Log Capture (`telemetry.gd`, `log_capture.gd`)
- `godot_scene_tree(root_path, max_depth, class_filter, group_filter, max_nodes=250)`: bounded traversal returning compact tree (`name`, `path`, `type`, `groups`, `visible`, `child_count`, `truncated` flag).
- `godot_inspect_node(node_path, properties)`: safe JSON serializer handling `Vector2/3/4`, `Vector2i/3i/4i`, `Transform2D/3D`, `Basis`, `Quaternion`, `AABB`, `Rect2`, `Color`, `NodePath`, `RID`, Arrays, Dictionaries with max depth and collection caps.
- `godot_telemetry(include_performance=true, include_custom=true, snapshot_at_physics_end=true)`:
  - Built-in `Performance` monitors (`FPS`, `TIME_PROCESS`, `TIME_PHYSICS_PROCESS`, `MEMORY_STATIC`, `RENDER_TOTAL_DRAW_CALLS_IN_FRAME`, `PHYSICS_3D_ACTIVE_OBJECTS`, `PHYSICS_2D_ACTIVE_OBJECTS`) + all `Performance.get_custom_monitor_names()`.
  - Zero-coupling custom providers: collects dictionaries from every node in group `"agent_telemetry"` implementing `get_agent_telemetry() -> Dictionary`, plus callbacks registered via `GodotLiveMCP.register_telemetry(key, callable)`.
  - When `snapshot_at_physics_end=true`, defers collection to the end of the current physics frame (`call_deferred` scheduled at end of `_physics_process`) so multi-node game state is consistent.
- `godot_list_actions()`: returns `{game_actions: [...], builtin_ui_actions: [...]}` with physical key/mouse/joypad bindings.
- `godot_physics_query(space: "3d"|"2d", query_type: "raycast"|"sphere"|"circle", ...)`: executes `PhysicsDirectSpaceState3D/2D` queries with `collision_mask`, `exclude_paths`, `collide_with_areas`, `collide_with_bodies`.
- `log_capture.gd`:
  - At startup checks `ClassDB.class_exists("Logger") and OS.has_method("add_logger")`.
  - On Godot `4.5+`: instantiates a dynamically compiled/loaded `Logger` script (via `GDScript.new()` source or dynamic `load()` only when class exists, keeping `4.4` parse-clean!), buffers the latest 500 entries (`id`, `timestamp_ms`, `level`, `message`, `function`, `file`, `line`, `backtrace`) with thread-safe `Mutex`, and pushes `event.log` notifications. Strictly forbidden from calling `push_error`/`push_warning` inside `_log_error`/`_log_message`.
  - On Godot `4.4`: gracefully reports `engine_logger: false`; Companion still captures `stdout`/`stderr` when launched via `godot_launch`.

#### Editor Plugin Dock (`editor/dock.gd`)
- Lightweight panel in Godot Editor bottom/side dock displaying:
  - Live bridge status (`Idle` / `Listening on :<port>` / `Connected: <client>` / `Viewer Active`), populated by polling `<discovery_dir>/<pid>.json` every 1 second for manifests matching `ProjectSettings.globalize_path("res://")` *(engineering call: works identically for both F5 and `godot_launch` game processes without requiring `EditorDebuggerPlugin`)*.
  - Security checkboxes bound directly to `godot_livemcp/security/allow_call_method` and `godot_livemcp/security/allow_warp_mouse`, saving via `ProjectSettings.save()` with a clear inline hint (`"Applies on next game launch"`) *(engineering call: avoids partial runtime mutation across separate editor/game processes)*.
  - **Copy MCP Config** button (copies ready-to-paste `uvx godot-livemcp` JSON block for Antigravity / Claude Code / Cursor).
  - **Open Web Viewer** button (opens the authenticated `viewer_url` from the live session manifest in the system browser when connected).

---

### 5.3. Companion Python MCP + Web Server (`server/`, package `godot-livemcp`)

#### Process Model and Stdio Safety
- Single `asyncio` event loop started by `godot-livemcp` CLI:
  - Default mode: MCP `stdio` transport. **Hard invariant:** `logging` is configured exclusively on `sys.stderr` (or optional `--log-file`); `aiohttp` access logs are routed to `stderr`/debug logger; nothing ever prints to `sys.stdout`.
  - Optional mode: `--transport streamable-http --mcp-port <port>`.
  - Embedded `aiohttp` Web Server binds `127.0.0.1:8765` (configurable via `--viewer-port`), falling back to port `0` (ephemeral) if already occupied so parallel AI sessions never fail to start.
- **Companion Web Server authentication (CSWSH defense):**
  - Generates a per-process 32-byte hex `viewer_token` at startup. Authenticated viewer URL is `http://127.0.0.1:<viewer_port>/?token=<viewer_token>` (opened automatically by `godot_open_viewer` and propagated to Godot via `auth.viewer_url` so the Editor Dock opens it with one click).
  - `GET /` serves static viewer assets; `app.js` reads `?token=...` into memory (and strips it from the visible URL via `history.replaceState`).
  - `GET /ws/viewer` enforces strict `Host` (`127.0.0.1:<port>` or `localhost:<port>`) and `Origin` (matching the local server origin when sent by a browser) PLUS `viewer_token` validation via query parameter or first-frame `auth` message (keeping the handshake clean for Phase 4 Antigravity MCP App).
  - `GET /api/snapshot` and `POST /api/clip` enforce strict `Host`/`Origin` checks plus `Authorization: Bearer <viewer_token>` (or `?token=...`).
  - `GET /stream.mjpg` requires `?token=<viewer_token>` by default; passing explicit CLI flag `--public-mjpg` allows unauthenticated read-only localhost access for static OBS Media Source URLs.

#### Godot Binary Discovery Chain (`godot_launch`)
1. Explicit `godot_path` tool argument.
2. `GODOT_BIN` environment variable.
3. User cache file (`%LOCALAPPDATA%/godot-livemcp/config.json` or `~/.config/godot-livemcp/config.json`).
4. OS auto-discovery (`shutil.which("godot")` / `godot4`, Windows common paths and registry/start-menu hints, macOS `/Applications/Godot.app/Contents/MacOS/Godot`, Linux standard paths).
5. If not found, returns a clear structured error instructing the user to pass `godot_path` or set `GODOT_BIN`.

#### MCP Tool Catalog (17 Tools)

| Group | Tool | Summary |
| :--- | :--- | :--- |
| **Session & Viewer** | `godot_launch` | Launch a Godot project (windowed or headless), inject session token, wait for WS auth, return session info + initial status. |
| | `godot_list_sessions` | List currently running local debug Godot instances discovered via F5 session manifests. |
| | `godot_connect` | Attach to a running F5 game (by `project_path`, `pid`, explicit `port`+`token`, or most recent session). |
| | `godot_stop` | Stop a `godot_launch`-managed game process (or disconnect cleanly from an F5 session without killing it unless `force_kill=true`). |
| | `godot_open_viewer` | Open the Live Web Viewer in a chromeless `--app` browser window (Edge/Chrome/Brave, fallback default browser) and return the URL. |
| **Vision** | `godot_set_view` | Configure `view_source` (`main`, `detached_3d`, `detached_2d`), camera mode/orbit/preset, projection, and resolution/aspect (`9:16`, `16:9`, `1:1`, custom). |
| | `godot_look` | Capture one frame (optional temporary view override) and return MCP `ImageContent` (JPEG) + synchronized frame metadata. |
| | `godot_capture_burst` | Capture `count` frames (2..9) over `interval_ms` or `interval_ticks`, stitch into a labeled `2x2` / `3x3` contact-sheet via `Pillow`, return one `ImageContent` + per-frame metadata. |
| **Control** | `godot_list_actions` | Return project `InputMap` actions separated from built-in `ui_*` actions. |
| | `godot_input` | Inject action (`press`/`release`/`tap`/`hold`/`double_tap`), key, or mouse input (`wait: true` default for timed inputs). Blocked while Soft Pause is active. |
| | `godot_run_sequence` | Execute a tick- or ms-timed input sequence inside Godot with optional inline `capture` steps or `capture_interval_ticks` (returns timeline + stitched contact-sheet `ImageContent`). Blocked/aborted on Soft Pause. |
| | `godot_time_control` | `pause`, `resume`, `set_time_scale`, or `step_ticks(count, capture_after)`. Blocked while Soft Pause is active. |
| **Telemetry** | `godot_scene_tree` | Bounded scene tree dump with `root_path`, `max_depth`, `class_filter`, `group_filter`, `max_nodes`. |
| | `godot_inspect_node` | Inspect properties of a node with Variant-safe serialization. |
| | `godot_telemetry` | Return `Performance` metrics + custom monitors + `"agent_telemetry"` group providers (end-of-physics-tick snapshot). |
| | `godot_physics_query` | Run 3D or 2D raycast or sphere/circle overlap query against the live physics space. |
| | `godot_logs` | Fetch structured errors/warnings/logs since `since_id` filtered by level (Godot `4.5+` `Logger` + Companion `stdout`/`stderr`). |
| **Escape Hatch** | `godot_call_method` | Call a public method on a target node (strictly gated by `godot_livemcp/security/allow_call_method` opt-in and Soft Pause). |

#### Soft Pause / Take-Over and Independent Camera Peek (`pause_gate.py`)
- **Soft Pause / Take-Over:** Human clicks **Pause Agent** in Live Web Viewer -> `pause_gate` flips `paused = true`:
  1. Companion sends `input.cancel_all` to Godot (aborts active sequences, releases all held virtual keys).
  2. Mutating control tools (`godot_input`, `godot_run_sequence`, `godot_time_control`, `godot_call_method`) return `{status: "paused_by_user", paused: true, message: "..."}` without altering game state.
  3. Read-only inspection tools (`godot_look`, `godot_capture_burst`, `godot_scene_tree`, `godot_inspect_node`, `godot_telemetry`, `godot_physics_query`, `godot_logs`, `godot_list_actions`) keep functioning.
  4. Human can play directly in the Godot game window and/or orbit the camera in Web Viewer. Clicking **Resume Agent** sets `paused = false`.
- **Independent Camera Peek:** Human can adjust the camera in Web Viewer at any time (even while `paused == false`). Any viewer camera adjustment enters `peek_active = true` and shows a **Return to Agent View** button:
  - `godot_set_view` continues updating `agent_view_config` cleanly without disrupting the human's peeked view.
  - `godot_look` / `godot_capture_burst` / inline sequence captures always render off-stream from `agent_view_config`, so human peeking never blinds or alters agent vision, and agent captures never flicker the human's stream.
  - Clicking **Return to Agent View** exits Peek (`peek_active = false`) and snaps the live stream back to `agent_view_config`.

#### Frame Ring Buffer, Snapshot, and Clip Export (`frame_buffer.py`)
- Stores recent `GAV1` frames in a bounded deque (default 120 frames, memory cap ~16 MiB) with metadata.
- **Burst Contact-Sheet:** Stitches 2..9 frames into an evenly spaced grid (`2x2`, `3x2`, `3x3`) using `Pillow`, stamping compact frame index + tick + timestamp labels in the corner of each tile.
- **Snapshot:** Returns the latest JPEG or PNG via `GET /api/snapshot`.
- **Clip Recording:** Records frames from the stream (capped at e.g. 10 FPS, max 10 seconds to bound memory) and exports an animated WebP (or GIF fallback) via `Pillow` with zero `ffmpeg` requirement.
- **MJPEG Stream:** `GET /stream.mjpg` streams `multipart/x-mixed-replace; boundary=frame` directly from incoming `GAV1` JPEG payloads with zero re-encoding.

---

### 5.4. Live Web Viewer UX & Visual Architecture (`server/src/godot_livemcp/viewer/`)

- **Delivery:** Zero-build static assets (`index.html`, `tokens.css`, `styles.css`, `app.js`) served directly by `aiohttp`.
- **Opening behavior:** `godot_open_viewer` attempts to open a chromeless app window (`msedge.exe --app=...` / `chrome.exe --app=...` / `brave.exe --app=...` on Windows, equivalents on macOS/Linux) and falls back cleanly to `webbrowser.open(url)`. Always returns the URL in tool output.
- **Visual design contract:**
  - Dark precision dev-tool / studio monitor theme built from one shared CSS token layer (`tokens.css` sourced from DTCG tokens).
  - Zero emoji, zero em/en dashes, zero native `<select>` (custom accessible listbox/segmented controls with full keyboard parity), zero single-side colored border bars, all 8 interactive states on controls, accessible contrast and target sizes, mobile-first base layout expanding cleanly to wide desktop.
- **Screen layout:**
  - **Top bar:** Connection & control status badge (`LIVE` / `AGENT DRIVING` / `PAUSED BY YOU` / `RECONNECTING` / `HEADLESS`), active stream badge (resolution, aspect, view mode, FPS), primary **Pause Agent / Resume** toggle, **Save Snapshot**, **Record Clip** (with live timer), and sidebar toggle.
  - **Primary stage:** Hardware-accelerated `<canvas>` decoding binary `GAV1` JPEG frames via `createImageBitmap` (< 40 ms local latency), subtle active-inputs HUD pill (keys/actions currently held by the agent), and Quick Camera Peek strip:
    - View source segmented switcher (`Main` / `Detached 3D` / `Detached 2D`).
    - Aspect/resolution switcher (`16:9` / `9:16` / `1:1`).
    - Orbit preset buttons (`Front`, `Side R`, `Side L`, `Back`, `Top`, `3/4`) + direct pointer drag-to-orbit and wheel-zoom on the canvas when in `detached_3d` / `detached_2d`.
    - Explicit **Return to Agent View** button (highlighted whenever `peek_active == true`, independent of Pause Agent).
  - **Collapsible right inspector:**
    - Live **Agent Activity** feed (recent MCP tool calls, parameters, duration, status).
    - **Telemetry** tab (`FPS`, frame/physics ms, draw calls, memory, custom `"agent_telemetry"` key-values).
    - **Logs** tab (errors/warnings/info with level filter and copy).

---

### 5.5. Built-In 3D + 2D Demo & Verification Strategy

- **Root `project.godot` + `demo/` scenes (Godot 4.4+):**
  - `res://demo/main_3d.tscn`: 3D arena with lit floor, obstacles on distinct collision layers, a controllable `CharacterBody3D` actor with clear front/side visual orientation, a `CanvasLayer` HUD overlay, `InputMap` actions (`move_forward`, `move_back`, `move_left`, `move_right`, `jump`, `sprint`), and an `"agent_telemetry"` method returning `{position, velocity, on_floor, stamina}`.
  - `res://demo/main_2d.tscn`: 2D arena with `CharacterBody2D`, obstacles, `Camera2D`, `CanvasLayer` HUD, and `"agent_telemetry"` provider.
- **Automated test pyramid (`tests/`):**
  1. **Python unit tests (`pytest`):** `GAV1` codec round-trip, `FrameRingBuffer` eviction, `Pillow` contact-sheet & clip generation, F5 session discovery + stale-PID cleanup, `PauseGate` enforcement, Companion Web Server `viewer_token` + `Origin`/`Host` + `--public-mjpg` auth enforcement, Stdio stdout cleanliness test.
  2. **Godot 4.7.2 live integration tests (`pytest`):**
     - Headless smoke test (verifies `HEADLESS_RENDERING_UNAVAILABLE` without deadlock, plus scene tree/telemetry/input/physics queries).
     - Windowed live tests on `res://demo/main_3d.tscn` and `res://demo/main_2d.tscn`: WS token auth accept/reject, `main` + `detached_3d` (orbit presets + `9:16` portrait) + `detached_2d` non-blank JPEG frame assertions, independent Camera Peek vs off-stream `godot_look` isolation, blocking `godot_input` + `godot_run_sequence` (including inline burst capture) verifying actor displacement, `step_ticks` determinism, `godot_physics_query` raycast/sphere hits, `Logger` error capture (`4.5+`), `"agent_telemetry"` snapshot consistency, `allow_call_method=false` denial vs `true` execution, Soft Pause blocking & auto-release of held keys, and F5 manual-attach discovery test.
     - GDScript static validation (`--check-only` / zero warnings check) and Release export safety verification (`bridge_entry.gd` remains inert with `is_active() == false`, zero active processing, safe no-op helpers, zero runtime scripts bundled, zero startup errors).
  3. **Live Web Viewer UI gates:** Token/hardcode/no-emoji/no-native-select linters, automated axe accessibility, keyboard navigation, contrast, responsive layout, and live visual screenshot + interactive click verification via Playwright.

---

## 6. Phased Delivery Roadmap (Phases 0..3)

1. **Phase 0 (Vertical Slice MVP):**
   - Repo skeleton (`addons/godot_livemcp/`, `server/`, `demo/`).
   - Release-safe `bridge_entry.gd` + `agent_bridge.gd` + `session_discovery.gd` + `ws_server.gd` (auth + JSON-RPC + `GAV1` `main` viewport capture via `WorkerThreadPool`).
   - Companion MCP server (`godot_launch`, `godot_list_sessions`, `godot_connect`, `godot_stop`, `godot_open_viewer`, `godot_look`) + minimal live `<canvas>` Web Viewer.
   - Milestone check: Works on `demo/main_3d.tscn` in both `godot_launch` and F5 manual attach modes.
2. **Phase 1 (Universal Camera, Input, and Time Control):**
   - `view_rig.gd` (`detached_3d` free/orbit/presets, `detached_2d`, `9:16` portrait + custom sizes, Forward+ async readback + GL Compatibility throttled path, camera attribute inheritance).
   - `input_driver.gd` (`InputMap`, double-tap, hold, 3-tier mouse, `godot_run_sequence`, auto-release on disconnect/pause) and `time_controller.gd` (`pause`, `resume`, `time_scale`, `step_ticks`).
3. **Phase 2 (Full Telemetry, Dynamic Logs, and Burst Contact-Sheet):**
   - `telemetry.gd` (`scene_tree`, `inspect_node`, `Performance`, 3D/2D `physics_query`, `"agent_telemetry"` physics-end snapshot) and `log_capture.gd` (dynamic `4.5+` `Logger` + `4.4` fallback).
   - `godot_capture_burst` (`Pillow` labeled `2x2`/`3x3` contact-sheet), `godot_call_method` (opt-in), `/stream.mjpg`.
4. **Phase 3 (Web Viewer Polish, Editor Integration, and Asset Library Release v0.1):**
   - Full token-driven Live Web Viewer (Soft Pause/Take-Over, Quick Camera Peek + canvas orbit drag, active inputs HUD, Activity/Telemetry/Logs sidebar, Snapshot & Pillow Clip export) passing all UI/a11y/Playwright gates.
   - Godot Editor Dock (status, security toggles, *Copy MCP Config*, *Open Web Viewer*) and `EditorExportPlugin` (`export_stripper.gd`).
   - Full Godot Asset Library package (`plugin.cfg`, `LICENSE`, `README.md`, 16:9 `icon.svg`, `.gitattributes`, clean release ZIP script) + `docs/protocol.md` + `docs/clients.md` + full end-to-end verification suite.

---

## 7. What Is Left to the Builder

- Internal class/module helper decomposition inside `server/src/godot_livemcp/` and `addons/godot_livemcp/runtime/` as long as the public boundaries and invariants above hold.
- Exact JSON-RPC error code numbers (within the standard `-32000..-32099` application range) and exact field ordering in secondary telemetry sub-objects, documented in `docs/protocol.md`.
- Exact reconnect backoff schedule (recommended 250 ms initial, exponential up to 2000 ms) and default ring-buffer capacity (recommended 120 frames / 16 MiB cap) and clip recording cap (recommended 10 FPS, max 10 s).
- Exact visual color tokens and typography scale in `viewer/tokens.css`, subject to the dark precision-studio direction and passing all contrast, keyboard, and accessibility gates.
