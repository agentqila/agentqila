//! Claude Code transcript adapter and agent linking.

use crate::model::{ToolCall, Turn};
use regex::Regex;
use serde_json::Value;
use std::collections::{BTreeMap, HashMap};
use std::path::Path;

/// One agent (main or subagent) in a session.
#[derive(Debug, Clone, PartialEq)]
pub struct Agent {
    /// Agent id.
    pub id: String,
    /// Label.
    pub label: String,
    /// Parent agent id.
    pub parent: Option<String>,
    /// Working directory.
    pub cwd: String,
    /// First timestamp.
    pub first_time: String,
}

/// Load counters.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct LoadStats {
    /// Lines.
    pub lines: u32,
    /// Bad lines.
    pub bad_lines: u32,
    /// Agents.
    pub agents: u32,
    /// Linked by meta.
    pub linked_by_meta: u32,
    /// Linked by prompt.
    pub linked_by_prompt: u32,
    /// Unlinked.
    pub unlinked: u32,
    /// Subagent files that could not be read.
    pub unreadable: u32,
}

/// Token usage of one assistant message.
#[derive(Debug, Clone, PartialEq)]
pub struct UsageRow {
    /// Agent id.
    pub agent: String,
    /// Message id.
    pub message_id: String,
    /// Timestamp of the (last) line carrying this message.
    pub time: String,
    /// Model name.
    pub model: String,
    /// Fresh input tokens.
    pub input: u64,
    /// Cache read tokens.
    pub cache_read: u64,
    /// Cache write tokens (all lifetimes).
    pub cache_write: u64,
    /// Subset of `cache_write` written to the 1-hour cache (0 when the
    /// transcript has no `cache_creation` breakdown).
    pub cache_write_1h: u64,
    /// Output tokens.
    pub output: u64,
}

/// A loaded session.
#[derive(Debug, Clone)]
pub struct Session {
    /// Agents.
    pub agents: Vec<Agent>,
    /// Turns.
    pub turns: Vec<Turn>,
    /// Stats.
    pub stats: LoadStats,
    /// Token usage per assistant message, deduplicated by (agent, message id).
    pub usage: Vec<UsageRow>,
}

/// Remove `<system-reminder>` blocks and trim surrounding whitespace.
pub fn strip_reminders(text: &str) -> String {
    let re = Regex::new(r"(?s)<system-reminder>.*?</system-reminder>").expect("static regex");
    re.replace_all(text, "").trim().to_string()
}

fn hash(text: &str) -> String {
    blake3::hash(strip_reminders(text).as_bytes()).to_hex().to_string()
}

fn s(v: &Value, k: &str) -> String {
    v.get(k).and_then(Value::as_str).unwrap_or("").to_string()
}

fn text_of(content: &Value) -> String {
    match content {
        Value::String(t) => t.clone(),
        Value::Array(a) => a
            .iter()
            .filter(|b| b.get("type").and_then(Value::as_str).unwrap_or("text") == "text")
            .filter_map(|b| b.get("text").and_then(Value::as_str))
            .collect::<Vec<_>>()
            .join("\n"),
        _ => String::new(),
    }
}

struct Raw {
    id: String,
    lines: Vec<Value>,
}

fn read_lines(path: &Path, stats: &mut LoadStats) -> std::io::Result<Vec<Value>> {
    let bytes = std::fs::read(path)?;
    let text = String::from_utf8_lossy(&bytes);
    let text = text.strip_prefix('\u{feff}').unwrap_or(&text);
    let mut out = Vec::new();
    for l in text.lines() {
        if l.trim().is_empty() {
            continue;
        }
        stats.lines += 1;
        match serde_json::from_str::<Value>(l) {
            Ok(v) => out.push(v),
            Err(_) => stats.bad_lines += 1,
        }
    }
    Ok(out)
}

fn blocks(line: &Value) -> Vec<&Value> {
    line.get("message")
        .and_then(|m| m.get("content"))
        .and_then(Value::as_array)
        .map(|a| a.iter().collect())
        .unwrap_or_default()
}

fn first_user_text(lines: &[Value]) -> Option<String> {
    for l in lines {
        let Some(m) = l.get("message") else { continue };
        if m.get("role").and_then(Value::as_str) == Some("user") {
            let t = text_of(m.get("content").unwrap_or(&Value::Null));
            if !strip_reminders(&t).is_empty() {
                return Some(t);
            }
        }
    }
    None
}

type LooseResults = (String, bool, Vec<(String, String)>);

fn build_turns(agent: &str, lines: &[Value], out: &mut Vec<Turn>) {
    let mut turns: Vec<Turn> = Vec::new();
    let mut by_id: HashMap<String, usize> = HashMap::new();
    // Result-only lines: (time, assistant, results)
    let mut loose: Vec<LooseResults> = Vec::new();
    for l in lines {
        let assistant =
            l.get("message").and_then(|m| m.get("role")).and_then(Value::as_str) == Some("assistant");
        let time = s(l, "timestamp");
        let mut calls = Vec::new();
        let mut results = Vec::new();
        for b in blocks(l) {
            match b.get("type").and_then(Value::as_str) {
                Some("tool_use") => calls.push(ToolCall {
                    id: s(b, "id"),
                    name: s(b, "name"),
                    input: b.get("input").cloned().unwrap_or(Value::Null),
                }),
                Some("tool_result") => results.push((
                    s(b, "tool_use_id"),
                    text_of(b.get("content").unwrap_or(&Value::Null)),
                )),
                _ => {}
            }
        }
        if calls.is_empty() {
            if !results.is_empty() {
                loose.push((time, assistant, results));
            }
            continue;
        }
        for c in &calls {
            by_id.insert(c.id.clone(), turns.len());
        }
        turns.push(Turn {
            agent: agent.to_string(),
            time,
            calls,
            results: results.into_iter().collect(),
            assistant,
        });
    }
    for (time, assistant, results) in loose {
        let mut orphans = BTreeMap::new();
        for (id, text) in results {
            match by_id.get(&id) {
                Some(&i) => {
                    turns[i].results.insert(id, text);
                }
                None => {
                    orphans.insert(id, text);
                }
            }
        }
        if !orphans.is_empty() {
            turns.push(Turn {
                agent: agent.to_string(),
                time,
                calls: Vec::new(),
                results: orphans,
                assistant,
            });
        }
    }
    out.extend(turns);
}

/// Collect usage rows from assistant lines, keeping the last line per message id
/// (streaming rewrites the same id). Lines without usage or id are skipped.
fn collect_usage(agent: &str, lines: &[Value], out: &mut Vec<UsageRow>) {
    let mut at: HashMap<String, usize> = HashMap::new();
    for l in lines {
        let Some(m) = l.get("message") else { continue };
        if m.get("role").and_then(Value::as_str) != Some("assistant") {
            continue;
        }
        let (Some(u), id) = (m.get("usage"), s(m, "id")) else { continue };
        if id.is_empty() || !u.is_object() {
            continue;
        }
        let n = |k: &str| u.get(k).and_then(Value::as_u64).unwrap_or(0);
        let mut cache_write = n("cache_creation_input_tokens");
        let mut cache_write_1h = 0;
        if let Some(cc) = u.get("cache_creation").filter(|c| c.is_object()) {
            let k = |k: &str| cc.get(k).and_then(Value::as_u64).unwrap_or(0);
            let (w5, w1) = (k("ephemeral_5m_input_tokens"), k("ephemeral_1h_input_tokens"));
            cache_write = cache_write.max(w5.saturating_add(w1));
            cache_write_1h = w1.min(cache_write);
        }
        let row = UsageRow {
            agent: agent.to_string(),
            message_id: id.clone(),
            time: s(l, "timestamp"),
            model: s(m, "model"),
            input: n("input_tokens"),
            cache_read: n("cache_read_input_tokens"),
            cache_write,
            cache_write_1h,
            output: n("output_tokens"),
        };
        match at.get(&id) {
            Some(&i) => out[i] = row,
            None => {
                at.insert(id, out.len());
                out.push(row);
            }
        }
    }
}

/// Load a Claude Code session: the main transcript plus its `subagents/` folder.
///
/// Subagents are linked to the agent that spawned them via the `toolUseId` in
/// their meta file, falling back to a hash of the first prompt.
pub fn load_session(main_jsonl: &Path) -> std::io::Result<Session> {
    let mut stats = LoadStats::default();
    let mut raws = vec![Raw { id: "main".into(), lines: read_lines(main_jsonl, &mut stats)? }];
    let mut metas: HashMap<String, Value> = HashMap::new();
    let stem = main_jsonl.file_stem().and_then(|x| x.to_str()).unwrap_or("");
    let dir = main_jsonl.with_file_name(stem).join("subagents");
    if let Ok(rd) = std::fs::read_dir(&dir) {
        let mut files: Vec<_> = rd.filter_map(|e| e.ok()).map(|e| e.path()).collect();
        files.sort();
        for p in files {
            let name = p.file_name().and_then(|x| x.to_str()).unwrap_or("").to_string();
            if let Some(id) = name.strip_prefix("agent-").and_then(|n| n.strip_suffix(".jsonl")) {
                let Ok(lines) = read_lines(&p, &mut stats) else {
                    stats.unreadable += 1;
                    continue;
                };
                if let Ok(m) = std::fs::read_to_string(p.with_file_name(format!("agent-{id}.meta.json"))) {
                    if let Ok(v) = serde_json::from_str::<Value>(m.trim_start_matches('\u{feff}')) {
                        metas.insert(id.to_string(), v);
                    }
                }
                raws.push(Raw { id: id.to_string(), lines });
            }
        }
    }

    // Agent tool_use blocks: id -> issuer; prompt hash -> (issuer, label).
    let mut spawns: HashMap<String, String> = HashMap::new();
    let mut by_prompt: HashMap<String, (String, String)> = HashMap::new();
    for r in &raws {
        for l in &r.lines {
            for b in blocks(l) {
                let name = b.get("name").and_then(Value::as_str).unwrap_or("");
                if b.get("type").and_then(Value::as_str) == Some("tool_use")
                    && (name == "Agent" || name == "Task")
                {
                    spawns.insert(s(b, "id"), r.id.clone());
                    let inp = b.get("input").cloned().unwrap_or(Value::Null);
                    let label = format!("{}: {}", s(&inp, "subagent_type"), s(&inp, "description"));
                    by_prompt.entry(hash(&s(&inp, "prompt"))).or_insert((r.id.clone(), label));
                }
            }
        }
    }

    let mut agents = Vec::new();
    let mut turns = Vec::new();
    let mut usage = Vec::new();
    for r in &raws {
        let first = r.lines.iter().find(|l| l.get("timestamp").is_some());
        let first_time = first.map(|l| s(l, "timestamp")).unwrap_or_default();
        let cwd = r.lines.iter().map(|l| s(l, "cwd")).find(|c| !c.is_empty()).unwrap_or_default();
        let mut agent = Agent { id: r.id.clone(), label: "main".into(), parent: None, cwd, first_time };
        if r.id != "main" {
            let by_meta = metas
                .get(&r.id)
                .and_then(|m| spawns.get(&s(m, "toolUseId")).map(|p| (m, p)));
            if let Some((m, p)) = by_meta {
                agent.label = format!("{}: {}", s(m, "agentType"), s(m, "description"));
                agent.parent = Some(p.clone());
                stats.linked_by_meta += 1;
            } else if let Some((p, label)) =
                first_user_text(&r.lines).and_then(|t| by_prompt.get(&hash(&t)))
            {
                agent.label = label.clone();
                agent.parent = Some(p.clone());
                stats.linked_by_prompt += 1;
            } else {
                agent.label = format!("subagent {}", r.id);
                stats.unlinked += 1;
            }
        }
        build_turns(&r.id, &r.lines, &mut turns);
        collect_usage(&r.id, &r.lines, &mut usage);
        agents.push(agent);
    }
    stats.agents = agents.len() as u32;
    turns.sort_by(|a, b| a.time.cmp(&b.time));
    Ok(Session { agents, turns, stats, usage })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fixture() -> Session {
        let p = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/session/s1.jsonl");
        load_session(&p).unwrap()
    }

    #[test]
    fn loads_main_and_subagents_and_links_them() {
        let s = fixture();
        assert_eq!(s.stats.agents, 3);
        assert_eq!(s.stats.bad_lines, 1);
        assert_eq!(s.stats.linked_by_meta, 1);
        assert_eq!(s.stats.linked_by_prompt, 1);
        assert_eq!(s.stats.unlinked, 0);
        let a1 = s.agents.iter().find(|a| a.id == "a1").unwrap();
        assert_eq!((a1.parent.as_deref(), a1.label.as_str()), (Some("main"), "general-purpose: worker"));
        let b1 = s.agents.iter().find(|a| a.id == "b1").unwrap();
        assert_eq!(b1.parent.as_deref(), Some("main"));
    }

    #[test]
    fn tool_results_attach_to_their_tool_use_turn_and_resumes_stay_with_the_agent() {
        let s = fixture();
        let read = s.turns.iter().find(|t| t.agent == "a1" && t.calls.iter().any(|c| c.name == "Read")).unwrap();
        assert!(read.results.values().any(|v| v.contains("do X")));
        assert!(s.turns.iter().any(|t| t.agent == "a1" && t.calls.iter().any(|c| c.name == "Edit")));
        assert!(s.turns.windows(2).all(|w| w[0].time <= w[1].time));
    }

    #[test]
    fn unreadable_subagent_is_counted_not_fatal() {
        let d = std::env::temp_dir().join(format!("cc-handoff-unread-{}", std::process::id()));
        std::fs::create_dir_all(d.join("m").join("subagents").join("agent-x.jsonl")).unwrap();
        let p = d.join("m.jsonl");
        std::fs::write(&p, "{\"type\":\"user\",\"timestamp\":\"2026-01-01T00:00:00.000Z\"}
").unwrap();
        let s = load_session(&p).unwrap();
        assert_eq!(s.stats.unreadable, 1);
        assert_eq!(s.stats.agents, 1);
        let _ = std::fs::remove_dir_all(&d);
    }

    #[test]
    fn strip_reminders_removes_blocks_and_trims() {
        assert_eq!(strip_reminders("<system-reminder>x</system-reminder>\nReview the report "), "Review the report");
    }

}
