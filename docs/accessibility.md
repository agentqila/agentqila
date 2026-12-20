# Accessibility foundation (dashboard)

Branch `a11y-foundation`. Scope: shared components, tokens and pure helpers only. Pages are not rewritten; they inherit the
changes through the shared components, and the tiny-text debt in pages is measured and ratcheted (see Audit).

**Nothing here has been verified in a browser.** The environment that built it cannot run one. The automated checks cover
markup (aria attributes, ids that reference each other, landmark order), the cycling rules as pure functions, the stylesheet's
tokens and a computed contrast ratio of the token colours. They do not show that focus really moves, that the page looks right
at 200% zoom, or what a screen reader says. Do not call the UI accessible until the checklist at the end has been run.

## What is implemented

**Dialogs** (`components/ds/DialogLayer.jsx`, `ds/focusTrap.js`). Every modal is wrapped in `DialogLayer`:
- rendered into a host at the end of `<body>`; every other child of `<body>` gets `inert` and `aria-hidden="true"` while it is open,
  and gets its previous values back on close (stacked dialogs restore in order);
- Tab and Shift+Tab cycle inside it; focus that escapes is pulled back;
- Escape closes it (only the top dialog answers; `dismissible={false}` on `Modal` ignores Escape and backdrop clicks);
- body scroll is locked (counted, so stacked dialogs unlock once);
- initial focus: whatever is already focused inside (an autofocus field), else `[data-autofocus]`, else the first form field, else the
  first focusable that is not the close button, else the panel; on close focus returns to the element that had it;
- `Modal` labels the dialog by its title (`aria-labelledby`), describes it by the optional `description` prop, `aria-modal="true"`.
- Dialogs covered: `Modal` (used by `CreateDialog`, `ConfirmDialog`, `ContentActions` restored text, `IncidentExpect`, and the account
  pages Agents (review, caller secret), Gateways (edit, issued key), Tools (review)), the search palette (`PageSearch`), and the run
  debug drawer (`RunDebug`).
- `dismissible={false}` on `Modal` ignores Escape and a backdrop click only; the X Close button still closes it. That is intended for a step shown once (an issued key) where an accidental dismissal must not lose it but the user can still leave on purpose.
- Nested or out-of-order dialogs: one registry (`ds/inertRegistry.js`) counts holds per element and keeps the original `inert` / `aria-hidden` values, so any close order restores the page exactly; only the top dialog stays interactive.
- Escape: an element that handles it first (an open InfoTip, anything with `data-handles-escape`, an event already `defaultPrevented`) keeps it; the dialog stays open.
- Not covered: `AgentAnalytics.jsx` `ConfirmModal` (a page-local dialog; one-line adoption by `DialogLayer` later) and the inline
  `role="alertdialog"` confirm row in `Guide` (it is not modal; it sits in the page flow).

**Keyboard focus** (`styles/globals.css`). One `:focus-visible` ring (`--cc-focus`, 2px, offset 2px) on links, buttons, inputs, selects,
textareas, summaries, `[role=button|tab|link|menuitem|switch|checkbox|option]` and any `[tabindex]` element. It is `!important`, so
the 39 existing `focus:outline-none` utilities no longer hide it for keyboard users. The skip link and `<main>` are scripted-focus
targets with their own treatment.

**Reduced motion** (`styles/globals.css`, `ds/motion.js`). Under `prefers-reduced-motion: reduce` transitions and animations are cut to
~0 and `scroll-behavior` is `auto`; spinners and pulses stop (`.animate-spin` stays visible as a static glyph, since the element is not
hidden); the skeleton shimmer stops. `ds/motion.js` (`prefersReducedMotion`, `chartAnimation`, `scrollBehavior`) is for JavaScript:
`RunTimelineTab` smooth scroll uses it. Charts already pass `isAnimationActive={false}` in the shared components.

**Tokens** (`styles/globals.css :root`). Type: `--cc-text-body` 14px, `--cc-text-meta` 12px, `--cc-text-label` 11px (short uppercase
labels only), `--cc-mono`, `--cc-sans`, line heights; spacing `--cc-space-1..6`; surfaces `--cc-surface-0..3`, `--cc-border`,
`--cc-border-strong`; text `--cc-text`, `--cc-text-strong`, `--cc-text-muted` (gray-400: gray-500 on the page background is about 4.0:1,
under the 4.5:1 for normal text); data-trust status `--cc-status-{measured,estimated,partial,stale,unavailable,not-permitted}` and
`-bg`, with `.badge-*` chips. Helper classes `.cc-text-body|meta|label`, `.cc-mono`, `.cc-muted`. The status names are the contract
with the attention-p0 branch (`ds/status.js` is not touched here).

**Shared components changed**: StatTile, Collapsible, Guide, InfoTip, PageTabs, HubHeadline, DataTable, NeedsAttention, Alert,
StatusBadge, EstimatedBadge, the `.badge`, `.stat-card`, `.enterprise-table`, `.glass-card` styles. Smallest text is now 11px
(uppercase labels) or 12px (metadata); muted text is gray-400 and inactive control borders are stronger. Alert text is 14px.

**InfoTip** is a button that shows on hover and keyboard focus and pins open on click, tap and Enter/Space; Escape hides it however it was opened (and it stays hidden until pointer and focus have left, WCAG 1.4.13), as does a second click or a click
elsewhere (`ds/tipState.js`); `aria-expanded`, `aria-describedby` to the popover (text stays in the page), and no gap between icon and popover so the
pointer can move onto it. Explanations in it are therefore reachable on touch.

**Narrow screens** (`components/ds/NavFrame.jsx`). Below 768px the navigation column is behind a "Menu" button (`aria-expanded`,
`aria-controls`) and opens as a modal drawer (the same `DialogLayer`: page behind inert, Tab trapped, Close menu button); Escape / a link click / the backdrop close it and focus returns
to the button. Growing past 768px closes it. From 768px up the layout is unchanged. The drawer holds the same `<aside>`, so all nine consolidated entries
(Overview, Runs, Cost and savings, Safety, Quality, Incidents, Connect, Debug setup, Settings) stay reachable (asserted in
`ds/a11y.test.js`).

**Landmarks and skip link.** "Skip to main content" is the first focusable element of `AppShell` and `Layout`; it moves focus to
`<main id="main-content" tabindex="-1">` by script (no `#hash` written, so hash-routed tabs are not disturbed). Landmarks: `header`
(top bar), `aside > nav[aria-label="Main"]`, one `main`.

## Audit (ratchet)

`node dashboard/a11y/audit.mjs` lists, per file, the uses of 8-11px text (`text-[8px]`..`text-[11px]`, CSS `font-size: 8-11px`).
`--check` fails if any file's count grew or a new file has any (it runs inside `ds/a11y.test.js`); `--update` rewrites
`audit.json` after a clean-up and REFUSES (printing the files that grew) unless `--allow-growth` is passed for a reviewed exception. Baseline: 1107 uses in 163 files (1128 in 172 before this branch). Other branches that add small
text will fail the check on merge. Guidance for other branches: do not write `text-[8px]`..`text-[11px]`; use `cc-text-label` (11px, short uppercase labels only), `cc-text-meta` (12px, secondary metadata) or `cc-text-body` (14px), and `text-gray-400` (not 500/600) for muted text.

## Known gaps

- Pages still carry about 1100 tiny-text uses, most in `AgentRun`, `RunsHeatmap` and the run tabs; they are not edited here.
- Tables use mono at 14px for cell data (it was 13px); wide tables may scroll horizontally sooner. Check the tables listed below.
- The "Areas" strip in the sidebars is a `tablist` of links (`role="tab"` on `NavLink`); the pattern is questionable for screen
  readers and was not changed.
- The two `animate-spin` spinners (AgentRun) are rings with a transparent top arc, so under reduced motion they stay as a static open ring; both sit next to visible text and are decorative, no accessible name was added (page file, left alone).
- No page renders `Layout` inside `AppShell` (`Layout` is used only by the rollback `LegacyApp`), so there are no duplicate landmarks.
- Chart contents (recharts SVG) have no text alternative beyond the surrounding labels.
- Contrast was computed for token colours on the four surface tokens only, not for every ad-hoc Tailwind colour in pages.

## Manual checklist for the owner (run on the preview)

Keyboard only (unplug the mouse):
- [ ] Tab from the address bar: the first stop is "Skip to main content"; Enter moves focus into the page content.
- [ ] Every control on Overview, Runs, Cost, Safety shows a visible ring when focused; none is skipped or trapped.
- [ ] Open a dialog (Create key, Revoke, Review tool): focus is inside; Tab and Shift+Tab never reach the page behind; Escape closes;
      focus returns to the button that opened it. Repeat for the search (Ctrl+K) and the debug drawer.
- [ ] A dialog opened from a dialog: Escape closes only the top one.
- [ ] InfoTip (i): Tab to it, Enter opens, Escape closes; click opens on a touch device or touch emulation.
- [ ] Page tabs: arrow keys move, Enter/Space selects (unchanged behaviour; re-check).
Zoom and layout:
- [ ] 200% browser zoom and a 1280px-wide window at 200%: no clipped text, no horizontal scroll of the page; tables scroll inside their box.
- [ ] Below 768px width: the Menu button appears, the drawer lists all nine entries, closes on Escape and on a link, focus returns.
- [ ] Tile rows (Overview, Cost, Safety): labels, values and the lines below still align; nothing is cut off at 12px labels.
- [ ] Tables (Runs, Settings, Audit): headers at 11px uppercase, cells at 14px mono: no column is unreadably wide or cut.
Contrast (axe DevTools, Lighthouse or the browser's contrast picker):
- [ ] No contrast failures on Overview, Runs, Cost, Safety, a dialog open, an InfoTip open.
- [ ] Status chips (Measured, Estimated, Partial, Stale, Unavailable, Not permitted) legible and each carries its word.
Reduced motion:
- [ ] Set the OS "reduce motion" option: no sliding, fading or shimmering; spinners show a static glyph; run timeline jumps instead of scrolling smoothly.
Screen reader (NVDA or VoiceOver):
- [ ] Landmarks list: banner, navigation "Main", main. Skip link announced.
- [ ] A dialog announces its title (and description) on open; content behind is not reachable.
- [ ] An InfoTip button reads its label and, with its text, the explanation; expanded state announced.
- [ ] Alerts: errors and warnings announced at once (role alert), info and ok politely.
