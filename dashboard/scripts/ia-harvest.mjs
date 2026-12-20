// Step 0 of the page-consolidation plan (docs/superpowers/plans/2026-11-06-page-consolidation.md, section 7): record, for
// every routed page, every data-testid, heading, button label, link target, (i) PageWhy text and text line, so that a later
// move can be checked against it (ia-ledger.mjs). NOTHING IS LOST is only checkable if the list exists before anything moves.
//
// Method: a STATIC harvest of the page sources (no browser, no database, no running stack). From App.jsx it reads every
// route -> component, follows the relative imports of the component (components, ds views, hooks) and extracts the
// literal elements of those files. What a static read cannot see: elements built at run time from data (a testid made
// from a row id is recorded as a pattern with `*`), and elements a component renders only for one data shape (they are
// still in the source, so they ARE recorded: the harvest over-approximates what one page load shows, which is the safe
// direction for "nothing is lost"). Files imported by SHARED_MIN or more routed pages (shell widgets, DataTable, ...) are
// recorded once under `shared`, not repeated per page.
//
// Usage: node dashboard/scripts/ia-harvest.mjs [--out dashboard/ia-data/baseline.json]
import { entityLink } from '../src/ds/entityLinks.js'
import { readFileSync, writeFileSync, existsSync, statSync, mkdirSync } from 'node:fs'
import { dirname, join, resolve, relative, sep } from 'node:path'
import { fileURLToPath } from 'node:url'

export const SHARED_MIN = 8

// `tooltips`: the text inside an <InfoTip> (verbosity pass 2026-11-12: explanations moved into info tooltips). It is on the
// page (in the DOM, opened by hover, focus or tap), so a text line that moved into a tooltip is not lost (ia-ledger.mjs).
const CATS = ['testids', 'testidPatterns', 'headings', 'titles', 'buttons', 'links', 'texts', 'tooltips']

const stripComments = (s) => s.replace(/\/\*[\s\S]*?\*\//g, ' ').replace(/(^|[\s;{(,])\/\/[^\n]*/g, '$1')
const clean = (t) => t.replace(/\s+/g, ' ').trim()
const hasWords = (t) => /[A-Za-z]{2,}/.test(t)

/** The literal elements of one source file, as sorted unique lists per category. */
export function extractFile(source) {
  const src = stripComments(source)
  const out = Object.fromEntries(CATS.map((c) => [c, new Set()]))
  const addTestid = (lit, tpl) => {
    if (lit != null) out.testids.add(lit)
    else if (tpl != null) {
      const pat = tpl.replace(/\$\{[^}]*\}/g, '*')
      if (pat.includes('*')) out.testidPatterns.add(pat)
      else out.testids.add(pat)
    }
  }
  const tid = /\b(?:data-testid|testid|testId)\s*[=:]\s*(?:"([^"]+)"|'([^']+)'|\{\s*'([^']+)'\s*\}|\{\s*"([^"]+)"\s*\}|\{?\s*`([^`]+)`)/g
  for (const m of src.matchAll(tid)) addTestid(m[1] ?? m[2] ?? m[3] ?? m[4], m[5])
  for (const m of src.matchAll(/<h[1-6]\b[^>]*>([^<{]+)</g)) { const t = clean(m[1]); if (hasWords(t)) out.headings.add(t) }
  for (const m of src.matchAll(/\b(?:title|heading|header|caption)\s*[=:]\s*(?:"([^"]{2,})"|'([^']{2,})')/g)) {
    const t = clean(m[1] ?? m[2]); if (hasWords(t)) out.titles.add(t)
  }
  for (const m of src.matchAll(/<(?:button|Button)\b[^>]*>([^<{]+)</g)) { const t = clean(m[1]); if (hasWords(t)) out.buttons.add(t) }
  for (const m of src.matchAll(/\b(?:aria-label|label)\s*[=:]\s*(?:"([^"]{2,})"|'([^']{2,})')/g)) {
    const t = clean(m[1] ?? m[2]); if (hasWords(t)) out.buttons.add(t)
  }
  const link = /(?:\bto|\bhref)\s*[=:]\s*(?:"([^"]+)"|'([^']+)'|\{\s*'([^']+)'\s*\}|\{\s*`([^`]+)`\s*\})|\bnavigate\(\s*(?:'([^']+)'|`([^`]+)`)/g
  for (const m of src.matchAll(link)) {
    const raw = m[1] ?? m[2] ?? m[3] ?? m[4] ?? m[5] ?? m[6]
    if (raw && /^(\/|#|https?:)/.test(raw)) out.links.add(raw.replace(/\$\{[^}]*\}/g, '*'))
  }
  // <EntityLink kind="run" tab="heatmap" ...>: the route comes from ds/entityLinks.js (page-story plan), so record the link it
  // renders, with the id as *
  for (const m of src.matchAll(/<EntityLink\s([^>]*?)\/?>/g)) {
    const attr = (k) => { const x = new RegExp('(?:^|\\s)' + k + '="([^"]*)"').exec(m[1]); return x ? x[1] : '' }
    const kind = attr('kind')
    if (!kind) continue
    const href = entityLink({ kind, id: '*', tab: attr('tab'), sub: attr('sub') }).href
    if (href) out.links.add(href)
  }
  for (const m of src.matchAll(/>\s*([^<>{}\n][^<>{}]*?)\s*</g)) { const t = clean(m[1]); if (t.length >= 3 && hasWords(t)) out.texts.add(t) }
  // InfoTip content, flattened: inner markup and {expressions} become spaces (a quoted string inside braces is kept)
  for (const m of src.matchAll(/<InfoTip\b[^>]*>([\s\S]*?)<\/InfoTip>/g)) {
    const t = clean(m[1].replace(/\{\s*'([^']*)'\s*\}|\{\s*"([^"]*)"\s*\}/g, ' $1$2 ').replace(/\{[^{}]*\}/g, ' ').replace(/<[^>]*>/g, ' '))
    if (t.length >= 3 && hasWords(t)) out.tooltips.add(t)
  }
  return Object.fromEntries(CATS.map((c) => [c, [...out[c]].sort()]))
}

function resolveImport(fromFile, spec) {
  if (!spec.startsWith('.')) return null
  const base = resolve(dirname(fromFile), spec)
  for (const cand of [base, `${base}.jsx`, `${base}.js`, join(base, 'index.jsx'), join(base, 'index.js')]) {
    if (existsSync(cand) && statSync(cand).isFile() && /\.(jsx|js)$/.test(cand)) return cand
  }
  return null
}

const importsOf = (source) => {
  const src = stripComments(source)
  const specs = []
  for (const m of src.matchAll(/\bimport\s+(?:[^'"]*?\s+from\s+)?['"]([^'"]+)['"]/g)) specs.push(m[1])
  for (const m of src.matchAll(/\bimport\(\s*['"]([^'"]+)['"]\s*\)/g)) specs.push(m[1])
  return specs
}

/** Every routed page of App.jsx: [{path, component, file}] (workspace variants share the same components). */
export function routesOf(srcRoot) {
  const app = join(srcRoot, 'App.jsx')
  const text = stripComments(readFileSync(app, 'utf8'))
  const imp = new Map() // component name -> file
  for (const m of text.matchAll(/^import\s+([^\n]*?)\s+from\s+['"]([^'"]+)['"]/gm)) {
    const file = resolveImport(app, m[2])
    if (!file) continue
    const names = m[1].replace(/[{}]/g, ',').split(',').map((s) => s.trim().split(/\s+as\s+/).pop()).filter(Boolean)
    for (const n of names) imp.set(n, file)
  }
  // Pages loaded on demand: const Name = lazy(() => import('./pages/X')) (a named export adds .then(m => ({ default: m.Name })))
  for (const m of text.matchAll(/^const\s+(\w+)\s*=\s*lazy\(\s*\(\)\s*=>\s*import\(\s*['"]([^'"]+)['"]\s*\)/gm)) {
    const file = resolveImport(app, m[2])
    if (file) imp.set(m[1], file)
  }
  const routes = []
  const seen = new Set()
  const add = (path, component) => {
    const name = component === 'Home' ? 'OverviewHub' : component
    if (seen.has(path) || !imp.has(name)) return
    seen.add(path); routes.push({ path, component: name, file: imp.get(name) })
  }
  const adminAt = text.indexOf('const ADMIN_ROUTES')
  const pageAt = text.indexOf('const PAGE_ROUTES')
  const block = (from) => { const e = text.indexOf('\n]', from); return text.slice(from, e < 0 ? undefined : e) }
  if (pageAt >= 0) for (const m of block(pageAt).matchAll(/\['([^']+)',\s*<(\w+)\s*\/>\]/g)) add(`/${m[1]}`, m[2])
  if (adminAt >= 0) for (const m of block(adminAt).matchAll(/\['([^']*)',\s*<(\w+)\s*\/>\]/g)) add(m[1] ? `/admin/${m[1]}` : '/admin', m[2])
  for (const m of text.matchAll(/<Route\s+path="(\/[^"*:]*)"\s+element=\{<(\w+)\s*\/>\}/g)) add(m[1], m[2])
  // The Admin console (AccountArea) routes: <Route path="users" element={<AccountUsers />} /> is served at /account/users; an element may be
  // wrapped (<SharedOnlyGate ...><AccountIdentity /></SharedOnlyGate>, local ? <Navigate/> : <AccountSettings />): the page is the first
  // imported component inside it.
  for (const [path, component] of accountRoutesOf(text, imp)) add(path, component)
  return routes.sort((a, b) => a.path.localeCompare(b.path))
}

/** The routes of the Admin console (the <Routes> that starts at `<Route path="workspaces"` in App.jsx): [[/account/<path>, Component]]; the home is the index route. */
export function accountRoutesOf(text, imp) {
  const from = text.search(/<Route\s+path="workspaces"\s+element=/)   // the first route of the Admin area's <Routes>
  if (from < 0) return []
  const end = text.indexOf('</Routes>', from)
  const out = []
  const home = /<Route\s+index\s+element=\{<(\w+)[\s/]/.exec(text.slice(Math.max(0, from - 400), from))
  if (home && imp.has(home[1])) out.push(['/account', home[1]])
  for (const m of text.slice(from, end < 0 ? undefined : end).matchAll(/<Route\s+path="([^"*]+)"\s+element=\{(.*)\}\s*\/>/g)) {
    const name = [...m[2].matchAll(/<(\w+)[\s/>]/g)].map((x) => x[1]).find((n) => imp.has(n))
    if (name) out.push([`/account/${m[1]}`, name])
  }
  return out
}

/** PageWhy texts keyed by path (ds/pageWhy.js), read as source. */
export function pageWhyOf(srcRoot) {
  const f = join(srcRoot, 'ds', 'pageWhy.js')
  if (!existsSync(f)) return {}
  const out = {}
  for (const m of readFileSync(f, 'utf8').matchAll(/^\s*'([^']+)':\s*P\(\s*'((?:[^'\\]|\\.)*)'\s*,\s*'((?:[^'\\]|\\.)*)'\s*\)/gm)) {
    out[m[1]] = { why: m[2].replace(/\\'/g, "'"), when: m[3].replace(/\\'/g, "'") }
  }
  return out
}

const rel = (srcRoot, f) => relative(srcRoot, f).split(sep).join('/')

/** The harvest of a dashboard `src` directory: {pages: {path: {...}}, shared: {...}, pageWhy}. */
export function harvest(srcRoot, { sharedMin = SHARED_MIN } = {}) {
  const routes = routesOf(srcRoot)
  const cache = new Map()
  const closure = (entry) => {
    const seen = new Set(), stack = [entry]
    while (stack.length) {
      const f = stack.pop()
      if (seen.has(f)) continue
      seen.add(f)
      if (!cache.has(f)) cache.set(f, readFileSync(f, 'utf8'))
      for (const spec of importsOf(cache.get(f))) { const r = resolveImport(f, spec); if (r && !seen.has(r)) stack.push(r) }
    }
    return [...seen].sort()
  }
  const closures = routes.map((r) => ({ ...r, files: closure(r.file) }))
  const users = new Map()
  for (const c of closures) for (const f of c.files) users.set(f, new Set([...(users.get(f) || []), c.file]))
  const sharedFiles = new Set([...users].filter(([, s]) => s.size >= sharedMin).map(([f]) => f))
  const merge = (files) => {
    const acc = Object.fromEntries(CATS.map((c) => [c, new Set()]))
    for (const f of files) { const e = extractFile(cache.get(f)); for (const c of CATS) e[c].forEach((x) => acc[c].add(x)) }
    return Object.fromEntries(CATS.map((c) => [c, [...acc[c]].sort()]))
  }
  const why = pageWhyOf(srcRoot)
  const pages = {}
  for (const c of closures) {
    const own = c.files.filter((f) => !sharedFiles.has(f))
    pages[c.path] = {
      component: c.component, entry: rel(srcRoot, c.file), files: own.map((f) => rel(srcRoot, f)),
      pageWhy: why[c.path] || null, ...merge(own),
    }
  }
  const shared = { files: [...sharedFiles].sort().map((f) => rel(srcRoot, f)), ...merge([...sharedFiles]) }
  return { pages, shared, pageWhy: why }
}

export function counts(h) {
  const n = {}
  for (const c of CATS) n[c] = Object.values(h.pages).reduce((s, p) => s + (p[c] || []).length, 0) + (h.shared[c] || []).length
  return n
}

export const CATEGORIES = CATS

const HERE = dirname(fileURLToPath(import.meta.url))
if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const i = process.argv.indexOf('--out')
  const out = resolve(i > 0 ? process.argv[i + 1] : join(HERE, '..', 'ia-data', 'baseline.json'))
  let h = harvest(join(HERE, '..', 'src'))
  // --only <regex>: keep only the pages whose route matches (the Admin baseline: /account, /admin, /settings pages, taken before the admin
  // restructure); the shared files are not recorded for such a partial baseline.
  const o = process.argv.indexOf('--only')
  if (o > 0) {
    const re = new RegExp(process.argv[o + 1])
    h = { pages: Object.fromEntries(Object.entries(h.pages).filter(([p]) => re.test(p))), shared: { files: [] }, pageWhy: {} }
  }
  const doc = {
    about: (o > 0 ? `Partial baseline (--only ${process.argv[o + 1]}). ` : '') + 'Static harvest of every routed page (dashboard/scripts/ia-harvest.mjs): testids, headings, titles, buttons, links, text lines, PageWhy. Elements a page builds from data appear as patterns with *.',
    sharedMin: SHARED_MIN, counts: counts(h), ...h,
  }
  mkdirSync(dirname(out), { recursive: true })
  writeFileSync(out, JSON.stringify(doc, null, 1) + '\n')
  console.log(`wrote ${out}: ${Object.keys(h.pages).length} pages`, JSON.stringify(doc.counts))
}
