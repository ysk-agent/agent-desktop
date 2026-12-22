# U3: HID-tap click cost and contention

Status: **MEASURED** — run https://github.com/ysk-agent/agent-desktop/actions/runs/51037863681 (macos-15-intel, macOS 15.8.3), all 18 checks PASS.

Measured: no-warp HID probe landed 10/10 with cursor left at origin (synthetic event location alone suffices for NSButton - displacement zero by construction). Tight warp variant: posting median 1.772ms p95 3.527ms, landing median 5.097ms p95 8.051ms, displacement window = posting time, restore error 0.00px over 60 clicks, confirmed throughput 174.3 clicks/s, fire-and-forget alternating 40/40 at 137.1 clicks/s. Contention: warp-away between down/up still landed on A in 10/10 (button tracking), but an interleaved second-agent click between down/up made BOTH clicks miss in 10/10 - HID clicks must be serialized with a lock. Interpretation: HID fallback is cheap (~2ms cursor displacement, or zero with no-warp) but not concurrency-safe.

## Question

What does warp + HID post + restore cost in latency and
cursor-displacement window, and what breaks if the user (or another
agent) moves the mouse mid-click? (TASKS.md U3.)

## Verified inputs

From REPORT.md / native smoke on macos-15-intel:

- Virtual display 1280x800@60 via `desktop.VirtualDesktop`; bounds
  are asserted, never assumed.
- `CGEventPostToPid` mouse events do not land on an NSButton.
- HID tap (warp cursor, `CGEventPost(kCGHIDEventTap)`, restore)
  does land. The smoke used 100 ms settle after warp and 50 ms
  between down and up; whether those sleeps are necessary is part of
  what this experiment measures.
- The target window needs a `constrainFrameRect:toScreen:` override
  to sit on the virtual display (reused from
  `scripts/native_smoke.py`).

## Method

Script: `experiments/click-hid/click_hid.py`
Workflow: `.github/workflows/exp-click-hid.yml` (macos-15-intel,
push + workflow_dispatch, 15 min timeout).

Target app (child process): one window on the virtual display with
two NSButtons, A and B. Button centres are computed in the target
from actual window/button geometry (`convertRect:toView:`) and
asserted inside the virtual-display bounds by the parent, so title-bar
height is not assumed. The target records action counts in
`state.json` (atomic replace) and emits JSON lines on stdout
(`ready` / `action` / `mouse`) with `time.monotonic` timestamps. A
local event monitor (`addLocalMonitorForEventsMatchingMask`) records
left down/dragged/up locations as delivered to the app, which is what
lets a contention trial be classified as landed, drag-out miss, or
wrong button rather than only counted.

Cursor origin is set to a known point, (200, 200) on the primary
display, and verified before measuring; "displacement" and "restore
accuracy" are relative to that origin. The away point for contention
is inside the target window but on no button, so an up event there is
unambiguously delivered to the target app.

Checks, in order (each prints PASS/FAIL with measured numbers; the
script continues past failures; exit is non-zero only on setup
failure — virtual display, target ready/geometry, origin warp):

1. **Probes** (5 confirmed clicks each, wait up to 0.5 s per landing):
   - `probe_hid_no_warp`: HID down/up posted at the button with the
     cursor left at origin (10 clicks). If this lands, synthetic
     event location alone suffices and displacement is zero — the
     contention question largely dissolves.
   - `probe_tight_warp`: warp + down + up + restore, no sleeps.
   - Only if tight lands <4/5: settle escalation — 5 ms/5 ms,
     20 ms/20 ms, then the smoke's 100 ms/50 ms (warp settle /
     down-up gap) — stopping at the first variant landing >=4/5.
     This finds the minimum settle the window server needs, if any
     (e.g. post-warp event suppression).
2. **Main loop**: 60 confirmed clicks on A with the chosen variant
   (tight if it works, else smallest working settle).
   - `posting_latency`: warp+down+up+restore itself, including event
     creation, median/p95/max; sub-timings for warp, down post, up
     post, restore. PASS budget: median <= 10 ms.
   - `landing_latency`: posting start -> button-action timestamp in
     the target (monotonic clocks are system-wide on macOS; the
     ready-line parent/target clock offset is printed as a sanity
     check, and parent receive time is reported alongside).
     PASS budget: p95 <= 100 ms, no negative latencies.
   - `main_landing_rate`: PASS at >=57/60 landed; confirmed
     throughput (clicks/s including landing waits) reported.
   - `cursor_displacement_window`: warp-to-restore duration per
     click (how long the cursor is away from origin).
     PASS budget: median <= 10 ms.
   - `restore_accuracy`: distance from origin read immediately after
     restore. PASS at max <= 2 px.
3. **Sampler**: a thread polling `CGEventGetLocation`
   (`CGEventCreate(None)` per sample, 50 us sleep) records cursor
   position.
   - `sampler_control`: a deliberately slowed 50 ms warp must be
     seen as displacement (>5 px from origin), validating that a
     near-zero away-fraction during real clicks means the window is
     short, not that the sampler is blind. Sample period median is
     reported, since it bounds what the sampler can resolve.
   - `sampler_during_rapid`: 20 rapid alternating A/B clicks under
     the sampler; away-sample fraction, longest away run, max
     distance. Note the sampler thread contends for the GIL, so this
     phase measures displacement, not clean throughput.
4. **Contention** (10 trials each; 30 ms between phases for
   determinism; PASS = conclusive, i.e. >=9/10 trials share one
   classification — the outcome itself is the finding, not a
   pass/fail):
   - `contention_warp_away_up_away`: down on A, warp away, up posted
     at the away point. Simulates the user moving the mouse
     mid-click, where the real up event would carry the new
     location. Landed / drag-out miss / wrong button?
   - `contention_warp_away_up_at_button`: down on A, warp away, up
     still posted at A's location. Tests whether synthetic event
     location overrides actual cursor position.
   - `contention_warp_away_and_back`: down on A, warp away, warp
     back, up on A. User jiggle that returns before release.
   - `contention_interleaved_other_agent`: down on A, then a second
     agent warps to B and clicks it, then up on A. Do A, B, both, or
     neither land? This is the multi-agent serialization question in
     miniature.
5. **Rapid alternating throughput**: 40 back-to-back A/B clicks, no
   landing waits, no sampler; fire-and-forget clicks/s from posting
   elapsed, landed fraction after a 2 s settle (PASS >=95%), final
   A/B split. Compared against confirmed throughput from the main
   loop, this separates posting cost from landing confirmation cost.
6. `state_file_crosscheck`: `state.json` counts match the stdout
   action stream.

## Results (PENDING CI)

| Check | Result | Measured |
|---|---|---|
| setup (display/target/origin) | PENDING | — |
| probe_hid_no_warp (landed /10) | PENDING | — |
| probe_tight_warp (landed /5) | PENDING | — |
| settle escalation (if needed) | PENDING | — |
| main_landing_rate (/60, confirmed clicks/s) | PENDING | — |
| posting_latency median/p95/max | PENDING | — |
| landing_latency median/p95/max | PENDING | — |
| cursor_displacement_window median/p95/max | PENDING | — |
| restore_accuracy max px | PENDING | — |
| sampler_control / sampler_during_rapid | PENDING | — |
| contention_warp_away_up_away | PENDING | — |
| contention_warp_away_up_at_button | PENDING | — |
| contention_warp_away_and_back | PENDING | — |
| contention_interleaved_other_agent | PENDING | — |
| rapid_alternating_throughput | PENDING | — |

## Decision informed

Whether the HID fallback is acceptable as the generic-click route in
`Actions.click`, and how multi-agent use must serialize. Reading the
results:

- If `probe_hid_no_warp` lands: HID posting without warp is a
  near-background generic click (cursor never moves); prefer it over
  warp+restore, and contention reduces to event interleaving only.
- If tight warp lands with median displacement in the low
  milliseconds and restore error ~0: warp+restore is cheap enough as
  a fallback; the user-visible cost is a brief cursor flicker, and
  the main risk is mid-click interference (below).
- If tight fails and a settle is required: the displacement window
  is at least the settle time, which is the real cost to weigh
  against AXPress (U1) / SkyLight (U2); the escalation ladder gives
  the minimum.
- Contention outcomes decide serialization: if warp-away turns the
  click into a drag-out miss, a click must hold an exclusive
  cursor lock from warp to restore and a user move mid-click loses
  the click (retry/verify via `expect` becomes mandatory). If the
  interleaved other-agent click breaks A or B, simultaneous
  multi-agent HID clicking is unsafe at any granularity finer than
  a whole click, confirming the TASKS.md exclusion. If clicks land
  despite interference, serialization can be looser, but the
  wrong-button outcome, if seen, is disqualifying for unlocked use.
- Throughput numbers (fire-and-forget vs confirmed) bound how many
  verified clicks per second an agent loop can sustain, which feeds
  prefill/verification pacing alongside U6.

## Risks / caveats

- CI runner only: no human hand on the mouse, so contention is
  simulated by warps, not real HID movement; a real mouse generates
  moved/dragged event streams a warp may not reproduce exactly.
  Dragged-event counts in each trial show how much of that stream
  the simulation produced.
- NSButton tracking semantics may not generalize to other controls
  (web views, custom views); U1 covers role coverage for AXPress.
- Landing latency relies on cross-process `time.monotonic`
  comparability; the printed ready-line clock offset and the
  parent-receive series bound that assumption. A late landing after
  the 0.5 s wait could be attributed to the next click; with p95
  expected far below 0.5 s this should not occur, and any negative
  or outlier latency would show it.
- The sampler's own polling (event creation per sample, GIL) can
  inflate the rapid phase it observes; posting latency is therefore
  measured without the sampler, and the sampler phase is read only
  for displacement.
- First click after target launch / activation may behave
  differently (window activation click); probes run before the main
  loop, so any such effect lands in probe numbers, not the main
  statistics.
