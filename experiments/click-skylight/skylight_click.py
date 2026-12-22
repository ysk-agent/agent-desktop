"""U2: SkyLight targeted event posting experiment (macOS 15 / Intel CI).

Question: is there a private route (SLEventPostToPid or similar) that
delivers mouse events to a specific pid in the background -- button
fires, real cursor does not move -- where plain CGEventPostToPid does
not (verified negative in scripts/native_smoke.py, see REPORT.md)?

Design notes (why the matrix looks like this):

* Literature on background computer-use (cua-driver, yabai, Peekaboo,
  OpenBridge; mostly macOS 26/27 Apple Silicon, so expectations only)
  suggests plain post-to-pid may fail not because of the transport but
  because the event lacks window addressing: integer fields
  40 (target pid), 51 (window id, undocumented), 58 (=1),
  91/92 (window under mouse / that can handle), a window-local
  location via CGEventSetWindowLocation, and/or because the target
  window is not AppKit-active/key, which the yabai
  SLPSPostEventRecordTo focus/make-key records flip without raising.
  So transport (CG vs SkyLight, pid vs PSN) is crossed with stamping,
  and the focus records are tested as a preconditioner, not assumed.
* Every attempt runs in its own subprocess: a private call with a
  wrong assumed signature may crash, and that must be a recorded
  FAIL for that route, not the end of the survey. The symbol survey
  (dlopen of private frameworks) is subprocess-isolated too.
* Every route gets a FRESH target app. Focus/make-key records mutate
  target state persistently; reusing one target would contaminate
  later routes (once key/active, plain routes might start working).
* The target logs every mouse event its window receives (sendEvent_),
  key/active transitions, and click count, so "event arrived but the
  button did not fire" is distinguishable from "never arrived".
* HID tap is the positive control (known to land, moves the cursor,
  restored afterwards). If it fails, negative results are
  uninterpretable and the run is a setup failure.
* SLPSPostEventRecordTo is not, by itself, a documented click route:
  the documented records are focus/make-key. One speculative route
  (slps_record_click) nevertheless posts the make-key-shaped record
  with a real button-centre location, to measure what it does.

Exit code is non-zero only on setup failure (virtual display, target
spawn, or the HID positive control). All targeted routes failing is a
valid, important negative result and exits 0.

Usage: uv run python experiments/click-skylight/skylight_click.py
"""

import ctypes
import json
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

RESULTS = []          # (name, ok, detail)
SETUP_FAILED = False  # display / target / positive-control failure

LIB_PATHS = {
    "SkyLight": "/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight",
    "CoreGraphics": "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics",
    "ApplicationServices":
        "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices",
    "HIServices": ("/System/Library/Frameworks/ApplicationServices.framework"
                   "/Frameworks/HIServices.framework/HIServices"),
    "Carbon": "/System/Library/Frameworks/Carbon.framework/Carbon",
    "CoreFoundation":
        "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation",
}

# Candidate symbols per library for the dlsym survey. Presence in a
# different library than listed is also reported (cross-check below).
CANDIDATES = {
    "SkyLight": [
        "SLEventPostToPid", "SLEventPostToPSN", "SLEventPost",
        "SLEventSetIntegerValueField", "SLEventGetIntegerValueField",
        "SLPSPostEventRecordTo", "_SLPSSetFrontProcessWithOptions",
        "SLPSSetFrontProcessWithOptions", "CGEventSetWindowLocation",
        "SLEventCreateMouseEvent", "SLSEventAuthenticationMessage",
    ],
    "CoreGraphics": [
        "CGEventPost", "CGEventPostToPid", "CGEventPostToPSN",
        "CGEventCreateMouseEvent", "CGEventSetIntegerValueField",
        "CGEventGetIntegerValueField", "CGEventSetDoubleValueField",
        "CGEventSetWindowLocation", "CGEventGetLocation",
        "CGWarpMouseCursorPosition", "GetProcessForPID",
    ],
    "ApplicationServices": ["GetProcessForPID"],
    "HIServices": ["GetProcessForPID"],
    "Carbon": ["GetProcessForPID"],
    "CoreFoundation": ["CFRelease"],
}

NM_PATTERNS = re.compile(
    r"(SLEvent\w*|SLPS\w*|_SLPS\w*|CGEventPost\w*|CGEventSetWindowLocation|"
    r"GetProcessForPID)")

# CGEventType / fields (public values; 51/58 undocumented, see header).
EV_LEFT_DOWN, EV_LEFT_UP, EV_MOVED = 1, 2, 5
FIELD_CLICK_STATE, FIELD_PRESSURE = 1, 2
STAMP_FIELDS = {40: "pid", 51: "wid", 58: "one", 91: "wid", 92: "wid"}

ROUTES = [
    # name, transport, stamped, focus_records_first, note
    ("cg_post_to_pid_plain", "cg_pid", False, False,
     "control: replicates the known FAIL from native_smoke"),
    ("cg_post_to_pid_stamped", "cg_pid", True, False,
     "public transport + window-addressing fields/window location"),
    ("cg_post_to_psn_plain", "cg_psn", False, False,
     "deprecated CGEventPostToPSN via GetProcessForPID"),
    ("cg_post_to_psn_stamped", "cg_psn", True, False, ""),
    ("sl_post_to_pid_plain", "sl_pid", False, False,
     "SLEventPostToPid, assumed signature (pid_t, CGEventRef)"),
    ("sl_post_to_pid_stamped", "sl_pid", True, False,
     "stamped via SLEventSetIntegerValueField if present"),
    ("sl_post_to_psn_plain", "sl_psn", False, False,
     "SLEventPostToPSN if present, assumed (PSN*, CGEventRef)"),
    ("sl_post_to_psn_stamped", "sl_psn", True, False, ""),
    ("focus_records_then_cg_stamped", "cg_pid", True, True,
     "yabai activation + make-key records, then stamped CG post"),
    ("focus_records_then_sl_stamped", "sl_pid", True, True,
     "yabai activation + make-key records, then stamped SL post"),
    ("slps_record_click", "slps_record", False, False,
     "speculative: event record with button-centre location"),
    ("hid_tap_positive_control", "hid", True, False,
     "known to land; moves cursor (restored); validates the setup"),
]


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


# ---------------------------------------------------------------- survey

def survey_main() -> int:
    """Child mode: dlopen each library, dlsym candidates, nm/dyld_info.

    Prints one SURVEY_JSON line. Never raises: every failure is data.
    Note: on modern macOS most system binaries live in the dyld shared
    cache, so the on-disk file may be absent or a stub and nm may show
    nothing even for symbols that dlsym resolves. dlsym presence is the
    authoritative "callable from this process" answer; nm/dyld_info
    output is supplementary (it can reveal symbols we did not guess).
    """
    out = {"libraries": {}, "nm": {}}
    handles = {}
    for lib, path in LIB_PATHS.items():
        entry = {"path": path, "exists": os.path.exists(path),
                 "dlopen": None, "symbols": {}}
        try:
            handles[lib] = ctypes.CDLL(path)
            entry["dlopen"] = "ok"
        except Exception as e:  # noqa: BLE001
            entry["dlopen"] = f"{type(e).__name__}: {e}"
        out["libraries"][lib] = entry
    try:
        handles["<global>"] = ctypes.CDLL(None)
    except Exception:  # noqa: BLE001
        pass

    all_candidates = sorted({s for syms in CANDIDATES.values() for s in syms})
    for lib, entry in out["libraries"].items():
        handle = handles.get(lib)
        for sym in CANDIDATES.get(lib, []):
            entry["symbols"][sym] = bool(
                handle is not None and hasattr(handle, sym))
    # Cross-check: where else does each candidate resolve?
    out["resolves_in"] = {}
    for sym in all_candidates:
        where = [lib for lib, h in handles.items() if hasattr(h, sym)]
        out["resolves_in"][sym] = where

    for tool, argv_tail in (("nm", ["-gU"]), ("dyld_info", ["-exports"])):
        exe = shutil.which(tool)
        for lib in ("SkyLight", "CoreGraphics"):
            key = f"{tool}:{lib}"
            if exe is None:
                out["nm"][key] = {"error": f"{tool} not found"}
                continue
            path = LIB_PATHS[lib]
            if not os.path.exists(path):
                out["nm"][key] = {"error": "file absent (shared cache?)"}
                continue
            try:
                proc = subprocess.run([exe, *argv_tail, path],
                                      capture_output=True, text=True,
                                      timeout=30)
                matches = sorted({m.group(1) for line in
                                  proc.stdout.splitlines()
                                  for m in [NM_PATTERNS.search(line)] if m})
                out["nm"][key] = {
                    "rc": proc.returncode,
                    "stdout_lines": len(proc.stdout.splitlines()),
                    "matches": matches[:200],
                    "stderr_head": proc.stderr.strip()[:300],
                }
            except Exception as e:  # noqa: BLE001
                out["nm"][key] = {"error": f"{type(e).__name__}: {e}"}

    print("SURVEY_JSON " + json.dumps(out), flush=True)
    return 0


# ---------------------------------------------------------------- attempt

class CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class AttemptError(Exception):
    pass


class Native:
    """ctypes access to CG/SkyLight with per-symbol guarding.

    CGEvents are created through ctypes (not PyObjC) so the raw
    CGEventRef pointer can be handed to private functions. Events are
    deliberately not CFReleased: the attempt child is short-lived and
    posting is asynchronous; leaking a few events beats any
    use-after-free risk in a probe.
    """

    def __init__(self):
        self.handles = {}
        for lib, path in LIB_PATHS.items():
            try:
                self.handles[lib] = ctypes.CDLL(path)
            except Exception:  # noqa: BLE001 - recorded via missing symbols
                pass
        try:
            self.handles["<global>"] = ctypes.CDLL(None)
        except Exception:  # noqa: BLE001
            pass
        self.used = {}  # symbol -> library it resolved in

    def sym(self, name, prefer=()):
        order = list(prefer) + [lib for lib in self.handles
                                if lib not in prefer]
        for lib in order:
            handle = self.handles.get(lib)
            if handle is not None and hasattr(handle, name):
                self.used[name] = lib
                return getattr(handle, name)
        raise AttemptError(f"symbol not found: {name}")

    def has(self, name):
        return any(hasattr(h, name) for h in self.handles.values())

    def psn_for_pid(self, pid):
        get_psn = self.sym("GetProcessForPID",
                           prefer=("ApplicationServices", "HIServices",
                                   "Carbon", "SkyLight", "CoreGraphics"))
        get_psn.argtypes = [ctypes.c_int32, ctypes.c_void_p]
        get_psn.restype = ctypes.c_int32
        buf = ctypes.create_string_buffer(8)  # ProcessSerialNumber: 2x u32
        rc = get_psn(pid, buf)
        high, low = struct.unpack("<II", buf.raw)
        if rc != 0:
            raise AttemptError(f"GetProcessForPID rc={rc}")
        return buf, {"psn_high": high, "psn_low": low, "get_psn_rc": rc}

    def make_event(self, ev_type, gx, gy, *, stamped, pid, wid,
                   local_x, local_y, prefer_sl_setter):
        create = self.sym("CGEventCreateMouseEvent", prefer=("CoreGraphics",))
        create.argtypes = [ctypes.c_void_p, ctypes.c_uint32, CGPoint,
                           ctypes.c_uint32]
        create.restype = ctypes.c_void_p
        ev = create(None, ev_type, CGPoint(gx, gy), 0)  # left button
        if not ev:
            raise AttemptError("CGEventCreateMouseEvent returned NULL")

        set_int = self.sym("CGEventSetIntegerValueField",
                           prefer=("CoreGraphics",))
        set_int.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int64]
        set_int.restype = None
        set_dbl = self.sym("CGEventSetDoubleValueField",
                           prefer=("CoreGraphics",))
        set_dbl.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_double]
        set_dbl.restype = None

        if ev_type in (EV_LEFT_DOWN, EV_LEFT_UP):
            set_int(ev, FIELD_CLICK_STATE, 1)
        set_dbl(ev, FIELD_PRESSURE, 1.0 if ev_type == EV_LEFT_DOWN else 0.0)

        info = {"type": ev_type}
        if stamped:
            setter, setter_name = set_int, "CGEventSetIntegerValueField"
            if prefer_sl_setter and self.has("SLEventSetIntegerValueField"):
                setter = self.sym("SLEventSetIntegerValueField",
                                  prefer=("SkyLight",))
                setter.argtypes = [ctypes.c_void_p, ctypes.c_uint32,
                                   ctypes.c_int64]
                setter.restype = None
                setter_name = "SLEventSetIntegerValueField"
            values = {"pid": pid, "wid": wid, "one": 1}
            for field, kind in STAMP_FIELDS.items():
                setter(ev, field, values[kind])
            info["stamp_setter"] = setter_name
            # Window-local location. Coordinate-space ambiguity is a
            # known risk (some sources say window point, older macOS
            # may read a screen point); window-local is the documented
            # recipe in the background-input literature.
            if self.has("CGEventSetWindowLocation"):
                set_loc = self.sym("CGEventSetWindowLocation",
                                   prefer=("SkyLight", "CoreGraphics"))
                set_loc.argtypes = [ctypes.c_void_p, CGPoint]
                set_loc.restype = None
                set_loc(ev, CGPoint(local_x, local_y))
                info["window_location"] = [local_x, local_y]
            else:
                info["window_location"] = "symbol missing"
            # Read back: Quartz silently discards some fields on some
            # event types; knowing what stuck is part of the result.
            if self.has("CGEventGetIntegerValueField"):
                get_int = self.sym("CGEventGetIntegerValueField",
                                   prefer=("CoreGraphics",))
                get_int.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
                get_int.restype = ctypes.c_int64
                info["fields_readback"] = {
                    str(f): get_int(ev, f) for f in STAMP_FIELDS}
        return ev, info

    def post(self, transport, ev, pid, psn_buf):
        if transport == "cg_pid":
            fn = self.sym("CGEventPostToPid", prefer=("CoreGraphics",))
            fn.argtypes = [ctypes.c_int32, ctypes.c_void_p]
            fn.restype = None
            fn(pid, ev)
        elif transport == "cg_psn":
            fn = self.sym("CGEventPostToPSN", prefer=("CoreGraphics",))
            fn.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            fn.restype = None
            fn(psn_buf, ev)
        elif transport == "sl_pid":
            # Assumed signature, same shape as CGEventPostToPid
            # (cua-driver writeup). Return value, if any, ignored.
            fn = self.sym("SLEventPostToPid", prefer=("SkyLight",))
            fn.argtypes = [ctypes.c_int32, ctypes.c_void_p]
            fn.restype = None
            fn(pid, ev)
        elif transport == "sl_psn":
            fn = self.sym("SLEventPostToPSN", prefer=("SkyLight",))
            fn.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            fn.restype = None
            fn(psn_buf, ev)
        elif transport == "hid":
            fn = self.sym("CGEventPost", prefer=("CoreGraphics",))
            fn.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
            fn.restype = None
            fn(0, ev)  # kCGHIDEventTap
        else:
            raise AttemptError(f"unknown transport {transport}")

    def post_event_record(self, psn_buf, record: bytearray) -> int:
        fn = self.sym("SLPSPostEventRecordTo",
                      prefer=("SkyLight", "CoreGraphics"))
        fn.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        fn.restype = ctypes.c_int32
        buf = ctypes.create_string_buffer(bytes(record), len(record))
        return fn(psn_buf, buf)

    def focus_records(self, psn_buf, wid):
        """yabai-style activation + make-key records (248-byte records
        in a 0x100 zeroed buffer; some macOS versions read past 0xf8
        while encoding, so the slack must be our own zeroed memory).

        Activation: [0x04]=0xf8 [0x08]=0x0d [0x8a]=0x01 wid@0x3c.
        Make-key pair: [0x04]=0xf8 [0x08]=0x01 then 0x02,
        [0x3a]=0x10, 0x20..0x30 = 0xff, wid@0x3c.
        Target-side only: we do not send the deactivation record to
        whatever app is currently frontmost.
        """
        rcs = []
        rec = bytearray(0x100)
        rec[0x04] = 0xF8
        rec[0x08] = 0x0D
        rec[0x8A] = 0x01
        struct.pack_into("<I", rec, 0x3C, wid)
        rcs.append(self.post_event_record(psn_buf, rec))
        time.sleep(0.04)
        for kind in (0x01, 0x02):
            rec = bytearray(0x100)
            rec[0x04] = 0xF8
            rec[0x08] = kind
            rec[0x3A] = 0x10
            rec[0x20:0x30] = b"\xff" * 0x10
            struct.pack_into("<I", rec, 0x3C, wid)
            rcs.append(self.post_event_record(psn_buf, rec))
            time.sleep(0.02)
        return rcs

    def record_click(self, psn_buf, wid, local_x, local_y):
        """Speculative: make-key-shaped record, real location at 0x20
        as two doubles (CGPoint), kind 0x01 (down) then 0x02 (up)."""
        rcs = []
        for kind in (0x01, 0x02):
            rec = bytearray(0x100)
            rec[0x04] = 0xF8
            rec[0x08] = kind
            rec[0x3A] = 0x10
            struct.pack_into("<dd", rec, 0x20, local_x, local_y)
            struct.pack_into("<I", rec, 0x3C, wid)
            rcs.append(self.post_event_record(psn_buf, rec))
            time.sleep(0.05)
        return rcs


def attempt_main(spec_json: str) -> int:
    """Child mode: one route attempt. Prints ATTEMPT_JSON; a missing
    symbol / failed call is recorded data (exit 0), a crash is visible
    to the parent as a non-zero exit / missing JSON line."""
    spec = json.loads(spec_json)
    result = {"route": spec["route"], "ok": False}
    try:
        native = Native()
        pid, wid = spec["pid"], spec["wid"]
        gx, gy = spec["gx"], spec["gy"]
        transport = spec["transport"]

        psn_buf = None
        if transport in ("cg_psn", "sl_psn", "slps_record") or spec["focus"]:
            psn_buf, psn_info = native.psn_for_pid(pid)
            result.update(psn_info)

        if spec["focus"]:
            result["focus_record_rcs"] = native.focus_records(psn_buf, wid)
            time.sleep(0.1)

        if transport == "slps_record":
            result["record_rcs"] = native.record_click(
                psn_buf, wid, spec["local_x"], spec["local_y"])
        else:
            if transport == "hid":
                warp = native.sym("CGWarpMouseCursorPosition",
                                  prefer=("CoreGraphics",))
                warp.argtypes = [CGPoint]
                warp.restype = ctypes.c_int32
                result["warp_rc"] = warp(CGPoint(gx, gy))
                time.sleep(0.1)
            events = []
            for ev_type in (EV_MOVED, EV_LEFT_DOWN, EV_LEFT_UP):
                ev, info = native.make_event(
                    ev_type, gx, gy, stamped=spec["stamped"], pid=pid,
                    wid=wid, local_x=spec["local_x"],
                    local_y=spec["local_y"],
                    prefer_sl_setter=transport.startswith("sl"))
                native.post(transport, ev, pid, psn_buf)
                events.append(info)
                time.sleep(0.05)
            result["events"] = events
            if transport == "hid":
                warp = native.sym("CGWarpMouseCursorPosition",
                                  prefer=("CoreGraphics",))
                warp.argtypes = [CGPoint]
                warp.restype = ctypes.c_int32
                result["restore_rc"] = warp(
                    CGPoint(spec["orig_x"], spec["orig_y"]))
        result["symbols_used"] = native.used
        result["ok"] = True
    except Exception as e:  # noqa: BLE001 - recorded FAIL, not a crash
        result["error"] = f"{type(e).__name__}: {e}"
    print("ATTEMPT_JSON " + json.dumps(result), flush=True)
    return 0


# ---------------------------------------------------------------- target

def target_app_main(workdir: str, cocoa_x: float, cocoa_y: float) -> None:
    """Child process: window + button on the virtual display.

    Same placement pattern as scripts/native_smoke.py (the
    constrainFrameRect:toScreen: override is required, otherwise
    NSWindow pulls the frame back onto the primary screen), plus
    diagnostics: window number, key/active state polled to state.json,
    and every mouse event the window receives appended to events.jsonl.
    """
    import objc
    from Cocoa import (NSApplication, NSApplicationActivationPolicyAccessory,
                       NSBackingStoreBuffered, NSButton, NSNotificationCenter,
                       NSObject, NSTimer, NSWindow, NSWindowStyleMaskTitled)
    import Quartz

    work = Path(workdir)
    state = {"pid": os.getpid(), "clicks": 0, "mouse_events": 0,
             "transitions": []}
    window_holder = {}

    def write_state():
        win = window_holder.get("window")
        if win is not None:
            state["window_number"] = int(win.windowNumber())
            state["is_key"] = bool(win.isKeyWindow())
            state["is_visible"] = bool(win.isVisible())
        state["is_active"] = bool(
            NSApplication.sharedApplication().isActive())
        (work / "state.json").write_text(json.dumps(state), encoding="utf-8")

    class Handler(NSObject):
        def clicked_(self, sender):
            state["clicks"] += 1
            (work / "clicked").write_text(str(state["clicks"]),
                                          encoding="utf-8")
            write_state()

        def tick_(self, timer):
            write_state()

        def timeout_(self, timer):
            NSApplication.sharedApplication().terminate_(None)

        def note_(self, notification):
            state["transitions"].append(str(notification.name()))
            write_state()

    class FreeWindow(NSWindow):
        def constrainFrameRect_toScreen_(self, frameRect, screen):
            return frameRect

        def sendEvent_(self, event):
            try:
                ev_type = int(event.type())
                if ev_type in (1, 2, 5, 6, 7):  # down/up/moved/dragged
                    loc = event.locationInWindow()
                    state["mouse_events"] += 1
                    with open(work / "events.jsonl", "a",
                              encoding="utf-8") as f:
                        f.write(json.dumps({
                            "type": ev_type,
                            "loc_in_window": [loc.x, loc.y],
                            "window_number": int(event.windowNumber()),
                            "is_key": bool(self.isKeyWindow()),
                        }) + "\n")
            except Exception:  # noqa: BLE001 - diagnostics must not break
                pass
            objc.super(FreeWindow, self).sendEvent_(event)

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    handler = Handler.alloc().init()

    window = FreeWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        Quartz.CGRectMake(cocoa_x, cocoa_y, 400, 300),
        NSWindowStyleMaskTitled, NSBackingStoreBuffered, False)
    window.setTitle_("agent-desktop target")
    button = NSButton.alloc().initWithFrame_(Quartz.CGRectMake(150, 130, 100, 40))
    button.setTitle_("PressMe")
    button.setTarget_(handler)
    button.setAction_("clicked:")
    window.contentView().addSubview_(button)
    window.setFrame_display_(Quartz.CGRectMake(cocoa_x, cocoa_y, 400, 328), True)
    window_holder["window"] = window

    center = NSNotificationCenter.defaultCenter()
    for name in ("NSWindowDidBecomeKeyNotification",
                 "NSWindowDidResignKeyNotification",
                 "NSApplicationDidBecomeActiveNotification",
                 "NSApplicationDidResignActiveNotification"):
        center.addObserver_selector_name_object_(handler, "note:", name, None)

    window.orderFrontRegardless()
    app.activateIgnoringOtherApps_(True)
    NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
        0.25, handler, "tick:", None, True)
    NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
        60.0, handler, "timeout:", None, False)

    frame = window.frame()
    screen = window.screen()
    sframe = screen.frame() if screen else None
    write_state()
    (work / "ready").write_text(json.dumps({
        "pid": os.getpid(),
        "window_number": int(window.windowNumber()),
        "window_frame_cocoa": [frame.origin.x, frame.origin.y,
                               frame.size.width, frame.size.height],
        "screen_frame_cocoa": ([sframe.origin.x, sframe.origin.y,
                                sframe.size.width, sframe.size.height]
                               if sframe else None),
        "is_visible": bool(window.isVisible()),
        "is_key": bool(window.isKeyWindow()),
        "is_active": bool(app.isActive()),
    }), encoding="utf-8")
    app.run()


# ---------------------------------------------------------------- parent

def run_child_json(argv, marker, timeout=30):
    proc = subprocess.run([sys.executable, __file__, *argv],
                          capture_output=True, text=True, timeout=timeout)
    payload = None
    for line in proc.stdout.splitlines():
        if line.startswith(marker + " "):
            payload = json.loads(line[len(marker) + 1:])
    return proc, payload


def main() -> int:
    global SETUP_FAILED
    print(f"platform: {platform.platform()} machine={platform.machine()}")
    print(f"macOS: {platform.mac_ver()[0]} python: {platform.python_version()}")

    def survey():
        proc, payload = run_child_json(["--survey"], "SURVEY_JSON", timeout=120)
        print(f"survey child rc={proc.returncode}")
        if payload is None:
            raise AssertionError(
                f"no SURVEY_JSON (rc={proc.returncode}) "
                f"stdout={proc.stdout[-500:]} stderr={proc.stderr[-500:]}")
        for lib, entry in payload["libraries"].items():
            present = [s for s, ok in entry["symbols"].items() if ok]
            missing = [s for s, ok in entry["symbols"].items() if not ok]
            print(f"  {lib}: exists={entry['exists']} dlopen={entry['dlopen']}")
            print(f"    present: {present}")
            print(f"    missing: {missing}")
        print(f"  resolves_in: {json.dumps(payload['resolves_in'])}")
        for key, info in payload["nm"].items():
            print(f"  {key}: {json.dumps(info)[:600]}")
        key_symbols = ("SLEventPostToPid", "SLPSPostEventRecordTo",
                       "CGEventPostToPSN", "GetProcessForPID")
        return "; ".join(
            f"{s}={'/'.join(payload['resolves_in'].get(s) or []) or 'MISSING'}"
            for s in key_symbols)

    check("symbol_survey", survey)

    if sys.platform != "darwin":
        print("SUMMARY: not macOS; native checks skipped (setup failure)")
        return 1

    from Cocoa import (NSApplication, NSApplicationActivationPolicyAccessory,
                       NSScreen)
    import Quartz
    from ApplicationServices import AXIsProcessTrusted

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    check("ax_trusted", lambda: f"AXIsProcessTrusted={AXIsProcessTrusted()}")

    from desktop import VirtualDesktop

    holder = {}

    def make_display():
        vd = VirtualDesktop(1280, 800, refresh_rate=60.0)
        holder["vd"] = vd
        assert vd.bounds[2:] == (1280, 800), f"bounds={vd.bounds}"
        return f"display_id={vd.display_id} bounds={vd.bounds}"

    check("virtual_display", make_display)
    vd = holder.get("vd")
    if vd is None:
        print("SUMMARY: virtual display failed; remaining checks skipped")
        return 1
    vx, vy, vw, vh = vd.bounds
    # Window at display-local (100, 100), frame 400x328; button centre
    # at display-local (300, 250) as in native_smoke, i.e. window-local
    # Quartz point (200, 150).
    gx, gy = vx + 300, vy + 250
    local_x, local_y = 200.0, 150.0
    primary_h = NSScreen.screens()[0].frame().size.height
    cocoa_x = vx + 100
    cocoa_y = primary_h - (vy + 100 + 300)

    def cursor_pos():
        loc = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
        return (loc.x, loc.y)

    def run_route(name, transport, stamped, focus, note):
        global SETUP_FAILED
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            proc = subprocess.Popen(
                [sys.executable, __file__, "--target-app", tmp,
                 str(cocoa_x), str(cocoa_y)],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            try:
                ready = work / "ready"
                for _ in range(100):
                    if ready.exists() or proc.poll() is not None:
                        break
                    time.sleep(0.1)
                if not ready.exists():
                    SETUP_FAILED = True
                    out = proc.stdout.read() if proc.stdout else ""
                    raise AssertionError(
                        f"target did not become ready; output={out[-500:]}")
                info = json.loads(ready.read_text())
                time.sleep(0.5)  # settle: activation/key state, state.json

                def read_state():
                    try:
                        return json.loads((work / "state.json").read_text())
                    except Exception:  # noqa: BLE001
                        return {}

                state_before = read_state()
                clicks_before = state_before.get("clicks", 0)
                cursor_before = cursor_pos()
                spec = {
                    "route": name, "transport": transport,
                    "stamped": stamped, "focus": focus,
                    "pid": info["pid"], "wid": info["window_number"],
                    "gx": gx, "gy": gy,
                    "local_x": local_x, "local_y": local_y,
                    "orig_x": cursor_before[0], "orig_y": cursor_before[1],
                }
                attempt_proc, attempt = run_child_json(
                    ["--attempt", json.dumps(spec)], "ATTEMPT_JSON",
                    timeout=30)
                # Wait for the click to land (or not).
                landed = False
                for _ in range(25):
                    if read_state().get("clicks", 0) > clicks_before:
                        landed = True
                        break
                    time.sleep(0.1)
                time.sleep(0.3)  # let state.json catch transitions
                state_after = read_state()
                cursor_after = cursor_pos()
                cursor_moved = (abs(cursor_after[0] - cursor_before[0]) > 2
                                or abs(cursor_after[1] - cursor_before[1]) > 2)
                events = []
                events_file = work / "events.jsonl"
                if events_file.exists():
                    events = [json.loads(line) for line in
                              events_file.read_text().splitlines() if line]
                detail = {
                    "note": note,
                    "landed": landed,
                    "cursor_moved": cursor_moved,
                    "cursor_before": cursor_before,
                    "cursor_after": cursor_after,
                    "attempt_rc": attempt_proc.returncode,
                    "attempt": attempt,
                    "attempt_stderr_tail": attempt_proc.stderr[-300:],
                    "target_ready": info,
                    "state_before": {k: state_before.get(k) for k in
                                     ("is_key", "is_active", "clicks",
                                      "mouse_events")},
                    "state_after": {k: state_after.get(k) for k in
                                    ("is_key", "is_active", "clicks",
                                     "mouse_events", "transitions")},
                    "mouse_event_types": [e["type"] for e in events],
                    "mouse_events": events[-6:],
                }
                print(f"  route {name}: {json.dumps(detail, default=str)}",
                      flush=True)
                if transport == "hid":
                    # Positive control: must land, cursor restored.
                    if not landed:
                        SETUP_FAILED = True
                    assert landed and not cursor_moved, \
                        "HID positive control failed (setup uninterpretable)"
                    return "landed via HID, cursor restored"
                assert landed, "button did not fire"
                assert not cursor_moved, "landed but cursor moved"
                return "landed, cursor unmoved"
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()

    for name, transport, stamped, focus, note in ROUTES:
        check(name, lambda n=name, t=transport, s=stamped, f=focus, nt=note:
              run_route(n, t, s, f, nt))

    summary = {name: ok for name, ok, _ in RESULTS}
    targeted = [name for name, transport, *_ in ROUTES if transport != "hid"]
    print("SUMMARY " + json.dumps(summary, ensure_ascii=False))
    print("SUMMARY targeted_pass="
          + json.dumps([n for n in targeted if summary.get(n)])
          + f" setup_failed={SETUP_FAILED}")
    return 1 if SETUP_FAILED else 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--target-app":
        target_app_main(sys.argv[2], float(sys.argv[3]), float(sys.argv[4]))
    elif len(sys.argv) > 1 and sys.argv[1] == "--attempt":
        raise SystemExit(attempt_main(sys.argv[2]))
    elif len(sys.argv) > 1 and sys.argv[1] == "--survey":
        raise SystemExit(survey_main())
    else:
        raise SystemExit(main())
