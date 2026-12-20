#!/usr/bin/env node
// Tiny-text audit (report only; nothing is edited). Counts, per file under dashboard/src, the uses of an 8-11px font size:
// Tailwind text-[8px] .. text-[11px] (also with decimals) and CSS font-size: 8px .. 11px.
//   node dashboard/a11y/audit.mjs            print the table
//   node dashboard/a11y/audit.mjs --check    exit 1 when any file's count grew, or a file with tiny text is new (the ratchet)
//   node dashboard/a11y/audit.mjs --update   rewrite audit.json after a clean-up; REFUSES when any file or the total would grow
//   ... --update --allow-growth                 write it anyway (a deliberate, reviewed exception); prints the files that grew
import { readdirSync, readFileSync, writeFileSync, statSync, existsSync } from 'node:fs'
import { join, relative, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'

const HERE = dirname(fileURLToPath(import.meta.url))
const SRC = join(HERE, '..', 'src')
const BASE = join(HERE, 'audit.json')
const TW = /text-\[(?:8|9|10|11)(?:\.\d+)?px\]/g
const CSS = /font-size:\s*(?:8|9|10|11)(?:\.\d+)?px/g

export function count(text) { return (text.match(TW) || []).length + (text.match(CSS) || []).length }

function walk(dir, out = []) {
  for (const n of readdirSync(dir)) {
    if (n === 'node_modules' || n === 'wasm') continue
    const p = join(dir, n)
    if (statSync(p).isDirectory()) walk(p, out)
    else if (/\.(jsx?|css)$/.test(n) && !/\.test\.js$/.test(n)) out.push(p)
  }
  return out
}

export function scan(root = SRC) {
  const files = {}
  for (const f of walk(root)) {
    const c = count(readFileSync(f, 'utf8'))
    if (c) files[relative(root, f).replaceAll(String.fromCharCode(92), '/')] = c
  }
  return files
}

// the ratchet: names the files that got worse
export function regressions(now, base) {
  const bad = []
  for (const [f, c] of Object.entries(now)) if (c > (base[f] || 0)) bad.push({ file: f, was: base[f] || 0, now: c })
  return bad
}

if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) {
  const now = scan()
  const total = Object.values(now).reduce((a, b) => a + b, 0)
  const arg = process.argv[2]
  if (arg === '--update') {
    const old = existsSync(BASE) ? JSON.parse(readFileSync(BASE, 'utf8')) : null
    if (old) {
      const grew = regressions(now, old.files)
      const totalGrew = total > old.total
      if ((grew.length || totalGrew) && !process.argv.includes('--allow-growth')) {
        console.error('refusing to raise the baseline (pass --allow-growth for a reviewed exception). Grew:')
        for (const b of grew) console.error(`  ${b.file}: ${b.was} -> ${b.now}`)
        if (totalGrew) console.error(`  total: ${old.total} -> ${total}`)
        process.exit(1)
      }
    }
    writeFileSync(BASE, JSON.stringify({ note: 'Count of 8-11px font-size uses per file; may only go down. Regenerate with --update after a clean-up.', total, files: now }, null, 2) + '\n')
    console.log(`baseline written: ${total} uses in ${Object.keys(now).length} files`)
  } else if (arg === '--check') {
    const base = existsSync(BASE) ? JSON.parse(readFileSync(BASE, 'utf8')) : { files: {} }
    const bad = regressions(now, base.files)
    if (bad.length) {
      console.error('tiny-text count grew (use cc-text-label / cc-text-meta / cc-text-body, not text-[8..11px]; or lower it elsewhere and --update):')
      for (const b of bad) console.error(`  ${b.file}: ${b.was} -> ${b.now}`)
      process.exit(1)
    }
    console.log(`tiny-text ratchet ok: ${total} uses (baseline ${base.total})`)
  } else {
    const rows = Object.entries(now).sort((a, b) => b[1] - a[1])
    for (const [f, c] of rows) console.log(String(c).padStart(5), f)
    console.log(String(total).padStart(5), 'TOTAL in', rows.length, 'files')
  }
}
