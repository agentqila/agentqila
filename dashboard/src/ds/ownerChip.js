// The "Role / owner" chip of service accounts and agents. The words come from the server (Rust `ownership::chip`: `role`
// service or user, `state` owned, legacy or unowned, `label`); this file only turns that answer into what a chip shows.

/** `{text, tone, title}` for a server chip, or null when there is none (an older server: the cell then shows a dash). */
export function ownerChipView(chip) {
  if (!chip || !chip.role) return null
  if (chip.role === 'user') return { text: 'User', tone: 'plain', title: 'A person signs in with this account' }
  const kind = 'Service'
  if (chip.state === 'owned') return { text: `${kind} · ${chip.label}`, tone: 'ok', title: `Accountable owner: ${chip.label}` }
  if (chip.state === 'legacy') return { text: `${kind} · ${chip.label}`, tone: 'info', title: `Owner recorded only as text (“${chip.label}”); choose a person to make it accountable` }
  return { text: `${kind} · Unowned`, tone: 'warn', title: 'No accountable owner. Choose a user.' }
}

/** A sortable text for the column ('' when there is no chip). */
export const ownerSortText = chip => (ownerChipView(chip) || { text: '' }).text

/** How many rows have no accountable person: a service account or agent that is `unowned` or only has legacy text. */
export function unownedCount(chips) {
  return (chips || []).filter(c => c && c.role === 'service' && c.state !== 'owned').length
}

/** The sentence for the page header ('' when everything is owned). */
export function unownedLine(n, noun) {
  if (!n) return ''
  return `${n} ${noun}${n === 1 ? ' has' : 's have'} no accountable owner.`
}

/** The dropdown's options: "No owner" first, then the active users (display name, with the id when they differ). */
export function ownerOptions(people) {
  const active = (people || []).filter(p => (p.status || 'active') === 'active' && (p.kind || 'user') === 'user')
  return [{ value: '', label: 'No owner' }, ...active
    .map(p => ({ value: p.id, label: p.display_name && p.display_name !== p.id ? `${p.display_name} (${p.id})` : p.id }))
    .sort((a, b) => a.label.localeCompare(b.label))]
}
