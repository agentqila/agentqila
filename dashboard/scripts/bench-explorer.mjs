// The explorer's client benchmark (slice 3 spec 9-10): the client world (1 organization, 50 catalogs x 20 schemas =
// 1,051 nodes, plus 2,000 loaded asset rows in 200 schemas) and the p50 / p95 of visibleRows with and without a
// filter query, 500 iterations after 50 warm-ups. Target: p95 <= 8 ms with a query. Not part of `npm test`:
// `npm run bench:explorer` (or `node scripts/bench-explorer.mjs`).
import { performance } from 'node:perf_hooks'
import { buildIndex, visibleRows } from '../src/ds/explorer.js'

const CATALOGS = 50
const SCHEMAS = 20
const LOADED_SCHEMAS = 200
const ASSETS_PER_SCHEMA = 10
const WARMUP = 50
const ITERATIONS = 500
const KINDS = ['agent', 'mcp_server', 'tool', 'prompt', 'skill', 'context_pack', 'policy', 'dataset', 'a2ui_catalog']

function world() {
  const nodes = [{ id: 'org_default', name: 'Organization', kind: 'org', parent: null, privilege: 'read' }]
  const assets = {}
  let loaded = 0
  for (let c = 0; c < CATALOGS; c++) {
    nodes.push({ id: `cat_${c}`, name: `catalog_${c}`, kind: 'catalog', parent: 'org_default', privilege: 'read' })
    for (let s = 0; s < SCHEMAS; s++) {
      const id = `ns_${c}_${s}`
      nodes.push({ id, name: `schema_${c}_${s}`, kind: 'namespace', parent: `cat_${c}`, privilege: 'read' })
      if (loaded < LOADED_SCHEMAS && s < 4) {
        loaded++
        assets[id] = Array.from({ length: ASSETS_PER_SCHEMA }, (_, a) => ({
          id: `asset_${(loaded * 100 + a).toString(16).padStart(16, '0')}`, name: `asset_${c}_${s}_${a}`,
          kind: KINDS[a % KINDS.length],
        }))
      }
    }
  }
  return { nodes, assets }
}

function percentile(sorted, p) {
  return sorted[Math.min(sorted.length - 1, Math.ceil((p / 100) * sorted.length) - 1)]
}

function measure(label, fn) {
  for (let i = 0; i < WARMUP; i++) fn()
  const times = []
  let rows = 0
  for (let i = 0; i < ITERATIONS; i++) {
    const t0 = performance.now()
    rows = fn().length
    times.push(performance.now() - t0)
  }
  times.sort((a, b) => a - b)
  console.log(`${label.padEnd(44)} rows ${String(rows).padStart(5)}  p50 ${percentile(times, 50).toFixed(3)} ms  ` +
    `p95 ${percentile(times, 95).toFixed(3)} ms`)
  return percentile(times, 95)
}

const { nodes, assets } = world()
const index = buildIndex(nodes)
const loadedIds = Object.keys(assets)
const allOpen = new Set([...index.byId.keys()])
console.log(`client world: ${index.byId.size} nodes, ${loadedIds.length * ASSETS_PER_SCHEMA} loaded assets; ` +
  `node ${process.version}; ${WARMUP} warm-ups, ${ITERATIONS} iterations`)
measure('visibleRows, first paint (collapsed)', () => visibleRows(index, { assets, selectedPath: ['org_default', 'cat_7', 'ns_7_3'] }))
measure('visibleRows, everything expanded', () => visibleRows(index, { expanded: allOpen, assets }))
const common = measure("visibleRows, query 'asset_1' (common)", () => visibleRows(index, { expanded: allOpen, assets, query: 'asset_1' }))
const rare = measure("visibleRows, query 'schema_42_17' (rare)", () => visibleRows(index, { assets, query: 'schema_42_17' }))
const worst = Math.max(common, rare)
console.log(`with a query: p95 ${worst.toFixed(3)} ms (target <= 8 ms): ${worst <= 8 ? 'within target' : 'OVER TARGET'}`)
