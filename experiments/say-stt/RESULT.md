# say -> STT short-command accuracy — RESULT

Status: **PENDING CI** — filled from the exp-say-stt run log.

## Question

How accurately does Moonshine Tiny ja (through the voice-input producer
path: Silero VAD + 0.2 s decode padding) transcribe 20 short Japanese
desktop commands (`samples.json`, including app names Safari / TextEdit /
Finder), when the speech is synthesized by macOS `say` on the Intel CI
runner? Exact-match count, character error rate, voice_start lag, and
decode time, across speaking rates (`say -r` 160/210/260) and Japanese
voices (Kyoko / Otoya if present).

Noise conditions: synthetic environment-noise profiles (approximations,
generated locally with numpy, no external dataset) mixed at
SNR 20/10/0 dB into the primary voice at 210 wpm — (1) pink noise
(room/fan-like) on all 20 commands; (2) low-frequency rumble + 50 Hz
hum (appliance/AC), (3) intermittent keyboard-click transients,
(4) babble-like mix (multiple `say` voices reading unrelated text at
offsets) on a 5-command subset. Noise runs pad 1.0 s of noise-only
audio before/after the speech so VAD false triggers and segment splits
are observable (voice_start count, segment count, negative onset lag).

## Caveat

`say`-synthesized speech is far cleaner than real microphone audio (no
reverb, canonical pronunciation, no disfluency), and the noise profiles
are synthetic approximations of environments, not recordings of them,
so these numbers bound STT accuracy **from above**. They are not a
substitute for microphone evaluation; the mic layer (I4) still needs
its own recorded command set.

## Method

- Runner `macos-15-intel`; voices listed with `say -v '?'`, Japanese
  (`ja_*`) voices recorded verbatim. All Japanese voice variants are
  also enumerated with full identifiers and quality tier
  (compact/enhanced/premium-neural) via `probe_voices.swift`
  (AVSpeechSynthesisVoice + NSSpeechSynthesizer). Accuracy is reported
  per voice tier, never pooled. Premium/neural voices normally require
  a Settings download; no GUI download is attempted on the runner, so
  if only compact voices are present that is stated explicitly and the
  results are a pessimistic bound relative to neural-voice speech (the
  M1 real machine likely has better voices installed).
- Each command: `say -v <voice> -r <rate> -o file.aiff`, then
  `afconvert -f WAVE -d LEI16@16000 -c 1` to 16 kHz mono WAV.
- STT via unmodified `voice-input/producer.py` functions
  (`load_wav_mono_16k`, `create_vad`, `create_recognizer`,
  `decode_segment`): 512-sample VAD windows, threshold 0.5,
  min_speech 0.25, min_silence 0.5, 0.2 s decode padding. Models fetched
  sequentially by `voice-input/download_models.py`.
- Scoring: exact match / CER after stripping punctuation and whitespace
  from both sides; raw transcripts reported. voice_start lag = VAD
  onset-detected time minus RMS-estimated true onset.

## Results

PENDING.

## Reproduce

```bash
cd voice-input
uv sync
uv run python download_models.py
uv run python ../experiments/say-stt/say_stt.py   # macOS only (say/afconvert)
```
