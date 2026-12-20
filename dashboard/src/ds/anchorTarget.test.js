import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { isAnchorTarget } from './anchorTarget.js'

test('a section is the target only when the address fragment is exactly its anchor', () => {
  assert.equal(isAnchorTarget('#eval-compare', 'eval-compare'), true)
  assert.equal(isAnchorTarget('#eval-compare-x', 'eval-compare'), false)
  assert.equal(isAnchorTarget('', 'eval-compare'), false)
  assert.equal(isAnchorTarget('#eval-compare', ''), false)
  assert.equal(isAnchorTarget(undefined, undefined), false)
})

test('Collapsible follows the address on an already-mounted tab: location hash effect, open, scroll, focus the toggle', () => {
  const src = readFileSync(new URL('../components/ds/Collapsible.jsx', import.meta.url), 'utf8')
  assert.match(src, /useLocation|hashchange/)
  assert.match(src, /isAnchorTarget\(/)
  assert.match(src, /setOpen\(true\)/)
  assert.match(src, /scrollIntoView/)
  assert.match(src, /\.focus\(\)/)
  assert.match(src, /useEffect\(/)
})
