"""Reference client for voice-input producers.

Copy or import this from the separate voice-input process (sherpa-onnx,
Freefall adapter, phone, ...). It is intentionally dependency-free so a
producer never needs this project's environment.

    client = VoiceInputClient()
    await client.connect()
    await client.voice_start()          # VAD detected speech / barge-in
    await client.voice_end("ブラウザを開いて")  # final transcript
"""

import asyncio
import json


class VoiceInputClient:
    def __init__(self, host: str = "127.0.0.1", port: int = 8765):
        self.host = host
        self.port = port
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None

    async def connect(self) -> None:
        self._reader, self._writer = await asyncio.open_connection(self.host, self.port)

    async def voice_start(self) -> dict:
        return await self._send({"type": "voice_start"})

    async def voice_end(self, text: str) -> dict:
        return await self._send({"type": "voice_end", "text": text})

    async def _send(self, event: dict) -> dict:
        if self._writer is None or self._reader is None:
            await self.connect()
        self._writer.write((json.dumps(event, ensure_ascii=False) + "\n").encode())
        await self._writer.drain()
        ack = await self._reader.readline()
        return json.loads(ack) if ack else {"ok": False, "error": "connection closed"}

    async def close(self) -> None:
        if self._writer is not None:
            self._writer.close()
            self._writer = None
            self._reader = None
