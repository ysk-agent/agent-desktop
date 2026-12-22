"""Chromium/Electron delivery test for the three-tier click.

Tier 1 window-stamped CGEventPostToPid is proven on a native AppKit
target; this measures whether it reaches Chromium (and Electron, if
its binary is provided), plus AXPress (tier 2), HID tap (tier 3) and
keyboard post-to-pid. A route failing is a measured result, not a
setup failure: exit code is non-zero only if no browser window can be
placed on the virtual display at all.

State readback: the test page encodes `c=<clicks> v=<input>` in
document.title, which extract_ui_kdl surfaces as the win title, so
landing is verified through the same AX path the agent uses.
"""

import argparse
import asyncio
import glob
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

HERE = Path(__file__).resolve().parent
PAGE = HERE / "page.html"
N = 5


def find_chromium():
    env = os.environ.get("CHROMIUM_BIN")
    if env and Path(env).exists():
        return env
    pats = [
        str(Path.home() / "Library/Caches/ms-playwright/chromium-*/**/Contents/MacOS/*"),
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ]
    for pat in pats:
        for hit in sorted(glob.glob(pat, recursive=True)):
            name = Path(hit).name
            if "Helper" in name or "Crashpad" in name:
                continue
            if os.access(hit, os.X_OK) and Path(hit).is_file():
                return hit
    return None


STATE_RE = re.compile(r"c=(\d+) d=(\d+) u=(\d+) m=(\d+) v=([^\"]*)")


def _state_from_title(title):
    m = STATE_RE.search(title or "")
    if not m:
        return None
    # Chrome appends " - Google Chrome..." to the AX window title.
    return {"c": int(m.group(1)), "d": int(m.group(2)),
            "u": int(m.group(3)), "m": int(m.group(4)),
            "v": m.group(5).split(" - ")[0].strip()}


def parse_state(kdl, pid):
    """State dict from the win title of pid, or None."""
    for line in kdl.splitlines():
        if line.startswith("win ") and f"pid={pid}" in line:
            return _state_from_title(line)
    return None


def find_element(kdl, role, label_part):
    for line in kdl.splitlines():
        s = line.strip()
        if s.startswith(role + " ") and label_part in s:
            m = re.search(r"x=(-?\d+) y=(-?\d+)", s)
            if m:
                return int(m.group(1)), int(m.group(2))
    return None


def find_page_input(kdl):
    """Lowest input element: the page input sits below the omnibox,
    which is also an AX input and comes first in the tree (run
    51055394719 typed into the omnibox and its dropdown then covered
    the button)."""
    best = None
    for line in kdl.splitlines():
        s = line.strip()
        if s.startswith("input "):
            m = re.search(r"x=(-?\d+) y=(-?\d+)", s)
            if m and (best is None or int(m.group(2)) > best[1]):
                best = (int(m.group(1)), int(m.group(2)))
    return best


def cdp_state(port):
    """Ground-truth page title via DevTools HTTP /json/list."""
    if not port:
        return None
    try:
        import httpx
        r = httpx.get(f"http://127.0.0.1:{port}/json/list", timeout=2.0)
        for entry in r.json():
            state = _state_from_title(entry.get("title", ""))
            if state:
                return state
    except Exception:  # noqa: BLE001 - diagnostic only
        return None
    return None


class Target:
    def __init__(self, vd, label):
        self.vd = vd
        self.label = label
        self.proc = None
        self.pid = None
        self.cdp_port = None
        self.tmp = tempfile.mkdtemp(prefix=f"chromium-click-{label}-")

    def launch_chromium(self, binary, force_ax):
        vx, vy, _, _ = self.vd.bounds
        args = [
            binary,
            f"--user-data-dir={self.tmp}/profile",
            "--no-first-run", "--no-default-browser-check",
            "--disable-extensions", "--disable-background-networking",
            "--window-size=900,650",
            "--remote-debugging-port=19222",
            f"--window-position={vx + 50},{vy + 50}",
        ]
        if force_ax:
            args.append("--force-renderer-accessibility")
        args.append(PAGE.as_uri())
        self.proc = subprocess.Popen(
            args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.pid = self.proc.pid
        self.cdp_port = 19222

    def launch_electron(self, binary):
        vx, vy, _, _ = self.vd.bounds
        env = dict(os.environ, WIN_X=str(vx + 50), WIN_Y=str(vy + 50))
        self.proc = subprocess.Popen(
            [binary, str(HERE / "electron-app"), "--no-sandbox",
             "--remote-debugging-port=19223"],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.pid = self.proc.pid
        self.cdp_port = 19223

    def stop(self):
        if self.proc:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            self.proc = None
        shutil.rmtree(self.tmp, ignore_errors=True)


def wait_window(vd, pid, timeout=30.0):
    """Poll extraction until pid's window is on the display; return KDL."""
    from desktop import extract_ui_kdl, move_window_to_display
    deadline = time.monotonic() + timeout
    moved = False
    kdl = ""
    while time.monotonic() < deadline:
        kdl = extract_ui_kdl(vd.bounds)
        for line in kdl.splitlines():
            if line.startswith("win ") and f"pid={pid}" in line:
                return kdl
        if not moved:
            try:
                move_window_to_display(pid, 50, 50, display_bounds=vd.bounds)
                moved = True
            except Exception as e:  # noqa: BLE001 - window may lag process
                print(f"  move retry: {e}", flush=True)
        time.sleep(0.5)
    print("--- last kdl ---\n" + kdl + "\n----------------", flush=True)
    return None


def wait_state(vd, pid, want_count=None, want_value=None, timeout=3.0,
               cdp_port=None):
    """Poll AX title and CDP title; either reaching the wanted state
    counts, so delivery is not confused with AX title staleness."""
    from desktop import extract_ui_kdl
    t0 = time.monotonic()
    deadline = t0 + timeout
    state = None
    while time.monotonic() < deadline:
        ax = parse_state(extract_ui_kdl(vd.bounds), pid)
        cdp = cdp_state(cdp_port)
        state = cdp or ax
        for cand in (ax, cdp):
            if cand is not None:
                if (want_count is None or cand["c"] >= want_count) and \
                   (want_value is None or cand["v"] == want_value):
                    return cand, (time.monotonic() - t0) * 1000
        time.sleep(0.05)
    return state, (time.monotonic() - t0) * 1000


def cursor_pos():
    import Quartz
    loc = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
    return (round(loc.x, 1), round(loc.y, 1))


def frontmost_pid():
    from Cocoa import NSWorkspace
    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    return int(app.processIdentifier()) if app else None


async def run_routes(vd, target, kdl):
    """Keyboard + three click tiers, n=N each. Returns result dict."""
    import Quartz
    from actions import Actions
    from desktop import extract_ui_kdl

    pid = target.pid
    btn = find_element(kdl, "btn", "PressMe")
    inp = find_page_input(kdl)
    win = None
    for line in kdl.splitlines():
        if line.startswith("win ") and f"pid={pid}" in line:
            m = re.search(r"x=(-?\d+) y=(-?\d+) w=(\d+) h=(\d+)", line)
            wid = re.search(r"wid=(\d+)", line)
            win = {"x": int(m.group(1)), "y": int(m.group(2)),
                   "w": int(m.group(3)), "h": int(m.group(4)),
                   "wid": int(wid.group(1)) if wid else None,
                   "line": line.strip()}
    print(f"[{target.label}] win={win} btn_ax={btn} input_ax={inp}", flush=True)
    print("--- ui kdl ---\n" + kdl + "\n--------------", flush=True)
    # Fallback coordinates: the button is 760x260 at viewport (20,20),
    # input at (20,320); browser chrome adds roughly 80-120px on top.
    btn_xy = btn or (win["x"] + 200, win["y"] + 230)
    inp_xy = inp or (win["x"] + 200, win["y"] + 450)
    result = {"win": win, "btn_xy": btn_xy, "input_xy": inp_xy,
              "btn_from_ax": btn is not None, "input_from_ax": inp is not None}

    def fresh_actions(strip_wid=False, force_hid=False):
        a = Actions(vd.bounds)
        a.update_window_map(extract_ui_kdl(vd.bounds))
        if strip_wid:
            a.window_rects = [(*e[:5], None) for e in a.window_rects]
        if force_hid:
            a._try_ax_press = lambda *args: False
        return a

    state, _ = wait_state(vd, pid, timeout=5.0, cdp_port=target.cdp_port)
    result["initial_state"] = state
    count = state["c"] if state else 0

    # --- keyboard: focus input via HID click (setup), then type ---
    a = fresh_actions(strip_wid=True, force_hid=True)
    await a.click(*inp_xy)
    time.sleep(0.5)
    a.last_pid = pid
    front_before = frontmost_pid()
    await a.type("abc123")
    state, lat = wait_state(vd, pid, want_value="abc123", timeout=3.0, cdp_port=target.cdp_port)
    result["keyboard"] = {
        "ok": bool(state and state["v"] == "abc123"),
        "state": state, "latency_ms": round(lat, 1),
        "frontmost_before_type": front_before,
        "browser_frontmost": front_before == pid,
    }
    print(f"[{target.label}] keyboard: {result['keyboard']}", flush=True)

    # Deactivate the browser so tier 1/2 background delivery is what
    # is measured: activate Finder, record frontmost.
    subprocess.run(["open", "-a", "Finder"], capture_output=True, timeout=15)
    try:
        from Cocoa import NSRunningApplication
        for running in NSRunningApplication.runningApplicationsWithBundleIdentifier_(
                "com.apple.finder"):
            running.activateWithOptions_(1 << 1)  # NSApplicationActivateIgnoringOtherApps
    except Exception:  # noqa: BLE001
        pass
    time.sleep(1.0)
    result["frontmost_after_finder"] = frontmost_pid()
    result["browser_frontmost_after_finder"] = \
        result["frontmost_after_finder"] == pid

    # --- diagnostics: direct AXPress on the tree element, and a
    # slow HID sequence (150ms gaps) -- separates "route does not
    # reach Chromium" from "coordinates/page not responding".
    diag = {}
    try:
        import ApplicationServices as AS
        app_ref = AS.AXUIElementCreateApplication(pid)
        stack = [app_ref]
        seen = 0
        press_result = "element not found"
        while stack and seen < 400:
            el = stack.pop()
            seen += 1
            err, title = AS.AXUIElementCopyAttributeValue(el, "AXTitle", None)
            err_r, role = AS.AXUIElementCopyAttributeValue(el, "AXRole", None)
            if str(title) == "PressMe" and str(role) == "AXButton":
                err_a, names = AS.AXUIElementCopyActionNames(el, None)
                press_result = {
                    "actions": [str(n) for n in (names or [])],
                    "perform_err": int(AS.AXUIElementPerformAction(el, "AXPress")),
                }
                break
            err_c, children = AS.AXUIElementCopyAttributeValue(
                el, "AXChildren", None)
            if err_c == 0 and children:
                stack.extend(list(children))
        diag["direct_axpress"] = press_result
        diag["ax_elements_walked"] = seen
    except Exception as e:  # noqa: BLE001
        diag["direct_axpress"] = f"{type(e).__name__}: {e}"
    state, _ = wait_state(vd, pid, want_count=count + 1, timeout=2.0,
                          cdp_port=target.cdp_port)
    diag["direct_axpress_landed"] = bool(state and state["c"] >= count + 1)
    if diag["direct_axpress_landed"]:
        count = state["c"]
    diag["state_after_axpress"] = state
    # Repeat direct AXPress to n=5 total.
    press_ok = 1 if diag["direct_axpress_landed"] else 0
    for _ in range(4):
        try:
            import ApplicationServices as AS
            app_ref = AS.AXUIElementCreateApplication(pid)
            stack, el_found = [app_ref], None
            seen = 0
            while stack and seen < 600:
                el = stack.pop(); seen += 1
                _, title = AS.AXUIElementCopyAttributeValue(el, "AXTitle", None)
                _, role = AS.AXUIElementCopyAttributeValue(el, "AXRole", None)
                if str(title) == "PressMe" and str(role) == "AXButton":
                    el_found = el; break
                err_c, children = AS.AXUIElementCopyAttributeValue(el, "AXChildren", None)
                if err_c == 0 and children:
                    stack.extend(list(children))
            if el_found is not None:
                AS.AXUIElementPerformAction(el_found, "AXPress")
        except Exception:  # noqa: BLE001
            pass
        state, _ = wait_state(vd, pid, want_count=count + 1, timeout=2.0,
                              cdp_port=target.cdp_port)
        if state and state["c"] >= count + 1:
            press_ok += 1
            count = state["c"]
    diag["direct_axpress_success"] = f"{press_ok}/5"
    # What does hit-testing at the button point return?
    try:
        import ApplicationServices as AS
        system = AS.AXUIElementCreateSystemWide()
        err, el = AS.AXUIElementCopyElementAtPosition(
            system, float(vd.bounds[0] + btn_xy[0]),
            float(vd.bounds[1] + btn_xy[1]), None)
        chain = []
        for _ in range(6):
            if el is None:
                break
            _, role = AS.AXUIElementCopyAttributeValue(el, "AXRole", None)
            _, title = AS.AXUIElementCopyAttributeValue(el, "AXTitle", None)
            err_a, names = AS.AXUIElementCopyActionNames(el, None)
            chain.append({"role": str(role), "title": str(title),
                          "actions": [str(n) for n in (names or [])]})
            err_p, el = AS.AXUIElementCopyAttributeValue(el, "AXParent", None)
            if err_p != 0:
                break
        diag["hit_test_chain"] = {"err": int(err), "chain": chain}
    except Exception as e:  # noqa: BLE001
        diag["hit_test_chain"] = f"{type(e).__name__}: {e}"

    gx, gy = vd.bounds[0] + btn_xy[0], vd.bounds[1] + btn_xy[1]
    orig = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
    Quartz.CGWarpMouseCursorPosition(Quartz.CGPointMake(gx, gy))
    time.sleep(0.2)
    for kind in (Quartz.kCGEventMouseMoved, Quartz.kCGEventLeftMouseDown,
                 Quartz.kCGEventLeftMouseUp):
        ev = Quartz.CGEventCreateMouseEvent(
            None, kind, Quartz.CGPointMake(gx, gy), Quartz.kCGMouseButtonLeft)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        time.sleep(0.15)
    Quartz.CGWarpMouseCursorPosition(orig)
    state, _ = wait_state(vd, pid, want_count=count + 1, timeout=2.0,
                          cdp_port=target.cdp_port)
    diag["slow_hid_landed"] = bool(state and state["c"] >= count + 1)
    if diag["slow_hid_landed"]:
        count = state["c"]
    diag["state_after_slow_hid"] = state
    diag["capture_jpeg_bytes"] = len(vd.capture_jpeg_bytes())
    result["diagnostics"] = diag
    print(f"[{target.label}] diagnostics: {diag}", flush=True)

    tiers = [
        ("tier1_stamped", {}),
        ("tier2_axpress", {"strip_wid": True}),
        ("tier3_hid", {"strip_wid": True, "force_hid": True}),
    ]
    for name, kw in tiers:
        runs = []
        for i in range(N):
            # Park the cursor far from the button; tier 1/2 must not move it.
            Quartz.CGWarpMouseCursorPosition(Quartz.CGPointMake(10, 10))
            time.sleep(0.1)
            cur_before = cursor_pos()
            front_before = frontmost_pid()
            a = fresh_actions(**kw)
            t0 = time.monotonic()
            await a.click(*btn_xy)
            click_ms = (time.monotonic() - t0) * 1000
            state, lat = wait_state(vd, pid, want_count=count + 1, timeout=2.5, cdp_port=target.cdp_port)
            landed = bool(state and state["c"] >= count + 1)
            if landed:
                count = state["c"]
            runs.append({
                "landed": landed, "route": a.last_click_route,
                "click_ms": round(click_ms, 1),
                "observe_ms": round(lat, 1),
                "cursor_before": cur_before, "cursor_after": cursor_pos(),
                "frontmost_before": front_before,
                "frontmost_after": frontmost_pid(),
                "state": state,
            })
            print(f"[{target.label}] {name} #{i + 1}: {runs[-1]}", flush=True)
            time.sleep(0.3)
        ok = [r for r in runs if r["landed"]]
        result[name] = {
            "success": f"{len(ok)}/{N}",
            "routes": sorted({str(r["route"]) for r in runs}),
            "observe_ms_median": (round(statistics.median(
                [r["observe_ms"] for r in ok]), 1) if ok else None),
            "cursor_moved": any(
                abs(r["cursor_after"][0] - r["cursor_before"][0]) > 2 or
                abs(r["cursor_after"][1] - r["cursor_before"][1]) > 2
                for r in runs),
            "browser_became_frontmost": any(
                r["frontmost_after"] == pid and r["frontmost_before"] != pid
                for r in runs),
            "runs": runs,
        }
    result["final_count"] = count
    return result


async def amain():
    ap = argparse.ArgumentParser()
    ap.add_argument("--electron-bin", default=os.environ.get("ELECTRON_BIN"))
    args = ap.parse_args()

    from Cocoa import NSApplication, NSApplicationActivationPolicyAccessory
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)

    from desktop import VirtualDesktop, extract_ui_kdl
    vd = VirtualDesktop(1280, 800, refresh_rate=60.0)
    print(f"virtual display bounds={vd.bounds}", flush=True)
    summary = {"bounds": vd.bounds}

    binary = find_chromium()
    print(f"chromium binary: {binary}", flush=True)
    summary["chromium_binary"] = binary
    if not binary:
        print("SUMMARY " + json.dumps(summary, default=str))
        return 1
    ver = subprocess.run([binary, "--version"], capture_output=True,
                         text=True, timeout=15)
    summary["chromium_version"] = (ver.stdout or ver.stderr).strip()
    print(f"chromium version: {summary['chromium_version']}", flush=True)

    # AX exposure without the accessibility flag.
    t = Target(vd, "chromium-noax")
    try:
        t.launch_chromium(binary, force_ax=False)
        kdl = wait_window(vd, t.pid)
        if kdl:
            summary["ax_without_flag"] = {
                "btn_exposed": find_element(kdl, "btn", "PressMe") is not None,
                "input_exposed": find_page_input(kdl) is not None,
                "lines": len(kdl.splitlines()),
            }
            print(f"ax_without_flag: {summary['ax_without_flag']}", flush=True)
            print("--- kdl (no flag) ---\n" + kdl + "\n---------------------",
                  flush=True)
        else:
            summary["ax_without_flag"] = {"window_found": False}
    finally:
        t.stop()
    time.sleep(1.0)

    # Full route test with the flag.
    t = Target(vd, "chromium")
    try:
        t.launch_chromium(binary, force_ax=True)
        kdl = wait_window(vd, t.pid)
        if not kdl:
            summary["chromium"] = {"window_found": False}
            print("SUMMARY " + json.dumps(summary, default=str))
            return 1
        # Let the page finish loading / AX tree settle.
        wait_state(vd, t.pid, timeout=10.0, cdp_port=t.cdp_port)
        kdl = extract_ui_kdl(vd.bounds)
        summary["chromium"] = await run_routes(vd, t, kdl)
    finally:
        t.stop()
    time.sleep(1.0)

    # Control: same browser on the PRIMARY display. Separates
    # "Chromium ignores synthetic mouse" from "virtual display".
    try:
        from Cocoa import NSScreen
        pf = NSScreen.screens()[0].frame()
        primary_bounds = (0, 0, int(pf.size.width), int(pf.size.height))
        t = Target(vd, "chromium-primary")
        try:
            vx, vy = vd.bounds[0], vd.bounds[1]
            # Launch at primary coordinates by temporarily faking bounds.
            class FakeVD:
                bounds = (-50, -50, 1280, 800)
                def capture_jpeg_bytes(self):
                    return vd.capture_jpeg_bytes()
            t.vd = FakeVD()
            t.launch_chromium(binary, force_ax=True)
            t.vd = vd
            # Wait for window in primary-bounds extraction.
            deadline = time.monotonic() + 30
            kdl = None
            while time.monotonic() < deadline:
                cand = extract_ui_kdl(primary_bounds)
                if any(l.startswith("win ") and f"pid={t.pid}" in l
                       for l in cand.splitlines()):
                    kdl = cand
                    break
                time.sleep(0.5)
            if kdl:
                wait_state(vd, t.pid, timeout=10.0, cdp_port=t.cdp_port)
                kdl = extract_ui_kdl(primary_bounds)
                class PrimaryVD:
                    bounds = primary_bounds
                    def capture_jpeg_bytes(self):
                        return vd.capture_jpeg_bytes()
                summary["chromium_primary"] = await run_routes(
                    PrimaryVD(), t, kdl)
            else:
                summary["chromium_primary"] = {"window_found": False}
        finally:
            t.stop()
    except Exception as e:  # noqa: BLE001
        summary["chromium_primary"] = {"error": f"{type(e).__name__}: {e}"}
    time.sleep(1.0)

    # Electron, if provided.
    if args.electron_bin and Path(args.electron_bin).exists():
        t = Target(vd, "electron")
        try:
            t.launch_electron(args.electron_bin)
            kdl = wait_window(vd, t.pid)
            if kdl:
                wait_state(vd, t.pid, timeout=10.0, cdp_port=t.cdp_port)
                kdl = extract_ui_kdl(vd.bounds)
                summary["electron"] = await run_routes(vd, t, kdl)
            else:
                summary["electron"] = {"window_found": False}
        finally:
            t.stop()
    else:
        summary["electron"] = {"tested": False,
                               "reason": "electron binary not provided"}

    print("SUMMARY " + json.dumps(summary, default=str), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(amain()))
