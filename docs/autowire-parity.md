# Autowire parity: embedded vs proxy

`python/tests/test_autowire_parity_pg.py` replays the same scripted calls through the proxy (a Claude Code-style client with a workspace
token) and through autowire (the Anthropic SDK in a child process), against a real dashboard, a real proxy and a scratch Postgres database.
The only stand-in is the model provider (`scratch_stack.ScriptedProvider`, labelled; its token counts are its own estimate of the bytes it
received). The test asserts every row below, and fails when a listed difference stops being real or an unlisted one appears, so this page
cannot go stale. Three scenarios: a plain question, a large tool result (JSON rows, compressible), a tool result carrying a secret-shaped string.

## Identical (asserted)

| What | Result |
|---|---|
| Request the provider received, plain question | the same JSON |
| Request the provider received, large tool result | the same JSON: the same compression decision (12,908 bytes forwarded for a body that is larger before compression) |
| Run rows, plain and large-tool scenarios | the same `model`, `requests`, `input_tokens`, `output_tokens`, cache tokens, `cost_usd`, `errors`, `cache_misses`, billed/unpriced counts, `privacy_mode`, `retries`, `blocked`, `warned` |
| Per-application usage (requests, cost of the matching scenarios) | the same; both applications record 3 requests |
| Which guard fires on the secret-bearing call | the secret guard acts on both paths and the dashboard says so (see D1 for what it does) |

## Intentional differences

| # | Difference | Classification | Why |
|---|---|---|---|
| D1 | A secret-shaped string in a tool result: the proxy **warns and forwards**, the embedded runtime **blocks** it (the model receives `[BLOCKED by guardrail 'secrets/detected']`). Run rows: proxy `warned=1`, embedded `blocked=1`; the two requests therefore cost differently. | Intentional | The proxy relaxes `secrets_block` for the Anthropic provider policy because Claude Code reads files that contain secrets. The embedded bundle states the proxy's effective policy and never a looser one (`docs/embedded-sdk.md`, `docs/security.md`), and an application that owns its prompts has no such excuse. Stricter, not looser. If an application needs the relaxed behaviour it should use the proxy path. |
| D2 | `client` is `claude_code` (proxy) vs `embedded_sdk` (embedded); `path` is `proxy` vs `embedded`; `origin` is `unknown` vs `script`. | Intentional | Labels of how the run arrived. The agent registry's `source` marker (`proxied`, `embedded`, `both`) is built on `path`. |
| D3 | Embedded uploads **metadata only**: no prompt or response content, so no content views, no `title`, no `origin_reason` classification, no `total_tool_calls` (the proxy reads tool_use/tool_result pairs from the request history). | Closable elsewhere (`feat/embedded-parity`) | The embedded privacy contract. Capture under the same privacy modes as the proxy is being built on `feat/embedded-parity`; not duplicated here. |
| D4 | Timing fields (`started_at`, `ended_at`, `duration_s`, `family_ended_at`, latency) differ. | Intentional | Different clocks and what each side times (the proxy times the whole relay). |
| D5 | Without `X-CC-Agent`, the registry lists a proxied client (`claude_code`) as soon as its runs are read, as an identity created by `proxy-observed`; embedded agents appear after an admin registers them from the application's discovered agents. | Closable in proxy (closed by PG1 when `X-CC-Agent` is sent) | The existing discovery flow (agents seen in runs, registered by an admin). `aq demo` runs that registration step. |
| D6 | The run's trust labels: `ingest_trust` is empty on the proxy and `signed` on an embedded upload, and the per-figure `trust` blocks differ with it. | Intentional | The proxy reads usage from the provider's own reply (`proxy_observed`); an embedded run reports its figures with a signed upload, so the label says who vouches for them. |

## Listed gaps

| # | Gap | Status |
|---|---|---|
| PG1 | A proxied request could not say which agent made it, so every Claude Code run was agent `claude_code`. | **Closed.** `X-CC-Agent: <id>` with an application token: a registered id is recorded under that name (the same name autowire records; registry `source` becomes `both`), an unregistered id becomes a pending proposal and the run keeps the client label (`docs/autowire.md`). Asserted by `test_a_named_agent_is_recorded_under_the_same_name_on_both_paths`. |
| G5 | The Gemini wire API is refused by the proxy (P1); embedded governs it. | **Open** (a provider adaptor, needs its own spec). Gemini users use the embedded path meanwhile. |
| G1 | `compression_tokens_saved` / `compression_usd_saved` were 0 for embedded runs although the embedded runtime compressed the same bytes. | **Closed for Python** (re-tested on a real scratch stack after `feat/embedded-parity` merged): the Python embedded run rows carry the same savings as the proxy's for the same request, and the parity test asserts it (`MUST_MATCH`). **Node SDK: deferred, not verified.** `sdk/nodejs/embedded.js` already passes the compressor's stats to the same Rust call (`noteCompression`, commit `35eeaf008`), but the prebuilt `sdk/nodejs/native/cc_rules.win32-x64.node` predates that binding and the Node path has no parity test, so Node rows may still show 0 until the native module is rebuilt and checked (owner direction 2026-11-22: no Node work now). |
| G2 | `provider` was empty on embedded run rows, and `turns` differed (the embedded record took the history's prompt count; the proxy counts turns started). | **Closed.** Both are equal on both paths and asserted (`turns` is in `MUST_MATCH`, and `test_turns_equal_the_proxys_for_the_same_multi_call_conversation` runs a 5-call, 2-prompt tool loop through both). Rust (`cc-embed` `agents.rs`) counts a turn exactly where the proxy's tracker does (`cc_runs::tracker` `new_turn`): a request of a main (tool-bearing) conversation whose last message is a conversation prompt (human or agent_message) that is not the previous turn's prompt resent unchanged; a sub-agent's first request is its one turn. It reads the request's message list in memory (Anthropic messages, OpenAI chat, Responses `input`), keeps only a length and a hash, and uploads a plain integer in the allow-listed `agent` record (`turns`); the server keeps the greatest. Residual: a request with no `tools` starts no turn on either path, so a bare SDK call's run shows 0 turns on both; a process that restarts mid-run counts from the requests it sees (the proxy can seed from its stored rows; an embedded host holds no history). Streaming does not matter (the count is taken from the request). |
| G3 | After start-up a control plane outage was fail-closed for the embedded runtime (`policy_unavailable`), with no way to choose. | **Closed as a decision, not a bug**: `CC_AUTOWIRE_ON_OUTAGE=allow|block` (docs/autowire.md). `block` is the original guarantee; `allow` sends model calls ungoverned and counts them as degraded until the control plane answers; the default is `allow` for a loopback `CC_URL` and `block` otherwise. Tool checks and definite refusals always block. Tested against the fake control plane (`test_embedded_outage.py`) and a real stack (`test_autowire_robust_pg.py`, both modes, with recovery). |
| G4 | Real-provider behaviour (`aq demo --live`, streaming, Responses API through autowire) was not exercised. | **Partly closed**: streaming (Anthropic messages, OpenAI chat, OpenAI Responses), the Responses API, async clients, threads, spawned worker processes and a Codex-style Responses call through the proxy are exercised against the scripted provider on a real stack (`test_autowire_robust_pg.py`). **Still open**: a real provider (`aq demo --live`, Codex CLI itself, Claude Code itself) needs a key and spend and was not run. |

## The three known acceptance gaps (docs/handoff/embedded-auto-instrumentation-acceptance.md)

Reproduced on a real scratch stack, driving the framework bench (`demo.framework_bench.run`, embedded mode, scripted provider):

| Gap | Result here | Status |
|---|---|---|
| Two simultaneous AutoGen runs lose exec rows (sent 136, stored 107) | **Not reproducible.** 2 and 6 simultaneous runs, with and without 2-12 s injected control-plane latency: 136 sent, 136 stored every time, `records_dropped` 0. With latency longer than the close bound the loss is now counted (`records_dropped=1`, `errors.close_unsent=1`, `close.timed_out=true`) and the record still landed. | Fixed earlier by commit `6ac0cd676` (in-flight row accounting, bounded drain); covered by `python/tests/test_embedded_close_flush.py` (7 tests). The "OPEN" section of the handoff document predates the fix and is stale. |
| CrewAI node-count mismatch (57-59 `model_call` nodes against 24-26) | **Not reproducible.** 26 `model_call` nodes for 26 provider calls, all priced; sent 188 = stored 188. | The extra nodes were CrewAI's `get_input_tokens_count` requests counted as model calls; fixed by commit `58ce1a46`, test `test_a_crew_with_a_tool_and_a_retry_has_one_model_call_per_billed_request_and_no_token_count_nodes`. Not run: the `repeated_rejection` scenario. |
| LlamaIndex tool failure invisible (3 scenarios) | **Reproduced**, and not fixable inside the adapter. Without the predicate, `resilience` shows 13 succeeded / 0 failed tool nodes, `permanent_outage` 6 / 0; with `tool_result_failed=...` 12 / 1 and 4 / 2. | A tool that returns an error value (not raising) carries no framework signal; deciding it needs content inspection, which the adapter deliberately never does. The opt-in is `govern_tools(..., tool_result_failed=predicate)`; the bench adapter already passes one. Covered by `test_a_failure_returned_as_a_value_is_succeeded_without_a_predicate_and_failed_explicit_with_one`. |

## Verification: Converse, Gemini and Cohere compression

Compression of Bedrock Converse, Gemini generate and Cohere v2 chat bodies is verified against fixtures only (`python/tests/bedrock_fake.py`, `python/tests/fixtures/bedrock_corpus.json`, the Rust JSON fixtures, and the fake provider transports in the Gemini and Cohere tests). No real AWS, Google or Cohere call was made. The first live call should be checked on its trace for a compression step and an unchanged `toolUseId` (Converse) / `tool_call_id` (Cohere) / function-response `id` (Gemini) set.
