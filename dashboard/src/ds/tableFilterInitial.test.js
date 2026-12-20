// useTableFilter({initial}): a link such as /guard/tools?tool=Read opens the page already filtered, and the box shows (with
// its clear button) even on a short list, so the filter is never hidden.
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

test('initial filter applies, shows the box on a short list, and is empty without it', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'cc-tf-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), `import React from 'react'
import { renderToString } from 'react-dom/server'
import { useTableFilter } from ${P('components', 'ds', 'TableFilter.jsx')}
const rows = [{ tool: 'Read' }, { tool: 'Write' }, { tool: 'Bash' }]
function T({ initial }) { const f = useTableFilter(rows, ['tool'], { noun: 'tool', initial }); return <div>{f.bar}<ul>{f.shown.map((r) => <li key={r.tool}>{'row:' + r.tool}</li>)}</ul></div> }
console.log('@@' + JSON.stringify({ on: renderToString(<T initial="Read" />), off: renderToString(<T />) }))
`)
    await require('esbuild').build({ entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error', loader: { '.js': 'jsx' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')] })
    const h = JSON.parse(execFileSync(process.execPath, [join(dir, 'out.cjs')], { encoding: 'utf8' }).split('\n').find((l) => l.startsWith('@@')).slice(2))
    assert.ok(h.on.includes('row:Read') && !h.on.includes('row:Write') && h.on.includes('data-testid="table-filter"') && h.on.includes('value="Read"'))
    assert.ok(h.off.includes('row:Write') && !h.off.includes('table-filter'))
  } finally { rmSync(dir, { recursive: true, force: true }) }
})
