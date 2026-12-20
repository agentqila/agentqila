// S12 (plan 2026-11-08-every-page-tells-a-story): the classic pages are legacy, so they get a Why and links only: every
// /classic route has a Why, and each page renders inside ClassicPage (Why + "Open the run page"), in a workspace too.
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { pageWhy } from './pageWhy.js'

const app = readFileSync(new URL('../App.jsx', import.meta.url), 'utf8')
const classic = [...new Set([...app.matchAll(/\['(classic\/[a-z-]+)'/g)].map((m) => m[1]))]

test('the app declares the four classic pages, each with a Why (also under /w/<ws>)', () => {
  assert.deepEqual(classic.sort(), ['classic/agent-run', 'classic/context-analytics', 'classic/handoffs', 'classic/trace'])
  for (const c of classic) { assert.ok(pageWhy(`/${c}`), c); assert.ok(pageWhy(`/w/ws1/${c}`), c) }
})

test('every classic page renders inside ClassicPage (Why + "Open the run page instead")', () => {
  for (const f of ['AgentRun', 'AgentHandoffs', 'ExecutionTrace', 'ContextAnalytics']) {
    const src = readFileSync(new URL(`../pages/${f}.jsx`, import.meta.url), 'utf8')
    assert.ok(src.includes(`export default function ${f}(props) {
  return <ClassicPage><${f}Body {...props} /></ClassicPage>`), f)
  }
})
