# Conversation simulation

`agentqila eval simulate` plays a scripted user against one of YOUR OWN routes for several turns, then scores the
conversation with the four conversational metrics: `knowledge_retention`, `role_adherence`, `conversation_completeness`
and `conversation_relevancy`. The turn cap, goal bookkeeping and stop rule are Rust (`cc-observe` `eval::simulate`, ops
`sim_next` and `sim_check`); Python only moves text.

## Scenario

```json
{"scenario_id": "refund-01", "persona": "...", "role": "a polite customer support agent",
 "goals": ["state the order number", "get a refund confirmed"], "max_turns": 6}
```

`max_turns` is clamped to 30. The run stops when every goal is met, when the user-side model says stop, or at the cap.
The stop reason is in the result.

## Replay (offline, free)

```bash
agentqila eval simulate --scenario refund_scenario.json --route main --replay refund_replay.json --judge stub
```

A recording lists the user-side model's output and the route's reply for each turn. Replay opens no socket and is
byte-identical run to run. It never claims a measurement. In code, passing a `send` to `eval_simulate.run` checks each
route reply against the recording and stops with `replay_divergence` when one differs.

## Live (paid)

```bash
agentqila eval simulate --scenario refund_scenario.json --route main --model MODEL --max-cost-usd 1 \
  --price-in 3 --price-out 15 --key-env MY_KEY_VAR --record recording.json --report-json simulation.json
```

Live runs reuse the red-team gateway and its cost guard: an explicit `--max-cost-usd`, prices above zero, the route
must be an id from your own upstream table (never a URL), and it refuses under CI or a test runner. One ceiling covers
the user-side and route calls; the run stops `capped` before passing it. The key is read by variable NAME only.
`--record` writes a recording you can replay later.

The simulated user's turns are sent through the route under test, so they meet that route's guard, compression and
budget and are billed and traced as its traffic. For that reason a route that sets a registry `prompt` is refused
(`route_has_prompt`): the "user" would answer as the agent. When the guard or proxy refuses a turn with a 4xx answer
the conversation ends (`route_refused`, or `user_side_refused`), the turns already played are kept, and the result is
never `measured`. A separate user-side route (or a direct judge endpoint) for the simulated user is future work.

## Scoring and gate

`--metrics` picks from the four metrics (default all; anything else exits 2, `unknown_metric`). Scoring uses the
shared eval runner and the usual judge flags; the report has the `eval run` shape, so `--fail-under`,
`--metric-threshold` and `--report-json` work and the file can be a baseline for `eval gate`.
Exit codes: 0 pass, 1 a metric under its threshold, 2 bad input, 3 capped.

## What "measured" means

A conversation is reported `measured` only for a live run in which every call carries a provider receipt id.
Replay, an injected client and capped runs say `no claim`.
