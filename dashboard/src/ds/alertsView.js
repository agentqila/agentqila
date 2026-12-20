// View helpers of the Alerts and routing page. Channels (GET /api/rules/channels) and rule-action deliveries
// (GET /api/rules/firings) exist; routing rules, quiet hours, escalation and Needs attention routing do not (see the
// capture register), so they are not modelled here.
const arr = (x) => (Array.isArray(x) ? x : [])

/** A delivery outcome in words: 'done' | 'failed: ...' | 'pending' | 'skipped: ...' | unknown. */
export function outcomeWord(outcome) {
  const o = String(outcome || '')
  if (o === 'done') return { word: 'Delivered', tone: 'ok' }
  if (o.startsWith('failed')) return { word: 'Failed', tone: 'bad', detail: o.replace(/^failed:?\s*/, '') }
  if (o === 'pending') return { word: 'Pending', tone: 'info' }
  if (o.startsWith('skipped')) return { word: 'Skipped', tone: 'warn', detail: o.replace(/^skipped:?\s*/, '') }
  return { word: o || 'Unknown', tone: 'plain' }
}

/** Channel rows: id, kind, a one-line target (masked URL and format, or the kind's own words), source, and whether a test can be sent. */
export function channelRows(data) {
  return arr(data && data.channels).map((c) => {
    const cfg = c.config || {}
    const target = c.kind === 'webhook' ? `${cfg.url || 'no url'} (${cfg.format || 'json'})` : c.kind === 'desktop' ? 'desktop notification' : c.kind === 'statusline' ? 'terminal status line' : String(c.kind || '')
    return { id: c.id, kind: c.kind, target, source: c.source || '', testable: c.kind !== 'statusline', canTest: c.can_test !== false }
  })
}

/** Delivery log rows from rule firings: one row per notify action, newest first. */
export function deliveryRows(firings) {
  const out = []
  for (const f of arr(firings)) {
    const actions = arr(f.actions).filter((a) => a && (a.channel || a.outcome))
    const base = { id: f.id, when: f.created_at, runId: f.root_run_id || f.run_id || '', text: `${f.rule_name || f.rule_id || 'rule'} fired (${f.trigger || 'rule'})` }
    if (!actions.length) { out.push({ ...base, key: `${f.id}`, channel: '-', ...outcomeWord(f.outcome) }); continue }
    actions.forEach((a, i) => out.push({ ...base, key: `${f.id}.${i}`, channel: a.channel || a.kind || a.type || '-', ...outcomeWord(a.outcome || f.outcome) }))
  }
  return out
}

/** Counts for the guide: channels whose last test (this session) failed. */
export function failedTests(results) {
  return Object.values(results || {}).filter((r) => r && r.ok === false).length
}
