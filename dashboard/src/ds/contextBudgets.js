// Pure helpers of Account › Workspace › Context budgets (C3 R3 CT25). Nothing here decides anything: the server
// validates every field again (workspace_store.validate_context_budgets) and the compiler applies the budgets. This
// words the choices, turns the form into the body the API takes and back, and checks it before it is sent.

// Server limits (workspace_store.CONTEXT_BUDGET_MIN / MAX / TOOL_NAME_MAX); the API answers them too, as `limits`.
export const MIN_TOKENS = 200
export const MAX_TOKENS = 200000
export const TOOL_NAME_MAX = 128
export const TOOLS_MAX = 100

// The kinds with a budget of their own, and what the default is (cc_compiler::budget).
export const KINDS = [
  { key: 'code', label: 'Code', def: 4000, line: 'A source file or search result over this many tokens keeps its imports, signatures and the bodies that match the task; the rest is folded.' },
  { key: 'document', label: 'Documents', def: 6000, line: 'A document over this keeps every heading and the sections that match the task; the others are folded.' },
  { key: 'table', label: 'Tables and record lists', def: 2000, line: 'A table or a JSON list of records over this keeps the header, the stats, the matching rows and the first and last rows.' },
]
export const TOOL_DEFAULT = 6000

// An input: '' = the default, 'off' = no budget (null), else a whole number of tokens.
export const OFF = 'off'

export function valueProblem(v) {
  const t = String(v ?? '').trim().toLowerCase()
  if (t === '' || t === OFF) return ''
  if (!/^\d{1,7}$/.test(t)) return `A whole number of tokens, ${MIN_TOKENS} to ${MAX_TOKENS}, "off", or empty for the default.`
  const n = Number(t)
  return n >= MIN_TOKENS && n <= MAX_TOKENS ? '' : `Between ${MIN_TOKENS} and ${MAX_TOKENS} tokens.`
}

export function toolNameProblem(name, others = []) {
  const n = String(name ?? '').trim()
  if (!n) return 'A tool name, or * for every other tool.'
  if (n.length > TOOL_NAME_MAX) return `At most ${TOOL_NAME_MAX} characters.`
  // eslint-disable-next-line no-control-regex
  if (/[\u0000-\u001f\u007f]/.test(n)) return 'No control characters.'
  if (others.includes(n)) return 'Already listed.'
  return ''
}

const fieldOf = v => (v === undefined ? '' : v === null ? OFF : String(v))
const valueOf = f => {
  const t = String(f ?? '').trim().toLowerCase()
  return t === OFF ? null : Number(t)
}

// The form's starting values from an API answer's `budgets` ({tool?: {name: n|null}, code?, document?, table?}).
export function formFromBudgets(budgets) {
  const b = budgets || {}
  const tools = b.tool && typeof b.tool === 'object' ? Object.entries(b.tool) : []
  const star = tools.find(([k]) => k === '*')
  return {
    tool: fieldOf(star ? star[1] : undefined),
    tools: tools.filter(([k]) => k !== '*').map(([name, v]) => ({ name, value: fieldOf(v) })),
    code: fieldOf(b.code),
    document: fieldOf(b.document),
    table: fieldOf(b.table),
  }
}

export function formProblem(form) {
  const f = form || {}
  for (const v of [f.tool, f.code, f.document, f.table]) {
    const p = valueProblem(v)
    if (p) return p
  }
  const rows = f.tools || []
  if (rows.length > TOOLS_MAX - 1) return `At most ${TOOLS_MAX} tools.`
  const seen = ['*']
  for (const r of rows) {
    const p = toolNameProblem(r.name, seen) || valueProblem(r.value)
    if (p) return `${String(r.name || '').trim() || 'A tool'}: ${p}`
    if (String(r.value ?? '').trim() === '') return `${String(r.name).trim()}: give it a budget, or remove the row.`
    seen.push(String(r.name).trim())
  }
  return ''
}

// The body for PUT (the whole setting; empty fields are left out = the default; {} = every default).
export function budgetsFromForm(form) {
  const f = form || {}
  const out = {}
  const tool = {}
  if (String(f.tool ?? '').trim() !== '') tool['*'] = valueOf(f.tool)
  for (const r of f.tools || []) tool[String(r.name).trim()] = valueOf(r.value)
  if (Object.keys(tool).length) out.tool = tool
  for (const k of ['code', 'document', 'table']) if (String(f[k] ?? '').trim() !== '') out[k] = valueOf(f[k])
  return out
}

function sorted(v) {
  if (Array.isArray(v) || v === null || typeof v !== 'object') return v
  return Object.fromEntries(Object.keys(v).sort().map(k => [k, sorted(v[k])]))
}

// Whether the form differs from what the server holds.
export function isDirty(budgets, form) {
  return JSON.stringify(sorted(budgetsFromForm(form))) !== JSON.stringify(sorted(budgets || {}))
}

export const SAVED_NOTE = 'Saved. Every proxy applies it within about 2 seconds; an embedded app takes it with its next policy bundle.'
export const LIMITS_NOTE = `A budget is ${MIN_TOKENS} to ${MAX_TOKENS} tokens per item. Empty means the default; "off" means no budget.`

export function defaultText(n) {
  return `default ${Number(n).toLocaleString('en-US')}`
}
