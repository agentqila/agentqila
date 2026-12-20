// Test helper: bundle a small JSX entry with esbuild, run it under node with browser globals stubbed, and return what it
// printed as JSON (`console.log('@@' + JSON.stringify(out))`). Effects do not run in a server render, so a component's
// loading/error/data states are reached through props or an `initial` seed, not through fetches.
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { execFileSync } from 'node:child_process'
import { createRequire } from 'node:module'

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const require = createRequire(join(DASH, 'package.json'))
/** A JSON string literal of the absolute path of `src/<parts>` for use in an import inside the entry source. */
export const P = (...p) => JSON.stringify(join(DASH, 'src', ...p).split(String.fromCharCode(92)).join('/'))
/** Visible text of server-rendered HTML. */
export const text = (html) => html.replace(/<!-- -->/g, '').replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim()

export async function renderEntry(source) {
  const dir = mkdtempSync(join(tmpdir(), 'cc-ssr-'))
  try {
    writeFileSync(join(dir, 'entry.jsx'), source)
    writeFileSync(join(dir, 'run.cjs'), `global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
global.sessionStorage = global.localStorage
global.window = { location: { pathname: '/', search: '', hash: '', protocol: 'http:', host: 'x' }, addEventListener() {}, removeEventListener() {} }
global.document = { hidden: false, addEventListener() {}, removeEventListener() {} }
require('./out.cjs')
`)
    await require('esbuild').build({
      entryPoints: [join(dir, 'entry.jsx')], bundle: true, outfile: join(dir, 'out.cjs'), platform: 'node', format: 'cjs', logLevel: 'error',
      loader: { '.js': 'jsx', '.css': 'empty', '.svg': 'empty', '.png': 'empty' }, jsx: 'automatic', nodePaths: [join(DASH, 'node_modules')],
      plugins: [{ name: 'wasm', setup(b) { b.onResolve({ filter: /wasm\/cc_wasm/ }, () => ({ path: 'x', external: true })) } }],
    })
    const raw = execFileSync(process.execPath, [join(dir, 'run.cjs')], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'], maxBuffer: 1 << 26 })
    return JSON.parse(raw.split('\n').find((l) => l.startsWith('@@')).slice(2))
  } finally { rmSync(dir, { recursive: true, force: true }) }
}
