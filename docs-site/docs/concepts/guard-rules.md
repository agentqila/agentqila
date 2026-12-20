# Guard rules

A guard rule says "when this happens, do that" about your LLM traffic: warn when a session gets expensive, move long
sessions to a cheaper model, stop a tool loop, pace subagents, notify a channel.

One Rust engine evaluates the rules everywhere they run, so the same rule gives the same outcome in each place:

| Where | How you set rules |
|---|---|
| The proxy (Claude Code and other clients) | The **Guard** page in the dashboard, or `"rules"` and `"rule_channels"` in `cc.config.json` |
| Python applications | `ContextInterceptor(rules=[...])` |
| Node applications and edge workers | The `context-compiler/rules` entry point and the WebAssembly build |

## Built-in rules

These run next to yours without any setup:

| Rule | Default |
|---|---|
| `builtin.session_usd` | warn when a session passes $20 |
| `builtin.subagent_usd` | warn at $5 |
| `builtin.day_usd` | warn at $100 |
| `builtin.session_turns` | warn at 200 turns |
| `builtin.loop` | the same tool call 3 times in 10 |
| `builtin.no_progress` | 5 tool errors in a row |
| `builtin.cache_loss_usd` | a predicted prompt-cache loss of $1 or more |

Each has a `.block` variant that is off until you set a threshold.

## Behaviour to know

- **A block is explicit.** A blocked request answers HTTP 400 `invalid_request_error` with `x-should-retry: false`, so
  Claude Code stops instead of retrying.
- **Fail open.** If the guard itself errors, the request goes out unchanged and the error is reported. Only a rule's
  `block` stops a request.
- **Invalid rule sets are caught at startup**, not on a request.
- **Shadow mode.** A rule can run in `shadow` mode: it records what it would have done without acting.
- **Preview.** The Safety page can replay the last 7 days of recorded traffic through a draft rule.

The full rule format and every metric are in `docs/guard-rules.md` in the repository.
