"""U1 experiment: does AXPress land in the background, per control role?

Question (TASKS.md U1): does AXUIElementPerformAction(kAXPressAction) on
an AX-found element land without moving the real cursor, and which roles
support it (button, link, checkbox, menu, tab)? This is the candidate
primary click route for Actions.click, after CGEventPostToPid mouse
events were verified NOT to land and HID-tap posting was verified to
land at the cost of moving the real cursor (REPORT.md).

Method: spawn a target AppKit app on the 1280x800 virtual display with
several controls (push button, switch-style checkbox, link-style button,
NSTextView link, segmented control, tab view, popup button). The target
appends every activation/state change as a JSON line to a state file.
The parent finds elements by AX tree traversal (role/title), lists each
found element's AX action names (AXUIElementCopyActionNames), performs
kAXPressAction (kAXShowMenuAction for opening the popup), and verifies
landing via new lines in the state file. The real cursor location is
recorded before/after every action and overall; nothing here warps or
posts mouse events.

Background discrimination: the push button is pressed while the target
is frontmost (as launched, same pattern as scripts/native_smoke.py).
The parent then activates itself so the target is no longer frontmost,
and every remaining control is pressed in that state; each check detail
records the frontmost pid at press time, so a landing can be attributed
to frontmost vs background conditions. If parent activation fails to
take frontmost away from the target, that check FAILs and the remaining
presses still run (weaker evidence, recorded as such).

Each check prints PASS/FAIL with detail and the script continues past
failures -- a negative result per role is a valid outcome. Exit code is
non-zero only on setup failure (virtual display or target creation).

Usage (macOS CI runner): uv run python experiments/click-axpress/axpress_click.py
"""

import json
import os
import platform
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

RESULTS = []


def check(name, fn):
    try:
        detail = fn()
        RESULTS.append((name, True, detail))
        print(f"PASS {name}: {detail}", flush=True)
        return detail
    except Exception as e:  # noqa: BLE001 - report, don't abort the survey
        RESULTS.append((name, False, f"{type(e).__name__}: {e}"))
        print(f"FAIL {name}: {type(e).__name__}: {e}", flush=True)
        traceback.print_exc(limit=3)
        return None


# ---------------------------------------------------------------- target app

def target_app_main(workdir: str, cocoa_x: float, cocoa_y: float) -> None:
    """Child process: window with several controls on the virtual display.

    Every activation/state change is appended as one JSON line to
    state.jsonl in workdir; ready (pid, window/screen frames, initial
    control state) is written once the window is up.
    """
    import Cocoa
    from Cocoa import (
        NSApplication, NSApplicationActivationPolicyAccessory,
        NSAttributedString, NSBackingStoreBuffered, NSButton, NSColor,
        NSFont, NSFontAttributeName, NSForegroundColorAttributeName,
        NSLinkAttributeName, NSObject, NSPopUpButton, NSSegmentedControl,
        NSTabView, NSTabViewItem, NSTextView, NSTimer,
        NSUnderlineStyleAttributeName, NSUnderlineStyleSingle, NSView,
        NSWindow, NSWindowStyleMaskTitled,
    )
    from Foundation import NSURL
    import Quartz

    work = Path(workdir)
    state_path = work / "state.jsonl"
    counts = {"push": 0, "link_button": 0}

    def record(event, **fields):
        line = json.dumps({"event": event, "t": time.time(), **fields})
        with open(state_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    class Handler(NSObject):
        def push_(self, sender):
            counts["push"] += 1
            record("push", count=counts["push"])

        def checkbox_(self, sender):
            record("checkbox", state=int(sender.state()))

        def linkButton_(self, sender):
            counts["link_button"] += 1
            record("link_button", count=counts["link_button"])

        def segmented_(self, sender):
            idx = int(sender.selectedSegment())
            record("segmented", index=idx,
                   label=str(sender.labelForSegment_(idx)))

        def popup_(self, sender):
            record("popup", selected=str(sender.titleOfSelectedItem()))

        def tabView_didSelectTabViewItem_(self, tab_view, item):
            record("tab", label=str(item.label()))

        def textView_clickedOnLink_atIndex_(self, text_view, link, index):
            record("text_link", link=str(link))
            return True  # handled; do not open the URL

        def timeout_(self, timer):
            NSApplication.sharedApplication().terminate_(None)

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    handler = Handler.alloc().init()

    class FreeWindow(NSWindow):
        # NSWindow otherwise constrains the frame onto the primary
        # screen (observed on CI: requested x=2020, placed at x=900),
        # which keeps the window off the virtual display entirely.
        # Same override as scripts/native_smoke.py.
        def constrainFrameRect_toScreen_(self, frameRect, screen):
            return frameRect

    window = FreeWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        Quartz.CGRectMake(cocoa_x, cocoa_y, 640, 560),
        NSWindowStyleMaskTitled, NSBackingStoreBuffered, False)
    window.setTitle_("agent-desktop axpress target")
    content = window.contentView()

    def link_attrs(extra=None):
        attrs = {
            NSFontAttributeName: NSFont.systemFontOfSize_(14.0),
            NSForegroundColorAttributeName: NSColor.linkColor(),
            NSUnderlineStyleAttributeName: NSUnderlineStyleSingle,
        }
        if extra:
            attrs.update(extra)
        return attrs

    # Push button (AXButton).
    push = NSButton.alloc().initWithFrame_(Quartz.CGRectMake(40, 505, 160, 32))
    push.setTitle_("PressMe")
    push.setAccessibilityLabel_("PressMe")
    push.setTarget_(handler)
    push.setAction_("push:")
    content.addSubview_(push)

    # Checkbox: switch-style NSButton (AXCheckBox).
    checkbox = NSButton.alloc().initWithFrame_(Quartz.CGRectMake(40, 465, 200, 24))
    switch_type = getattr(Cocoa, "NSButtonTypeSwitch",
                          getattr(Cocoa, "NSSwitchButton", 3))
    checkbox.setButtonType_(switch_type)
    checkbox.setTitle_("CheckMe")
    checkbox.setAccessibilityLabel_("CheckMe")
    checkbox.setState_(0)
    checkbox.setTarget_(handler)
    checkbox.setAction_("checkbox:")
    content.addSubview_(checkbox)

    # Link-style button: borderless, underlined. AppKit still reports
    # AXButton for this (not AXLink); the NSTextView link below is the
    # attempt at a true AXLink element.
    link_btn = NSButton.alloc().initWithFrame_(Quartz.CGRectMake(40, 430, 160, 24))
    link_btn.setBordered_(False)
    link_btn.setAttributedTitle_(NSAttributedString.alloc()
                                 .initWithString_attributes_("LinkMe", link_attrs()))
    link_btn.setAccessibilityLabel_("LinkMe")
    link_btn.setTarget_(handler)
    link_btn.setAction_("linkButton:")
    content.addSubview_(link_btn)

    # Text link: non-editable NSTextView whose text carries a link
    # attribute; the delegate records the click and suppresses opening.
    text_view = NSTextView.alloc().initWithFrame_(Quartz.CGRectMake(40, 395, 320, 28))
    text_view.setEditable_(False)
    text_view.setSelectable_(True)
    text_view.setDrawsBackground_(False)
    text_view.textStorage().setAttributedString_(
        NSAttributedString.alloc().initWithString_attributes_(
            "TextLinkMe",
            link_attrs({NSLinkAttributeName:
                        NSURL.URLWithString_("agentdesktop://textlink")})))
    text_view.setDelegate_(handler)
    content.addSubview_(text_view)

    # Segmented control (AXRadioGroup with AXRadioButton children, or
    # whatever AppKit exposes -- the parent prints what it finds).
    segmented = NSSegmentedControl.alloc().initWithFrame_(
        Quartz.CGRectMake(40, 350, 300, 28))
    segmented.setSegmentCount_(3)
    for i, label in enumerate(("SegA", "SegB", "SegC")):
        segmented.setLabel_forSegment_(label, i)
        segmented.setWidth_forSegment_(95.0, i)
    segmented.setSelectedSegment_(0)
    segmented.setTarget_(handler)
    segmented.setAction_("segmented:")
    content.addSubview_(segmented)

    # Tab view (AXTabGroup; children AXRadioButton/AXTab per AppKit).
    tab_view = NSTabView.alloc().initWithFrame_(Quartz.CGRectMake(40, 195, 420, 140))
    for label in ("TabA", "TabB"):
        item = NSTabViewItem.alloc().initWithIdentifier_(label)
        item.setLabel_(label)
        item.setView_(NSView.alloc().initWithFrame_(Quartz.CGRectMake(0, 0, 400, 110)))
        tab_view.addTabViewItem_(item)
    tab_view.setDelegate_(handler)
    content.addSubview_(tab_view)

    # Popup button (AXPopUpButton; menu items AXMenuItem once opened).
    popup = NSPopUpButton.alloc().initWithFrame_pullsDown_(
        Quartz.CGRectMake(40, 130, 220, 28), False)
    popup.addItemsWithTitles_(["PopA", "PopB", "PopC"])
    popup.selectItemAtIndex_(0)
    popup.setTarget_(handler)
    popup.setAction_("popup:")
    content.addSubview_(popup)

    window.setFrame_display_(Quartz.CGRectMake(cocoa_x, cocoa_y, 640, 588), True)
    window.orderFrontRegardless()
    app.activateIgnoringOtherApps_(True)

    NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
        90.0, handler, "timeout:", None, False)
    frame = window.frame()
    screen = window.screen()
    sframe = screen.frame() if screen else None
    (work / "ready").write_text(json.dumps({
        "pid": os.getpid(),
        "window_frame_cocoa": [frame.origin.x, frame.origin.y,
                               frame.size.width, frame.size.height],
        "screen_frame_cocoa": ([sframe.origin.x, sframe.origin.y,
                                sframe.size.width, sframe.size.height]
                               if sframe else None),
        "is_visible": bool(window.isVisible()),
        "is_key": bool(window.isKeyWindow()),
        "initial": {"checkbox_state": int(checkbox.state()),
                    "segmented_index": int(segmented.selectedSegment()),
                    "popup_selected": str(popup.titleOfSelectedItem())},
    }), encoding="utf-8")
    app.run()


# ---------------------------------------------------------------- parent side

def main() -> int:
    print(f"platform: {platform.platform()} machine={platform.machine()}")
    print(f"macOS: {platform.mac_ver()[0]} python: {platform.python_version()}")

    from Cocoa import (
        NSApplication, NSApplicationActivationPolicyAccessory,
        NSApplicationActivationPolicyRegular, NSScreen, NSWorkspace,
    )
    import Quartz
    from ApplicationServices import (
        AXIsProcessTrusted, AXUIElementCopyActionNames,
        AXUIElementCopyAttributeValue, AXUIElementCreateApplication,
        AXUIElementPerformAction, kAXCancelAction, kAXChildrenAttribute,
        kAXDescriptionAttribute, kAXEnabledAttribute, kAXIncrementAction,
        kAXPressAction, kAXRoleAttribute, kAXShowMenuAction,
        kAXTitleAttribute, kAXValueAttribute, kAXWindowsAttribute,
    )

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)

    def ax_trusted():
        trusted = bool(AXIsProcessTrusted())
        assert trusted, "AXIsProcessTrusted=False; AX traversal/press will fail"
        return "AXIsProcessTrusted=True"

    check("ax_trusted", ax_trusted)

    # ---- setup: virtual display (fatal if it fails) ----
    from desktop import VirtualDesktop

    holder = {}

    def make_display():
        vd = VirtualDesktop(1280, 800, refresh_rate=60.0)
        holder["vd"] = vd
        assert vd.bounds[2:] == (1280, 800), f"bounds={vd.bounds}"
        return (f"display_id={vd.display_id} bounds={vd.bounds} "
                f"active={Quartz.CGDisplayIsActive(vd.display_id)} "
                f"online={Quartz.CGDisplayIsOnline(vd.display_id)}")

    check("virtual_display", make_display)
    vd = holder.get("vd")
    if vd is None:
        print("SUMMARY: virtual display failed; remaining checks skipped")
        return 1

    # ---- AX helpers ----
    def ax_attr(el, attr):
        err, val = AXUIElementCopyAttributeValue(el, attr, None)
        return val if err == 0 else None

    def ax_actions(el):
        err, names = AXUIElementCopyActionNames(el, None)
        if err != 0 or not names:
            return []
        return [str(n) for n in names]

    def element_info(el):
        value = ax_attr(el, kAXValueAttribute)
        return {
            "role": str(ax_attr(el, kAXRoleAttribute) or ""),
            "title": str(ax_attr(el, kAXTitleAttribute) or ""),
            "desc": str(ax_attr(el, kAXDescriptionAttribute) or ""),
            "value": ("" if value is None else str(value))[:40],
            "enabled": ax_attr(el, kAXEnabledAttribute),
        }

    def collect(pid, app_wide=False, max_elements=600, max_depth=16):
        """BFS the target's AX tree. Window-rooted by default; app_wide
        also sees elements outside windows (an opened popup menu may
        live there), pruning the menu bar subtree."""
        app_ref = AXUIElementCreateApplication(pid)
        if app_wide:
            roots = [app_ref]
        else:
            roots = list(ax_attr(app_ref, kAXWindowsAttribute) or [])
        found = []
        queue = [(el, 0) for el in roots]
        while queue and len(found) < max_elements:
            el, depth = queue.pop(0)
            info = element_info(el)
            found.append((el, info))
            if depth >= max_depth or info["role"] == "AXMenuBar":
                continue
            for child in list(ax_attr(el, kAXChildrenAttribute) or [])[:60]:
                queue.append((child, depth + 1))
        return found

    def find(pid, predicate, app_wide=False):
        for el, info in collect(pid, app_wide=app_wide):
            if predicate(info):
                return el, info
        return None, None

    def perform(el, action, timeout=5.0):
        """AXUIElementPerformAction with a timeout guard: opening a menu
        could in principle block the caller until dismissal, so run it
        on a daemon thread and report `blocked` instead of hanging."""
        result = {}

        def run():
            try:
                result["err"] = int(AXUIElementPerformAction(el, action))
            except Exception as e:  # noqa: BLE001
                result["err"] = f"{type(e).__name__}: {e}"

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(timeout)
        return result.get("err"), thread.is_alive()

    def cursor():
        pt = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
        return (round(float(pt.x), 2), round(float(pt.y), 2))

    def frontmost_pid():
        front = NSWorkspace.sharedWorkspace().frontmostApplication()
        return int(front.processIdentifier()) if front else None

    # ---- setup: target app (fatal if it fails) ----
    vx, vy, vw, vh = vd.bounds
    primary_h = NSScreen.screens()[0].frame().size.height
    cocoa_x = vx + 100
    cocoa_y = primary_h - (vy + 80 + 560)
    tmp = tempfile.mkdtemp(prefix="axpress-target-")
    proc = subprocess.Popen(
        [sys.executable, __file__, "--target-app", tmp,
         str(cocoa_x), str(cocoa_y)])
    state_path = Path(tmp) / "state.jsonl"

    def read_events():
        if not state_path.exists():
            return []
        events = []
        for line in state_path.read_text(encoding="utf-8").splitlines():
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                pass  # partially written line; next poll sees it whole
        return events

    def wait_event(predicate, snapshot_len, timeout=3.0):
        deadline = time.monotonic() + timeout
        while True:
            for event in read_events()[snapshot_len:]:
                if predicate(event):
                    return event
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.05)

    try:
        def target_ready():
            ready = Path(tmp) / "ready"
            for _ in range(100):
                if ready.exists():
                    break
                if proc.poll() is not None:
                    raise RuntimeError(f"target exited early rc={proc.returncode}")
                time.sleep(0.1)
            assert ready.exists(), "target app did not become ready"
            info = json.loads(ready.read_text(encoding="utf-8"))
            holder["pid"] = info["pid"]
            holder["target_info"] = info
            print(f"target ready: {info} primary_h={primary_h} "
                  f"requested_cocoa=({cocoa_x}, {cocoa_y})")
            time.sleep(0.5)  # let AX tree settle before first traversal
            return f"pid={info['pid']} window_frame={info['window_frame_cocoa']}"

        check("target_ready", target_ready)
        pid = holder.get("pid")
        if pid is None:
            print("SUMMARY: target creation failed; remaining checks skipped")
            return 1

        cursor_start = cursor()
        print(f"cursor_start={cursor_start} frontmost_pid={frontmost_pid()} "
              f"target_pid={pid} parent_pid={os.getpid()}")

        def inventory():
            elements = collect(pid)
            print("--- AX inventory (window-rooted) ---")
            for el, info in elements:
                print(f"  {info['role'] or '?'} title={info['title']!r} "
                      f"desc={info['desc']!r} value={info['value']!r} "
                      f"enabled={info['enabled']} actions={ax_actions(el)}")
            print("------------------------------------")
            titles = {info["title"] for _, info in elements}
            roles = {info["role"] for _, info in elements}
            assert "PressMe" in titles, f"PressMe not in AX tree; titles={sorted(titles)}"
            return (f"elements={len(elements)} roles={sorted(roles)} "
                    f"titles={sorted(t for t in titles if t)}")

        check("ax_inventory", inventory)

        def do_press(label, predicate, action, event_predicate,
                     app_wide=False, fallback=None):
            """Find element, list actions, perform action, verify landing
            via a new state-file event. Returns detail or raises."""
            el, info = find(pid, predicate, app_wide=app_wide)
            note = ""
            if el is None and fallback is not None:
                el, info, action, note = fallback()
            assert el is not None, f"{label}: element not found in AX tree"
            actions = ax_actions(el)
            snapshot = len(read_events())
            before, front_before = cursor(), frontmost_pid()
            err, blocked = perform(el, action)
            event = wait_event(event_predicate, snapshot)
            after = cursor()
            detail = (f"role={info['role']} title={info['title']!r} "
                      f"value={info['value']!r} actions={actions} "
                      f"action={action} err={err} blocked={blocked} "
                      f"frontmost_pid={front_before} (target={pid}) "
                      f"cursor {before}->{after} event={event}{note}")
            assert event is not None, f"{label}: no landing event; {detail}"
            return detail

        # 1. Push button while target is frontmost (baseline).
        check("axpress_push_button", lambda: do_press(
            "push",
            lambda i: i["title"] == "PressMe",
            kAXPressAction,
            lambda e: e.get("event") == "push"))

        # 2. Take frontmost away from the target; everything after this
        #    is pressed in the background (if this check passes).
        def go_background():
            app.setActivationPolicy_(NSApplicationActivationPolicyRegular)
            app.activateIgnoringOtherApps_(True)
            time.sleep(0.6)
            front = frontmost_pid()
            assert front != pid, \
                f"target still frontmost (frontmost_pid={front}); " \
                "remaining presses are NOT background-isolated"
            return (f"frontmost_pid={front} parent_pid={os.getpid()} "
                    f"target_pid={pid}")

        check("parent_takes_frontmost", go_background)

        # 3. Checkbox (switch-style NSButton -> AXCheckBox expected).
        check("axpress_checkbox", lambda: do_press(
            "checkbox",
            lambda i: i["title"] == "CheckMe",
            kAXPressAction,
            lambda e: e.get("event") == "checkbox" and e.get("state") == 1))

        # 4. Link-style button (AXButton expected, not AXLink).
        check("axpress_link_button", lambda: do_press(
            "link_button",
            lambda i: i["title"] == "LinkMe",
            kAXPressAction,
            lambda e: e.get("event") == "link_button"))

        # 5. True AXLink from the NSTextView link attribute, if exposed.
        def text_link():
            el, info = find(pid, lambda i: i["role"] == "AXLink")
            if el is None:
                seen = [(i["role"], i["title"], i["desc"], i["value"])
                        for _, i in collect(pid)
                        if "TextLink" in (i["title"] + i["desc"] + i["value"])]
                raise AssertionError(
                    f"no AXLink element in tree; TextLinkMe seen as {seen}")
            return do_press(
                "text_link",
                lambda i: i["role"] == "AXLink",
                kAXPressAction,
                lambda e: e.get("event") == "text_link")

        check("axpress_text_link_axlink", text_link)

        # 6. Segmented control: press the SegB child; fall back to
        #    AXIncrement on the group if children are not exposed.
        def segmented_fallback():
            el, info = find(pid, lambda i: i["role"] in
                            ("AXRadioGroup", "AXSegmentedControl")
                            or "Seg" in i["title"])
            if el is None:
                return None, None, kAXPressAction, ""
            actions = ax_actions(el)
            action = (kAXIncrementAction if kAXIncrementAction in actions
                      else kAXPressAction)
            return el, info, action, " (fallback: group element, no SegB child)"

        check("axpress_segmented_segb", lambda: do_press(
            "segmented",
            lambda i: i["title"] == "SegB",
            kAXPressAction,
            lambda e: e.get("event") == "segmented" and e.get("index") == 1,
            fallback=segmented_fallback))

        # 7. Tab view: press TabB child; AXIncrement fallback as above.
        def tab_fallback():
            el, info = find(pid, lambda i: i["role"] in
                            ("AXTabGroup", "AXRadioGroup"))
            if el is None:
                return None, None, kAXPressAction, ""
            actions = ax_actions(el)
            action = (kAXIncrementAction if kAXIncrementAction in actions
                      else kAXPressAction)
            return el, info, action, " (fallback: group element, no TabB child)"

        check("axpress_tab_tabb", lambda: do_press(
            "tab",
            lambda i: i["title"] == "TabB",
            kAXPressAction,
            lambda e: e.get("event") == "tab" and e.get("label") == "TabB",
            fallback=tab_fallback))

        # 8-10. Popup button last: an opened menu is modal-ish in the
        #       target and could interfere with other controls if a
        #       dismissal route fails.
        def menu_items():
            return [(el, info) for el, info in collect(pid, app_wide=True)
                    if info["role"] == "AXMenuItem"
                    and info["title"] in ("PopA", "PopB", "PopC")]

        def wait_menu(timeout=3.0):
            deadline = time.monotonic() + timeout
            while True:
                items = menu_items()
                if items or time.monotonic() >= deadline:
                    return items
                time.sleep(0.1)

        def open_popup(action):
            el, info = find(pid, lambda i: i["role"] == "AXPopUpButton")
            assert el is not None, "AXPopUpButton not found in AX tree"
            actions = ax_actions(el)
            before = cursor()
            err, blocked = perform(el, action)
            items = wait_menu()
            detail = (f"role={info['role']} title={info['title']!r} "
                      f"value={info['value']!r} actions={actions} "
                      f"action={action} err={err} blocked={blocked} "
                      f"frontmost_pid={frontmost_pid()} (target={pid}) "
                      f"cursor {before}->{cursor()} "
                      f"menu_items={[i['title'] for _, i in items]}")
            return items, detail

        def press_menu_item(title):
            items = wait_menu(timeout=1.0)
            match = [(el, info) for el, info in items if info["title"] == title]
            assert match, (f"menu item {title} not found; "
                           f"menu_items={[i['title'] for _, i in items]}")
            el, info = match[0]
            actions = ax_actions(el)
            snapshot = len(read_events())
            before = cursor()
            err, blocked = perform(el, kAXPressAction)
            event = wait_event(
                lambda e: e.get("event") == "popup"
                and e.get("selected") == title, snapshot)
            detail = (f"role={info['role']} title={info['title']!r} "
                      f"actions={actions} action={kAXPressAction} err={err} "
                      f"blocked={blocked} cursor {before}->{cursor()} "
                      f"event={event}")
            assert event is not None, f"popup selection did not land; {detail}"
            return detail

        def popup_show_menu():
            items, detail = open_popup(kAXShowMenuAction)
            assert items, f"AXShowMenu did not open menu; {detail}"
            return detail

        check("popup_axshowmenu_opens_menu", popup_show_menu)

        def popup_item_popb():
            if not menu_items():
                # Previous check failed to open; retry once so this
                # check still measures the menu-item press itself.
                items, detail = open_popup(kAXShowMenuAction)
                assert items, f"menu would not open for item press; {detail}"
            return press_menu_item("PopB")

        check("axpress_popup_menu_item_popb", popup_item_popb)

        def popup_axpress_cycle():
            # Ensure no menu is left open from the previous cycle.
            if menu_items():
                menu_el, _ = find(pid, lambda i: i["role"] == "AXMenu",
                                  app_wide=True)
                if menu_el is not None:
                    perform(menu_el, kAXCancelAction, timeout=2.0)
                    wait_menu(timeout=1.0)
            items, detail = open_popup(kAXPressAction)
            assert items, f"AXPress on popup did not open menu; {detail}"
            return detail + " | " + press_menu_item("PopC")

        check("axpress_popup_opens_menu_then_popc", popup_axpress_cycle)

        # 11. The real cursor must not have moved at any point.
        def cursor_unmoved():
            end = cursor()
            assert end == cursor_start, \
                f"cursor moved {cursor_start} -> {end}"
            return (f"cursor_start={cursor_start} cursor_end={end} "
                    f"frontmost_pid={frontmost_pid()} target_pid={pid}")

        check("cursor_unmoved", cursor_unmoved)

        print("state events: " + json.dumps(read_events()))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"SUMMARY {passed}/{len(RESULTS)} passed " + json.dumps(
        {name: ok for name, ok, _ in RESULTS}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--target-app":
        target_app_main(sys.argv[2], float(sys.argv[3]), float(sys.argv[4]))
    else:
        raise SystemExit(main())
