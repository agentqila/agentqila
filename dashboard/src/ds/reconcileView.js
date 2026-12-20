// View model of Account > Reconciliation. The statuses (ok, review, mismatch) and every number are the server's (Rust);
// this file only maps a status to a badge and formats figures. Pure (node --test).

const BADGE = {
  ok: { status: 'ok', label: 'OK' },
  review: { status: 'warning', label: 'Review' },
  mismatch: { status: 'blocked', label: 'Mismatch' },
}

import { fmtMoney } from './format.js'

export const badgeOf = (status) => BADGE[status] || { status: 'unknown', label: String(status || 'Unknown') }

const int = (n) => Number(n || 0).toLocaleString('en-US')

export const fmtInt = int

export const fmtDiff = (n) => (Number(n) > 0 ? '+' : '') + int(n)

export const fmtPct = (p) => `${Number(p || 0).toLocaleString('en-US', { maximumFractionDigits: 2 })}%`

export const fmtUsd = (n) => fmtMoney(Number(n || 0), { digits: 2 })

/** One sentence for the top of a report. */
export function summaryLine(rep) {
  if (!rep || !rep.counts) return ''
  const c = rep.counts
  const th = rep.thresholds || {}
  return `${c.mismatch} mismatch, ${c.review} to review, ${c.ok} ok (ok up to ${th.ok_pct}%, review up to ${th.review_pct}%).`
}

/** The rows to show: those that need a look first, or all. The server already sorts the worst first. */
export const visibleRows = (rep, showAll) => ((rep && rep.rows) || []).filter(r => showAll || r.status !== 'ok')

export const PRESENCE_NOTE = {
  only_invoice: 'On the invoice only: nothing was recorded for this day and model.',
  only_recorded: 'Recorded only: the invoice has no line for this day and model.',
}

export const MAX_MB = (bytes) => Math.round(Number(bytes || 0) / 1048576)

const PROVIDER = { anthropic: 'Anthropic', openai: 'OpenAI', bedrock: 'AWS Bedrock' }

/** How a comparison got its figures: pulled by a connector, or a file somebody imported. */
export function sourceLine(imp) {
  if (!imp) return ''
  return imp.source === 'pulled' ? `Pulled automatically from ${PROVIDER[imp.provider] || imp.provider}` : 'Imported'
}
