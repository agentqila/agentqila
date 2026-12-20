# Embedded vs proxy: what the dashboard shows for each (audit, 2026-11-21)

Branch `feat/embedded-parity`. Requirement from the owner: embedded users get the same quality of information as proxy
users; nothing mocked, nothing invented.

## How this was checked

* **Verified** = run on a scratch stack: Postgres 16 container `cc-test-parity` (database `cc_test_parity_*`, port 55731,
  removed at the end), the real proxy handler (`proxy/cc_proxy.py` over a fake upstream, `PostgresSink` + `TraceWriter`) and
  the real embedded `Runtime` against the real dashboard `runtime_api` routes, the same two-call workload with one
  JSON tool result (60 rows) in both. The probe is `python/tests/_probe_parity.py` (not collected; `PARITY_OUT` takes the
  dumps). Each `Database.query_run_*` the run tabs call was run on both and the stored tables were counted.
* **Code** = read in `dashboard/src`, `python/context_compiler`, `crates/cc-embed`, not run.
* Aggregate pages were audited from code and from the tables they read; no browser session, no screenshots (none taken).
* Not verified: anything marked *unverified*.

## Evidence: what each path stored (same workload; "before" = branch base 31f40b2bd)

| Stored | Proxy | Embedded before | Embedded now |
|---|---|---|---|
| `cc_trace_steps` rows per call | 22 | 15 (no compression rows) | 15 + 6 compression stage rows when the host compresses (42 stored for 2 calls vs 44) |
| step `decision` text | yes | empty | empty (counts in `detail.facts`; not text, by design) |
| step `duration_ms` | measured | 0 | measured per stage by the runtime |
| step `tokens_before/after` | compression stages | 0 | compression stages (json_toon 1186 -> 1081 in both) |
| step `detail` (stages, timing, usd_saved) | yes | `{}` | `{"source":"embedded","facts":{...}}` |
| `cc_runs.compression_tokens_saved` / `usd_saved` | 210 / 6.5e-05 | 0 / 0 | 210 / priced at the request's blended input price |
| `cc_runs.provider` | `anthropic` | empty | from the usage `family` |
| `cc_runs.started_at/ended_at` | request times | both = upload time | the calls' own times (clock sanity-checked) |
| `cc_context_manifest` (context pieces) | 2 | none | none |
| `cc_flight_events` | 2 | none | none |
| `cc_content` (prompt/reply text) | when the workspace/profile allow | never | when policy allows (opt-in, new) |
| `cc_exec_events` (workflow/agent/tool/approval tree) | none | yes (auto-instrumented frameworks) | yes |
| `cc_llm_usage`, `cc_runs` totals, cost | yes | yes | yes |

## Table: surface x proxy x embedded x gap x cause x fix

Cause codes: **privacy** = by design/privacy; **not uploaded** = the data exists in the host but was not sent;
**UI hides** = stored but not shown; **bug**; **n/a** = the concept does not exist for that path.

### Run page tabs

| Surface | Proxy | Embedded (now) | Gap | Cause | Fix / status |
|---|---|---|---|---|---|
| Source marker | `path` badge `Proxy` | `path` badge `Embedded SDK`; `hybrid` when both served the run | none; the badge existed, but nothing said what the path lacks | UI | Every tab now has `RunSourceNotice` listing only what THIS run lacks and why (`run_source` on `GET /api/runs/{id}`). Built. Verified by pure + route tests, not in a browser |
| Overview | cost, tokens, cache, status, savings | same cost/tokens/cache; savings now from `compression_tokens_saved` | savings were 0 before; structure not shown | not uploaded / UI | Savings built (verified: 210 tokens both). Execution structure card + header line built from `execution_summary` (the API sent it, no page read it) |
| Turns | per turn cost and prompts | per turn cost/requests; turn count right | prompt preview text absent | privacy | by default; with content capture on, the Trace tab shows the newest message and the reply. The turn *prompt preview* (`cc_spans.metadata.prompt`) is a proxy span field: not carried |
| Context | pieces, strategies, fill, waste | strategies list now backed by step rows; model-input series from usage | no piece list (no `cc_context_manifest`), no waste/duplicate findings | not uploaded | Partly built (stages). Context manifest upload NOT built: it needs keyed fingerprints of pieces; follow-up, stated in the notice |
| Trace | per-request step list with decisions, timings | step list with component/action/duration/tokens/facts | no decision sentences; no `timing` marks (TTFT) | not uploaded / by design | Durations and facts built; decision text stays counts-only (a free-text field would break the content-free rule). TTFT not measured: the runtime sees the whole reply, not the first byte |
| Spans | tool/agent spans from the client's hooks | none | no `cc_spans` | n/a | Embedded has no coding-agent hook stream. The structure tree (`cc_exec_events`) is the embedded equivalent and is shown on Overview and the Execution tree |
| Timeline | tool calls and requests by turn | requests by turn; no tool spans | no tool rows unless auto-instrumented | n/a | Execution tree covers instrumented frameworks |
| Quality | prompt scores (clarity, cost/cache, compressibility), ask-first | `cost_cache` and `compressibility` scores | `clarity` | privacy / by design | `clarity` is an LLM judge on the text: refused by ingest on purpose (AP25) |
| Advisor | findings (cache misses, slow tools, waste) | findings from usage and steps; blended price differs by model | tool-run and waste findings need spans/pieces | n/a / not uploaded | Same cause as Context/Spans; the notice says so |
| Heat | heat map over requests/turns | cost and savings heat from stored rows | per-piece heat | not uploaded | with the Context manifest follow-up |
| Agents | handoffs, transcript report | run tree via `run_begin` parent + `agent` rows | transcript report | privacy | by design |
| Warnings | guard/safety warnings with reasons | warned/blocked counts from step actions and `cc_guard_events` | reason sentences blank | privacy | counts + rule ids; sentences are free text |
| Debug | debug logs | none | n/a | by design | debug capture is a proxy file feature |

### Aggregate and cross-run surfaces

| Surface | Proxy | Embedded | Gap | Cause | Fix / status |
|---|---|---|---|---|---|
| Overview (aggregate) | path split card (`PathSplit`), cost, savings | counted under `Embedded SDK` | savings 0 before | not uploaded | fixed with compression totals |
| Runs list | path badge, filters | same | none | | |
| Compare runs | cost, tokens, stages, application | same; stage rows empty before | no structure or source rows | UI | Built: `structure` and `sources` blocks and a plain note when one side lacks a surface because of its source. Embedded is better here (workflow/agent/tool/approval tree) |
| Cost | `cc_llm_usage` priced | same (server prices the counts) | none (verified: same rows, same pricing path) | | |
| Quality / Judges | judges read stored traces | judges see no text unless content is captured | judge input | privacy | content capture is the opt-in route; judges do not yet read `cc_embedded_content`. Not built |
| Applications / agent registry | proxy-served apps | embedded-first: heartbeats, use list, evaluation | none; embedded is richer | | |
| Control tower / Sources | proxy status, reachability | `embedded` source: hosts, SDK versions, last upload | none | | |
| Pipeline graph (run/session/agent) | stage counts per component from `cc_trace_steps` | the same query now finds stage rows with tokens | session graph stages depend on step `detail.stages` (proxy only) | not uploaded | per-component counts work; sub-stage breakdown (`detail.stages`) not carried |
| Incidents | guard events, runaway stops | `cc_guard_events` from `event` records | none found | | unverified in a browser |
| Guard/safety decisions, tool verdicts, budgets | steps + `cc_tool_decisions` + events | `step`, `tool_decision`, `event`, `outcomes` | none found for decisions; cache facts: `usage` carries cache read/write tokens | | verified for steps and usage |
| Latency / TTFT | `timing` marks on the forward step | forward step duration (whole reply) | no TTFT/stream split | by design | the runtime does not see the first byte |
| Model / provider | both | provider was blank | bug | fixed | |
| Retries | `cc_runs.retries` | exec tree retry nodes | no per-call retry count on `cc_runs` | not uploaded | unchanged |

### Gaps from the acceptance document (`docs/handoff/embedded-auto-instrumentation-acceptance.md`)

| Gap | Status |
|---|---|
| Concurrent AutoGen row loss | Not reproduced (136/136 stored) in the acceptance re-run; cause never proven. Not re-tested here: AutoGen is not installed in this venv. Unverified |
| CrewAI node-count mismatch | Fixed on the acceptance branch (token-count requests are control traffic): 26/26. Not re-run here (CrewAI not installed). Unverified |
| LlamaIndex tool failure invisible | Framework limit: a failure returned as a value has no hook. The documented `tool_result_failed` predicate is the supported path. Left as is, by design |
| Rejection outcome only LangGraph | Built: `Runtime.exec_outcome("rejected")` works for every framework (records on the execution in scope, or `exec_id`); the LangGraph helper stays. Tested with the embedded exec suite |

## What was built (commits on `feat/embedded-parity`)

1. Per-stage compression facts in Rust (`cc-compiler` `compress_body.stages`, ported from `trace_content`) recorded by the
   runtime as steps with measured stage time, tokens before/after and numeric-only `facts`; ingest allow-lists `facts`
   (ids -> counts only, 32 entries); the server writes them, the run row's savings and priced USD, the calls' own start/end
   and the provider. (`b8d1c954a`, `35eeaf008`)
2. `run_source` on the run detail and the notices, structure card/line, compare structure and source rows; bundle rebuilt.
   (`13f7da4a4`, `a2b65a19c`)
3. Opt-in embedded content capture per `docs/superpowers/specs/2026-11-21-embedded-content-capture.md`: bundle policy,
   server-proven policy at ingest, Rust-side redaction before upload, secret re-scan and size cap at ingest, storage through
   the proxy's privacy-mode functions, run-page content states. Default off at every layer. (`35942d0bd`..`4093dc292`)
4. `Runtime.exec_outcome` for every framework.

## Still different by design

* No decision sentences, only counts and enums (the upload is content-free by rule).
* No `clarity` score, no judge input without content capture.
* Content, when captured: only the newest message and the whole non-streamed reply; redacted, never vault-tokenized, never
  restorable; encrypted by the control plane after TLS.
* No coding-agent spans, no first-byte timing.

## Not built / unverified

* `cc_context_manifest` and `cc_flight_events` equivalents (Context pieces, Heat per piece, waste findings, flight recorder).
* Dedup stage and per-piece packets; `detail.stages` sub-stages in the pipeline graph.
* Streamed-reply content, system prompt and history capture; judges reading captured content.
* Node SDK compiled binding and its tests were not run; Node gets capture and stage notes only through the rebuilt native
  module.
* AutoGen / CrewAI / LlamaIndex live re-runs (frameworks not installed here).
* No browser check or screenshots of the new notices and cards; they were tested through pure-function, vitest and route
  tests and the production bundle build.
