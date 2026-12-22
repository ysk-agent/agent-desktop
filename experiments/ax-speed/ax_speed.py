"""AX extraction speedups (macOS CI experiment, separate workflow).

Baseline (U6): extract empty 2.93ms, 20-control target 45.65ms,
TextEdit 62.36ms median on macos-15-intel. Hypothesis: per-element,
per-attribute AX IPC round trips dominate (~2ms/element).

Variants, all reimplemented here (desktop.py imported read-only for
VirtualDesktop + baseline extract_ui_kdl), same 20-control target app
as experiments/perf (900x600 window on the virtual display):

  1. baseline          desktop.extract_ui_kdl as-is
  2. batched           one AXUIElementCopyMultipleAttributeValues per
                       element, all attributes at once
  3. batched_minimal   batched [role, children] first; only mapped-role
                       elements fetch [enabled, position, size, title,
                       value] (+description only if title empty)
  4. pruning           batched_minimal + do not fetch children of
                       mapped-role (leaf) elements, depth cap 6
  5. cached_refs       element tree built once; re-extraction re-reads
                       attributes only, no children/window discovery
  6. parallel_windows  second target window added; per-window
                       extraction in threads vs sequential pair baseline

Every variant's KDL is diffed against baseline output; speed without
equivalence is reported as such, not as a win. Variants are timed
interleaved round-robin (rotating order) to share runner drift,
n>=30 after warmups, median/p95/max. A breakdown run counts AX calls
and time split (window discovery / children / attributes) for the
baseline-shaped single-attribute path vs batched_minimal.

TextEdit on the primary display is best-effort, never fatal.

Usage: uv run python experiments/ax-speed/ax_speed.py
"""

import difflib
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

N = 40
WARMUP = 5
MAX_DEPTH = 12
MAX_ELEMENTS = 120

ROWS = []
BLOCKS = {}

# Set in main() after macOS imports succeed.
AS = None
Quartz = None
desktop = None
escape_kdl_string = None

# Breakdown instrumentation (counts + ns), reset per breakdown run.
INSTR = None


def instr(kind, ns):
    if INSTR is not None:
        c = INSTR.setdefault(kind, {"calls": 0, "ns": 0})
        c["calls"] += 1
        c["ns"] += ns


# ---------------------------------------------------------------- stats

def percentile_nearest_rank(sorted_vals, q):
    rank = max(1, math.ceil(q * len(sorted_vals)))
    return sorted_vals[min(rank, len(sorted_vals)) - 1]


def add_row(label, samples_ms, extra=""):
    s = sorted(samples_ms)
    row = {"label": label, "n": len(s), "median": statistics.median(s),
           "p95": percentile_nearest_rank(s, 0.95), "max": s[-1],
           "min": s[0], "mean": statistics.fmean(s), "extra": extra}
    ROWS.append(row)
    print(f"  {label}: n={row['n']} median={row['median']:.2f}ms "
          f"p95={row['p95']:.2f}ms max={row['max']:.2f}ms "
          f"min={row['min']:.2f}ms {extra}", flush=True)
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


def kdl_elems(kdl):
    return sum(1 for ln in kdl.splitlines() if ln.startswith("  "))


def diff_report(name, baseline_kdl, variant_kdl):
    if baseline_kdl == variant_kdl:
        print(f"  equivalence {name}: IDENTICAL "
              f"({len(baseline_kdl.splitlines())} lines)", flush=True)
        return {"variant": name, "identical": True, "diff_lines": 0}
    diff = list(difflib.unified_diff(
        baseline_kdl.splitlines(), variant_kdl.splitlines(),
        lineterm="", n=0))
    changed = [d for d in diff if d[:1] in "+-" and d[:3] not in ("+++", "---")]
    print(f"  equivalence {name}: DIFFERS, {len(changed)} changed lines",
          flush=True)
    for d in changed[:20]:
        print(f"    {d}", flush=True)
    return {"variant": name, "identical": False,
            "diff_lines": len(changed), "sample": changed[:20]}


# ------------------------------------------------------------- AX helpers

def ax_attr(el, attr, kind="attr_single"):
    t0 = time.perf_counter_ns()
    err, val = AS.AXUIElementCopyAttributeValue(el, attr, None)
    instr(kind, time.perf_counter_ns() - t0)
    return val if err == 0 else None


def ax_multi(el, attrs, kind="attr_multi"):
    """One batched call. Missing attributes come back as placeholders
    (NSNull / error values) when stop-on-error is off; normalise any
    value that is not a plausible AX return to None per-attribute at
    the call sites that care about type."""
    t0 = time.perf_counter_ns()
    fn = getattr(AS, "AXUIElementCopyMultipleAttributeValues", None)
    if fn is None:
        raise RuntimeError(
            "AXUIElementCopyMultipleAttributeValues not exposed by "
            "ApplicationServices in this PyObjC build")
    err, vals = fn(el, list(attrs), 0, None)
    instr(kind, time.perf_counter_ns() - t0)
    if err != 0 or vals is None:
        return [None] * len(attrs)
    vals = list(vals)
    if len(vals) < len(attrs):
        vals += [None] * (len(attrs) - len(vals))
    return vals


def is_null(v):
    return v is None or type(v).__name__ == "NSNull"


def as_str(v):
    return v if isinstance(v, str) else None


def as_list(v):
    # PyObjC NSArray is not a list/tuple instance; iterate it directly.
    # NSNull / scalar placeholders raise TypeError -> empty.
    if v is None or isinstance(v, (str, bytes)):
        return []
    try:
        return list(v)
    except TypeError:
        return []


def bounds_from(pos, size):
    if is_null(pos) or is_null(size):
        return None
    try:
        ok1, pt = AS.AXValueGetValue(pos, AS.kAXValueCGPointType, None)
        ok2, sz = AS.AXValueGetValue(size, AS.kAXValueCGSizeType, None)
    except Exception:  # noqa: BLE001 - placeholder value, not AXValue
        return None
    if ok1 and ok2:
        return (int(pt.x), int(pt.y), int(sz.width), int(sz.height))
    return None


def ax_bounds_single(el):
    return bounds_from(ax_attr(el, AS.kAXPositionAttribute),
                       ax_attr(el, AS.kAXSizeAttribute))


# ------------------------------------------------------- window discovery
# Mirrors desktop.extract_ui_kdl's discovery exactly (same filtering,
# same wid matching), shared by all reimplemented variants.

def discover_windows(bounds):
    t0 = time.perf_counter_ns()
    vx, vy, vw, vh = bounds
    v_right, v_bottom = vx + vw, vy + vh
    wins = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly
        | Quartz.kCGWindowListExcludeDesktopElements,
        Quartz.kCGNullWindowID) or []
    pids = {}
    cg_windows = []
    for w in wins:
        b = w.get("kCGWindowBounds", {})
        wx, wy = int(b.get("X", 0)), int(b.get("Y", 0))
        ww, wh = int(b.get("Width", 0)), int(b.get("Height", 0))
        if vx <= wx + ww // 2 < v_right and vy <= wy + wh // 2 < v_bottom \
                and ww > 50 and wh > 50:
            pid = w.get("kCGWindowOwnerPID")
            if pid:
                cg_windows.append({"pid": pid,
                                   "wid": w.get("kCGWindowNumber"),
                                   "bounds": (wx, wy, ww, wh),
                                   "used": False})
                if pid not in pids:
                    pids[pid] = w.get("kCGWindowOwnerName", "App")
    found = []
    for pid, app_name in pids.items():
        app_ref = AS.AXUIElementCreateApplication(pid)
        for ax_win in as_list(ax_attr(app_ref, AS.kAXWindowsAttribute,
                                      kind="discovery")):
            wb = bounds_from(
                ax_attr(ax_win, AS.kAXPositionAttribute, kind="discovery"),
                ax_attr(ax_win, AS.kAXSizeAttribute, kind="discovery"))
            if not wb or not (vx <= wb[0] + wb[2] // 2 < v_right
                              and vy <= wb[1] + wb[3] // 2 < v_bottom):
                continue
            wid, best, best_diff = None, None, None
            for cand in cg_windows:
                if cand["pid"] != pid or cand["used"] or not cand["wid"]:
                    continue
                diffs = [abs(a - b) for a, b in zip(wb, cand["bounds"])]
                if max(diffs) <= 4 and (best_diff is None
                                        or sum(diffs) < best_diff):
                    best, best_diff = cand, sum(diffs)
            if best is not None:
                best["used"] = True
                wid = int(best["wid"])
            found.append({"pid": pid, "app_name": app_name,
                          "ax_win": ax_win, "wb": wb, "wid": wid})
    instr("discovery_total", time.perf_counter_ns() - t0)
    return found


def win_header(win, bounds, title):
    vx, vy = bounds[0], bounds[1]
    wb = win["wb"]
    wid_str = f" wid={win['wid']}" if win["wid"] is not None else ""
    t = escape_kdl_string(str(title or win["app_name"])[:30])
    return (f'win "{t}" pid={win["pid"]}{wid_str} '
            f'x={wb[0]-vx} y={wb[1]-vy} w={wb[2]} h={wb[3]} {{')


def elem_line(role, label, eid, cx, cy, val):
    lbl = escape_kdl_string(str(label or "")[:35])
    v_str = ""
    if isinstance(val, str) and val:
        v_str = f' val="{escape_kdl_string(str(val)[:20])}"'
    return f'  {role} "{lbl}" id={eid} x={cx} y={cy}{v_str}'


# ------------------------------------------------------------- variants
# Each returns KDL text. Element emission rules replicate
# desktop.extract_ui_kdl exactly; only attribute fetching / traversal
# differs.

ROLE_MAP = None  # desktop.ROLE_MAP, set in main


def extract_batched(bounds, minimal=False, pruning=False):
    vx, vy, vw, vh = bounds
    lines = [f"// display: {vw}x{vh}"]
    eid = 1
    for win in discover_windows(bounds):
        title = ax_attr(win["ax_win"], AS.kAXTitleAttribute)
        lines.append(win_header(win, bounds, title))
        queue = [(win["ax_win"], 0)]
        while queue and eid <= MAX_ELEMENTS:
            curr, depth = queue.pop(0)
            if depth > MAX_DEPTH:
                continue
            if minimal or pruning:
                role_raw, children = ax_multi(
                    curr, [AS.kAXRoleAttribute, AS.kAXChildrenAttribute],
                    kind="children_multi")
                role = ROLE_MAP.get(as_str(role_raw))
                enabled = pos = size = title_v = desc = val = None
                if role:
                    enabled, pos, size, title_v, val = ax_multi(curr, [
                        AS.kAXEnabledAttribute, AS.kAXPositionAttribute,
                        AS.kAXSizeAttribute, AS.kAXTitleAttribute,
                        AS.kAXValueAttribute])
                    if not as_str(title_v):
                        desc = ax_attr(curr, AS.kAXDescriptionAttribute)
            else:
                (role_raw, enabled, pos, size, title_v, desc, val,
                 children) = ax_multi(curr, [
                     AS.kAXRoleAttribute, AS.kAXEnabledAttribute,
                     AS.kAXPositionAttribute, AS.kAXSizeAttribute,
                     AS.kAXTitleAttribute, AS.kAXDescriptionAttribute,
                     AS.kAXValueAttribute, AS.kAXChildrenAttribute],
                     kind="children_multi")
                role = ROLE_MAP.get(as_str(role_raw))
            # enabled placeholder/None passes, matching baseline
            # (_ax_attr returns None on error, `is not False`).
            if role and enabled is not False:
                eb = bounds_from(pos, size)
                if eb and eb[2] > 2 and eb[3] > 2:
                    cx = (eb[0] - vx) + eb[2] // 2
                    cy = (eb[1] - vy) + eb[3] // 2
                    if 0 <= cx <= vw and 0 <= cy <= vh:
                        label = as_str(title_v) or as_str(desc) or ""
                        lines.append(elem_line(
                            role, label, eid, cx, cy, as_str(val)))
                        eid += 1
            if pruning and role:
                continue  # leaf: do not descend into mapped controls
            if pruning and depth >= 6:
                continue
            for c in as_list(children)[:40]:
                queue.append((c, depth + 1))
        lines.append("}")
    return "\n".join(lines)


def extract_single_replica(bounds):
    """Baseline-shaped single-attribute path, instrumented. Used for
    the call/time breakdown (desktop.extract_ui_kdl itself cannot be
    instrumented without modifying it)."""
    vx, vy, vw, vh = bounds
    lines = [f"// display: {vw}x{vh}"]
    eid = 1
    for win in discover_windows(bounds):
        title = ax_attr(win["ax_win"], AS.kAXTitleAttribute)
        lines.append(win_header(win, bounds, title))
        queue = [(win["ax_win"], 0)]
        while queue and eid <= MAX_ELEMENTS:
            curr, depth = queue.pop(0)
            if depth > MAX_DEPTH:
                continue
            role = ROLE_MAP.get(as_str(ax_attr(curr, AS.kAXRoleAttribute)))
            if role and ax_attr(curr, AS.kAXEnabledAttribute) is not False:
                eb = bounds_from(ax_attr(curr, AS.kAXPositionAttribute),
                                 ax_attr(curr, AS.kAXSizeAttribute))
                if eb and eb[2] > 2 and eb[3] > 2:
                    cx = (eb[0] - vx) + eb[2] // 2
                    cy = (eb[1] - vy) + eb[3] // 2
                    if 0 <= cx <= vw and 0 <= cy <= vh:
                        label = (as_str(ax_attr(curr, AS.kAXTitleAttribute))
                                 or as_str(ax_attr(
                                     curr, AS.kAXDescriptionAttribute))
                                 or "")
                        val = ax_attr(curr, AS.kAXValueAttribute)
                        lines.append(elem_line(role, label, eid, cx, cy,
                                               as_str(val)))
                        eid += 1
            t0 = time.perf_counter_ns()
            children = as_list(ax_attr(curr, AS.kAXChildrenAttribute,
                                       kind="children_single"))
            instr("children_single_total",
                  time.perf_counter_ns() - t0)
            for c in children[:40]:
                queue.append((c, depth + 1))
        lines.append("}")
    return "\n".join(lines)


class CachedTree:
    """Variant 5: build once, re-read attributes only."""

    def __init__(self, bounds):
        self.bounds = bounds
        self.windows = []
        for win in discover_windows(bounds):
            elems = []
            queue = [(win["ax_win"], 0)]
            while queue:
                curr, depth = queue.pop(0)
                if depth > MAX_DEPTH:
                    continue
                elems.append(curr)
                for c in as_list(ax_attr(curr, AS.kAXChildrenAttribute))[:40]:
                    queue.append((c, depth + 1))
            self.windows.append((win, elems))

    def extract(self):
        vx, vy, vw, vh = self.bounds
        lines = [f"// display: {vw}x{vh}"]
        eid = 1
        for win, elems in self.windows:
            # Re-read window title/bounds; wid/pid from cache.
            title, pos, size = ax_multi(win["ax_win"], [
                AS.kAXTitleAttribute, AS.kAXPositionAttribute,
                AS.kAXSizeAttribute])
            wb = bounds_from(pos, size) or win["wb"]
            fresh = dict(win, wb=wb)
            lines.append(win_header(fresh, self.bounds, as_str(title)))
            for curr in elems:
                if eid > MAX_ELEMENTS:
                    break
                role_raw, enabled, pos, size, title_v, val = ax_multi(
                    curr, [AS.kAXRoleAttribute, AS.kAXEnabledAttribute,
                           AS.kAXPositionAttribute, AS.kAXSizeAttribute,
                           AS.kAXTitleAttribute, AS.kAXValueAttribute])
                role = ROLE_MAP.get(as_str(role_raw))
                if role and enabled is not False:
                    eb = bounds_from(pos, size)
                    if eb and eb[2] > 2 and eb[3] > 2:
                        cx = (eb[0] - vx) + eb[2] // 2
                        cy = (eb[1] - vy) + eb[3] // 2
                        if 0 <= cx <= vw and 0 <= cy <= vh:
                            label = as_str(title_v)
                            if not label:
                                label = as_str(ax_attr(
                                    curr, AS.kAXDescriptionAttribute)) or ""
                            lines.append(elem_line(
                                role, label, eid, cx, cy, as_str(val)))
                            eid += 1
            lines.append("}")
        return "\n".join(lines)


def extract_parallel_windows(bounds, pool):
    """Variant 6: per-window extraction in threads. Element ids are
    assigned after merge in window order, matching sequential BFS
    output if per-window line order matches."""
    vx, vy, vw, vh = bounds
    windows = discover_windows(bounds)

    def one_window(win):
        title = ax_attr(win["ax_win"], AS.kAXTitleAttribute)
        header = win_header(win, bounds, title)
        found = []  # (role, label, cx, cy, val) in BFS order
        queue = [(win["ax_win"], 0)]
        while queue:
            curr, depth = queue.pop(0)
            if depth > MAX_DEPTH:
                continue
            role_raw, children = ax_multi(
                curr, [AS.kAXRoleAttribute, AS.kAXChildrenAttribute])
            role = ROLE_MAP.get(as_str(role_raw))
            if role:
                enabled, pos, size, title_v, val = ax_multi(curr, [
                    AS.kAXEnabledAttribute, AS.kAXPositionAttribute,
                    AS.kAXSizeAttribute, AS.kAXTitleAttribute,
                    AS.kAXValueAttribute])
                if enabled is not False:
                    eb = bounds_from(pos, size)
                    if eb and eb[2] > 2 and eb[3] > 2:
                        cx = (eb[0] - vx) + eb[2] // 2
                        cy = (eb[1] - vy) + eb[3] // 2
                        if 0 <= cx <= vw and 0 <= cy <= vh:
                            label = as_str(title_v)
                            if not label:
                                label = as_str(ax_attr(
                                    curr, AS.kAXDescriptionAttribute)) or ""
                            found.append((role, label, cx, cy, as_str(val)))
            for c in as_list(children)[:40]:
                queue.append((c, depth + 1))
        return header, found

    results = list(pool.map(one_window, windows))
    lines = [f"// display: {vw}x{vh}"]
    eid = 1
    for header, found in results:
        lines.append(header)
        for role, label, cx, cy, val in found:
            if eid > MAX_ELEMENTS:
                break
            lines.append(elem_line(role, label, eid, cx, cy, val))
            eid += 1
        lines.append("}")
    return "\n".join(lines)


# ------------------------------------------------------------------ main

def spawn_target(vd, cocoa_x, cocoa_y):
    perf = Path(__file__).resolve().parents[1] / "perf" / "perf_bench.py"
    tmp = tempfile.TemporaryDirectory()
    proc = subprocess.Popen(
        [sys.executable, str(perf), "--target-app", tmp.name,
         str(cocoa_x), str(cocoa_y)])
    ready = Path(tmp.name) / "ready"
    for _ in range(100):
        if ready.exists():
            break
        time.sleep(0.1)
    if not ready.exists():
        proc.terminate()
        raise RuntimeError("target app did not become ready in 10s")
    info = json.loads(ready.read_text())
    print(f"target ready: {info}")
    time.sleep(0.5)
    return proc, tmp


def stop_target(proc, tmp):
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
    tmp.cleanup()


def bench_interleaved(variants, n=N, warmup=WARMUP):
    """variants: list of (name, fn). Returns {name: row}."""
    for _, fn in variants:
        for _ in range(warmup):
            fn()
    samples = {name: [] for name, _ in variants}
    for i in range(n):
        order = variants[i % len(variants):] + variants[:i % len(variants)]
        for name, fn in order:
            ms, _ = timed(fn)
            samples[name].append(ms)
    return {name: add_row(name, samples[name]) for name, _ in variants}


def main() -> int:
    global AS, Quartz, desktop, escape_kdl_string, ROLE_MAP, INSTR
    print(f"platform: {platform.platform()} machine={platform.machine()}")
    print(f"macOS: {platform.mac_ver()[0]} python: {platform.python_version()}")
    print(f"config: n={N} warmup={WARMUP}")

    try:
        from Cocoa import (NSApplication,
                           NSApplicationActivationPolicyAccessory, NSScreen)
        import Quartz as _Q
        import ApplicationServices as _AS
        import desktop as _desktop
        from kdl_subset import escape_kdl_string as _esc
        Quartz, AS, desktop, escape_kdl_string = _Q, _AS, _desktop, _esc
        ROLE_MAP = desktop.ROLE_MAP

        app = NSApplication.sharedApplication()
        app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
        print(f"AXIsProcessTrusted={AS.AXIsProcessTrusted()}")
        print("CopyMultiple exposed: "
              f"{hasattr(AS, 'AXUIElementCopyMultipleAttributeValues')}")
        vd = desktop.VirtualDesktop(1280, 800, refresh_rate=60.0)
        assert vd.bounds[2:] == (1280, 800), f"bounds={vd.bounds}"
        print(f"virtual_display bounds={vd.bounds}")
    except Exception as e:  # noqa: BLE001
        print(f"FAIL setup: {type(e).__name__}: {e}", flush=True)
        traceback.print_exc(limit=5)
        print("SUMMARY " + json.dumps({"setup": False, "blocks": BLOCKS}))
        return 1

    vx, vy, vw, vh = vd.bounds
    primary_h = NSScreen.screens()[0].frame().size.height
    equivalence = []
    target_ok = False
    proc = tmp = None
    try:
        proc, tmp = spawn_target(vd, vx + 100, primary_h - (vy + 80 + 600))
        baseline_kdl = desktop.extract_ui_kdl(vd.bounds)
        print("--- baseline ui kdl ---\n" + baseline_kdl
              + "\n-----------------------")
        elems = kdl_elems(baseline_kdl)
        print(f"target sanity: elements={elems} (controls placed=20)")
        if elems < 10:
            raise RuntimeError(f"baseline saw only {elems} elements")
        target_ok = True
    except Exception as e:  # noqa: BLE001
        print(f"FAIL target_setup: {type(e).__name__}: {e}", flush=True)
        traceback.print_exc(limit=3)
        BLOCKS["target_setup"] = False

    if target_ok:
        BLOCKS["target_setup"] = True
        cached = CachedTree(vd.bounds)

        def variants_block():
            variants = [
                ("baseline", lambda: desktop.extract_ui_kdl(vd.bounds)),
                ("batched", lambda: extract_batched(vd.bounds)),
                ("batched_minimal",
                 lambda: extract_batched(vd.bounds, minimal=True)),
                ("pruning",
                 lambda: extract_batched(vd.bounds, pruning=True)),
                ("cached_refs", cached.extract),
            ]
            base = desktop.extract_ui_kdl(vd.bounds)
            for name, fn in variants[1:]:
                out = fn()
                print(f"  variant {name}: elements={kdl_elems(out)}",
                      flush=True)
                assert kdl_elems(out) >= 10, \
                    f"variant {name} saw only {kdl_elems(out)} elements"
                equivalence.append(diff_report(name, base, out))
            rows = bench_interleaved(variants)
            base_med = rows["baseline"]["median"]
            for name, row in rows.items():
                print(f"  speedup {name}: {base_med / row['median']:.2f}x "
                      f"vs baseline median", flush=True)
            return (f"baseline median={base_med:.2f}ms; "
                    + "; ".join(
                        f"{n}={r['median']:.2f}ms"
                        for n, r in rows.items() if n != "baseline"))

        block("variants_target", variants_block)

        def breakdown_block():
            global INSTR
            out = {}
            for name, fn in [
                    ("single_replica", lambda: extract_single_replica(vd.bounds)),
                    ("batched_minimal",
                     lambda: extract_batched(vd.bounds, minimal=True))]:
                fn()  # warm
                INSTR = {}
                reps = 10
                t0 = time.perf_counter_ns()
                for _ in range(reps):
                    fn()
                total_ms = (time.perf_counter_ns() - t0) / 1e6 / reps
                snap = {k: {"calls_per_extract": v["calls"] / reps,
                            "ms_per_extract": round(v["ns"] / 1e6 / reps, 3)}
                        for k, v in sorted(INSTR.items())}
                INSTR = None
                out[name] = {"total_ms_per_extract": round(total_ms, 2),
                             "parts": snap}
                print(f"  breakdown {name}: total={total_ms:.2f}ms/extract "
                      f"parts={json.dumps(snap)}", flush=True)
            print("BREAKDOWN " + json.dumps(out), flush=True)
            return json.dumps({k: v["total_ms_per_extract"]
                               for k, v in out.items()})

        block("breakdown", breakdown_block)

        # ---- parallel windows: add a second target window ----
        def parallel_block():
            proc2, tmp2 = spawn_target(
                vd, vx + 200, primary_h - (vy + 120 + 600))
            try:
                base = desktop.extract_ui_kdl(vd.bounds)
                print(f"  two-window baseline elements={kdl_elems(base)}")
                with ThreadPoolExecutor(max_workers=4) as pool:
                    par = lambda: extract_parallel_windows(vd.bounds, pool)  # noqa: E731
                    equivalence.append(
                        diff_report("parallel_windows", base, par()))
                    equivalence.append(diff_report(
                        "batched_minimal_2win", base,
                        extract_batched(vd.bounds, minimal=True)))
                    rows = bench_interleaved([
                        ("baseline_2win",
                         lambda: desktop.extract_ui_kdl(vd.bounds)),
                        ("batched_minimal_2win",
                         lambda: extract_batched(vd.bounds, minimal=True)),
                        ("parallel_windows", par),
                    ])
                return (f"baseline_2win={rows['baseline_2win']['median']:.2f}ms "
                        f"batched_minimal_2win="
                        f"{rows['batched_minimal_2win']['median']:.2f}ms "
                        f"parallel={rows['parallel_windows']['median']:.2f}ms")
            finally:
                stop_target(proc2, tmp2)

        block("parallel_windows", parallel_block)

    if proc is not None:
        stop_target(proc, tmp)

    # ---- TextEdit best effort ----
    def textedit_block():
        def te_windows():
            wins = Quartz.CGWindowListCopyWindowInfo(
                Quartz.kCGWindowListOptionOnScreenOnly
                | Quartz.kCGWindowListExcludeDesktopElements,
                Quartz.kCGNullWindowID) or []
            return [w for w in wins
                    if w.get("kCGWindowOwnerName") == "TextEdit"
                    and (w.get("kCGWindowBounds") or {}).get("Width", 0) > 50]

        launched_pid = None
        try:
            if not te_windows():
                subprocess.run(["open", "-a", "TextEdit"],
                               timeout=15, check=False)
                for _ in range(100):
                    if te_windows():
                        launched_pid = te_windows()[0].get(
                            "kCGWindowOwnerPID")
                        break
                    time.sleep(0.1)
                if not te_windows():
                    raise RuntimeError("TextEdit produced no window in 10s")
            time.sleep(0.5)
            pb = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID())
            bounds = (int(pb.origin.x), int(pb.origin.y),
                      int(pb.size.width), int(pb.size.height))
            base = desktop.extract_ui_kdl(bounds)
            print(f"  textedit baseline elements={kdl_elems(base)} "
                  f"bounds={bounds}")
            cached_te = CachedTree(bounds)
            variants = [
                ("textedit_baseline",
                 lambda: desktop.extract_ui_kdl(bounds)),
                ("textedit_batched",
                 lambda: extract_batched(bounds)),
                ("textedit_batched_minimal",
                 lambda: extract_batched(bounds, minimal=True)),
                ("textedit_cached_refs", cached_te.extract),
            ]
            for name, fn in variants[1:]:
                equivalence.append(diff_report(name, base, fn()))
            rows = bench_interleaved(variants, n=30, warmup=3)
            return "; ".join(f"{n}={r['median']:.2f}ms"
                             for n, r in rows.items())
        finally:
            if launched_pid:
                try:
                    os.kill(launched_pid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    pass

    block("textedit", textedit_block)

    print("\n| measurement | n | median_ms | p95_ms | max_ms | extra |")
    print("|---|---:|---:|---:|---:|---|")
    for r in ROWS:
        print(f"| {r['label']} | {r['n']} | {r['median']:.2f} | "
              f"{r['p95']:.2f} | {r['max']:.2f} | {r['extra']} |")
    print("EQUIVALENCE " + json.dumps(equivalence, ensure_ascii=False))
    print("SUMMARY " + json.dumps(
        {"setup": True, "target_setup": target_ok, "blocks": BLOCKS},
        ensure_ascii=False), flush=True)
    return 0 if target_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
