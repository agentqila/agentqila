// The Prompts page (Confident AI parity Task 10): the pure parts behind Context catalog › Prompts. Nothing here decides access or
// validity: the server (Rust core) does. This words the answers, builds the requests (every write carries `base`), detects
// `{{name}}` variables with the same closed grammar as the core (read-only: it never changes the text), diffs two versions
// line by line, and builds the X-AQ-Prompt header example. Prompt TEXT passes through only where a page shows a version; no
// function here puts text into an error message, a log or a list row.

// The "Another label…" choice of the label dropdown. It cannot be a label (a label starts with a letter).
export const OTHER_LABEL = '__other__'

const DEFAULT_LABEL = /^[a-z][a-z0-9_-]{0,31}$/
const DEFAULT_NAME = /^[a-z][a-z0-9_-]{0,63}$/
const VERSION_LIKE = /^v[0-9]+$/
const MAX_VAR = 64
const INVISIBLE = /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f\u200b-\u200f\u2028-\u202e\u2060-\u2064\u2066-\u2069\ufeff]/
const HAS = (o, k) => !!o && typeof o === 'object' && Object.prototype.hasOwnProperty.call(o, k)

const strings = v => (Array.isArray(v) ? v.filter(x => typeof x === 'string') : [])

function pattern(src, fallback) {
  if (typeof src !== 'string') return fallback
  try { return new RegExp(src) } catch { return null }
}

const nf = n => Number(n).toLocaleString('en-US')

export function fmtBytes(n) {
  if (!Number.isFinite(n)) return ''
  if (n >= 1048576) return `${+(n / 1048576).toFixed(2)} MiB`
  if (n >= 1024) return `${+(n / 1024).toFixed(1)} KiB`
  return `${n} bytes`
}

// ---- label and name choices (from GET /api/prompts/schema) ----

/** The label dropdown: the server's labels (never a computed one such as latest), then labels already in use on this prompt, then
 *  "Another label…" (a typed, checked name). */
export function labelOptions(schema, labels) {
  const computed = new Set(strings(schema && schema.computed_labels))
  const rule = pattern(schema && schema.label_pattern, DEFAULT_LABEL) || DEFAULT_LABEL
  const out = []
  const seen = new Set()
  const add = l => { if (!seen.has(l)) { seen.add(l); out.push({ value: l, label: l }) } }
  for (const l of strings(schema && schema.labels)) if (!computed.has(l)) add(l)
  const used = labels && typeof labels === 'object' ? Object.keys(labels).filter(l => rule.test(l) && !computed.has(l)).sort() : []
  for (const l of used) add(l)
  out.push({ value: OTHER_LABEL, label: 'Another label…' })
  return out
}

/** A label to set, in words ('' when it may be sent). The server checks again. */
export function labelError(label, schema) {
  const l = typeof label === 'string' ? label : ''
  if (!l) return 'Name a label.'
  const computed = strings(schema && schema.computed_labels)
  if (computed.includes(l) || l === 'latest') return `"${l}" moves by itself to the newest version; you cannot set it.`
  if (VERSION_LIKE.test(l)) return 'A label cannot look like a version number (v3).'
  const rule = pattern(schema && schema.label_pattern, DEFAULT_LABEL)
  if (!rule) return 'The label rule from the server could not be read.'
  return rule.test(l) ? '' : 'A label starts with a lower-case letter and has up to 32 of a-z 0-9 _ -'
}

export function nameError(name, schema) {
  const n = typeof name === 'string' ? name : ''
  if (!n) return 'Name the prompt.'
  if (n === 'schema') return '"schema" is reserved.'
  const rule = pattern(schema && schema.name_pattern, DEFAULT_NAME)
  if (!rule) return 'The name rule from the server could not be read.'
  return rule.test(n) ? '' : 'A name starts with a lower-case letter and has up to 64 of a-z 0-9 _ -'
}

/** "Catalog › namespace" choices from the catalog tree nodes. */
export function namespaceOptions(nodes) {
  const list = Array.isArray(nodes) ? nodes.filter(n => n && typeof n === 'object') : []
  const catalogs = new Map(list.filter(n => n.kind === 'catalog').map(c => [c.id, c.name]))
  return list.filter(n => n.kind !== 'catalog' && catalogs.has(n.parent))
    .map(n => ({ value: n.id, label: `${catalogs.get(n.parent)} › ${n.name}` }))
    .sort((a, b) => a.label.localeCompare(b.label))
}

// ---- variables ({{name}}, the core's closed grammar) ----

const varOk = v => v.length >= 1 && v.length <= MAX_VAR && /^[a-z][a-z0-9_]*$/.test(v)

/** Reads a template the way the core does. {variables: sorted names, error: a core code or null, segments: [{text, variable?}]}.
 *  `{{{{` and `}}}}` are literal braces; every other `{{` needs a valid name and `}}`. One pass, no recursion. On an error the
 *  segments are the text as plain (nothing is highlighted that the core would refuse). */
export function detectVariables(template) {
  const t = typeof template === 'string' ? template : ''
  const plain = [{ text: t }]
  if (INVISIBLE.test(t)) return { variables: [], error: 'control_character', segments: t ? plain : [] }
  const names = new Set()
  const segs = []
  let lit = ''
  const flush = () => { if (lit) { segs.push({ text: lit }); lit = '' } }
  let i = 0
  while (i < t.length) {
    if (t.startsWith('{{', i)) {
      if (t.startsWith('{{{{', i)) { lit += '{{{{'; i += 4; continue }
      const end = t.indexOf('}}', i + 2)
      if (end < 0) return { variables: [], error: 'unbalanced_braces', segments: plain }
      const name = t.slice(i + 2, end)
      if (!varOk(name)) return { variables: [], error: 'bad_placeholder', segments: plain }
      if (name.startsWith('aq_')) return { variables: [], error: 'reserved_variable', segments: plain }
      flush()
      segs.push({ text: t.slice(i, end + 2), variable: name })
      names.add(name)
      i = end + 2
    } else if (t.startsWith('}}', i)) {
      if (t.startsWith('}}}}', i)) { lit += '}}}}'; i += 4; continue }
      return { variables: [], error: 'unbalanced_braces', segments: plain }
    } else {
      lit += t[i]
      i += 1
    }
  }
  flush()
  return { variables: [...names].sort(), error: null, segments: segs }
}

const GRAMMAR_WORDS = {
  bad_placeholder: 'A variable is written {{name}}: a lower-case letter first, then letters, digits or _ (no spaces, dots or capitals), up to 64.',
  unbalanced_braces: 'A {{ is not closed, or a }} has no {{. To show braces as text, double them: {{{{ and }}}}.',
  reserved_variable: 'Variable names starting with aq_ are reserved.',
  control_character: 'The text has a control or invisible character (for example a zero-width space); remove it.',
}

export function templateBytes(text) {
  return typeof text === 'string' ? new TextEncoder().encode(text).length : 0
}

/** Why a template cannot be sent, in words ('' when it may be). Never repeats the text. */
export function templateError(text, schema) {
  const t = typeof text === 'string' ? text : ''
  if (!t.trim()) return 'Write the prompt text.'
  const max = schema && Number.isInteger(schema.max_template_bytes) ? schema.max_template_bytes : null
  const n = templateBytes(t)
  if (max !== null && n > max) return `The text is ${nf(n)} bytes; the limit is ${nf(max)} bytes (${fmtBytes(max)}).`
  const d = detectVariables(t)
  return d.error ? GRAMMAR_WORDS[d.error] : ''
}

// ---- the diff of two versions' text ----

const MAX_CELLS = 4_000_000
/** A diff longer than this (rows, unchanged head and tail included) is refused, not drawn. */
export const MAX_DIFF_ROWS = 20000

const splitLines = s => { const t = String(s ?? '').replace(/\r\n?/g, '\n'); return t === '' ? [] : t.split('\n') }

/** Line diff: {rows: [{kind: same | add | del, text}], changed, tooLarge}. A common head and tail are matched first; a changed middle
 *  larger than 4 million line pairs is not computed (tooLarge, no rows). */
export function diffLines(a, b) {
  const x = splitLines(a)
  const y = splitLines(b)
  if (Math.max(x.length, y.length) > MAX_DIFF_ROWS) return { rows: [], tooLarge: true, changed: 0 }
  let head = 0
  while (head < x.length && head < y.length && x[head] === y[head]) head += 1
  let tail = 0
  while (tail < x.length - head && tail < y.length - head && x[x.length - 1 - tail] === y[y.length - 1 - tail]) tail += 1
  const mx = x.slice(head, x.length - tail)
  const my = y.slice(head, y.length - tail)
  if (mx.length * my.length > MAX_CELLS) return { rows: [], tooLarge: true, changed: 0 }
  const w = my.length + 1
  const dp = new Uint32Array((mx.length + 1) * w)
  for (let i = mx.length - 1; i >= 0; i--) {
    for (let j = my.length - 1; j >= 0; j--) {
      dp[i * w + j] = mx[i] === my[j] ? dp[(i + 1) * w + j + 1] + 1 : Math.max(dp[(i + 1) * w + j], dp[i * w + j + 1])
    }
  }
  const rows = x.slice(0, head).map(text => ({ kind: 'same', text }))
  let i = 0
  let j = 0
  while (i < mx.length || j < my.length) {
    if (i < mx.length && j < my.length && mx[i] === my[j]) { rows.push({ kind: 'same', text: mx[i] }); i += 1; j += 1 }
    else if (i < mx.length && (j >= my.length || dp[(i + 1) * w + j] >= dp[i * w + j + 1])) { rows.push({ kind: 'del', text: mx[i] }); i += 1 }
    else { rows.push({ kind: 'add', text: my[j] }); j += 1 }
  }
  for (const text of x.slice(x.length - tail)) if (tail) rows.push({ kind: 'same', text })
  if (rows.length > MAX_DIFF_ROWS) return { rows: [], tooLarge: true, changed: 0 }
  return { rows, tooLarge: false, changed: rows.filter(r => r.kind !== 'same').length }
}

// ---- requests ----

const enc = encodeURIComponent
const need = (v, what) => { if (typeof v !== 'string' || !v) throw new TypeError(`${what} is required`) }
const needBase = b => { if (!Number.isInteger(b) || b < 0) throw new TypeError('base is required: a whole number, 0 or more') }
const needNum = (n, what) => { if (!Number.isInteger(n) || n < 1) throw new TypeError(`${what} must be a version number`) }

/** {method, path, body?} of one call of the prompt routes (python/context_compiler/prompt_api.py). Every write needs `base` (compare and
 *  set): nothing is built without it. */
export function promptRequest(op, a = {}) {
  if (!['schema', 'create', 'list', 'detail', 'resolve', 'addVersion', 'reportVersion', 'setLabel', 'rollback'].includes(op)) throw new TypeError(`unknown prompt call ${String(op)}`)
  if (op === 'schema') return { method: 'GET', path: '/api/prompts/schema' }
  if (op === 'create') {
    need(a.name, 'name'); need(a.namespace, 'namespace')
    if (a.mode !== undefined && !MODES.includes(a.mode)) throw new TypeError('mode must be inline or reference')
    const body = { name: a.name, namespace_id: a.namespace }
    if (a.mode === 'reference') body.mode = 'reference'
    return { method: 'POST', path: '/api/prompts', body }
  }
  need(a.namespace, 'namespace')
  const ns = `namespace=${enc(a.namespace)}`
  if (op === 'list') return { method: 'GET', path: `/api/prompts?${ns}` }
  need(a.name, 'name')
  const base = `/api/prompts/${enc(a.name)}`
  switch (op) {
    case 'detail': return { method: 'GET', path: `${base}?${ns}` }
    case 'resolve':
      needNum(a.version, 'version')
      return { method: 'GET', path: `${base}/resolve?${ns}&version=${a.version}` }
    case 'addVersion':
      if (typeof a.template !== 'string') throw new TypeError('The template must be text')
      needBase(a.base)
      return { method: 'POST', path: `${base}/versions?${ns}`, body: { template: a.template, base: a.base } }
    case 'reportVersion': {
      if (!HASH.test(String(a.content_hash || ''))) throw new TypeError('content_hash must be 64 lower-case hex characters')
      if (!Array.isArray(a.variables) || !a.variables.every(v => typeof v === 'string')) throw new TypeError('variables must be a list of names')
      needBase(a.base)
      const body = { content_hash: a.content_hash, variables: a.variables, base: a.base }
      if (typeof a.ref_label === 'string' && a.ref_label) body.ref_label = a.ref_label
      return { method: 'POST', path: `${base}/versions?${ns}`, body }
    }
    case 'setLabel':
      need(a.label, 'label'); needNum(a.version, 'version'); needBase(a.base)
      return { method: 'PUT', path: `${base}/labels/${enc(a.label)}?${ns}`, body: { version: a.version, base: a.base } }
    case 'rollback':
      need(a.label, 'label'); needNum(a.to, 'to'); needBase(a.base)
      return { method: 'POST', path: `${base}/rollback?${ns}&label=${enc(a.label)}`, body: { to: a.to, base: a.base } }
    default: throw new TypeError(`unknown prompt call ${String(op)}`)
  }
}

/** The `base` of a write from the detail the page last loaded: the number of versions for a new version, the version the label points at
 *  now (0 when it points nowhere) for a label or a rollback. null when nothing is loaded (the page sends nothing). */
export function baseFor(detail, op, label) {
  if (!detail || typeof detail !== 'object') return null
  if (op === 'addVersion') return Math.max(0, ...(Array.isArray(detail.versions) ? detail.versions : []).map(v => (v && Number.isInteger(v.number) ? v.number : 0)))
  const at = typeof label === 'string' && HAS(detail.labels, label) ? detail.labels[label] : 0
  return Number.isInteger(at) && at > 0 ? at : 0
}

// ---- rows ----

const two = n => String(n).padStart(2, '0')
function stamp(ms) {
  if (!Number.isFinite(ms)) return ''
  const d = new Date(ms)
  if (Number.isNaN(d.getTime())) return ''
  return `${d.getUTCFullYear()}-${two(d.getUTCMonth() + 1)}-${two(d.getUTCDate())} ${two(d.getUTCHours())}:${two(d.getUTCMinutes())}`
}

function labelMap(detail) {
  const m = detail && detail.labels
  return m && typeof m === 'object' && !Array.isArray(m) ? Object.entries(m).filter(([, v]) => Number.isInteger(v)) : []
}

/** Version rows, newest first: metadata only (never the text), with the labels pointing at each. */
export function versionRows(detail) {
  const vs = detail && Array.isArray(detail.versions) ? detail.versions.filter(v => v && typeof v === 'object' && Number.isInteger(v.number)) : []
  const at = new Map()
  for (const [l, n] of labelMap(detail)) at.set(n, [...(at.get(n) || []), l])
  return vs.map(v => {
    const vars = strings(v.variables)
    return { number: v.number, id: typeof v.id === 'string' ? v.id : '', author: typeof v.created_by === 'string' ? v.created_by : '',
      when: stamp(v.created_at_ms), variables: vars, variables_text: vars.length ? vars.join(', ') : 'none', labels: (at.get(v.number) || []).sort() }
  }).sort((a, b) => b.number - a.number)
}

/** Label rows: the server's labels first (schema order), then the rest by name; `canRollBack` when an earlier version exists. */
export function labelRows(detail, schema) {
  const order = strings(schema && schema.labels)
  const rank = l => { const i = order.indexOf(l); return i < 0 ? order.length : i }
  return labelMap(detail).map(([label, version]) => ({ label, version, canRollBack: version > 1 }))
    .sort((a, b) => rank(a.label) - rank(b.label) || a.label.localeCompare(b.label))
}

/** The versions a label may be rolled back to: those before the one it points at, newest first. */
export function earlierVersions(detail, label) {
  if (!detail || !HAS(detail.labels, label) || !Number.isInteger(detail.labels[label])) return []
  return versionRows(detail).filter(v => v.number < detail.labels[label]).map(v => ({ value: v.number, label: `Version ${v.number}` }))
}

/** Confirm text of a rollback ('' when `to` is not earlier: nothing to confirm). */
export function rollbackWords(label, from, to) {
  if (labelError(label) || !Number.isInteger(from) || !Number.isInteger(to) || to < 1 || to >= from) return ''
  return `This moves the label ${label} from version ${from} back to version ${to}. It deletes nothing: every version stays, and you can move the label forward again at any time. Anything that asks for ${label} gets version ${to} from now on.`
}

// ---- the header example ----

/** The X-AQ-Prompt header (and the variables header when the version has variables) a client sends to use a prompt through the gateway. */
export function headerExample(name, pick = {}) {
  if (nameError(name) || name.length > 64) return ''
  let sel
  if (Number.isInteger(pick.version) && pick.version > 0) sel = `${name}:v${pick.version}`
  else if (pick.label === undefined) sel = `${name}@latest`
  else if (!labelError(pick.label) || pick.label === 'latest') sel = `${name}@${pick.label}`
  else return ''
  const vars = strings(pick.variables).filter(v => varOk(v))
  const line = `X-AQ-Prompt: ${sel}`
  return vars.length ? `${line}\nX-AQ-Prompt-Vars: {${vars.map(v => `${JSON.stringify(v)}:"<value>"`).join(',')}}` : line
}

// ---- errors in words ----

const CODE = /^[a-z][a-z_]{0,39}$/

// ---- reference mode and the secret scan (Task 8b) ----

const MODES = ['inline', 'reference']
const HASH = /^[0-9a-f]{64}$/
const REF = /^[A-Za-z0-9][A-Za-z0-9._/:@+-]{0,127}$/

/** The mode choices of a new prompt (a dropdown): inline always, then what the server's schema offers. */
export function modeOptions(schema) {
  const offered = strings(schema && schema.modes).filter(m => MODES.includes(m))
  const modes = ['inline', ...offered.filter(m => m !== 'inline')]
  return modes.map(m => ({ value: m, label: m === 'inline' ? 'Inline: the registry keeps the text' : 'Reference: the text stays in your own git or secrets store' }))
}

/** Shown wherever the secret-scan override is on (review I-2): what letting a key through really means. */
export const OVERRIDE_WARNING = 'The secret-scan override is on: a key saved in a prompt is STORED in the prompt, returned by resolve to every reader and sent upstream through X-AQ-Prompt. Audit rows, events and logs never hold it.'

/** "a, b" -> ['a', 'b'] (empty parts dropped). */
export function parseVariables(text) {
  return String(text || '').split(',').map(v => v.trim()).filter(Boolean)
}

/** Why a reported version cannot be sent ('' when it can): the hash shape, the variable grammar, the source reference. */
export function referenceError(hash, variablesText, refLabel) {
  if (!HASH.test(String(hash || '').trim())) return 'The content hash is 64 lower-case hex characters (compute it with prompt_registry.content_hash).'
  const vars = parseVariables(variablesText)
  const bad = vars.find(v => !varOk(v) || v.startsWith('aq_'))
  if (bad !== undefined) return 'A variable name starts with a lower-case letter and has a-z 0-9 _ (not aq_).'
  if (new Set(vars).size !== vars.length) return 'A variable is listed twice.'
  if (refLabel && !REF.test(refLabel)) return 'The source reference (a git tag or commit) has up to 128 of A-Z a-z 0-9 . _ / : @ + -.'
  return ''
}

/** The header an app sends to record the exact version it used of a reference prompt (nothing is injected). */
export function usedHeaderExample(name, version) {
  if (nameError(name) || !Number.isInteger(version) || version < 1) return ''
  return `X-AQ-Prompt-Used: ${name}:v${version}`
}

const SECRET_KINDS = { aws_key: 'AWS key', github_token: 'GitHub token', anthropic_key: 'Anthropic key', openai_key: 'OpenAI key', xai_key: 'xAI key',
  groq_key: 'Groq key', perplexity_key: 'Perplexity key', fireworks_key: 'Fireworks key', generic_secret: 'password or secret assignment',
  url_credentials: 'URL with a password', bearer_token: 'bearer token' }
const WHERE = { template: '', params: ' of the params', label: ' of the label name', ref_label: ' of the source reference' }
const VIA = { split: ' (split across two lines)', base64: ' (base64-encoded)' }

/** The words of a secret_in_prompt refusal: detector kinds and line numbers only (the server never sends the value; unknown kinds are
 *  not repeated). */
export function secretWords(body) {
  const found = body && Array.isArray(body.findings) ? body.findings.filter(f => f && typeof f === 'object' && SECRET_KINDS[f.kind] && Number.isInteger(f.line)) : []
  const tail = 'Remove it (keep keys in a secrets store). Nothing was saved.'
  if (!found.length) return `The text looks like it holds a key or password. ${tail}`
  const parts = found.slice(0, 5).map(f => `${SECRET_KINDS[f.kind]} on line ${f.line}${WHERE[f.where] || ''}${VIA[f.via] || ''}`)
  const more = found.length > 5 ? ` and ${found.length - 5} more` : ''
  return `This looks like it holds a secret: ${parts.join('; ')}${more}. ${tail}`
}

/** An ApiError (status, message = the server's fixed code or text, body) in words. Never repeats a message it does not know: the
 *  server's text is a fixed code, but a page must not trust that with prompt text near it. */
export function errorText(err, schema) {
  const status = err && Number.isInteger(err.status) ? err.status : 0
  const body = err && err.body && typeof err.body === 'object' ? err.body : {}
  const raw = typeof body.error === 'string' ? body.error : (err && typeof err.message === 'string' ? err.message : '')
  const code = raw.length <= 60 ? raw : ''
  const lim = k => (schema && Number.isInteger(schema[k]) ? schema[k] : null)
  if (code === 'stale_base') return 'Someone else changed this — reload.'
  if (code === 'prompt_state_too_large') {
    const max = lim('max_state_bytes'); const approx = lim('approx_max_versions_at_max_template')
    return `This prompt's stored versions have reached the limit${max ? ` of ${fmtBytes(max)}` : ''}${approx ? ` (about ${approx} versions at the largest text size, more at typical sizes)` : ''}. Existing versions stay readable; nothing more can be added until old versions are archived.`
  }
  if (status === 413 || code === 'body_too_large' || code === 'too_large') {
    const max = lim('max_template_bytes')
    return max ? `The text is too large. The limit is ${nf(max)} bytes (${fmtBytes(max)}).` : 'The text is too large for the server.'
  }
  if (status === 403) return "You don't have permission to change prompts in this namespace."
  if (status === 404) return 'This prompt no longer exists, or you cannot see it.'
  if (status === 429) return 'Too many changes in a minute. Wait a minute and try again.'
  if (code === 'secret_in_prompt') return secretWords(body)
  if (code === 'text_in_reference_mode') return 'This prompt is in reference mode: its text stays in your own store. Report a version by its hash and variables instead.'
  if (code === 'not_reference_mode') return 'This prompt keeps its text in the registry; save the text, not a hash.'
  if (code === 'invalid_hash') return 'The content hash is 64 lower-case hex characters.'
  if (code === 'hash_conflict') return 'There is already a version with this hash but other variables. One hash is one text: check what your CI computed.'
  if (code === 'invalid_ref_label') return 'The source reference (a git tag or commit) has up to 128 of A-Z a-z 0-9 . _ / : @ + -.'
  if (status === 422) {
    const max = lim('max_labels')
    return code === 'too_many_labels' ? `A prompt can have at most ${max || 64} labels.` : 'The server refused this change: a limit was reached.'
  }
  if (status >= 500 || code === 'engine_error' || code === 'unsupported_core') return 'The prompt registry is unavailable right now. Try again shortly.'
  if (status === 409 && /exist/.test(code)) return 'A prompt with this name already exists in this namespace.'
  if (status === 401) return 'Sign in again to change prompts.'
  if (GRAMMAR_WORDS[code]) return GRAMMAR_WORDS[code]
  if (code === 'invalid_label' || code === 'reserved_label') return 'That label cannot be used. A label starts with a lower-case letter, has up to 32 of a-z 0-9 _ -, and is not latest or a version number.'
  if (code === 'duplicate_version') return 'This text is already a version of this prompt.'
  if (code === 'empty_body') return 'Write the prompt text.'
  if (CODE.test(code) && status >= 400 && status < 500) return `The server refused this change (${code}).`
  return 'The change failed.'
}


// ---- preview cap, header labels, write gate, write guard ----

const DEFAULT_MAX_TEMPLATE = 65536

/** The text a preview may highlight: at most the template byte limit (a character is at least one byte, so cutting at `limit` characters,
 *  then trimming to the byte limit, is bounded work). {text, truncated, limit}. */
export function previewOf(template, schema) {
  const t = typeof template === 'string' ? template : ''
  const limit = schema && Number.isInteger(schema.max_template_bytes) ? schema.max_template_bytes : DEFAULT_MAX_TEMPLATE
  if (t.length <= limit && templateBytes(t) <= limit) return { text: t, truncated: false, limit }
  let text = t.slice(0, limit)
  while (text.length && templateBytes(text) > limit) text = text.slice(0, Math.max(0, text.length - Math.ceil((templateBytes(text) - limit) / 4) - 1))
  return { text, truncated: true, limit }
}

/** The header example's label choices: latest, and the labels this prompt has (a label that points nowhere would resolve to nothing). */
export function headerLabelOptions(schema, labels) {
  const order = strings(schema && schema.labels)
  const rank = l => { const i = order.indexOf(l); return i < 0 ? order.length : i }
  const used = labels && typeof labels === 'object' && !Array.isArray(labels) ? Object.keys(labels).filter(l => Number.isInteger(labels[l]) && l !== 'latest') : []
  used.sort((a, b) => rank(a) - rank(b) || a.localeCompare(b))
  return [{ value: 'latest', label: 'latest (the newest version)' }, ...used.map(l => ({ value: l, label: l }))]
}

/** Write controls need the admin role AND the server's own answer for this namespace or prompt (`can_manage`, the same decision a write makes). */
export const writeAllowed = (isAdmin, canManage) => isAdmin === true && canManage === true

/** An Error that already carries its words (words: true), with the status kept. */
export function wordsError(err, schema) {
  return Object.assign(new Error(errorText(err, schema)), { words: true, status: err && Number.isInteger(err.status) ? err.status : 0 })
}

/** The words of any error a dialog caught: already-worded errors as they are, others mapped once. */
export function friendlyError(err, schema) {
  return err && err.words === true && typeof err.message === 'string' ? err.message : errorText(err, schema)
}

/** Runs one write. A refusal becomes a worded error. A stale base (409) calls `onStale` (the page closes the dialog and reloads) and is NOT
 *  retried: the person looks at what changed and decides again. `passThrough(err)` lets a scope change go by untouched. */
export async function guardWrite(fn, schema, onStale, passThrough) {
  try { return await fn() } catch (e) {
    if (passThrough && passThrough(e)) throw e
    const w = wordsError(e, schema)
    if (w.status === 409 && ((e.body && e.body.error === 'stale_base') || e.message === 'stale_base')) {
      w.stale = true
      if (onStale) onStale(w)
    }
    throw w
  }
}
