import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync, readdirSync, statSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { join } from 'node:path'
import { REGISTER, captureIds, captureItem, captureEntry, noDataText, registerProblems, registerMarkdown, whereGroup, costGroup, WHERE_GROUPS } from './registry.js'

const SRC = fileURLToPath(new URL('../..', import.meta.url))
const CAPTURE_DIR = fileURLToPath(new URL('.', import.meta.url))
function walk(dir, out = []) {
  for (const f of readdirSync(dir)) {
    const p = join(dir, f)
    if (statSync(p).isDirectory()) walk(p, out)
    else if (/\.(jsx|js)$/.test(f) && !/\.test\.js$/.test(f) && !p.startsWith(CAPTURE_DIR)) out.push(p)
  }
  return out
}
const source = walk(SRC).map((p) => readFileSync(p, 'utf8')).join('\n')

test('register: ids are unique and every entry has board, element, why, enable, where and cost', () => {
  assert.deepEqual(registerProblems(), [])
  assert.equal(new Set(captureIds()).size, captureIds().length)
  for (const e of REGISTER) assert.ok(!/\d{2,}%|\$\d/.test(e.why), `${e.id}: a reason must not carry a number`)
})

test('register: an unknown id is visible, not hidden', () => {
  assert.equal(captureItem('nope'), null)
  assert.equal(noDataText('nope').title, 'No data available')
  assert.match(captureEntry('nope.nope').reason, /unregistered/)
  assert.equal(registerProblems([{ id: 'a' }, { id: 'a', board: 'b', element: 'e', why: 'w', enable: 'x', where: 'y', cost: 'z' }]).length > 0, true)
})

test('register: every reason reads as a not-captured line', () => {
  for (const e of REGISTER) assert.match(noDataText(e.id).why, /^(Not|No)\b/, e.id)
})

test('register: every id used by a screen is registered, and every entry is used by a screen', () => {
  const used = new Set()
  const patterns = [
    /(?:NoData|NoCell)\b[^>]*?\bid=(?:"([^"]+)"|\{'([^']+)'\})/g,
    /\b(?:noDataId|noData)=(?:"([^"]+)"|\{'([^']+)'\})/g,
    /\b(?:noDataText|captureEntry|captureItem)\('([^']+)'\)/g,
    /\b(?:capture|noData|noDataId):\s*'([^']+)'/g,
  ]
  for (const re of patterns) for (const m of source.matchAll(re)) used.add(m[1] || m[2])
  for (const id of used) assert.ok(captureItem(id), `unregistered capture id ${id}`)
  const unused = captureIds().filter((id) => !(source.includes(`'${id}'`) || source.includes(`"${id}"`) || source.includes(`\`${id}\``)))
  assert.deepEqual(unused, [], 'register entries that no screen uses')
})

test('register: grouping covers every entry', () => {
  for (const e of REGISTER) {
    assert.ok(WHERE_GROUPS.includes(whereGroup(e)), e.id)
    assert.ok(['none', 'low', 'medium', 'high'].includes(costGroup(e)), e.id)
  }
})

test('register: the markdown register in docs matches the code', () => {
  const doc = readFileSync(fileURLToPath(new URL('../../../../docs/reference/data-capture-register.md', import.meta.url)), 'utf8').split(String.fromCharCode(13)).join('')
  assert.equal(doc.trim(), registerMarkdown().trim(), 'run: npm run gen:capture')
  for (const e of REGISTER) assert.ok(doc.includes(`\`${e.id}\``), e.id)
})
