//! The embedded run tree and the content-free `agent` record (plan Task 14, decisions 21, 24 and 20).
//!
//! The runtime sees each wrapped call's request (and, for Anthropic Messages, its reply). From them the book decides
//! which run a call belongs to and how runs relate: a Task/Agent `tool_use` queues a pending spawn keyed by its prompt;
//! a later call whose first user message is that prompt is the spawned sub-agent's, a child run of the spawner (the
//! same rule `cc-runs` applies to the proxy's requests, here without a session header: embedded runs are named by the
//! host). The book also tallies, per run, structure only: plan counts and re-plans from the plan tools' inputs
//! (`cc_rules::plan_shape`), spawns, failed tool results, retried requests and turns.
//!
//! The book is bounded (4,096 runs, 1,024 pending spawns, 16,384 remembered call ids), and the oldest is dropped past a
//! cap: a run evicted forgets its tallies and the conversations that pointed at it, and a full spawn queue is cleared, so
//! a very long-lived host can lose a link, never grow without bound (`agent_book_caps`).
//!
//! Nothing here keeps text. Prompts are hashed to compare, tool inputs are parsed for counts, and the only strings
//! that leave are ids and the sub-agent type when it is a plain label. The `agent` record carries Counts and a Bool
//! (`ingest::AGENT`); plan item titles never enter (decision 20: the embedded upload rule is unchanged).

use std::collections::{HashMap, HashSet, VecDeque};

use cc_rules::plan_shape::{plan_metrics, snapshot_of, PlanKind, PlanSnapshot, PLAN_TOOLS};
use cc_runs::spans::SUBAGENT_TOOLS;
use cc_runs::text::{is_turn_kind, prompt_key, strip_reminders};
use cc_runs::tracker::RESPONSES_AGENT_TOOLS;
use cc_runs::view::{RequestView, Role, ToolUse};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

/// Runs, pending spawns and seen ids kept (the oldest dropped first).
const MAX_RUNS: usize = 4096;
const MAX_SPAWNS: usize = 1024;
const MAX_SEEN: usize = 16_384;
/// Deepest nesting recorded.
const MAX_DEPTH: u32 = 64;

/// Where a call sits.
#[derive(Debug, Clone, PartialEq)]
pub struct Placement {
    /// The run the call belongs to (the host's run, or a sub-agent's child run).
    pub run_id: String,
    /// The spawning run, for a sub-agent run.
    pub parent_run_id: Option<String>,
    /// The call opened a new child run: the caller records its `run_begin` before the call's usage.
    pub new_child: bool,
    /// A human prompt that is new for this run: (its turn number, its text). The text is for the caller to score
    /// at once and drop; it is never stored here and never uploaded.
    pub new_prompt: Option<(u32, String)>,
}

struct Spawn {
    parent: String,
    tool_use_id: String,
    subagent_type: String,
}

#[derive(Default, Clone, PartialEq)]
struct Tally {
    replans: u32,
    spawns: u32,
    tool_errors: u32,
    retries: u32,
    turns: u32,
    planned: bool,
    plan: Option<[u32; 4]>,
}

struct RunAgg {
    parent: Option<String>,
    subagent_type: String,
    depth: u32,
    tally: Tally,
    /// The last progress snapshot (for re-plan detection).
    last_plan: Option<PlanSnapshot>,
    /// (chat length, last prompt key) of the previous request: the same again is a retry.
    last_sig: Option<(usize, String)>,
    /// (chat length, prompt key) of the prompt that last started a turn (the proxy's `turn_len`/`turn_prompt`).
    turn_sig: Option<(usize, String)>,
    /// The most conversation prompts any request's history carried (numbers the prompt to score; not uploaded).
    prompts_hw: u32,
    /// The tally as last put in an `agent` record.
    sent: Option<Tally>,
}

impl RunAgg {
    fn new(parent: Option<String>, subagent_type: String, depth: u32) -> RunAgg {
        RunAgg { parent, subagent_type, depth, tally: Tally::default(), last_plan: None, last_sig: None, turn_sig: None, prompts_hw: 0, sent: None }
    }
}

/// The run tree and per-run tallies of one runtime.
#[derive(Default)]
pub struct AgentBook {
    runs: HashMap<String, RunAgg>,
    order: VecDeque<String>,
    /// pending spawns by prompt key
    spawns: HashMap<String, VecDeque<Spawn>>,
    n_spawns: usize,
    /// first-message key -> the child run it belongs to
    convs: HashMap<String, String>,
    /// host run -> first-message key of its own conversation
    root_conv: HashMap<String, String>,
    seen_calls: HashSet<String>,
    seen_results: HashSet<String>,
}

/// A label that is safe to upload: plain characters, at most 64.
fn plain_label(s: &str) -> Option<String> {
    (!s.is_empty() && s.len() <= 64 && s.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b':' | b'-')))
        .then(|| s.to_string())
}

fn child_id(parent: &str, tool_use_id: &str) -> String {
    let h = Sha256::digest(format!("{parent}\u{1f}{tool_use_id}").as_bytes());
    let hex: String = h.iter().take(8).map(|b| format!("{b:02x}")).collect();
    let base: String = parent.chars().take(100).collect();
    format!("{base}.sub-{hex}")
}

/// Prompt keys a sub-agent's first request can match: each text piece and all of them joined; the last is the key of
/// the conversation.
fn first_keys(view: &RequestView) -> Vec<String> {
    let Some(first) = view.messages.first() else { return vec![] };
    if first.role != Role::User {
        return vec![];
    }
    let texts = first.stripped_texts();
    if texts.is_empty() {
        return vec![];
    }
    let mut keys: Vec<String> = Vec::with_capacity(texts.len() + 1);
    for t in texts.iter().cloned().chain(std::iter::once(texts.join("\n"))) {
        let k = prompt_key(&t);
        if !keys.contains(&k) {
            keys.push(k);
        }
    }
    keys
}

/// Every call item of a request body: (id, tool name, input) for Anthropic `tool_use` blocks, OpenAI chat
/// `tool_calls` and Responses call items. The input is parsed (a JSON string argument becomes a value).
fn calls_of(body: &Value, responses: bool) -> Vec<(String, String, Value)> {
    let mut out = Vec::new();
    let parse = |v: &Value| match v {
        Value::String(s) => serde_json::from_str::<Value>(s).unwrap_or(Value::Null),
        other => other.clone(),
    };
    if responses {
        let items = body.get("input").or_else(|| body.get("output")).and_then(Value::as_array);
        for it in items.into_iter().flatten() {
            let ty = it.get("type").and_then(Value::as_str).unwrap_or("");
            if matches!(ty, "function_call" | "custom_tool_call") {
                if let (Some(id), Some(name)) = (it.get("call_id").and_then(Value::as_str), it.get("name").and_then(Value::as_str)) {
                    out.push((id.to_string(), name.to_string(), parse(it.get("arguments").or_else(|| it.get("input")).unwrap_or(&Value::Null))));
                }
            }
        }
        return out;
    }
    for m in body.get("messages").and_then(Value::as_array).into_iter().flatten() {
        if m.get("role").and_then(Value::as_str) != Some("assistant") {
            continue;
        }
        for b in m.get("content").and_then(Value::as_array).into_iter().flatten() {
            if b.get("type").and_then(Value::as_str) == Some("tool_use") {
                if let (Some(id), Some(name)) = (b.get("id").and_then(Value::as_str), b.get("name").and_then(Value::as_str)) {
                    out.push((id.to_string(), name.to_string(), b.get("input").cloned().unwrap_or(Value::Null)));
                }
            }
        }
        for c in m.get("tool_calls").and_then(Value::as_array).into_iter().flatten() {
            let f = c.get("function");
            if let (Some(id), Some(name)) = (c.get("id").and_then(Value::as_str), f.and_then(|f| f.get("name")).and_then(Value::as_str)) {
                out.push((id.to_string(), name.to_string(), parse(f.and_then(|f| f.get("arguments")).unwrap_or(&Value::Null))));
            }
        }
    }
    out
}

/// Failed tool results of a request body: (call id). Anthropic `tool_result.is_error`; Responses via the shared rules.
fn failed_results(body: &Value, responses: bool) -> Vec<String> {
    if responses {
        return RequestView::responses_tool_results(body).into_iter().filter(|r| r.is_error).map(|r| r.id).collect();
    }
    let mut out = Vec::new();
    for m in body.get("messages").and_then(Value::as_array).into_iter().flatten() {
        for b in m.get("content").and_then(Value::as_array).into_iter().flatten() {
            if b.get("type").and_then(Value::as_str) == Some("tool_result") && b.get("is_error").and_then(Value::as_bool) == Some(true) {
                if let Some(id) = b.get("tool_use_id").and_then(Value::as_str) {
                    out.push(id.to_string());
                }
            }
        }
    }
    out
}

impl AgentBook {
    /// An empty book.
    pub fn new() -> AgentBook {
        AgentBook::default()
    }

    fn touch(&mut self, run: &str, make: impl FnOnce() -> RunAgg) -> &mut RunAgg {
        if !self.runs.contains_key(run) {
            if self.runs.len() >= MAX_RUNS {
                if let Some(old) = self.order.pop_front() {
                    self.runs.remove(&old);
                }
            }
            self.order.push_back(run.to_string());
            self.runs.insert(run.to_string(), make());
        }
        self.runs.get_mut(run).expect("just inserted")
    }

    fn remember(set: &mut HashSet<String>, id: &str) -> bool {
        if set.len() >= MAX_SEEN {
            set.clear();
        }
        set.insert(id.to_string())
    }

    /// Where a call sits, and the request's own tallies (plan, spawns, failed tool results, retries, turns).
    /// `host_run` is the run the host named (or the request id when it named none: `given` false, a single-call run).
    pub fn observe_request(&mut self, host_run: &str, given: bool, body: &Value, responses: bool) -> Placement {
        let view = if responses { RequestView::from_responses(body) } else { RequestView::from_json(&[], body) };
        let keys = first_keys(&view);
        let conv = keys.last().cloned();
        let mut placement = Placement { run_id: host_run.to_string(), parent_run_id: None, new_child: false, new_prompt: None };
        let known_child = conv.as_ref().and_then(|c| self.convs.get(c)).cloned();
        if let Some(child) = known_child {
            placement.parent_run_id = self.runs.get(&child).and_then(|r| r.parent.clone());
            placement.run_id = child;
        } else if given || self.runs.contains_key(host_run) || !self.spawns.is_empty() {
            let own_conv = self.root_conv.get(host_run).cloned();
            let is_own = match (&own_conv, &conv) {
                (Some(a), Some(b)) => a == b,
                _ => false,
            };
            let spawn = if is_own { None } else { self.take_spawn(&keys) };
            match spawn {
                Some(s) if s.parent != host_run || given => {
                    let child = if given && host_run != s.parent && !self.runs.contains_key(host_run) {
                        host_run.to_string()
                    } else {
                        child_id(&s.parent, &s.tool_use_id)
                    };
                    let depth = self.runs.get(&s.parent).map_or(0, |r| r.depth).saturating_add(1).min(MAX_DEPTH);
                    let parent = s.parent.clone();
                    let st = plain_label(&s.subagent_type).unwrap_or_default();
                    self.touch(&child, || RunAgg::new(Some(parent), st, depth));
                    if let Some(c) = &conv {
                        if self.convs.len() >= MAX_RUNS {
                            self.convs.clear();
                        }
                        self.convs.insert(c.clone(), child.clone());
                    }
                    placement = Placement { run_id: child, parent_run_id: Some(s.parent), new_child: true, new_prompt: None };
                }
                Some(s) => {
                    // the spawner's own call carrying its spawn prompt as first message: not a child
                    self.requeue(s);
                }
                None => {}
            }
            if placement.parent_run_id.is_none() && !self.root_conv.contains_key(host_run) {
                if let Some(c) = &conv {
                    if self.root_conv.len() >= MAX_RUNS {
                        self.root_conv.clear();
                    }
                    self.root_conv.insert(host_run.to_string(), c.clone());
                }
            }
        }
        let run = placement.run_id.clone();
        self.touch(&run, || RunAgg::new(None, String::new(), 0));
        placement.new_prompt = self.observe_history(&run, &view, body, responses);
        placement
    }

    fn take_spawn(&mut self, keys: &[String]) -> Option<Spawn> {
        for k in keys {
            if let Some(q) = self.spawns.get_mut(k) {
                if let Some(s) = q.pop_front() {
                    if q.is_empty() {
                        self.spawns.remove(k);
                    }
                    self.n_spawns = self.n_spawns.saturating_sub(1);
                    return Some(s);
                }
            }
        }
        None
    }

    fn requeue(&mut self, s: Spawn) {
        // an unmatched candidate goes back under no key: the spawn stays consumed (the same prompt text sent by the
        // spawner itself is not evidence of a child)
        drop(s);
    }

    fn observe_history(&mut self, run: &str, view: &RequestView, body: &Value, responses: bool) -> Option<(u32, String)> {
        // spawns and plan snapshots from the request's earlier assistant calls (a history resends them every time)
        let calls = calls_of(body, responses);
        let uses: Vec<ToolUse> = if responses {
            body.get("input").and_then(Value::as_array).into_iter().flatten().filter_map(ToolUse::from_responses_item).collect()
        } else {
            view.tool_uses().cloned().collect()
        };
        for (id, name, input) in &calls {
            if PLAN_TOOLS.contains(&name.as_str()) && Self::remember(&mut self.seen_calls, id) {
                if let Some(snap) = snapshot_of(name, input) {
                    self.apply_plan(run, snap);
                }
            }
        }
        self.note_spawns(run, &uses);
        for id in failed_results(body, responses) {
            if Self::remember(&mut self.seen_results, &id) {
                if let Some(r) = self.runs.get_mut(run) {
                    r.tally.tool_errors = r.tally.tool_errors.saturating_add(1);
                }
            }
        }
        let sig = (view.chat_length(), view.last_chat().map(|m| prompt_key(&m.stripped_texts().join("\n"))).unwrap_or_default());
        let prompts = u32::try_from(view.prompt_count()).unwrap_or(u32::MAX);
        // The run row's `turns`, as the proxy counts it (cc_runs::tracker `new_turn`): a request of a main (tool-bearing)
        // conversation starts a turn when its last message is a conversation prompt (human or agent_message) that is not
        // the previous turn's prompt resent unchanged; a sub-agent's first request starts its one turn. Counted from
        // the requests seen, never stored: only the integer leaves.
        let starts = view.is_main
            && view.last_chat().and_then(|m| m.prompt_kind()).is_some_and(|k| is_turn_kind(k.0));
        let mut new_prompt = None;
        if let Some(r) = self.runs.get_mut(run) {
            if r.last_sig.as_ref() == Some(&sig) && sig.0 > 0 {
                r.tally.retries = r.tally.retries.saturating_add(1);
            }
            if r.parent.is_some() {
                r.tally.turns = r.tally.turns.max(1);
            } else if starts && r.turn_sig.as_ref() != Some(&sig) {
                r.tally.turns = r.tally.turns.saturating_add(1);
                r.turn_sig = Some(sig.clone());
            }
            r.last_sig = Some(sig);
            // a human prompt that raises the run's prompt count is a new prompt to score (once per turn)
            if prompts > r.prompts_hw && view.last_chat().and_then(|m| m.prompt_kind()).is_some_and(|k| k.0 == "human") {
                let text = view.last_chat().map(|m| m.stripped_texts().join("\n")).unwrap_or_default();
                if !text.is_empty() {
                    new_prompt = Some((prompts, text));
                }
            }
            r.prompts_hw = r.prompts_hw.max(prompts);
        }
        new_prompt
    }

    fn apply_plan(&mut self, run: &str, snap: PlanSnapshot) {
        let Some(r) = self.runs.get_mut(run) else { return };
        r.tally.planned = true;
        if snap.kind != PlanKind::Proposed {
            if let Some(prev) = &r.last_plan {
                r.tally.replans = r.tally.replans.saturating_add(plan_metrics(&[prev.clone(), snap.clone()]).replans);
            }
            r.tally.plan = Some([snap.pending, snap.in_progress, snap.completed, snap.other]);
            r.last_plan = Some(snap);
        }
    }

    fn note_spawns(&mut self, run: &str, uses: &[ToolUse]) {
        for t in uses {
            let is_agent = SUBAGENT_TOOLS.contains(&t.name.as_str()) || RESPONSES_AGENT_TOOLS.contains(&t.name.as_str());
            let Some(prompt) = t.prompt.as_deref().filter(|_| is_agent) else { continue };
            if strip_reminders(prompt).is_empty() || t.id.is_empty() || t.id.chars().count() > 128 {
                continue;
            }
            if !Self::remember(&mut self.seen_calls, &t.id) {
                continue;
            }
            if self.n_spawns >= MAX_SPAWNS {
                self.spawns.clear();
                self.n_spawns = 0;
            }
            self.spawns.entry(prompt_key(prompt)).or_default().push_back(Spawn {
                parent: run.to_string(),
                tool_use_id: t.id.clone(),
                subagent_type: t.subagent_type.clone().unwrap_or_default(),
            });
            self.n_spawns += 1;
            if let Some(r) = self.runs.get_mut(run) {
                r.tally.spawns = r.tally.spawns.saturating_add(1);
            }
        }
    }

    /// Tool calls of a reply (Anthropic content blocks, whole): queue sub-agent spawns before the sub-agent's first
    /// request can arrive, and take plan snapshots. Blocks that are not `tool_use` are ignored.
    pub fn observe_reply_blocks(&mut self, run: &str, blocks: &[Value]) {
        let mut uses = Vec::new();
        for b in blocks {
            let Some(tu) = ToolUse::from_block(b) else { continue };
            if PLAN_TOOLS.contains(&tu.name.as_str()) && Self::remember(&mut self.seen_calls, &format!("plan:{}", tu.id)) {
                if let Some(snap) = snapshot_of(&tu.name, b.get("input").unwrap_or(&Value::Null)) {
                    self.touch(run, || RunAgg::new(None, String::new(), 0));
                    self.apply_plan(run, snap);
                }
            }
            uses.push(tu);
        }
        if !uses.is_empty() {
            self.touch(run, || RunAgg::new(None, String::new(), 0));
            self.note_spawns(run, &uses);
        }
    }

    /// The `run_begin` of a child run (`parent_run_id` links it), or None for a root.
    pub fn run_begin(&self, run: &str, client: &str) -> Option<Value> {
        let r = self.runs.get(run)?;
        let parent = r.parent.as_ref()?;
        let mut v = json!({"kind": "run_begin", "run_id": run, "parent_run_id": parent});
        if !client.is_empty() {
            v["client"] = json!(client);
        }
        Some(v)
    }

    /// The `agent` record of a run when its tallies changed since the last one (counts, labels and a bool only).
    pub fn agent_record(&mut self, run: &str) -> Option<Value> {
        let r = self.runs.get_mut(run)?;
        if r.sent.as_ref() == Some(&r.tally) {
            return None;
        }
        let t = r.tally.clone();
        let mut v = json!({"kind": "agent", "run_id": run, "replans": t.replans, "spawns": t.spawns, "depth": r.depth,
                           "tool_errors": t.tool_errors, "retries": t.retries, "turns": t.turns, "planned": t.planned});
        if let Some(p) = &r.parent {
            v["parent_run_id"] = json!(p);
        }
        if !r.subagent_type.is_empty() {
            v["subagent_type"] = json!(r.subagent_type);
        }
        if let Some([pending, in_progress, completed, other]) = t.plan.filter(|p| p.iter().sum::<u32>() > 0) {
            v["plan"] = json!({"pending": pending, "in_progress": in_progress, "completed": completed, "other": other});
        }
        r.sent = Some(t);
        Some(v)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn task_block(id: &str, prompt: &str, ty: &str) -> Value {
        json!({"type": "tool_use", "id": id, "name": "Task", "input": {"prompt": prompt, "subagent_type": ty, "description": "do it"}})
    }

    fn req(first: &str, extra: Vec<Value>) -> Value {
        let mut messages = vec![json!({"role": "user", "content": first})];
        messages.extend(extra);
        json!({"model": "claude-x", "tools": [{"name": "Task"}], "messages": messages})
    }

    #[test]
    fn agent_two_spawns_give_two_children_with_parent_links() {
        let mut b = AgentBook::new();
        let root = b.observe_request("run_main", true, &req("build the thing", vec![]), false);
        assert_eq!((root.run_id.as_str(), root.parent_run_id.is_none(), root.new_child), ("run_main", true, false));
        // the main agent's reply spawns two sub-agents (streamed or whole: both end in whole blocks)
        b.observe_reply_blocks("run_main", &[task_block("tu1", "explore the repo", "Explore"), task_block("tu2", "write the tests", "general-purpose")]);
        let c1 = b.observe_request("run_main", true, &req("explore the repo", vec![]), false);
        let c2 = b.observe_request("run_main", true, &req("write the tests", vec![]), false);
        assert!(c1.new_child && c2.new_child && c1.run_id != c2.run_id);
        assert_eq!(c1.parent_run_id.as_deref(), Some("run_main"));
        assert_eq!(c2.parent_run_id.as_deref(), Some("run_main"));
        // the child's later calls stay on the child
        let again = b.observe_request("run_main", true, &req("explore the repo", vec![json!({"role": "assistant", "content": "ok"})]), false);
        assert_eq!((again.run_id.clone(), again.new_child), (c1.run_id.clone(), false));
        let begin = b.run_begin(&c1.run_id, "anthropic").unwrap();
        assert_eq!(begin["parent_run_id"], "run_main");
        assert_eq!(begin["client"], "anthropic");
        assert!(b.run_begin("run_main", "anthropic").is_none());
        // the main run records two spawns; each child its type, depth 1 and the parent
        let m = b.agent_record("run_main").unwrap();
        assert_eq!((m["spawns"].as_u64(), m["depth"].as_u64()), (Some(2), Some(0)));
        let k = b.agent_record(&c1.run_id).unwrap();
        assert_eq!((k["subagent_type"].as_str(), k["depth"].as_u64(), k["parent_run_id"].as_str()), (Some("Explore"), Some(1), Some("run_main")));
    }

    #[test]
    fn agent_a_host_named_child_run_keeps_its_own_id() {
        let mut b = AgentBook::new();
        b.observe_request("run_main", true, &req("go", vec![]), false);
        b.observe_reply_blocks("run_main", &[task_block("tu1", "sub work", "Plan")]);
        let c = b.observe_request("run_sub", true, &req("sub work", vec![]), false);
        assert_eq!((c.run_id.as_str(), c.parent_run_id.as_deref(), c.new_child), ("run_sub", Some("run_main"), true));
    }

    #[test]
    fn agent_the_spawners_own_call_is_not_its_child() {
        let mut b = AgentBook::new();
        b.observe_request("run_main", true, &req("same words", vec![]), false);
        b.observe_reply_blocks("run_main", &[task_block("tu1", "same words", "x")]);
        let again = b.observe_request("run_main", true, &req("same words", vec![json!({"role": "assistant", "content": "a"})]), false);
        assert_eq!((again.run_id.as_str(), again.new_child), ("run_main", false));
    }

    #[test]
    fn agent_plan_counts_replans_and_no_text() {
        let mut b = AgentBook::new();
        let todo = |items: &[(&str, &str)]| {
            json!({"type": "tool_use", "id": format!("t{}", items.len()), "name": "TodoWrite",
                   "input": {"todos": items.iter().map(|(c, s)| json!({"content": c, "status": s})).collect::<Vec<_>>()}})
        };
        b.observe_request("r", true, &req("plan it", vec![]), false);
        b.observe_reply_blocks("r", &[todo(&[("secret title one", "in_progress"), ("secret title two", "pending")])]);
        b.observe_reply_blocks("r", &[todo(&[("secret title one", "completed"), ("secret title two", "in_progress"), ("secret three", "pending")])]);
        let v = b.agent_record("r").unwrap();
        assert_eq!(v["plan"], json!({"pending": 1, "in_progress": 1, "completed": 1, "other": 0}));
        assert_eq!((v["replans"].as_u64(), v["planned"].as_bool()), (Some(1), Some(true)));
        let text = v.to_string();
        assert!(!text.contains("secret"), "{text}");
        // unchanged: no second record
        assert!(b.agent_record("r").is_none());
    }

    #[test]
    fn agent_history_is_counted_once_and_failed_results_retries_and_turns() {
        let mut b = AgentBook::new();
        let hist = vec![
            json!({"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "TodoWrite",
                    "input": {"todos": [{"content": "x", "status": "pending"}]}}]}),
            json!({"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": true, "content": "boom"}]}),
        ];
        let body = req("hello", hist);
        b.observe_request("r", true, &body, false);
        b.observe_request("r", true, &body, false); // the same request again: a retry, nothing counted twice
        let v = b.agent_record("r").unwrap();
        assert_eq!((v["tool_errors"].as_u64(), v["retries"].as_u64(), v["turns"].as_u64()), (Some(1), Some(1), Some(0)));
        assert_eq!(v["plan"]["pending"], 1);
        assert_eq!(v["replans"], 0);
    }

    fn turns_of(b: &mut AgentBook, run: &str) -> u64 {
        b.agent_record(run).map_or(u64::MAX, |v| v["turns"].as_u64().unwrap_or(u64::MAX))
    }

    fn tool_loop(prompt: &str, n: usize) -> Value {
        let mut m = vec![json!({"role": "user", "content": prompt})];
        for i in 0..n {
            m.push(json!({"role": "assistant", "content": [{"type": "tool_use", "id": format!("u{i}"), "name": "Read", "input": {}}]}));
            m.push(json!({"role": "user", "content": [{"type": "tool_result", "tool_use_id": format!("u{i}"), "content": "ok"}]}));
        }
        json!({"model": "m", "tools": [{"name": "Read"}], "messages": m})
    }

    #[test]
    fn turns_count_started_prompts_like_the_proxy_not_calls() {
        let mut b = AgentBook::new();
        // one prompt, then a three-call tool loop: one turn
        for n in 0..3 {
            b.observe_request("r", true, &tool_loop("fix the bug", n), false);
        }
        assert_eq!(turns_of(&mut b, "r"), 1);
        // the same request resent (retry): still one turn
        b.observe_request("r", true, &tool_loop("fix the bug", 2), false);
        // a second prompt on a longer history: the second turn, however many calls follow
        let mut second = tool_loop("fix the bug", 2);
        second["messages"].as_array_mut().unwrap().push(json!({"role": "user", "content": "now the tests"}));
        b.observe_request("r", true, &second, false);
        let mut later = second.clone();
        let m = later["messages"].as_array_mut().unwrap();
        m.push(json!({"role": "assistant", "content": [{"type": "tool_use", "id": "z", "name": "Read", "input": {}}]}));
        m.push(json!({"role": "user", "content": [{"type": "tool_result", "tool_use_id": "z", "content": "ok"}]}));
        b.observe_request("r", true, &later, false);
        assert_eq!(turns_of(&mut b, "r"), 2);
    }

    #[test]
    fn turns_are_zero_without_tools_and_one_for_a_subagent_as_the_proxy_counts() {
        let mut b = AgentBook::new();
        b.observe_request("plain", true, &json!({"model": "m", "messages": [{"role": "user", "content": "hi"}]}), false);
        assert_eq!(turns_of(&mut b, "plain"), 0); // not a main request: the proxy starts no turn either
        // Responses `input`: a prompt then a function_call_output is one turn
        let r1 = json!({"model": "m", "tools": [{"type": "function", "name": "x"}], "input": [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "do it"}]}]});
        b.observe_request("resp", true, &r1, true);
        let r2 = json!({"model": "m", "tools": [{"type": "function", "name": "x"}], "input": [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "do it"}]},
            {"type": "function_call", "call_id": "c", "name": "x", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "c", "output": "ok"}]});
        b.observe_request("resp", true, &r2, true);
        assert_eq!(turns_of(&mut b, "resp"), 1);
    }

    #[test]
    fn agent_responses_bodies_give_the_same_record() {
        let mut b = AgentBook::new();
        let body = json!({"model": "gpt-x", "input": [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "go"}]},
            {"type": "function_call", "call_id": "c1", "name": "update_plan",
             "arguments": "{\"plan\":[{\"step\":\"a\",\"status\":\"completed\"},{\"step\":\"b\",\"status\":\"pending\"}]}"},
            {"type": "function_call_output", "call_id": "c1", "status": "failed", "output": "x"}]});
        b.observe_request("r", true, &body, true);
        let v = b.agent_record("r").unwrap();
        assert_eq!(v["plan"], json!({"pending": 1, "in_progress": 0, "completed": 1, "other": 0}));
        assert_eq!((v["tool_errors"].as_u64(), v["planned"].as_bool()), (Some(1), Some(true)));
    }

    #[test]
    fn agent_a_label_that_is_not_plain_is_dropped() {
        let mut b = AgentBook::new();
        b.observe_request("r", true, &req("go", vec![]), false);
        b.observe_reply_blocks("r", &[task_block("tu1", "work", "Fix the login bug in auth.py")]);
        let c = b.observe_request("r", true, &req("work", vec![]), false);
        let v = b.agent_record(&c.run_id).unwrap();
        assert!(v.get("subagent_type").is_none());
    }

    #[test]
    fn agent_a_new_human_prompt_is_handed_out_once_per_turn() {
        let mut b = AgentBook::new();
        let p1 = b.observe_request("r", true, &req("please add a retry to the client", vec![]), false);
        assert_eq!(p1.new_prompt, Some((1, "please add a retry to the client".to_string())));
        // the same request again (a retry) and a tool-loop request add no new turn
        assert!(b.observe_request("r", true, &req("please add a retry to the client", vec![]), false).new_prompt.is_none());
        let hist = vec![json!({"role": "assistant", "content": "done"}), json!({"role": "user", "content": "now the tests"})];
        let p2 = b.observe_request("r", true, &req("please add a retry to the client", hist), false);
        assert_eq!(p2.new_prompt.map(|p| p.0), Some(2));
    }

    #[test]
    fn agent_book_caps_drop_the_oldest_and_never_grow() {
        let mut b = AgentBook::new();
        for i in 0..(MAX_RUNS + 50) {
            b.observe_request(&format!("run_{i}"), true, &req(&format!("prompt number {i}"), vec![]), false);
        }
        assert!(b.runs.len() <= MAX_RUNS && b.order.len() <= MAX_RUNS);
        assert!(!b.runs.contains_key("run_0"), "the oldest run was dropped");
        assert!(b.runs.contains_key(&format!("run_{}", MAX_RUNS + 49)));
        // spawn queue: past the cap it is cleared (a link can be lost), never larger than the cap
        let mut c = AgentBook::new();
        c.observe_request("root", true, &req("go", vec![]), false);
        for i in 0..(MAX_SPAWNS + 10) {
            c.observe_reply_blocks("root", &[task_block(&format!("tu{i}"), &format!("sub prompt {i}"), "x")]);
        }
        assert!(c.n_spawns <= MAX_SPAWNS);
        // a run with no plan sends no `plan` key (an empty tally is not a plan)
        let mut d = AgentBook::new();
        d.observe_request("r", true, &req("go", vec![]), false);
        d.observe_reply_blocks("r", &[json!({"type": "tool_use", "id": "t1", "name": "TodoWrite", "input": {"todos": []}})]);
        let v = d.agent_record("r").unwrap();
        assert!(v.get("plan").is_none() && v["planned"] == true);
    }
}
