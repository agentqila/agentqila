import { useEffect, useRef, useState } from 'react'
import { revisionGate } from '../../ds/requestRevision'

// Bind the displayed verdict to the actual draft, including the render before an effect runs.
export default function useDraftValidation(text, validate, initial = null, frozen = false) {
  const gate = useRef(revisionGate())
  const fn = useRef(validate)
  fn.current = validate
  const [result, setResult] = useState(() => ({ text, value: initial }))
  useEffect(() => {
    const id = gate.current.next()
    if (frozen || !text) return () => gate.current.invalidate()
    const timer = setTimeout(async () => {
      let value
      try { value = await fn.current(JSON.parse(text)) }
      catch { value = { ok: false, issues: [{ code: 'unreachable' }] } }
      if (gate.current.current(id)) setResult({ text, value })
    }, 400)
    return () => { clearTimeout(timer); gate.current.invalidate() }
  }, [text, frozen])
  return result.text === text ? result.value : null
}
