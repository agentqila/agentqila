import test from 'node:test'
import assert from 'node:assert/strict'
import { readdirSync, readFileSync, statSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { labelOf } from './navLayout.js'

// The page at /guard is called Safety in the sidebar, so every sentence that points at the PAGE says Safety. "Guard" stays the name of the
// rules (the first tab of Safety, "Guard rules", "Guard fired"). A sentence that sends a person to the page must not use the other name.
const SRC = fileURLToPath(new URL('..', import.meta.url))
function walk(dir, out = []) {
  for (const f of readdirSync(dir)) {
    if (f === 'wasm') continue
    const p = join(dir, f)
    if (statSync(p).isDirectory()) walk(p, out)
    else if (/\.(jsx|js)$/.test(f) && !/\.test\.js$/.test(f)) out.push(p)
  }
  return out
}

test('the nav calls the page Safety', () => { assert.equal(labelOf('guard'), 'Safety') })

test('no sentence sends a person to "the Guard page" or "Open Guard": the page is Safety', () => {
  const bad = []
  for (const p of walk(SRC)) {
    const text = readFileSync(p, 'utf8').split(/\r?\n/)
    text.forEach((line, i) => {
      if (/^\s*(\/\/|\/\*|\*)/.test(line)) return   // comments are for developers
      if (/(Open|View in|Review in|on the|see the|See the) (the )?Guard( page)?\b(?! rules| tab| strip)/.test(line)) bad.push(`${p.slice(SRC.length)}:${i + 1}`)
    })
  }
  assert.deepEqual(bad, [])
})
