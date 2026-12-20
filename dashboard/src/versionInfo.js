// The dashboard bundle's version (vite `define` from package.json at build time) and the checks the footer shows
// against GET /api/version. Pure functions: node --test runs them without a browser.

/* global __CC_VERSION__ */
export const BUNDLE_VERSION = typeof __CC_VERSION__ !== 'undefined' ? __CC_VERSION__ : 'dev'

// Problems to show, in plain words: the server's own list, plus a bundle that differs from the server.
export function versionProblems(bundle, api) {
  if (!api || !api.server) return []
  const out = Array.isArray(api.mismatches) ? api.mismatches.filter(m => typeof m === 'string') : []
  if (bundle !== 'dev' && api.server.version && bundle !== api.server.version) {
    out.push(`dashboard page ${bundle} and server ${api.server.version} differ: rebuild the dashboard bundle`)
  }
  return out
}

// The footer line: "v0.2.0-alpha.1 · core 0.2.0-alpha.1 · 0123456789ab".
export function footerLine(bundle, api) {
  const s = api && api.server
  if (!s) return `v${bundle}`
  return `v${s.version} · core ${s.core} · ${s.commit}`
}
