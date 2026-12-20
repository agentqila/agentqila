// Labels and tooltips of the headline figures come from the server (Rust cc_observe::metric_defs, sent as
// `definitions` next to the figures). The fallbacks keep an older server's page readable.
export const upFirst = (s) => (s ? s.charAt(0).toUpperCase() + s.slice(1) : s)
export const defOf = (src, key) => (src && src.definitions && src.definitions[key]) || null
export const defLabel = (src, key, fallback) => (defOf(src, key) ? defOf(src, key).label : fallback)
export const defTip = (src, key) => (defOf(src, key) ? defOf(src, key).tooltip : undefined)
