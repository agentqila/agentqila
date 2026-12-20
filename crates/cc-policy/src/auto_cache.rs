//! Auto cache: where to put Anthropic `cache_control` breakpoints in a Messages request whose client
//! sets none, so the stable prefix of the prompt is read from the prompt cache on the next request.
//!
//! The plan follows Anthropic's prompt-caching rules:
//! - at most 4 breakpoints per request;
//! - render order is tools → system → messages, and a breakpoint caches the whole prefix up to it;
//! - a prefix shorter than the model's minimum cacheable length is never cached, so no breakpoint
//!   is placed where the prefix up to it is below that minimum (estimated conservatively: chars / 4,
//!   which undercounts real tokens, and the newest models' 512-token minimum is floored at 1024);
//! - a client that sets any `cache_control` itself (Claude Code does) is left alone.
//!
//! Breakpoints go on the last tool, the end of the system prompt, the previous user turn (the tail
//! the previous request cached, read back now) and the last message (written now, read next time).
//! The plan is data: the caller applies it. Only counts and positions are reported, never content.

use serde::Serialize;
use serde_json::Value;

/// Anthropic's limit on `cache_control` breakpoints per request.
pub const MAX_BREAKPOINTS: usize = 4;

/// Content block types Anthropic accepts `cache_control` on.
const CACHEABLE_BLOCKS: &[&str] = &["text", "image", "document", "tool_use", "tool_result"];

/// Minimum cacheable prefix (tokens) for a model id, conservatively: unknown models get the largest
/// minimum, and models documented at 512 tokens are floored at 1024.
pub fn min_cacheable_tokens(model: &str) -> u32 {
    let m = model.to_ascii_lowercase();
    let has = |s: &str| m.contains(s);
    // Older ids put the family last ("claude-3-5-haiku-20241022", "claude-3-7-sonnet-20250219").
    if has("opus-4-6") || has("opus-4-5") || has("haiku-4-5") {
        4096
    } else if has("opus-4-7") || has("mythos-preview") || has("haiku-3") || has("3-5-haiku") || has("3-haiku") {
        2048
    } else if has("opus-5") || has("sonnet-5") || has("haiku-5") || has("fable") || has("mythos") || has("opus-4")
        || has("sonnet-4") || has("3-7-sonnet")
    {
        1024 // includes the 512-token models (Opus 5.x, Sonnet 5.5, Haiku 5.5, Fable, Mythos), floored
    } else {
        4096
    }
}

/// One breakpoint of a plan.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Breakpoint {
    /// "tools", "system" or "message".
    pub kind: &'static str,
    /// Tool index, system block index, or message index. `None` for a string system prompt.
    pub index: Option<usize>,
    /// Block index inside a message's content list; `None` when the content is a string.
    pub block: Option<usize>,
    /// Estimated tokens of the prefix this breakpoint caches.
    pub prefix_tokens: u32,
}

/// What auto cache would do to one request.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct CachePlan {
    /// "applied" (breakpoints to add) or "skipped".
    pub action: &'static str,
    /// Why, in a few words (counts only).
    pub reason: String,
    /// The model's minimum cacheable prefix used.
    pub min_tokens: u32,
    /// Estimated tokens of the whole request prompt.
    pub prefix_tokens: u32,
    /// `cache_control` markers the client already set.
    pub client_markers: usize,
    /// Where to add `{"type": "ephemeral"}` markers, in render order (at most 4).
    pub breakpoints: Vec<Breakpoint>,
    /// Estimated tokens the next turn reads from the cache: the prefix up to the last breakpoint.
    pub est_read_tokens: u32,
    /// Estimated tokens written to the cache per turn once warm: the last breakpoint's prefix beyond the one before
    /// it (the turn's new content).
    pub est_write_tokens: u32,
}

fn count_markers(v: &Value) -> usize {
    match v {
        Value::Object(o) => o.iter().map(|(k, v)| usize::from(k == "cache_control") + count_markers(v)).sum(),
        Value::Array(a) => a.iter().map(count_markers).sum(),
        _ => 0,
    }
}

fn json_chars(v: &Value) -> usize {
    serde_json::to_string(v).map(|s| s.chars().count()).unwrap_or(0)
}

/// Characters a content block contributes to the prompt, and whether it can carry `cache_control`.
fn block_chars(b: &Value) -> (usize, bool) {
    let Some(o) = b.as_object() else { return (0, false) };
    let ty = o.get("type").and_then(Value::as_str).unwrap_or("");
    let chars = match ty {
        "text" => o.get("text").and_then(Value::as_str).map_or(0, |t| t.chars().count()),
        "tool_use" => o.get("input").map_or(0, json_chars) + o.get("name").and_then(Value::as_str).map_or(0, str::len),
        "tool_result" => match o.get("content") {
            Some(Value::String(s)) => s.chars().count(),
            Some(Value::Array(a)) => a.iter().map(|b| block_chars(b).0).sum(),
            _ => 0,
        },
        // Images and documents count as nothing: an undercount keeps the minimum check conservative.
        _ => 0,
    };
    let eligible = CACHEABLE_BLOCKS.contains(&ty) && (ty != "text" || chars > 0);
    (chars, eligible)
}

const fn tokens(chars: usize) -> u32 {
    let t = chars / 4;
    if t > u32::MAX as usize { u32::MAX } else { t as u32 }
}

/// Plan auto-cache breakpoints for a parsed Messages request body. Never fails.
pub fn plan(body: &Value, model: &str) -> CachePlan {
    let min_tokens = min_cacheable_tokens(model);
    let skip = |reason: String, prefix: u32, markers: usize| CachePlan {
        action: "skipped", reason, min_tokens, prefix_tokens: prefix, client_markers: markers, breakpoints: vec![],
        est_read_tokens: 0, est_write_tokens: 0,
    };
    let Some(obj) = body.as_object() else { return skip("body is not a JSON object".into(), 0, 0) };
    let markers = count_markers(body);
    if markers > 0 {
        return skip(format!("client sets its own cache_control ({markers} marker(s))"), 0, markers);
    }
    let Some(messages) = obj.get("messages").and_then(Value::as_array).filter(|m| !m.is_empty()) else {
        return skip("no messages".into(), 0, 0);
    };

    let mut chars = 0usize;
    let mut candidates: Vec<Breakpoint> = Vec::new();
    if let Some(tools) = obj.get("tools").and_then(Value::as_array).filter(|t| !t.is_empty()) {
        chars += tools.iter().map(json_chars).sum::<usize>();
        let last = tools.len() - 1;
        if tools[last].is_object() {
            candidates.push(Breakpoint { kind: "tools", index: Some(last), block: None, prefix_tokens: tokens(chars) });
        }
    }
    match obj.get("system") {
        Some(Value::String(s)) if !s.is_empty() => {
            chars += s.chars().count();
            candidates.push(Breakpoint { kind: "system", index: None, block: None, prefix_tokens: tokens(chars) });
        }
        Some(Value::Array(blocks)) => {
            let mut at = None;
            for (j, b) in blocks.iter().enumerate() {
                let (c, ok) = block_chars(b);
                chars += c;
                if ok && b.get("type").and_then(Value::as_str) == Some("text") {
                    at = Some((j, chars));
                }
            }
            if let Some((j, c)) = at {
                candidates.push(Breakpoint { kind: "system", index: Some(j), block: None, prefix_tokens: tokens(c) });
            }
        }
        _ => {}
    }

    // Per message: the last block that can carry a marker, and the prefix up to it.
    let mut ends: Vec<Option<Breakpoint>> = Vec::with_capacity(messages.len());
    for (i, m) in messages.iter().enumerate() {
        let role = m.get("role").and_then(Value::as_str).unwrap_or("");
        let mut end = None;
        match m.get("content") {
            Some(Value::String(s)) => {
                chars += s.chars().count();
                if !s.is_empty() {
                    end = Some(Breakpoint { kind: "message", index: Some(i), block: None, prefix_tokens: tokens(chars) });
                }
            }
            Some(Value::Array(blocks)) => {
                for (j, b) in blocks.iter().enumerate() {
                    let (c, ok) = block_chars(b);
                    chars += c;
                    if ok {
                        end = Some(Breakpoint { kind: "message", index: Some(i), block: Some(j), prefix_tokens: tokens(chars) });
                    }
                }
            }
            _ => {}
        }
        // Mid-conversation system messages may be turn-scoped (`clear_at`), which reject cache_control.
        ends.push(if role == "user" || role == "assistant" { end } else { None });
    }
    let last = messages.len() - 1;
    let tail = ends[last].clone();
    let prev_user = (0..last).rev()
        .find(|&i| messages[i].get("role").and_then(Value::as_str) == Some("user") && ends[i].is_some())
        .and_then(|i| ends[i].clone());
    candidates.extend(prev_user);
    candidates.extend(tail);

    let total = tokens(chars);
    let mut breakpoints: Vec<Breakpoint> = candidates.into_iter().filter(|b| b.prefix_tokens >= min_tokens).collect();
    breakpoints.dedup();
    if breakpoints.len() > MAX_BREAKPOINTS {
        // Keep the latest ones: each caches everything before it.
        breakpoints.drain(..breakpoints.len() - MAX_BREAKPOINTS);
    }
    if breakpoints.is_empty() {
        return skip(format!("nothing long enough (prompt ≈{total} tokens, minimum {min_tokens})"), total, 0);
    }
    let kinds: Vec<&str> = breakpoints.iter().map(|b| b.kind).collect();
    let n = breakpoints.len();
    let est_read_tokens = breakpoints[n - 1].prefix_tokens;
    let est_write_tokens = est_read_tokens - if n > 1 { breakpoints[n - 2].prefix_tokens } else { 0 };
    CachePlan {
        action: "applied",
        reason: format!("{} breakpoint(s): {}", n, kinds.join(", ")),
        min_tokens, prefix_tokens: total, client_markers: 0, breakpoints, est_read_tokens, est_write_tokens,
    }
}

/// [`plan`] for a policy mode ("advisory" or "apply"). In apply mode a one-shot call (fewer than 2 messages) is
/// skipped: nothing would read the cache it writes, so the write premium is pure cost.
pub fn plan_for_mode(body: &Value, model: &str, mode: &str) -> CachePlan {
    let n = body.get("messages").and_then(Value::as_array).map_or(0, Vec::len);
    if mode == "apply" && n > 0 && n < 2 && count_markers(body) == 0 {
        return CachePlan {
            action: "skipped", reason: "one-shot call (fewer than 2 messages): nothing would read the cache".into(),
            min_tokens: min_cacheable_tokens(model), prefix_tokens: 0, client_markers: 0, breakpoints: vec![],
            est_read_tokens: 0, est_write_tokens: 0,
        };
    }
    plan(body, model)
}

/// [`plan_for_mode`] from raw request JSON, as JSON (the Python binding's shape). Bad JSON is a skipped plan.
pub fn plan_json(body: &str, model: &str, mode: &str) -> String {
    let p = match serde_json::from_str::<Value>(body) {
        Ok(v) => plan_for_mode(&v, model, mode),
        Err(_) => CachePlan {
            action: "skipped", reason: "body is not JSON".into(), min_tokens: min_cacheable_tokens(model),
            prefix_tokens: 0, client_markers: 0, breakpoints: vec![], est_read_tokens: 0, est_write_tokens: 0,
        },
    };
    serde_json::to_string(&p).expect("a cache plan serializes")
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn long(n_tokens: usize) -> String { "word ".repeat(n_tokens * 4 / 5) }

    #[test]
    fn minimums_are_conservative() {
        assert_eq!(min_cacheable_tokens("claude-opus-5-5"), 1024);
        assert_eq!(min_cacheable_tokens("claude-sonnet-5-5"), 1024);
        assert_eq!(min_cacheable_tokens("claude-opus-4-8"), 1024);
        assert_eq!(min_cacheable_tokens("claude-opus-4-7"), 2048);
        assert_eq!(min_cacheable_tokens("claude-opus-4-6"), 4096);
        assert_eq!(min_cacheable_tokens("claude-opus-4-5-20251101"), 4096);
        assert_eq!(min_cacheable_tokens("claude-haiku-4-5"), 4096);
        assert_eq!(min_cacheable_tokens("anthropic.claude-fable-5-1"), 1024);
        assert_eq!(min_cacheable_tokens("claude-haiku-5-5"), 1024);
        assert_eq!(min_cacheable_tokens("claude-3-7-sonnet-20250219"), 1024);
        assert_eq!(min_cacheable_tokens("claude-3-5-haiku-20241022"), 2048);
        assert_eq!(min_cacheable_tokens("claude-3-haiku-20240307"), 2048);
        assert_eq!(min_cacheable_tokens("some-new-model"), 4096);
        assert_eq!(min_cacheable_tokens(""), 4096);
    }

    #[test]
    fn places_system_previous_user_and_tail() {
        let body = json!({
            "model": "claude-opus-5-5",
            "system": long(1500),
            "messages": [
                {"role": "user", "content": "first question"},
                {"role": "assistant", "content": [{"type": "text", "text": "an answer"}]},
                {"role": "user", "content": [{"type": "text", "text": "second"}, {"type": "text", "text": "more"}]},
            ],
        });
        let p = plan(&body, "claude-opus-5-5");
        assert_eq!(p.action, "applied", "{}", p.reason);
        let at: Vec<_> = p.breakpoints.iter().map(|b| (b.kind, b.index, b.block)).collect();
        assert_eq!(at, vec![("system", None, None), ("message", Some(0), None), ("message", Some(2), Some(1))]);
        assert!(p.breakpoints.windows(2).all(|w| w[0].prefix_tokens <= w[1].prefix_tokens));
        assert_eq!(p.reason, "3 breakpoint(s): system, message, message");
    }

    #[test]
    fn tools_and_system_blocks_and_at_most_four() {
        let body = json!({
            "tools": [{"name": "a", "description": long(800), "input_schema": {"type": "object"}},
                      {"name": "b", "description": long(800), "input_schema": {"type": "object"}}],
            "system": [{"type": "text", "text": long(100)}, {"type": "text", "text": "tail"}],
            "messages": [
                {"role": "user", "content": "q1"},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "t", "name": "a", "input": {}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "ok"}]},
            ],
        });
        let p = plan(&body, "claude-sonnet-5-5");
        let at: Vec<_> = p.breakpoints.iter().map(|b| (b.kind, b.index, b.block)).collect();
        assert_eq!(at, vec![("tools", Some(1), None), ("system", Some(1), None), ("message", Some(0), None),
                            ("message", Some(2), Some(0))]);
        assert!(p.breakpoints.len() <= MAX_BREAKPOINTS);
    }

    #[test]
    fn never_below_the_minimum() {
        // The system prompt alone is too short; the conversation grows past the minimum only at the tail.
        let body = json!({
            "system": long(300),
            "messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"},
                         {"role": "user", "content": long(1500)}],
        });
        let p = plan(&body, "claude-opus-5-5");
        let at: Vec<_> = p.breakpoints.iter().map(|b| (b.kind, b.index)).collect();
        assert_eq!(at, vec![("message", Some(2))]);
        assert!(p.breakpoints.iter().all(|b| b.prefix_tokens >= p.min_tokens));
        // On a 4096-minimum model nothing qualifies.
        let p = plan(&body, "claude-haiku-4-5");
        assert_eq!(p.action, "skipped");
        assert!(p.reason.starts_with("nothing long enough"), "{}", p.reason);
    }

    #[test]
    fn client_markers_anywhere_skip() {
        let body = json!({"system": [{"type": "text", "text": long(2000), "cache_control": {"type": "ephemeral"}}],
                          "messages": [{"role": "user", "content": long(2000)}]});
        let p = plan(&body, "claude-opus-5-5");
        assert_eq!((p.action, p.client_markers), ("skipped", 1));
        assert!(p.reason.starts_with("client sets its own cache_control"));
        let body = json!({"cache_control": {"type": "ephemeral"}, "messages": [{"role": "user", "content": "x"}]});
        assert_eq!(plan(&body, "m").client_markers, 1);
    }

    #[test]
    fn skips_thinking_and_empty_blocks_and_system_role_messages() {
        let body = json!({"messages": [
            {"role": "user", "content": long(1500)},
            {"role": "assistant", "content": [{"type": "text", "text": "a"}, {"type": "thinking", "thinking": "x"}]},
            {"role": "user", "content": [{"type": "text", "text": "q"}, {"type": "text", "text": ""}]},
            {"role": "system", "content": "be brief"},
        ]});
        let p = plan(&body, "claude-opus-5-5");
        // The tail is a system-role message: no marker there; the previous user turn (index 2) ends at block 0.
        let at: Vec<_> = p.breakpoints.iter().map(|b| (b.kind, b.index, b.block)).collect();
        assert_eq!(at, vec![("message", Some(2), Some(0))]);
    }

    #[test]
    fn estimates_and_one_shot_skip_in_apply_mode() {
        let body = json!({"system": long(1500), "messages": [
            {"role": "user", "content": "q1"}, {"role": "assistant", "content": "a1"},
            {"role": "user", "content": long(400)}]});
        let p = plan(&body, "claude-opus-5-5");
        let last = p.breakpoints.last().unwrap().prefix_tokens;
        assert_eq!(p.est_read_tokens, last);
        assert_eq!(p.est_write_tokens, last - p.breakpoints[p.breakpoints.len() - 2].prefix_tokens);
        let one = json!({"system": long(1500), "messages": [{"role": "user", "content": "q"}]});
        assert_eq!(plan_for_mode(&one, "claude-opus-5-5", "advisory").action, "applied");
        let p = plan_for_mode(&one, "claude-opus-5-5", "apply");
        assert!(p.action == "skipped" && p.reason.starts_with("one-shot call"), "{}", p.reason);
        assert_eq!(plan_for_mode(&body, "claude-opus-5-5", "apply").action, "applied");
    }

    #[test]
    fn bad_input_is_a_skip() {
        assert!(plan_json("{not json", "m", "apply").contains("\"action\":\"skipped\""));
        assert_eq!(plan(&json!([1]), "m").action, "skipped");
        assert_eq!(plan(&json!({"messages": []}), "m").reason, "no messages");
        let v: Value = serde_json::from_str(&plan_json(r#"{"messages":[{"role":"user","content":"x"}]}"#, "m", "advisory")).unwrap();
        assert_eq!(v["action"], "skipped");
        assert_eq!(v["min_tokens"], 4096);
    }
}
