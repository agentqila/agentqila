import test from 'node:test'
import assert from 'node:assert/strict'
import { containsProviderKey, snippets } from './snippets.js'

const URL = 'http://cc.internal:8760'
const TOKEN = 'ccwt_3f9a1c2d4e5b6a70_q9Zx7Lk2Pw8Rt4Yv6Bn1Mc3Hd5Jf0Gs'

test('six snippets, exactly as the spec writes them, filled with the proxy URL and the token', () => {
  const s = snippets(URL, TOKEN)
  assert.deepEqual(s.map(x => x.id), ['claude-code', 'claude-code-subscription', 'python', 'node', 'codex-launcher', 'codex-config'])
  assert.deepEqual(s.map(x => x.label), ['Claude Code (settings.json)', 'Claude Code on a subscription login',
    'Python (anthropic)', 'Node (@anthropic-ai/sdk)', 'Codex (launcher)', 'Codex (config.toml)'])
  assert.equal(s[0].text, `{"env": {"ANTHROPIC_BASE_URL": "${URL}", "ANTHROPIC_API_KEY": "${TOKEN}"}}`)
  assert.equal(s[1].text, `{"env": {"ANTHROPIC_BASE_URL": "${URL}", "ANTHROPIC_CUSTOM_HEADERS": "X-CC-Token: ${TOKEN}"}}`)
  assert.equal(s[2].text, `client = anthropic.Anthropic(base_url="${URL}", api_key="${TOKEN}")`)
  assert.equal(s[3].text, `const client = new Anthropic({ baseURL: "${URL}", apiKey: "${TOKEN}" })`)
  for (const x of s.slice(0, 2)) assert.doesNotThrow(() => JSON.parse(x.text), 'the settings snippets are valid JSON')
})

test('the Codex snippets name the real launcher flags, the proxy /v1 URL, the custom provider block and both notes', () => {
  const [launcher, config] = snippets(URL, TOKEN).filter(x => x.id.startsWith('codex'))
  assert.ok(launcher.text.includes(`export OPENAI_API_KEY="${TOKEN}"`))
  assert.ok(launcher.text.includes('python scripts/codex_monitored.py --api-key'))
  assert.ok(/^python scripts\/codex_monitored\.py$/m.test(launcher.text))
  assert.ok(config.text.includes('[model_providers.agentqila]') && config.text.includes('model_provider = "agentqila"'))
  assert.ok(!/^openai_base_url/m.test(config.text), 'the broken top-level key is not offered')
  assert.ok(config.text.includes(`base_url = "${URL}/v1"`))
  assert.ok(config.text.includes(`http_headers = { "X-CC-Token" = "${TOKEN}" }`) && config.text.includes('wire_api = "responses"'))
  assert.ok(!config.text.includes('env_key'))
  for (const x of [launcher, config]) {
    assert.ok(x.text.includes('enabled ChatGPT account upstream in AgentQila (Sources)'), x.id)
    assert.ok(x.text.includes('already running keeps its old URL until restarted'), x.id)
    assert.ok(!x.text.includes('8760/v1') || x.text.includes(URL), x.id)
  }
  assert.ok(snippets(`${URL}/`, TOKEN)[5].text.includes(`base_url = "${URL}/v1"`), 'a trailing slash does not double up')
})

test('no snippet carries a provider key', () => {
  for (const x of snippets(URL, TOKEN)) {
    assert.equal(containsProviderKey(x.text), false, x.id)
    assert.ok(!x.text.includes('sk-ant-') && !x.text.includes('sk-') && !x.text.includes('ANTHROPIC_AUTH'), x.id)
  }
})

test('provider keys and auth-token variables are recognised', () => {
  assert.ok(containsProviderKey('sk-ant-api03-abcdefghijklmnop'))
  assert.ok(containsProviderKey('"apiKey": "sk-proj-abcdefghijklmnop"'))
  assert.ok(containsProviderKey('{"ANTHROPIC_AUTH_TOKEN": "x"}'))
  assert.ok(!containsProviderKey(TOKEN))
  assert.ok(!containsProviderKey('http://task-runner.internal:8760'))
  assert.ok(!containsProviderKey(''))
  assert.ok(!containsProviderKey(null))
})

test('a well-formed token whose secret contains "sk-" (base64url) always yields every snippet', () => {
  const secrets = [
    'Ask-',  // "sk-" after a letter
    '_sk-',  // after "_"
    '-sk-ant-',  // "sk-ant-" after "-"
    'sk-ant-api03-',  // at the start of the secret
    'xANTHROPIC_AUTH_TOKEN-',
  ].map(head => (head + 'abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGHIJ').slice(0, 43))
  for (const secret of secrets) {
    assert.equal(secret.length, 43, secret)
    const tok = `ccwt_3f9a1c2d4e5b6a70_${secret}`
    const s = snippets(URL, tok)
    assert.deepEqual(s.map(x => x.id), ['claude-code', 'claude-code-subscription', 'python', 'node', 'codex-launcher', 'codex-config'], secret)
    for (const x of s) {
      assert.ok(x.text.includes(tok), x.id)
      assert.equal(containsProviderKey(x.text), false, `${x.id}: ${secret}`)
    }
  }
  // Random well-formed tokens never lose their snippets.
  const b64 = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_'
  for (let i = 0; i < 2000; i++) {
    let secret = ''
    for (let j = 0; j < 43; j++) secret += b64[Math.floor(Math.random() * 64)]
    if (i % 3 === 0) secret = secret.slice(0, 10) + 'sk-' + secret.slice(13)
    assert.equal(snippets(URL, `ccwt_0123456789abcdef_${secret}`).length, 6, secret)
  }
})

test('a provider key next to a token is still caught', () => {
  assert.ok(containsProviderKey(`${TOKEN}sk-ant-api03-abcdefgh`.replace(TOKEN, 'x ')))
  assert.ok(containsProviderKey(`"api_key": "ccwt_3f9a1c2d4e5b6a70_${'a'.repeat(43)}", "k": "sk-ant-api03-abcdefgh"`))
  assert.deepEqual(snippets(URL, 'ccwt_bad_sk-ant-api03-abcdefgh'), [], 'a malformed token is checked')
})

test('a provider key given in place of the token or the URL yields no snippet at all', () => {
  assert.deepEqual(snippets(URL, 'sk-ant-api03-abcdefghijklmnop'), [])
  assert.deepEqual(snippets('http://x/?k=sk-ant-api03-abcdefgh', TOKEN), [])
})

test('quotes in the values cannot break out of the string literals', () => {
  const s = snippets('http://h/"x', 'ccwt_a_"b')
  assert.deepEqual(JSON.parse(s[0].text).env, { ANTHROPIC_BASE_URL: 'http://h/"x', ANTHROPIC_API_KEY: 'ccwt_a_"b' })
  assert.ok(s[2].text.includes('base_url="http://h/\\"x"'))
})
