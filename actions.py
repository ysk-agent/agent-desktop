import re
import time
import inspect
import asyncio
from typing import Optional, Tuple, get_type_hints
import Quartz

from kdl_subset import cast_value, escape_kdl_string, split_nodes, tokenize

LOG_PATH = "logs/events.kdl"

# UI KDL element roles (desktop.ROLE_MAP values) and the AX roles they
# came from. Pressable roles are tried via tree-search AXPress before
# any mouse route: on the virtual display Chromium/Electron mouse
# events never reach the page (stamped/HID/hit-test all 0/5) while
# direct AXPress on the tree element lands 5/5
# (experiments/chromium-click, CI run 51057362984). No Chromium
# detection: the rule is purely "pressable element at the point".
_ELEMENT_AX_ROLE = {
    "btn": "AXButton", "chk": "AXCheckBox", "link": "AXLink",
    "tab": "AXTab", "input": "AXTextField", "select": "AXPopUpButton",
    "menu": "AXMenuItem",
}
_PRESSABLE_ROLES = frozenset({"btn", "chk", "link", "tab"})
# UI KDL carries element centres, not bounds, so "at the point" means
# the nearest centre within this radius. Model clicks normally use
# the exact centre from the KDL; the radius only absorbs rounding.
_ELEMENT_MATCH_RADIUS = 24

def log_kdl(line: str):
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")

def _esc(text: str) -> str:
    return escape_kdl_string(text)

class Actions:
    """LLMが参照するアクション定義兼エグゼキューター"""

    def __init__(self, display_bounds: Tuple[int, int, int, int], overlay=None, agent_id="agent-1", agent_name="Ember-1", rgb=(0.1, 0.6, 1.0)):
        self.vx, self.vy, self.vw, self.vh = display_bounds
        self.overlay = overlay
        self.agent_id = agent_id
        self.agent_name = agent_name
        self.rgb = rgb
        self.window_rects = []  # [(pid, rx, ry, rw, rh, wid|None), ...]
        # [{pid, wid, role, label, x, y}, ...] from UI KDL element
        # lines; x/y are element centres in display-local coords.
        self.element_map = []
        self.last_pid: Optional[int] = None
        self.last_click_route: Optional[str] = None
        self.expect_substring: Optional[str] = None

    def update_window_map(self, ui_kdl: str):
        self.window_rects.clear()
        self.element_map.clear()
        current = None  # (pid, wid|None) of the enclosing win block
        for line in ui_kdl.splitlines():
            stripped = line.strip()
            if stripped == "}":
                current = None
                continue
            role = stripped.split(" ", 1)[0] if stripped else ""
            if current is not None and role in _ELEMENT_AX_ROLE:
                # Element line: `btn "label" id=1 x=100 y=200 [val=..]`.
                # tokenize unescapes the quoted label, so labels with
                # spaces/quotes survive; a label containing "x=999"
                # stays inside its token and cannot pollute geometry.
                try:
                    tokens = tokenize(stripped)
                except ValueError:
                    continue
                label = ""
                props = {}
                for text, eq in tokens[1:]:
                    if eq is not None:
                        props[text[:eq]] = text[eq + 1:]
                    elif not label:
                        label = text
                try:
                    cx, cy = int(props["x"]), int(props["y"])
                except (KeyError, ValueError):
                    continue
                self.element_map.append({
                    "pid": current[0], "wid": current[1], "role": role,
                    "label": label, "x": cx, "y": cy,
                })
                continue
            if line.startswith("win "):
                # Parse properties only after the quoted title, so a title
                # containing e.g. "x=123" cannot pollute the geometry.
                tokens = tokenize(line)
                props = {}
                for text, eq in tokens[1:]:
                    if eq is not None:
                        props[text[:eq]] = text[eq + 1:]
                try:
                    geometry = tuple(
                        int(props[k]) for k in ("pid", "x", "y", "w", "h"))
                except (KeyError, ValueError):
                    current = None
                    continue
                # wid (kCGWindowNumber) is present in current UI KDL;
                # older KDL without it parses as None, which simply
                # disables the stamped click route for that window.
                try:
                    wid = int(props["wid"]) if "wid" in props else None
                except ValueError:
                    wid = None
                self.window_rects.append((*geometry, wid))
                current = (geometry[0], wid)

    def _window_at(self, lx: int, ly: int):
        """Window-map entry containing the point, normalised to
        (pid, rx, ry, rw, rh, wid|None); 5-tuples set by older callers
        are tolerated with wid=None. None if no mapped window contains
        the point -- stamping some other window would be wrong."""
        for entry in self.window_rects:
            pid, rx, ry, rw, rh = entry[:5]
            if rx <= lx <= rx + rw and ry <= ly <= ry + rh:
                wid = entry[5] if len(entry) > 5 else None
                return (pid, rx, ry, rw, rh, wid)
        return None

    def _resolve_pid(self, lx: int, ly: int) -> Optional[int]:
        entry = self._window_at(lx, ly)
        if entry:
            return entry[0]
        return self.window_rects[0][0] if self.window_rects else self.last_pid

    # HID-tap clicks move the real cursor, so they must serialise
    # across every Actions instance in the process (U3: a second click
    # interleaved between down/up makes both miss). Class-level, not
    # per-instance, for exactly that multi-agent case.
    _hid_lock = asyncio.Lock()
    _ctypes_stamp_cache = {}

    def _ctypes_stamp_fn(self, name):
        """Load a CGEvent field setter via ctypes (SkyLight first, then
        CoreGraphics), for symbols pyobjc Quartz lacks -- notably
        CGEventSetWindowLocation -- or whose pyobjc wrapper rejects
        undocumented field ids. Cached per process."""
        cache = type(self)._ctypes_stamp_cache
        if name in cache:
            return cache[name]
        import ctypes

        class CGPoint(ctypes.Structure):
            _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

        fn = None
        for path in (
                "/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight",
                "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"):
            try:
                lib = ctypes.CDLL(path)
            except OSError:
                continue
            if hasattr(lib, name):
                fn = getattr(lib, name)
                break
        if fn is None:
            raise RuntimeError(f"symbol not found: {name}")
        if name == "CGEventSetWindowLocation":
            fn.argtypes = [ctypes.c_void_p, CGPoint]
        elif name == "CGEventSetDoubleValueField":
            fn.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_double]
        else:  # CGEventSetIntegerValueField
            fn.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int64]
        fn.restype = None
        cache[name] = (fn, CGPoint)
        return cache[name]

    def _stamp_via_ctypes(self, name, ev, *args):
        import objc
        fn, cgpoint = self._ctypes_stamp_fn(name)
        if name == "CGEventSetWindowLocation":
            fn(objc.pyobjc_id(ev), cgpoint(*args))
        else:
            fn(objc.pyobjc_id(ev), *args)

    def _set_int_field(self, ev, field, value):
        setter = getattr(Quartz, "CGEventSetIntegerValueField", None)
        if setter is not None:
            try:
                setter(ev, field, value)
                return
            except Exception:
                pass  # undocumented field rejected: use the C setter
        self._stamp_via_ctypes("CGEventSetIntegerValueField", ev, field, value)

    def _set_double_field(self, ev, field, value):
        setter = getattr(Quartz, "CGEventSetDoubleValueField", None)
        if setter is not None:
            try:
                setter(ev, field, value)
                return
            except Exception:
                pass
        self._stamp_via_ctypes("CGEventSetDoubleValueField", ev, field, value)

    def _set_window_location(self, ev, wx, wy):
        setter = getattr(Quartz, "CGEventSetWindowLocation", None)
        if setter is not None:
            try:
                setter(ev, Quartz.CGPointMake(wx, wy))
                return
            except Exception:
                pass
        self._stamp_via_ctypes("CGEventSetWindowLocation", ev, float(wx), float(wy))

    def _make_mouse_event(self, kind, gx, gy, stamp=None):
        """One mouse event, shaped exactly as the proven U2 sequence:
        clickState=1 on down/up, pressure 1.0 on down else 0.0, and --
        when stamp=(pid, wid, window_local_x, window_local_y) -- the
        window-addressing integer fields 40=pid, 51=wid, 58=1,
        91=wid, 92=wid plus CGEventSetWindowLocation(window-local)."""
        ev = Quartz.CGEventCreateMouseEvent(
            None, kind, Quartz.CGPointMake(gx, gy), Quartz.kCGMouseButtonLeft)
        if kind in (Quartz.kCGEventLeftMouseDown, Quartz.kCGEventLeftMouseUp):
            self._set_int_field(ev, 1, 1)  # kCGMouseEventClickState
        self._set_double_field(
            ev, 2, 1.0 if kind == Quartz.kCGEventLeftMouseDown else 0.0)
        if stamp is not None:
            pid, wid, wx, wy = stamp
            for field, value in ((40, pid), (51, wid), (58, 1),
                                 (91, wid), (92, wid)):
                self._set_int_field(ev, field, value)
            self._set_window_location(ev, wx, wy)
        return ev

    def _mouse_sequence(self, gx, gy, stamp=None):
        moved = getattr(Quartz, "kCGEventMouseMoved", 5)
        return [self._make_mouse_event(kind, gx, gy, stamp=stamp)
                for kind in (moved, Quartz.kCGEventLeftMouseDown,
                             Quartz.kCGEventLeftMouseUp)]

    def _try_ax_press(self, expected_pid, gx, gy) -> bool:
        """Tier 2: AXPress on the element at the global point.

        Hit-tests via AXUIElementCopyElementAtPosition on the
        system-wide element (no stored element refs needed), then
        walks up a few parents -- a hit on a label inside a button
        should press the button -- stopping at window/application.
        Returns True only if some element advertised AXPress, was not
        disabled, belonged to expected_pid (when known), and
        AXUIElementPerformAction returned 0. Any AX failure is a
        plain False so the caller falls through to the HID tap; note
        U1 proved AXPress lands for standard controls but did not
        prove background isolation, and segmented controls expose no
        pressable child at all."""
        try:
            import ApplicationServices as AS
        except ImportError:
            return False
        try:
            system = AS.AXUIElementCreateSystemWide()
            result = AS.AXUIElementCopyElementAtPosition(
                system, float(gx), float(gy), None)
            if isinstance(result, tuple):
                err, el = result[0], (result[1] if len(result) > 1 else None)
                if err != 0:
                    return False
            else:
                el = result
            press = getattr(AS, "kAXPressAction", "AXPress")
            for _ in range(5):
                if el is None:
                    return False
                if expected_pid is not None and hasattr(AS, "AXUIElementGetPid"):
                    got = AS.AXUIElementGetPid(el, None)
                    el_pid = got[1] if isinstance(got, tuple) and len(got) > 1 else got
                    if el_pid is not None and int(el_pid) != int(expected_pid):
                        return False
                err, names = AS.AXUIElementCopyActionNames(el, None)
                if err == 0 and names and press in [str(n) for n in names]:
                    _, enabled = AS.AXUIElementCopyAttributeValue(
                        el, getattr(AS, "kAXEnabledAttribute", "AXEnabled"), None)
                    if enabled is False:
                        return False
                    return int(AS.AXUIElementPerformAction(el, press)) == 0
                _, role = AS.AXUIElementCopyAttributeValue(
                    el, getattr(AS, "kAXRoleAttribute", "AXRole"), None)
                if str(role) in ("AXWindow", "AXApplication"):
                    return False
                err, el = AS.AXUIElementCopyAttributeValue(
                    el, getattr(AS, "kAXParentAttribute", "AXParent"), None)
                if err != 0:
                    return False
            return False
        except Exception:
            return False

    def _element_near(self, x: int, y: int):
        """Nearest element-map entry whose centre is within
        _ELEMENT_MATCH_RADIUS of the point, or None. Nearest wins
        regardless of role, so a pressable element behind/near an
        input is not pressed when the click targeted the input."""
        best, best_d2 = None, _ELEMENT_MATCH_RADIUS ** 2
        for el in self.element_map:
            d2 = (el["x"] - x) ** 2 + (el["y"] - y) ** 2
            if d2 <= best_d2:
                best, best_d2 = el, d2
        return best

    @staticmethod
    def _ax_value(AS, el, attr):
        try:
            err, val = AS.AXUIElementCopyAttributeValue(el, attr, None)
        except Exception:
            return None
        return val if err == 0 else None

    @staticmethod
    def _ax_centre(AS, el):
        """Global centre of an AX element, or None. AXPosition/AXSize
        are AXValues on macOS; plain (x, y)/(w, h) tuples are accepted
        so unit-test fakes need no AXValue machinery."""
        pos = Actions._ax_value(AS, el, "AXPosition")
        size = Actions._ax_value(AS, el, "AXSize")
        if pos is None or size is None:
            return None
        def pair(v, type_name, attrs):
            if isinstance(v, (tuple, list)) and len(v) == 2:
                return float(v[0]), float(v[1])
            get = getattr(AS, "AXValueGetValue", None)
            if get is None:
                return None
            try:
                ok, out = get(v, getattr(AS, type_name), None)
            except Exception:
                return None
            if not ok:
                return None
            return float(getattr(out, attrs[0])), float(getattr(out, attrs[1]))
        p = pair(pos, "kAXValueCGPointType", ("x", "y"))
        s = pair(size, "kAXValueCGSizeType", ("width", "height"))
        if p is None or s is None:
            return None
        return p[0] + s[0] / 2.0, p[1] + s[1] / 2.0

    def _try_ax_press_tree(self, element, gx, gy) -> bool:
        """Tree-search AXPress: walk the element's pid AX tree for
        role+label matches and press the one nearest (gx, gy).

        The UI KDL label is title-or-description truncated to 35
        chars (desktop.extract_ui_kdl), so matching compares the
        same truncation. Ambiguity rule: with several matches the
        nearest centre wins only if it is clearly nearest (second
        match >4px farther, positions known); otherwise return
        False and let the mouse routes run rather than pressing a
        guess. Any AX failure is likewise a plain False."""
        try:
            import ApplicationServices as AS
        except ImportError:
            return False
        try:
            app = AS.AXUIElementCreateApplication(element["pid"])
            if app is None:
                return False
            want_role = _ELEMENT_AX_ROLE[element["role"]]
            want_label = element["label"]
            press = getattr(AS, "kAXPressAction", "AXPress")
            matches = []
            stack, seen = [app], 0
            while stack and seen < 2000:
                el = stack.pop()
                seen += 1
                if str(self._ax_value(AS, el, "AXRole")) == want_role:
                    labels = [self._ax_value(AS, el, a)
                              for a in ("AXTitle", "AXDescription")]
                    if any(isinstance(t, str) and t[:35] == want_label
                           for t in labels):
                        err, names = AS.AXUIElementCopyActionNames(el, None)
                        enabled = self._ax_value(AS, el, "AXEnabled")
                        if (err == 0 and names
                                and press in [str(n) for n in names]
                                and enabled is not False):
                            centre = self._ax_centre(AS, el)
                            dist = (None if centre is None else
                                    ((centre[0] - gx) ** 2
                                     + (centre[1] - gy) ** 2) ** 0.5)
                            matches.append((dist, el))
                children = self._ax_value(AS, el, "AXChildren")
                if children:
                    try:
                        stack.extend(list(children))
                    except TypeError:
                        pass
            if not matches:
                return False
            if len(matches) == 1:
                chosen = matches[0][1]
            else:
                if any(d is None for d, _ in matches):
                    return False  # cannot rank: ambiguous
                matches.sort(key=lambda m: m[0])
                if matches[1][0] - matches[0][0] <= 4:
                    return False  # still ambiguous
                chosen = matches[0][1]
            return int(AS.AXUIElementPerformAction(chosen, press)) == 0
        except Exception:
            return False

    async def click(self, x: int, y: int):
        """指定座標(1280x800内)をバックグラウンドクリック

        Route selection (Wave 1 + Chromium measurements, 2026-12-22,
        macos-15-intel; see REPORT.md and experiments/):

        Tier 0 -- tree-search AXPress, when the element map has a
        pressable element (btn/chk/link/tab) at the point. Mouse
        events do not reach Chromium/Electron pages on the virtual
        display at all, while AXPress on the tree element lands;
        for native controls AXPress also lands (U1). Input/select
        and unmatched points skip this tier.
        Tier 1 -- window-stamped CGEventPostToPid, when the window
        map knows the target window's wid. Plain post-to-pid mouse
        events do NOT land; stamping window addressing (fields
        40/51/58/91/92 + window-local location, U2) lands with the
        real cursor unmoved. This is the generic route.
        Tier 2 -- AXPress on the element at the point, when wid is
        unknown (old KDL, unmapped window) but a standard control
        there supports it (U1).
        Tier 3 -- HID tap with cursor warp+restore, serialised under
        a process-wide lock (U3). Always available, but moves the
        real cursor and contends with the user/other agents.

        No tier returns a delivery acknowledgement: posting success
        is not landing. Verification is the bridge's expect/retry
        loop against fresh UI KDL, not anything claimed here.
        self.last_click_route records which tier actually ran.
        """
        entry = self._window_at(x, y)
        pid = entry[0] if entry else self._resolve_pid(x, y)
        self.last_pid = pid
        self.last_click_route = None
        if self.overlay:
            self.overlay.update_cursor(self.agent_id, self.agent_name, x, y, rgb=self.rgb, clicking=True)
        try:
            gx, gy = self.vx + x, self.vy + y

            element = self._element_near(x, y)
            if (element is not None
                    and element["role"] in _PRESSABLE_ROLES
                    and self._try_ax_press_tree(element, gx, gy)):
                self.last_click_route = "axpress-tree"
                return

            if entry is not None and entry[5] is not None:
                # Build and stamp all three events before posting any,
                # so a stamping failure falls through cleanly instead
                # of half-delivering a click.
                try:
                    events = self._mouse_sequence(
                        gx, gy, stamp=(entry[0], entry[5],
                                       x - entry[1], y - entry[2]))
                except Exception:
                    events = None
                if events is not None:
                    for i, ev in enumerate(events):
                        Quartz.CGEventPostToPid(entry[0], ev)
                        if i < len(events) - 1:
                            await asyncio.sleep(0.05)
                    self.last_click_route = "stamped_post_to_pid"
                    return

            if self._try_ax_press(entry[0] if entry else None, gx, gy):
                self.last_click_route = "axpress"
                return

            async with type(self)._hid_lock:
                orig = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
                events = self._mouse_sequence(gx, gy)
                try:
                    Quartz.CGWarpMouseCursorPosition(Quartz.CGPointMake(gx, gy))
                    for i, ev in enumerate(events):
                        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
                        if i < len(events) - 1:
                            await asyncio.sleep(0.05)
                finally:
                    Quartz.CGWarpMouseCursorPosition(orig)
                self.last_click_route = "hid_tap"
        finally:
            if self.overlay:
                self.overlay.update_cursor(self.agent_id, self.agent_name, x, y, rgb=self.rgb, clicking=False)

    async def type(self, text: str, enter: bool = False):
        """フォーカス中のウィンドウへ文字列を直接入力"""
        ev = Quartz.CGEventCreateKeyboardEvent(None, 0, True)
        Quartz.CGEventKeyboardSetUnicodeString(ev, len(text), text)
        if self.last_pid:
            Quartz.CGEventPostToPid(self.last_pid, ev)
        else:
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)

        if enter:
            for pressed in (True, False):
                ret = Quartz.CGEventCreateKeyboardEvent(None, 36, pressed)
                Quartz.CGEventPostToPid(self.last_pid, ret) if self.last_pid else Quartz.CGEventPost(Quartz.kCGHIDEventTap, ret)
        await asyncio.sleep(0.05)

    async def wait(self, ms: int = 200):
        """指定ミリ秒待機"""
        await asyncio.sleep(ms / 1000.0)

    async def expect(self, substring: str):
        """アクション後のUI KDLに含まれるべき文字列を登録"""
        self.expect_substring = substring

    async def dispatch_kdl_line(self, line: str) -> bool:
        """KDLサブセットの1行をパースしてgetattrでメソッドへ自動ディスパッチ。

        Returns True if at least one node executed. Unknown commands and
        structural lines ({, }) return False so the caller can log them
        as not executed. Malformed nodes (unknown property, extra value,
        invalid boolean/number) raise ValueError.
        """
        executed = False
        for node in split_nodes(line):
            if node in ("{", "}"):
                continue
            if await self._dispatch_node(node):
                executed = True
        return executed

    async def _dispatch_node(self, node: str) -> bool:
        tokens = tokenize(node)
        if not tokens:
            return False
        cmd = tokens[0][0]
        if cmd.startswith("_"):
            return False
        fn = getattr(self, cmd, None)
        if not callable(fn) or cmd in ("dispatch_kdl_line", "update_window_map"):
            return False

        hints = get_type_hints(fn)
        param_names = list(inspect.signature(fn).parameters.keys())
        args, kwargs = [], {}

        for text, eq in tokens[1:]:
            if eq is not None:
                k, v = text[:eq], text[eq + 1:]
                if k not in param_names:
                    raise ValueError(f"{cmd}: unknown property {k!r}")
                if k in kwargs:
                    raise ValueError(f"{cmd}: duplicate property {k!r}")
                kwargs[k] = cast_value(v, hints.get(k, str))
            else:
                idx = len(args)
                if idx >= len(param_names):
                    raise ValueError(f"{cmd}: extra positional value {text!r}")
                args.append(cast_value(text, hints.get(param_names[idx], str)))

        await fn(*args, **kwargs)
        return True
