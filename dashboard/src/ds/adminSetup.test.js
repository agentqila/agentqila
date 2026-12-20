import test from 'node:test'
import assert from 'node:assert/strict'
import { guideModel, stepTip, firstOpenStep, stepState, mapNodesOf, navRows } from './adminSetup.js'
import { ADMIN_PAGES } from './navLayout.js'
import { accountNav, accountNavFor } from '../shell.js'

// the shape of GET /api/admin/flow (the Rust table, cc-policy::admin_flow)
const FLOW = {
  ok: true,
  steps: [
    { n: 1, id: 'people', title: 'People', unlocks: 'Someone can sign in.', pages: ['users', 'groups'], signal: null },
    { n: 4, id: 'models', title: 'Model connections', unlocks: 'Judging has a model.', pages: ['model-connections'], signal: 'models' },
    { n: 6, id: 'review', title: 'Evaluation and the detector', unlocks: 'Incidents open.', pages: ['evaluation-settings', 'incident-detector'], signal: 'incidents' },
  ],
  pages: [
    { page: 'users', step: 'people', depends_on: [], feeds: [{ label: 'Groups', page: 'groups', path: null }], why: 'Access is about people.' },
    { page: 'groups', step: 'people', depends_on: [{ label: 'Users', page: 'users', path: null }], feeds: [{ label: 'Grants', page: 'grants', path: null }], why: 'Give access once.' },
    { page: 'model-connections', step: 'models', depends_on: [], feeds: [{ label: 'Judges', page: null, path: '/quality/judges' }], why: 'Roles need a model.' },
    { page: 'incident-detector', step: 'review', depends_on: [{ label: 'Integrations', page: 'integrations', path: null }], feeds: [], why: 'Opens incidents.' },
  ],
}

test('the guide has only steps and pages the viewer\'s nav has, in the recommended order, linked to the row\'s own URL', () => {
  const g = guideModel(FLOW, accountNav)
  assert.deepEqual(g.map(s => s.id), ['people', 'models', 'review'])
  const users = g[0].pages[0]
  assert.equal(users.to, '/account/users')
  assert.deepEqual(users.feeds, [{ label: 'Groups', to: '/account/groups' }])
  // a dependency or feed on a page outside the console is plain text, never a link
  assert.deepEqual(g[1].pages[0].feeds, [{ label: 'Judges', to: null }])
  // a page of the step the viewer does not have (here: the nav has no evaluation-settings row) is left out
  const noEval = accountNav.map(s => ({ ...s, items: s.items.filter(i => i.key !== 'evaluation-settings').map(i => ({ ...i, tabs: (i.tabs || []).filter(t => t.key !== 'evaluation-settings') })) }))
  assert.deepEqual(guideModel(FLOW, noEval).find(s => s.id === 'review').pages.map(p => p.key), ['incident-detector'])
  // a dependency the viewer has no row for is shown, as text
  assert.deepEqual(g[2].pages.find(p => p.key === 'incident-detector').needs, [{ label: 'Integrations', to: '/account/integrations' }])
  const noInteg = accountNav.map(s => ({ ...s, items: s.items.filter(i => i.key !== 'integrations') }))
  assert.deepEqual(guideModel(FLOW, noInteg).find(s => s.id === 'review').pages.find(p => p.key === 'incident-detector').needs, [{ label: 'Integrations', to: null }])
})

test('empty states: no flow, a failed read, a nav with no console row, a hidden row, a local viewer without the console', () => {
  assert.deepEqual(guideModel(null, accountNav), [])
  assert.deepEqual(guideModel({ ok: false }, accountNav), [])
  assert.deepEqual(guideModel(FLOW, []), [])
  assert.deepEqual(guideModel(FLOW, null), [])
  assert.deepEqual(guideModel(FLOW, [{ section: 'x', items: [{ key: 'users', to: '/account/users', hidden: true }] }]), [])
  assert.deepEqual(guideModel(FLOW, accountNavFor({ mode: 'local', role: 'viewer', workspace_ui: true })), [])
  assert.equal(navRows(accountNav).get('incident-detector').to, ADMIN_PAGES['incident-detector'].shared)
})

test('a step is done, not done or needs attention only from a node that was read', () => {
  const nodes = mapNodesOf({ ok: true, layers: [{ nodes: [{ id: 'models', status: 'on' }, { id: 'incidents', status: 'off' }, { id: 'sinks', status: 'unknown' }, { id: 'export', status: 'error' }] }] })
  assert.equal(stepState('models', nodes).kind, 'done')
  assert.equal(stepState('incidents', nodes).text, 'Not done')
  assert.equal(stepState('export', nodes).kind, 'attention')
  assert.equal(stepState('sinks', nodes), null, 'unknown shows no chip, never "fine"')
  assert.equal(stepState('nope', nodes), null)
  assert.equal(stepState(null, nodes), null)
  assert.deepEqual(mapNodesOf(null), {}); assert.deepEqual(mapNodesOf({ ok: false }), {})
  const g = guideModel(FLOW, accountNav, nodes)
  assert.equal(g.find(s => s.id === 'models').state.kind, 'done')
  assert.equal(g.find(s => s.id === 'people').state, null, 'a step with no signal has no state')
})

test('every step carries a short label and an icon, a tooltip text and the first open step', () => {
  const flow = { ...FLOW, steps: FLOW.steps.map(s => ({ ...s, short: 'Short', icon: 'US' })) }
  const nodes = mapNodesOf({ ok: true, layers: [{ nodes: [{ id: 'models', status: 'on' }] }] })
  const g = guideModel(flow, accountNav, nodes)
  assert.ok(g.every(s => s.short === 'Short' && s.icon === 'US'))
  assert.equal(guideModel({ ...FLOW }, accountNav)[0].short, 'People', 'no short label from an old server: the title')
  const t = stepTip(g[1])
  assert.equal(t.state, 'Done'); assert.deepEqual(t.pages, ['Model connections'])
  assert.match(t.label, /^Step 4: Model connections\. Done\. Unlocks: Judging has a model\. Pages: Model connections\.$/)
  assert.equal(firstOpenStep(g), 'people', 'a step with no signal is open')
  assert.equal(firstOpenStep(g.slice(1, 2)), 'models', 'nothing open: the first')
  assert.equal(firstOpenStep([]), null)
})
