# U1: AXPress click route

Status: **MEASURED** — run https://github.com/ysk-agent/agent-desktop/actions/runs/51037863601 (macos-15-intel, macOS 15.8.3), SUMMARY 13/15.

Measured: AXPress landed (err=0, cursor unmoved at (10,10)) for push button, checkbox (state 0->1), link-style button, true AXLink in NSTextView, tab (AXRadioButton TabB), popup AXShowMenu + AXPress on menu items PopB then PopC. Failures: `parent_takes_frontmost` (target stayed frontmost, so presses were NOT background-isolated - background delivery remains unproven by this run) and segmented control (exposed only as AXRadioGroup with no SegB child and no actions; AXPress err=-25206). Interpretation: AXPress is a viable primary route for standard controls; segmented controls need the stamped-event or HID route; a background-isolated retest is still owed.

## Question

Does `AXUIElementPerformAction(kAXPressAction)` on an AX-found element
land in the background (no real-cursor movement), and which roles
support it — button, link, checkbox, menu, tab?

Context: `CGEventPostToPid` mouse events were verified NOT to reach an
`NSButton` on macOS 15 / Intel, while HID-tap posting lands but moves
the real cursor (REPORT.md). AX actions are the candidate route that is
truly background, if they land.

## Method

`axpress_click.py` (run by `.github/workflows/exp-click-axpress.yml`):

1. Create the 1280x800@60 virtual display via `desktop.VirtualDesktop`
   and assert `bounds[2:] == (1280, 800)` (never assumed).
2. Spawn a target AppKit app on the virtual display, reusing the
   `scripts/native_smoke.py` pattern including the
   `constrainFrameRect:toScreen:` override that keeps the window on the
   virtual display. Controls:
   - push button `PressMe` (AXButton expected)
   - switch-style `NSButton` checkbox `CheckMe` (AXCheckBox expected)
   - link-style borderless underlined button `LinkMe` (AXButton
     expected — AppKit does not report AXLink for a button)
   - non-editable `NSTextView` with a link attribute `TextLinkMe`
     (attempt at a true AXLink element; delegate records the click and
     suppresses URL opening)
   - `NSSegmentedControl` `SegA/SegB/SegC` (AXRadioGroup +
     AXRadioButton children expected)
   - `NSTabView` `TabA/TabB` (AXTabGroup expected)
   - `NSPopUpButton` `PopA/PopB/PopC` (AXPopUpButton; AXMenuItem once
     opened), tested last because an open menu is modal-ish in the
     target and could interfere with other controls if dismissal fails
3. The target appends every activation/state change as a JSON line to
   a state file; landing is verified by a new matching line, never by
   the AX call's return code alone.
4. The parent traverses the AX tree (window-rooted; app-wide with the
   menu-bar subtree pruned when looking for popup menu items), prints
   an inventory with each element's role/title/value and action names
   (`AXUIElementCopyActionNames`), finds each control by role/title,
   and performs `kAXPressAction` — plus `kAXShowMenuAction` to open the
   popup, then `kAXPressAction` on the menu item, and a second popup
   cycle opened via `kAXPressAction` itself. If segmented/tab children
   are not exposed, it falls back to `kAXIncrementAction` on the group
   element and says so in the check detail. Actions run on a daemon
   thread with a 5 s guard so a blocking menu-open cannot hang the run;
   `blocked=True` in a detail line records that case.
5. Background discrimination: the push button is pressed while the
   target is frontmost (as launched). The parent then activates itself
   (`parent_takes_frontmost` check) and every remaining control is
   pressed with the target no longer frontmost; each check detail
   records the frontmost pid at press time. If parent activation fails
   to take frontmost, that check FAILs and later presses still run, but
   they are not background-isolated — interpret them accordingly.
6. The real cursor location (`CGEventGetLocation`) is recorded
   before/after every action and overall (`cursor_unmoved` check).
   Nothing in the script warps the cursor or posts mouse events.
7. Every check prints PASS/FAIL with detail and the script continues
   past failures. Exit code is non-zero only on setup failure (virtual
   display or target creation), so a green workflow does not by itself
   mean AXPress landed — read the SUMMARY line and per-check details.

## Checks

All rows PENDING CI until the coordinator records the run.

| Check | What it measures | Result |
|---|---|---|
| `ax_trusted` | `AXIsProcessTrusted` on the runner | PENDING CI |
| `virtual_display` | 1280x800 bounds asserted, active/online | PENDING CI |
| `target_ready` | target app up on virtual display, initial state | PENDING CI |
| `ax_inventory` | AX tree contents: roles/titles/action names per element | PENDING CI |
| `axpress_push_button` | AXPress on AXButton lands (target frontmost, baseline) | PENDING CI |
| `parent_takes_frontmost` | parent activation removes target frontmost status | PENDING CI |
| `axpress_checkbox` | AXPress on AXCheckBox toggles state to 1 (background) | PENDING CI |
| `axpress_link_button` | AXPress on link-style button lands (background) | PENDING CI |
| `axpress_text_link_axlink` | AXLink element exists and AXPress lands (background) | PENDING CI |
| `axpress_segmented_segb` | AXPress on SegB child (or AXIncrement fallback) selects index 1 | PENDING CI |
| `axpress_tab_tabb` | AXPress on TabB child (or AXIncrement fallback) selects TabB | PENDING CI |
| `popup_axshowmenu_opens_menu` | AXShowMenu on AXPopUpButton opens menu (items visible in AX) | PENDING CI |
| `axpress_popup_menu_item_popb` | AXPress on AXMenuItem PopB selects it | PENDING CI |
| `axpress_popup_opens_menu_then_popc` | AXPress on the popup itself opens menu; PopC press selects it | PENDING CI |
| `cursor_unmoved` | real cursor identical at start and end | PENDING CI |

Coordinator: record the workflow run URL, macOS version, the SUMMARY
line, and per-check details (especially each element's action list and
`err`/`blocked`/`frontmost_pid` values) here. A negative result per
role is a valid outcome — record it, do not hide it.

## Decision it informs

Primary click route for `Actions.click` (Wave 2 unit I1):

- If AXPress lands across roles in the background with the cursor
  unmoved, `Actions.click` should resolve the KDL element id to its AX
  element and press it, reserving HID-tap warp+post+restore (U3) for
  elements with no AX action (canvas/custom-drawn UI) — subject to
  U2's SkyLight result.
- If AXPress lands only for some roles (e.g. button/checkbox but not
  link/tab/menu), the click route becomes role-dependent: AXPress where
  supported, HID fallback elsewhere, and the UI KDL extraction may need
  to carry each element's action names so the model/agent knows which
  route applies.
- If AXPress does not land at all, generic background clicking depends
  on U2 (SkyLight targeted posting); a negative there too pushes the
  design to HID fallback with its cursor-contention costs (U3).

## Known limitations of this experiment

- One synthetic AppKit target: real apps (browsers especially) may
  expose different roles/actions; a true browser AXLink is not tested
  here — the NSTextView link is the closest AppKit analogue, and it may
  not expose AXLink at all (that itself is a recorded result).
- The target is launched activated, like the smoke target; background
  isolation rests on the parent successfully taking frontmost
  afterwards (see `parent_takes_frontmost`).
- CI runner only (macos-15-intel, no human at the cursor): cursor
  stillness proves this script does not move it, not that AXPress is
  contention-free against a real user on the M1 (Wave 3 F2).
