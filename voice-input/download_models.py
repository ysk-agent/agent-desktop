"""Download the U7 models into models/ (gitignored, never committed).

Sequential single requests only, one destination at a time:
  1. Silero VAD  silero_vad.onnx                                    (~0.6 MB)
  2. Moonshine Tiny ja quantized (2026-02-27) tar.bz2               (~50 MB)
     -> encoder_model.ort, decoder_model_merged.ort, tokens.txt,
        test_wavs/0.wav (Japanese test audio)

Source: k2-fsa/sherpa-onnx GitHub releases, tag ``asr-models``
(https://k2-fsa.github.io/sherpa/onnx/moonshine/models-v2.html).
GitHub redirects release downloads to a signed asset host; httpx follows
the redirect within the same single request.
"""

import hashlib
import os
import tarfile
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
MODELS = HERE / "models"
BASE = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models"
VAD_NAME = "silero_vad.onnx"
MOONSHINE_NAME = "sherpa-onnx-moonshine-tiny-ja-quantized-2026-02-27"
ARCHIVE_NAME = MOONSHINE_NAME + ".tar.bz2"


def download(url: str, dest: Path) -> None:
    if dest.is_file() and dest.stat().st_size > 0:
        print(f"skip (exists): {dest} ({dest.stat().st_size} bytes)")
        return
    print(f"GET {url}")
    tmp = dest.with_suffix(dest.suffix + ".part")
    digest = hashlib.sha256()
    size = 0
    # If a proxy is configured via HTTPS_PROXY, pass it explicitly with
    # trust_env=False: httpx's NO_PROXY parsing chokes on some IPv6
    # entries (InvalidURL: Invalid port ':1]') seen on the Muse VM.
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    client_kwargs = dict(follow_redirects=True,
                         timeout=httpx.Timeout(30.0, read=120.0))
    if proxy:
        client_kwargs.update(proxy=proxy, trust_env=False)
        # httpx verifies against certifi and ignores SSL_CERT_FILE; on the
        # Muse VM the egress proxy re-signs TLS with a CA that lives only
        # in that bundle, so honour it explicitly when present.
        ca_bundle = os.environ.get("SSL_CERT_FILE")
        if ca_bundle and Path(ca_bundle).is_file():
            client_kwargs["verify"] = ca_bundle
    with httpx.Client(**client_kwargs) as client:
        with client.stream("GET", url) as resp:
            resp.raise_for_status()
            print(f"  final host: {resp.url.host} status={resp.status_code}")
            with tmp.open("wb") as f:
                for chunk in resp.iter_bytes(1 << 20):
                    f.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
    tmp.rename(dest)
    print(f"  saved {dest} ({size} bytes) sha256={digest.hexdigest()}")


def main() -> int:
    MODELS.mkdir(exist_ok=True)
    # Sequential: smallest first, so a blocked route fails fast and cheap.
    download(f"{BASE}/{VAD_NAME}", MODELS / VAD_NAME)
    archive = MODELS / ARCHIVE_NAME
    download(f"{BASE}/{ARCHIVE_NAME}", archive)
    model_dir = MODELS / MOONSHINE_NAME
    if not (model_dir / "encoder_model.ort").is_file():
        print(f"extracting {archive} -> {MODELS}")
        with tarfile.open(archive, "r:bz2") as tf:
            tf.extractall(MODELS, filter="data")
    for p in sorted(MODELS.rglob("*")):
        if p.is_file():
            print(f"  {p.relative_to(HERE)}  {p.stat().st_size} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
