import test from 'node:test'
import assert from 'node:assert/strict'
import { orgScope, orgScopeUrl } from './orgScope.js'
import { supports } from './scope.js'

const RUN = '00000000-0000-4000-8000-000000000001'
const NOW = Date.parse('2026-11-04T00:00:00Z')

test('both pages can be narrowed to a run, runs or a session', () => {
  for (const v of ['tooldecisions', 'attachments']) for (const k of ['run', 'runs', 'session', 'overall']) assert.equal(supports(v, k), true)
  assert.equal(supports('tooldecisions', 'agent'), false)
})

test('the scope comes from the URL; a kind the page cannot honour is the overall page', () => {
  assert.equal(orgScope(new URLSearchParams(`run=${RUN}`), 'tooldecisions').kind, 'run')
  assert.equal(orgScope(new URLSearchParams('session=s-1'), 'attachments').sessionId, 's-1')
  const a = orgScope(new URLSearchParams('agent=claude-code&range=30d'), 'attachments')
  assert.deepEqual([a.kind, a.range], ['overall', '30d'])
  assert.equal(orgScope(new URLSearchParams(''), 'attachments').range, '7d')
})

test('overall reads the summary since the range start, a narrowed scope reads the scope route', () => {
  assert.equal(orgScopeUrl('tool-decisions', orgScope(new URLSearchParams('range=24h'), 'tooldecisions'), NOW),
    '/api/tool-decisions/summary?since=2026-11-03T00%3A00%3A00.000Z')
  assert.equal(orgScopeUrl('attachments', orgScope(new URLSearchParams(`run=${RUN}`), 'attachments'), NOW), `/api/scope/attachments?run=${RUN}`)
  assert.equal(orgScopeUrl('tool-decisions', orgScope(new URLSearchParams('session=s-1'), 'tooldecisions'), NOW), '/api/scope/tool-decisions?session=s-1')
})
