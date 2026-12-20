// The client snippets shown once after a token is created (spec 7.6), filled with the proxy's public URL and the
// workspace token. None carries a provider key: the proxy holds that. Values are written as JSON string literals,
// which are also valid Python and JavaScript string literals, so a quote cannot break out.

// sk-ant-… (Anthropic), sk-… (other providers) and the auth-token variable that carries a provider credential.
const PROVIDER_KEY = /sk-ant-|(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{8,}|ANTHROPIC_AUTH_TOKEN/
// Every well-formed workspace token (cc-catalog token.rs: ccwt_ + 16 lowercase hex + _ + 43 base64url) in a text. Its secret is random base64url, which can spell "sk-" (or even
// "sk-ant-"), so tokens are taken out before the provider-key check: a real token always gets its snippets.
const WORKSPACE_TOKENS = /(?<![A-Za-z0-9_-])ccwt_[0-9a-f]{16}_[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])/g

export function containsProviderKey(text) {
  return typeof text === 'string' && PROVIDER_KEY.test(text.replace(WORKSPACE_TOKENS, ' '))
}

// [{id, label, text}] for Claude Code (settings.json), Claude Code on a subscription login, Python, Node and Codex (launcher, config.toml); [] when
// either value looks like a provider key (it never belongs in a snippet).
export function snippets(baseUrl, token) {
  const url = String(baseUrl ?? '')
  const tok = String(token ?? '')
  if (containsProviderKey(url) || containsProviderKey(tok)) return []
  const u = JSON.stringify(url)
  const t = JSON.stringify(tok)
  const v1 = JSON.stringify(`${url.replace(/\/+$/, '')}/v1`)
  const codexSignIn = '# ChatGPT sign-in needs an enabled ChatGPT account upstream in AgentQila (Sources), otherwise it will not route.'
  const codexRestart = '# A Codex session that is already running keeps its old URL until restarted; changing config does not reroute it.'
  return [
    { id: 'claude-code', label: 'Claude Code (settings.json)',
      text: `{"env": {"ANTHROPIC_BASE_URL": ${u}, "ANTHROPIC_API_KEY": ${t}}}` },
    { id: 'claude-code-subscription', label: 'Claude Code on a subscription login',
      text: `{"env": {"ANTHROPIC_BASE_URL": ${u}, "ANTHROPIC_CUSTOM_HEADERS": ${JSON.stringify(`X-CC-Token: ${tok}`)}}}` },
    { id: 'python', label: 'Python (anthropic)',
      text: `client = anthropic.Anthropic(base_url=${u}, api_key=${t})` },
    { id: 'node', label: 'Node (@anthropic-ai/sdk)',
      text: `const client = new Anthropic({ baseURL: ${u}, apiKey: ${t} })` },
    // Codex: scripts/codex_monitored.py (--api-key reads OPENAI_API_KEY; --proxy-port defaults to 8760, loopback), or
    // ~/.codex/config.toml with a [model_providers.agentqila] block (wire_api responses, X-CC-Token header). The top-level
    // openai_base_url is not used: Codex then uses a Responses WebSocket the proxy refuses.
    { id: 'codex-launcher', label: 'Codex (launcher)',
      text: `# API-key mode
export OPENAI_API_KEY=${t}
python scripts/codex_monitored.py --api-key

# ChatGPT sign-in
python scripts/codex_monitored.py
`
        + `# The launcher talks to the proxy on 127.0.0.1 (--proxy-port N for another port).
${codexSignIn}
${codexRestart}` },
    { id: 'codex-config', label: 'Codex (config.toml)',
      text: `# ~/.codex/config.toml: a custom provider (what \`aq init --proxy\` writes).
model_provider = "agentqila"

[model_providers.agentqila]
name = "AgentQila"
base_url = ${v1}
wire_api = "responses"
http_headers = { "X-CC-Token" = ${t} }

`
        + `# Do not use the top-level openai_base_url: Codex then talks to the proxy over a Responses WebSocket, which the proxy refuses.
${codexSignIn}
${codexRestart}` },
  ]
}
