// JSON text with object keys sorted at every depth. Array order is kept: it is meaningful (route lists, user agents).
// The editors compare "saved" with "form" as text, and the two sides build their objects in different key orders, so a
// plain JSON.stringify made an untouched profile look changed ("Ready to save", and a discard prompt on Cancel/leave).
const sortKeys = (v) => {
  if (Array.isArray(v)) return v.map(sortKeys)
  if (v && typeof v === 'object') {
    const out = {}
    for (const k of Object.keys(v).sort()) out[k] = sortKeys(v[k])
    return out
  }
  return v
}

export function stableJson(x, indent = 2) {
  return JSON.stringify(sortKeys(x), null, indent)
}
