"""U6: capture/extract performance budget (macOS CI experiment).

Measures, on a 1280x800@60 virtual display (desktop.VirtualDesktop,
bounds asserted):

  1. capture_jpeg_b64 on the empty display (+ JPEG byte size)
  2. extract_ui_kdl on the empty display
  3. capture + extract with a target app (~20 controls) on the display
  4. capture at JPEG quality 0.4 / 0.65 / 0.85 (target app present):
     byte size + latency, interleaved round-robin
  5. combined prefill-prep (capture+extract): sequential vs concurrent
     threads, interleaved, against the ~15 ms claim
  6. sustained capture loop for 5 s: achieved FPS (target app present)
  7. (best effort) extract_ui_kdl timing with real TextEdit on the
     primary display; failure here is reported, never fatal. This does
     NOT test moving TextEdit onto the virtual display (that is U5);
     the extraction bounds are the primary display's, so the AX tree
     cost of a real app is what is measured.

Each timed block runs >= 30 iterations after excluded warmups and
reports median / p95 (nearest-rank) / max in milliseconds. The cursor
overlay is deliberately not created, to isolate capture+extract cost.

PASS/FAIL per block means "the measurement completed and its outputs
validated" (JPEG header, KDL shape, target controls actually seen).
Whether the 15 ms claim holds is reported separately
(CLAIM_15MS line), not folded into PASS/FAIL. Exit code is non-zero
only on setup failure (imports, virtual display, target app spawn);
a failed measurement block is reported and the run continues.

Usage: uv run python experiments/perf/perf_bench.py
"""

import base64
import json
import math
import os
import platform
import signal
import statistics
import subprocess
import sys
import tempfile
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

N = 50            # iterations per timed block (>= 30 required)
N_TEXTEDIT = 30   # real-app AX tree may be slow; still >= 30
WARMUP = 5
WARMUP_TEXTEDIT = 3
SUSTAINED_S = 5.0
CLAIM_MS = 15.0
QUALITIES = (0.4, 0.65, 0.85)
TARGET_CONTROLS = 20

BLOCKS = {}   # block name -> bool
ROWS = []     # table rows: dict(label, n, median, p95, max, extra)


# ---------------------------------------------------------------- stats

def percentile_nearest_rank(sorted_vals, q):
    """Nearest-rank percentile: ceil(q*n)-th smallest (1-indexed)."""
    if not sorted_vals:
        return float("nan")
    rank = max(1, math.ceil(q * len(sorted_vals)))
    return sorted_vals[min(rank, len(sorted_vals)) - 1]


def stats_ms(samples_ms):
    s = sorted(samples_ms)
    return {
        "n": len(s),
        "median": statistics.median(s),
        "p95": percentile_nearest_rank(s, 0.95),
        "max": s[-1],
        "min": s[0],
        "mean": statistics.fmean(s),
    }


def add_row(label, samples_ms, extra=""):
    st = stats_ms(samples_ms)
    ROWS.append({"label": label, "extra": extra, **st})
    print(f"  {label}: n={st['n']} median={st['median']:.2f}ms "
          f"p95={st['p95']:.2f}ms max={st['max']:.2f}ms "
          f"min={st['min']:.2f}ms mean={st['mean']:.2f}ms {extra}",
          flush=True)
    return st


def print_table():
    print("\n| measurement | n | median_ms | p95_ms | max_ms | extra |")
    print("|---|---:|---:|---:|---:|---|")
    for r in ROWS:
        print(f"| {r['label']} | {r['n']} | {r['median']:.2f} | "
              f"{r['p95']:.2f} | {r['max']:.2f} | {r['extra']} |")
    print(flush=True)


def block(name, fn):
    """Run one measurement block; report PASS/FAIL, never abort the run."""
    try:
        detail = fn()
        BLOCKS[name] = True
        print(f"PASS {name}: {detail}", flush=True)
        return detail
    except Exception as e:  # noqa: BLE001 - report, don't abort the survey
        BLOCKS[name] = False
        print(f"FAIL {name}: {type(e).__name__}: {e}", flush=True)
        traceback.print_exc(limit=3)
        return None


def timed(fn):
    t0 = time.perf_counter_ns()
    out = fn()
    return (time.perf_counter_ns() - t0) / 1e6, out


def jpeg_bytes_of_b64(b64):
    """Decoded JPEG size from the base64 string, without decoding.

    Validated once against a real decode in main(); used in the
    sustained loop so decoding does not distort the FPS figure.
    """
    padding = len(b64) - len(b64.rstrip("="))
    return len(b64) * 3 // 4 - padding


def check_jpeg_b64(b64):
    # Validate the JPEG SOI marker (FF D8) by decoding only the head;
    # a fixed base64 prefix would depend on the third byte.
    assert isinstance(b64, str) and len(b64) >= 4 \
        and base64.b64decode(b64[:4])[:2] == b"\xff\xd8", \
        f"capture did not return JPEG base64 (prefix={str(b64)[:16]!r})"
    return jpeg_bytes_of_b64(b64)


def kdl_counts(kdl):
    lines = kdl.splitlines()
    assert lines and lines[0].startswith("// display:"), \
        f"unexpected KDL head: {lines[:1]}"
    wins = sum(1 for ln in lines if ln.startswith("win "))
    elems = sum(1 for ln in lines if ln.startswith("  "))
    return wins, elems, len(lines), len(kdl)


def size_extra(sizes):
    return (f"jpeg_bytes median={int(statistics.median(sizes))} "
            f"min={min(sizes)} max={max(sizes)}")


# ------------------------------------------------------------ target app

def target_app_main(workdir: str, cocoa_x: float, cocoa_y: float) -> None:
    """Child process: 900x600 window with exactly 20 controls.

    8 buttons, 4 checkboxes, 4 text fields, 4 popup buttons, in a
    5x4 grid. Writes a ready file, then runs until terminated
    (180 s self-timeout as a backstop).
    """
    from Cocoa import (NSApplication, NSApplicationActivationPolicyAccessory,
                       NSBackingStoreBuffered, NSButton, NSObject,
                       NSPopUpButton, NSTextField, NSTimer, NSWindow,
                       NSWindowStyleMaskTitled)
    import Quartz

    work = Path(workdir)

    class Handler(NSObject):
        def timeout_(self, timer):
            NSApplication.sharedApplication().terminate_(None)

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    handler = Handler.alloc().init()

    class FreeWindow(NSWindow):
        # NSWindow otherwise constrains the frame onto the primary
        # screen (native_smoke.py pattern, verified on CI 2026-12-22),
        # which keeps the window off the virtual display entirely.
        def constrainFrameRect_toScreen_(self, frameRect, screen):
            return frameRect

    window = FreeWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        Quartz.CGRectMake(cocoa_x, cocoa_y, 900, 600),
        NSWindowStyleMaskTitled, NSBackingStoreBuffered, False)
    window.setTitle_("agent-desktop perf target")
    content = window.contentView()

    # Checkbox button-type constant name varies across PyObjC versions.
    import Cocoa
    switch_type = getattr(Cocoa, "NSButtonTypeSwitch",
                          getattr(Cocoa, "NSSwitchButton", 3))

    kinds = ["btn", "btn", "chk", "input", "select"] * 4  # 20 controls
    counters = {}
    for i, kind in enumerate(kinds):
        counters[kind] = counters.get(kind, 0) + 1
        idx = counters[kind]
        col, row = i % 5, i // 5
        frame = Quartz.CGRectMake(40 + col * 170, 60 + row * 130, 150, 36)
        if kind == "btn":
            ctl = NSButton.alloc().initWithFrame_(frame)
            ctl.setTitle_(f"PerfBtn{idx:02d}")
        elif kind == "chk":
            ctl = NSButton.alloc().initWithFrame_(frame)
            ctl.setButtonType_(switch_type)
            ctl.setTitle_(f"PerfChk{idx:02d}")
            ctl.setState_(1 if idx % 2 else 0)
        elif kind == "input":
            ctl = NSTextField.alloc().initWithFrame_(frame)
            ctl.setStringValue_(f"PerfText{idx:02d}")
        else:  # select
            ctl = NSPopUpButton.alloc().initWithFrame_pullsDown_(frame, False)
            ctl.addItemsWithTitles_([f"PerfOpt{idx:02d}A",
                                     f"PerfOpt{idx:02d}B",
                                     f"PerfOpt{idx:02d}C"])
        content.addSubview_(ctl)
    assert len(kinds) == TARGET_CONTROLS

    window.setFrame_display_(
        Quartz.CGRectMake(cocoa_x, cocoa_y, 900, 628), True)
    window.orderFrontRegardless()
    app.activateIgnoringOtherApps_(True)

    NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
        180.0, handler, "timeout:", None, False)
    frame = window.frame()
    screen = window.screen()
    sframe = screen.frame() if screen else None
    (work / "ready").write_text(json.dumps({
        "pid": os.getpid(),
        "controls": TARGET_CONTROLS,
        "window_frame_cocoa": [frame.origin.x, frame.origin.y,
                               frame.size.width, frame.size.height],
        "screen_frame_cocoa": ([sframe.origin.x, sframe.origin.y,
                                sframe.size.width, sframe.size.height]
                               if sframe else None),
        "is_visible": bool(window.isVisible()),
    }), encoding="utf-8")
    app.run()


# ------------------------------------------------------------------ main

def main() -> int:
    print(f"platform: {platform.platform()} machine={platform.machine()}")
    print(f"macOS: {platform.mac_ver()[0]} python: {platform.python_version()}")
    print(f"config: n={N} (textedit n={N_TEXTEDIT}) warmup={WARMUP} "
          f"sustained={SUSTAINED_S}s claim={CLAIM_MS}ms "
          f"qualities={QUALITIES} target_controls={TARGET_CONTROLS}")

    # ---- setup (failure here is the only non-zero exit) ----
    try:
        from Cocoa import (NSApplication,
                           NSApplicationActivationPolicyAccessory, NSScreen)
        import Quartz
        from ApplicationServices import AXIsProcessTrusted
        from desktop import VirtualDesktop, extract_ui_kdl

        app = NSApplication.sharedApplication()
        app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
        print(f"AXIsProcessTrusted={AXIsProcessTrusted()}")
        if hasattr(Quartz, "CGPreflightScreenCaptureAccess"):
            print("CGPreflightScreenCaptureAccess="
                  f"{Quartz.CGPreflightScreenCaptureAccess()}")

        vd = VirtualDesktop(1280, 800, refresh_rate=60.0)
        assert vd.bounds[2:] == (1280, 800), f"bounds={vd.bounds}"
        print(f"virtual_display: display_id={vd.display_id} "
              f"bounds={vd.bounds} "
              f"active={Quartz.CGDisplayIsActive(vd.display_id)} "
              f"online={Quartz.CGDisplayIsOnline(vd.display_id)}")

        # Validate the no-decode JPEG size formula once, for real.
        probe = vd.capture_jpeg_b64()
        assert jpeg_bytes_of_b64(probe) == len(base64.b64decode(probe)), \
            "jpeg size formula mismatch"
        print(f"jpeg size formula verified (probe {len(base64.b64decode(probe))} bytes)")
    except Exception as e:  # noqa: BLE001 - setup failure: report + exit 1
        print(f"FAIL setup: {type(e).__name__}: {e}", flush=True)
        traceback.print_exc(limit=5)
        print("SUMMARY " + json.dumps({"setup": False, "blocks": BLOCKS}))
        return 1

    claim = {}
    sustained_fps = None
    target_ok = False

    # ---- 1+2: empty display, capture/extract interleaved ----
    def empty_block():
        for _ in range(WARMUP):
            check_jpeg_b64(vd.capture_jpeg_b64())
            extract_ui_kdl(vd.bounds)
        cap_ms, ext_ms, sizes = [], [], []
        wins = elems = lines = chars = 0
        for _ in range(N):
            ms, b64 = timed(lambda: vd.capture_jpeg_b64())
            cap_ms.append(ms)
            sizes.append(check_jpeg_b64(b64))
            ms, kdl = timed(lambda: extract_ui_kdl(vd.bounds))
            ext_ms.append(ms)
            wins, elems, lines, chars = kdl_counts(kdl)
        add_row("capture_empty_q065", cap_ms, size_extra(sizes))
        add_row("extract_empty", ext_ms,
                f"windows={wins} elements={elems} lines={lines} kdl_chars={chars}")
        return (f"capture median={statistics.median(cap_ms):.2f}ms "
                f"extract median={statistics.median(ext_ms):.2f}ms "
                f"jpeg_bytes_median={int(statistics.median(sizes))} "
                f"windows_on_empty_display={wins}")

    block("empty_capture_extract", empty_block)

    # ---- spawn target app (setup for blocks 3-6) ----
    vx, vy, vw, vh = vd.bounds
    primary_h = NSScreen.screens()[0].frame().size.height
    # Window at local (100, 80), 900x600 content (+28 title bar).
    cocoa_x = vx + 100
    cocoa_y = primary_h - (vy + 80 + 600)
    tmp = tempfile.TemporaryDirectory()
    proc = subprocess.Popen(
        [sys.executable, __file__, "--target-app", tmp.name,
         str(cocoa_x), str(cocoa_y)])
    try:
        ready = Path(tmp.name) / "ready"
        for _ in range(100):
            if ready.exists():
                break
            time.sleep(0.1)
        if not ready.exists():
            raise RuntimeError("target app did not become ready in 10s")
        info = json.loads(ready.read_text())
        print(f"target ready: {info} primary_h={primary_h} "
              f"requested_cocoa=({cocoa_x}, {cocoa_y})")
        time.sleep(0.5)  # let the window server / AX settle
        kdl = extract_ui_kdl(vd.bounds)
        print("--- ui kdl (perf target running) ---\n" + kdl +
              "\n------------------------------------")
        wins, elems, _, _ = kdl_counts(kdl)
        print(f"target sanity: windows={wins} elements={elems} "
              f"(controls placed={TARGET_CONTROLS})")
        if elems < 10:
            raise RuntimeError(
                f"AX extraction saw only {elems} elements for a "
                f"{TARGET_CONTROLS}-control window; target placement "
                f"or AX visibility is broken, timings would be meaningless")
        target_ok = True
    except Exception as e:  # noqa: BLE001 - setup failure for blocks 3-6
        print(f"FAIL target_setup: {type(e).__name__}: {e}", flush=True)
        traceback.print_exc(limit=3)
        BLOCKS["target_setup"] = False

    if target_ok:
        BLOCKS["target_setup"] = True

        # ---- 3: capture + extract with target app, interleaved ----
        def target_block():
            for _ in range(WARMUP):
                check_jpeg_b64(vd.capture_jpeg_b64())
                extract_ui_kdl(vd.bounds)
            cap_ms, ext_ms, sizes = [], [], []
            wins = elems = lines = chars = 0
            for _ in range(N):
                ms, b64 = timed(lambda: vd.capture_jpeg_b64())
                cap_ms.append(ms)
                sizes.append(check_jpeg_b64(b64))
                ms, kdl = timed(lambda: extract_ui_kdl(vd.bounds))
                ext_ms.append(ms)
                wins, elems, lines, chars = kdl_counts(kdl)
            assert elems >= 10, f"elements dropped to {elems} mid-block"
            add_row("capture_target_q065", cap_ms, size_extra(sizes))
            add_row("extract_target", ext_ms,
                    f"windows={wins} elements={elems} lines={lines} "
                    f"kdl_chars={chars}")
            return (f"capture median={statistics.median(cap_ms):.2f}ms "
                    f"extract median={statistics.median(ext_ms):.2f}ms "
                    f"jpeg_bytes_median={int(statistics.median(sizes))} "
                    f"elements={elems}")

        block("target_capture_extract", target_block)

        # ---- 4: JPEG quality sweep, interleaved round-robin ----
        def quality_block():
            for q in QUALITIES:
                for _ in range(WARMUP):
                    check_jpeg_b64(vd.capture_jpeg_b64(quality=q))
            samples = {q: [] for q in QUALITIES}
            sizes = {q: [] for q in QUALITIES}
            for _ in range(N):
                for q in QUALITIES:
                    ms, b64 = timed(lambda q=q: vd.capture_jpeg_b64(quality=q))
                    samples[q].append(ms)
                    sizes[q].append(check_jpeg_b64(b64))
            detail = []
            for q in QUALITIES:
                add_row(f"capture_target_sweep_q{int(q * 100):03d}", samples[q],
                        size_extra(sizes[q]))
                detail.append(
                    f"q={q}: median={statistics.median(samples[q]):.2f}ms "
                    f"bytes_median={int(statistics.median(sizes[q]))}")
            return "; ".join(detail)

        block("quality_sweep", quality_block)

        # ---- 5: prefill-prep sequential vs concurrent, interleaved ----
        def prefill_block():
            def seq_once():
                b64 = vd.capture_jpeg_b64()
                kdl = extract_ui_kdl(vd.bounds)
                return b64, kdl

            with ThreadPoolExecutor(max_workers=2) as pool:
                def conc_once():
                    f_cap = pool.submit(vd.capture_jpeg_b64)
                    f_ext = pool.submit(extract_ui_kdl, vd.bounds)
                    return f_cap.result(), f_ext.result()

                for _ in range(WARMUP):
                    seq_once()
                    conc_once()
                seq_ms, conc_ms = [], []
                for _ in range(N):
                    ms, (b64, kdl) = timed(seq_once)
                    check_jpeg_b64(b64)
                    kdl_counts(kdl)
                    seq_ms.append(ms)
                    ms, (b64, kdl) = timed(conc_once)
                    check_jpeg_b64(b64)
                    kdl_counts(kdl)
                    conc_ms.append(ms)
            seq = add_row("prefill_seq_target", seq_ms,
                          f"vs_claim_{CLAIM_MS:.0f}ms: "
                          f"median_ratio={statistics.median(seq_ms) / CLAIM_MS:.2f}x")
            conc = add_row("prefill_concurrent_target", conc_ms,
                           f"vs_claim_{CLAIM_MS:.0f}ms: "
                           f"median_ratio={statistics.median(conc_ms) / CLAIM_MS:.2f}x")
            claim.update({
                "seq_median_ms": round(seq["median"], 2),
                "seq_p95_ms": round(seq["p95"], 2),
                "concurrent_median_ms": round(conc["median"], 2),
                "concurrent_p95_ms": round(conc["p95"], 2),
                "median_le_15ms_seq": seq["median"] <= CLAIM_MS,
                "p95_le_15ms_seq": seq["p95"] <= CLAIM_MS,
                "median_le_15ms_concurrent": conc["median"] <= CLAIM_MS,
                "p95_le_15ms_concurrent": conc["p95"] <= CLAIM_MS,
            })
            print(f"CLAIM_15MS: sequential median={seq['median']:.2f}ms "
                  f"p95={seq['p95']:.2f}ms | concurrent "
                  f"median={conc['median']:.2f}ms p95={conc['p95']:.2f}ms | "
                  f"claim={CLAIM_MS:.0f}ms "
                  f"median_holds_seq={claim['median_le_15ms_seq']} "
                  f"p95_holds_seq={claim['p95_le_15ms_seq']} "
                  f"median_holds_concurrent={claim['median_le_15ms_concurrent']} "
                  f"p95_holds_concurrent={claim['p95_le_15ms_concurrent']}",
                  flush=True)
            return (f"seq median={seq['median']:.2f}ms "
                    f"concurrent median={conc['median']:.2f}ms "
                    f"claim={CLAIM_MS:.0f}ms")

        block("prefill_prep", prefill_block)

        # ---- 6: sustained capture, 5 s, no pacing ----
        def sustained_block():
            nonlocal sustained_fps
            for _ in range(WARMUP):
                check_jpeg_b64(vd.capture_jpeg_b64())
            frame_ms, sizes = [], []
            start = time.perf_counter()
            deadline = start + SUSTAINED_S
            while time.perf_counter() < deadline:
                ms, b64 = timed(lambda: vd.capture_jpeg_b64())
                frame_ms.append(ms)
                sizes.append(check_jpeg_b64(b64))
            elapsed = time.perf_counter() - start
            sustained_fps = len(frame_ms) / elapsed
            mb_per_s = sum(sizes) / elapsed / 1e6
            add_row("capture_sustained_5s_target", frame_ms,
                    f"frames={len(frame_ms)} elapsed_s={elapsed:.2f} "
                    f"fps={sustained_fps:.1f} "
                    f"jpeg_bytes_median={int(statistics.median(sizes))} "
                    f"throughput_MB_s={mb_per_s:.2f}")
            print(f"SUSTAINED_FPS: {sustained_fps:.1f} "
                  f"({len(frame_ms)} frames in {elapsed:.2f}s, "
                  f"{mb_per_s:.2f} MB/s of JPEG)", flush=True)
            return (f"fps={sustained_fps:.1f} frames={len(frame_ms)} "
                    f"elapsed={elapsed:.2f}s")

        block("sustained_capture", sustained_block)

    # ---- stop target before TextEdit so it cannot pollute that timing
    #      (it is on the virtual display, TextEdit timing uses primary
    #      bounds, but keep the machine state clean regardless) ----
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
    tmp.cleanup()

    # ---- 7: TextEdit real-app extract (best effort, never fatal) ----
    def textedit_block():
        def textedit_windows():
            wins = Quartz.CGWindowListCopyWindowInfo(
                Quartz.kCGWindowListOptionOnScreenOnly
                | Quartz.kCGWindowListExcludeDesktopElements,
                Quartz.kCGNullWindowID) or []
            return [w for w in wins
                    if w.get("kCGWindowOwnerName") == "TextEdit"
                    and (w.get("kCGWindowBounds") or {}).get("Width", 0) > 50]

        pre_existing = textedit_windows()
        launched_pid = None
        try:
            if not pre_existing:
                subprocess.run(["open", "-a", "TextEdit"],
                               timeout=15, check=False)
                for _ in range(100):
                    found = textedit_windows()
                    if found:
                        launched_pid = found[0].get("kCGWindowOwnerPID")
                        break
                    time.sleep(0.1)
                if not textedit_windows():
                    raise RuntimeError(
                        "TextEdit produced no on-screen window in 10s "
                        "(first-launch UI or launch failure on CI)")
            found = textedit_windows()
            print(f"textedit windows: "
                  f"{[{k: w.get(k) for k in ('kCGWindowName', 'kCGWindowBounds', 'kCGWindowOwnerPID')} for w in found]} "
                  f"pre_existing={bool(pre_existing)}")
            time.sleep(0.5)

            # Extract over the primary display's bounds: TextEdit lives
            # there (moving it to the virtual display is U5, not U6).
            pb = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID())
            primary_bounds = (int(pb.origin.x), int(pb.origin.y),
                              int(pb.size.width), int(pb.size.height))
            print(f"textedit extract bounds (primary)={primary_bounds}")

            for _ in range(WARMUP_TEXTEDIT):
                extract_ui_kdl(primary_bounds)
            ext_ms = []
            wins = elems = lines = chars = 0
            for _ in range(N_TEXTEDIT):
                ms, kdl = timed(lambda: extract_ui_kdl(primary_bounds))
                ext_ms.append(ms)
                wins, elems, lines, chars = kdl_counts(kdl)
            assert textedit_windows(), "TextEdit window vanished mid-block"
            add_row("extract_textedit_primary", ext_ms,
                    f"windows={wins} elements={elems} lines={lines} "
                    f"kdl_chars={chars} "
                    f"element_cap_120_hit={elems >= 120}")
            return (f"extract median={statistics.median(ext_ms):.2f}ms "
                    f"windows={wins} elements={elems} "
                    f"(primary display, incl. any other primary windows)")
        finally:
            # Only quit a TextEdit we launched; never kill a pre-existing one.
            if launched_pid:
                try:
                    os.kill(launched_pid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    pass

    block("textedit_extract", textedit_block)

    print_table()
    summary = {
        "setup": True,
        "target_setup": target_ok,
        "blocks": BLOCKS,
        "claim_15ms": claim or None,
        "sustained_fps": (round(sustained_fps, 1)
                          if sustained_fps is not None else None),
    }
    print("SUMMARY " + json.dumps(summary, ensure_ascii=False), flush=True)
    # Non-zero only on setup failure (virtual display handled above;
    # target app spawn/placement is setup for blocks 3-6).
    return 0 if target_ok else 1


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--target-app":
        target_app_main(sys.argv[2], float(sys.argv[3]), float(sys.argv[4]))
    else:
        raise SystemExit(main())
