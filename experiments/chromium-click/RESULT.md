# Chromium/Electron click delivery

CI: https://github.com/ysk-agent/agent-desktop/actions/runs/51057362984
(macos-15-intel, success). Earlier runs 51055394719 / 51056019833 /
51056785636 were measurement-setup iterations (omnibox mistaken for the
page input; Playwright Chrome-for-Testing binary name; event-counter
diagnostics) and are superseded by the run above.

Setup: Playwright Chrome for Testing 161.0.8219.4 (single sequential
download), Electron latest via pnpm + `node node_modules/electron/install.js`
(pnpm blocks its postinstall). Local `page.html`: a 760x260 button and a
text input; state `c=<clicks> d=<mousedown> u=<mouseup> m=<mousemove>
v=<input>` in document.title, read back via AX win title and CDP
`/json/list`. n=5 per route. Virtual display bounds (1920, 0, 1280, 800).

## Results

| target | tier1 stamped | tier2 AXPress (hit-test) | tier3 HID | direct AXPress (tree walk) | keyboard post-to-pid |
|---|---|---|---|---|---|
| Chromium, virtual display | **0/5** | 0/5 (fell through to HID) | **0/5** | **5/5** | OK (148ms) |
| Chromium, primary display (control) | **5/5** (obs. median 87ms) | 5/5 (77ms) | 5/5 (67ms) | 5/5 | OK (65ms) |
| Electron, virtual display | **0/5** | 0/5 (fell through to HID) | **0/5** | **5/5** | OK (139ms) |

Cursor never moved on tier1/tier2 (parked at (10,10) before/after).
Frontmost observations are weak evidence: NSWorkspace frontmost was
stale in this process (it kept reporting a dead pid), and Finder
activation did not reliably deactivate the browser, so background
isolation is **not** proven here. Keyboard landed while the browser
was reportedly not frontmost on primary/Electron runs.

## What actually happens on the virtual display

- Mouse events produce **zero** page events: `m=0`, and `d`/`u` only
  increment via AXPress. Stamped post-to-pid, HID tap, and a slow
  manual HID sequence (150ms gaps) all fail identically for Chromium
  and Electron on the virtual display, while all three land 5/5 on
  the primary display. So Chromium *does* accept the stamped route;
  the virtual display placement is what breaks mouse delivery.
- AX hit-testing at the button's global point (2370, 343) returns a
  **Finder "Recents" window** element (AXList -> AXWindow "Recents" ->
  AXApplication "Finder"), i.e. the point (450, 343) on the primary
  display. On the primary display the same hit-test returns
  AXButton "PressMe". This is why tier2 never fires on the virtual
  display: `_try_ax_press` hit-tests, gets a Finder element, pid
  mismatch, falls through to HID, which also misses.
- Coherent explanation: global points beyond the primary display's
  width are being mapped/clamped back onto the primary display for
  Chromium/Electron input and AX hit-testing, despite the window
  genuinely living on the virtual display (extraction, capture
  65,673-byte JPEG, and AX tree all see it there). Native AppKit
  targets accepted stamped/HID clicks on the virtual display
  (U2/U3, native smoke), so this is Chromium-family-specific input
  handling, not a broken display.
- Direct AXPress works everywhere: walking the app AX tree to the
  AXButton "PressMe" element (157-309 elements walked) and performing
  AXPress landed 5/5 on virtual Chromium, primary Chromium, and
  virtual Electron, `perform_err=0`, actions
  [AXPress, AXShowMenu, AXScrollToVisible].
- Keyboard `CGEventPostToPid` works on the virtual display for both
  Chromium and Electron.

## AX tree exposure

- Without `--force-renderer-accessibility`: page button/input are
  **not** exposed (12 KDL lines, browser chrome only).
- With the flag: button and input appear in extracted KDL with correct
  coordinates (Chromium btn (450,343), Electron btn (450,228)); the
  omnibox is also an `input` and precedes the page input, so element
  selection must not take the first input.

## Implication for three-tier ordering

For Chromium/Electron windows on the virtual display, the current
ordering is inverted in effect: tier1 and tier3 mouse routes cannot
land, and tier2 as implemented (hit-test) cannot find the element.
The working route is **AXPress by tree search** (role+title match
within the target pid's AX tree, using the label already in UI KDL).
Recommended: when the target window is Chromium/Electron-like (or
generally, before HID), try tree-search AXPress using the KDL element
label at/near the click point; keep stamped post-to-pid for native
apps and primary-display windows. Whether real Electron apps launch
with renderer accessibility enabled is app-dependent; without it, no
AX route exists and mouse routes fail on the virtual display, which
remains an open risk for arbitrary Electron apps.
