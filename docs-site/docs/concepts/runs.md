# Runs

A **run** is one unit of agent work: a Claude Code session turn sequence, one agent invocation, one workflow. It is the
thing the dashboard lists, compares and evaluates.

A run is made of **steps** (also called spans). Each model call is a step, each tool call is a step, and the proxy's own
work is recorded as steps too: compression, the guard, the tool filter. Subagents follow their root run, so a delegated
task shows up inside the run that started it.

## What a run records

| Recorded | Example |
|---|---|
| Identity | workspace, application, client (`claude_code`, `codex`, an SDK), person where known |
| Usage | model, input and output tokens, cache reads and writes |
| Cost | priced from a price table; unknown models are marked unpriced, never guessed |
| Decisions | what compression changed, which guard rules fired, which tools were withheld |
| Outcome | completed or interrupted. A stream that ends early is recorded and charged |
| Privacy mode | the mode it ran under |

It does **not** record prompts or replies unless you turn content storage on, and then only redacted. See
[Privacy modes](privacy-modes.md).

## Looking at runs

- **Runs** lists them with filters.
- **Compare runs** puts two side by side (numbers, deltas, which side is better, the step alignment and a text diff when
  content is stored).
- **Pipeline graph** shows the path a request took through the pipeline and how often each stage ran and acted.

See the [dashboard tour](../guides/dashboard-tour.md).

## Grouping

In shared mode a request made with a workspace token belongs to a project; send `X-CC-Conversation` to group requests
into one conversation. The proxy removes both headers before forwarding.
