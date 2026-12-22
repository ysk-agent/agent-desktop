# U4. Keyboard/type route — RESULT

Status: **MEASURED** — run https://github.com/ysk-agent/agent-desktop/actions/runs/51037863719 (macos-15-intel, macOS 15.8.3), 17/17 checks PASS.

Measured: keyboard CGEventPostToPid works unlike mouse - unicode ASCII, Japanese, down+up variant, and Return keycode 36 all landed exactly, including while the target app was NOT active/key (true background typing). AX set-value also worked focused and unfocused (text view and text field). HID typing went to the frontmost dummy app when target was background, as expected. Interpretation: Actions.type route stands as-is; no change needed. Non-BMP text remains untested (len() vs UTF-16 units).

## Question

Does keyboard `CGEventPostToPid` — unicode string via
`CGEventKeyboardSetUnicodeString` plus Return as keycode 36, exactly
as `actions.Actions.type` builds the events — reach a focused text
element, unlike mouse `CGEventPostToPid`, which does not reach an
NSButton (REPORT.md)? How do HID-tap posting and AX value setting
(`kAXValueAttribute`) compare, and does any route work while the
target app is not active (true background typing)?

The answer decides the `Actions.type` route (Wave 2 unit I2), which
may split from the click route.

## Method

- Virtual display 1280x800@60 via `desktop.VirtualDesktop`; bounds
  asserted `(1280, 800)`, never assumed.
- Target child app on the virtual display (window local (100, 100);
  `constrainFrameRect:toScreen:` override per `scripts/native_smoke.py`,
  accessory activation policy as in the smoke target) containing:
  - an `NSTextView` (primary; Return inserts `"\n"`, so Return is
    observable as exact content, unlike an `NSTextField` where Return
    ends editing), and
  - an `NSTextField` (secondary; the usual AX-value target).
- Both elements record their content to `state.json` on every change
  (delegate callback plus a 50 ms poll, so AX/programmatic changes
  that fire no delegate callback are still recorded — a PASS means
  "the content arrived", not "the delegate fired"). The state also
  records `isActive`, `isKeyWindow`, first-responder class/identity,
  and field-editor state; every route logs its pre-state.
- Clearing, focusing, and activating between routes go through a
  file command channel polled by the child, never through the routes
  under test. Content is cleared before each route and the exact
  recorded content is verified after it (poll up to 2.5 s; on match,
  a 0.4 s settle and re-read so a late duplicate insertion fails).
- Event construction mirrors `Actions.type`: unicode on a keyDown
  with keycode 0, no keyUp; Return as keycode 36 down+up. Route 1c
  adds a keyUp (carrying no unicode string) to isolate whether a
  keyUp is required, without risking a double insertion from the
  variant itself. Japanese text is BMP-only, so `len(text)` equals
  the UTF-16 unit count `CGEventKeyboardSetUnicodeString` expects.
- HID routes do not warp the cursor (keyboard events have no
  location); instead the target is arranged active/key/first
  responder first and that precondition is asserted and logged.
  Route 3c is the converse: HID while the target is in the
  background.
- Background routes (5a/5b/3c): a dummy app (regular activation
  policy, primary screen, own text field as first responder) takes
  activation/key; parent self-activation is the fallback. The check
  proceeds only once the target's recorded state shows
  `isActive=false` and `isKeyWindow=false`, after a clear+focus
  command that does not reactivate; if deactivation cannot be
  achieved, the check FAILs as infeasible rather than reporting a
  fake background result.
- AX elements are found by walking the target's AX tree. The text
  view is identified as the `AXTextArea` taller than 100 pt, because
  a focused text field's field editor also appears as an
  `AXTextArea` at field height; the full text-element inventory
  (role, bounds, value, `value_settable`) is printed for diagnosis.
- Each check prints PASS/FAIL with detail and the script continues
  past failures. Exit code is non-zero only on setup failure
  (virtual display, target spawn/ready, command channel); route
  FAILs are results, so the CI job stays green and the log is the
  deliverable.

## Results (PENDING CI)

| Check | Route | Expected exact content | Result |
|---|---|---|---|
| `setup_virtual_display` | 1280x800@60, bounds asserted | — | PENDING |
| `setup_target_ready` | spawn + command-channel ack | empty contents | PENDING |
| `initial_state_active_key_first_responder` | — | active, key, fr = text view | PENDING |
| `route1a_posttopid_unicode_ascii` | postToPid unicode, keyDown only | `"Hello123"` in text view | PENDING |
| `route1b_posttopid_unicode_japanese` | postToPid unicode | `"こんにちは世界"` in text view | PENDING |
| `route1c_posttopid_unicode_down_up` | postToPid unicode down+up | `"DownUp42"` in text view | PENDING |
| `route2_posttopid_return` | postToPid keycode 36 down+up | `"\n"` in text view | PENDING |
| `route3_hid_unicode_and_return` | HID tap, target active/key/fr | `"HID123\n"` in text view | PENDING |
| `route3b_hid_return_only` | HID tap Return | `"\n"` in text view | PENDING |
| `route4a_ax_set_value_textview_focused` | AX set `kAXValueAttribute` | `"AXView123"` in text view | PENDING |
| `route4b_ax_set_value_textfield_unfocused` | AX set, field not focused | `"AXField設定"` in text field | PENDING |
| `route4c_ax_set_value_textview_unfocused` | AX set, view not focused | `"AXUnfocused"` in text view | PENDING |
| `route5a_posttopid_unicode_background` | postToPid, target not active | `"BG背景123"` in text view | PENDING |
| `route5b_posttopid_return_background` | postToPid Return, not active | `"\n"` in text view | PENDING |
| `route3c_hid_while_target_background` | HID, target not active | target `""`; dummy receipt reported | PENDING |
| `final_reactivation` | reactivate + focus after dummy | active, key, fr = text view | PENDING |

CI run: _(fill in run URL, macOS version, and per-check detail —
pre-state, actual content, elapsed — after the first run)_

## How to read the outcome (decision mapping for `Actions.type`)

- **1a/1b/2 PASS and 5a/5b PASS**: keyboard postToPid is a true
  background route, unlike mouse. Keep `Actions.type` as-is; the
  type route splits from the click route.
- **1/2 PASS, 5 FAIL**: postToPid typing works only while the target
  is active/key. `Actions.type` needs an activation step (or the
  workspace model must keep the target app active); still no cursor
  contention, unlike HID click.
- **1a FAIL, 1c PASS**: the missing keyUp is the defect; fix
  `Actions.type` to post down+up.
- **1/2 FAIL, 3/3b PASS**: keyboard behaves like mouse — HID only,
  requiring target activation/key/first responder (3c should show
  the dummy receiving the text instead). Typing then contends with
  the user's foreground app, and multi-agent typing must serialize
  on activation.
- **4a/4b/4c PASS**: AX value setting is a focus-independent,
  cursor-free route for text elements that expose a settable value
  — but it replaces content wholesale (no insertion at cursor, no
  key events for apps that react to typing, e.g. search-as-you-type
  or Return-to-submit). Suitable as a set-value action, not a full
  `type` replacement; Return/submit still needs a key route or an
  AX action.
- **4b/4c vs 4a split**: tells whether AX set needs focus, per
  element type.
- **Japanese FAIL while ASCII PASS** (1b, or the Japanese half of
  5a): unicode-string delivery is ASCII-limited on this route;
  Japanese input would need AX set or another path. (IME composition
  is bypassed by unicode-string posting either way.)

## Caveats / risks

- One target app shape (AppKit `NSTextView`/`NSTextField`, accessory
  policy, virtual display). Real apps (Electron, web views, Java)
  may accept or reject these routes differently; a PASS here is
  necessary, not sufficient, for the general `Actions.type`.
- The recorder's 50 ms poll means PASS = content arrived, even if no
  delegate/`textDidChange` fired; `delegate_changes` in the log
  separates the two.
- Route 3 asserts the active/key/first-responder precondition rather
  than discovering it; if `initial_state_...` FAILs on CI (accessory
  app not becoming active/key), routes 1–3 pre-states in the log
  show what actually held, and 5/3c may be infeasible as designed.
- The dummy is a regular-policy app on the primary screen; the
  target is accessory-policy on the virtual display. "Background"
  here means not-active/not-key with first responder retained —
  the state an agent workspace window would be in while the user
  works elsewhere.
- AX identification relies on the height heuristic above; the
  printed inventory is the evidence if 4a–4c misidentify an element.
- Non-BMP text (emoji, surrogate pairs) is untested: `len(text)`
  would undercount UTF-16 units in `Actions.type` as written.

## Reproduce

```bash
uv run python experiments/type-route/type_route.py   # macOS only
```

CI: push or `workflow_dispatch` on `exp-type-route`
(`macos-15-intel`, 15 min timeout). The job is green unless setup
fails; read the per-check PASS/FAIL lines and the final `SUMMARY`.
