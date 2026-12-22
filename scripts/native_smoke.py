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

    class Handler(NSObject):
        def clicked_(self, sender):
            (work / "clicked").write_text("clicked", encoding="utf-8")

        def timeout_(self, timer):
            NSApplication.sharedApplication().terminate_(None)

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    handler = Handler.alloc().init()

    window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        Quartz.CGRectMake(cocoa_x, cocoa_y, 400, 300),
        NSWindowStyleMaskTitled, NSBackingStoreBuffered, False)
    window.setTitle_("agent-desktop target")
    button = NSButton.alloc().initWithFrame_(Quartz.CGRectMake(150, 130, 100, 40))
    button.setTitle_("PressMe")
    button.setTarget_(handler)
    button.setAction_("clicked:")
    window.contentView().addSubview_(button)
    window.orderFrontRegardless()
    app.activateIgnoringOtherApps_(True)

    NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
        20.0, handler, "timeout:", None, False)
    (work / "ready").write_text(str(os.getpid()), encoding="utf-8")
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
        vd = VirtualDesktop(1280, 800, refresh_rate=5.0)
        holder["vd"] = vd
        active = Quartz.CGGetActiveDisplayList(16, None, None)
        return (f"display_id={vd.display_id} bounds={vd.bounds} "
                f"active={Quartz.CGDisplayIsActive(vd.display_id)} "
                f"online={Quartz.CGDisplayIsOnline(vd.display_id)} "
                f"active_displays={active[1] if isinstance(active, tuple) else active}")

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
                pid = int(ready.read_text())
                time.sleep(0.5)

                kdl = extract_ui_kdl(vd.bounds)
                print("--- ui kdl (target running) ---\n" + kdl + "\n--------------")
                ax_saw_button = "PressMe" in kdl

                actions = Actions(vd.bounds, overlay=holder.get("overlay"))
                actions.window_rects = [(pid, 100, 100, 400, 300)]
                asyncio.run(actions.click(300, 250))

                clicked = Path(tmp) / "clicked"
                for _ in range(50):
                    if clicked.exists():
                        break
                    time.sleep(0.1)
                assert clicked.exists(), "click did not reach the target button"
                return f"pid={pid} ax_saw_button={ax_saw_button} click_landed=True"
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
