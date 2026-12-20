import React from 'react'
// The standard page header in the modern screen format: one gradient card with the page title, an optional one-line description, chips
// (status, scope, counts) and the page's actions on the right. Every page opens with it, so every page reads the same way.
//
// `heading` is the page's own <h1> element, written literally at the call site (the IA ledger reads literal headings from the JSX):
//   <PageFrame heading={<h1 className="text-lg font-bold text-white">Runs</h1>} about="Every request, grouped by run." chips={<Chip>…</Chip>} actions={<button/>}>
//     …page body…
//   </PageFrame>
// The body goes below the card with the same spacing on every page.
export const FRAME_CLASS = 'rounded-2xl border border-white/10 bg-gradient-to-br from-cyan-500/10 via-white/[0.03] to-transparent p-5'

// A page opened inside a hub (PageTabs draws the hub's own frame above the tabs) shows only its chips, actions and one-line description:
// one title card per screen, never two stacked: the tab's own title stays as a smaller h2 line.
export const InHubFrame = React.createContext(false)

export default function PageFrame({ heading, title = undefined, about = null, chips = null, actions = null, testid = 'page-frame', children }) {
  const inHub = React.useContext(InHubFrame)
  if (inHub) {
    // the tab's own title stays, one step smaller (an h2 under the hub's h1)
    const sub = React.isValidElement(heading) && heading.type === 'h1' ? React.createElement('h2', { ...heading.props, className: 'text-sm font-bold text-white' }) : heading
    return (
      <div className="space-y-4" data-testid={`${testid}-root`}>
        <div className="flex flex-wrap items-center gap-2" data-testid={testid}>
          <span className="mr-1 min-w-0">{sub}</span>
          {chips}
          {actions ? <span className="ml-auto flex flex-wrap items-center gap-2">{actions}</span> : null}
        </div>
        {about ? <p className="max-w-3xl cc-text-meta text-gray-300" data-testid="page-about">{about}</p> : null}
        {children}
      </div>
    )
  }
  return (
    <div className="space-y-4" data-testid={`${testid}-root`}>
      <section className={FRAME_CLASS} data-testid={testid} aria-label={title}>
        <div className="flex flex-wrap items-center gap-2">
          <span className="mr-1 min-w-0">{heading}</span>
          {chips}
          {actions ? <span className="ml-auto flex flex-wrap items-center gap-2">{actions}</span> : null}
        </div>
        {about ? <p className="mt-2 max-w-3xl cc-text-meta text-gray-300" data-testid="page-about">{about}</p> : null}
      </section>
      {children}
    </div>
  )
}
