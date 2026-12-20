import { useEffect, useMemo, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { apiFetch } from '../api'
import { keepWhileRefreshing } from '../ds/keepWhileRefreshing'
import { clientsFromSearch, clientsParam, clientsToSearch } from '../ds/clientFilter'

/* The page's client selection (URL ?clients=, shared with every other client filter on the page) and the client
   list of a days window (/api/clients), for a section that reads per client. */
export default function useClientSelection(days) {
  const [params, setParams] = useSearchParams()
  const [list, setList] = useState([])
  const [down, setDown] = useState(false)
  const selected = useMemo(() => clientsFromSearch(params.toString()), [params])
  const all = list.map(c => c.client)
  useEffect(() => {
    let dead = false
    apiFetch(`/api/clients?days=${days}`).then(r => {
      if (r.status === 503) { if (!dead) setDown(true); return null }
      return r.ok ? r.json() : null
    }).then(v => { if (!dead && Array.isArray(v)) { setDown(false); setList(prev => keepWhileRefreshing(prev, v)) } }).catch(() => {})
    return () => { dead = true }
  }, [days])
  const active = down ? [] : selected
  return {
    list, down, selected: active, all, clientsQ: clientsParam(active),
    setSelected: sel => setParams(new URLSearchParams(clientsToSearch(params.toString(), sel, all))),
  }
}
