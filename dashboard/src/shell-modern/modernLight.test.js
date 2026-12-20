// The modern shell's light theme must make the content canvas (which holds the Classic pages) genuinely light, without touching Classic.
// modernLight.css is generated from the Tailwind output Classic is built with; these tests regenerate it and check what it guarantees.
// NOTE: this file is scanned by Tailwind (src/**/*.js), so it never spells a utility class name literally.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'
import postcss from 'postcss'
import { buildLight, OUT } from '../../scripts/gen-modern-light.mjs'
import { SCOPE, DIALOG_SCOPE, mapColour, mapValue, parseColour, contrast, WORST_LIGHT_SURFACE, rgbToHsl } from './lightRemap.js'

const here = dirname(fileURLToPath(import.meta.url))
const read = (f) => readFileSync(join(here, f), 'utf8')
const built = await buildLight()
const generated = postcss.parse(built.text)
const classic = postcss.parse(built.css)

function* rulesOf(root) {
  for (const n of root.nodes) {
    if (n.type === 'rule') yield n
    else if (n.type === 'atrule' && /^(media|supports)$/.test(n.name)) for (const r of n.nodes) if (r.type === 'rule') yield r
  }
}

test('modernLight.css is up to date with the Tailwind output (run: node scripts/gen-modern-light.mjs)', () => {
  assert.equal(readFileSync(OUT, 'utf8'), built.text)
})

test('every rule is scoped to the light modern canvas, so Classic and the dark theme are never matched', () => {
  let n = 0
  for (const r of rulesOf(generated)) {
    for (const s of r.selectors) {
      n += 1
      assert.ok(s.trim().startsWith(SCOPE) || s.trim().startsWith(DIALOG_SCOPE), `unscoped selector: ${s}`)
    }
  }
  assert.ok(n > 150, `expected the full utility remap, got ${n} selectors`)
})

test('the light override covers every dark surface, light ink and dark hairline the Classic CSS defines', () => {
  const covered = new Set()
  for (const r of rulesOf(generated)) for (const s of r.selectors) if (s.trim().startsWith(SCOPE)) covered.add(s.trim().slice(SCOPE.length).trim())
  const missing = []
  for (const r of rulesOf(classic)) {
    for (const d of r.nodes) {
      if (d.type !== 'decl') continue
      for (const role of ['background-color', 'color', 'border-color']) {
        if (d.prop !== role) continue
        const tok = d.value.match(/rgb\([^)]*\)|#[0-9a-f]{3,8}\b/i)
        const c = tok && parseColour(tok[0])
        if (!c) continue
        const l = rgbToHsl(c.r, c.g, c.b).l
        const darkSurface = role === 'background-color' && l < 0.3 && c.a >= 0.5
        const lightInk = role === 'color' && l > 0.6
        const darkLine = role === 'border-color' && l < 0.3 && rgbToHsl(c.r, c.g, c.b).s < 0.5
        if (!(darkSurface || lightInk || darkLine)) continue
        if (c.a < 1 && l < 0.03) continue // a scrim keeps its darkness
        for (const s of r.selectors) if (!covered.has(s.trim()) && /^\.[a-z]/.test(s.trim())) missing.push(`${s} (${d.prop}: ${d.value})`)
      }
    }
  }
  assert.deepEqual([...new Set(missing)], [])
})

test('no text colour the light theme sets is below 4.5:1 on the darkest light surface text sits on', () => {
  const low = []
  for (const r of rulesOf(generated)) {
    for (const d of r.nodes) {
      if (d.type !== 'decl' || d.prop !== 'color') continue
      const tok = d.value.match(/rgb\([^)]*\)/)
      const c = tok && parseColour(tok[0])
      if (!c || c.a < 0.8) continue
      if (/text-white/.test(r.selector) && d.value === '#fff') continue // white on a kept solid saturated fill
      const rgb = { r: c.r, g: c.g, b: c.b }
      if (contrast(rgb, WORST_LIGHT_SURFACE) < 4.5) low.push(`${r.selector} ${d.value}`)
    }
  }
  assert.deepEqual(low, [])
})

test('mapColour: surfaces go light, ink goes dark, status colours stay their hue', () => {
  const near = (c) => ({ r: c.r, g: c.g, b: c.b })
  const card = mapColour(parseColour('#111827'), 'bg')
  assert.ok(card.r > 245 && card.g > 245 && card.b > 245, 'the dark card fill becomes near-white')
  const page = mapColour(parseColour('#090d14'), 'bg')
  assert.ok(page.r > 230 && page.r < 250, 'the page-dark fill becomes a light grey')
  const ink = mapColour(parseColour('#d1d5db'), 'text')
  assert.ok(contrast(near(ink), { r: 255, g: 255, b: 255 }) > 9, 'light-grey ink becomes dark ink')
  assert.equal(mapColour(parseColour('#111827'), 'text'), null, 'ink that is already dark is kept')
  const green = mapColour(parseColour('#4ade80'), 'text')
  assert.ok(green.g > green.r && green.g > green.b, 'green text stays green')
  assert.ok(contrast(near(green), WORST_LIGHT_SURFACE) >= 4.5)
  const red = mapColour(parseColour('#f87171'), 'text')
  assert.ok(red.r > red.g && red.r > red.b, 'red text stays red')
  const wash = mapColour(parseColour('rgb(255 255 255 / 0.05)'), 'bg')
  assert.ok(wash.a > 0 && wash.r < 40, 'a white wash becomes a dark wash')
  assert.equal(mapColour(parseColour('#06b6d4'), 'bg'), null, 'a saturated mid-tone fill reads on both')
  assert.equal(mapColour(parseColour('rgb(0 0 0 / 0.6)'), 'bg'), null, 'a modal scrim stays dark')
})

test('mapValue leaves values with a design-token variable and non-colour properties alone', () => {
  assert.equal(mapValue('color', 'var(--cc-text-strong)'), null)
  assert.equal(mapValue('padding', '#111827'), null)
  assert.match(mapValue('background', 'linear-gradient(#111827, #000)'), /rgb\(/)
})

test('the shell loads the light sheet, and the canvas no longer restores the dark tokens in the light theme', () => {
  assert.match(read('ModernShell.jsx'), /import '\.\/modernLight\.css'/)
  const css = read('modern.css')
  assert.doesNotMatch(css, /\.mx\[data-theme="light"\] \.mx-canvas\{[^}]*--tx:#e8ecf4/)
  assert.match(css, /\.mx\[data-theme="light"\]\{--canvas:#ffffff\}/)
  const widgets = readFileSync(join(here, '..', 'components', 'ds', 'widgets', 'widgets.css'), 'utf8')
  assert.doesNotMatch(widgets, /color-scheme:\s*dark/)
})
