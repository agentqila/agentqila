import React from 'react'
import { setUiMode } from './uiMode'

/** The Classic header's control to try the modern interface. The way back is in the modern top bar's user menu (Interface). */
export default function ModeToggle() {
  return (
    <button type="button" data-testid="try-modern-ui" onClick={() => setUiMode('modern')} title="Switch to the modern interface (you can come back to the Classic UI any time)"
      className="shrink-0 h-7 px-2.5 rounded-lg border border-cyan-400/30 bg-cyan-500/10 text-cyan-300 cc-text-meta hover:bg-cyan-500/20 whitespace-nowrap focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400">
      Try the modern UI
    </button>
  )
}
