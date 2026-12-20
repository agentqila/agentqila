// Secondary ("muted") text in the modern light theme reaches 7:1 on white, numerically; dark theme tokens are untouched.
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { contrast, mapColour, parseColour } from './lightRemap.js'

const here = fileURLToPath(new URL('.', import.meta.url))
const read = (f) => readFileSync(join(here, f), 'utf8')
const WHITE = { r: 255, g: 255, b: 255 }
const rgb = (hex) => parseColour(hex)

test('light muted tokens: >= 7:1 on white, >= 4.5:1 on the hover tint', () => {
  const css = read('modern.css')
  const light = css.slice(css.indexOf('.mx[data-theme="light"]{'))
  const mut = /--mut:(#[0-9a-f]{6})/i.exec(light)[1]
  assert.ok(contrast(rgb(mut), WHITE) >= 7, `--mut ${mut}`)
  assert.ok(contrast(rgb(mut), rgb('#f1f2f6')) >= 4.5)
  const base = read('modernLightBase.css')
  assert.match(css, /\.mx\[data-theme="light"\] ::placeholder\{color:var\(--mut\);opacity:1\}/)
  const muted = /--cc-text-muted:(#[0-9a-f]{6})/i.exec(base)[1]
  assert.ok(contrast(rgb(muted), WHITE) >= 7, `--cc-text-muted ${muted}`)
})

test('dark theme tokens did not move', () => {
  const css = read('modern.css')
  assert.match(css, /--tx:#e8ecf4; --tx2:#b4bdcc; --mut:#97a2b5;/)
})

test('Classic grey text (gray-300 to gray-500 on the dark UI) maps to solid ink at >= 7:1 on white', () => {
  for (const g of ['#d1d5db', '#9ca3af', '#6b7280', '#e5e7eb']) {
    const m = mapColour(rgb(g), 'text')
    assert.ok(m && m.a === 1, `${g} is solid`)
    assert.ok(contrast(m, WHITE) >= 7, `${g} -> ${JSON.stringify(m)}`)
  }
})
