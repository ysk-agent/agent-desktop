"""Fake agent-desktop core for producer testing.

Stands in for input_server.InputServer: accepts JSON-lines voice events on
127.0.0.1:8765, acknowledges each with {"ok": true} (or an error object,
mirroring the real server's validation), and records every event with
wall-clock and monotonic timestamps.

Standalone:
    uv run python fake_core.py --out events.jsonl
    # in another terminal: uv run python producer.py <wav>

Or import FakeCore and run it in-process (see demo.py).
"""

import argparse
import asyncio
import json
import time
from pathlib import Path


class FakeCore:
    def __init__(self, host: str = "127.0.0.1", port: int = 8765,
                 out_path: Path | None = None):
        self.host = host
        self.port = port
        self.out_path = out_path
        self.events: list[dict] = []
        self._server: asyncio.Server | None = None
        self._t0 = time.monotonic()

    async def start(self) -> None:
        self._t0 = time.monotonic()
        self._server = await asyncio.start_server(self._handle, self.host, self.port)
        # Resolve the actual port (useful when port=0 in tests).
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def serve_forever(self) -> None:
        if self._server is None:
            await self.start()
        async with self._server:
            await self._server.serve_forever()

    async def _handle(self, reader: asyncio.StreamReader,
                      writer: asyncio.StreamWriter) -> None:
        try:
            while line := await reader.readline():
                reply = self._record(line)
                writer.write((json.dumps(reply) + "\n").encode())
                await writer.drain()
        except ConnectionResetError:
            pass
        finally:
            writer.close()

    def _record(self, line: bytes) -> dict:
        now_mono = time.monotonic()
        record = {
            "t_wall": time.time(),
            "t_mono": now_mono,
            "t_rel_s": now_mono - self._t0,
            "raw": line.decode("utf-8", "replace").strip(),
        }
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            record["error"] = f"invalid JSON: {e}"
            self._append(record)
            return {"ok": False, "error": record["error"]}
        record["event"] = event
        kind = event.get("type")
        if kind == "voice_start":
            reply = {"ok": True}
        elif kind == "voice_end":
            text = event.get("text")
            if not isinstance(text, str) or not text.strip():
                reply = {"ok": False, "error": "voice_end requires non-empty 'text'"}
            else:
                reply = {"ok": True}
        else:
            reply = {"ok": False, "error": f"unknown event type: {kind!r}"}
        record["ack"] = reply
        self._append(record)
        print(f"[fake-core +{record['t_rel_s']:.3f}s] {record['raw']} -> {reply}")
        return reply

    def _append(self, record: dict) -> None:
        self.events.append(record)
        if self.out_path is not None:
            with self.out_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--out", type=Path, default=None,
                    help="append recorded events as JSONL to this path")
    args = ap.parse_args()
    core = FakeCore(args.host, args.port, args.out)
    print(f"fake core listening on {args.host}:{args.port} (Ctrl-C to stop)")
    try:
        asyncio.run(core.serve_forever())
    except KeyboardInterrupt:
        print(f"\nrecorded {len(core.events)} events")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
