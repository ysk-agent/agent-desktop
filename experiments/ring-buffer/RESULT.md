# Ring-buffer experiment

CI: https://github.com/ysk-agent/agent-desktop/actions/runs/51054004763
(macos-15-intel, all 7 blocks PASS; two earlier runs fixed PyObjC API
shapes: bitmap buffer, `AXObserverCreate(pid, cb, None)`,
`objc.callbackFor` closure registration)

Idea (Yosuke): keep ~5 s in memory and slice, so capture/extract leave
the decision path. Target: 20-control mutable app on the 1280x800
virtual display; mutations via command file with monotonic ack
timestamps, so detection lags are measured against the applied moment.

## Frame ring (JPEG bytes, quality 0.65)

| paced | achieved | cost median | cost p95 | JPEG median | 5 s ring | duty |
|---:|---:|---:|---:|---:|---:|---:|
| 10 fps | 8.5 fps | 31.1 ms | 204.8 ms | 53,745 B | 2.26 MB | 31% |
| 20 fps | 15.4 fps | 25.1 ms | 183.2 ms | 53,745 B | 4.14 MB | 50% |
| 30 fps | 24.9 fps | 25.1 ms | 74.1 ms | 53,745 B | 6.72 MB | 75% |

Empty display JPEG median 19,505 B (capture median 26.1 ms).
Achieved fps falls short of pacing because of p95 capture spikes on
the shared Intel runner (median cost alone would allow ~40 fps);
absolute costs will differ on M1. Memory is a non-issue at any rate:
single-digit MB for 5 s.

Slice latency: latest frame 0.001 ms median, latest stable
(hash-equal to predecessor) 0.002 ms. Static consecutive frames are
byte-identical (hash equal), so hash-based settle detection works.

Diff costs: JPEG SHA-1 0.053 ms; downscale to 80x50 gray 3.03 ms;
mean-abs-diff on 80x50 0.67 ms (static MAD 0.000, label change
MAD 0.051). Hash is the right settle primitive; downscale diff only
if a magnitude is needed.

Change detection: label flip detected in the frame ring after
55.8 ms at 20 fps pacing (bounded by frame interval + capture cost).
Settle-after-change was not captured (capture thread stopped at
detection); static hash equality is the evidence settle detection
works, the lag number is unmeasured.

## AX snapshot ring (batched extract_ui_kdl)

| interval | cost median | cost p95 | KDL bytes | elems | 5 s ring | duty |
|---:|---:|---:|---:|---:|---:|---:|
| 100 ms | 22.4 ms | 33.3 ms | 895 B | 20 | 0.045 MB | 22% |
| 200 ms | 19.9 ms | 32.4 ms | 895 B | 20 | 0.022 MB | 10% |

Snapshot cost here (20-22 ms) is above the ax-speed run's 13.81 ms
batched median; runner variance. Slice latest AX 0.001 ms. KDL diff:
string equality ~0 ms, line-set diff 0.010 ms. Change detection by
100 ms polling: 26.5 ms lag in this run (phase luck; expected mean
~50 ms + extract).

## AXObserver invalidation

Works in CI. Registering value/title/destroyed/created/focus
notifications on just the app + window elements (2 elements; control
traversal found no children under the window in this app) was enough:
all four mutations fired exactly one `AXValueChanged` each.

| mutation | first notification latency |
|---|---:|
| text field value | 29.5 ms (first) |
| checkbox toggle | 2.4 ms |
| button title | 1.8 ms |
| label text | 2.7 ms |

Steady-state notification latency ~2-3 ms vs ~50 ms mean for 100 ms
polling. Incremental one-element re-read was not measured here
(no control refs collected); ax-speed cached_refs (11.13 ms vs
13.81 ms batched) bounds the gain of avoiding rediscovery.

## End-to-end slice

Both rings running in threads (frames 20 fps, AX 100 ms):
slice of (latest stable JPEG + latest AX KDL) median **0.024 ms**,
p95 0.067 ms. Frame age at slice median 24.5 ms, AX age 72.2 ms.
On-demand capture+extract in the same run: median 52.6 ms,
p95 207.6 ms. The ring removes ~50 ms median (and the whole p95
tail) from the decision path, at the price of bounded staleness
(frame <= ~50 ms, AX <= ~100 ms at these rates).

## Integration recommendation for desktop.py

1. Frame ring at 10-20 fps JPEG bytes + SHA-1 per frame; slice
   latest-stable for decisions, keep 5 s for before/after expect
   verification and barge-in context. Memory < 5 MB at 20 fps.
   Capture duty (25-31 ms/frame on Intel CI) is the real cost;
   consider ScreenCaptureKit or lower quality if M1 duty is high,
   and skip capture when hash-stable for a while (adaptive rate).
2. AX snapshot ring at 200 ms is nearly free (0.02 MB, ~10% duty);
   100 ms if AX age matters.
3. Add AXObserver on app elements as the invalidation trigger:
   on notification, refresh the AX snapshot immediately (and mark
   frame ring dirty) instead of relying on poll phase. ~2-3 ms
   latency makes the AX age bound ~extract cost, not poll interval.
4. Same ring shape for audio pre-speech (voice producer): the
   say-stt padding finding needs exactly this buffer.
