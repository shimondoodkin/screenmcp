#!/usr/bin/env python3
# === IMPORTS & CONSTANTS ===
import sys
import json

VERSION = "0.1.0"
SERVER_NAME = "screenmcp-cli"
DEFAULT_W = 1456
DEFAULT_H = 819

# Populated in the REGISTRY section near the bottom of the file.
TOOLS = {}


# === COORDINATE SCALING ===
def scaled_space(maxw, maxh):
    """Resolve the screenshot-space dimensions. None -> default; 0 kept as 0 (native)."""
    w = DEFAULT_W if maxw is None else maxw
    h = DEFAULT_H if maxh is None else maxh
    return (w, h)


def _axis(coord, native_dim, scaled_dim):
    if scaled_dim == 0:           # 0 => native passthrough, no scaling
        return int(round(coord))
    return int(round(coord * native_dim / scaled_dim))


def to_native(x, y, native, maxw=None, maxh=None):
    """Map a coordinate from screenshot space to native screen pixels."""
    sw, sh = scaled_space(maxw, maxh)
    return (_axis(x, native[0], sw), _axis(y, native[1], sh))


def provider_default_size(model, w, h):
    """Model-tuned default screenshot size from real screen w x h, or None if unknown.
    Shared algorithm with the desktop clients — see docs/model-sizing.md."""
    wf, hf = float(w), float(h)
    if model == "claude":
        max_pixels, max_edge = 1_176_000.0, 1568.0
        s = min(1.0, max_edge / max(wf, hf), (max_pixels / (wf * hf)) ** 0.5)
        mw, mh = int(wf * s), int(hf * s)  # floor
        while mw * mh > max_pixels and (mw > 1 or mh > 1):
            if mw >= mh:
                mw -= 1
            else:
                mh -= 1
        return (mw, mh)
    if model == "gemini":
        short_cap, long_cap = 1080.0, 1920.0
        if w >= h:
            s = min(1.0, long_cap / wf, short_cap / hf)
        else:
            s = min(1.0, long_cap / hf, short_cap / wf)
        return (round(wf * s), round(hf * s))
    if model == "chatgpt":
        short = min(wf, hf)
        s = min(1.0, 768.0 / short)
        long = max(wf, hf)
        if long * s > 2048.0:
            s = 2048.0 / long
        return (_round16(wf * s), _round16(hf * s))
    return None


def _round16(x):
    return max(16, round(x / 16.0) * 16)


def resolve_space(args, native):
    """Effective (width, height) screenshot space for a coordinate command.
    Model applies only when neither max_width nor max_height is given; an explicit
    override or unknown model falls back to scaled_space (default 1456x819)."""
    maxw, maxh = args.get("max_width"), args.get("max_height")
    if maxw is None and maxh is None and args.get("model"):
        sized = provider_default_size(args["model"], native[0], native[1])
        if sized:
            return sized
    return scaled_space(maxw, maxh)


def to_native_space(x, y, native, space):
    """Map a coordinate from a resolved screenshot space to native screen pixels."""
    return (_axis(x, native[0], space[0]), _axis(y, native[1], space[1]))


# === PLATFORM DETECTION ===
IS_WIN = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")

PRIMARY_MOD = "cmd" if IS_MAC else "ctrl"


def nav_keymap():
    if IS_MAC:
        return {"back": ["cmd", "["], "home": ["f3"], "recents": ["cmd", "tab"]}
    if IS_WIN:
        return {"back": ["alt", "left"], "home": ["cmd"], "recents": ["alt", "tab"]}
    return {"back": ["alt", "left"], "home": ["cmd"], "recents": ["alt", "tab"]}


# Lazy backend singletons (overridable in tests).
_mouse = None
_keyboard = None
_grabber_local = None  # threading.local: one mss instance per thread (see grabber())


def mouse():
    global _mouse
    if _mouse is None:
        from pynput.mouse import Controller
        _mouse = Controller()
    return _mouse


def keyboard():
    global _keyboard
    if _keyboard is None:
        from pynput.keyboard import Controller
        _keyboard = Controller()
    return _keyboard


def grabber():
    """Per-thread mss instance. On Windows an mss object holds GDI device contexts that
    only work on the thread that created it; using it from another thread fails with
    "BitBlt failed". The cloud client runs commands on a new thread after every reconnect."""
    global _grabber_local
    if _grabber_local is None:
        import threading
        _grabber_local = threading.local()
    g = getattr(_grabber_local, "mss", None)
    if g is None:
        import mss
        g = _grabber_local.mss = mss.mss()
    return g


# === VISION ===
import base64 as _b64
from io import BytesIO


def _primary_native():
    """Native (width, height) of the primary monitor."""
    mon = grabber().monitors[1]
    return (mon["width"], mon["height"])


def _encode_webp(shot, target=None, overlay=None):
    """shot: mss screenshot. target: optional (w,h) to resize the encoded image to.
    overlay: optional dict {dots, radius, map} painted onto the image before encode."""
    from PIL import Image
    img = Image.frombytes("RGB", shot.size, shot.rgb)
    if target and target[0] and target[1]:
        img = img.resize(target)
    if overlay:
        img = _draw_overlays(img, overlay)
    buf = BytesIO()
    img.save(buf, format="WEBP")
    return _b64.b64encode(buf.getvalue()).decode("ascii")


_NAMED_COLORS = {
    "red": (255, 0, 0), "lime": (0, 255, 0), "green": (0, 255, 0), "blue": (0, 0, 255),
    "cyan": (0, 255, 255), "yellow": (255, 255, 0), "magenta": (255, 0, 255),
    "orange": (255, 136, 0), "white": (255, 255, 255), "black": (0, 0, 0),
}


def _parse_color(s):
    """Named color or #rrggbb -> (r,g,b). Defaults to red."""
    if not s:
        return (255, 0, 0)
    if s.startswith("#") and len(s) == 7:
        try:
            return tuple(int(s[i:i + 2], 16) for i in (1, 3, 5))
        except ValueError:
            return (255, 0, 0)
    return _NAMED_COLORS.get(s.lower(), (255, 0, 0))


def _overlay_from_args(args, map_xy):
    """Build an overlay dict from command args, or None if no dots requested.
    map_xy: (x, y) screenshot-space -> (px, py) image pixels, or None to clip."""
    dots = args.get("dots")
    if not dots:
        return None
    return {"dots": dots, "radius": args.get("dot_radius", 3), "map": map_xy}


def _draw_overlays(img, overlay):
    """Paint estimated-click dots (filled circle + white/black contrast rings)."""
    from PIL import ImageDraw
    dots = overlay.get("dots") or []
    if not dots:
        return img
    radius = max(1, min(100, int(overlay.get("radius", 3))))
    mp = overlay["map"]
    img = img.convert("RGB")
    draw = ImageDraw.Draw(img)
    for d in dots:
        pt = mp(float(d["x"]), float(d["y"]))
        if pt is None:
            continue
        px, py = pt
        col = _parse_color(d.get("color"))
        draw.ellipse([px - radius, py - radius, px + radius, py + radius], fill=col)
        draw.ellipse([px - radius - 1, py - radius - 1, px + radius + 1, py + radius + 1], outline=(255, 255, 255))
        draw.ellipse([px - radius - 2, py - radius - 2, px + radius + 2, py + radius + 2], outline=(0, 0, 0))
    return img


def _image_result(b64):
    return {"content": [{"type": "image", "data": b64, "mimeType": "image/webp"}]}


def _text_result(obj):
    return {"content": [{"type": "text", "text": json.dumps(obj, indent=2)}]}


def cmd_get_screen_size(args):
    nw, nh = _primary_native()
    sw, sh = resolve_space(args, (nw, nh))
    return _text_result({"width": sw or nw, "height": sh or nh,
                         "original_width": nw, "original_height": nh})


def cmd_screenshot(args):
    native = _primary_native()
    sw, sh = resolve_space(args, native)
    mon = grabber().monitors[1]
    shot = grabber().grab(mon)
    target = None if (sw == 0 or sh == 0) else (sw, sh)
    # Output image == screenshot space, so dots map at identity (clipped to bounds).
    out_w, out_h = (sw, sh) if target else native

    def _map(x, y):
        px, py = round(x), round(y)
        return (px, py) if 0 <= px < out_w and 0 <= py < out_h else None

    overlay = _overlay_from_args(args, _map)
    return _image_result(_encode_webp(shot, target, overlay))


def cmd_screenshot_region(args):
    native = _primary_native()
    space = resolve_space(args, native)
    x1, y1 = to_native_space(args["min_x"], args["min_y"], native, space)
    x2, y2 = to_native_space(args["max_x"], args["max_y"], native, space)
    region = {"left": x1, "top": y1, "width": max(1, x2 - x1), "height": max(1, y2 - y1)}
    shot = grabber().grab(region)
    # Output is the native crop (no resize): map screenshot-space dot -> native, minus origin.
    rw, rh = region["width"], region["height"]

    def _map(x, y):
        nx, ny = to_native_space(x, y, native, space)
        px, py = round(nx - x1), round(ny - y1)
        return (px, py) if 0 <= px < rw and 0 <= py < rh else None

    overlay = _overlay_from_args(args, _map)
    return _image_result(_encode_webp(shot, None, overlay))  # native resolution, no resize


def cmd_active_window(args):
    info = active_window_info()  # provided by the WINDOW MANAGEMENT section
    return _text_result(info)


def cmd_screenshot_window(args):
    win = find_window(args.get("title"), args.get("index"))  # WINDOW MANAGEMENT section
    if win is None:
        return _text_result({"status": "error", "error": "window not found"})
    region = {"left": win["x"], "top": win["y"], "width": win["width"], "height": win["height"]}
    shot = grabber().grab(region)
    return _image_result(_encode_webp(shot))


# === KEYBOARD ===
def resolve_key(name):
    """Map a key name to a pynput key object, or return a 1-char string as-is."""
    from pynput.keyboard import Key
    name = str(name).lower()
    special = {
        "shift": Key.shift, "ctrl": Key.ctrl, "control": Key.ctrl,
        "alt": Key.alt, "meta": Key.cmd, "win": Key.cmd, "cmd": Key.cmd,
        "super": Key.cmd, "tab": Key.tab, "enter": Key.enter, "return": Key.enter,
        "escape": Key.esc, "esc": Key.esc, "space": Key.space,
        "backspace": Key.backspace, "delete": Key.delete, "del": Key.delete,
        "home": Key.home, "end": Key.end, "pageup": Key.page_up,
        "pagedown": Key.page_down, "up": Key.up, "down": Key.down,
        "left": Key.left, "right": Key.right,
    }
    if name in special:
        return special[name]
    if len(name) > 1 and name[0] == "f" and name[1:].isdigit():
        return getattr(Key, name)  # f1..f12
    return name  # single character


def _ok(extra=None):
    obj = {"status": "ok"}
    if extra:
        obj.update(extra)
    return _text_result(obj)


def cmd_type(args):
    keyboard().type(args.get("text", ""))
    return _ok()


def cmd_press_key(args):
    k = resolve_key(args["key"])
    keyboard().press(k)
    keyboard().release(k)
    return _ok()


def cmd_hold_key(args):
    keyboard().press(resolve_key(args["key"]))
    return _ok()


def cmd_release_key(args):
    keyboard().release(resolve_key(args["key"]))
    return _ok()


def cmd_hotkey(args):
    keys = [resolve_key(k) for k in args["keys"]]
    for k in keys:
        keyboard().press(k)
    for k in reversed(keys):
        keyboard().release(k)
    return _ok()


# === MOUSE ===
import time as _time


def _move(args):
    native = _primary_native()
    space = resolve_space(args, native)
    nx, ny = to_native_space(args["x"], args["y"], native, space)
    mouse().position = (nx, ny)
    return nx, ny


def _button(name="left"):
    from pynput.mouse import Button
    return {"left": Button.left, "right": Button.right, "middle": Button.middle}[name]


def cmd_mouse_move(args):
    _move(args)
    return _ok()


def cmd_click(args):
    _move(args)
    mouse().click(_button("left"), 1)
    return _ok()


def cmd_right_click(args):
    _move(args)
    mouse().click(_button("right"), 1)
    return _ok()


def cmd_middle_click(args):
    _move(args)
    mouse().click(_button("middle"), 1)
    return _ok()


def cmd_double_click(args):
    _move(args)
    mouse().click(_button("left"), 2)
    return _ok()


def cmd_long_click(args):
    _move(args)
    mouse().press(_button("left"))
    _time.sleep(args.get("duration", 1000) / 1000.0)
    mouse().release(_button("left"))
    return _ok()


def cmd_drag(args):
    native = _primary_native()
    space = resolve_space(args, native)
    sx, sy = to_native_space(args["startX"], args["startY"], native, space)
    ex, ey = to_native_space(args["endX"], args["endY"], native, space)
    mouse().position = (sx, sy)
    mouse().press(_button("left"))
    _time.sleep(args.get("duration", 300) / 1000.0)
    mouse().position = (ex, ey)
    mouse().release(_button("left"))
    return _ok()


def cmd_scroll(args):
    _move(args)
    direction = args.get("direction")
    if direction:
        amount = args.get("amount", 3)
        dx, dy = {"up": (0, amount), "down": (0, -amount),
                  "left": (-amount, 0), "right": (amount, 0)}[direction]
    else:
        dx, dy = args.get("dx", 0), args.get("dy", 0)
    mouse().scroll(dx, dy)
    return _ok()


def cmd_mouse_scroll(args):
    return cmd_scroll(args)


# === WINDOW MANAGEMENT ===
def _win_list():
    """Return list of native-pixel window dicts: {title,x,y,width,height,index,state}."""
    if IS_WIN:
        return _win_list_windows()
    if IS_MAC:
        return _win_list_mac()
    if IS_LINUX:
        return _win_list_linux()
    return []


def _win_list_windows():
    import pygetwindow as gw
    out = []
    for i, w in enumerate(gw.getAllWindows()):
        if not w.title:
            continue
        state = "minimized" if w.isMinimized else ("maximized" if w.isMaximized else "normal")
        out.append({"title": w.title, "x": w.left, "y": w.top,
                    "width": w.width, "height": w.height, "index": i, "state": state})
    return out


def _win_list_mac():
    try:
        from Quartz import (CGWindowListCopyWindowInfo, kCGWindowListOptionOnScreenOnly,
                            kCGNullWindowID)
    except Exception:
        return []
    info = CGWindowListCopyWindowInfo(kCGWindowListOptionOnScreenOnly, kCGNullWindowID)
    out = []
    for i, w in enumerate(info or []):
        name = w.get("kCGWindowName") or w.get("kCGWindowOwnerName") or ""
        b = w.get("kCGWindowBounds") or {}
        if not name:
            continue
        out.append({"title": name, "x": int(b.get("X", 0)), "y": int(b.get("Y", 0)),
                    "width": int(b.get("Width", 0)), "height": int(b.get("Height", 0)),
                    "index": i, "state": "normal"})
    return out


def _win_list_linux():
    import subprocess
    try:
        raw = subprocess.check_output(["wmctrl", "-lG"], text=True)
    except Exception:
        return []
    out = []
    for i, line in enumerate(raw.splitlines()):
        parts = line.split(None, 7)
        if len(parts) < 8:
            continue
        _, _, x, y, w, h, _, title = parts
        out.append({"title": title, "x": int(x), "y": int(y),
                    "width": int(w), "height": int(h), "index": i, "state": "normal"})
    return out


def _scale_bounds_to_space(win):
    nw, nh = _primary_native()
    fx, fy = (DEFAULT_W / nw if nw else 1), (DEFAULT_H / nh if nh else 1)
    return {**win,
            "x": int(round(win["x"] * fx)), "y": int(round(win["y"] * fy)),
            "width": int(round(win["width"] * fx)), "height": int(round(win["height"] * fy))}


def find_window(title=None, index=None):
    wins = _win_list()
    if index is not None and 0 <= index < len(wins):
        return wins[index]
    if title:
        for w in wins:
            if title.lower() in w["title"].lower():
                return w
    return None


def active_window_info():
    if IS_WIN:
        import pygetwindow as gw
        w = gw.getActiveWindow()
        if not w:
            return {"status": "error", "error": "no active window"}
        return {"title": w.title, "x": w.left, "y": w.top, "width": w.width, "height": w.height}
    if IS_MAC:
        wins = _win_list_mac()
        return wins[0] if wins else {"status": "error", "error": "no active window"}
    if IS_LINUX:
        import subprocess
        try:
            name = subprocess.check_output(
                ["xdotool", "getactivewindow", "getwindowname"], text=True).strip()
            return {"title": name}
        except Exception:
            return {"status": "ok", "unsupported": True, "reason": "xdotool not available"}
    return {"status": "ok", "unsupported": True, "reason": "unsupported platform"}


def cmd_list_windows(args):
    return _text_result({"windows": [_scale_bounds_to_space(w) for w in _win_list()]})


def cmd_focus_window(args):
    win = find_window(args.get("title"), args.get("index"))
    if win is None:
        return _text_result({"status": "error", "error": "window not found"})
    if IS_WIN:
        import pygetwindow as gw
        target = gw.getWindowsWithTitle(win["title"])
        if target:
            try:
                target[0].activate()
            except Exception:
                target[0].minimize()
                target[0].restore()
    elif IS_MAC:
        import subprocess
        # The title goes in as an argument, never into the script text: window titles come
        # from other apps (a web page sets its own), and a quote in one would let it run
        # arbitrary AppleScript, including "do shell script".
        script = ('on run argv\n'
                  'tell application "System Events" to set frontmost of '
                  '(first process whose name contains (item 1 of argv)) to true\n'
                  'end run')
        subprocess.run(["osascript", "-e", script, win["title"]], check=False)
    elif IS_LINUX:
        import subprocess
        subprocess.run(["wmctrl", "-a", win["title"]], check=False)
    return _ok({"focused": win["title"]})


# === NAVIGATION ===
def _send_combo(keys):
    resolved = [resolve_key(k) for k in keys]
    for k in resolved:
        keyboard().press(k)
    for k in reversed(resolved):
        keyboard().release(k)


def cmd_back(args):
    _send_combo(nav_keymap()["back"])
    return _ok()


def cmd_home(args):
    _send_combo(nav_keymap()["home"])
    return _ok()


def cmd_recents(args):
    _send_combo(nav_keymap()["recents"])
    return _ok()


# === CLIPBOARD / TEXT ===
def _clip_get():
    import pyperclip
    return pyperclip.paste()


def _clip_set(text):
    import pyperclip
    pyperclip.copy(text)


def cmd_get_clipboard(args):
    return _text_result({"text": _clip_get()})


def cmd_set_clipboard(args):
    _clip_set(args.get("text", ""))
    return _ok()


def cmd_select_all(args):
    _send_combo([PRIMARY_MOD, "a"])
    return _ok()


def cmd_copy(args):
    _send_combo([PRIMARY_MOD, "c"])
    _time.sleep(0.05)
    if args.get("return_text"):
        return _text_result({"text": _clip_get()})
    return _ok()


def cmd_paste(args):
    if "text" in args:
        _clip_set(args["text"])
    _send_combo([PRIMARY_MOD, "v"])
    return _ok()


def cmd_get_text(args):
    original = _clip_get()
    try:
        cmd_select_all({})
        cmd_copy({})
        _time.sleep(0.05)
        text = _clip_get()
    finally:
        _clip_set(original)  # restore — heuristic must not clobber clipboard
    return _text_result({"text": text})


# === SYSTEM ===
import os as _os


def cmd_is_elevated(args):
    if IS_WIN:
        try:
            import ctypes
            elevated = bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            elevated = False
    else:
        elevated = (hasattr(_os, "geteuid") and _os.geteuid() == 0)
    return _text_result({"elevated": elevated})


def cmd_elevate(args):
    return _text_result({"status": "ok", "unsupported": True,
                         "reason": "cannot re-launch a live stdio process elevated"})


def _import_cv2():
    try:
        import cv2
        return cv2
    except Exception:
        return None


def cmd_list_cameras(args):
    cv2 = _import_cv2()
    if cv2 is None:
        return _text_result({"status": "ok", "unsupported": True, "reason": "opencv-python not installed"})
    found = []
    for i in range(5):
        cap = cv2.VideoCapture(i)
        if cap is not None and cap.isOpened():
            found.append(i)
            cap.release()
    return _text_result({"cameras": found})


def cmd_camera(args):
    cv2 = _import_cv2()
    if cv2 is None:
        return _text_result({"status": "ok", "unsupported": True, "reason": "opencv-python not installed"})
    index = args.get("index", 0)
    cap = cv2.VideoCapture(index)
    try:
        ok, frame = cap.read()
        if not ok:
            return _text_result({"status": "error", "error": f"camera {index} read failed"})
        ok, buf = cv2.imencode(".webp", frame)
        return _image_result(_b64.b64encode(buf.tobytes()).decode("ascii"))
    finally:
        cap.release()


# === UI TREE ===
# Port of windows/src/ui_tree.rs. The walk, filters and node shape are platform-neutral
# and run over a small element adapter; Windows supplies a UI Automation adapter, and
# macOS/Linux return the top-level window list like the compiled clients do.
import re as _re

_UIA_TYPES = {
    50000: "Button", 50001: "Calendar", 50002: "CheckBox", 50003: "ComboBox", 50004: "Edit",
    50005: "Hyperlink", 50006: "Image", 50007: "ListItem", 50008: "List", 50009: "Menu",
    50010: "MenuBar", 50011: "MenuItem", 50012: "ProgressBar", 50013: "RadioButton",
    50014: "ScrollBar", 50015: "Slider", 50016: "Spinner", 50017: "StatusBar", 50018: "Tab",
    50019: "TabItem", 50020: "Text", 50021: "ToolBar", 50022: "ToolTip", 50023: "Tree",
    50024: "TreeItem", 50025: "Custom", 50026: "Group", 50027: "Thumb", 50028: "DataGrid",
    50029: "DataItem", 50030: "Document", 50031: "SplitButton", 50032: "Window", 50033: "Pane",
    50034: "Header", 50035: "HeaderItem", 50036: "Table", 50037: "TitleBar", 50038: "Separator",
    50039: "SemanticZoom", 50040: "AppBar",
}

_NESTED_FIELDS = ["text", "value", "controlType", "className", "resourceId", "contentDescription",
                  "bounds", "enabled", "clickable", "editable", "scrollable", "checked", "focused", "hwnd"]
_FLAT_FIELDS = ["controlType", "text", "cx", "cy", "hwnd", "path"]
_ALL_FIELDS = set(_NESTED_FIELDS) | {"cx", "cy", "path"}


class UiTreeError(ValueError):
    pass


def parse_ui_tree_opts(args):
    """Validate ui_tree params (same rules and messages as parse_ui_tree_opts in Rust)."""
    o = {"window": None, "region": None, "region_mode": "inside", "types": None,
         "text_match": None, "max_depth": 10, "format": "nested", "fields": None}
    w = args.get("window")
    if w is not None:
        if isinstance(w, bool) or not isinstance(w, (str, int)):
            raise UiTreeError("window: must be string (title) or number (hwnd)")
        if isinstance(w, str):
            if not w:
                raise UiTreeError("window: empty string")
            o["window"] = ("title", w.lower())
        else:
            if w < 0:
                raise UiTreeError("window: hwnd must be a non-negative integer")
            o["window"] = ("hwnd", w)
    r = args.get("region")
    if r is not None:
        if not isinstance(r, dict):
            raise UiTreeError("region: must be an object")
        vals = []
        for k in ("min_x", "min_y", "max_x", "max_y"):
            if not isinstance(r.get(k), (int, float)) or isinstance(r.get(k), bool):
                raise UiTreeError(f"region.{k}: missing or not an integer")
            vals.append(int(r[k]))
        if vals[2] <= vals[0] or vals[3] <= vals[1]:
            raise UiTreeError("region: max_x/max_y must be greater than min_x/min_y")
        o["region"] = vals
    if "region_mode" in args:
        if args["region_mode"] not in ("inside", "intersect"):
            raise UiTreeError("region_mode: must be 'inside' or 'intersect'")
        o["region_mode"] = args["region_mode"]
    t = args.get("types")
    if t is not None:
        if not isinstance(t, list) or not all(isinstance(x, str) for x in t):
            raise UiTreeError("types: must be an array of strings")
        o["types"] = [x.lower() for x in t] or None
    tm = args.get("text_match")
    if tm is not None:
        if not isinstance(tm, str):
            raise UiTreeError("text_match: must be a string")
        if args.get("regex"):
            try:
                o["text_match"] = ("regex", _re.compile(tm))
            except _re.error as e:
                raise UiTreeError(f"text_match: invalid regex: {e}")
        else:
            o["text_match"] = ("substr", tm.lower())
    if "max_depth" in args:
        d = args["max_depth"]
        if not isinstance(d, int) or isinstance(d, bool):
            raise UiTreeError("max_depth: must be an integer")
        if d < 1:
            raise UiTreeError("max_depth: must be >= 1")
        o["max_depth"] = d
    if "format" in args:
        if args["format"] not in ("nested", "flat"):
            raise UiTreeError("format: must be 'nested' or 'flat'")
        o["format"] = args["format"]
    f = args.get("fields")
    if f is not None:
        if not isinstance(f, list) or not all(isinstance(x, str) for x in f):
            raise UiTreeError("fields: must be an array of strings")
        for x in f:
            if x not in _ALL_FIELDS:
                raise UiTreeError(f"fields: unknown field '{x}'")
        o["fields"] = f
    return o


def _passes_filter(o, ctype, text, b):
    if o["types"] and ctype.lower() not in o["types"]:
        return False
    tm = o["text_match"]
    if tm:
        if tm[0] == "substr" and tm[1] not in text.lower():
            return False
        if tm[0] == "regex" and not tm[1].search(text):
            return False
    r = o["region"]
    if r:
        if b is None:
            return False
        if o["region_mode"] == "inside":
            if not (b[0] >= r[0] and b[1] >= r[1] and b[2] <= r[2] and b[3] <= r[3]):
                return False
        elif b[2] <= r[0] or b[0] >= r[2] or b[3] <= r[1] or b[1] >= r[3]:
            return False
    return True


def build_ui_node(raw, o):
    """Sparse node dict from raw element properties (same shape as build_node_value)."""
    fields = o["fields"] or (_FLAT_FIELDS if o["format"] == "flat" else _NESTED_FIELDS)
    want = set(fields)
    out = {}
    b = raw.get("bounds")
    if "text" in want and raw.get("text"):
        out["text"] = raw["text"]
    if "value" in want and raw.get("editable") and raw.get("value"):
        out["value"] = raw["value"]
    out["controlType"] = raw.get("controlType", "Unknown")
    for key, field in (("className", "className"), ("resourceId", "resourceId"),
                       ("contentDescription", "contentDescription")):
        if field in want and raw.get(key):
            out[key] = raw[key]
    if "bounds" in want:
        l, t, r_, bt = b if b else (0, 0, 0, 0)
        out["bounds"] = {"left": l, "top": t, "right": r_, "bottom": bt,
                         "width": r_ - l, "height": bt - t}
    if "cx" in want and b:
        out["cx"] = (b[0] + b[2]) // 2
    if "cy" in want and b:
        out["cy"] = (b[1] + b[3]) // 2
    if "enabled" in want and not raw.get("enabled", True):
        out["enabled"] = False
    for flag in ("clickable", "editable", "scrollable"):
        if flag in want and raw.get(flag):
            out[flag] = True
    if "checked" in want and raw.get("checkable"):
        out["checked"] = bool(raw.get("checked"))
    if "focused" in want and raw.get("focusable"):
        out["focused"] = bool(raw.get("focused"))
    if "hwnd" in want and raw.get("hwnd"):
        out["hwnd"] = raw["hwnd"]
    if "path" in want:
        out["path"] = raw.get("path", "")
    return out


def _enclosed(inner, outer):
    return inner[0] >= outer[0] and inner[1] >= outer[1] and inner[2] <= outer[2] and inner[3] <= outer[3]


def _visible(el, viewport, sibling_rects):
    """Shared pruning: offscreen, outside the viewport, or hidden inside an earlier sibling."""
    if el.offscreen():
        return False, None
    b = el.bounds()
    if b is not None:
        if b[2] <= viewport[0] or b[0] >= viewport[2] or b[3] <= viewport[1] or b[1] >= viewport[3]:
            return False, b
        if any(_enclosed(b, sr) for sr in sibling_rects):
            return False, b
    return True, b


def _walk_nested(el, depth, o, sibling_rects, viewport, ancestors):
    ok, b = _visible(el, viewport, sibling_rects)
    if not ok:
        return None
    name, aid, ctype = el.name(), el.automation_id(), el.control_type()
    kids = []
    if depth < o["max_depth"]:
        ancestors.append(name or ctype)
        child_rects = []
        for c in el.children():
            node = _walk_nested(c, depth + 1, o, child_rects, viewport, ancestors)
            if node is not None:
                kids.append(node)
        ancestors.pop()
    real_bounds = b is not None and b[2] > b[0] and b[3] > b[1]
    if not kids and not name and not aid:
        return None
    if not real_bounds and not kids:
        return None
    if not _passes_filter(o, ctype, name, b) and not kids:
        return None
    node = build_ui_node(el.raw(ctype, name, aid, b, " / ".join(ancestors)), o)
    if kids:
        node["children"] = kids
    if real_bounds:
        sibling_rects.append(b)
    return node


def _walk_flat(el, depth, o, sibling_rects, viewport, ancestors, out):
    ok, b = _visible(el, viewport, sibling_rects)
    if not ok:
        return
    name, aid, ctype = el.name(), el.automation_id(), el.control_type()
    emitted_self = _passes_filter(o, ctype, name, b) and bool(name or aid)
    if emitted_self:
        out.append(build_ui_node(el.raw(ctype, name, aid, b, " / ".join(ancestors)), o))
    before = len(out)
    if depth < o["max_depth"]:
        ancestors.append(name or ctype)
        child_rects = []
        for c in el.children():
            _walk_flat(c, depth + 1, o, child_rects, viewport, ancestors, out)
        ancestors.pop()
    if (emitted_self or len(out) > before) and b is not None and b[2] > b[0] and b[3] > b[1]:
        sibling_rects.append(b)


def walk_ui_tree(top_level, o, viewport):
    """top_level: iterable of adapter elements (the desktop's children)."""
    wsel = o["window"]
    tops = []
    for el in top_level:
        if wsel and wsel[0] == "title" and wsel[1] not in el.name().lower():
            continue
        if wsel and wsel[0] == "hwnd" and el.hwnd() != wsel[1]:
            continue
        tops.append(el)
    rects = []
    if o["format"] == "flat":
        flat = []
        for el in tops:
            _walk_flat(el, 1, o, rects, viewport, [], flat)
        return {"nodes": flat}
    tree = []
    for el in tops:
        node = _walk_nested(el, 1, o, rects, viewport, [])
        if node is not None:
            tree.append(node)
    return {"tree": tree}


class _UiaElement:
    """UI Automation element adapter (Windows, via comtypes)."""

    def __init__(self, el, walker, uia):
        self.el, self.walker, self.uia = el, walker, uia

    def _get(self, attr, default):
        try:
            return getattr(self.el, attr)
        except Exception:
            return default

    def offscreen(self):
        return bool(self._get("CurrentIsOffscreen", False))

    def bounds(self):
        r = self._get("CurrentBoundingRectangle", None)
        return None if r is None else [int(r.left), int(r.top), int(r.right), int(r.bottom)]

    def name(self):
        return self._get("CurrentName", "") or ""

    def automation_id(self):
        return self._get("CurrentAutomationId", "") or ""

    def control_type(self):
        return _UIA_TYPES.get(self._get("CurrentControlType", 0), "Unknown")

    def hwnd(self):
        h = self._get("CurrentNativeWindowHandle", 0)
        return int(h or 0)

    def children(self):
        try:
            c = self.walker.GetFirstChildElement(self.el)
        except Exception:
            return
        while c:
            yield _UiaElement(c, self.walker, self.uia)
            try:
                c = self.walker.GetNextSiblingElement(c)
            except Exception:
                return

    def _pattern(self, pid, iface):
        try:
            p = self.el.GetCurrentPattern(pid)
            if not p:
                return None
            return p.QueryInterface(iface) if iface is not None else p
        except Exception:
            return None

    def raw(self, ctype, name, aid, b, path):
        u = self.uia
        focusable = bool(self._get("CurrentIsKeyboardFocusable", False))
        vp = self._pattern(u.UIA_ValuePatternId, u.IUIAutomationValuePattern)
        tp = self._pattern(u.UIA_TogglePatternId, u.IUIAutomationTogglePattern)
        value = ""
        if vp is not None:
            try:
                value = vp.CurrentValue or ""
            except Exception:
                pass
        checked = False
        if tp is not None:
            try:
                checked = tp.CurrentToggleState == u.ToggleState_On
            except Exception:
                pass
        return {
            "text": name, "value": value, "controlType": ctype,
            "className": self._get("CurrentClassName", "") or "", "resourceId": aid,
            "contentDescription": self._get("CurrentHelpText", "") or "", "bounds": b,
            "enabled": bool(self._get("CurrentIsEnabled", True)),
            "clickable": self._pattern(u.UIA_InvokePatternId, None) is not None,
            "editable": vp is not None, "scrollable": self._pattern(u.UIA_ScrollPatternId, None) is not None,
            "checkable": tp is not None, "checked": checked,
            "focusable": focusable,
            "focused": focusable and bool(self._get("CurrentHasKeyboardFocus", False)),
            "hwnd": self.hwnd(), "path": path,
        }


def _ui_tree_windows(o):
    try:
        import comtypes
        import comtypes.client
    except ImportError:
        raise UiTreeError("ui_tree on Windows needs comtypes (pip install comtypes)")
    try:
        comtypes.CoInitializeEx(comtypes.COINIT_APARTMENTTHREADED)  # per thread; repeat calls are fine
    except OSError:
        pass
    uia = comtypes.client.GetModule("UIAutomationCore.dll")
    automation = comtypes.client.CreateObject("{ff48dba4-60ef-4201-aa87-54103eef594e}",
                                              interface=uia.IUIAutomation)
    walker = automation.ControlViewWalker
    root = _UiaElement(automation.GetRootElement(), walker, uia)
    import ctypes
    gm = ctypes.windll.user32.GetSystemMetrics
    vx, vy, vw, vh = gm(76), gm(77), gm(78), gm(79)  # SM_[XY]VIRTUALSCREEN, SM_C[XY]VIRTUALSCREEN
    return walk_ui_tree(root.children(), o, [vx, vy, vx + vw, vy + vh])


def _ui_tree_window_list():
    """macOS / Linux: top-level windows, the same data the compiled clients return."""
    tree = []
    for w in _win_list():
        node = {"text": w["title"]} if w.get("title") else {}
        node["bounds"] = {"left": w["x"], "top": w["y"], "right": w["x"] + w["width"],
                          "bottom": w["y"] + w["height"], "width": w["width"], "height": w["height"]}
        tree.append(node)
    return {"tree": tree}


def _scale_ui_value(v, sx, sy):
    if isinstance(v, dict):
        out = {}
        for k, x in v.items():
            if k in ("left", "right", "x", "width") and isinstance(x, (int, float)):
                out[k] = round(x * sx, 1)
            elif k in ("top", "bottom", "y", "height") and isinstance(x, (int, float)):
                out[k] = round(x * sy, 1)
            elif k == "cx" and isinstance(x, int):
                out[k] = int(round(x * sx))
            elif k == "cy" and isinstance(x, int):
                out[k] = int(round(x * sy))
            else:
                out[k] = _scale_ui_value(x, sx, sy)
        return out
    if isinstance(v, list):
        return [_scale_ui_value(x, sx, sy) for x in v]
    return v


def cmd_ui_tree(args):
    o = parse_ui_tree_opts(args)
    native = _primary_native()
    space = resolve_space(args, native)
    sx = space[0] / native[0] if space[0] else 1.0
    sy = space[1] / native[1] if space[1] else 1.0
    if o["region"] and (sx != 1.0 or sy != 1.0):
        # region arrives in screenshot space; the tree is collected in native pixels
        r = o["region"]
        o["region"] = [int(r[0] / sx), int(r[1] / sy), int(round(r[2] / sx)), int(round(r[3] / sy))]
    if IS_WIN:
        result = _ui_tree_windows(o)
        result["os"] = "windows"
    else:
        result = _ui_tree_window_list()
        result["os"] = "mac" if IS_MAC else "linux"
    if sx != 1.0 or sy != 1.0:
        result = _scale_ui_value(result, sx, sy)
    return _text_result(result)


# === AUDIO ===
_AUDIO_MAGIC = ((b"RIFF", "wav"), (b"ID3", "mp3"), (b"OggS", "ogg"), (b"fLaC", "flac"))


def audio_format(data):
    """Detect the container from magic bytes; None if unknown."""
    for magic, ext in _AUDIO_MAGIC:
        if data.startswith(magic):
            return ext
    if len(data) > 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0:
        return "mp3"  # MPEG frame sync without an ID3 tag
    if len(data) > 12 and data[4:8] == b"ftyp":
        return "m4a"
    return None


def _play_file_windows(path, volume):
    import ctypes
    mci = ctypes.windll.winmm.mciSendStringW
    buf = ctypes.create_unicode_buffer(256)

    def send(cmd):
        err = mci(cmd, buf, 256, None)
        if err:
            msg = ctypes.create_unicode_buffer(256)
            ctypes.windll.winmm.mciGetErrorStringW(err, msg, 256)
            raise RuntimeError(f"MCI: {msg.value or err}")

    alias = f"smcp{_os.getpid()}"
    send(f'open "{path}" type mpegvideo alias {alias}')
    try:
        send(f"setaudio {alias} volume to {int(volume * 1000)}")
        send(f"play {alias} wait")
    finally:
        mci(f"close {alias}", None, 0, None)


def _play_file_unix(path, volume):
    import shutil
    import subprocess
    if IS_MAC:
        candidates = [["afplay", "-v", f"{volume:.2f}", path]]
    else:
        candidates = [
            ["ffplay", "-nodisp", "-autoexit", "-loglevel", "error", "-volume", str(int(volume * 100)), path],
            ["mpv", "--no-video", "--really-quiet", f"--volume={int(volume * 100)}", path],
            ["paplay", f"--volume={int(volume * 65536)}", path],
            ["mpg123", "-q", "-f", str(int(volume * 32768)), path],
            ["aplay", "-q", path],
        ]
    errors = []
    for cmd in candidates:
        if not shutil.which(cmd[0]):
            continue
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode == 0:
            return
        errors.append(f"{cmd[0]}: {proc.stderr.strip()[:200]}")  # e.g. aplay can't do mp3; try next
    if errors:
        raise RuntimeError("; ".join(errors))
    raise RuntimeError("no audio player found (install ffmpeg, mpv or mpg123)")


def _play_raw_pcm(args):
    """Legacy: raw PCM in 'audio' with sample_rate/channels/bytes_per_sample (needs simpleaudio)."""
    try:
        import simpleaudio
    except Exception:
        return _text_result({"status": "ok", "unsupported": True, "reason": "simpleaudio not installed"})
    data = _b64.b64decode(args["audio"])
    wave_obj = simpleaudio.WaveObject(data, num_channels=args.get("channels", 2),
                                      bytes_per_sample=args.get("bytes_per_sample", 2),
                                      sample_rate=args.get("sample_rate", 44100))
    wave_obj.play().wait_done()
    return _ok()


def cmd_play_audio(args):
    """Play a base64 audio file (WAV, MP3, OGG, FLAC, M4A) from 'audio_data', with optional
    volume 0..1. Same params as the compiled clients; 'audio' is accepted as an alias."""
    raw = args.get("audio_data")
    if raw is None and "audio" in args:
        data = _b64.b64decode(args["audio"])
        if audio_format(data) is None:
            return _play_raw_pcm(args)
    elif raw is None:
        raise KeyError("audio_data")
    else:
        data = _b64.b64decode(raw)
    if len(data) < 4:
        return _text_result({"status": "error", "error": "audio data too short to detect format"})
    ext = audio_format(data)
    if ext is None:
        return _text_result({"status": "error",
                             "error": "unsupported audio format: expected WAV, MP3, OGG, FLAC or M4A"})
    volume = max(0.0, min(1.0, float(args.get("volume", 1.0))))
    import tempfile
    fd, path = tempfile.mkstemp(prefix="screenmcp_audio_", suffix="." + ext)
    try:
        with _os.fdopen(fd, "wb") as f:
            f.write(data)
        if IS_WIN:
            try:
                _play_file_windows(path, volume)
            except RuntimeError:
                if ext != "wav":
                    raise
                import winsound  # MCI unavailable: WAV still plays via winsound (no volume)
                winsound.PlaySound(path, winsound.SND_FILENAME)
        else:
            _play_file_unix(path, volume)
    finally:
        try:
            _os.remove(path)
        except OSError:
            pass
    return _ok()


# === REGISTRY ===
def _schema(props=None, required=None):
    return {"type": "object", "properties": props or {}, "required": required or []}


_XY = {"x": {"type": "number"}, "y": {"type": "number"}}
_MODEL = {"model": {"type": "string",
                    "description": "claude|gemini|chatgpt — auto-sizes the screenshot and "
                                   "coordinate space to that model's vision limits when no "
                                   "explicit max_width/max_height is given."}}
_MAXWH = {"max_width": {"type": "number"}, "max_height": {"type": "number"}, **_MODEL}
_DOTS = {
    "dots": {"type": "array",
             "description": "Paint dots at estimated click positions (screenshot space) to verify before clicking.",
             "items": {"type": "object",
                       "properties": {"x": {"type": "number"}, "y": {"type": "number"},
                                      "color": {"type": "string", "description": "Named color or #rrggbb (default red)"}},
                       "required": ["x", "y"]}},
    "dot_radius": {"type": "integer", "description": "Dot radius in pixels (default 3)."},
}

TOOLS.update({
    "screenshot": {"description": "Take a screenshot (default 1456x819, WebP).",
                   "inputSchema": _schema({**_MAXWH, **_DOTS}), "handler": cmd_screenshot},
    "screenshot_region": {"description": "Capture a region at native resolution.",
                          "inputSchema": _schema({**_MAXWH, "min_x": {"type": "number"},
                                                  "min_y": {"type": "number"}, "max_x": {"type": "number"},
                                                  "max_y": {"type": "number"}, **_DOTS},
                                                 ["min_x", "min_y", "max_x", "max_y"]),
                          "handler": cmd_screenshot_region},
    "screenshot_window": {"description": "Capture a specific window by title or index.",
                          "inputSchema": _schema({"title": {"type": "string"}, "index": {"type": "number"}}),
                          "handler": cmd_screenshot_window},
    "active_window": {"description": "Get the currently focused window info.",
                      "inputSchema": _schema(), "handler": cmd_active_window},
    "get_screen_size": {"description": "Get screen dimensions (scaled + native).",
                        "inputSchema": _schema(_MAXWH), "handler": cmd_get_screen_size},
    "click": {"description": "Left-click at (x, y).",
              "inputSchema": _schema({**_XY, **_MAXWH}, ["x", "y"]), "handler": cmd_click},
    "right_click": {"description": "Right-click at (x, y).",
                    "inputSchema": _schema({**_XY, **_MAXWH}, ["x", "y"]), "handler": cmd_right_click},
    "double_click": {"description": "Double-click at (x, y).",
                     "inputSchema": _schema({**_XY, **_MAXWH}, ["x", "y"]), "handler": cmd_double_click},
    "middle_click": {"description": "Middle-click at (x, y).",
                     "inputSchema": _schema({**_XY, **_MAXWH}, ["x", "y"]), "handler": cmd_middle_click},
    "long_click": {"description": "Long press at (x, y). Optional duration ms (default 1000).",
                   "inputSchema": _schema({**_XY, **_MAXWH, "duration": {"type": "number"}}, ["x", "y"]),
                   "handler": cmd_long_click},
    "mouse_move": {"description": "Move cursor to (x, y) without clicking.",
                   "inputSchema": _schema({**_XY, **_MAXWH}, ["x", "y"]), "handler": cmd_mouse_move},
    "drag": {"description": "Drag from (startX,startY) to (endX,endY). Optional duration ms.",
             "inputSchema": _schema({"startX": {"type": "number"}, "startY": {"type": "number"},
                                     "endX": {"type": "number"}, "endY": {"type": "number"},
                                     "duration": {"type": "number"}, **_MAXWH},
                                    ["startX", "startY", "endX", "endY"]), "handler": cmd_drag},
    "scroll": {"description": "Scroll at (x,y) with dx/dy, or direction+amount.",
               "inputSchema": _schema({**_XY, "dx": {"type": "number"}, "dy": {"type": "number"},
                                       "direction": {"type": "string"}, "amount": {"type": "number"}, **_MAXWH},
                                      ["x", "y"]), "handler": cmd_scroll},
    "mouse_scroll": {"description": "Raw mouse wheel scroll at coordinates.",
                     "inputSchema": _schema({**_XY, "dx": {"type": "number"}, "dy": {"type": "number"}, **_MAXWH},
                                            ["x", "y"]), "handler": cmd_mouse_scroll},
    "type": {"description": "Type text into the focused field.",
             "inputSchema": _schema({"text": {"type": "string"}}, ["text"]), "handler": cmd_type},
    "press_key": {"description": "Press and release a single key.",
                  "inputSchema": _schema({"key": {"type": "string"}}, ["key"]), "handler": cmd_press_key},
    "hold_key": {"description": "Hold a key down.",
                 "inputSchema": _schema({"key": {"type": "string"}}, ["key"]), "handler": cmd_hold_key},
    "release_key": {"description": "Release a held key.",
                    "inputSchema": _schema({"key": {"type": "string"}}, ["key"]), "handler": cmd_release_key},
    "hotkey": {"description": "Press a key combination atomically, e.g. [ctrl, c].",
               "inputSchema": _schema({"keys": {"type": "array", "items": {"type": "string"}}}, ["keys"]),
               "handler": cmd_hotkey},
    "get_text": {"description": "Get text from focused field (clipboard heuristic, restores clipboard).",
                 "inputSchema": _schema(), "handler": cmd_get_text},
    "select_all": {"description": "Select all text (primary modifier + A).",
                   "inputSchema": _schema(), "handler": cmd_select_all},
    "copy": {"description": "Copy selection. Set return_text:true to get the text.",
             "inputSchema": _schema({"return_text": {"type": "boolean"}}), "handler": cmd_copy},
    "paste": {"description": "Paste. Optionally pass text to set clipboard first.",
              "inputSchema": _schema({"text": {"type": "string"}}), "handler": cmd_paste},
    "get_clipboard": {"description": "Read clipboard contents.",
                      "inputSchema": _schema(), "handler": cmd_get_clipboard},
    "set_clipboard": {"description": "Set clipboard to given text.",
                      "inputSchema": _schema({"text": {"type": "string"}}, ["text"]), "handler": cmd_set_clipboard},
    "list_windows": {"description": "List visible windows (bounds in screenshot space).",
                     "inputSchema": _schema(), "handler": cmd_list_windows},
    "focus_window": {"description": "Bring a window to front by title (substring) or index.",
                     "inputSchema": _schema({"title": {"type": "string"}, "index": {"type": "number"}}),
                     "handler": cmd_focus_window},
    "back": {"description": "Back navigation (platform hotkey).",
             "inputSchema": _schema(), "handler": cmd_back},
    "home": {"description": "Home / Start (platform hotkey).",
             "inputSchema": _schema(), "handler": cmd_home},
    "recents": {"description": "Recent windows / app switcher.",
                "inputSchema": _schema(), "handler": cmd_recents},
    "is_elevated": {"description": "Check if running with admin privileges.",
                    "inputSchema": _schema(), "handler": cmd_is_elevated},
    "elevate": {"description": "Request admin privileges (unsupported in stdio mode).",
                "inputSchema": _schema(), "handler": cmd_elevate},
    "camera": {"description": "Capture a frame from a camera (requires [camera] extra).",
               "inputSchema": _schema({"index": {"type": "number"}}), "handler": cmd_camera},
    "list_cameras": {"description": "List available cameras (requires [camera] extra).",
                     "inputSchema": _schema(), "handler": cmd_list_cameras},
    "play_audio": {"description": "Play a base64 audio file (WAV, MP3, OGG, FLAC, M4A). Optional volume 0..1.",
                   "inputSchema": _schema({"audio_data": {"type": "string", "description": "Base64 audio file"},
                                           "volume": {"type": "number", "description": "0.0-1.0 (default 1.0)"}},
                                          ["audio_data"]), "handler": cmd_play_audio},
    "ui_tree": {"description": "Accessibility tree of the screen (Windows: UI Automation; macOS/Linux: "
                               "top-level windows). Scope with window/region/types/text_match, cap "
                               "max_depth, format nested|flat. Coordinates in screenshot space.",
                "inputSchema": _schema({**_MAXWH,
                                        "window": {"type": ["string", "number"],
                                                   "description": "Title substring or hwnd (Windows)"},
                                        "region": {"type": "object", "properties": {
                                            "min_x": {"type": "number"}, "min_y": {"type": "number"},
                                            "max_x": {"type": "number"}, "max_y": {"type": "number"}}},
                                        "region_mode": {"type": "string", "enum": ["inside", "intersect"]},
                                        "types": {"type": "array", "items": {"type": "string"}},
                                        "text_match": {"type": "string"}, "regex": {"type": "boolean"},
                                        "max_depth": {"type": "integer"},
                                        "format": {"type": "string", "enum": ["nested", "flat"]},
                                        "fields": {"type": "array", "items": {"type": "string"}}}),
                "handler": cmd_ui_tree},
})


# === JSON-RPC STDIO SERVER ===
def _result(rpc_id, result):
    return {"jsonrpc": "2.0", "id": rpc_id, "result": result}


def _error(rpc_id, code, message):
    return {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": code, "message": message}}


def _handle(msg):
    """Return a response dict, or None for notifications/no-reply."""
    method = msg.get("method")
    rpc_id = msg.get("id")
    if method == "initialize":
        return _result(rpc_id, {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": VERSION},
        })
    if method == "notifications/initialized":
        return None
    if method == "ping":
        return _result(rpc_id, {})
    if method == "tools/list":
        return _result(rpc_id, {"tools": _list_tools()})
    if method == "tools/call":
        return _call_tool(rpc_id, msg.get("params") or {})
    if rpc_id is None:
        return None
    return _error(rpc_id, -32601, f"Method not found: {method}")


def _list_tools():
    return [
        {"name": n, "description": t["description"], "inputSchema": t["inputSchema"]}
        for n, t in TOOLS.items()
    ]


def _call_tool(rpc_id, params):
    name = params.get("name")
    args = params.get("arguments") or {}
    tool = TOOLS.get(name)
    if tool is None:
        return _error(rpc_id, -32602, f"Unknown tool: {name}")
    try:
        return _result(rpc_id, tool["handler"](args))
    except Exception as exc:  # surfaced as an MCP tool error, not a transport error
        return _result(rpc_id, {
            "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
            "isError": True,
        })


def serve(stdin, stdout):
    for raw in stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            stdout.write(json.dumps(_error(None, -32700, "Parse error")) + "\n")
            stdout.flush()
            continue
        resp = _handle(msg)
        if resp is not None:
            stdout.write(json.dumps(resp) + "\n")
            stdout.flush()


# === MAIN ===
def run():
    serve(sys.stdin, sys.stdout)


if __name__ == "__main__":
    run()
