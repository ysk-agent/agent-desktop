"""say -> STT accuracy experiment (macOS Intel CI).

Synthesizes 20 short Japanese desktop commands (samples.json) with the
macOS `say` command, converts to 16 kHz mono WAV with afconvert, and runs
each through the existing voice-input producer path (Silero VAD +
Moonshine Tiny ja via voice-input/producer.py functions, unmodified):
same 512-sample VAD chunking, same 0.2 s decode context padding, same
VAD parameters as the producer defaults (threshold 0.5,
min_speech_duration 0.25, min_silence_duration 0.5).

Conditions:
  - primary Japanese voice (Kyoko preferred, else Otoya, else first ja_JP)
    at speaking rates 160 / 210 / 260 wpm (`say -r`)
  - secondary Japanese voice (the other of Kyoko/Otoya, if present)
    at 210 wpm

Scoring: exact match and character error rate after stripping
punctuation/whitespace from both sides (raw transcripts also reported).
voice_start lag = VAD onset-detected audio time minus RMS-estimated
true onset. Decode time is the Moonshine decode wall time per sample.

Caveat: `say`-synthesized speech is far cleaner than real microphone
audio (no noise, no reverb, canonical pronunciation), so these numbers
bound STT accuracy from above. They are not a substitute for mic
evaluation.

Run (from repo root, models fetched by voice-input/download_models.py):
    cd voice-input && uv sync && uv run python download_models.py
    uv run python ../experiments/say-stt/say_stt.py
"""

import json
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
sys.path.insert(0, str(REPO / "voice-input"))
import producer  # noqa: E402  (voice-input/producer.py, unmodified)

import numpy as np  # noqa: E402

RATES = [160, 210, 260]
SECONDARY_RATE = 210
PREFERRED_VOICES = ["Kyoko", "Otoya"]


def list_japanese_voices() -> tuple[list[str], list[str]]:
    """Return (all `say -v '?'` lines, Japanese voice names)."""
    out = subprocess.run(["say", "-v", "?"], capture_output=True, text=True,
                         check=True).stdout
    lines = [ln.rstrip() for ln in out.splitlines() if ln.strip()]
    ja = []
    for ln in lines:
        # Format: "Kyoko               ja_JP    # こんにちは、私の名前はKyokoです。"
        m = re.match(r"^(.+?)\s{2,}(\S+)\s+#", ln)
        if m and m.group(2).startswith("ja"):
            ja.append(m.group(1).strip())
    return lines, ja


def synthesize(voice: str, rate: int, text: str, dest_wav: Path) -> None:
    aiff = dest_wav.with_suffix(".aiff")
    subprocess.run(["say", "-v", voice, "-r", str(rate), "-o", str(aiff),
                    "--", text], check=True, capture_output=True, text=True)
    subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1",
                    str(aiff), str(dest_wav)],
                   check=True, capture_output=True, text=True)


def rms_onset_s(samples: np.ndarray) -> float:
    """First 32 ms window whose RMS exceeds 1% of full scale."""
    win = producer.WINDOW_SIZE
    for off in range(0, len(samples) - win + 1, win):
        chunk = samples[off:off + win].astype(np.float64)
        if float(np.sqrt(np.mean(chunk ** 2))) > 0.01:
            return off / producer.SAMPLE_RATE
    return 0.0


def run_sample(recognizer, wav: Path) -> dict:
    """Producer-path VAD + decode for one WAV; recognizer shared."""
    samples, info = producer.load_wav_mono_16k(wav)
    vad = producer.create_vad(producer.DEFAULT_VAD_MODEL, threshold=0.5,
                              min_silence=0.5, min_speech=0.25,
                              max_speech=20.0)
    onset_detected = None
    was_speech = False
    segments = []
    decode_total = 0.0

    def drain():
        nonlocal decode_total
        while not vad.empty():
            seg = vad.front
            seg_samples = np.asarray(seg.samples, dtype=np.float32)
            start = int(seg.start)
            vad.pop()
            pad = int(0.2 * producer.SAMPLE_RATE)
            lo = max(0, start - pad)
            hi = min(len(samples), start + len(seg_samples) + pad)
            t0 = time.perf_counter()
            text = producer.decode_segment(recognizer, samples[lo:hi])
            decode_total += time.perf_counter() - t0
            segments.append(text)

    for offset in range(0, len(samples), producer.WINDOW_SIZE):
        chunk = samples[offset:offset + producer.WINDOW_SIZE]
        vad.accept_waveform(chunk)
        is_speech = vad.is_speech_detected()
        if is_speech and not was_speech and onset_detected is None:
            onset_detected = (offset + len(chunk)) / producer.SAMPLE_RATE
        was_speech = is_speech
        drain()
    vad.flush()
    drain()

    onset_true = rms_onset_s(samples)
    return {
        "transcript": "".join(segments),
        "segments": len(segments),
        "duration_s": round(info["duration_s"], 3),
        "voice_start_lag_s": (round(onset_detected - onset_true, 3)
                              if onset_detected is not None else None),
        "decode_ms": round(decode_total * 1000, 1),
    }


def normalize(text: str) -> str:
    return re.sub(r"[\s。、！？!?・,.]", "", text)


def edit_distance(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1,
                           prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def main() -> int:
    samples = json.loads((HERE / "samples.json").read_text(encoding="utf-8"))
    all_lines, ja_voices = list_japanese_voices()
    print(f"say voices total: {len(all_lines)}")
    print(f"Japanese voices on runner: {ja_voices}")
    for ln in all_lines:
        if "ja_" in ln:
            print(f"  voice-line: {ln}")
    if not ja_voices:
        print("FAIL: no Japanese voice available via say")
        return 1
    ordered = [v for v in PREFERRED_VOICES if v in ja_voices]
    ordered += [v for v in ja_voices if v not in ordered]
    primary = ordered[0]
    secondary = ordered[1] if len(ordered) > 1 else None
    conditions = [(primary, r) for r in RATES]
    if secondary:
        conditions.append((secondary, SECONDARY_RATE))
    print(f"conditions: {conditions}")

    audio_dir = HERE / "audio"
    audio_dir.mkdir(exist_ok=True)
    recognizer = producer.create_recognizer(producer.DEFAULT_MODEL_DIR,
                                            num_threads=2)

    results = {"japanese_voices": ja_voices, "conditions": []}
    for voice, rate in conditions:
        rows = []
        for s in samples:
            wav = audio_dir / f"{voice}-{rate}-{s['id']}.wav"
            synthesize(voice, rate, s["text"], wav)
            r = run_sample(recognizer, wav)
            exp_n, got_n = normalize(s["text"]), normalize(r["transcript"])
            rows.append({
                "id": s["id"], "expected": s["text"],
                "transcript": r["transcript"],
                "exact": exp_n == got_n,
                "cer": round(edit_distance(exp_n, got_n) / len(exp_n), 3)
                       if exp_n else 0.0,
                "edits": edit_distance(exp_n, got_n),
                "expected_chars": len(exp_n),
                "segments": r["segments"],
                "duration_s": r["duration_s"],
                "voice_start_lag_s": r["voice_start_lag_s"],
                "decode_ms": r["decode_ms"],
            })
            print(f"[{voice} r={rate}] {s['id']} expected={s['text']!r} "
                  f"got={r['transcript']!r} exact={rows[-1]['exact']} "
                  f"cer={rows[-1]['cer']} seg={r['segments']} "
                  f"dur={r['duration_s']}s lag={r['voice_start_lag_s']}s "
                  f"decode={r['decode_ms']}ms")
        exact = sum(r["exact"] for r in rows)
        micro_cer = (sum(r["edits"] for r in rows)
                     / sum(r["expected_chars"] for r in rows))
        lags = [r["voice_start_lag_s"] for r in rows
                if r["voice_start_lag_s"] is not None]
        decodes = [r["decode_ms"] for r in rows]
        summary = {
            "voice": voice, "rate": rate, "exact": exact, "n": len(rows),
            "micro_cer": round(micro_cer, 4),
            "lag_median_s": round(statistics.median(lags), 3) if lags else None,
            "lag_max_s": max(lags) if lags else None,
            "decode_median_ms": round(statistics.median(decodes), 1),
            "decode_max_ms": max(decodes),
            "rows": rows,
        }
        results["conditions"].append(summary)
        print(f"SUMMARY voice={voice} rate={rate} exact={exact}/{len(rows)} "
              f"micro_cer={summary['micro_cer']} "
              f"lag_median={summary['lag_median_s']}s lag_max={summary['lag_max_s']}s "
              f"decode_median={summary['decode_median_ms']}ms "
              f"decode_max={summary['decode_max_ms']}ms")

    (HERE / "results.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print("RESULTS_JSON_BEGIN")
    print(json.dumps(results, ensure_ascii=False))
    print("RESULTS_JSON_END")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
