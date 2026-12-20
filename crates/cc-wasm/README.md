# cc-wasm — AgentQila for Browser & Edge

WASM bindings for the AgentQila Rust core.

## Build

```bash
wasm-pack build --target web    # for browsers
wasm-pack build --target nodejs  # for Node.js
wasm-pack build --target bundler # for webpack/vite
```

## Usage (Browser)

```javascript
import init, { compress, decompress, estimate_tokens, cost_calculate } from './pkg/cc_wasm.js';

await init();

const result = compress("The implementation requires configuration and authentication");
console.log(result); // "The impl requires config and auth"

const stats = JSON.parse(compress_with_stats("The implementation requires configuration"));
console.log(stats.char_savings_pct); // 45.2
```

## Usage (Cloudflare Worker)

```javascript
import { compress, cost_calculate, model_profile } from './pkg/cc_wasm.js';

export default {
  async fetch(request) {
    const { text, model } = await request.json();
    const compressed = compress(text);
    const cost = JSON.parse(cost_calculate(model || "gpt-4o", text.length / 4, compressed.length / 4));
    return Response.json({ compressed, ...cost });
  }
};
```

## Features

- `compress` (default): the compression functions above.
- `rules`: the guard rule engine (`rules_validate`, `rules_describe`, `rules_catalogue`, `rules_templates`, and the
  `RuleEngine` class). Rules-only build, as the dashboard's Guard page uses it:

```bash
wasm-pack build crates/cc-wasm --target web --out-dir ../../dashboard/src/wasm --out-name cc_wasm -- --no-default-features --features rules
```

Tests: `wasm-pack build crates/cc-wasm --target nodejs --out-dir pkg-node --out-name cc_wasm -- --no-default-features --features rules && node --test crates/cc-wasm/tests/`

## Rule engine in an edge worker

```javascript
import { RuleEngine } from './pkg/cc_wasm.js'
const engine = new RuleEngine()
engine.loadRules(JSON.stringify(rules))
// advisory: a worker that cannot sleep reports throttle waits instead of waiting for them
const out = JSON.parse(engine.beforeRequest(JSON.stringify({ run_id, now: Date.now() / 1000, advisory: true }), JSON.stringify(body)))
const done = () => engine.requestDone(run_id, run_id, out.request_id) // every completion path, blocks included
if (out.block) {
  done()
  return new Response(JSON.stringify({ type: 'error', error: { type: 'invalid_request_error', message: out.guard.block.message } }), { status: 400 })
}
const send = out.request || body // edits already applied; out.throttle.wait_ms is only advisory here
let res
try {
  res = await fetch(upstreamUrl, { method: 'POST', headers, body: JSON.stringify(send) })
} catch (e) {
  done()
  throw e
}
if (send.stream && res.ok && res.body) {
  // a streamed response holds its subagent slot until the stream ends (usage is not counted)
  return new Response(res.body.pipeThrough(new TransformStream({ flush: done })), res)
}
if (res.ok) {
  const msg = await res.clone().json()
  engine.afterResponse(JSON.stringify({ run_id, request_id: out.request_id, model: msg.model, usage: msg.usage, content: msg.content, now: Date.now() / 1000 }))
}
done()
return res
```

Without `advisory`, a host sleeps `out.throttle.wait_ms` and, when `out.throttle.slot_wait` is set (the request is
queued for a subagent slot; `request` is `null` and its edits are not yet applied), polls `slotWait` until it is
`go` or `over`, then sends that answer's `outcome.request` (or the original body when `null`). A WebAssembly trap
poisons the instance: discard the engine and create a new one.

Before sending a `notify` webhook, ask the engine's rate gate: `engine.notifyTake(ruleId, channel, scopeKey, now)`
(`false`: record `skipped: rate`, send nothing; one send per rule, channel and scope instance per 60 s), and after a
failed send call `engine.notifyFailed(ruleId, channel, scopeKey, sameNow)` so the slot re-opens after 10 s.

The Node package's `RuleHost` (`context-compiler/rules`) runs the actions for this class too
(`RuleEngine.fromRaw(new RuleEngine(), { notifyMessage: rules_notify_message, create: () => new RuleEngine() })`): see
`docs/guard-rules.md`. Its `guardFetch` / `wrapAnthropic` give a streamed request (`stream: true`) the check only: the
streamed usage is not counted (no SSE parsing in JS), and the request's subagent slot is released when the stream
ends, fails, is cancelled or aborted.
