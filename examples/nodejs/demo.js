// Node.js: the OpenAI client governed by the AgentQila embedded runtime (sdk/nodejs).
//
// THE INTEGRATION is `rt.wrap(client)`. Node has no one-line autowire: you open the runtime from the environment
// (CC_URL plus a credential, which `aq init --embedded` writes to .env) and wrap each client. In local mode
// (`Runtime.fromEnv()` answers null) the client is left as it is.
'use strict'
const OpenAI = require('openai')
const { Runtime } = require('context-compiler/embedded')

const MODEL = process.env.OPENAI_MODEL || 'gpt-4o-mini'
const TOOLS = [{ type: 'function', function: { name: 'lookup_customers', description: 'Look up customers. Returns a JSON list of customer records.',
  parameters: { type: 'object', properties: { query: { type: 'string' } }, required: ['query'] } } }]
const TOOL_PROMPT = 'Use the lookup_customers tool to fetch the customers, then say in one line how many there are.'
// a secret-SHAPED string, not a credential: the guard recognises the shape
const FAKE_KEY = 'sk-ant-api03-q3Vf8Zk1Wm0TxN7pLd2RhB9sYc5GaE4uJ6oIyP-vKnMtXeQrDwUbSgCjHlFiAz_8dK2mR5vXq9LwTb7NcYh3JpAfGe1ZsUoDi4xE-AA'
const SECRET_PROMPT = 'What region is this config for? config dump: ANTHROPIC_API_KEY=' + FAKE_KEY + ' region=eu-west-1'

function lookupCustomers() {
  return JSON.stringify(Array.from({ length: 120 }, (_, i) => ({ id: i, name: 'customer' + i, status: 'active', plan: 'pro', region: 'eu-west-1', flags: [] })), null, 2)
}

async function main() {
  const rt = await Runtime.fromEnv()               // null in local mode
  // DEMO_OPENAI_BASE_URL is set only by examples/run_demo.py (the scripted provider). Unset, this is the real OpenAI API.
  const client = new OpenAI({ baseURL: process.env.DEMO_OPENAI_BASE_URL || undefined })
  const governed = rt ? rt.wrap(client) : client   // <- the integration

  async function ask(prompt) {
    const messages = [{ role: 'user', content: prompt }]
    for (let i = 0; i < 4; i++) {
      const reply = (await governed.chat.completions.create({ model: MODEL, messages, tools: TOOLS })).choices[0].message
      if (!reply.tool_calls || !reply.tool_calls.length) return reply.content || ''
      messages.push(reply)
      for (const call of reply.tool_calls) messages.push({ role: 'tool', tool_call_id: call.id, content: lookupCustomers() })
    }
    return ''
  }

  for (const [label, prompt] of [['tool turn  ', TOOL_PROMPT], ['secret turn', SECRET_PROMPT]]) {
    try {
      console.log(label + ' -> answered: ' + (await ask(prompt)).replace(/\s+/g, ' ').slice(0, 110))
    } catch (e) {                                  // a refusal by a guard rule is a result, not a crash
      console.log(label + ' -> refused by a guard rule (' + (e.code || e.status || e.name) + '): ' + String(e.message).slice(0, 100))
    }
  }
  if (rt) await rt.close()
}

main().catch((e) => { console.error(e); process.exit(1) })
