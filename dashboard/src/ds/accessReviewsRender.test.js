// Render test of the access review parts (access plan, phase E): the campaigns list with a progress bar, the create form
// (scope and due date as fixed inputs), the review table with keep/remove selects and the identity-provider note, the
// apply confirmation listing what is revoked and what needs the IdP, and the access history table.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

test('Access review parts: list, create form, items table, apply plan, history', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-reviews-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { ReviewsList, CreateReviewForm, ReviewItemsTable, ApplyPlan, ResultList, ProgressBar } from ${P('pages', 'account', 'AccessReviews.jsx')}
import { AccessHistoryTable, ExportAccessButton } from ${P('pages', 'account', 'AccessHistory.jsx')}
const noop = () => {}
const NOW = Date.parse('2026-12-01T00:00:00Z')
const reviews = [
  { id: 'rev_1', name: 'Q4 review', scope_kind: 'org', scope_id: 'org_default', status: 'open', due_at: '2026-11-20T00:00:00Z', progress: { total: 8, decided: 2, pending: 6, remove: 1 } },
  { id: 'rev_2', name: 'Eng workspaces', scope_kind: 'department', scope_id: 'dep_a', status: 'closed', due_at: null, progress: { total: 4, decided: 4, pending: 0, remove: 0 } }]
const options = [{ value: 'org:org_default', label: 'Organization: Acme' }, { value: 'workspace:ws_1', label: 'Workspace: One' }]
const open = { id: 'rev_1', status: 'open' }
const closed = { id: 'rev_1', status: 'closed' }
const items = [
  { id: 'ari_1', principal_id: 'ann', node_kind: 'workspace', node_id: 'ws_1', role: 'admin', source: 'manual', decision: 'keep', applied: false, outcome: '' },
  { id: 'ari_2', principal_id: 'bo', node_kind: 'workspace', node_id: 'ws_2', role: 'viewer', source: 'group:eng', decision: 'remove', applied: false, outcome: 'needs_idp_change:eng' },
  { id: 'ari_3', principal_id: 'cy', node_kind: 'org', node_id: 'org_default', role: 'operator', source: 'manual', decision: 'pending', applied: false, outcome: '' }]
const plan = { revocations: [{ item_id: 'ari_1', principal: 'ann', role: 'admin', node_kind: 'workspace', node_id: 'ws_1', via: 'ws_member' }],
  needs_idp_change: [{ item_id: 'ari_2', principal: 'bo', role: 'viewer', node_kind: 'workspace', node_id: 'ws_2', group: 'eng' }], not_removable: [], skipped: 1 }
const hist = [{ id: 7, when: '2026-11-18T09:00:00+00:00', actor: 'root', action: 'ws_member_set', stage: 'done', subject: 'ann', node: 'ws_1', before: 'viewer', after: 'admin', detail: { principal: 'ann', ws_role: 'admin' } },
  { id: 6, when: '2026-11-18T08:00:00+00:00', actor: 'root', action: 'user_password_reset', stage: 'requested', subject: 'ann', node: 'org', detail: {} }]
console.log('@@' + JSON.stringify({
  list: renderToString(<MemoryRouter><ReviewsList reviews={reviews} now={NOW} /></MemoryRouter>),
  empty: renderToString(<MemoryRouter><ReviewsList reviews={[]} /></MemoryRouter>),
  bar: renderToString(<ProgressBar progress={reviews[0].progress} />),
  create: renderToString(<CreateReviewForm options={options} draft={{ name: '', scope: '', due: '' }} onChange={noop} onCreate={noop} />),
  createOk: renderToString(<CreateReviewForm options={options} draft={{ name: 'Q4', scope: 'org:org_default', due: '2026-12-31' }} onChange={noop} onCreate={noop} error="Nobody holds a reviewable assignment there" />),
  items: renderToString(<ReviewItemsTable review={open} items={items} onDecide={noop} />),
  itemsClosed: renderToString(<ReviewItemsTable review={closed} items={items} onDecide={noop} />),
  plan: renderToString(<ApplyPlan plan={plan} />),
  planEmpty: renderToString(<ApplyPlan plan={{}} />),
  results: renderToString(<ResultList results={[{ item_id: 'ari_1', principal: 'ann', node_id: 'ws_1', status: 'failed', reason: 'last_workspace_admin' }]} />),
  history: renderToString(<AccessHistoryTable rows={hist} truncated />),
  historyEmpty: renderToString(<AccessHistoryTable rows={[]} />),
  exportBtn: renderToString(<ExportAccessButton />),
}))
`)
    writeFileSync(join(dir, 'run.cjs'), `global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
global.window = { location: { pathname: '/', search: '', hash: '', protocol: 'http:', host: 'x' }, addEventListener() {}, removeEventListener() {} }
global.document = { hidden: false, addEventListener() {}, removeEventListener() {} }
require('./out.cjs')
`)
    await require('esbuild').build({
      entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error',
      loader: { '.js': 'jsx', '.css': 'empty', '.svg': 'empty', '.png': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')],
      plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm\/cc_wasm/ }, () => ({ path: 'x', external: true })) } }],
    })
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], maxBuffer: 1 << 26 })
    const h = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2).split('<!-- -->').join(''))

    // campaigns list: names link to the review, a progress bar per row, an overdue open review says so
    assert.ok(h.list.includes('href="/account/access-reviews/rev_1"') && h.list.includes('Q4 review') && h.list.includes('Department: dep_a'))
    assert.ok(h.list.includes('role="progressbar"') && h.list.includes('aria-valuenow="25"') && h.list.includes('aria-valuenow="100"'))
    assert.ok(h.list.includes('Overdue since 2026-11-20') && h.list.includes('No due date'))
    assert.ok(h.empty.includes('No access reviews yet'))
    assert.ok(h.bar.includes('2 of 8 decided') && h.bar.includes('1 to remove'))

    // create form: scope is a select, due is a date input, Start is off with the reason until valid
    assert.ok(/<select[^>]*data-testid="review-scope"/.test(h.create) && h.create.includes('Organization: Acme') && h.create.includes('Workspace: One'))
    assert.ok(/<input[^>]*type="date"[^>]*data-testid="review-due"|data-testid="review-due"[^>]*type="date"/.test(h.create))
    assert.ok(/data-testid="review-start"[^>]*disabled=""|disabled=""[^>]*data-testid="review-start"/.test(h.create))
    assert.ok(h.create.includes('Name the review'))
    assert.ok(!/disabled=""[^>]*data-testid="review-start"/.test(h.createOk) && !h.createOk.includes('data-testid="review-problem"'))
    assert.ok(h.createOk.includes('Nobody holds a reviewable assignment there'))

    // items: one select per row with Keep and Remove (Undecided is not selectable), the IdP note on a group row
    for (const id of ['ari_1', 'ari_2', 'ari_3']) assert.ok(h.items.includes('data-testid="decision-' + id + '"'), id)
    assert.ok(h.items.includes('<option value="keep"') && h.items.includes('<option value="remove"') && /<option value="pending"[^>]*disabled=""/.test(h.items))
    assert.ok(h.items.includes('Needs an identity provider change: group eng') && h.items.includes('data-testid="idp-note-ari_2"'))
    assert.ok(!h.items.includes('data-testid="idp-note-ari_1"'))
    assert.ok(h.items.includes('Needs an identity provider change (group eng)'), 'the apply outcome shows')
    assert.ok(!/<select[^>]*disabled=""[^>]*data-testid="decision-ari_1"|data-testid="decision-ari_1"[^>]*disabled=""/.test(h.items))
    assert.ok(/data-testid="decision-ari_1"[^>]*disabled=""|disabled=""[^>]*data-testid="decision-ari_1"/.test(h.itemsClosed), 'closed: read-only')

    // apply confirmation: exactly what is revoked, what the IdP must change
    assert.ok(h.plan.includes('Will be revoked now (1)') && h.plan.includes('ann: admin on workspace ws_1 (workspace membership) will be revoked'))
    assert.ok(h.plan.includes('Needs a change at the identity provider (1)') && h.plan.includes('comes from group eng: change it there'))
    assert.ok(!h.plan.includes('Cannot be removed here'))
    assert.ok(h.planEmpty.includes('Nothing is marked for removal'))
    assert.ok(h.results.includes('Failed (last workspace admin)'))

    // history: when, who, what, where; requested rows say so; truncation is stated; the export button is a labelled button
    assert.ok(h.history.includes('Workspace role set') && h.history.includes('viewer → admin') && h.history.includes('Password reset'))
    assert.ok(h.history.includes('(requested)') && h.history.includes('2026-11-18 09:00') && h.history.includes('Older changes exist'))
    assert.ok(h.historyEmpty.includes('No recorded changes'))
    assert.ok(h.exportBtn.includes('Export effective access (CSV)') && h.exportBtn.includes('data-testid="export-access"'))
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})
