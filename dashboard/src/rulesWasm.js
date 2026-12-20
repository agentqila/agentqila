/* The rule engine the Guard page's builder talks to: the WebAssembly build of cc-rules (checks, summaries, catalogue
   and templates in the browser, no network), or — when WebAssembly cannot load — the dashboard server's copy of the
   same Rust engine. Both answer through one async interface, so the editor does not care which one it got. */
import { apiFetch } from './api.js'
import { arr, fetchJson, postJson } from './runsShared.js'

const errText = (e) => String(e && e.message ? e.message : e)

function parseErrors(e) {
  try {
    const v = JSON.parse(errText(e))
    if (Array.isArray(v)) return v
  } catch { /* not the engine's error list */ }
  return [{ rule_id: '', field: '', message: errText(e) }]
}

const isTrap = (e) => typeof WebAssembly !== 'undefined' && e instanceof WebAssembly.RuntimeError

export function engineFrom(mod) {
  return {
    source: 'browser',
    validate: async (rules) => JSON.parse(mod.rules_validate(JSON.stringify(rules))),
    describe: async (rule) => {
      try { return { text: mod.rules_describe(JSON.stringify(rule)), errors: [] } } catch (e) {
        if (isTrap(e)) throw e  // a trap poisons the instance; the loader's wrapper handles it, it is not a rule error
        return { text: '', errors: parseErrors(e) }
      }
    },
    catalogue: async () => JSON.parse(mod.rules_catalogue()),
    templates: async () => JSON.parse(mod.rules_templates()),
    /* The engine's view of a rule's repeat at a value: {repeat, applies, metric, limit, level, next_at}; null when the
       rule does not validate. */
    repeatView: async (rule, value = 0) => {
      try { return JSON.parse(mod.rules_repeat_view(JSON.stringify(rule), value)) } catch (e) {
        if (isTrap(e)) throw e
        return null
      }
    },
  }
}

export function serverEngine(fetcher = apiFetch) {
  return {
    source: 'server',
    validate: (rules) => postJson('/api/rules/validate', rules, fetcher),
    describe: async (rule) => {
      const r = await fetcher('/api/rules/describe', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(rule) })
      let b = null
      try { b = await r.json() } catch { b = null }
      return r.ok && b ? { text: String(b.description || ''), errors: [] } : { text: '', errors: arr(b && b.errors) }
    },
    catalogue: () => fetchJson('/api/rules/catalogue', fetcher),
    templates: () => fetchJson('/api/rules/templates', fetcher),
    repeatView: async (rule, value = 0) => {
      try { return await postJson('/api/rules/repeat-view', { rule, value }, fetcher) } catch { return null }
    },
  }
}

/* The generated glue keeps its instance in module state and `init` returns early once set, so a second instance needs a
   second copy of the glue module: import it under a new query string and initialise that copy. */
let glueCopies = 0
export async function instantiateFresh(importGlue, source) {
  const mod = await importGlue(++glueCopies)
  await mod.default({ module_or_path: source })
  return mod
}

async function loadWasmModule() {
  const { default: glueUrl } = await import('./wasm/cc_wasm.js?url')
  const { default: wasmUrl } = await import('./wasm/cc_wasm_bg.wasm?url')
  return instantiateFresh((n) => import(/* @vite-ignore */ `${glueUrl}${glueUrl.includes('?') ? '&' : '?'}copy=${n}`), wasmUrl)
}

let pending = null

/* The browser engine, or the server's (with `fallbackReason`) when the WebAssembly module cannot load. Cached.
   A WebAssembly trap leaves the instance unusable, so the engine drops it: the failing call is answered by the server
   engine and the next call instantiates a fresh module. */
export function loadRulesEngine({ load = loadWasmModule, fetcher = apiFetch } = {}) {
  if (!pending) {
    pending = load().then((first) => {
      const server = serverEngine(fetcher)
      let current = Promise.resolve(first)
      let last = 'browser'
      const call = (name) => async (...args) => {
        let mod
        const mine = current = current || load()
        try {
          mod = await mine
        } catch {
          if (current === mine) current = null
          last = 'server'
          return server[name](...args)
        }
        try {
          const out = await engineFrom(mod)[name](...args)
          last = 'browser'
          return out
        } catch (e) {
          if (!isTrap(e)) throw e
          if (current === mine) current = null
          last = 'server'
          return server[name](...args)
        }
      }
      return { get source() { return last }, validate: call('validate'), describe: call('describe'), catalogue: call('catalogue'), templates: call('templates') }
    }).catch((e) => ({ ...serverEngine(fetcher), fallbackReason: errText(e) }))
  }
  return pending
}

export function resetRulesEngine() { pending = null }
