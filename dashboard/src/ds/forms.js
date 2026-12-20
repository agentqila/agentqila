// Form validation for CreateDialog: {name: message} for every field that fails (an empty object when all pass).
// Checks in order: required, number and range (`min`, `max`), then the field's own `validate(value, values)`, which
// returns a message or nothing.

function empty(v) {
  if (v === null || v === undefined || v === false) return true
  if (typeof v === 'string') return v.trim() === ''
  if (Array.isArray(v)) return v.length === 0
  return false
}

function check(f, v, values) {
  const label = f.label || f.name
  if (f.required && empty(v)) return `${label} is required`
  if (empty(v)) return null
  if (f.type === 'number') {
    const n = typeof v === 'number' ? v : Number(String(v).trim())
    if (!Number.isFinite(n)) return `${label} must be a number`
    if (typeof f.min === 'number' && n < f.min) return `${label} must be at least ${f.min}`
    if (typeof f.max === 'number' && n > f.max) return `${label} must be at most ${f.max}`
  }
  if (typeof f.validate === 'function') {
    try {
      const msg = f.validate(v, values)
      return msg ? String(msg) : null
    } catch {
      return `${label} is not valid`
    }
  }
  return null
}

export function validateFields(fields, values) {
  const vals = values || {}
  const errors = {}
  for (const f of Array.isArray(fields) ? fields : []) {
    if (!f || !f.name) continue
    if (typeof f.visible === 'function' && !f.visible(vals)) continue
    const msg = check(f, vals[f.name], vals)
    if (msg) errors[f.name] = msg
  }
  return errors
}
