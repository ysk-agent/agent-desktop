# agent-desktop: parallel task units

Decomposition as of 2026-12-22, after Intel native verification
(REPORT.md). Waves are dependency-ordered, decision-first: Wave 1 units
answer feasibility questions that can kill or redirect later work, and
Wave 2 units are conditional on Wave 1 gate results. Units in a wave
run in parallel; output paths are disjoint so they never collide.
Each unit reports incrementally as it completes.

Shared frozen inputs for all Wave 1 units:

- Virtual display 1280x800@60 via `desktop.VirtualDesktop`
  (descriptor queue set; bounds must be asserted, never assumed)
- Voice-input event protocol in `input_server.py` (unchanged)
- CI runner `macos-15-intel`; each unit owns its workflow file
  `.github/workflows/exp-<unit>.yml` and experiment directory
- No unit modifies `actions.py` / `desktop.py` / `bridge.py` in Wave 1;
  integration happens in Wave 2 after the gate decision

## Wave 1: feasibility / measurement (parallel)

### U1. AXPress click route
- Question: does `AXUIElementPerformAction(kAXPressAction)` on an
  AX-found element land in the background (no cursor movement), and
  which roles support it (button, link, checkbox, menu, tab)?
- Inputs: target app pattern from `scripts/native_smoke.py`, extended
  with link/checkbox/text-field controls.
- Outputs: `experiments/click-axpress/` (script + RESULT.md),
  `.github/workflows/exp-click-axpress.yml`
- Decision informed: primary click route for `Actions.click`.

### U2. SkyLight targeted event posting
- Question: is there a private route (`SLEventPostToPid` or similar)
  that delivers mouse events to a specific pid in the background on
  macOS 15, where `CGEventPostToPid` does not?
- Inputs: symbol survey of SkyLight/CoreGraphics on the runner,
  prototype against the same target app.
- Outputs: `experiments/click-skylight/` (script + RESULT.md),
  `.github/workflows/exp-click-skylight.yml`
- Decision informed: whether a true background generic click exists
  at all; a negative result cancels generic-click ambitions and pushes
  the design to AX actions + HID fallback.

### U3. HID-tap click cost and contention
- Question: what does warp + HID post + restore cost in latency and
  cursor-displacement window, and what breaks if the user (or another
  agent) moves the mouse mid-click?
- Inputs: target app on virtual display; timed click loop.
- Outputs: `experiments/click-hid/` (script + RESULT.md),
  `.github/workflows/exp-click-hid.yml`
- Decision informed: whether HID fallback is acceptable as the
  generic-click route and how multi-agent use must serialize.

### U4. Keyboard/type route
- Question: does keyboard `CGEventPostToPid` (unicode string + Return)
  reach a focused text field in the background, unlike mouse events?
  Compare HID posting and AX value setting.
- Inputs: target app with a text field that records its content.
- Outputs: `experiments/type-route/` (script + RESULT.md),
  `.github/workflows/exp-type-route.yml`
- Decision informed: `Actions.type` route; may split from click route.

### U5. Real-app window placement
- Question: can a real app's window (TextEdit) be moved onto the
  virtual display (AX position set / window-server APIs), given the
  frame-constrain behaviour seen in the smoke target? Does AX
  extraction then see it, and does capture show it?
- Inputs: `open -a TextEdit` on the runner, virtual display bounds.
- Outputs: `experiments/window-placement/` (script + RESULT.md),
  `.github/workflows/exp-window-placement.yml`
- Decision informed: how agent workspaces get real apps onto the
  display; a negative result changes the whole usage model.

### U6. Capture/extract performance budget
- Question: measured latency of `capture_jpeg_b64` and
  `extract_ui_kdl` (empty display, target app, real app), JPEG sizes,
  and sustainable capture FPS. Is the ~15 ms prefill-prep claim real?
- Inputs: timing loop on the runner.
- Outputs: `experiments/perf/` (script + RESULT.md),
  `.github/workflows/exp-perf.yml`
- Decision informed: prefill timing design and screenshot quality/size
  defaults.

### U7. Voice-input producer prototype (sherpa-onnx)
- Question: can a separate process run Silero VAD + Moonshine Tiny ja
  and emit `voice_start`/`voice_end` events with usable latency and
  Japanese accuracy? Verified with WAV file input (no mic on CI);
  microphone capture is a thin layer on top.
- Inputs: event protocol in `input_server.py`, `voice_client.py`;
  model download from sherpa-onnx releases.
- Outputs: `voice-input/` (own `pyproject.toml`, producer script,
  RESULT.md). No CI workflow required; runs on VM/Mac.
- Decision informed: producer choice (sherpa-onnx vs Freefall adapter).

### U8. Ember endpoint verification
- Question: does `https://opencode.ai` serve `muse-ember-1.1` in the
  OpenAI-compatible shape `bridge.py` assumes (image_url content,
  streaming deltas, reasoning_effort)? Public surface first; a real
  call only if a key is available through the approved route.
- Inputs: `bridge.py` request shapes.
- Outputs: `experiments/ember-endpoint/RESULT.md`
- Decision informed: whether bridge request construction needs rework
  before any end-to-end demo.

## Wave 2: integration (conditional on Wave 1 gates)

- I1. Integrate the chosen click route into `Actions.click`
  (only the route U1/U2/U3 support; update unit tests + smoke).
  Outputs: `actions.py`, `tests/test_core.py`, `scripts/native_smoke.py`.
- I2. Integrate the chosen type route into `Actions.type` (from U4).
  Outputs: `actions.py` (after I1, to avoid collisions).
- I3. Window-placement helper for real apps (only if U5 shows a route).
  Outputs: `desktop.py` addition + smoke check.
- I4. Voice producer as a runnable separate process with microphone
  input (only if U7 accuracy/latency are acceptable).
  Outputs: `voice-input/` completion.
- I5. Ember end-to-end with a real key (only if U8 confirms the shape
  and a key is provided): voice event -> prefill -> streamed KDL ->
  verified click. Outputs: `scripts/e2e_demo.py` + RESULT.md.

## Wave 3: full loop

- F1. CI full-loop demo: fake voice producer -> core -> mock/real
  model -> action on target app -> `expect` verification, all in one
  workflow run.
- F2. M1 real-machine verification of the same loop, including overlay
  visibility and real-app behaviour that CI cannot show.

## Excluded from this split (deferred, not silently included)

- Freefall adapter as voice producer (alternative to U7, decide after)
- FastAPI/OpenAI-compatible wrapper (dissolved by voice separation)
- TTS / spoken replies
- Simultaneous multi-agent HID clicking (depends on U3 outcome)
- HiDPI virtual display modes
