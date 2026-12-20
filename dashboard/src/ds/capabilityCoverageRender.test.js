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
  const dir = mkdtempSync(join(tmpdir(), 'cc-capcov-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import {renderToString} from 'react-dom/server'
import {MemoryRouter} from 'react-router-dom'
import { CapabilityCoverageView as View } from ${P('components', 'ds', 'CapabilityCoverage.jsx')}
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

const PAYLOAD = `{
  totals: { observability: {covered:12,gap:6,not_supported:2,not_applicable:0,pct:66.7,status:'ok'}, compression: {covered:0,gap:0,not_supported:0,not_applicable:3,pct:0,status:'no_data'} },
  trend: [{day:'2026-11-01',angle:'observability',pct:50},{day:'2026-11-08',angle:'observability',pct:60}],
  subjects: [
    {kind:'agent',id:'writer',application_id:'app1',application_name:'Support',mode:'proxy',department:'ops',cells:{observability:{state:'covered',reason:'evidence'},data_guard:{state:'not_supported',reason:'guard_not_visible'},tool_governance:{state:'gap',reason:'off'}}},
    {kind:'tool',id:'search',application_id:'app1',application_name:'Support',mode:'proxy',department:'ops',cells:{compression:{state:'not_applicable',reason:'not_applicable'}}},
  ]}`

test('totals, reasons, not applicable, selects', async () => {
  const out = await render(`const p = ${PAYLOAD}
out.full = R(<View data={p} params={{}} onParams={()=>{}} />)`)
  const h = out.full.replace(/<!-- -->/g, '')
  assert.ok(h.includes('data-testid="capability-coverage"') && h.includes('Capability coverage'))
  assert.ok(h.includes('12 of 18 (67%) · 2 not supported'))
  assert.ok(h.includes('cannot see this traffic in this integration mode'))
  assert.ok(h.includes('Not applicable'))
  assert.ok((h.match(/<select/g) || []).length === 3 && !h.includes('type="text"'))
  assert.ok(h.includes('Up 10 points over 7 days') && h.includes('Trend covers the whole workspace over the last 30 days.'))
})

test('no subjects: empty state, no percentage', async () => {
  const out = await render(`const p = {subjects:[],trend:[],totals:{observability:{covered:0,gap:0,not_supported:0,not_applicable:0,pct:0,status:'no_data'}}}
out.empty = R(<View data={p} params={{}} onParams={()=>{}} />)
out.err = R(<View error="x" onRetry={()=>{}} params={{}} onParams={()=>{}} />)`)
  assert.ok(out.empty.includes('No agents or tools registered yet. Connect an agent to see its coverage.'))
  assert.ok(out.empty.includes('No data') && !out.empty.includes('%'))
  assert.ok(out.err.includes('Capability coverage could not be loaded') && out.err.includes('Retry'))
})

test('error keeps the selects and Retry; filtered-empty message; All first', async () => {
  const out = await render(`const opts = {application:[{value:'app1',label:'Support'}],mode:['proxy'],department:['ops']}
out.err = R(<View error="x" onRetry={()=>{}} params={{mode:'proxy'}} onParams={()=>{}} options={opts} />)
out.fe = R(<View data={{subjects:[],trend:[],totals:{}}} params={{mode:'proxy'}} onParams={()=>{}} options={opts} />)
out.full = R(<View data={${PAYLOAD}} params={{}} onParams={()=>{}} />)`)
  assert.equal((out.err.match(/<select/g) || []).length, 3)
  assert.ok(out.err.includes('Capability coverage could not be loaded') && out.err.includes('Retry'))
  assert.ok(out.fe.includes('No agents or tools match these filters.') && !out.fe.includes('registered yet') && (out.fe.match(/<select/g) || []).length === 3)
  assert.ok(out.full.includes('<select') && (out.full.match(/<select[^>]*>\s*<option value="" selected="">All<\/option>/g) || []).length === 3)
})

test('trend hidden under a filter or days != 30; tools line when filtered; no department select without departments', async () => {
  const out = await render(`const p = ${PAYLOAD}
out.filtered = R(<View data={p} params={{mode:'proxy'}} onParams={()=>{}} />)
out.days = R(<View data={{...p, days: 7}} params={{}} onParams={()=>{}} />)
out.plain = R(<View data={{...p, days: 30}} params={{}} onParams={()=>{}} />)
out.nodept = R(<View data={{...p, subjects: p.subjects.map(s => ({...s, department: ''}))}} params={{}} onParams={()=>{}} />)`)
  for (const k of ['filtered', 'days']) assert.ok(!out[k].includes('capcov-trend-') && !out[k].includes('Trend covers the whole workspace'), k)
  assert.ok(out.filtered.includes('Tools are workspace-wide and are not filtered.'))
  assert.ok(!out.days.includes('Tools are workspace-wide') && !out.plain.includes('Tools are workspace-wide'))
  assert.ok(out.plain.includes('Trend covers the whole workspace over the last 30 days.') && out.plain.includes('capcov-trend-'))
  assert.ok(!out.nodept.includes('capcov-filter-department') && out.nodept.includes('capcov-filter-mode'))
})
