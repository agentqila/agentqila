# Sandbox end-to-end harness

This harness tests proxy and dashboard changes against **real processes and a real Postgres** without touching
the live stack (proxy 8760, dashboard 8741, Postgres 5432). Use it for deploy-gated work, meaning a proxy change
that needs a restart: run the scenarios here first, and only then restart the live proxy.

One run does the following:

1. Starts a throwaway `postgres:16-alpine` container `cc-sandbox-e2e-<tag>` on `127.0.0.1:55440`, with database
   `cc_test_e2e` and a random password. The container is removed on exit, on error and on Ctrl-C.
2. Starts a **fake upstream** inside the harness process on `127.0.0.1:8795`. It speaks Anthropic Messages (SSE
   and JSON) and OpenAI Responses (SSE and JSON), sends scripted replies and records every request it gets.
3. Starts the **proxy** of the worktree under test (`proxy/cc_proxy.py`) on `127.0.0.1:8790`.
4. Creates a one-time admin password in the sandbox HOME (`--reset-admin-password`), starts the **dashboard** of
   that worktree on `127.0.0.1:8791` and signs in as admin.
5. Runs scenarios. Each one sends scripted client requests through the proxy, then checks the sandbox DB and the
   dashboard API.

## Running it

From the harness worktree root (the folder that contains `scripts/`):

```
C:/contextcompiler/.venv/Scripts/python.exe -m scripts.sandbox_e2e --worktree C:/cc-wt-recording smoke tools
C:/contextcompiler/.venv/Scripts/python.exe -m scripts.sandbox_e2e --worktree C:/cc-wt-recording all
C:/contextcompiler/.venv/Scripts/python.exe -m scripts.sandbox_e2e --list
```

The command works the same in PowerShell and in Git Bash.

Options:

- `--worktree PATH`: the worktree under test. The default is the harness worktree.
- `--python EXE`: the interpreter for the proxy and the dashboard. The default is `$CC_SANDBOX_PYTHON`, then
  `C:/contextcompiler/.venv/Scripts/python.exe`, then `C:/Python312/python.exe`. The harness only *runs* this
  venv. With `PYTHONPATH` set, the worktree's own `python/` is imported, and preflight checks that
  `context_compiler` and `_core` really come from the worktree under test.
- `--pg-port`, `--upstream-port`, `--proxy-port`, `--dashboard-port`: change these to run two sandboxes at once.
- `--store-content`: sets `CC_PROXY_STORE_CONTENT=1`.
- `--keep-temp`: keeps the run dir (`%TEMP%/cc-sandbox-e2e-<tag>`, with `proxy.log`, `dashboard.log` and the
  sandbox HOME) so you can debug. The container is still removed.

Exit codes:

| Code | Meaning |
|---|---|
| 0 | all passed |
| 1 | a check failed |
| 2 | unknown scenario |
| 3 | refused as unsafe |
| 4 | the sandbox failed to start |

pytest (run from the harness worktree root):

```
CC_SANDBOX_E2E=1 CC_SANDBOX_WORKTREE=C:/cc-wt-recording python -m pytest python/tests/test_sandbox_e2e.py -c python/pyproject.toml --noconftest
```

The scenario tests are marked `sandbox_e2e` and `slow`. They are skipped unless `CC_SANDBOX_E2E=1` is set and
Docker is up. The safety tests in the same file always run.

Use `--noconftest` only when the harness worktree itself has no built `_core`, because `tests/conftest.py`
imports it. With a built worktree, a plain `pytest tests/test_sandbox_e2e.py` from `python/` works.

### The worktree under test needs a built `_core`

The harness refuses a worktree that has no `python/context_compiler/_core*.pyd`. Run `python dev_build_core.py`
in that worktree first. On a worktree that already has a build (for example `C:/cc-wt-recording`), it runs as-is,
read-only. The harness never writes into the worktree under test.

### Requirements

- Docker, with the `postgres:16-alpine` image (it is pulled on first use).
- The proxy and dashboard interpreter needs `psycopg`, `httpx`, `uvicorn` and `fastapi`. Preflight names any
  missing package and gives the pip command to install it.

## Safety: what the harness refuses and guarantees

The harness refuses to start (exit 3) in these cases:

- Any configured port is a live-stack port: 8741, 8760, 5432, 6379, 6333, 3002, 9099 or 11435.
- Two ports are the same.
- The DSN host, port or database is not `127.0.0.1:<pg_port>/cc_test_e2e`. This is checked again before every
  process start and every DB connection.
- The worktree is `C:/contextcompiler`.
- The worktree has a `cc.config.json`. Both the proxy and the dashboard read it, so it could point them at live
  services.
- A sandbox port is already busy.

It also guarantees the following:

- **Allow-list child environment.** The proxy and dashboard environment is built from an allow-list
  (`config.child_env`). Nothing else is inherited, so tokens, DSNs, base URLs or `DOCKER_HOST` never reach a
  child. The allowed parts are:
  - OS plumbing: `SYSTEMROOT`, `WINDIR`, `PATH`, `TEMP`/`TMP`, `COMSPEC`, `PATHEXT`, `NUMBER_OF_PROCESSORS`,
    `PROCESSOR_ARCHITECTURE`, `SYSTEMDRIVE`;
  - `HOME`/`USERPROFILE`/`APPDATA`/`LOCALAPPDATA`, redirected into the run dir;
  - the worktree's `PYTHONPATH`, `PYTHONNOUSERSITE=1` and `NO_PROXY=127.0.0.1,localhost`;
  - the sandbox values, only under names in `config.SANDBOX_ENV`. Any other name raises.

  The users file, secret key, vault and checkpoint keys therefore live in the temp dir. The children run with the
  run dir as their cwd.
- **No proxies, no secrets in logs.** Every harness HTTP call uses an `urllib` opener with `ProxyHandler({})`, so
  no user or system proxy is used. The fake upstream masks auth headers. The admin password is never printed.
- **Only its own processes are stopped.** The harness stops only the PIDs it started: a graceful CTRL_BREAK
  first, then `taskkill /T /F /PID <own pid>`.
- **Ownership-aware container cleanup.** Containers carry the labels `cc-sandbox-e2e=1` and
  `cc-sandbox-owner-pid=<harness pid>`. Each run dir (`%TEMP%/<container name>`) holds `owner.json` with the
  harness PID and its process creation time. At startup, a container is removed only when all of these hold:
  - its name starts exactly with `cc-sandbox-e2e-` (so `foo-cc-sandbox-e2e-x` never matches);
  - it has the label;
  - its owner is dead (same PID *and* creation time), or its `owner.json` is gone.

  A second sandbox started with other `--*-port` values therefore never removes the first one's Postgres. Both
  were run side by side to confirm this.
- **Hard-kill recovery.** Two layers cover a harness that is killed outright:
  - The children run in a Windows Job Object with KILL_ON_JOB_CLOSE, set up via ctypes on a best-effort basis.
    The start line shows `job: True` when it worked. When the harness is killed (`taskkill /F`, Task Manager),
    Windows kills the proxy and dashboard. This was confirmed live.
  - If the job could not be used, the next run handles it. `pids.json` in each run dir records every child: PID,
    creation time, the command line (which contains `--cc-sandbox-run=<run dir>`) and cwd. At startup, for every
    `cc-sandbox-e2e-*` run dir whose owner is dead, a listed process is killed (`taskkill /T /F`) only if it is
    alive *and* its creation time, command line and cwd match the record. The cwd check is skipped when it can't
    be read; without psutil, process identity comes from CIM. After that the run dir is deleted, and the leftover
    container goes by the rule above.
- `--keep-temp` dirs lose their `owner.json` at exit, so the next run deletes them.

## Environment the proxy gets

| Variable | Value |
|---|---|
| `CC_UPSTREAM` | `http://127.0.0.1:8795` (the fake) |
| `CC_PROXY_DSN` | sandbox DSN (takes priority over `cc.config.json` `metrics_dsn`) |
| `CC_PROXY_HOST` / `CC_PROXY_PORT` | `127.0.0.1` / `8790` |
| `CC_DASHBOARD_URL` | `http://127.0.0.1:8791` |
| `CC_INSTALL_MODE` | `local` |
| `CC_PROXY_STORE_CONTENT` | `0` (or `1` with `--store-content`) |
| `CC_PROXY_PROMPT_SCORING` | `0` |
| `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` | fake values |

The dashboard gets `CC_METRICS_DSN` (the sandbox DSN), `CC_PROXY_URL`, `CC_DASHBOARD_HOST` and
`CC_DASHBOARD_PORT`, plus `--host` and `--port`.

## Shipped scenarios

| Scenario | What it shows |
|---|---|
| `smoke` | A streamed Claude Code call is relayed. The session's `cc_runs` row has client `claude_code`, exactly 1 request and exactly the call's tokens. The run has its own `cc_llm_usage` row. `/api/runs`, `/api/runs/{id}` and the run-scoped `/api/llm-usage?run=` (totals exactly 1 request, 321/17 tokens) see it. `/api/clients` is checked when the route exists, otherwise skipped. |
| `tools` | A Bash and a TodoWrite `tool_use` (todos with mixed statuses), then their `tool_result`s. The tool_result is echoed upstream, and a `kind='tool'` span is recorded for each tool in this run with start and end times. The client waits `TOOL_GAP_S` (0.6 s) between the reply and the results. The span opens when the tool_use is seen and closes when the result arrives, so the Bash span must last **at least `TOOL_GAP_S`**. `command_head` starts with `git` when `cc_spans.command_head` exists, otherwise the check is skipped with a reason. The run timeline answers. |
| `subagent` | A Task `tool_use` (with `subagent_type: Explore`), then the subagent's request. The result is one root run and one child run with `parent_run_id` set to the root and `tool_use_id` set to the Task id. `agent_type` / `subagent_type` is checked if the column exists. The dashboard shows the link. |
| `codex` | A rich Responses stream (reasoning summary deltas, `update_plan` and `shell` `function_call`s with argument deltas, `shell_call`, message with content parts), sent with the Codex User-Agent. All event kinds reach the client. This scenario's request has exactly one usage row (777/44, harness `codex`), and the run it names has client `codex` and 1 request. |
| `upstream_error` | 429 (with Retry-After) and 500, streamed and not, on Messages and Responses. Status, body and Retry-After reach the client unchanged. The session run's `forward` steps are exactly `[warned 429, warned 500, warned 429, passed 200]` in order. The Codex 500 is a warned forward step of a Codex request in this scenario's time window. The run has exactly one usage row (the successful call), and the proxy keeps serving. |
| `thinking_timing` | A streamed reply with a thinking block (3 deltas 0.4 s apart), a text block and a tool_use, then the same reply non-streamed. The streamed call's `cc_llm_usage` row has `output_timing_basis='measured'` with `thinking_ms` 700..1200 (below `latency_ms`; time to first token not included), and `answer_ms` and `tool_request_ms` in range. `/api/llm-usage/calls` reports basis `measured` for it. The non-streamed call's four timing columns are NULL, and the dashboard shows it as estimated (or none). |
| `cache_ttl` | `cache_read` plus `cache_creation` split into 5m and 1h. The checks cover `cache_read_tokens`, `cache_write_tokens` and `cache_write_1h_tokens` per call (streamed and not), the run's totals, and the cache-health endpoint. |

User-Agents: `claude-cli/2.0.14 (external, cli)` maps to profile `claude_code`, and
`codex_cli_rs/0.46.0 (...) codex` on `/v1/responses` maps to `codex` (see docs/client-profiles.md).

## Adding a scenario

Create `scripts/sandbox_e2e/scenarios/<name>.py`. Discovery is automatic: any module with `NAME` and `run` is
picked up, and modules whose names start with `_` are ignored.

```python
NAME = "thinking_timing"
DESCRIPTION = "one line for --list"

def run(ctx):
    from ..harness import CLAUDE_TOOLS
    c = ctx.claude()                       # or ctx.codex(); pass session_id= to share a session
    ctx.fake.enqueue("messages", {         # FIFO per kind: "messages" | "responses"
        "blocks": [{"type": "thinking", "thinking": "hmm", "delay": 0.2, "chunk_delay": 0.3},
                   {"type": "text", "text": "answer", "delay": 0.1}],
        "usage": {"input_tokens": 901, "output_tokens": 20}})
    r = c.messages([{"role": "user", "content": "go"}], tools=CLAUDE_TOOLS)   # stream=True by default
    ctx.eq("relayed", r.status, 200)
    if not ctx.has_column("cc_llm_usage", "thinking_ms"):
        ctx.skip("thinking timing columns not in this worktree")  # whole scenario -> SKIP
    rows = ctx.expect_rows("usage row", "SELECT * FROM cc_llm_usage WHERE input_tokens=901")  # polls (async)
    ctx.ge("thinking took >= 0.8s", rows[0]["thinking_ms"], 800)
    ctx.expect_dash("dashboard shows it", "/api/llm-usage?hours=1", lambda b: "thinking" in str(b))
    ctx.proxy_alive()
```

### What `ctx` offers

**Requests and the fake upstream**

- `ctx.claude()` and `ctx.codex()` return clients.
  - `.messages(msgs, stream=, tools=, system=, model=, extra_headers=)` sends a Claude Code request. It carries
    the session header, `metadata.user_id`, the Claude Code User-Agent and a fake key.
  - `.responses(items, stream=, tools=)` sends a Codex request.
  - Both return a `Reply` with `.status`, `.headers`, `.text`, `.json()` and `.sse_events()`.
  - **Client hardening hooks.** `slow_body=(chunks, interval)` trickles the body; adding `slow_headers=True`
    trickles the header lines too (slowloris before auth). `disconnect_after=n` reads n response bytes, then
    resets the connection. With any of these the call goes through `harness.raw_request` and returns
    `{"status", "raw", "error", "elapsed"}` instead of a `Reply`.
- `ctx.fake.enqueue(kind, *replies)` scripts the upstream's replies. The reply shape is documented in
  `fake_upstream.py`: blocks of type text, thinking, tool_use, message, reasoning, function_call, shell_call;
  per-block `delay` and `chunk_delay`; `usage`; `status` and `retry_after`.
- **Upstream hardening hooks** (keys on a reply):

  | Key | Effect |
  |---|---|
  | `hold_headers: s` | sleep before the status line |
  | `stall: "headers"` / `"stream"` | block before the status line, or after the first event, until `ctx.fake.release()` or `POST <fake>/__release`; `ctx.fake.stalled` is an Event you can wait on |
  | `truncate_after: n` | TCP reset after n stream events, so there is never a `message_stop` / `response.completed` |
  | `abort: True` | reset before any byte |
  | `stream_error: True` | a mid-stream `event: error` (`overloaded_error`) after the first block |
  | `body` + `content_type` | a raw error body, for example an HTML or text 502 with an exception trace |
  | `chunked: True` | `Transfer-Encoding: chunked` stream framing |

  Also: a `"chat"` kind (`/v1/chat/completions`, streamed with `finish_reason`, the include_usage chunk and
  `[DONE]`; client `c.chat(msgs, model=)`); a per-block `chunks` count (how many deltas a text is split into);
  every request record carries `peer_closed` (when a write failed because the proxy closed the upstream) and
  `ended`; `ctx.fake.refuse_connections()` / `resume_connections()` close and reopen the listening port (an
  unreachable upstream); `ctx.fake.rearm()` lets the next `stall` block again after `release()`.
- **More client hooks.** `raw=True` (any client call) reads a reply up to the close without raising on a torn
  stream; `Reply.from_raw(out)` parses it (de-chunked). `disconnect_after_events=n` resets after n SSE events.
  A trickled body watches the socket and stops sending when the proxy answers early; the dict also has
  `first_byte`, `body_sent` and `t_end`.
- `ctx.proxy_env({...})` restarts our own proxy with extra limits (names in `config.PROXY_LIMIT_ENV`, numeric
  values only) when they differ from the running ones. The names are **planned** by the proxy-hardening plan (D4):
  `CC_UPSTREAM_CONNECT_TIMEOUT`, `CC_UPSTREAM_HEADER_TIMEOUT`, `CC_UPSTREAM_IDLE_TIMEOUT`, `CC_UPSTREAM_DEADLINE`,
  `CC_PROXY_BODY_READ_TIMEOUT`, `CC_PROXY_MAX_BODY`, `CC_PROXY_MAX_INFLIGHT`; a proxy that does not read one yet
  ignores it. `ctx.proxy_status()` returns `/__cc_status` JSON; `ctx.in_thread(fn, timeout)` runs a call that may
  hang, and `ctx.join_late()` collects it after the scenario unblocked it.
- **The streams are deliberately rich**, to catch proxy parsing bugs:
  - Anthropic `message_delta.usage` repeats `input_tokens` and the cache counts, like the live API (cumulative,
    so a proxy that adds them to `message_start` double-counts).
  - Responses streams carry `response.in_progress`, `content_part.added/done`, `output_text.done`,
    `function_call_arguments.delta` and the reasoning summary part/delta/done events.
- `ctx.fake.requests_for(kind)` lists what the upstream got (path, masked headers, body, time).

**Database**

- `ctx.sql(q, params)` returns rows as dicts. Before connecting it checks again that the DSN is the sandbox one.
- `ctx.has_table(t)` and `ctx.has_column(t, c)` tell you what the worktree under test has. Use them to skip a
  check cleanly when a feature is not in that worktree.
- `ctx.wait_rows(q, params, min_rows=, timeout=, where=)` polls the database, because recording is asynchronous.
- `ctx.run_steps(run_id, component=None)` returns this run's `cc_trace_steps`, joined through
  `cc_spans.span_id` to `run_id`.
- `ctx.db_t0` is the DB clock at scenario start, for time-window scoping. `ctx.nonce` is a unique string to put
  in prompts.
- `ctx.pg_down()` / `ctx.pg_up()` stop and start *the sandbox container by its own name*. The data is kept and
  the port mapping survives.

**Dashboard**

- `ctx.dash(path)` makes a GET request as the sandbox admin and returns `(status, json)`.

**Checks**

| Call | Checks |
|---|---|
| `ctx.check(name, cond, detail)` | any condition |
| `ctx.eq(name, a, b)` | `a == b` |
| `ctx.ge(name, a, min)` | `a >= min` |
| `ctx.expect_rows(name, q, ...)` | the polled query returns rows |
| `ctx.expect_dash(name, path, pred)` | the dashboard path answers 200 and `pred(json)` holds |
| `ctx.skip_check(name, reason)` | records one skipped check |
| `ctx.skip(reason)` | skips the rest of the scenario |
| `ctx.proxy_alive()` | the proxy still answers `/__cc_status` |

**Scope every assertion to the scenario's own rows.** Scenarios share one sandbox (one DB) in a run, and a
query that matches another scenario's rows passes vacuously. Scope as follows:

- **Claude Code:** `run_id = c.session_id` (a Claude run's id is its session id). Trace steps go through
  `ctx.run_steps`.
- **Codex:** these requests have no span and a run id derived from the conversation. Put `ctx.nonce` in the
  prompt, then find the request ids from `provider_policy` steps with `detail->>'client'='codex'` and
  `created_at >= ctx.db_t0`, and follow their `cc_llm_usage.request_id` / `run_id` (see `codex.py`).
- **Exact values:** assert exact counts and values (`eq`), not "at least one row".

**Make the logic testable.** Put the checks in a pure function that takes a `harness.Checks` and the rows (see
`smoke.verify_run`, `upstream_error.verify_forward_steps`, `codex.verify_codex`). Then add a mutation test in
`python/tests/test_sandbox_e2e.py` that feeds it rows which must fail: another run's rows, a doubled count, the
wrong client.

If a scenario needs a different proxy env, add a field to `SandboxConfig` and set it in `procs.proxy_env`. Never
put a live value there.

### Assertions the later proxy-touching tracks should add

- **`thinking_timing`** (thinking-block timing): script a thinking block (`delay` 0.2, `chunk_delay` 0.3, so it
  lasts about 0.9 s) followed by a text block and a tool_use, streamed. Assert:
  - the per-block timing columns or spans exist and the thinking duration is at least 800 ms and below the
    request latency (`cc_llm_usage.latency_ms`);
  - the blocks are in order (thinking ends before text starts);
  - `thinking_tokens` is greater than 0 with `output_split_basis` set;
  - the non-streamed path records no fake timing (NULL, not 0);
  - the dashboard run timeline returns the thinking segment.
- **`plan_snapshot`** (plan snapshot wiring):
  - **Claude:** a TodoWrite tool_use with mixed statuses (see `tools.TODOS`), then a second TodoWrite that
    changes one status. Assert one snapshot per TodoWrite, linked to the run and turn, with the latest snapshot
    showing the updated statuses and the counts by status matching. Repeat with `ExitPlanMode` (plan text, so a
    plan snapshot is created).
  - **Codex:** an `update_plan` function_call (see `codex.py`) gives the same snapshot shape with client `codex`.
  - **Both:** the dashboard run endpoint returns the plan, and with content storage off no plan *text* is stored
    unless the feature's design says so.
- **`time_use`**: tool spans (`tools.py`), a thinking block and text with scripted delays. Assert that the
  per-run time buckets (thinking, tools, waiting for upstream) add up to no more than the wall time and that each
  is at least its scripted delay.
- **`client_filter`**: one `smoke`-style Claude call and one `codex` call. Assert that `/api/runs?client=codex`
  (or the filter the feature adds) returns only the codex run, that `/api/clients` lists both with the right
  counts, and that the usage endpoints filter the same way.
- **Span-code move** (span recording moved into Rust or another module): rerun `tools` and `subagent` unchanged.
  They are the regression net, because span name, kind, run_id, timing, command_head and parent linking must
  stay the same. Also add:
  - a check that the tool span's `parent_span_id` and `turn_seq` are set;
  - a check that an Agent-named spawn (`"name": "Agent"`, not `Task`) links its child the same way;
  - a check that a tool_use with no result yet gets no closed span.

### Proxy-hardening scenarios (shipped, failing first)

These encode the proxy-hardening plan's success measures: `slow_body_before_auth` (H1, H2),
`body_limits_and_admission` (H2, H3), `stalled_upstream_header` (H4), `stalled_stream_midway` (H5),
`truncated_stream` (H7), `client_disconnect_midstream` (H6), `db_down_then_replay` (H10), `error_body_sanitized`
(H9). `retry_after_passthrough` (H12, D6) has no REQUIRES: it passes today and must keep passing. Shared checks are
in `scenarios/_hardening.py`.

**Expected-fail.** A scenario module may declare `REQUIRES = "hardening Task N"` and `CAPABILITY = "<section>"`,
the `/__cc_status` section that task adds (`timeouts`, `completion`, `public_errors`, `recording`). On a proxy
whose status lacks that section, a failing scenario is **EXPECTED-FAIL** (printed as `EXPECTED FAIL (needs ...)`
in the summary; the exit code stays 0). If it passes anyway the summary says `UNEXPECTED PASS`. With the section
present, a failure is a plain FAIL.

- `all` (or no names) runs everything with that tolerance; `--regression-only` runs only the scenarios without
  REQUIRES.
- Each scenario runs under `TIMEOUT_S` (default 300 s). `db_down_then_replay` declares 900 s, and on a proxy
  without `recording` it does one 60 s probe call and is SKIPPED (instead of ~15 minutes of pool timeouts).
- After every scenario the proxy env is reset to the defaults (the proxy restarts only if `ctx.proxy_env`
  changed it), so later scenarios never inherit the 2 s limits.
- The pytest integration marks an EXPECTED-FAIL scenario `xfail`.

The earlier sketch these grew from:

Each scenario should end with `ctx.proxy_alive()`, plus a normal call that succeeds, to show the proxy recovered.

| Scenario | Script | Assertions |
|---|---|---|
| `slow_body_before_auth` | `c.messages(..., slow_body=(50, 0.5), slow_headers=True)` and a wrong or missing key in shared mode | The proxy times the request out or refuses it within its limit (`elapsed` under the budget) with 408/400/401. Nothing reaches the upstream (`fake.requests_for` is empty). Other clients are served meanwhile: run a concurrent normal call and assert it completes fast. |
| `stalled_upstream_header` | `{"hold_headers": 30}` or `{"stall": "headers"}` | The client gets a 504/502 within the proxy's upstream header timeout. The failure is a `forward` step with `action` warned or error and a timeout reason. Release the fake afterwards. The proxy keeps serving. |
| `stalled_stream` | `{"stall": "stream"}` | After `message_start` the proxy enforces its idle-stream timeout. The client stream ends with an SSE `error` event, not a hang. The usage row is absent or flagged estimated. There is no leaked handler thread: `/__cc_status` in-flight count goes back to 0. |
| `truncated_stream` | `{"truncate_after": 4}` (Messages and Responses) | The client sees a terminated stream with an error event; the proxy never invents `message_stop`. The trace records the truncation. Usage is not counted as complete (estimated or absent). Run totals stay consistent. |
| `client_disconnect` | `c.messages(..., disconnect_after=300)` with a long `chunk_delay` reply | The proxy notices the disconnect, stops reading the upstream (the fake's handler ends early), and records the request as cancelled or aborted, without a traceback in `proxy.log`. The next call succeeds. |
| `db_down_replay` | `ctx.pg_down()`, two calls, then `ctx.pg_up()` | Both calls relay 200 while the DB is down. After `pg_up` the queued records are replayed: the usage rows and run totals for those calls appear (exact counts) and nothing is duplicated. `proxy.log` shows the reconnect. |
| `upstream_502_html` | `{"status": 502, "content_type": "text/html", "body": "<pre>Traceback ... KeyError('secret')</pre>"}` | The client gets 502. The proxy does not crash parsing a non-JSON body. The stored trace or error detail holds no raw body or exception text (scan `cc_trace_steps.detail` for `Traceback` and `KeyError`). |
