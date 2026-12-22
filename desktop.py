import io
import base64
import ctypes
import time
from typing import Tuple, Optional
import objc
import Quartz
from dispatch import DISPATCH_QUEUE_PRIORITY_HIGH, dispatch_get_global_queue
from kdl_subset import escape_kdl_string
from Cocoa import (
    NSView, NSWindow, NSColor, NSScreen,
    NSBorderlessWindowMask, NSBackingStoreBuffered, NSScreenSaverWindowLevel,
    NSWindowCollectionBehaviorCanJoinAllSpaces, NSWindowCollectionBehaviorStationary
)
from ApplicationServices import (
    AXUIElementCreateApplication, AXUIElementCopyAttributeValue, AXValueGetValue,
    kAXValueCGPointType, kAXValueCGSizeType, kAXWindowsAttribute, kAXRoleAttribute,
    kAXTitleAttribute, kAXDescriptionAttribute, kAXValueAttribute,
    kAXPositionAttribute, kAXSizeAttribute, kAXChildrenAttribute, kAXEnabledAttribute
)

# プライベートAPI (CGVirtualDisplay) の動的ロード
_cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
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
                break
            if time.monotonic() > deadline:
                raise RuntimeError(
                    f"virtual display bounds {self.bounds} != {width}x{height}")
            time.sleep(0.1)

    def capture_jpeg_b64(self, quality: float = 0.65) -> str:
        """仮想ディスプレイ領域を高速JPEG Base64化"""
        img = Quartz.CGDisplayCreateImage(self.display_id)
        data = Quartz.CFDataCreateMutable(None, 0)
        dest = Quartz.CGImageDestinationCreateWithData(data, "public.jpeg", 1, None)
        opts = {Quartz.kCGImageDestinationLossyCompressionQuality: quality}
        Quartz.CGImageDestinationAddImage(dest, img, opts)
        Quartz.CGImageDestinationFinalize(dest)
        return base64.b64encode(bytes(data)).decode("ascii")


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

def _ax_bounds(el) -> Optional[Tuple[int, int, int, int]]:
    p, s = _ax_attr(el, kAXPositionAttribute), _ax_attr(el, kAXSizeAttribute)
    if not p or not s:
        return None
    ok1, pt = AXValueGetValue(p, kAXValueCGPointType, None)
    ok2, sz = AXValueGetValue(s, kAXValueCGSizeType, None)
    return (int(pt.x), int(pt.y), int(sz.width), int(sz.height)) if (ok1 and ok2) else None

def extract_ui_kdl(bounds: Tuple[int, int, int, int], max_depth=12, max_elements=120) -> str:
    vx, vy, vw, vh = bounds
    v_right, v_bottom = vx + vw, vy + vh
    wins = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
        Quartz.kCGNullWindowID
    )
    pids = {}
    for w in wins:
        b = w.get("kCGWindowBounds", {})
        wx, wy, ww, wh = int(b.get("X", 0)), int(b.get("Y", 0)), int(b.get("Width", 0)), int(b.get("Height", 0))
        if vx <= wx + ww // 2 < v_right and vy <= wy + wh // 2 < v_bottom and ww > 50 and wh > 50:
            pid = w.get("kCGWindowOwnerPID")
            if pid and pid not in pids:
                pids[pid] = w.get("kCGWindowOwnerName", "App")

    lines = [f'// display: {vw}x{vh}']
    eid = 1
    for pid, app_name in pids.items():
        app_ref = AXUIElementCreateApplication(pid)
        for ax_win in (_ax_attr(app_ref, kAXWindowsAttribute) or []):
            wb = _ax_bounds(ax_win)
            if not wb or not (vx <= wb[0] + wb[2] // 2 < v_right and vy <= wb[1] + wb[3] // 2 < v_bottom):
                continue
            title = escape_kdl_string(
                str(_ax_attr(ax_win, kAXTitleAttribute) or app_name)[:30])
            lines.append(f'win "{title}" pid={pid} x={wb[0]-vx} y={wb[1]-vy} w={wb[2]} h={wb[3]} {{')

            queue = [(ax_win, 0)]
            while queue and eid <= max_elements:
                curr, depth = queue.pop(0)
                if depth > max_depth:
                    continue
                role = ROLE_MAP.get(_ax_attr(curr, kAXRoleAttribute))
                if role and _ax_attr(curr, kAXEnabledAttribute) is not False:
                    eb = _ax_bounds(curr)
                    if eb and eb[2] > 2 and eb[3] > 2:
                        cx, cy = (eb[0] - vx) + eb[2] // 2, (eb[1] - vy) + eb[3] // 2
                        if 0 <= cx <= vw and 0 <= cy <= vh:
                            lbl = escape_kdl_string(str(
                                _ax_attr(curr, kAXTitleAttribute)
                                or _ax_attr(curr, kAXDescriptionAttribute) or "")[:35])
                            val = _ax_attr(curr, kAXValueAttribute)
                            v_str = f' val="{escape_kdl_string(str(val)[:20])}"' if isinstance(val, str) and val else ""
                            lines.append(f'  {role} "{lbl}" id={eid} x={cx} y={cy}{v_str}')
                            eid += 1
                for c in (_ax_attr(curr, kAXChildrenAttribute) or [])[:40]:
                    queue.append((c, depth + 1))
            lines.append("}")
    return "\n".join(lines)
