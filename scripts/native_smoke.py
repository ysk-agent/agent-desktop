"""Native-layer verification for macOS (run on a real Mac or CI runner).

Each check reports PASS/FAIL with detail and the script continues past
failures, because on a CI runner some capabilities are permission-gated
(Accessibility, Screen Recording) and the point is to learn which ones.
Exit code is non-zero only if the virtual display itself cannot be
created -- everything else is reported, not fatal.

The end-to-end check spawns a target AppKit app with a button placed on
the virtual display, extracts the UI KDL, clicks the button through
Actions (CGEventPostToPid), and verifies the click landed by the file
the button writes.

Usage: uv run python scripts/native_smoke.py
"""

import asyncio
import base64
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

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


def target_app_main(workdir: str, cocoa_x: float, cocoa_y: float) -> None:
    """Child process: a window with one button; writes ready/clicked files."""
    from Cocoa import (NSApplication, NSApplicationActivationPolicyAccessory,
                       NSBackingStoreBuffered, NSButton, NSObject, NSTimer,
                       NSWindow, NSWindowStyleMaskTitled)
    import Quartz

    work = Path(workdir)

    clicks = {"n": 0}

    class Handler(NSObject):
        def clicked_(self, sender):
            clicks["n"] += 1
            (work / "clicked").write_text(str(clicks["n"]), encoding="utf-8")

        def timeout_(self, timer):
            NSApplication.sharedApplication().terminate_(None)

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    handler = Handler.alloc().init()

    class FreeWindow(NSWindow):
        # NSWindow otherwise constrains the frame onto the primary
        # screen (observed on CI: requested x=2020, placed at x=900),
        # which keeps the window off the virtual display entirely.
        def constrainFrameRect_toScreen_(self, frameRect, screen):
            return frameRect

    window = FreeWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        Quartz.CGRectMake(cocoa_x, cocoa_y, 400, 300),
        NSWindowStyleMaskTitled, NSBackingStoreBuffered, False)
    window.setTitle_("agent-desktop target")
    button = NSButton.alloc().initWithFrame_(Quartz.CGRectMake(150, 130, 100, 40))
    button.setTitle_("PressMe")
    button.setTarget_(handler)
    button.setAction_("clicked:")
    window.contentView().addSubview_(button)
    window.setFrame_display_(
        Quartz.CGRectMake(cocoa_x, cocoa_y, 400, 328), True)
    window.orderFrontRegardless()
    app.activateIgnoringOtherApps_(True)

    NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
        30.0, handler, "timeout:", None, False)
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
    }), encoding="utf-8")
    app.run()


def main() -> int:
    print(f"platform: {platform.platform()} machine={platform.machine()}")
    print(f"macOS: {platform.mac_ver()[0]} python: {platform.python_version()}")

    from Cocoa import (NSApplication, NSApplicationActivationPolicyAccessory,
                       NSScreen)
    import Quartz
    from ApplicationServices import AXIsProcessTrusted

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)

    check("ax_trusted", lambda: f"AXIsProcessTrusted={AXIsProcessTrusted()}")
    if hasattr(Quartz, "CGPreflightScreenCaptureAccess"):
        check("screen_capture_access",
              lambda: f"CGPreflightScreenCaptureAccess={Quartz.CGPreflightScreenCaptureAccess()}")

    from desktop import MultiCursorOverlay, VirtualDesktop, extract_ui_kdl
    from actions import Actions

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

    def capture():
        raw = base64.b64decode(vd.capture_jpeg_b64())
        assert raw[:2] == b"\xff\xd8", "not a JPEG"
        return f"jpeg_bytes={len(raw)} unique_byte_values={len(set(raw))}"

    check("capture_jpeg", capture)

    def overlay():
        ov = MultiCursorOverlay(vd.bounds)
        ov.update_cursor("agent-1", "Ember-1", 100, 100, clicking=True)
        ov.update_cursor("agent-1", "Ember-1", 200, 150, clicking=False)
        holder["overlay"] = ov
        return f"window_visible={ov.window.isVisible()} cursors={list(ov.cursors)}"

    check("overlay", overlay)

    def extract():
        kdl = extract_ui_kdl(vd.bounds)
        print("--- ui kdl ---\n" + kdl + "\n--------------")
        wins = sum(1 for line in kdl.splitlines() if line.startswith("win "))
        return f"windows={wins} lines={len(kdl.splitlines())}"

    check("extract_ui_kdl", extract)

    def end_to_end():
        vx, vy, vw, vh = vd.bounds
        # Window at local (100, 100), 400x300; button centre at local (300, 250).
        primary_h = NSScreen.screens()[0].frame().size.height
        cocoa_x = vx + 100
        cocoa_y = primary_h - (vy + 100 + 300)
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.Popen(
                [sys.executable, __file__, "--target-app", tmp,
                 str(cocoa_x), str(cocoa_y)])
            try:
                ready = Path(tmp) / "ready"
                for _ in range(100):
                    if ready.exists():
                        break
                    time.sleep(0.1)
                assert ready.exists(), "target app did not become ready"
                info = json.loads(ready.read_text())
                pid = info["pid"]
                print(f"target ready: {info} primary_h={primary_h} "
                      f"requested_cocoa=({cocoa_x}, {cocoa_y})")
                time.sleep(0.5)

                # Diagnostics: where does the window server think the
                # target window is, and can AX see it at all?
                for label, opts in [
                        ("onscreen", Quartz.kCGWindowListOptionOnScreenOnly),
                        ("all", Quartz.kCGWindowListOptionAll)]:
                    wins = Quartz.CGWindowListCopyWindowInfo(
                        opts, Quartz.kCGNullWindowID) or []
                    mine = [{k: w.get(k) for k in (
                        "kCGWindowName", "kCGWindowBounds", "kCGWindowLayer",
                        "kCGWindowIsOnscreen", "kCGWindowOwnerName")}
                        for w in wins if w.get("kCGWindowOwnerPID") == pid]
                    print(f"windowlist[{label}] target windows: {mine}")

                kdl = extract_ui_kdl(vd.bounds)
                print("--- ui kdl (target running) ---\n" + kdl + "\n--------------")
                ax_saw_button = "PressMe" in kdl

                clicked = Path(tmp) / "clicked"
                gx, gy = vx + 300, vy + 250

                def landed():
                    for _ in range(30):
                        if clicked.exists():
                            return True
                        time.sleep(0.1)
                    return False

                def mouse_pair(click_state=False):
                    pt = Quartz.CGPointMake(gx, gy)
                    evs = []
                    for kind in (Quartz.kCGEventLeftMouseDown,
                                 Quartz.kCGEventLeftMouseUp):
                        ev = Quartz.CGEventCreateMouseEvent(
                            None, kind, pt, Quartz.kCGMouseButtonLeft)
                        if click_state:
                            Quartz.CGEventSetIntegerValueField(
                                ev, Quartz.kCGMouseEventClickState, 1)
                        evs.append(ev)
                    return evs

                variants = {}

                # 1. The design as-is: Actions -> CGEventPostToPid.
                actions = Actions(vd.bounds, overlay=holder.get("overlay"))
                actions.window_rects = [(pid, 100, 100, 400, 300)]
                asyncio.run(actions.click(300, 250))
                variants["actions_post_to_pid"] = landed()

                # 2. CGEventPostToPid with clickState set, mouse-move first.
                if not variants["actions_post_to_pid"]:
                    move = Quartz.CGEventCreateMouseEvent(
                        None, Quartz.kCGEventMouseMoved,
                        Quartz.CGPointMake(gx, gy), Quartz.kCGMouseButtonLeft)
                    Quartz.CGEventPostToPid(pid, move)
                    for ev in mouse_pair(click_state=True):
                        Quartz.CGEventPostToPid(pid, ev)
                        time.sleep(0.05)
                    variants["post_to_pid_clickstate"] = landed()

                # 3. HID tap (moves the real cursor; restored afterwards).
                if not any(variants.values()):
                    orig = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
                    Quartz.CGWarpMouseCursorPosition(Quartz.CGPointMake(gx, gy))
                    time.sleep(0.1)
                    for ev in mouse_pair(click_state=True):
                        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
                        time.sleep(0.05)
                    variants["hid_tap"] = landed()
                    Quartz.CGWarpMouseCursorPosition(orig)

                print(f"click variants: {variants}")
                assert any(variants.values()), \
                    f"no click variant reached the button: {variants}"
                return (f"pid={pid} ax_saw_button={ax_saw_button} "
                        f"variants={variants}")
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()

    check("end_to_end_click", end_to_end)

    print("SUMMARY " + json.dumps(
        {name: ok for name, ok, _ in RESULTS}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--target-app":
        target_app_main(sys.argv[2], float(sys.argv[3]), float(sys.argv[4]))
    else:
        raise SystemExit(main())
