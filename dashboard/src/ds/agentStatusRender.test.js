import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const dash = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(dash, 'package.json'))

test('agent status separates contact, retrieved configuration and application execution evidence', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-agent-status-'))
  try {
    const panel = JSON.stringify(join(dash, 'src/components/ds/AgentStatusPanel.jsx').replaceAll('\\', '/'))
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import {renderToString} from 'react-dom/server'
import {MemoryRouter} from 'react-router-dom'
import Panel from ${panel}
const row = {application_id:'app_one',application_name:'Support',environment:'production',integration_mode:'embedded',
application_status:'active',agent_id:'researcher',registered:true,connection:'connected',last_seen:'2026-11-14T00:00:00Z',
expected_config_version:3,expected_workspace_config_version:2,instance_count:1,connected_instances:1,current_instances:0,evaluation:{enabled:false,metrics:{faithfulness:{threshold:.9}}},
latest_application_run_id:'run_one',instances:[{instance_id:'instance_one',sdk_version:'python/test',connection:'connected',config_version:2,
workspace_config_version:2,health:{open_calls:0,queued_records:4,retry_batches:1,records_dropped:2,records_uploaded:10}}]}
row.onboarding={stage:'first_run_captured',label:'First run captured',next_step:'record_evaluation',online_claim:true,evidence:{heartbeat:true,runs:1,tool_events:2,evaluations:0}}
row.sdk_version='python/test'
row.policy_inheritance={department:{department_id:'dep_one',policy_version:4,policy:{requirements:{metrics:{groundedness:{threshold:.8}}}}},workspace_config_version:2}
globalThis.__presence={server_time:1,agents:[row,{...row,agent_id:'writer',connection:'unknown',last_seen:null,instance_count:0,instances:[],
onboarding:{stage:'awaiting_connection',label:'Awaiting connection',next_step:'start_runtime_and_connect',online_claim:false,evidence:{heartbeat:false,runs:0,tool_events:0,evaluations:0}}},
{...row,agent_id:null,integration_mode:'proxy',connection:'unknown',onboarding:{stage:'proxy_activity_seen',label:'Proxy activity seen (not an online signal)',next_step:null,online_claim:false,evidence:{heartbeat:false,runs:3,tool_events:0,evaluations:0}}}]}
console.log('@@'+renderToString(<MemoryRouter><Panel workspace="ws_one" department="Finance"/></MemoryRouter>))`)
    await require('esbuild').build({ entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'),
      platform: 'node', format: 'cjs', jsx: 'automatic', logLevel: 'error', nodePaths: [join(dash, 'node_modules')],
      plugins: [{ name: 'presence-read', setup(build) {
        build.onResolve({ filter: /\/useLoad$/ }, () => ({ path: 'presence-read', namespace: 'presence' }))
        build.onLoad({ filter: /.*/, namespace: 'presence' }, () => ({ contents: 'export default () => [{data:globalThis.__presence,loading:false,error:""},()=>{}]' }))
      } }] })
    writeFileSync(join(dir, 'run.cjs'), `global.localStorage={getItem:()=>null,setItem(){},removeItem(){}};require('./out.cjs')`)
    const html = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', maxBuffer: 4e6 })
    for (const value of ['Connected', 'Awaiting connection', '0/1 connected instances current', 'python/test', 'Finance',
      'queued records:', 'faithfulness', '/w/ws_one/runs/run_one', 'Latest application run', 'not proof that a particular named agent executed', 'First run captured',
      'No evaluation recorded yet', 'Unknown (no heartbeat)', 'rt.connect(agent=...)', 'Proxy activity seen (not an online signal)',
      'policy v4', 'groundedness ≥ 0.8', 'SDK python/test']) assert.ok(html.includes(value), value)
    assert.ok(!html.includes('Healthy'))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})

async function renderRows(rowsSource) {
  const dir = mkdtempSync(join(tmpdir(), 'cc-agent-status-'))
  try {
    const panel = JSON.stringify(join(dash, 'src/components/ds/AgentStatusPanel.jsx').replaceAll('\\', '/'))
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import {renderToString} from 'react-dom/server'
import {MemoryRouter} from 'react-router-dom'
import Panel from ${panel}
const base = {application_id:'app_p',application_name:'Proxied',environment:'production',integration_mode:'proxy',application_status:'active',
agent_id:'planner',registered:true,connection:'unknown',connected_instances:0,current_instances:0,instance_count:0,instances:[],last_seen:null,
expected_config_version:1,expected_workspace_config_version:0,evaluation:{},latest_application_run_id:null,
onboarding:{stage:'proxy_activity_seen',label:'Proxy activity seen (not an online signal)',next_step:null,online_claim:false,evidence:{heartbeat:false,runs:3,tool_events:0,evaluations:0}}}
globalThis.__presence={server_time:1,agents:${rowsSource}}
console.log('@@'+renderToString(<MemoryRouter><Panel workspace="ws_one"/></MemoryRouter>))`)
    await require('esbuild').build({ entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'),
      platform: 'node', format: 'cjs', jsx: 'automatic', logLevel: 'error', nodePaths: [join(dash, 'node_modules')],
      plugins: [{ name: 'presence-read', setup(build) {
        build.onResolve({ filter: /\/useLoad$/ }, () => ({ path: 'presence-read', namespace: 'presence' }))
        build.onLoad({ filter: /.*/, namespace: 'presence' }, () => ({ contents: 'export default () => [{data:globalThis.__presence,loading:false,error:""},()=>{}]' }))
      } }] })
    writeFileSync(join(dir, 'run.cjs'), `global.localStorage={getItem:()=>null,setItem(){},removeItem(){}};require('./out.cjs')`)
    return execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', maxBuffer: 4e6 }).replaceAll('<!-- -->', '')
  } finally { rmSync(dir, { recursive: true, force: true }) }
}

const activity = "{...base,proxy_activity:{state:'recent_activity',label:'Proxied request in the last 15 min',online_claim:false,evidence:{last_request_age_s:120,runs_24h:2,requests_24h:5}}}"

test('renders proxy activity label and counts', async () => {
  const html = await renderRows(`[${activity}]`)
  for (const value of ['data-testid="proxy-activity"', 'Proxied request in the last 15 min', 'Last proxied request 2 min ago', '2 runs, 5 requests in 24 h',
    'Not measured for proxied agents', 'Proxy traffic shows activity, not that an agent is online.',
    'Proxied agents show their last proxied request, never an online state.']) assert.ok(html.includes(value), value)
})

test('never says Connected for a proxy row with recent activity', async () => {
  const html = await renderRows(`[${activity}]`)
  assert.ok(!/Connected|Online/.test(html.replace('Connected: seen within', '')), 'no connected or online wording')
})

test("no longer renders 'proxy presence unavailable'", async () => {
  const html = await renderRows(`[${activity}, {...base, agent_id:null}]`)
  assert.ok(!html.includes('proxy presence unavailable'))
  assert.ok(!html.includes('Unknown (no heartbeat)'))
})

test('embedded rows render unchanged', async () => {
  const html = await renderRows("[{...base,integration_mode:'embedded',connection:'unknown'}]")
  assert.ok(html.includes('Unknown (no heartbeat)'))
  assert.ok(!html.includes('data-testid="proxy-activity"'))
  assert.ok(!html.includes('Not measured for proxied agents'))
})

test('a client-label proxy row says it was seen through the proxy, not removed from configuration', async () => {
  const html = await renderRows(`[{...base,agent_id:'claude_code',registered:false,proxy_activity:{state:'activity_today',label:'Proxied requests in the last 24 h',online_claim:false,evidence:{last_request_age_s:4000,runs_24h:1,requests_24h:2}}}]`)
  assert.ok(html.includes('Seen through the proxy'))
  assert.ok(!html.includes('Removed from configuration'))
})
