import re
import time
import inspect
import asyncio
from typing import Optional, Tuple, get_type_hints
import Quartz

from kdl_subset import cast_value, escape_kdl_string, split_nodes, tokenize

LOG_PATH = "logs/events.kdl"

def log_kdl(line: str):
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")

def _esc(text: str) -> str:
    return escape_kdl_string(text)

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
                # Parse properties only after the quoted title, so a title
                # containing e.g. "x=123" cannot pollute the geometry.
                tokens = tokenize(line)
                props = {}
                for text, eq in tokens[1:]:
                    if eq is not None:
                        props[text[:eq]] = text[eq + 1:]
                try:
                    rect = tuple(int(props[k]) for k in ("pid", "x", "y", "w", "h"))
                except (KeyError, ValueError):
                    continue
                self.window_rects.append(rect)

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

    async def dispatch_kdl_line(self, line: str) -> bool:
        """KDLサブセットの1行をパースしてgetattrでメソッドへ自動ディスパッチ。

        Returns True if at least one node executed. Unknown commands and
        structural lines ({, }) return False so the caller can log them
        as not executed. Malformed nodes (unknown property, extra value,
        invalid boolean/number) raise ValueError.
        """
        executed = False
        for node in split_nodes(line):
            if node in ("{", "}"):
                continue
            if await self._dispatch_node(node):
                executed = True
        return executed

    async def _dispatch_node(self, node: str) -> bool:
        tokens = tokenize(node)
        if not tokens:
            return False
        cmd = tokens[0][0]
        if cmd.startswith("_"):
            return False
        fn = getattr(self, cmd, None)
        if not callable(fn) or cmd in ("dispatch_kdl_line", "update_window_map"):
            return False

        hints = get_type_hints(fn)
        param_names = list(inspect.signature(fn).parameters.keys())
        args, kwargs = [], {}

        for text, eq in tokens[1:]:
            if eq is not None:
                k, v = text[:eq], text[eq + 1:]
                if k not in param_names:
                    raise ValueError(f"{cmd}: unknown property {k!r}")
                if k in kwargs:
                    raise ValueError(f"{cmd}: duplicate property {k!r}")
                kwargs[k] = cast_value(v, hints.get(k, str))
            else:
                idx = len(args)
                if idx >= len(param_names):
                    raise ValueError(f"{cmd}: extra positional value {text!r}")
                args.append(cast_value(text, hints.get(param_names[idx], str)))

        await fn(*args, **kwargs)
        return True
