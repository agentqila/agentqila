// Breakpoint conditions and events of the Debugger page: what the server answered, not what the page hoped.

// The recent events as a list; [] for any answer that is not a list (an error answer is never data).
export async function loadBreakpointEvents(fetcher) {
  try {
    const r = await fetcher('/api/breakpoints/events')
    if (!r || !r.ok) return []
    const data = await r.json()
    return Array.isArray(data) ? data : []
  } catch {
    return []
  }
}

// Send the whole condition list. {ok:true} only when the server accepted it; otherwise {ok:false, message}.
export async function saveBreakpointConditions(fetcher, conditions) {
  try {
    const r = await fetcher('/api/breakpoints/configure', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ conditions }),
    })
    if (r && r.ok) return { ok: true, message: '' }
    const why = r && r.status === 403 ? 'You may not change breakpoints.' : `The server refused it (${r ? r.status : 'no answer'}).`
    return { ok: false, message: `Breakpoints not saved. ${why}` }
  } catch (e) {
    return { ok: false, message: `Breakpoints not saved. ${(e && e.message) || 'The server did not answer.'}` }
  }
}
