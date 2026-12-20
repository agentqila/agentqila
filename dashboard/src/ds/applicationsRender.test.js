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
const P = (...a) => JSON.stringify(join(dash, 'src', ...a).replaceAll('\\', '/'))

async function render(body) {
  const dir = mkdtempSync(join(tmpdir(), 'cc-apps-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import {renderToString} from 'react-dom/server'
import {MemoryRouter} from 'react-router-dom'
import Overview, {ProposalsBanner} from ${P('components', 'ds', 'ApplicationsOverview.jsx')}
import {AgentsTable, RecentRuns} from ${P('components', 'ds', 'ApplicationAgents.jsx')}
import {RegistryTable, AgentSplit} from ${P('components', 'ds', 'AgentRegistry.jsx')}
const R = el => renderToString(<MemoryRouter>{el}</MemoryRouter>)
const out = {}
${body}
console.log('@@'+JSON.stringify(out))`)
    await require('esbuild').build({ entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'),
      platform: 'node', format: 'cjs', jsx: 'automatic', logLevel: 'error', nodePaths: [join(dash, 'node_modules')] })
    writeFileSync(join(dir, 'run.cjs'), `global.localStorage={getItem:()=>null,setItem(){},removeItem(){}};require('./out.cjs')`)
    const text = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', maxBuffer: 4e6 })
    return JSON.parse(text.slice(text.indexOf('@@') + 2))
  } finally { rmSync(dir, { recursive: true, force: true }) }
}

test('list shows usage columns, agents count, a link to the detail, and an empty state', async () => {
  const out = await render(`
const apps = [{application_id:'a1',name:'Support',environment:'production',status:'active',agents:{w:{},t:{}},usage:{runs:12,last_used:'2026-11-19T10:00:00+00:00',cost_usd:1.5,requests:40}},
 {application_id:'a2',name:'Batch',environment:'staging',status:'disabled',agents:{}}]
out.list = R(<Overview apps={apps} onOpen={()=>{}} />)
out.empty = R(<Overview apps={[]} onOpen={()=>{}} />)`)
  for (const v of ['Name', 'Environment', 'Status', 'Runs', 'Last used', 'Spend', 'Requests', 'Agents', 'Support', '$1.50', 'Nov 19, 2026', 'never', '>40<', '>12<']) assert.ok(out.list.includes(v), v)
  assert.ok(out.list.includes('<button'), 'name opens the detail')
  assert.ok(out.empty.includes('No applications in this workspace yet') && out.empty.includes('proposal'))
})

test('pending proposals: framework, plain explanation, Approve/Dismiss only for admins; none pending renders nothing', async () => {
  const out = await render(`
const ps = [{name:'langgraph-app',framework:'langgraph',sdk_version:'0.3',state:'pending',seen_count:4,last_seen:'2026-11-19T09:00:00+00:00'},{name:'old',framework:'crewai',state:'dismissed',seen_count:1}]
out.admin = R(<ProposalsBanner proposals={ps} canAct onApprove={()=>{}} onDismiss={()=>{}} />)
out.viewer = R(<ProposalsBanner proposals={ps} canAct={false} />)
out.none = R(<ProposalsBanner proposals={[ps[1]]} canAct />)`)
  assert.ok(out.admin.includes('langgraph') && out.admin.includes('Approve') && out.admin.includes('Dismiss'))
  assert.ok(out.admin.includes('does not grant access'))
  assert.ok(!out.admin.includes('crewai'))
  assert.ok(!out.viewer.includes('>Approve<') && out.viewer.includes('administrator approves'))
  assert.equal(out.none, '')
})

test('agents: badges, Register only for discovered agents and only for admins; runs link to /w/<ws>/runs/<id>', async () => {
  const out = await render(`
const data = {runs_read: 5, agents:[{agent:'writer',registered:true,runs:4,requests:9,cost_usd:0.5},{agent:'scout',registered:false,runs:2,requests:3,cost_usd:0}]}
out.admin = R(<AgentsTable data={data} canRegister onRegister={()=>{}} />)
out.viewer = R(<AgentsTable data={data} canRegister={false} onRegister={()=>{}} />)
out.runs = R(<RecentRuns workspace="ws1" data={{runs:[{run_id:'11111111-2222-3333-4444-555555555555',attributed_at:'2026-11-19T10:00:00+00:00',cost_usd:0.2,requests:3}]}} />)
out.noRuns = R(<RecentRuns workspace="ws1" data={{runs:[]}} />)`)
  assert.ok(out.admin.includes('Registered') && out.admin.includes('Discovered') && out.admin.includes('>Register<'))
  assert.equal(out.admin.split('>Register<').length - 1, 1)
  assert.ok(!out.viewer.includes('>Register<') && out.viewer.includes('Admin registers'))
  assert.ok(out.runs.includes('href="/w/ws1/runs/11111111-2222-3333-4444-555555555555"'))
  assert.ok(out.noRuns.includes('No run is attributed'))
})

test('shared agents: one workspace row listing its applications; the split shows each application share; link is a dropdown for admins only', async () => {
  const out = await render(`
const list = {agents:[{name:'summarizer',owner:'team-a',model:'m1',tools:[],applications:[{application_id:'a1',name:'Support'},{application_id:'a2',name:'Batch'}],usage:{runs:3,requests:7,cost_usd:1.25}}]}
const detail = {name:'summarizer',owner:'team-a',applications:[
  {application_id:'a1',name:'Support',environment:'production',linked:true,usage:{runs:1,requests:2,cost_usd:0.25,share_pct:20}},
  {application_id:'a2',name:'Batch',environment:'staging',linked:true,usage:{runs:2,requests:5,cost_usd:1,share_pct:80}}],usage:{runs:3,requests:7,cost_usd:1.25}}
const apps = [{application_id:'a1',name:'Support',status:'active'},{application_id:'a3',name:'Search',environment:'production',status:'active'},{application_id:'a4',name:'Off',status:'disabled'}]
out.table = R(<RegistryTable data={list} onOpen={()=>{}} />)
out.empty = R(<RegistryTable data={{agents:[]}} onOpen={()=>{}} />)
out.admin = R(<AgentSplit detail={detail} apps={apps} canLink onLink={()=>{}} onUnlink={()=>{}} />)
out.viewer = R(<AgentSplit detail={detail} apps={apps} canLink={false} />)`)
  for (const v of ['summarizer', 'team-a', 'Support, Batch', '>3<', '$1.25']) assert.ok(out.table.includes(v), v)
  assert.ok(out.empty.includes('No agents in this workspace yet'))
  for (const v of ['Support / production', 'Batch / staging', '80%', '20%', '$1.00']) assert.ok(out.admin.includes(v), v)
  assert.ok(out.admin.includes('<select') && out.admin.includes('Search / production') && !out.admin.includes('Off'))
  assert.ok(!out.admin.includes('>Support</option>'), 'already-linked applications are not offered')
  assert.ok(!out.viewer.includes('<select') && out.viewer.includes('80%'))
})
