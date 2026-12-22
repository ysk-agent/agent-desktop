"""say -> STT accuracy experiment (macOS Intel CI).

Synthesizes 22 short Japanese samples (20 desktop commands plus the proper-noun checks Mokaの今の気分 / モカの今の気分) (samples.json) with the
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

Noise conditions (approximations, generated locally with numpy - no
external noise dataset): the primary voice at 210 wpm is mixed at
SNR 20/10/0 dB with (1) pink noise (room/fan-like), all 22 samples;
(2) low-frequency rumble + 50 Hz hum (appliance/AC), (3) intermittent
keyboard-click transients, (4) babble-like mix (multiple `say` voices
reading unrelated text at offsets) - profiles 2-4 on a 5-command
subset. Noise runs pad 1.0 s of noise-only audio before and after the
speech so VAD false triggers in the lead-in are observable
(voice_start count, segment count, negative onset lag). These are
synthetic approximations of environments, not recordings of them.

Caveat: `say`-synthesized speech is far cleaner than real microphone
audio (no reverb, canonical pronunciation, no disfluency), and the
noise profiles are approximations, so these numbers bound STT accuracy
from above. They are not a substitute for mic evaluation.

Run (from repo root, models fetched by voice-input/download_models.py):
    cd voice-input && uv sync && uv run python download_models.py
    uv run python ../experiments/say-stt/say_stt.py
"""

import json
import re
import statistics
import subprocess
import sys
import zlib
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
        # Formats: "Kyoko               ja_JP    # ..." and
        # "Eddy (Japanese (Japan)) ja_JP    # ..."
        m = re.match(r"^(.+?)\s+(ja_\S+)\s+#", ln)
        if m and m.group(2).startswith("ja"):
            ja.append(m.group(1).strip())
    return lines, ja


def probe_voice_tiers() -> list[dict]:
    """Full Japanese voice identifiers + quality tier via Swift probe.

    AVSpeechSynthesisVoice.quality: 1=default (compact), 2=enhanced,
    3=premium (neural). Returns [] if the Swift probe cannot run.
    """
    try:
        out = subprocess.run(
            ["swift", str(HERE / "probe_voices.swift")],
            capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"voice probe failed to launch: {e}")
        return []
    print(out.stdout, end="")
    if out.returncode != 0:
        print(f"voice probe exit={out.returncode} stderr={out.stderr[:500]}")
        return []
    tiers = {1: "compact", 2: "enhanced", 3: "premium"}
    voices = []
    for ln in out.stdout.splitlines():
        m = re.match(r"AVVOICE id=(\S+) name=(.+?) lang=(\S+) quality=(\d+)",
                     ln)
        if m:
            voices.append({"identifier": m.group(1), "name": m.group(2),
                           "language": m.group(3),
                           "quality": int(m.group(4)),
                           "tier": tiers.get(int(m.group(4)), "unknown")})
    return voices


def tier_of(voice_name: str, probed: list[dict]) -> str:
    lowered = voice_name.lower()
    if "premium" in lowered or "siri" in lowered:
        return "premium"
    if "enhanced" in lowered:
        return "enhanced"
    for v in probed:
        if v["name"] == voice_name:
            return v["tier"]
    return "compact"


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
    return run_samples(recognizer, samples, speech_offset_s=0.0,
                       duration_s=info["duration_s"])


def run_samples(recognizer, samples: np.ndarray, speech_offset_s: float,
                duration_s: float) -> dict:
    """Producer-path VAD + decode on 16 kHz float samples.

    speech_offset_s: where the clean speech starts inside `samples`
    (noise lead-in padding); onset lag is measured against the RMS
    onset of the speech region, so a negative lag means the VAD
    false-triggered on lead-in noise.
    """
    vad = producer.create_vad(producer.DEFAULT_VAD_MODEL, threshold=0.5,
                              min_silence=0.5, min_speech=0.25,
                              max_speech=20.0)
    onset_detected = None
    voice_starts = 0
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
        if is_speech and not was_speech:
            voice_starts += 1
            if onset_detected is None:
                onset_detected = (offset + len(chunk)) / producer.SAMPLE_RATE
        was_speech = is_speech
        drain()
    vad.flush()
    drain()

    speech_start = int(speech_offset_s * producer.SAMPLE_RATE)
    onset_true = speech_offset_s + rms_onset_s(samples[speech_start:])
    return {
        "transcript": "".join(segments),
        "segments": len(segments),
        "voice_starts": voice_starts,
        "duration_s": round(duration_s, 3),
        "voice_start_lag_s": (round(onset_detected - onset_true, 3)
                              if onset_detected is not None else None),
        "decode_ms": round(decode_total * 1000, 1),
    }


# --------------------------------------------------------------------------
# Synthetic environment-noise profiles (approximations, numpy-generated)
# --------------------------------------------------------------------------

SR = producer.SAMPLE_RATE
NOISE_SNRS_DB = [20, 10, 0]
NOISE_PAD_S = 1.0
NOISE_SUBSET_IDS = ["cmd01", "cmd04", "cmd08", "cmd11", "cmd16"]
BABBLE_TEXTS = [
    "今日の会議は三時から始まります。資料を事前に確認しておいてください。",
    "電車が遅れているので、到着は少し遅くなりそうです。申し訳ありません。",
    "新しいレストランが駅前にできたらしいです。今度一緒に行ってみましょう。",
]


def _shape_spectrum(noise: np.ndarray, gain_fn) -> np.ndarray:
    spec = np.fft.rfft(noise)
    freqs = np.fft.rfftfreq(len(noise), 1.0 / SR)
    spec = spec * gain_fn(freqs)
    return np.fft.irfft(spec, len(noise))


def noise_pink(n: int, rng: np.random.Generator) -> np.ndarray:
    white = rng.standard_normal(n)
    return _shape_spectrum(
        white, lambda f: 1.0 / np.sqrt(np.maximum(f, 20.0)))


def noise_rumble_hum(n: int, rng: np.random.Generator) -> np.ndarray:
    white = rng.standard_normal(n)
    rumble = _shape_spectrum(
        white, lambda f: np.exp(-f / 120.0))  # low-frequency dominated
    t = np.arange(n) / SR
    hum = (np.sin(2 * np.pi * 50 * t)
           + 0.4 * np.sin(2 * np.pi * 100 * t)
           + 0.2 * np.sin(2 * np.pi * 150 * t))
    rumble = rumble / (np.std(rumble) + 1e-9)
    hum = hum / (np.std(hum) + 1e-9)
    return rumble + 0.7 * hum


def noise_keyboard(n: int, rng: np.random.Generator) -> np.ndarray:
    out = np.zeros(n)
    t = 0.05
    while t < n / SR - 0.05:
        start = int(t * SR)
        dur = int(0.03 * SR)
        burst = rng.standard_normal(dur)
        burst = np.diff(np.concatenate([[0.0], burst]))  # highpass-ish
        env = np.exp(-np.arange(dur) / (0.006 * SR))
        thock = np.sin(2 * np.pi * 180 * np.arange(dur) / SR) * env
        click = (burst * env + 0.5 * thock) * rng.uniform(0.6, 1.0)
        end = min(n, start + dur)
        out[start:end] += click[:end - start]
        t += rng.exponential(1.0 / 3.0)  # ~3 clicks/s, Poisson
    return out


def make_babble_tracks(voices: list[str], audio_dir: Path) -> list[np.ndarray]:
    """Unrelated-text say tracks; voice/rate combos as pseudo-speakers."""
    combos = [(voices[0], 185), (voices[-1], 235), (voices[0], 285)]
    tracks = []
    for i, (voice, rate) in enumerate(combos):
        wav = audio_dir / f"babble-{i}.wav"
        synthesize(voice, rate, BABBLE_TEXTS[i], wav)
        samples, _ = producer.load_wav_mono_16k(wav)
        tracks.append(samples.astype(np.float64))
    return tracks


def noise_babble(n: int, rng: np.random.Generator,
                 tracks: list[np.ndarray]) -> np.ndarray:
    out = np.zeros(n)
    for track in tracks:
        offset = int(rng.integers(0, len(track)))
        tiled = np.tile(np.roll(track, offset), n // len(track) + 2)[:n]
        out += tiled
    # Slight lowpass: babble through a wall / across a room.
    return _shape_spectrum(out, lambda f: 1.0 / (1.0 + (f / 2500.0) ** 2))


def mix_at_snr(speech: np.ndarray, noise: np.ndarray,
               snr_db: float) -> np.ndarray:
    """Pad speech with noise-only lead/tail, mix noise at target SNR.

    SNR is defined on whole-file speech RMS vs noise RMS over the full
    padded length.
    """
    pad = int(NOISE_PAD_S * SR)
    total = len(speech) + 2 * pad
    assert len(noise) >= total
    noise = noise[:total]
    speech_rms = float(np.sqrt(np.mean(speech.astype(np.float64) ** 2)))
    noise_rms = float(np.sqrt(np.mean(noise ** 2))) + 1e-12
    noise = noise * (speech_rms / (10 ** (snr_db / 20.0)) / noise_rms)
    mix = noise.copy()
    mix[pad:pad + len(speech)] += speech.astype(np.float64)
    peak = float(np.max(np.abs(mix)))
    if peak > 0.99:
        mix *= 0.99 / peak  # uniform scale: SNR preserved
    return mix.astype(np.float32)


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
    probed = probe_voice_tiers()
    print(f"probed Japanese voices (identifier/tier): {probed}")
    tiers_present = sorted({v["tier"] for v in probed}
                           | {tier_of(v, probed) for v in ordered})
    print(f"voice tiers present on runner: {tiers_present}")
    # Primary voice at 3 rates; every other Japanese voice (each distinct
    # tier included) at the secondary rate. Results are reported per
    # voice/tier, never pooled.
    conditions = [(primary, r) for r in RATES]
    conditions += [(v, SECONDARY_RATE) for v in ordered[1:]]
    print(f"conditions: {conditions}")

    audio_dir = HERE / "audio"
    audio_dir.mkdir(exist_ok=True)
    recognizer = producer.create_recognizer(producer.DEFAULT_MODEL_DIR,
                                            num_threads=2)

    results = {"japanese_voices": ja_voices, "probed_voices": probed,
               "tiers_present": tiers_present, "conditions": []}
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
            "voice": voice, "tier": tier_of(voice, probed),
            "rate": rate, "exact": exact, "n": len(rows),
            "micro_cer": round(micro_cer, 4),
            "lag_median_s": round(statistics.median(lags), 3) if lags else None,
            "lag_max_s": max(lags) if lags else None,
            "decode_median_ms": round(statistics.median(decodes), 1),
            "decode_max_ms": max(decodes),
            "rows": rows,
        }
        results["conditions"].append(summary)
        print(f"SUMMARY voice={voice} tier={summary['tier']} rate={rate} "
              f"exact={exact}/{len(rows)} "
              f"micro_cer={summary['micro_cer']} "
              f"lag_median={summary['lag_median_s']}s lag_max={summary['lag_max_s']}s "
              f"decode_median={summary['decode_median_ms']}ms "
              f"decode_max={summary['decode_max_ms']}ms")

    # --- Synthetic environment-noise conditions (approximations) ---
    babble_tracks = make_babble_tracks(ordered, audio_dir)
    profiles = {
        # Silence-padded control: same 1 s lead/tail padding as noise
        # runs but no noise, isolating padding/context effects from
        # noise effects (clean unpadded files truncate decode padding).
        "silence_pad": (lambda n, rng: np.zeros(n), None),
        "pink": (lambda n, rng: noise_pink(n, rng), None),  # all samples
        "rumble_hum": (lambda n, rng: noise_rumble_hum(n, rng),
                       NOISE_SUBSET_IDS),
        "keyboard": (lambda n, rng: noise_keyboard(n, rng),
                     NOISE_SUBSET_IDS),
        "babble": (lambda n, rng: noise_babble(n, rng, babble_tracks),
                   NOISE_SUBSET_IDS),
    }
    results["noise_conditions"] = []
    for profile, (gen, subset_ids) in profiles.items():
        chosen = [s for s in samples
                  if subset_ids is None or s["id"] in subset_ids]
        for snr_db in ([None] if profile == "silence_pad"
                       else NOISE_SNRS_DB):
            rows = []
            for s in chosen:
                wav = audio_dir / f"{primary}-{SECONDARY_RATE}-{s['id']}.wav"
                speech, info = producer.load_wav_mono_16k(wav)
                rng = np.random.default_rng(
                    zlib.crc32(f"{profile}:{s['id']}".encode()))
                total = len(speech) + 2 * int(NOISE_PAD_S * SR)
                mix = mix_at_snr(speech, gen(total, rng),
                                 snr_db if snr_db is not None else 0)
                r = run_samples(recognizer, mix,
                                speech_offset_s=NOISE_PAD_S,
                                duration_s=len(mix) / SR)
                exp_n = normalize(s["text"])
                got_n = normalize(r["transcript"])
                rows.append({
                    "id": s["id"], "expected": s["text"],
                    "transcript": r["transcript"],
                    "exact": exp_n == got_n,
                    "edits": edit_distance(exp_n, got_n),
                    "expected_chars": len(exp_n),
                    "segments": r["segments"],
                    "voice_starts": r["voice_starts"],
                    "voice_start_lag_s": r["voice_start_lag_s"],
                    "decode_ms": r["decode_ms"],
                })
                print(f"[noise {profile} snr={snr_db}dB] {s['id']} "
                      f"expected={s['text']!r} got={r['transcript']!r} "
                      f"exact={rows[-1]['exact']} seg={r['segments']} "
                      f"starts={r['voice_starts']} "
                      f"lag={r['voice_start_lag_s']}s "
                      f"decode={r['decode_ms']}ms")
            exact = sum(r["exact"] for r in rows)
            micro_cer = (sum(r["edits"] for r in rows)
                         / sum(r["expected_chars"] for r in rows))
            lags = [r["voice_start_lag_s"] for r in rows
                    if r["voice_start_lag_s"] is not None]
            summary = {
                "profile": profile, "snr_db": snr_db,
                "voice": primary, "rate": SECONDARY_RATE,
                "exact": exact, "n": len(rows),
                "micro_cer": round(micro_cer, 4),
                "voice_starts_total": sum(r["voice_starts"] for r in rows),
                "segments_total": sum(r["segments"] for r in rows),
                "false_trigger_samples": sum(
                    1 for r in rows
                    if r["voice_starts"] > 1
                    or (r["voice_start_lag_s"] is not None
                        and r["voice_start_lag_s"] < 0)),
                "lag_median_s": (round(statistics.median(lags), 3)
                                 if lags else None),
                "decode_median_ms": round(statistics.median(
                    [r["decode_ms"] for r in rows]), 1),
                "rows": rows,
            }
            results["noise_conditions"].append(summary)
            print(f"SUMMARY noise profile={profile} snr={snr_db}dB "
                  f"exact={exact}/{len(rows)} "
                  f"micro_cer={summary['micro_cer']} "
                  f"voice_starts={summary['voice_starts_total']} "
                  f"segments={summary['segments_total']} "
                  f"false_trigger_samples={summary['false_trigger_samples']} "
                  f"lag_median={summary['lag_median_s']}s "
                  f"decode_median={summary['decode_median_ms']}ms")

    (HERE / "results.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print("RESULTS_JSON_BEGIN")
    print(json.dumps(results, ensure_ascii=False))
    print("RESULTS_JSON_END")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
