// Counts visible explanatory words in JSX (verbosity audit, 2026-11-12): JSX text nodes and string literals of MIN or more words,
// excluding text inside <InfoTip>...</InfoTip> and comments. With { rules: true } it also applies the shared runtime rules that send
// long text to a tooltip (ds/verbosity.js): a hint over 8 words (Section, guard Card), field help over 6 words (CreateDialog,
// Connectors, Gateways), WhyDo `why`, and everything after the first sentence of a PageHead `purpose` longer than 15 words.
// It is a heuristic (it also counts some code strings and error texts, which stay visible by design); use it to compare, not as truth.
// Usage: node scripts/verbosity.mjs [--min 8] [--hits] [--raw] files-or-dirs...
import fs from 'node:fs'; import path from 'node:path'

const wc = (t) => t.trim().split(/\s+/).filter((x) => /[A-Za-z]/.test(x)).length

function applyRules(s) {
  const q = `(?:"([^"]*)"|'([^']*)'|\\{'([^']*)'\\}|\\{"([^"]*)"\\})`
  s = s.replace(new RegExp(`\\b(hint|note)=${q}`, 'g'), (m, k, a, b, c, d) => (wc(a || b || c || d || '') > 8 ? `${k}=""` : m))
  s = s.replace(new RegExp(`\\bhelp(=|:\\s*)${q}`, 'g'), (m, k, a, b, c, d) => (wc(a || b || c || d || '') > 6 ? 'help=""' : m))
  s = s.replace(new RegExp(`\\bwhy=${q}`, 'g'), () => 'why=""')
  s = s.replace(new RegExp(`\\bpurpose=${q}`, 'g'), (m, a, b, c, d) => {
    const t = a || b || c || d || ''
    if (wc(t) <= 15) return m
    const lead = t.match(/^(.+?[.!?])\s/)
    return lead && wc(lead[1]) <= 15 ? `purpose="${lead[1]}"` : 'purpose=""'
  })
  return s
}

export function count(src, minWords = 8, { rules = false } = {}) {
  let s = src.replace(/<InfoTip[\s\S]*?<\/InfoTip>/g, ' ').replace(/\/\*[\s\S]*?\*\//g, ' ').replace(/^\s*\/\/.*$/gm, ' ')
  // never visible as page text: tooltips-by-attribute, accessible names, the Guide reading guide (already an InfoTip)
  s = s.replace(/\b(title|aria-label|placeholder|answers|watch)(=|:\s*)(?:"[^"]*"|'[^']*'|\{'[^']*'\}|\{`[^`]*`\}|`[^`]*`)/g, '$1=""')
  if (rules) s = applyRules(s)
  const segs = []
  for (const m of s.matchAll(/>([^<>{}]+)</g)) segs.push(m[1])
  for (const m of s.matchAll(/(['"`])((?:(?!\1)[^\\\n]|\\.)*)\1/g)) segs.push(m[2])
  let words = 0; const hits = []
  for (const t of segs) {
    const n = wc(t)
    if (n >= minWords && !/className|=>|;\s|\bconst |\b(px|py|text|bg|rounded|font)-/.test(t) && !/^[\w-]+(\s[\w:/[\]-]+)+$/.test(t.trim())) { words += n; hits.push(t.trim().slice(0, 90)) }
  }
  return { words, hits }
}

if ((process.argv[1] || '').endsWith('verbosity.mjs')) {
  const args = process.argv.slice(2)
  const flag = (f) => { const i = args.indexOf(f); if (i >= 0) { args.splice(i, 1); return true } return false }
  const hitsOn = flag('--hits'), raw = flag('--raw')
  let min = 8; const i = args.indexOf('--min'); if (i >= 0) { min = Number(args[i + 1]); args.splice(i, 2) }
  const walk = (p) => fs.statSync(p).isDirectory() ? fs.readdirSync(p).flatMap((f) => walk(path.join(p, f))) : (/\.jsx$/.test(p) && !/\.test\./.test(p) ? [p] : [])
  const rows = args.flatMap(walk).map((f) => ({ f, ...count(fs.readFileSync(f, 'utf8'), min, { rules: !raw }) })).filter((r) => r.words).sort((a, b) => b.words - a.words)
  for (const r of rows) { console.log(String(r.words).padStart(5), r.f); if (hitsOn) r.hits.forEach((h) => console.log('      -', h)) }
  console.log('TOTAL', rows.reduce((a, r) => a + r.words, 0))
}
