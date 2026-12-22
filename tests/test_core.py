"""Core tests that run anywhere (including moka's Linux VM).

The macOS-only surfaces -- Quartz event posting, CGVirtualDisplay,
AXUIElement, the AppKit overlay -- are stubbed at the module boundary,
so what is verified here is the logic: KDL dispatch and type casting,
window-map PID resolution, the voice-input event protocol, speculative
prefill, streamed execution, expect/retry, and barge-in interrupt logging.

What this cannot verify: that a real virtual display appears, that the
overlay renders, that AX extraction matches real apps, or that
CGEventPostToPid actually lands in a target app. Those need the M1 Mac.

Run:  uv run --no-project python -m unittest discover -s tests -v
"""

import asyncio
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# --- Stub Quartz before importing actions ---------------------------------
quartz = types.ModuleType("Quartz")
quartz.posts = []          # (pid, event) from CGEventPostToPid
quartz.hid_posts = []      # events from CGEventPost
quartz.unicode_strings = []
quartz.int_fields = []     # (event, field, value) stamping sets
quartz.double_fields = []
quartz.window_locations = []  # (event, window-local point)
quartz.warps = []
quartz.hid_log = []        # interleaved ("warp", pt) / ("post", ev)
quartz.cursor = (7, 9)
quartz.kCGEventLeftMouseDown = 1
quartz.kCGEventLeftMouseUp = 2
quartz.kCGEventMouseMoved = 5
quartz.kCGMouseButtonLeft = 0
quartz.kCGHIDEventTap = 0
quartz.kCGNullWindowID = 0
quartz.kCGWindowListOptionOnScreenOnly = 1
quartz.kCGWindowListOptionAll = 2
quartz.kCGWindowListExcludeDesktopElements = 16
quartz.CGPointMake = lambda x, y: (x, y)
quartz.CGSizeMake = lambda w, h: (w, h)
quartz.CGRectMake = lambda x, y, w, h: (x, y, w, h)
quartz.CGEventCreateMouseEvent = lambda src, kind, pt, btn: ("mouse", kind, pt)
quartz.CGEventCreateKeyboardEvent = lambda src, code, pressed: ("key", code, pressed)
quartz.CGEventKeyboardSetUnicodeString = (
    lambda ev, n, text: quartz.unicode_strings.append(text))
quartz.CGEventPostToPid = lambda pid, ev: quartz.posts.append((pid, ev))
quartz.CGEventSetIntegerValueField = (
    lambda ev, field, value: quartz.int_fields.append((ev, field, value)))
quartz.CGEventSetDoubleValueField = (
    lambda ev, field, value: quartz.double_fields.append((ev, field, value)))
quartz.CGEventSetWindowLocation = (
    lambda ev, pt: quartz.window_locations.append((ev, pt)))


def _hid_post(tap, ev):
    quartz.hid_posts.append(ev)
    quartz.hid_log.append(("post", ev))


def _warp(pt):
    quartz.warps.append(pt)
    quartz.hid_log.append(("warp", pt))


quartz.CGEventPost = _hid_post
quartz.CGEventCreate = lambda src: ("null",)
quartz.CGEventGetLocation = lambda ev: quartz.cursor
quartz.CGWarpMouseCursorPosition = _warp
sys.modules["Quartz"] = quartz


def make_ax_stub(element=None, actions=(), perform_err=0, element_pid=4242,
                 parents=None):
    """Fake ApplicationServices for Actions tier 2. Default: no
    element at the point, so clicks deterministically fall to HID
    even when the suite runs on a real Mac."""
    ax = types.ModuleType("ApplicationServices")
    ax.kAXPressAction = "AXPress"
    ax.kAXEnabledAttribute = "AXEnabled"
    ax.kAXRoleAttribute = "AXRole"
    ax.kAXParentAttribute = "AXParent"
    ax.performed = []
    ax.AXUIElementCreateSystemWide = lambda: "system"
    ax.AXUIElementCopyElementAtPosition = (
        lambda system, x, y, out: (0, element))
    ax.AXUIElementGetPid = lambda el, out: (0, element_pid)
    ax.AXUIElementCopyActionNames = lambda el, out: (0, list(actions))

    def copy_attr(el, attr, out):
        if attr == "AXEnabled":
            return 0, True
        if attr == "AXRole":
            return 0, "AXButton"
        if attr == "AXParent":
            parent = (parents or {}).get(el)
            return (0, parent) if parent else (-25204, None)
        return -25204, None

    ax.AXUIElementCopyAttributeValue = copy_attr

    def perform(el, action):
        ax.performed.append((el, action))
        return perform_err

    ax.AXUIElementPerformAction = perform
    return ax

def make_ax_tree_stub(tree, perform_err=0):
    """Fake ApplicationServices with an AX tree for tree-search
    AXPress. tree: {element_id: {role, title, desc, children,
    position, size, actions, enabled}}; "app" is the root returned
    by AXUIElementCreateApplication. Hit-test returns no element,
    so fallthrough routes stay deterministic."""
    ax = make_ax_stub()
    ax.kAXValueCGPointType = 1
    ax.kAXValueCGSizeType = 2
    ax.AXUIElementCreateApplication = lambda pid: "app"

    def copy_attr(el, attr, out):
        node = tree.get(el)
        if node is None:
            return -25204, None
        key = {"AXRole": "role", "AXTitle": "title",
               "AXDescription": "desc", "AXChildren": "children",
               "AXPosition": "position", "AXSize": "size",
               "AXEnabled": "enabled"}.get(attr)
        if key is None or key not in node:
            return -25204, None
        return 0, node[key]

    ax.AXUIElementCopyAttributeValue = copy_attr
    ax.AXUIElementCopyActionNames = (
        lambda el, out: (0, list(tree.get(el, {}).get("actions", ()))))
    ax.AXUIElementPerformAction = (
        lambda el, action: (ax.performed.append((el, action)),
                            perform_err)[1])
    return ax


# --- Stub openai and desktop before importing bridge ----------------------
openai_stub = types.ModuleType("openai")


class _FakeAsyncOpenAI:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


openai_stub.AsyncOpenAI = _FakeAsyncOpenAI
sys.modules["openai"] = openai_stub

UI_KDL = 'win "Safari" pid=4242 wid=777 x=0 y=0 w=1280 h=800 {\n  btn "OK" id=1 x=100 y=200\n}'
UI_KDL_NO_WID = 'win "Safari" pid=4242 x=0 y=0 w=1280 h=800 {\n  btn "OK" id=1 x=100 y=200\n}'
desktop_stub = types.ModuleType("desktop")
desktop_stub.VirtualDesktop = object
desktop_stub.MultiCursorOverlay = object
desktop_stub.extract_ui_kdl = lambda bounds: UI_KDL
sys.modules["desktop"] = desktop_stub

import bridge  # noqa: E402
# Capture construction kwargs now: TestBridge replaces bridge.client and
# never restores it, so this is the only point the real client is visible.
INITIAL_CLIENT_KWARGS = dict(bridge.client.kwargs)
from actions import Actions  # noqa: E402
from input_server import InputServer  # noqa: E402
from voice_client import VoiceInputClient  # noqa: E402


class FakeOverlay:
    def __init__(self):
        self.cursors = []

    def update_cursor(self, agent_id, name, x, y, rgb=None, clicking=False):
        self.cursors.append((agent_id, x, y, clicking))


class TestActions(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        quartz.posts.clear()
        quartz.hid_posts.clear()
        quartz.unicode_strings.clear()
        quartz.int_fields.clear()
        quartz.double_fields.clear()
        quartz.window_locations.clear()
        quartz.warps.clear()
        quartz.hid_log.clear()
        # Tier 2 must not touch a real AX tree in unit tests.
        sys.modules["ApplicationServices"] = make_ax_stub()
        self.overlay = FakeOverlay()
        self.actions = Actions((100, 50, 1280, 800), overlay=self.overlay)
        self.actions.update_window_map(UI_KDL)

    async def test_click_resolves_pid_and_offsets_by_display_origin(self):
        await self.actions.dispatch_kdl_line("click 100 200")
        # Tier 1 stamped route: moved/down/up to the window's pid.
        self.assertEqual(self.actions.last_click_route, "stamped_post_to_pid")
        self.assertEqual([pid for pid, _ in quartz.posts], [4242, 4242, 4242])
        self.assertEqual([ev[1] for _, ev in quartz.posts], [5, 1, 2])
        # local (100, 200) + display origin (100, 50)
        self.assertEqual(quartz.posts[0][1], ("mouse", 5, (200, 250)))
        self.assertEqual(quartz.hid_posts, [])
        self.assertEqual(self.overlay.cursors[0][1:], (100, 200, True))
        self.assertEqual(self.overlay.cursors[-1][1:], (100, 200, False))

    async def test_kwargs_and_type_casting(self):
        await self.actions.dispatch_kdl_line("click x=10 y=20")
        self.assertEqual(quartz.posts[0][1][2], (110, 70))

    async def test_type_with_enter(self):
        await self.actions.dispatch_kdl_line("click 100 200")
        quartz.posts.clear()
        await self.actions.dispatch_kdl_line('type "hello world" enter=true')
        self.assertEqual(quartz.unicode_strings, ["hello world"])
        self.assertIn((4242, ("key", 36, True)), quartz.posts)
        self.assertIn((4242, ("key", 36, False)), quartz.posts)

    async def test_expect_and_ignored_lines(self):
        await self.actions.dispatch_kdl_line('expect "完了"')
        self.assertEqual(self.actions.expect_substring, "完了")
        for line in ["", "// comment", "{", "}", "nosuchcmd 1 2", "_cast 1 int",
                     'btn "OK" id=1 x=100 y=200']:
            # Ignored lines report False so callers log them as not executed.
            self.assertFalse(await self.actions.dispatch_kdl_line(line), line)

    async def test_semicolon_nodes_and_trailing_comment(self):
        executed = await self.actions.dispatch_kdl_line(
            "click 100 200; wait ms=1 // done")
        self.assertTrue(executed)
        self.assertEqual([pid for pid, _ in quartz.posts], [4242, 4242, 4242])

    async def test_kdl_boolean_and_escapes(self):
        await self.actions.dispatch_kdl_line("click 100 200")
        quartz.posts.clear()
        await self.actions.dispatch_kdl_line(r'type "a\nb \"q\"" enter=#true')
        self.assertEqual(quartz.unicode_strings, ['a\nb "q"'])
        self.assertIn((4242, ("key", 36, True)), quartz.posts)

    async def test_malformed_lines_raise_not_reinterpret(self):
        for line in ['type "hi" enter=maybe', "click 100 200 300",
                     "click x=100 z=200", "click x=100 x=200",
                     'type "unterminated']:
            with self.assertRaises(ValueError, msg=line):
                await self.actions.dispatch_kdl_line(line)

    async def test_window_map_ignores_geometry_in_title(self):
        self.actions.update_window_map(
            'win "x=999 y=999 pid=1 wid=999" pid=4242 x=10 y=20 w=400 h=300 {')
        # No wid property (the one in the title must not count) -> None.
        self.assertEqual(self.actions.window_rects,
                         [(4242, 10, 20, 400, 300, None)])

    async def test_window_map_parses_wid_and_missing_wid(self):
        self.actions.update_window_map(UI_KDL)
        self.assertEqual(self.actions.window_rects,
                         [(4242, 0, 0, 1280, 800, 777)])
        self.actions.update_window_map(UI_KDL_NO_WID)
        self.assertEqual(self.actions.window_rects,
                         [(4242, 0, 0, 1280, 800, None)])

    async def test_stamped_route_exact_fields(self):
        self.actions.update_window_map(
            'win "T" pid=4242 wid=777 x=10 y=20 w=400 h=300 {')
        await self.actions.click(110, 220)
        self.assertEqual(self.actions.last_click_route, "stamped_post_to_pid")
        events = [ev for _, ev in quartz.posts]
        self.assertEqual([ev[1] for ev in events], [5, 1, 2])  # moved/down/up
        for ev in events:
            stamped = {f: v for e, f, v in quartz.int_fields
                       if e == ev and f in (40, 51, 58, 91, 92)}
            self.assertEqual(
                stamped, {40: 4242, 51: 777, 58: 1, 91: 777, 92: 777})
        # clickState=1 on down/up only; pressure 1.0 down, 0.0 else.
        click_states = [(ev[1], v) for ev, f, v in quartz.int_fields if f == 1]
        self.assertEqual(click_states, [(1, 1), (2, 1)])
        pressures = [(ev[1], v) for ev, f, v in quartz.double_fields if f == 2]
        self.assertEqual(pressures, [(5, 0.0), (1, 1.0), (2, 0.0)])
        # Window-local point: click (110, 220) - window origin (10, 20).
        self.assertEqual([pt for _, pt in quartz.window_locations],
                         [(100, 200)] * 3)
        self.assertEqual(quartz.warps, [])  # cursor never moved

    async def test_axpress_fallback_when_wid_unknown(self):
        self.actions.update_window_map(UI_KDL_NO_WID)
        ax = make_ax_stub(element="btn-el", actions=["AXPress"])
        sys.modules["ApplicationServices"] = ax
        await self.actions.click(100, 200)
        self.assertEqual(self.actions.last_click_route, "axpress")
        self.assertEqual(ax.performed, [("btn-el", "AXPress")])
        self.assertEqual(quartz.posts, [])
        self.assertEqual(quartz.hid_posts, [])
        self.assertEqual(quartz.warps, [])

    async def test_axpress_walks_to_parent_and_checks_pid(self):
        self.actions.update_window_map(UI_KDL_NO_WID)
        # Hit element is a label; its parent button supports AXPress.
        ax = make_ax_stub(element="label", actions=[],
                          parents={"label": "btn-el"})
        ax.AXUIElementCopyActionNames = (
            lambda el, out: (0, ["AXPress"] if el == "btn-el" else []))
        sys.modules["ApplicationServices"] = ax
        await self.actions.click(100, 200)
        self.assertEqual(ax.performed, [("btn-el", "AXPress")])

        # Element belonging to another pid must not be pressed.
        quartz.hid_posts.clear()
        ax2 = make_ax_stub(element="other", actions=["AXPress"],
                           element_pid=9999)
        sys.modules["ApplicationServices"] = ax2
        await self.actions.click(100, 200)
        self.assertEqual(ax2.performed, [])
        self.assertEqual(self.actions.last_click_route, "hid_tap")

    async def test_hid_fallback_warps_and_restores(self):
        self.actions.update_window_map(UI_KDL_NO_WID)
        # Default AX stub: no element at point -> tier 3.
        await self.actions.click(100, 200)
        self.assertEqual(self.actions.last_click_route, "hid_tap")
        self.assertEqual([ev[1] for ev in quartz.hid_posts], [5, 1, 2])
        # Warp to global target (100+100, 50+200), restore to cursor.
        self.assertEqual(quartz.warps, [(200, 250), quartz.cursor])
        self.assertEqual(quartz.posts, [])

    # --- element map + tree-search AXPress (Tier 0) -------------------

    def _tree(self, buttons, perform_err=0):
        """buttons: [(id, title, centre_global)] under one window."""
        tree = {"app": {"role": "AXApplication", "children": ["win"]},
                "win": {"role": "AXWindow",
                        "children": [b[0] for b in buttons]}}
        for bid, title, (cx, cy) in buttons:
            tree[bid] = {"role": "AXButton", "title": title,
                         "actions": ["AXPress"], "enabled": True,
                         "position": (cx - 50, cy - 20), "size": (100, 40)}
        ax = make_ax_tree_stub(tree, perform_err=perform_err)
        sys.modules["ApplicationServices"] = ax
        return ax

    def test_element_map_parsing(self):
        self.actions.update_window_map(
            'win "App x=999" pid=4242 wid=777 x=0 y=0 w=1280 h=800 {\n'
            '  btn "Save \\"now\\" please" id=1 x=100 y=200\n'
            '  input "Search x=1" id=2 x=300 y=200 val="hi there"\n'
            '  chk "" id=3 x=50 y=60\n'
            '}\n'
            'win "Other" pid=5555 x=0 y=0 w=400 h=300 {\n'
            '  link "Docs" id=4 x=10 y=20\n'
            '}')
        self.assertEqual(self.actions.element_map, [
            {"pid": 4242, "wid": 777, "role": "btn",
             "label": 'Save "now" please', "x": 100, "y": 200},
            {"pid": 4242, "wid": 777, "role": "input",
             "label": "Search x=1", "x": 300, "y": 200},
            {"pid": 4242, "wid": 777, "role": "chk",
             "label": "", "x": 50, "y": 60},
            {"pid": 5555, "wid": None, "role": "link",
             "label": "Docs", "x": 10, "y": 20},
        ])
        self.assertEqual(len(self.actions.window_rects), 2)

    async def test_pressable_match_tries_tree_press_first(self):
        # btn "OK" centre (100, 200) local = (200, 250) global.
        ax = self._tree([("b1", "OK", (200, 250))])
        await self.actions.click(100, 200)
        self.assertEqual(self.actions.last_click_route, "axpress-tree")
        self.assertEqual(ax.performed, [("b1", "AXPress")])
        self.assertEqual(quartz.posts, [])  # stamped route never ran

    async def test_non_pressable_falls_through_to_stamped(self):
        self.actions.update_window_map(
            'win "Safari" pid=4242 wid=777 x=0 y=0 w=1280 h=800 {\n'
            '  input "Search" id=1 x=100 y=200\n'
            '  select "Sort" id=2 x=300 y=200\n'
            '}')
        ax = self._tree([("b1", "Search", (200, 250))])
        await self.actions.click(100, 200)
        self.assertEqual(self.actions.last_click_route, "stamped_post_to_pid")
        await self.actions.click(300, 200)
        self.assertEqual(self.actions.last_click_route, "stamped_post_to_pid")
        self.assertEqual(ax.performed, [])

    async def test_tree_press_failure_falls_through(self):
        ax = self._tree([("b1", "OK", (200, 250))], perform_err=-25206)
        await self.actions.click(100, 200)
        self.assertEqual(ax.performed, [("b1", "AXPress")])  # attempted
        self.assertEqual(self.actions.last_click_route, "stamped_post_to_pid")

    async def test_tree_no_match_falls_through(self):
        ax = self._tree([("b1", "Cancel", (200, 250))])
        await self.actions.click(100, 200)
        self.assertEqual(ax.performed, [])
        self.assertEqual(self.actions.last_click_route, "stamped_post_to_pid")

    async def test_ambiguous_same_label_falls_through(self):
        # Two "OK" buttons equidistant from the click: press neither.
        ax = self._tree([("b1", "OK", (200, 230)), ("b2", "OK", (200, 270))])
        await self.actions.click(100, 200)
        self.assertEqual(ax.performed, [])
        self.assertEqual(self.actions.last_click_route, "stamped_post_to_pid")

    async def test_same_label_nearest_wins(self):
        ax = self._tree([("b1", "OK", (200, 250)), ("b2", "OK", (600, 250))])
        await self.actions.click(100, 200)
        self.assertEqual(self.actions.last_click_route, "axpress-tree")
        self.assertEqual(ax.performed, [("b1", "AXPress")])

    async def test_click_far_from_element_skips_tree_press(self):
        ax = self._tree([("b1", "OK", (200, 250))])
        await self.actions.click(500, 500)
        self.assertEqual(ax.performed, [])
        self.assertEqual(self.actions.last_click_route, "stamped_post_to_pid")

    async def test_hid_clicks_serialise_across_instances(self):
        self.actions.update_window_map(UI_KDL_NO_WID)
        other = Actions((100, 50, 1280, 800))
        other.update_window_map(UI_KDL_NO_WID)
        await asyncio.gather(self.actions.click(100, 200),
                             other.click(300, 400))
        # Each click's warp/posts/restore form one contiguous block:
        # no interleaving between the two agents' HID sequences.
        kinds = [kind for kind, _ in quartz.hid_log]
        self.assertEqual(kinds, ["warp", "post", "post", "post", "warp"] * 2)
        targets = [pt for kind, pt in quartz.hid_log if kind == "warp"]
        self.assertEqual(targets[0], (200, 250))
        self.assertEqual(targets[2], (400, 450))


class TestDesktopHelpers(unittest.TestCase):
    """Real desktop.py loaded with stubbed macOS modules: wid matching
    in extract_ui_kdl and move_window_to_display logic."""

    def load_desktop(self, ax_windows_by_pid, cg_windows, running_apps=(),
                     multi_mode="ok"):
        import importlib.util

        ax = types.ModuleType("ApplicationServices")
        for name, value in [
                ("kAXValueCGPointType", 1), ("kAXValueCGSizeType", 2),
                ("kAXWindowsAttribute", "AXWindows"),
                ("kAXRoleAttribute", "AXRole"),
                ("kAXTitleAttribute", "AXTitle"),
                ("kAXDescriptionAttribute", "AXDescription"),
                ("kAXValueAttribute", "AXValue"),
                ("kAXPositionAttribute", "AXPosition"),
                ("kAXSizeAttribute", "AXSize"),
                ("kAXChildrenAttribute", "AXChildren"),
                ("kAXEnabledAttribute", "AXEnabled")]:
            setattr(ax, name, value)
        ax.sets = []
        ax.AXUIElementCreateApplication = (
            lambda pid: {"AXWindows": ax_windows_by_pid.get(pid, [])})
        ax.AXUIElementCopyAttributeValue = (
            lambda el, attr, out: (0, el.get(attr)) if attr in el
            else (-25204, None))
        ax.multi_calls = []

        class NSNull:  # placeholder for missing attributes
            pass

        def ax_multi(el, attrs, options, out):
            ax.multi_calls.append((el, list(attrs)))
            if multi_mode == "fail":
                return -25204, None
            return 0, [el.get(a, NSNull()) for a in attrs]

        if multi_mode != "absent":
            ax.AXUIElementCopyMultipleAttributeValues = ax_multi

        def ax_value_get(val, vtype, out):
            if val[0] == "point":
                return True, types.SimpleNamespace(x=val[1], y=val[2])
            return True, types.SimpleNamespace(width=val[1], height=val[2])

        ax.AXValueGetValue = ax_value_get
        ax.AXValueCreate = lambda vtype, arg: types.SimpleNamespace(
            axvalue=(vtype, arg))

        def ax_set(el, attr, value):
            ax.sets.append((el, attr, value))
            return 0

        ax.AXUIElementSetAttributeValue = ax_set

        cocoa = types.ModuleType("Cocoa")
        cocoa.NSView = type("NSView", (), {})
        for name in ("NSWindow", "NSColor", "NSScreen"):
            setattr(cocoa, name, object)
        for name in ("NSBorderlessWindowMask", "NSBackingStoreBuffered",
                     "NSScreenSaverWindowLevel",
                     "NSWindowCollectionBehaviorCanJoinAllSpaces",
                     "NSWindowCollectionBehaviorStationary"):
            setattr(cocoa, name, 0)
        workspace = types.SimpleNamespace(
            runningApplications=lambda: list(running_apps))
        cocoa.NSWorkspace = types.SimpleNamespace(
            sharedWorkspace=lambda: workspace)

        objc_stub = types.ModuleType("objc")
        objc_stub.lookUpClass = lambda name: type(name, (), {})
        dispatch = types.ModuleType("dispatch")
        dispatch.DISPATCH_QUEUE_PRIORITY_HIGH = 2
        dispatch.dispatch_get_global_queue = lambda prio, flags: None
        quartz.CGWindowListCopyWindowInfo = lambda opts, wid: cg_windows

        saved = {name: sys.modules.get(name) for name in
                 ("objc", "dispatch", "Cocoa", "ApplicationServices")}
        sys.modules.update({"objc": objc_stub, "dispatch": dispatch,
                            "Cocoa": cocoa, "ApplicationServices": ax})
        try:
            spec = importlib.util.spec_from_file_location(
                "desktop_real_under_test",
                Path(__file__).resolve().parent.parent / "desktop.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        finally:
            for name, prev in saved.items():
                if prev is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = prev
        return module, ax

    @staticmethod
    def ax_window(title, x, y, w, h):
        return {"AXTitle": title, "AXRole": "AXWindow",
                "AXPosition": ("point", x, y), "AXSize": ("size", w, h),
                "AXChildren": [], "AXEnabled": True}

    def test_extract_includes_matched_wid(self):
        win = self.ax_window("Target", 2020, 100, 400, 328)
        module, _ = self.load_desktop(
            {4242: [win]},
            [{"kCGWindowOwnerPID": 4242, "kCGWindowNumber": 555,
              "kCGWindowOwnerName": "TargetApp",
              "kCGWindowBounds": {"X": 2020, "Y": 100,
                                  "Width": 400, "Height": 328}}])
        kdl = module.extract_ui_kdl((1920, 0, 1280, 800))
        self.assertIn('win "Target" pid=4242 wid=555 x=100 y=100 w=400 h=328 {',
                      kdl)

    def test_extract_omits_wid_without_close_match(self):
        win = self.ax_window("Target", 2020, 100, 400, 328)
        module, _ = self.load_desktop(
            {4242: [win]},
            [{"kCGWindowOwnerPID": 4242, "kCGWindowNumber": 555,
              "kCGWindowOwnerName": "TargetApp",
              "kCGWindowBounds": {"X": 2100, "Y": 100,
                                  "Width": 400, "Height": 328}}])
        kdl = module.extract_ui_kdl((1920, 0, 1280, 800))
        self.assertIn('win "Target" pid=4242 x=100', kdl)
        self.assertNotIn("wid=", kdl)

    def test_extract_batched_placeholders_and_fallback(self):
        btn = {"AXRole": "AXButton", "AXTitle": "PressMe",
               "AXPosition": ("point", 2320, 300),
               "AXSize": ("size", 80, 24), "AXChildren": []}
        # No AXEnabled/AXDescription/AXValue: batched placeholders
        # must not break emission or leak into the label.
        win = self.ax_window("Target", 2020, 100, 400, 328)
        win["AXChildren"] = [btn]
        cg = [{"kCGWindowOwnerPID": 4242, "kCGWindowNumber": 555,
               "kCGWindowOwnerName": "TargetApp",
               "kCGWindowBounds": {"X": 2020, "Y": 100,
                                   "Width": 400, "Height": 328}}]
        module, ax = self.load_desktop({4242: [win]}, cg)
        kdl = module.extract_ui_kdl((1920, 0, 1280, 800))
        self.assertIn('btn "PressMe" id=1 x=440 y=312', kdl)
        self.assertTrue(ax.multi_calls)  # batched path actually used
        # Batched call failing (or absent) falls back to singles with
        # identical output.
        for mode in ("fail", "absent"):
            module2, _ = self.load_desktop({4242: [win]}, cg,
                                           multi_mode=mode)
            self.assertEqual(
                module2.extract_ui_kdl((1920, 0, 1280, 800)), kdl)

    def test_move_window_by_name_and_pid(self):
        win = self.ax_window("doc.txt", 213, 75, 661, 433)
        running = types.SimpleNamespace(
            localizedName=lambda: "TextEdit",
            bundleIdentifier=lambda: "com.apple.TextEdit",
            processIdentifier=lambda: 4242)
        module, ax = self.load_desktop({4242: [win]}, [], [running])
        pid, global_pos = module.move_window_to_display(
            "TextEdit", 100, 100, display_bounds=(1920, 0, 1280, 800))
        self.assertEqual((pid, global_pos), (4242, (2020, 100)))
        self.assertEqual(len(ax.sets), 1)
        self.assertEqual(ax.sets[0][:2], (win, "AXPosition"))
        self.assertEqual(ax.sets[0][2].axvalue, (1, (2020, 100)))
        # pid form, and bundle-id suffix form
        self.assertEqual(
            module.move_window_to_display(
                4242, 0, 0, display_bounds=(1920, 0, 1280, 800))[0], 4242)
        self.assertEqual(module._resolve_app_pid("textedit"), 4242)

    def test_move_window_errors_are_clear(self):
        module, _ = self.load_desktop({}, [], [])
        with self.assertRaises(ValueError):
            module.move_window_to_display(
                "NoSuchApp", 0, 0, display_bounds=(1920, 0, 1280, 800))
        with self.assertRaises(RuntimeError):  # no AX windows for pid
            module.move_window_to_display(
                4242, 0, 0, display_bounds=(1920, 0, 1280, 800))
        with self.assertRaises(RuntimeError):  # no display known
            module.move_window_to_display(4242, 0, 0)

class TestRingBuffer(unittest.TestCase):
    """Ring logic via the real desktop.py under stubbed macOS
    modules, with injected capture/extract/clock."""

    def make_ring(self, **kw):
        module, _ = TestDesktopHelpers().load_desktop({}, [])
        self.now = [1000.0]
        kw.setdefault("clock", lambda: self.now[0])
        kw.setdefault("observer_runner",
                      lambda stop, notify, pids, set_active: stop.wait(5) or False)
        ring = module.RingBuffer(
            capture_fn=lambda: b"\xff\xd8frame",
            extract_fn=lambda: UI_KDL, **kw)
        return ring

    def test_eviction_and_slice_age(self):
        ring = self.make_ring(seconds=5.0)
        ring.push_frame(b"old", t=994.0)
        ring.push_frame(b"new", t=999.5)
        ring.push_ax("kdl-old", t=994.0)
        ring.push_ax(UI_KDL, t=999.8)
        data, ts, age_ms = ring.latest_frame()
        self.assertEqual((data, ts), (b"new", 999.5))
        self.assertAlmostEqual(age_ms, 500.0)
        data, ts, age_ms = ring.latest_ax_kdl()
        self.assertEqual(data, UI_KDL)
        self.assertAlmostEqual(age_ms, 200.0)
        # Pushing at t=1000 evicts everything older than 995.
        ring.push_frame(b"newest", t=1000.0)
        self.assertEqual(ring.stats()["frames"], 2)
        self.assertEqual(ring._pids_on_display(), [4242])

    def test_stable_frame_selection(self):
        ring = self.make_ring()
        self.assertIsNone(ring.latest_stable_frame())
        ring.push_frame(b"A", t=999.0)
        self.assertEqual(ring.latest_stable_frame()[0], b"A")  # fallback
        ring.push_frame(b"B", t=999.2)
        ring.push_frame(b"B", t=999.4)  # settled pair
        ring.push_frame(b"C", t=999.6)  # change in flight
        self.assertEqual(ring.latest_frame()[0], b"C")
        self.assertEqual(ring.latest_stable_frame()[0], b"B")

    def test_start_stop_no_leaked_threads(self):
        import threading
        ring = self.make_ring(fps=50.0, ax_interval=0.02)
        ring.start()
        try:
            deadline = __import__("time").monotonic() + 2.0
            while ring.latest_frame() is None or ring.latest_ax_kdl() is None:
                self.assertLess(__import__("time").monotonic(), deadline)
                __import__("time").sleep(0.01)
            self.assertTrue(ring.running)
        finally:
            ring.stop()
        self.assertFalse(ring.running)
        leaked = [t.name for t in threading.enumerate()
                  if t.name.startswith("ring-") and t.is_alive()]
        self.assertEqual(leaked, [])

    def test_observer_failure_degrades_to_polling(self):
        def boom(stop, notify, pids, set_active):
            raise RuntimeError("no AXObserver here")
        ring = self.make_ring(fps=50.0, ax_interval=0.02,
                              observer_runner=boom)
        ring.start()
        try:
            import time
            deadline = time.monotonic() + 2.0
            while ring.latest_ax_kdl() is None:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.01)
            self.assertFalse(ring.observer_active)
            self.assertIn("no AXObserver here", ring.observer_error)
        finally:
            ring.stop()

    def test_observer_notification_wakes_ax_refresh(self):
        # Long poll interval: only the observer notify can produce a
        # second snapshot quickly.
        snapshots = []

        def extract():
            snapshots.append(1)
            return UI_KDL

        def runner(stop, notify, pids, set_active):
            set_active(True)
            stop.wait(0.3)
            notify()
            stop.wait(5)
            return True

        module, _ = TestDesktopHelpers().load_desktop({}, [])
        ring = module.RingBuffer(
            capture_fn=lambda: b"\xff\xd8f", extract_fn=extract,
            fps=5.0, ax_interval=60.0, observer_runner=runner)
        ring.start()
        try:
            import time
            deadline = time.monotonic() + 2.0
            while len(snapshots) < 2:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.01)
            self.assertTrue(ring.observer_active)
        finally:
            ring.stop()


class TestInputServer(unittest.IsolatedAsyncioTestCase):
    async def test_events_and_barge_in_not_queued(self):
        events = []

        class Runner:
            async def on_voice_start(self):
                events.append("start")

            async def on_voice_end(self, text):
                events.append(f"end:{text}")
                await asyncio.sleep(0.5)
                events.append("exec-done")

        server = InputServer(Runner(), port=18766)
        await server.start()
        client = VoiceInputClient(port=18766)
        self.assertEqual(await client.voice_start(), {"ok": True})
        self.assertEqual(await client.voice_end("開いて"), {"ok": True})
        await asyncio.sleep(0.05)
        self.assertEqual(await client.voice_start(), {"ok": True})
        await asyncio.sleep(0.05)
        # barge-in start processed while the voice_end execution still runs
        self.assertEqual(events, ["start", "end:開いて", "start"])
        await client.close()


class FakeDesktop:
    bounds = (100, 50, 1280, 800)
    ring = None

    def __init__(self):
        self.captures = 0

    def capture_jpeg_b64(self, quality=0.65):
        self.captures += 1
        return "Zm9v"


class _Chunk:
    def __init__(self, content):
        self.choices = [types.SimpleNamespace(
            delta=types.SimpleNamespace(content=content))]


class FakeStream:
    def __init__(self, lines, hang=False):
        self.lines = lines
        self.hang = hang

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for line in self.lines:
            yield _Chunk(line + "\n")
        if self.hang:
            await asyncio.sleep(3600)


class FakeClient:
    """Scripted stand-in for AsyncOpenAI: prefill replies 'ok', streams
    are taken from a queue, one per execution turn."""

    def __init__(self, streams):
        self.streams = list(streams)
        self.calls = []
        outer = self

        class Completions:
            async def create(self, model, messages, stream=False, **kw):
                outer.calls.append({"model": model, "stream": stream,
                                    "messages": list(messages),
                                    "kwargs": dict(kw)})
                if stream:
                    return outer.streams.pop(0)
                msg = types.SimpleNamespace(content="ok")
                return types.SimpleNamespace(
                    choices=[types.SimpleNamespace(message=msg)])

        self.chat = types.SimpleNamespace(completions=Completions())


class TestBridge(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        quartz.posts.clear()
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "logs").mkdir()
        (root / "AGENTS.md").write_text("# guide\n", encoding="utf-8")
        (root / "actions.py").write_text(
            "class Actions:\n    def update_window_map(self): ...\n",
            encoding="utf-8")
        (root / "memory.kdl").write_text("", encoding="utf-8")
        (root / "logs" / "events.kdl").write_text("", encoding="utf-8")
        self.prev_cwd = os.getcwd()
        os.chdir(root)
        self.runner = bridge.AgentRunner(FakeDesktop(), FakeOverlay())

    def tearDown(self):
        os.chdir(self.prev_cwd)
        self.tmp.cleanup()

    def events_log(self):
        return Path("logs/events.kdl").read_text(encoding="utf-8")

    async def test_prefill_then_streamed_execution(self):
        bridge.client = FakeClient([FakeStream(
            ["click 100 200", 'type "hi" enter=true'])])
        await self.runner.on_voice_start()
        await self.runner.prefill_task
        # system + screenshot/UI turn + assistant 'ok'
        self.assertEqual([m["role"] for m in self.runner.messages],
                         ["system", "user", "assistant"])
        self.assertEqual(self.runner.messages[-1]["content"], "ok")
        self.assertIn("btn \"OK\"", self.runner.messages[1]["content"][1]["text"])

        await self.runner.on_voice_end("OKを押して")
        self.assertEqual([pid for pid, _ in quartz.posts][:2], [4242, 4242])
        log = self.events_log()
        self.assertIn('user ts=', log)
        self.assertIn('"OKを押して"', log)
        self.assertIn('exec ts=', log)
        self.assertIn('status="done"', log)

    async def test_malformed_line_logged_error_stream_continues(self):
        bridge.client = FakeClient([FakeStream(
            ['type "hi" enter=maybe', "nosuchcmd 1", "click 100 200"])])
        await self.runner.on_voice_start()
        await self.runner.on_voice_end("テスト")
        log = self.events_log()
        self.assertIn('status="error:', log)
        self.assertIn('status="ignored"', log)
        self.assertIn('status="done"', log)

    async def test_expect_failure_retries_once_with_fresh_screen(self):
        bridge.client = FakeClient([
            FakeStream(['expect "完了"', "click 100 200"]),
            FakeStream(["click 100 200"]),
        ])
        await self.runner.on_voice_start()
        await self.runner.on_voice_end("完了まで進めて")
        stream_calls = [c for c in bridge.client.calls if c["stream"]]
        self.assertEqual(len(stream_calls), 2)
        for call in stream_calls:  # retry carries the same session header
            self.assertEqual(call["kwargs"]["extra_headers"],
                             {"x-opencode-session": self.runner.session_id})

    def test_client_constructed_with_documented_base_url(self):
        self.assertEqual(INITIAL_CLIENT_KWARGS["base_url"],
                         "https://opencode.ai/inference/openai/v1")
        self.assertIn("api_key", INITIAL_CLIENT_KWARGS)
        self.assertNotIn("default_headers", INITIAL_CLIENT_KWARGS)

    async def test_prefill_max_tokens_and_session_header(self):
        session_ids = []
        for runner in (self.runner,
                       bridge.AgentRunner(FakeDesktop(), FakeOverlay())):
            bridge.client = FakeClient([FakeStream([])])
            await runner.on_voice_start()
            await runner.on_voice_end("テスト")
            prefill = [c for c in bridge.client.calls if not c["stream"]]
            exec_calls = [c for c in bridge.client.calls if c["stream"]]
            self.assertEqual(len(prefill), 1)
            self.assertEqual(len(exec_calls), 1)
            self.assertEqual(prefill[0]["kwargs"]["max_tokens"], 64)
            prefill_headers = prefill[0]["kwargs"]["extra_headers"]
            self.assertEqual(set(prefill_headers), {"x-opencode-session"})
            self.assertEqual(prefill_headers,
                             exec_calls[0]["kwargs"]["extra_headers"])
            self.assertEqual(prefill_headers["x-opencode-session"],
                             runner.session_id)
            self.assertRegex(runner.session_id, r"^ses_[0-9a-f]{32}$")
            session_ids.append(runner.session_id)
        self.assertNotEqual(session_ids[0], session_ids[1])

    async def test_prefill_slices_ring_when_running(self):
        import base64 as b64mod
        desktop = FakeDesktop()
        desktop.ring = types.SimpleNamespace(
            running=True,
            latest_stable_frame=lambda: (b"\xff\xd8ringframe", 1.0, 12.0),
            latest_ax_kdl=lambda: (UI_KDL, 1.0, 30.0))
        runner = bridge.AgentRunner(desktop, FakeOverlay())
        bridge.client = FakeClient([FakeStream([])])
        await runner.on_voice_start()
        await runner.prefill_task
        # No on-demand capture; image is the ring frame, KDL the ring AX.
        self.assertEqual(desktop.captures, 0)
        content = runner.messages[1]["content"]
        self.assertEqual(
            content[0]["image_url"]["url"],
            "data:image/jpeg;base64,"
            + b64mod.b64encode(b"\xff\xd8ringframe").decode())
        self.assertIn('btn "OK"', content[1]["text"])

    async def test_prefill_falls_back_when_ring_empty_or_stopped(self):
        for ring in (None,
                     types.SimpleNamespace(
                         running=False,
                         latest_stable_frame=lambda: (b"x", 1.0, 1.0),
                         latest_ax_kdl=lambda: (UI_KDL, 1.0, 1.0)),
                     types.SimpleNamespace(
                         running=True,
                         latest_stable_frame=lambda: None,
                         latest_ax_kdl=lambda: None)):
            desktop = FakeDesktop()
            desktop.ring = ring
            runner = bridge.AgentRunner(desktop, FakeOverlay())
            bridge.client = FakeClient([FakeStream([])])
            await runner.on_voice_start()
            await runner.prefill_task
            self.assertEqual(desktop.captures, 1)
            self.assertIn("Zm9v", runner.messages[1]["content"][0]
                          ["image_url"]["url"])

    async def test_barge_in_cancels_and_logs_interrupt(self):
        bridge.client = FakeClient([FakeStream(["click 100 200"], hang=True),
                                    FakeStream([])])
        await self.runner.on_voice_start()
        exec_task = asyncio.create_task(self.runner.on_voice_end("長い作業"))
        await asyncio.sleep(0.1)
        await self.runner.on_voice_start()  # barge-in
        with self.assertRaises(asyncio.CancelledError):
            await exec_task
        self.assertIn('interrupt ts=', self.events_log())
        self.assertIn('reason="barge_in"', self.events_log())


if __name__ == "__main__":
    unittest.main()
