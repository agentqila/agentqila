import test from 'node:test'
import assert from 'node:assert/strict'
import { fill, cleanUrl, fillValues, snippetRows, groupRows, notCovered, checkState, receivedLine, receivedMeaning, statusItems, proxyUrlNote } from './connect.js'

const cat = { placeholders: { PROXY_URL: 'http://127.0.0.1:8760', DASHBOARD_URL: 'https://d.example', WORKSPACE_TOKEN: '<your-workspace-token>' },
  snippets: [{ id: 'a', path: 'base_url', group: 'G1', template: 'x={{PROXY_URL}} t={{WORKSPACE_TOKEN}} {{NOPE}}' },
    { id: 'b', path: 'base_url', group: 'G2', template: 'y' }, { id: 'c', path: 'sdk', group: 'G1', template: 'z' }],
  not_covered: [{ path: 'sdk', text: 'no bedrock' }] }

test('fill replaces known names, keeps unknown ones, and never invents a token', () => {
  const { values } = fillValues(cat, 'https://cc.example.com:8760/', '')
  assert.equal(fill(cat.snippets[0].template, values), 'x=https://cc.example.com:8760 t=<your-workspace-token> {{NOPE}}')
})

test('an invalid or empty address falls back to the example and says so', () => {
  for (const bad of ['', 'ftp://x', 'http://u:p@h', 'http://h/?q=1', 'nonsense']) {
    const r = fillValues(cat, bad)
    assert.equal(r.proxyIsExample, true, bad)
    assert.equal(r.values.PROXY_URL, 'http://127.0.0.1:8760')
  }
  assert.equal(cleanUrl(' https://h:1/// '), 'https://h:1')
  assert.equal(fillValues(cat, 'https://h:1').proxyIsExample, false)
})

test('rows are filtered by path and grouped in order', () => {
  const rows = snippetRows(cat, 'base_url', fillValues(cat, '').values)
  assert.deepEqual(rows.map(r => r.id), ['a', 'b'])
  assert.deepEqual(groupRows(rows).map(g => g.group), ['G1', 'G2'])
  assert.deepEqual(notCovered(cat, 'sdk'), ['no bedrock'])
  assert.deepEqual(notCovered(cat, 'base_url'), [])
})

test('the passive check states', () => {
  assert.equal(checkState(null, false), 'idle')
  assert.equal(checkState(null, true), 'waiting')
  assert.equal(checkState({ reachable: false }, true), 'unreachable')
  assert.equal(checkState({ reachable: true, seen: false }, true), 'waiting')
  assert.equal(checkState({ reachable: true, seen: true }, true), 'received')
})

test('a refused request still counts as seen, with the right advice', () => {
  const l = { route: '/v1/messages', status: 401, client: 'Anthropic/Python 1', model: 'm' }
  assert.equal(receivedLine(l), '/v1/messages answered 401, client Anthropic/Python 1, model m')
  assert.match(receivedMeaning(l), /URL is right.*token/)
  assert.match(receivedMeaning({ status: 200 }), /provider answered/)
  assert.match(receivedMeaning({ status: 500 }), /error/)
  assert.equal(receivedLine(null), '')
})

test('status items: placement only in shared mode, and unknown is not shown as allowed', () => {
  assert.deepEqual(statusItems({ status: { proxy_reachable: true, mode: 'local' } }).map(i => i.key), ['proxy', 'mode'])
  const s = statusItems({ status: { proxy_reachable: false, mode: 'shared', placement: 'proxy_only', placement_known: true } })
  assert.equal(s[2].value, 'not allowed (proxy only)')
  assert.equal(statusItems({ status: { mode: 'shared', placement_known: false } })[2].ok, null)
})

test('the proxy URL note says where the value came from', () => {
  assert.match(proxyUrlNote({ source: 'default' }), /not read from your configuration/)
  assert.match(proxyUrlNote({ source: 'CC_PROXY_URL' }), /CC_PROXY_URL/)
  assert.match(proxyUrlNote({ source: 'unknown', guidance: 'set CC_PROXY_URL' }), /set CC_PROXY_URL/)
})

test('the real catalogue has a Codex group on the base-url path, filled from the proxy address', async () => {
  const { readFileSync } = await import('node:fs')
  const real = JSON.parse(readFileSync(new URL('../../../python/context_compiler/connect_catalogue.json', import.meta.url), 'utf8'))
  const { values } = fillValues(real, 'https://cc.example.com:9000/')
  const groups = groupRows(snippetRows(real, 'base_url', values))
  assert.ok(groups.map(g => g.group).includes('Claude Code'))
  const codex = groups.find(g => g.group === 'Codex')
  assert.deepEqual(codex.rows.map(r => r.id), ['codex_launcher', 'codex_config_openai_base_url', 'codex_config_provider'])
  const text = codex.rows.map(r => r.text).join('\n')
  assert.ok(text.includes('# openai_base_url = "https://cc.example.com:9000/v1"') && text.includes('NOT recommended'))
  assert.ok(!/^openai_base_url/m.test(text), 'the broken top-level key is only ever a comment')
  assert.ok(text.includes('python scripts/codex_monitored.py --api-key'))
  assert.ok(text.includes('[model_providers.agentqila]') && text.includes('X-CC-Token" = ') && !text.includes('env_key') && text.includes('wire_api = "responses"'))
  assert.ok(!text.includes('{{'), 'every placeholder is filled')
})
