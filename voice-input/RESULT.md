# U7 result: voice-input producer prototype (sherpa-onnx)

**Verdict: feasible.** A separate process running Silero VAD + Moonshine
Tiny ja (quantized) through the sherpa-onnx runtime emits
`voice_start`/`voice_end` to a fake core with usable latency on this VM:
overall RTF ≈ 0.05, decode ≈ 0.04× segment duration. The open risk is not
latency but accuracy on short command-style utterances and microphone
audio, which the single bundled sample cannot measure (see Caveats).
I4 (microphone layer) is worth proceeding with, gated on a small
command-sample accuracy check.

## Environment

- Muse VM, x86_64, 1.5 shared CPUs; Python 3.12.3 via uv
- `sherpa-onnx==2.0.4`, `numpy==2.5.5`, `httpx==0.29.0` (see `uv.lock`)
- Recognizer `num_threads=2`; VAD window 512 samples (32 ms),
  threshold 0.5, `min_speech_duration=0.25`, `min_silence_duration=0.5`,
  decode context pad 0.2 s

## Models (exact assets, verified via upstream docs)

From k2-fsa/sherpa-onnx GitHub releases, tag `asr-models`
(https://k2-fsa.github.io/sherpa/onnx/moonshine/models-v2.html), fetched
sequentially by `download_models.py` into gitignored `models/`:

| Asset | Size | SHA-256 |
|---|---:|---|
| `silero_vad.onnx` | 643,854 B | `9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6` |
| `sherpa-onnx-moonshine-tiny-ja-quantized-2026-02-27.tar.bz2` | 47,889,565 B | `880305c9a6c33572ab269ff9731977ea42ca34c8cffcdd5d99558a9ea2b47cc2` |

Archive contents: `encoder_model.ort` (13.2 MB),
`decoder_model_merged.ort` (58.3 MB), `tokens.txt`, `LICENSE`, and
`test_wavs/0.wav` — Japanese test audio, 44.1 kHz mono, 8.162 s.
Python API note: sherpa-onnx 2.0.4 exposes this layout as
`OfflineRecognizer.from_moonshine_v2(encoder, decoder, tokens)` where
`decoder` is the merged decoder; the classic VAD API
(`accept_waveform` / `is_speech_detected` / `front` / `flush`) is intact.

Download discipline: pending approvals were 0 before and after; two
sequential single requests (github.com → redirect to
release-assets.githubusercontent.com), no approval cards. Two VM
environment quirks are handled inside `download_models.py`: httpx's
`NO_PROXY` parsing chokes on an IPv6 entry, and httpx ignores
`SSL_CERT_FILE` (needed for the egress-proxy CA).

## Canonical run (fake core, bundled test WAV)

```
uv run python demo.py models/sherpa-onnx-moonshine-tiny-ja-quantized-2026-02-27/test_wavs/0.wav \
    --report-json run-report.json --events-out events.jsonl
```

Fake core recorded, with acks `{"ok": true}` for both events:

```json
{"type": "voice_start"}
{"type": "voice_end", "text": "国が花とのために何ができるかを問うのではなく、あなたが国のために何ができるかを問うてください。"}
```

Measured (3 runs; ranges where they varied):

| Quantity | Value |
|---|---|
| WAV load + 44.1→16 kHz resample | 0.12–0.13 s |
| Model load: VAD / recognizer | 0.05–0.14 s / 0.70–0.79 s (1.3–1.8 s on cold first runs) |
| VAD segment | 1 segment, 0.166–8.162 s of the audio timeline |
| `voice_start` fired at audio t | 0.480 s (true onset ≈0.15–0.20 s by RMS → ≈0.3 s detection lag) |
| Transcript | identical to upstream's published whole-file decode |
| Decode latency (7.996 s segment) | 311–363 ms, decode RTF 0.039–0.045 |
| VAD feed time (8.162 s audio) | 0.061 s |
| Overall RTF (VAD+decode / audio) | 0.046–0.052 |
| Wall (load → final ack) | 1.29–1.42 s |

Accuracy on this sample: the sentence is the JFK line
「国があなたのために何ができるかを問うのではなく、あなたが国のために
何ができるかを問うてください」. Output has one content error
(花と for あなた in the first clause) — the same error upstream's own
example decode makes — and is otherwise exact, punctuation included.

## Discriminating checks (what actually mattered)

1. **Resampler is not the accuracy bottleneck.** Whole-file decode with
   our resampled 16 kHz audio, sherpa-onnx's internal resampler, FFT
   resampling, and windowed-sinc resampling all produce the identical
   transcript. FFT resampling took 0.08 s vs 1.95 s for windowed-sinc
   (half-width 32), so the producer uses FFT for file input; the mic
   path is native 16 kHz and never resamples.
2. **VAD boundary padding matters.** Decoding raw VAD segments without
   context degraded output badly (space-separated, garbled first
   segment). Adding 0.2 s of context padding around each segment
   restored it. Trailing pad ≤ `min_silence_duration` is already-observed
   audio in streaming use, so it costs no extra latency; the producer
   defaults to `--pad-seconds 0.2`.
3. **Segmentation is borderline at this pause length.** The inter-sentence
   pause is ≈0.5 s, right at `min_silence_duration=0.5`: windowed-sinc
   audio split into 2 segments, FFT audio merged into 1 (better
   transcript). At `--min-silence 0.3` it split into 3 segments,
   including an intra-sentence split, and the final segment alone
   decoded 問うてください as 到着なさい at every pad width — a
   context/model limit, not a boundary artifact. For commands, splitting
   one utterance into multiple `voice_end` events (each executed by the
   core) is worse than the extra 0.2 s of silence wait, so 0.5 s stays
   the default. Streaming `voice_end` latency ≈ `min_silence` + decode
   (≈0.5 s + 0.04×duration).
4. **Onset lag is dominated by `min_speech_duration`.** At the default
   0.25 s, `voice_start` fired ≈0.3 s after true onset; at 0.1 s it
   fired at audio t=0.352 s (≈0.17 s lag) with the same segmentation.
   For prefill/barge-in, 0.1–0.15 s looks better; false-trigger rate on
   real mic noise is unmeasured.

## Protocol / robustness checks

- Events go through `VoiceInputClient` (`../voice_client.py`) to the
  fake core on 127.0.0.1:8765; fake core mirrors `input_server.py`
  validation and acks, and records wall/monotonic timestamps.
- Empty transcripts are **not** sent as `voice_end` (the real core
  rejects empty text); the pending start is dropped and a warning logged.
- Non-WAV input and missing model files fail fast with a clear error and
  exit code 1. Compressed WAV is rejected; PCM 8/16/24/32-bit is
  accepted, non-16 kHz resampled, multi-channel downmixed.
- `models/`, `*.onnx`, `*.ort`, `*.tar.bz2`, `.venv/`, run artifacts are
  gitignored (verified with `git check-ignore`); no core files modified.

## Caveats / what this does not establish

- One bundled sample of clean read speech is not an accuracy measurement.
  Short imperative commands (「ブラウザを開いて」-style), proper nouns,
  mic noise/reverb, and barge-in over TTS-less playback are untested.
  Next step before committing to this producer: record ~20 command-style
  utterances on the target mic and score exact-match / CER, plus
  false-trigger rate for `min_speech_duration` 0.1 vs 0.25.
- Timings are from a 1.5-shared-CPU VM with `num_threads=2`; the M1 Mac
  should be faster, but that is an expectation, not a measurement.
- Moonshine Tiny ja is Japanese-only; mixed English command vocabulary
  (app names etc.) may need the base model or a different producer —
  the protocol boundary makes that a drop-in swap.

## Reproduce

```bash
cd voice-input
uv sync
uv run python download_models.py
uv run python demo.py models/sherpa-onnx-moonshine-tiny-ja-quantized-2026-02-27/test_wavs/0.wav
uv run python producer.py <input.wav> --dry-run   # no core needed
```
