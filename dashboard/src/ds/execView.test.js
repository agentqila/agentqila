import test from 'node:test'
import assert from 'node:assert/strict'
import * as v from './execView.js'

const n = (o) => ({ exec_id: 'x', type: 'tool', label: 't', parent: null, status: 'succeeded', attempts: [], ...o })

test('recovered failure stays visible under a succeeded node', () => {
  const node = n({ status: 'succeeded', recovered_failure: true, attempts: [{ attempt: 1, error_class: 'rate_limit', duration_ms: 100, executed: true }, { attempt: 2, retry_layer: 'model', duration_ms: 50, executed: true }] })
  assert.equal(v.statusLabel(node.status), 'Succeeded')
  assert.match(v.recoveryText(node), /Recovered after 1 failed attempt; final result succeeded/)
  const d = v.nodeDetail(node, [node])
  assert.equal(d.attempts.length, 2)
  assert.equal(d.attempts[0].failed, true)
  const rows = v.timelineRows(v.buildTree([node]))
  assert.equal(rows.filter(r => r.failed).length, 1)
})

test('denied, failed and rejected are three different words and tones', () => {
  const w = ['failed', 'denied', 'rejected'].map(v.statusLabel)
  assert.equal(new Set(w).size, 3)
  assert.match(v.statusLabel('denied'), /policy/)
  assert.match(v.statusLabel('rejected'), /approver/)
  assert.equal(v.statusTone('failed'), 'bad')
  assert.equal(v.statusTone('denied'), 'warn')
})

test('a rejected approval is a rejection, never a success', () => {
  const t = v.approvalText(n({ type: 'approval', status: 'rejected', approvals: [{ phase: 'decided', decision_verified: true }] }))
  assert.match(t, /Rejected/)
  assert.doesNotMatch(t, /Approved/)
  assert.equal(v.approvalText(n({ type: 'approval', status: 'succeeded' })), 'Approved')
  assert.match(v.approvalText(n({ type: 'approval', status: 'succeeded', approvals: [{ decision_verified: false }] })), /not verified/)
})

test('partial coverage is never worded as complete', () => {
  for (const c of [null, {}, { nodes: 3, with_terminal: 2 }, { nodes: 3, with_terminal: 3, orphans: 1 }, { nodes: 3, with_terminal: 3, missing_parent: 1 }, { nodes: 3, with_terminal: 3, cycle_refused: 1 }, { nodes: 3 }]) {
    const i = v.coverageInfo(c)
    assert.equal(i.complete, false)
    assert.doesNotMatch(i.text, /^Complete/)
    assert.match(i.text, /[Pp]artial/)
  }
  const ok = v.coverageInfo({ nodes: 3, with_terminal: 3, orphans: 0, missing_parent: 0, cycle_refused: 0 })
  assert.equal(ok.complete, true)
  assert.match(v.execStory({ nodes: [n({})], coverage: { nodes: 1, with_terminal: 0 } }).text, /partial/)
})

test('a team is structure, distinguishable from an agent', () => {
  assert.equal(v.isStructural(n({ type: 'team' })), true)
  assert.equal(v.isStructural(n({ type: 'agent' })), false)
  assert.notEqual(v.typeLabel('team'), v.typeLabel('agent'))
  assert.match(v.typeLabel('team'), /structure/)
  assert.match(v.nodeDetail(n({ type: 'team' }), []).structuralNote, /structure/)
  assert.equal(v.nodeDetail(n({ type: 'agent' }), []).structuralNote, '')
})

test('unknown cost is never shown as $0', () => {
  assert.equal(v.costText(null, 'unknown'), 'cost unknown')
  assert.equal(v.costText({}, 'measured'), 'cost unknown')
  assert.equal(v.costText({ cost_usd: 0 }, 'unknown'), 'cost unknown')
  assert.equal(v.costText({ cost_usd: 0 }, 'measured'), '$0.00')
  assert.equal(v.costText({ cost_usd: 1.234 }, 'inferred'), '~$1.23 (inferred)')
  assert.match(v.costText({ cost_usd: 1 }, 'partial'), /at least \$1\.00/)
  assert.equal(v.tokensText(null), 'tokens unknown')
})

test('tree: parents, missing parent root, cycle cut, sort, collapse', () => {
  const nodes = [n({ exec_id: 'a' }), n({ exec_id: 'c', parent: 'a' }), n({ exec_id: 'b', parent: 'a', status: 'failed' }), n({ exec_id: 'o', parent: 'gone' }), n({ exec_id: 'p', parent: 'q' }), n({ exec_id: 'q', parent: 'p' })]
  const f = v.buildTree(nodes)
  assert.equal(f.find(t => t.node.exec_id === 'a').children.length, 2)
  assert.equal(f.find(t => t.node.exec_id === 'o').root_reason, 'missing_parent')
  assert.ok(f.some(t => t.root_reason === 'cycle'))
  assert.equal(v.flatten(v.buildTree(nodes, { sort: 'status' })).find(t => t.depth === 1).node.exec_id, 'b')
  assert.equal(v.flatten(f, new Set(['a'])).filter(t => t.depth === 1).length, 0)
})

test('filters: query only for fixed values, match keeps ancestors', () => {
  assert.equal(v.filterQuery({}), '')
  assert.equal(v.filterQuery({ status: 'denied', type: 'bogus' }), '?status=denied')
  assert.equal(v.filterQuery({ tool: 'bash', retries: 'yes' }), '?retries=yes&tool=bash')
  const nodes = [n({ exec_id: 'a', type: 'agent' }), n({ exec_id: 'b', parent: 'a', status: 'denied' }), n({ exec_id: 'c', parent: 'a' })]
  const r = v.filterNodes(nodes, { status: 'denied' })
  assert.deepEqual(r.nodes.map(x => x.exec_id), ['a', 'b'])
  assert.deepEqual([...r.match], ['b'])
  assert.deepEqual(v.toolNames([n({ label: 'z' }), n({ label: 'a' }), n({ label: 'a' })]), ['a', 'z'])
  assert.equal(v.matches(n({ type: 'approval', status: 'rejected' }), { approval: 'approved' }), false)
})

test('timeline: row per attempt, node without attempts not dropped', () => {
  const rows = v.timelineRows(v.buildTree([n({ exec_id: 'a', attempts: [{ attempt: 1, duration_ms: 100 }, { attempt: 2, duration_ms: 50, retry_layer: 'tool' }] }), n({ exec_id: 'b' })]))
  assert.equal(rows.length, 3)
  assert.equal(rows[0].pct, 100)
  assert.equal(rows[2].duration_ms, null)
  assert.equal(rows[2].pct, 0)
})

test('approval decision is distinct from resumption', () => {
  const rej = n({ type: 'approval', status: 'resumed', decision: 'rejected', resumed: true, approvals: [{ phase: 'requested' }, { phase: 'rejected' }, { phase: 'resumed' }] })
  const t = v.approvalText(rej)
  assert.match(t, /Rejected by approver, then resumed/)
  assert.doesNotMatch(t, /Approved/)
  assert.equal(v.approvalTone(rej), 'warn')
  assert.equal(v.approvalText(n({ type: 'approval', status: 'resumed', decision: 'approved', resumed: true })), 'Approved, then resumed')
  assert.doesNotMatch(v.approvalText(n({ type: 'approval', status: 'resumed', decision: 'none' })), /Approved|Rejected/)
  assert.equal(v.approvalText(n({ type: 'approval', status: 'waiting', decision: 'requested' })), 'Waiting for approval')
  assert.equal(v.statusLabel('resumed'), 'Resumed')
  assert.equal(v.matches(rej, { approval: 'rejected' }), true)
  assert.equal(v.matches(rej, { approval: 'approved' }), false)
})

test('waiting for approval is worded apart from no recorded end', () => {
  const w = v.coverageInfo({ nodes: 5, with_terminal: 3, waiting: 2 })
  assert.equal(w.complete, false)
  assert.match(w.text, /2 still waiting for approval/)
  assert.doesNotMatch(w.text, /no recorded end/)
  const both = v.coverageInfo({ nodes: 5, with_terminal: 2, waiting: 1 })
  assert.match(both.text, /1 still waiting for approval; 2 of 5 nodes have no recorded end/)
})

test('detail basis wording is true for embedded hooks', () => {
  assert.equal(v.nodeDetail(n({ basis: 'observed' }), []).basis, 'Observed by a framework hook')
  assert.equal(v.nodeDetail(n({ basis: 'explicit' }), []).basis, 'Reported by the application through the lifecycle API')
})

test('the story names rejected approvals even when the workflow segment ended succeeded', () => {
  const st = v.execStory({ coverage: { nodes: 2, with_terminal: 2 }, nodes: [n({ type: 'workflow', status: 'succeeded' }), n({ exec_id: 'a', type: 'approval', status: 'resumed', decision: 'rejected' })] })
  assert.match(st.text, /1 approval rejected/)
})

test('a resumed paused segment is complete by continuation, a rejection reported by the app is shown as a stop', () => {
  const c = v.coverageInfo({ nodes: 5, with_terminal: 5, waiting: 0, resumed: 2 })
  assert.equal(c.complete, true)
  assert.match(c.text, /Complete: all 5 nodes have a recorded end\. 2 paused segments were resumed after approval/)
  assert.doesNotMatch(c.text, /waiting/)
  assert.equal(v.coverageInfo({ nodes: 3, with_terminal: 2, waiting: 1, resumed: 1 }).complete, false)
  assert.match(v.statusLabel('paused_resumed'), /Paused for approval, then resumed/)
  assert.equal(v.nodeStatusText(n({ type: 'workflow', status: 'succeeded', outcome: 'rejected' })), 'Stopped: rejected (reported by the application)')
  assert.equal(v.nodeStatusTone(n({ type: 'workflow', status: 'succeeded', outcome: 'rejected' })), 'warn')
  assert.equal(v.nodeStatusText(n({ type: 'workflow', status: 'succeeded', outcome: 'none' })), 'Succeeded')
  assert.equal(v.nodeDetail(n({ type: 'workflow', status: 'succeeded', outcome: 'rejected' }), []).status, 'Stopped: rejected (reported by the application)')
  const st = v.execStory({ coverage: { nodes: 1, with_terminal: 1 }, nodes: [n({ type: 'workflow', status: 'succeeded', outcome: 'rejected' })] })
  assert.match(st.text, /1 stopped by a rejection \(reported by the application\)/)
  assert.equal(st.tone, 'warn')
})

test('approval=waiting matches approvals and segments that are still paused, not continued ones', () => {
  const f = { approval: 'waiting' }
  assert.equal(v.matches(n({ type: 'approval', status: 'waiting', decision: 'requested' }), f), true)
  assert.equal(v.matches(n({ type: 'agent', status: 'waiting', terminal: false }), f), true)
  assert.equal(v.matches(n({ type: 'workflow', status: 'paused_resumed', terminal: true }), f), false)
  assert.equal(v.matches(n({ type: 'workflow', status: 'succeeded', terminal: true }), f), false)
  assert.equal(v.matches(n({ type: 'agent', status: 'waiting', terminal: false }), { approval: 'rejected' }), false)
})

test('a proxy view is partial by construction, worded as seen by the proxy, with a fixed banner', () => {
  const data = { source: 'proxy', not_observed: ['teams', 'approvals', 'retries', 'tool_outcomes'], coverage: { nodes: 3, with_terminal: 3, orphans: 0, missing_parent: 0, cycle_refused: 0, partial_reason: 'Partial view from the proxy: x.' }, nodes: [{ exec_id: 'a', type: 'workflow', status: 'incomplete' }] }
  const c = v.coverageInfo(data.coverage)
  assert.equal(c.complete, false) // even with every node ended and nothing orphaned
  assert.match(c.text, /^Partial view from the proxy/)
  assert.equal(v.execStory(data).basis, 'partial')
  assert.equal(v.isProxyView(data), true)
  assert.match(v.proxyBanner(data), /^Partial view from the proxy: it sees requests, sub-runs and recorded tool calls, not teams, approvals or retries\./)
  assert.match(v.proxyBanner(data), /tool outcomes/)
  assert.equal(v.proxyBanner({ source: 'embedded' }), '')
  assert.equal(v.proxyBanner(null), '')
  assert.equal(v.nodeDetail({ exec_id: 'x', type: 'model_call', basis: 'proxy' }, []).basis, 'Seen by the proxy')
  assert.equal(v.coverageInfo({ nodes: 2, with_terminal: 2, orphans: 0, missing_parent: 0, cycle_refused: 0 }).complete, true) // embedded unchanged
})
