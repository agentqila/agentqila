import React from 'react'

// One look for every notice in the dashboard: an inline message with an icon, a tinted card and a left accent.
// tone: error | warn | info | ok. The words carry the meaning; colour and icon only reinforce it.
// error and warn use role="alert" (announced at once); info and ok use role="status" (announced politely).
const TONES = {
  error: { box: 'border-red-500/30 bg-red-500/[0.07] text-red-100', accent: 'bg-red-400', icon: 'text-red-300', title: 'text-red-200', role: 'alert' },
  warn: { box: 'border-amber-500/30 bg-amber-500/[0.07] text-amber-100', accent: 'bg-amber-400', icon: 'text-amber-300', title: 'text-amber-200', role: 'alert' },
  info: { box: 'border-sky-500/30 bg-sky-500/[0.07] text-sky-100', accent: 'bg-sky-400', icon: 'text-sky-300', title: 'text-sky-200', role: 'status' },
  ok: { box: 'border-emerald-500/30 bg-emerald-500/[0.07] text-emerald-100', accent: 'bg-emerald-400', icon: 'text-emerald-300', title: 'text-emerald-200', role: 'status' },
}

const PATHS = {
  error: 'M12 9v4m0 4h.01M10.3 3.9 2.4 17.5A2 2 0 0 0 4.1 20.5h15.8a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z',
  warn: 'M12 9v4m0 4h.01M10.3 3.9 2.4 17.5A2 2 0 0 0 4.1 20.5h15.8a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z',
  info: 'M12 16v-4m0-4h.01M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0Z',
  ok: 'm9 12 2 2 4-4m6 2a9 9 0 1 1-18 0 9 9 0 0 1 18 0Z',
}

export default function Alert({ tone = 'error', title, children, action, onDismiss, className = '', testid, ...rest }) {
  const t = TONES[tone] || TONES.error
  return (
    <div role={t.role} data-testid={testid} data-tone={tone} {...rest}
      className={`relative flex items-start gap-2.5 rounded-lg border pl-4 pr-3 py-2.5 cc-text-body overflow-hidden ${t.box} ${className}`}>
      <span aria-hidden="true" className={`absolute left-0 top-0 bottom-0 w-1 ${t.accent}`} />
      <svg aria-hidden="true" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" strokeWidth="2"
        strokeLinecap="round" strokeLinejoin="round" className={`shrink-0 mt-px ${t.icon}`}><path d={PATHS[tone] || PATHS.error} /></svg>
      <div className="min-w-0 flex-1">
        {title ? <div className={`font-semibold ${t.title}`}>{title}</div> : null}
        {children ? <div className={title ? 'opacity-90' : ''}>{children}</div> : null}
      </div>
      {action ? <div className="shrink-0 self-center">{action}</div> : null}
      {onDismiss ? (
        <button type="button" onClick={onDismiss} aria-label="Dismiss"
          className="shrink-0 -mr-1 px-1.5 text-base leading-none opacity-60 hover:opacity-100">×</button>) : null}
    </div>
  )
}
