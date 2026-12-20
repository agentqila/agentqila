import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'

// Regression guard: dropdown lists were off-white with light ink (unreadable) because the browser drew the native popup
// without a theme. These rules must stay in the global stylesheet.
const css = fs.readFileSync(new URL('./globals.css', import.meta.url), 'utf8')

test('native popups follow the theme', () => {
  assert.match(css, /:root\s*\{\s*color-scheme:\s*dark;\s*\}/)
  assert.match(css, /:root\[data-theme="light"\]\s*\{\s*color-scheme:\s*light;\s*\}/)
})

test('select options have an explicit ground and ink, in both themes', () => {
  assert.match(css, /select option,\s*select optgroup\s*\{[^}]*background-color:\s*#000000[^}]*color:\s*var\(--cc-text-strong\)/)
  assert.match(css, /:root\[data-theme="light"\] select option[^{]*\{[^}]*background-color:\s*#ffffff[^}]*color:\s*#111827/)
})

test('a disabled option stays readable but muted', () => {
  assert.match(css, /select option:disabled\s*\{\s*color:\s*var\(--cc-text-muted\)/)
})
