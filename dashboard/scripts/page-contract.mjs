#!/usr/bin/env node
// Page contract scan (plan docs/superpowers/plans/2026-11-08-every-page-tells-a-story.md s3, slice S0). Static, read-only.
// Per page/component file under dashboard/src (tests excluded): does it use the story kit (PageStory/HubHeadline, WhyDo,
// EntityLink/RunPath), and does it break a rule:
//   hand-link      : an entity route built by hand (to={`/runs/...`}) outside ds/entityLinks.js
//   plain-entity   : a JSX text expression naming an entity id ({r.run_id}) on a line with no link
//   no-rows-behind : a <StatTile> with no view= / breakdown= / to= (no rows behind the number)
// `node scripts/page-contract.mjs --write <baseline.json>` records the totals; `--check <baseline.json>` exits 1 when any
// count got worse (the kit counts may only grow, the violation counts may only shrink). The per-page render half of the
// contract is src/ds/storyKitRender.test.js (and, per page, the slices' own render tests).
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const ROUTE_MAP = 'ds/entityLinks.js'
const HAND_LINK = /(?:to|href)=\{`\/(?:w\/\$\{[^}]+\}\/)?(?:runs|span|incidents|traces)\b/
const PLAIN_ENTITY = /(?:^|>)\s*\{[^{}]*\b(?:run_?id|runId|span_?id|spanId|session_?id|sessionId|parent_run_id|root_run_id|incident_?id)\b[^{}]*\}/
const LINKED = /<EntityLink\b|<Link\b|\bto=|\bhref=|\btitle=|\bkey=/
export const GOOD = ['story', 'whyDo', 'entityLink']
export const BAD = ['hand-link', 'plain-entity', 'no-rows-behind']

/** {file, story, whyDo, entityLink, violations: [{rule, line, text}]} for one source file (`rel` is relative to src/). */
export function checkSource(rel, src) {
  const file = String(rel).replace(/\\/g, '/')
  const text = String(src || '')
  const lines = text.split(/\r?\n/)
  const violations = []
  const add = (rule, i) => violations.push({ rule, line: i + 1, text: lines[i].trim().slice(0, 160) })
  lines.forEach((l, i) => {
    if (file !== ROUTE_MAP && HAND_LINK.test(l)) add('hand-link', i)
    if (PLAIN_ENTITY.test(l) && !LINKED.test(l)) add('plain-entity', i)
  })
  for (const m of text.matchAll(/<StatTile\b[\s\S]*?\/>/g)) {
    if (!/\b(view|breakdown|to)=/.test(m[0])) add('no-rows-behind', text.slice(0, m.index).split('\n').length - 1)
  }
  return {
    file,
    story: /<(PageStory|HubHeadline)\b/.test(text),
    whyDo: /<WhyDo\b/.test(text),
    entityLink: /<(EntityLink|RunPath)\b/.test(text),
    violations,
  }
}

/** Totals over checked files: files using each kit piece, and the count of each violation. */
export function totals(results) {
  const t = { files: results.length }
  for (const k of GOOD) t[k] = results.filter((r) => r[k]).length
  for (const k of BAD) t[k] = results.reduce((n, r) => n + r.violations.filter((v) => v.rule === k).length, 0)
  return t
}

/** Regressions of `cur` against `base` ([] when nothing got worse). */
export function compare(cur, base) {
  const out = []
  for (const k of GOOD) if ((cur[k] || 0) < (base[k] || 0)) out.push(`${k}: ${cur[k] || 0} < baseline ${base[k]}`)
  for (const k of BAD) if ((cur[k] || 0) > (base[k] || 0)) out.push(`${k}: ${cur[k] || 0} > baseline ${base[k] || 0}`)
  return out
}

/** Check every .js/.jsx under src/pages and src/components (tests excluded) plus the route map. */
export function scan(srcDir) {
  const out = []
  const walk = (d) => {
    for (const e of fs.readdirSync(d, { withFileTypes: true })) {
      const f = path.join(d, e.name)
      if (e.isDirectory()) walk(f)
      else if (/\.jsx?$/.test(e.name) && !/\.test\.jsx?$/.test(e.name)) out.push(checkSource(path.relative(srcDir, f), fs.readFileSync(f, 'utf8')))
    }
  }
  for (const sub of ['pages', 'components']) if (fs.existsSync(path.join(srcDir, sub))) walk(path.join(srcDir, sub))
  return out.sort((a, b) => a.file.localeCompare(b.file))
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const SRC = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src')
  const t = totals(scan(SRC))
  const arg = (n) => { const i = process.argv.indexOf(n); return i > 0 ? process.argv[i + 1] : '' }
  if (arg('--write')) {
    fs.writeFileSync(arg('--write'), JSON.stringify({ note: 'page-contract baseline: kit counts may only grow, violation counts only shrink (scripts/page-contract.mjs --check)', totals: t }, null, 2) + '\n')
    console.log('wrote', arg('--write'), JSON.stringify(t))
  } else if (arg('--check')) {
    const base = JSON.parse(fs.readFileSync(arg('--check'), 'utf8')).totals || {}
    const reg = compare(t, base)
    console.log(JSON.stringify(t))
    if (reg.length) { console.error('page contract regressions:\n  ' + reg.join('\n  ')); process.exit(1) }
    console.log('page contract: no regression')
  } else console.log(JSON.stringify(t, null, 2))
}
