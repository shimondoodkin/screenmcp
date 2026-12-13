import os
"""Tests for screenmcp_desktop: config, protocol adapters, and a full relay round trip
against an in-process fake worker (HTTP API + SSE + WebSocket)."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import screenmcp_cli as cli
import screenmcp_desktop as d


# --- config ------------------------------------------------------------------
def test_config_roundtrip_generates_device_id(tmp_path):
    path = tmp_path / "config.toml"
    cfg = d.Config.load(path)
    assert len(cfg.device_id) == 32 and int(cfg.device_id, 16) >= 0
    cfg.set(token='pk_"quoted"\\x', device_name="Box", auto_connect=False)
    cfg.save()
    again = d.Config.load(path)
    assert again.device_id == cfg.device_id
    assert again.token == 'pk_"quoted"\\x'
    assert again.auto_connect is False
    # Option<> fields left unset are omitted so the Rust client parses the file.
    assert "worker_url" not in path.read_text()


def test_config_preserves_unknown_keys_from_rust_client(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('device_id = "abc"\ntoken = "pk_1"\nfuture_field = "keep"\n')
    cfg = d.Config.load(path)
    cfg.save()
    assert 'future_field = "keep"' in path.read_text()


def test_relative_config_path_is_made_absolute(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = d.Config.load(d.Path("rel.toml"))
    assert cfg.path.is_absolute() and cfg.path == tmp_path / "rel.toml"
    # The tray's "Open config folder" builds a file URI from it; that fails on a relative path.
    assert cfg.path.parent.as_uri().startswith("file:")


def test_effective_token_and_url_follow_rust_rules(tmp_path):
    cfg = d.Config(tmp_path / "c.toml", {"token": "pk_cloud"})
    assert cfg.is_ready() and not cfg.opensource
    assert cfg.effective_token() == "pk_cloud"
    assert cfg.effective_api_url() == "https://api.screenmcp.com"
    cfg.set(opensource_server_enabled=True, opensource_user_id="local-user",
            opensource_api_url="http://localhost:3000/")
    assert cfg.opensource
    assert cfg.effective_token() == "local-user"
    assert cfg.effective_api_url() == "http://localhost:3000"


def test_url_helpers():
    assert d.to_ws_url("https://w.example") == "wss://w.example"
    assert d.to_ws_url("http://w:8080") == "ws://w:8080"
    assert d.to_ws_url("wss://x") == "wss://x"
    assert d.to_http_url("wss://worker0.example/") == "https://worker0.example"


def test_parse_sse_block():
    ev = d.parse_sse_block('event: x\ndata: {"type":"connect","wsUrl":"ws://w"}')
    assert ev == {"type": "connect", "wsUrl": "ws://w"}
    assert d.parse_sse_block(": heartbeat") is None


# --- command adapter ---------------------------------------------------------
class _FakeShot:
    def __init__(self, w, h):
        self.size = (w, h)
        self.rgb = b"\x10\x20\x30" * (w * h)


class _FakeGrabber:
    monitors = [{"left": 0, "top": 0, "width": 2912, "height": 1638}] * 2

    def grab(self, region):
        return _FakeShot(region["width"], region["height"])


class _FakeMouse:
    def __init__(self):
        self.position = (0, 0)
        self.events = []

    def click(self, button, count):
        self.events.append(("click", self.position, count))

    def scroll(self, dx, dy):
        self.events.append(("scroll", self.position, dx, dy))


@pytest.fixture
def fakes(monkeypatch):
    m = _FakeMouse()
    monkeypatch.setattr(cli, "grabber", lambda: _FakeGrabber())
    monkeypatch.setattr(cli, "mouse", lambda: m)
    monkeypatch.setattr(cli, "_button", lambda name="left": name)
    return m


def _runner(tmp_path, **values):
    return d.CommandRunner(d.Config(tmp_path / "c.toml", values))


def test_screenshot_returns_image_field(tmp_path, fakes):
    resp = _runner(tmp_path).execute(7, "screenshot", {})
    assert resp["id"] == 7 and resp["status"] == "ok"
    assert set(resp["result"]) == {"image"} and len(resp["result"]["image"]) > 10


def test_click_scales_from_default_space(tmp_path, fakes):
    resp = _runner(tmp_path).execute(1, "click", {"x": 728, "y": 409.5})
    assert resp == {"id": 1, "status": "ok", "result": {}}
    assert fakes.events == [("click", (1456, 819), 1)]


def test_config_max_size_is_applied(tmp_path, fakes):
    r = _runner(tmp_path, max_screenshot_width=2912, max_screenshot_height=1638)
    r.execute(1, "click", {"x": 10, "y": 20})
    assert fakes.events[-1] == ("click", (10, 20), 1)


def test_get_screen_size_drops_status_key(tmp_path, fakes):
    res = _runner(tmp_path).execute(2, "get_screen_size", {})["result"]
    assert res["width"] == 1456 and res["original_width"] == 2912 and "status" not in res


def test_scroll_without_coordinates_uses_current_position(tmp_path, fakes):
    resp = _runner(tmp_path).execute(3, "scroll", {"direction": "down", "amount": 2})
    assert resp["status"] == "ok"
    assert fakes.events == [("scroll", (0, 0), 0, -2)]


def test_errors_are_reported_not_raised(tmp_path, fakes):
    r = _runner(tmp_path)
    assert r.execute(4, "nope", {}) == {"id": 4, "status": "error", "error": "unknown command: nope"}
    assert r.execute(5, "click", {})["error"] == "missing x"
    assert r.execute(6, "ui_tree", {"format": "tree"})["error"] == "format: must be 'nested' or 'flat'"
    assert r.execute(9, "play_audio", {})["error"] == "missing audio_data"


def test_unsupported_becomes_error(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_import_cv2", lambda: None)
    resp = _runner(tmp_path).execute(8, "list_cameras", {})
    assert resp["status"] == "error" and "opencv" in resp["error"]


# --- end-to-end against a fake worker ----------------------------------------
class FakeWorker:
    """Minimal stand-in for api-server + worker: register, discover, /events SSE, WS relay."""

    def __init__(self, token, discover_http=False):
        from websockets.sync.server import serve
        self.token = token
        self.registered = []
        self.discovers = []
        self.phone = None
        self.phone_ready = threading.Event()
        self.responses = []
        self.sse_ready = threading.Event()
        self._sse_events = []
        self.ws_server = serve(self._ws_handler, "127.0.0.1", 0)
        self.ws_port = self.ws_server.socket.getsockname()[1]
        threading.Thread(target=self.ws_server.serve_forever, daemon=True).start()
        worker = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _auth_ok(self):
                return self.headers.get("Authorization") == f"Bearer {worker.token}"

            def do_POST(self):  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
                if not self._auth_ok():
                    return self._json(401, {"error": "invalid token"})
                if self.path == "/api/devices/register":
                    worker.registered.append(body)
                    return self._json(200, {"device_number": 1})
                if self.path == "/api/discover":
                    worker.discovers.append(body)
                    # The real worker serves WS and /events on one port; this fake splits them,
                    # so discover points either at the WS port or at the SSE (HTTP) port.
                    port = worker.http.server_address[1] if discover_http else worker.ws_port
                    return self._json(200, {"wsUrl": f"ws://127.0.0.1:{port}"})
                self._json(404, {})

            def do_GET(self):  # noqa: N802
                if not self.path.startswith("/events") or not self._auth_ok():
                    return self._json(401, {})
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(b'data: {"type":"connected"}\n\n')
                self.wfile.flush()
                worker.sse_ready.set()
                while True:
                    if worker._sse_events:
                        self.wfile.write(f"data: {json.dumps(worker._sse_events.pop(0))}\n\n".encode())
                        self.wfile.flush()
                    time.sleep(0.05)

            def _json(self, code, obj):
                raw = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.http.daemon_threads = True
        self.api_url = f"http://127.0.0.1:{self.http.server_address[1]}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def push_sse(self, event):
        self._sse_events.append(event)

    def _ws_handler(self, ws):
        auth = json.loads(ws.recv())
        if auth.get("user_id") != self.token or auth.get("role") != "phone":
            ws.send(json.dumps({"type": "auth_fail", "error": "bad token"}))
            return
        ws.send(json.dumps({"type": "auth_ok", "resume_from": 0}))
        self.auth = auth
        self.phone = ws
        self.phone_ready.set()
        for raw in ws:
            self.responses.append(json.loads(raw))

    def close(self):
        self.ws_server.shutdown()
        self.http.shutdown()


def _wait(pred, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


def test_cloud_mode_round_trip(tmp_path, fakes):
    w = FakeWorker("pk_test")
    cfg = d.Config(tmp_path / "c.toml", {"token": "pk_test", "api_url": w.api_url, "device_id": "ab" * 16})
    try:
        d.register_device(cfg)
        assert w.registered[0]["deviceId"] == "ab" * 16 and w.registered[0]["role"] == "phone"
        client = d.DeviceClient(cfg)
        client.start()
        assert w.phone_ready.wait(10), client.status
        assert w.auth["device_id"] == "ab" * 16 and w.auth["last_ack"] == 0
        assert _wait(lambda: client.status == d.CONNECTED)
        w.phone.send(json.dumps({"type": "ping"}))
        w.phone.send(json.dumps({"id": 42, "cmd": "click", "params": {"x": 1, "y": 1}}))
        w.phone.send(json.dumps({"id": 43, "cmd": "screenshot"}))
        assert _wait(lambda: len(w.responses) >= 5)
        assert w.responses[0] == {"type": "pong"}
        # Commands run on the executor thread, so an ack can overtake an earlier result;
        # each command's ack still comes before its own result, and results keep order.
        r = w.responses
        click_res, shot_res = r.index({"id": 42, "status": "ok", "result": {}}), \
            next(i for i, m in enumerate(r) if m.get("id") == 43)
        assert r.index({"ack": 42}) < click_res < shot_res and r.index({"ack": 43}) < shot_res
        assert r[shot_res]["status"] == "ok" and "image" in r[shot_res]["result"]
        # A replayed command (same id/cmd/params) is acked and answered but not run again.
        clicks = len(fakes.events)
        w.phone.send(json.dumps({"id": 42, "cmd": "click", "params": {"x": 1, "y": 1}}))
        assert _wait(lambda: len(w.responses) >= 7)
        assert w.responses[5:7] == [{"ack": 42}, {"id": 42, "status": "ok", "result": {}}]
        assert len(fakes.events) == clicks
        assert client.last_ack == 43
        client.stop()
    finally:
        w.close()


def test_opensource_mode_waits_for_sse_connect(tmp_path, fakes):
    w = FakeWorker("local-user", discover_http=True)
    cfg = d.Config(tmp_path / "c.toml", {
        "opensource_server_enabled": True, "opensource_user_id": "local-user",
        "opensource_api_url": w.api_url, "device_id": "cd" * 16})
    client = d.DeviceClient(cfg)
    try:
        client.start()
        assert w.sse_ready.wait(10)
        time.sleep(0.3)
        assert not w.phone_ready.is_set()  # no WS until told to connect
        w.push_sse({"type": "connect", "wsUrl": f"ws://127.0.0.1:{w.ws_port}", "target_device_id": "other"})
        time.sleep(0.3)
        assert not w.phone_ready.is_set()  # not for us
        w.push_sse({"type": "connect", "wsUrl": f"ws://127.0.0.1:{w.ws_port}", "target_device_id": "cd" * 16})
        assert w.phone_ready.wait(10)
        client.stop()
    finally:
        w.close()


def test_bad_token_reports_error(tmp_path, fakes):
    w = FakeWorker("pk_right")
    cfg = d.Config(tmp_path / "c.toml", {"token": "pk_wrong", "api_url": w.api_url,
                                         "worker_url": f"ws://127.0.0.1:{w.ws_port}", "device_id": "ef" * 16})
    client = d.DeviceClient(cfg)
    try:
        client.start()
        assert _wait(lambda: client.status.startswith("Error: auth failed"))
        client.stop()
    finally:
        w.close()


def test_reconnect_sends_last_ack(tmp_path, fakes):
    w = FakeWorker("pk_test")
    cfg = d.Config(tmp_path / "c.toml", {"token": "pk_test", "api_url": w.api_url,
                                         "worker_url": f"ws://127.0.0.1:{w.ws_port}", "device_id": "ab" * 16})
    client = d.DeviceClient(cfg)
    try:
        client.start()
        assert w.phone_ready.wait(10)
        w.phone.send(json.dumps({"id": 7, "cmd": "click", "params": {"x": 1, "y": 1}}))
        assert _wait(lambda: len(w.responses) >= 2)
        w.phone_ready.clear()
        client.connect()  # e.g. an SSE wake-up
        assert w.phone_ready.wait(10)
        assert w.auth["last_ack"] == 7
        client.stop()
    finally:
        w.close()


def test_new_command_with_reused_id_still_runs(tmp_path, fakes):
    client = d.DeviceClient(d.Config(tmp_path / "c.toml", {"token": "x"}))
    client.handle_command({"id": 5, "cmd": "click", "params": {"x": 1, "y": 1}})
    client.handle_command({"id": 5, "cmd": "click", "params": {"x": 2, "y": 2}})  # worker restarted
    assert len(fakes.events) == 2
    client.handle_command({"id": 1, "cmd": "click", "params": {"x": 3, "y": 3}})
    assert client.last_ack == 1  # lower unseen id resets the counter


def test_second_instance_with_same_config_is_refused(tmp_path):
    cfg = d.Config(tmp_path / "c.toml", {})
    first = d.acquire_instance_lock(cfg)
    assert first is not None
    import subprocess, sys
    code = ("import screenmcp_desktop as d, pathlib, sys; "
            f"sys.exit(0 if d.acquire_instance_lock(d.Config(pathlib.Path({str(cfg.path)!r}), {{}})) is None else 1)")
    assert subprocess.run([sys.executable, "-c", code], cwd=str(d.Path(d.__file__).parent)).returncode == 0
    first.close()


def test_config_file_is_owner_only(tmp_path):
    if os.name != "posix":
        pytest.skip("POSIX permissions")
    cfg = d.Config(tmp_path / "c.toml", {"token": "pk_secret"})
    cfg.save()
    cfg.save()  # rewriting keeps it private too
    assert (cfg.path.stat().st_mode & 0o777) == 0o600


def test_cloud_discover_does_not_wake_itself(tmp_path):
    w = FakeWorker("pk_test")
    try:
        d.discover_worker(d.Config(tmp_path / "c.toml", {"token": "pk_test", "api_url": w.api_url,
                                                           "device_id": "ab" * 16}))
        assert w.discovers == [{}]  # device_id here would send a wake-up to this device
        oss = d.Config(tmp_path / "o.toml", {"opensource_server_enabled": True, "opensource_user_id": "pk_test",
                                             "opensource_api_url": w.api_url, "device_id": "ab" * 16})
        d.discover_worker(oss)
        assert w.discovers[1] == {"device_id": "ab" * 16}  # the mcp-server requires it
    finally:
        w.close()


def _connected_client(tmp_path, w, **extra):
    cfg = d.Config(tmp_path / "c.toml", {"token": "pk_test", "api_url": w.api_url, "device_id": "ab" * 16, **extra})
    client = d.DeviceClient(cfg)
    client.start()
    assert w.phone_ready.wait(10), client.status
    assert _wait(lambda: client.status == d.CONNECTED)
    return client


def test_wake_up_for_current_worker_keeps_the_connection(tmp_path, fakes):
    w = FakeWorker("pk_test")
    try:
        client = _connected_client(tmp_path, w)
        first = w.phone
        client._on_sse_event({"type": "connect", "wsUrl": f"ws://127.0.0.1:{w.ws_port}",
                              "target_device_id": "ab" * 16})
        time.sleep(0.5)
        assert w.phone is first and client.status == d.CONNECTED
        client._last_heard -= 120  # silent for two minutes: a wake-up should reconnect
        w.phone_ready.clear()
        client._on_sse_event({"type": "connect", "wsUrl": f"ws://127.0.0.1:{w.ws_port}",
                              "target_device_id": "ab" * 16})
        assert w.phone_ready.wait(10) and w.phone is not first
        client.stop()
    finally:
        w.close()


def test_disconnect_ignores_wake_ups_until_connect(tmp_path, fakes):
    w = FakeWorker("pk_test")
    try:
        client = _connected_client(tmp_path, w)
        client.disconnect()
        assert _wait(lambda: client.status == d.DISCONNECTED)
        w.phone_ready.clear()
        client._on_sse_event({"type": "connect", "wsUrl": f"ws://127.0.0.1:{w.ws_port}",
                              "target_device_id": "ab" * 16})
        time.sleep(0.5)
        assert not w.phone_ready.is_set() and client.paused
        client.connect()
        assert w.phone_ready.wait(10) and not client.paused
        client.stop()
    finally:
        w.close()


def test_pings_are_answered_while_a_command_runs(tmp_path, fakes, monkeypatch):
    release = threading.Event()

    def slow(params):
        release.wait(10)
        return {}
    monkeypatch.setitem(d.SPECIAL_COMMANDS, "slow", slow)
    w = FakeWorker("pk_test")
    try:
        client = _connected_client(tmp_path, w)
        w.phone.send(json.dumps({"id": 1, "cmd": "slow"}))
        assert _wait(lambda: {"ack": 1} in w.responses)
        w.phone.send(json.dumps({"type": "ping"}))
        assert _wait(lambda: {"type": "pong"} in w.responses)
        assert not any(r.get("id") == 1 for r in w.responses)  # still running
        release.set()
        assert _wait(lambda: {"id": 1, "status": "ok", "result": {}} in w.responses)
        client.stop()
    finally:
        w.close()


def test_reconnect_after_wake_up_rediscovers(tmp_path, fakes):
    w = FakeWorker("pk_test")
    try:
        client = _connected_client(tmp_path, w)
        n = len(w.discovers)
        w.phone_ready.clear()
        client._connect("ws://127.0.0.1:1")  # a wake-up naming a worker that is gone
        assert w.phone_ready.wait(15), client.status  # came back via discovery
        assert len(w.discovers) > n
        client.stop()
    finally:
        w.close()


def test_browser_sign_in_requires_the_state_it_sent(tmp_path, monkeypatch):
    import urllib.error
    import urllib.parse
    import urllib.request
    opened = []
    monkeypatch.setattr(d.webbrowser, "open", lambda url: opened.append(url) or True)
    cfg = d.Config(tmp_path / "c.toml", {})
    t = d.browser_sign_in(cfg, timeout=10)
    assert _wait(lambda: opened)
    q = urllib.parse.parse_qs(urllib.parse.urlparse(opened[0]).query)
    base = f"http://127.0.0.1:{q['port'][0]}/callback"
    with pytest.raises(urllib.error.HTTPError):  # a planted key without our state
        urllib.request.urlopen(f"{base}?token=pk_attacker&state=guess", timeout=5)
    assert cfg.token == ""
    urllib.request.urlopen(f"{base}?token=pk_mine&email=a%40b.c&state={q['state'][0]}", timeout=5).read()
    t.join(5)
    assert cfg.token == "pk_mine" and cfg.email == "a@b.c"


def test_replaced_connection_does_not_reconnect(tmp_path, fakes):
    w = FakeWorker("pk_test")
    try:
        client = _connected_client(tmp_path, w)
        w.phone_ready.clear()
        w.phone.close(code=d.REPLACED_CLOSE_CODE, reason="replaced: another connection for this device_id")
        assert _wait(lambda: client.last_error == d.REPLACED_MESSAGE)
        time.sleep(2.5)  # past the first reconnect delay
        assert not w.phone_ready.is_set() and client.paused and client.status == d.DISCONNECTED
        client._on_sse_event({"type": "connect", "wsUrl": f"ws://127.0.0.1:{w.ws_port}",
                              "target_device_id": "ab" * 16})
        time.sleep(0.5)
        assert not w.phone_ready.is_set()  # wake-ups ignored too
        client.connect()  # the user takes over
        assert w.phone_ready.wait(10)
        client.stop()
    finally:
        w.close()


def test_drain_close_reconnects(tmp_path, fakes):
    w = FakeWorker("pk_test")
    try:
        client = _connected_client(tmp_path, w)
        w.phone_ready.clear()
        w.phone.close(code=1012, reason="worker draining, reconnect")
        assert w.phone_ready.wait(10)
        assert not client.paused
        client.stop()
    finally:
        w.close()


def test_replaced_sse_event_stops_the_stream(tmp_path, fakes):
    w = FakeWorker("pk_test", discover_http=True)  # discovery -> SSE port; WS via worker_url
    try:
        client = _connected_client(tmp_path, w, worker_url=f"ws://127.0.0.1:{w.ws_port}")
        assert w.sse_ready.wait(10)
        gen = client._sse_gen
        w.push_sse({"type": "replaced", "reason": "another stream"})
        assert _wait(lambda: client.paused and client._sse_gen != gen and client.status == d.DISCONNECTED)
        assert client.last_error == d.REPLACED_MESSAGE
        w.sse_ready.clear()
        client.connect()
        assert w.sse_ready.wait(10)  # Connect restarts the event stream
        client.stop()
    finally:
        w.close()
