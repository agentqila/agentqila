// The Quality > Evaluation front door (owner feedback: outcome evaluation had no page and no link). Pure: turns the answer of
// GET /api/eval/overview (counts only) into the story sentence, the headline, the one next action, the section cards and the
// entity links. Every figure is honest: an unknown one is a dash, an unmeasured one says so, nothing is invented.
import { MIN_LABELS_DEFAULT, KAPPA_BAR_DEFAULT, NOT_MEASURABLE, percent, usd, verdictText } from './evalView.js'

export const OVERVIEW_URL = '/api/eval/overview'
/** Runs start from the command line or CI (the dashboard does not start them); this is the command, `DATASET.jsonl` to fill in. */
export const RUN_COMMAND = 'agentqila eval run --dataset DATASET.jsonl --target module:function --metrics reference_check --store postgres'
export const NEEDS_DB = 'Outcome evaluation needs the database, which this install has not connected.'

const finite = (v) => typeof v === 'number' && Number.isFinite(v)
const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`

/** Read state of the overview: loading | off (no database) | error | timeout | ready. `read` is {data, status, error, loading}. */
export function readState(read) {
  if (!read || read.loading) return 'loading'
  const d = read.data
  if (read.status === 503 && /needs the database/i.test(String((d && d.error) || read.error || ''))) return 'off'
  if (read.status !== 200 || !d || typeof d !== 'object') return 'error'
  if (d.available === false && d.timed_out) return 'timeout'
  if (!d.datasets || !d.calibration) return 'error'
  return 'ready'
}

/** "2 h ago" from an ISO time; a dash when unknown. */
export function ago(iso, nowMs = Date.now()) {
  const t = Date.parse(iso)
  if (!Number.isFinite(t)) return '—'
  const s = Math.max(0, Math.round((nowMs - t) / 1000))
  if (s < 60) return 'just now'
  if (s < 3600) return `${Math.floor(s / 60)} min ago`
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`
  return `${Math.floor(s / 86400)} d ago`
}

/** Nothing set up: no dataset and no run. */
export const isEmpty = (d) => !!d && d.datasets.count === 0 && (!d.runs || d.runs.count === 0)

/** Calibration of the judges that scored something: [{key, label, n, status, need}] worst first; `min` is the label bar. */
export function judges(d) {
  const cal = d.calibration || {}
  const min = finite(cal.min_labels) ? cal.min_labels : MIN_LABELS_DEFAULT
  const rank = { needs_human_review: 0, too_few_labels: 1, judge_ok: 2 }
  return (cal.groups || []).map((g) => ({
    key: `${g.judge_model}|${g.metric}|${g.rubric_version}`,
    label: `judge ${g.judge_model} rubric ${g.metric} v${g.rubric_version}`,
    n: g.n || 0, status: g.status, kappa: g.kappa, need: Math.max(0, min - (g.n || 0)), min,
  })).sort((a, b) => (rank[a.status] ?? 1) - (rank[b.status] ?? 1) || b.n - a.n)
}

/** One judge's state as a phrase. */
export function judgeState(j, bar = KAPPA_BAR_DEFAULT) {
  if (j.status === 'judge_ok') return `calibrated (${j.n} labels)`
  if (j.status === 'needs_human_review') return `needs human review (${j.n} labels, kappa below ${bar} or undefined)`
  return `not yet calibrated (${j.n} of ${j.min} labels)`
}

/** The last run's pass phrase; the pass rate is over the checks that have a pass flag. */
export function runPhrase(r) {
  if (!r) return ''
  if (r.status === 'failed') return 'failed to finish'
  const part = r.status === 'capped' ? ' (stopped at its spend cap: partial)' : ''
  if (!finite(r.pass_rate)) return `scored no pass or fail checks (${NOT_MEASURABLE})${part}`
  return `passed ${percent(r.pass_rate)} of ${plural(r.judged_cells, 'check', 'checks')}${part}`
}

export const gatePhrase = (r) => (r && typeof r.gate_pass === 'boolean' ? `gate ${r.gate_pass ? 'passed' : 'failed'}${r.gate_default ? ' with default settings' : ''}` : '')

/** Production sampling: honest about what is known (it runs from a job, so "has not run today" is all a read can say). */
export function productionPhrase(p) {
  if (!p) return 'production sampling is unknown'
  if (p.state === 'ran') return `production sampling ran today (UTC): ${plural(p.judged_traces_today, 'trace', 'traces')} judged, ${usd(p.spend_usd_today)} of ${usd(p.cap_usd)} daily cap recorded`
  return 'production sampling has not run today (UTC)'
}

export const compareLabel = (c) => (c ? verdictText(c.verdict) : '')

/** The story: one honest sentence from the real counts. */
export function storySentence(d, nowMs = Date.now()) {
  if (isEmpty(d)) return 'Outcome evaluation is not set up yet: no datasets and no runs.'
  const parts = [plural(d.datasets.count, 'dataset', 'datasets')]
  const r = d.last_run
  if (r) {
    const gate = gatePhrase(r)
    parts.push(`last run ${ago(r.created_at, nowMs)} on ${r.dataset_name} ${runPhrase(r)}${gate ? ` (${gate})` : ''}`)
  } else parts.push('no runs yet')
  if (d.compare) parts.push(`against the previous run: ${compareLabel(d.compare).toLowerCase()}`)
  const js = judges(d)
  const bad = js.filter((j) => j.status !== 'judge_ok')
  if (js.length && !bad.length) parts.push(js.length === 1 ? `${js[0].label} is calibrated` : `all ${js.length} judges are calibrated`)
  else if (bad.length) parts.push(`${bad[0].label} is ${judgeState(bad[0], d.calibration.kappa_bar)}${bad.length > 1 ? ` (and ${bad.length - 1} more)` : ''}`)
  parts.push(productionPhrase(d.production))
  const a = d.drift && d.drift.alerts_7d
  if (finite(a) && a > 0) parts.push(`${plural(a, 'drift alert', 'drift alerts')} in the last 7 days`)
  else if (!finite(a)) parts.push('drift alerts unknown')
  return `Outcome evaluation: ${parts.join('; ')}.`
}

/** Plain notes for the strip: what the page could not read (an unknown figure is said to be unknown, never shown as zero). */
export function notes(d) {
  const a = d.drift && d.drift.alerts_7d
  return finite(a) ? [] : ['Drift alerts are unknown: the alert list could not be read.']
}

/** The tone of the headline. */
export function storyTone(d) {
  if (isEmpty(d)) return 'plain'
  const r = d.last_run
  const a = d.drift && d.drift.alerts_7d
  if ((r && r.gate_pass === false) || (d.compare && d.compare.verdict === 'worse') || (finite(a) && a > 0) || judges(d).some((j) => j.status === 'needs_human_review')) return 'warn'
  if (judges(d).some((j) => j.status !== 'judge_ok')) return 'info'
  return r && r.gate_pass ? 'ok' : 'plain'
}

/** HubHeadline content from a read. Never states a figure it did not read. */
export function overviewHeadline(read, nowMs = Date.now()) {
  const st = readState(read)
  if (st === 'loading') return { text: 'Reading outcome evaluation', tone: 'plain' }
  if (st === 'off') return { text: NEEDS_DB, tone: 'plain' }
  if (st === 'timeout') return { text: 'Outcome evaluation took too long to read, so this page cannot say what is set up. Try again.', tone: 'warn' }
  if (st === 'error') return { text: 'Outcome evaluation could not be read (the request failed), so this page cannot say what is set up.', tone: 'warn' }
  return { text: storySentence(read.data, nowMs), tone: storyTone(read.data) }
}

/** The one primary action. `to` is a page path relative to the Quality hub base (`datasets#eval-datasets`) or an absolute app path
 *  (starts with `/`); `command` is shown with a copy button. kind: create_dataset | run | label | review_compare | review_drift | run_again. */
export function nextAction(d) {
  if (d.datasets.count === 0) return { kind: 'create_dataset', label: 'Create a dataset', why: 'A dataset of questions with the answers you expect is what every run is scored against.', to: 'datasets#eval-datasets' }
  if (!d.last_run) return { kind: 'run', label: 'Run an evaluation', why: 'Runs start from the command line or CI, not from this page. Fill in the dataset file and the function that answers.', command: RUN_COMMAND }
  const a = d.drift && d.drift.alerts_7d
  if (finite(a) && a > 0) return { kind: 'review_drift', label: `Review ${plural(a, 'drift alert', 'drift alerts')}`, why: 'Judged production quality moved away from its own baseline.', to: '/guard/alerts', absolute: true }
  if (d.compare && d.compare.verdict === 'worse') return { kind: 'review_compare', label: 'See what got worse', why: 'The latest run scored worse than the previous run on the same dataset.', to: 'setups#eval-compare' }
  const js = judges(d)
  const open = js.find((j) => j.status === 'too_few_labels')
  if (open) return { kind: 'label', label: `Label ${open.need} more ${open.need === 1 ? 'answer' : 'answers'} to calibrate the judge`, why: `${open.label} has ${open.n} of ${open.min} human labels; until then its scores are unconfirmed.`, to: 'checks#eval-calibration' }
  return { kind: 'run_again', label: 'Run an evaluation after your next change', why: 'Run again after a prompt, model or config change, then compare the two runs.', command: RUN_COMMAND }
}

/** The three steps of the empty install. */
export function startSteps() {
  return [
    { n: 1, title: 'Create a dataset', body: 'Import questions and expected answers (DeepEval, Ragas, LangSmith, OpenAI evals or JSONL).', to: 'datasets#eval-datasets', cta: 'Open Datasets' },
    { n: 2, title: 'Run an evaluation', body: 'Runs start from the command line or CI.', command: RUN_COMMAND },
    { n: 3, title: 'Check the judge', body: 'Label some answers by hand so you know how far to trust the judge.', to: 'checks#eval-calibration', cta: 'Open Checks' },
  ]
}

/** The five cards, one per existing section: the question it answers, its state now, where it is. `to` relative to the hub base. */
export function cards(d) {
  const r = d.last_run
  const js = judges(d)
  const ok = js.filter((j) => j.status === 'judge_ok').length
  const p = d.production
  return [
    { id: 'datasets', title: 'Datasets', question: 'What do you test your agent against?', to: 'datasets#eval-datasets',
      state: d.datasets.count ? `${plural(d.datasets.count, 'dataset', 'datasets')}, ${plural(d.datasets.items, 'item', 'items')} in the latest versions` : 'None yet' },
    { id: 'setups', title: 'Compare setups', question: 'Did a prompt, model or config change help or hurt?', to: 'setups#eval-compare',
      state: d.compare ? `Latest run against the previous one: ${compareLabel(d.compare).toLowerCase()}` : 'Needs two runs on the same dataset' },
    { id: 'results', title: 'Results', question: 'How did the last run score, and how is production quality?', to: 'results',
      state: r ? `${r.dataset_name} ${r.dataset_version}: ${runPhrase(r)}, ${ago(r.created_at)}` : 'No runs yet' },
    { id: 'checks', title: 'Checks', question: 'Can you trust the judge?', to: 'checks#eval-calibration',
      state: !js.length ? 'No judge has scored anything yet' : `${ok} of ${plural(js.length, 'judge', 'judges')} calibrated${js.length > ok ? '; the rest need labels or review' : ''}` },
    { id: 'production', title: 'Production', question: 'Is quality holding up on real traffic?', to: 'results#eval-production',
      state: p && p.state === 'ran' ? `Sampling ran today (UTC): ${plural(p.judged_traces_today, 'trace', 'traces')} judged` : 'Sampling has not run today (UTC)' },
  ]
}

/** Links to the things named in the story: last run, datasets, drift alerts. `to` relative to the hub base unless `absolute`. */
export function entityLinks(d) {
  const out = []
  const r = d.last_run
  if (r) out.push({ id: 'last-run', label: `Last run ${String(r.run_id).slice(0, 8)} on ${r.dataset_name} ${r.dataset_version}`, to: 'setups#eval-compare', hint: 'choose it as the candidate run to see its scores and the gate' })
  for (const x of (d.datasets.latest || [])) out.push({ id: `dataset-${x.name}`, label: `${x.name} ${x.version} (${plural(x.items, 'item', 'items')})`, to: 'datasets#eval-datasets' })
  const a = d.drift && d.drift.alerts_7d
  if (finite(a) && a > 0) out.push({ id: 'drift', label: `${plural(a, 'drift alert', 'drift alerts')} (last 7 days)`, to: '/guard/alerts', absolute: true, hint: 'the Alerts list shows eval alerts with their source' })
  return out
}

/** Join a hub-relative target onto the hub base (`/w/ws/offline-eval`); absolute targets are left to the caller's ws prefix.
 *  Results and Checks are Quality tabs (observed in live traffic), so they join onto the sibling `/quality` base. */
const QUALITY_TARGETS = ['results', 'checks']
export const hrefFor = (base, to) => {
  const head = String(to).split(/[#?]/)[0]
  return QUALITY_TARGETS.includes(head) ? `${base.replace(/\/offline-eval$/, '/quality')}/${to}` : `${base}/${to}`
}
