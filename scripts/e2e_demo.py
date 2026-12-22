"""F1 full-loop demo gate for macOS (CI: macos-15-intel, no real API/key).

One run exercises the whole loop with only the model faked:

    fake voice producer (VoiceInputClient)
      -> InputServer -> AgentRunner.on_voice_start   (speculative prefill)
      -> mock model replies "ok"
      -> VoiceInputClient.voice_end("ボタンを押して")
      -> AgentRunner.on_voice_end
      -> mock model streams KDL:  click 300 250 / expect "Clicked"
      -> Actions clicks the target app's button on the virtual display
         (through the normal Actions path; this script implements no
         click of its own)
      -> bridge verifies `expect` against fresh UI KDL, retrying if the
         post-click title has not appeared

The target button is titled "PressMe" before the click and its handler
retitles it "Clicked" (the window title follows), so `expect "Clicked"`
is a real post-click verification, not a tautology: it can only pass if
the click actually landed and the UI changed. If the first attempt's
expect check misses (click missed, or AX lag), bridge retries and the
mock streams the same two lines again, exactly as a real model
re-issuing the action would; the summary reports how many execution
turns that took. Bridge only verifies expect on the first two turns
(retry_count < 2), so a third turn counts as expect NOT verified even
if the title shows up afterwards.

Unlike scripts/native_smoke.py (a survey that continues past failures),
this is a demo gate: every stage prints PASS/FAIL, a SUMMARY json line
is printed at the end, and the exit code is non-zero if any stage
fails. Stages after a failed prerequisite are reported FAIL (skipped),
except the final three checks (click landed / expect verified / events
log), which always run once execution was attempted so one failure
does not hide the others.

bridge.py reads AGENTS.md / actions.py / memory.kdl / logs/events.kdl
relative to cwd and appends to logs/events.kdl, so the demo chdirs
into a temp sandbox holding copies of those files (plus kdl_subset.py,
which actions.py imports) and never pollutes the repo log. Imports
happen from the repo root before the chdir.

Usage: uv run python scripts/e2e_demo.py
"""

import asyncio
import base64
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import types
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

STAGES = [
    "display",
    "target",
    "prefill",
    "voice_events",
    "click_landed",
    "expect_verified",
    "events_log",
]
RESULTS = {}  # stage -> (ok, detail)

TRANSCRIPT = "ボタンを押して"
# Display-local centre of the target button (window at local (100, 100),
# button frame as in native_smoke.py; AX reported btn x=300 y=249).
CLICK_X, CLICK_Y = 300, 250
EXEC_LINES = [f"click {CLICK_X} {CLICK_Y}", 'expect "Clicked"']


def record(stage, ok, detail):
    RESULTS[stage] = (bool(ok), str(detail))
    print(f"{'PASS' if ok else 'FAIL'} {stage}: {detail}", flush=True)


def skip_unrecorded(reason):
    for stage in STAGES:
        if stage not in RESULTS:
            record(stage, False, f"skipped: {reason}")


class Abort(Exception):
    """A prerequisite stage failed; remaining stages are skipped."""


# --------------------------------------------------------------------------
# Mock model: replaces bridge.client. Prefill returns "ok"; every
# execution turn streams the same KDL lines (so a bridge expect-retry
# re-issues the click). Chunks split a line mid-way to exercise the
# bridge's stream reassembly.
# --------------------------------------------------------------------------

class _Chunk:
    def __init__(self, content):
        self.choices = [types.SimpleNamespace(
            delta=types.SimpleNamespace(content=content))]


class _FakeStream:
    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        text = "\n".join(EXEC_LINES) + "\n"
        cut = len(text) // 2
        yield _Chunk(text[:cut])
        await asyncio.sleep(0.05)
        yield _Chunk(text[cut:])


class FakeClient:
    """Scripted stand-in for AsyncOpenAI (same shape as tests/test_core.py)."""

    def __init__(self):
        self.calls = []  # {"stream": bool, "model": str, "messages": [...]}
        outer = self

        class Completions:
            async def create(self, model=None, messages=None, stream=False, **kw):
                outer.calls.append({
                    "stream": bool(stream),
                    "model": model,
                    "messages": list(messages or []),
                })
                if stream:
                    return _FakeStream()
                msg = types.SimpleNamespace(content="ok")
                return types.SimpleNamespace(
                    choices=[types.SimpleNamespace(message=msg)])

        self.chat = types.SimpleNamespace(completions=Completions())

    @property
    def prefill_calls(self):
        return [c for c in self.calls if not c["stream"]]

    @property
    def stream_calls(self):
        return [c for c in self.calls if c["stream"]]


# --------------------------------------------------------------------------
# Target app (child process, --target-app mode; pattern from native_smoke.py)
# --------------------------------------------------------------------------

def target_app_main(workdir: str, cocoa_x: float, cocoa_y: float) -> None:
    """Window with one button; writes ready/clicked files.

    The button starts titled "PressMe"; the click handler retitles it
    "Clicked" (and the window title likewise) so the bridge's
    `expect "Clicked"` verifies an observable post-click UI change.
    """
    from Cocoa import (NSApplication, NSApplicationActivationPolicyAccessory,
                       NSBackingStoreBuffered, NSButton, NSObject, NSTimer,
                       NSWindow, NSWindowStyleMaskTitled)
    import Quartz

    work = Path(workdir)
    clicks = {"n": 0}
    holder = {}

    class Handler(NSObject):
        def clicked_(self, sender):
            clicks["n"] += 1
            sender.setTitle_("Clicked")
            window = holder.get("window")
            if window is not None:
                window.setTitle_("agent-desktop target Clicked")
            (work / "clicked").write_text(str(clicks["n"]), encoding="utf-8")

        def timeout_(self, timer):
            NSApplication.sharedApplication().terminate_(None)

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    handler = Handler.alloc().init()

    class FreeWindow(NSWindow):
        # NSWindow otherwise constrains the frame onto the primary
        # screen (observed on CI: requested x=2020, placed at x=900),
        # which keeps the window off the virtual display entirely.
        def constrainFrameRect_toScreen_(self, frameRect, screen):
            return frameRect

    window = FreeWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        Quartz.CGRectMake(cocoa_x, cocoa_y, 400, 300),
        NSWindowStyleMaskTitled, NSBackingStoreBuffered, False)
    holder["window"] = window
    window.setTitle_("agent-desktop target")
    button = NSButton.alloc().initWithFrame_(Quartz.CGRectMake(150, 130, 100, 40))
    button.setTitle_("PressMe")
    button.setTarget_(handler)
    button.setAction_("clicked:")
    window.contentView().addSubview_(button)
    window.setFrame_display_(
        Quartz.CGRectMake(cocoa_x, cocoa_y, 400, 328), True)
    window.orderFrontRegardless()
    app.activateIgnoringOtherApps_(True)

    NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
        90.0, handler, "timeout:", None, False)
    frame = window.frame()
    screen = window.screen()
    sframe = screen.frame() if screen else None
    (work / "ready").write_text(json.dumps({
        "pid": os.getpid(),
        "window_frame_cocoa": [frame.origin.x, frame.origin.y,
                               frame.size.width, frame.size.height],
        "screen_frame_cocoa": ([sframe.origin.x, sframe.origin.y,
                                sframe.size.width, sframe.size.height]
                               if sframe else None),
        "is_visible": bool(window.isVisible()),
        "is_key": bool(window.isKeyWindow()),
    }), encoding="utf-8")
    app.run()


# --------------------------------------------------------------------------
# Demo pipeline
# --------------------------------------------------------------------------

async def wait_until(predicate, timeout, interval=0.05):
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return predicate()
        await asyncio.sleep(interval)


def make_sandbox(root: Path) -> None:
    """Copies of everything bridge.py reads relative to cwd, so the
    demo's events log lands in the sandbox, never the repo."""
    for name in ("AGENTS.md", "actions.py", "kdl_subset.py"):
        shutil.copyfile(REPO_ROOT / name, root / name)
    memory = REPO_ROOT / "memory.kdl"
    if memory.exists():
        shutil.copyfile(memory, root / "memory.kdl")
    else:
        (root / "memory.kdl").write_text("", encoding="utf-8")
    (root / "logs").mkdir()
    (root / "logs" / "events.kdl").write_text("", encoding="utf-8")


async def run_demo() -> int:
    print(f"platform: {platform.platform()} machine={platform.machine()}")
    print(f"macOS: {platform.mac_ver()[0]} python: {platform.python_version()}")

    from Cocoa import (NSApplication, NSApplicationActivationPolicyAccessory,
                       NSScreen)

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)

    import bridge
    from desktop import MultiCursorOverlay, VirtualDesktop, extract_ui_kdl
    from input_server import InputServer
    from voice_client import VoiceInputClient

    fake = FakeClient()
    bridge.client = fake

    ctx = {}  # shared state across stages
    prev_cwd = os.getcwd()
    with tempfile.TemporaryDirectory(prefix="agent-desktop-e2e-") as tmp:
        sandbox = Path(tmp)
        target_dir = sandbox / "target"
        target_dir.mkdir()
        try:
            make_sandbox(sandbox)
            os.chdir(sandbox)
            await pipeline(ctx, fake, bridge, VirtualDesktop,
                           MultiCursorOverlay, extract_ui_kdl,
                           InputServer, VoiceInputClient, NSScreen,
                           sandbox, target_dir)
        except Abort:
            pass
        except Exception as e:  # unexpected: fail everything unrecorded
            traceback.print_exc()
            skip_unrecorded(f"unexpected {type(e).__name__}: {e}")
        finally:
            await cleanup(ctx)
            os.chdir(prev_cwd)

    skip_unrecorded("not reached")
    summary = {stage: RESULTS[stage][0] for stage in STAGES}
    print("SUMMARY " + json.dumps(
        {"stages": summary,
         "details": {s: RESULTS[s][1] for s in STAGES},
         "stream_turns": len(fake.stream_calls),
         "prefill_calls": len(fake.prefill_calls)},
        ensure_ascii=False))
    return 0 if all(summary.values()) else 1


async def cleanup(ctx):
    client = ctx.get("voice_client")
    if client is not None:
        try:
            await client.close()
        except Exception:
            pass
    server = ctx.get("server")
    raw = getattr(server, "_server", None) if server is not None else None
    if raw is not None:
        raw.close()
        try:
            await raw.wait_closed()
        except Exception:
            pass
    proc = ctx.get("target_proc")
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


async def pipeline(ctx, fake, bridge, VirtualDesktop, MultiCursorOverlay,
                   extract_ui_kdl, InputServer, VoiceInputClient, NSScreen,
                   sandbox, target_dir):
    # -- Stage: display --------------------------------------------------
    try:
        vd = VirtualDesktop(1280, 800, refresh_rate=60.0)
        ctx["vd"] = vd
        assert vd.bounds[2:] == (1280, 800), f"bounds={vd.bounds}"
        raw = base64.b64decode(vd.capture_jpeg_b64())
        assert raw[:2] == b"\xff\xd8" and len(raw) > 0, "capture is not a JPEG"
        overlay = MultiCursorOverlay(vd.bounds)
        ctx["overlay"] = overlay
        record("display", True,
               f"bounds={vd.bounds} jpeg_bytes={len(raw)} "
               f"overlay_visible={overlay.window.isVisible()}")
    except Exception as e:
        traceback.print_exc(limit=3)
        record("display", False, f"{type(e).__name__}: {e}")
        raise Abort
    vd, overlay = ctx["vd"], ctx["overlay"]

    # -- Stage: target ---------------------------------------------------
    try:
        vx, vy, _vw, _vh = vd.bounds
        # Window at local (100, 100), 400x300; button centre local (300, 250).
        primary_h = NSScreen.screens()[0].frame().size.height
        cocoa_x = vx + 100
        cocoa_y = primary_h - (vy + 100 + 300)
        proc = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--target-app",
             str(target_dir), str(cocoa_x), str(cocoa_y)])
        ctx["target_proc"] = proc
        ready = target_dir / "ready"
        assert await wait_until(ready.exists, timeout=10), \
            "target app did not become ready"
        info = json.loads(ready.read_text(encoding="utf-8"))
        print(f"target ready: {info} primary_h={primary_h} "
              f"requested_cocoa=({cocoa_x}, {cocoa_y})")
        assert info["is_visible"], f"target window not visible: {info}"
        assert proc.poll() is None, f"target exited early rc={proc.poll()}"

        # AX may lag window creation; poll until the button is extractable.
        kdl = ""
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            kdl = await asyncio.to_thread(extract_ui_kdl, vd.bounds)
            if "PressMe" in kdl:
                break
            await asyncio.sleep(0.25)
        print("--- ui kdl (before voice) ---\n" + kdl + "\n-----------------------------")
        assert "PressMe" in kdl, "AX extraction never saw the PressMe button"
        assert "Clicked" not in kdl, "Clicked present before any click"
        record("target", True,
               f"pid={info['pid']} ax_saw_button=True "
               f"click_point=({CLICK_X}, {CLICK_Y})")
    except Exception as e:
        traceback.print_exc(limit=3)
        record("target", False, f"{type(e).__name__}: {e}")
        raise Abort

    runner = bridge.AgentRunner(vd, overlay)
    ctx["runner"] = runner

    # -- Voice producer wiring (acks judged in prefill/voice_events) -----
    server = None
    port = None
    for candidate in range(18765, 18776):
        try:
            server = InputServer(runner, host="127.0.0.1", port=candidate)
            await server.start()
            port = candidate
            break
        except OSError:
            server = None
    if server is None:
        record("voice_events", False, "could not bind InputServer on 18765-18775")
        raise Abort
    ctx["server"] = server
    voice = VoiceInputClient(host="127.0.0.1", port=port)
    ctx["voice_client"] = voice
    await voice.connect()

    # -- Stage: prefill (voice_start -> mock "ok") -----------------------
    try:
        ack_start = await voice.voice_start()
        ctx["ack_start"] = ack_start
        assert ack_start.get("ok") is True, f"voice_start ack={ack_start}"
        # The ack precedes execution (InputServer dispatches as a task),
        # so poll for the prefill task the runner spawns.
        assert await wait_until(
            lambda: runner.prefill_task is not None
            and runner.prefill_task.done(), timeout=15), \
            "prefill did not finish within 15s"
        exc = runner.prefill_task.exception()
        assert exc is None, f"prefill raised {type(exc).__name__}: {exc}"
        assert len(fake.prefill_calls) == 1, \
            f"prefill calls={len(fake.prefill_calls)}"
        assert runner.messages[-1] == {"role": "assistant", "content": "ok"}, \
            f"last message={runner.messages[-1]!r}"
        sent = json.dumps(fake.prefill_calls[0]["messages"],
                          ensure_ascii=False)
        assert "PressMe" in sent, "prefill context did not contain the button"
        assert "data:image/jpeg;base64," in sent, \
            "prefill context did not contain a screenshot"
        record("prefill", True,
               f"voice_start ack ok, model={fake.prefill_calls[0]['model']} "
               f"reply='ok', context had screenshot + PressMe UI KDL")
    except Exception as e:
        traceback.print_exc(limit=3)
        record("prefill", False, f"{type(e).__name__}: {e}")
        if runner.prefill_task is not None and not runner.prefill_task.done():
            runner.prefill_task.cancel()
        raise Abort

    # -- Stage: voice_events (voice_end -> execution completes) ----------
    try:
        ack_end = await voice.voice_end(TRANSCRIPT)
        ctx["ack_end"] = ack_end
        assert ack_end.get("ok") is True, f"voice_end ack={ack_end}"
        finished = await wait_until(
            lambda: runner.exec_task is not None and runner.exec_task.done(),
            timeout=30)
        if not finished:
            if runner.exec_task is not None:
                runner.exec_task.cancel()
            raise AssertionError("execution did not finish within 30s")
        exc = runner.exec_task.exception()
        assert exc is None, f"execution raised {type(exc).__name__}: {exc}"
        assert fake.stream_calls, "mock model never streamed an execution turn"
        sent = json.dumps(fake.stream_calls[0]["messages"],
                          ensure_ascii=False)
        assert TRANSCRIPT in sent, "transcript never reached the model"
        record("voice_events", True,
               f"port={port} voice_start/voice_end acks ok, "
               f"transcript reached model, execution turns="
               f"{len(fake.stream_calls)}")
    except Exception as e:
        traceback.print_exc(limit=3)
        record("voice_events", False, f"{type(e).__name__}: {e}")
        # Fall through: click/expect/events checks still carry signal.

    # -- Stage: click_landed ---------------------------------------------
    try:
        clicked = target_dir / "clicked"
        assert await wait_until(clicked.exists, timeout=5), \
            "clicked file never appeared"
        count = int(clicked.read_text(encoding="utf-8").strip())
        assert count >= 1, f"click count={count}"
        record("click_landed", True, f"target recorded {count} click(s)")
    except Exception as e:
        traceback.print_exc(limit=3)
        record("click_landed", False, f"{type(e).__name__}: {e}")

    # -- Stage: expect_verified ------------------------------------------
    try:
        kdl = ""
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            kdl = await asyncio.to_thread(extract_ui_kdl, vd.bounds)
            if "Clicked" in kdl:
                break
            await asyncio.sleep(0.25)
        print("--- ui kdl (after execution) ---\n" + kdl
              + "\n--------------------------------")
        btn_updated = any(
            line.strip().startswith("btn ") and '"Clicked"' in line
            for line in kdl.splitlines())
        turns = len(fake.stream_calls)
        assert "Clicked" in kdl, \
            "post-click UI KDL never contained 'Clicked'"
        # Bridge verifies expect only while retry_count < 2 (turns 1-2);
        # a third turn means it gave up without verifying.
        assert turns <= 2, \
            f"bridge exhausted expect retries ({turns} turns) unverified"
        record("expect_verified", True,
               f"'Clicked' in fresh UI KDL after {turns} turn(s) "
               f"(retries={turns - 1}), btn_label_updated={btn_updated}")
    except Exception as e:
        traceback.print_exc(limit=3)
        record("expect_verified", False, f"{type(e).__name__}: {e}")

    # -- Stage: events_log -----------------------------------------------
    try:
        log = (sandbox / "logs" / "events.kdl").read_text(encoding="utf-8")
        print("--- events.kdl ---\n" + log + "------------------")
        assert "user ts=" in log and TRANSCRIPT in log, \
            "no user line with the transcript"
        assert f'"click {CLICK_X} {CLICK_Y}"' in log, "no exec click line"
        assert "expect" in log and "Clicked" in log, "no exec expect line"
        done = log.count('status="done"')
        assert done >= 2, f"only {done} exec line(s) with status done"
        assert "interrupt" not in log, "unexpected interrupt in events log"
        assert 'status="error' not in log, "exec error in events log"
        assert 'status="ignored"' not in log, "exec ignored in events log"
        record("events_log", True,
               f"user + {done} exec done line(s), no interrupt/error/ignored")
    except Exception as e:
        traceback.print_exc(limit=3)
        record("events_log", False, f"{type(e).__name__}: {e}")


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "--target-app":
        target_app_main(sys.argv[2], float(sys.argv[3]), float(sys.argv[4]))
        return 0
    return asyncio.run(run_demo())


if __name__ == "__main__":
    raise SystemExit(main())
