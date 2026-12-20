import test from 'node:test'
import assert from 'node:assert/strict'
import { appliesLine, catalogQuery, emptyLine, installAction, riskTag, sourceLine, stateChip, tierChip } from './communityView.js'

const FLAGS = { extensions: true, extensions_remote: false }
const item = (over = {}) => ({ id: 'a.b', kind: 'widget', state: 'available', tier: 'community', permissions: [], risky: false, applies: null, ...over })

test('tier chip: official ok, verified info, anything else community and plain', () => {
  assert.deepEqual(tierChip(item({ tier: 'official' })).tone, 'ok')
  assert.equal(tierChip(item({ tier: 'verified' })).text, 'Verified')
  assert.equal(tierChip(item({ tier: 'gold' })).text, 'Community')
  assert.equal(tierChip(null).text, 'Community')
})

test('state chip: nothing for not installed, a warning for revoked and incompatible', () => {
  assert.equal(stateChip(item()), null)
  assert.equal(stateChip(item({ state: 'installed' })).tone, 'ok')
  assert.equal(stateChip(item({ state: 'update_available' })).text, 'Update available')
  assert.equal(stateChip(item({ state: 'revoked' })).tone, 'warn')
  assert.equal(stateChip(item({ state: 'incompatible' })).tone, 'warn')
})

test('risk tag counts permissions and says risky; zero is explicit', () => {
  assert.equal(riskTag(item()).text, 'Asks for nothing')
  assert.equal(riskTag(item({ permissions: [{}] })).text, '1 permission, none risky')
  assert.equal(riskTag(item({ permissions: [{}, {}], risky: true })).text, '2 permissions, risky')
  assert.equal(riskTag(item({ permissions: [{}, {}], risky: true })).tone, 'warn')
})

test('install action: revoked and incompatible never install; features off blocks installing but says why', () => {
  const rev = installAction(item({ state: 'revoked', revoked: { reason: 'key stolen' } }), FLAGS)
  assert.equal(rev.disabled, true)
  assert.match(rev.why, /key stolen/)
  assert.equal(installAction(item({ state: 'incompatible' }), FLAGS).disabled, true)
  assert.equal(installAction(item({ state: 'installed' }), FLAGS).label, 'Installed')
  assert.equal(installAction(item({ state: 'installed' }), FLAGS).disabled, true)
  const off = installAction(item(), { extensions: false })
  assert.equal(off.disabled, true)
  assert.match(off.why, /switched off/)
  const ok = installAction(item(), FLAGS)
  assert.equal(ok.disabled, false)
  assert.equal(ok.label, 'Review and install')
  assert.equal(installAction(item({ state: 'update_available' }), FLAGS).label, 'Review and update')
  const ext = installAction(item({ kind: 'extension' }), FLAGS)
  assert.equal(ext.disabled, false)
  assert.match(ext.why, /remote extensions switch/)
  assert.equal(installAction(item({ kind: 'extension' }), { extensions: true, extensions_remote: true }).why, '')
  assert.equal(installAction(null, FLAGS).disabled, true)
})

test('applies line says what is provided and what is only stored', () => {
  assert.match(appliesLine(item({ applies: { applied: { widgets: 2 }, not_applied: {} } })), /Provides 2 widgets\./)
  assert.match(appliesLine(item({ applies: { applied: {}, not_applied: { rule_packs: 1 } } })), /Stored but not applied yet: 1 rule packs/)
  assert.match(appliesLine(item({ kind: 'extension' })), /server you run/)
  assert.equal(appliesLine(item()), '')
})

test('catalog query leaves out empty filters and trims', () => {
  assert.equal(catalogQuery({ kind: '', tier: '', q: '' }), '')
  assert.equal(catalogQuery({ kind: 'widget', q: ' cost ' }), '?kind=widget&q=cost')
  assert.equal(catalogQuery(null), '')
})

test('source line: bundled note, trusted remote, untrusted remote', () => {
  assert.equal(sourceLine(null), '')
  assert.match(sourceLine({ offline: true, note: 'Showing the bundled catalog. x' }), /^Showing the bundled catalog/)
  assert.match(sourceLine({ offline: true }), /bundled catalog/)
  assert.match(sourceLine({ offline: false, index_trusted: true, generated_at: '2026-12-01T00:00:00Z' }), /generated 2026-12-01.*signed by a registry key you trust/)
  assert.match(sourceLine({ offline: false, index_trusted: false }), /every item is shown as Community/)
})

test('empty line: filters versus an empty catalog', () => {
  assert.equal(emptyLine({ total: 0 }, {}), 'The catalog is empty.')
  assert.equal(emptyLine({ total: 5 }, { kind: 'widget' }), 'Nothing matches those filters.')
  assert.equal(emptyLine({ total: 5 }, { q: '  ' }), 'The catalog is empty.')
})
