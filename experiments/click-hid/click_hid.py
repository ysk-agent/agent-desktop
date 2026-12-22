"""U3: HID-tap click cost and contention (macOS CI experiment).

Question: what does warp + HID post + restore cost in latency and
cursor-displacement window, and what breaks if the user (or another
agent) moves the mouse mid-click?

Verified inputs (REPORT.md, macos-15-intel): virtual display
1280x800@60 via desktop.VirtualDesktop (bounds asserted);
CGEventPostToPid mouse does not land; HID tap (warp +
CGEventPost(kCGHIDEventTap) + restore) does; the target window needs
a constrainFrameRect:toScreen: override to sit on the virtual display
(reused from scripts/native_smoke.py).

Measurements:
  1. Posting latency of warp+down+up+restore itself, >=50 clicks
     (median/p95/max), for the tight (no-sleep) variant and, if tight
     clicks do not land, for the smallest settle variant that does.
     A no-warp HID probe is included: if synthetic event location
     alone suffices, cursor displacement is zero and the whole
     contention question changes.
  2. Landing latency: posting start -> button action timestamp in
     the target process (time.monotonic is system-wide on macOS;
     the ready-line clock offset is printed as a sanity check), plus
     parent-side receive time as a fallback.
  3. Cursor displacement window: warp-to-restore duration per click,
     a polling sampler thread (CGEventGetLocation) during rapid
     clicks, a slowed-warp control proving the sampler can see
     displacement, and restore accuracy (final vs origin).
  4. Contention: warp away between mouse-down and mouse-up (up posted
     at the away point / at the button / after warping back), an
     interleaved second-agent click between down and up, and rapid
     back-to-back alternating clicks on two buttons (throughput).

Target app: two NSButtons (A, B) recording action counts to a state
file and JSON lines on stdout; a local event monitor records
down/dragged/up locations so a contention trial can be classified as
landed / drag-out miss / wrong button, not just counted.

Every check prints PASS/FAIL with measured numbers and the script
continues past failures. Exit code is non-zero only on setup failure
(virtual display, target app, geometry, origin warp).

Usage: uv run python experiments/click-hid/click_hid.py
"""

import json
import math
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


def stats_ms(values_s):
    """Median/p95/max etc. of second-values, reported in ms."""
    if not values_s:
        return "n=0"
    v = sorted(x * 1000.0 for x in values_s)
    n = len(v)
    median = v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2
    p95 = v[min(n - 1, math.ceil(0.95 * n) - 1)]
    return (f"n={n} median={median:.3f}ms p95={p95:.3f}ms "
            f"max={v[-1]:.3f}ms min={v[0]:.3f}ms mean={sum(v)/n:.3f}ms")


def median_ms(values_s):
    if not values_s:
        return float("inf")
    v = sorted(values_s)
    n = len(v)
    return (v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2) * 1000.0


# ---------------------------------------------------------------- target app

def target_app_main(workdir: str, cocoa_x: float, cocoa_y: float) -> None:
    """Child process: window with buttons A and B on the virtual display.

    Emits JSON lines on stdout (ready / action / mouse) with
    time.monotonic timestamps, and maintains state.json with counts.
    """
    from Cocoa import (NSApplication, NSApplicationActivationPolicyAccessory,
                       NSBackingStoreBuffered, NSButton, NSEvent,
                       NSEventMaskLeftMouseDown, NSEventMaskLeftMouseDragged,
                       NSEventMaskLeftMouseUp, NSObject, NSScreen, NSTimer,
                       NSWindow, NSWindowStyleMaskTitled)
    import Quartz

    work = Path(workdir)
    counts = {"A": 0, "B": 0}
    primary_h = NSScreen.screens()[0].frame().size.height

    def emit(obj):
        obj["t_mono"] = time.monotonic()
        print(json.dumps(obj), flush=True)

    def write_state():
        tmp = work / "state.json.tmp"
        tmp.write_text(json.dumps({"counts": counts}), encoding="utf-8")
        os.replace(tmp, work / "state.json")

    class Handler(NSObject):
        def clickedA_(self, sender):
            counts["A"] += 1
            write_state()
            emit({"type": "action", "button": "A", "count": counts["A"]})

        def clickedB_(self, sender):
            counts["B"] += 1
            write_state()
            emit({"type": "action", "button": "B", "count": counts["B"]})

        def timeout_(self, timer):
            NSApplication.sharedApplication().terminate_(None)

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    handler = Handler.alloc().init()

    class FreeWindow(NSWindow):
        # NSWindow otherwise constrains the frame onto the primary
        # screen, which keeps the window off the virtual display.
        def constrainFrameRect_toScreen_(self, frameRect, screen):
            return frameRect

    # Content 700x360; frame height 388 leaves room for the title bar
    # so the content top lands at the requested Quartz position (same
    # construction as scripts/native_smoke.py).
    window = FreeWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        Quartz.CGRectMake(cocoa_x, cocoa_y, 700, 360),
        NSWindowStyleMaskTitled, NSBackingStoreBuffered, False)
    window.setTitle_("agent-desktop click-hid target")

    buttons = {}
    for label, frame, action in (
            ("A", Quartz.CGRectMake(80, 150, 160, 60), "clickedA:"),
            ("B", Quartz.CGRectMake(420, 150, 160, 60), "clickedB:")):
        b = NSButton.alloc().initWithFrame_(frame)
        b.setTitle_(f"Btn{label}")
        b.setTarget_(handler)
        b.setAction_(action)
        window.contentView().addSubview_(b)
        buttons[label] = b

    window.setFrame_display_(
        Quartz.CGRectMake(cocoa_x, cocoa_y, 700, 388), True)
    window.orderFrontRegardless()
    app.activateIgnoringOtherApps_(True)

    # Local monitor: observes down/dragged/up as delivered to this app,
    # so contention trials can be classified (landed vs drag-out miss).
    keepalive = []

    def monitor(event):
        try:
            loc = event.locationInWindow()
            wf = window.frame()
            kind = {NSEventMaskLeftMouseDown: "down",
                    NSEventMaskLeftMouseUp: "up"}.get(
                        1 << event.type(), "dragged")
            emit({"type": "mouse", "kind": kind,
                  "gx": wf.origin.x + loc.x,
                  "gy": primary_h - (wf.origin.y + loc.y)})
        except Exception:  # noqa: BLE001 - monitor must never break dispatch
            pass
        return event

    mask = (NSEventMaskLeftMouseDown | NSEventMaskLeftMouseUp
            | NSEventMaskLeftMouseDragged)
    try:
        keepalive.append(
            NSEvent.addLocalMonitorForEventsMatchingMask_handler_(
                mask, monitor))
        monitor_ok = True
    except Exception as e:  # noqa: BLE001 - degrade, don't kill target
        # Counts still classify contention trials; only the
        # down/dragged/up event detail is lost.
        monitor_ok = f"{type(e).__name__}: {e}"

    NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
        180.0, handler, "timeout:", None, False)

    wf = window.frame()
    centres = {}
    for label, b in buttons.items():
        r = b.convertRect_toView_(b.bounds(), None)  # window coords
        centres[label] = [wf.origin.x + r.origin.x + r.size.width / 2,
                          primary_h - (wf.origin.y + r.origin.y
                                       + r.size.height / 2)]
    write_state()
    emit({"type": "ready", "pid": os.getpid(),
          "window_frame_cocoa": [wf.origin.x, wf.origin.y,
                                 wf.size.width, wf.size.height],
          "centres_quartz": centres,
          "monitor_ok": monitor_ok,
          "primary_h": primary_h,
          "is_visible": bool(window.isVisible())})
    app.run()


# ---------------------------------------------------------------- parent side

class Target:
    """Reader thread over the target's stdout JSON lines."""

    def __init__(self, proc):
        self.proc = proc
        self.cond = threading.Condition()
        self.ready = None
        self.ready_recv_t = None
        self.counts = {"A": 0, "B": 0}
        self.actions = []   # (button, count, t_mono, recv_t)
        self.mouse = []     # (kind, gx, gy, t_mono, recv_t)
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.thread.start()

    def _read(self):
        for line in self.proc.stdout:
            recv_t = time.monotonic()
            try:
                obj = json.loads(line)
            except ValueError:
                print(f"target stdout (non-json): {line.rstrip()}", flush=True)
                continue
            with self.cond:
                if obj.get("type") == "ready":
                    self.ready = obj
                    self.ready_recv_t = recv_t
                elif obj.get("type") == "action":
                    self.counts[obj["button"]] = obj["count"]
                    self.actions.append(
                        (obj["button"], obj["count"], obj["t_mono"], recv_t))
                elif obj.get("type") == "mouse":
                    self.mouse.append((obj["kind"], obj["gx"], obj["gy"],
                                       obj["t_mono"], recv_t))
                self.cond.notify_all()

    def wait_ready(self, timeout=10.0):
        with self.cond:
            self.cond.wait_for(lambda: self.ready is not None, timeout)
            return self.ready

    def snapshot(self):
        with self.cond:
            return dict(self.counts), len(self.mouse), len(self.actions)

    def wait_count(self, button, at_least, timeout):
        with self.cond:
            ok = self.cond.wait_for(
                lambda: self.counts[button] >= at_least, timeout)
            return ok

    def mouse_since(self, idx):
        with self.cond:
            return list(self.mouse[idx:])


class CursorSampler:
    """Polls CGEventGetLocation in a thread; records (t, x, y)."""

    def __init__(self, quartz):
        self.q = quartz
        self.samples = []
        self.stop_flag = threading.Event()
        self.thread = None

    def _run(self):
        q = self.q
        while not self.stop_flag.is_set():
            loc = q.CGEventGetLocation(q.CGEventCreate(None))
            self.samples.append((time.monotonic(), loc.x, loc.y))
            time.sleep(0.00005)

    def start(self):
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_flag.set()
        if self.thread:
            self.thread.join(timeout=2.0)
        return self.samples

    def analyse(self, origin, away_px=5.0):
        s = self.samples
        if len(s) < 2:
            return {"n": len(s)}
        periods = [s[i + 1][0] - s[i][0] for i in range(len(s) - 1)]
        away = [math.hypot(x - origin[0], y - origin[1]) > away_px
                for _, x, y in s]
        longest_run = 0.0
        run_start = None
        for i, is_away in enumerate(away):
            if is_away and run_start is None:
                run_start = s[i][0]
            if not is_away and run_start is not None:
                longest_run = max(longest_run, s[i][0] - run_start)
                run_start = None
        if run_start is not None:
            longest_run = max(longest_run, s[-1][0] - run_start)
        max_dist = max(math.hypot(x - origin[0], y - origin[1])
                       for _, x, y in s)
        return {"n": len(s), "period_median_ms": median_ms(periods),
                "away_fraction": sum(away) / len(away),
                "away_samples": sum(away),
                "longest_away_run_ms": longest_run * 1000.0,
                "max_dist_px": max_dist}


def main() -> int:
    print(f"platform: {platform.platform()} machine={platform.machine()}")
    print(f"macOS: {platform.mac_ver()[0]} python: {platform.python_version()}")

    from Cocoa import (NSApplication, NSApplicationActivationPolicyAccessory,
                       NSScreen)
    import Quartz

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)

    from desktop import VirtualDesktop

    # ---- setup (fatal on failure) -------------------------------------
    proc = None
    try:
        vd = VirtualDesktop(1280, 800, refresh_rate=60.0)
        assert vd.bounds[2:] == (1280, 800), f"bounds={vd.bounds}"
        vx, vy, vw, vh = vd.bounds
        print(f"PASS setup_virtual_display: display_id={vd.display_id} "
              f"bounds={vd.bounds}", flush=True)
        RESULTS.append(("setup_virtual_display", True, str(vd.bounds)))

        primary_h = NSScreen.screens()[0].frame().size.height
        # Content top at local (80, 80); see target_app_main geometry.
        cocoa_x = vx + 80
        cocoa_y = primary_h - (vy + 80 + 360)
        tmp = tempfile.mkdtemp(prefix="click-hid-")
        proc = subprocess.Popen(
            [sys.executable, "-u", __file__, "--target-app", tmp,
             str(cocoa_x), str(cocoa_y)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        target = Target(proc)
        ready = target.wait_ready(timeout=10.0)
        assert ready is not None, "target app did not become ready"
        centres = {k: tuple(v) for k, v in ready["centres_quartz"].items()}
        for label, (cx, cy) in centres.items():
            assert vx <= cx < vx + vw and vy <= cy < vy + vh, \
                f"button {label} centre {(cx, cy)} outside virtual display {vd.bounds}"
        clock_offset_ms = (target.ready_recv_t - ready["t_mono"]) * 1000.0
        print(f"PASS setup_target: pid={ready['pid']} centres={centres} "
              f"monitor_ok={ready.get('monitor_ok')} "
              f"window_frame_cocoa={ready['window_frame_cocoa']} "
              f"clock_offset_ready_ms={clock_offset_ms:.3f}", flush=True)
        RESULTS.append(("setup_target", True, f"centres={centres}"))
        time.sleep(0.5)

        # Known cursor origin on the primary display, far from buttons.
        Quartz.CGWarpMouseCursorPosition(Quartz.CGPointMake(200, 200))
        time.sleep(0.2)
        loc = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
        origin = (loc.x, loc.y)
        assert math.hypot(origin[0] - 200, origin[1] - 200) <= 2.0, \
            f"origin warp landed at {origin}, expected ~(200, 200)"
        print(f"PASS setup_origin: origin={origin}", flush=True)
        RESULTS.append(("setup_origin", True, str(origin)))
    except Exception as e:  # noqa: BLE001
        print(f"FAIL setup: {type(e).__name__}: {e}", flush=True)
        traceback.print_exc(limit=3)
        if proc is not None:
            proc.terminate()
        print("SUMMARY " + json.dumps(
            {n: ok for n, ok, _ in RESULTS}, ensure_ascii=False))
        return 1

    away = (vx + 640, vy + 120)  # inside window, on no button

    def cursor():
        p = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
        return (p.x, p.y)

    def post(kind, pt):
        ev = Quartz.CGEventCreateMouseEvent(
            None, kind, Quartz.CGPointMake(*pt), Quartz.kCGMouseButtonLeft)
        Quartz.CGEventSetIntegerValueField(
            ev, Quartz.kCGMouseEventClickState, 1)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)

    def hid_click(pt, warp=True, settle_warp_s=0.0, settle_down_s=0.0,
                  measure_restore=True):
        """One warp+down+up+restore; returns sub-timings (seconds).

        Posting latency includes event creation, as a real
        implementation would pay it. Restore-accuracy read happens
        after t_end so it is not counted in posting latency.
        """
        t0_mono = time.monotonic()
        t0 = time.perf_counter()
        if warp:
            Quartz.CGWarpMouseCursorPosition(Quartz.CGPointMake(*pt))
        t_warp = time.perf_counter()
        if settle_warp_s:
            time.sleep(settle_warp_s)
        post(Quartz.kCGEventLeftMouseDown, pt)
        t_down = time.perf_counter()
        if settle_down_s:
            time.sleep(settle_down_s)
        post(Quartz.kCGEventLeftMouseUp, pt)
        t_up = time.perf_counter()
        if warp:
            Quartz.CGWarpMouseCursorPosition(Quartz.CGPointMake(*origin))
        t_end = time.perf_counter()
        final = cursor() if measure_restore else origin
        return {"t0_mono": t0_mono,
                "posting_s": t_end - t0,
                "warp_s": t_warp - t0,
                "down_post_s": t_down - t_warp,
                "up_post_s": t_up - t_down,
                "restore_s": t_end - t_up,
                "displacement_s": (t_end - t0) if warp else 0.0,
                "restore_err_px": math.hypot(final[0] - origin[0],
                                             final[1] - origin[1])}

    def confirmed_clicks(button, n, timeout=0.5, **kw):
        """n clicks on one button, waiting for each landing.

        Returns (landed, timings, landing_latencies_s, recv_latencies_s).
        """
        timings, landing, recv = [], [], []
        landed = 0
        for _ in range(n):
            # Expected count from the live snapshot, so one miss does
            # not cascade into false misses for later clicks.
            counts, _, _ = target.snapshot()
            expected = counts[button] + 1
            tm = hid_click(centres[button], **kw)
            timings.append(tm)
            if target.wait_count(button, expected, timeout):
                landed += 1
                with target.cond:
                    act = [a for a in target.actions
                           if a[0] == button and a[1] == expected]
                if act:
                    landing.append(act[0][2] - tm["t0_mono"])
                    recv.append(act[0][3] - tm["t0_mono"])
        return landed, timings, landing, recv

    chosen = {"label": "tight", "kw": {}}
    try:
        # ---- probes: no-warp, tight, settle escalation ----------------
        def probe_no_warp():
            landed, tm, _, _ = confirmed_clicks("A", 10, warp=False)
            assert landed >= 9, \
                f"no-warp HID landed {landed}/10 (warp appears required)"
            return (f"landed={landed}/10 posting {stats_ms([t['posting_s'] for t in tm])} "
                    f"cursor stayed at origin (displacement=0 by construction)")

        check("probe_hid_no_warp", probe_no_warp)
        Quartz.CGWarpMouseCursorPosition(Quartz.CGPointMake(*origin))
        time.sleep(0.2)

        probe_results = {}

        def make_probe(label, kw):
            def fn():
                landed, tm, landing, _ = confirmed_clicks("A", 5, **kw)
                probe_results[label] = (landed, kw)
                assert landed >= 4, f"{label} landed {landed}/5"
                return (f"landed={landed}/5 posting {stats_ms([t['posting_s'] for t in tm])} "
                        f"landing {stats_ms(landing)}")
            return fn

        check("probe_tight_warp", make_probe("tight", {}))
        if probe_results.get("tight", (0,))[0] < 4:
            for label, kw in (("settle5ms", {"settle_warp_s": 0.005,
                                              "settle_down_s": 0.005}),
                              ("settle20ms", {"settle_warp_s": 0.020,
                                              "settle_down_s": 0.020}),
                              ("settle_smoke", {"settle_warp_s": 0.100,
                                                "settle_down_s": 0.050})):
                check(f"probe_{label}", make_probe(label, kw))
                if probe_results[label][0] >= 4:
                    chosen = {"label": label, "kw": kw}
                    break
            else:
                chosen = {"label": "tight(no variant landed)", "kw": {}}
        print(f"chosen warp variant for main loop: {chosen['label']}",
              flush=True)

        # ---- main loop: >=50 confirmed clicks -------------------------
        main = {}

        def main_loop():
            t_start = time.monotonic()
            landed, tm, landing, recv = confirmed_clicks(
                "A", 60, **chosen["kw"])
            elapsed = time.monotonic() - t_start
            main.update(landed=landed, tm=tm, landing=landing, recv=recv,
                        elapsed=elapsed)
            assert landed >= 57, \
                f"landed {landed}/60 with variant {chosen['label']}"
            return (f"variant={chosen['label']} landed={landed}/60 "
                    f"confirmed_throughput={60/elapsed:.1f} clicks/s "
                    f"(elapsed={elapsed:.2f}s incl. landing waits)")

        check("main_landing_rate", main_loop)
        tm = main.get("tm", [])

        def posting_latency():
            assert len(tm) >= 50, f"only {len(tm)} timed clicks"
            med = median_ms([t["posting_s"] for t in tm])
            assert med <= 10.0, \
                f"median posting {med:.3f}ms exceeds 10ms budget"
            return (f"variant={chosen['label']} posting {stats_ms([t['posting_s'] for t in tm])} "
                    f"warp {stats_ms([t['warp_s'] for t in tm])} "
                    f"down_post {stats_ms([t['down_post_s'] for t in tm])} "
                    f"up_post {stats_ms([t['up_post_s'] for t in tm])} "
                    f"restore {stats_ms([t['restore_s'] for t in tm])}")

        check("posting_latency", posting_latency)

        def landing_latency():
            landing, recv = main.get("landing", []), main.get("recv", [])
            assert len(landing) >= 50, f"only {len(landing)} landings timed"
            neg = sum(1 for x in landing if x < 0)
            assert neg == 0, \
                f"{neg} negative landing latencies (clock mismatch?)"
            p95 = sorted(landing)[min(len(landing) - 1,
                                       math.ceil(0.95 * len(landing)) - 1)]
            assert p95 * 1000 <= 100.0, f"landing p95 {p95*1000:.1f}ms > 100ms"
            return (f"start->action {stats_ms(landing)} "
                    f"start->parent_recv {stats_ms(recv)}")

        check("landing_latency", landing_latency)

        def displacement_window():
            assert tm, "no main-loop timings"
            med = median_ms([t["displacement_s"] for t in tm])
            assert med <= 10.0, \
                f"median warp-to-restore {med:.3f}ms exceeds 10ms budget"
            return (f"warp-to-restore {stats_ms([t['displacement_s'] for t in tm])} "
                    f"(cursor away from origin for this long per click)")

        check("cursor_displacement_window", displacement_window)

        def restore_accuracy():
            assert tm, "no main-loop timings"
            errs = [t["restore_err_px"] for t in tm]
            assert max(errs) <= 2.0, f"max restore error {max(errs):.2f}px"
            return (f"restore_err_px median={sorted(errs)[len(errs)//2]:.2f} "
                    f"max={max(errs):.2f} over n={len(errs)}")

        check("restore_accuracy", restore_accuracy)

        # ---- sampler: control + during rapid clicks -------------------
        def sampler_control():
            sampler = CursorSampler(Quartz)
            sampler.start()
            time.sleep(0.05)
            Quartz.CGWarpMouseCursorPosition(
                Quartz.CGPointMake(*centres["A"]))
            time.sleep(0.05)  # deliberately slowed displacement
            Quartz.CGWarpMouseCursorPosition(Quartz.CGPointMake(*origin))
            time.sleep(0.05)
            sampler.stop()
            a = sampler.analyse(origin)
            assert a.get("away_samples", 0) > 0, \
                f"sampler saw no displacement in control: {a}"
            return (f"slowed 50ms warp detected: {a} "
                    f"(validates sampler; away threshold 5px)")

        check("sampler_control", sampler_control)

        def sampler_rapid():
            base, _, _ = target.snapshot()
            sampler = CursorSampler(Quartz)
            sampler.start()
            for i in range(20):
                hid_click(centres["A" if i % 2 == 0 else "B"],
                          measure_restore=False, **chosen["kw"])
            sampler.stop()
            time.sleep(0.5)
            after, _, _ = target.snapshot()
            a = sampler.analyse(origin)
            landed = (after["A"] - base["A"]) + (after["B"] - base["B"])
            assert a.get("n", 0) >= 20, f"too few samples: {a}"
            return (f"20 rapid clicks (sampler on, GIL contention possible) "
                    f"landed={landed}/20 sampler={a}")

        check("sampler_during_rapid", sampler_rapid)

        # ---- contention ----------------------------------------------
        def contention_trial(kind):
            """One trial; returns classification string."""
            base, mouse_idx, _ = target.snapshot()
            Quartz.CGWarpMouseCursorPosition(
                Quartz.CGPointMake(*centres["A"]))
            time.sleep(0.03)
            post(Quartz.kCGEventLeftMouseDown, centres["A"])
            time.sleep(0.03)
            if kind == "away_up_away":
                Quartz.CGWarpMouseCursorPosition(Quartz.CGPointMake(*away))
                time.sleep(0.03)
                post(Quartz.kCGEventLeftMouseUp, away)
            elif kind == "away_up_at_button":
                Quartz.CGWarpMouseCursorPosition(Quartz.CGPointMake(*away))
                time.sleep(0.03)
                post(Quartz.kCGEventLeftMouseUp, centres["A"])
            elif kind == "away_and_back":
                Quartz.CGWarpMouseCursorPosition(Quartz.CGPointMake(*away))
                time.sleep(0.03)
                Quartz.CGWarpMouseCursorPosition(
                    Quartz.CGPointMake(*centres["A"]))
                time.sleep(0.03)
                post(Quartz.kCGEventLeftMouseUp, centres["A"])
            elif kind == "interleaved_other_agent":
                # Second agent clicks B between our down and up on A.
                Quartz.CGWarpMouseCursorPosition(
                    Quartz.CGPointMake(*centres["B"]))
                time.sleep(0.03)
                post(Quartz.kCGEventLeftMouseDown, centres["B"])
                time.sleep(0.03)
                post(Quartz.kCGEventLeftMouseUp, centres["B"])
                time.sleep(0.03)
                Quartz.CGWarpMouseCursorPosition(
                    Quartz.CGPointMake(*centres["A"]))
                time.sleep(0.03)
                post(Quartz.kCGEventLeftMouseUp, centres["A"])
            else:
                raise ValueError(kind)
            time.sleep(0.3)
            Quartz.CGWarpMouseCursorPosition(Quartz.CGPointMake(*origin))
            after, _, _ = target.snapshot()
            events = target.mouse_since(mouse_idx)
            d_a = after["A"] - base["A"]
            d_b = after["B"] - base["B"]
            dragged = sum(1 for e in events if e[0] == "dragged")
            kinds = [e[0] for e in events]
            if kind == "interleaved_other_agent":
                outcome = f"A+{d_a} B+{d_b}"
            elif d_a == 1 and d_b == 0:
                outcome = "landed_A"
            elif d_b >= 1:
                outcome = "wrong_button_B"
            elif d_a == 0:
                outcome = "miss_no_action"
            else:
                outcome = f"other_A+{d_a}_B+{d_b}"
            return f"{outcome}(dragged={dragged},events={kinds})"

        def make_contention(kind, n=10):
            def fn():
                outcomes = [contention_trial(kind) for _ in range(n)]
                heads = [o.split("(")[0] for o in outcomes]
                modal = max(set(heads), key=heads.count)
                assert heads.count(modal) >= n - 1, \
                    f"inconclusive outcomes: {outcomes}"
                return (f"modal={modal} {heads.count(modal)}/{n} "
                        f"trials={outcomes}")
            return fn

        check("contention_warp_away_up_away",
              make_contention("away_up_away"))
        check("contention_warp_away_up_at_button",
              make_contention("away_up_at_button"))
        check("contention_warp_away_and_back",
              make_contention("away_and_back"))
        check("contention_interleaved_other_agent",
              make_contention("interleaved_other_agent"))

        # ---- rapid alternating throughput (no sampler, no waits) ------
        def rapid_alternating():
            base, _, _ = target.snapshot()
            n = 40
            t0 = time.perf_counter()
            timings = [hid_click(centres["A" if i % 2 == 0 else "B"],
                                 measure_restore=False, **chosen["kw"])
                       for i in range(n)]
            posting_elapsed = time.perf_counter() - t0
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                after, _, _ = target.snapshot()
                if (after["A"] - base["A"]) + (after["B"] - base["B"]) >= n:
                    break
                time.sleep(0.01)
            after, _, _ = target.snapshot()
            d_a, d_b = after["A"] - base["A"], after["B"] - base["B"]
            landed = d_a + d_b
            assert landed >= math.ceil(0.95 * n), \
                f"rapid landed {landed}/{n} (A+{d_a} B+{d_b})"
            return (f"variant={chosen['label']} landed={landed}/{n} "
                    f"A+{d_a} B+{d_b} posting_elapsed={posting_elapsed*1000:.1f}ms "
                    f"fire_and_forget={n/posting_elapsed:.1f} clicks/s "
                    f"per_click_posting {stats_ms([t['posting_s'] for t in timings])}")

        check("rapid_alternating_throughput", rapid_alternating)

        # ---- state-file cross-check -----------------------------------
        def state_file():
            time.sleep(0.3)
            state = json.loads(
                (Path(tmp) / "state.json").read_text(encoding="utf-8"))
            counts, _, _ = target.snapshot()
            assert state["counts"] == counts, \
                f"state file {state['counts']} != stdout counts {counts}"
            return f"state_file_counts={state['counts']} match stdout stream"

        check("state_file_crosscheck", state_file)
    finally:
        try:
            Quartz.CGWarpMouseCursorPosition(Quartz.CGPointMake(*origin))
        except Exception:  # noqa: BLE001
            pass
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    print("SUMMARY " + json.dumps(
        {name: ok for name, ok, _ in RESULTS}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--target-app":
        target_app_main(sys.argv[2], float(sys.argv[3]), float(sys.argv[4]))
    else:
        raise SystemExit(main())
