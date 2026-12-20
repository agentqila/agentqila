//! What compression could touch.
//!
//! A request's headline size includes bytes the compiler never sees: tool schemas, images and attachments, tool call
//! arguments, the JSON structure itself. This module splits one Anthropic Messages body into parts, before and after
//! the proxy's steps, with bytes and estimated tokens (4 bytes per token, the proxy's own estimate), and totals the
//! compiler-scope parts (system, history, the latest turn, tool results) against the untouchable ones. The result is
//! numbers and fixed names only: never a piece of content. [`aggregate`] sums the per-request records of a window.

use serde_json::{json, Map, Value};

/// Parts of a body in report order, and whether the compiler can act on them.
const PARTS: [(&str, bool); 8] = [
    ("system", true),
    ("history", true),
    ("latest_turn", true),
    ("tool_results", true),
    ("tools", false),
    ("tool_calls", false),
    ("images", false),
    ("other", false),
];

/// Bytes of each part of one body (`other` is what is left of the body's length).
fn part_bytes(body: &Value, total: usize) -> [u64; 8] {
    let mut p = [0u64; 8];
    // bytes on the wire: the JSON-escaped text (a newline is two bytes), so the parts add up to the body
    let text_len = |v: &Value| v.as_str().map_or(0, |s| serde_json::to_string(s).map_or(0, |e| e.len() - 2)) as u64;
    let json_len = |v: &Value| serde_json::to_string(v).map_or(0, |s| s.len()) as u64;
    match body.get("system") {
        Some(Value::String(_)) => p[0] += text_len(body.get("system").unwrap_or(&Value::Null)),
        Some(Value::Array(a)) => {
            for b in a {
                p[0] += text_len(&b["text"]);
            }
        }
        _ => {}
    }
    if let Some(t) = body.get("tools") {
        p[4] += json_len(t);
    }
    let msgs = body.get("messages").and_then(Value::as_array).map_or(&[][..], Vec::as_slice);
    let last = msgs.len().saturating_sub(1);
    for (i, m) in msgs.iter().enumerate() {
        let turn = if i == last { 2 } else { 1 };
        match m.get("content") {
            Some(c @ Value::String(_)) => p[turn] += text_len(c),
            Some(Value::Array(blocks)) => {
                for b in blocks {
                    match b.get("type").and_then(Value::as_str).unwrap_or("") {
                        "text" => p[turn] += text_len(&b["text"]),
                        "tool_use" | "server_tool_use" => p[5] += json_len(&b["input"]),
                        "image" | "document" => p[6] += text_len(&b["source"]["data"]),
                        "tool_result" => match b.get("content") {
                            Some(c @ Value::String(_)) => p[3] += text_len(c),
                            Some(Value::Array(inner)) => {
                                for x in inner {
                                    match x.get("type").and_then(Value::as_str).unwrap_or("") {
                                        "image" | "document" => p[6] += text_len(&x["source"]["data"]),
                                        _ => p[3] += text_len(&x["text"]),
                                    }
                                }
                            }
                            _ => {}
                        },
                        _ => {}
                    }
                }
            }
            _ => {}
        }
    }
    let known: u64 = p[..7].iter().sum();
    p[7] = (total as u64).saturating_sub(known);
    p
}

fn tokens(bytes: u64) -> u64 {
    bytes.div_ceil(4)
}

fn safe_name(s: &str) -> String {
    s.chars().filter(|c| c.is_ascii_lowercase() || *c == '_').take(32).collect()
}

/// The per-request record. `steps` is `[[name, action, tokens_before, tokens_after], ...]` of the request's
/// compression steps (as the trace recorded them). `None` when either body does not parse as a JSON object.
pub fn request_scope(orig: &[u8], sent: &[u8], steps: &Value) -> Option<Value> {
    let a: Value = serde_json::from_slice(orig).ok().filter(Value::is_object)?;
    let b: Value = serde_json::from_slice(sent).ok().filter(Value::is_object)?;
    let (pa, pb) = (part_bytes(&a, orig.len()), part_bytes(&b, sent.len()));
    let mut parts = Map::new();
    let (mut cs, mut un) = ([0u64; 4], [0u64; 4]); // bytes before/after, tokens before/after
    for (i, (name, scope)) in PARTS.iter().enumerate() {
        let row = [pa[i], pb[i], tokens(pa[i]), tokens(pb[i])];
        parts.insert(
            (*name).to_string(),
            json!({"bytes_before": row[0], "bytes_after": row[1], "tokens_before": row[2], "tokens_after": row[3],
                   "compiler_scope": scope}),
        );
        let acc = if *scope { &mut cs } else { &mut un };
        acc.iter_mut().zip(row).for_each(|(a, r)| *a += r);
    }
    let group = |g: [u64; 4]| json!({"bytes_before": g[0], "bytes_after": g[1], "tokens_before": g[2], "tokens_after": g[3]});
    let mut step_rows = Vec::new();
    for s in steps.as_array().into_iter().flatten().take(32) {
        let Some(s) = s.as_array() else { continue };
        let name = safe_name(s.first().and_then(Value::as_str).unwrap_or(""));
        let action = s.get(1).and_then(Value::as_str).unwrap_or("");
        let (before, after) = (s.get(2).and_then(Value::as_i64).unwrap_or(0), s.get(3).and_then(Value::as_i64).unwrap_or(0));
        if name.is_empty() {
            continue;
        }
        step_rows.push(json!({"name": name, "applied": action == "applied", "skipped": action == "skipped",
                              "saved_tokens": if action == "applied" { before - after } else { 0 }}));
    }
    Some(json!({"v": 1, "total": {"bytes_before": orig.len(), "bytes_after": sent.len(),
                                  "tokens_before": tokens(orig.len() as u64), "tokens_after": tokens(sent.len() as u64)},
                "compiler_scope": group(cs), "untouchable": group(un), "parts": parts, "steps": step_rows}))
}

/// Sums the per-request records of a window (records of another version or without parts are skipped).
pub fn aggregate(records: &[Value]) -> Value {
    let mut parts: Vec<[u64; 4]> = vec![[0; 4]; PARTS.len()];
    let mut totals = [[0u64; 4]; 3]; // total, compiler scope, untouchable
    let mut steps: Vec<(String, u64, u64, u64, i64)> = Vec::new(); // name, requests, applied, skipped, saved
    let mut n = 0u64;
    let u = |v: &Value, k: &str| v.get(k).and_then(Value::as_u64).unwrap_or(0);
    for r in records.iter().filter(|r| r.get("v") == Some(&json!(1)) && r.get("parts").is_some_and(Value::is_object)) {
        n += 1;
        for (i, (name, _)) in PARTS.iter().enumerate() {
            let p = &r["parts"][*name];
            for (slot, k) in parts[i].iter_mut().zip(["bytes_before", "bytes_after", "tokens_before", "tokens_after"]) {
                *slot += u(p, k);
            }
        }
        for (t, key) in totals.iter_mut().zip(["total", "compiler_scope", "untouchable"]) {
            for (slot, k) in t.iter_mut().zip(["bytes_before", "bytes_after", "tokens_before", "tokens_after"]) {
                *slot += u(&r[key], k);
            }
        }
        for s in r.get("steps").and_then(Value::as_array).into_iter().flatten() {
            let name = s.get("name").and_then(Value::as_str).unwrap_or("").to_string();
            let i = steps.iter().position(|x| x.0 == name).unwrap_or_else(|| {
                steps.push((name, 0, 0, 0, 0));
                steps.len() - 1
            });
            steps[i].1 += 1;
            steps[i].2 += u64::from(s.get("applied") == Some(&json!(true)));
            steps[i].3 += u64::from(s.get("skipped") == Some(&json!(true)));
            steps[i].4 += s.get("saved_tokens").and_then(Value::as_i64).unwrap_or(0);
        }
    }
    let group = |g: [u64; 4]| json!({"bytes_before": g[0], "bytes_after": g[1], "tokens_before": g[2], "tokens_after": g[3]});
    let mut pj = Map::new();
    for (i, (name, scope)) in PARTS.iter().enumerate() {
        let mut v = group(parts[i]);
        v["compiler_scope"] = json!(scope);
        pj.insert((*name).to_string(), v);
    }
    let share = if totals[0][0] > 0 { (totals[1][0] as f64 / totals[0][0] as f64 * 1000.0).round() / 10.0 } else { 0.0 };
    json!({"requests": n, "total": group(totals[0]), "compiler_scope": group(totals[1]), "untouchable": group(totals[2]),
           "compiler_scope_share_pct": share, "parts": pj,
           "steps": steps.iter().map(|s| json!({"name": s.0, "requests": s.1, "applied": s.2, "skipped": s.3,
                                                 "saved_tokens": s.4})).collect::<Vec<_>>()})
}

#[cfg(test)]
mod tests {
    use super::*;

    fn body() -> Value {
        json!({"model": "m", "system": [{"type": "text", "text": "You are helpful."}],
               "tools": [{"name": "Bash", "input_schema": {"type": "object"}}],
               "messages": [
                   {"role": "user", "content": "first question"},
                   {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}]},
                   {"role": "user", "content": [
                       {"type": "tool_result", "tool_use_id": "t1", "content": "file one\nfile two"},
                       {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAABBBBCCCC"}},
                       {"type": "text", "text": "now what"}]}]})
    }

    #[test]
    fn a_body_splits_into_parts_that_add_up() {
        let raw = serde_json::to_vec(&body()).unwrap();
        let r = request_scope(&raw, &raw, &json!([])).unwrap();
        let p = &r["parts"];
        assert_eq!(p["system"]["bytes_before"], 16);
        assert_eq!(p["history"]["bytes_before"], 14); // "first question"
        assert_eq!(p["latest_turn"]["bytes_before"], 8); // "now what"
        assert_eq!(p["tool_results"]["bytes_before"], 18); // the newline is two bytes on the wire
        assert_eq!(p["images"]["bytes_before"], 12);
        assert!(p["tools"]["bytes_before"].as_u64().unwrap() > 20);
        assert!(p["tool_calls"]["bytes_before"].as_u64().unwrap() > 5);
        let sum: u64 = PARTS.iter().map(|(n, _)| p[*n]["bytes_before"].as_u64().unwrap()).sum();
        assert_eq!(sum, raw.len() as u64, "the parts cover the body exactly");
        let cs = r["compiler_scope"]["bytes_before"].as_u64().unwrap();
        let un = r["untouchable"]["bytes_before"].as_u64().unwrap();
        assert_eq!(cs + un, raw.len() as u64);
        assert_eq!(cs, 16 + 14 + 8 + 18);
    }

    #[test]
    fn a_rewrite_moves_only_the_part_it_touched_and_steps_are_listed() {
        let mut after = body();
        after["messages"][2]["content"][0]["content"] = json!("file one");
        let (a, b) = (serde_json::to_vec(&body()).unwrap(), serde_json::to_vec(&after).unwrap());
        let r = request_scope(&a, &b, &json!([["compiler", "applied", 100, 80], ["extract", "skipped", 0, 0], ["bad name!", "applied", 5, 1]])).unwrap();
        assert_eq!(r["parts"]["tool_results"]["bytes_after"], 8);
        assert_eq!(r["parts"]["system"]["bytes_before"], r["parts"]["system"]["bytes_after"]);
        assert_eq!(r["untouchable"]["bytes_before"], r["untouchable"]["bytes_after"]);
        assert_eq!(r["steps"][0], json!({"name": "compiler", "applied": true, "skipped": false, "saved_tokens": 20}));
        assert_eq!(r["steps"][1]["skipped"], true);
        assert_eq!(r["steps"][2]["name"], "badname", "a step name is reduced to lowercase letters and underscores");
    }

    #[test]
    fn the_record_holds_no_content() {
        let raw = serde_json::to_vec(&body()).unwrap();
        let text = request_scope(&raw, &raw, &json!([])).unwrap().to_string();
        for secret in ["first question", "file one", "now what", "AAAABBBB", "helpful"] {
            assert!(!text.contains(secret), "{secret}");
        }
    }

    #[test]
    fn a_body_that_is_not_json_has_no_record() {
        assert!(request_scope(b"nope", b"nope", &json!([])).is_none());
        assert!(request_scope(b"[1]", b"[1]", &json!([])).is_none());
    }

    #[test]
    fn aggregate_sums_requests_and_steps() {
        let raw = serde_json::to_vec(&body()).unwrap();
        let steps = json!([["compiler", "applied", 100, 80]]);
        let r = request_scope(&raw, &raw, &steps).unwrap();
        let agg = aggregate(&[r.clone(), r, json!({"v": 2}), json!("x")]);
        assert_eq!(agg["requests"], 2);
        assert_eq!(agg["total"]["bytes_before"], 2 * raw.len() as u64);
        assert_eq!(agg["parts"]["tool_results"]["bytes_before"], 36);
        assert_eq!(agg["steps"][0], json!({"name": "compiler", "requests": 2, "applied": 2, "skipped": 0, "saved_tokens": 40}));
        let share = agg["compiler_scope_share_pct"].as_f64().unwrap();
        assert!(share > 0.0 && share < 100.0);
        assert_eq!(aggregate(&[])["requests"], 0);
    }
}
