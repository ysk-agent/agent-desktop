import re
import time
import shlex
import inspect
import asyncio
from typing import Optional, Tuple, get_type_hints
import Quartz

LOG_PATH = "logs/events.kdl"

def log_kdl(line: str):
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")

def _esc(text: str) -> str:
    return str(text).replace("\n", " ").replace('"', '\\"')

class Actions:
    """LLMが参照するアクション定義兼エグゼキューター"""

    def __init__(self, display_bounds: Tuple[int, int, int, int], overlay=None, agent_id="agent-1", agent_name="Ember-1", rgb=(0.1, 0.6, 1.0)):
        self.vx, self.vy, self.vw, self.vh = display_bounds
        self.overlay = overlay
        self.agent_id = agent_id
        self.agent_name = agent_name
        self.rgb = rgb
        self.window_rects = []  # [(pid, rx, ry, rw, rh), ...]
        self.last_pid: Optional[int] = None
        self.expect_substring: Optional[str] = None

    def update_window_map(self, ui_kdl: str):
        self.window_rects.clear()
        for line in ui_kdl.splitlines():
            if line.startswith("win "):
                m = {k: int(v) for k, v in re.findall(r'(pid|x|y|w|h)=(-?\d+)', line)}
                if len(m) == 5:
                    self.window_rects.append((m["pid"], m["x"], m["y"], m["w"], m["h"]))

    def _resolve_pid(self, lx: int, ly: int) -> Optional[int]:
        for pid, rx, ry, rw, rh in self.window_rects:
            if rx <= lx <= rx + rw and ry <= ly <= ry + rh:
                return pid
        return self.window_rects[0][0] if self.window_rects else self.last_pid

    async def click(self, x: int, y: int):
        """指定座標(1280x800内)をバックグラウンドクリック

        Verified 2026-12-22 on macos-15-intel CI: CGEventPostToPid mouse
        events do NOT reach an NSButton (with or without clickState),
        while HID-tap posting does. See REPORT.md; the click route
        (AXPress vs HID tap vs SkyLight) is an open design decision.
        """
        pid = self._resolve_pid(x, y)
        self.last_pid = pid
        if self.overlay:
            self.overlay.update_cursor(self.agent_id, self.agent_name, x, y, rgb=self.rgb, clicking=True)

        pt = Quartz.CGPointMake(self.vx + x, self.vy + y)
        down = Quartz.CGEventCreateMouseEvent(None, Quartz.kCGEventLeftMouseDown, pt, Quartz.kCGMouseButtonLeft)
        up = Quartz.CGEventCreateMouseEvent(None, Quartz.kCGEventLeftMouseUp, pt, Quartz.kCGMouseButtonLeft)

        if pid:
            Quartz.CGEventPostToPid(pid, down)
            Quartz.CGEventPostToPid(pid, up)
        else:
            orig = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, down)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, up)
            Quartz.CGWarpMouseCursorPosition(orig)

        await asyncio.sleep(0.06)
        if self.overlay:
            self.overlay.update_cursor(self.agent_id, self.agent_name, x, y, rgb=self.rgb, clicking=False)

    async def type(self, text: str, enter: bool = False):
        """フォーカス中のウィンドウへ文字列を直接入力"""
        ev = Quartz.CGEventCreateKeyboardEvent(None, 0, True)
        Quartz.CGEventKeyboardSetUnicodeString(ev, len(text), text)
        if self.last_pid:
            Quartz.CGEventPostToPid(self.last_pid, ev)
        else:
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)

        if enter:
            for pressed in (True, False):
                ret = Quartz.CGEventCreateKeyboardEvent(None, 36, pressed)
                Quartz.CGEventPostToPid(self.last_pid, ret) if self.last_pid else Quartz.CGEventPost(Quartz.kCGHIDEventTap, ret)
        await asyncio.sleep(0.05)

    async def wait(self, ms: int = 200):
        """指定ミリ秒待機"""
        await asyncio.sleep(ms / 1000.0)

    async def expect(self, substring: str):
        """アクション後のUI KDLに含まれるべき文字列を登録"""
        self.expect_substring = substring

    async def dispatch_kdl_line(self, line: str):
        """KDLの1行をパースしてgetattrでメソッドへ自動ディスパッチ"""
        line = line.strip()
        if not line or line.startswith("//") or line in ("{", "}"):
            return
        try:
            tokens = shlex.split(line)
        except ValueError:
            tokens = line.split()

        cmd = tokens[0]
        if cmd.startswith("_"):
            return
        fn = getattr(self, cmd, None)
        if not callable(fn):
            return

        hints = get_type_hints(fn)
        sig = inspect.signature(fn)
        args, kwargs = [], {}

        for tok in tokens[1:]:
            if "=" in tok:
                k, v = tok.split("=", 1)
                if k in sig.parameters:
                    kwargs[k] = self._cast(v, hints.get(k, str))
            else:
                idx = len(args)
                param_names = list(sig.parameters.keys())
                if idx < len(param_names):
                    args.append(self._cast(tok, hints.get(param_names[idx], str)))

        await fn(*args, **kwargs)

    @staticmethod
    def _cast(val: str, target_type):
        if target_type is int:
            return int(float(val))
        if target_type is float:
            return float(val)
        if target_type is bool:
            return val.lower() in ("true", "1", "yes")
        return str(val)
