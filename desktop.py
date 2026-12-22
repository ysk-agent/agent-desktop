import io
import base64
import ctypes
import hashlib
import re
import threading
import time
from collections import deque
from typing import Callable, Optional, Tuple
import objc
import Quartz
from dispatch import DISPATCH_QUEUE_PRIORITY_HIGH, dispatch_get_global_queue
from kdl_subset import escape_kdl_string
from Cocoa import (
    NSView, NSWindow, NSColor, NSScreen, NSWorkspace,
    NSBorderlessWindowMask, NSBackingStoreBuffered, NSScreenSaverWindowLevel,
    NSWindowCollectionBehaviorCanJoinAllSpaces, NSWindowCollectionBehaviorStationary
)
import ApplicationServices as _AS
from ApplicationServices import (
    AXUIElementCreateApplication, AXUIElementCopyAttributeValue, AXValueGetValue,
    kAXValueCGPointType, kAXValueCGSizeType, kAXWindowsAttribute, kAXRoleAttribute,
    kAXTitleAttribute, kAXDescriptionAttribute, kAXValueAttribute,
    kAXPositionAttribute, kAXSizeAttribute, kAXChildrenAttribute, kAXEnabledAttribute
)

# プライベートAPI (CGVirtualDisplay) の動的ロード
try:
    _cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
except OSError:  # non-macOS (unit tests stub the rest of the module)
    _cg = None

# Bounds of the most recently created VirtualDesktop, so
# move_window_to_display can take display-local coordinates without
# every caller threading bounds through.
_last_virtual_bounds: Optional[Tuple[int, int, int, int]] = None
CGVirtualDisplayDescriptor = objc.lookUpClass("CGVirtualDisplayDescriptor")
CGVirtualDisplayMode = objc.lookUpClass("CGVirtualDisplayMode")
CGVirtualDisplaySettings = objc.lookUpClass("CGVirtualDisplaySettings")
CGVirtualDisplay = objc.lookUpClass("CGVirtualDisplay")

class VirtualDesktop:
    # refresh_rate is the display mode's rate, not the capture rate:
    # capture pacing (e.g. 5 FPS) is the caller's job. A 5 Hz mode is
    # not a valid display mode and applySettings silently leaves a 1x1
    # display (verified on macos-15-intel CI, 2026-12-22).
    def __init__(self, width: int = 1280, height: int = 800, refresh_rate: float = 60.0):
        desc = CGVirtualDisplayDescriptor.alloc().init()
        # The descriptor queue is required by known-good implementations
        # (Chromium's virtual_display_mac_util); without it the mode is
        # not applied and the display stays 1x1.
        desc.setQueue_(dispatch_get_global_queue(DISPATCH_QUEUE_PRIORITY_HIGH, 0))
        desc.setName_("Agent Workspace")
        desc.setMaxPixelsWide_(width)
        desc.setMaxPixelsHigh_(height)
        desc.setSizeInMillimeters_(Quartz.CGSizeMake(300, 190))
        desc.setProductID_(0x1234)
        desc.setVendorID_(0x5678)
        desc.setSerialNum_(0x0001)

        self.display = CGVirtualDisplay.alloc().initWithDescriptor_(desc)
        if self.display is None:
            raise RuntimeError("CGVirtualDisplay initWithDescriptor returned nil")
        mode = CGVirtualDisplayMode.alloc().initWithWidth_height_refreshRate_(width, height, refresh_rate)
        settings = CGVirtualDisplaySettings.alloc().init()
        settings.setModes_([mode])
        settings.setHiDPI_(0)  # 1x非HiDPI固定
        if not self.display.applySettings_(settings):
            raise RuntimeError(
                f"CGVirtualDisplay applySettings failed for {width}x{height}@{refresh_rate}")

        self.display_id = self.display.displayID()
        # Bounds can lag the settings application; poll briefly and fail
        # loudly instead of silently running on a 1x1 display.
        deadline = time.monotonic() + 3.0
        while True:
            b = Quartz.CGDisplayBounds(self.display_id)
            self.bounds = (int(b.origin.x), int(b.origin.y),
                           int(b.size.width), int(b.size.height))
            if self.bounds[2:] == (width, height):
                global _last_virtual_bounds
                _last_virtual_bounds = self.bounds
                break
            if time.monotonic() > deadline:
                raise RuntimeError(
                    f"virtual display bounds {self.bounds} != {width}x{height}")
            time.sleep(0.1)

    def capture_jpeg_bytes(self, quality: float = 0.65) -> bytes:
        """仮想ディスプレイ領域をJPEG bytes化（リングはbytesで保持）"""
        img = Quartz.CGDisplayCreateImage(self.display_id)
        data = Quartz.CFDataCreateMutable(None, 0)
        dest = Quartz.CGImageDestinationCreateWithData(data, "public.jpeg", 1, None)
        opts = {Quartz.kCGImageDestinationLossyCompressionQuality: quality}
        Quartz.CGImageDestinationAddImage(dest, img, opts)
        Quartz.CGImageDestinationFinalize(dest)
        return bytes(data)

    def capture_jpeg_b64(self, quality: float = 0.65) -> str:
        """仮想ディスプレイ領域を高速JPEG Base64化"""
        return base64.b64encode(self.capture_jpeg_bytes(quality)).decode("ascii")

    # Ring buffer (experiments/ring-buffer, CI run 51054004763):
    # slice median 0.024 ms vs on-demand capture+extract 52.6 ms /
    # p95 207.6 ms, at bounded staleness. Owned here so bridge can
    # slice instead of capturing on the decision path.
    ring: Optional["RingBuffer"] = None

    def start_ring(self, fps: float = 15.0, seconds: float = 5.0,
                   ax_interval: float = 0.2) -> "RingBuffer":
        if self.ring is not None and self.ring.running:
            return self.ring
        self.ring = RingBuffer(
            capture_fn=self.capture_jpeg_bytes,
            extract_fn=lambda: extract_ui_kdl(self.bounds),
            fps=fps, seconds=seconds, ax_interval=ax_interval)
        self.ring.start()
        return self.ring

    def stop_ring(self) -> None:
        if self.ring is not None:
            self.ring.stop()
            self.ring = None


class FlippedOverlayView(NSView):
    def isFlipped(self):
        return True


class MultiCursorOverlay:
    def __init__(self, bounds: Tuple[int, int, int, int]):
        vx, vy, vw, vh = bounds
        primary_h = NSScreen.screens()[0].frame().size.height
        cocoa_y = primary_h - (vy + vh)

        self.window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            Quartz.CGRectMake(vx, cocoa_y, vw, vh),
            NSBorderlessWindowMask, NSBackingStoreBuffered, False
        )
        self.window.setOpaque_(False)
        self.window.setBackgroundColor_(NSColor.clearColor())
        self.window.setIgnoresMouseEvents_(True)
        self.window.setLevel_(NSScreenSaverWindowLevel)
        self.window.setCollectionBehavior_(
            NSWindowCollectionBehaviorCanJoinAllSpaces | NSWindowCollectionBehaviorStationary
        )
        self.view = FlippedOverlayView.alloc().initWithFrame_(Quartz.CGRectMake(0, 0, vw, vh))
        self.view.setWantsLayer_(True)
        self.window.setContentView_(self.view)
        self.window.orderFrontRegardless()
        self.cursors = {}

    def update_cursor(self, agent_id: str, name: str, x: float, y: float, rgb=(0.1, 0.6, 1.0), clicking=False):
        if agent_id not in self.cursors:
            container = Quartz.CALayer.layer()
            path = Quartz.CGPathCreateMutable()
            for i, (px, py) in enumerate([(0, 0), (0, 18), (5, 14), (9, 22), (12, 20), (8, 12), (14, 12)]):
                Quartz.CGPathMoveToPoint(path, None, px, py) if i == 0 else Quartz.CGPathAddLineToPoint(path, None, px, py)
            Quartz.CGPathCloseSubpath(path)

            color = NSColor.colorWithCalibratedRed_green_blue_alpha_(*rgb, 1.0).CGColor()
            ptr = Quartz.CAShapeLayer.layer()
            ptr.setPath_(path)
            ptr.setFillColor_(color)
            ptr.setStrokeColor_(NSColor.whiteColor().CGColor())
            ptr.setLineWidth_(1.5)

            lbl = Quartz.CATextLayer.layer()
            lbl.setString_(f" {name} ")
            lbl.setFontSize_(11.0)
            lbl.setForegroundColor_(NSColor.whiteColor().CGColor())
            lbl.setBackgroundColor_(color)
            lbl.setCornerRadius_(4.0)
            lbl.setMasksToBounds_(True)
            lbl.setContentsScale_(2.0)
            lbl.setFrame_(Quartz.CGRectMake(14, 14, len(name) * 8 + 16, 18))

            container.addSublayer_(ptr)
            container.addSublayer_(lbl)
            self.view.layer().addSublayer_(container)
            self.cursors[agent_id] = container

        layer = self.cursors[agent_id]
        Quartz.CATransaction.begin()
        Quartz.CATransaction.setAnimationDuration_(0.12)
        layer.setPosition_(Quartz.CGPointMake(x, y))
        scale = 0.8 if clicking else 1.0
        layer.setTransform_(Quartz.CATransform3DMakeScale(scale, scale, 1.0))
        Quartz.CATransaction.commit()


ROLE_MAP = {
    "AXButton": "btn", "AXTextField": "input", "AXTextArea": "input",
    "AXSearchField": "input", "AXLink": "link", "AXCheckBox": "chk",
    "AXPopUpButton": "select", "AXMenuItem": "menu", "AXTab": "tab",
}

def _ax_attr(el, attr):
    err, val = AXUIElementCopyAttributeValue(el, attr, None)
    return val if err == 0 else None

# Batched attribute fetch: one AXUIElementCopyMultipleAttributeValues
# per element instead of one IPC round trip per attribute. Measured
# 2.20x on the 20-control target with byte-identical KDL
# (experiments/ax-speed, CI run 51049699782). Missing attributes come
# back as placeholders (NSNull / error values) with stop-on-error
# off, so every value is type-checked at the call site. Returns None
# when the batched call itself fails, so the caller can fall back to
# per-attribute fetch for that element.
_ELEM_ATTRS = [
    kAXRoleAttribute, kAXEnabledAttribute, kAXPositionAttribute,
    kAXSizeAttribute, kAXTitleAttribute, kAXDescriptionAttribute,
    kAXValueAttribute, kAXChildrenAttribute,
]

def _ax_multi(el, attrs):
    fn = getattr(_AS, "AXUIElementCopyMultipleAttributeValues", None)
    if fn is None:
        return None
    try:
        err, vals = fn(el, list(attrs), 0, None)
    except Exception:  # noqa: BLE001 - fall back to singles
        return None
    if err != 0 or vals is None:
        return None
    vals = list(vals)
    if len(vals) < len(attrs):
        vals += [None] * (len(attrs) - len(vals))
    return vals

def _is_null(v):
    return v is None or type(v).__name__ == "NSNull"

def _as_str(v):
    return v if isinstance(v, str) else None

def _as_list(v):
    # PyObjC NSArray is not a list/tuple instance; iterate it directly.
    # NSNull / scalar placeholders raise TypeError -> empty.
    if v is None or isinstance(v, (str, bytes)):
        return []
    try:
        return list(v)
    except TypeError:
        return []

def _bounds_from(pos, size) -> Optional[Tuple[int, int, int, int]]:
    if _is_null(pos) or _is_null(size):
        return None
    try:
        ok1, pt = AXValueGetValue(pos, kAXValueCGPointType, None)
        ok2, sz = AXValueGetValue(size, kAXValueCGSizeType, None)
    except Exception:  # noqa: BLE001 - placeholder value, not AXValue
        return None
    return (int(pt.x), int(pt.y), int(sz.width), int(sz.height)) if (ok1 and ok2) else None

def _ax_bounds(el) -> Optional[Tuple[int, int, int, int]]:
    return _bounds_from(_ax_attr(el, kAXPositionAttribute),
                        _ax_attr(el, kAXSizeAttribute))

def extract_ui_kdl(bounds: Tuple[int, int, int, int], max_depth=12, max_elements=120) -> str:
    vx, vy, vw, vh = bounds
    v_right, v_bottom = vx + vw, vy + vh
    wins = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
        Quartz.kCGNullWindowID
    )
    pids = {}
    cg_windows = []  # {pid, wid, bounds, used} for wid matching below
    for w in wins:
        b = w.get("kCGWindowBounds", {})
        wx, wy, ww, wh = int(b.get("X", 0)), int(b.get("Y", 0)), int(b.get("Width", 0)), int(b.get("Height", 0))
        if vx <= wx + ww // 2 < v_right and vy <= wy + wh // 2 < v_bottom and ww > 50 and wh > 50:
            pid = w.get("kCGWindowOwnerPID")
            if pid:
                cg_windows.append({
                    "pid": pid, "wid": w.get("kCGWindowNumber"),
                    "bounds": (wx, wy, ww, wh), "used": False})
                if pid not in pids:
                    pids[pid] = w.get("kCGWindowOwnerName", "App")

    lines = [f'// display: {vw}x{vh}']
    eid = 1
    for pid, app_name in pids.items():
        app_ref = AXUIElementCreateApplication(pid)
        for ax_win in (_ax_attr(app_ref, kAXWindowsAttribute) or []):
            wb = _ax_bounds(ax_win)
            if not wb or not (vx <= wb[0] + wb[2] // 2 < v_right and vy <= wb[1] + wb[3] // 2 < v_bottom):
                continue
            # Match this AX window to its CGWindow (same pid, bounds
            # within a few px) to report wid=kCGWindowNumber, which
            # Actions.click needs for window-stamped posting. No close
            # match -> wid omitted (parsed as None), never a guessed
            # wid: stamping the wrong window is worse than falling
            # back to AXPress/HID. Each CGWindow matches at most once.
            wid = None
            best, best_diff = None, None
            for cand in cg_windows:
                if cand["pid"] != pid or cand["used"] or not cand["wid"]:
                    continue
                diffs = [abs(a - b) for a, b in zip(wb, cand["bounds"])]
                if max(diffs) <= 4 and (best_diff is None or sum(diffs) < best_diff):
                    best, best_diff = cand, sum(diffs)
            if best is not None:
                best["used"] = True
                wid = int(best["wid"])
            wid_str = f" wid={wid}" if wid is not None else ""
            title = escape_kdl_string(
                str(_ax_attr(ax_win, kAXTitleAttribute) or app_name)[:30])
            lines.append(f'win "{title}" pid={pid}{wid_str} x={wb[0]-vx} y={wb[1]-vy} w={wb[2]} h={wb[3]} {{')

            queue = [(ax_win, 0)]
            while queue and eid <= max_elements:
                curr, depth = queue.pop(0)
                if depth > max_depth:
                    continue
                vals = _ax_multi(curr, _ELEM_ATTRS)
                if vals is None:  # batched call failed: per-attribute
                    vals = [_ax_attr(curr, a) for a in _ELEM_ATTRS]
                (role_raw, enabled, pos, size,
                 title_v, desc, val, children) = vals
                role = ROLE_MAP.get(_as_str(role_raw))
                # enabled placeholder/None passes, matching the old
                # per-attribute path (_ax_attr None, `is not False`).
                if role and enabled is not False:
                    eb = _bounds_from(pos, size)
                    if eb and eb[2] > 2 and eb[3] > 2:
                        cx, cy = (eb[0] - vx) + eb[2] // 2, (eb[1] - vy) + eb[3] // 2
                        if 0 <= cx <= vw and 0 <= cy <= vh:
                            lbl = escape_kdl_string(
                                (_as_str(title_v) or _as_str(desc) or "")[:35])
                            v_str = f' val="{escape_kdl_string(val[:20])}"' if isinstance(val, str) and val else ""
                            lines.append(f'  {role} "{lbl}" id={eid} x={cx} y={cy}{v_str}')
                            eid += 1
                for c in _as_list(children)[:40]:
                    queue.append((c, depth + 1))
            lines.append("}")
    return "\n".join(lines)


def _resolve_app_pid(pid_or_app_name) -> int:
    """pid int / numeric string passes through; an app name resolves
    via NSWorkspace running applications (localized name or bundle id,
    exact or bundle-id suffix, case-insensitive), falling back to the
    CGWindowList owner name -- NSWorkspace can be a stale snapshot in
    a process without a running run loop (U5, CI run 51037863556)."""
    if isinstance(pid_or_app_name, int):
        return pid_or_app_name
    name = str(pid_or_app_name).strip()
    if name.isdigit():
        return int(name)
    wanted = name.lower()
    try:
        for running in NSWorkspace.sharedWorkspace().runningApplications():
            localized = str(running.localizedName() or "").lower()
            bundle = str(running.bundleIdentifier() or "").lower()
            if wanted in (localized, bundle) or bundle.endswith("." + wanted):
                return int(running.processIdentifier())
    except Exception:
        pass  # fall through to the live window list
    wins = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionAll, Quartz.kCGNullWindowID) or []
    for w in wins:
        if str(w.get("kCGWindowOwnerName") or "").lower() == wanted:
            return int(w["kCGWindowOwnerPID"])
    raise ValueError(f"no running application named {pid_or_app_name!r}")


def _make_ax_point_value(x, y):
    """AXValueCreate(kAXValueCGPointType, ...) with the argument-shape
    defensiveness proven in U5 (CGPoint first, plain tuple second)."""
    create = getattr(_AS, "AXValueCreate", None)
    if create is None:
        raise RuntimeError("AXValueCreate not exposed by ApplicationServices")
    last_err = None
    for arg in (Quartz.CGPointMake(x, y), (float(x), float(y))):
        try:
            val = create(kAXValueCGPointType, arg)
        except Exception as e:  # noqa: BLE001 - try next arg shape
            last_err = e
            continue
        if isinstance(val, tuple):
            val = next((v for v in val if not isinstance(v, (bool, int))), None)
        if val is not None:
            return val
        last_err = RuntimeError("AXValueCreate returned None")
    raise RuntimeError(f"AXValueCreate(point) failed: {last_err}")


def move_window_to_display(pid_or_app_name, x: int, y: int,
                           display_bounds: Optional[Tuple[int, int, int, int]] = None):
    """Move a real app's window onto the virtual display.

    (x, y) are display-local; the global AX position is
    display origin + (x, y). display_bounds defaults to the most
    recently created VirtualDesktop's bounds. Mechanism is the U5
    proven route: AXUIElementSetAttributeValue(kAXPositionAttribute)
    on the app's largest AX window, which placed TextEdit exactly
    with no snap-back. Returns (pid, (global_x, global_y)) as
    requested; callers verify placement via extract_ui_kdl/capture,
    since the set itself is not proof the window stayed.
    Raises ValueError for an unknown app name and RuntimeError when
    there is no display to move onto, no AX window, or the AX set
    returns an error."""
    bounds = display_bounds if display_bounds is not None else _last_virtual_bounds
    if bounds is None:
        raise RuntimeError(
            "move_window_to_display: no display_bounds given and no "
            "VirtualDesktop has been created in this process")
    pid = _resolve_app_pid(pid_or_app_name)
    gx, gy = bounds[0] + x, bounds[1] + y
    app_ref = AXUIElementCreateApplication(pid)
    ax_wins = _ax_attr(app_ref, kAXWindowsAttribute) or []
    if not ax_wins:
        raise RuntimeError(
            f"move_window_to_display: pid {pid} has no AX windows "
            "(not running, or Accessibility not trusted)")
    # Largest window wins (U5 fallback); windows without bounds last.
    def area(win):
        b = _ax_bounds(win)
        return b[2] * b[3] if b else -1
    ax_win = max(ax_wins, key=area)
    setter = getattr(_AS, "AXUIElementSetAttributeValue", None)
    if setter is None:
        raise RuntimeError(
            "AXUIElementSetAttributeValue not exposed by ApplicationServices")
    raw = setter(ax_win, kAXPositionAttribute, _make_ax_point_value(gx, gy))
    err = raw[0] if isinstance(raw, tuple) and raw else raw
    if isinstance(err, int) and err != 0:
        raise RuntimeError(
            f"move_window_to_display: AX set position for pid {pid} "
            f"to ({gx}, {gy}) failed with AXError {err}")
    return pid, (gx, gy)


# ---------------------------------------------------------------- ring buffer
#
# Keep ~5 s of frames + AX snapshots in memory and slice, so
# capture/extract leave the decision path (Yosuke's design;
# experiments/ring-buffer, CI run 51054004763: slice median
# 0.024 ms vs on-demand 52.6 ms/p95 207.6 ms; 20 fps x 5 s frames
# 4.14 MB; AX 200 ms snapshots 0.022 MB; AXObserver notification
# latency 1.8-2.7 ms steady state). Same shape serves audio
# pre-speech buffering in the voice producer.
#
# Candidate only, not implemented: instead of precise settle
# detection on one window, run failure-tolerant parallel attempts
# across multiple windows and keep the branch that succeeds.

Slice = Tuple[object, float, float]  # (data, timestamp, age_ms)


class RingBuffer:
    """Timestamped frame + AX-snapshot rings with background threads.

    capture_fn() -> JPEG bytes; extract_fn() -> UI KDL str. Both are
    injectable so the logic is unit-testable off macOS. Slice API
    returns (data, timestamp, age_ms) or None when empty.
    latest_stable_frame is the newest frame whose SHA-1 equals its
    predecessor's (static consecutive frames are byte-identical,
    verified in the experiment); falls back to the latest frame
    when no stable pair exists yet.

    AX refresh runs every ax_interval and immediately on AXObserver
    notification. If observer registration fails for any reason the
    ring degrades to polling only (observer_active=False); polling
    alone still bounds AX age to ~ax_interval + extract cost.
    """

    def __init__(self, capture_fn: Callable[[], bytes],
                 extract_fn: Callable[[], str],
                 fps: float = 15.0, seconds: float = 5.0,
                 ax_interval: float = 0.2,
                 observer_runner: Optional[Callable] = None,
                 clock: Callable[[], float] = time.monotonic):
        self.capture_fn = capture_fn
        self.extract_fn = extract_fn
        self.fps = fps
        self.seconds = seconds
        self.ax_interval = ax_interval
        # observer_runner(stop_event, notify, pids_fn) -> bool active;
        # runs in its own thread, must return when stop_event is set.
        self.observer_runner = observer_runner
        self.clock = clock
        self._frames: deque = deque()  # (t, jpeg, sha1)
        self._ax: deque = deque()      # (t, kdl)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._ax_wake = threading.Event()
        self._threads: list = []
        self.observer_active = False
        self.frame_errors = 0
        self.ax_errors = 0
        self.observer_error: Optional[str] = None

    # -- ingestion (also used directly by tests) --

    def push_frame(self, jpeg: bytes, t: Optional[float] = None) -> None:
        t = self.clock() if t is None else t
        digest = hashlib.sha1(jpeg).digest()
        with self._lock:
            self._frames.append((t, jpeg, digest))
            cutoff = t - self.seconds
            while self._frames and self._frames[0][0] < cutoff:
                self._frames.popleft()

    def push_ax(self, kdl: str, t: Optional[float] = None) -> None:
        t = self.clock() if t is None else t
        with self._lock:
            self._ax.append((t, kdl))
            cutoff = t - self.seconds
            while self._ax and self._ax[0][0] < cutoff:
                self._ax.popleft()

    # -- slice API --

    def _slice(self, entry) -> Optional[Slice]:
        if entry is None:
            return None
        return entry[1], entry[0], (self.clock() - entry[0]) * 1000.0

    def latest_frame(self) -> Optional[Slice]:
        with self._lock:
            entry = self._frames[-1] if self._frames else None
        return self._slice(entry)

    def latest_stable_frame(self) -> Optional[Slice]:
        with self._lock:
            frames = list(self._frames)
        for i in range(len(frames) - 1, 0, -1):
            if frames[i][2] == frames[i - 1][2]:
                return self._slice(frames[i])
        return self._slice(frames[-1] if frames else None)

    def latest_ax_kdl(self) -> Optional[Slice]:
        with self._lock:
            entry = self._ax[-1] if self._ax else None
        return self._slice(entry)

    def stats(self) -> dict:
        with self._lock:
            return {
                "running": self.running,
                "frames": len(self._frames),
                "frame_bytes": sum(len(f[1]) for f in self._frames),
                "ax_snapshots": len(self._ax),
                "ax_bytes": sum(len(k.encode()) for _, k in self._ax),
                "observer_active": self.observer_active,
                "observer_error": self.observer_error,
                "frame_errors": self.frame_errors,
                "ax_errors": self.ax_errors,
            }

    def _pids_on_display(self) -> list:
        """Pids from the latest AX snapshot's win lines."""
        latest = self.latest_ax_kdl()
        if not latest:
            return []
        return sorted({int(p) for p in
                       re.findall(r"^win .* pid=(\d+)", latest[0],
                                  flags=re.MULTILINE)})

    # -- lifecycle --

    @property
    def running(self) -> bool:
        return any(t.is_alive() for t in self._threads)

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self._ax_wake.clear()
        self._threads = [
            threading.Thread(target=self._frame_loop,
                             name="ring-frames", daemon=True),
            threading.Thread(target=self._ax_loop,
                             name="ring-ax", daemon=True),
            threading.Thread(target=self._observer_loop,
                             name="ring-observer", daemon=True),
        ]
        for t in self._threads:
            t.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._ax_wake.set()
        deadline = time.monotonic() + timeout
        for t in self._threads:
            t.join(timeout=max(0.0, deadline - time.monotonic()))
        self._threads = [t for t in self._threads if t.is_alive()]

    # -- background loops --

    def _frame_loop(self) -> None:
        interval = 1.0 / self.fps
        next_t = time.monotonic()
        while not self._stop.is_set():
            now = time.monotonic()
            if now < next_t:
                self._stop.wait(min(next_t - now, 0.01))
                continue
            try:
                self.push_frame(self.capture_fn())
            except Exception:  # noqa: BLE001 - keep ring alive
                self.frame_errors += 1
            next_t += interval
            if next_t < time.monotonic() - interval:
                next_t = time.monotonic()  # fell behind: no burst

    def _ax_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.push_ax(self.extract_fn())
            except Exception:  # noqa: BLE001 - keep ring alive
                self.ax_errors += 1
            # Poll every ax_interval; observer notification wakes early.
            self._ax_wake.wait(self.ax_interval)
            self._ax_wake.clear()

    def _observer_loop(self) -> None:
        runner = self.observer_runner or _ax_observer_runner
        try:
            def _set_active(v):
                self.observer_active = bool(v)
            self.observer_active = bool(runner(
                self._stop, self._ax_wake.set, self._pids_on_display,
                _set_active))
        except Exception as e:  # noqa: BLE001 - degrade to polling
            self.observer_active = False
            self.observer_error = f"{type(e).__name__}: {e}"


def _ax_observer_runner(stop_event, notify, pids_fn,
                        set_active=lambda v: None) -> bool:
    """AXObserver registration + run-loop pump (experiment-proven
    shapes: AXObserverCreate(pid, cb, None) -> (err, observer),
    objc.callbackFor closure, CFRunLoopAddSource on the current
    run loop, NSRunLoop pumping). Registers value/title/created/
    destroyed/focus notifications on each on-display app + its
    windows; new pids are picked up on a 1 s rescan. Returns True
    if at least one observer registered; raises only on setup
    failure so the caller can record the degradation."""
    create = getattr(_AS, "AXObserverCreate", None)
    add = getattr(_AS, "AXObserverAddNotification", None)
    get_src = getattr(_AS, "AXObserverGetRunLoopSource", None)
    if not (create and add and get_src):
        raise RuntimeError("AXObserver API not exposed")

    @objc.callbackFor(create)
    def _cb(observer, element, notification, refcon):
        notify()

    from CoreFoundation import (CFRunLoopAddSource, CFRunLoopGetCurrent,
                                kCFRunLoopDefaultMode)
    from Foundation import NSDate, NSRunLoop

    notif_names = ["kAXValueChangedNotification",
                   "kAXTitleChangedNotification",
                   "kAXUIElementDestroyedNotification",
                   "kAXCreatedNotification",
                   "kAXFocusedUIElementChangedNotification"]
    registered: dict = {}  # pid -> observer (kept alive)
    last_scan = 0.0
    while not stop_event.is_set():
        now = time.monotonic()
        if now - last_scan >= 1.0:
            last_scan = now
            for pid in pids_fn():
                if pid in registered:
                    continue
                err, observer = create(pid, _cb, None)
                if err != 0 or observer is None:
                    registered[pid] = None  # do not retry every scan
                    continue
                app_ref = AXUIElementCreateApplication(pid)
                elems = [app_ref]
                wins = _ax_attr(app_ref, kAXWindowsAttribute)
                elems.extend(_as_list(wins))
                ok = 0
                for name in notif_names:
                    notif = getattr(_AS, name, name[1:])
                    for el in elems:
                        try:
                            e = add(observer, el, notif, None)
                            e = e[0] if isinstance(e, tuple) else e
                            ok += 1 if e == 0 else 0
                        except Exception:  # noqa: BLE001
                            pass
                if ok:
                    CFRunLoopAddSource(CFRunLoopGetCurrent(),
                                       get_src(observer),
                                       kCFRunLoopDefaultMode)
                    registered[pid] = observer
                    set_active(True)
                else:
                    registered[pid] = None
        NSRunLoop.currentRunLoop().runUntilDate_(
            NSDate.dateWithTimeIntervalSinceNow_(0.05))
    return any(o is not None for o in registered.values())
