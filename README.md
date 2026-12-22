# agent-desktop

Minimal full implementation set for an M1 Mac, integrating the design
discussed so far:

- `CGVirtualDisplay` 1280x800 virtual display, low-FPS (5 Hz) capture
- Transparent multi-cursor overlay (one labelled cursor per agent)
- `AXUIElement` tree extraction to nested KDL (`win { btn/input/... }`)
- `class Actions` as both the LLM-facing schema and the executor:
  KDL lines are dispatched dynamically via `getattr`, type-cast from
  annotations, and posted in the background with `CGEventPostToPid`
- Muse Ember 1.1 speculative prefill: on voice start, screenshot +
  UI KDL + `AGENTS.md`/`memory.kdl`/recent `logs/events.kdl` are sent
  with `Reply with 'ok' only.` to warm the KV cache while the user is
  still speaking; on voice end, the transcript turn streams KDL action
  lines that execute as they arrive
- Voice barge-in: a new voice start cancels the running execution and
  logs `interrupt ... { dropped "..." }` to `logs/events.kdl`
- Voice input is separated (decided 2026-12-22): microphone, VAD, and STT
  live in a different process with their own dependencies and permissions.
  This core only receives `voice_start` / `voice_end(text)` events as
  JSON lines over TCP (`input_server.py`), so sherpa-onnx, Freefall, a
  phone, or a test script are all interchangeable producers.

## Layout

```
agent-desktop/
├── AGENTS.md        # minimal guide for the agent; schema lives in actions.py
├── actions.py       # action schema + getattr KDL dispatcher/executor
├── kdl_subset.py    # the exact KDL subset grammar (parser + escaping)
├── desktop.py       # virtual display + cursor overlay + AX→KDL + screenshot
├── bridge.py        # Ember 1.1 prefill + SSE execution + barge-in control
├── input_server.py  # voice-input boundary: JSON-lines event server (no audio deps)
├── voice_client.py  # reference client for separate voice-input producers
├── main.py          # core entry point: display + overlay + runner + input server
├── memory.kdl       # long-term facts/lessons (empty initially)
├── logs/
│   └── events.kdl   # user/exec/interrupt event log (empty initially)
└── pyproject.toml   # uv project; pyobjc deps are darwin-only
```

## Setup (M1 Mac)

Grant the terminal Accessibility and Screen Recording permissions first.

```bash
cd agent-desktop
uv sync
```

(Original note used `pip install openai pyobjc-framework-Cocoa
pyobjc-framework-Quartz pyobjc-framework-ApplicationServices`; the
`pyproject.toml` here records the same dependencies for uv.)

## Running

```bash
uv run python main.py   # core only; no microphone/STT dependencies
```

The core listens for voice-input events on `127.0.0.1:8765`
(`AGENT_DESKTOP_INPUT_HOST` / `AGENT_DESKTOP_INPUT_PORT` override).
A separate voice-input process connects and sends one JSON object per
line, receiving one `{"ok": ...}` acknowledgement per event:

```json
{"type": "voice_start"}
{"type": "voice_end", "text": "ブラウザを開いて"}
```

`voice_start` must fire as soon as VAD detects speech (including a
barge-in during execution) so prefill overlaps the utterance;
`voice_end` carries the final transcript. `voice_client.py` is a
dependency-free reference client for producers. Events are dispatched
without awaiting execution, so a barge-in `voice_start` on the same
connection is never queued behind a running `voice_end`.

`OPENCODE_API_KEY` must be set in the environment; `bridge.py` talks to
`https://opencode.ai` with model `muse-ember-1.1`.

## Testing

Because voice input is separated and the macOS surfaces sit behind module
boundaries, the core logic is testable anywhere, including a Linux VM:
Quartz, the OpenAI client, and `desktop.py` are stubbed in
`tests/test_core.py`, which covers KDL dispatch/casting, PID resolution,
the input protocol (including barge-in not queueing), speculative
prefill, streamed execution, expect/retry, and interrupt logging.

```bash
uv run --no-project python -m unittest discover -s tests -v
```

What this cannot verify is the native layer itself: that
`CGVirtualDisplay` really creates a display, the overlay renders, AX
extraction matches real apps, and `CGEventPostToPid` lands in the target
app. Those checks require the M1 Mac.

## Voice-input producer (separate, not in this repo)

Decided 2026-12-22: voice input is separated from the core. The earlier
either/or (sherpa-onnx `main.py` vs. a Freefall-facing FastAPI wrapper)
dissolves under this split — both become producers speaking the event
protocol above, and neither adds audio dependencies or microphone
permission requirements to the core process. Which producer to build
first (sherpa-onnx Moonshine Tiny ja, a Freefall adapter, or something
else) is still open.
