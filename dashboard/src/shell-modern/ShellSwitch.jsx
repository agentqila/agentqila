import React, { lazy, Suspense } from 'react'
import PreAuth from '../components/ds/PreAuth'
import AppShell from '../components/AppShell'
import Layout from '../components/Layout'
import { useStore } from '../store'
import { navFor } from '../shell'
import { useUiModeState } from './useUiMode'

// The modern frame loads on demand: a Classic UI session never downloads it. Routing, URLs and the page components are the same in
// both modes; only the frame around them differs. The Classic components are used exactly as before.
const ModernShell = lazy(() => import('./ModernShell'))

const Loading = () => <PreAuth><div className="cc-pre-wait">Loading...</div></PreAuth>

/** AppShell (workspace pages and the Account console) in the chosen mode. Same props as AppShell. */
export default function AppShellSwitch(props) {
  const { mode, pending } = useUiModeState()
  if (pending) return <Loading />
  if (mode !== 'modern') return <AppShell {...props} />
  return <Suspense fallback={<Loading />}><ModernShell {...props} /></Suspense>
}

/** Layout (a local install without the workspace shell) in the chosen mode. */
export function LayoutSwitch({ children }) {
  const { mode, pending } = useUiModeState()
  const ctx = useStore(s => s.catalogContext)
  if (pending) return <Loading />
  if (mode !== 'modern') return <Layout>{children}</Layout>
  return <Suspense fallback={<Loading />}><ModernShell legacy area="workspace" nav={navFor('dashboard', ctx)}>{children}</ModernShell></Suspense>
}
