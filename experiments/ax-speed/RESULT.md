# AX extraction speedups — RESULT

Status: **PENDING** — first CI run in flight.

Baseline (U6, `experiments/perf/RESULT.md`): extract empty 2.93ms,
20-control target 45.65ms, TextEdit 62.36ms median on macos-15-intel.
Hypothesis: per-element, per-attribute AX IPC round trips dominate.

Variants (`ax_speed.py`, separate workflow `exp-ax-speed.yml`,
macos-15-intel): baseline / batched
(`AXUIElementCopyMultipleAttributeValues` per element) /
batched_minimal (role+children first, emitted attributes only for
mapped roles) / pruning (no descent into mapped controls, depth cap
6) / cached_refs (tree built once, attributes re-read) /
parallel_windows (two target windows, per-window threads). Every
variant's KDL is diffed against baseline; interleaved round-robin
timing, n=40 (TextEdit n=30), median/p95/max.

Run locally on a Mac: `uv run python experiments/ax-speed/ax_speed.py`
