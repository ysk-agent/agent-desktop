"""Core tests that run anywhere (including moka's Linux VM).

The macOS-only surfaces -- Quartz event posting, CGVirtualDisplay,
AXUIElement, the AppKit overlay -- are stubbed at the module boundary,
so what is verified here is the logic: KDL dispatch and type casting,
window-map PID resolution, the voice-input event protocol, speculative
prefill, streamed execution, expect/retry, and barge-in interrupt logging.

What this cannot verify: that a real virtual display appears, that the
overlay renders, that AX extraction matches real apps, or that
CGEventPostToPid actually lands in a target app. Those need the M1 Mac.

Run:  uv run --no-project python -m unittest discover -s tests -v
"""

import asyncio
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# --- Stub Quartz before importing actions ---------------------------------
quartz = types.ModuleType("Quartz")
quartz.posts = []          # (pid, event) from CGEventPostToPid
quartz.hid_posts = []      # events from CGEventPost
quartz.unicode_strings = []
quartz.kCGEventLeftMouseDown = 1
quartz.kCGEventLeftMouseUp = 2
quartz.kCGMouseButtonLeft = 0
quartz.kCGHIDEventTap = 0
quartz.CGPointMake = lambda x, y: (x, y)
quartz.CGEventCreateMouseEvent = lambda src, kind, pt, btn: ("mouse", kind, pt)
quartz.CGEventCreateKeyboardEvent = lambda src, code, pressed: ("key", code, pressed)
quartz.CGEventKeyboardSetUnicodeString = (
    lambda ev, n, text: quartz.unicode_strings.append(text))
quartz.CGEventPostToPid = lambda pid, ev: quartz.posts.append((pid, ev))
quartz.CGEventPost = lambda tap, ev: quartz.hid_posts.append(ev)
quartz.CGEventCreate = lambda src: ("null",)
quartz.CGEventGetLocation = lambda ev: (0, 0)
quartz.CGWarpMouseCursorPosition = lambda pt: None
sys.modules["Quartz"] = quartz

# --- Stub openai and desktop before importing bridge ----------------------
openai_stub = types.ModuleType("openai")


class _FakeAsyncOpenAI:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


openai_stub.AsyncOpenAI = _FakeAsyncOpenAI
sys.modules["openai"] = openai_stub

UI_KDL = 'win "Safari" pid=4242 x=0 y=0 w=1280 h=800 {\n  btn "OK" id=1 x=100 y=200\n}'
desktop_stub = types.ModuleType("desktop")
desktop_stub.VirtualDesktop = object
desktop_stub.MultiCursorOverlay = object
desktop_stub.extract_ui_kdl = lambda bounds: UI_KDL
sys.modules["desktop"] = desktop_stub

import bridge  # noqa: E402
from actions import Actions  # noqa: E402
from input_server import InputServer  # noqa: E402
from voice_client import VoiceInputClient  # noqa: E402


class FakeOverlay:
    def __init__(self):
        self.cursors = []

    def update_cursor(self, agent_id, name, x, y, rgb=None, clicking=False):
        self.cursors.append((agent_id, x, y, clicking))


class TestActions(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        quartz.posts.clear()
        quartz.hid_posts.clear()
        quartz.unicode_strings.clear()
        self.overlay = FakeOverlay()
        self.actions = Actions((100, 50, 1280, 800), overlay=self.overlay)
        self.actions.update_window_map(UI_KDL)

    async def test_click_resolves_pid_and_offsets_by_display_origin(self):
        await self.actions.dispatch_kdl_line("click 100 200")
        self.assertEqual([pid for pid, _ in quartz.posts], [4242, 4242])
        # local (100, 200) + display origin (100, 50)
        self.assertEqual(quartz.posts[0][1], ("mouse", 1, (200, 250)))
        self.assertEqual(self.overlay.cursors[0][1:], (100, 200, True))
        self.assertEqual(self.overlay.cursors[-1][1:], (100, 200, False))

    async def test_kwargs_and_type_casting(self):
        await self.actions.dispatch_kdl_line("click x=10 y=20")
        self.assertEqual(quartz.posts[0][1][2], (110, 70))

    async def test_type_with_enter(self):
        await self.actions.dispatch_kdl_line("click 100 200")
        quartz.posts.clear()
        await self.actions.dispatch_kdl_line('type "hello world" enter=true')
        self.assertEqual(quartz.unicode_strings, ["hello world"])
        self.assertIn((4242, ("key", 36, True)), quartz.posts)
        self.assertIn((4242, ("key", 36, False)), quartz.posts)

    async def test_expect_and_ignored_lines(self):
        await self.actions.dispatch_kdl_line('expect "完了"')
        self.assertEqual(self.actions.expect_substring, "完了")
        for line in ["", "// comment", "{", "}", "nosuchcmd 1 2", "_cast 1 int",
                     'btn "OK" id=1 x=100 y=200']:
            # Ignored lines report False so callers log them as not executed.
            self.assertFalse(await self.actions.dispatch_kdl_line(line), line)

    async def test_semicolon_nodes_and_trailing_comment(self):
        executed = await self.actions.dispatch_kdl_line(
            "click 100 200; wait ms=1 // done")
        self.assertTrue(executed)
        self.assertEqual([pid for pid, _ in quartz.posts], [4242, 4242])

    async def test_kdl_boolean_and_escapes(self):
        await self.actions.dispatch_kdl_line("click 100 200")
        quartz.posts.clear()
        await self.actions.dispatch_kdl_line(r'type "a\nb \"q\"" enter=#true')
        self.assertEqual(quartz.unicode_strings, ['a\nb "q"'])
        self.assertIn((4242, ("key", 36, True)), quartz.posts)

    async def test_malformed_lines_raise_not_reinterpret(self):
        for line in ['type "hi" enter=maybe', "click 100 200 300",
                     "click x=100 z=200", "click x=100 x=200",
                     'type "unterminated']:
            with self.assertRaises(ValueError, msg=line):
                await self.actions.dispatch_kdl_line(line)

    async def test_window_map_ignores_geometry_in_title(self):
        self.actions.update_window_map(
            'win "x=999 y=999 pid=1" pid=4242 x=10 y=20 w=400 h=300 {')
        self.assertEqual(self.actions.window_rects, [(4242, 10, 20, 400, 300)])


class TestInputServer(unittest.IsolatedAsyncioTestCase):
    async def test_events_and_barge_in_not_queued(self):
        events = []

        class Runner:
            async def on_voice_start(self):
                events.append("start")

            async def on_voice_end(self, text):
                events.append(f"end:{text}")
                await asyncio.sleep(0.5)
                events.append("exec-done")

        server = InputServer(Runner(), port=18766)
        await server.start()
        client = VoiceInputClient(port=18766)
        self.assertEqual(await client.voice_start(), {"ok": True})
        self.assertEqual(await client.voice_end("開いて"), {"ok": True})
        await asyncio.sleep(0.05)
        self.assertEqual(await client.voice_start(), {"ok": True})
        await asyncio.sleep(0.05)
        # barge-in start processed while the voice_end execution still runs
        self.assertEqual(events, ["start", "end:開いて", "start"])
        await client.close()


class FakeDesktop:
    bounds = (100, 50, 1280, 800)

    def capture_jpeg_b64(self, quality=0.65):
        return "Zm9v"


class _Chunk:
    def __init__(self, content):
        self.choices = [types.SimpleNamespace(
            delta=types.SimpleNamespace(content=content))]


class FakeStream:
    def __init__(self, lines, hang=False):
        self.lines = lines
        self.hang = hang

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for line in self.lines:
            yield _Chunk(line + "\n")
        if self.hang:
            await asyncio.sleep(3600)


class FakeClient:
    """Scripted stand-in for AsyncOpenAI: prefill replies 'ok', streams
    are taken from a queue, one per execution turn."""

    def __init__(self, streams):
        self.streams = list(streams)
        self.calls = []
        outer = self

        class Completions:
            async def create(self, model, messages, stream=False, **kw):
                outer.calls.append({"stream": stream, "messages": list(messages)})
                if stream:
                    return outer.streams.pop(0)
                msg = types.SimpleNamespace(content="ok")
                return types.SimpleNamespace(
                    choices=[types.SimpleNamespace(message=msg)])

        self.chat = types.SimpleNamespace(completions=Completions())


class TestBridge(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        quartz.posts.clear()
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "logs").mkdir()
        (root / "AGENTS.md").write_text("# guide\n", encoding="utf-8")
        (root / "actions.py").write_text(
            "class Actions:\n    def update_window_map(self): ...\n",
            encoding="utf-8")
        (root / "memory.kdl").write_text("", encoding="utf-8")
        (root / "logs" / "events.kdl").write_text("", encoding="utf-8")
        self.prev_cwd = os.getcwd()
        os.chdir(root)
        self.runner = bridge.AgentRunner(FakeDesktop(), FakeOverlay())

    def tearDown(self):
        os.chdir(self.prev_cwd)
        self.tmp.cleanup()

    def events_log(self):
        return Path("logs/events.kdl").read_text(encoding="utf-8")

    async def test_prefill_then_streamed_execution(self):
        bridge.client = FakeClient([FakeStream(
            ["click 100 200", 'type "hi" enter=true'])])
        await self.runner.on_voice_start()
        await self.runner.prefill_task
        # system + screenshot/UI turn + assistant 'ok'
        self.assertEqual([m["role"] for m in self.runner.messages],
                         ["system", "user", "assistant"])
        self.assertEqual(self.runner.messages[-1]["content"], "ok")
        self.assertIn("btn \"OK\"", self.runner.messages[1]["content"][1]["text"])

        await self.runner.on_voice_end("OKを押して")
        self.assertEqual([pid for pid, _ in quartz.posts][:2], [4242, 4242])
        log = self.events_log()
        self.assertIn('user ts=', log)
        self.assertIn('"OKを押して"', log)
        self.assertIn('exec ts=', log)
        self.assertIn('status="done"', log)

    async def test_malformed_line_logged_error_stream_continues(self):
        bridge.client = FakeClient([FakeStream(
            ['type "hi" enter=maybe', "nosuchcmd 1", "click 100 200"])])
        await self.runner.on_voice_start()
        await self.runner.on_voice_end("テスト")
        log = self.events_log()
        self.assertIn('status="error:', log)
        self.assertIn('status="ignored"', log)
        self.assertIn('status="done"', log)

    async def test_expect_failure_retries_once_with_fresh_screen(self):
        bridge.client = FakeClient([
            FakeStream(['expect "完了"', "click 100 200"]),
            FakeStream(["click 100 200"]),
        ])
        await self.runner.on_voice_start()
        await self.runner.on_voice_end("完了まで進めて")
        stream_calls = [c for c in bridge.client.calls if c["stream"]]
        self.assertEqual(len(stream_calls), 2)

    async def test_barge_in_cancels_and_logs_interrupt(self):
        bridge.client = FakeClient([FakeStream(["click 100 200"], hang=True),
                                    FakeStream([])])
        await self.runner.on_voice_start()
        exec_task = asyncio.create_task(self.runner.on_voice_end("長い作業"))
        await asyncio.sleep(0.1)
        await self.runner.on_voice_start()  # barge-in
        with self.assertRaises(asyncio.CancelledError):
            await exec_task
        self.assertIn('interrupt ts=', self.events_log())
        self.assertIn('reason="barge_in"', self.events_log())


if __name__ == "__main__":
    unittest.main()
