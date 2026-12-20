// "What compression would save" (Compression page), from GET /api/compression/shadow only. The shadow recorder (Rust,
// crates/cc-compiler/src/shadow.rs) counts what each technique WOULD have saved on live traffic; the server sums the
// counts. This file only orders, labels and formats them. Content-free: numbers and fixed names. Not a quality
// measurement: the recall figure counts how many of the question's words survive, nothing more.

import { fmtMoney } from './format.js'

export const TECHNIQUE_LABEL = {
  whitespace_minify: 'Whitespace / minify',
  json_toon: 'JSON to TOON',
  dedup: 'Dedup',
  log_collapse: 'Log collapse',
  html_extract: 'HTML extract',
  bm25_select: 'BM25 selection',
}
const TECH_ORDER = Object.keys(TECHNIQUE_LABEL)

export const KIND_LABEL = {
  json: 'JSON', json_records: 'JSON records', html: 'HTML', code: 'Source code', diff: 'Diff', table: 'Table',
  document: 'Document', logs: 'Logs', yaml: 'YAML', text: 'Prose', log_repeats: 'Log, repeats', log_unique: 'Log, unique lines',
  stack_trace: 'Stack trace', grep_hits: 'Grep hits', file_listing: 'File listing', shell_output: 'Shell output',
  base64_blob: 'Base64 blob', filler_prose: 'Filler prose',
}

export const VERDICT_TEXT = { safe: 'safe', blind: 'blind (set could not show harm)', loss: 'lost answers', unproven: 'unproven', unmeasured: 'not measured' }
export const DEFAULT_TEXT = { always_on: 'always on', shadow_only: 'shadow only', never: 'never' }

export function fmtCount(n) {
  const v = Number(n) || 0
  if (v >= 1e6) return `${(v / 1e6).toFixed(1)}M`
  if (v >= 1e4) return `${(v / 1e3).toFixed(0)}k`
  return v.toLocaleString('en-US')
}

/** Dollars with the sign kept (a cut inside a warm cached prefix can cost more than it saves). */
export function fmtUsd(v) {
  const n = Number(v) || 0
  const a = Math.abs(n)
  return fmtMoney(n, { digits: a >= 1 ? 2 : a >= 0.01 ? 3 : 4 })   // shadow figures are small: the finer digits are the point
}

/** The evidence cell of one row: matrix verdict and proposed default, or the plain absence of evidence. */
export function evidenceText(ev) {
  if (!ev) return { text: 'no matrix cell for this combination', tone: 'plain', known: false }
  const tone = ev.default === 'always_on' ? 'ok' : ev.default === 'never' ? 'bad' : 'warn'
  const change = ev.delta_points == null ? '' : `, quality ${ev.delta_points > 0 ? '+' : ''}${ev.delta_points} points`
  return {
    text: `${VERDICT_TEXT[ev.verdict] || ev.verdict}; default ${DEFAULT_TEXT[ev.default] || ev.default}`,
    detail: `Matrix (synthetic tasks, one model): ${ev.tasks} tasks, ${ev.tokens_saved_pct}% fewer tokens${change}.`, tone, known: true,
  }
}

/** Table rows in a fixed order (sub-kind name, then technique order), with display strings. */
export function shadowRows(data) {
  const rows = (data && data.rows) || []
  return rows.slice().sort((a, b) =>
    (KIND_LABEL[a.sub_kind] || a.sub_kind).localeCompare(KIND_LABEL[b.sub_kind] || b.sub_kind) ||
    TECH_ORDER.indexOf(a.technique) - TECH_ORDER.indexOf(b.technique)).map(r => {
    const rc = r.recall || {}
    return {
      key: `${r.sub_kind}/${r.technique}`, kind: KIND_LABEL[r.sub_kind] || r.sub_kind, technique: TECHNIQUE_LABEL[r.technique] || r.technique,
      blocks: Number(r.blocks) || 0, savedBlocks: Number(r.blocks_saved) || 0, bytes: Number(r.bytes_in) || 0,
      savePct: r.save_pct == null ? null : Number(r.save_pct), tokensSaved: Number(r.tokens_save) || 0,
      usdCold: Number(r.usd_cold) || 0, usdWarm: Number(r.usd_warm) || 0, rewrite: Number(r.rewrite_prefix_tokens) || 0,
      hasRecall: Number(rc.n) > 0, recallMean: rc.mean, recallN: Number(rc.n) || 0, lt80Pct: rc.lt80_pct,
      buckets: (rc.buckets || []).map(Number), enough: !!r.enough, evidence: evidenceText(r.evidence),
    }
  })
}

/** The state line above the table: off, collecting, or a summary (ready). Honest about what the numbers are. */
export function shadowState(data) {
  if (!data) return { kind: 'loading', text: '' }
  if (data.state === 'off') return { kind: 'off', text: data.message }
  if (data.state === 'collecting') return { kind: 'collecting', text: data.message }
  const sk = data.skipped || {}
  const parts = [`${fmtCount(data.requests)} requests and ${fmtCount(data.blocks_seen)} blocks analysed`]
  const skipped = Object.entries(sk).filter(([, n]) => n > 0).map(([k, n]) => `${k.replace(/_/g, ' ')} ${fmtCount(n)}`)
  if (skipped.length) parts.push(`not analysed: ${skipped.join(', ')}`)
  const errs = Object.entries(data.errors || {}).filter(([, n]) => n > 0).map(([k, n]) => `${k} ${fmtCount(n)}`)
  if (errs.length) parts.push(`errors: ${errs.join(', ')}`)
  return { kind: 'ready', text: parts.join(' · ') }
}

/** A ten-bucket histogram as a compact string: counts from 0.0-0.1 up to 0.9-1.0. */
export function bucketText(b) {
  return (b || []).length ? b.join(' ') : ''
}
