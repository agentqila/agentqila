import { BTN } from '../workspace/panels'
import { draftLines, driftKindOptions, driftRows, driftSummary, impactRows, previewNotes, previewSummary, saveState } from '../../ds/identityPreview'

const TH = 'text-left text-gray-500 font-normal py-1 pr-3'
const TD = 'py-1.5 pr-3 align-top'
const SELECT = 'bg-white/5 border border-white/10 rounded px-2 py-1 text-xs text-gray-200'
const KIND_CLASS = { gain: 'text-green-300', lose: 'text-red-300', change: 'text-yellow-300' }

// The table under "Preview impact": who gains, loses or changes role, node by node, before and after (the server's answer
// to POST /api/account/identity/mappings/preview; nothing is saved by looking at it).
export function ImpactTable({ res }) {
  const rows = impactRows(res.rows)
  const notes = previewNotes(res)
  return (
    <div className="space-y-2" data-testid="impact-preview">
      <p className="text-xs text-gray-200" data-testid="impact-summary">{previewSummary(res)}</p>
      {notes.map(n => <p key={n} className="cc-text-label text-yellow-300" data-testid="impact-note">{n}</p>)}
      {rows.length > 0 && (
        <table className="w-full text-xs">
          <thead><tr><th className={TH}>Person</th><th className={TH}>Where</th><th className={TH}>Effect</th><th className={TH}>Before</th><th className={TH}>After</th><th className={TH}>Why</th></tr></thead>
          <tbody>
            {rows.map(r => (
              <tr key={r.key} className="border-t border-white/5" data-kind={r.kind}>
                <td className={TD + ' text-gray-200'}>{r.name}</td>
                <td className={TD + ' text-gray-400'}>{r.node}</td>
                <td className={TD + ' ' + (KIND_CLASS[r.kind] || '')}>{r.label}{r.direction ? ` (${r.direction})` : ''}</td>
                <td className={TD + ' font-mono text-gray-400'}>{r.before}</td>
                <td className={TD + ' font-mono text-gray-200'}>{r.after}{r.capped && <span className="ml-1 text-yellow-300" title={r.cappedNote} data-testid="impact-capped">capped</span>}</td>
                <td className={TD + ' text-gray-500'}>{r.why}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  )
}

// The staged edits with Preview impact and Save. Save stays off until the exact draft on screen was previewed.
export function DraftBox({ draft, gname, wname, previewedKey, preview, busy, onPreview, onSave, onClear }) {
  const lines = draftLines(draft, gname, wname)
  const save = saveState(draft, previewedKey)
  if (!lines.length) return <p className="cc-text-label text-gray-600" data-testid="draft-empty">No pending changes. Add, change or remove a mapping to stage it here.</p>
  return (
    <div className="rounded border border-cyan-500/20 p-3 space-y-2" data-testid="mapping-draft">
      <h3 className="text-xs font-bold text-gray-200">Pending changes (not saved)</h3>
      <ul className="text-xs text-gray-300 list-disc pl-4">
        {lines.map(l => <li key={l.key}>{l.text}</li>)}
      </ul>
      <div className="flex flex-wrap items-center gap-2">
        <button type="button" className={BTN} disabled={busy} onClick={onPreview} data-testid="preview-impact">Preview impact</button>
        <button type="button" className={BTN} disabled={busy || !save.ok} title={save.reason} onClick={onSave} data-testid="save-draft">Save changes</button>
        <button type="button" className="cc-text-label font-mono text-gray-400" disabled={busy} onClick={onClear}>Discard</button>
        {!save.ok && <span className="cc-text-label text-gray-500" data-testid="save-reason">{save.reason}</span>}
      </div>
      {preview && <ImpactTable res={preview} />}
    </div>
  )
}

// The drift tab: where stored roles and memberships differ from the current mappings, each with the reason and what to do.
export function DriftPanel({ res, kind, onKind }) {
  const rows = driftRows(res.rows, kind)
  const options = driftKindOptions(res.counts)
  return (
    <section className="rounded-lg border border-white/5 p-4 space-y-3" data-testid="identity-drift">
      <h2 className="text-sm font-bold text-gray-200">Drift</h2>
      <p className="text-xs text-gray-400" data-testid="drift-summary">{driftSummary(res)}</p>
      {res.partial && <p className="cc-text-label text-yellow-300">Only the first {res.people_limit} people were read; the findings are incomplete.</p>}
      {options.length > 0 && (
        <label className="cc-text-label text-gray-500">Show
          <select className={SELECT + ' ml-2'} value={kind} onChange={e => onKind(e.target.value)} data-testid="drift-kind">
            <option value="">All findings</option>
            {options.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
          </select>
        </label>
      )}
      {rows.length > 0 && (
        <table className="w-full text-xs">
          <thead><tr><th className={TH}>Finding</th><th className={TH}>Subject</th><th className={TH}>Expected</th><th className={TH}>Stored</th><th className={TH}>Why</th><th className={TH}>Suggested action</th></tr></thead>
          <tbody>
            {rows.map(r => (
              <tr key={r.key} className="border-t border-white/5" data-kind={r.kind}>
                <td className={TD + ' text-gray-200'}>{r.label}</td>
                <td className={TD + ' text-gray-300'}>{r.subject}{r.node && r.node !== 'org' ? <span className="text-gray-500"> in {r.node}</span> : null}</td>
                <td className={TD + ' font-mono text-gray-400'}>{r.expected}</td>
                <td className={TD + ' font-mono text-gray-400'}>{r.actual}</td>
                <td className={TD + ' text-gray-400'}>{r.reason}</td>
                <td className={TD + ' text-gray-300'}>{r.action}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  )
}
