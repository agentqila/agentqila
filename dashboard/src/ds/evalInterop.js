// Export of recent runs as DeepEval / Confident AI test cases, and import of a DeepEval run (Confident AI parity, task 2b).
// Fixed-set fields are dropdowns whose options are the server's own lists (GET /api/eval/review/options: export_formats,
// import_formats), never typed and never hard-coded here; the labels below only dress an id the server sent.
import { MAX_TRACES } from './evalReview.js'

const FORMAT_LABELS = {
  confident: 'Confident AI test cases (JSON)',
  deepeval: 'DeepEval goldens (JSON)',
  deepeval_conversational: 'DeepEval conversational goldens (JSON)',
  ragas: 'Ragas (JSONL)',
  langsmith: 'LangSmith (JSONL)',
  openai_evals: 'OpenAI evals (JSONL)',
  auto: 'detect from the rows',
}

const choices = list => (Array.isArray(list) ? list : []).filter(x => typeof x === 'string' && x).map(id => ({ id, label: FORMAT_LABELS[id] || id }))

export const exportFormatChoices = options => choices(options && options.export_formats)
export const importFormatChoices = options => choices(options && options.import_formats)

// The request of the export dialog. The privacy gate is not part of it: the server decides what a tier may hold.
export function exportBody(f, options) {
  const formats = exportFormatChoices(options).map(c => c.id)
  if (!formats.includes(f.format)) return { error: 'Choose a format from the list.' }
  if (!['metadata', 'content'].includes(f.tier)) return { error: 'Choose a tier.' }
  const n = Number(f.n)
  if (!Number.isInteger(n) || n < 1 || n > MAX_TRACES) return { error: `Runs to export: a whole number from 1 to ${MAX_TRACES}.` }
  const hours = Number(f.hours)
  if (!Number.isInteger(hours) || hours < 1 || hours > 24 * 90) return { error: 'Time window: 1 hour to 90 days.' }
  return { body: { format: f.format, tier: f.tier, n, hours, clients: f.client ? [f.client] : [], agent: f.agent || '', failed_only: !!f.failed_only } }
}

export const EXPORT_REFUSALS = {
  content_off: 'The content tier is not available here: it needs the judging switch on content, content storage on for the client, and a client profile that keeps content.',
  no_runs: 'No recent run matched, so there is nothing to export.',
  format_invalid: 'That format is not offered by the server.',
}
export const exportRefusalText = r => (r && (EXPORT_REFUSALS[r.error] || r.message || r.error)) || 'The export was refused.'

const pct = x => (typeof x === 'number' ? x.toFixed(2) : 'no score')

// Rows of the import summary: one per metric with its counts and mean; the server sends counts and codes only.
export function importSummaryRows(s) {
  return ((s && s.metrics) || []).map(m => ({ metric: m.metric, scored: m.scored, unscored: m.unscored, mean: pct(m.mean), inverted: !!m.inverted }))
}
export function importHeadline(s) {
  if (!s) return ''
  const run = s.run || {}
  const bits = [`${s.cases} test case${s.cases === 1 ? '' : 's'}`, `${(s.metrics || []).length} metric${(s.metrics || []).length === 1 ? '' : 's'}`]
  if ((s.unmapped || []).length) bits.push(`${s.unmapped.length} not in the catalog or lower-is-better`)
  if (s.skipped_conversational) bits.push(`${s.skipped_conversational} conversational case${s.skipped_conversational === 1 ? '' : 's'} not imported`)
  return `${run.run_id || 'DeepEval run'}: ${bits.join(', ')}.`
}
