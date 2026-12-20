import { useEffect, useState } from 'react'
import { useStore } from '../../store'
import { fetchJson, errText } from '../../runsShared'

/* GET `path` for a run, keyed by `key` (a response for another run is never shown) and refreshed on live events.
   A failed refresh keeps what is shown. -> {data, error}. Only mounted when its tab is open, so the payload is lazy. */
export default function useRunJson(key, path) {
  const debounced = useStore((s) => s.debouncedEventCount)
  const [st, setSt] = useState({ key: null, data: null, error: null })
  useEffect(() => {
    let dead = false
    fetchJson(path)
      .then((d) => { if (!dead) setSt({ key, data: d, error: null }) })
      .catch((e) => { if (!dead) setSt((c) => ({ key, data: c.key === key ? c.data : null, error: errText(e) })) })
    return () => { dead = true }
  }, [key, path, debounced])
  return st.key === key ? st : { data: null, error: null }
}
