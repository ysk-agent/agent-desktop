"""Voice-input boundary for agent-desktop.

Voice input (microphone, VAD, STT) is a separate process and is NOT part
of this codebase's core. Anything that can detect speech and transcribe it
-- a sherpa-onnx process, Freefall, a phone, a test script -- connects here
and sends one JSON object per line over TCP:

    {"type": "voice_start"}
    {"type": "voice_end", "text": "ブラウザを開いて"}

`voice_start` fires the moment speech (or a barge-in interruption) is
detected, so the runner can cancel any running execution and start the
speculative prefill while the user is still speaking. `voice_end` carries
the final transcript.

Each event is acknowledged with one JSON line: {"ok": true} or
{"ok": false, "error": "..."}.

This module deliberately imports nothing from bridge/desktop, so the
protocol can be tested without macOS frameworks. The runner is duck-typed:
it needs async `on_voice_start()` and `on_voice_end(text)` methods.
"""

import asyncio
import json
from typing import Protocol


class VoiceEventSink(Protocol):
    async def on_voice_start(self) -> None: ...
    async def on_voice_end(self, transcript: str) -> None: ...


class InputServer:
    def __init__(self, runner: VoiceEventSink, host: str = "127.0.0.1", port: int = 8765):
        self.runner = runner
        self.host = host
        self.port = port
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task] = set()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, self.host, self.port)

    async def serve_forever(self) -> None:
        if self._server is None:
            await self.start()
        async with self._server:
            await self._server.serve_forever()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            while line := await reader.readline():
                reply = self._dispatch(line)
                writer.write((json.dumps(reply) + "\n").encode())
                await writer.drain()
        except ConnectionResetError:
            pass
        finally:
            writer.close()

    def _dispatch(self, line: bytes) -> dict:
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            return {"ok": False, "error": f"invalid JSON: {e}"}

        kind = event.get("type")
        if kind == "voice_start":
            coro = self.runner.on_voice_start()
        elif kind == "voice_end":
            text = event.get("text")
            if not isinstance(text, str) or not text.strip():
                return {"ok": False, "error": "voice_end requires non-empty 'text'"}
            coro = self.runner.on_voice_end(text)
        else:
            return {"ok": False, "error": f"unknown event type: {kind!r}"}

        # Do not await the event here: a voice_end execution runs until the
        # task finishes, and a barge-in voice_start on the same connection
        # must be processed immediately to cancel it, not queued behind it.
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return {"ok": True}
