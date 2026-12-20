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

test('investigation mounts without content capture and presents honest imported evidence', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-workbench-'))
  try {
    const component = JSON.stringify(join(DASH, 'src/components/WorkbenchInvestigation.jsx').replaceAll('\\', '/'))
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import Workbench, { InvestigationReport, reportForDisplay } from ${component}
const report = {schema:1, summary:{finding:'candidate_improved_this_case', baseline_passed:0, baseline_trials:3,
candidate_passed:3,candidate_trials:3,independent_cases:1,promotion_allowed:false,case_digest:'a'.repeat(64)},
trials:[{arm:'candidate',trial:0,score:1,model_calls:2,fixture_calls:1,latency_ms:12,prompt_tokens:null,completion_tokens:null}]}
let refused = false
try { reportForDisplay({...report,summary:{...report.summary,promotion_allowed:true}}) } catch { refused = true }
let malformedRefused = false
try { reportForDisplay({...report,trials:[null]}) } catch { malformedRefused = true }
console.log(JSON.stringify({empty:renderToStaticMarkup(<Workbench />), report:renderToStaticMarkup(<InvestigationReport report={reportForDisplay(report)}/>), refused, malformedRefused}))
`)
    await require('esbuild').build({ entryPoints:[join(dir, 'entry.jsx')], bundle:true, outfile:join(dir, 'out.cjs'),
      platform:'node', format:'cjs', logLevel:'error', nodePaths:[join(DASH, 'node_modules')], jsx:'automatic' })
    const result = JSON.parse(execFileSync(process.execPath, [join(dir, 'out.cjs')], { encoding:'utf8' }).trim())
    assert.match(result.empty, /Content is not captured here/)
    assert.match(result.empty, /Baseline request A/)
    assert.match(result.empty, /file stays in this browser/)
    assert.match(result.report, /Candidate improved this case/)
    assert.match(result.report, /One independent case/)
    assert.match(result.report, /Insufficient evidence for production promotion/)
    assert.match(result.report, /not authenticated/)
    assert.match(result.report, /unknown \/ unknown/)
    assert.equal(result.refused, true)
    assert.equal(result.malformedRefused, true)
  } finally { rmSync(dir, { recursive:true, force:true }) }
})

test('workflow history shows origin, run counts, notices and the content-free diff; run link only when linked', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-wfcap-'))
  try {
    const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { MemoryRouter } from 'react-router-dom'
import { RevisionSummary, CaptureNotices, DefinitionDiff } from ${P('components', 'WorkflowHistory.jsx')}
import { WorkflowVersionLinks } from ${P('components', 'run', 'WorkflowVersionLink.jsx')}
const v = { version_id: 'b'.repeat(8), ordinal: 2, message_count: 0, event_count: 0, run_count: 3 }
console.log(JSON.stringify({
  captured: renderToStaticMarkup(<RevisionSummary v={{ ...v, origin: 'captured', last_run_counts: { message_count: 2, messages: { user: 1, assistant: 1 }, turns: 2, request_bytes: 10, response_bytes: 20, complete: false } }} />),
  supplied: renderToStaticMarkup(<RevisionSummary v={{ ...v, run_count: 1 }} />),
  notices: renderToStaticMarkup(<CaptureNotices notices={[{ code: 'content_cap_reached', occurrences: 1 }, { code: 'capture_content_sealed', occurrences: 4 }]} />),
  noNotices: renderToStaticMarkup(<CaptureNotices notices={[]} />),
  diff: renderToStaticMarkup(<DefinitionDiff diff={{ available: true, same: false, ordinal: 1, other_ordinal: 2, changed: ['tools'], tools_added_count: 1 }} />),
  link: renderToStaticMarkup(<MemoryRouter><WorkflowVersionLinks versions={[{ workflow_id: 'w1', version_id: 'v1', ordinal: 2 }]} /></MemoryRouter>),
  noLink: renderToStaticMarkup(<MemoryRouter><WorkflowVersionLinks versions={[]} /></MemoryRouter>),
}))
`)
    await require('esbuild').build({ entryPoints:[join(dir, 'entry.jsx')], bundle:true, outfile:join(dir, 'out.cjs'),
      platform:'node', format:'cjs', logLevel:'error', nodePaths:[join(DASH, 'node_modules')], jsx:'automatic' })
    const r = JSON.parse(execFileSync(process.execPath, [join(dir, 'out.cjs')], { encoding:'utf8' }).trim())
    assert.match(r.captured, /data-origin="captured"/)
    assert.match(r.captured, /reproduction, not exact replay/)
    assert.match(r.captured, /3 runs on this version/)
    assert.match(r.captured, /data-testid="workflow-run-counts"[^>]*>Last run: 2 messages \(1 user, 1 assistant\), 2 turns, request 10 B, response 20 B · incomplete/)
    assert.doesNotMatch(r.supplied, /workflow-run-counts/)
    assert.match(r.supplied, /data-origin="supplied"/)
    assert.match(r.supplied, /Supplied by a person · 1 run on this version/)
    assert.doesNotMatch(r.supplied, /reproduction/)
    assert.match(r.notices, /size cap/)
    assert.match(r.notices, /Sealed.*\(4 times\)/)
    assert.equal(r.noNotices, '')
    assert.match(r.diff, /Revision 1 → revision 2: Changed: tools\. Tools: 1 added\./)
    assert.match(r.link, /href="\/offline-eval\/setups\?workflow=w1&amp;version=v1"/)
    assert.match(r.link, /Workflow version 2/)
    assert.equal(r.noLink, '')
  } finally { rmSync(dir, { recursive: true, force: true }) }
})

test('workflow version approval: state names a person or rule; Promote only enabled when approved or the rule passes; policy admin-only', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-wfapp-'))
  try {
    const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { VersionApproval, ApprovalPolicySetting } from ${P('components', 'WorkflowHistory.jsx')}
const f = () => {}
const R = (state, canWrite = true) => renderToStaticMarkup(<VersionApproval state={state} canWrite={canWrite} busy={false} onLoad={f} onApprove={f} onPromote={f} />)
console.log(JSON.stringify({
  unloaded: R(undefined),
  manual: R({ policy: 'manual', approval: null, promotions: [] }),
  person: R({ policy: 'manual', approval: { digest: 'abcdef0123456789', approver_ref: 'r' }, promotions: [{ target: 'baseline' }] }),
  rule: R({ policy: 'rule', approval: null, rule: { approve: false, reason: 'new_tools' }, promotions: [] }),
  viewer: R({ policy: 'manual', approval: { digest: 'd', rule_id: 'same-agent-no-new-tools-v1' }, promotions: [] }, false),
  admin: renderToStaticMarkup(<ApprovalPolicySetting policy={{ policy: 'rule', options: ['manual', 'rule'] }} canConfig={true} busy={false} onChange={f} />),
  operator: renderToStaticMarkup(<ApprovalPolicySetting policy={{ policy: 'manual', options: ['manual', 'rule'] }} canConfig={false} busy={false} onChange={f} />),
  oddPolicy: renderToStaticMarkup(<ApprovalPolicySetting policy={{ policy: 'quorum', options: ['manual', 'rule'] }} canConfig={true} busy={false} onChange={f} />),
}))
`)
    await require('esbuild').build({ entryPoints:[join(dir, 'entry.jsx')], bundle:true, outfile:join(dir, 'out.cjs'),
      platform:'node', format:'cjs', logLevel:'error', nodePaths:[join(DASH, 'node_modules')], jsx:'automatic' })
    const r = JSON.parse(execFileSync(process.execPath, [join(dir, 'out.cjs')], { encoding:'utf8' }).trim())
    assert.match(r.unloaded, />Approval and promotion</)
    assert.match(r.manual, /data-approved="no"/)
    assert.match(r.manual, /A person must approve/)
    assert.match(r.manual, /<button disabled="">Promote<\/button>/)
    assert.match(r.manual, /Approve this version/)
    assert.match(r.person, /Approved by a person for digest abcdef012345/)
    assert.match(r.person, /Promoted to: baseline\./)
    assert.match(r.person, /<button>Promote<\/button>/)
    assert.doesNotMatch(r.person, /Approve this version/)
    assert.match(r.rule, /adds tools/)
    assert.match(r.rule, /<button disabled="">Promote<\/button>/)
    assert.match(r.viewer, /Approved by rule same-agent-no-new-tools-v1/)
    assert.match(r.viewer, /<button disabled="">Promote<\/button>/)
    assert.doesNotMatch(r.admin, /Only an administrator/)
    assert.match(r.operator, /<select[^>]*disabled=""/)
    assert.match(r.operator, /Only an administrator can change the approval policy/)
    // the choices come from the API's options; an unknown stored policy stays selected and flagged
    assert.match(r.admin, /<option value="manual">manual<\/option><option value="rule" selected="">rule \(same agent/)
    assert.match(r.oddPolicy, /<option value="quorum" selected="">quorum \(not a known option\)</)
    assert.match(r.oddPolicy, /data-testid="workflow-approval-policy-unknown"/)
  } finally { rmSync(dir, { recursive:true, force:true }) }
})
