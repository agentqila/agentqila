import test from 'node:test'
import assert from 'node:assert/strict'
import {
  viewApplies, pageKeyOf, filterSections, filterAccountSections, applyViewToGroups, landingPath, epochChanged, isCapabilityRefusal,
  previewValue, previewBannerText, levelFits, ownerKindsFor, refusalText, editorGroups, toggleCapability, heldBy, unlockedPages, profileOptions,
  roleRows, emptyDraft, draftFromRole, draftFromTemplate, roleBodyV2, draftProblem, diffDraft, profileConflicts, effectLines, matrixModel, historyRows,
} from './roleViews.js'
import { buildModernNav, allowGroups } from '../shell-modern/modernNav.js'
import { workspaceNavFor, accountNavFor, navFor, accountNav } from '../shell.js'
import { SCHEMA, VIEW_FINANCE, VIEW_OPEN, VIEW_FLAG_OFF, VIEW_PREVIEW, ROLES, HISTORY } from './roleViewsFixtures.js'
import { getPreview, startPreview, stopPreview, previewHeaders, noteEpoch, noteRefusal, onAccessChange, resetRoleViewSession } from './roleViewSession.js'

const shared = { mode: 'shared', role: 'viewer', org_wide: true, workspace_ui: true }
const sharedAdmin = { mode: 'shared', role: 'admin', org_wide: true, workspace_ui: true }

test('the view applies only with the flag on AND a restricted role', () => {
  assert.equal(viewApplies(VIEW_FINANCE), true)
  assert.equal(viewApplies(VIEW_OPEN), false)
  assert.equal(viewApplies(VIEW_FLAG_OFF), false)
  assert.equal(viewApplies(null), false)
})

test('flag off or unrestricted: every shell function returns its input unchanged (same reference)', () => {
  const nav = workspaceNavFor('ws_a', shared)
  for (const v of [null, VIEW_FLAG_OFF, VIEW_OPEN]) {
    assert.equal(filterSections(nav, v), nav)
    assert.equal(filterAccountSections(accountNav, v), accountNav)
    const g = buildModernNav({ wsNav: nav, acctNav: accountNav }).groups
    assert.equal(applyViewToGroups(g, v), g)
    assert.equal(landingPath(v, 'ws_a'), null)
  }
})

test('classic sidebar: only pages the view shows stay (key or path), hidden pages go, empty sections go', () => {
  const nav = filterSections(workspaceNavFor('ws_a', shared), VIEW_FINANCE)
  const keys = nav.flatMap(s => s.items.map(i => i.key))
  assert.deepEqual(keys.sort(), ['connect', 'cost', 'incidents', 'overview'])        // control-tower is hidden by the profile; runs is not unlocked
  assert.ok(nav.every(s => s.items.length))
  assert.equal(pageKeyOf({ to: '/w/ws_a/runs/compare' }), 'compare')
  assert.equal(pageKeyOf({ to: '/account/users' }), 'account')
  assert.equal(pageKeyOf({ to: '/nowhere' }), null)
})

test('classic Account console is empty without the account page, whole with it; the unrestricted install is untouched', () => {
  assert.deepEqual(filterAccountSections(accountNavFor(sharedAdmin), VIEW_FINANCE), [])
  const withAccount = { ...VIEW_FINANCE, pages: [...VIEW_FINANCE.pages, 'account', 'connect', 'applications', 'agents', 'projects'] }
  assert.equal(filterAccountSections(accountNav, withAccount), accountNav)
  // the Workspaces row's Clients / Applications / Agents / Projects tabs follow the role view's page keys (the former Build pages)
  const some = { ...VIEW_FINANCE, pages: [...VIEW_FINANCE.pages, 'account', 'agents'] }
  const host = filterAccountSections(accountNav, some).flatMap(x => x.items).find(i => i.key === 'workspaces')
  assert.deepEqual(host.tabs.map(t => t.label), ['Workspaces', 'Connect an agent', 'Agents'], 'Connect an agent is shown to every role view')
})

test('modern groups: shown pages only, the profile\'s group order, pinned first, tabs kept; unmapped stays 0', () => {
  const built = buildModernNav({ wsNav: workspaceNavFor('ws_a', shared), acctNav: accountNav })
  assert.deepEqual(built.unmapped, [])
  const groups = applyViewToGroups(allowGroups(built.groups, () => true), VIEW_FINANCE)
  assert.deepEqual(groups.map(g => g.id), ['govern', 'observe'])            // profile order: govern before observe
  assert.deepEqual(groups[0].items.map(i => i.key), ['cost'])
  assert.equal(groups[0].items[0].pinned, true)
  assert.deepEqual(groups[1].items.map(i => i.key), ['overview', 'incidents'])
  assert.ok(groups[0].items[0].tabs.length > 0, 'tabs of a shown page are kept')
})

test('pinned items go first in their group in the pin order', () => {
  const v = { ...VIEW_FINANCE, nav: { ...VIEW_FINANCE.nav, pinned: ['incidents'], groups: [{ id: 'observe', label: 'Observe', items: [{ key: 'overview' }, { key: 'incidents' }] }] }, pages: ['overview', 'incidents'] }
  const groups = applyViewToGroups(buildModernNav({ wsNav: workspaceNavFor('ws_a', shared) }).groups, v)
  assert.deepEqual(groups.map(g => g.id), ['observe'])
  assert.deepEqual(groups[0].items.map(i => i.key), ['incidents', 'overview'])
})

test('landing: the profile\'s page, workspace-prefixed in shared mode; the Overview and flag-off do nothing', () => {
  assert.equal(landingPath(VIEW_FINANCE), '/cost')
  assert.equal(landingPath(VIEW_FINANCE, 'ws_a'), '/w/ws_a/cost')
  assert.equal(landingPath({ ...VIEW_FINANCE, landing: 'control-tower' }, 'ws_a'), '/w/ws_a/monitor')
  assert.equal(landingPath({ ...VIEW_FINANCE, landing: 'account' }, 'ws_a'), '/account')
  assert.equal(landingPath({ ...VIEW_FINANCE, landing: 'overview' }), null)
  assert.equal(landingPath({ ...VIEW_FINANCE, landing: '' }), null)
})

test('stale session: a changed epoch or a capability_required refusal is "access changed"; the first value is not', () => {
  assert.equal(epochChanged(null, 'e1'), false)
  assert.equal(epochChanged('e1', 'e1'), false)
  assert.equal(epochChanged('e1', 'e2'), true)
  assert.equal(isCapabilityRefusal(403, { error: 'capability_required' }), true)
  assert.equal(isCapabilityRefusal(403, { error: 'aggregate_only' }), false)
  assert.equal(isCapabilityRefusal(404, { error: 'capability_required' }), false)
  resetRoleViewSession()
  const seen = []
  const off = onAccessChange(w => seen.push(w))
  assert.equal(noteEpoch('7'), false)
  assert.equal(noteEpoch('7'), false)
  assert.equal(noteEpoch('8'), true)
  assert.equal(noteEpoch(null), false)
  assert.equal(noteRefusal(403, { error: 'capability_required', capability: 'cost.view_totals' }), true)
  assert.equal(noteRefusal(403, { error: 'nope' }), false)
  assert.deepEqual(seen, ['epoch', 'capability_required'])
  off()
})

test('preview: the header goes on GETs only, stops on exit, and only a valid id is sent', () => {
  resetRoleViewSession()
  assert.deepEqual(previewHeaders('GET'), {})
  assert.equal(startPreview('bad id!'), false)
  assert.equal(startPreview('crole_0123456789abcdef', 'Finance reviewer'), true)
  assert.deepEqual(previewHeaders('GET'), { 'X-CC-Preview-Role': 'crole_0123456789abcdef' })
  assert.deepEqual(previewHeaders(), { 'X-CC-Preview-Role': 'crole_0123456789abcdef' })
  for (const m of ['POST', 'PUT', 'DELETE', 'PATCH']) assert.deepEqual(previewHeaders(m), {}, m)
  assert.equal(getPreview().name, 'Finance reviewer')
  stopPreview()
  assert.deepEqual(previewHeaders('GET'), {})
  assert.equal(getPreview(), null)
  assert.equal(previewValue('viewer', 'ws_1'), 'viewer;ws_1')
  assert.equal(previewValue('viewer', 'a b'), '')
  assert.equal(previewBannerText(VIEW_PREVIEW), 'Previewing Finance reviewer')
  assert.equal(previewBannerText({ ...VIEW_PREVIEW, preview: { honoured: false } }), '')
})

test('levels: fits mirrors the server ladder; owners follow the level', () => {
  assert.equal(levelFits('org', 'workspace'), true)
  assert.equal(levelFits('workspace', 'org'), false)
  assert.equal(levelFits('workspace', 'agent'), true)
  assert.equal(levelFits('agent', 'workspace'), false)
  assert.equal(levelFits('namespace', 'namespace'), true)
  assert.equal(levelFits('workspace', 'namespace'), false)
  assert.deepEqual(ownerKindsFor('org'), ['org'])
  assert.deepEqual(ownerKindsFor('workspace'), ['org', 'department', 'workspace'])
  assert.deepEqual(ownerKindsFor('department'), ['org', 'department'])
})

test('editor groups: grouped by the schema, sensitive flag, refused options greyed with the reason', () => {
  const draft = { ...emptyDraft(), level: 'workspace', capabilities: ['overview.view'] }
  const groups = editorGroups(SCHEMA, draft, new Set(['overview.view', 'runs.view_rows', 'incidents.view']))
  assert.deepEqual(groups.map(g => g.id), ['observe', 'govern', 'admin'])
  const row = id => groups.flatMap(g => g.rows).find(r => r.id === id)
  assert.equal(row('runs.view_rows').sensitive, true)
  assert.equal(row('cost.view_totals').reason, 'not_held_by_you')
  assert.match(row('cost.view_totals').reasonText, /do not hold/)
  assert.equal(row('audit.read').reason, 'not_held_by_you')
  assert.equal(row('overview.view').disabled, false, 'a checked option can always be removed')
  assert.equal(editorGroups(SCHEMA, draft, null).flatMap(g => g.rows).find(r => r.id === 'audit.read').reason, 'above_level')
  const withAudit = editorGroups(SCHEMA, { ...draft, level: 'org', capabilities: ['audit.read'] }, null).flatMap(g => g.rows)
  assert.equal(withAudit.find(r => r.id === 'cost.hidden').reason, 'conflicts')
  assert.deepEqual(heldBy({ org_role: 'admin', capabilities: [] }), null)
  assert.ok(heldBy({ org_role: 'operator', capabilities: ['a'] }).has('a'))
})

test('toggling adds what a permission needs and removes what needs it', () => {
  assert.deepEqual(toggleCapability(SCHEMA, [], 'runs.view_rows', true), ['overview.view', 'runs.view_rows'])
  assert.deepEqual(toggleCapability(SCHEMA, ['overview.view', 'runs.view_rows', 'incidents.view'], 'overview.view', false), [])
  assert.deepEqual(toggleCapability(SCHEMA, ['overview.view', 'runs.view_rows'], 'runs.view_rows', false), ['overview.view'])
})

test('profile options come from the schema and the unlocked pages only', () => {
  assert.deepEqual(unlockedPages(SCHEMA, ['cost.view_totals']), ['cost', 'settings'])   // settings: no capability claims it, so every role sees it
  const o = profileOptions(SCHEMA, ['cost.view_totals'])
  assert.deepEqual(o.pages.map(p => p.value), ['cost', 'settings'])
  assert.deepEqual(o.density.map(d => d.value), ['simple', 'full'])
  assert.equal(o.maxPinned, 6)
  assert.deepEqual(o.groups.map(g => g.value), ['observe', 'evaluate', 'govern', 'connect', 'admin'])
})

test('list rows: presets then customs with owner, level, version, permission count, users, status', () => {
  const rows = roleRows(SCHEMA.presets, ROLES)
  assert.deepEqual(rows.map(r => r.id), ['admin', 'viewer', 'crole_0123456789abcdef', 'crole_1111111111111111'])
  const fin = rows[2]
  assert.deepEqual([fin.owner, fin.levelLabel, fin.version, fin.caps, fin.usersText, fin.status, fin.canEdit, fin.canDelete], ['Organization', 'Workspace', 3, 2, '2', 'active', true, false])
  assert.match(fin.deleteReason, /archive/)
  assert.equal(rows[3].canEdit, false)
  assert.equal(rows[0].canEdit, false)
  assert.equal(rows[0].usersText, '—')
})

test('drafts: from a role, a template (no id, copy name) and the v2 body (permissions, never actions, expected_version)', () => {
  const d = draftFromRole(ROLES[0])
  assert.equal(d.legacy, 0)
  const body = roleBodyV2(d, 'because')
  assert.deepEqual(Object.keys(body).sort(), ['capabilities', 'description', 'expected_version', 'level', 'name', 'note', 'owner', 'profile'])
  assert.equal(body.expected_version, 3)
  assert.deepEqual(body.profile, { landing: 'cost' })
  assert.equal('actions' in body, false)
  const t = draftFromTemplate(rows(0))
  assert.equal(t.id, '')
  assert.equal(t.name, 'Admin copy')
  assert.equal(roleBodyV2(t).expected_version, undefined)
  function rows(i) { return roleRows(SCHEMA.presets, ROLES)[i] }
})

test('draft problems: name, at least one permission, owner id when not the organization', () => {
  assert.equal(draftProblem(emptyDraft()), 'Give the role a name')
  assert.equal(draftProblem({ ...emptyDraft(), name: 'Abc' }), 'Choose at least one permission')
  assert.match(draftProblem({ ...emptyDraft(), name: 'Abc', capabilities: ['overview.view'], owner: { kind: 'workspace', id: '' } }), /workspace/)
  assert.equal(draftProblem({ ...emptyDraft(), name: 'Abc', capabilities: ['overview.view'] }), '')
})

test('diff: permissions added and removed, profile before and after, level and owner changes', () => {
  const saved = draftFromRole(ROLES[0])
  assert.equal(diffDraft(saved, saved).dirty, false)
  const edited = { ...saved, capabilities: ['overview.view', 'incidents.view'], level: 'org', profile: { ...saved.profile, landing: 'incidents', nav: { ...saved.profile.nav, pinned: ['incidents'] } } }
  const d = diffDraft(saved, edited)
  assert.deepEqual([d.added, d.removed], [['incidents.view'], ['cost.view_totals']])
  assert.deepEqual(d.profile.map(p => [p.field, p.before, p.after]), [['Landing page', 'cost', 'incidents'], ['Pinned pages', [], ['incidents']]])
  assert.deepEqual(d.meta, ['Level'])
  assert.equal(d.dirty, true)
  assert.deepEqual(profileConflicts(SCHEMA, edited), [])
  assert.deepEqual(profileConflicts(SCHEMA, { ...edited, capabilities: ['overview.view'] }), [{ field: 'Landing page', page: 'incidents' }, { field: 'Pinned pages', page: 'incidents' }])
})

test('effects summary from the server\'s dry run, and the lockout as a refusal line', () => {
  assert.deepEqual(effectLines({ users_affected: 7, lost: { 'cost.view_totals': 4 }, gained: { 'incidents.view': 3 }, landing_changed: 1, lockout: { allowed: true } }),
    ['7 people affected', '4 lose cost.view_totals', '3 gain incidents.view', '1 person lands on a different page'])
  assert.deepEqual(effectLines({ users_affected: 0, lost: {}, gained: {}, landing_changed: 0, lockout: { allowed: true } }), ['No one is affected today'])
  assert.match(effectLines({ users_affected: 1, lockout: { allowed: false, reason: 'last_org_admin' } }).at(-1), /^Refused: This would leave the organization/)
  assert.deepEqual(effectLines(null), [])
})

test('refusal sentences name the permission and what it needs', () => {
  assert.match(refusalText('missing_dependency', { capability: 'runs.view_rows', needs: ['overview.view'] }), /runs\.view_rows \(needs overview\.view\)/)
  assert.match(refusalText('escalation', { capability: 'audit.read' }), /do not hold/)
  assert.equal(refusalText('something_new'), 'something_new')
})

test('matrix: a cell per permission and role, editable only for active custom roles, with the reason when not', () => {
  const rows = roleRows(SCHEMA.presets, ROLES)
  const m = matrixModel(SCHEMA, rows, ['viewer', 'crole_0123456789abcdef', 'crole_1111111111111111'])
  assert.deepEqual(m.columns.map(c => [c.id, c.editable, c.users]), [['viewer', false, '—'], ['crole_0123456789abcdef', true, '2'], ['crole_1111111111111111', false, '0']])
  const row = id => m.groups.flatMap(g => g.rows).find(r => r.id === id)
  assert.deepEqual(row('cost.view_totals').cells.map(c => c.state), ['none', 'granted', 'none'])
  assert.deepEqual(row('incidents.view').cells.map(c => c.state), ['granted', 'none', 'none'])
  assert.match(row('overview.view').cells[0].reason, /Built-in/)
  assert.match(row('overview.view').cells[2].reason, /archived/)
  assert.equal(row('overview.view').cells[1].reason, '')
  // a permission held only because another needs it
  const via = matrixModel(SCHEMA, [{ id: 'x', kind: 'custom', name: 'x', usersText: '0', canEdit: true, capabilities: ['runs.view_rows'] }], ['x'])
  assert.equal(via.groups.flatMap(g => g.rows).find(r => r.id === 'overview.view').cells[0].state, 'via')
})

test('history rows: newest first with what each version added and removed', () => {
  const h = historyRows(HISTORY, 3)
  assert.deepEqual(h.map(r => [r.version, r.isCurrent, r.added, r.removed, r.profile]), [[3, true, ['cost.view_totals'], [], ['landing']], [2, false, [], ['incidents.view'], []]])
  assert.equal(h[0].at, '2026-11-20 10:00')
})
