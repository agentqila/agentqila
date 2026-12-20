//! Context units and the context diff (workbench M2a, roadmap design D0).
//!
//! A *context unit* is one compression slot of one request (the system prompt, a message, a content block, a tool
//! result). Per unit we keep only metadata: a stable keyed unit id, a coarse kind, estimated tokens before (permitted)
//! and after (sent) the compiler, keyed fingerprints of both texts, and the action. Never the text.
//!
//! Fingerprints follow the content-protection C3 rule (roadmap R18): BLAKE3 keyed with
//! `derive_key("cc fingerprint v1/context-unit", installation secret)`, workspace-scoped (the workspace is hashed in),
//! and none for a text under 8 characters (a short text is guessable). Without a secret no fingerprint and no
//! reference key is produced at all: the unit id then falls back to the plain position, which is not content.
//!
//! The diff compares two recorded requests. It shows what changed between two compiles; it never claims a cause
//! (roadmap R15): the flag is "suspected context problem" only.

use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};

/// BLAKE3 `derive_key` context of the context-unit fingerprint key.
pub const FINGERPRINT_CONTEXT: &str = "cc fingerprint v1/context-unit";
/// Texts shorter than this (in characters) get no fingerprint.
pub const MIN_FINGERPRINT_CHARS: usize = 8;
/// Wording every diff carries when content was not stored (roadmap R16).
pub const NO_CONTENT_NOTE: &str =
    "diagnostic reproduction, not exact replay: built from fingerprints and token \
estimates, no stored text";

/// Compiler metadata only. This does not describe Python extractors or deduplication.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ReceiptSet {
    /// executed | compile_cache | process_cache | checkpoint.
    pub origin: String,
    /// The final never-grow guard discarded the compiler candidate.
    pub reverted: bool,
    /// Accepted passes, bounded to 32 and restricted to static compiler names.
    pub passes: Vec<crate::recorder::PassReceipt>,
}

impl ReceiptSet {
    fn sanitized(&self) -> Option<Self> {
        if !matches!(self.origin.as_str(), "executed" | "compile_cache" | "process_cache" | "checkpoint")
            || self.passes.len() > 32 || self.passes.iter().any(|r| !matches!(r.pass.as_str(),
                "dict_compress" | "exact_dedup" | "cross_source_dedup" | "code_dedup" | "log_collapse"
                | "near_dedup" | "prose_compact" | "relevance_scorer" | "slot_frame" | "repetition_collapse"
                | "locality_reorder" | "semantic" | "structural_summary" | "whitespace_norm" | "textrank"
                | "structured_compact" | "url_shortener")) { return None; }
        Some(self.clone())
    }
}

/// One slot as the host saw it, before and after the compiler (input only; the text never leaves this module).
#[derive(Debug, Clone, Deserialize)]
pub struct UnitInput {
    /// Slot position in the request body ("system", "m3", "m3.1", "i2").
    pub position: String,
    /// The interceptor's source ("system", "llm_call", "tool", a tool source name...).
    pub source: String,
    /// The interceptor's name ("user_message", a tool name...).
    #[serde(default)]
    pub name: String,
    /// The slot's own reference when it has one (a tool_use_id, a file path).
    #[serde(default)]
    pub reference: Option<String>,
    /// Text the client sent (permitted).
    pub before: String,
    /// Text the compiler forwarded (sent).
    pub after: String,
    /// Metadata from the actual native process result, absent for older hosts.
    #[serde(default)]
    pub compiler_receipts: Option<ReceiptSet>,
}

/// One unit as recorded (metadata only).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct UnitRecord {
    /// Stable id: keyed digest of (kind, reference or name, position); `p:<position>` without a key.
    pub unit_id: String,
    /// Slot position in the body.
    pub position: String,
    /// Coarse kind: system | user | assistant | tool | other.
    pub kind: String,
    /// Keyed digest of the reference (or name) the turn can point at; None without a key.
    pub ref_key: Option<String>,
    /// Estimated tokens the client sent (ceil(bytes / 4)).
    pub tokens_before: u32,
    /// Estimated tokens forwarded.
    pub tokens_after: u32,
    /// Keyed fingerprint of the permitted text (None: no key, or under 8 chars).
    pub fp_before: Option<String>,
    /// Keyed fingerprint of the sent text.
    pub fp_after: Option<String>,
    /// kept | changed | removed.
    pub action: String,
    /// Accepted compiler passes; absent means unknown, not no transformations.
    #[serde(default)]
    pub compiler_receipts: Option<ReceiptSet>,
}

/// One request's context manifest.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RequestUnits {
    /// The units in body order.
    pub units: Vec<UnitRecord>,
    /// Keyed digests of the references the current turn points at.
    pub referenced: Vec<String>,
    /// Whether a key was available (fingerprints present).
    pub keyed: bool,
    /// Short id of the install key that made the fingerprints (8 hex; None without a key). Two rows with different
    /// key ids were fingerprinted under different keys (a rotation): their fingerprints never compare equal.
    #[serde(default)]
    pub key_id: Option<String>,
}

/// The installation-secret-derived key.
pub struct UnitKey([u8; 32]);

impl UnitKey {
    /// Derives the fingerprint key from a 32-byte installation secret.
    pub fn new(secret: &[u8; 32]) -> UnitKey {
        UnitKey(blake3::derive_key(FINGERPRINT_CONTEXT, secret))
    }

    fn digest(&self, workspace: &str, domain: &str, parts: &[&str]) -> String {
        let mut h = blake3::Hasher::new_keyed(&self.0);
        h.update(domain.as_bytes()).update(&[0]);
        h.update(&(workspace.len() as u64).to_le_bytes())
            .update(workspace.as_bytes());
        for p in parts {
            h.update(&(p.len() as u64).to_le_bytes())
                .update(p.as_bytes());
        }
        h.finalize().to_hex().as_str()[..32].to_string()
    }

    /// Short public id of this key (8 hex), stored with each row so a rotation is detectable.
    pub fn key_id(&self) -> String {
        self.digest("", "key-id", &[])[..8].to_string()
    }

    /// Fingerprint of a text in a workspace; None under [`MIN_FINGERPRINT_CHARS`].
    pub fn fingerprint(&self, workspace: &str, text: &str) -> Option<String> {
        (text.chars().count() >= MIN_FINGERPRINT_CHARS)
            .then(|| self.digest(workspace, "text", &[text]))
    }
}

/// Coarse kind of an interceptor source/name pair.
pub fn kind_of(source: &str, name: &str) -> &'static str {
    match (source, name) {
        ("system", _) => "system",
        ("llm_call", "user_message" | "user") => "user",
        ("llm_call", "assistant_response" | "assistant") => "assistant",
        ("llm_call", _) => "other",
        ("vault_fallback", _) => "other",
        _ => "tool",
    }
}

fn est_tokens(s: &str) -> u32 {
    (s.len() as u32).div_ceil(4)
}

/// Records the units of one request. `referenced` are raw references of the current turn (tool_use ids, paths).
pub fn record(
    key: Option<&UnitKey>,
    workspace: &str,
    inputs: &[UnitInput],
    referenced: &[String],
) -> RequestUnits {
    let units = inputs
        .iter()
        .map(|u| {
            let kind = kind_of(&u.source, &u.name);
            let handle = u
                .reference
                .as_deref()
                .filter(|r| !r.is_empty())
                .unwrap_or(&u.name);
            let action = if u.after.is_empty() && !u.before.is_empty() {
                "removed"
            } else if u.after == u.before {
                "kept"
            } else {
                "changed"
            };
            UnitRecord {
                unit_id: match key {
                    Some(k) => format!(
                        "u{}",
                        &k.digest(workspace, "unit", &[kind, handle, &u.position])[..16]
                    ),
                    None => format!("p:{}", u.position),
                },
                position: u.position.clone(),
                kind: kind.to_string(),
                // Only an explicit reference (a tool_use id, a path) of 8+ chars gets a key: a name handle ("Read")
                // or a short reference is guessable by whoever holds the secret.
                ref_key: key.zip(u.reference.as_deref().filter(|r| r.chars().count() >= MIN_FINGERPRINT_CHARS))
                    .map(|(k, r)| k.digest(workspace, "ref", &[r])),
                tokens_before: est_tokens(&u.before),
                tokens_after: est_tokens(&u.after),
                fp_before: key.and_then(|k| k.fingerprint(workspace, &u.before)),
                fp_after: key.and_then(|k| k.fingerprint(workspace, &u.after)),
                action: action.to_string(),
                compiler_receipts: u.compiler_receipts.as_ref().and_then(ReceiptSet::sanitized),
            }
        })
        .collect();
    let referenced = match key {
        Some(k) => referenced
            .iter()
            .filter(|r| r.chars().count() >= MIN_FINGERPRINT_CHARS)
            .map(|r| k.digest(workspace, "ref", &[r]))
            .collect::<BTreeSet<_>>()
            .into_iter()
            .collect(),
        None => Vec::new(),
    };
    RequestUnits {
        units,
        referenced,
        keyed: key.is_some(),
        key_id: key.map(UnitKey::key_id),
    }
}

/// What one side of the diff knew of a unit.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Side {
    /// Estimated tokens permitted (ceil(bytes / 4)).
    pub est_tokens_before: u32,
    /// Estimated tokens sent.
    pub est_tokens_after: u32,
    /// Fingerprint permitted.
    pub fp_before: Option<String>,
    /// Fingerprint sent.
    pub fp_after: Option<String>,
    /// kept | changed | removed.
    pub action: String,
    /// Compiler metadata, if the recording host supplied it.
    pub compiler_receipts: Option<ReceiptSet>,
}

/// One row of the diff.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct DiffRow {
    /// Unit id.
    pub unit_id: String,
    /// Position (from B when present, else A).
    pub position: String,
    /// Kind.
    pub kind: String,
    /// Side A (None: the unit is not in A).
    pub a: Option<Side>,
    /// Side B.
    pub b: Option<Side>,
    /// Whether the permitted text differs A vs B: Some(true/false), None = no data (a side or fingerprint missing).
    pub permitted_changed: Option<bool>,
    /// Whether the sent text differs A vs B; None = no data.
    pub sent_changed: Option<bool>,
    /// B removed or changed this unit and B's turn references it.
    pub suspected: bool,
}

/// Totals of the diff.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct DiffSummary {
    /// Units in A.
    pub units_a: usize,
    /// Units in B.
    pub units_b: usize,
    /// Estimated tokens sent in A.
    pub est_tokens_sent_a: u64,
    /// Estimated tokens sent in B.
    pub est_tokens_sent_b: u64,
    /// Units B removed or changed that A kept.
    pub newly_reduced_in_b: usize,
    /// Rows flagged suspected.
    pub suspected: usize,
}

/// The context diff of two requests.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct ContextDiff {
    /// Rows in B order, then units only in A.
    pub rows: Vec<DiffRow>,
    /// Totals.
    pub summary: DiffSummary,
    /// "suspected context problem" when any row is suspected, else "no suspected context problem found".
    pub verdict: String,
    /// Honest-wording notes (no content, missing keys).
    pub notes: Vec<String>,
}

/// Diffs two recorded requests (A = baseline, B = the turn under suspicion).
pub fn diff(a: &RequestUnits, b: &RequestUnits) -> ContextDiff {
    fn side(u: &UnitRecord) -> Side {
        Side {
            est_tokens_before: u.tokens_before,
            est_tokens_after: u.tokens_after,
            fp_before: u.fp_before.clone(),
            fp_after: u.fp_after.clone(),
            action: u.action.clone(),
            compiler_receipts: u.compiler_receipts.as_ref().and_then(ReceiptSet::sanitized),
        }
    }
    fn differs(x: Option<&String>, y: Option<&String>) -> Option<bool> {
        Some(x? != y?)
    }
    let in_a: BTreeMap<&str, &UnitRecord> =
        a.units.iter().map(|u| (u.unit_id.as_str(), u)).collect();
    let refs: BTreeSet<&str> = b.referenced.iter().map(String::as_str).collect();
    let mut seen = BTreeSet::new();
    let mut rows = Vec::new();
    let mut newly_reduced = 0;
    // Fingerprints compare only under one key: a rotation (different key ids) makes every comparison "no data".
    let comparable = a.key_id == b.key_id;
    for u in &b.units {
        seen.insert(u.unit_id.as_str());
        let prev = in_a.get(u.unit_id.as_str()).copied();
        let reduced = u.action != "kept";
        if reduced && prev.is_some_and(|p| p.action == "kept") {
            newly_reduced += 1;
        }
        rows.push(DiffRow {
            unit_id: u.unit_id.clone(),
            position: u.position.clone(),
            kind: u.kind.clone(),
            a: prev.map(side),
            b: Some(side(u)),
            permitted_changed: prev
                .filter(|_| comparable)
                .and_then(|p| differs(p.fp_before.as_ref(), u.fp_before.as_ref())),
            sent_changed: prev.filter(|_| comparable).and_then(|p| differs(p.fp_after.as_ref(), u.fp_after.as_ref())),
            suspected: reduced && u.ref_key.as_deref().is_some_and(|r| refs.contains(r)),
        });
    }
    for u in &a.units {
        if !seen.contains(u.unit_id.as_str()) {
            rows.push(DiffRow {
                unit_id: u.unit_id.clone(),
                position: u.position.clone(),
                kind: u.kind.clone(),
                a: Some(side(u)),
                b: None,
                permitted_changed: None,
                sent_changed: None,
                suspected: false,
            });
        }
    }
    let suspected = rows.iter().filter(|r| r.suspected).count();
    let mut notes = vec![NO_CONTENT_NOTE.to_string()];
    if !a.keyed || !b.keyed {
        notes.push("one side was recorded with no key: no fingerprints or references there, and its unit ids are positions, so its units do not line up with the keyed side"
            .to_string());
    }
    if a.keyed && b.keyed && a.key_id != b.key_id {
        notes.push("the two requests were fingerprinted under different keys (a key rotation): fingerprint-based changes are not comparable and show as no data; the suspected flag uses only B's own references"
            .to_string());
    }
    ContextDiff {
        summary: DiffSummary {
            units_a: a.units.len(),
            units_b: b.units.len(),
            est_tokens_sent_a: a.units.iter().map(|u| u64::from(u.tokens_after)).sum(),
            est_tokens_sent_b: b.units.iter().map(|u| u64::from(u.tokens_after)).sum(),
            newly_reduced_in_b: newly_reduced,
            suspected,
        },
        rows,
        verdict: if suspected > 0 {
            "suspected context problem"
        } else {
            "no suspected context problem found"
        }
        .to_string(),
        notes,
    }
}

/// Raw references the current turn points at in an Anthropic Messages body: the `tool_use_id` of every `tool_result`
/// block in the last message, and the `id` of every `tool_use` block in the assistant message before it. A suspected
/// flag needs one of these to name a unit the compiler removed or changed. Other body shapes give none (no data).
pub fn turn_references(body: &serde_json::Value) -> Vec<String> {
    // Responses function results have no message wrapper. Only the trailing
    // result group belongs to the request under investigation.
    if let Some(items) = body.get("input").and_then(|v| v.as_array()) {
        let mut refs: Vec<String> = items.iter().rev()
            .take_while(|v| v.get("type").and_then(|v| v.as_str()) == Some("function_call_output"))
            .filter_map(|v| v.get("call_id").and_then(|v| v.as_str()).map(str::to_string)).collect();
        refs.sort(); refs.dedup(); return refs;
    }
    let Some(msgs) = body.get("messages").and_then(|m| m.as_array()) else {
        return Vec::new();
    };
    if msgs.last().and_then(|m| m.get("role")).and_then(|v| v.as_str()) == Some("tool") {
        let trailing = msgs.iter().rev().take_while(|m| m.get("role").and_then(|v| v.as_str()) == Some("tool")).count();
        let mut refs: Vec<String> = msgs[msgs.len()-trailing..].iter()
            .filter_map(|m| m.get("tool_call_id").and_then(|v| v.as_str()).map(str::to_string)).collect();
        if let Some(assistant) = msgs.len().checked_sub(trailing+1).and_then(|i| msgs.get(i)) {
            if assistant.get("role").and_then(|v| v.as_str()) == Some("assistant") {
                refs.extend(assistant.get("tool_calls").and_then(|v| v.as_array()).into_iter().flatten()
                    .filter_map(|v| v.get("id").and_then(|v| v.as_str()).map(str::to_string)));
            }
        }
        refs.sort(); refs.dedup(); return refs;
    }
    let blocks = |m: Option<&serde_json::Value>, ty: &str, field: &str| -> Vec<String> {
        m.and_then(|m| m.get("content")).and_then(|c| c.as_array()).into_iter().flatten()
            .filter(|b| b.get("type").and_then(|t| t.as_str()) == Some(ty))
            .filter_map(|b| b.get(field).and_then(|v| v.as_str()).map(str::to_string))
            .collect()
    };
    let n = msgs.len();
    let mut out = blocks(msgs.last(), "tool_result", "tool_use_id");
    if n >= 2 && msgs[n - 2].get("role").and_then(|r| r.as_str()) == Some("assistant") {
        out.extend(blocks(msgs.get(n - 2), "tool_use", "id"));
    }
    out.sort();
    out.dedup();
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn openai_chat_and_responses_use_current_tool_result_references() {
        let chat = serde_json::json!({"messages":[
            {"role":"assistant","tool_calls":[{"id":"call_first_123"},{"id":"call_second_456"},{"id":"call_third_789"}]},
            {"role":"tool","tool_call_id":"call_first_123","content":"private result"},
            {"role":"tool","tool_call_id":"call_second_456","content":"private result"},
            {"role":"tool","tool_call_id":"call_third_789","content":"private result"}]});
        assert_eq!(turn_references(&chat), vec!["call_first_123","call_second_456","call_third_789"]);
        let responses = serde_json::json!({"input":[{"type":"function_call_output","call_id":"call_first_123","output":"private"},{"type":"function_call_output","call_id":"call_second_456","output":"private"}]});
        assert_eq!(turn_references(&responses), vec!["call_first_123","call_second_456"]);
        assert!(turn_references(&serde_json::json!({"input":[{"type":"function_call_output","call_id":"old"},{"role":"user","content":"new turn"}]})).is_empty());
    }

    fn key() -> UnitKey {
        UnitKey::new(&[7u8; 32])
    }

    fn input(
        pos: &str,
        src: &str,
        name: &str,
        r: Option<&str>,
        before: &str,
        after: &str,
    ) -> UnitInput {
        UnitInput {
            position: pos.into(),
            source: src.into(),
            name: name.into(),
            reference: r.map(Into::into),
            before: before.into(),
            after: after.into(),
            compiler_receipts: None,
        }
    }

    #[test]
    fn compiler_receipts_are_bounded_and_cannot_store_arbitrary_labels() {
        let mut slot = input("m1", "llm_call", "user", None, "private original body", "private changed body");
        let receipt = crate::recorder::PassReceipt { pass: "whitespace_norm".into(), before_tokens: 10,
            after_tokens: 8, changed_nodes: 1, removed_nodes: 0 };
        slot.compiler_receipts = Some(ReceiptSet { origin: "process_cache".into(), reverted: true, passes: vec![receipt.clone()] });
        let row = record(None, "ws", &[slot.clone()], &[]);
        assert_eq!(row.units[0].compiler_receipts, slot.compiler_receipts);
        let encoded = serde_json::to_string(&row).unwrap();
        assert!(!encoded.contains("private"));
        slot.compiler_receipts.as_mut().unwrap().passes[0].pass = "private-source-label".into();
        assert!(record(None, "ws", &[slot.clone()], &[]).units[0].compiler_receipts.is_none());
        slot.compiler_receipts.as_mut().unwrap().passes = vec![receipt; 33];
        assert!(record(None, "ws", &[slot], &[]).units[0].compiler_receipts.is_none());
        let legacy: UnitInput = serde_json::from_str(r#"{"position":"m1","source":"system","before":"hello","after":"hello"}"#).unwrap();
        assert!(legacy.compiler_receipts.is_none());
    }

    #[test]
    fn fingerprints_are_keyed_workspace_scoped_and_absent_for_short_text() {
        let k = key();
        let a = k.fingerprint("ws1", "a long enough text").unwrap();
        assert_eq!(a.len(), 32);
        assert_eq!(Some(a.clone()), k.fingerprint("ws1", "a long enough text"));
        assert_ne!(Some(a.clone()), k.fingerprint("ws2", "a long enough text"));
        assert_ne!(
            Some(a.clone()),
            UnitKey::new(&[8u8; 32]).fingerprint("ws1", "a long enough text")
        );
        // never the plain hash of the content
        assert_ne!(
            a,
            blake3::hash(b"a long enough text").to_hex().as_str()[..32].to_string()
        );
        assert_eq!(None, k.fingerprint("ws1", "short"));
        assert_eq!(None, k.fingerprint("ws1", "1234567"));
        let _ = k.key_id();
        assert!(k.fingerprint("ws1", "12345678").is_some());
    }

    #[test]
    fn turn_references_name_the_last_results_and_the_calls_before_them() {
        let body = serde_json::json!({"messages": [
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_old", "content": "x"}]},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_02", "name": "Read", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_02", "content": "y"},
                                         {"type": "text", "text": "go"}]}
        ]});
        assert_eq!(vec!["toolu_02".to_string()], turn_references(&body));
        assert!(turn_references(&serde_json::json!({"input": "x"})).is_empty());
        assert!(turn_references(&serde_json::json!({"messages": [{"role": "user", "content": "hi"}]})).is_empty());
    }

    #[test]
    fn rows_carry_a_key_id_that_changes_on_rotation() {
        let one = [input("m1", "llm_call", "user_message", None, "hello there friend", "hello there friend")];
        let a = record(Some(&key()), "ws", &one, &[]);
        let b = record(Some(&UnitKey::new(&[8u8; 32])), "ws", &one, &[]);
        let a_id = a.key_id.clone().unwrap();
        assert_eq!(8, a_id.len());
        assert_ne!(a.key_id, b.key_id);
        assert_eq!(None, record(None, "ws", &one, &[]).key_id);
        assert!(diff(&a, &b).notes.iter().any(|n| n.contains("different keys")));
    }

    #[test]
    fn ref_keys_only_for_explicit_references_of_eight_chars_or_more() {
        let r = record(Some(&key()), "ws", &[
            input("m1.0", "tool", "Read", None, "a body long enough", "a body long enough"),
            input("m2.0", "tool", "Read", Some("short"), "a body long enough", "a body long enough"),
            input("m3.0", "tool", "Read", Some("toolu_12345"), "a body long enough", "a body long enough"),
        ], &["short".into(), "toolu_12345".into()]);
        assert_eq!(None, r.units[0].ref_key); // a name handle ("Read") is guessable: no key
        assert_eq!(None, r.units[1].ref_key);
        assert!(r.units[2].ref_key.is_some());
        assert_eq!(1, r.referenced.len());
    }

    #[test]
    fn diff_token_figures_are_labelled_estimates() {
        let one = [input("m1", "llm_call", "user_message", None, "hello there friend", "hello")];
        let r = record(Some(&key()), "ws", &one, &[]);
        let j = serde_json::to_value(diff(&r, &r)).unwrap();
        assert!(j["summary"].get("est_tokens_sent_a").is_some());
        assert!(j["rows"][0]["b"].get("est_tokens_after").is_some());
        assert!(j["summary"].get("tokens_sent_a").is_none());
    }

    #[test]
    fn fingerprint_changes_are_not_compared_across_keys() {
        let one = [input("m1", "llm_call", "user_message", None, "hello there friend", "hello there friend")];
        let mut a = record(Some(&key()), "ws", &one, &[]);
        let b = record(Some(&UnitKey::new(&[8u8; 32])), "ws", &one, &[]);
        a.units[0].unit_id = b.units[0].unit_id.clone(); // same slot, ids lined up
        let d = diff(&a, &b);
        assert_eq!(None, d.rows[0].permitted_changed);
        assert_eq!(None, d.rows[0].sent_changed);
        assert!(d.notes.iter().any(|n| n.contains("not comparable")));
    }

    #[test]
    fn kinds_are_coarse() {
        assert_eq!("system", kind_of("system", "system_prompt"));
        assert_eq!("user", kind_of("llm_call", "user_message"));
        assert_eq!("user", kind_of("llm_call", "user"));
        assert_eq!("assistant", kind_of("llm_call", "assistant_response"));
        assert_eq!("tool", kind_of("tool", "Read"));
        assert_eq!("tool", kind_of("mcp:github", "search"));
        assert_eq!("other", kind_of("vault_fallback", "vault_fallback"));
    }

    #[test]
    fn record_derives_action_tokens_and_never_keeps_text() {
        let k = key();
        let r = record(
            Some(&k),
            "ws",
            &[
                input(
                    "system",
                    "system",
                    "system_prompt",
                    None,
                    "you are a helpful agent",
                    "you are a helpful agent",
                ),
                input(
                    "m1.0",
                    "tool",
                    "Read",
                    Some("toolu_01"),
                    "file body that is long",
                    "file body",
                ),
                input(
                    "m2.0",
                    "tool",
                    "Read",
                    Some("toolu_02"),
                    "another file body",
                    "",
                ),
            ],
            &["toolu_02".to_string()],
        );
        assert!(r.keyed);
        let acts: Vec<_> = r.units.iter().map(|u| u.action.as_str()).collect();
        assert_eq!(vec!["kept", "changed", "removed"], acts);
        assert_eq!(6, r.units[0].tokens_before);
        assert_eq!(0, r.units[2].tokens_after);
        assert_eq!(None, r.units[2].fp_after);
        assert_eq!(r.units[0].fp_before, r.units[0].fp_after);
        assert_eq!(1, r.referenced.len());
        assert_eq!(r.units[2].ref_key.as_ref(), Some(&r.referenced[0]));
        let json = serde_json::to_string(&r).unwrap();
        for leak in ["helpful", "file body", "toolu_01", "toolu_02", "Read"] {
            assert!(!json.contains(leak), "{leak} leaked: {json}");
        }
    }

    #[test]
    fn unit_ids_are_stable_across_turns_and_unkeyed_falls_back_to_position() {
        let k = key();
        let a = record(
            Some(&k),
            "ws",
            &[input(
                "m1.0",
                "tool",
                "Read",
                Some("toolu_01"),
                "x".repeat(20).as_str(),
                "y",
            )],
            &[],
        );
        let b = record(
            Some(&k),
            "ws",
            &[input(
                "m1.0",
                "tool",
                "Read",
                Some("toolu_01"),
                "z".repeat(20).as_str(),
                "z",
            )],
            &[],
        );
        assert_eq!(a.units[0].unit_id, b.units[0].unit_id);
        let n = record(
            None,
            "ws",
            &[input(
                "m1.0",
                "tool",
                "Read",
                Some("toolu_01"),
                "x".repeat(20).as_str(),
                "y",
            )],
            &["toolu_01".into()],
        );
        assert!(!n.keyed);
        assert_eq!("p:m1.0", n.units[0].unit_id);
        assert_eq!(None, n.units[0].fp_before);
        assert_eq!(None, n.units[0].ref_key);
        assert!(n.referenced.is_empty());
    }

    #[test]
    fn diff_flags_a_referenced_unit_removed_in_b_and_says_no_data_when_unknown() {
        let k = key();
        let body = "the config file contents, long";
        let a = record(
            Some(&k),
            "ws",
            &[
                input(
                    "system",
                    "system",
                    "system_prompt",
                    None,
                    "you are an agent",
                    "you are an agent",
                ),
                input("m1.0", "tool", "Read", Some("toolu_01"), body, body),
            ],
            &[],
        );
        let b = record(
            Some(&k),
            "ws",
            &[
                input(
                    "system",
                    "system",
                    "system_prompt",
                    None,
                    "you are an agent",
                    "you are an agent",
                ),
                input("m1.0", "tool", "Read", Some("toolu_01"), body, ""),
                input(
                    "m3",
                    "llm_call",
                    "user_message",
                    None,
                    "why did it fail?",
                    "why did it fail?",
                ),
            ],
            &["toolu_01".into()],
        );
        let d = diff(&a, &b);
        assert_eq!("suspected context problem", d.verdict);
        assert_eq!(1, d.summary.suspected);
        assert_eq!(1, d.summary.newly_reduced_in_b);
        let row = d.rows.iter().find(|r| r.position == "m1.0").unwrap();
        assert!(row.suspected);
        assert_eq!(Some(false), row.permitted_changed);
        assert_eq!(None, row.sent_changed); // B sent nothing: no fingerprint, no data
        let new = d.rows.iter().find(|r| r.position == "m3").unwrap();
        assert!(new.a.is_none());
        assert_eq!(None, new.permitted_changed);
        assert!(d.notes.iter().any(|n| n.contains("not exact replay")));
        assert!(!serde_json::to_string(&d).unwrap().contains("cause"));
    }

    #[test]
    fn diff_without_suspicion_and_unkeyed_side_is_noted() {
        let k = key();
        let a = record(
            Some(&k),
            "ws",
            &[input(
                "m1",
                "llm_call",
                "user_message",
                None,
                "hello there friend",
                "hello there friend",
            )],
            &[],
        );
        let b = record(
            None,
            "ws",
            &[input(
                "m1",
                "llm_call",
                "user_message",
                None,
                "hello there friend",
                "hello there friend",
            )],
            &[],
        );
        let d = diff(&a, &b);
        assert_eq!("no suspected context problem found", d.verdict);
        assert!(d.notes.iter().any(|n| n.contains("no key")));
        // keyed vs unkeyed ids differ: both rows appear, one per side
        assert_eq!(2, d.rows.len());
    }
}
