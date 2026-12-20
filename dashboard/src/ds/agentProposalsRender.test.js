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
  const dir = mkdtempSync(join(tmpdir(), 'cc-agent-prop-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import {renderToString} from 'react-dom/server'
import {MemoryRouter} from 'react-router-dom'
import Banner from ${P('components', 'ds', 'AgentProposalsBanner.jsx')}
import Switch from ${P('components', 'ds', 'AgentAutoRegisterSwitch.jsx')}
const R = el => renderToString(<MemoryRouter>{el}</MemoryRouter>)
const out = {}
${body}
console.log('@@'+JSON.stringify(out))`)
    await require('esbuild').build({ entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'),
      platform: 'node', format: 'cjs', jsx: 'automatic', logLevel: 'error', nodePaths: [join(dash, 'node_modules')] })
    writeFileSync(join(dir, 'run.cjs'), `global.localStorage={getItem:()=>null,setItem(){},removeItem(){}};require('./out.cjs')`)
    const text = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', maxBuffer: 4e6 })
    return JSON.parse(text.split('@@').pop())
  } finally { rmSync(dir, { recursive: true, force: true }) }
}

test('pending agents: id, application, framework, plain explanation, Approve/Dismiss only for admins; nothing pending renders nothing', async () => {
  const out = await render(`
const ps = [{agent:'writer',application_id:'app1',application_name:'Support',framework:'langgraph',sdk_version:'0.3',state:'pending',seen_count:3,last_seen:'2026-12-02T10:00:00+00:00'},{agent:'old',state:'dismissed',seen_count:1}]
out.admin = R(<Banner proposals={ps} canAct onApprove={()=>{}} onDismiss={()=>{}} />)
out.viewer = R(<Banner proposals={ps} canAct={false} />)
out.none = R(<Banner proposals={[ps[1]]} canAct />)
out.empty = R(<Banner proposals={undefined} canAct />)`)
  assert.ok(out.admin.includes('data-testid="agent-proposals"') && out.admin.replace(/<!-- -->/g, '').includes('Pending agents (1)'))
  assert.ok(out.admin.includes('writer') && out.admin.includes('Support') && out.admin.includes('langgraph') && out.admin.includes('SDK 0.3'))
  assert.ok(out.admin.includes('>Approve<') && out.admin.includes('>Dismiss<') && out.admin.includes('Awaiting approval'))
  assert.ok(out.admin.includes('does not grant access to any tool'))
  assert.ok(!out.admin.includes('agent-proposal-old'))
  assert.ok(!out.viewer.includes('>Approve<') && !out.viewer.includes('>Dismiss<') && out.viewer.includes('administrator approves or dismisses'))
  assert.equal(out.none, '')
  assert.equal(out.empty, '')
})

test('auto-register switch: off by default wording, enabled only for admins, state spelled out', async () => {
  const out = await render(`
out.off = R(<Switch enabled={false} canAct onChange={()=>{}} />)
out.on = R(<Switch enabled canAct onChange={()=>{}} />)
out.viewer = R(<Switch enabled={false} canAct={false} onChange={()=>{}} />)`)
  assert.ok(out.off.includes('data-testid="agent-auto-register"') && out.off.includes('Off (default)') && !out.off.includes('checked=""') && !out.off.includes('disabled=""'))
  assert.ok(out.on.includes('checked=""') && out.on.includes('never auto-registered'))
  assert.ok(out.viewer.includes('disabled=""') && out.viewer.includes('Only a workspace administrator'))
})
