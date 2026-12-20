//! The run tracker: maps every request to a run (Claude Code session), a turn and, for subagents, a parent run.
//!
//! Turn numbers survive a restart of the host process: the first main request of a root run in this process that
//! ends in a human prompt *places* the numbering from the stored turn (the optional turn seed) and the number of
//! conversation prompts in the history; tool-loop requests before it only raise the turn.
//!
//! A turn is a *conversation* turn: it starts on a prompt typed by a person (`human`) or sent by another agent
//! session (`agent_message`), see [`crate::text::is_turn_kind`]. Machine prompts that Claude Code also sends as
//! role=user text (task notifications, command output, hooks, nudges, continued-session summaries) do not start a
//! turn: they belong to the turn they arrive in and only set `prompt_kind` on their request. `human_turns` and
//! `agent_turns` count the two kinds of turn start separately.

use crate::ids::{child_run_id, fallback_run_id, session_id, workspace_run_id, DEFAULT_WORKSPACE};
use crate::text::{agent_label, is_turn_kind, prompt_key, strip_reminders, take_chars};
use crate::view::{RequestView, Role, ToolUse};
use std::collections::{BTreeMap, HashMap, HashSet, VecDeque};
use std::hash::Hash;
use std::sync::{Mutex, MutexGuard};

/// Tool names that spawn a subagent.
const SUBAGENT_TOOLS: [&str; 2] = ["Task", "Agent"];
/// Responses-API (Codex) tool names that spawn a sub-agent. Deliberately EMPTY: no Codex delegation tool name
/// was found in the repo's code, docs, fixtures or tests (plan Decision 22 harvest; no database queried), and
/// none is invented. It must be filled from live traffic at the deploy-gated Task 17 step 6. While empty a
/// Codex run gets no child run (and no error). A listed call links like Task/Agent: it needs a string
/// `prompt` in its parsed arguments.
pub const RESPONSES_AGENT_TOOLS: &[&str] = &[];
/// Client-supplied tool_use ids longer than this (in chars) are ignored.
const MAX_TOOL_USE_ID: usize = 128;
/// Pending spawns per (scope, prompt); the oldest is dropped first.
const MAX_SPAWN_QUEUE: usize = 32;
/// Models remembered per run.
const MAX_MODELS: usize = 64;
/// Model names are cut to this many chars.
const MODEL_LEN: usize = 100;
/// Seeds are accepted in `1..MAX_SEED`.
const MAX_SEED: u32 = 10_000_000;

/// Where a request sits: its run, turn and (for subagents) parent run.
#[derive(Debug, Clone, PartialEq)]
pub struct RunContext {
    /// The run id (the session id, a fallback conversation id, or a subagent's child id).
    pub run_id: String,
    /// The spawning run for a subagent run.
    pub parent_run_id: Option<String>,
    /// The spawning tool_use id for a subagent run ("" otherwise).
    pub tool_use_id: String,
    /// The Claude Code session id ("" when the request has none).
    pub session_id: String,
    /// The run's current turn (0 before any prompt).
    pub turn_seq: u32,
    /// This request starts a new turn (for a subagent: its first request).
    pub new_turn: bool,
    /// First request of the run in this process (counted requests only).
    pub first_request: bool,
    /// Title of the run: produced on the first new turn of a root run that has human words (until one did), or
    /// for a subagent's first request. Empty otherwise.
    pub title: String,
    /// Kind of this turn's prompt (see [`crate::text::classify_prompt`]); "" when the request starts no turn.
    pub prompt_kind: String,
    /// Sender name of a cross-session prompt ("" otherwise).
    pub prompt_sender: String,
    /// This request starts a human turn (a root run's new turn whose prompt is `human`, see
    /// [`crate::text::human_turn`]).
    pub human_turn: bool,
    /// Root runs: human turns started so far (placed from the history after a restart; 0 for subagents).
    pub human_turns: u32,
    /// Root runs: turns started by an `agent_message` (another agent session), kept apart from human turns so loops
    /// of agent messages stay visible.
    pub agent_turns: u32,
    /// The request was counted (false for count_tokens peeks).
    pub counted: bool,
    /// First counted request on this model in this run: a cold start, so a cache write is no miss.
    pub first_for_model: bool,
    /// The run's current turn prompt sent again with the turn start's message count (root runs, counted only).
    pub retry: bool,
    /// Subagent runs: the spawning call's `description` ("" otherwise).
    pub agent_name: String,
    /// Subagent runs: the spawning call's `subagent_type` ("" otherwise).
    pub agent_type: String,
}

/// Highest turn already recorded for a run by an earlier process (`None` = unknown). Called at most once per root
/// run and process, never under the tracker's lock.
pub type TurnSeed = Box<dyn Fn(&str) -> Option<u32> + Send + Sync>;

struct RunState {
    parent_run_id: Option<String>,
    tool_use_id: String,
    /// Spawn scope: the session id, prefixed with `<workspace>\u{1f}` outside the default workspace.
    session: String,
    turn_seq: u32,
    /// Prompt key of the user text that started the current turn.
    turn_prompt: String,
    /// User/assistant messages in the request that started the current turn.
    turn_len: usize,
    requests: u64,
    models_seen: HashSet<String>,
    agent_name: String,
    agent_type: String,
    /// Root runs: the turn numbering was placed from the history (first main counted request that ends in a
    /// prompt; tool-loop requests before it only raise the turn).
    placed: bool,
    /// Root runs: a non-empty title was produced in this process (later turns stop titling).
    titled: bool,
    human_turns: u32,
    agent_turns: u32,
}

impl RunState {
    fn new(parent: Option<String>, tool_use_id: String, turn_seq: u32, session: String, label: (String, String)) -> Self {
        RunState {
            parent_run_id: parent,
            tool_use_id,
            session,
            turn_seq,
            turn_prompt: String::new(),
            turn_len: 0,
            requests: 0,
            models_seen: HashSet::new(),
            agent_name: label.0,
            agent_type: label.1,
            placed: false,
            titled: false,
            human_turns: 0,
            agent_turns: 0,
        }
    }
}

/// Insertion-ordered bounded map: `put` and `touch` move an entry to the end, the oldest is evicted past `cap`.
struct Lru<K, V> {
    map: HashMap<K, (V, u64)>,
    order: BTreeMap<u64, K>,
    tick: u64,
    cap: usize,
}

impl<K: Hash + Eq + Clone, V> Lru<K, V> {
    fn new(cap: usize) -> Self {
        Lru { map: HashMap::new(), order: BTreeMap::new(), tick: 0, cap }
    }
    fn contains(&self, k: &K) -> bool {
        self.map.contains_key(k)
    }
    /// Look up without changing the order.
    fn peek(&self, k: &K) -> Option<&V> {
        self.map.get(k).map(|(v, _)| v)
    }
    /// Mutable look up without changing the order.
    fn peek_mut(&mut self, k: &K) -> Option<&mut V> {
        self.map.get_mut(k).map(|(v, _)| v)
    }
    /// Look up and move to the end.
    fn touch(&mut self, k: &K) -> Option<&mut V> {
        self.tick += 1;
        let tick = self.tick;
        let (v, stamp) = self.map.get_mut(k)?;
        self.order.remove(stamp);
        *stamp = tick;
        self.order.insert(tick, k.clone());
        Some(v)
    }
    fn put(&mut self, k: K, v: V) {
        if let Some((_, stamp)) = self.map.get(&k) {
            self.order.remove(stamp);
        }
        self.tick += 1;
        self.order.insert(self.tick, k.clone());
        self.map.insert(k, (v, self.tick));
        while self.map.len() > self.cap {
            let Some((_, old)) = self.order.pop_first() else { break };
            self.map.remove(&old);
        }
    }
    fn remove(&mut self, k: &K) {
        if let Some((_, stamp)) = self.map.remove(k) {
            self.order.remove(&stamp);
        }
    }
}

type SpawnEntry = (String, String, u32, (String, String)); // root run, tool_use id, root turn, (name, type)

struct Inner {
    seeds: Lru<String, u32>,
    convs: Lru<(String, String), String>,
    runs: Lru<String, RunState>,
    /// (scope, prompt key) -> pending spawns. scope = the root run's session id ("" for a root without one),
    /// prefixed with `<workspace>\u{1f}` outside the default workspace, or the root run id when the root's state
    /// has been evicted.
    spawns: Lru<(String, String), VecDeque<SpawnEntry>>,
    seen_tools: Lru<String, ()>,
}

impl Inner {
    /// The state of `run_id`, created when missing; moved to the end of the order.
    fn state(&mut self, run_id: &str, init: impl FnOnce() -> RunState) -> &mut RunState {
        let key = run_id.to_string();
        if self.runs.contains(&key) {
            self.runs.touch(&key);
        } else {
            self.runs.put(key.clone(), init());
        }
        self.runs.peek_mut(&key).expect("state just inserted")
    }

    /// Link a subagent's first request to a pending spawn noted under `session` (its spawn scope) or, when given,
    /// under `evicted` (the id its root run would have: spawns of a root whose state was evicted are scoped by the
    /// root's id). The new run's state keeps `session` as its scope.
    fn link_subagent(&mut self, session: &str, evicted: Option<&str>, keys: &[String]) -> Option<String> {
        let scopes = std::iter::once(session).chain(evicted);
        for (sc, k) in scopes.flat_map(|sc| keys.iter().map(move |k| (sc, k))) {
            let qk = (sc.to_string(), k.clone());
            let Some(q) = self.spawns.peek_mut(&qk) else { continue };
            let Some((root, tid, turn, label)) = q.pop_front() else { continue };
            if q.is_empty() {
                self.spawns.remove(&qk);
            }
            // A parent that is not a UUID cannot name a child: the spawn is unlinkable, skip it.
            let Some(rid) = child_run_id(&root, &tid) else { continue };
            self.state(&rid, || RunState::new(Some(root.clone()), tid.clone(), turn, session.to_string(), label));
            return Some(rid);
        }
        None
    }
}

/// Maps each request to its run, turn and (for subagents) parent run. Thread-safe and bounded.
pub struct RunIdentity {
    inner: Mutex<Inner>,
    turn_seed: Option<TurnSeed>,
}

/// Prompt keys a subagent's first request can match: each text piece, and all of them joined.
fn link_keys(view: &RequestView) -> Vec<String> {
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

impl RunIdentity {
    /// `max_tracked` bounds every table (at least 1). `turn_seed(run_id)` is the highest turn an earlier process
    /// recorded for a root run, so a restart continues the numbering; `None` (or a value outside
    /// `1..10_000_000`) means start from 0.
    pub fn new(max_tracked: usize, turn_seed: Option<TurnSeed>) -> RunIdentity {
        let cap = max_tracked.max(1);
        RunIdentity {
            inner: Mutex::new(Inner {
                seeds: Lru::new(cap),
                convs: Lru::new(cap),
                runs: Lru::new(cap),
                spawns: Lru::new(cap),
                seen_tools: Lru::new(cap),
            }),
            turn_seed,
        }
    }

    fn lock(&self) -> MutexGuard<'_, Inner> {
        self.inner.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Run of one request. `count == false` (count_tokens) links without counting a request or turn.
    pub fn resolve(&self, view: &RequestView, conv_key: &str, count: bool) -> RunContext {
        self.resolve_in(view, conv_key, count, None)
    }

    /// [`Self::resolve`] for a request in `workspace`. Outside the default workspace (`None` or
    /// [`DEFAULT_WORKSPACE`] keep today's ids byte for byte) the conversation key and subagent linking are scoped
    /// to the workspace and the root run id is [`workspace_run_id`], so one session used from two workspaces gives
    /// two runs. `RunContext::session_id` stays the raw session id.
    pub fn resolve_in(&self, view: &RequestView, conv_key: &str, count: bool, workspace: Option<&str>) -> RunContext {
        let session = session_id(view.session_header.as_deref(), view.user_id.as_deref()).unwrap_or_default();
        let ws = workspace.filter(|w| *w != DEFAULT_WORKSPACE);
        let (scope, root_id) = match ws {
            Some(w) => (format!("{w}\u{1f}{session}"), workspace_run_id(w, &session, conv_key)),
            None if session.is_empty() => (String::new(), fallback_run_id(conv_key)),
            None => (session.clone(), session.clone()),
        };
        let last = view.last_chat();
        // Text work (reminder stripping, classifying, hashing) happens before taking the lock.
        let last_kind = last.filter(|_| view.is_main).and_then(|m| m.prompt_kind());
        // Only a conversation prompt (human or agent_message) starts a turn.
        let turn_key = last
            .filter(|_| last_kind.as_ref().is_some_and(|k| is_turn_kind(k.0)))
            .map(|m| prompt_key(&m.stripped_texts().join("\n")));
        let is_human = last_kind.as_ref().is_some_and(|k| k.0 == "human");
        let n_chat = view.chat_length();
        let key = (scope.clone(), conv_key.to_string());
        let model = take_chars(&view.model, MODEL_LEN);

        let (known, root_guess, ask, need_count) = {
            let g = self.lock();
            let known = g.convs.contains(&key);
            // A root run this process has not seen yet: ask (once) where its turn numbering stopped.
            let root_guess = (!known).then(|| root_id.clone());
            let ask = self.turn_seed.is_some()
                && root_guess.as_ref().is_some_and(|r| !g.runs.contains(r) && !g.seeds.contains(r));
            let run0 = g.convs.peek(&key).or(root_guess.as_ref());
            let st0 = run0.and_then(|r| g.runs.peek(r));
            // The history's prompt count is only needed until a root run's numbering is placed.
            let need_count = count && view.is_main && st0.is_none_or(|s| s.parent_run_id.is_none() && !s.placed);
            (known, root_guess, ask, need_count)
        };
        let keys = if known { vec![] } else { link_keys(view) };
        let counts = need_count.then(|| {
            let (h, a) = view.turn_prompt_counts();
            (u32::try_from(h).unwrap_or(u32::MAX), u32::try_from(a).unwrap_or(u32::MAX))
        });
        let prompts = counts.map(|(h, a)| h.saturating_add(a));
        if ask {
            if let Some(r) = &root_guess {
                self.ask_seed(r);
            }
        }

        let (run_id, parent, tool_use_id, turn_seq, new_turn, first, first_for_model, retry, agent_name, agent_type, titled);
        let (human_turns, agent_turns);
        {
            let mut g = self.lock();
            let rid = match g.convs.touch(&key) {
                Some(r) => r.clone(),
                None => {
                    // A workspace root evicted from state noted its spawns under its run id, not the scope (for a
                    // session root outside a workspace the two are the same).
                    let evicted = ws.filter(|_| !session.is_empty()).map(|_| root_id.as_str());
                    let rid = g.link_subagent(&scope, evicted, &keys).unwrap_or_else(|| root_id.clone());
                    g.convs.put(key, rid.clone());
                    rid
                }
            };
            let seed = g.seeds.peek(&rid).copied().unwrap_or(0);
            let st = g.state(&rid, || RunState::new(None, String::new(), seed, scope.clone(), Default::default()));
            first = st.requests == 0;
            let (mut nt, mut ft, mut rt) = (false, false, false);
            if count {
                st.requests += 1;
                if !st.models_seen.contains(&model) && st.models_seen.len() < MAX_MODELS {
                    st.models_seen.insert(model.clone());
                    ft = true;
                }
                if st.parent_run_id.is_some() {
                    nt = first;
                } else if let (Some(p), false) = (prompts, st.placed) {
                    // Main requests of this run in this process before its numbering is placed: never below the
                    // stored turn (the seed). A prompt places the numbering: always a new turn
                    // max(seed + 1, prompts) (a gap is harmless, a merge is not). A tool loop only raises the
                    // turn to the history's prompt count and leaves the run unplaced: after a restart a running
                    // subagent's request (no spawn left to link it) is filed under the root with the subagent's
                    // short history, and must not fix the root's numbering.
                    let stored = st.turn_seq;
                    match &turn_key {
                        Some(tk) => {
                            st.placed = true;
                            // The history's prompts (this one included) place the per-kind counts.
                            if let Some((h, a)) = counts {
                                st.human_turns = st.human_turns.max(h);
                                st.agent_turns = st.agent_turns.max(a);
                            }
                            st.turn_seq = stored.saturating_add(1).max(p);
                            st.turn_prompt = tk.clone();
                            st.turn_len = n_chat;
                            nt = true;
                        }
                        None => st.turn_seq = stored.max(p),
                    }
                } else if let Some(tk) = &turn_key {
                    if *tk != st.turn_prompt || n_chat != st.turn_len {
                        // A new prompt, or the same text in a different history: typed again after a reply
                        // (grew), or after /compact (shrank). A retry resends the very same messages.
                        st.turn_seq = st.turn_seq.saturating_add(1);
                        st.turn_prompt = tk.clone();
                        st.turn_len = n_chat;
                        nt = true;
                        if is_human {
                            st.human_turns = st.human_turns.saturating_add(1);
                        } else {
                            st.agent_turns = st.agent_turns.saturating_add(1);
                        }
                    } else {
                        rt = true; // the turn's request sent again: same prompt, no message added since
                    }
                }
            }
            new_turn = nt;
            first_for_model = ft;
            retry = rt;
            parent = st.parent_run_id.clone();
            tool_use_id = st.tool_use_id.clone();
            turn_seq = st.turn_seq;
            agent_name = st.agent_name.clone();
            agent_type = st.agent_type.clone();
            titled = st.titled;
            human_turns = st.human_turns;
            agent_turns = st.agent_turns;
            run_id = rid;
        }
        // A root run's prompt kind: on the request that starts a turn, and on a counted request whose last message
        // is a machine prompt (which starts no turn), so that prompt is still recorded.
        let (prompt_kind, prompt_sender) = last_kind
            .filter(|k| parent.is_none() && (new_turn || (count && !is_turn_kind(k.0))))
            .unwrap_or_default();
        let human_turn = new_turn && parent.is_none() && is_human;
        let title = if new_turn && parent.is_some() {
            view.messages.first().map(|m| m.title()).unwrap_or_default()
        } else if new_turn && !titled {
            last.map(|m| m.title()).unwrap_or_default()
        } else {
            String::new()
        };
        if !title.is_empty() && parent.is_none() {
            if let Some(st) = self.lock().runs.peek_mut(&run_id) {
                st.titled = true;
            }
        }
        let ctx = RunContext {
            run_id,
            parent_run_id: parent,
            tool_use_id,
            session_id: session,
            turn_seq,
            new_turn,
            first_request: first && count,
            title,
            prompt_kind: prompt_kind.to_string(),
            prompt_sender,
            human_turn,
            human_turns,
            agent_turns,
            counted: count,
            first_for_model,
            retry,
            agent_name,
            agent_type,
        };
        self.note_spawn_iter(&ctx.run_id, view.tool_uses());
        ctx
    }

    /// Record `turn_seed(run_id)` (0 when unknown or invalid). Called without the lock held.
    fn ask_seed(&self, run_id: &str) {
        let v = self.turn_seed.as_ref().and_then(|f| f(run_id));
        let base = v.filter(|v| (1..MAX_SEED).contains(v)).unwrap_or(0);
        let mut g = self.lock();
        if !g.seeds.contains(&run_id.to_string()) {
            g.seeds.put(run_id.to_string(), base);
        }
    }

    /// Remember Task/Agent tool_use blocks issued by `run_id` so the subagent's first request links to them.
    /// Fed with request history, streamed tool_use blocks and JSON responses.
    pub fn note_spawns(&self, run_id: &str, tool_uses: &[ToolUse]) {
        self.note_spawn_iter(run_id, tool_uses.iter());
    }

    fn note_spawn_iter<'a>(&self, run_id: &str, tool_uses: impl Iterator<Item = &'a ToolUse>) {
        let cands: Vec<&ToolUse> = tool_uses
            .filter(|t| {
                (SUBAGENT_TOOLS.contains(&t.name.as_str()) || RESPONSES_AGENT_TOOLS.contains(&t.name.as_str()))
                    && t.prompt.is_some()
                    && (1..=MAX_TOOL_USE_ID).contains(&t.id.chars().count())
            })
            .collect();
        if cands.is_empty() {
            return;
        }
        // Request history resends every earlier spawn: drop the ids already registered before any hashing.
        let cands: Vec<&ToolUse> = {
            let g = self.lock();
            cands.into_iter().filter(|t| !g.seen_tools.contains(&t.id)).collect()
        };
        let spawns: Vec<(String, String, (String, String))> = cands
            .iter()
            .filter_map(|t| {
                let p = t.prompt.as_deref()?;
                if strip_reminders(p).is_empty() {
                    return None;
                }
                Some((t.id.clone(), prompt_key(p), agent_label(t.description.as_deref(), t.subagent_type.as_deref())))
            })
            .collect();
        if spawns.is_empty() {
            return;
        }
        let mut g = self.lock();
        let rkey = run_id.to_string();
        let root = match g.runs.peek(&rkey) {
            Some(st) => st.parent_run_id.clone().unwrap_or(rkey),
            None => rkey,
        };
        let (turn, scope) = match g.runs.peek(&root) {
            Some(st) => (st.turn_seq, st.session.clone()),
            // Unknown root (evicted): scope by its id, which equals the session id for session roots, is also
            // tried by subagents of a workspace session root, and matches nothing for fallback roots.
            None => (0, root.clone()),
        };
        for (tid, k, label) in spawns {
            if g.seen_tools.contains(&tid) {
                continue;
            }
            g.seen_tools.put(tid.clone(), ());
            let qk = (scope.clone(), k);
            let mut q = g.spawns.peek(&qk).cloned().unwrap_or_default();
            if q.len() >= MAX_SPAWN_QUEUE {
                q.pop_front();
            }
            q.push_back((root.clone(), tid, turn, label));
            g.spawns.put(qk, q);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{json, Value};
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::Arc;

    const SESSION: &str = "3f2a9c4e-1b7d-4e8a-9c0f-5d6e7a8b9c01";

    fn user(t: &str) -> Value {
        json!({"role": "user", "content": t})
    }
    fn asst(t: &str) -> Value {
        json!({"role": "assistant", "content": t})
    }
    fn task(id: &str, prompt: &str) -> Value {
        json!({"role": "assistant", "content": [{"type": "tool_use", "id": id, "name": "Task",
            "input": {"prompt": prompt, "description": "d", "subagent_type": "g"}}]})
    }
    fn result(id: &str) -> Value {
        json!({"role": "user", "content": [{"type": "tool_result", "tool_use_id": id, "content": "ok"}]})
    }
    fn req(messages: Vec<Value>, main: bool) -> RequestView {
        let mut body = json!({"model": "m", "messages": messages});
        if main {
            body["tools"] = json!([{"name": "Bash"}]);
        }
        RequestView::from_json(&[("x-claude-code-session-id".into(), SESSION.into())], &body)
    }
    /// n prompts, each answered, then the given tail.
    fn history(n: usize, tail: Vec<Value>) -> Vec<Value> {
        let mut m = vec![];
        for i in 0..n {
            m.push(user(&format!("prompt {i}")));
            if i + 1 < n || !tail.is_empty() {
                m.push(asst("reply"));
            }
        }
        m.extend(tail);
        m
    }
    fn seeded(v: u32) -> RunIdentity {
        RunIdentity::new(100, Some(Box::new(move |_| Some(v))))
    }

    #[test]
    fn no_seed_two_prompts_new_prompt_is_turn_two() {
        let c = RunIdentity::new(100, None).resolve(&req(history(2, vec![]), true), "c", true);
        assert_eq!((c.turn_seq, c.new_turn, c.retry), (2, true, false));
    }

    #[test]
    fn no_seed_mid_tool_loop_stays_in_turn_two() {
        let m = history(2, vec![task("t1", "p"), result("t1")]);
        let c = RunIdentity::new(100, None).resolve(&req(m, true), "c", true);
        assert_eq!((c.turn_seq, c.new_turn), (2, false));
    }

    #[test]
    fn seed_twelve_continues_with_thirteen_then_fourteen_titling_only_once() {
        // After a restart the process does not know whether the run is titled: the first new turn offers a
        // title (the database keeps an existing one); later turns do not.
        let ri = seeded(12);
        let a = ri.resolve(&req(history(2, vec![]), true), "c", true);
        assert_eq!((a.turn_seq, a.new_turn, a.title.as_str()), (13, true, "prompt 1"));
        let mut m = history(2, vec![]);
        m.push(asst("r"));
        m.push(user("another"));
        let b = ri.resolve(&req(m, true), "c", true);
        assert_eq!((b.turn_seq, b.new_turn, b.title.as_str()), (14, true, ""));
    }

    #[test]
    fn a_wrapper_first_prompt_is_titled_by_the_first_real_one() {
        let ri = RunIdentity::new(100, None);
        let summary = "This session is being continued from a previous conversation. Summary: x";
        let a = ri.resolve(&req(vec![user(summary)], true), "c", true);
        // a continued summary is a machine prompt: recorded, but no turn
        assert_eq!((a.turn_seq, a.new_turn, a.title.as_str(), a.prompt_kind.as_str()), (0, false, "", "continued"));
        let m = vec![user(summary), asst("ok"), user("add a Runs filter")];
        let b = ri.resolve(&req(m.clone(), true), "c", true);
        assert_eq!((b.turn_seq, b.title.as_str(), b.prompt_kind.as_str()), (1, "add a Runs filter", "human"));
        assert!(b.human_turn);
        let mut m2 = m;
        m2.push(asst("done"));
        m2.push(user("and sort it"));
        let c = ri.resolve(&req(m2, true), "c", true);
        assert_eq!((c.turn_seq, c.title.as_str(), c.human_turns), (2, "", 2));
    }

    #[test]
    fn machine_prompts_start_no_turn_and_agent_messages_count_apart() {
        let ri = RunIdentity::new(100, None);
        let mut m = vec![user("<system-reminder>r</system-reminder>fix the bug")];
        let a = ri.resolve(&req(m.clone(), true), "c", true);
        assert_eq!((a.turn_seq, a.new_turn, a.human_turn, a.human_turns, a.agent_turns), (1, true, true, 1, 0));
        // background task notifications, command output, hooks and nudges: no turn, kind recorded
        for (i, machine) in [
            "<task-notification>build finished</task-notification>",
            "<local-command-stdout>ok</local-command-stdout>",
            "<user-prompt-submit-hook>blocked</user-prompt-submit-hook>",
            "The user hasn't heard from you in a while",
        ]
        .iter()
        .enumerate()
        {
            m.push(asst(&format!("r{i}")));
            m.push(user(machine));
            let n = ri.resolve(&req(m.clone(), true), "c", true);
            assert_eq!((n.turn_seq, n.new_turn, n.human_turn), (1, false, false), "{machine}");
            assert!(!n.prompt_kind.is_empty() && n.prompt_kind != "human", "{machine}");
        }
        m.push(asst("r"));
        m.push(user("Another Claude session sent a message: <cross-session-message from=\"planner\">go</cross-session-message>"));
        let g = ri.resolve(&req(m.clone(), true), "c", true);
        assert_eq!((g.turn_seq, g.new_turn, g.human_turn, g.prompt_kind.as_str()), (2, true, false, "agent_message"));
        assert_eq!((g.human_turns, g.agent_turns), (1, 1));
        m.push(asst("r"));
        m.push(user("now ship it"));
        let h = ri.resolve(&req(m, true), "c", true);
        assert_eq!((h.turn_seq, h.human_turn, h.human_turns, h.agent_turns), (3, true, 2, 1));
    }

    #[test]
    fn restart_places_from_conversation_prompts_only() {
        let ri = seeded(0);
        let m = vec![user("one"), asst("a"), user("<task-notification>done</task-notification>"), asst("b"), user("two")];
        let a = ri.resolve(&req(m, true), "c", true);
        assert_eq!((a.turn_seq, a.human_turns, a.agent_turns), (2, 2, 0));
    }

    #[test]
    fn human_turn_skips_machine_prompts_and_agent_messages() {
        use crate::text::human_turn;
        let v = |m: Vec<Value>| req(m, true);
        let tr = json!({"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "x"}]});
        let m = vec![
            user("<system-reminder>ctx</system-reminder>fix the bug"),
            asst("a"),
            tr.clone(),
            asst("b"),
            user("<task-notification>done</task-notification>"),
        ];
        assert_eq!(human_turn(&v(m).messages), Some((0, "fix the bug".to_string())));
        let agent = "Another Claude session sent a message: <cross-session-message from=\"p\">go</cross-session-message>";
        assert_eq!(human_turn(&v(vec![user(agent), asst("a"), tr]).messages), None);
        assert_eq!(human_turn(&v(vec![]).messages), None);
    }

    #[test]
    fn cross_session_first_prompt_has_sender_and_title() {
        let raw = "Another Claude session sent a message: <cross-session-message from=\"planner\">run it</cross-session-message>";
        let c = RunIdentity::new(100, None).resolve(&req(vec![user(raw)], true), "c", true);
        assert_eq!((c.title.as_str(), c.prompt_kind.as_str(), c.prompt_sender.as_str()),
                   ("Message from planner: run it", "agent_message", "planner"));
    }

    #[test]
    fn tool_result_only_first_message_gives_no_title() {
        let ri = RunIdentity::new(100, None);
        let m = vec![json!({"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "x"}]})];
        let c = ri.resolve(&req(m, true), "c", true);
        assert_eq!((c.title.as_str(), c.prompt_kind.as_str()), ("", ""));
    }

    #[test]
    fn seed_two_with_last_prompt_is_a_new_turn_three() {
        // No retry across a restart: a gap is harmless, a merge is not.
        let ri = seeded(2);
        let c = ri.resolve(&req(history(2, vec![]), true), "c", true);
        assert_eq!((c.turn_seq, c.new_turn, c.retry), (3, true, false));
        let again = ri.resolve(&req(history(2, vec![]), true), "c", true);
        assert_eq!((again.turn_seq, again.new_turn, again.retry), (3, false, true));
    }

    /// After a restart: a running subagent's mid-loop request (no spawn to link it, so filed under the root), then
    /// the root's own mid-loop request with its real history (5 prompts), then the root's next prompt.
    fn restart_with_running_subagent(ri: &RunIdentity) -> (RunContext, RunContext, RunContext) {
        let sub = ri.resolve(&req(vec![user("look at it"), task("t9", "x"), result("t9")], true), "sub", true);
        let root = ri.resolve(&req(history(5, vec![task("t1", "look at it"), result("t1")]), true), "root", true);
        let mut m = history(5, vec![task("t1", "look at it"), result("t1")]);
        m.push(asst("done"));
        m.push(user("next"));
        let next = ri.resolve(&req(m, true), "root", true);
        (sub, root, next)
    }

    #[test]
    fn subagent_mid_loop_first_does_not_place_the_root_without_seed() {
        let (sub, root, next) = restart_with_running_subagent(&RunIdentity::new(100, None));
        assert_eq!((sub.run_id.as_str(), sub.turn_seq, sub.new_turn), (SESSION, 1, false));
        assert_eq!((root.run_id.as_str(), root.turn_seq, root.new_turn), (SESSION, 5, false));
        assert_eq!((next.turn_seq, next.new_turn, next.retry), (6, true, false));
    }

    #[test]
    fn subagent_mid_loop_first_does_not_place_the_root_with_seed() {
        let (sub, root, next) = restart_with_running_subagent(&seeded(7));
        assert_eq!((sub.turn_seq, sub.new_turn), (7, false));
        assert_eq!((root.turn_seq, root.new_turn), (7, false));
        assert_eq!((next.turn_seq, next.new_turn, next.retry), (8, true, false));
    }

    #[test]
    fn seed_nine_compacted_history_new_prompt_is_ten() {
        let c = seeded(9).resolve(&req(history(2, vec![]), true), "c", true);
        assert_eq!((c.turn_seq, c.new_turn), (10, true));
    }

    #[test]
    fn side_request_before_main_does_not_place() {
        let ri = RunIdentity::new(100, None);
        let side = ri.resolve(&req(vec![user("write a title")], false), "side", true);
        assert_eq!(side.turn_seq, 0);
        let main = ri.resolve(&req(history(3, vec![]), true), "main", true);
        assert_eq!((main.turn_seq, main.new_turn), (3, true));
    }

    #[test]
    fn subagent_carries_seeded_turn_and_seed_is_asked_once() {
        let asked = Arc::new(AtomicUsize::new(0));
        let a2 = asked.clone();
        let ri = RunIdentity::new(100, Some(Box::new(move |_| {
            a2.fetch_add(1, Ordering::SeqCst);
            Some(5)
        })));
        // Mid tool loop with one prompt: turn max(5, 1) = 5, not new.
        let root = ri.resolve(&req(vec![user("go"), task("t1", "look at it"), result("t1")], true), "c", true);
        assert_eq!((root.turn_seq, root.new_turn), (5, false));
        let sub = ri.resolve(&req(vec![user("look at it")], true), "sub", true);
        assert_eq!(sub.parent_run_id.as_deref(), Some(SESSION));
        assert_eq!((sub.turn_seq, sub.new_turn, sub.first_request), (5, true, true));
        ri.resolve(&req(history(1, vec![]), true), "c", true);
        assert_eq!(asked.load(Ordering::SeqCst), 1);
    }

    #[test]
    fn invalid_seeds_behave_as_no_seed() {
        for v in [None, Some(0), Some(1_000_000_000)] {
            let ri = RunIdentity::new(100, Some(Box::new(move |_| v)));
            let c = ri.resolve(&req(history(2, vec![]), true), "c", true);
            assert_eq!((c.turn_seq, c.new_turn, c.retry), (2, true, false), "seed {v:?}");
        }
    }

    #[test]
    fn title_only_when_turn_becomes_one() {
        let c = RunIdentity::new(100, None).resolve(&req(vec![user("fix it")], true), "c", true);
        assert_eq!((c.turn_seq, c.title.as_str()), (1, "fix it"));
    }

    #[test]
    fn panicking_seed_is_not_called_under_the_lock() {
        let flag = Arc::new(AtomicUsize::new(0));
        let f2 = flag.clone();
        let ri = Arc::new(RunIdentity::new(100, Some(Box::new(move |_| {
            if f2.fetch_add(1, Ordering::SeqCst) == 0 {
                panic!("boom");
            }
            None
        }))));
        let r2 = ri.clone();
        let r = std::thread::spawn(move || r2.resolve(&req(history(1, vec![]), true), "c", true)).join();
        assert!(r.is_err());
        // Another call still works, and nothing was recorded for the failed one.
        let c = ri.resolve(&req(history(2, vec![]), true), "c", true);
        assert_eq!((c.turn_seq, c.first_request), (2, true));
    }

    #[test]
    fn every_bounded_table_stays_within_the_cap() {
        let cap = 3;
        let ri = RunIdentity::new(cap, Some(Box::new(|_| Some(4))));
        for i in 0..50 {
            let sid = format!("3f2a9c4e-1b7d-4e8a-9c0f-5d6e7a8b{i:04x}");
            let body = json!({"model": "m", "tools": [{"name": "Bash"}], "messages": [
                user(&format!("go {i}")), task(&format!("toolu_{i}"), &format!("job {i}")), result(&format!("toolu_{i}"))]});
            let view = RequestView::from_json(&[("x-claude-code-session-id".into(), sid)], &body);
            let c = ri.resolve(&view, &format!("c{i}"), true);
            // A distinct prompt per spawn fills `spawns`; a distinct id per spawn fills `seen_tools`.
            let tu = ToolUse {
                id: format!("extra_{i}"),
                name: "Task".into(),
                prompt: Some(format!("extra job {i}")),
                description: None,
                subagent_type: None,
            };
            ri.note_spawns(&c.run_id, &[tu]);
            let g = ri.lock();
            assert!(g.convs.map.len() <= cap && g.convs.order.len() <= cap);
            assert!(g.runs.map.len() <= cap && g.runs.order.len() <= cap);
            assert!(g.seeds.map.len() <= cap && g.seeds.order.len() <= cap);
            assert!(g.spawns.map.len() <= cap && g.spawns.order.len() <= cap);
            assert!(g.seen_tools.map.len() <= cap && g.seen_tools.order.len() <= cap);
        }
        let g = ri.lock();
        assert_eq!((g.convs.map.len(), g.runs.map.len(), g.seeds.map.len()), (cap, cap, cap));
        assert_eq!((g.spawns.map.len(), g.seen_tools.map.len()), (cap, cap));
    }

    #[test]
    fn seen_tool_use_ids_are_skipped_before_hashing() {
        let ri = RunIdentity::new(100, None);
        let mk = |id: &str, p: &str| ToolUse {
            id: id.into(),
            name: "Task".into(),
            prompt: Some(p.into()),
            description: None,
            subagent_type: None,
        };
        let uses = [mk("toolu_1", "investigate X"), mk("toolu_2", "investigate Y")];
        let before = crate::text::PROMPT_KEY_CALLS.with(|c| c.get());
        ri.note_spawns(SESSION, &uses);
        let first = crate::text::PROMPT_KEY_CALLS.with(|c| c.get());
        assert_eq!(first - before, 2);
        ri.note_spawns(SESSION, &uses); // history resends every spawn on every request
        assert_eq!(crate::text::PROMPT_KEY_CALLS.with(|c| c.get()), first, "seen ids must not be hashed again");
        ri.note_spawns(SESSION, &[mk("toolu_3", "investigate Z")]);
        assert_eq!(crate::text::PROMPT_KEY_CALLS.with(|c| c.get()) - first, 1);
    }

    #[test]
    fn concurrent_resolves_never_decrease_turns() {
        let ri = Arc::new(RunIdentity::new(1000, None));
        let sessions: Vec<String> = (0..50).map(|i| format!("3f2a9c4e-1b7d-4e8a-9c0f-5d6e7a8b{i:04x}")).collect();
        let handles: Vec<_> = (0..8)
            .map(|t| {
                let ri = ri.clone();
                let sessions = sessions.clone();
                std::thread::spawn(move || {
                    let mut last: HashMap<String, u32> = HashMap::new();
                    for i in 0..500usize {
                        let s = &sessions[(i * 7 + t) % 50];
                        let n = (i / 50) + 1;
                        let body = json!({"model": "m", "tools": [{"name": "Bash"}], "messages": history(n, vec![])});
                        let view = RequestView::from_json(&[("x-claude-code-session-id".into(), s.clone())], &body);
                        let c = ri.resolve(&view, "conv", true);
                        let prev = last.insert(c.run_id.clone(), c.turn_seq).unwrap_or(0);
                        assert!(c.turn_seq >= prev, "turn went back for {}", c.run_id);
                    }
                })
            })
            .collect();
        for h in handles {
            h.join().expect("no panic");
        }
    }

    /// Every (run_id, parent, session, turn) a sequence of requests resolves to, with `f` choosing the call.
    fn trace(f: impl Fn(&RunIdentity, &RequestView, &str) -> RunContext) -> Vec<(String, Option<String>, String, u32)> {
        let ri = RunIdentity::new(100, None);
        let no_session = |m: Vec<Value>| {
            RequestView::from_json(&[], &json!({"model": "m", "tools": [{"name": "Bash"}], "messages": m}))
        };
        let reqs = [
            (req(vec![user("go"), task("t1", "look at it"), result("t1")], true), "root"),
            (req(vec![user("look at it")], true), "sub"),
            (req(history(2, vec![]), true), "root"),
            (no_session(vec![user("hello")]), "fallback"),
            (no_session(history(2, vec![])), "fallback"),
        ];
        reqs.iter()
            .map(|(v, k)| {
                let c = f(&ri, v, k);
                (c.run_id, c.parent_run_id, c.session_id, c.turn_seq)
            })
            .collect()
    }

    #[test]
    fn without_a_workspace_run_ids_are_unchanged() {
        let plain = trace(|ri, v, k| ri.resolve(v, k, true));
        let none = trace(|ri, v, k| ri.resolve_in(v, k, true, None));
        let default = trace(|ri, v, k| ri.resolve_in(v, k, true, Some("ws_default")));
        assert_eq!(plain, none);
        assert_eq!(plain, default);
        assert_eq!(plain[0].0, SESSION);
        assert_eq!(plain[1].1.as_deref(), Some(SESSION), "the subagent links to the session root");
        assert_eq!(plain[3].0, fallback_run_id("fallback"));
    }

    #[test]
    fn one_session_from_two_workspaces_gives_two_runs() {
        let ri = RunIdentity::new(100, None);
        let v = req(history(1, vec![]), true);
        let a = ri.resolve_in(&v, "c", true, Some("ws_a"));
        let b = ri.resolve_in(&v, "c", true, Some("ws_b"));
        let d = ri.resolve_in(&v, "c", true, None);
        let want_a = uuid::Uuid::new_v5(&crate::ids::RUN_NAMESPACE, format!("workspace:ws_a:session:{SESSION}").as_bytes());
        assert_eq!(a.run_id, want_a.to_string());
        assert_ne!(a.run_id, b.run_id);
        assert_eq!(d.run_id, SESSION);
        for c in [&a, &b, &d] {
            assert_eq!(c.session_id, SESSION, "the session id stays raw");
            assert_eq!((c.turn_seq, c.new_turn, c.first_request), (1, true, true), "each run counts on its own");
        }
        // Without a session: the conversation key is qualified too.
        let anon = RequestView::from_json(&[], &json!({"model": "m", "messages": [user("hi")]}));
        let x = ri.resolve_in(&anon, "k", true, Some("ws_a"));
        let want_x = uuid::Uuid::new_v5(&crate::ids::RUN_NAMESPACE, b"workspace:ws_a:conversation:k");
        assert_eq!(x.run_id, want_x.to_string());
        assert_eq!(x.session_id, "");
        assert_eq!(ri.resolve_in(&anon, "k", true, None).run_id, fallback_run_id("k"));
    }

    #[test]
    fn a_subagent_links_only_within_its_workspace() {
        let ri = RunIdentity::new(100, None);
        let root = ri.resolve_in(&req(vec![user("go"), task("t1", "look at it"), result("t1")], true), "root", true, Some("ws_a"));
        // The same session and prompt from another workspace (or none) does not take the spawn.
        let other = ri.resolve_in(&req(vec![user("look at it")], true), "sub", true, Some("ws_b"));
        assert_eq!(other.parent_run_id, None);
        let plain = ri.resolve_in(&req(vec![user("look at it")], true), "sub2", true, None);
        assert_eq!(plain.parent_run_id, None);
        let sub = ri.resolve_in(&req(vec![user("look at it")], true), "sub3", true, Some("ws_a"));
        assert_eq!(sub.parent_run_id.as_deref(), Some(root.run_id.as_str()));
        assert_eq!(sub.run_id, child_run_id(&root.run_id, "t1").expect("uuid parent"));
        assert_eq!(sub.session_id, SESSION);
    }

    #[test]
    fn a_workspace_root_evicted_from_state_still_links_its_spawn() {
        for ws in [None, Some("ws_a")] {
            let ri = RunIdentity::new(100, None);
            let root = ri.resolve_in(&req(vec![user("go")], true), "root", true, ws);
            // The root's state is evicted before its streamed response names the spawn.
            ri.lock().runs.remove(&root.run_id);
            ri.note_spawns(&root.run_id, &req(vec![task("t9", "dig in")], true).tool_uses().cloned().collect::<Vec<_>>());
            // Another workspace never takes it; the root's own workspace does.
            let other = ri.resolve_in(&req(vec![user("dig in")], true), "o", true, Some("ws_b"));
            assert_eq!(other.parent_run_id, None);
            let sub = ri.resolve_in(&req(vec![user("dig in")], true), "s", true, ws);
            assert_eq!(sub.parent_run_id.as_deref(), Some(root.run_id.as_str()), "{ws:?}");
        }
    }
}
