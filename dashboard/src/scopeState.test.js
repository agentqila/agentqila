import test from 'node:test'
import assert from 'node:assert/strict'
import { ORG_DEFAULT, SCOPE_HEADER, StaleScopeError, createScopeController, isScopeChange, loadScope, saveScope,
  scopeLabel, scopeLabeler, scopedFetch, unlessScopeChanged, validScope, forgetScope, scopeInTree, WORKSPACE_HEADER, WORKSPACE_KEY,
  forgetWorkspace, loadWorkspace, saveWorkspace, validWorkspace, isRequestTimeout, withTimeout, REQUEST_TIMEOUT_MS } from './scopeState.js'

function memoryStorage() {
  const m = new Map()
  return { getItem: k => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)) }
}

test('the remembered scope survives a reload; broken or missing storage falls back to the organization', () => {
  const s = memoryStorage()
  assert.equal(loadScope(s), ORG_DEFAULT)
  saveScope('ns_ab12', s)
  assert.equal(loadScope(s), 'ns_ab12')
  s.setItem('cc_scope', 'ns_<script>')
  assert.equal(loadScope(s), ORG_DEFAULT)
  const broken = { getItem() { throw new Error('denied') }, setItem() { throw new Error('denied') } }
  assert.equal(loadScope(broken), ORG_DEFAULT)
  assert.doesNotThrow(() => saveScope('ns_x', broken))
  assert.ok(validScope('cat_finance') && !validScope('finance') && !validScope('ns_'))
})

test('changing scope aborts requests in flight, bumps the epoch and tells listeners', () => {
  const ctrl = createScopeController()
  const a = ctrl.begin()
  const b = ctrl.begin()
  const heard = []
  ctrl.subscribe((scope, epoch) => heard.push([scope, epoch]))
  assert.equal(ctrl.change('ns_x'), true)
  assert.ok(a.signal.aborted && b.signal.aborted)
  assert.equal(ctrl.inflight, 0)
  assert.deepEqual(heard, [['ns_x', 1]])
  assert.equal(ctrl.change('ns_x'), false, 'same scope: nothing aborted, no new epoch')
  assert.equal(ctrl.change('not a scope'), false)
  assert.equal(ctrl.epoch, 1)
})

test('scopedFetch sends the header and discards a response that arrives after a scope change', async () => {
  const ctrl = createScopeController('cat_f')
  let release
  const seen = []
  const fakeFetch = (url, opts) => {
    seen.push(opts.headers[SCOPE_HEADER])
    return new Promise(resolve => { release = () => resolve({ ok: true, url }) })
  }
  const pending = scopedFetch(ctrl, fakeFetch, '/api/runs')
  ctrl.change('cat_s')  // the fake ignores the abort signal: the late answer must still be dropped
  release()
  await assert.rejects(pending, StaleScopeError)
  assert.deepEqual(seen, ['cat_f'])
  const fresh = await scopedFetch(ctrl, (url, opts) => Promise.resolve({ ok: true, scope: opts.headers[SCOPE_HEADER] }), '/api/runs')
  assert.equal(fresh.scope, 'cat_s')
  assert.equal(ctrl.inflight, 0)
})

test('a scope reads as its path of names', () => {
  const nodes = [{ id: 'org_default', name: 'Organization', parent: null }, { id: 'cat_f', name: 'Finance', parent: 'org_default' },
    { id: 'ns_p', name: 'Payroll', parent: 'cat_f' }]
  assert.equal(scopeLabel('ns_p', nodes), 'Organization / Finance / Payroll')
  assert.equal(scopeLabel('ns_gone', nodes), 'ns_gone')
  const label = scopeLabeler(nodes)
  assert.deepEqual(['ns_p', 'cat_f', 'ns_gone'].map(label), ['Organization / Finance / Payroll', 'Organization / Finance', 'ns_gone'])
  assert.equal(scopeLabeler(null)('ns_p'), 'ns_p')
})

test('a request ended by a scope change is silent: no error shown, no state update; other failures still report', async () => {
  const abort = new DOMException('The operation was aborted.', 'AbortError')
  assert.ok(isScopeChange(new StaleScopeError()) && isScopeChange(abort))
  assert.ok(!isScopeChange(new Error('HTTP 500')) && !isScopeChange(null) && !isScopeChange('AbortError'))
  const shown = []
  const onError = unlessScopeChanged(e => shown.push(e.message))
  onError(new StaleScopeError())
  onError(abort)
  onError(new Error('HTTP 500'))
  assert.deepEqual(shown, ['HTTP 500'])

  // End to end: the scope changes while the request is in flight; the page's catch handler stays silent.
  const ctrl = createScopeController('org_default')
  let release
  const slow = (_url, opts) => new Promise((resolve, reject) => {
    release = () => resolve({ ok: true })
    opts.signal.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')))
  })
  const seen = []
  const pending = scopedFetch(ctrl, slow, '/api/runs').then(() => seen.push('state update')).catch(unlessScopeChanged(e => seen.push(e.message)))
  ctrl.change('cat_fin')
  await pending
  const ignoresSignal = () => new Promise(resolve => { release = () => resolve({ ok: true }) })
  const late = scopedFetch(ctrl, ignoresSignal, '/api/runs').then(() => seen.push('state update')).catch(unlessScopeChanged(e => seen.push(e.message)))
  ctrl.change('ns_payroll')
  release()
  await late
  assert.deepEqual(seen, [])
})

test('forgetScope drops the remembered choice; a stored scope outside the user tree falls back to the organization', () => {
  const m = new Map()
  const s = { getItem: k => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)), removeItem: k => m.delete(k) }
  saveScope('ns_ab12', s)
  forgetScope(s)
  assert.equal(m.has('cc_scope'), false)
  assert.equal(loadScope(s), ORG_DEFAULT)
  assert.doesNotThrow(() => forgetScope({ removeItem() { throw new Error('denied') } }))
  const nodes = [{ id: 'org_default' }, { id: 'cat_f' }]
  assert.equal(scopeInTree('cat_f', nodes), 'cat_f')
  assert.equal(scopeInTree('cat_other', nodes), ORG_DEFAULT)
  assert.equal(scopeInTree('cat_other', []), 'cat_other', 'no tree read yet: keep the choice')
})

test('the remembered workspace is cc_workspace, best effort, and forgotten on sign-out', () => {
  const m = new Map()
  const s = { getItem: k => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)), removeItem: k => m.delete(k) }
  assert.equal(WORKSPACE_KEY, 'cc_workspace')
  assert.equal(loadWorkspace(s), null)
  saveWorkspace('ws_fin', s)
  assert.equal(m.get('cc_workspace'), 'ws_fin')
  assert.equal(loadWorkspace(s), 'ws_fin')
  m.set('cc_workspace', 'ws_<script>')
  assert.equal(loadWorkspace(s), null)
  saveWorkspace('ws_fin', s)
  forgetWorkspace(s)
  assert.equal(m.has('cc_workspace'), false)
  const broken = { getItem() { throw new Error('denied') }, setItem() { throw new Error('denied') }, removeItem() { throw new Error('denied') } }
  assert.equal(loadWorkspace(broken), null)
  assert.doesNotThrow(() => saveWorkspace('ws_fin', broken))
  assert.doesNotThrow(() => forgetWorkspace(broken))
  assert.ok(validWorkspace('ws_default') && validWorkspace('ws_0123456789abcdef'))
  assert.ok(!validWorkspace('ws_') && !validWorkspace('cat_f') && !validWorkspace(null) && !validWorkspace('ws_A'))
})

test('changing workspace aborts requests in flight, bumps the epoch and resets the scope to the organization', () => {
  const ctrl = createScopeController('ns_p')
  assert.equal(ctrl.workspace, null)
  const a = ctrl.begin()
  const heard = []
  ctrl.subscribe((scope, epoch, ws) => heard.push([scope, epoch, ws]))
  assert.equal(ctrl.changeWorkspace('ws_fin'), true)
  assert.ok(a.signal.aborted)
  assert.equal(ctrl.inflight, 0)
  assert.equal(ctrl.workspace, 'ws_fin')
  assert.equal(ctrl.scope, ORG_DEFAULT)
  assert.deepEqual(heard, [[ORG_DEFAULT, 1, 'ws_fin']])
  assert.equal(ctrl.changeWorkspace('ws_fin'), false, 'same workspace: nothing aborted, no new epoch')
  assert.equal(ctrl.changeWorkspace('not a workspace'), false)
  ctrl.change('cat_f')
  assert.equal(ctrl.changeWorkspace(null), true, 'sign-out clears it')
  assert.equal(ctrl.workspace, null)
  assert.equal(ctrl.scope, ORG_DEFAULT)
  assert.equal(ctrl.epoch, 3)
})

test('scopedFetch sends X-CC-Workspace only when a workspace is set; a late answer after a switch is dropped', async () => {
  const ctrl = createScopeController()
  const seen = []
  const record = (_url, opts) => { seen.push({ ...opts.headers }); return Promise.resolve({ ok: true }) }
  await scopedFetch(ctrl, record, '/api/runs', { headers: { Authorization: 'Bearer t' } })
  assert.deepEqual(seen[0], { Authorization: 'Bearer t', [SCOPE_HEADER]: ORG_DEFAULT }, 'local mode: headers as before')
  assert.equal(WORKSPACE_HEADER, 'X-CC-Workspace')
  ctrl.changeWorkspace('ws_fin')
  await scopedFetch(ctrl, record, '/api/runs')
  assert.deepEqual(seen[1], { [SCOPE_HEADER]: ORG_DEFAULT, [WORKSPACE_HEADER]: 'ws_fin' })

  let release
  const ignoresSignal = () => new Promise(resolve => { release = () => resolve({ ok: true }) })
  const pending = scopedFetch(ctrl, ignoresSignal, '/api/runs')
  ctrl.changeWorkspace('ws_ops')
  release()
  await assert.rejects(pending, StaleScopeError)
})

const hangs = (_url, opts) => new Promise((_, reject) => {
  opts.signal.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')))
})

test('a request with no answer is stopped after the timeout and is an error, not a scope change', async () => {
  const ctrl = createScopeController('org_default')
  await assert.rejects(scopedFetch(ctrl, hangs, '/api/runs', { timeoutMs: 20 }), e => {
    assert.equal(isRequestTimeout(e), true)
    assert.equal(isScopeChange(e), false, 'the page must show it as an error')
    assert.match(e.message, /No answer after/)
    return true
  })
  assert.equal(ctrl.inflight, 0)
})

test('a scope change during the wait is still a scope change, and timeoutMs 0 means no timeout', async () => {
  const ctrl = createScopeController('org_default')
  const pending = scopedFetch(ctrl, hangs, '/api/runs', { timeoutMs: 5000 })
  ctrl.change('cat_fin')
  await assert.rejects(pending, e => isScopeChange(e) && !isRequestTimeout(e))
  let signalled = null
  await scopedFetch(ctrl, (_u, o) => { signalled = o; return Promise.resolve({ ok: true }) }, '/x', { timeoutMs: 0 })
  assert.equal(signalled.signal.aborted, false)
  assert.equal(REQUEST_TIMEOUT_MS, 30000)
})

test('withTimeout follows an already aborted signal and clears its timer', () => {
  const done = new AbortController(); done.abort()
  let cleared = 0
  const g = withTimeout([done.signal], 1000, { setTimer: () => 7, clearTimer: id => { cleared = id } })
  assert.equal(g.signal.aborted, true)
  g.clear()
  assert.equal(cleared, 7)
})
