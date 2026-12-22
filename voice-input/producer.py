"""Voice-input producer prototype (U7): Silero VAD + Moonshine Tiny ja.

Separate process from the agent-desktop core. It reads a WAV file, feeds it
to Silero VAD in 512-sample (32 ms) windows as a microphone stream would,
and emits the core's voice-input protocol through ``VoiceInputClient``
(``../voice_client.py``, the dependency-free reference client):

    {"type": "voice_start"}                    at VAD speech onset
    {"type": "voice_end", "text": "..."}       after Moonshine decode

Models (downloaded by download_models.py into models/, never committed):

    models/silero_vad.onnx
    models/sherpa-onnx-moonshine-tiny-ja-quantized-2026-02-27/
        encoder_model.ort, decoder_model_merged.ort, tokens.txt,
        test_wavs/0.wav (Japanese test audio, 44.1 kHz)

Input WAV: PCM (8/16/24/32-bit), any sample rate (resampled to 16 kHz with
an FFT resampler), multi-channel is downmixed to mono. Non-PCM /
compressed WAV is rejected. Microphone capture is a thin layer on top of
the same chunk loop and is out of scope for this prototype.

Usage:
    uv run python producer.py models/.../test_wavs/0.wav
    uv run python producer.py input.wav --dry-run          # no core needed
    uv run python producer.py input.wav --report-json run-report.json
"""

import argparse
import asyncio
import json
import sys
import time
import wave
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
# Reference client lives in the core repo root; it is dependency-free and
# meant to be copied/imported by producers.
sys.path.insert(0, str(HERE.parent))
from voice_client import VoiceInputClient  # noqa: E402

SAMPLE_RATE = 16000
WINDOW_SIZE = 512  # Silero VAD window at 16 kHz = 32 ms
DEFAULT_MODEL_DIR = HERE / "models" / "sherpa-onnx-moonshine-tiny-ja-quantized-2026-02-27"
DEFAULT_VAD_MODEL = HERE / "models" / "silero_vad.onnx"


# --------------------------------------------------------------------------
# WAV loading / resampling
# --------------------------------------------------------------------------

def load_wav_mono_16k(path: Path) -> tuple[np.ndarray, dict]:
    """Return (float32 samples in [-1, 1] at 16 kHz, info dict).

    Raises ValueError for anything that is not uncompressed PCM WAV.
    """
    try:
        with wave.open(str(path), "rb") as wf:
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            rate = wf.getframerate()
            n_frames = wf.getnframes()
            comptype = wf.getcomptype()
            raw = wf.readframes(n_frames)
    except (wave.Error, EOFError) as e:
        raise ValueError(f"not a readable WAV file: {path} ({e})") from e
    if comptype != "NONE":
        raise ValueError(f"compressed WAV not supported (comptype={comptype!r}); "
                         "convert to PCM first, e.g. ffmpeg -i in.wav -ac 1 -ar 16000 out.wav")
    if sampwidth == 1:
        samples = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif sampwidth == 2:
        samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    elif sampwidth == 3:
        b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3).astype(np.int32)
        v = b[:, 0] | (b[:, 1] << 8) | (b[:, 2] << 16)
        v = np.where(v >= 1 << 23, v - (1 << 24), v)
        samples = v.astype(np.float32) / float(1 << 23)
    elif sampwidth == 4:
        samples = np.frombuffer(raw, dtype="<i4").astype(np.float32) / float(1 << 31)
    else:
        raise ValueError(f"unsupported sample width: {sampwidth} bytes")
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1).astype(np.float32)
    info = {
        "path": str(path),
        "input_sample_rate": rate,
        "input_channels": channels,
        "input_sampwidth_bytes": sampwidth,
        "input_frames": n_frames,
        "duration_s": n_frames / rate if rate else 0.0,
        "resampled": rate != SAMPLE_RATE,
    }
    if rate != SAMPLE_RATE:
        samples = resample_fft(samples, rate, SAMPLE_RATE)
    return np.ascontiguousarray(samples, dtype=np.float32), info


def resample_fft(samples: np.ndarray, in_rate: int, out_rate: int) -> np.ndarray:
    """FFT resampler for file input (no scipy dependency).

    Brick-wall anti-aliasing via spectrum truncation/zero-padding.
    Measured on the bundled 44.1 kHz test WAV: 0.08 s vs 1.95 s for a
    windowed-sinc resampler, with an identical Moonshine transcript
    (RESULT.md). Whole-signal transform, so it suits utterance-length
    files, not streaming; the microphone path is native 16 kHz and never
    resamples. Edge ringing is possible on abrupt starts/ends.
    """
    if in_rate == out_rate:
        return samples
    n_out = int(round(len(samples) * out_rate / in_rate))
    spectrum = np.fft.rfft(samples.astype(np.float64))
    resized = np.zeros(n_out // 2 + 1, dtype=complex)
    keep = min(len(spectrum), len(resized))
    resized[:keep] = spectrum[:keep]
    if n_out % 2 == 0 and keep == len(resized):
        resized[-1] = resized[-1].real  # Nyquist bin must stay real
    out = np.fft.irfft(resized, n_out) * (n_out / len(samples))
    return out.astype(np.float32)


# --------------------------------------------------------------------------
# sherpa-onnx setup
# --------------------------------------------------------------------------

def create_vad(vad_model: Path, threshold: float, min_silence: float,
               min_speech: float, max_speech: float):
    import sherpa_onnx

    if not vad_model.is_file():
        raise FileNotFoundError(f"VAD model not found: {vad_model} "
                                "(run download_models.py first)")
    config = sherpa_onnx.VadModelConfig()
    config.silero_vad.model = str(vad_model)
    config.silero_vad.threshold = threshold
    config.silero_vad.min_silence_duration = min_silence
    config.silero_vad.min_speech_duration = min_speech
    config.silero_vad.max_speech_duration = max_speech
    config.silero_vad.window_size = WINDOW_SIZE
    # Older bindings expose sample_rate on the config; newer ones read it
    # from the model and ignore/deprecate the field. Set it only if present.
    if hasattr(config, "sample_rate"):
        try:
            config.sample_rate = SAMPLE_RATE
        except Exception:
            pass
    return sherpa_onnx.VoiceActivityDetector(config, buffer_size_in_seconds=60)


def create_recognizer(model_dir: Path, num_threads: int):
    """Moonshine Tiny ja, quantized v2 layout (encoder + merged decoder).

    Falls back to the v1 layout (preprocess/encode/uncached/cached) if
    those files are present instead.
    """
    import sherpa_onnx

    if not model_dir.is_dir():
        raise FileNotFoundError(f"model dir not found: {model_dir} "
                                "(run download_models.py first)")
    tokens = model_dir / "tokens.txt"
    encoder = model_dir / "encoder_model.ort"
    merged = model_dir / "decoder_model_merged.ort"
    if encoder.is_file() and merged.is_file():
        # Moonshine v2 (quantized 2026-02-27 layout). Verified against
        # sherpa-onnx 2.0.4: from_moonshine_v2(encoder, decoder, tokens),
        # where decoder is the merged decoder .ort file.
        return sherpa_onnx.OfflineRecognizer.from_moonshine_v2(
            encoder=str(encoder), decoder=str(merged), tokens=str(tokens),
            num_threads=num_threads)
    # v1 layout
    v1 = {name: model_dir / fname for name, fname in [
        ("preprocessor", "preprocess.onnx"), ("encoder", "encode.int8.onnx"),
        ("uncached_decoder", "uncached_decode.int8.onnx"),
        ("cached_decoder", "cached_decode.int8.onnx")]}
    if all(p.is_file() for p in v1.values()):
        return sherpa_onnx.OfflineRecognizer.from_moonshine(
            **{k: str(v) for k, v in v1.items()}, tokens=str(tokens),
            num_threads=num_threads)
    raise FileNotFoundError(
        f"no recognised Moonshine layout in {model_dir}: expected "
        "encoder_model.ort + decoder_model_merged.ort + tokens.txt")


def decode_segment(recognizer, samples: np.ndarray) -> str:
    stream = recognizer.create_stream()
    stream.accept_waveform(SAMPLE_RATE, samples)
    recognizer.decode_stream(stream)
    return stream.result.text.strip()


# --------------------------------------------------------------------------
# Producer loop
# --------------------------------------------------------------------------

@dataclass
class SegmentReport:
    index: int
    vad_start_s: float          # segment.start / 16 kHz (backdated by VAD)
    vad_end_s: float            # (start + len(samples)) / 16 kHz
    duration_s: float
    onset_detected_audio_s: float | None  # audio time when voice_start fired
    decode_pad_s: float         # context padding added around segment for decode
    transcript: str
    decode_latency_s: float
    decode_rtf: float
    voice_end_emitted: bool
    ack: dict | None = None


@dataclass
class RunReport:
    wav: dict
    model_dir: str
    vad_model: str
    wav_load_s: float
    vad_load_s: float
    recognizer_load_s: float
    vad_feed_s: float
    audio_duration_s: float
    segments: list = field(default_factory=list)
    overall_rtf: float = 0.0    # (VAD feed + decode) / audio duration
    wall_s: float = 0.0
    dry_run: bool = False


async def run_producer(wav_path: Path, model_dir: Path, vad_model: Path,
                       host: str, port: int, dry_run: bool,
                       num_threads: int, threshold: float,
                       min_silence: float, min_speech: float,
                       max_speech: float, pad_seconds: float = 0.2) -> RunReport:
    wall0 = time.perf_counter()
    t0 = time.perf_counter()
    samples, info = load_wav_mono_16k(wav_path)
    wav_load = time.perf_counter() - t0

    t0 = time.perf_counter()
    vad = create_vad(vad_model, threshold, min_silence, min_speech, max_speech)
    vad_load = time.perf_counter() - t0
    t0 = time.perf_counter()
    recognizer = create_recognizer(model_dir, num_threads)
    recognizer_load = time.perf_counter() - t0

    client = None
    if not dry_run:
        client = VoiceInputClient(host=host, port=port)
        await client.connect()

    report = RunReport(wav=info, model_dir=str(model_dir),
                       vad_model=str(vad_model), wav_load_s=wav_load,
                       vad_load_s=vad_load,
                       recognizer_load_s=recognizer_load, vad_feed_s=0.0,
                       audio_duration_s=len(samples) / SAMPLE_RATE,
                       dry_run=dry_run)

    pending_start = False           # a voice_start is awaiting its voice_end
    onset_audio_s: float | None = None
    was_speech = False
    decode_total = 0.0

    async def emit_start(audio_s: float):
        nonlocal pending_start, onset_audio_s
        if pending_start:
            return
        pending_start = True
        onset_audio_s = audio_s
        print(f"[producer] voice_start (audio t={audio_s:.3f}s)")
        if client is not None:
            ack = await client.voice_start()
            print(f"[producer]   ack={ack}")

    async def drain_segments():
        nonlocal pending_start, onset_audio_s, decode_total
        while not vad.empty():
            segment = vad.front
            seg_samples = np.asarray(segment.samples, dtype=np.float32)
            start = int(segment.start)
            vad.pop()
            # Decode with context padding sliced from the full audio:
            # unpadded VAD boundaries measurably degrade Moonshine output
            # (see RESULT.md). Trailing pad <= min_silence is already-
            # observed audio in streaming use, so it costs no extra latency.
            pad = int(pad_seconds * SAMPLE_RATE)
            lo = max(0, start - pad)
            hi = min(len(samples), start + len(seg_samples) + pad)
            t_dec = time.perf_counter()
            text = decode_segment(recognizer, samples[lo:hi])
            latency = time.perf_counter() - t_dec
            decode_total += latency
            duration = len(seg_samples) / SAMPLE_RATE
            sent, ack = False, None
            if text:
                if not pending_start:
                    # Segment completed without a detected onset transition
                    # (e.g. speech already active at t=0): still pair it.
                    await emit_start(start / SAMPLE_RATE)
                print(f"[producer] voice_end text={text!r}")
                if client is not None:
                    ack = await client.voice_end(text)
                    print(f"[producer]   ack={ack}")
                sent = True
                pending_start = False
            else:
                # Core rejects empty voice_end text; do not send one, and
                # drop the pending start so the next segment re-pairs.
                print("[producer] WARNING: empty transcript; voice_end not sent")
                pending_start = False
            report.segments.append(asdict(SegmentReport(
                index=len(report.segments),
                vad_start_s=start / SAMPLE_RATE,
                vad_end_s=(start + len(seg_samples)) / SAMPLE_RATE,
                duration_s=duration,
                onset_detected_audio_s=onset_audio_s,
                decode_pad_s=pad_seconds,
                transcript=text,
                decode_latency_s=latency,
                decode_rtf=latency / duration if duration else 0.0,
                voice_end_emitted=sent, ack=ack)))
            onset_audio_s = None
            # max_speech_duration split while speech continues: the next
            # segment needs its own voice_start to stay paired.
            if vad.is_speech_detected() and not pending_start:
                await emit_start((start + len(seg_samples)) / SAMPLE_RATE)

    feed0 = time.perf_counter()
    for offset in range(0, len(samples), WINDOW_SIZE):
        chunk = samples[offset:offset + WINDOW_SIZE]
        vad.accept_waveform(chunk)
        is_speech = vad.is_speech_detected()
        if is_speech and not was_speech:
            await emit_start((offset + len(chunk)) / SAMPLE_RATE)
        was_speech = is_speech
        await drain_segments()
    vad.flush()
    await drain_segments()
    report.vad_feed_s = time.perf_counter() - feed0 - decode_total

    if client is not None:
        await client.close()
    report.wall_s = time.perf_counter() - wall0
    if report.audio_duration_s:
        report.overall_rtf = (report.vad_feed_s + decode_total) / report.audio_duration_s
    return report


def print_report(report: RunReport) -> None:
    print("\n=== voice-input producer report ===")
    print(f"wav: {report.wav['path']} "
          f"({report.wav['input_sample_rate']} Hz, {report.wav['input_channels']} ch, "
          f"{report.wav['duration_s']:.3f}s"
          f"{', resampled to 16 kHz' if report.wav['resampled'] else ''})")
    print(f"wav load/resample: {report.wav_load_s:.3f}s; "
          f"model load: vad={report.vad_load_s:.3f}s "
          f"recognizer={report.recognizer_load_s:.3f}s")
    print(f"segments: {len(report.segments)}")
    for s in report.segments:
        onset = s["onset_detected_audio_s"]
        print(f"  [{s['index']}] vad {s['vad_start_s']:.3f}..{s['vad_end_s']:.3f}s "
              f"(dur {s['duration_s']:.3f}s, onset detected at audio "
              f"{onset:.3f}s) decode {s['decode_latency_s'] * 1000:.1f} ms "
              f"RTF {s['decode_rtf']:.3f} emitted={s['voice_end_emitted']}")
        print(f"      transcript: {s['transcript']}")
    print(f"vad feed time: {report.vad_feed_s:.3f}s; "
          f"overall RTF (vad+decode/audio): {report.overall_rtf:.3f}; "
          f"wall: {report.wall_s:.3f}s; dry_run={report.dry_run}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("wav", type=Path)
    ap.add_argument("--model-dir", type=Path, default=DEFAULT_MODEL_DIR)
    ap.add_argument("--vad-model", type=Path, default=DEFAULT_VAD_MODEL)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--dry-run", action="store_true",
                    help="do not connect to a core; print events only")
    ap.add_argument("--num-threads", type=int, default=2)
    ap.add_argument("--threshold", type=float, default=0.5)
    ap.add_argument("--min-silence", type=float, default=0.5)
    ap.add_argument("--min-speech", type=float, default=0.25)
    ap.add_argument("--max-speech", type=float, default=20.0)
    ap.add_argument("--pad-seconds", type=float, default=0.2,
                    help="context padding around each VAD segment for decode")
    ap.add_argument("--report-json", type=Path, default=None)
    args = ap.parse_args()

    try:
        report = asyncio.run(run_producer(
            args.wav, args.model_dir, args.vad_model, args.host, args.port,
            args.dry_run, args.num_threads, args.threshold, args.min_silence,
            args.min_speech, args.max_speech, args.pad_seconds))
    except (FileNotFoundError, ValueError, ConnectionError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print_report(report)
    if args.report_json:
        args.report_json.write_text(
            json.dumps(asdict(report), ensure_ascii=False, indent=2),
            encoding="utf-8")
        print(f"report json: {args.report_json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
