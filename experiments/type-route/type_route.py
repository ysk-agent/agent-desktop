"""U4 experiment: which keyboard/type route reaches a text element?

Question (TASKS.md U4): does keyboard CGEventPostToPid (unicode string
+ Return, exactly as actions.Actions.type builds the events) reach a
focused text element, unlike mouse CGEventPostToPid which does not
reach an NSButton (REPORT.md)? Compared against HID-tap posting and
AX value setting (kAXValueAttribute), including true-background
posting while the target app is not active.

Target: a child AppKit app on the virtual display with an NSTextView
(primary; Return inserts a newline, so Return is observable as exact
content) and an NSTextField (secondary; AX value setting is most
often used on fields). Both record their content to a state file on
every change (delegate callback plus a 50 ms poll, so programmatic /
AX-driven changes that fire no delegate callback are still recorded;
a PASS therefore means "the content arrived", not "the delegate
fired"). The state file also records isActive, isKeyWindow and the
first responder, so every route's preconditions are in the log.

Clearing / focusing / activating between routes goes through a file
command channel polled by the child, never through the routes under
test, so a route cannot pass by having cleared itself.

Routes (content cleared before each, exact content verified after):
  1a postToPid unicode ASCII        (keyDown only, as Actions.type)
  1b postToPid unicode Japanese     (BMP only: len() == UTF-16 units)
  1c postToPid unicode down+up      (up carries no unicode string;
                                     isolates "keyUp required?")
  2  postToPid Return keycode 36    (down+up, as Actions.type)
  3  HID unicode + Return           (target active/key/first
                                     responder arranged first; no
                                     cursor warp -- keyboard events
                                     have no location)
  3b HID Return only                (disambiguates a 3 failure)
  4a AX set value, text view focused
  4b AX set value, text field NOT focused (text view is)
  4c AX set value, text view NOT focused (text field is)
  5a postToPid unicode while target NOT active (a dummy app holds
     activation/key; true background typing)
  5b postToPid Return while target NOT active
  3c HID unicode while target NOT active (runs after 5, reusing the
     dummy; PASS = target unchanged, dummy receipt reported)

Each check prints PASS/FAIL with detail and the script continues past
failures. Exit code is non-zero only on setup failure (virtual
display, target spawn/ready, command channel) -- a route FAIL is a
result, not a crash, so the CI job stays green and the log is the
deliverable.

Usage: uv run python experiments/type-route/type_route.py
"""

import json
import os
import platform
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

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


# ---------------------------------------------------------------- child apps

def app_main(workdir: str, cocoa_x: float, cocoa_y: float, mode: str) -> None:
    """Child process: target (text view + field) or dummy (field only).

    Records state.json on every content change and every 50 ms tick;
    executes cmd.json commands ({seq, clear, focus, activate}).
    """
    from Cocoa import (NSApplication, NSApplicationActivationPolicyAccessory,
                       NSApplicationActivationPolicyRegular,
                       NSBackingStoreBuffered, NSObject, NSTextField,
                       NSTextView, NSTimer, NSWindow,
                       NSWindowStyleMaskTitled)
    import Quartz

    work = Path(workdir)
    ctx = {"ack_seq": 0, "delegate_changes": 0, "last_command": None,
           "last_recorded": None}

    class Handler(NSObject):
        def textDidChange_(self, notification):
            ctx["delegate_changes"] += 1
            record()

        def controlTextDidChange_(self, notification):
            ctx["delegate_changes"] += 1
            record()

        def tick_(self, timer):
            poll_command()
            record()

        def timeout_(self, timer):
            NSApplication.sharedApplication().terminate_(None)

    app = NSApplication.sharedApplication()
    # Target mirrors native_smoke.py (accessory). The dummy is a
    # regular app: it stands in for the user's foreground app, and
    # regular policy steals activation most reliably.
    app.setActivationPolicy_(
        NSApplicationActivationPolicyAccessory if mode == "target"
        else NSApplicationActivationPolicyRegular)
    handler = Handler.alloc().init()

    class FreeWindow(NSWindow):
        # NSWindow otherwise constrains the frame onto the primary
        # screen (native_smoke.py pattern), keeping the window off
        # the virtual display entirely.
        def constrainFrameRect_toScreen_(self, frameRect, screen):
            return frameRect

    width, height = (500, 360) if mode == "target" else (400, 160)
    window = FreeWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        Quartz.CGRectMake(cocoa_x, cocoa_y, width, height),
        NSWindowStyleMaskTitled, NSBackingStoreBuffered, False)
    window.setTitle_(f"agent-desktop {mode}")

    textview = None
    if mode == "target":
        # Plain NSTextView (no NSScrollView): Return inserts "\n",
        # and the AX tree stays shallow (AXTextArea directly).
        textview = NSTextView.alloc().initWithFrame_(
            Quartz.CGRectMake(20, 130, 460, 200))
        textview.setEditable_(True)
        textview.setSelectable_(True)
        textview.setRichText_(False)
        textview.setDelegate_(handler)
        window.contentView().addSubview_(textview)

    field_y = 60 if mode == "target" else 60
    textfield = NSTextField.alloc().initWithFrame_(
        Quartz.CGRectMake(20, field_y, width - 40, 30))
    textfield.setEditable_(True)
    textfield.setSelectable_(True)
    textfield.setDelegate_(handler)
    window.contentView().addSubview_(textfield)

    def contents():
        return {
            "textview_content": (str(textview.string())
                                 if textview is not None else None),
            "textfield_content": str(textfield.stringValue()),
        }

    def record():
        frame = window.frame()
        screen = window.screen()
        sframe = screen.frame() if screen else None
        fr = window.firstResponder()
        state = {
            "pid": os.getpid(),
            "mode": mode,
            "is_active": bool(app.isActive()),
            "is_key": bool(window.isKeyWindow()),
            "first_responder_class": (fr.className() if fr else None),
            "fr_is_textview": bool(textview is not None and fr == textview),
            "field_is_editing": bool(textfield.currentEditor() is not None),
            "delegate_changes": ctx["delegate_changes"],
            "ack_seq": ctx["ack_seq"],
            "last_command": ctx["last_command"],
            "window_frame_cocoa": [frame.origin.x, frame.origin.y,
                                   frame.size.width, frame.size.height],
            "screen_frame_cocoa": ([sframe.origin.x, sframe.origin.y,
                                    sframe.size.width, sframe.size.height]
                                   if sframe else None),
            "is_visible": bool(window.isVisible()),
            **contents(),
        }
        tmp = work / "state.json.tmp"
        tmp.write_text(json.dumps(state, ensure_ascii=False),
                       encoding="utf-8")
        os.replace(tmp, work / "state.json")
        ctx["last_recorded"] = state

    def poll_command():
        cmd_file = work / "cmd.json"
        if not cmd_file.exists():
            return
        try:
            cmd = json.loads(cmd_file.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return  # parent writes atomically; a torn read retries next tick
        if cmd.get("seq", 0) <= ctx["ack_seq"]:
            return
        result = {"seq": cmd["seq"]}
        if cmd.get("clear"):
            if textview is not None:
                textview.setString_("")
                textview.setSelectedRange_((0, 0))
            textfield.setStringValue_("")
            editor = textfield.currentEditor()
            if editor is not None:
                editor.setSelectedRange_((0, 0))
        focus = cmd.get("focus")
        if focus == "view" and textview is not None:
            result["make_first_responder"] = bool(
                window.makeFirstResponder_(textview))
        elif focus == "field":
            result["make_first_responder"] = bool(
                window.makeFirstResponder_(textfield))
        if cmd.get("activate"):
            app.activateIgnoringOtherApps_(True)
            window.makeKeyAndOrderFront_(None)
            # Focusing before activation can lose the field editor;
            # re-assert focus after becoming key.
            if focus == "view" and textview is not None:
                window.makeFirstResponder_(textview)
            elif focus == "field":
                window.makeFirstResponder_(textfield)
        ctx["ack_seq"] = cmd["seq"]
        ctx["last_command"] = result

    window.setFrame_display_(
        Quartz.CGRectMake(cocoa_x, cocoa_y, width, height + 28), True)
    window.orderFrontRegardless()
    app.activateIgnoringOtherApps_(True)
    window.makeKeyAndOrderFront_(None)
    window.makeFirstResponder_(textview if textview is not None else textfield)

    NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
        0.05, handler, "tick:", None, True)
    NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
        120.0, handler, "timeout:", None, False)
    record()
    (work / "ready").write_text(json.dumps({"pid": os.getpid()}),
                                encoding="utf-8")
    app.run()


# ---------------------------------------------------------------- parent side

class ChildApp:
    def __init__(self, mode, workdir, cocoa_x, cocoa_y):
        self.mode = mode
        self.work = Path(workdir)
        self.work.mkdir(parents=True, exist_ok=True)
        self.proc = subprocess.Popen(
            [sys.executable, __file__, "--app", mode, str(self.work),
             str(cocoa_x), str(cocoa_y)])
        self.seq = 0
        self.pid = None

    def wait_ready(self, timeout=10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if (self.work / "ready").exists():
                self.pid = json.loads(
                    (self.work / "ready").read_text())["pid"]
                return self.state()
            if self.proc.poll() is not None:
                raise RuntimeError(
                    f"{self.mode} exited early rc={self.proc.returncode}")
            time.sleep(0.1)
        raise RuntimeError(f"{self.mode} did not become ready in {timeout}s")

    def state(self):
        for _ in range(20):
            try:
                return json.loads(
                    (self.work / "state.json").read_text(encoding="utf-8"))
            except (ValueError, OSError):
                time.sleep(0.05)
        raise RuntimeError(f"{self.mode} state.json unreadable")

    def wait_state(self, predicate, timeout=3.0):
        deadline = time.monotonic() + timeout
        state = self.state()
        while not predicate(state) and time.monotonic() < deadline:
            time.sleep(0.05)
            state = self.state()
        return state

    def command(self, clear=False, focus=None, activate=False, timeout=3.0):
        self.seq += 1
        cmd = {"seq": self.seq, "clear": clear, "focus": focus,
               "activate": activate}
        tmp = self.work / "cmd.json.tmp"
        tmp.write_text(json.dumps(cmd), encoding="utf-8")
        os.replace(tmp, self.work / "cmd.json")
        state = self.wait_state(lambda s: s["ack_seq"] >= self.seq,
                                timeout=timeout)
        if state["ack_seq"] < self.seq:
            raise RuntimeError(
                f"{self.mode} did not ack command {cmd} (state={state})")
        return state

    def terminate(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def brief(state):
    return (f"active={state['is_active']} key={state['is_key']} "
            f"fr={state['first_responder_class']} "
            f"fr_is_textview={state['fr_is_textview']} "
            f"field_editing={state['field_is_editing']}")


def main() -> int:
    print(f"platform: {platform.platform()} machine={platform.machine()}")
    print(f"macOS: {platform.mac_ver()[0]} python: {platform.python_version()}")

    from Cocoa import (NSApplication, NSApplicationActivationPolicyAccessory,
                       NSScreen)
    import Quartz
    from ApplicationServices import (
        AXIsProcessTrusted, AXUIElementCopyAttributeValue,
        AXUIElementCreateApplication, AXUIElementIsAttributeSettable,
        AXUIElementSetAttributeValue, AXValueGetValue,
        kAXChildrenAttribute, kAXPositionAttribute, kAXRoleAttribute,
        kAXSizeAttribute, kAXTitleAttribute, kAXValueAttribute,
        kAXValueCGPointType, kAXValueCGSizeType, kAXWindowsAttribute)

    parent_app = NSApplication.sharedApplication()
    parent_app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)

    check("ax_trusted", lambda: f"AXIsProcessTrusted={AXIsProcessTrusted()}")

    from desktop import VirtualDesktop

    holder = {}

    def make_display():
        vd = VirtualDesktop(1280, 800, refresh_rate=60.0)
        holder["vd"] = vd
        assert vd.bounds[2:] == (1280, 800), f"bounds={vd.bounds}"
        return (f"display_id={vd.display_id} bounds={vd.bounds} "
                f"active={Quartz.CGDisplayIsActive(vd.display_id)} "
                f"online={Quartz.CGDisplayIsOnline(vd.display_id)}")

    check("setup_virtual_display", make_display)
    vd = holder.get("vd")
    if vd is None:
        print("SUMMARY: virtual display failed; remaining checks skipped")
        return 1
    vx, vy, vw, vh = vd.bounds
    primary_h = NSScreen.screens()[0].frame().size.height
    print("screens_cocoa=" + str(
        [(s.frame().origin.x, s.frame().origin.y,
          s.frame().size.width, s.frame().size.height)
         for s in NSScreen.screens()]))

    tmp_ctx = tempfile.TemporaryDirectory()
    tmp = Path(tmp_ctx.name)
    # Target window at local (100, 100) on the virtual display.
    target = ChildApp("target", tmp / "target",
                      vx + 100, primary_h - (vy + 100 + 360))
    dummy_holder = {}
    try:
        def setup_target():
            state = target.wait_ready()
            print(f"target ready: {state}")
            # Command channel is setup: without it, clearing/focusing
            # between routes cannot be trusted.
            state = target.command(clear=True, focus="view", activate=True)
            state = target.wait_state(
                lambda s: s["textview_content"] == ""
                and s["textfield_content"] == "")
            assert state["textview_content"] == "", state
            return f"pid={target.pid} {brief(state)}"

        if check("setup_target_ready", setup_target) is None:
            print("SUMMARY: target setup failed; remaining checks skipped")
            return 1
        pid = target.pid

        def initial_state():
            state = target.wait_state(
                lambda s: s["is_active"] and s["is_key"]
                and s["fr_is_textview"], timeout=3.0)
            assert state["is_active"] and state["is_key"] \
                and state["fr_is_textview"], brief(state)
            return brief(state)

        check("initial_state_active_key_first_responder", initial_state)

        # -- posting helpers: event construction mirrors Actions.type
        def post(ev, route):
            if route == "pid":
                Quartz.CGEventPostToPid(pid, ev)
            else:
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)

        def post_unicode(text, route, with_keyup=False):
            ev = Quartz.CGEventCreateKeyboardEvent(None, 0, True)
            Quartz.CGEventKeyboardSetUnicodeString(ev, len(text), text)
            post(ev, route)
            if with_keyup:
                time.sleep(0.05)
                # KeyUp carries no unicode string, so a duplicate
                # insertion cannot be blamed on the variant itself.
                post(Quartz.CGEventCreateKeyboardEvent(None, 0, False), route)

        def post_return(route):
            post(Quartz.CGEventCreateKeyboardEvent(None, 36, True), route)
            time.sleep(0.05)
            post(Quartz.CGEventCreateKeyboardEvent(None, 36, False), route)

        def wait_content(child, key, expected, timeout=2.5):
            """Poll recorded content; on match, settle 0.4 s and
            re-read so a late duplicate insertion still fails."""
            start = time.monotonic()
            state = child.state()
            while time.monotonic() - start < timeout:
                if state[key] == expected:
                    time.sleep(0.4)
                    state = child.state()
                    return state[key] == expected, state, \
                        time.monotonic() - start
                time.sleep(0.05)
                state = child.state()
            return False, state, time.monotonic() - start

        def reset(focus="view", activate=True):
            target.command(clear=True, focus=focus, activate=activate)
            state = target.wait_state(
                lambda s: s["textview_content"] == ""
                and s["textfield_content"] == "", timeout=2.0)
            time.sleep(0.2)  # let activation/key settle before posting
            state = target.state()
            assert state["textview_content"] == "" \
                and state["textfield_content"] == "", \
                f"clear failed: {state}"
            return state

        def route_check(expected, key="textview_content"):
            def verify(pre):
                ok, state, elapsed = wait_content(target, key, expected)
                detail = (f"pre[{brief(pre)}] expected={expected!r} "
                          f"actual={state[key]!r} "
                          f"other_view={state['textview_content']!r} "
                          f"other_field={state['textfield_content']!r} "
                          f"elapsed={elapsed:.2f}s "
                          f"delegate_changes={state['delegate_changes']}")
                assert ok, detail
                return detail
            return verify

        # -- route 1: postToPid unicode, target active
        def r1a():
            pre = reset()
            post_unicode("Hello123", "pid")  # keyDown only, as Actions.type
            return route_check("Hello123")(pre)
        check("route1a_posttopid_unicode_ascii", r1a)

        def r1b():
            pre = reset()
            post_unicode("こんにちは世界", "pid")
            return route_check("こんにちは世界")(pre)
        check("route1b_posttopid_unicode_japanese", r1b)

        def r1c():
            pre = reset()
            post_unicode("DownUp42", "pid", with_keyup=True)
            return route_check("DownUp42")(pre)
        check("route1c_posttopid_unicode_down_up", r1c)

        # -- route 2: postToPid Return
        def r2():
            pre = reset()
            post_return("pid")
            return route_check("\n")(pre)
        check("route2_posttopid_return", r2)

        # -- route 3: HID tap, target active/key/first responder.
        # No cursor warp: keyboard events have no location. What HID
        # requires instead is activation -- arranged by reset() and
        # recorded in pre[...]; route3c tests the converse.
        def r3():
            pre = reset()
            assert pre["is_active"] and pre["is_key"] \
                and pre["fr_is_textview"], \
                f"HID precondition not met: {brief(pre)}"
            post_unicode("HID123", "hid")
            time.sleep(0.05)
            post_return("hid")
            return route_check("HID123\n")(pre)
        check("route3_hid_unicode_and_return", r3)

        def r3b():
            pre = reset()
            post_return("hid")
            return route_check("\n")(pre)
        check("route3b_hid_return_only", r3b)

        # -- route 4: AX set value
        def ax_attr(el, attr):
            err, val = AXUIElementCopyAttributeValue(el, attr, None)
            return val if err == 0 else None

        def ax_bounds(el):
            p, s = ax_attr(el, kAXPositionAttribute), \
                ax_attr(el, kAXSizeAttribute)
            if not p or not s:
                return None
            ok1, pt = AXValueGetValue(p, kAXValueCGPointType, None)
            ok2, sz = AXValueGetValue(s, kAXValueCGSizeType, None)
            return ((int(pt.x), int(pt.y), int(sz.width), int(sz.height))
                    if (ok1 and ok2) else None)

        def ax_text_elements():
            """All text-ish AX elements of the target, with inventory.

            The text view is the AXTextArea taller than 100 pt; a
            focused text field's field editor also appears as an
            AXTextArea but at field height, so role alone would
            misidentify it."""
            app_ref = AXUIElementCreateApplication(pid)
            found, inventory = {}, []
            queue = [(w, 0) for w in (ax_attr(app_ref, kAXWindowsAttribute)
                                      or [])]
            while queue:
                el, depth = queue.pop(0)
                if depth > 8:
                    continue
                role = ax_attr(el, kAXRoleAttribute)
                if role in ("AXTextArea", "AXTextField", "AXSearchField"):
                    bounds = ax_bounds(el)
                    err, settable = AXUIElementIsAttributeSettable(
                        el, kAXValueAttribute, None)
                    inventory.append(
                        f"{role} bounds={bounds} "
                        f"title={ax_attr(el, kAXTitleAttribute)!r} "
                        f"value={ax_attr(el, kAXValueAttribute)!r} "
                        f"value_settable={settable if err == 0 else f'err{err}'}")
                    if role == "AXTextArea" and bounds and bounds[3] > 100:
                        found.setdefault("view", el)
                    elif role in ("AXTextField", "AXSearchField"):
                        found.setdefault("field", el)
                for child in (ax_attr(el, kAXChildrenAttribute) or [])[:40]:
                    queue.append((child, depth + 1))
            print("ax text elements:\n  " + "\n  ".join(inventory))
            return found, inventory

        def ax_set(which, text, focus):
            pre = reset(focus=focus, activate=True)
            found, inventory = ax_text_elements()
            assert which in found, \
                f"no AX element for {which}: {inventory}"
            err = AXUIElementSetAttributeValue(
                found[which], kAXValueAttribute, text)
            if isinstance(err, tuple):
                err = err[0]
            key = ("textview_content" if which == "view"
                   else "textfield_content")
            ok, state, elapsed = wait_content(target, key, text)
            detail = (f"pre[{brief(pre)}] ax_err={err} "
                      f"expected={text!r} actual={state[key]!r} "
                      f"view={state['textview_content']!r} "
                      f"field={state['textfield_content']!r} "
                      f"elapsed={elapsed:.2f}s")
            assert err == 0 and ok, detail
            return detail

        check("route4a_ax_set_value_textview_focused",
              lambda: ax_set("view", "AXView123", focus="view"))
        check("route4b_ax_set_value_textfield_unfocused",
              lambda: ax_set("field", "AXField設定", focus="view"))
        check("route4c_ax_set_value_textview_unfocused",
              lambda: ax_set("view", "AXUnfocused", focus="field"))

        # -- route 5: postToPid while target is NOT active.
        # The dummy app (regular policy, primary screen, own text
        # field as first responder) takes activation/key. If it
        # cannot, the parent activating itself is the fallback; if
        # the target is still active after both, the check FAILs as
        # infeasible rather than reporting a fake background result.
        def deactivate_target():
            reset(focus="view", activate=True)
            if "dummy" not in dummy_holder:
                d = ChildApp("dummy", tmp / "dummy", 100, 100)
                dummy_holder["dummy"] = d
                print(f"dummy ready: {d.wait_ready()}")
            d = dummy_holder["dummy"]
            d.command(clear=True, focus="field", activate=True)
            state = target.wait_state(
                lambda s: not s["is_active"] and not s["is_key"],
                timeout=3.0)
            method = "dummy_app"
            if state["is_active"] or state["is_key"]:
                parent_app.activateIgnoringOtherApps_(True)
                state = target.wait_state(
                    lambda s: not s["is_active"] and not s["is_key"],
                    timeout=3.0)
                method = "dummy_app+parent_activate"
            assert not state["is_active"] and not state["is_key"], \
                (f"could not deactivate target ({method}): "
                 f"target[{brief(state)}] dummy[{brief(d.state())}]")
            # Clear + focus without reactivating: first responder is
            # window-local and should survive deactivation.
            target.command(clear=True, focus="view", activate=False)
            time.sleep(0.2)
            state = target.state()
            assert state["textview_content"] == "" \
                and not state["is_active"] and not state["is_key"], \
                f"background precondition lost after clear: {state}"
            print(f"deactivated via {method}: target[{brief(state)}] "
                  f"dummy[{brief(d.state())}]")
            return state, method

        def r5a():
            pre, method = deactivate_target()
            post_unicode("BG背景123", "pid")
            detail = route_check("BG背景123")(pre)
            return f"via={method} {detail}"
        check("route5a_posttopid_unicode_background", r5a)

        def r5b():
            pre, method = deactivate_target()
            post_return("pid")
            detail = route_check("\n")(pre)
            return f"via={method} {detail}"
        check("route5b_posttopid_return_background", r5b)

        # -- route 3c: HID while target is in the background.
        # Keyboard HID events go to the active app, so the expected
        # result is: target unchanged, dummy field receives the text.
        def r3c():
            pre, method = deactivate_target()
            d = dummy_holder["dummy"]
            d.command(clear=True, focus="field", activate=True)
            time.sleep(0.2)
            pre = target.state()
            assert not pre["is_active"], \
                f"target reactivated before HID post: {brief(pre)}"
            post_unicode("HIDBG", "hid")
            ok_dummy, dstate, _ = wait_content(
                d, "textfield_content", "HIDBG")
            time.sleep(0.3)
            tstate = target.state()
            detail = (f"via={method} pre[{brief(pre)}] "
                      f"target_actual={tstate['textview_content']!r} "
                      f"dummy_actual={dstate['textfield_content']!r} "
                      f"dummy_received={ok_dummy}")
            assert tstate["textview_content"] == "", detail
            return detail
        check("route3c_hid_while_target_background", r3c)

        def final_reactivate():
            pre = reset(focus="view", activate=True)
            state = target.wait_state(
                lambda s: s["is_active"] and s["is_key"]
                and s["fr_is_textview"], timeout=3.0)
            assert state["is_active"] and state["is_key"] \
                and state["fr_is_textview"], brief(state)
            return brief(state)
        check("final_reactivation", final_reactivate)

    finally:
        if "dummy" in dummy_holder:
            dummy_holder["dummy"].terminate()
        target.terminate()
        tmp_ctx.cleanup()

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print("SUMMARY " + json.dumps(
        {name: ok for name, ok, _ in RESULTS}, ensure_ascii=False))
    print(f"SUMMARY {passed}/{len(RESULTS)} checks passed "
          f"(route FAILs are results; exit 0 unless setup failed)")
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--app":
        app_main(sys.argv[3], float(sys.argv[4]), float(sys.argv[5]),
                 sys.argv[2])
    else:
        raise SystemExit(main())
