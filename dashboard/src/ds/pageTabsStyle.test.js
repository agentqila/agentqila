// The shared page tab strip wears the sidebar menu item (tokens, sans, 13.5px, pill, accent bar) and keeps its roles and test ids.
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'

const src = join(fileURLToPath(new URL('..', import.meta.url)))
const jsx = readFileSync(join(src, 'components', 'ds', 'PageTabs.jsx'), 'utf8')
const css = readFileSync(join(src, 'styles', 'globals.css'), 'utf8')

test('PageTabs keeps tablist/tab roles, ids and keyboard, and uses the shared tab classes', () => {
  for (const k of ['role="tablist"', 'role="tab"', 'data-testid={`pagetab-${t.id}`}', 'aria-selected', 'onKeyDown={onKey}', 'tabIndex={t.id === focusable ? 0 : -1}']) assert.ok(jsx.includes(k), k)
  assert.ok(jsx.includes('className="cc-tabs"') && jsx.includes("cc-tab${open.id === t.id ? ' on' : ''}"))
  assert.ok(!/font-mono|border-cyan-400/.test(jsx.slice(jsx.indexOf('role="tablist"'), jsx.indexOf('role="tabpanel"'))))
})
test('tab styles: sidebar tokens, 13.5px, 8px pill, no border, selected accent fill and 3px bar', () => {
  const tab = css.slice(css.indexOf('.cc-tab {'))
  assert.match(tab, /font-size: 13\.5px/)
  assert.match(tab, /border-radius: 8px/)
  assert.match(tab, /border: 0/)
  assert.match(tab, /var\(--st-hover/)
  assert.match(tab, /font-weight: 500/)
  assert.match(tab, /width: 3px/)
})
