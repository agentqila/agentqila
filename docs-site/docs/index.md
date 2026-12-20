# AgentQila

**Observe, evaluate, govern and connect every LLM call your agents make, with a Rust core that adds microseconds, not a hop you have to trust.**

AgentQila sits between your agents and their model providers. It compresses what is safe to compress, scans for
secrets and personal data, applies your rules and budgets, and records every run so you can see what your agents did
and what it cost.

## Start here

| I want to... | Go to |
|---|---|
| Try it in five minutes | [Quick start](getting-started/quick-start.md) |
| Decide proxy, embedded or both | [Choose a mode](getting-started/modes.md) |
| Put Claude Code behind it | [Claude Code](guides/claude-code.md) |
| Govern a Python agent or framework | [Python SDK](guides/python-sdk.md), [Agent frameworks](guides/frameworks.md) |
| Run it for a team | [Docker](guides/docker.md), [Local and shared mode](concepts/install-modes.md) |
| Understand what leaves my machine | [Security model](security/model.md) |

## What a measured result looks like

On 105 real web pages (6.74 million raw HTML tokens), HTML extraction in the Rust core cut input tokens by 68.5%
while keeping 9,396 of 9,397 paragraphs and all 2,942 code blocks. The figures, method and caveats are on the
[FAQ](faq.md#how-much-will-it-save). Savings depend entirely on the content: clean prose compresses little.

## How the docs are organised

- **Getting started**: install, the quick start, the three modes, your first run.
- **Concepts**: the vocabulary (hierarchy, runs, guard rules, budgets, privacy modes, local and shared mode).
- **Guides**: connect a specific client or framework, and a tour of the dashboard.
- **Reference**: settings, environment variables, API routes and the command line.
- **Security**: the security model and what data the product handles.
