//! Starting points for the Guard page's rule builder. Each template's `rule` is a complete, valid rule; any template
//! that blocks, stops, changes the request or throttles starts in shadow mode (it only records what it would do).
use serde_json::{json, Value};

/// The templates: `[{id, title, blurb, rule}]`.
pub fn templates() -> Value {
    json!([
        {"id": "session-spend-warn", "title": "Warn on session spend",
         "blurb": "A warning (toast and run strip) once a session, subagents included, has cost more than $30, again at $60, $120 and each doubling; at most once per turn.",
         "rule": {"id": "session-spend-warn", "name": "Session over $30", "on": "before_request", "scope": "session",
                  "when": {"all": [{"metric": "session.cost_usd", "op": ">", "value": 30}]},
                  "then": [{"action": "warn"}], "repeat": {"mode": "crossing", "step": "double"}}},
        {"id": "opus-to-sonnet", "title": "Move expensive Opus sessions to Sonnet",
         "blurb": "After $50 in a session, new turns on Opus go to Sonnet. Switching models re-caches the conversation once.",
         "rule": {"id": "opus-to-sonnet", "name": "Opus over $50 → Sonnet", "mode": "shadow", "on": "before_request",
                  "scope": "session",
                  "when": {"all": [{"metric": "session.cost_usd", "op": ">", "value": 50},
                                   {"metric": "request.model", "op": "starts_with", "value": "claude-opus"}]},
                  "then": [{"action": "switch_model", "to": "claude-sonnet-5-5"}]}},
        {"id": "day-spend-block", "title": "Hard stop for the day",
         "blurb": "Blocks every request once today's spend reaches $200.",
         "rule": {"id": "day-spend-block", "name": "Block after $200 today", "mode": "shadow", "on": "before_request",
                  "scope": "day", "when": {"all": [{"metric": "day.cost_usd", "op": ">=", "value": 200}]},
                  "then": [{"action": "block"}]}},
        {"id": "tool-loop-stop", "title": "Stop a session stuck in a tool loop",
         "blurb": "When the same tool call with the same input repeats 5 times in the last 10 calls, the session is stopped (its next request is blocked until you resume it).",
         "rule": {"id": "tool-loop-stop", "name": "Stop tool loops", "mode": "shadow", "on": "tool_call",
                  "scope": "session", "when": {"all": [{"metric": "tool.loop_repeats", "op": ">=", "value": 5}]},
                  "then": [{"action": "stop_session", "note": "tool loop"}], "once": true}},
        {"id": "subagent-rate-limit", "title": "Pace subagent requests",
         "blurb": "At most 20 subagent requests a minute per session; extra requests wait up to 30 s, then go through with a warning.",
         "rule": {"id": "subagent-rate-limit", "name": "20 subagent requests a minute", "mode": "shadow",
                  "on": "before_request", "scope": "session",
                  "when": {"all": [{"metric": "request.is_subagent", "op": "==", "value": true}]},
                  "then": [{"action": "rate_limit", "per_min": 20, "max_wait_s": 30, "over": "warn"}]}},
        {"id": "subagent-concurrency", "title": "Limit parallel subagents",
         "blurb": "At most 4 subagent requests in flight per session; others wait up to 30 s.",
         "rule": {"id": "subagent-concurrency", "name": "4 subagents at once", "mode": "shadow",
                  "on": "before_request", "scope": "session",
                  "when": {"all": [{"metric": "request.is_subagent", "op": "==", "value": true}]},
                  "then": [{"action": "max_concurrent_subagents", "n": 4, "max_wait_s": 30, "over": "warn"}]}},
        {"id": "idle-warm-cache", "title": "Cache about to expire",
         "blurb": "A desktop notification when a session has been idle 55 minutes (its 1-hour cache is about to expire). Needs a channel named \"desktop\".",
         "rule": {"id": "idle-warm-cache", "name": "Warm cache about to expire", "on": "tick", "scope": "session",
                  "when": {"all": [{"metric": "session.idle_s", "op": ">=", "value": 3300}]},
                  "then": [{"action": "notify", "channel": "desktop"}], "cooldown_s": 3600}},
        {"id": "cache-loss-tag", "title": "Tag runs that lose their cache",
         "blurb": "Tags the run and writes an audit record when a request is predicted to lose $2 or more of cache.",
         "rule": {"id": "cache-loss-tag", "name": "Cache loss of $2 or more", "on": "before_request", "scope": "request",
                  "when": {"all": [{"metric": "request.cache_loss_usd", "op": ">=", "value": 2}]},
                  "then": [{"action": "tag", "label": "cache-loss"}, {"action": "audit"}]}}
    ])
}
