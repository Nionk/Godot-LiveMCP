# MCP Client Setup and CLI Guide

Godot LiveMCP runs as a single-process Python companion (`godot-livemcp`) that speaks MCP over `stdio` (default) or `streamable-http` while hosting the embedded Live Web Viewer on `127.0.0.1:8765` (with automatic ephemeral port fallback).

## Prerequisites

- **Godot 4.4+** with `addons/godot_livemcp/` installed and enabled under **Project > Project Settings > Plugins**.
- **Python 3.12+** and [`uv`](https://docs.astral.sh/uv/) (`uvx` is bundled with `uv`).

## Standard Configuration (`uvx godot-livemcp`)

### Antigravity

Edit `~/.gemini/config/mcp_config.json` (Windows: `%USERPROFILE%\.gemini\config\mcp_config.json`):

```json
{
  "mcpServers": {
    "godot-livemcp": {
      "command": "uvx",
      "args": ["godot-livemcp"]
    }
  }
}
```

### Claude Code

Register via the Claude Code CLI:

```powershell
claude mcp add godot-livemcp -- uvx godot-livemcp
```

Or add to `.mcp.json` in your project root:

```json
{
  "mcpServers": {
    "godot-livemcp": {
      "command": "uvx",
      "args": ["godot-livemcp"]
    }
  }
}
```

### Cursor

Add to `~/.cursor/mcp.json` or `.cursor/mcp.json`:

```json
{
  "mcpServers": {
    "godot-livemcp": {
      "command": "uvx",
      "args": ["godot-livemcp"]
    }
  }
}
```

### Windsurf

Add to `~/.codeium/windsurf/mcp_config.json`:

```json
{
  "mcpServers": {
    "godot-livemcp": {
      "command": "uvx",
      "args": ["godot-livemcp"]
    }
  }
}
```

## Local Repository Development Configuration

When running directly from a local clone instead of PyPI/wheel via `uvx`, point your MCP client to `uv run --directory <repo_path> godot-livemcp`:

```json
{
  "mcpServers": {
    "godot-livemcp": {
      "command": "uv",
      "args": [
        "run",
        "--directory",
        "C:/path/to/Godot LiveMCP",
        "godot-livemcp"
      ],
      "env": {
        "GODOT_BIN": "C:/Program Files/Godot_v4.7.2-stable_win64.exe/Godot_v4.7.2-stable_win64_console.exe"
      }
    }
  }
}
```

Replace the repository path and `GODOT_BIN` path with your local locations. The **Copy MCP Config** button inside the Godot Editor **LiveMCP** dock copies the standard `uvx godot-livemcp` JSON snippet to your clipboard.

## CLI Flags

```text
godot-livemcp [options]
```

| Flag | Default | Description |
| --- | --- | --- |
| `--transport {stdio,streamable-http}` | `stdio` | MCP transport protocol. In `stdio` mode, all logs go strictly to `stderr` (or `--log-file`) and `stdout` carries only JSON-RPC framing. |
| `--mcp-port INT` | `8000` | Port bound on `127.0.0.1` when `--transport streamable-http` is selected. |
| `--viewer-port INT` | `8765` | Preferred `127.0.0.1` port for the embedded Live Web Viewer. Falls back to an ephemeral port if busy. |
| `--public-mjpg` | `false` | Opt-in flag allowing unauthenticated read-only localhost access to `/stream.mjpg`. Disabled by default. |
| `--log-file PATH` | none | Optional UTF-8 log file path. Logs are always emitted to `stderr` as well. |

Example using `streamable-http` with custom ports and a log file:

```powershell
uvx godot-livemcp --transport streamable-http --mcp-port 8010 --viewer-port 8770 --log-file ./livemcp.log
```

## Configuring `GODOT_BIN`

When `godot_launch` needs to locate Godot 4.4+, `config.py` resolves the binary in this exact order:

1. Explicit `godot_path` tool argument (fails loudly if the file does not exist).
2. `GODOT_BIN` environment variable (fails loudly if the file does not exist).
3. Cached `config.json` in the per-user config directory (`godot_path` or `godot_bin` JSON key):
   - Windows: `%LOCALAPPDATA%\godot-livemcp\config.json`
   - macOS: `~/Library/Application Support/godot-livemcp/config.json`
   - Linux: `$XDG_CONFIG_HOME/godot-livemcp/config.json` (fallback: `~/.config/godot-livemcp/config.json`)
4. `PATH` lookup (`godot_console`, `godot4_console`, `godot`, `godot4` on Windows; `godot4`, `godot` first on POSIX), preferring `*_console.exe` siblings on Windows.
5. Standard OS installation paths (`%ProgramFiles%\Godot*`, `%ProgramFiles(x86)%\Godot*`, `%LOCALAPPDATA%\Programs\Godot*` on Windows; `/Applications/Godot.app/...` on macOS; `/usr/local/bin/godot4`, `/usr/bin/godot4`, etc. on Linux).

To set `GODOT_BIN` in PowerShell for the current session:

```powershell
$env:GODOT_BIN = "C:\Program Files\Godot_v4.7.2-stable_win64.exe\Godot_v4.7.2-stable_win64_console.exe"
```

On Windows, prefer the `*_console.exe` binary so Godot stdout/stderr pipes work cleanly during launch and log fallback.

## Environment Variables Summary

| Variable | Consumer | Purpose |
| --- | --- | --- |
| `GODOT_BIN` | Companion (`config.py`) | Explicit Godot 4.4+ executable path. |
| `GODOT_LIVEMCP_PORT` | Addon (`agent_bridge.gd`) | Overrides `godot_livemcp/network/port` (`0` selects an ephemeral port). |
| `GODOT_LIVEMCP_TOKEN` | Addon (`session_discovery.gd`) | Overrides the randomly generated session auth token. |
| `GODOT_LIVEMCP_DISABLE` | Addon (`bridge_entry.gd`) | Set to `"1"` to keep the runtime bridge disabled in debug builds. |
| `GODOT_LIVEMCP_SESSIONS_DIR` | Editor dock (`editor/dock.gd`) | Optional override directory for the dock's session manifest scan. |

## Recommended Workflow

- **Editor F5 workflow**: press **F5** in Godot, then ask your assistant to call `godot_list_sessions` and `godot_connect`. Because `godot_connect` attaches to the external process, `godot_stop` detaches cleanly without killing your editor run unless `force_kill=true` is passed.
- **Automated agent workflow**: ask your assistant to call `godot_launch` with your project directory. Call `godot_open_viewer` whenever you want to watch live, peek from another camera angle, pause the agent, or export a WebP/GIF clip.
