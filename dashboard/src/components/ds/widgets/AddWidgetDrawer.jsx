import React, { useMemo, useState } from 'react'
import DialogLayer from '../DialogLayer'
import Widget from './Widget'
import { buildWidget, choiceProblems, resolveChoice } from '../../../ds/widgetEditor'

const SELECT = 'w-full bg-white/5 border border-white/30 rounded px-2.5 py-2 text-sm text-gray-100 focus:outline-none focus:border-cyan-500/50 disabled:opacity-50'

function Field({ label, id, hint, children }) {
  return (
    <div className="space-y-1">
      <label htmlFor={id} className="block text-xs font-semibold text-gray-200">{label}</label>
      {children}
      {hint ? <p className="text-xs text-gray-400">{hint}</p> : null}
    </div>
  )
}

/* The Add widget drawer: four dropdowns (Metric, Break down by, Chart type, Compare) whose options come ONLY from the schema
   (GET /api/dashboards/schema, the Rust matrix) and a live preview that runs the real widget query. Changing the metric
   corrects any dependant choice that is no longer valid. A preview that fails or times out shows the renderer's error state.
   Props: schema, widgets (existing, for a unique id), filter (the page filter, for the preview), onAdd(spec), onClose, fetcher. */
export default function AddWidgetDrawer({ schema, widgets, filter, onAdd, onClose, fetcher }) {
  const [raw, setRaw] = useState({ metric: '', dimension: 'none', chart_type: '', compare: 'none' })
  const r = useMemo(() => resolveChoice(schema, raw), [schema, raw])
  const c = r.choice
  const problems = choiceProblems(schema, c)
  const spec = problems.length || !c.metric ? null : buildWidget(schema, c, widgets)
  const set = (k) => (e) => setRaw({ ...c, [k]: e.target.value })
  const m = (schema && schema.metrics || []).find((x) => x.key === c.metric)
  const opts = (list) => list.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)
  return (
    <DialogLayer onClose={onClose}>
      <div className="fixed inset-0 z-50 flex justify-end" role="dialog" aria-modal="true" aria-label="Add widget" data-testid="add-widget-drawer">
        <div className="absolute inset-0 bg-black/60 backdrop-blur-sm" onClick={onClose} />
        <aside data-dialog-panel tabIndex={-1} className="relative w-full max-w-md h-full overflow-y-auto bg-[#0d1117] border-l border-white/20 shadow-2xl flex flex-col">
          <div className="flex items-center justify-between px-5 py-3 border-b border-white/10">
            <h2 className="text-sm font-bold text-white">Add widget</h2>
            <button type="button" onClick={onClose} aria-label="Close" className="text-gray-400 hover:text-gray-200 p-1">{'✕'}</button>
          </div>
          <div className="flex-1 px-5 py-4 space-y-4">
            {!r.metrics.length ? <p className="text-sm text-amber-200" data-testid="add-no-schema">The metric list could not be loaded, so nothing can be added yet.</p> : null}
            <Field label="Metric" id="aw-metric" hint={m && m.tooltip ? m.tooltip : 'Any metric from the catalogue.'}>
              <select id="aw-metric" className={SELECT} data-testid="add-metric" value={c.metric} onChange={set('metric')}>{opts(r.metrics)}</select>
            </Field>
            <Field label="Break down by" id="aw-dim" hint={`${Math.max(0, r.dimensions.length - 1)} valid breakdowns for ${(m && m.label) || 'this metric'}.`}>
              <select id="aw-dim" className={SELECT} data-testid="add-dimension" value={c.dimension} onChange={set('dimension')}>{opts(r.dimensions)}</select>
            </Field>
            <Field label="Chart type" id="aw-chart">
              <select id="aw-chart" className={SELECT} data-testid="add-chart" value={c.chart_type} onChange={set('chart_type')}>{opts(r.charts)}</select>
            </Field>
            <Field label="Compare" id="aw-compare" hint={r.compares.length ? '' : 'Only a number tile can compare with the previous window.'}>
              <select id="aw-compare" className={SELECT} data-testid="add-compare" value={c.compare} onChange={set('compare')} disabled={!r.compares.length}>
                {r.compares.length ? opts(r.compares) : <option value="none">Not available for this chart</option>}
              </select>
            </Field>
            {problems.length ? <p className="text-xs text-red-300" role="alert" data-testid="add-problems">{problems.join('. ')}</p> : null}
            <div className="space-y-1">
              <div className="text-xs font-semibold text-gray-200">Live preview</div>
              <div className="rounded-lg border border-white/15 p-2 min-h-[10rem]" data-testid="add-preview">
                {spec ? <div style={{ height: spec.kind === 'stat' ? '8rem' : '14rem' }}><Widget key={JSON.stringify(spec)} spec={{ ...spec, testid: undefined }} filter={filter} schema={schema} fetcher={fetcher} pollMs={0} /></div> : <p className="text-xs text-gray-500 p-2">Choose a valid combination to preview it.</p>}
              </div>
            </div>
          </div>
          <div className="flex justify-end gap-2 px-5 py-3 border-t border-white/10">
            <button type="button" onClick={onClose} className="px-3 py-1.5 rounded border border-white/30 text-sm text-gray-100 hover:bg-white/10" data-testid="add-cancel">Cancel</button>
            <button type="button" disabled={!spec} onClick={() => spec && onAdd(spec)} className="px-3 py-1.5 rounded bg-cyan-500 text-black text-sm font-semibold hover:bg-cyan-400 disabled:opacity-40" data-testid="add-confirm">Add</button>
          </div>
        </aside>
      </div>
    </DialogLayer>
  )
}
