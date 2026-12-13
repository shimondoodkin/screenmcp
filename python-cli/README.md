# ScreenMCP — Python CLI and open-source desktop client

Two small programs in plain Python, for Windows, macOS and Linux:

- **`screenmcp_desktop.py`**: the open-source desktop client. It connects this computer
  to your ScreenMCP account (or a self-hosted `mcp-server`) so an AI assistant can see and
  control it remotely, the same way the compiled tray app does. Read it before you run it.
  It talks only to the ScreenMCP API and relay you configure. It listens locally only
  during browser sign-in, on 127.0.0.1. See [Cloud client](#cloud-client-screenmcp_desktoppy-open-source-alternative-to-the-compiled-app).
- **`screenmcp_cli.py`**: a local stdio MCP server that controls **this** computer directly.
  No worker, no relay, no auth, no network.

Download `screenmcp-python-vX.Y.Z.zip` (or the wheel) from
[GitHub releases](https://github.com/shimondoodkin/screenmcp/releases), or use this folder.

## Install

    cd screenmcp/python-cli
    pip install -e .            # core
    pip install -e ".[camera]"  # + camera (opencv-python)

Or just run the file with the deps available:

    pip install mss pynput Pillow pyperclip pygetwindow
    python screenmcp_cli.py

## Configure an MCP client

Claude Code:

    claude mcp add screenmcp-local -- python /abs/path/to/screenmcp_cli.py

Or JSON (Claude Desktop `mcpServers`):

    {
      "mcpServers": {
        "screenmcp-local": {
          "command": "python",
          "args": ["/abs/path/to/screenmcp_cli.py"]
        }
      }
    }

## Coordinates

Screenshots default to 1456x819. Click/drag/scroll coordinates are in that space
and auto-scale to your real screen. Override per call with `max_width`/`max_height`
(0 = native pixels).

### Model-aware sizing

Coordinate-bearing tools (`screenshot`, `screenshot_region`, `get_screen_size`,
`click`, `drag`, `scroll`, `mouse_move`, and the other clicks) accept an optional
`model` arg: `claude` | `gemini` | `chatgpt`. When given with no explicit
`max_width`/`max_height`, the screenshot **and** the click-coordinate space are sized
to that model's vision limits (so the image the model sees and where its clicks land
share one space). Unknown/absent model → the 1456x819 default; explicit
`max_width`/`max_height` always wins. Same algorithm and canonical sizes as the
desktop clients — see [`docs/model-sizing.md`](../docs/model-sizing.md).

The HTTP servers take `model` from the connection URL (`?model=claude`); the stdio
CLI has no URL, so it's a **per-command argument** instead.

## macOS permissions

The first screenshot triggers a **Screen Recording** prompt; the first click/keypress
triggers an **Accessibility** prompt. Both attach to the app that launched python
(Terminal/iTerm/your MCP client). Grant them in
**System Settings → Privacy & Security → Screen Recording / Accessibility**, then
restart the launching app. Denied permissions surface as an `isError` tool result
naming the missing permission.

## Linux notes

Window management uses `wmctrl` (and `xdotool` for active window). Install them:
`sudo apt install wmctrl xdotool`. Wayland is best-effort; some window ops may
report `unsupported`.

## Unsupported / stubbed

- `ui_tree` — full UI Automation tree on Windows (needs `comtypes`, installed by default there);
  top-level window list on macOS/Linux, same as the compiled clients.
- `elevate` — returns `unsupported` (cannot re-launch a live stdio process elevated).
- `camera` — requires the optional `[camera]` extra.
- `play_audio` — plays WAV, MP3, OGG, FLAC or M4A with optional `volume` (Windows: built-in MCI;
  macOS: `afplay`; Linux: first of `ffplay`, `mpv`, `paplay`, `mpg123`, `aplay` found).

## Cloud client: `screenmcp_desktop.py` (open-source alternative to the compiled app)

`screenmcp_desktop.py` connects this computer to your ScreenMCP account (or a
self-hosted `mcp-server`) so Claude can control it remotely, exactly like the
compiled Windows/macOS/Linux tray app, but as readable Python. It speaks the same
protocol and command set and reuses this CLI's handlers for the actual control.

    pip install -e ".[gui]"          # gui extra = tray icon (pystray); tkinter ships with Python
    screenmcp-desktop --api-key pk_...                # headless; key is saved for next time
    SCREENMCP_API_KEY=pk_... screenmcp-desktop        # same, without the key in the process list
    screenmcp-desktop --gui                           # tray icon + settings window
    screenmcp-desktop --login                         # get a key via Google sign-in in the browser

Or without installing: `python screenmcp_desktop.py --api-key pk_...`

What it does on start:

1. Registers the device (`POST /api/devices/register`, idempotent) so it shows up in
   `list_devices`. Skip with `--no-register`; remove with `--unregister`.
2. Opens a WebSocket to the relay worker found by `POST /api/discover`, authenticates
   as `role: "phone"`, and keeps it open with backoff reconnects.
3. Listens on the worker's `/events` SSE stream for `connect` events aimed at this
   device and reconnects to the worker named there.
4. For each command: sends `{"ack": id}`, runs it, replies `{id, status, result|error}`.

Self-hosted (open-source server) mode, matching the other clients' settings:

    screenmcp-desktop --opensource-user-id local-user --opensource-api-url http://myserver:3000

In this mode it only connects when the server sends an SSE `connect` event.

Disconnect (tray or window) keeps the computer offline until you click Connect: wake-ups
from controllers are ignored meanwhile. The config file is written owner-only (0600)
because it holds the API key.

Config is **shared with the compiled client**: `config.toml` under
`%APPDATA%\screenmcp\` (Windows), `~/Library/Application Support/screenmcp/` (macOS) or
`~/.config/screenmcp/` (Linux). Running both at once with the same config means two
connections for one device ID; the worker keeps the newest. Use `--config other.toml`
to run them side by side as separate devices. `--show-config` prints the path, device
ID and mode. Logs go to stderr and `screenmcp-python.log` next to the config (rotated at 1 MB, 3 kept).

GUI notes: on Linux the tray needs a system tray (AppIndicator via `python3-gi`, or an
X11 tray); with the plain X11 backend there is no tray menu, so clicking the icon opens
the window, which has Connect/Disconnect/Quit. Install `python3-tk` if tkinter is missing.

Not implemented compared to the compiled client: the local-mode HTTP server.

## Tests

    pip install pytest
    cd screenmcp/python-cli
    python -m pytest

Unit tests mock the input/screenshot/window backends, so they run without a
display. `tests/test_stdio.py` spawns the server as a subprocess and exercises the
real JSON-RPC protocol end to end (needs the runtime deps installed in the
interpreter that runs pytest).
