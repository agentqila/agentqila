// What the Trace tab says about the text of one embedded request. The state and its reason are the server's
// (python/context_compiler/embedded_content.read_states); this only turns them into labels and a list of texts.

export const STATE_LABEL = {
  stored: 'Text stored',
  encrypted: 'Stored encrypted (no text shown)',
  withheld: 'Stored, hidden from your role',
  not_stored_by_policy: 'Not stored by policy',
  sealed: 'Sealed: no text kept',
  not_uploaded: 'Not uploaded',
}

const ROLE_LABEL = { system: 'System', user: 'Prompt', assistant: 'Reply', tool: 'Tool output' }

/** {show, label, why, items} for a request; show is false for a request with no `content` (proxy runs). */
export function contentView(req) {
  const c = req && req.content
  if (!c || typeof c.state !== 'string') return { show: false, label: '', why: '', items: [] }
  const items = (Array.isArray(c.items) ? c.items : []).map((i) => ({
    seq: i.seq,
    role: ROLE_LABEL[i.role] || String(i.role || ''),
    text: typeof i.text === 'string' ? i.text : null,
    truncated: !!i.truncated,
  }))
  return { show: true, label: STATE_LABEL[c.state] || c.state, why: c.why || '', items }
}
