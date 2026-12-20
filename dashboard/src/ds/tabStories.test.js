import test from 'node:test'
import assert from 'node:assert/strict'
import { toolDecisionsStory, attachmentsStory, approvalsStory } from './tabStories.js'
import { decisionsModel } from './toolDecisionsView.js'
import { attachmentsModel } from './attachmentsView.js'

const dec = (o = {}) => decisionsModel({
  total: 575, rejection_rate: 0.1, failed: 12,
  by_outcome: { approved: 500, rejected_user: 40, denied_rule: 23, failed: 12 },
  by_tool: [{ tool: 'Bash', outcome: 'denied_rule', n: 20 }, { tool: 'Bash', outcome: 'rejected_user', n: 15 }, { tool: 'Read', outcome: 'approved', n: 400 }, { tool: 'Edit', outcome: 'rejected_user', n: 5 }],
  ...o,
})

test('tool decisions: count, refusal rate, failures and the tool refused most, with an action that filters to it', () => {
  const s = toolDecisionsStory(dec())
  assert.match(s.text, /575 tool calls were decided/)
  assert.match(s.text, /63 refused \(10\.0%\) by the user, a rule or a hook/)
  assert.match(s.text, /12 ran and failed/)
  assert.match(s.text, /Refused most: Bash \(35\)/)
  assert.deepEqual(s.action, { label: 'Show decisions for Bash', to: '/guard/tools?tool=Bash' })
  assert.equal(s.basis, 'measured')
})
test('tool decisions: no refused tool means the action opens the runs; nothing decided says so; no answer draws nothing', () => {
  const s = toolDecisionsStory(dec({ by_tool: [{ tool: 'Read', outcome: 'approved', n: 5 }] }))
  assert.doesNotMatch(s.text, /Refused most/)
  assert.equal(s.action.to, '/runs')
  const e = toolDecisionsStory(decisionsModel({ total: 0 }))
  assert.match(e.text, /No tool decisions were recorded/)
  assert.equal(e.action, null)
  assert.equal(toolDecisionsStory(null), null)
})
test('tool decisions: a tool name is encoded in the link', () => {
  const s = toolDecisionsStory(dec({ by_tool: [{ tool: 'mcp/x y', outcome: 'denied_rule', n: 3 }] }))
  assert.equal(s.action.to, '/guard/tools?tool=mcp%2Fx%20y')
})

const att = (o = {}) => attachmentsModel({ uploads: 4, repeat_uploads: 1, inclusions: 1366, repeat_inclusions: 1317, unique_attachments: 35, reference_only: 0, mapped: 1, est_tokens: 5000, ...o })
test('attachments: distinct files, inclusions, resend share, the cost and an action', () => {
  const s = attachmentsStory(att())
  assert.match(s.text, /35 distinct files were included in requests 1,366 times/)
  assert.match(s.text, /96% of those inclusions resent a file already sent/)
  assert.match(s.text, /paid for again in tokens/)
  assert.match(s.text, /5,000 tokens \(an estimate\)/)
  assert.equal(s.basis, 'estimated')
  assert.equal(s.action.to, '/guard?tab=rules')
})
test('attachments: no resend, no estimate, empty and no answer', () => {
  const s = attachmentsStory(att({ repeat_inclusions: 0, mapped: 0, est_tokens: 0 }))
  assert.doesNotMatch(s.text, /paid for again/)
  assert.doesNotMatch(s.text, /tokens/)
  assert.equal(s.basis, 'measured')
  assert.match(attachmentsStory(attachmentsModel({ uploads: 0, inclusions: 0 })).text, /No file was uploaded/)
  assert.equal(attachmentsStory(null), null)
})

const view = { id: 'pending', label: 'Pending for me' }
test('approvals: no backend says nothing can arrive and what to do', () => {
  const s = approvalsStory({ backend: { connected: false }, rows: [], view, open: [] })
  assert.match(s.text, /No approvals backend is connected/)
  assert.match(s.text, /Connect an approvals engine/)
  assert.equal(s.action, null)
})
test('approvals: open requests name the view and the action selects the first open one', () => {
  const rows = [{ id: 'a', status: 'approved' }, { id: 'b', status: 'pending_review' }, { id: 'c', status: 'in_workflow' }]
  const s = approvalsStory({ backend: { connected: true }, rows, view, open: rows.slice(1) })
  assert.match(s.text, /2 of 3 requests in "Pending for me" are open/)
  assert.deepEqual(s.action, { label: 'Review the first open request', select: 'b' })
})
test('approvals: none listed, none open', () => {
  assert.match(approvalsStory({ backend: { connected: true }, rows: [], view, open: [] }).text, /No request is listed in "Pending for me"/)
  const s = approvalsStory({ backend: { connected: true }, rows: [{ id: 'a', status: 'approved' }], view, open: [] })
  assert.match(s.text, /1 request in "Pending for me", none open/)
  assert.equal(s.action, null)
})
