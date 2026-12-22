"""Entry point for the desktop-agent core.

Starts the virtual display, the cursor overlay, and the voice-input
event server. Voice input itself (microphone / VAD / STT) runs as a
separate process and connects to the input server; see input_server.py
for the protocol. This process has no audio dependencies.
"""

import asyncio
import os

from bridge import AgentRunner
from desktop import MultiCursorOverlay, VirtualDesktop
from input_server import InputServer


async def main() -> None:
    desktop = VirtualDesktop(1280, 800, refresh_rate=60.0)
    overlay = MultiCursorOverlay(desktop.bounds)
    runner = AgentRunner(desktop, overlay)

    host = os.environ.get("AGENT_DESKTOP_INPUT_HOST", "127.0.0.1")
    port = int(os.environ.get("AGENT_DESKTOP_INPUT_PORT", "8765"))
    server = InputServer(runner, host=host, port=port)
    await server.start()
    print(f"agent-desktop: voice-input events on {host}:{port}", flush=True)
    await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
