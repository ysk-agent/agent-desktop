"""One-command U7 measurement: fake core + producer in a single process.

Starts FakeCore on 127.0.0.1:8765 (or --port), runs the producer against
the given WAV through VoiceInputClient, then prints the events the fake
core recorded (with relative timestamps) and the producer report.

    uv run python demo.py models/sherpa-onnx-moonshine-tiny-ja-quantized-2026-02-27/test_wavs/0.wav
"""

import argparse
import asyncio
import json
from dataclasses import asdict
from pathlib import Path

from fake_core import FakeCore
from producer import (DEFAULT_MODEL_DIR, DEFAULT_VAD_MODEL, print_report,
                      run_producer)


async def amain(args) -> int:
    core = FakeCore(host=args.host, port=args.port, out_path=args.events_out)
    await core.start()
    print(f"fake core listening on {args.host}:{core.port}")
    try:
        report = await run_producer(
            args.wav, args.model_dir, args.vad_model, args.host, core.port,
            dry_run=False, num_threads=args.num_threads,
            threshold=args.threshold, min_silence=args.min_silence,
            min_speech=args.min_speech, max_speech=args.max_speech,
            pad_seconds=args.pad_seconds)
    finally:
        await core.stop()
    print("\n=== events recorded by fake core ===")
    for e in core.events:
        print(f"  +{e['t_rel_s']:.3f}s {e['raw']} -> {e.get('ack')}")
    print_report(report)
    if args.report_json:
        payload = asdict(report)
        payload["fake_core_events"] = core.events
        args.report_json.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"report json: {args.report_json}")
    ok = bool(report.segments) and all(
        s["voice_end_emitted"] for s in report.segments)
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("wav", type=Path)
    ap.add_argument("--model-dir", type=Path, default=DEFAULT_MODEL_DIR)
    ap.add_argument("--vad-model", type=Path, default=DEFAULT_VAD_MODEL)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--num-threads", type=int, default=2)
    ap.add_argument("--threshold", type=float, default=0.5)
    ap.add_argument("--min-silence", type=float, default=0.5)
    ap.add_argument("--min-speech", type=float, default=0.25)
    ap.add_argument("--max-speech", type=float, default=20.0)
    ap.add_argument("--pad-seconds", type=float, default=0.2)
    ap.add_argument("--events-out", type=Path, default=None)
    ap.add_argument("--report-json", type=Path, default=None)
    return asyncio.run(amain(ap.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
