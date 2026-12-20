// Guide props of the run page, from the run's guard answer (GET /api/runs/{id}/guard).
const n = x => (typeof x === 'number' && Number.isFinite(x) ? x : 0)

/** Under the Guard strip: is the run inside its limits? Healthy without warnings or blocks; else go to the warnings. */
export function guardRunGuide(g, runId) {
  const warnings = n(g && g.warnings), blocks = n(g && g.blocks)
  return {
    answers: 'Is this run inside its guard limits?', watch: 'spend above the warn line, or any block',
    healthy: warnings === 0 && blocks === 0 && !(g && g.stopped),
    action: { label: warnings || blocks ? `Review the ${warnings + blocks} warning${warnings + blocks === 1 ? '' : 's'}` : 'Review warnings', to: `/runs/${runId}?tab=warnings` },
  }
}
