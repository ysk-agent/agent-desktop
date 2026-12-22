"""Ring-buffer experiment (macOS CI, separate workflow exp-ring-buffer).

Yosuke's idea: keep ~5 seconds in memory and slice, so capture/extract
leave the decision path. Same design serves audio pre-speech buffering.

Measures, on the 1280x800@60 virtual display with a 20-control target
app (mutable via a command file, ack timestamps in CLOCK_MONOTONIC,
comparable across processes):

  1. Frame ring: paced capture at 10/20/30 fps into a 5 s ring of
     JPEG bytes. Sustained fps, per-frame capture+encode cost, 5 s
     memory (empty display vs target present), slice latency (latest /
     latest stable), frame-diff settle cost (JPEG hash; downscaled
     80x50 grayscale mean-abs-diff), synthetic-change detection lag.
  2. AX snapshot ring: batched extract (desktop.extract_ui_kdl) every
     100/200 ms into a timestamped ring. Per-snapshot cost, memory per
     snapshot, slice latency, KDL diff cost, change-detection lag.
  3. AXObserver invalidation: register value/title notifications on
     the target app, mutate controls, measure notification latency and
     incremental re-read of the changed element vs full extract.
     No-fire in CI is recorded as a measured negative.
  4. End-to-end slice with both rings running in threads vs baseline
     on-demand capture+extract.

desktop.py is imported read-only. Exit non-zero only on setup failure.

Usage: uv run python experiments/ring-buffer/ring_buffer.py
       uv run python experiments/ring-buffer/ring_buffer.py \
           --target-app <workdir> <cocoa_x> <cocoa_y>
"""

import base64
import hashlib
import json
import math
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections import deque
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

ROWS = []
BLOCKS = {}
DETAILS = {}

AS = Quartz = desktop = None


# ------------------------------------------------------------------ stats

def pct(sorted_vals, q):
    rank = max(1, math.ceil(q * len(sorted_vals)))
    return sorted_vals[min(rank, len(sorted_vals)) - 1]


def add_row(label, samples_ms, extra=""):
    s = sorted(samples_ms)
    row = {"label": label, "n": len(s), "median": statistics.median(s),
           "p95": pct(s, 0.95), "max": s[-1], "min": s[0], "extra": extra}
    ROWS.append(row)
    print(f"  {label}: n={row['n']} median={row['median']:.3f}ms "
          f"p95={row['p95']:.3f}ms max={row['max']:.3f}ms {extra}",
          flush=True)
    return row


def block(name, fn):
    try:
        detail = fn()
        BLOCKS[name] = True
        print(f"PASS {name}: {detail}", flush=True)
        return detail
    except Exception as e:  # noqa: BLE001
        BLOCKS[name] = False
        print(f"FAIL {name}: {type(e).__name__}: {e}", flush=True)
        traceback.print_exc(limit=3)
        return None


def timed(fn):
    t0 = time.perf_counter_ns()
    out = fn()
    return (time.perf_counter_ns() - t0) / 1e6, out


# ------------------------------------------------------------- target app

def target_app_main(workdir, cocoa_x, cocoa_y):
    """20 controls + big label; polls <workdir>/cmd.json every 10 ms.

    Commands: {"seq": n, "action": "label"|"toggle"|"text",
               "value": str}
    Ack: <workdir>/ack.json {"seq": n, "t": monotonic} written after
    the mutation is applied.
    """
    from Cocoa import (NSApplication, NSApplicationActivationPolicyAccessory,
                       NSBackingStoreBuffered, NSButton, NSObject,
                       NSPopUpButton, NSTextField, NSTimer, NSWindow,
                       NSWindowStyleMaskTitled)
    import Cocoa
    import Quartz as Q

    work = Path(workdir)

    class FreeWindow(NSWindow):
        def constrainFrameRect_toScreen_(self, frameRect, screen):
            return frameRect

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    window = FreeWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        Q.CGRectMake(cocoa_x, cocoa_y, 900, 600),
        NSWindowStyleMaskTitled, NSBackingStoreBuffered, False)
    window.setTitle_("agent-desktop ring-buffer target")
    content = window.contentView()
    switch_type = getattr(Cocoa, "NSButtonTypeSwitch",
                          getattr(Cocoa, "NSSwitchButton", 3))

    label = NSTextField.alloc().initWithFrame_(Q.CGRectMake(40, 540, 820, 44))
    label.setStringValue_("RING BUFFER STATE A")
    label.setEditable_(False)
    label.setBezeled_(False)
    label.setDrawsBackground_(False)
    content.addSubview_(label)

    kinds = ["btn", "btn", "chk", "input", "select"] * 4
    counters, checkboxes, textfields, buttons = {}, [], [], []
    for i, kind in enumerate(kinds):
        counters[kind] = counters.get(kind, 0) + 1
        idx = counters[kind]
        col, row = i % 5, i // 5
        frame = Q.CGRectMake(40 + col * 170, 60 + row * 110, 150, 36)
        if kind == "btn":
            ctl = NSButton.alloc().initWithFrame_(frame)
            ctl.setTitle_(f"RingBtn{idx:02d}")
            buttons.append(ctl)
        elif kind == "chk":
            ctl = NSButton.alloc().initWithFrame_(frame)
            ctl.setButtonType_(switch_type)
            ctl.setTitle_(f"RingChk{idx:02d}")
            ctl.setState_(1 if idx % 2 else 0)
            checkboxes.append(ctl)
        elif kind == "input":
            ctl = NSTextField.alloc().initWithFrame_(frame)
            ctl.setStringValue_(f"RingText{idx:02d}")
            textfields.append(ctl)
        else:
            ctl = NSPopUpButton.alloc().initWithFrame_pullsDown_(frame, False)
            ctl.addItemsWithTitles_([f"RingOpt{idx:02d}A",
                                     f"RingOpt{idx:02d}B"])
        content.addSubview_(ctl)

    state = {"seq": 0}

    class Handler(NSObject):
        def poll_(self, timer):
            try:
                cmd = json.loads((work / "cmd.json").read_text())
            except Exception:
                return
            if cmd.get("seq", 0) <= state["seq"]:
                return
            state["seq"] = cmd["seq"]
            action, value = cmd.get("action"), cmd.get("value", "")
            if action == "label":
                label.setStringValue_(value)
            elif action == "toggle" and checkboxes:
                c = checkboxes[0]
                c.setState_(0 if c.state() else 1)
            elif action == "text" and textfields:
                textfields[0].setStringValue_(value)
            elif action == "button" and buttons:
                buttons[0].setTitle_(value)
            window.displayIfNeeded()
            (work / "ack.json").write_text(json.dumps(
                {"seq": state["seq"], "t": time.monotonic()}))

        def timeout_(self, timer):
            NSApplication.sharedApplication().terminate_(None)

    handler = Handler.alloc().init()
    NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
        0.01, handler, "poll:", None, True)
    NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
        240.0, handler, "timeout:", None, False)
    window.setFrame_display_(Q.CGRectMake(cocoa_x, cocoa_y, 900, 628), True)
    window.orderFrontRegardless()
    app.activateIgnoringOtherApps_(True)
    frame = window.frame()
    (work / "ready").write_text(json.dumps({
        "pid": os.getpid(), "controls": 20,
        "window_frame_cocoa": [frame.origin.x, frame.origin.y,
                               frame.size.width, frame.size.height]}))
    app.run()


class Target:
    def __init__(self, vd, cocoa_x, cocoa_y):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)
        self.seq = 0
        self.proc = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()),
             "--target-app", self.tmp.name, str(cocoa_x), str(cocoa_y)])
        ready = self.work / "ready"
        for _ in range(100):
            if ready.exists():
                break
            time.sleep(0.1)
        if not ready.exists():
            raise RuntimeError("target app did not become ready in 10s")
        self.info = json.loads(ready.read_text())
        self.pid = self.info["pid"]
        print(f"target ready: {self.info}")
        time.sleep(0.5)

    def command(self, action, value=""):
        """Send mutation; return ack monotonic time (applied moment)."""
        self.seq += 1
        seq = self.seq
        (self.work / "cmd.json").write_text(json.dumps(
            {"seq": seq, "action": action, "value": value}))
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                ack = json.loads((self.work / "ack.json").read_text())
                if ack["seq"] >= seq:
                    return ack["t"]
            except Exception:
                pass
            time.sleep(0.002)
        raise RuntimeError(f"no ack for seq={seq} action={action}")

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
        self.tmp.cleanup()


# ------------------------------------------------------------ frame ring

def capture_jpeg_bytes(vd, quality=0.65):
    """desktop.capture_jpeg_b64 without the base64 step (ring stores
    bytes; base64 only when slicing for the model)."""
    img = Quartz.CGDisplayCreateImage(vd.display_id)
    data = Quartz.CFDataCreateMutable(None, 0)
    dest = Quartz.CGImageDestinationCreateWithData(
        data, "public.jpeg", 1, None)
    opts = {Quartz.kCGImageDestinationLossyCompressionQuality: quality}
    Quartz.CGImageDestinationAddImage(dest, img, opts)
    Quartz.CGImageDestinationFinalize(dest)
    return bytes(data)


def downscale_gray(jpeg, w=80, h=50):
    """Decode JPEG and draw into an 80x50 grayscale bitmap."""
    src = Quartz.CGImageSourceCreateWithData(jpeg, None)
    img = Quartz.CGImageSourceCreateImageAtIndex(src, 0, None)
    cs = Quartz.CGColorSpaceCreateDeviceGray()
    buf = bytearray(w * h)
    ctx = Quartz.CGBitmapContextCreate(buf, w, h, 8, w, cs, 0)
    Quartz.CGContextDrawImage(ctx, Quartz.CGRectMake(0, 0, w, h), img)
    return bytes(buf)


def mean_abs_diff(a, b):
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


class FrameRing:
    def __init__(self, seconds=5.0):
        self.seconds = seconds
        self.frames = deque()  # (t_monotonic, jpeg_bytes, sha1)
        self.lock = threading.Lock()

    def push(self, t, jpeg):
        h = hashlib.sha1(jpeg).digest()
        with self.lock:
            self.frames.append((t, jpeg, h))
            cutoff = t - self.seconds
            while self.frames and self.frames[0][0] < cutoff:
                self.frames.popleft()

    def latest(self):
        with self.lock:
            return self.frames[-1] if self.frames else None

    def latest_stable(self):
        """Newest frame whose hash equals its predecessor's (settled)."""
        with self.lock:
            fr = list(self.frames)
        for i in range(len(fr) - 1, 0, -1):
            if fr[i][2] == fr[i - 1][2]:
                return fr[i]
        return fr[-1] if fr else None

    def memory_bytes(self):
        with self.lock:
            return sum(len(f[1]) for f in self.frames), len(self.frames)


def paced_capture(vd, ring, fps, duration_s, stop_evt=None):
    """Capture loop paced to fps; returns (frame_costs_ms, achieved_fps,
    sizes). Runs in caller thread unless stop_evt given by thread user."""
    interval = 1.0 / fps
    costs, sizes = [], []
    t_start = time.monotonic()
    next_t = t_start
    n = 0
    while time.monotonic() - t_start < duration_s:
        if stop_evt is not None and stop_evt.is_set():
            break
        now = time.monotonic()
        if now < next_t:
            time.sleep(min(next_t - now, 0.005))
            continue
        ms, jpeg = timed(lambda: capture_jpeg_bytes(vd))
        ring.push(time.monotonic(), jpeg)
        costs.append(ms)
        sizes.append(len(jpeg))
        n += 1
        next_t += interval
        if next_t < time.monotonic() - interval:
            next_t = time.monotonic()  # fell behind: resync, no burst
    elapsed = time.monotonic() - t_start
    return costs, n / elapsed, sizes


# ------------------------------------------------------------------- main

def main() -> int:
    global AS, Quartz, desktop
    print(f"platform: {platform.platform()} machine={platform.machine()}")
    print(f"macOS: {platform.mac_ver()[0]} "
          f"python: {platform.python_version()}")
    try:
        from Cocoa import (NSApplication,
                           NSApplicationActivationPolicyAccessory, NSScreen)
        import Quartz as _Q
        import ApplicationServices as _AS
        import desktop as _desktop
        Quartz, AS, desktop = _Q, _AS, _desktop
        app = NSApplication.sharedApplication()
        app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
        print(f"AXIsProcessTrusted={AS.AXIsProcessTrusted()}")
        vd = desktop.VirtualDesktop(1280, 800, refresh_rate=60.0)
        assert vd.bounds[2:] == (1280, 800), f"bounds={vd.bounds}"
        print(f"virtual_display bounds={vd.bounds}")
        # sanity: bytes path == desktop b64 path size class
        probe = capture_jpeg_bytes(vd)
        assert probe[:2] == b"\xff\xd8", "not JPEG"
        b64 = vd.capture_jpeg_b64()
        print(f"jpeg bytes={len(probe)} b64_decoded="
              f"{len(base64.b64decode(b64))}")
    except Exception as e:  # noqa: BLE001
        print(f"FAIL setup: {type(e).__name__}: {e}", flush=True)
        traceback.print_exc(limit=5)
        print("SUMMARY " + json.dumps({"setup": False, "blocks": BLOCKS}))
        return 1

    vx, vy, vw, vh = vd.bounds
    primary_h = NSScreen.screens()[0].frame().size.height

    # ---- empty display frame sizes ----
    def empty_block():
        sizes, costs = [], []
        for _ in range(15):
            ms, jpeg = timed(lambda: capture_jpeg_bytes(vd))
            costs.append(ms)
            sizes.append(len(jpeg))
        add_row("capture_empty", costs,
                f"jpeg_bytes median={int(statistics.median(sizes))}")
        DETAILS["empty_jpeg_bytes"] = int(statistics.median(sizes))
        kdl = desktop.extract_ui_kdl(vd.bounds)
        DETAILS["empty_kdl"] = kdl
        return f"empty jpeg median={DETAILS['empty_jpeg_bytes']}B"

    block("empty_display", empty_block)

    target = None
    try:
        target = Target(vd, vx + 100, primary_h - (vy + 80 + 600))
        kdl = desktop.extract_ui_kdl(vd.bounds)
        elems = sum(1 for ln in kdl.splitlines() if ln.startswith("  "))
        print(f"target sanity: elements={elems}\n{kdl}")
        assert elems >= 10, f"only {elems} elements"
        BLOCKS["target_setup"] = True
    except Exception as e:  # noqa: BLE001
        print(f"FAIL target_setup: {type(e).__name__}: {e}", flush=True)
        traceback.print_exc(limit=3)
        BLOCKS["target_setup"] = False
        print("SUMMARY " + json.dumps({"setup": True, "blocks": BLOCKS}))
        return 1

    ring = FrameRing(5.0)

    # ---- 1. frame ring at paced rates ----
    def frame_ring_block():
        out = {}
        for fps in (10, 20, 30):
            ring.frames.clear()
            costs, achieved, sizes = paced_capture(vd, ring, fps, 5.0)
            mem, nframes = ring.memory_bytes()
            row = add_row(
                f"frame_cost_{fps}fps", costs,
                f"achieved={achieved:.1f}fps frames={nframes} "
                f"jpeg_median={int(statistics.median(sizes))}B "
                f"ring5s={mem/1e6:.2f}MB duty="
                f"{statistics.median(costs)*fps/10:.1f}%")
            out[fps] = {"achieved_fps": round(achieved, 1),
                        "cost_median_ms": round(row["median"], 2),
                        "cost_p95_ms": round(row["p95"], 2),
                        "jpeg_median_bytes": int(statistics.median(sizes)),
                        "ring_5s_mb": round(mem / 1e6, 2),
                        "frames_in_ring": nframes}
        DETAILS["frame_ring"] = out
        # slice latency on the populated 30fps ring
        add_row("slice_latest_frame",
                [timed(ring.latest)[0] for _ in range(200)])
        add_row("slice_latest_stable_frame",
                [timed(ring.latest_stable)[0] for _ in range(200)])
        return json.dumps(out)

    block("frame_ring", frame_ring_block)

    # ---- frame diff cost + change detection ----
    def diff_block():
        frames = list(ring.frames)
        assert len(frames) >= 10
        a, b = frames[-2][1], frames[-1][1]
        add_row("diff_jpeg_sha1",
                [timed(lambda: hashlib.sha1(b).digest())[0]
                 for _ in range(200)])
        ga = downscale_gray(a)
        add_row("diff_downscale_gray80x50",
                [timed(lambda: downscale_gray(b))[0] for _ in range(50)])
        gb = downscale_gray(b)
        add_row("diff_mean_abs_80x50",
                [timed(lambda: mean_abs_diff(ga, gb))[0]
                 for _ in range(200)],
                f"static_mad={mean_abs_diff(ga, gb):.3f}")
        DETAILS["static_frame_hash_equal"] = frames[-2][2] == frames[-1][2]
        print(f"  static consecutive hash equal: "
              f"{DETAILS['static_frame_hash_equal']}")

        # synthetic change: label flip while capturing at 20fps
        ring.frames.clear()
        stop = threading.Event()
        th = threading.Thread(
            target=paced_capture, args=(vd, ring, 20, 4.0, stop),
            daemon=True)
        th.start()
        time.sleep(1.0)
        base = ring.latest()
        ack_t = target.command("label", "RING BUFFER STATE B CHANGED")
        detect_t = None
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            cur = ring.latest()
            if cur and base and cur[2] != base[2]:
                detect_t = cur[0]
                break
            time.sleep(0.002)
        stop.set()
        th.join(timeout=5)
        assert detect_t is not None, "frame change never detected"
        lag_ms = (detect_t - ack_t) * 1000
        # settle: after change, how long until two consecutive equal?
        fr = list(ring.frames)
        settle_ms = None
        for i in range(1, len(fr)):
            if fr[i][0] > ack_t and fr[i][2] == fr[i - 1][2] \
                    and fr[i - 1][0] > ack_t:
                settle_ms = (fr[i][0] - ack_t) * 1000
                break
        changed_mad = mean_abs_diff(downscale_gray(base[1]),
                                    downscale_gray(ring.latest()[1]))
        DETAILS["frame_change"] = {
            "detect_lag_ms": round(lag_ms, 1),
            "settle_ms": round(settle_ms, 1) if settle_ms else None,
            "changed_mad": round(changed_mad, 3)}
        print(f"  frame change: detect_lag={lag_ms:.1f}ms "
              f"settle={settle_ms} mad={changed_mad:.3f}")
        target.command("label", "RING BUFFER STATE A")
        time.sleep(0.3)
        return json.dumps(DETAILS["frame_change"])

    block("frame_diff_change", diff_block)

    # ---- 2. AX snapshot ring ----
    ax_ring = deque()  # (t, kdl)
    ax_lock = threading.Lock()

    def ax_snapshot_block():
        out = {}
        for interval_ms in (100, 200):
            costs, sizes, elem_counts = [], [], []
            ax_ring.clear()
            t_start = time.monotonic()
            next_t = t_start
            while time.monotonic() - t_start < 3.0:
                now = time.monotonic()
                if now < next_t:
                    time.sleep(min(next_t - now, 0.005))
                    continue
                ms, kdl = timed(lambda: desktop.extract_ui_kdl(vd.bounds))
                t = time.monotonic()
                with ax_lock:
                    ax_ring.append((t, kdl))
                    while ax_ring and ax_ring[0][0] < t - 5.0:
                        ax_ring.popleft()
                costs.append(ms)
                sizes.append(len(kdl.encode()))
                elem_counts.append(sum(
                    1 for ln in kdl.splitlines() if ln.startswith("  ")))
                next_t += interval_ms / 1000
                if next_t < time.monotonic() - interval_ms / 1000:
                    next_t = time.monotonic()
            per = int(statistics.median(sizes))
            ring5 = per * (5000 // interval_ms)
            row = add_row(
                f"ax_snapshot_{interval_ms}ms", costs,
                f"snapshots={len(costs)} kdl_bytes={per} "
                f"elems={int(statistics.median(elem_counts))} "
                f"ring5s={ring5/1e6:.3f}MB duty="
                f"{statistics.median(costs)/interval_ms*100:.1f}%")
            out[interval_ms] = {
                "cost_median_ms": round(row["median"], 2),
                "cost_p95_ms": round(row["p95"], 2),
                "kdl_bytes": per, "ring_5s_mb": round(ring5 / 1e6, 3),
                "elems": int(statistics.median(elem_counts))}
        DETAILS["ax_ring"] = out

        def slice_ax():
            with ax_lock:
                return ax_ring[-1] if ax_ring else None
        add_row("slice_latest_ax",
                [timed(slice_ax)[0] for _ in range(200)])
        k1 = ax_ring[-2][1]
        k2 = ax_ring[-1][1]
        add_row("kdl_diff_equal",
                [timed(lambda: k1 == k2)[0] for _ in range(200)])
        add_row("kdl_diff_lineset",
                [timed(lambda: set(k1.splitlines())
                       ^ set(k2.splitlines()))[0] for _ in range(200)])

        # change detection via snapshot polling at 100ms
        base_kdl = desktop.extract_ui_kdl(vd.bounds)
        ack_t = target.command("text", "RingTextChanged99")
        detect_t = None
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            kdl = desktop.extract_ui_kdl(vd.bounds)
            if kdl != base_kdl:
                detect_t = time.monotonic()
                break
            time.sleep(0.1)
        assert detect_t is not None, "AX change never detected"
        lag_ms = (detect_t - ack_t) * 1000
        DETAILS["ax_change_detect_lag_ms"] = round(lag_ms, 1)
        print(f"  ax change detect lag (100ms poll): {lag_ms:.1f}ms")
        target.command("text", "RingText01")
        return json.dumps(out)

    block("ax_snapshot_ring", ax_snapshot_block)

    # ---- 3. AXObserver ----
    def observer_block():
        notes = []  # (t, notification, element_repr)
        result = {"registered": [], "errors": {}}

        create = getattr(AS, "AXObserverCreate", None)

        # C function-pointer callbacks need a PyObjC closure with the
        # signature registered against the creating function.
        import objc

        @objc.callbackFor(create)
        def cb(observer, element, notification, refcon):
            notes.append((time.monotonic(), str(notification),
                          repr(element)[:80]))
        add = getattr(AS, "AXObserverAddNotification", None)
        get_src = getattr(AS, "AXObserverGetRunLoopSource", None)
        result["api_exposed"] = {"create": create is not None,
                                 "add": add is not None,
                                 "get_source": get_src is not None}
        if not all(result["api_exposed"].values()):
            DETAILS["ax_observer"] = result
            return f"AXObserver API not fully exposed: {result}"

        # PyObjC shape: AXObserverCreate(pid, callback, out) -> (err, obs)
        err, observer = create(target.pid, cb, None)
        result["create_err"] = err
        if err != 0 or observer is None:
            DETAILS["ax_observer"] = result
            return f"AXObserverCreate err={err}"

        app_ref = AS.AXUIElementCreateApplication(target.pid)
        # collect elements: app, windows, and a few controls
        elems = [("app", app_ref)]
        err_w, wins = AS.AXUIElementCopyAttributeValue(
            app_ref, AS.kAXWindowsAttribute, None)
        if err_w == 0 and wins:
            for w in list(wins):
                elems.append(("window", w))
                err_c, children = AS.AXUIElementCopyAttributeValue(
                    w, AS.kAXChildrenAttribute, None)
                if err_c == 0 and children:
                    for c in list(children):
                        err_cc, grand = AS.AXUIElementCopyAttributeValue(
                            c, AS.kAXChildrenAttribute, None)
                        if err_cc == 0 and grand:
                            for g in list(grand):
                                elems.append(("control", g))
        result["elements_found"] = len(elems)

        notif_names = ["kAXValueChangedNotification",
                       "kAXTitleChangedNotification",
                       "kAXUIElementDestroyedNotification",
                       "kAXCreatedNotification",
                       "kAXFocusedUIElementChangedNotification"]
        for name in notif_names:
            notif = getattr(AS, name, name[1:])  # fallback "AXValueChanged"
            ok = 0
            for kind, el in elems:
                try:
                    e = add(observer, el, notif, None)
                    e = e[0] if isinstance(e, tuple) else e
                    if e == 0:
                        ok += 1
                    else:
                        result["errors"][f"{name}@{kind}"] = e
                except Exception as ex:  # noqa: BLE001
                    result["errors"][f"{name}@{kind}"] = str(ex)
            result["registered"].append({name: ok})
        print(f"  observer registered: {result['registered']} "
              f"errors={result['errors']}")

        # attach to run loop
        src = get_src(observer)
        try:
            from CoreFoundation import (CFRunLoopAddSource,
                                        CFRunLoopGetCurrent,
                                        kCFRunLoopDefaultMode)
            CFRunLoopAddSource(CFRunLoopGetCurrent(), src,
                               kCFRunLoopDefaultMode)
            result["runloop"] = "CoreFoundation"
        except Exception as ex:  # noqa: BLE001
            result["runloop"] = f"failed: {ex}"
        print(f"  runloop attach: {result['runloop']}")

        from Foundation import NSDate, NSRunLoop

        def pump(seconds):
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                NSRunLoop.currentRunLoop().runUntilDate_(
                    NSDate.dateWithTimeIntervalSinceNow_(0.05))

        pump(0.3)
        notes.clear()
        latencies = {}
        for action, value in [("text", "ObserverText42"),
                              ("toggle", ""),
                              ("button", "RingBtnChanged"),
                              ("label", "OBSERVER STATE B")]:
            before = len(notes)
            ack_t = target.command(action, value)
            pump(1.0)
            new = notes[before:]
            latencies[action] = {
                "count": len(new),
                "first_latency_ms": round((new[0][0] - ack_t) * 1000, 1)
                if new else None,
                "notifications": sorted({n[1] for n in new})}
            print(f"  observer {action}: {latencies[action]}")
        result["mutations"] = latencies
        result["total_notifications"] = len(notes)
        # restore
        target.command("text", "RingText01")
        target.command("button", "RingBtn01")
        target.command("label", "RING BUFFER STATE A")
        pump(0.3)

        # incremental re-read of one control vs full extract
        controls = [el for kind, el in elems if kind == "control"]
        if controls:
            el = controls[0]
            attrs = [AS.kAXRoleAttribute, AS.kAXEnabledAttribute,
                     AS.kAXPositionAttribute, AS.kAXSizeAttribute,
                     AS.kAXTitleAttribute, AS.kAXDescriptionAttribute,
                     AS.kAXValueAttribute, AS.kAXChildrenAttribute]
            multi = AS.AXUIElementCopyMultipleAttributeValues
            add_row("ax_incremental_one_element",
                    [timed(lambda: multi(el, list(attrs), 0, None))[0]
                     for _ in range(50)])
            add_row("ax_full_extract_compare",
                    [timed(lambda: desktop.extract_ui_kdl(vd.bounds))[0]
                     for _ in range(30)])
        DETAILS["ax_observer"] = result
        fired = sum(v["count"] for v in latencies.values())
        return (f"notifications={fired} "
                f"latencies={json.dumps(latencies)}")

    block("ax_observer", observer_block)

    # ---- 4. end-to-end slice vs on-demand baseline ----
    def e2e_block():
        ring.frames.clear()
        ax_ring.clear()
        stop = threading.Event()

        def ax_thread():
            while not stop.is_set():
                kdl = desktop.extract_ui_kdl(vd.bounds)
                t = time.monotonic()
                with ax_lock:
                    ax_ring.append((t, kdl))
                    while ax_ring and ax_ring[0][0] < t - 5.0:
                        ax_ring.popleft()
                stop.wait(0.1)

        th_f = threading.Thread(
            target=paced_capture, args=(vd, ring, 20, 6.0, stop),
            daemon=True)
        th_a = threading.Thread(target=ax_thread, daemon=True)
        th_f.start()
        th_a.start()
        time.sleep(1.5)  # rings populate / settle

        def slice_both():
            f = ring.latest_stable()
            with ax_lock:
                a = ax_ring[-1] if ax_ring else None
            return f, a

        slice_costs, ages_f, ages_a = [], [], []
        for _ in range(100):
            ms, (f, a) = timed(slice_both)
            now = time.monotonic()
            slice_costs.append(ms)
            ages_f.append((now - f[0]) * 1000)
            ages_a.append((now - a[0]) * 1000)
            time.sleep(0.01)
        add_row("e2e_slice_stable_frame_plus_ax", slice_costs,
                f"frame_age_median={statistics.median(ages_f):.1f}ms "
                f"ax_age_median={statistics.median(ages_a):.1f}ms")
        DETAILS["e2e_slice"] = {
            "frame_age_median_ms": round(statistics.median(ages_f), 1),
            "ax_age_median_ms": round(statistics.median(ages_a), 1)}
        stop.set()
        th_f.join(timeout=5)
        th_a.join(timeout=5)

        def on_demand():
            jpeg = capture_jpeg_bytes(vd)
            kdl = desktop.extract_ui_kdl(vd.bounds)
            return jpeg, kdl
        add_row("e2e_on_demand_capture_plus_extract",
                [timed(on_demand)[0] for _ in range(30)])
        return json.dumps(DETAILS["e2e_slice"])

    block("e2e_slice", e2e_block)

    target.stop()

    print("\n| measurement | n | median_ms | p95_ms | max_ms | extra |")
    print("|---|---:|---:|---:|---:|---|")
    for r in ROWS:
        print(f"| {r['label']} | {r['n']} | {r['median']:.3f} | "
              f"{r['p95']:.3f} | {r['max']:.3f} | {r['extra']} |")
    print("DETAILS " + json.dumps(DETAILS, ensure_ascii=False, default=str))
    print("SUMMARY " + json.dumps(
        {"setup": True, "blocks": BLOCKS}, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--target-app":
        target_app_main(sys.argv[2], float(sys.argv[3]), float(sys.argv[4]))
    else:
        raise SystemExit(main())
