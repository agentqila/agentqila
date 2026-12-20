'use strict'
// The application use list in the Node SDK: the signed bundle carries the list, the Rust core decides each tool check
// (the wrapper only passes the agent id), observe records would-deny, the one connected agent is the default, and a
// fresh bundle's configuration generation reaches presence. Skills come from the control plane (rt.skills()).
const { test } = require('node:test')
const assert = require('node:assert/strict')
const crypto = require('node:crypto')
const { FakeControlPlane } = require('./fake-control-plane')
const { Runtime, ControlClient } = require('../embedded')

// the bundle's salted digest (cc_embed::bundle::tool_digest), to write a test bundle by hand
const digest = (ws, id) => crypto.createHash('sha256').update(`cc-embed/tool/v1\0${ws}\0${id}`).digest('hex').slice(0, 32)
const useList = (mode, agents = {}) => ({ v: 1, application: 'app_1', mode, version: 3, grants_version: 5, config_version: 7,
  facts_unavailable: false, granted: [digest('ws_fin', 'tool:zz_granted')], agents })
const make = cp => new Runtime({ url: cp.url, credential: cp.token(), workspace: 'ws_fin', transport: cp.transport, background: false })

test('enforce withholds off-list tools and narrows by the named agent', async () => {
  const cp = new FakeControlPlane()
  cp.bundleBody = { use_list: useList('enforce', { bot: [] }) }
  const rt = make(cp)
  assert.equal((await rt.toolCall('zz_granted')).allowed, true)
  const off = await rt.toolCall('zz_other')
  assert.deepEqual([off.allowed, off.code], [false, 'not_in_use_list'])
  const bot = await rt.toolCall('zz_granted', { agent: 'bot' })
  assert.deepEqual([bot.allowed, bot.code], [false, 'agent_narrowed'])
  assert.equal((await rt.toolCall('zz_granted', { agent: 'other' })).allowed, true)
  await assert.rejects(rt.toolCall('zz_granted', { agent: 3 }), TypeError)
  await rt.close()
})

test('observe keeps the verdict; the one connected agent is the default; presence takes the bundle generation', async () => {
  const cp = new FakeControlPlane()
  cp.bundleBody = { use_list: useList('observe', { bot: [] }) }
  const rt = make(cp)
  rt._presence.set('bot', { config_version: 6, workspace_config_version: 1, sequence: 0, next: 99 })
  const v = await rt.toolCall('zz_granted')
  assert.equal(v.allowed, true)
  const recs = [...rt._telemetry, ...rt._usage].map(r => (Array.isArray(r) ? r[1] : r)).filter(r => r && r.kind === 'tool_decision')
  assert.equal(recs.at(-1).would_deny, 'agent_narrowed')
  assert.equal(recs.at(-1).agent, 'bot')
  assert.equal(rt._presence.get('bot').config_version, 7)
  await rt.close()
})

test('skills() asks the control plane for the delivered skills', async () => {
  const seen = []
  const client = new ControlClient('http://localhost:8741', async (method, url) => {
    seen.push([method, url])
    return { status: 200, body: Buffer.from('{"mode":"enforce","skills":[],"withheld":1,"would_deny":0}') }
  })
  const cp = new FakeControlPlane()
  assert.equal((await client.skills(cp.token(), 'bot')).withheld, 1)
  assert.deepEqual(seen, [['GET', 'http://localhost:8741/api/runtime/skills?agent=bot']])
})

test('several agents: a check without one is agent_required; the policy request names the capability', async () => {
  const cp = new FakeControlPlane()
  cp.bundleBody = { use_list: { ...useList('enforce'), require_agent: true } }
  const seen = []
  const transport = async (method, url, headers, body) => { seen.push([url, headers]); return cp.transport(method, url, headers, body) }
  const rt = new Runtime({ url: cp.url, credential: cp.token(), workspace: 'ws_fin', transport, background: false })
  const v = await rt.toolCall('zz_granted')
  assert.deepEqual([v.allowed, v.code], [false, 'agent_required'])
  assert.equal((await rt.toolCall('zz_granted', { agent: 'writer' })).allowed, true)
  const caps = seen.filter(([u]) => u.includes('/api/runtime/policy')).map(([, h]) => h['X-CC-SDK-Caps'])
  assert.ok(caps.length > 0 && caps.every(c => c === 'use_list'))
  await rt.close()
})
