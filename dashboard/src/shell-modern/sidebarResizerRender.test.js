// Server render of the sidebar drag handle: separator role, vertical, value/min/max, focusable.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))

test('sidebar resizer: ARIA of the drag handle', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-resz-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import SidebarResizer from ${P('components', 'ds', 'SidebarResizer.jsx')}
const noop = () => {}
console.log('@@' + JSON.stringify({ h: renderToString(<SidebarResizer width={248} max={480} commit={noop} reset={noop} edgeRef={{ current: null }} />) }))
`)
    await require('esbuild').build({
      entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error',
      loader: { '.js': 'jsx' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')],
    })
    const raw = execFileSync(process.execPath, [join(dir, 'out.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] })
    const { h } = JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2))
    for (const a of ['role="separator"', 'aria-orientation="vertical"', 'aria-valuenow="248"', 'aria-valuemin="220"', 'aria-valuemax="480"', 'tabindex="0"', 'aria-label="Resize sidebar"']) assert.ok(h.includes(a), a)
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
