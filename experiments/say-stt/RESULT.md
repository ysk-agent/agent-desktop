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

## Caveat

`say`-synthesized speech is far cleaner than real microphone audio (no
noise, no reverb, canonical pronunciation, no disfluency), so these
numbers bound STT accuracy **from above**. They are not a substitute for
microphone evaluation; the mic layer (I4) still needs its own recorded
command set.

## Method

- Runner `macos-15-intel`; voices listed with `say -v '?'`, Japanese
  (`ja_*`) voices recorded verbatim.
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
