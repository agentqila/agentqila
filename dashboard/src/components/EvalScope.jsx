import React from 'react'
import { useLocation } from 'react-router-dom'
import { useStore } from '../store'
import { parseWsPath } from '../shell'

// The eval sections read the request's ONE workspace. Outside a workspace in shared mode (an org-level view) they say so
// instead of reading as org-wide figures (release-4 review); local mode has one workspace and needs no note.
// Shared by the Quality hub (Results, Checks) and the Offline evaluation hub.
export default function EvalScope({ children }) {
  const ctx = useStore((s) => s.catalogContext)
  const { pathname } = useLocation()
  const note = !!ctx && ctx.mode === 'shared' && !parseWsPath(pathname)
  return (
    <>
      {note && <p className="cc-text-meta font-mono text-amber-300" data-testid="eval-ws-note">Evaluation sections below: figures for this workspace, not the organization.</p>}
      {children}
    </>
  )
}
