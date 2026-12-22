# U2. SkyLight targeted event posting

Status: **MEASURED** — run https://github.com/ysk-agent/agent-desktop/actions/runs/51037863864 (macos-15-intel, macOS 15.8.3).

Measured: plain targeted posting failed on every transport (CGEventPostToPid, CGEventPostToPSN, SLEventPostToPid, SLEventPostToPSN - replicating the known FAIL), but **stamped** events landed with cursor unmoved on every transport, including plain public CGEventPostToPid. Stamping = integer fields 40=pid, 51=window id, 58=1, 91/92=window id, plus CGEventSetWindowLocation(window-local point). Focus/make-key records were not needed. Speculative SLPS record click failed. Symbols SLEventPostToPid / SLPSPostEventRecordTo / CGEventPostToPSN all exist on macOS 15 Intel. Interpretation: the missing piece was window addressing, not transport - a true background generic click exists via public API + undocumented event fields; no SkyLight private call is required. Field semantics are undocumented and may vary by macOS version; Chromium/Electron delivery untested.

## Question

Is there a private route (`SLEventPostToPid` or similar) that delivers
mouse events to a specific pid in the background on macOS 15 — the
button fires and the real cursor does not move — where plain
`CGEventPostToPid` does not? The negative baseline is verified
(`REPORT.md`, native smoke on macOS 15.8.3 / x86_64): `Actions.click`
via `CGEventPostToPid`, and `CGEventPostToPid` with clickState plus a
preceding mouse-move, both failed to reach an `NSButton` on the
1280×800 virtual display, while the HID tap landed.

## Method

1. **Symbol survey** (subprocess-isolated, so a `dlopen` crash is data,
   not the end of the run). For SkyLight, CoreGraphics,
   ApplicationServices, HIServices, Carbon, and CoreFoundation:
   file existence, `dlopen` result, and `dlsym` presence for candidate
   symbols (`SLEvent*`, `SLPS*`, `_SLPS*`, `CGEventPost*`,
   `CGEventSetWindowLocation`, `GetProcessForPID`, …), plus a
   cross-check of which library each candidate actually resolves in.
   `nm -gU` and `dyld_info -exports` are also run on the SkyLight and
   CoreGraphics binaries and filtered to the same name patterns.
   Caveat recorded in the script: on modern macOS most system binaries
   live in the dyld shared cache, so the on-disk file may be absent or
   a stub and `nm` may show nothing for symbols `dlsym` resolves.
   `dlsym` presence is the authoritative "callable from this process"
   answer; `nm`/`dyld_info` can only add unguessed names.
2. **Fresh target app per route.** Same placement pattern as
   `scripts/native_smoke.py`: 1280×800@60 `desktop.VirtualDesktop`
   (bounds asserted), `NSWindow` subclass overriding
   `constrainFrameRect:toScreen:` so the window can sit on the virtual
   display, one `NSButton` ("PressMe") whose centre is at
   display-local (300, 250). The target additionally reports its
   window number, polls key/active/click state to `state.json`, logs
   key/active transitions, and appends every mouse event its window
   receives (`sendEvent_`) to `events.jsonl` — so "event arrived but
   the button did not fire" is distinguishable from "never arrived".
   A fresh target per route matters: focus/make-key records mutate
   target state persistently and would contaminate later routes.
3. **Each attempt in its own subprocess**, built with `ctypes` (events
   created via `CGEventCreateMouseEvent` so the raw `CGEventRef` can
   be handed to private functions; no `CFRelease`, the child is
   short-lived). Sequence per attempt: mouse-moved, left-down,
   left-up at the button centre, clickState 1, pressure 1/0, 50 ms
   gaps. A missing symbol or failed call is a recorded FAIL with
   detail; a crash shows up as a non-zero child exit / missing JSON
   and the survey continues.
4. **Pass criterion per targeted route:** click count increased *and*
   cursor position (sampled before/after) moved by at most 2 px.
   Exit code is non-zero only on setup failure (virtual display,
   target spawn, or the HID positive control). All targeted routes
   failing exits 0: that is a valid, important negative.

### Why the matrix is transport × stamping, plus focus records

Background-input literature (mostly macOS 26/27, Apple Silicon — so
expectations, not guarantees for macOS 15 Intel) suggests plain
post-to-pid can fail for reasons other than the transport:

- `SLEventPostToPid` is reported to have the same caller-side shape as
  `CGEventPostToPid` but to travel an auth-signed SkyLight channel
  that bypasses `IOHIDPostEvent`; it was found by grepping SkyLight
  exports and is loaded via `dlopen`/`dlsym` against
  `/System/Library/PrivateFrameworks/SkyLight.framework`
  (cua-driver writeup).
- Events may need **window addressing**: integer fields 40 (target
  pid, public `kCGEventTargetUnixProcessID`), 51 (window id,
  undocumented), 58 (= 1), 91/92 (window under mouse / that can
  handle this event, public), stamped via
  `SLEventSetIntegerValueField` (the public setter's enum rejects
  undocumented fields in Swift; the C function takes a raw field id),
  plus a window-local location via `CGEventSetWindowLocation`.
  The script reads the fields back after stamping, because Quartz is
  reported to silently discard some fields on some event types.
- The target window may need to be AppKit-active/key without being
  raised: the yabai pattern posts `SLPSPostEventRecordTo` records to
  the target's PSN (from `GetProcessForPID`) — an activation record
  (`[0x04]=0xf8`, `[0x08]=0x0d`, `[0x8a]=0x01`, window id at `0x3c`)
  and a make-key pair (`[0x08]=0x01` then `0x02`, `[0x3a]=0x10`,
  `0x20..0x30` filled `0xff`, window id at `0x3c`), in a `0x100`
  zeroed buffer (some macOS versions read past the `0xf8` record
  while encoding). `_SLPSSetFrontProcessWithOptions` is surveyed but
  deliberately **not** called: it genuinely activates/raises, which
  defeats the background property being tested.
- `CGEventPostToPSN` is the deprecated predecessor of
  `CGEventPostToPid` (deprecated since 10.9 in favour of the pid
  form, still exported); tested plain and stamped.
- `SLPSPostEventRecordTo` alone is not a documented click route — the
  documented records are focus/make-key. One speculative route
  (`slps_record_click`) posts the make-key-shaped record with a real
  button-centre location (two doubles at `0x20`) to measure what it
  actually does; key/active transitions in the target log will show
  if it only made the window key.
- The Chromium "primer/decoy click" at (-1, -1) is **not** tested:
  the target is a plain `NSButton`, and the primer addresses a
  Chromium user-activation gate. A pass here therefore does not
  establish Chromium/Electron delivery, and a fail here is about
  AppKit delivery specifically.

Assumed signatures (flagged in the script, crash-isolated):
`SLEventPostToPid(pid_t, CGEventRef)`,
`SLEventPostToPSN(PSN*, CGEventRef)`,
`SLEventSetIntegerValueField(CGEventRef, uint32, int64)`,
`CGEventSetWindowLocation(CGEventRef, CGPoint)`,
`SLPSPostEventRecordTo(PSN*, uint8*) -> int32`,
`GetProcessForPID(pid_t, PSN*) -> int32`.
Return values of the post functions, if any, are ignored.
`CGEventSetWindowLocation` is given the window-local point
(200, 150); its coordinate space is a known ambiguity across macOS
versions and is one of the things a stamped-route failure would
leave open.

## Symbol survey expectations

| Symbol | Expected | Basis |
|---|---|---|
| `SLEventPostToPid` | present in SkyLight | cua-driver / osaurus / Peekaboo recipes |
| `SLEventPostToPSN` | maybe present in SkyLight | reported as the entry point `SLEventPostToPid` bottoms out in (macOS 26.4 crash report) |
| `SLEventSetIntegerValueField` | present in SkyLight | background-input recipes |
| `SLPSPostEventRecordTo` | present in SkyLight (possibly re-exported by CoreGraphics) | yabai / AltTab / Hammerspoon focus-without-raise |
| `_SLPSSetFrontProcessWithOptions` | present | yabai (surveyed only, not called) |
| `CGEventSetWindowLocation` | present (SkyLight or CoreGraphics) | background-input recipes |
| `CGEventPostToPid`, `CGEventPost`, `CGEventCreateMouseEvent`, field setters/getters, `CGWarpMouseCursorPosition` | present in CoreGraphics | public API, already used by the smoke |
| `CGEventPostToPSN` | present in CoreGraphics | deprecated but exported |
| `GetProcessForPID` | present in ApplicationServices/HIServices/Carbon | Process Manager, deprecated since 10.9, still functional per multiple users |
| `SLEventPost`, `SLEventCreateMouseEvent`, `SLSEventAuthenticationMessage` | unknown | surveyed so a surprise is recorded, not assumed |

## Checks

All PENDING CI. Each route prints PASS/FAIL with detail (attempt
JSON, target state before/after, mouse-event types received, cursor
before/after) and the run ends with a `SUMMARY` line.

| Check | What it establishes | Result |
|---|---|---|
| `symbol_survey` | which private symbols exist/callable on macOS 15 Intel | PENDING CI |
| `ax_trusted` | Accessibility trust on the runner (context) | PENDING CI |
| `virtual_display` | 1280×800 bounds asserted | PENDING CI |
| `cg_post_to_pid_plain` | control: replicates the known FAIL | PENDING CI |
| `cg_post_to_pid_stamped` | public transport + window addressing | PENDING CI |
| `cg_post_to_psn_plain` | deprecated PSN transport | PENDING CI |
| `cg_post_to_psn_stamped` | PSN transport + window addressing | PENDING CI |
| `sl_post_to_pid_plain` | SkyLight transport alone | PENDING CI |
| `sl_post_to_pid_stamped` | SkyLight transport + window addressing | PENDING CI |
| `sl_post_to_psn_plain` | SkyLight PSN transport alone | PENDING CI |
| `sl_post_to_psn_stamped` | SkyLight PSN transport + addressing | PENDING CI |
| `focus_records_then_cg_stamped` | yabai focus/make-key precondition + CG | PENDING CI |
| `focus_records_then_sl_stamped` | yabai focus/make-key precondition + SL | PENDING CI |
| `slps_record_click` | speculative event-record click | PENDING CI |
| `hid_tap_positive_control` | setup validity: known-landing route, cursor restored | PENDING CI |

Reading the outcome: the target's mouse-event log separates
"never arrived" from "arrived, button did not fire"; the field
readback separates "stamping was discarded" from "stamping stuck but
did not help"; key/active transitions show whether the focus records
did anything. If `cg_post_to_pid_stamped` passes, the earlier
negative was an addressing problem, not a transport problem, and no
private API is needed for AppKit targets. If only SkyLight routes
pass, the private dependency is real and must be runtime-probed with
a fallback. If only focus-record routes pass, background click
exists but mutates target key/active state, which has multi-agent
and focus-stealing implications to weigh. If everything targeted
fails while HID passes, that is the clean negative.

## Decision informed

Whether a true background generic click exists at all on macOS 15.
A passing targeted route becomes the candidate for
`Actions.click` integration (Wave 2, I1), with the exact recipe
(transport, stamping, focus precondition) this experiment isolates.
A clean negative cancels generic-click ambitions and pushes the
design to AX actions (U1) as the primary route with the HID tap
(U3) as fallback. Either way, the symbol survey fixes which private
symbols may be relied on — runtime-probed, fail-closed — on this OS
version, and the result is specific to an `NSButton` on a virtual
display: Chromium/Electron, canvas apps, and real-app windows
(U5) remain separate questions.

## Sources (public web, expectations only)

- cua-driver writeup, SkyLight `SLEventPostToPid`, yabai
  focus-without-raise, primer click:
  https://github.com/trycua/cua/blob/main/blog/inside-macos-window-internals.md
- Byte-level SkyLight sequence, 248-byte activation/make-key records,
  field 51: https://hypr.cat/blog/mac-agent-in-the-background/
- Window addressing recipe (fields 40/51/58/91/92,
  `CGEventSetWindowLocation`): https://www.bridge.surf/blog/macos-can-support-two-cursors-at-the-same-time
- yabai record layout as copied by AutoRaise:
  https://raw.githubusercontent.com/sbmpost/AutoRaise/master/AutoRaise.mm
- Record layout notes incl. 0x100 buffer for macOS 14.7.4+:
  https://git.apoena.dev/julien/cmd-tab/src/commit/ed82a7d1c1e8f44b223075bcdae7bca8f90b4f24/Sources/CmdTab/WindowServer.swift
- Field 51 required for pid-routed delivery, location-discarding
  report (macOS 26): https://github.com/openclaw/Peekaboo/pull/238
