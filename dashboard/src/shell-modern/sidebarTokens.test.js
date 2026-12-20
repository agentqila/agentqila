// The sidebar's colours are the scope-tree wireframe's modern skin, as tokens, in both themes.
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'

const css = readFileSync(join(fileURLToPath(new URL('../..', import.meta.url)), 'src', 'shell-modern', 'modern.css'), 'utf8')

test('wireframe tokens: light and dark', () => {
  assert.match(css, /--st-accent:#0369a1; --st-accent-bg:#e0f2fe/)
  assert.match(css, /--st-hover:#f1f2f6/)
  assert.match(css, /--st-accent:#7dd3fc; --st-accent-bg:#0c2a3d/)
  assert.match(css, /--st-hover:#1d212b/)
  assert.match(css, /--dept-0:#6366f1; --dept-1:#0ea5e9/)
})
test('selected row: accent pill and text, no ancestor or group-glyph treatment', () => {
  assert.match(css, /\.mx-st-row\.node\.cur\{background:var\(--st-accent-bg\);color:var\(--st-accent\);font-weight:500\}|\.mx-st-row\.node\.cur\{background:var\(--st-accent-bg\)/)
  assert.doesNotMatch(css, /mx-st-gg|\.mx-st-row\.anc/)
  assert.doesNotMatch(css, /@container st/)
})
