# U6. Capture/extract performance budget — RESULT

Status: **MEASURED** — run https://github.com/ysk-agent/agent-desktop/actions/runs/51037863740 (macos-15-intel, macOS 15.8.3), all blocks PASS, n=50 (TextEdit n=30).

Measured medians: capture empty 42.37ms (19,555 B), extract empty 2.93ms; with 20-control target capture 45.65ms (51,196 B), extract 45.65ms; quality sweep q0.4 32.95ms/37,653B, q0.65 36.07ms/51,207B, q0.85 33.41ms/63,366B (latency flat, size scales - lower quality is free); prefill prep sequential median 87.23ms p95 443.92ms, concurrent 54.67ms p95 173.48ms - the ~15ms claim does NOT hold on Intel CI (5.8x sequential, 3.6x concurrent); sustained capture 31.4 FPS over 5s (1.61 MB/s); TextEdit extract median 62.36ms (13 elements, primary display). Caveat: Intel CI absolute values will differ on M1; p95 tails are large, so prefill overlap with speech matters more than the median.

- Script: `experiments/perf/perf_bench.py`
- Workflow: `.github/workflows/exp-perf.yml`
  (`macos-15-intel`, push + workflow_dispatch, timeout 15 min)
- Run locally on a Mac: `uv run python experiments/perf/perf_bench.py`

## Question

Measured latency of `capture_jpeg_b64` and `extract_ui_kdl` (empty
display, target app, real app), JPEG sizes, and sustainable capture
FPS. Is the ~15 ms prefill-prep claim real? (TASKS.md U6; decision
informed: prefill timing design and screenshot quality/size defaults.)

## Method

- Virtual display 1280x800@60 via `desktop.VirtualDesktop`; bounds
  asserted `(1280, 800)`, never assumed. Cursor overlay is **not**
  created, to isolate capture+extract cost.
- Every timed block: n=50 iterations (TextEdit n=30), 5 warmups
  excluded (TextEdit 3). Reported: median / p95 (nearest-rank,
  ceil(0.95n)-th smallest) / max, milliseconds via
  `time.perf_counter_ns`. JPEG byte size is the decoded size derived
  from the base64 length (validated once against a real decode), so
  decoding never pollutes a timing.
- Output validation inside every iteration: JPEG SOI marker
  (`FF D8`, head of the base64 decoded) and KDL header shape; a
  block FAILs rather than timing a broken path.
- Blocks, in run order:
  1. Empty display: capture (q=0.65) and extract, interleaved.
  2. Target app spawned on the virtual display: 900x600 window,
     exactly 20 controls (8 buttons, 4 checkboxes, 4 text fields,
     4 popup buttons), `constrainFrameRect:toScreen:` override
     (native_smoke.py pattern). Sanity gate: AX extraction must see
     >= 10 elements or blocks 3-6 are skipped as a setup failure.
  3. Capture + extract with target present, interleaved.
  4. Quality sweep q=0.4 / 0.65 / 0.85 with target present,
     interleaved round-robin so runner drift is shared across
     qualities instead of biasing the last one.
  5. Prefill-prep: capture+extract sequential vs concurrent
     (2-thread pool, reused across iterations; submit overhead
     included), interleaved ABAB. Compared against the 15 ms claim
     on both median and p95.
  6. Sustained capture for 5 s, no pacing, target present:
     achieved FPS, frame-time distribution, JPEG MB/s.
  7. TextEdit (best effort, never fatal): `open -a TextEdit`, wait
     for an on-screen window, time `extract_ui_kdl` over the
     **primary** display bounds. This measures a real app's AX-tree
     cost; it does not test moving TextEdit onto the virtual
     display (that is U5). A TextEdit launched by the script is
     terminated afterwards; a pre-existing one is left alone.
- PASS/FAIL per block means "measurement completed and outputs
  validated". Whether the 15 ms claim holds is a separate verdict
  (`CLAIM_15MS` line), not folded into PASS/FAIL. Exit code is
  non-zero only on setup failure (imports, virtual display, target
  app spawn/placement); a failed measurement block is reported and
  the run continues.

## Results (fill from CI log)

Environment: macOS ____ / runner ____ / Python ____ /
display bounds ____ / AXIsProcessTrusted ____ /
CGPreflightScreenCaptureAccess ____

| measurement | n | median_ms | p95_ms | max_ms | extra (copy verbatim) |
|---|---:|---:|---:|---:|---|
| capture_empty_q065 | 50 | PENDING | PENDING | PENDING | jpeg_bytes median/min/max: ____ |
| extract_empty | 50 | PENDING | PENDING | PENDING | windows/elements/lines/kdl_chars: ____ |
| capture_target_q065 | 50 | PENDING | PENDING | PENDING | jpeg_bytes median/min/max: ____ |
| extract_target | 50 | PENDING | PENDING | PENDING | windows/elements/lines/kdl_chars: ____ |
| capture_target_sweep_q040 | 50 | PENDING | PENDING | PENDING | jpeg_bytes median/min/max: ____ |
| capture_target_sweep_q065 | 50 | PENDING | PENDING | PENDING | jpeg_bytes median/min/max: ____ |
| capture_target_sweep_q085 | 50 | PENDING | PENDING | PENDING | jpeg_bytes median/min/max: ____ |
| prefill_seq_target | 50 | PENDING | PENDING | PENDING | median ratio vs 15 ms: ____x |
| prefill_concurrent_target | 50 | PENDING | PENDING | PENDING | median ratio vs 15 ms: ____x |
| capture_sustained_5s_target | ____ frames | PENDING | PENDING | PENDING | elapsed_s ____ / **fps ____** / jpeg_bytes median ____ / MB/s ____ |
| extract_textedit_primary | 30 | PENDING | PENDING | PENDING | windows/elements/lines/kdl_chars, element_cap_120_hit: ____ |

Block PASS/FAIL (from `SUMMARY` line): empty_capture_extract ____ /
target_setup ____ / target_capture_extract ____ / quality_sweep ____ /
prefill_prep ____ / sustained_capture ____ / textedit_extract ____

15 ms claim verdict (from `CLAIM_15MS` line): sequential median
____ ms (holds: ____), sequential p95 ____ ms (holds: ____);
concurrent median ____ ms (holds: ____), concurrent p95 ____ ms
(holds: ____).

Reference point from native verification (2026-12-22, REPORT.md):
one capture with the smoke target app present was 19,514 JPEG bytes
at the default quality 0.65. Compare `capture_target_q065` bytes
against it, noting this target window is larger (900x600, 20
controls) than the smoke target (400x300, 1 button).

## Interpretation guide (apply once numbers land)

- **Prefill budget**: the claim is about prep overlapping speech, so
  p95 matters more than median for worst-case added latency, while
  median is the typical case. If concurrent ~= sequential, the two
  native paths are not parallelising (GIL or a shared window-server
  bottleneck) and threading buys nothing; if concurrent ~= max of
  the two individual medians, it parallelises cleanly.
- **Quality default**: pick from the sweep by bytes saved per ms
  spent. Base64 inflates wire size by 4/3 on top of the JPEG bytes
  reported here; the model-facing cost scales with that.
- **Capture pacing**: sustained FPS is the unpaced ceiling on this
  runner. Any design capture rate (e.g. 5 FPS) should sit well
  under it; frame-time p95/max shows jitter, not just throughput.
- **Extract scaling**: empty vs 20-control target vs TextEdit shows
  how much of extract cost is fixed (window list) vs per-element
  AX IPC. `extract_ui_kdl` caps at 120 elements; if
  `element_cap_120_hit=true` for TextEdit, its timing is a capped
  lower bound, not the full-tree cost.

## Caveats

- CI runner is Intel macOS 15; absolute numbers will differ on the
  M1 (F2 territory). Ratios (seq vs concurrent, quality tradeoffs,
  empty vs target) should transfer better than absolutes.
- "Empty display" means no target app; whatever the runner puts on
  the virtual display is recorded via windows/elements counts.
- Overlay excluded (see Method); production capture with cursors
  drawn may differ slightly in bytes, negligibly in latency.
- TextEdit timing covers all windows centred on the primary
  display, not TextEdit alone; window/element counts in the extra
  column bound how much else was included. First-launch UI on CI
  may make this block FAIL; that is reported, not fatal.
- Blocks run in fixed order (quality and prefill comparisons are
  interleaved internally); thermal/scheduler drift across blocks is
  possible on a shared runner. Re-running the workflow is the
  replication check.
