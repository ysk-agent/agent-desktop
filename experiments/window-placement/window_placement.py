"""U5: can a real app's window (TextEdit) be placed on the virtual display?

CI experiment for macos-15-intel. Creates the 1280x800@60 virtual display
via desktop.VirtualDesktop, launches TextEdit on a temp file, records its
initial AX / CGWindowList bounds, then attempts placement routes, recording
bounds after each:

  1. AX set kAXPositionAttribute to virtual_origin + (100, 100)
  2. AX set kAXPositionAttribute + kAXSizeAttribute (800x600) together
  3. AppleScript: TextEdit's own `set bounds of window` (app-side
     NSWindow setFrame path; may need Automation permission for TextEdit)
  4. AppleScript: System Events `set position of front window`
     (AX-server path via another process; may need Automation permission
     for System Events, on top of Accessibility)
  5. AX incremental stepping: interpolate the position in 10 steps from
     the start point to the target (tests whether crossing the display
     boundary gradually switches the window's screen association, where
     a single jump is frame-constrained back to the primary screen)

Between routes the window is reset to its initial position via AX, so a
success is attributable to that route rather than to a previous one; the
starting bounds of every route are recorded, so a failed reset (window
stuck on the virtual display) is visible and attribution can be judged.

After the routes, the best route (placed, else closest to target) is
re-applied and we check whether desktop.extract_ui_kdl sees the TextEdit
window and whether capture_jpeg_b64 changed vs the empty display.

A negative result (window refuses to move / snaps back) is a valid,
decision-changing outcome: exact final bounds are printed either way.
Each check prints PASS/FAIL with detail and the script continues past
failures. Exit code is non-zero only if virtual-display creation fails.
TextEdit is quit/killed at the end even on failure.

Usage: uv run python experiments/window-placement/window_placement.py
"""

import base64
import hashlib
import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

RESULTS = []

TARGET_OFFSET = (100, 100)   # from virtual-display origin
TARGET_SIZE = (800, 600)     # for routes that also set size
PLACED_TOLERANCE_PX = 10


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


def fmt(bounds):
    return "None" if bounds is None else (
        f"(x={bounds[0]}, y={bounds[1]}, w={bounds[2]}, h={bounds[3]})")


def main() -> int:
    print(f"platform: {platform.platform()} machine={platform.machine()}")
    print(f"macOS: {platform.mac_ver()[0]} python: {platform.python_version()}")

    if sys.platform != "darwin":
        print("FAIL virtual_display: not macOS; experiment requires a Mac/CI runner")
        print("SUMMARY " + json.dumps({"virtual_display": False}))
        return 1

    import ApplicationServices as AS
    import Quartz
    from Cocoa import (NSApplication, NSApplicationActivationPolicyAccessory,
                       NSRunningApplication, NSScreen, NSWorkspace)

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)

    def ax_const(name, fallback):
        return getattr(AS, name, fallback)

    kAXWindows = ax_const("kAXWindowsAttribute", "AXWindows")
    kAXTitle = ax_const("kAXTitleAttribute", "AXTitle")
    kAXRole = ax_const("kAXRoleAttribute", "AXRole")
    kAXPosition = ax_const("kAXPositionAttribute", "AXPosition")
    kAXSize = ax_const("kAXSizeAttribute", "AXSize")
    kAXMain = ax_const("kAXMainAttribute", "AXMain")
    kAXFocused = ax_const("kAXFocusedAttribute", "AXFocused")

    check("ax_trusted", lambda: f"AXIsProcessTrusted={AS.AXIsProcessTrusted()}")
    if hasattr(Quartz, "CGPreflightScreenCaptureAccess"):
        check("screen_capture_access",
              lambda: "CGPreflightScreenCaptureAccess="
                      f"{Quartz.CGPreflightScreenCaptureAccess()}")

    from desktop import VirtualDesktop, extract_ui_kdl

    holder = {"pid": None, "ax_win": None, "tmpdir": None,
              "initial_bounds": None, "empty_capture": None,
              "routes": [], "pre_existing_pid": None}

    def make_display():
        vd = VirtualDesktop(1280, 800, refresh_rate=60.0)
        holder["vd"] = vd
        assert vd.bounds[2:] == (1280, 800), f"bounds={vd.bounds}"
        main_b = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID())
        screens = [tuple(int(v) for v in (s.frame().origin.x, s.frame().origin.y,
                                          s.frame().size.width,
                                          s.frame().size.height))
                   for s in NSScreen.screens()]
        return (f"display_id={vd.display_id} bounds={vd.bounds} "
                f"active={Quartz.CGDisplayIsActive(vd.display_id)} "
                f"online={Quartz.CGDisplayIsOnline(vd.display_id)} "
                f"main_display_bounds=({int(main_b.origin.x)},"
                f"{int(main_b.origin.y)},{int(main_b.size.width)},"
                f"{int(main_b.size.height)}) ns_screens_cocoa={screens}")

    check("virtual_display", make_display)
    vd = holder.get("vd")
    if vd is None:
        print("SUMMARY: virtual display failed; remaining checks skipped")
        print("SUMMARY " + json.dumps(
            {name: ok for name, ok, _ in RESULTS}, ensure_ascii=False))
        return 1

    vx, vy, vw, vh = vd.bounds
    target_x, target_y = vx + TARGET_OFFSET[0], vy + TARGET_OFFSET[1]
    print(f"virtual bounds={vd.bounds} target_position=({target_x}, {target_y}) "
          f"target_size={TARGET_SIZE}", flush=True)

    # ---- AX / window-list helpers -------------------------------------

    def ax_attr(el, attr):
        err, val = AS.AXUIElementCopyAttributeValue(el, attr, None)
        return val if err == 0 else None

    def ax_bounds(el):
        p, s = ax_attr(el, kAXPosition), ax_attr(el, kAXSize)
        if not p or not s:
            return None
        ok1, pt = AS.AXValueGetValue(p, AS.kAXValueCGPointType, None)
        ok2, sz = AS.AXValueGetValue(s, AS.kAXValueCGSizeType, None)
        if not (ok1 and ok2):
            return None
        return (int(pt.x), int(pt.y), int(sz.width), int(sz.height))

    def cg_windows(pid):
        wins = Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly
            | Quartz.kCGWindowListExcludeDesktopElements,
            Quartz.kCGNullWindowID) or []
        mine = []
        for w in wins:
            if w.get("kCGWindowOwnerPID") != pid:
                continue
            b = w.get("kCGWindowBounds", {})
            mine.append({
                "name": w.get("kCGWindowName"),
                "owner": w.get("kCGWindowOwnerName"),
                "layer": w.get("kCGWindowLayer"),
                "onscreen": bool(w.get("kCGWindowIsOnscreen")),
                "bounds": (int(b.get("X", 0)), int(b.get("Y", 0)),
                           int(b.get("Width", 0)), int(b.get("Height", 0))),
            })
        mine.sort(key=lambda w: w["bounds"][2] * w["bounds"][3], reverse=True)
        return mine

    def cg_primary_bounds(pid):
        for w in cg_windows(pid):
            if w["layer"] == 0 and w["bounds"][2] > 50 and w["bounds"][3] > 50:
                return w["bounds"]
        return None

    def centre_inside_virtual(bounds):
        if bounds is None:
            return False
        cx, cy = bounds[0] + bounds[2] // 2, bounds[1] + bounds[3] // 2
        return vx <= cx < vx + vw and vy <= cy < vy + vh

    def is_placed(bounds):
        return (bounds is not None
                and abs(bounds[0] - target_x) <= PLACED_TOLERANCE_PX
                and abs(bounds[1] - target_y) <= PLACED_TOLERANCE_PX
                and centre_inside_virtual(bounds))

    def distance(bounds):
        if bounds is None:
            return 10 ** 9
        return abs(bounds[0] - target_x) + abs(bounds[1] - target_y)

    def snapshot(label):
        """Record AX + CGWindowList bounds right now; return AX bounds."""
        pid, win = holder["pid"], holder["ax_win"]
        axb = ax_bounds(win) if win is not None else None
        cgb = cg_primary_bounds(pid) if pid else None
        print(f"  [{label}] ax_bounds={fmt(axb)} cg_bounds={fmt(cgb)} "
              f"centre_in_virtual={centre_inside_virtual(axb)} "
              f"placed={is_placed(axb)}", flush=True)
        return axb

    def settled_snapshot(label, settle_s=1.0):
        """Sample soon after a move and again after settling (snap-back)."""
        time.sleep(0.2)
        immediate = snapshot(f"{label} +0.2s")
        time.sleep(max(0.0, settle_s - 0.2))
        settled = snapshot(f"{label} +{settle_s:.1f}s")
        if immediate != settled:
            print(f"  [{label}] bounds changed while settling: "
                  f"{fmt(immediate)} -> {fmt(settled)} (snap-back/adjust)",
                  flush=True)
        return settled

    def make_ax_value(kind, a, b):
        create = getattr(AS, "AXValueCreate", None)
        if create is None:
            raise RuntimeError("AXValueCreate not exposed by ApplicationServices")
        if kind == "point":
            vtype, cg = AS.kAXValueCGPointType, Quartz.CGPointMake(a, b)
        else:
            vtype, cg = AS.kAXValueCGSizeType, Quartz.CGSizeMake(a, b)
        last_err = None
        for arg in (cg, (float(a), float(b))):
            try:
                val = create(vtype, arg)
            except Exception as e:  # noqa: BLE001 - try next arg shape
                last_err = e
                continue
            if isinstance(val, tuple):  # defensive: (value, ...) shapes
                val = next((v for v in val
                            if not isinstance(v, (bool, int))), None)
            if val is not None:
                return val
            last_err = RuntimeError("AXValueCreate returned None")
        raise RuntimeError(f"AXValueCreate({kind}) failed: {last_err}")

    def ax_set(win, attr, value):
        setter = getattr(AS, "AXUIElementSetAttributeValue", None)
        if setter is None:
            raise RuntimeError(
                "AXUIElementSetAttributeValue not exposed by ApplicationServices")
        raw = setter(win, attr, value)
        err = raw if isinstance(raw, int) else 0
        return err, raw

    def ax_set_position(win, x, y):
        return ax_set(win, kAXPosition, make_ax_value("point", x, y))

    def ax_set_size(win, w, h):
        return ax_set(win, kAXSize, make_ax_value("size", w, h))

    def refresh_ax_window():
        """Re-find our TextEdit AX window (marker title preferred)."""
        pid = holder["pid"]
        if not pid:
            return None
        app_ref = AS.AXUIElementCreateApplication(pid)
        if hasattr(AS, "AXUIElementSetMessagingTimeout"):
            try:
                AS.AXUIElementSetMessagingTimeout(app_ref, 5.0)
            except Exception:  # noqa: BLE001 - timeout is best-effort
                pass
        wins = ax_attr(app_ref, kAXWindows) or []
        marker = holder.get("marker", "")
        best, best_area = None, -1
        for w in wins:
            title = str(ax_attr(w, kAXTitle) or "")
            b = ax_bounds(w)
            area = b[2] * b[3] if b else 0
            if marker and marker in title:
                holder["ax_win"] = w
                return w
            if area > best_area:
                best, best_area = w, area
        if best is not None:
            holder["ax_win"] = best
        return holder["ax_win"]

    def find_textedit_pid():
        # NSWorkspace.runningApplications can be a stale snapshot in a
        # process without a running run loop (observed on CI run
        # 51037863556: TextEdit launched, pid never appeared there).
        # Fall back to pgrep and the window list, which are live.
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

    def capture_stats():
        raw = base64.b64decode(vd.capture_jpeg_b64())
        assert raw[:2] == b"\xff\xd8", "not a JPEG"
        return {"bytes": len(raw),
                "sha256_16": hashlib.sha256(raw).hexdigest()[:16],
                "unique_byte_values": len(set(raw))}

    def reset_to_start(label):
        """Move window back to its initial (primary-screen) position via AX."""
        win = refresh_ax_window()
        initial = holder["initial_bounds"]
        if win is None or initial is None:
            print(f"  [{label}] reset skipped: no window/initial bounds")
            return snapshot(f"{label} reset-skipped")
        if centre_inside_virtual(initial):
            rx, ry = 80, 80  # opened on virtual already; reset to primary
        else:
            rx, ry = initial[0], initial[1]
        err, raw = ax_set_position(win, rx, ry)
        print(f"  [{label}] reset AX position -> ({rx}, {ry}) err={err} raw={raw!r}")
        return settled_snapshot(f"{label} after-reset", settle_s=0.8)

    def record_route(name, start_bounds, final_bounds, extra=""):
        placed = is_placed(final_bounds)
        holder["routes"].append({
            "route": name, "start": start_bounds, "final": final_bounds,
            "placed": placed, "distance": distance(final_bounds)})
        detail = (f"start={fmt(start_bounds)} final={fmt(final_bounds)} "
                  f"target=({target_x}, {target_y}) placed={placed} "
                  f"centre_in_virtual={centre_inside_virtual(final_bounds)} "
                  f"{extra}").strip()
        if not placed:
            raise AssertionError(f"window not placed on virtual display: {detail}")
        return detail

    # ---- experiment body (cleanup in finally) --------------------------

    def cleanup_textedit():
        pid = holder["pid"] or find_textedit_pid()
        if not pid:
            return "no TextEdit pid found; nothing to clean up"
        running = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        steps = []
        if running is not None:
            steps.append(f"terminate={bool(running.terminate())}")
            for _ in range(30):
                if running.isTerminated():
                    break
                time.sleep(0.1)
            if not running.isTerminated():
                steps.append(f"forceTerminate={bool(running.forceTerminate())}")
                time.sleep(0.5)
        # Last resort: signals, so a hung TextEdit never leaks past the job.
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            except PermissionError:
                steps.append(f"kill({sig}) permission denied")
                break
            os.kill(pid, sig)
            steps.append(f"sent {sig.name}")
            time.sleep(0.5)
        try:
            os.kill(pid, 0)
            alive = True
        except ProcessLookupError:
            alive = False
        if holder["tmpdir"]:
            shutil.rmtree(holder["tmpdir"], ignore_errors=True)
        detail = f"pid={pid} steps={steps} alive_after={alive}"
        if alive:
            raise AssertionError(f"TextEdit still alive after cleanup: {detail}")
        return detail

    try:
        def capture_empty():
            time.sleep(0.5)  # let the new display settle before baseline
            stats = capture_stats()
            holder["empty_capture"] = stats
            return f"empty_display {stats}"

        check("capture_empty_display", capture_empty)

        def launch_textedit():
            holder["pre_existing_pid"] = find_textedit_pid()
            tmpdir = tempfile.mkdtemp(prefix="agent-desktop-u5-")
            holder["tmpdir"] = tmpdir
            marker = f"agent-desktop-u5-{os.getpid()}"
            holder["marker"] = marker
            doc = Path(tmpdir) / f"{marker}.txt"
            doc.write_text(
                "agent-desktop U5 window-placement experiment\n"
                "This window should be moved onto the virtual display.\n"
                + ("placement marker line\n" * 20), encoding="utf-8")
            proc = subprocess.run(
                ["open", "-a", "TextEdit", str(doc)],
                capture_output=True, text=True, timeout=30)
            print(f"  open -a TextEdit rc={proc.returncode} "
                  f"stdout={proc.stdout.strip()!r} stderr={proc.stderr.strip()!r} "
                  f"pre_existing_pid={holder['pre_existing_pid']}")
            assert proc.returncode == 0, f"open failed rc={proc.returncode}"
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline:
                pid = find_textedit_pid()
                if pid:
                    holder["pid"] = pid
                    win = refresh_ax_window()
                    if win is not None:
                        title = str(ax_attr(win, kAXTitle) or "")
                        if marker in title or time.monotonic() > deadline - 10:
                            break
                time.sleep(0.25)
            assert holder["pid"], "TextEdit pid not found via NSWorkspace"
            assert holder["ax_win"] is not None, "no AX window for TextEdit"
            running = NSRunningApplication.runningApplicationWithProcessIdentifier_(
                holder["pid"])
            if running is not None:
                # No AppleScript yet: route 3/4 Automation-permission state
                # must stay untouched until those routes run.
                running.activateWithOptions_(0)
            time.sleep(0.8)
            refresh_ax_window()
            win = holder["ax_win"]
            title = ax_attr(win, kAXTitle)
            role = ax_attr(win, kAXRole)
            initial = snapshot("initial")
            holder["initial_bounds"] = initial
            print(f"  cg_windows={cg_windows(holder['pid'])}")
            assert initial is not None, "initial AX bounds unavailable"
            return (f"pid={holder['pid']} pre_existing_pid="
                    f"{holder['pre_existing_pid']} title={title!r} role={role!r} "
                    f"initial_ax_bounds={fmt(initial)} "
                    f"initial_centre_in_virtual={centre_inside_virtual(initial)}")

        check("textedit_launch_initial_window", launch_textedit)
        have_window = holder["pid"] is not None and holder["ax_win"] is not None \
            and holder["initial_bounds"] is not None

        if have_window:
            def ax_settable():
                win = refresh_ax_window()
                is_settable = getattr(AS, "AXUIElementIsAttributeSettable", None)
                flags = {}
                for label, attr in (("position", kAXPosition), ("size", kAXSize)):
                    if is_settable is None:
                        flags[label] = "API unavailable"
                        continue
                    try:
                        raw = is_settable(win, attr, None)
                        flags[label] = raw  # (err, bool) in PyObjC shape
                    except Exception as e:  # noqa: BLE001 - record, continue
                        flags[label] = f"{type(e).__name__}: {e}"
                # Make it main/focused first: some apps only honour AX
                # geometry sets on the main window.
                main_err, _ = ax_set(win, kAXMain, True)
                focus_err, _ = ax_set(win, kAXFocused, True)
                return (f"settable={flags} set_main_err={main_err} "
                        f"set_focused_err={focus_err}")

            check("ax_position_size_settable", ax_settable)

            def route1_ax_position():
                start = snapshot("route1 start")
                win = refresh_ax_window()
                err, raw = ax_set_position(win, target_x, target_y)
                print(f"  route1 AX set position -> ({target_x}, {target_y}) "
                      f"err={err} raw={raw!r}")
                final = settled_snapshot("route1")
                return record_route("route1_ax_position", start, final,
                                    extra=f"ax_err={err}")

            check("route1_ax_position", route1_ax_position)
            reset_to_start("route1")

            def route2_ax_position_size():
                start = snapshot("route2 start")
                win = refresh_ax_window()
                # Position and size together (size first, then position,
                # back-to-back with no settle in between).
                size_err, size_raw = ax_set_size(win, *TARGET_SIZE)
                pos_err, pos_raw = ax_set_position(win, target_x, target_y)
                print(f"  route2 AX set size -> {TARGET_SIZE} err={size_err} "
                      f"raw={size_raw!r}; set position -> "
                      f"({target_x}, {target_y}) err={pos_err} raw={pos_raw!r}")
                final = settled_snapshot("route2")
                return record_route(
                    "route2_ax_position_size", start, final,
                    extra=f"size_err={size_err} pos_err={pos_err} "
                          f"size_ok={final is not None and final[2:] == TARGET_SIZE}")

            check("route2_ax_position_size", route2_ax_position_size)
            reset_to_start("route2")

            def run_osascript(label, script):
                try:
                    proc = subprocess.run(
                        ["osascript", "-e", script],
                        capture_output=True, text=True, timeout=10)
                    out, err_text, rc = (proc.stdout.strip(),
                                         proc.stderr.strip(), proc.returncode)
                except subprocess.TimeoutExpired:
                    out, err_text, rc = "", "TIMEOUT after 10s", None
                hint = ""
                if "-1743" in err_text or "Not authorized" in err_text:
                    hint = (" [hint: Automation/TCC permission denied for "
                            "Apple events]")
                elif "-1719" in err_text or "assistive" in err_text.lower():
                    hint = " [hint: Accessibility permission for System Events]"
                print(f"  {label} osascript rc={rc} stdout={out!r} "
                      f"stderr={err_text!r}{hint}")
                return rc, out, err_text

            def route3_applescript_textedit_bounds():
                start = snapshot("route3 start")
                x2, y2 = target_x + TARGET_SIZE[0], target_y + TARGET_SIZE[1]
                marker = holder.get("marker", "")
                script = (
                    'tell application "TextEdit" to set bounds of '
                    f'(first window whose name contains "{marker}") '
                    f'to {{{target_x}, {target_y}, {x2}, {y2}}}')
                rc, _, err_text = run_osascript("route3(marker-window)", script)
                if rc != 0:
                    script = (
                        'tell application "TextEdit" to set bounds of '
                        f'front window to {{{target_x}, {target_y}, {x2}, {y2}}}')
                    rc, _, err_text = run_osascript("route3(front-window)", script)
                final = settled_snapshot("route3")
                return record_route("route3_applescript_textedit_bounds",
                                    start, final,
                                    extra=f"osascript_rc={rc} stderr={err_text!r}")

            check("route3_applescript_textedit_bounds",
                  route3_applescript_textedit_bounds)
            reset_to_start("route3")

            def route4_applescript_system_events():
                start = snapshot("route4 start")
                running = NSRunningApplication.\
                    runningApplicationWithProcessIdentifier_(holder["pid"])
                if running is not None:
                    running.activateWithOptions_(0)
                    time.sleep(0.3)
                script = (
                    'tell application "System Events" to tell process '
                    f'"TextEdit" to set position of front window '
                    f'to {{{target_x}, {target_y}}}')
                rc, _, err_text = run_osascript("route4", script)
                final = settled_snapshot("route4")
                return record_route("route4_applescript_system_events",
                                    start, final,
                                    extra=f"osascript_rc={rc} stderr={err_text!r}")

            check("route4_applescript_system_events",
                  route4_applescript_system_events)
            reset_to_start("route4")

            def route5_ax_incremental():
                start = snapshot("route5 start")
                win = refresh_ax_window()
                assert start is not None, "no start bounds for stepping"
                steps = 10
                trail = []
                for i in range(1, steps + 1):
                    x = round(start[0] + (target_x - start[0]) * i / steps)
                    y = round(start[1] + (target_y - start[1]) * i / steps)
                    err, _ = ax_set_position(win, x, y)
                    time.sleep(0.15)
                    b = ax_bounds(win)
                    trail.append((i, x, y, err, b))
                    print(f"  route5 step {i}/{steps} -> ({x}, {y}) "
                          f"err={err} ax_bounds={fmt(b)}")
                final = settled_snapshot("route5")
                return record_route("route5_ax_incremental", start, final,
                                    extra=f"steps={steps}")

            check("route5_ax_incremental", route5_ax_incremental)

            def best_attempt_reapply():
                routes = holder["routes"]
                assert routes, "no route results recorded"
                best = min(routes, key=lambda r: (not r["placed"],
                                                  r["distance"]))
                holder["best_route"] = best["route"]
                current = snapshot("best-attempt current")
                print(f"  best route so far: {best['route']} "
                      f"placed={best['placed']} final={fmt(best['final'])}")
                if is_placed(current):
                    return (f"already placed via {best['route']}: "
                            f"bounds={fmt(current)}")
                # Re-apply the best route once, leaving the window in the
                # best achievable position for extract/capture below.
                name = best["route"]
                if name == "route1_ax_position":
                    ax_set_position(refresh_ax_window(), target_x, target_y)
                elif name == "route2_ax_position_size":
                    win = refresh_ax_window()
                    ax_set_size(win, *TARGET_SIZE)
                    ax_set_position(win, target_x, target_y)
                elif name == "route3_applescript_textedit_bounds":
                    x2 = target_x + TARGET_SIZE[0]
                    y2 = target_y + TARGET_SIZE[1]
                    run_osascript("best(route3)",
                                  'tell application "TextEdit" to set bounds '
                                  f'of front window to {{{target_x}, '
                                  f'{target_y}, {x2}, {y2}}}')
                elif name == "route4_applescript_system_events":
                    run_osascript("best(route4)",
                                  'tell application "System Events" to tell '
                                  'process "TextEdit" to set position of '
                                  f'front window to {{{target_x}, {target_y}}}')
                elif name == "route5_ax_incremental":
                    win = refresh_ax_window()
                    start = ax_bounds(win) or holder["initial_bounds"]
                    for i in range(1, 11):
                        ax_set_position(
                            win,
                            round(start[0] + (target_x - start[0]) * i / 10),
                            round(start[1] + (target_y - start[1]) * i / 10))
                        time.sleep(0.15)
                final = settled_snapshot("best-attempt reapplied")
                holder["final_bounds"] = final
                detail = (f"best_route={name} final_bounds={fmt(final)} "
                          f"target=({target_x}, {target_y}) "
                          f"placed={is_placed(final)}")
                if not is_placed(final):
                    raise AssertionError(
                        f"best attempt did not place window: {detail}")
                return detail

            check("best_attempt_reapply", best_attempt_reapply)
        else:
            print("  TextEdit window unavailable; placement routes skipped")

        final_bounds = holder.get("final_bounds")
        if final_bounds is None and have_window:
            final_bounds = snapshot("final")
            holder["final_bounds"] = final_bounds
        print(f"FINAL_BOUNDS ax={fmt(final_bounds)} "
              f"cg={fmt(cg_primary_bounds(holder['pid'])) if holder['pid'] else 'None'} "
              f"target=({target_x}, {target_y}) placed={is_placed(final_bounds)} "
              f"centre_in_virtual={centre_inside_virtual(final_bounds)}",
              flush=True)

        def extract_after():
            kdl = extract_ui_kdl(vd.bounds)
            print("--- ui kdl (after best attempt) ---\n" + kdl
                  + "\n----------------------------------")
            pid = holder["pid"]
            saw_pid = pid is not None and f"pid={pid}" in kdl
            saw_marker = holder.get("marker", "") in kdl
            win_lines = [ln for ln in kdl.splitlines() if ln.startswith("win ")]
            detail = (f"saw_textedit_pid={saw_pid} saw_marker_title={saw_marker} "
                      f"win_lines={win_lines} kdl_lines={len(kdl.splitlines())} "
                      f"final_bounds={fmt(holder.get('final_bounds'))} "
                      f"centre_in_virtual="
                      f"{centre_inside_virtual(holder.get('final_bounds'))} "
                      f"(extract filters on window centre inside virtual bounds)")
            if not saw_pid:
                raise AssertionError(f"extract_ui_kdl does not see TextEdit: {detail}")
            return detail

        check("extract_ui_kdl_after_best_attempt", extract_after)

        def capture_after():
            stats = capture_stats()
            repeat = capture_stats()  # stability: clock/menu tick vs real change
            empty = holder["empty_capture"] or {}
            changed = stats["sha256_16"] != empty.get("sha256_16")
            detail = (f"empty={empty} after={stats} after_repeat={repeat} "
                      f"changed_vs_empty={changed} "
                      f"byte_delta={stats['bytes'] - empty.get('bytes', 0)} "
                      f"placed={is_placed(holder.get('final_bounds'))} "
                      f"final_bounds={fmt(holder.get('final_bounds'))}")
            if not changed:
                raise AssertionError(
                    f"capture identical to empty display: {detail}")
            return detail

        check("capture_after_best_attempt", capture_after)
    except Exception as e:  # noqa: BLE001 - cleanup must still run
        RESULTS.append(("unexpected_error", False, f"{type(e).__name__}: {e}"))
        print(f"FAIL unexpected_error: {type(e).__name__}: {e}", flush=True)
        traceback.print_exc(limit=5)
    finally:
        check("cleanup_textedit", cleanup_textedit)

    print("ROUTE_SUMMARY " + json.dumps(
        [{**r, "start": fmt(r["start"]), "final": fmt(r["final"])}
         for r in holder["routes"]], ensure_ascii=False))
    print("SUMMARY " + json.dumps(
        {name: ok for name, ok, _ in RESULTS}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
