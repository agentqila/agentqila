# build-ia: steps 0 and 1 of the page-consolidation plan

Plan: `docs/superpowers/plans/2026-11-06-page-consolidation.md`. No page moved and the nav is unchanged.

## Step 0: harvest and ledger
- `dashboard/scripts/ia-harvest.mjs` writes `baseline.json` (58 routed pages): testids, testid patterns, headings, titles,
  button labels, links, text lines and PageWhy text. It is a STATIC harvest of the sources (routes from `App.jsx`, imports
  followed, shared shell files recorded once); it does not render. Re-run it only on purpose (`node dashboard/scripts/ia-harvest.mjs`).
- `ia-ledger.json`: the plan's 39 rows (`must` elements) and, per baseline page, row, planned `to` and current `at`.
  A step that moves a page edits that page's `at` to the new route; the check then requires every baseline element there.
- `node dashboard/scripts/ia-ledger.mjs` fails on a missing entry, a dropped destination, or any lost element.
  `dashboard/src/ds/iaLedger.test.js` proves it fails when a testid, heading, button, PageWhy or route disappears.

## Step 1: plumbing
- `dashboard/src/ds/routeAliases.js`: `ROUTE_ALIASES` (23 old paths), `resolveAlias(path, search, hash)` with `/w/:ws`
  variants. Decision: the old URL's hash wins; the table's hash (`/insights` -> `/#suggestions`) applies only when there was none.
  Not wired into the router yet (a redirect to a tab that does not exist would break the old page): step 2+ wires each alias
  when its target exists. `/runs/topology` must be registered before `runs/:runId`.
- `dashboard/src/ds/pageTabs.js` + `components/ds/PageTabs.jsx`: tab bar that mounts a page UNCHANGED as the body of the open
  tab (only the open tab is mounted); per-tab capability ids hide the tab, an excluded tab URL shows the existing
  "Excluded by policy" notice, `adminOnly` tabs are omitted for non-admins, `orgWide` tabs are disabled for a limited
  principal with the nav's reason; URL sync by path, hash or query. Test ids are `pagetab-<id>` (not `tab-<id>`, which Guard uses).
- Page-view counter (plan section 9; no capability id is named in the plan, so none was added):
  - Rust: `crates/cc-analytics/src/pageviews.rs` (route-pattern validation, off writes nothing, 90-day cutoff, window sum, CSV),
    bound in `crates/cc-python/src/analytics.rs` as `page_views_*` (additive; CORE_API not bumped).
  - Python: `page_views.py` (SQL and rate limit only), routes `POST /api/usage/page` (read), `GET /api/usage/settings` (read),
    `PUT /api/usage/settings` (config, audited), `GET /api/usage/pages?days=&format=csv` (config = admin).
  - Tables `cc_page_views(org_id, page_id, day, count)` and `cc_usage_settings(org_id, page_views)`, both `org` in `rls.TENANCY`,
    in `metrics/schema.sql` and `page_views.ensure_schema`; 90 days via `RETENTION_TABLES` / `RETENTION_FIXED_DAYS` and on admin reads.
  - Not built: the SPA reporter (post on route change, debounced) and the Settings > Privacy toggle; both are UI changes for step 2+.
    The core must be rebuilt (`python dev_build_core.py`) for these routes to count; an older core answers 503.

## Admin structure (2026-11-22)
- `admin-baseline.json`: the 52 admin, account and settings pages harvested BEFORE the Admin restructure (`node dashboard/scripts/ia-harvest.mjs --only '^/(account|admin|settings)' --out ...`).
- `admin-ledger.json`: where each is served now; the two intentional removals (the old Admin home grid fragment, the title Settings of the organization settings page, now Organization settings) are declared with reasons.
- `node dashboard/scripts/ia-ledger.mjs --baseline dashboard/ia-data/admin-baseline.json --ledger dashboard/ia-data/admin-ledger.json` and `dashboard/src/ds/iaLedgerAdmin.test.js` (no known problems: a loss fails).

## Vocabulary and navigation (E1, 2026-11-22)
- Label renames (Collections to Catalogs, Capabilities to CapMesh registry, Connectors to Data connectors, Admin audit, no bare Registry) are declared per page in `admin-ledger.json` (`removed`, with reasons; category `pageWhy` declares a reworded Why/When text, honoured by `ia-ledger.mjs`). `ia-known.json` lost two entries (the Namespaces and Catalog Why texts say "catalog" again, as in the baseline). `dashboard/src/ds/localNavBaseline.json` was regenerated: it had drifted since the Connect menu change (Build group, children, Control tower in Admin) and now also lists Explore for a plain local install.

## Actions rename and What my agents use (2026-11-29)
- The workspace roll-up row is now named **Actions** (key `control-tower`, paths `/control-tower` and `/monitor` unchanged). No baseline page carries the old nav label, so `ia-ledger.mjs` needs no removal entry for it; the Control tower page lost the Runs and Denied tiles and the Access hygiene section on purpose (Overview, Runs and Admin > Users show them; the Users strip has the same counts).
- Browse gained the tab **What my agents use** (default on a local install) and assets gained **Effective policy**; both only add elements.
- `ia-ledger.mjs` could not be run in the worktree that made this change (no `node_modules`); run it once in a full checkout.
