import test from 'node:test'
import assert from 'node:assert/strict'
import { originText, runCountText, runCountsText, diffText, noticeText, versionHref, REPRODUCTION_LABEL } from './workflowCapture.js'

test('origin: captured carries the reproduction label, anything else reads as supplied', () => {
  assert.ok(originText({ origin: 'captured' }).includes(REPRODUCTION_LABEL))
  assert.equal(REPRODUCTION_LABEL, 'reproduction, not exact replay')
  assert.equal(originText({ origin: 'supplied' }), 'Supplied by a person')
  assert.equal(originText({}), 'Supplied by a person')
})

test('run count', () => {
  assert.equal(runCountText(1), '1 run on this version')
  assert.equal(runCountText(3), '3 runs on this version')
  assert.equal(runCountText(undefined), '0 runs on this version')
})

test('run counts line: messages by role, turns, sizes, incomplete flag; empty without counts', () => {
  assert.equal(runCountsText({ message_count: 3, messages: { assistant: 1, user: 2 }, turns: 2, request_bytes: 2048, response_bytes: 500, complete: true }),
    'Last run: 3 messages (2 user, 1 assistant), 2 turns, request 2.0 KB, response 500 B')
  assert.match(runCountsText({ message_count: 1, messages: { user: 1 }, turns: 1, complete: false }), /^Last run: 1 message \(1 user\), 1 turn, .*incomplete/)
  assert.equal(runCountsText(null), '')
  assert.equal(runCountsText(undefined), '')
})

test('diff names the changed part and tool counts, never names', () => {
  assert.equal(diffText({ available: true, same: false, changed: ['system'] }), 'Changed: system prompt.')
  assert.equal(diffText({ available: true, same: false, changed: ['tools', 'model'], tools_added_count: 1, tools_changed_count: 2, tools_added: ['ab12'] }),
    'Changed: tools, model. Tools: 1 added, 2 changed.')
  assert.match(diffText({ available: true, same: true, changed: [] }), /Same agent definition/)
  assert.match(diffText({ available: false }), /cannot be named/)
})

test('notices and capture options', () => {
  assert.match(noticeText({ code: 'content_cap_reached', occurrences: 2 }), /size cap.*\(2 times\)/)
  assert.match(noticeText({ code: 'capture_content_sealed', occurrences: 1 }), /Sealed/)
  assert.equal(noticeText({ code: 'x' }), 'Capture notice: x.')
  assert.equal(versionHref({ workflow_id: 'w', version_id: 'v' }), '/offline-eval/setups?workflow=w&version=v')
})

import { approvalText, canPromote, promotionsText, PROMOTION_TARGETS } from './workflowCapture.js'

test('approval state names a person or the rule; promotion needs an approval or a passing rule', () => {
  assert.match(approvalText({ policy: 'manual', approval: null }), /A person must approve/)
  assert.equal(canPromote({ policy: 'manual', approval: null }), false)
  assert.match(approvalText({ approval: { digest: 'abcdef0123456789', approver_ref: 'x' } }), /Approved by a person for digest abcdef012345/)
  assert.match(approvalText({ approval: { digest: 'd', rule_id: 'same-agent-no-new-tools-v1' } }), /Approved by rule same-agent-no-new-tools-v1/)
  const willApprove = { policy: 'rule', approval: null, rule: { approve: true, reason: 'same_agent_no_new_tools' } }
  assert.equal(canPromote(willApprove), true)
  const refused = { policy: 'rule', approval: null, rule: { approve: false, reason: 'new_mcp_servers' } }
  assert.match(approvalText(refused), /adds MCP servers.*a person must approve/)
  assert.equal(canPromote(refused), false)
  assert.equal(promotionsText({ promotions: [{ target: 'release_gate' }] }), 'Promoted to: release gate.')
  assert.deepEqual(PROMOTION_TARGETS.map(t => t.value), ['regression_case', 'baseline', 'release_gate'])
})
