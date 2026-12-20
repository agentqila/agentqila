import React, { useEffect, useState } from 'react'
import { resolveTheme, subscribeTheme } from '../../shell-modern/uiMode'

/* The frame of every screen a person sees before (or just around) signing in: the sign-in page, the single-sign-on hand-over, the loading
   and error screens, the device approval. It follows the browser's saved theme (the same choice the modern shell makes), else the system's
   (prefers-color-scheme), and draws with theme tokens only (globals.css `.cc-pre`), so a light theme is light here too. */
export function usePreTheme() {
  const [theme, setTheme] = useState(resolveTheme)
  useEffect(() => subscribeTheme(() => setTheme(resolveTheme())), [])
  return theme
}

export default function PreAuth({ children, testid, className = '' }) {
  const theme = usePreTheme()
  return <div className={`cc-pre ${className}`.trim()} data-theme={theme} data-testid={testid}>{children}</div>
}
