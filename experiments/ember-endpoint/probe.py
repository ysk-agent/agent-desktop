"""U8 probe: OpenCode Console Ember endpoint checks.

Default: unauthenticated GET of the public model list, print Ember entries.
With --chat and OPENCODE_API_KEY set: one tiny paid Chat Completions call
to muse-ember-1.1 via the documented base URL, verifying the translated
route (add --image to include a 1x1 JPEG image_url data-URI part).
Never prints the key. Run via uv from the repo root, e.g.:

    uv run --with httpx python experiments/ember-endpoint/probe.py
    OPENCODE_API_KEY=... uv run --with httpx python experiments/ember-endpoint/probe.py --chat --image
"""

import argparse
import base64
import os
import sys

import httpx

MODELS_URL = "https://opencode.ai/inference/v1/models"
BASE_URL = "https://opencode.ai/inference/openai/v1"
MODEL_ID = "muse-ember-1.1"
# 1x1 white JPEG
JPEG_1X1 = base64.b64encode(bytes.fromhex(
    "ffd8ffe000104a46494600010100000100010000ffdb004300"
    + "08" * 64
    + "ffc0000b080001000101011100ffc4001500010100000000000000000000000000000000000008"
    "ffc40014100100000000000000000000000000000000000000000000ffda0008010100003f00fb"
    "d2a2803ffd9"
)).decode()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--chat", action="store_true", help="also make one tiny paid chat call (needs key)")
    ap.add_argument("--image", action="store_true", help="include image_url data-URI part in the chat call")
    args = ap.parse_args()

    with httpx.Client(timeout=30) as http:
        r = http.get(MODELS_URL)
        print(f"GET {MODELS_URL} -> {r.status_code}")
        r.raise_for_status()
        for m in r.json()["data"]:
            if "ember" in m["id"]:
                api = m.get("api", {})
                print(m["id"], "| cost:", m.get("cost", {}).get("text"),
                      "| api:", {k: v.get("base_url") for k, v in api.items()},
                      "| effort:", m.get("capabilities", {}).get("reasoning", {}).get("effort"))

        if not args.chat:
            return 0
        key = os.environ.get("OPENCODE_API_KEY")
        if not key:
            print("OPENCODE_API_KEY not set; skipping chat call", file=sys.stderr)
            return 1
        content = [{"type": "text", "text": "Reply with 'ok' only."}]
        if args.image:
            content.insert(0, {"type": "image_url",
                               "image_url": {"url": f"data:image/jpeg;base64,{JPEG_1X1}"}})
        r = http.post(
            f"{BASE_URL}/chat/completions",
            headers={"Authorization": f"Bearer {key}",
                     "x-opencode-session": "ses_agent_desktop_probe"},
            json={"model": MODEL_ID,
                  "messages": [{"role": "user", "content": content}],
                  "reasoning_effort": "low",
                  "max_completion_tokens": 256},
        )
        print(f"POST {BASE_URL}/chat/completions -> {r.status_code}")
        print(r.text[:2000])
        return 0 if r.status_code == 200 else 1


if __name__ == "__main__":
    raise SystemExit(main())
