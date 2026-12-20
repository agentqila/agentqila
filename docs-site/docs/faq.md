# FAQ

## What is it, in one paragraph?

AgentQila is an engine that sits in the path of your LLM calls. It compresses what is safe to compress, truncates
oversized tool output to a token budget, scans
for secrets and personal data, applies your rules and budgets, and records every run so you can observe, evaluate and
govern your agents. The core is written in Rust; the dashboard and proxy are Python; the interface is React.

## How much will it save?

It depends on the content, and the honest answer is "a lot on markup-heavy input, little on already-tight text".

**Measured: HTML extraction.** On 105 real web pages, raw HTML versus the extracted Markdown, counted with the
`cl100k_base` tokenizer:

| Measure | Result |
|---|---|
| Pages | 105 |
| Input tokens (raw HTML) | 6,742,111 |
| Output tokens | 2,120,855 |
| Token reduction | **68.5%** |
| Paragraphs retained | 9,396 of 9,397 |
| Code blocks kept exactly | 2,942 of 2,942 |

Most of that saving is removing markup and page chrome. It is not compression of clean prose. Per page it ranged from
44.8% (an RFC) to 81.6% (a Wikipedia article) on the five reference pages. Source: `benchmarks/html/summary.json` and
`benchmarks/html/README.md` in the repository, which also give the reproduction steps. These are single-machine
measurements, not latency guarantees.

**Measured: real agent traffic.** On one developer's Claude Code install, the live proxy saved **0.46%** of request bytes
and 0.38% of input cost over 42,263 requests. That is expected: tool output is not rewritten, tight text has little to
remove and cached history is left alone. Source: `docs/evidence/2026-11-04-compression-diagnostic/` in the repository.

**Measured: large tool output is truncated, not compressed.** A tool result over the tool budget (6,000 tokens by
default) is cut to the budget: on a 150 KB result that is ~84% fewer tokens (about 37,500 to 6,000) in 1 to 2 ms, and
the lines that do not fit are gone. Errors, their stack frames, warnings and the first and last line are kept first.
Before 2026-12-14 the cut kept mostly the start of the output (18 of 159 error lines on the benchmark log). What each
level does is in `docs/compression.md` in the repository.

**Measured: synthetic tests on one model.** Converting JSON arrays to a compact format saved 49.91% with a small quality
gain; blunt truncation lost up to 100 points of answer quality when the needed content was in the cut part. Source:
`docs/evidence/` in the repository. These are evidence about a mechanism, not a promise about your workload.

AgentQila is therefore as much about **seeing and governing** your traffic as shrinking it.

## Does it send my prompts anywhere?

The proxy forwards your request to the provider you configure and nothing else. It stores no full prompt or reply by
default. The embedded SDK uploads metadata and token counts only. See [Security model](security/model.md).

## Does it call an LLM to compress?

No. Compression is rule-based and runs in the Rust core with no model call. The optional [judges](guides/judges-and-rules.md)
do call a model, are off by default and are bounded by caps.

## Proxy or embedded?

See [Choose a mode](getting-started/modes.md). Short answer: the proxy for clients you cannot change and for enforcing
rules on someone else; embedded for your own Python or Node services when a hop matters.

## Does it work without Postgres?

Yes, in local mode. Shared mode (teams, Docker, the embedded SDK) needs PostgreSQL.

## Which providers and clients work?

The proxy handles the Anthropic Messages API, OpenAI Chat Completions and the OpenAI Responses API, which covers Claude
Code and Codex. `agentqila capabilities list` shows what is switched on. Cloud-signed providers (Bedrock, Vertex,
Azure) sign requests, so a proxy that alters them breaks the signature; see `docs/providers.md` in the repository.

## Is it production ready?

The shared mode has security hardening, row-level tenant isolation and a production Docker layout. It is early software:
the version is a pre-release and some integrations are verified against fakes rather than live services. The repository's
`docs/pilot-readiness.md` lists what a pilot has and lacks.

## What license?

MIT or Apache-2.0, at your option.

## Where do I report a bug or a vulnerability?

Bugs: open an issue. Vulnerabilities: see `SECURITY.md`, not a public issue.
