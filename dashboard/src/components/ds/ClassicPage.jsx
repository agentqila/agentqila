import React from 'react'
import WhyDo from './WhyDo'

/* A classic (legacy) page: its Why and one action, "Open the run page" (plan 2026-11-08 slice S12: classic pages get a Why
   and links only, no story). The page body is unchanged. */
export default function ClassicPage({ children }) {
  return (
    <div className="space-y-2" data-testid="classic-page">
      <WhyDo action={{ label: 'Open the run page instead', to: '/runs' }} />
      {children}
    </div>
  )
}
