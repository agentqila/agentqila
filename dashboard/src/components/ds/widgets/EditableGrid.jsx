import React from 'react'
import ReactGridLayout, { useContainerWidth, verticalCompactor } from 'react-grid-layout'
import 'react-grid-layout/css/styles.css'
import Widget from './Widget'
import { toLayout } from '../../../ds/widgetEditor'
import { sortedWidgets } from '../../../ds/widgets'

export const ROW_HEIGHT = 72
export const GAP = 12
export const NARROW_PX = 720

/* Placement of a dashboard's widgets with react-grid-layout (12 columns): the one grid for both the view and the edit mode, so
   entering Edit does not move anything. react-grid-layout does placement only; the widgets render themselves (<Widget/>).
   In edit mode every card gets an overlay that is the drag handle (pointer events, via react-grid-layout), a trash button and
   the resize handles of the library. Below NARROW_PX the cards stack in reading order and editing is off (a 12-column drag
   target is not usable on a phone).
   Props: widgets (the draft's widgets), editing, onLayout(layout), onRemove(id), onCsv(spec), filter, schema, panels, fetcher, pollMs. */
export default function EditableGrid({ widgets, editing, onLayout, onRemove, onCsv, filter, schema, panels, overrides, fetcher, pollMs, onResult, testid = 'dash-grid' }) {
  const { width, containerRef } = useContainerWidth({ initialWidth: 1200 })
  const narrow = width > 0 && width < NARROW_PX
  const list = Array.isArray(widgets) ? widgets : []
  const card = (w) => {
    const Ov = overrides && overrides[w.id]   // a page's own component for one figure the query route cannot give (e.g. a workspace budget)
    return Ov ? <Ov spec={w} filter={filter} /> : <Widget spec={w} filter={filter} schema={schema} panels={panels} fetcher={fetcher} pollMs={pollMs} onResult={onResult} />
  }
  if (narrow) {
    return (
      <div ref={containerRef} className="space-y-3" data-testid={testid} data-layout="stacked">
        {sortedWidgets(list).map((w) => <div key={w.id} className="min-w-0 relative group">{card(w)}{onCsv && w.kind !== 'panel' ? <CsvButton onClick={() => onCsv(w)} /> : null}</div>)}
      </div>
    )
  }
  const layout = toLayout({ draft: { widgets: list } })
  return (
    <div ref={containerRef} data-testid={testid} data-layout="grid" data-editing={editing ? 'yes' : 'no'} className={editing ? 'cc-editing-grid [&_.react-resizable-handle]:z-20' : ''}>
      <ReactGridLayout
        width={width}
        layout={layout}
        gridConfig={{ cols: 12, rowHeight: ROW_HEIGHT, margin: [GAP, GAP], containerPadding: [0, 0] }}
        dragConfig={{ enabled: !!editing, handle: '.cc-drag' }}
        resizeConfig={{ enabled: !!editing, handles: ['se'] }}
        compactor={verticalCompactor}
        onDragStop={(l) => { if (editing && onLayout) onLayout(l) }}
        onResizeStop={(l) => { if (editing && onLayout) onLayout(l) }}
      >
        {list.map((w) => (
          <div key={w.id} data-widget-id={w.id} className="relative group min-w-0">
            <div className={`h-full min-w-0 overflow-auto ${editing ? 'pointer-events-none select-none opacity-90' : ''}`}>{card(w)}</div>
            {editing ? (
              <div className="cc-drag absolute inset-0 z-10 rounded-lg border border-dashed border-cyan-400/40 cursor-grab active:cursor-grabbing" data-testid={`edit-handle-${w.id}`}>
                <button type="button" aria-label={`Remove ${w.title || w.id}`} title="Remove widget" data-testid={`edit-remove-${w.id}`}
                  onMouseDown={(e) => e.stopPropagation()} onTouchStart={(e) => e.stopPropagation()} onClick={(e) => { e.stopPropagation(); onRemove && onRemove(w.id) }}
                  className="absolute right-1.5 top-1.5 px-1.5 py-0.5 rounded bg-black/60 border border-white/20 text-red-300 hover:text-red-200 hover:bg-red-500/20 text-xs">{'✕'}</button>
              </div>
            ) : (onCsv && w.kind !== 'panel' ? <CsvButton onClick={() => onCsv(w)} /> : null)}
          </div>
        ))}
      </ReactGridLayout>
    </div>
  )
}

export function CsvButton({ onClick }) {
  return (
    <button type="button" onClick={onClick} data-testid="widget-csv" title="Download this widget as CSV" aria-label="Download CSV"
      className="absolute right-2 top-2 z-10 px-1.5 py-0.5 rounded border border-white/20 bg-black/50 cc-text-meta font-mono text-gray-300 opacity-0 group-hover:opacity-100 focus:opacity-100 hover:bg-white/10">CSV</button>
  )
}
