# AX extraction speedups — RESULT

Status: **MEASURED** — run
https://github.com/ysk-agent/agent-desktop/actions/runs/51049699782
(macos-15-intel, macOS 15.8.3, separate workflow `exp-ax-speed.yml`),
all blocks PASS. Every variant's KDL was **byte-identical** to
baseline on the 20-control target, the two-window target, and
TextEdit. (First run 51049204130 was invalid: PyObjC `NSArray` is not
a `list`/`tuple`, so variants saw no windows and produced header-only
KDL in ~3ms — caught by the equivalence diff, fixed, rerun.)

## Target app (20 controls, virtual display, n=40 interleaved)

| variant | median_ms | p95_ms | max_ms | vs baseline |
|---|---:|---:|---:|---:|
| baseline (`desktop.extract_ui_kdl`) | 30.33 | 33.41 | 39.22 | 1.00x |
| batched (one `CopyMultipleAttributeValues`/element) | 13.81 | 17.83 | 20.24 | **2.20x** |
| batched_minimal (role+children, then emitted attrs) | 18.58 | 26.17 | 27.74 | 1.63x |
| pruning (minimal + no descent into controls, depth≤6) | 18.18 | 24.68 | 30.25 | 1.67x |
| cached_refs (tree built once, attrs re-read) | 11.13 | 13.75 | 15.71 | **2.73x** |

Baseline here (30.33ms) is faster than U6's 45.65ms — runner
variance; ratios within this run are the comparable figures.

## Two windows (40 controls, n=40)

| variant | median_ms | p95_ms | max_ms |
|---|---:|---:|---:|
| baseline_2win | 66.18 | 84.23 | 93.85 |
| batched_minimal_2win | 41.28 | 46.52 | 103.49 |
| parallel_windows (per-window threads) | 25.29 | 30.74 | 31.65 |

Parallel per-window extraction is 1.63x over sequential
batched_minimal and 2.62x over baseline at two windows; AX IPC
parallelises across processes.

## TextEdit (primary display, 13 elements, n=30, best effort)

| variant | median_ms | p95_ms | max_ms |
|---|---:|---:|---:|
| textedit_baseline | 48.15 | 150.68 | 216.51 |
| textedit_batched | 43.89 | 59.87 | 67.38 |
| textedit_batched_minimal | 35.32 | 54.15 | 54.56 |
| textedit_cached_refs | 38.09 | 59.50 | 100.68 |

Real-app gains are smaller at the median (the tree is deeper and
per-attribute server cost dominates) but p95 improves ~2.5x.

## Breakdown (instrumented, per extract, target app)

- Single-attribute replica: 33.27ms total. Attribute singles:
  131 calls, 24.53ms (0.19ms/call). Children: 22 calls, 3.87ms.
  Window discovery: 2.83ms.
- batched_minimal: 26.59ms total. Attribute multi: 20 calls,
  10.25ms (0.51ms/call for 5 attributes). Role+children multi:
  22 calls, 6.35ms. Description singles: 9 calls, 2.02ms.
  Discovery: 3.55ms.

So the hypothesis holds with a refinement: IPC round trips dominate,
but a batched call still costs ~0.5ms server-side, which is why one
big multi call per element (batched, 13.81ms) beats two smaller ones
(batched_minimal, 18.58ms) on the flat target, while minimal wins on
TextEdit's deeper tree where most elements are unmapped containers.

## Recommendation for desktop.py integration

1. **Adopt batched**: one `AXUIElementCopyMultipleAttributeValues`
   per element with all eight attributes. Identical output, 2.20x on
   the target, p95 roughly halved, small change. Handle placeholder
   values for missing attributes (NSNull/error) by type-checking, as
   in `ax_speed.py`.
2. **Cached refs** are the fastest single-window route (2.73x) but
   need an invalidation story (AXObserver / rebuild on window-set
   change); worth it only combined with the ring-buffer/observer
   design, not as a standalone cache.
3. **Parallel per-window** threads help when several app windows are
   on the display (1.63x at two windows); cheap to add once batched
   extraction is per-window shaped.
4. **Pruning** bought nothing over batched_minimal here and its
   equivalence is target-specific (real controls can have relevant
   children, e.g. menu items); do not adopt blindly.
5. Window discovery (~3ms) becomes the next fixed cost after
   batching; caching the CGWindowList/AX window set between
   extractions is the follow-up if sub-10ms extraction matters.

Run locally on a Mac: `uv run python experiments/ax-speed/ax_speed.py`
