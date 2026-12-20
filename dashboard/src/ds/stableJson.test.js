import test from 'node:test'
import assert from 'node:assert/strict'
import { stableJson } from './stableJson.js'
import { diffView } from './clientsEditor.js'
import { diffView as upstreamDiff } from './upstreamsEditor.js'

test('stableJson sorts keys at every depth and keeps array order', () => {
  assert.equal(stableJson({ b: 1, a: { d: 2, c: [3, 1, 2] } }, 0), '{"a":{"c":[3,1,2],"d":2},"b":1}')
})

test('stableJson gives the same text for the same data in any key order', () => {
  assert.equal(stableJson({ x: 1, y: { p: 1, q: 2 } }), stableJson({ y: { q: 2, p: 1 }, x: 1 }))
})

// The bug: the saved profile (keys sorted by the file writer) and the form's profile (keys in form order) are the same
// data, but compared as raw JSON text they differed, so an untouched profile read "Ready to save" and the guard fired.
const saved = { level: 'O2', match: { routes: ['/v1/messages'], user_agent: ['claude-cli'] }, protection: { content_storage: 'off', privacy_mode: 'encrypted', workflow_capture: 'metadata' }, upstream: 'anthropic' }
const fromForm = { upstream: 'anthropic', protection: { privacy_mode: 'encrypted', workflow_capture: 'metadata', content_storage: 'off' }, match: { user_agent: ['claude-cli'], routes: ['/v1/messages'] }, level: 'O2' }

test('profile editor: the same profile in another key order is not a change', () => {
  const d = diffView({ clients: { claude_code: saved } }, { clients: { claude_code: fromForm } }, 'claude_code')
  assert.equal(d.changed, false)
  assert.equal(d.old, d.new)
})

test('profile editor: a real edit is still a change, and an array reorder is one', () => {
  assert.equal(diffView({ clients: { c: saved } }, { clients: { c: { ...fromForm, level: 'O3' } } }, 'c').changed, true)
  const swapped = { ...fromForm, match: { routes: ['/v1/responses', '/v1/messages'], user_agent: ['claude-cli'] } }
  const base = { ...fromForm, match: { routes: ['/v1/messages', '/v1/responses'], user_agent: ['claude-cli'] } }
  assert.equal(diffView({ clients: { c: base } }, { clients: { c: swapped } }, 'c').changed, true)
})

test('upstreams editor: the same row in another key order is not a change; a real edit is', () => {
  const row = { id: 'openai', base: 'https://api.openai.com', family: 'openai_responses', default_for: ['openai_responses'] }
  const reordered = { default_for: ['openai_responses'], family: 'openai_responses', base: 'https://api.openai.com', id: 'openai' }
  assert.equal(upstreamDiff({ upstreams: [row] }, { upstreams: [reordered] }, 'openai').changed, false)
  assert.equal(upstreamDiff({ upstreams: [row] }, { upstreams: [{ ...reordered, enabled: false }] }, 'openai').changed, true)
})
