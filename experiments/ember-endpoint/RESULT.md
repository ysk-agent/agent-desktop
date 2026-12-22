# U8. Ember endpoint verification — RESULT

Date checked: 2026-12-22 (fetches at 10:42–10:43 UTC / 19:42–19:43 JST).
Scope: public surface only. No authenticated call was made:
`OPENCODE_API_KEY` is **not set** in this environment (presence checked,
value never read or printed). No direct `httpx` requests were made either:
`permissions.list_active` was checked first (first two pages, 40 entries)
and no durable allow rule for `opencode.ai` appeared there, so all checks
below are sequential `browser.search` / `browser.open` fetches of public
pages and the public model list. The fetch tool does not expose HTTP
status codes; "fetched" below means the page/JSON body was returned in
full at the stated time. A probe script for the later keyed check is in
`probe.py` next to this file (not run).

## Verdict

`bridge.py` as written cannot work: its base URL is wrong, so every call
POSTs to a path that is not an inference endpoint. The model ID itself is
real and correctly spelled for the paid lane. With a one-line base-URL
change, the existing Chat Completions request shape (image_url data URI,
`reasoning_effort="low"`, `stream=True`, delta content) is documented to
work for the paid model, because OpenCode Console translates between API
families for paid models — even though Ember's *native* API on OpenCode
is Responses, not Chat Completions. The free slug
(`muse-ember-1.1-free`) is not usable from `bridge.py` at all: free-tier
chat models are restricted to the OpenCode client itself and return
HTTP 403 to other clients, even with an API key.

## What bridge.py currently does

From `bridge.py` (read 2026-12-22):

- `AsyncOpenAI(base_url="https://opencode.ai", api_key=os.environ.get("OPENCODE_API_KEY", "YOUR_KEY"))`
- `MODEL_ID = "muse-ember-1.1"`
- Prefill: `client.chat.completions.create(model, messages=[system, user[image_url data-URI JPEG + text]], reasoning_effort="low", max_tokens=5)`
- Execution: same message list + user transcript,
  `client.chat.completions.create(..., reasoning_effort="low", stream=True)`,
  consuming `chunk.choices[0].delta.content`.

The OpenAI Python SDK appends `/chat/completions` to `base_url`, so both
calls POST to **`https://opencode.ai/chat/completions`** — no `/v1`, no
`/zen`, no `/inference`. No public documentation or catalog entry lists
that path as an inference endpoint. This is the one hard breakage.

## Q1. Actual base URL

Verified from OpenCode's own current docs (fetched 2026-12-22):

- The gateway formerly branded "Zen" is now documented as **OpenCode
  Console**. Pay-as-you-go base URL: `https://opencode.ai/inference`
  (Go subscription: `https://opencode.ai/inference/go`).
  Source: https://opencode.ai/docs/console/harnesses
- OpenAI-family paths under it: `/openai/v1/chat/completions` and
  `/openai/v1/responses`. So the OpenAI-SDK `base_url` for Chat
  Completions is **`https://opencode.ai/inference/openai/v1`**, giving
  `POST https://opencode.ai/inference/openai/v1/chat/completions`.
  Sources: https://opencode.ai/docs/console/api/inference ,
  https://opencode.ai/docs/console/harnesses
- Public model list: `GET https://opencode.ai/inference/v1/models`
  (no key required). Fetched successfully 2026-12-22 10:43 UTC.
- Legacy `https://opencode.ai/zen/v1` (the URL in older third-party
  guides, e.g. Docker Agent docs): `GET https://opencode.ai/zen/v1/models`
  still answered on 2026-12-22 10:42 UTC with a catalog identical in
  shape and Ember entries to the `/inference/v1/models` one. Current
  official docs no longer mention `/zen/v1`; third-party reports
  (Oct–Nov 2026) say paid `/zen/v1` routes keep working while free-tier
  requests there return 403. Treat `/zen/v1` as legacy/undocumented:
  usable evidence it answers today, no evidence it is supported going
  forward. Do not build on it when the documented path exists.

## Q2. Does `muse-ember-1.1` exist there?

Yes — verified in the live public catalog
(`GET https://opencode.ai/inference/v1/models`, fetched 2026-12-22
10:43 UTC) and in the Console models doc
(https://opencode.ai/docs/console/models , fetched same time).
Ember entries in the catalog:

| Model ID | Price (per 1M tokens) | Native API | Notes |
|---|---|---|---|
| `muse-ember-1.1` | input $0.07, output $0.35, cache read $0.002 | Responses (`https://opencode.ai/inference/openai/v1/responses`) | Paid. Catalog `release_date` 2026-12-18. Context 1,048,576; catalog output limit 270,000. |
| `muse-ember-1.1-free` | $0 / $0 | Responses (same base) | "Free for a limited time", certain regions only. **OpenCode-client-only** (see Q4). |
| `muse-ember-1.0` | $0.10 / $0.50 (≤200K), $0.30 / $1.50 (>200K), cache read $0.004 / $0.012 | Responses (same base) | Paid, older version. |

All three: input modalities text, `image/jpeg`, `image/png`, `image/gif`,
`image/webp`, `video/mp4`, `application/pdf`; reasoning supported with
effort levels `minimal, low, medium, high, xhigh, max`; tools and
structured output supported. `canonical_id` is `meta/muse-ember-1.1`
etc. — Ember is Meta's model, resold through the Console gateway.
Meta's own docs (https://dev.meta.ai/docs/muse-ember , fetched
2026-12-22) list the same IDs, 1M context, image input, reasoning effort
`minimal`–`max` (default `max`), and Chat Completions among its
endpoints on Meta's Model API; Meta's max-output figure is 524,288,
higher than OpenCode's catalog limit of 270,000 — the gateway limit is
the one that would bind `bridge.py`.

Near matches beyond Ember: `muse-spark-1.2`, `muse-spark-1.3`,
`muse-wonder-1.0` (all Responses-native, paid). No other Ember variant
(e.g. no `-fast`, no dated snapshot ID) is in the catalog.

## Q3. image_url vision, streaming deltas, reasoning_effort

Distinguish three layers: what the model accepts (Meta docs), what
OpenCode documents for its gateway, and what remains unverified without
a key.

- **Native API mismatch (verified).** On OpenCode, Ember's native API is
  **Responses**, not Chat Completions: the catalog `api` object for all
  three Ember IDs has a single `responses` entry with
  `base_url: https://opencode.ai/inference/openai/v1`, and the Console
  models table lists the `/responses` endpoint for them.
- **Translation (documented).** Two official pages state that paid
  models work through the other API families via Console translation:
  "Each model is listed with its native API, but every text model also
  works through the other APIs, which Console translates"
  (docs/console/models) and "Every API serves every paid and Go text
  model: Console sends a request to the model's own endpoint when it
  speaks that API, and translates it otherwise" (docs/console/harnesses).
  One page (docs/console/api/inference) says more narrowly "Each text
  model is served by one API family" without mentioning translation —
  the docs are not fully consistent, but the two explicit translation
  statements plus the harness use case (point any OpenAI-compatible
  harness at Console, use any paid model) support the Chat Completions
  route for paid `muse-ember-1.1`. This is documented, not
  live-verified: no key was available to test it.
- **image_url (model-level verified; gateway-level not explicitly
  documented).** Meta's Chat Completions schema documents content parts
  `{"type": "image_url", "image_url": {"url": <public URL or base64 data
  URL>}}`, and Meta's coding-agent guide confirms images via `image_url`
  parts (base64 or URL) on Chat Completions for its reasoning models
  including Ember (https://dev.meta.ai/docs/protocols/chat-completions ,
  https://dev.meta.ai/docs/coding-agents , search-fetched 2026-12-22).
  The OpenCode catalog confirms `image/jpeg` input for Ember. No
  OpenCode doc page found shows an `image_url` example or states how
  image parts survive Chat-Completions→Responses translation. Absence of
  evidence, not evidence of absence — but this is the single most
  important thing to live-test with a key, since the screenshot is
  load-bearing for the prefill design.
- **Streaming SSE deltas (documented at both layers).** Meta's Chat
  Completions doc: `stream=True` delivers SSE chunks read as
  `chunk.choices[0].delta.content`, exactly `bridge.py`'s consumption
  pattern. OpenCode's inference doc confirms Chat Completions streaming
  (final usage chunk with `stream_options.include_usage`). Whether
  translated streaming preserves token-level delta granularity (vs.
  larger buffered chunks) is not documented — relevant to the
  line-by-line KDL dispatch latency, live-test needed.
- **reasoning_effort (verified).** Catalog effort list includes `low`;
  Meta schema has `reasoning_effort` on Chat Completions. Note Meta's
  default effort is `max`, so `bridge.py`'s explicit `"low"` is doing
  real work and must be kept.
- **Prefill `max_tokens=5` risk (documented hazard).** Reasoning tokens
  count against the output cap (Meta schema: `max_completion_tokens`
  counts visible + reasoning tokens; `max_tokens` is its deprecated
  alias, still accepted). With `reasoning_effort="low"` and a 5-token
  cap, the prefill reply can plausibly finish as `length` with empty
  content. `bridge.py` already falls back to a local `"ok"`, so this
  would not crash, but an empty/truncated assistant turn in the replayed
  history is a needless wart, and whether a truncated prefill still
  warms the prompt cache the same way is unverified. Raise the cap
  (e.g. 64–256) or use `reasoning_effort="minimal"` for prefill; cost
  difference is negligible at Ember prices. Also consider
  `max_completion_tokens` instead of deprecated `max_tokens`.
- **Prompt-cache affinity header (documented, currently missing).**
  OpenCode's harness doc: "Send a stable session ID with every request
  so Console can route a conversation consistently and reuse its prompt
  cache" via `x-opencode-session: ses_...` (required for Go, recommended
  for pay-as-you-go). `bridge.py` sends no session header; since the
  whole prefill design bets on KV/prompt-cache reuse between the
  prefill and execution calls, adding
  `default_headers={"x-opencode-session": <stable id>}` to the client is
  advisable. Whether cache reuse actually happens across the two calls
  (and its latency benefit) is unverified without a key — that is a
  Wave 2 / I5 measurement, not something public docs settle.

## Q4. Auth and pricing / free tier

- **Auth (verified).** `Authorization: Bearer <token>` where the token
  is a personal API key or service-account key created in the Console
  (key format shown as `oc_sk_...`). Paid models require the header;
  insufficient balance returns 402, missing/expired key 401, model
  access/policy 403 (docs/console/api/inference). The env-var name
  `OPENCODE_API_KEY` that `bridge.py` reads is the convention used by
  third-party integrations (e.g. Docker Agent docs); OpenCode's own docs
  just say "API key". Keeping the env name is fine.
- **Pricing (verified, catalog + docs table agree).** Paid
  `muse-ember-1.1`: $0.07 / 1M input, $0.35 / 1M output, $0.002 / 1M
  cache read, flat at any context length. Pay-as-you-go against Console
  credits (sign in, add credits, per-request charging). Data handling
  per docs: not used for training, retained 30 days.
- **Free tier (verified, but not usable here).** `muse-ember-1.1-free`
  is $0 "for a limited time", certain regions, listed in the catalog and
  docs pricing table as of 2026-12-22. However: "Free-tier chat models
  are only available from within OpenCode; other clients receive HTTP
  403, even with an API key. Use paid models or a Go subscription from
  other clients." (docs/console/api/inference; same statement in
  docs/console/models and docs/console/harnesses). `bridge.py` is
  another client, so the free slug is a dead end for it regardless of
  key. (Meta's own free window for Ember 1.1 on the Model API ended
  2026-12-15 per Meta/third-party reports; the OpenCode free listing
  persists past that, but client-gated.)

## Changes bridge.py would need (not applied; Wave 2 decision)

Minimal route (keep Chat Completions shape, rely on documented
translation):

1. `base_url="https://opencode.ai"` →
   `base_url="https://opencode.ai/inference/openai/v1"`.
   (Legacy alternative `https://opencode.ai/zen/v1` answers today but is
   undocumented; not recommended.)
2. Keep `MODEL_ID = "muse-ember-1.1"` (paid). Do not switch to
   `muse-ember-1.1-free` — 403 from this client.
3. Prefill: raise `max_tokens=5` (reasoning tokens count against it) or
   drop to `reasoning_effort="minimal"`; optionally rename to
   `max_completion_tokens`.
4. Add a stable `x-opencode-session` default header for cache affinity.
5. A real Console API key with credits in `OPENCODE_API_KEY`; the
   `"YOUR_KEY"` fallback would only produce 401s.

Native route (more rework, no translation dependency): same base URL,
but `client.responses.create(...)` with Responses input items
(`input_image` with data URL), `reasoning={"effort": "low"}`,
`max_output_tokens`, and streaming via `response.output_text.delta`
events instead of `choices[0].delta.content`. Message-history handling
also changes shape. Only worth it if the keyed live test shows the
translated Chat Completions route drops images, mangles
`reasoning_effort`, or buffers stream deltas.

## Checked / not checked

Checked 2026-12-22, sequentially, public surface only:

- `permissions.list_active` (2 pages, 40 entries): no `opencode.ai`
  durable allow rule found → no direct `httpx` requests made.
- `OPENCODE_API_KEY` presence: unset → no authenticated call attempted.
- Web searches: Zen/Console base URL, `muse-ember-1.1`, OpenCode Ember
  slug, inference API docs, `image_url`/`reasoning_effort`/streaming
  docs, `/zen/v1` legacy status.
- Fetched: https://opencode.ai/zen/v1/models (10:42 UTC),
  https://opencode.ai/inference/v1/models (10:43 UTC),
  https://opencode.ai/docs/console/api/inference ,
  https://opencode.ai/docs/console/harnesses ,
  https://opencode.ai/docs/console/models ,
  https://dev.meta.ai/docs/muse-ember (all 10:43 UTC or search-indexed
  within the prior day). HTTP status codes are not exposed by the fetch
  tool and are therefore not claimed.

Not checked (needs a key / Wave 2 I5): actual Chat-Completions→Responses
translation fidelity for image_url parts and reasoning_effort, streamed
delta granularity and latency, prompt-cache hit behaviour between
prefill and execution calls (with/without `x-opencode-session`),
`max_tokens=5` prefill finish reason, and end-to-end KDL output quality.
`probe.py` in this directory runs the model-list check unauthenticated
and, only with `--chat` and a key in the environment, one tiny paid
Chat Completions call (text-only by default; `--image` adds a 1×1 JPEG
data-URI part) to settle the translation questions.
