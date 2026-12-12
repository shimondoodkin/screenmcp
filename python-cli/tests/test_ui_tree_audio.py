"""ui_tree engine (platform-neutral walk over fake elements) and play_audio format handling."""
import base64
import json

import pytest

import screenmcp_cli as app


class El:
    """Fake element implementing the adapter interface used by walk_ui_tree."""

    def __init__(self, name="", ctype="Pane", bounds=(0, 0, 100, 100), aid="", kids=(),
                 offscreen=False, hwnd=0, **raw):
        self._name, self._ctype, self._b, self._aid = name, ctype, list(bounds) if bounds else None, aid
        self._kids, self._off, self._hwnd, self._raw = list(kids), offscreen, hwnd, raw

    def offscreen(self): return self._off
    def bounds(self): return self._b
    def name(self): return self._name
    def automation_id(self): return self._aid
    def control_type(self): return self._ctype
    def hwnd(self): return self._hwnd
    def children(self): return iter(self._kids)

    def raw(self, ctype, name, aid, b, path):
        d = {"text": name, "controlType": ctype, "resourceId": aid, "bounds": b, "path": path,
             "enabled": True, "hwnd": self._hwnd}
        d.update(self._raw)
        return d


VIEW = [0, 0, 1000, 1000]


def opts(**kw):
    return app.parse_ui_tree_opts(kw)


def desktop():
    ok = El("OK", "Button", (10, 10, 60, 30), clickable=True)
    name = El("Name", "Edit", (10, 40, 200, 60), editable=True, value="bob")
    hidden = El("Hidden", "Button", (0, 0, 5, 5), offscreen=True)
    noise = El("", "Pane", (300, 300, 310, 310))           # no name, no id, no kids -> pruned
    app_win = El("Notepad", "Window", (0, 0, 500, 500), kids=[ok, name, hidden, noise], hwnd=42)
    inside = El("Covered", "Window", (100, 100, 200, 200))  # enclosed by Notepad -> pruned
    other = El("Other app", "Window", (600, 0, 900, 300), hwnd=7, kids=[El("Go", "Button", (610, 10, 650, 30))])
    return [app_win, inside, other]


def test_nested_shape_and_pruning():
    res = app.walk_ui_tree(desktop(), opts(), VIEW)
    tree = res["tree"]
    assert [n["text"] for n in tree] == ["Notepad", "Other app"]
    kids = tree[0]["children"]
    assert [k["text"] for k in kids] == ["OK", "Name"]
    assert kids[0]["clickable"] is True and kids[0]["bounds"]["width"] == 50
    assert kids[1]["value"] == "bob" and kids[1]["editable"] is True
    assert tree[0]["hwnd"] == 42


def test_flat_has_center_and_path():
    nodes = app.walk_ui_tree(desktop(), opts(format="flat"), VIEW)["nodes"]
    ok = next(n for n in nodes if n.get("text") == "OK")
    assert ok == {"controlType": "Button", "text": "OK", "cx": 35, "cy": 20, "path": "Notepad"}


def test_filters_types_text_region_window():
    flat = lambda **kw: [n.get("text") for n in app.walk_ui_tree(desktop(), opts(format="flat", **kw), VIEW)["nodes"]]
    assert flat(types=["button"]) == ["OK", "Go"]
    assert flat(text_match="NAM") == ["Name"]
    assert flat(text_match="^O", regex=True) == ["OK", "Other app"]
    assert flat(region={"min_x": 0, "min_y": 0, "max_x": 100, "max_y": 100}, types=["button"]) == ["OK"]
    assert flat(window="other") == ["Other app", "Go"]
    assert flat(window=42, max_depth=1) == ["Notepad"]


def test_option_validation_messages():
    for bad, msg in [({"window": ""}, "window: empty string"),
                     ({"region": {"min_x": 5, "min_y": 0, "max_x": 1, "max_y": 9}}, "region: max_x/max_y"),
                     ({"region_mode": "outside"}, "region_mode"),
                     ({"max_depth": 0}, "max_depth: must be >= 1"),
                     ({"fields": ["nope"]}, "fields: unknown field 'nope'"),
                     ({"text_match": "(", "regex": True}, "text_match: invalid regex")]:
        with pytest.raises(app.UiTreeError, match=msg.replace("(", r"\(")):
            app.parse_ui_tree_opts(bad)


def test_cmd_ui_tree_window_list_scales_to_screenshot_space(monkeypatch):
    monkeypatch.setattr(app, "IS_WIN", False)
    monkeypatch.setattr(app, "_primary_native", lambda: (2912, 1638))
    monkeypatch.setattr(app, "_win_list", lambda: [
        {"title": "Term", "x": 0, "y": 0, "width": 2912, "height": 1638, "index": 0, "state": "normal"}])
    out = json.loads(app.cmd_ui_tree({})["content"][0]["text"])
    assert out["tree"][0]["text"] == "Term"
    assert out["tree"][0]["bounds"]["width"] == 1456 and out["tree"][0]["bounds"]["height"] == 819
    assert out["os"] in ("linux", "mac")


@pytest.mark.parametrize("head,ext", [
    (b"RIFF\x00\x00\x00\x00WAVE", "wav"), (b"ID3\x04\x00", "mp3"), (b"\xff\xfb\x90\x00", "mp3"),
    (b"\xff\xf3\x90\x00", "mp3"), (b"OggS\x00", "ogg"), (b"fLaC\x00", "flac"),
    (b"\x00\x00\x00\x20ftypM4A \x00", "m4a"), (b"junkjunk", None)])
def test_audio_format_detection(head, ext):
    assert app.audio_format(head) == ext


def test_play_audio_writes_temp_file_and_plays(monkeypatch):
    played = {}

    def fake_play(path, volume):
        with open(path, "rb") as f:
            played.update(path=path, data=f.read(), volume=volume)

    monkeypatch.setattr(app, "IS_WIN", False)
    monkeypatch.setattr(app, "_play_file_unix", fake_play)
    mp3 = b"ID3\x04\x00\x00" + b"\x00" * 20
    out = app.cmd_play_audio({"audio_data": base64.b64encode(mp3).decode(), "volume": 2})
    assert '"status": "ok"' in out["content"][0]["text"]
    assert played["data"] == mp3 and played["path"].endswith(".mp3") and played["volume"] == 1.0
    import os
    assert not os.path.exists(played["path"])  # temp file cleaned up


def test_play_audio_rejects_unknown_format():
    out = app.cmd_play_audio({"audio_data": base64.b64encode(b"hello world").decode()})
    assert "unsupported audio format" in out["content"][0]["text"]
