# Godot LiveMCP Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build Godot LiveMCP v0.1 (Phases 0..3): a Pure GDScript Godot 4.4+ runtime bridge addon (`addons/godot_livemcp`), a Python Companion MCP + Web server (`godot-livemcp` via `uvx`), a zero-build token-driven Live Web Viewer, a 3D+2D demo verification suite, and clean Godot Asset Library packaging.

**Architecture:** Single-process Python Companion (`FastMCP` over Stdio + embedded `aiohttp` Live Web Viewer on `127.0.0.1:8765` with ephemeral fallback) connects over authenticated local WebSocket (`127.0.0.1:<port>`, JSON-RPC 2.0 text + `GAV1` binary JPEG frames) to a release-safe GDScript addon running inside Godot 4.4+. Both `godot_launch` and F5 manual editor attach work via atomic PID session manifests in the per-user local runtime directory.

**Tech Stack:** GDScript (Godot 4.4+, tested on `4.7.2.stable` GL Compatibility), Python 3.12+ (`uv`, `mcp` / `FastMCP`, `aiohttp`, `Pillow`, `pytest`, `pytest-asyncio`), Zero-build HTML/CSS/JS Live Web Viewer + Playwright & design-system quality gates.

**Spec:** `docs/superpowers/specs/2026-12-30-godot-livemcp-design.md`

---

## Global Constraints

- Minimum Godot version: `4.4+` (validated locally on `C:\Program Files\Godot_v4.7.2-stable_win64.exe\Godot_v4.7.2-stable_win64_console.exe`, `4.7.2.stable`); zero GDScript warnings, strict typing, dynamic `Logger` load only when `ClassDB.class_exists("Logger")` (4.5+).
- Python runtime: `3.12+`, managed with `uv`, distributable via `uvx godot-livemcp`; zero `ffmpeg` dependency (`Pillow` handles contact-sheets and animated WebP/GIF clips).
- Repo layout: `project.godot` at repository root (`main_scene = res://demo/main_3d.tscn`), `.gdignore` in `server/`, `tests/`, `docs/`, and `.gitattributes` marking everything outside `addons/godot_livemcp/` as `export-ignore`.
- Release safety: `bridge_entry.gd` stays mounted in Release builds as an inert zero-CPU stub (`is_active() == false`, all processing disabled, forwarding helpers no-op); `export_stripper.gd` skips every file in `addons/godot_livemcp/` except `bridge_entry.gd` (and `bridge_entry.gd.uid`) when `"debug"` is absent from export features.
- Security defaults: `127.0.0.1` binding only; mandatory `auth` first-frame handshake (2.0 s timeout, WS close `4001`) on `ws_server.gd`; per-process `viewer_token` + strict `Host`/`Origin` validation on `web_server.py` (`/ws/viewer`, `/api/*`, `/stream.mjpg`, opt-in `--public-mjpg`); `godot_livemcp/security/allow_call_method` and `allow_warp_mouse` default `false`.
- Engine invariants: `agent_bridge.gd` runs with `PROCESS_MODE_ALWAYS`; `--headless` immediately returns `HEADLESS_RENDERING_UNAVAILABLE` without touching `RenderingServer.frame_post_draw`; `WebSocketPeer` uses `4 MiB` outbound / `1 MiB` inbound / `64` queued packets + `< 512 KiB` drop-oldest backpressure; 0 capture FPS in idle; Stdio MCP never prints to `stdout`.
- Hygiene and UI rules: zero emoji and zero em-dash (`U+2014`) or en-dash (`U+2013`) across code, docs, UI, JSON, comments, and commits; Live Web Viewer uses one shared CSS token layer, zero native `<select>`, zero single-side colored border bars, all 8 interactive states, and passes all workspace render/a11y/token gates.
- License & Author: `Nionk`, MIT License (2026), addon slug `addons/godot_livemcp`, package `godot-livemcp`.

## Review Focus

1. **Corrupt or truncated `GAV1` binary frames / bad UTF-8 metadata:** `protocol.py` must raise typed `ProtocolError` without crashing the asyncio loop or allocating unbounded buffers (pinned in Task 2: `test_protocol.py::test_gav1_rejects_corrupt_frames`).
2. **Stale, locked, or half-written F5 session manifests after a hard Godot crash:** `discovery.py` must skip invalid JSON, prune dead PIDs safely, and still discover live sessions (pinned in Task 2: `test_discovery.py::test_discovery_skips_corrupt_and_prunes_dead_pids`).
3. **Port collisions across multiple Godot F5 runs or parallel AI MCP sessions:** both `ws_server.gd` (fallback from `18765` to ephemeral `0`) and `web_server.py` (fallback from `8765` to ephemeral `0`) must bind cleanly without failing startup (pinned in Task 3: `test_addon_foundation.py::test_ws_port_fallback_when_busy` and Task 5: `test_web_server_auth.py::test_viewer_port_fallback_when_busy`).
4. **Accidental `stdout` pollution in Stdio MCP mode:** logging, `aiohttp` messages, or subprocess output must never leak onto `stdout` and corrupt JSON-RPC framing (pinned in Task 5: `test_mcp_stdio.py::test_stdio_stdout_contains_only_jsonrpc`).
5. **Stuck virtual inputs on mid-hold disconnect or human Pause Agent:** `input_driver.gd` must track all active pressed actions/keys/mouse buttons and emit synthetic releases immediately on WS disconnect or `input.cancel_all` (pinned in Task 7: `test_input_and_time.py::test_disconnect_and_pause_release_held_inputs`).

---

## Phase 0: Vertical Slice MVP (Tasks 1..5)

### Task 1: Repository Skeleton, Python Package Setup & 3D/2D Demo Project

**Files:**
- Create: `.gitignore`, `.gitattributes`, `pyproject.toml`, `project.godot`
- Create: `server/.gdignore`, `tests/.gdignore`, `docs/.gdignore`
- Create: `server/src/godot_livemcp/__init__.py`
- Create: `demo/main_3d.tscn`, `demo/main_3d.gd`, `demo/main_2d.tscn`, `demo/main_2d.gd`
- Test: `tests/conftest.py`, `tests/test_repo_setup.py`

**Interfaces:**
- Produces:
  - Python package `godot-livemcp` (`__version__ = "0.1.0"`) importable via `uv run pytest`.
  - Root Godot project `project.godot` (`GL Compatibility`, `InputMap`: `move_forward` [W], `move_back` [S], `move_left` [A], `move_right` [D], `jump` [Space], `sprint` [Shift], main scene `res://demo/main_3d.tscn`).
  - `res://demo/main_3d.tscn`: root `Main3D`, child `Player` (`CharacterBody3D`, group `"agent_telemetry"`, `get_agent_telemetry() -> Dictionary` returning `{position, velocity, on_floor, stamina}`, method `teleport_to(pos: Vector3)`), child `WorldEnvironment`, `DirectionalLight3D`, `Camera3D`, `Floor` (collision layer 1), `Wall` obstacle (collision layer 2), `HUD` (`CanvasLayer` with `Label`).
  - `res://demo/main_2d.tscn`: root `Main2D`, child `Player2D` (`CharacterBody2D`, group `"agent_telemetry"`, `get_agent_telemetry() -> Dictionary`), `Camera2D`, `Obstacle2D` (`StaticBody2D`), `HUD` (`CanvasLayer`).
  - Pytest fixture `godot_bin() -> Path` and `repo_root() -> Path` in `tests/conftest.py`.

- [ ] **Step 1: Write failing setup verification test in `tests/test_repo_setup.py`**

```python
def test_package_imports_and_gdignore_present(repo_root):
    import godot_livemcp
    assert godot_livemcp.__version__ == "0.1.0"
    for folder in ("server", "tests", "docs"):
        assert (repo_root / folder / ".gdignore").is_file()
    assert (repo_root / "project.godot").is_file()
    assert (repo_root / ".gitattributes").is_file()

def test_godot_demo_scripts_parse_cleanly(godot_bin, repo_root):
    # Runs godot --headless --path <repo_root> --quit and asserts exit code 0 with zero SCRIPT ERROR
    ...
```

- [ ] **Step 2: Create `pyproject.toml`, `.gitignore`, `.gitattributes`, `.gdignore` files, `server/src/godot_livemcp/__init__.py`, and `tests/conftest.py`**
  - `pyproject.toml`: Hatchling/setuptools `src` layout (`package-dir = {"" = "server/src"}`), dependencies `mcp>=1.9`, `aiohttp>=3.11`, `pillow>=11.0`; dev dependencies `pytest>=8.3`, `pytest-asyncio>=0.25`, `playwright>=1.50`; `[project.scripts]` entry `godot-livemcp = "godot_livemcp.cli:main"`; include `viewer/*` package data.
  - `.gitattributes`: `export-ignore` on everything except `addons/godot_livemcp/**` (explicitly un-ignored with `-export-ignore` or directory-level ignores for `demo/`, `server/`, `tests/`, `docs/`, `project.godot`, `pyproject.toml`, `.gitignore`, `.gitattributes`, `README.md`, `godot_agent_bridge_research.md`).
  - Run `uv sync --extra dev` to create `.venv` and install dependencies.

- [ ] **Step 3: Run failing test to confirm demo scenes missing**
  - Run: `uv run pytest tests/test_repo_setup.py -v`
  - Expected: FAIL (`project.godot` / demo scenes missing).

- [ ] **Step 4: Create `project.godot`, `demo/main_3d.tscn`, `demo/main_3d.gd`, `demo/main_2d.tscn`, `demo/main_2d.gd`**
  - Ensure all GDScript uses strict typing and zero unused warnings on Godot 4.7.2.
  - `main_3d.gd` moves `Player` smoothly with `move_forward/back/left/right`, `jump`, `sprint`, updates HUD label, and implements `get_agent_telemetry()` + `teleport_to(pos: Vector3)`.
  - `main_2d.gd` moves `Player2D` smoothly with the same directional actions, updates HUD label, and implements `get_agent_telemetry()`.

- [ ] **Step 5: Run tests to verify PASS**
  - Run: `uv run pytest tests/test_repo_setup.py -v`
  - Expected: PASS (Godot loads `project.godot` and demo scenes with exit 0 and zero script errors).

- [ ] **Step 6: Commit**
  - `git add .gitignore .gitattributes pyproject.toml project.godot server/.gdignore tests/.gdignore docs/.gdignore server/src/godot_livemcp/__init__.py demo/ tests/conftest.py tests/test_repo_setup.py`
  - `git commit -m "chore: initialize Godot LiveMCP repo skeleton, uv package, and 3D/2D demo scenes"`

---

### Task 2: Python Core Modules (`protocol.py`, `config.py`, `discovery.py`, `frame_buffer.py`, `pause_gate.py`)

**Files:**
- Create: `server/src/godot_livemcp/protocol.py`
- Create: `server/src/godot_livemcp/config.py`
- Create: `server/src/godot_livemcp/discovery.py`
- Create: `server/src/godot_livemcp/frame_buffer.py`
- Create: `server/src/godot_livemcp/pause_gate.py`
- Test: `tests/test_protocol.py`, `tests/test_config.py`, `tests/test_discovery.py`, `tests/test_frame_buffer.py`, `tests/test_pause_gate.py`

**Interfaces:**
- Produces:
  - `protocol.py`: `GAV1_MAGIC = b"GAV1"`, `GAV1_HEADER_SIZE = 32`, `ProtocolError(Exception)`, dataclass `Gav1Frame(frame_id: int, timestamp_ms: int, physics_tick: int, width: int, height: int, meta: dict[str, Any], jpeg_bytes: bytes)`, `encode_gav1(frame: Gav1Frame) -> bytes`, `decode_gav1(payload: bytes) -> Gav1Frame`, `make_jsonrpc_request(req_id: int, method: str, params: dict | None) -> str`, `parse_jsonrpc_message(raw: str) -> dict[str, Any]`.
  - `config.py`: `GodotNotFoundError(RuntimeError)`, `ServerConfig` dataclass (`viewer_host="127.0.0.1"`, `viewer_port=8765`, `public_mjpg=False`, `ring_buffer_frames=120`, `ring_buffer_max_bytes=16*1024*1024`, `clip_fps=10`, `clip_max_seconds=10`), `find_godot_binary(explicit_path: str | None = None, config_dir: Path | None = None) -> Path`, `get_sessions_dir() -> Path`, `generate_token() -> str`.
  - `discovery.py`: dataclass `SessionManifest(schema_version, pid, port, token, project_name, project_path, godot_version, renderer, headless, status, connected_client_name, viewer_url, started_at_ms, updated_at_ms, manifest_path)`, `is_pid_alive(pid: int) -> bool`, `list_live_sessions(sessions_dir: Path | None = None, prune_stale: bool = True) -> list[SessionManifest]`, `select_session(sessions: list[SessionManifest], project_path: str | None = None, pid: int | None = None) -> SessionManifest | None`.
  - `frame_buffer.py`: `FrameRingBuffer(max_frames=120, max_bytes=16*1024*1024)` with `push(frame: Gav1Frame) -> None`, `latest() -> Gav1Frame | None`, `recent(count: int) -> list[Gav1Frame]`, `total_bytes -> int`; `stitch_contact_sheet(frames: list[Gav1Frame], labels: list[str] | None = None) -> bytes` (returns valid JPEG bytes, 2x2..3x3 grid, clamped 1..9 frames); `export_clip(frames: list[Gav1Frame], fmt: str = "webp", fps: int = 10) -> tuple[bytes, str]` (Pillow animated WebP or GIF).
  - `pause_gate.py`: `PauseGate` with `paused: bool`, `peek_active: bool`, `pause() -> None`, `resume() -> None`, `set_peek(active: bool) -> None`, `check_mutating_allowed(tool_name: str) -> dict[str, Any] | None` (returns `{status: "paused_by_user", paused: True, message: ...}` when paused, else `None`).

- [ ] **Step 1: Write failing unit tests across all 5 test files**
  - `test_protocol.py`: `test_gav1_round_trip`, `test_gav1_rejects_corrupt_frames` (Review Focus #1: short header, bad magic, `meta_json_len` exceeding payload, invalid UTF-8 meta, empty JPEG payload), `test_jsonrpc_request_and_parse`.
  - `test_config.py`: `test_find_godot_explicit_env_and_missing`, `test_find_godot_prefers_console_exe_on_windows`, `test_generate_token_length_64_hex`.
  - `test_discovery.py`: `test_discovery_lists_valid_and_selects_by_project_or_newest`, `test_discovery_skips_corrupt_and_prunes_dead_pids` (Review Focus #2: corrupt JSON file + dead PID JSON + live current-PID JSON).
  - `test_frame_buffer.py`: `test_ring_buffer_evicts_by_count_and_bytes`, `test_stitch_contact_sheet_2x2_and_3x3_produces_jpeg`, `test_export_clip_animated_webp_and_gif_without_ffmpeg`.
  - `test_pause_gate.py`: `test_pause_blocks_mutating_allows_readonly_and_independent_peek`.

- [ ] **Step 2: Run tests to verify all fail**
  - Run: `uv run pytest tests/test_protocol.py tests/test_config.py tests/test_discovery.py tests/test_frame_buffer.py tests/test_pause_gate.py -v`
  - Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement `protocol.py`, `config.py`, `discovery.py`, `frame_buffer.py`, `pause_gate.py`**
  - `protocol.py`: `<4sIQQHHI` struct format (exact 32 bytes little-endian); reject any payload `< 32` bytes, `magic != b"GAV1"`, `32 + meta_len >= len(payload)` (must have at least 1 byte of JPEG), invalid UTF-8/non-dict JSON.
  - `config.py`: Windows `OpenProcess` / `C:\Program Files\Godot*` scan preferring `*_console.exe`; cross-platform `get_sessions_dir()`.
  - `discovery.py`: Windows `ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)` + `GetExitCodeProcess` (`259 == STILL_ACTIVE`) for accurate PID liveness on Windows, `os.kill(pid, 0)` on POSIX.
  - `frame_buffer.py`: Pillow `ImageDraw` stamps compact tile labels (`#1 t=120 +0.15s`) on high-contrast dark badge in top-left of each tile.

- [ ] **Step 4: Run tests to verify all PASS**
  - Run: `uv run pytest tests/test_protocol.py tests/test_config.py tests/test_discovery.py tests/test_frame_buffer.py tests/test_pause_gate.py -v`
  - Expected: PASS (all green).

- [ ] **Step 5: Commit**
  - `git add server/src/godot_livemcp/ tests/test_protocol.py tests/test_config.py tests/test_discovery.py tests/test_frame_buffer.py tests/test_pause_gate.py`
  - `git commit -m "feat(server): add GAV1 codec, Godot discovery, session scanner, frame buffer, and pause gate"`

---

### Task 3: Godot Addon Foundation (`bridge_entry.gd`, `agent_bridge.gd`, `session_discovery.gd`, `ws_server.gd`)

**Files:**
- Create: `addons/godot_livemcp/plugin.cfg`
- Create: `addons/godot_livemcp/plugin.gd`
- Create: `addons/godot_livemcp/runtime/bridge_entry.gd`
- Create: `addons/godot_livemcp/runtime/agent_bridge.gd`
- Create: `addons/godot_livemcp/runtime/session_discovery.gd`
- Create: `addons/godot_livemcp/runtime/ws_server.gd`
- Modify: `project.godot` (enable plugin + autoload `GodotLiveMCP="*res://addons/godot_livemcp/runtime/bridge_entry.gd"`)
- Test: `tests/test_addon_foundation.py`

**Interfaces:**
- Produces (Godot autoload global `GodotLiveMCP`):
  - `is_active() -> bool`
  - `register_telemetry(key: String, provider: Callable) -> void`
  - `unregister_telemetry(key: String) -> void`
  - `get_virtual_mouse_position() -> Vector2`
- Produces (JSON-RPC 2.0 on `ws://127.0.0.1:<port>`):
  - `auth(token: String, client_name: String, protocol_version: int, viewer_url: String = "", force_takeover: bool = false) -> {authenticated: true, godot_version, renderer, headless, project_name, capabilities}`
  - `ping() -> {pong: true, physics_tick: int, timestamp_ms: int}`
- Produces (Session manifest `<sessions_dir>/<pid>.json`):
  - Exact schema from Spec Section 5.2, updated atomically on `listening` / `connected` / `viewer_active` / disconnect, deleted on exit.

- [ ] **Step 1: Write failing live Godot tests in `tests/test_addon_foundation.py`**
  - `test_addon_scripts_zero_warnings_check`: runs Godot `--headless --quit` and checks zero `SCRIPT ERROR` and zero `WARNING` from `addons/godot_livemcp`.
  - `test_session_manifest_written_and_cleaned_on_exit`: spawns headless Godot with `GODOT_LIVEMCP_PORT=0`, verifies `<pid>.json` appears with valid 64-char hex token and schema fields, closes Godot, verifies `<pid>.json` deleted.
  - `test_ws_auth_rejects_bad_token_preauth_command_and_timeout`: connects raw `aiohttp` WS client, tests (a) sending `ping` before `auth` closes with `4001`, (b) wrong token returns `AUTH_FAILED` and closes `4001`, (c) idle socket closes `4001` after ~2s, (d) valid token authenticates, updates manifest `status="connected"` + `connected_client_name` + `viewer_url`, and responds to `ping`.
  - `test_ws_session_busy_and_force_takeover`: second client without `force_takeover` gets `SESSION_BUSY` (`-32010`); with `force_takeover: true` cleanly disconnects first client and attaches.
  - `test_ws_port_fallback_when_busy` (Review Focus #3): pre-bind a local TCP socket on a chosen port, pass that port in `GODOT_LIVEMCP_PORT`, assert Godot falls back to an ephemeral free port and writes that actual port to `<pid>.json`.

- [ ] **Step 2: Run failing tests**
  - Run: `uv run pytest tests/test_addon_foundation.py -v`
  - Expected: FAIL (addon files missing).

- [ ] **Step 3: Implement `plugin.cfg`, `plugin.gd`, `bridge_entry.gd`, `session_discovery.gd`, `ws_server.gd`, `agent_bridge.gd` and enable in `project.godot`**
  - `bridge_entry.gd`: disables all callbacks (`set_process(false)`, `set_physics_process(false)`, `set_process_input(false)`, `set_process_unhandled_input(false)`); checks `OS.is_debug_build()`, `OS.get_environment("GODOT_LIVEMCP_DISABLE") != "1"`, and `ResourceLoader.exists("res://addons/godot_livemcp/runtime/agent_bridge.gd")`; dynamically loads and adds `agent_bridge.gd`.
  - `agent_bridge.gd`: `process_mode = Node.PROCESS_MODE_ALWAYS`; coordinates `session_discovery`, `ws_server`, and future submodules (`view_rig`, `input_driver`, `time_controller`, `telemetry`, `log_capture`).
  - `ws_server.gd`: `TCPServer` bound to `127.0.0.1`, `WebSocketPeer` with `outbound_buffer_size = 4194304`, `inbound_buffer_size = 1048576`, `max_queued_packets = 64`; `PENDING_AUTH` 2.0s deadline; clean `4001` close; `send_gav1_packet(bytes)` checking `get_current_outbound_buffered_amount() < 524288`.
  - `session_discovery.gd`: uses `OS.get_environment("LOCALAPPDATA")` on Windows (fallback `OS.get_cache_dir()`), writes `<pid>.json.tmp` and renames to `<pid>.json`, cleans up in `_exit_tree()` and `NOTIFICATION_WM_CLOSE_REQUEST`.

- [ ] **Step 4: Run tests to verify PASS**
  - Run: `uv run pytest tests/test_addon_foundation.py -v`
  - Expected: PASS (all 5 integration tests green on Godot 4.7.2).

- [ ] **Step 5: Commit**
  - `git add project.godot addons/godot_livemcp/ tests/test_addon_foundation.py`
  - `git commit -m "feat(addon): implement release-safe autoload stub, session discovery, and authenticated WS server"`

---

### Task 4: Godot Phase 0 Capture (`view_rig.gd` Main Viewport) + Companion `GodotClient` & Process Manager

**Files:**
- Create: `addons/godot_livemcp/runtime/view_rig.gd` (Phase 0 `main` capture + `WorkerThreadPool` JPEG + `GAV1` framing + `--headless` guard + idle 0 FPS)
- Modify: `addons/godot_livemcp/runtime/agent_bridge.gd` (wire `stream.set_enabled` and `view.capture_once`)
- Create: `server/src/godot_livemcp/godot_client.py`
- Test: `tests/test_phase0_capture.py`

**Interfaces:**
- Consumes: `protocol.py`, `config.py`, `discovery.py`, `frame_buffer.py`, `ws_server.gd`.
- Produces (Godot JSON-RPC):
  - `stream.set_enabled(enabled: bool, fps: int = 15, jpeg_quality: float = 0.75) -> {stream_enabled: bool, fps: int}`
  - `view.capture_once(view_override: dict | None = None, jpeg_quality: float = 0.75) -> {frame_id, width, height, timestamp_ms, physics_tick, meta, jpeg_base64}` (returns JSON-RPC error `HEADLESS_RENDERING_UNAVAILABLE` `-32020` in headless mode without blocking!).
- Produces (`godot_client.py`):
  - `GodotSessionManager(config: ServerConfig, frame_buffer: FrameRingBuffer, on_event: Callable | None = None)`:
    - `async launch(project_path: str, scene: str | None = None, godot_path: str | None = None, headless: bool = False, extra_args: list[str] | None = None) -> dict`
    - `async connect(project_path: str | None = None, pid: int | None = None, port: int | None = None, token: str | None = None, force_takeover: bool = False) -> dict`
    - `async stop(force_kill: bool = False) -> dict`
    - `async rpc(method: str, params: dict | None = None, timeout: float = 10.0) -> dict`
    - `async set_stream_enabled(enabled: bool, fps: int = 15) -> None`
    - `set_viewer_url(url: str | None) -> None`
    - `get_process_logs(since_id: int = 0) -> list[dict]`
    - `is_connected: bool`, `managed_pid: int | None`, `session_info: dict | None`

- [ ] **Step 1: Write failing integration tests in `tests/test_phase0_capture.py`**
  - `test_headless_capture_returns_error_without_deadlock`: `launch(headless=True)` -> `rpc("view.capture_once")` returns `HEADLESS_RENDERING_UNAVAILABLE` in `< 2s` while `ping` succeeds.
  - `test_windowed_launch_captures_non_blank_main_jpeg_and_streams_gav1`: `launch(headless=False)` -> `rpc("view.capture_once")` decodes valid JPEG with non-zero pixel variance (`ImageStat.Stat(img).stddev` > 1.0); enabling `stream.set_enabled(True, fps=10)` delivers >= 3 `GAV1` frames into `FrameRingBuffer`, disabling returns to 0 FPS.
  - `test_f5_attach_connect_and_stop_does_not_kill_external_process`: spawns independent Godot subprocess (simulating F5), connects via `connect(project_path=...)`, verifies `ping` and `capture_once`, calls `stop(force_kill=False)`, verifies external Godot PID is still alive (then test cleans it up).
  - `test_stdout_stderr_captured_from_managed_launch`: verifies `get_process_logs()` captures startup output from Godot console process.

- [ ] **Step 2: Run failing tests**
  - Run: `uv run pytest tests/test_phase0_capture.py -v`
  - Expected: FAIL (`godot_client` / `view_rig` missing).

- [ ] **Step 3: Implement `addons/godot_livemcp/runtime/view_rig.gd` (Phase 0) and `server/src/godot_livemcp/godot_client.py`**
  - `view_rig.gd`: checks `DisplayServer.get_name() == "headless"` immediately; encodes JPEG via `WorkerThreadPool.add_task()` (one in-flight encode slot for stream, dedicated completion polling in `_process` so main thread never blocks); builds `GAV1` binary frame with `StreamPeerBuffer` (little-endian) + `meta_json`.
  - `godot_client.py`: launches Godot with `GODOT_LIVEMCP_TOKEN` + `GODOT_LIVEMCP_PORT=0`, pipes `stdout`/`stderr` into an async ring buffer (never echoing to Companion `stdout`), connects WS + authenticates + propagates `viewer_url`, auto-reconnects with exponential backoff (`250ms..2000ms`) if the game restarts.

- [ ] **Step 4: Run tests to verify PASS**
  - Run: `uv run pytest tests/test_phase0_capture.py -v`
  - Expected: PASS (all 4 tests green on live Godot 4.7.2).

- [ ] **Step 5: Commit**
  - `git add addons/godot_livemcp/runtime/view_rig.gd addons/godot_livemcp/runtime/agent_bridge.gd server/src/godot_livemcp/godot_client.py tests/test_phase0_capture.py`
  - `git commit -m "feat: add Phase 0 main viewport JPEG capture, GAV1 streaming, and Companion GodotClient"`

---

### Task 5: Companion Web Server Auth (`web_server.py`), Phase 0 MCP Server (`mcp_server.py`) & CLI (`cli.py`)

**Files:**
- Create: `server/src/godot_livemcp/web_server.py`
- Create: `server/src/godot_livemcp/mcp_server.py`
- Create: `server/src/godot_livemcp/cli.py`
- Create: `server/src/godot_livemcp/viewer/index.html`, `server/src/godot_livemcp/viewer/app.js` (minimal Phase 0 canvas stream; full design-system UI built in Task 10)
- Test: `tests/test_web_server_auth.py`, `tests/test_mcp_stdio.py`

**Interfaces:**
- Consumes: `config.py`, `protocol.py`, `discovery.py`, `frame_buffer.py`, `pause_gate.py`, `godot_client.py`.
- Produces (`web_server.py`):
  - `ViewerWebServer(config: ServerConfig, session: GodotSessionManager, frame_buffer: FrameRingBuffer, pause_gate: PauseGate)`:
    - `async start() -> str` (returns authenticated viewer URL `http://127.0.0.1:<port>/?token=<viewer_token>`)
    - `async stop() -> None`
    - `viewer_url: str`, `viewer_token: str`, `port: int`
    - `broadcast_frame(frame_bytes: bytes) -> None`, `broadcast_event(event: dict) -> None`
    - `open_in_browser() -> dict[str, Any]` (tries Chrome/Edge/Brave `--app=<url>`, fallback `webbrowser.open`)
  - Endpoints: `GET /`, `GET /ws/viewer`, `GET /api/snapshot`, `POST /api/clip`, `GET /stream.mjpg`.
- Produces (`mcp_server.py`):
  - `create_mcp_server(session, web_server, frame_buffer, pause_gate) -> FastMCP`
  - Phase 0 tools: `godot_launch`, `godot_list_sessions`, `godot_connect`, `godot_stop`, `godot_open_viewer`, `godot_look`.
- Produces (`cli.py`):
  - `main(argv: list[str] | None = None) -> None` supporting `--transport stdio|streamable-http`, `--mcp-port`, `--viewer-port`, `--public-mjpg`, `--log-file`.

- [ ] **Step 1: Write failing tests in `tests/test_web_server_auth.py` and `tests/test_mcp_stdio.py`**
  - `test_web_server_auth.py`:
    - `test_ws_and_api_reject_missing_or_wrong_token_and_bad_origin`: verifies `401`/`403` when `token` missing/wrong OR `Origin: https://evil.example` on `/ws/viewer`, `/api/snapshot`, `/api/clip`, `/stream.mjpg`.
    - `test_ws_accepts_query_or_first_frame_auth_token`: verifies both `?token=<t>` and first-frame `{"type":"auth","token":"<t>"}` succeed with valid local `Host`/`Origin`.
    - `test_public_mjpg_flag_allows_unauthenticated_stream`: with `public_mjpg=True`, `GET /stream.mjpg` works without token while `/ws/viewer` still requires token.
    - `test_viewer_port_fallback_when_busy` (Review Focus #3): occupy `8765`, start `ViewerWebServer`, assert it binds an ephemeral port cleanly.
  - `test_mcp_stdio.py`:
    - `test_stdio_stdout_contains_only_jsonrpc` (Review Focus #4): spawns `uv run godot-livemcp` over stdio pipes, sends MCP `initialize` + `tools/list` + `godot_launch` (headless on `repo_root`) + `godot_stop`, parses EVERY line from `stdout` as strict JSON-RPC without any stray log lines.

- [ ] **Step 2: Run failing tests**
  - Run: `uv run pytest tests/test_web_server_auth.py tests/test_mcp_stdio.py -v`
  - Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement `web_server.py`, `mcp_server.py`, `cli.py`, and minimal Phase 0 `viewer/index.html` + `app.js`**
  - Strictly configure Python `logging` to `sys.stderr` ONLY; pass `access_log=None` to `aiohttp.web.AppRunner`.
  - When first `/ws/viewer` or `/stream.mjpg` client connects, call `session.set_stream_enabled(True)`; when last disconnects, call `session.set_stream_enabled(False)` (0 FPS idle!).
  - `godot_look` returns `[ImageContent(type="image", data=..., mimeType="image/jpeg"), TextContent(type="text", text=json.dumps(meta))]` via `FastMCP` `Image` helper.

- [ ] **Step 4: Run tests to verify PASS**
  - Run: `uv run pytest tests/test_web_server_auth.py tests/test_mcp_stdio.py -v`
  - Expected: PASS (Phase 0 vertical slice complete end-to-end!).

- [ ] **Step 5: Commit**
  - `git add server/src/godot_livemcp/ tests/test_web_server_auth.py tests/test_mcp_stdio.py`
  - `git commit -m "feat(server): add authenticated aiohttp web server, Phase 0 MCP tools, and stdio CLI"`

---

## Phase 1: Universal Camera, Input, and Time Control (Tasks 6..7)

### Task 6: Universal Camera Rig (`detached_3d`, `detached_2d`, Orbit Presets, `9:16` Portrait & Dual Agent/Peek Configs)

**Files:**
- Modify: `addons/godot_livemcp/runtime/view_rig.gd`
- Modify: `addons/godot_livemcp/runtime/agent_bridge.gd` (wire `view.set_config`, `view.set_peek`, `view.clear_peek`)
- Modify: `server/src/godot_livemcp/mcp_server.py` (add `godot_set_view`, enhance `godot_look` with temporary view override)
- Modify: `server/src/godot_livemcp/web_server.py` (forward viewer Camera Peek WS messages to `view.set_peek` / `view.clear_peek` and update `pause_gate.set_peek`)
- Test: `tests/test_camera_rig.py`

**Interfaces:**
- Produces (Godot JSON-RPC):
  - `view.set_config(config: dict) -> dict` (updates `agent_view_config`; fields: `view_source: "main"|"detached_3d"|"detached_2d"`, `camera_mode: "free_3d"|"orbit_3d"|"free_2d"|"follow_2d"`, `preset: "side_right"|"side_left"|"front"|"back"|"top"|"three_quarter"|"low_angle"|null`, `target_path`, `target_pos`, `position`, `rotation_deg`, `look_at`, `yaw_deg`, `pitch_deg`, `distance`, `offset`, `follow_target_yaw`, `projection: "perspective"|"orthogonal"`, `fov`, `ortho_size`, `near`, `far`, `cull_mask`, `zoom`, `aspect_preset: "landscape_sd"|"landscape_md"|"landscape_hd"|"portrait_md"|"portrait_hd"|"square"|null`, `width`, `height` clamped `160..1920`).
  - `view.set_peek(config: dict) -> dict` (sets `peek_active = true` and updates `human_peek_config`).
  - `view.clear_peek() -> dict` (sets `peek_active = false`, restores stream to `agent_view_config`).
- Produces (MCP tool):
  - `godot_set_view(...) -> dict`

- [ ] **Step 1: Write failing live Godot tests in `tests/test_camera_rig.py`**
  - `test_detached_3d_portrait_9_16_and_orbit_presets`: launches `demo/main_3d.tscn`, sets `detached_3d` + `portrait_md` (`540x960`) + `orbit_3d` around `/root/Main3D/Player` with `preset="side_right"`, asserts JPEG dimensions `540x960` and non-blank; switches to `preset="top"` and asserts image hash differs from `side_right`; verifies camera inherits `cull_mask` and `environment` from main `Camera3D`.
  - `test_detached_2d_free_and_follow`: launches `demo/main_2d.tscn`, switches to `detached_2d` `follow_2d` on `/root/Main2D/Player2D` with `zoom=1.5`, asserts non-blank JPEG and `meta["canvas_layer_note"]` present.
  - `test_independent_peek_isolates_agent_look_from_human_stream`: sets agent config to `portrait_md` (`540x960`), activates `view.set_peek` with `landscape_sd` (`640x360`), starts stream, asserts streamed `GAV1` frames are `640x360`, calls `view.capture_once` (agent look), asserts returned agent JPEG is `540x960` AND stream stays `640x360`, then calls `view.clear_peek` and asserts stream snaps back to `540x960`.
  - `test_resolution_clamping_160_to_1920`: verifies custom sizes clamp safely to `160..1920`.

- [ ] **Step 2: Run failing tests**
  - Run: `uv run pytest tests/test_camera_rig.py -v`
  - Expected: FAIL (`view.set_config` not implemented).

- [ ] **Step 3: Implement full `view_rig.gd` (dual configs, lazy `SubViewport` 3D/2D, Forward+ `RenderingDevice.texture_get_data_async` + GL Compatibility `UPDATE_ONCE`, orbit math & presets, camera attribute inheritance, `force_draw_when_unfocused`) and wire MCP + Web Server**
  - Off-stream agent capture while `peek_active == true` saves/restores `SubViewport` size & camera transform and skips broadcasting that capture onto the live stream.

- [ ] **Step 4: Run tests to verify PASS**
  - Run: `uv run pytest tests/test_camera_rig.py -v`
  - Expected: PASS (all 4 tests green).

- [ ] **Step 5: Commit**
  - `git add addons/godot_livemcp/runtime/view_rig.gd addons/godot_livemcp/runtime/agent_bridge.gd server/src/godot_livemcp/mcp_server.py server/src/godot_livemcp/web_server.py tests/test_camera_rig.py`
  - `git commit -m "feat(camera): add detached 3D/2D SubViewport, 9:16 portrait, orbit presets, and dual Agent/Peek configs"`

---

### Task 7: Tick-Accurate Input Driver (`input_driver.gd`), 3-Tier Mouse & Time Control (`time_controller.gd`)

**Files:**
- Create: `addons/godot_livemcp/runtime/input_driver.gd`
- Create: `addons/godot_livemcp/runtime/time_controller.gd`
- Modify: `addons/godot_livemcp/runtime/agent_bridge.gd`, `addons/godot_livemcp/runtime/bridge_entry.gd` (`get_virtual_mouse_position` wiring)
- Modify: `server/src/godot_livemcp/mcp_server.py` (`godot_list_actions`, `godot_input`, `godot_run_sequence`, `godot_time_control`)
- Modify: `server/src/godot_livemcp/web_server.py` (Pause Agent triggers `input.cancel_all`)
- Test: `tests/test_input_and_time.py`

**Interfaces:**
- Consumes: `view_rig.gd` (for inline sequence captures), `pause_gate.py`, `frame_buffer.py` (`stitch_contact_sheet`).
- Produces (Godot JSON-RPC):
  - `input.list_actions() -> {game_actions: [...], builtin_ui_actions: [...]}`
  - `input.send(kind, action?, key?, mode?, duration_ticks?, duration_ms?, position?, button?, delta?, warp_mouse?, wait: bool = true) -> {ok, completed, started_tick, ended_tick, active_actions}`
  - `input.run_sequence(steps: list[dict], capture_interval_ticks: int = 0, capture_interval_ms: int = 0, max_captures: int = 9) -> {ok, timeline: [...], frames: [{label, physics_tick, timestamp_ms, jpeg_base64}]}`
  - `input.cancel_all() -> {released: [...]}`
  - `time.control(command: "pause"|"resume"|"set_time_scale"|"step_ticks", time_scale?: float, ticks?: int, capture_after?: bool) -> {paused, time_scale, physics_tick, frame?}`
- Produces (MCP tools):
  - `godot_list_actions`, `godot_input`, `godot_run_sequence`, `godot_time_control`.

- [ ] **Step 1: Write failing live Godot tests in `tests/test_input_and_time.py`**
  - `test_list_actions_separates_game_and_builtin_ui`: asserts `move_forward`, `jump`, `sprint` in `game_actions` and `ui_accept` in `builtin_ui_actions`.
  - `test_blocking_input_hold_moves_player_3d_and_2d`: sends `input.send(kind="action", action="move_forward", mode="hold", duration_ticks=20, wait=True)`, asserts response arrives after >= 20 physics ticks and player moved along movement axis.
  - `test_run_sequence_with_inline_captures_produces_contact_sheet`: runs a jump + move sequence with `capture_interval_ticks=6` (or explicit `{type: "capture"}` steps), verifies Godot returns >= 3 captured frames and `godot_run_sequence` MCP tool stitches a valid JPEG contact-sheet.
  - `test_time_control_pause_and_deterministic_step_ticks`: pauses SceneTree, confirms WS `ping` still answers (`PROCESS_MODE_ALWAYS`), verifies `physics_tick` stops advancing game movement while paused, calls `step_ticks(ticks=10, capture_after=True)` with a held input, confirms exact 10-tick advancement, post-step paused state, and non-blank frame.
  - `test_mouse_isolated_and_warp_mouse_blocked_by_default`: verifies isolated `mouse_move` updates `GodotLiveMCP.get_virtual_mouse_position()`, and `warp_mouse=True` returns `PERMISSION_DENIED` (`-32030`) when `allow_warp_mouse=false`.
  - `test_disconnect_and_pause_release_held_inputs` (Review Focus #5): presses `move_forward` (`mode="press"`), verifies `active_actions` includes `move_forward`, triggers `input.cancel_all` (and separately tests abrupt WS disconnect + reconnect), verifies `active_actions` is empty and player decelerates to rest.

- [ ] **Step 2: Run failing tests**
  - Run: `uv run pytest tests/test_input_and_time.py -v`
  - Expected: FAIL (`input.*` / `time.control` not implemented).

- [ ] **Step 3: Implement `input_driver.gd`, `time_controller.gd`, wire `agent_bridge.gd` (including auto-release on WS disconnect) and MCP tools**
  - Every `InputEvent` freshly constructed per call + `Input.flush_buffered_events()`.
  - `step_ticks(N)` unpauses -> counts exactly `N` `_physics_process` ticks -> re-pauses -> triggers one `UPDATE_ONCE` capture when `capture_after=true`.
  - `godot_input`, `godot_run_sequence`, `godot_time_control` check `pause_gate.check_mutating_allowed(...)` before sending to Godot.

- [ ] **Step 4: Run tests to verify PASS**
  - Run: `uv run pytest tests/test_input_and_time.py -v`
  - Expected: PASS (all 6 tests green).

- [ ] **Step 5: Commit**
  - `git add addons/godot_livemcp/runtime/ server/src/godot_livemcp/mcp_server.py server/src/godot_livemcp/web_server.py tests/test_input_and_time.py`
  - `git commit -m "feat(control): add tick-accurate input driver, 3-tier mouse, inline sequence capture, and time control"`

---

## Phase 2: Full Telemetry, Dynamic Logger & Burst Contact-Sheet (Tasks 8..9)

### Task 8: Universal & Zero-Coupling Telemetry (`telemetry.gd`), Physics Queries & Opt-In `godot_call_method`

**Files:**
- Create: `addons/godot_livemcp/runtime/telemetry.gd`
- Modify: `addons/godot_livemcp/runtime/agent_bridge.gd`, `addons/godot_livemcp/runtime/bridge_entry.gd` (`register_telemetry` / `unregister_telemetry` forwarding)
- Modify: `server/src/godot_livemcp/mcp_server.py` (`godot_scene_tree`, `godot_inspect_node`, `godot_telemetry`, `godot_physics_query`, `godot_call_method`)
- Test: `tests/test_telemetry_and_physics.py`

**Interfaces:**
- Produces (Godot JSON-RPC):
  - `telemetry.scene_tree(root_path="/root", max_depth=4, class_filter="", group_filter="", max_nodes=250) -> {root, node_count, truncated}`
  - `telemetry.inspect_node(node_path: str, properties: list[str] | None = None) -> {path, type, groups, properties}`
  - `telemetry.snapshot(include_performance=true, include_custom=true, snapshot_at_physics_end=true) -> {physics_tick, timestamp_ms, performance, custom_monitors, custom_providers}`
  - `telemetry.physics_query(space: "3d"|"2d", query_type: "raycast"|"sphere"|"circle", origin, target?, radius?, collision_mask=0xFFFFFFFF, exclude_paths=[], collide_with_areas=false, collide_with_bodies=true) -> {hit, results}`
  - `debug.call_method(node_path: str, method: str, args: list = []) -> {result}` (gated by `godot_livemcp/security/allow_call_method`, returns `PERMISSION_DENIED` `-32030` when false).
- Produces (MCP tools):
  - `godot_scene_tree`, `godot_inspect_node`, `godot_telemetry`, `godot_physics_query`, `godot_call_method`.

- [ ] **Step 1: Write failing live Godot tests in `tests/test_telemetry_and_physics.py`**
  - `test_scene_tree_filtering_and_max_nodes_truncation`: verifies `group_filter="agent_telemetry"` finds `Player`, and `max_nodes=3` sets `truncated=True`.
  - `test_inspect_node_variant_serialization`: inspects `/root/Main3D/Player`, verifies `position` (`{x,y,z}`), `global_transform` (basis/origin), and non-JSON Godot types serialize cleanly without error.
  - `test_telemetry_performance_and_custom_agent_telemetry_group`: verifies `FPS`, `TIME_PHYSICS_PROCESS`, and custom provider dict from `Player.get_agent_telemetry()` (`position`, `velocity`, `on_floor`, `stamina`).
  - `test_physics_query_3d_raycast_and_sphere_and_2d_raycast`: downward raycast from above `Floor` hits `Floor` on layer 1; raycast toward `Wall` hits `Wall` on layer 2; 2D raycast in `demo/main_2d.tscn` hits `Obstacle2D`.
  - `test_call_method_denied_by_default_and_allowed_when_opted_in`: asserts `PERMISSION_DENIED` by default, and succeeds invoking `teleport_to` when `allow_call_method` setting is enabled in a temporary test project copy (or override).

- [ ] **Step 2: Run failing tests**
  - Run: `uv run pytest tests/test_telemetry_and_physics.py -v`
  - Expected: FAIL (`telemetry.*` / `debug.call_method` not implemented).

- [ ] **Step 3: Implement `telemetry.gd`, wire `agent_bridge.gd` and MCP tools**
  - Variant serializer handles `Vector2/3/4`, `Vector2i/3i/4i`, `Transform2D/3D`, `Basis`, `Quaternion`, `AABB`, `Rect2`, `Color`, `NodePath`, `RID`, nested arrays/dicts with max depth `6` and max items `100`.
  - `snapshot_at_physics_end=true` queues completion on next end-of-physics-tick `call_deferred` so multi-node physics state is consistent.

- [ ] **Step 4: Run tests to verify PASS**
  - Run: `uv run pytest tests/test_telemetry_and_physics.py -v`
  - Expected: PASS (all 5 tests green).

- [ ] **Step 5: Commit**
  - `git add addons/godot_livemcp/runtime/telemetry.gd addons/godot_livemcp/runtime/agent_bridge.gd addons/godot_livemcp/runtime/bridge_entry.gd server/src/godot_livemcp/mcp_server.py tests/test_telemetry_and_physics.py`
  - `git commit -m "feat(telemetry): add scene tree, Variant inspector, physics queries, custom providers, and opt-in call_method"`

---

### Task 9: Dynamic Godot 4.5+ `Logger` Capture (`log_capture.gd`), `godot_logs` & Standalone `godot_capture_burst`

**Files:**
- Create: `addons/godot_livemcp/runtime/log_capture.gd`
- Modify: `addons/godot_livemcp/runtime/agent_bridge.gd` (register logger, push `event.log`, handle `logs.get`)
- Modify: `server/src/godot_livemcp/mcp_server.py` (`godot_logs`, `godot_capture_burst`)
- Test: `tests/test_logs_and_burst.py`

**Interfaces:**
- Produces (Godot JSON-RPC):
  - `logs.get(since_id: int = 0, level: str = "all", limit: int = 100) -> {engine_logger: bool, last_id: int, entries: [{id, timestamp_ms, level, message, function, file, line, backtrace}]}`
  - Server push notification: `event.log`
- Produces (MCP tools):
  - `godot_logs(since_id: int = 0, level: str = "all", limit: int = 100)` (merges Godot `Logger` entries with Companion subprocess `stdout`/`stderr` fallback on 4.4).
  - `godot_capture_burst(count: int = 4, interval_ms: int = 150, view_override: dict | None = None)` (captures `2..9` frames via `view.capture_once`, returns single Pillow labeled contact-sheet `ImageContent` + per-frame metadata).

- [ ] **Step 1: Write failing live Godot tests in `tests/test_logs_and_burst.py`**
  - `test_dynamic_logger_captures_warning_and_error_without_recursion`: verifies `engine_logger == True` on Godot 4.7.2, triggers a test `push_warning` / `push_error` in `demo/main_3d.gd` (e.g. via dedicated test signal/scene flag or harmless warning trigger), verifies `logs.get` returns structured entry with `file`, `line`, `level`, and `since_id` pagination works cleanly.
  - `test_godot_capture_burst_returns_2x2_labeled_jpeg_contact_sheet`: calls `godot_capture_burst(count=4, interval_ms=80)` on windowed `demo/main_3d.tscn`, verifies valid JPEG dimensions match `2x2` grid and non-blank.
  - `test_stream_mjpg_delivers_valid_multipart_jpeg_frames`: connects to `GET /stream.mjpg?token=...` while windowed demo runs, parses >= 2 multipart `--frame` JPEG chunks, verifies each decodes cleanly with Pillow.

- [ ] **Step 2: Run failing tests**
  - Run: `uv run pytest tests/test_logs_and_burst.py -v`
  - Expected: FAIL (`logs.get` / `godot_capture_burst` not implemented).

- [ ] **Step 3: Implement `log_capture.gd` (dynamic `GDScript.new()` subclass of `Logger` ONLY when `ClassDB.class_exists("Logger") and OS.has_method("add_logger")`, Mutex-protected 500-entry ring buffer, zero `push_error`/`push_warning` inside callbacks) and MCP tools `godot_logs` + `godot_capture_burst`**

- [ ] **Step 4: Run tests to verify PASS**
  - Run: `uv run pytest tests/test_logs_and_burst.py -v`
  - Expected: PASS (all 3 tests green; all 18 MCP tools now live!).

- [ ] **Step 5: Commit**
  - `git add addons/godot_livemcp/runtime/log_capture.gd addons/godot_livemcp/runtime/agent_bridge.gd demo/ server/src/godot_livemcp/mcp_server.py tests/test_logs_and_burst.py`
  - `git commit -m "feat(observability): add dynamic Godot 4.5+ Logger capture, godot_logs, and burst contact-sheet"`

---

## Phase 3: Live Web Viewer, Editor Integration & Asset Library Release v0.1 (Tasks 10..12)

### Task 10: Token-Driven Live Web Viewer (`viewer/`) + UI, Accessibility & Playwright Gates

**Files:**
- Create: `server/src/godot_livemcp/viewer/tokens.json` (DTCG 3-tier token source: primitive -> semantic -> component)
- Create: `server/src/godot_livemcp/viewer/tokens.css` (generated/derived single CSS custom-property layer)
- Create: `server/src/godot_livemcp/viewer/styles.css` (mobile-first base, dark precision-studio monitor aesthetic, all 8 interactive states, zero raw hex/px/ms hardcodes, zero single-side border bars)
- Modify: `server/src/godot_livemcp/viewer/index.html`, `server/src/godot_livemcp/viewer/app.js`
- Modify: `server/src/godot_livemcp/web_server.py` (push live MCP activity events, periodic telemetry updates, recording start/stop state, `godot_open_viewer` `--app` window launcher)
- Test: `tests/test_viewer_ui.py`

**Interfaces:**
- Consumes: `web_server.py` (`/ws/viewer`, `/api/snapshot`, `/api/clip`), `pause_gate.py`.
- Produces (Viewer WS client -> server commands):
  - `{"type": "auth", "token": "..."}`
  - `{"type": "pause_agent"}`, `{"type": "resume_agent"}`
  - `{"type": "camera_peek", "config": {...}}`, `{"type": "return_to_agent_view"}`
  - `{"type": "record_start"}`, `{"type": "record_stop"}`
- Produces (Viewer UI):
  - Zero-build SPA with top status bar (`LIVE` / `AGENT DRIVING` / `PAUSED BY YOU` / `RECONNECTING` / `HEADLESS`), primary **Pause Agent / Resume** toggle, **Save Snapshot**, **Record Clip**, hardware `<canvas>` (`createImageBitmap`), active-keys HUD pill, Quick Camera Peek toolbar (`Main`/`Detached 3D`/`Detached 2D`, `16:9`/`9:16`/`1:1`, orbit presets, drag-to-orbit, wheel-zoom, explicit **Return to Agent View** button), and collapsible inspector (`Activity`, `Telemetry`, `Logs` tabs).
  - Zero native `<select>` (uses custom ARIA segmented buttons / listbox with full keyboard parity: Arrow keys, Home/End, Escape, `aria-expanded`).

- [ ] **Step 1: Author Taste Block and DTCG `tokens.json` + `tokens.css`, validate with token & contrast gates**
  - Run:
    - `python c:\Users\Admin\Documents\scripts\validate_tokens.py server/src/godot_livemcp/viewer/tokens.json`
    - `python c:\Users\Admin\Documents\scripts\validate_contrast.py server/src/godot_livemcp/viewer/tokens.json`
  - Expected: both exit 0 with WCAG AA pass across all foreground/background/interactive pairs.

- [ ] **Step 2: Write failing Playwright live UI test in `tests/test_viewer_ui.py`**
  - `test_viewer_live_stream_pause_peek_snapshot_and_clip`: launches Companion + windowed `demo/main_3d.tscn`, opens authenticated `viewer_url` in Playwright Chromium, verifies `<canvas>` renders non-blank live pixels, clicks **Pause Agent** and confirms badge switches to `PAUSED BY YOU` and `godot_input` returns `paused_by_user`, clicks `Detached 3D` + `9:16` and confirms **Return to Agent View** appears and resets cleanly on click, clicks **Save Snapshot** and verifies JPEG response, clicks **Record Clip** -> waits 0.5s -> stops and verifies animated WebP download, verifies Activity/Telemetry/Logs tabs populate and switch cleanly via keyboard.

- [ ] **Step 3: Implement `index.html`, `styles.css`, `app.js`, and wire activity/telemetry/recording pushes in `web_server.py`**

- [ ] **Step 4: Run Playwright live test AND all workspace UI quality gates**
  - Run: `uv run pytest tests/test_viewer_ui.py -v`
  - Run (with `DS_REQUIRE_BROWSER=1`):
    - `python c:\Users\Admin\Documents\scripts\lint_hardcodes.py server/src/godot_livemcp/viewer`
    - `python c:\Users\Admin\Documents\scripts\check_no_emoji.py server/src/godot_livemcp/viewer`
    - `python c:\Users\Admin\Documents\scripts\lint_native_select.py server/src/godot_livemcp/viewer`
    - `node c:\Users\Admin\Documents\scripts\verify_states.mjs server/src/godot_livemcp/viewer/index.html`
    - `node c:\Users\Admin\Documents\scripts\axe_audit.mjs server/src/godot_livemcp/viewer/index.html`
    - `node c:\Users\Admin\Documents\scripts\verify_responsive.mjs server/src/godot_livemcp/viewer/index.html --scale=1.25`
    - `node c:\Users\Admin\Documents\scripts\verify_keyboard.mjs server/src/godot_livemcp/viewer/index.html`
    - `node c:\Users\Admin\Documents\scripts\verify_target_size.mjs server/src/godot_livemcp/viewer/index.html`
    - `node c:\Users\Admin\Documents\scripts\verify_mobile_first.mjs server/src/godot_livemcp/viewer/index.html`
    - `node c:\Users\Admin\Documents\scripts\lint_intent.mjs server/src/godot_livemcp/viewer/index.html`
    - `node c:\Users\Admin\Documents\scripts\slop_tells.mjs --strict server/src/godot_livemcp/viewer/index.html`
  - Capture desktop & mobile screenshots via Playwright and visually inspect every control state.
  - Fix every reported error and re-run until all gates are green.

- [ ] **Step 5: Commit**
  - `git add server/src/godot_livemcp/viewer/ server/src/godot_livemcp/web_server.py tests/test_viewer_ui.py`
  - `git commit -m "feat(viewer): implement token-driven Live Web Viewer passing all a11y and UI gates"`

---

### Task 11: Godot Editor Dock (`editor/dock.gd`) & Release Export Stripper (`export_stripper.gd`)

**Files:**
- Create: `addons/godot_livemcp/editor/dock.gd`
- Create: `addons/godot_livemcp/export_stripper.gd`
- Modify: `addons/godot_livemcp/plugin.gd` (register `export_stripper.gd` via `add_export_plugin`, add/remove dock control via `add_control_to_bottom_panel` / `remove_control_from_bottom_panel`)
- Test: `tests/test_editor_and_release.py`

**Interfaces:**
- Produces (`export_stripper.gd`):
  - `extends EditorExportPlugin`
  - `should_skip_export_file(path: String, features: PackedStringArray) -> bool` (pure testable helper called by `_export_file`): returns `false` when `"debug"` in `features` OR path outside `res://addons/godot_livemcp/`; returns `false` for `res://addons/godot_livemcp/runtime/bridge_entry.gd` and `res://addons/godot_livemcp/runtime/bridge_entry.gd.uid`; returns `true` for all other files under `res://addons/godot_livemcp/`.
- Produces (`editor/dock.gd`):
  - Polls `<sessions_dir>` every 1.0s for manifests matching `ProjectSettings.globalize_path("res://")`.
  - Displays live status (`Idle` / `Listening on :<port>` / `Connected: <client>` / `Viewer Active`), security checkboxes bound to `godot_livemcp/security/allow_call_method` & `allow_warp_mouse` (with `"Applies on next game launch"` label), **Copy MCP Config** button (`build_mcp_config_json() -> String`), and **Open Web Viewer** button (enabled when `viewer_url` is non-empty).

- [ ] **Step 1: Write failing tests in `tests/test_editor_and_release.py`**
  - `test_export_stripper_skips_runtime_in_release_keeps_bridge_entry_and_keeps_all_in_debug`: runs a small GDScript verification driver via Godot `--headless -s` instantiating `export_stripper.gd` and asserting exact `should_skip_export_file` results for Release vs Debug features across `bridge_entry.gd`, `bridge_entry.gd.uid`, `agent_bridge.gd`, `ws_server.gd`, `plugin.gd`, `editor/dock.gd`, and unrelated `res://demo/main_3d.gd`.
  - `test_release_stub_is_inert_and_forwarding_helpers_noop_safely`: simulates Release environment (copied temp project containing ONLY `bridge_entry.gd` as autoload, without `agent_bridge.gd`), runs Godot headless script calling `GodotLiveMCP.is_active()`, `register_telemetry`, `unregister_telemetry`, `get_virtual_mouse_position()`, asserting `is_active() == false`, zero processing enabled, `Vector2.ZERO`, and zero errors/warnings.
  - `test_editor_dock_mcp_config_json_and_zero_warnings`: instantiates `dock.gd` in Godot headless script, validates `build_mcp_config_json()` produces valid JSON with `"command": "uvx"` and `"args": ["godot-livemcp"]`, and verifies zero GDScript warnings across `plugin.gd`, `dock.gd`, `export_stripper.gd`.

- [ ] **Step 2: Run failing tests**
  - Run: `uv run pytest tests/test_editor_and_release.py -v`
  - Expected: FAIL (`export_stripper.gd` / `dock.gd` missing).

- [ ] **Step 3: Implement `export_stripper.gd`, `editor/dock.gd`, and update `plugin.gd`**

- [ ] **Step 4: Run tests to verify PASS**
  - Run: `uv run pytest tests/test_editor_and_release.py -v`
  - Expected: PASS (all 3 tests green).

- [ ] **Step 5: Commit**
  - `git add addons/godot_livemcp/editor/ addons/godot_livemcp/export_stripper.gd addons/godot_livemcp/plugin.gd tests/test_editor_and_release.py`
  - `git commit -m "feat(editor): add Godot Editor status dock and Release export stripper"`

---

### Task 12: Godot Asset Library Packaging, Documentation & Full End-to-End Verification

**Files:**
- Create: `addons/godot_livemcp/LICENSE` (MIT License, 2026 Nionk)
- Create: `addons/godot_livemcp/README.md` (in-addon quickstart & features)
- Create: `addons/godot_livemcp/icon.svg` (clean 16:9 vector icon for Asset Library)
- Create: `README.md` (root project documentation)
- Create: `docs/protocol.md` (complete JSON-RPC 2.0 + `GAV1` binary frame spec)
- Create: `docs/clients.md` (Antigravity, Claude Code, Cursor, Windsurf setup configs)
- Create: `scripts/.gdignore`, `scripts/package_addon.py` (builds clean `dist/godot-livemcp-addon-v0.1.0.zip` containing strictly `addons/godot_livemcp/` and validates Asset Library rules)
- Test: `tests/test_packaging.py`

**Interfaces:**
- Produces:
  - `scripts/package_addon.py`: `build_addon_zip(repo_root: Path, output_zip: Path) -> Path`, `validate_addon_zip(zip_path: Path) -> list[str]` (returns empty list on pass).
  - Clean Python wheel via `uv build` including `godot_livemcp/viewer/*`.

- [ ] **Step 1: Write failing packaging & repo hygiene tests in `tests/test_packaging.py`**
  - `test_addon_zip_meets_godot_asset_library_requirements`: runs `build_addon_zip` to `tmp_path`, asserts every entry starts with `addons/godot_livemcp/`, contains `plugin.cfg` (`name="Godot LiveMCP"`, `author="Nionk"`), `LICENSE` (`MIT`, `2026`, `Nionk`), `README.md`, `icon.svg` (16:9 `viewBox`), and excludes `*.pyc`, `.git`, `server/`, `demo/`, `tests/`.
  - `test_repo_has_zero_emoji_and_zero_em_en_dashes`: scans all authored files under `addons/`, `server/`, `demo/`, `tests/`, `scripts/`, `docs/protocol.md`, `docs/clients.md`, `README.md` (excluding third-party / prior research draft if untouched) for zero emoji and zero `U+2014`/`U+2013`.
  - `test_python_wheel_bundles_viewer_static_assets`: builds wheel into `tmp_path` (`uv build --wheel --out-dir ...`) and asserts `godot_livemcp/viewer/index.html`, `tokens.css`, `styles.css`, `app.js` are packaged inside the `.whl`.

- [ ] **Step 2: Run failing tests**
  - Run: `uv run pytest tests/test_packaging.py -v`
  - Expected: FAIL (`LICENSE` / `icon.svg` / `scripts/package_addon.py` missing).

- [ ] **Step 3: Create `LICENSE`, `addons/godot_livemcp/README.md`, `addons/godot_livemcp/icon.svg`, `README.md`, `docs/protocol.md`, `docs/clients.md`, and `scripts/package_addon.py`**

- [ ] **Step 4: Run full verification suite across entire repository**
  - Run: `uv run pytest -v`
  - Run: `python scripts/package_addon.py --verify-only`
  - Run: `python c:\Users\Admin\Documents\scripts\check_no_emoji.py addons server demo scripts`
  - Expected: 100% tests PASS, zero warnings, clean Asset Library ZIP, clean Python wheel.

- [ ] **Step 5: Commit**
  - `git add addons/godot_livemcp/LICENSE addons/godot_livemcp/README.md addons/godot_livemcp/icon.svg README.md docs/protocol.md docs/clients.md scripts/.gdignore scripts/package_addon.py tests/test_packaging.py`
  - `git commit -m "docs: add Asset Library metadata, protocol/client docs, and release packaging"`
