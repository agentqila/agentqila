import { dashboardTiles, majorSentence } from '../../ds/compareRuns'

// The dashboard row of the Compare page: headline tiles for the figures people compare first. The tile with the biggest judged change is the
// major one: a strong ring and a "Biggest change" tag. Green = B is better, red = A was better, plain = no judgement.
const TONE = {
  win: 'border-emerald-400/40 bg-emerald-500/[0.07]',
  loss: 'border-rose-400/40 bg-rose-500/[0.07]',
  neutral: 'border-white/10 bg-white/[0.03]',
  same: 'border-white/10 bg-white/[0.02]',
}
const DELTA = { win: 'text-emerald-300', loss: 'text-rose-300', neutral: 'text-gray-300', same: 'text-gray-400' }
const MAJOR = { win: 'ring-2 ring-emerald-400 shadow-[0_0_24px_-6px_rgba(52,211,153,0.6)]', loss: 'ring-2 ring-rose-400 shadow-[0_0_24px_-6px_rgba(251,113,133,0.6)]' }

export default function CompareDashboard({ facts }) {
  const { tiles } = dashboardTiles(facts)
  if (!tiles.length) return null
  const sentence = majorSentence(facts)
  return (
    <section className="rounded-2xl border border-white/10 bg-gradient-to-br from-cyan-500/10 via-white/[0.03] to-transparent p-4 space-y-3" data-testid="compare-dashboard" aria-label="Comparison at a glance">
      {sentence ? <p className="text-sm font-semibold text-white" data-testid="compare-major-sentence">{sentence}</p> : null}
      <div className="grid gap-3 grid-cols-2 lg:grid-cols-3">
        {tiles.map((t) => (
          <div key={t.key} data-testid={`compare-tile-${t.key}`} data-tone={t.tone} data-major={t.major ? '1' : '0'}
            className={`relative rounded-xl border p-3 min-w-0 ${TONE[t.tone]} ${t.major ? MAJOR[t.tone] || '' : ''}`}>
            {t.major ? <span className="absolute -top-2 right-3 rounded-full bg-white text-[#0a0e17] px-2 cc-text-label font-bold" data-testid="compare-major-tag">Biggest change</span> : null}
            <div className="cc-text-label text-gray-300">{t.label}</div>
            <div className="mt-1 flex items-baseline gap-2 font-mono text-gray-100 min-w-0">
              <span className="truncate" title={`Run A: ${t.a}`}>{t.a}</span><span className="text-gray-500" aria-hidden="true">→</span><span className="truncate font-bold" title={`Run B: ${t.b}`}>{t.b}</span>
            </div>
            <div className={`mt-1 cc-text-meta font-mono ${DELTA[t.tone]}`}>{t.delta}</div>
          </div>
        ))}
      </div>
    </section>
  )
}
