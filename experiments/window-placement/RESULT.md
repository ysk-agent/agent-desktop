# U5: Real-app window placement (TextEdit onto the virtual display)

Status: **MEASURED** — runs https://github.com/ysk-agent/agent-desktop/actions/runs/51037863556 (setup failure: TextEdit pid detection via stale NSWorkspace snapshot; fixed with pgrep/window-list fallback) and https://github.com/ysk-agent/agent-desktop/actions/runs/51038351970 (macos-15-intel, macOS 15.8.3).

Measured: AX set kAXPositionAttribute moved TextEdit from (213,75,661,433) to exactly (2020,100) on the virtual display, no snap-back at +0.2s/+1.0s; AX size+position (800x600) also exact; AX incremental stepping and AppleScript System Events also placed it. AppleScript TextEdit `set bounds` timed out (Automation permission). After placement, extract_ui_kdl saw the TextEdit window with elements, and capture changed from 19,509 to 62,842 bytes. Interpretation: real apps can be placed with plain AX position setting; I3 helper is straightforward.

## Question

Can a real app's window (TextEdit) be moved onto the 1280x800 virtual
display, given that our own `NSWindow` in the native smoke target was
frame-constrained to the primary screen unless
`constrainFrameRect:toScreen:` was overridden — an override real apps do
not offer? If it can, does `extract_ui_kdl` then see the window and its
elements, and does `capture_jpeg_b64` show it?

Decision informed (TASKS.md U5 / Wave 2 I3): how agent workspaces get
real apps onto the display. A negative result changes the whole usage
model, so exact final bounds matter more than a bare pass/fail.

## Verified inputs (from native verification, REPORT.md)

- Virtual display 1280x800@60 via `desktop.VirtualDesktop` (descriptor
  queue set); bounds asserted, origin was (1920, 0) on CI.
- Own `NSWindow`: requested x=2020, constrained to x=900 on the primary
  screen until `constrainFrameRect:toScreen:` was overridden.
- CI runner: `AXIsProcessTrusted=True`,
  `CGPreflightScreenCaptureAccess=True` (macOS 15.8.3 / x86_64).
- Empty-display JPEG capture was 19,514 bytes in the smoke run.

## Method (`window_placement.py`)

1. Create the virtual display (assert 1280x800; record main-display
   bounds and `NSScreen` frames). Capture the empty display
   (bytes / SHA-256 prefix / unique byte values) as the baseline.
2. Launch TextEdit with a temp text file via `open -a TextEdit <file>`
   (unique marker filename so the AX window is identifiable), find its
   pid via `NSWorkspace` (`com.apple.TextEdit`) and its AX window;
   record initial AX bounds and `CGWindowList` bounds. No AppleScript
   is used before routes 3–4, so their Automation-permission state is
   untouched until they run.
3. Record whether `kAXPositionAttribute` / `kAXSizeAttribute` are
   settable; set the window main/focused via AX.
4. Attempt each placement route toward target position
   `virtual_origin + (100, 100)` (size 800x600 where a route sets size),
   sampling AX + `CGWindowList` bounds at +0.2 s and +1.0 s after each
   attempt to catch snap-back. Between routes, reset the window to its
   initial position via AX and record the reset result, so each route's
   outcome is attributable to that route; every route's starting bounds
   are printed, so a failed reset (window stuck on the virtual display)
   is visible rather than silently confounding attribution.

   | Route | Mechanism | Why it might differ |
   |---|---|---|
   | 1. AX position | `AXUIElementSetAttributeValue(kAXPositionAttribute)` | Direct AX-server geometry set on another process's window |
   | 2. AX position+size | Size then position, back-to-back, no settle between | A frame set as a unit may be constrained differently from a pure move; also guarantees the window fits the 1280x800 display |
   | 3. AppleScript, TextEdit `set bounds` | App-side scripting (`first window whose name contains <marker>`, fallback `front window`) | Goes through the app's own `NSWindow` frame-setting path, i.e. the `constrainFrameRect:toScreen:` behaviour seen in the smoke target; may need Automation (TCC) permission for TextEdit — error -1743 is reported as such |
   | 4. AppleScript, System Events `set position` | Another process driving the AX server | Same underlying AX set as route 1 but issued by System Events; may need Automation permission for System Events on top of Accessibility |
   | 5. AX incremental stepping | 10 interpolated AX position sets, 0.15 s apart | Tests whether crossing the display boundary gradually switches the window's screen association, where a single jump is constrained back to the primary screen |

5. Re-apply the best route (placed, else closest to target) so the
   window is left in its best achievable position, then:
   - `extract_ui_kdl(vd.bounds)` — does it contain the TextEdit pid /
     marker title, and which `win` lines? (Note: extraction filters on
     the window *centre* being inside the virtual bounds, both in its
     `CGWindowList` pid discovery and its AX window check, so a window
     straddling the edge with its centre outside is invisible to
     extraction even if partly on the display; the script prints the
     centre-inside flag next to the result to separate that filter
     effect from a true placement failure.)
   - `capture_jpeg_b64` again (twice, for stability) vs the empty
     baseline: bytes, byte delta, hash change. Interpret together with
     the final bounds — a hash change with the window off-display would
     be unrelated screen change, not placement.
6. Cleanup in a `finally` block even on failure: `NSRunningApplication`
   terminate, then force-terminate, then SIGTERM/SIGKILL; temp dir
   removed. The pre-existing-TextEdit pid (if any) is recorded, since
   cleanup quits TextEdit outright — acceptable on a fresh CI runner,
   worth noting on a real Mac.

Each check prints `PASS`/`FAIL` with detail and the script continues
past failures; it prints `ROUTE_SUMMARY`, `FINAL_BOUNDS`, and `SUMMARY`,
and exits non-zero only if virtual-display creation fails. A route
check passes only if the settled bounds are within 10 px of the target
with the window centre inside the virtual display; otherwise it fails
with the exact start/final bounds in the message.

Workflow: `.github/workflows/exp-window-placement.yml`, following
`native-verify.yml` (`macos-15-intel`, push + `workflow_dispatch`,
timeout 15, checkout / setup-uv / `uv sync`). The unit-test step is
omitted so this workflow's signal is purely whether the experiment ran;
a placement failure is a valid result and keeps the job green.

## Results

PENDING CI — fill from the first run's log (link the run here).

| Check | Result | Detail (bounds / bytes / errors) |
|---|---|---|
| ax_trusted | PENDING | |
| screen_capture_access | PENDING | |
| virtual_display | PENDING | bounds / origin |
| capture_empty_display | PENDING | bytes / hash |
| textedit_launch_initial_window | PENDING | pid / title / initial bounds |
| ax_position_size_settable | PENDING | settable flags / main+focused errors |
| route1_ax_position | PENDING | start → final bounds, AX error |
| route2_ax_position_size | PENDING | start → final bounds, AX errors |
| route3_applescript_textedit_bounds | PENDING | start → final, osascript rc/stderr |
| route4_applescript_system_events | PENDING | start → final, osascript rc/stderr |
| route5_ax_incremental | PENDING | start → final, per-step trail |
| best_attempt_reapply | PENDING | best route / final bounds |
| extract_ui_kdl_after_best_attempt | PENDING | saw pid/marker, `win` lines |
| capture_after_best_attempt | PENDING | bytes vs empty, hash change |
| cleanup_textedit | PENDING | termination steps |

## How to read the outcome

- **Route 1 or 2 places the window:** I3 is a small helper in
  `desktop.py` (AX geometry set + settle/verify); real apps can be
  pulled onto the display on demand. Prefer route 2's form if route 1
  leaves an oversized window overflowing the display.
- **Only route 5 (stepping) works:** the helper must walk the window
  across the boundary; record the step count/pace that worked and
  whether the reset direction also needs stepping.
- **Only an AppleScript route works:** placement depends on Automation
  (TCC) permission per target app (route 3) or for System Events
  (route 4) — a per-app consent cost on a real Mac that CI may not
  reproduce, since the runner's permission state is pre-granted for
  Accessibility/screen capture and unknown for Automation. Check the
  recorded stderr for -1743 before concluding the route is unusable.
- **No route places it (snap-back to primary, exact bounds recorded):**
  the usage model changes — options to evaluate next would include
  making the virtual display the main display / rearranging display
  origins so new windows open on it, launching apps in a way that
  targets the display, or restricting agent workspaces to windows the
  agent itself creates. Do not build I3 on an assumed route.
- **Placed but extraction/capture miss it:** placement is solved and
  the defect is downstream — check the centre-inside filter in
  `extract_ui_kdl` and whether capture is of the right display id,
  using the printed final bounds and byte counts to separate the two.

## Risks and caveats

- **Untested on macOS:** written on the Linux VM; only `py_compile`
  verified locally. PyObjC shapes for `AXValueCreate` /
  `AXUIElementSetAttributeValue` / `AXUIElementIsAttributeSettable`
  are handled defensively (alternative argument/return shapes, raw
  values printed), but a first CI run may still surface an API-shape
  failure — that would appear as a route FAIL with the exception in
  the detail, distinguishable from a genuine snap-back by the
  recorded bounds trail.
- **TextEdit state on the runner:** window restoration or an iCloud
  document picker could add windows or delay the marker window; the
  script polls up to 20 s, prefers the marker-titled window, and
  falls back to the largest AX window, recording the title it used.
- **Automation TCC on CI vs real Mac:** `osascript` may succeed on the
  runner without the consent prompt a real Mac would show (or fail
  with -1743 where a consented real Mac would succeed). Either way
  the rc/stderr are recorded verbatim; do not generalise the
  AppleScript routes' availability from CI alone.
- **Snap-back timing:** bounds are sampled at +0.2 s and +1.0 s; a
  slower constraint (e.g. on next activation) would be missed. The
  reset between routes partially covers this, since each route's
  starting bounds are re-recorded.
- **Coordinate systems:** AX position, `CGWindowList` bounds, and
  AppleScript bounds/position are all global top-left-origin display
  coordinates, so the target is directly comparable across routes;
  `NSScreen` frames printed at display creation are Cocoa bottom-left
  and are context only.
- **Cleanup quits TextEdit outright**, including a pre-existing
  instance if one was running (recorded in the launch detail). Fine
  on CI; do not run as-is on a Mac with unsaved TextEdit documents.
