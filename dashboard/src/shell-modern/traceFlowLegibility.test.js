// The pipeline flow graph must stay legible in the light theme: near-black solid text, no dimming of the node group, a minimum scale.
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const css = readFileSync(join(DASH, 'src', 'shell-modern', 'modern.css'), 'utf8')
const jsx = readFileSync(join(DASH, 'src', 'components', 'TraceFlowGraph.jsx'), 'utf8')

test('light theme: graph text is solid ink, semibold labels, and nothing dims a node', () => {
  assert.match(css, /\.tfg-lbl,\.mx\[data-theme="light"\] svg \.tfg-stat[^{]*\{fill:var\(--tfg-ink\)!important;fill-opacity:1!important\}/)
  assert.match(css, /svg \.tfg-lbl\{font-weight:600\}/)
  assert.match(css, /svg \.tfg-node g\{opacity:1!important\}/)
  assert.match(css, /\.mx\[data-theme="light"\]\{--tfg-ink:var\(--tx\)\}/)
})
test('100% is the drawing at 1.25x its units; the fit zoom never drops below it (the card scrolls instead)', () => {
  assert.match(jsx, /const base = Math\.round\(width \* 1\.25\)/)
  assert.match(jsx, /autoZoom\(viewW, base\)/)
})
