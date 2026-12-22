# voice-input producer prototype (U7)

Separate-process voice input for agent-desktop: Silero VAD detects speech
onset/offset, Moonshine Tiny ja (quantized, via the sherpa-onnx runtime)
transcribes each segment, and the producer emits the core protocol through
`VoiceInputClient` (`../voice_client.py`) to `127.0.0.1:8765`:

```json
{"type": "voice_start"}
{"type": "voice_end", "text": "ブラウザを開いて"}
```

WAV-file input only in this prototype (no microphone on CI/VM); mic capture
is a thin layer feeding the same 512-sample chunk loop. See `RESULT.md`
for measured numbers and the gate decision input.

## Models (not committed)

`models/` is gitignored. Exact assets from k2-fsa/sherpa-onnx GitHub
releases, tag `asr-models` (verified against
https://k2-fsa.github.io/sherpa/onnx/moonshine/models-v2.html):

- `silero_vad.onnx` — Silero VAD
- `sherpa-onnx-moonshine-tiny-ja-quantized-2026-02-27.tar.bz2` —
  Moonshine Tiny ja quantized v2: `encoder_model.ort`,
  `decoder_model_merged.ort`, `tokens.txt`, and `test_wavs/0.wav`
  (Japanese test audio, 44.1 kHz mono, ~8.2 s)

## Run

```bash
cd voice-input
uv sync
uv run python download_models.py   # sequential downloads into models/

# One-command measurement against the bundled fake core:
uv run python demo.py models/sherpa-onnx-moonshine-tiny-ja-quantized-2026-02-27/test_wavs/0.wav \
    --report-json run-report.json

# Or against a real/fake core already listening on 127.0.0.1:8765:
uv run python fake_core.py --out events.jsonl   # terminal 1 (fake)
uv run python producer.py <input.wav>           # terminal 2

# No core at all:
uv run python producer.py <input.wav> --dry-run
```

Input WAV: uncompressed PCM (8/16/24/32-bit). Non-16 kHz is resampled to
16 kHz (FFT resampler); multi-channel is downmixed to mono; compressed
WAV is rejected with a conversion hint.

## Files

- `producer.py` — VAD segmentation + Moonshine decode + event emission +
  per-segment timing report (onset/offset vs audio timeline, transcript,
  decode latency, RTF)
- `fake_core.py` — stand-in core: records events with timestamps, acks
  like `input_server.py` (including empty-text rejection)
- `demo.py` — fake core + producer in one process, for measurement
- `download_models.py` — sequential model download (httpx) + extraction
- `RESULT.md` — measured results / gate input
