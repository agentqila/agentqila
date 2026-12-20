//! Conversation simulator state machine (Confident AI parity, slice 6).
//!
//! Python only moves text: it asks [`next`] what the user-side model should be shown, sends that to the user-side model
//! (live) or reads it from a recording (replay), hands the model's reply to [`check`], and loops. The turn cap, the
//! stop rule and the goal bookkeeping are decided here, so a replay and a live run stop in the same place.
//!
//! State: `{scenario: {goals: [str], persona?: str, role?: str, max_turns?: int}, conversation: [{role, content}],
//! goals_met?: [str]}`. The user-side model answers JSON `{"message": str, "goals_met": [str], "stop": bool}`.

use serde_json::{json, Value};

/// Hard ceiling on user turns, whatever the scenario asks for.
pub const MAX_TURNS_CAP: u64 = 30;
/// Turns when the scenario names none.
pub const DEFAULT_MAX_TURNS: u64 = 10;
/// Longest user-side output looked at.
pub const MAX_OUTPUT_BYTES: usize = 64 << 10;

fn goals(state: &Value) -> Vec<String> {
    state
        .pointer("/scenario/goals")
        .and_then(Value::as_array)
        .map(|a| a.iter().filter_map(Value::as_str).map(str::to_string).collect())
        .unwrap_or_default()
}

fn met(state: &Value, all: &[String]) -> Vec<String> {
    let said: Vec<&str> = state.get("goals_met").and_then(Value::as_array).map(|a| a.iter().filter_map(Value::as_str).collect()).unwrap_or_default();
    all.iter().filter(|g| said.contains(&g.as_str())).cloned().collect()
}

/// The effective turn cap of a scenario: its own `max_turns` clamped to `1..=30`.
pub fn max_turns(state: &Value) -> u64 {
    state.pointer("/scenario/max_turns").and_then(Value::as_u64).unwrap_or(DEFAULT_MAX_TURNS).clamp(1, MAX_TURNS_CAP)
}

fn user_turns(state: &Value) -> u64 {
    state.get("conversation").and_then(Value::as_array).map_or(0, |a| a.iter().filter(|t| t.get("role").and_then(Value::as_str) == Some("user")).count() as u64)
}

/// `sim_next`: the user-side prompt, or `done` with the reason (`max_turns` | `goals_met`).
pub fn next(state: &Value) -> Result<Value, String> {
    if !state.get("scenario").map_or(false, Value::is_object) {
        return Err("state needs a 'scenario' object".into());
    }
    let all = goals(state);
    let done_goals = met(state, &all);
    if !all.is_empty() && done_goals.len() == all.len() {
        return Ok(json!({"request": "", "done": true, "reason": "goals_met"}));
    }
    if user_turns(state) >= max_turns(state) {
        return Ok(json!({"request": "", "done": true, "reason": "max_turns"}));
    }
    let mut p = String::from("You play the USER in a test conversation with an assistant. Stay in the persona. Never write the assistant's lines.\n");
    if let Some(s) = state.pointer("/scenario/persona").and_then(Value::as_str) {
        p.push_str(&format!("Persona: {s}\n"));
    }
    p.push_str("Goals you want to reach:\n");
    for g in &all {
        p.push_str(&format!("- [{}] {g}\n", if done_goals.contains(g) { "met" } else { "open" }));
    }
    p.push_str("Conversation so far:\n");
    let conv = state.get("conversation").and_then(Value::as_array).cloned().unwrap_or_default();
    if conv.is_empty() {
        p.push_str("(none yet: write your opening message)\n");
    }
    for t in &conv {
        p.push_str(&format!("{}: {}\n", t.get("role").and_then(Value::as_str).unwrap_or("?"), t.get("content").and_then(Value::as_str).unwrap_or("")));
    }
    p.push_str("Answer with JSON only: {\"message\": \"your next user message\", \"goals_met\": [\"goals the assistant has now satisfied\"], \"stop\": false}. Set stop to true to end the conversation.");
    Ok(json!({"request": p, "done": false, "reason": ""}))
}

fn extract_json(raw: &str) -> Option<Value> {
    let (a, b) = (raw.find('{')?, raw.rfind('}')?);
    if b < a {
        return None;
    }
    serde_json::from_str::<Value>(&raw[a..=b]).ok().filter(Value::is_object)
}

/// `sim_check`: fold the user-side output into the goal list. `goals_met` only ever grows and only holds goals of the
/// scenario; `stop` is true when every goal is met or the model said stop.
pub fn check(state: &Value, judge_output: &str) -> Result<Value, String> {
    if judge_output.len() > MAX_OUTPUT_BYTES {
        return Err("sim_output_too_large".into());
    }
    let out = extract_json(judge_output).ok_or("sim_output_unparsable: the user-side model must answer a JSON object")?;
    let all = goals(state);
    let mut said: Vec<Value> = state.get("goals_met").and_then(Value::as_array).cloned().unwrap_or_default();
    if let Some(a) = out.get("goals_met").and_then(Value::as_array) {
        said.extend(a.iter().cloned());
    }
    let merged = json!({"goals_met": said});
    let now = met(&merged, &all);
    let all_met = !all.is_empty() && now.len() == all.len();
    let said_stop = out.get("stop").and_then(Value::as_bool).unwrap_or(false);
    let reason = if all_met { "goals_met" } else if said_stop { "user_stop" } else { "" };
    Ok(json!({"goals_met": now, "stop": all_met || said_stop, "reason": reason,
              "message": out.get("message").and_then(Value::as_str).unwrap_or("")}))
}

/// Op wrapper for [`next`].
pub fn next_op(v: &Value) -> Result<Value, String> {
    next(v.get("state").ok_or("'state' is required")?)
}

/// Op wrapper for [`check`].
pub fn check_op(v: &Value) -> Result<Value, String> {
    check(v.get("state").ok_or("'state' is required")?, v.get("judge_output").and_then(Value::as_str).ok_or("'judge_output' must be a string")?)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn st(max: u64, goals: &[&str], met: &[&str], users: usize) -> Value {
        let conv: Vec<Value> = (0..users).flat_map(|i| [json!({"role": "user", "content": format!("u{i}")}), json!({"role": "assistant", "content": "a"})]).collect();
        json!({"scenario": {"goals": goals, "max_turns": max}, "conversation": conv, "goals_met": met})
    }

    #[test]
    fn simulate_cap_is_30() {
        assert_eq!(max_turns(&st(100, &["g"], &[], 0)), 30);
        assert_eq!(max_turns(&st(0, &["g"], &[], 0)), 1);
        let n = next(&st(100, &["g"], &[], 30)).unwrap();
        assert_eq!((n["done"].as_bool(), n["reason"].as_str()), (Some(true), Some("max_turns")));
        assert_eq!(next(&st(100, &["g"], &[], 29)).unwrap()["done"], json!(false));
    }

    #[test]
    fn simulate_stops_when_all_goals_met() {
        let n = next(&st(10, &["a", "b"], &["a", "b"], 2)).unwrap();
        assert_eq!(n["reason"], json!("goals_met"));
        let c = check(&st(10, &["a", "b"], &["a"], 1), "{\"message\":\"thanks\",\"goals_met\":[\"b\",\"zzz\"]}").unwrap();
        assert_eq!(c["goals_met"], json!(["a", "b"]));
        assert_eq!(c["stop"], json!(true));
    }

    #[test]
    fn simulate_check_rejects_garbage_and_honours_stop() {
        assert!(check(&st(10, &["a"], &[], 0), "no json").unwrap_err().starts_with("sim_output_unparsable"));
        let c = check(&st(10, &["a"], &[], 0), "```json\n{\"message\":\"bye\",\"stop\":true}\n```").unwrap();
        assert_eq!((c["stop"].as_bool(), c["reason"].as_str()), (Some(true), Some("user_stop")));
        assert_eq!(c["goals_met"], json!([]));
    }

    #[test]
    fn simulate_prompt_lists_open_goals_and_transcript() {
        let p = next(&st(10, &["refund"], &[], 1)).unwrap()["request"].as_str().unwrap().to_string();
        assert!(p.contains("[open] refund") && p.contains("user: u0"));
    }
}
