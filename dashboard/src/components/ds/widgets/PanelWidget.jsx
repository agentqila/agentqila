import React from 'react'
import Alert from '../Alert'
import { panelComponent } from './panels'

/* A panel widget: the existing component the Rust panel registry names (spec.panel), rendered unchanged inside the frame.
   It does its own reads and polling. A panel nobody registered is an error, never an empty box.
   Props: spec, filter (the global filter, passed through), panels (optional extra {name: Component}). */
export default function PanelWidget({ spec, filter, panels }) {
  const Comp = panelComponent(spec.panel, panels)
  if (!Comp) return <Alert tone="error" title="Panel not available" testid={spec.testid ? `${spec.testid}-error` : undefined}>This dashboard names the panel "{String(spec.panel)}", which this build does not have.</Alert>
  return <Comp filter={filter} spec={spec} />
}
