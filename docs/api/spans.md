# Spans API

The span routes of the dashboard server (port 8741). Send the dashboard API key or a signed token as
`Authorization: Bearer <token>`. A test (`python/tests/test_span_run_id.py`) keeps the `run_id` field described here.

## The `run_id` field

Every span object carries `run_id`: the run (conversation with the client) the span was recorded in, exactly as stored on the
span (`cc_spans.run_id`). It is `null` when the span has no run (older or embedded spans); it is never guessed from a session
or a name. The field was added in a backwards-compatible way: existing fields are unchanged.

| Route | Span objects | `run_id` |
| --- | --- | --- |
| `GET /api/spans` | the list (`?limit=`, `?run=`, `?runs=`, `?session=`, `?with_calls=1`) | top-level `run_id` (string or `null`); `lineage.run_id` stays as before (string, `""` when none) |
| `GET /api/runs/{run_id}/trace-view` | `spans[]` of the run's trace | per span: the run that recorded it (a sub-agent's tool calls carry the sub-agent's run) or `null` |
| `GET /api/runs/{run_id}/timeline` | `events[]` of kind `tool` / `agent` / `request` | already carried per event |

The span page has no single-span read: it takes its span from `GET /api/spans`.

## Hierarchy: `parent_id`, `depth`, `path`

Spans form a tree: conversation (top, no parent) > run > agent > tool. Every span object in `GET /api/spans` also carries
(additive; existing fields are unchanged):

| Field | Meaning |
| --- | --- |
| `parent_id` | the parent span id, or `null` for a root |
| `depth` | number of ancestors found; `0` = root |
| `path` | the ancestors, root first and parent last: `[{span_id, kind, name}]` |
| `path_truncated` | `true` when the walk stopped at the depth cap (12) or at a cycle before a root was found |
| `child_count` | number of child spans (one grouped read for the page) |

`GET /api/spans?roots=1` returns only top-level spans (no parent): the first level of the tree.

The page of spans costs one recursive query for all of them (an upward walk capped at 12 steps); the Rust core
(`cc_analytics::span_tree`) orders the walks and cuts cycles. A span whose parent is missing is a root of what is known
(`depth` 0, `parent_id` still set).

## `GET /api/spans/{span_id}/tree`

The subtree of one span, for lazy expansion. Read permission and scope as for `GET /api/spans/{span_id}/calls`.

| Param | Default | Range | Meaning |
| --- | --- | --- | --- |
| `limit` | 50 | 1-500 | children kept per parent, oldest first |
| `max_depth` | 1 | 1-6 | levels of children to load below the span |

Answer: `{span_id, parent_id, depth, ancestors, ancestors_truncated, limit, max_depth, tree}`. `ancestors` is the span's path
(root first). `tree` is a node `{span_id, parent_id, kind, name, depth, child_count, children_loaded, has_more, extra, children}`:
`child_count` is the true number of children in the database; `children_loaded` says the node's children were looked at (a node
at `max_depth` is not: its `child_count` tells the client to ask for it); `has_more` is `true` when loaded `children` are fewer
than `child_count` (raise `limit`). `extra` holds `agent_id`, `call_count`, `start_time`, `end_time`, `run_id`. A span reached
twice (a cycle in the data) is attached once. Errors: 400 for a malformed id, 404 for an unknown span.
