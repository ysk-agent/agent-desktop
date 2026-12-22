"""Native-layer verification for macOS (run on a real Mac or CI runner).

Each check reports PASS/FAIL with detail and the script continues past
failures, because on a CI runner some capabilities are permission-gated
(Accessibility, Screen Recording) and the point is to learn which ones.
Exit code is non-zero only if the virtual display itself cannot be
created -- everything else is reported, not fatal.

The end-to-end check spawns a target AppKit app with a button placed on
the virtual display, extracts the UI KDL (which must carry the window's
wid), clicks the button through Actions twice -- centre click via
tree-search AXPress, off-centre click via window-stamped
CGEventPostToPid, cursor unmoved -- and verifies each click landed
by the file the button writes. A second check moves
real TextEdit onto the display via desktop.move_window_to_display and
verifies it in the extracted KDL and the capture size.

Usage: uv run python scripts/native_smoke.py
"""

import asyncio
import base64
import json
import os
import platform
import re
import shutil
import signal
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
                       NSRunningApplication, NSScreen, NSWorkspace)
    import Quartz
    from ApplicationServices import AXIsProcessTrusted

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)

    check("ax_trusted", lambda: f"AXIsProcessTrusted={AXIsProcessTrusted()}")
    if hasattr(Quartz, "CGPreflightScreenCaptureAccess"):
        check("screen_capture_access",
              lambda: f"CGPreflightScreenCaptureAccess={Quartz.CGPreflightScreenCaptureAccess()}")

    from desktop import (MultiCursorOverlay, VirtualDesktop, extract_ui_kdl,
                         move_window_to_display)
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

    def ring_buffer():
        # Start the ring, let it populate, slice, stop cleanly.
        # Ages must be bounded well under the 5 s ring window;
        # observer may legitimately be inactive if no app windows
        # are on the display yet, so it is reported, not asserted.
        ring = vd.start_ring(fps=15.0, ax_interval=0.2)
        try:
            deadline = time.monotonic() + 5.0
            frame = ax = None
            while time.monotonic() < deadline:
                frame = ring.latest_stable_frame()
                ax = ring.latest_ax_kdl()
                if frame and ax and ring.stats()["frames"] >= 3:
                    break
                time.sleep(0.1)
            assert frame and frame[0][:2] == b"\xff\xd8", "no ring frame"
            assert ax and ax[0], "no ring AX KDL"
            assert frame[2] < 2000, f"frame age {frame[2]:.0f}ms"
            assert ax[2] < 2000, f"ax age {ax[2]:.0f}ms"
            stats = ring.stats()
            detail = (f"frames={stats['frames']} "
                      f"frame_bytes={stats['frame_bytes']} "
                      f"frame_age_ms={frame[2]:.1f} "
                      f"ax_snapshots={stats['ax_snapshots']} "
                      f"ax_age_ms={ax[2]:.1f} "
                      f"observer_active={stats['observer_active']} "
                      f"observer_error={stats['observer_error']}")
        finally:
            vd.stop_ring()
        assert not ring.running, "ring threads leaked after stop"
        return detail + " stopped_cleanly=True"

    check("ring_buffer", ring_buffer)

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

                def cursor_pos():
                    loc = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
                    return (loc.x, loc.y)

                # Two routes, both must land with the cursor unmoved:
                # (1) click at the button centre from the element map
                #     -> tree-search AXPress (Tier 0, the Chromium/
                #     Electron route); (2) click on the button but
                #     >24px from its centre -> window-stamped
                #     CGEventPostToPid (Tier 1). No HID fallback is
                #     acceptable here -- it would mask a broken route.
                actions = Actions(vd.bounds, overlay=holder.get("overlay"))
                actions.update_window_map(kdl)
                entries = [e for e in actions.window_rects if e[0] == pid]
                assert entries and entries[0][5] is not None, (
                    f"target wid missing from window map: "
                    f"rects={actions.window_rects}")
                wid = entries[0][5]
                btn = [e for e in actions.element_map
                       if e["pid"] == pid and e["role"] == "btn"]
                assert btn, f"button missing from element map: {actions.element_map}"
                cx, cy = btn[0]["x"], btn[0]["y"]

                def click_and_wait(x, y, want_count):
                    asyncio.run(actions.click(x, y))
                    for _ in range(30):
                        if clicked.exists() and int(
                                clicked.read_text(encoding="utf-8")) >= want_count:
                            return True
                        time.sleep(0.1)
                    return False

                cursor_before = cursor_pos()
                landed = click_and_wait(cx, cy, 1)
                route_tree = actions.last_click_route
                print(f"tree click route={route_tree} wid={wid} "
                      f"landed={landed} at=({cx},{cy})")
                assert landed, "tree AXPress click did not reach the button"
                assert route_tree == "axpress-tree", f"route={route_tree}"

                landed = click_and_wait(cx + 40, cy, 2)
                route_stamped = actions.last_click_route
                cursor_after = cursor_pos()
                print(f"stamped click route={route_stamped} wid={wid} "
                      f"landed={landed} cursor {cursor_before} -> "
                      f"{cursor_after}")
                assert landed, "stamped click did not reach the button"
                assert route_stamped == "stamped_post_to_pid", (
                    f"route={route_stamped}")
                assert (abs(cursor_after[0] - cursor_before[0]) <= 2
                        and abs(cursor_after[1] - cursor_before[1]) <= 2), (
                    f"cursor moved {cursor_before} -> {cursor_after}")
                return (f"pid={pid} wid={wid} routes={route_tree}+{route_stamped} "
                        f"ax_saw_button={ax_saw_button} "
                        f"cursor={cursor_before}->{cursor_after}")
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()

    check("end_to_end_click", end_to_end)

    def find_textedit_pid():
        # U5 pattern: NSWorkspace can be a stale snapshot without a
        # run loop; pgrep and the window list are live fallbacks.
        for running in NSWorkspace.sharedWorkspace().runningApplications():
            if str(running.bundleIdentifier() or "") == "com.apple.TextEdit":
                return int(running.processIdentifier())
        proc = subprocess.run(["pgrep", "-x", "TextEdit"],
                              capture_output=True, text=True, timeout=10)
        pids = [int(p) for p in proc.stdout.split() if p.strip().isdigit()]
        if pids:
            return pids[0]
        wins = Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionAll, Quartz.kCGNullWindowID) or []
        for w in wins:
            if w.get("kCGWindowOwnerName") == "TextEdit":
                return int(w["kCGWindowOwnerPID"])
        return None

    def terminate_textedit(pid):
        if not pid:
            return "no pid"
        steps = []
        running = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        if running is not None:
            steps.append(f"terminate={bool(running.terminate())}")
            for _ in range(30):
                if running.isTerminated():
                    break
                time.sleep(0.1)
            if not running.isTerminated():
                steps.append(f"forceTerminate={bool(running.forceTerminate())}")
                time.sleep(0.5)
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            os.kill(pid, sig)
            steps.append(f"sent {sig.name}")
            time.sleep(0.5)
        return f"pid={pid} steps={steps}"

    def textedit_move():
        # U5 pattern: open TextEdit on a marker file, move it onto
        # the virtual display with the AX position helper, then see
        # it in extract_ui_kdl (with wid) and in the capture size.
        capture_before = len(base64.b64decode(vd.capture_jpeg_b64()))
        tmpdir = tempfile.mkdtemp(prefix="agent-desktop-smoke-")
        pid = None
        try:
            marker = f"agent-desktop-smoke-{os.getpid()}"
            doc = Path(tmpdir) / f"{marker}.txt"
            doc.write_text(
                "agent-desktop native smoke window-placement check\n"
                + ("placement marker line\n" * 20), encoding="utf-8")
            proc = subprocess.run(["open", "-a", "TextEdit", str(doc)],
                                  capture_output=True, text=True, timeout=30)
            print(f"open -a TextEdit rc={proc.returncode} "
                  f"stderr={proc.stderr.strip()!r}")
            assert proc.returncode == 0, f"open failed rc={proc.returncode}"
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline and pid is None:
                pid = find_textedit_pid()
                if pid is None:
                    time.sleep(0.5)
            assert pid, "TextEdit pid not found (NSWorkspace/pgrep/window list)"

            # The AX window can lag the process; retry the move.
            moved = None
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                try:
                    moved = move_window_to_display(
                        "TextEdit", 100, 100, display_bounds=vd.bounds)
                    break
                except RuntimeError:
                    time.sleep(0.5)
            assert moved, "move_window_to_display never succeeded"
            moved_pid, global_pos = moved
            assert moved_pid == pid, f"moved pid {moved_pid} != {pid}"

            # The document window can lag the process (the first AX
            # window may not be it), so re-issue the move while polling
            # extraction instead of assuming one move settled it.
            win_line = None
            kdl = ""
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                time.sleep(0.5)  # settle / snap-back window (U5)
                kdl = extract_ui_kdl(vd.bounds)
                win_line = next(
                    (line for line in kdl.splitlines()
                     if line.startswith("win ") and f"pid={pid}" in line), None)
                if win_line:
                    break
                try:
                    move_window_to_display(
                        "TextEdit", 100, 100, display_bounds=vd.bounds)
                except RuntimeError:
                    pass
            print("--- ui kdl (TextEdit moved) ---\n" + kdl
                  + "\n--------------")
            if not win_line:
                wins = Quartz.CGWindowListCopyWindowInfo(
                    Quartz.kCGWindowListOptionAll,
                    Quartz.kCGNullWindowID) or []
                print("TextEdit windows (all): " + str([
                    {k: w.get(k) for k in ("kCGWindowName", "kCGWindowBounds",
                                           "kCGWindowIsOnscreen")}
                    for w in wins if w.get("kCGWindowOwnerPID") == pid]))
            assert win_line, f"TextEdit pid={pid} not in extracted KDL"
            props = dict(re.findall(r"(\w+)=(-?\d+)", win_line))
            assert "wid" in props, f"wid missing from win line: {win_line}"
            assert abs(int(props["x"]) - 100) <= 10, win_line
            assert abs(int(props["y"]) - 100) <= 10, win_line

            capture_after = len(base64.b64decode(vd.capture_jpeg_b64()))
            assert capture_after != capture_before, (
                f"capture size unchanged: {capture_before} bytes")
            return (f"pid={pid} global_pos={global_pos} win={win_line.strip()} "
                    f"capture_bytes {capture_before}->{capture_after}")
        finally:
            print(f"textedit cleanup: {terminate_textedit(pid or find_textedit_pid())}")
            shutil.rmtree(tmpdir, ignore_errors=True)

    check("textedit_move_to_display", textedit_move)

    print("SUMMARY " + json.dumps(
        {name: ok for name, ok, _ in RESULTS}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--target-app":
        target_app_main(sys.argv[2], float(sys.argv[3]), float(sys.argv[4]))
    else:
        raise SystemExit(main())
