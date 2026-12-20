//! Request edits: what a `before_request` edit does to the body.
//!
//! The semantics live here and nowhere else. An edit is first *planned* against a read-only view of the body
//! ([`EditFacts`], read through [`JsonView`] so a host can hand in its own objects): either a concrete [`EditOp`] or
//! a skip reason (`skipped: <why>`). An op is then *checked* (read-only, every op of a request before any is applied:
//! all or nothing) and *applied* mechanically: [`apply_edits`] does it for hosts holding a [`Value`]; the Python
//! binding applies the same ops to the request dict in place (no dict → Value → dict round trip).
//!
//! Rules:
//! - `switch_model{to}`, `set_effort`, `disable_thinking` and `add_note{text}` only when the request starts a turn
//!   (else `skipped: mid-loop`: changing the model or thinking inside a tool loop breaks the loop and the cache);
//! - a `switch_model`, `set_effort` or `disable_thinking` done at a turn start is *sticky*: the engine re-applies it
//!   to every later request of that run and turn (tool loop, retries; a subagent run is one turn) with outcome
//!   `done (turn)`, without a new firing (see [`apply_sticky`]); a turn whose start was not changed never is;
//! - `cap_max_tokens{max}` only lowers the output cap, and never to or below a thinking budget; the cap is
//!   `max_completion_tokens` when the body has it (OpenAI chat), else `max_output_tokens` (OpenAI Responses), else
//!   `max_tokens`;
//! - `set_effort{effort}` sets `output_config.effort` and `disable_thinking` sets `thinking` to `{"type":
//!   "disabled"}`, each only when the request already has that field (else `skipped: field absent`);
//! - `add_note` appends `{"type": "text", "text": "[AgentQila] <text>"}` to the last `user` message only
//!   (string content becomes a text block first); earlier messages are never touched;
//! - `compress_more{level}` has no body op: the host's compressor gets the level.
use crate::cache::{JsonView, Key, Kind};
use crate::outcome::{Edit, Outcome};
use crate::rule::Mode;
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};

/// Marks text the engine adds to a request.
pub const NOTE_PREFIX: &str = "[AgentQila] ";
/// Outcome of a sticky edit re-applied inside the turn whose start it changed.
pub const TURN_DONE: &str = "done (turn)";

/// Whether an edit with this outcome is applied to the body (`done`, or `done (turn)`).
pub fn applies(outcome: &str) -> bool {
    outcome == "done" || outcome == TURN_DONE
}

/// Actions that only act at a turn start and then stay for the turn.
pub fn is_sticky(action: &str) -> bool {
    matches!(action, "switch_model" | "set_effort" | "disable_thinking")
}

/// The model an applied `switch_model` edit sets, if any.
pub fn switch_target(edits: &[Edit]) -> Option<&str> {
    edits.iter().find(|e| e.action == "switch_model" && applies(&e.outcome)).and_then(|e| e.value.as_str())
}

/// The sticky edits of a turn start that were done (kept for the turn; re-planned on each later request).
pub fn sticky_edits(edits: &[Edit]) -> Vec<Edit> {
    edits
        .iter()
        .filter(|e| is_sticky(&e.action) && e.outcome == "done" && e.op.is_some())
        .map(|e| Edit { outcome: TURN_DONE.into(), op: None, ..e.clone() })
        .collect()
}

/// Adds a turn's sticky edits to a later request of the turn: each planned against this request (outcome
/// `done (turn)`, or `skipped: <why>` when it no longer applies, e.g. the field is gone). No firing is involved.
pub fn apply_sticky(out: &mut Outcome, sticky: &[Edit], facts: &EditFacts) {
    for s in sticky {
        let mut e = s.clone();
        match plan(&e, facts, true) {
            Ok(op) => {
                e.op = op;
                e.outcome = TURN_DONE.into();
            }
            Err(why) => e.outcome = format!("skipped: {why}"),
        }
        out.edits.push(e);
    }
}

/// One concrete change to a request body.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum EditOp {
    /// Set the member at `path` (object keys from [`Key`]); every parent exists and is an object.
    Set {
        /// Keys from the body root.
        path: Vec<String>,
        /// The new value.
        value: Value,
    },
    /// Append a text block to `messages[message].content`; string content becomes a text block first (dropped
    /// when empty: an empty text block is invalid).
    AppendText {
        /// Index of the message in `messages`.
        message: usize,
        /// The block's text (with [`NOTE_PREFIX`]).
        text: String,
    },
}

/// Content of the last user message.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Content {
    /// A non-empty string.
    Text,
    /// An empty string.
    EmptyText,
    /// A list of blocks.
    Blocks,
    /// Anything else.
    Other,
}

/// What planning reads from a body (cheap: a few member lookups and a backwards scan for the last user message).
#[derive(Debug, Clone, Default, PartialEq)]
pub struct EditFacts {
    /// The body is an object.
    pub is_object: bool,
    /// `max_tokens`, when a number.
    pub max_tokens: Option<f64>,
    /// `max_completion_tokens` (OpenAI chat), when a number.
    pub max_completion_tokens: Option<f64>,
    /// `max_output_tokens` (OpenAI Responses), when a number.
    pub max_output_tokens: Option<f64>,
    /// `thinking.budget_tokens`, when a number.
    pub budget_tokens: Option<f64>,
    /// `thinking` is an object: its `type` (empty when it has none).
    pub thinking: Option<String>,
    /// `output_config` is an object with an `effort` member.
    pub has_effort: bool,
    /// Index and content of the last message whose role is `user`.
    pub last_user: Option<(usize, Content)>,
}

fn str_of<B: JsonView>(v: &B) -> Option<String> {
    match v.kind() {
        Kind::Str(s) => Some(s.into_owned()),
        _ => None,
    }
}

fn is_object<B: JsonView>(v: &B) -> bool {
    matches!(v.kind(), Kind::Object(_))
}

impl EditFacts {
    /// The output cap a request sets: `max_completion_tokens` when the body has it (OpenAI chat), else
    /// `max_output_tokens` (Responses), else `max_tokens`, with the key that holds it.
    pub fn output_cap(&self) -> Option<(Key, f64)> {
        match (self.max_completion_tokens, self.max_output_tokens, self.max_tokens) {
            (Some(n), _, _) => Some((Key::MaxCompletionTokens, n)),
            (None, Some(n), _) => Some((Key::MaxOutputTokens, n)),
            (None, None, Some(n)) => Some((Key::MaxTokens, n)),
            (None, None, None) => None,
        }
    }

    /// Reads the facts from a body.
    pub fn read<B: JsonView>(body: &B) -> EditFacts {
        if !is_object(body) {
            return EditFacts::default();
        }
        let thinking = body.field(Key::Thinking).filter(is_object);
        let last_user = body.field(Key::Messages).and_then(|m| {
            let Kind::Array(n) = m.kind() else { return None };
            (0..n).rev().find_map(|i| {
                let msg = m.item(i)?;
                (msg.field(Key::Role).and_then(|r| str_of(&r)).as_deref() == Some("user")).then(|| {
                    let content = match msg.field(Key::Content) {
                        None => Content::Other,
                        Some(c) => match c.kind() {
                            Kind::Str(s) if s.is_empty() => Content::EmptyText,
                            Kind::Str(_) => Content::Text,
                            Kind::Array(_) => Content::Blocks,
                            _ => Content::Other,
                        },
                    };
                    (i, content)
                })
            })
        });
        EditFacts {
            is_object: true,
            max_tokens: body.field(Key::MaxTokens).and_then(|v| v.as_f64()),
            max_completion_tokens: body.field(Key::MaxCompletionTokens).and_then(|v| v.as_f64()),
            max_output_tokens: body.field(Key::MaxOutputTokens).and_then(|v| v.as_f64()),
            budget_tokens: thinking.as_ref().and_then(|t| t.field(Key::BudgetTokens)).and_then(|v| v.as_f64()),
            thinking: thinking.as_ref().map(|t| t.field(Key::Type).and_then(|x| str_of(&x)).unwrap_or_default()),
            has_effort: body.field(Key::OutputConfig).filter(is_object).is_some_and(|o| o.field(Key::Effort).is_some()),
            last_user,
        }
    }
}

fn set(path: &[Key], value: Value) -> EditOp {
    EditOp::Set { path: path.iter().map(|k| k.as_str().to_string()).collect(), value }
}

/// Plans one edit: `Ok(Some(op))`, `Ok(None)` (no body op: `compress_more`) or `Err(why)` (the edit is skipped).
/// `starts_turn`: the request starts a turn (its last message is a human prompt).
pub fn plan(edit: &Edit, facts: &EditFacts, starts_turn: bool) -> Result<Option<EditOp>, String> {
    let action = edit.action.as_str();
    if action == "compress_more" {
        return Ok(None);
    }
    if (is_sticky(action) || action == "add_note") && !starts_turn {
        return Err("mid-loop".into());
    }
    if !facts.is_object {
        return Err("request body is not an object".into());
    }
    let op = match action {
        "switch_model" => match &edit.value {
            Value::String(_) => set(&[Key::Model], edit.value.clone()),
            _ => return Err("model is not a string".into()),
        },
        "cap_max_tokens" => {
            let max = edit.value.as_f64().ok_or("cap is not a number")?;
            let (key, cur) = facts.output_cap().ok_or("field absent")?;
            if cur <= max {
                return Err("already at or below the cap".into());
            }
            if facts.budget_tokens.is_some_and(|b| b >= max) {
                return Err("cap at or below the thinking budget".into());
            }
            set(&[key], edit.value.clone())
        }
        "set_effort" => {
            if !facts.has_effort {
                return Err("field absent".into());
            }
            set(&[Key::OutputConfig, Key::Effort], edit.value.clone())
        }
        "disable_thinking" => match facts.thinking.as_deref() {
            None => return Err("field absent".into()),
            Some("disabled") => return Err("already disabled".into()),
            Some(_) => set(&[Key::Thinking], json!({"type": "disabled"})),
        },
        "add_note" => {
            let text = edit.value.as_str().ok_or("note is not a string")?;
            match facts.last_user {
                None => return Err("no user message".into()),
                Some((_, Content::Other)) => return Err("unsupported message content".into()),
                Some((i, _)) => EditOp::AppendText { message: i, text: format!("{NOTE_PREFIX}{text}") },
            }
        }
        other => return Err(format!("{other} is not a request edit")),
    };
    Ok(Some(op))
}

/// Plans the `done` edits of a `before_request` outcome: each gets its op, or becomes `skipped: <why>`; the firing
/// that produced it records the same outcome for that action.
pub fn plan_outcome(out: &mut Outcome, facts: &EditFacts, starts_turn: bool) {
    for e in &mut out.edits {
        if e.outcome != "done" || e.op.is_some() {
            continue;
        }
        match plan(e, facts, starts_turn) {
            Ok(op) => e.op = op,
            Err(why) => {
                e.outcome = format!("skipped: {why}");
                if let Some(f) = out.firings.iter_mut().find(|f| f.rule_id == e.rule_id && f.mode == Mode::Enforce) {
                    if let Some(oc) = f.action_outcomes.get_mut(e.action_index) {
                        oc.clone_from(&e.outcome);
                    }
                }
            }
        }
    }
}

fn keys(path: &[String]) -> Result<Vec<Key>, String> {
    if path.is_empty() {
        return Err("empty path".into());
    }
    path.iter().map(|p| Key::from_name(p).ok_or_else(|| format!("unknown field {p}"))).collect()
}

/// Checks (read-only) that an op applies to this body: every parent of a `Set` path is an object; an `AppendText`
/// target is a `user` message whose content is a string or a list.
pub fn check_op<B: JsonView>(body: &B, op: &EditOp) -> Result<(), String> {
    if !is_object(body) {
        return Err("request body is not an object".into());
    }
    match op {
        EditOp::Set { path, .. } => {
            let ks = keys(path)?;
            let mut node: Option<B> = None;
            for k in &ks[..ks.len() - 1] {
                let next = match &node {
                    None => body.field(*k),
                    Some(n) => n.field(*k),
                };
                match next {
                    Some(n) if is_object(&n) => node = Some(n),
                    _ => return Err(format!("{} is not an object", k.as_str())),
                }
            }
            Ok(())
        }
        EditOp::AppendText { message, .. } => {
            let msg = body.field(Key::Messages).and_then(|m| m.item(*message)).ok_or("message not found")?;
            if msg.field(Key::Role).and_then(|r| str_of(&r)).as_deref() != Some("user") {
                return Err("target is not a user message".into());
            }
            let ok = msg.field(Key::Content).is_some_and(|c| matches!(c.kind(), Kind::Str(_) | Kind::Array(_)));
            if ok {
                Ok(())
            } else {
                Err("unsupported message content".into())
            }
        }
    }
}

/// The text block an `AppendText` adds.
pub fn note_block(text: &str) -> Value {
    json!({"type": "text", "text": text})
}

/// Applies a checked op to a [`Value`] body.
pub fn apply_op(body: &mut Value, op: &EditOp) -> Result<(), String> {
    match op {
        EditOp::Set { path, value } => {
            let mut node = body;
            for k in &path[..path.len().saturating_sub(1)] {
                node = node.get_mut(k.as_str()).ok_or_else(|| format!("{k} is missing"))?;
            }
            let last = path.last().ok_or("empty path")?;
            let obj: &mut Map<String, Value> = node.as_object_mut().ok_or("parent is not an object")?;
            obj.insert(last.clone(), value.clone());
            Ok(())
        }
        EditOp::AppendText { message, text } => {
            let msg = body
                .get_mut("messages")
                .and_then(|m| m.get_mut(*message))
                .and_then(Value::as_object_mut)
                .ok_or("message not found")?;
            let content = msg.get_mut("content").ok_or("content missing")?;
            match content {
                Value::String(s) => {
                    let mut blocks = Vec::with_capacity(2);
                    if !s.is_empty() {
                        blocks.push(note_block(s));
                    }
                    blocks.push(note_block(text));
                    *content = Value::Array(blocks);
                }
                Value::Array(a) => a.push(note_block(text)),
                _ => return Err("unsupported message content".into()),
            }
            Ok(())
        }
    }
}

/// The ops to apply for a list of edits, and each edit's final outcome, planned and checked against `body`
/// (read-only). Edits that are not `done` keep their outcome; `done` edits without an op are planned here (a host's
/// own edits: the engine already applied the mid-loop rule to its edits, so they are planned as turn starts). When
/// any op does not apply, nothing is applied and every `done` edit becomes `failed: <why>` (all or nothing: the
/// original body is forwarded).
pub fn prepare<B: JsonView>(body: &B, edits: &[Edit]) -> (Vec<EditOp>, Vec<(String, String)>) {
    let mut facts: Option<EditFacts> = None;
    let mut ops = Vec::new();
    let mut outcomes: Vec<(String, String)> = Vec::with_capacity(edits.len());
    let mut failed: Option<String> = None;
    for e in edits {
        if !applies(&e.outcome) {
            outcomes.push((e.rule_id.clone(), e.outcome.clone()));
            continue;
        }
        let op = match &e.op {
            Some(op) => Ok(Some(op.clone())),
            None => plan(e, facts.get_or_insert_with(|| EditFacts::read(body)), true),
        };
        match op {
            Err(why) => outcomes.push((e.rule_id.clone(), format!("skipped: {why}"))),
            Ok(None) => outcomes.push((e.rule_id.clone(), e.outcome.clone())),
            Ok(Some(op)) => {
                if let Err(why) = check_op(body, &op) {
                    failed.get_or_insert(why);
                }
                ops.push(op);
                outcomes.push((e.rule_id.clone(), e.outcome.clone()));
            }
        }
    }
    if let Some(why) = failed {
        let done: Vec<bool> = edits.iter().map(|e| applies(&e.outcome)).collect();
        for ((_, oc), was_done) in outcomes.iter_mut().zip(done) {
            if was_done && applies(oc) {
                *oc = format!("failed: {why}");
            }
        }
        ops.clear();
    }
    (ops, outcomes)
}

/// Applies the `done` / `done (turn)` edits to a body (hosts holding a [`Value`]); returns `(rule_id, outcome)` per edit, in order.
/// All or nothing: when any edit cannot be applied, the body is left unchanged and the `done` edits are `failed`.
pub fn apply_edits(body: &mut Value, edits: &[Edit]) -> Vec<(String, String)> {
    let (ops, mut outcomes) = prepare(&&*body, edits);
    for op in &ops {
        if let Err(why) = apply_op(body, op) {
            // unreachable after check_op; reported rather than panicking
            for (_, oc) in outcomes.iter_mut() {
                if applies(oc) {
                    *oc = format!("failed: {why}");
                }
            }
            break;
        }
    }
    outcomes
}
