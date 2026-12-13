#!/usr/bin/env python3
"""ScreenMCP desktop client in plain Python (open-source alternative to the compiled app).

Connects this computer to a ScreenMCP server as a controllable "phone" device,
speaking the same protocol as the Rust desktop clients (windows/, linux/, mac/):

  1. POST {api}/api/devices/register        register this device (idempotent upsert)
  2. POST {api}/api/discover                 get the relay worker URL
  3. GET  {worker}/events?device_id=...      SSE: wait for {"type":"connect","wsUrl",...}
  4. WS   {worker}                           {"type":"auth","user_id":<token>,"role":"phone",...}
  5. per command: send {"ack":id}, run it, send {"id","status":"ok"|"error","result"|"error"}

Command execution reuses the handlers from screenmcp_cli.py, so both entry points
share one implementation of screenshots, mouse, keyboard, clipboard and windows.

Headless by default. Pass --gui for a tray icon and a small settings window.

Config is shared with the compiled client: <config dir>/screenmcp/config.toml
(Windows %APPDATA%, macOS ~/Library/Application Support, Linux ~/.config).
"""
from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import os
import queue
import random
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Dict, Optional

import screenmcp_cli as cli

VERSION = "0.3.10"  # set from the release tag by .github/workflows/release.yml
DEFAULT_API_URL = "https://api.screenmcp.com"
SIGN_IN_URL = "https://screenmcp.com/auth/desktop?port={port}&state={state}"
WEBSITE_URL = "https://screenmcp.com"
DASHBOARD_URL = "https://screenmcp.com/dashboard"

log = logging.getLogger("screenmcp")


# === CONFIG ==================================================================
def config_dir() -> Path:
    """Same base directory as Rust's dirs::config_dir(), plus 'screenmcp'."""
    if cli.IS_WIN:
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    elif cli.IS_MAC:
        base = str(Path.home() / "Library" / "Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "screenmcp"


def _load_toml(path: Path) -> Dict[str, Any]:
    try:
        import tomllib  # Python 3.11+
    except ImportError:  # pragma: no cover
        import tomli as tomllib
    with open(path, "rb") as f:
        return tomllib.load(f)


def _toml_value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    return json.dumps(str(v))  # JSON string escapes are valid TOML basic strings


# Field name -> default. Names and defaults match windows/src/config.rs so the
# Python client and the compiled client can share one config file.
CONFIG_DEFAULTS: Dict[str, Any] = {
    "api_url": DEFAULT_API_URL,
    "worker_url": "",
    "token": "",
    "email": "",
    "auto_connect": True,
    "screenshot_quality": 80,
    "max_screenshot_width": 0,
    "max_screenshot_height": 0,
    "device_id": "",
    "device_name": "",            # Python-only, ignored by the Rust client
    "opensource_server_enabled": False,
    "opensource_user_id": "",
    "opensource_api_url": "",
    "local_mode_key": "",
    "local_mode_port": 6767,
}


class Config:
    def __init__(self, path: Optional[Path] = None, values: Optional[Dict[str, Any]] = None):
        # Absolute, so a relative --config still works for "Open config folder" (file URIs
        # need an absolute path) and keeps pointing at the same file if the cwd changes.
        self.path = Path(path).absolute() if path else (config_dir() / "config.toml")
        self.values: Dict[str, Any] = dict(CONFIG_DEFAULTS)
        if values:
            self.values.update(values)

    def __getattr__(self, name: str) -> Any:
        values = self.__dict__.get("values", {})
        if name in values:
            return values[name]
        raise AttributeError(name)

    def set(self, **kw: Any) -> None:
        self.values.update(kw)

    @classmethod
    def load(cls, path: Optional[Path] = None) -> "Config":
        cfg = cls(path)
        if cfg.path.exists():
            try:
                cfg.values.update(_load_toml(cfg.path))
            except Exception as e:
                log.warning("failed to parse %s: %s (using defaults)", cfg.path, e)
        if not cfg.device_id:
            cfg.values["device_id"] = secrets.token_hex(16)  # 128-bit, like the Rust client
            log.info("generated new device_id %s", cfg.device_id)
            cfg.save()
        return cfg

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lines = []
        for k, v in self.values.items():
            # Rust models these as Option<_>: an absent key means "not set".
            if k in ("worker_url", "max_screenshot_width", "max_screenshot_height") and not v:
                continue
            if isinstance(v, (str, bool, int, float)):
                lines.append(f"{k} = {_toml_value(v)}")
        tmp = self.path.with_suffix(".tmp")
        # The file holds the API key: create it owner-only (0600) from the start, so it is
        # never readable by other users, not even between writing and renaming.
        try:
            os.unlink(tmp)  # a leftover temp file would keep its old permissions
        except FileNotFoundError:
            pass
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(tmp, self.path)
        log.info("config saved to %s", self.path)

    # Same rules as config.rs is_ready / effective_token / effective_api_url.
    @property
    def opensource(self) -> bool:
        return bool(self.opensource_server_enabled and self.opensource_user_id and self.opensource_api_url)

    def is_ready(self) -> bool:
        return self.opensource or bool(self.token)

    def effective_token(self) -> str:
        if self.opensource_server_enabled and self.opensource_user_id:
            return self.opensource_user_id
        return self.token

    def effective_api_url(self) -> str:
        if self.opensource_server_enabled and self.opensource_api_url:
            return self.opensource_api_url.rstrip("/")
        return (self.api_url or DEFAULT_API_URL).rstrip("/")

    def effective_device_name(self) -> str:
        return self.device_name or socket.gethostname() or f"{platform_name().title()} Desktop"


def platform_name() -> str:
    if cli.IS_WIN:
        return "windows"
    if cli.IS_MAC:
        return "mac"
    return "linux"


# === HTTP API ================================================================
class ApiError(Exception):
    def __init__(self, message: str, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable  # network trouble or a 5xx: worth trying again later


def _http_json(method: str, url: str, token: str, body: Optional[dict] = None, timeout: float = 20) -> dict:
    data = json.dumps(body if body is not None else {}).encode() if method == "POST" else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "User-Agent": f"screenmcp-python/{VERSION}",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        raise ApiError(f"{method} {url} -> HTTP {e.code}: {detail}", retryable=e.code >= 500) from None
    except (urllib.error.URLError, OSError) as e:
        raise ApiError(f"{method} {url} failed: {e}", retryable=True) from None
    try:
        return json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        raise ApiError(f"{method} {url} returned non-JSON: {raw[:200]}") from None


def register_device(cfg: Config) -> dict:
    return _http_json("POST", f"{cfg.effective_api_url()}/api/devices/register", cfg.effective_token(), {
        "deviceId": cfg.device_id,
        "deviceName": cfg.effective_device_name(),
        "deviceModel": f"{platform_name().title()} Desktop (Python)",
        "platform": platform_name(),
        "role": "phone",
    })


def register_with_retry(cfg: Config, stop: threading.Event, max_delay: float = 300) -> None:
    """Register, retrying network failures with backoff until it works or `stop` is set.
    A client started at boot often has no network yet; without a retry a new device
    would stay unregistered (and invisible to list_devices) until the next restart."""
    delay = 5.0
    while not stop.is_set():
        try:
            info = register_device(cfg)
            number = info.get("device_number")
            log.info("registered device %s%s (%s)", cfg.device_id,
                     f" as #{number}" if number is not None else "", cfg.effective_device_name())
            return
        except ApiError as e:
            if not e.retryable:
                log.warning("device registration failed: %s", e)
                return
            log.warning("device registration failed (%s), retrying in %ss", e, int(delay))
        if stop.wait(delay):
            return
        delay = min(delay * 2, max_delay)


def unregister_device(cfg: Config) -> dict:
    return _http_json("POST", f"{cfg.effective_api_url()}/api/devices/unregister",
                      cfg.effective_token(), {"deviceId": cfg.device_id})


def discover_worker(cfg: Config) -> str:
    # The open-source mcp-server requires device_id. The cloud API must not get it: there
    # device_id means "wake this device", so the device would send a wake-up to itself.
    body = {"device_id": cfg.device_id} if cfg.opensource else {}
    data = _http_json("POST", f"{cfg.effective_api_url()}/api/discover", cfg.effective_token(), body)
    url = data.get("wsUrl")
    if not url:
        raise ApiError("discover returned no wsUrl")
    return url


def to_ws_url(url: str) -> str:
    if url.startswith(("ws://", "wss://")):
        return url
    if url.startswith("https://"):
        return "wss://" + url[len("https://"):]
    if url.startswith("http://"):
        return "ws://" + url[len("http://"):]
    return "wss://" + url


def to_http_url(url: str) -> str:
    return url.replace("wss://", "https://", 1).replace("ws://", "http://", 1).rstrip("/")


def parse_sse_block(block: str) -> Optional[dict]:
    """Return the JSON payload of one SSE event block, or None."""
    data = [line[5:].lstrip() for line in block.splitlines() if line.startswith("data:")]
    if not data:
        return None
    try:
        return json.loads("\n".join(data))
    except json.JSONDecodeError:
        log.warning("SSE: unparseable event: %s", data)
        return None


# === COMMAND EXECUTION =======================================================
class CommandError(Exception):
    pass


# Close code the worker uses when a newer connection for the same device_id took over
# (SSE gets a final {"type":"replaced"} event instead). Reconnecting would take it back,
# and the two clients would knock each other off forever, so we stop. 1012 (worker
# draining) is an ordinary close: we reconnect.
REPLACED_CLOSE_CODE = 4001
REPLACED_MESSAGE = ("Another ScreenMCP client connected with this device ID (often the compiled app "
                    "using the same config file), so this one went offline. Click Connect to take over.")


class Replaced(Exception):
    pass


def _mcp_to_result(out: dict) -> Any:
    """Convert a screenmcp_cli MCP tool result into the phone-protocol result value."""
    out = out or {}
    content = out.get("content") or []
    if out.get("isError"):
        raise CommandError(content[0].get("text", "error") if content else "error")
    if not content:
        return {}
    block = content[0]
    if block.get("type") == "image":
        return {"image": block["data"]}
    try:
        obj = json.loads(block.get("text", "{}"))
    except json.JSONDecodeError:
        return {"text": block.get("text", "")}
    if isinstance(obj, dict):
        if obj.get("status") == "error":
            raise CommandError(obj.get("error", "error"))
        if obj.get("unsupported"):
            raise CommandError(f"unsupported on this client: {obj.get('reason', '')}".strip())
        obj.pop("status", None)
    return obj


def _scroll_in_place(params: dict) -> dict:
    """scroll without x/y: wheel at the current cursor position (Rust client allows this)."""
    direction = params.get("direction")
    if direction:
        amount = int(params.get("amount", 3))
        dx, dy = {"up": (0, amount), "down": (0, -amount),
                  "left": (-amount, 0), "right": (amount, 0)}.get(direction, (None, None))
        if dx is None:
            raise CommandError(f"unknown scroll direction: {direction}")
    else:
        dx, dy = int(params.get("dx", 0)), int(params.get("dy", 0))
    cli.mouse().scroll(dx, dy)
    return {}


def _list_cameras(params: dict) -> dict:
    res = _mcp_to_result(cli.cmd_list_cameras({}))
    return {"cameras": [{"id": str(i), "facing": "external"} for i in res.get("cameras", [])]}


def _camera(params: dict) -> dict:
    try:
        index = int(params.get("camera", params.get("index", 0)))
    except (TypeError, ValueError):
        raise CommandError(f"invalid camera id: {params.get('camera')}") from None
    return _mcp_to_result(cli.cmd_camera({"index": index}))


SPECIAL_COMMANDS: Dict[str, Callable[[dict], Any]] = {
    "list_cameras": _list_cameras,
    "camera": _camera,
}

# Commands whose coordinates/screenshots honour max_screenshot_width/height from config.
_SIZED_COMMANDS = {
    "screenshot", "screenshot_region", "get_screen_size", "click", "long_click", "drag",
    "scroll", "mouse_scroll", "right_click", "middle_click", "double_click", "mouse_move", "ui_tree",
}


class CommandRunner:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    def _apply_config_sizing(self, cmd: str, params: dict) -> None:
        if cmd not in _SIZED_COMMANDS or "max_width" in params or "max_height" in params:
            return
        if params.get("model"):
            return
        if self.cfg.max_screenshot_width:
            params["max_width"] = self.cfg.max_screenshot_width
        if self.cfg.max_screenshot_height:
            params["max_height"] = self.cfg.max_screenshot_height

    def run(self, cmd: str, params: Optional[dict]) -> Any:
        params = dict(params or {})
        self._apply_config_sizing(cmd, params)
        if cmd in SPECIAL_COMMANDS:
            return SPECIAL_COMMANDS[cmd](params)
        if cmd in ("scroll", "mouse_scroll") and ("x" not in params or "y" not in params):
            return _scroll_in_place(params)
        tool = cli.TOOLS.get(cmd)
        if tool is None:
            raise CommandError(f"unknown command: {cmd}")
        return _mcp_to_result(tool["handler"](params))

    def execute(self, cmd_id: int, cmd: str, params: Optional[dict]) -> dict:
        """Return a phone-protocol response: {id, status, result?|error?}."""
        try:
            return {"id": cmd_id, "status": "ok", "result": self.run(cmd, params)}
        except KeyError as e:
            return {"id": cmd_id, "status": "error", "error": f"missing {e.args[0]}"}
        except (CommandError, cli.UiTreeError) as e:
            return {"id": cmd_id, "status": "error", "error": str(e)}
        except Exception as e:  # never let a command kill the connection
            log.exception("command %s failed", cmd)
            return {"id": cmd_id, "status": "error", "error": f"{type(e).__name__}: {e}"}


# === RELAY CONNECTION ========================================================
DISCONNECTED, CONNECTING, CONNECTED, RECONNECTING = "Disconnected", "Connecting...", "Connected", "Reconnecting..."


class DeviceClient:
    """SSE listener + WebSocket connection to the relay worker, on background threads.

    Mirrors windows/src/ws.rs and sse.rs:
      * cloud mode (API key): keep a WebSocket open via discover, and also listen on
        SSE for "connect" events that point at a specific worker;
      * open-source mode: only connect when an SSE "connect" event arrives.
    """

    AUTH_TIMEOUT = 10
    PING_TIMEOUT = 90       # drop the socket if the server stops pinging
    MAX_BACKOFF = 30
    HEALTHY_SECS = 45       # the worker pings every 30 s; heard from within this = healthy

    def __init__(self, cfg: Config, on_status: Optional[Callable[[str], None]] = None):
        self.cfg = cfg
        self.runner = CommandRunner(cfg)
        self.on_status = on_status
        self.status = DISCONNECTED
        self.worker_url = ""
        self.commands_handled = 0
        self.last_ack = 0                 # highest command id acked; sent on reconnect
        self._recent = OrderedDict()      # (id, cmd, params) -> (time, response), for replay dedupe
        self._lock = threading.Lock()
        self._gen = 0                     # bumps on every connect/disconnect; stale threads exit
        self._ws = None
        self._stopped = threading.Event()
        self._sse_gen = 0
        self._sse_resp = None             # open SSE response, closed on stop so the next one starts clean
        self.last_error = ""              # latest connection/SSE problem, for the GUI; "" once connected
        self._paused = False              # user chose Disconnect: ignore wake-ups until Connect
        self._sse_off = False             # SSE stopped because another client replaced us
        self._last_heard = 0.0            # monotonic time of the last ping/command from the worker
        self._jobs: "queue.Queue[dict]" = queue.Queue()  # commands waiting for the executor
        self._executor: Optional[threading.Thread] = None

    # -- status ---------------------------------------------------------------
    def _set_status(self, status: str) -> None:
        if status != self.status:
            log.info("status: %s", status)
        self.status = status
        if status == CONNECTED:
            self.last_error = ""
        if self.on_status:
            try:
                self.on_status(status)
            except Exception:
                log.exception("status callback failed")

    # -- lifecycle ------------------------------------------------------------
    def start(self) -> None:
        self._stopped.clear()
        self._paused = False
        self._sse_off = False
        if not self.cfg.is_ready():
            self._set_status("Error: not configured (set an API key)")
            return
        self._start_sse()
        if self.cfg.auto_connect and not self.cfg.opensource:
            self.connect()

    def stop(self) -> None:
        self._stopped.set()
        self._sse_gen += 1
        # Close the old event stream now rather than leaving it to time out: a worker that
        # sees the old stream end after the new one registered may drop the new one too.
        resp, self._sse_resp = self._sse_resp, None
        if resp is not None:
            # Shut the socket down rather than resp.close(): close() waits for the SSE
            # thread's blocked readline (up to the 75 s read timeout); shutdown wakes it now.
            try:
                resp.fp.raw._sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
        self._drop()

    def restart(self, cfg: Optional[Config] = None) -> None:
        self.stop()
        if cfg is not None:
            self.cfg = cfg
            self.runner = CommandRunner(cfg)
        self.start()

    def connect(self, ws_url: Optional[str] = None, auto_reconnect: bool = True) -> None:
        """Connect (the user's Connect). Ends a Disconnect, so wake-ups are accepted again."""
        self._paused = False
        if self._sse_off and not self._stopped.is_set():
            self._sse_off = False
            self._start_sse()
        self._connect(ws_url, auto_reconnect)

    def _connect(self, ws_url: Optional[str] = None, auto_reconnect: bool = True) -> None:
        """Replace any current connection with a new one (optionally to a fixed worker URL)."""
        with self._lock:
            self._gen += 1
            gen = self._gen
            self._close_ws()
        threading.Thread(target=self._connection_loop, args=(gen, ws_url, auto_reconnect),
                         name=f"ws-{gen}", daemon=True).start()

    def disconnect(self) -> None:
        """Go offline until connect() or a restart. SSE wake-ups are ignored meanwhile:
        otherwise the next controller request would silently undo the user's Disconnect."""
        self._paused = True
        self.last_error = ""
        self._drop()

    def _on_replaced(self, where: str, reason: str) -> None:
        """Another client took this device ID: go offline and stay there until Connect."""
        log.warning("%s replaced by another connection for device %s (%s); not reconnecting",
                    where, self.cfg.device_id, reason or "no reason given")
        self.last_error = REPLACED_MESSAGE  # first, so anyone who sees paused also sees why
        self._paused = True
        self._sse_off = True
        self._sse_gen += 1    # ends our SSE loop
        self._drop()          # also refreshes the tray/window

    def _drop(self) -> None:
        with self._lock:
            self._gen += 1
            self._close_ws()
        self._set_status(DISCONNECTED)

    def _close_ws(self) -> None:
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    @property
    def paused(self) -> bool:
        """True after the user chose Disconnect, until Connect."""
        return self._paused

    def _current(self, gen: int) -> bool:
        return gen == self._gen and not self._stopped.is_set()

    # -- websocket ------------------------------------------------------------
    def _connection_loop(self, gen: int, ws_url: Optional[str], auto_reconnect: bool) -> None:
        attempt = 0
        while self._current(gen):
            self._set_status(CONNECTING if attempt == 0 else RECONNECTING)
            try:
                url = to_ws_url(ws_url or self.cfg.worker_url or discover_worker(self.cfg))
                if self._serve(gen, url):
                    attempt = 0  # was authenticated: reset backoff
            except Replaced as e:
                if self._current(gen):
                    self._on_replaced("connection", str(e))
                return
            except Exception as e:
                log.warning("connection error: %s", e)
                if self._current(gen):
                    self.last_error = str(e)
                    self._set_status(f"Error: {e}")
            if not (auto_reconnect and self._current(gen)):
                break
            # A worker named by a wake-up may be draining (close code 1012) or gone, so
            # reconnects ask discovery again instead of retrying that one URL forever.
            ws_url = None
            # Jitter, so clients dropped together (worker restart) don't return together.
            delay = round(min(2 ** attempt, self.MAX_BACKOFF) * random.uniform(0.5, 1.0), 1)
            attempt += 1
            log.info("reconnecting in %ss", delay)
            if self._stopped.wait(delay):
                break
        if self._current(gen):
            self._set_status(DISCONNECTED)

    def _serve(self, gen: int, url: str) -> bool:
        """Connect, authenticate and serve commands until the socket closes.
        Returns True if authentication succeeded."""
        from websockets.exceptions import ConnectionClosed
        from websockets.sync.client import connect as ws_connect

        log.info("connecting to worker %s", url)
        with ws_connect(url, open_timeout=15, max_size=64 * 1024 * 1024,
                        user_agent_header=f"screenmcp-python/{VERSION}") as ws:
            with self._lock:
                if not self._current(gen):
                    return False
                self._ws = ws
            self.worker_url = url
            try:
                self._authenticate(ws)
                self._last_heard = time.monotonic()
                self._set_status(CONNECTED)
                self._command_loop(gen, ws)
                return True
            except ConnectionClosed as e:
                if e.rcvd is not None and e.rcvd.code == REPLACED_CLOSE_CODE:
                    raise Replaced(e.rcvd.reason) from None
                log.info("websocket closed: %s", e)
                return self.status == CONNECTED
            finally:
                with self._lock:
                    if self._ws is ws:
                        self._ws = None

    def _authenticate(self, ws) -> None:
        ws.send(json.dumps({
            "type": "auth",
            "user_id": self.cfg.effective_token(),
            "role": "phone",
            "device_id": self.cfg.device_id,
            "last_ack": self.last_ack,
        }))
        deadline = time.monotonic() + self.AUTH_TIMEOUT
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ApiError("auth timeout")
            msg = json.loads(ws.recv(timeout=remaining))
            if msg.get("type") == "auth_ok":
                log.info("authenticated as phone (device %s)", self.cfg.device_id)
                return
            if msg.get("type") == "auth_fail":
                raise ApiError(f"auth failed: {msg.get('error', 'unknown')}")

    def _command_loop(self, gen: int, ws) -> None:
        last_ping = time.monotonic()
        while self._current(gen):
            try:
                raw = ws.recv(timeout=1)
            except TimeoutError:
                if time.monotonic() - last_ping > self.PING_TIMEOUT:
                    log.warning("no ping in %ss, reconnecting", self.PING_TIMEOUT)
                    return
                continue
            try:
                msg = json.loads(raw)
            except (TypeError, json.JSONDecodeError):
                continue
            if msg.get("type") == "ping":
                ws.send(json.dumps({"type": "pong"}))
                last_ping = self._last_heard = time.monotonic()
                continue
            if "id" in msg and "cmd" in msg:
                ws.send(json.dumps({"ack": msg["id"]}))  # ack first, like the other clients
                self._submit(msg)
                last_ping = self._last_heard = time.monotonic()

    # -- command executor -------------------------------------------------------
    # Commands run one at a time on a single executor thread, not on the receive loop:
    # a long command (play_audio, a slow ui_tree) must not stop us answering pings, or
    # the worker drops us after 60 s and the response is lost. One thread for the whole
    # client (not one per connection) keeps commands in order across a reconnect, lets a
    # replayed copy of a running command find its cached result, and sends a result on
    # whatever connection is current when the command finishes.
    def _submit(self, msg: dict) -> None:
        self._jobs.put(msg)
        with self._lock:
            if self._executor is None or not self._executor.is_alive():
                self._executor = threading.Thread(target=self._execute_jobs, name="commands", daemon=True)
                self._executor.start()

    def _execute_jobs(self) -> None:
        while True:
            msg = self._jobs.get()
            resp = self.handle_command(msg)
            with self._lock:
                ws = self._ws
            if ws is None:
                log.warning("no connection to send the result of command id=%s", msg.get("id"))
                continue
            try:
                ws.send(json.dumps(resp))
            except Exception as e:
                log.warning("couldn't send the result of command id=%s: %s", msg.get("id"), e)

    RECENT_COMMANDS = 64
    RECENT_MAX_AGE = 600  # s; replays come right after a reconnect, so older entries only risk stale answers
    MAX_CACHED_RESPONSE = 64 * 1024  # big results come from read-only commands; re-running is harmless

    def handle_command(self, msg: dict) -> dict:
        """Run one command and return its response.

        A worker replays commands it thinks are unacked when the phone reconnects, so the
        same command can arrive twice. Running a click or type twice is harmful, so a
        command whose id, name and params match one we already ran is not run again: we
        return the earlier response instead. Matching on name+params (not just id) keeps a
        restarted worker that reuses ids from having new commands dropped."""
        cmd_id, cmd, params = msg["id"], msg["cmd"], msg.get("params")
        key = (cmd_id, cmd, json.dumps(params, sort_keys=True))
        with self._lock:
            hit = self._recent.get(key)
        cached = hit[1] if hit and time.monotonic() - hit[0] < self.RECENT_MAX_AGE else None
        if cached is not None:
            log.info("command id=%s cmd=%s already ran, resending its result", cmd_id, cmd)
            return cached
        log.info("command id=%s cmd=%s", cmd_id, cmd)
        resp = self.runner.execute(cmd_id, cmd, params)
        with self._lock:
            if len(json.dumps(resp)) <= self.MAX_CACHED_RESPONSE:
                self._recent[key] = (time.monotonic(), resp)
            while len(self._recent) > self.RECENT_COMMANDS:
                self._recent.popitem(last=False)
            if isinstance(cmd_id, int):
                # Ids arrive in increasing order; a lower one means the worker restarted
                # and its ids reset. Either way the latest id is the one to report.
                self.last_ack = cmd_id
        self.commands_handled += 1
        return resp

    # -- SSE ------------------------------------------------------------------
    def _start_sse(self) -> None:
        self._sse_gen += 1
        threading.Thread(target=self._sse_loop, args=(self._sse_gen,), name="sse", daemon=True).start()

    def _sse_loop(self, sse_gen: int) -> None:
        backoff = 1
        while sse_gen == self._sse_gen and not self._stopped.is_set():
            try:
                url = f"{to_http_url(discover_worker(self.cfg))}/events?device_id={self.cfg.device_id}"
            except Exception as e:
                log.warning("SSE: discover failed (%s), using api events endpoint", e)
                url = f"{self.cfg.effective_api_url()}/api/events"
            try:
                self._sse_stream(sse_gen, url)
                backoff = 1  # was connected, then dropped
            except Exception as e:
                if sse_gen != self._sse_gen or self._stopped.is_set():
                    return  # stop() closed this stream on purpose
                log.warning("SSE: %s", e)
                self.last_error = f"can't reach the event server: {e}"
                backoff = min(backoff * 2, 60)
            if self._stopped.wait(backoff):
                return

    def _sse_stream(self, sse_gen: int, url: str) -> None:
        log.info("SSE: connecting to %s", url)
        req = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {self.cfg.effective_token()}",
            "Accept": "text/event-stream",
            "Cache-Control": "no-cache",
            "User-Agent": f"screenmcp-python/{VERSION}",
        })
        try:
            resp = urllib.request.urlopen(req, timeout=75)  # worker sends a heartbeat every 30s
        except urllib.error.HTTPError as e:
            raise ApiError(f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:200]}") from None
        log.info("SSE: connected")
        if sse_gen != self._sse_gen:
            resp.close()  # stopped while connecting
            return
        self._sse_resp = resp
        if self.last_error.startswith("can't reach the event server"):
            self.last_error = ""
        block = []
        with resp:
            while sse_gen == self._sse_gen and not self._stopped.is_set():
                line = resp.readline()
                if not line:
                    return  # server closed the stream
                line = line.decode("utf-8", "replace").rstrip("\r\n")
                if line:
                    block.append(line)
                    continue
                event = parse_sse_block("\n".join(block))
                block = []
                if event and sse_gen == self._sse_gen:  # a stream we already replaced says nothing
                    self._on_sse_event(event)

    def _on_sse_event(self, event: dict) -> None:
        if event.get("type") == "replaced":
            self._on_replaced("event stream", event.get("reason", ""))
            return
        if event.get("type") != "connect":
            return
        target = event.get("target_device_id", "")
        ws_url = event.get("wsUrl")
        if target != self.cfg.device_id or not ws_url:
            log.debug("SSE: connect for %s, ignoring", target)
            return
        if self._paused:
            log.info("SSE: wake-up ignored, disconnected by the user")
            return
        if (self.status == CONNECTED and to_ws_url(ws_url) == self.worker_url
                and time.monotonic() - self._last_heard < self.HEALTHY_SECS):
            # Already online on that worker and it pinged recently. Reconnecting would only
            # cut off a command that may be running right now.
            log.info("SSE: wake-up for %s, already connected there", ws_url)
            return
        log.info("SSE: connect event -> %s", ws_url)
        # Cloud mode keeps reconnecting on its own; open-source mode waits for the next event.
        self._connect(ws_url, auto_reconnect=not self.cfg.opensource)


# === BROWSER SIGN-IN =========================================================
def browser_sign_in(cfg: Config, timeout: float = 300,
                    on_done: Optional[Callable[[bool, str], None]] = None) -> threading.Thread:
    """Open screenmcp.com/auth/desktop; the page redirects to a local callback with an API key.
    Same flow as windows/src/auth.rs. Runs in a background thread."""
    result: Dict[str, str] = {}
    # The page sends this back with the key. Without the check, any web page that found
    # the port could redirect here with its own key and take over this computer.
    state = secrets.token_urlsafe(24)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            token = (qs.get("token") or [""])[0]
            state_ok = secrets.compare_digest((qs.get("state") or [""])[0], state)
            ok = parsed.path == "/callback" and bool(token) and state_ok
            if ok:
                result["token"], result["email"] = token, (qs.get("email") or [""])[0]
            body = ("<h2 style='color:#2e7d32'>&#10004; Signed in. You can close this tab.</h2>" if ok
                    else "<h2 style='color:#c62828'>Sign-in failed. No token received.</h2>" if not token
                    else "<h2 style='color:#c62828'>Sign-in failed. This link didn't come from this app's "
                         "sign-in; start it again from the app.</h2>")
            # Take the key out of the address bar and tab title right away.
            page = ("<!DOCTYPE html><html><head><title>ScreenMCP sign-in</title>"
                    "<script>history.replaceState(null,'','/done')</script></head>"
                    f"<body style='font-family:system-ui;text-align:center;padding:60px'>{body}</body></html>")
            self.send_response(200 if ok else 400)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(page.encode())

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.timeout = 1
    url = SIGN_IN_URL.format(port=server.server_address[1], state=state)

    def run():
        log.info("opening browser for sign-in: %s", url)
        if not webbrowser.open(url):
            print(f"Open this URL to sign in: {url}", file=sys.stderr)
        deadline = time.monotonic() + timeout
        while "token" not in result and time.monotonic() < deadline:
            server.handle_request()
        server.server_close()
        if "token" in result:
            cfg.set(token=result["token"], email=result["email"], opensource_server_enabled=False,
                    opensource_user_id="", opensource_api_url="")
            cfg.save()
            log.info("signed in as %s", result["email"] or "(unknown)")
        if on_done:
            on_done("token" in result, result.get("email", ""))

    t = threading.Thread(target=run, name="sign-in", daemon=True)
    t.start()
    return t


# === GUI (--gui) =============================================================
_STATUS_COLORS = {CONNECTED: "#2e7d32", CONNECTING: "#f9a825", RECONNECTING: "#f9a825", DISCONNECTED: "#757575"}


def make_icon_image(status: str, size: int = 64):
    from PIL import Image, ImageDraw
    color = _STATUS_COLORS.get(status, "#c62828")  # anything else is an error
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([6, 4, size - 6, size - 4], radius=10, fill="#1976d2")      # screen
    d.rectangle([12, 10, size - 12, size - 16], fill="#e3f2fd")
    r = size // 6
    d.ellipse([size - 2 * r - 2, size - 2 * r - 2, size - 2, size - 2], fill=color, outline="white", width=2)
    return img


def _set_dpi_aware() -> None:
    """Windows: make the process per-monitor DPI aware up front.

    mss does this itself on the first screenshot. If that happens after Tk has started,
    Tk keeps the font scaling it measured while DPI-unaware and the settings window
    draws at a fraction of its size on a scaled (e.g. 250%) display. Doing it first
    gives Tk the real DPI from the start, with the same setting mss would apply."""
    if not cli.IS_WIN:
        return
    import ctypes
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE, as mss
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def status_text(client: "DeviceClient") -> str:
    """Plain-language status for the tray and the window."""
    cfg = client.cfg
    if not cfg.is_ready():
        return "Not signed in"
    if client.paused:
        return "Disconnected"
    s = client.status
    if s == CONNECTED:
        return "Connected"
    if s in (CONNECTING, RECONNECTING):
        return s.replace("...", "…")
    if s.startswith("Error"):
        return "Can't connect"
    if cfg.opensource:
        return "Waiting for a controller"  # open-source mode connects when a controller asks
    return "Not connected"


def run_gui(client: DeviceClient) -> None:
    try:
        import pystray
        import tkinter as tk
        from tkinter import ttk
    except ImportError as e:
        sys.exit(f"--gui needs pystray and tkinter ({e}). Install with: pip install pystray"
                 " (on Linux also: sudo apt install python3-tk)")

    _set_dpi_aware()  # before Tk reads the screen DPI, see _set_dpi_aware
    root = tk.Tk()
    root.withdraw()
    root.title("ScreenMCP")
    ui_calls: "queue.Queue[Callable[[], None]]" = queue.Queue()

    def on_ui(fn: Callable[[], None]) -> None:
        ui_calls.put(fn)  # tkinter is not thread-safe: run on the main loop

    def pump() -> None:
        while True:
            try:
                ui_calls.get_nowait()()
            except queue.Empty:
                break
        root.after(100, pump)

    def connected() -> bool:
        return client.status in (CONNECTED, CONNECTING, RECONNECTING)

    def can_connect() -> bool:
        return client.cfg.is_ready() and (client.paused or not connected())

    def can_disconnect() -> bool:
        # Open-source mode is "online" while waiting for wake-ups, so it can be paused too.
        return client.cfg.is_ready() and not client.paused and (connected() or client.cfg.opensource)

    window: Dict[str, Any] = {}

    def refresh_window() -> None:
        w = window.get("w")
        if not w or not window["top"].winfo_exists():
            return
        cfg = client.cfg
        text = status_text(client)
        w["status"].set(text)
        w["dot"].configure(foreground=_STATUS_COLORS.get(client.status, "#c62828")
                           if cfg.is_ready() else "#757575")
        if client.status == CONNECTED:
            detail = (f'This computer is online as "{cfg.effective_device_name()}". '
                      f"Commands handled: {client.commands_handled}.")
        elif not cfg.is_ready():
            detail = "Sign in with your ScreenMCP account to put this computer online."
        elif client.paused:
            detail = client.last_error or "You disconnected this computer. Click Connect to put it online again."
        elif client.last_error:
            detail = f"Problem: {client.last_error}"
        elif cfg.opensource:
            detail = "Connects when a controller sends a command."
        else:
            detail = "Click Connect to put this computer online."
        w["detail"].set(detail)
        w["connect"].configure(state="normal" if can_connect() else "disabled")
        w["disconnect"].configure(state="normal" if can_disconnect() else "disabled")
        signed_in = bool(cfg.token)
        w["account"].set(f"Signed in as {cfg.email}" if cfg.email
                         else "Using an API key" if signed_in else "Not signed in")
        w["sign_in"].configure(text="Sign in again" if signed_in else "Sign in with browser")
        w["sign_out"].configure(state="normal" if signed_in else "disabled")
        w["save"].configure(state="normal" if w["dirty"]() else "disabled")

    def set_message(text: str, error: bool = False) -> None:
        w = window.get("w")
        if w and window["top"].winfo_exists():
            w["message"].set(text)
            w["message_label"].configure(foreground="#c62828" if error else "#2e7d32")

    def register_and_restart(done_msg: str) -> None:
        """Background: register this device, reconnect, then report the result in the window."""
        try:
            register_device(client.cfg)
            msg, err = done_msg, False
        except Exception as e:
            msg, err = f"{done_msg.rstrip('.')}, but registering this computer failed: {e}", True
        client.restart(client.cfg)
        on_ui(lambda: (set_message(msg, err), refresh_window()))

    def show_window() -> None:
        if window.get("top") is not None and window["top"].winfo_exists():
            refresh_window()
            window["top"].deiconify()
            window["top"].lift()
            window["top"].focus_force()
            return
        cfg = client.cfg
        top = tk.Toplevel(root)
        top.title("ScreenMCP")
        top.resizable(False, False)
        frm = ttk.Frame(top, padding="10.5p")
        frm.grid(sticky="nsew")
        frm.columnconfigure(1, weight=1)
        w: Dict[str, Any] = {
            "status": tk.StringVar(), "detail": tk.StringVar(), "account": tk.StringVar(),
            "message": tk.StringVar(),
            "token": tk.StringVar(value=cfg.token), "name": tk.StringVar(value=cfg.effective_device_name()),
            "api_url": tk.StringVar(value=cfg.api_url),
            "oss": tk.BooleanVar(value=bool(cfg.opensource_server_enabled)),
            "oss_user": tk.StringVar(value=cfg.opensource_user_id),
            "oss_url": tk.StringVar(value=cfg.opensource_api_url),
            "advanced": tk.BooleanVar(value=bool(cfg.opensource_server_enabled)),
        }

        def form_values() -> Dict[str, Any]:
            return dict(token=w["token"].get().strip(), device_name=w["name"].get().strip(),
                        api_url=w["api_url"].get().strip() or DEFAULT_API_URL,
                        opensource_server_enabled=bool(w["oss"].get()),
                        opensource_user_id=w["oss_user"].get().strip(),
                        opensource_api_url=w["oss_url"].get().strip())

        def saved_values() -> Dict[str, Any]:
            c = client.cfg
            return dict(token=c.token, device_name=c.effective_device_name(),
                        api_url=c.api_url or DEFAULT_API_URL,
                        opensource_server_enabled=bool(c.opensource_server_enabled),
                        opensource_user_id=c.opensource_user_id, opensource_api_url=c.opensource_api_url)

        w["dirty"] = lambda: form_values() != saved_values()

        # -- status ----------------------------------------------------------
        head = ttk.Frame(frm)
        head.grid(row=0, column=0, columnspan=2, sticky="we")
        head.columnconfigure(1, weight=1)
        w["dot"] = ttk.Label(head, text="●", font=("Segoe UI", 16))
        w["dot"].grid(row=0, column=0, padx=("0p", "4.5p"))
        ttk.Label(head, textvariable=w["status"], font=("Segoe UI", 13, "bold")).grid(row=0, column=1, sticky="w")
        w["connect"] = ttk.Button(head, text="Connect", command=lambda: (client.connect(), refresh_window()))
        w["connect"].grid(row=0, column=2, padx="1.5p")
        w["disconnect"] = ttk.Button(head, text="Disconnect", command=lambda: (client.disconnect(), refresh_window()))
        w["disconnect"].grid(row=0, column=3, padx="1.5p")
        ttk.Label(frm, textvariable=w["detail"], wraplength="315p", foreground="#555").grid(
            row=1, column=0, columnspan=2, sticky="w", pady=("3p", "7.5p"))

        # -- account ---------------------------------------------------------
        acc = ttk.LabelFrame(frm, text="Account", padding="6p")
        acc.grid(row=2, column=0, columnspan=2, sticky="we", pady="3p")
        acc.columnconfigure(1, weight=1)
        ttk.Label(acc, textvariable=w["account"]).grid(row=0, column=0, columnspan=2, sticky="w")
        btns = ttk.Frame(acc)
        btns.grid(row=0, column=2, sticky="e")

        def sign_in() -> None:
            set_message("Finish signing in in your browser…")

            def done(ok: bool, email: str) -> None:
                if ok:
                    on_ui(lambda: (w["token"].set(client.cfg.token), w["oss"].set(False)))
                    register_and_restart(f"Signed in as {email}." if email else "Signed in.")
                else:
                    on_ui(lambda: set_message("Sign-in didn't finish. Try again.", True))
            browser_sign_in(client.cfg, on_done=done)

        def sign_out() -> None:
            client.stop()
            client.cfg.set(token="", email="")
            client.cfg.save()
            w["token"].set("")
            set_message("Signed out. This computer is offline.")
            refresh_window()

        w["sign_in"] = ttk.Button(btns, text="Sign in with browser", command=sign_in)
        w["sign_in"].pack(side="left", padx="1.5p")
        w["sign_out"] = ttk.Button(btns, text="Sign out", command=sign_out)
        w["sign_out"].pack(side="left", padx="1.5p")
        ttk.Label(acc, text="or paste an API key:").grid(row=1, column=0, sticky="w", pady=("6p", "0p"))
        ttk.Entry(acc, textvariable=w["token"], show="•", width=40).grid(
            row=1, column=1, columnspan=2, sticky="we", pady=("6p", "0p"), padx=("4.5p", "0p"))
        link = ttk.Label(acc, text="Open your dashboard (devices, API keys, usage)",
                         foreground="#1976d2", cursor="hand2")
        link.grid(row=2, column=0, columnspan=3, sticky="w", pady=("4p", "0p"))
        link.bind("<Button-1>", lambda _e: webbrowser.open(DASHBOARD_URL))

        # -- this computer ---------------------------------------------------
        dev = ttk.LabelFrame(frm, text="This computer", padding="6p")
        dev.grid(row=3, column=0, columnspan=2, sticky="we", pady="3p")
        dev.columnconfigure(1, weight=1)
        ttk.Label(dev, text="Name:").grid(row=0, column=0, sticky="w")
        ttk.Entry(dev, textvariable=w["name"], width=40).grid(row=0, column=1, sticky="we", padx=("4.5p", "0p"))
        ttk.Label(dev, text="Shown in your dashboard and to AI assistants.", foreground="#777").grid(
            row=1, column=1, sticky="w", padx=("4.5p", "0p"))

        # -- advanced (collapsed) ---------------------------------------------
        adv_toggle = ttk.Checkbutton(frm, text="Show advanced settings", variable=w["advanced"])
        adv_toggle.grid(row=4, column=0, columnspan=2, sticky="w", pady=("4.5p", "0p"))
        adv = ttk.Frame(frm, padding=("13.5p", "3p", "0p", "0p"))
        adv.columnconfigure(1, weight=1)
        ttk.Label(adv, text="API server:").grid(row=0, column=0, sticky="w")
        ttk.Entry(adv, textvariable=w["api_url"], width=40).grid(row=0, column=1, sticky="we", padx=("4.5p", "0p"))
        ttk.Checkbutton(adv, text="Use my own open-source server", variable=w["oss"]).grid(
            row=1, column=0, columnspan=2, sticky="w", pady=("4.5p", "1.5p"))
        oss_entries = []
        for r, (label, key) in enumerate((("User ID:", "oss_user"), ("Server URL:", "oss_url")), start=2):
            ttk.Label(adv, text=label).grid(row=r, column=0, sticky="w")
            e = ttk.Entry(adv, textvariable=w[key], width=40)
            e.grid(row=r, column=1, sticky="we", padx=("4.5p", "0p"), pady="0.8p")
            oss_entries.append(e)
        ttk.Label(adv, text=f"Device ID: {cfg.device_id}", foreground="#777").grid(
            row=4, column=0, columnspan=2, sticky="w", pady=("4.5p", "0p"))
        ttk.Button(adv, text="Open config folder",
                   command=lambda: webbrowser.open(client.cfg.path.parent.as_uri())).grid(
            row=5, column=0, columnspan=2, sticky="w", pady=("3p", "0p"))

        def sync(*_):
            adv.grid(row=5, column=0, columnspan=2, sticky="we") if w["advanced"].get() else adv.grid_remove()
            for e in oss_entries:
                e.configure(state="normal" if w["oss"].get() else "disabled")
            refresh_window()
        for key in ("advanced", "oss", "token", "name", "api_url", "oss_user", "oss_url"):
            w[key].trace_add("write", sync)

        # -- save + messages -------------------------------------------------
        foot = ttk.Frame(frm)
        foot.grid(row=6, column=0, columnspan=2, sticky="we", pady=("9p", "0p"))
        foot.columnconfigure(0, weight=1)
        w["message_label"] = ttk.Label(foot, textvariable=w["message"], wraplength="247.5p")
        w["message_label"].grid(row=0, column=0, sticky="w")

        def save() -> None:
            values = form_values()
            if values["opensource_server_enabled"] and not (values["opensource_user_id"] and values["opensource_api_url"]):
                set_message("Fill in User ID and Server URL to use your own server.", True)
                return
            client.cfg.set(**values)
            client.cfg.save()
            set_message("Saving…")
            refresh_window()
            threading.Thread(target=register_and_restart, args=("Saved.",), daemon=True).start()

        w["save"] = ttk.Button(foot, text="Save", command=save)
        w["save"].grid(row=0, column=1, sticky="e")
        # Also here, not only in the tray menu: some Linux trays have no menu at all.
        ttk.Button(foot, text="Quit", command=lambda: quit_app(window.get("icon"))).grid(
            row=0, column=2, sticky="e", padx=("4.5p", "0p"))
        ttk.Label(frm, text="Closing this window keeps ScreenMCP running in the tray. "
                            "To stop it, click Quit or choose Quit from the tray icon menu.",
                  foreground="#777", wraplength="315p").grid(row=7, column=0, columnspan=2, sticky="w", pady=("7.5p", "0p"))

        top.protocol("WM_DELETE_WINDOW", top.withdraw)  # closing hides; quit from the tray
        window.update(top=top, w=w)
        sync()
        top.lift()
        top.focus_force()

    def quit_app(icon=None, _item=None) -> None:
        client.stop()
        if icon is not None:
            icon.stop()
        on_ui(root.destroy)

    # Items are enabled only when they apply, like the Rust tray.
    menu = pystray.Menu(
        pystray.MenuItem(f"About ScreenMCP.com {VERSION}", lambda *_: webbrowser.open(WEBSITE_URL)),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(lambda _i: f"ScreenMCP: {status_text(client)}", None, enabled=False),
        pystray.MenuItem(lambda _i: f"This computer: {client.cfg.effective_device_name()}", None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Settings…", lambda *_: on_ui(show_window), default=True),
        pystray.MenuItem("Open dashboard", lambda *_: webbrowser.open(DASHBOARD_URL),
                         enabled=lambda _i: not client.cfg.opensource),
        pystray.MenuItem("Connect", lambda *_: client.connect(), enabled=lambda _i: can_connect()),
        pystray.MenuItem("Disconnect", lambda *_: client.disconnect(), enabled=lambda _i: can_disconnect()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit ScreenMCP", quit_app),
    )
    icon = pystray.Icon("screenmcp", make_icon_image(client.status), "ScreenMCP", menu)

    def on_status(status: str) -> None:
        icon.icon = make_icon_image(status if client.cfg.is_ready() else DISCONNECTED)
        icon.title = f"ScreenMCP - {status_text(client)}"
        try:
            icon.update_menu()
        except Exception:
            pass
        on_ui(refresh_window)

    def tick() -> None:
        # Status changes refresh the window right away; this keeps the command count
        # and the last error current.
        refresh_window()
        root.after(1000, tick)

    window["icon"] = icon
    client.on_status = on_status
    icon.run_detached()
    client.start()
    if not client.cfg.is_ready():
        on_ui(show_window)
    root.after(100, pump)
    root.after(1000, tick)
    try:
        root.mainloop()
    except KeyboardInterrupt:
        quit_app(icon)


# === MAIN ====================================================================
def acquire_instance_lock(cfg: Config):
    """Hold an exclusive lock next to the config file for the life of the process.
    Two clients with one config share a device ID; each SSE wake-up would make them take
    the connection from each other and both may run the same command. Returns the open
    lock file, or None if another instance holds it."""
    path = cfg.path.with_name(cfg.path.name + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+")
    try:
        if cli.IS_WIN:
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="screenmcp-desktop",
        description="Open-source ScreenMCP desktop client: lets your ScreenMCP account control this computer.")
    p.add_argument("--gui", action="store_true", help="show a tray icon and settings window")
    p.add_argument("--api-key", default=os.environ.get("SCREENMCP_API_KEY"),
                   help="ScreenMCP API key (pk_...); saved to the config file. Prefer the "
                        "SCREENMCP_API_KEY environment variable: other local users can see command-line "
                        "arguments in the process list")
    p.add_argument("--api-url", help=f"API server URL (default {DEFAULT_API_URL})")
    p.add_argument("--worker-url", help="connect straight to this worker, skipping discovery")
    p.add_argument("--device-name", help="name shown in the dashboard (default: hostname)")
    p.add_argument("--opensource-user-id", help="self-hosted mcp-server user.id (enables open-source mode)")
    p.add_argument("--opensource-api-url", help="self-hosted mcp-server URL (enables open-source mode)")
    p.add_argument("--config", type=Path, help="config file path (default: shared with the compiled client)")
    p.add_argument("--login", action="store_true", help="sign in with Google in the browser to get an API key")
    p.add_argument("--no-register", action="store_true", help="don't register the device on startup")
    p.add_argument("--unregister", action="store_true", help="unregister this device and exit")
    p.add_argument("--show-config", action="store_true", help="print config path, device id and mode, then exit")
    p.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    p.add_argument("--version", action="version", version=f"screenmcp-desktop {VERSION}")
    return p


def setup_logging(verbose: bool, log_dir: Optional[Path] = None) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S")
    file_fmt = logging.Formatter(f"%(asctime)s [{os.getpid()}] %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    h = logging.StreamHandler(sys.stderr)
    h.setFormatter(fmt)
    root.addHandler(h)
    try:
        log_dir = log_dir or config_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        # Rotated, so a client left running for months doesn't fill the disk.
        fh = logging.handlers.RotatingFileHandler(log_dir / "screenmcp-python.log", maxBytes=1_000_000,
                                                  backupCount=3, encoding="utf-8")
        fh.setFormatter(file_fmt)
        root.addHandler(fh)
    except OSError:
        pass
    logging.getLogger("websockets").setLevel(logging.WARNING)


def apply_args(cfg: Config, args: argparse.Namespace) -> bool:
    """Copy CLI overrides into the config. Returns True if anything changed."""
    changes: Dict[str, Any] = {}
    if args.api_key:
        changes.update(token=args.api_key.strip(), opensource_server_enabled=False)
    if args.api_url:
        changes["api_url"] = args.api_url
    if args.worker_url:
        changes["worker_url"] = args.worker_url
    if args.device_name:
        changes["device_name"] = args.device_name
    if args.opensource_user_id:
        changes.update(opensource_user_id=args.opensource_user_id, opensource_server_enabled=True)
    if args.opensource_api_url:
        changes.update(opensource_api_url=args.opensource_api_url, opensource_server_enabled=True)
    if changes:
        cfg.set(**changes)
    return bool(changes)


def main(argv: Optional[list] = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging(args.verbose, args.config.absolute().parent if args.config else None)
    cfg = Config.load(args.config)
    if apply_args(cfg, args):
        cfg.save()

    if args.show_config:
        mode = "open-source" if cfg.opensource else "cloud"
        print(f"config: {cfg.path}\ndevice_id: {cfg.device_id}\nname: {cfg.effective_device_name()}\n"
              f"mode: {mode}\napi: {cfg.effective_api_url()}\nready: {cfg.is_ready()}")
        return 0

    if args.login:
        browser_sign_in(cfg).join()
        if not cfg.token:
            log.error("sign-in did not complete")
            return 1

    if args.unregister:
        try:
            unregister_device(cfg)
            log.info("device %s unregistered", cfg.device_id)
            return 0
        except ApiError as e:
            log.error("%s", e)
            return 1

    lock = acquire_instance_lock(cfg)
    if lock is None:
        log.error("another screenmcp-desktop is already running with %s (device %s). "
                  "Stop it, or use --config other.toml to run a second device.", cfg.path, cfg.device_id)
        return 3

    client = DeviceClient(cfg)
    if cfg.is_ready() and not args.no_register:
        # Daemon thread: it ends with the process; the Event only exists for tests/embedding.
        threading.Thread(target=register_with_retry, args=(cfg, threading.Event()),
                         name="register", daemon=True).start()
    if args.gui:
        run_gui(client)
        return 0

    if not cfg.is_ready():
        log.error("no API key configured. Run with --api-key pk_... or --login (config: %s)", cfg.path)
        return 2
    client.start()
    try:
        while client.last_error != REPLACED_MESSAGE:
            time.sleep(1)
    except KeyboardInterrupt:
        log.info("shutting down")
        client.stop()
        return 0
    # Headless there is no Connect button, so exit rather than sit offline forever.
    log.error("%s Exiting.", REPLACED_MESSAGE.replace(" Click Connect to take over.", ""))
    client.stop()
    return 4


if __name__ == "__main__":
    sys.exit(main())
