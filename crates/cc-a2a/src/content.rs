//! Content decisions of the gate (AG23, AG26): the secret guard (`cc_safety::secret_guard`) and moderation
//! (`cc_safety::moderation`) applied to A2A parts in both directions. Never the matched text in a finding: findings
//! are a reason, an optional category and a count.
//!
//! **Caller → agent** ([`filter_request_part`]): `text`, `data` (compact JSON text) and text-like `raw` parts pass
//! the secret guard with the workspace's `on_secrets`: a blocking trigger refuses the whole message (`secret_blocked`
//! for the secrets rule, `guardrail_blocked` for any other blocking rule); `redact` replaces each secret with the
//! scanner's `[REDACTED_SECRET_n]` placeholder; `warn` passes and is recorded. Other `raw` parts are refused
//! `unscanned_part` unless the agent allows binary parts; `url` parts are refused `file_url_not_permitted`.
//!
//! **Agent → caller** ([`filter_reply_part`]): the reply scan (`secret_guard::scan_reply`): a block replaces the part
//! with the guard's marker, `redact` replaces each secret, `warn` is recorded; then moderation with the workspace's
//! reply settings (`block` categories, and always the sexual-minors floor, replace the part with a fixed marker;
//! `redact` categories are replaced in place; other hits are counted). `url` parts pass only for hosts on
//! `file_url_hosts` (an `https` URL with a DNS host, [`crate::push::check_url`]'s rule), binary `raw` parts only with
//! `allow_binary_parts`, a part that does not classify is withheld; governed packages pass unchanged (the caller's
//! side imports them, AG25).
//!
//! [`skeleton`] is a value with its parts' contents removed at the positions A2A puts parts: the gate scans it whole so metadata, names and
//! descriptions never pass unscanned.

use crate::parts::{self, PartInfo, PartKind};
use crate::push;
use base64::engine::general_purpose::STANDARD as B64;
use base64::Engine as _;
use cc_safety::moderation::{redact_hits, Category, Moderator};
use cc_safety::secret_guard::{self, MAX_SCAN_BYTES};
use cc_safety::{GuardrailEngine, SafetyScanner};
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;
use std::sync::LazyLock;

static SCANNER: LazyLock<SafetyScanner> = LazyLock::new(SafetyScanner::new);
/// The proxy's guardrail engine (`GuardrailEngine.default_presets()`), as the embedded runtime uses it.
static GUARD: LazyLock<GuardrailEngine> = LazyLock::new(GuardrailEngine::default_presets);

/// The guard source of a caller's A2A message (no preset rule filters on it, so the source-less rules apply).
pub const REQUEST_SOURCE: &str = "a2a_message";
/// The guard source of an agent's answer: the indirect-injection rules check it like tool output.
pub const REPLY_SOURCE: &str = "a2a";
/// The marker of a part withheld because it could not be classified.
pub const INVALID_MARKER: &str = "[AgentQila: a part was withheld]";
/// The marker of a withheld file URL.
pub const URL_MARKER: &str = "[AgentQila: a file URL was withheld]";
/// The marker of a withheld binary part.
pub const BINARY_MARKER: &str = "[AgentQila: a binary part was withheld]";
/// The `on_secrets` values a workspace may set (or none: the engine's own, which blocks).
pub const ON_SECRETS: [&str; 4] = ["pass", "warn", "redact", "block"];

/// The marker of a part withheld by moderation.
pub fn moderation_marker(c: Category) -> String {
    format!(
        "[AgentQila: withheld by content moderation ({})]",
        c.as_str()
    )
}

/// The workspace's reply moderation: categories replaced in place and categories that withhold the part. The
/// sexual-minors floor always withholds.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Moderation {
    pub redact: Vec<Category>,
    pub block: Vec<Category>,
}

impl Moderation {
    /// From category names; `None` for an unknown name.
    pub fn from_names(redact: &[String], block: &[String]) -> Option<Self> {
        let parse = |v: &[String]| {
            v.iter()
                .map(|s| Category::parse(s))
                .collect::<Option<Vec<_>>>()
        };
        let redact = parse(redact)?;
        let mut block = parse(block)?;
        if !block.contains(&Category::SexualMinors) {
            block.push(Category::SexualMinors);
        }
        Some(Moderation { redact, block })
    }
    /// Moderation off: only the floor.
    pub fn floor() -> Self {
        Moderation {
            redact: Vec::new(),
            block: vec![Category::SexualMinors],
        }
    }
}

/// What the gate applies to content.
#[derive(Clone, Debug)]
pub struct Policy {
    pub on_secrets: Option<String>,
    pub moderation: Moderation,
    pub allow_binary_parts: bool,
    pub file_url_hosts: Vec<String>,
}

/// Content findings of one call, counted by (reason, category): content-free.
#[derive(Clone, Debug, Default)]
pub struct Findings(BTreeMap<(&'static str, Option<&'static str>), usize>);

impl Findings {
    pub fn add(&mut self, reason: &'static str, category: Option<&'static str>, n: usize) {
        *self.0.entry((reason, category)).or_default() += n.max(1);
    }
    /// Adds every finding of `other`.
    pub fn merge(&mut self, other: Findings) {
        for (k, n) in other.0 {
            *self.0.entry(k).or_default() += n;
        }
    }
    pub fn is_empty(&self) -> bool {
        self.0.is_empty()
    }
    /// The findings as records of `phase` (sorted by reason, then category).
    pub fn records(&self, key: &str, phase: &str, task: Option<&str>) -> Vec<Value> {
        self.0
            .iter()
            .map(|((reason, category), count)| {
                let outcome = if reason.ends_with("_warned") {
                    "warned"
                } else if reason.ends_with("_redacted") {
                    "redacted"
                } else {
                    "withheld"
                };
                let mut r = json!({"phase": phase, "key": key, "reason": reason, "outcome": outcome,
                                   "count": count, "task": task});
                if let Some(c) = category {
                    r["category"] = json!(c);
                }
                r
            })
            .collect()
    }
}

/// The secret guard's verdict on one text.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Guarded {
    Pass,
    /// Secrets found and passed (warn): their count.
    Warn(usize),
    /// Secrets replaced by placeholders: the new text and the count.
    Redact(String, usize),
    /// A blocking trigger: its rule and the guard's marker.
    Block {
        rule: String,
        marker: String,
    },
}

fn redact_secrets(text: &str) -> Option<(String, usize)> {
    let (out, scan) = SCANNER.scan_and_redact_secrets(text);
    (!scan.secrets.is_empty()).then_some((out, scan.secrets.len()))
}

fn too_large() -> Guarded {
    Guarded::Block {
        rule: "secrets/detected".into(),
        marker: "[BLOCKED by guardrail 'secrets/detected']".into(),
    }
}

/// The caller-side guard (`secret_guard::check` with the workspace's `on_secrets`). Text over the scan cap blocks.
pub fn guard_request(text: &str, on_secrets: Option<&str>) -> Guarded {
    if text.len() > MAX_SCAN_BYTES {
        return too_large();
    }
    if text.is_empty() {
        return Guarded::Pass;
    }
    let det = secret_guard::detect(&SCANNER, text, false);
    let d = secret_guard::check(
        &GUARD,
        &det.text,
        REQUEST_SOURCE,
        det.pii_count,
        det.secrets_count,
        on_secrets,
    );
    if d.blocked {
        let marker = d.marker().unwrap_or_default();
        return Guarded::Block {
            rule: d.rule,
            marker,
        };
    }
    if det.secrets_count > 0 {
        if d.secret_action == "redact" {
            return match redact_secrets(text) {
                Some((t, n)) => Guarded::Redact(t, n),
                None => too_large(),
            };
        }
        if d.secret_action == "warn" {
            return Guarded::Warn(det.secrets_count);
        }
    }
    Guarded::Pass
}

/// The agent-side guard (`secret_guard::scan_reply` with the workspace's `on_secrets`). Text over the scan cap
/// blocks.
pub fn guard_reply(text: &str, on_secrets: Option<&str>) -> Guarded {
    if text.len() > MAX_SCAN_BYTES {
        return too_large();
    }
    if text.is_empty() {
        return Guarded::Pass;
    }
    let r = secret_guard::scan_reply_from(&SCANNER, &GUARD, text, false, on_secrets, REPLY_SOURCE);
    if r.blocked {
        let marker = r.text.unwrap_or_default();
        let rule = marker
            .strip_prefix("[BLOCKED by guardrail '")
            .and_then(|s| s.strip_suffix("']"))
            .unwrap_or("secrets/detected")
            .to_string();
        return Guarded::Block { rule, marker };
    }
    if on_secrets == Some("redact") {
        if let Some((t, n)) = redact_secrets(text) {
            return Guarded::Redact(t, n);
        }
    }
    match r.finding {
        Some((n, _)) => Guarded::Warn(n),
        None => Guarded::Pass,
    }
}

fn is_secret_rule(rule: &str) -> bool {
    secret_guard::SECRET_RULES.contains(&rule)
}

/// Moderation's verdict on one text.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Moderated {
    Pass,
    /// Redact categories replaced: the new text, and the hits per category.
    Redact(String, Vec<(Category, usize)>),
    /// A block category hit.
    Block(Category),
}

fn tally(hits: &[cc_safety::Hit], cats: &[Category]) -> Vec<(Category, usize)> {
    let mut m: BTreeMap<Category, usize> = BTreeMap::new();
    for h in hits.iter().filter(|h| cats.contains(&h.category)) {
        *m.entry(h.category).or_default() += 1;
    }
    m.into_iter().collect()
}

/// Moderates one text (the built-in lexicon).
pub fn moderate(m: &Moderation, text: &str) -> Moderated {
    if text.is_empty() {
        return Moderated::Pass;
    }
    let hits = Moderator::builtin().scan(text);
    if let Some(h) = hits.iter().find(|h| m.block.contains(&h.category)) {
        return Moderated::Block(h.category);
    }
    let (out, n) = redact_hits(text, &hits, &m.redact);
    if n > 0 {
        Moderated::Redact(out, tally(&hits, &m.redact))
    } else {
        Moderated::Pass
    }
}

fn text_part(text: String) -> Value {
    json!({ "text": text })
}

/// A scanned part with its changed text put back; `None` when a redacted `data` part is no longer JSON.
fn rewrite(mut p: Value, info: &PartInfo, new_text: String) -> Option<Value> {
    match info.kind {
        PartKind::Text => p["text"] = Value::String(new_text),
        PartKind::Data => p["data"] = crate::json::parse_strict(&new_text)?,
        PartKind::RawText => p["raw"] = Value::String(B64.encode(new_text.as_bytes())),
        _ => {}
    }
    Some(p)
}

/// Why a caller's part refuses the message.
pub type Refused = &'static str;

/// A caller part through the request policy (packages are the caller's business, see the gate). Answers the part
/// to forward (rewritten when redacted) or the refusal.
pub fn filter_request_part(
    part: Value,
    info: &PartInfo,
    policy: &Policy,
    findings: &mut Findings,
) -> Result<Value, Refused> {
    match info.kind {
        PartKind::Url => Err("file_url_not_permitted"),
        PartKind::RawBinary if !policy.allow_binary_parts => Err("unscanned_part"),
        PartKind::RawBinary | PartKind::Package => Ok(part),
        PartKind::Text | PartKind::Data | PartKind::RawText => {
            let mut local = Findings::default();
            let changed = {
                let Some(text) = parts::scan_text(&part, info) else {
                    return Err("invalid_part");
                };
                guard_request_text(&text, policy, &mut local)?
            };
            let out = match changed {
                // a redaction that breaks a data part's JSON refuses the message (it is never sent in another form)
                Some(t) => rewrite(part, info, t).ok_or("redaction_failed")?,
                None => part,
            };
            findings.merge(local);
            Ok(out)
        }
    }
}

/// The request guard on one text: `None` to keep it, `Some(new)` when redacted, or the refusal.
pub fn guard_request_text(
    text: &str,
    policy: &Policy,
    findings: &mut Findings,
) -> Result<Option<String>, Refused> {
    match guard_request(text, policy.on_secrets.as_deref()) {
        Guarded::Pass => Ok(None),
        Guarded::Warn(n) => {
            findings.add("secret_warned", None, n);
            Ok(None)
        }
        Guarded::Redact(t, n) => {
            findings.add("secret_redacted", None, n);
            Ok(Some(t))
        }
        Guarded::Block { rule, .. } => Err(if is_secret_rule(&rule) {
            "secret_blocked"
        } else {
            "guardrail_blocked"
        }),
    }
}

/// The reply policy on one text: the text to send (`None`: unchanged) and whether the part is withheld (then the
/// text is the marker).
pub fn reply_text(text: &str, policy: &Policy, findings: &mut Findings) -> (Option<String>, bool) {
    let mut current: Option<String> = None;
    match guard_reply(text, policy.on_secrets.as_deref()) {
        Guarded::Pass => {}
        Guarded::Warn(n) => findings.add("secret_warned", None, n),
        Guarded::Redact(t, n) => {
            findings.add("secret_redacted", None, n);
            current = Some(t);
        }
        Guarded::Block { rule, marker } => {
            findings.add(
                if is_secret_rule(&rule) {
                    "secret_withheld"
                } else {
                    "guardrail_withheld"
                },
                None,
                1,
            );
            return (Some(marker), true);
        }
    }
    let scanned = current.as_deref().unwrap_or(text);
    match moderate(&policy.moderation, scanned) {
        Moderated::Pass => (current, false),
        Moderated::Redact(t, hits) => {
            for (c, n) in hits {
                findings.add("moderation_redacted", Some(c.as_str()), n);
            }
            (Some(t), false)
        }
        Moderated::Block(c) => {
            findings.add("moderation_withheld", Some(c.as_str()), 1);
            (Some(moderation_marker(c)), true)
        }
    }
}

/// An agent part through the reply policy: the part the caller gets.
pub fn filter_reply_part(part: Value, policy: &Policy, findings: &mut Findings) -> Value {
    let info = match parts::classify(&part) {
        Ok(i) => i,
        Err(_) => {
            findings.add("invalid_part_withheld", None, 1);
            return text_part(INVALID_MARKER.into());
        }
    };
    match info.kind {
        PartKind::Package => part,
        PartKind::RawBinary => {
            if policy.allow_binary_parts {
                part
            } else {
                findings.add("binary_withheld", None, 1);
                text_part(BINARY_MARKER.into())
            }
        }
        PartKind::Url => {
            let url = part.get("url").and_then(Value::as_str).unwrap_or("");
            if push::check_url(url, &policy.file_url_hosts).is_ok() {
                part
            } else {
                findings.add("file_url_withheld", None, 1);
                text_part(URL_MARKER.into())
            }
        }
        PartKind::Text | PartKind::Data | PartKind::RawText => {
            let verdict = match parts::scan_text(&part, &info) {
                Some(text) => reply_text(&text, policy, findings),
                None => {
                    findings.add("invalid_part_withheld", None, 1);
                    return text_part(INVALID_MARKER.into());
                }
            };
            match verdict {
                (None, _) => part,
                (Some(marker), true) => text_part(marker),
                (Some(t), false) => rewrite(part, &info, t).unwrap_or_else(|| {
                    findings.add("invalid_part_withheld", None, 1);
                    text_part(INVALID_MARKER.into())
                }),
            }
        }
    }
}

const CONTENT_KEYS: [&str; 4] = ["text", "raw", "url", "data"];

/// Where a value holds A2A parts: the gate removes part contents (already decided part by part) only at these
/// positions, so a `parts` array anywhere else (inside metadata, say) is scanned like any other member.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Shape {
    /// Nothing is a part: the whole value is scanned.
    Plain,
    /// `SendMessage` params: `message` is a [`Shape::Message`].
    Params,
    /// A `Message`: its `parts`.
    Message,
    /// An `Artifact`: its `parts`.
    Artifact,
    /// A `TaskStatus`: its `message`.
    Status,
    /// A `Task`: `status`, `history[]`, `artifacts[]`.
    Task,
    /// A `TaskStatusUpdateEvent`: its `status`.
    StatusUpdate,
    /// A `TaskArtifactUpdateEvent`: its `artifact`.
    ArtifactUpdate,
    /// A `SendMessageResponse` or a `StreamResponse`: `task`, `message`, `statusUpdate`, `artifactUpdate`.
    Result,
}

/// The shape of member `key` of a value of `shape` (none: scanned whole).
fn child(shape: Shape, key: &str) -> Option<Shape> {
    use Shape::*;
    Some(match (shape, key) {
        (Params, "message") | (Status, "message") | (Result, "message") => Message,
        (Task, "status") | (StatusUpdate, "status") => Status,
        (Task, "history") => Message,
        (Task, "artifacts") | (ArtifactUpdate, "artifact") => Artifact,
        (Result, "task") => Task,
        (Result, "statusUpdate") => StatusUpdate,
        (Result, "artifactUpdate") => ArtifactUpdate,
        _ => return None,
    })
}

fn without_content(p: &Value) -> Value {
    match p {
        Value::Object(po) => Value::Object(
            po.iter()
                .filter(|(k, _)| !CONTENT_KEYS.contains(&k.as_str()))
                .map(|(k, v)| (k.clone(), v.clone()))
                .collect(),
        ),
        other => other.clone(),
    }
}

/// A copy of `v` (of `shape`) without the contents (`text`, `raw`, `url`, `data`) of its parts: the structure, ids,
/// metadata, names and descriptions that remain are scanned as one text.
pub fn skeleton(v: &Value, shape: Shape) -> Value {
    let Value::Object(o) = v else {
        return v.clone();
    };
    let mut out = Map::new();
    for (k, x) in o {
        let kept = match (shape, k.as_str(), x) {
            (Shape::Message | Shape::Artifact, "parts", Value::Array(ps)) => {
                Value::Array(ps.iter().map(without_content).collect())
            }
            (_, _, Value::Array(a))
                if matches!((shape, k.as_str()), (Shape::Task, "history" | "artifacts")) =>
            {
                let c = child(shape, k).unwrap_or(Shape::Plain);
                Value::Array(a.iter().map(|e| skeleton(e, c)).collect())
            }
            (_, _, Value::Object(_)) => match child(shape, k) {
                Some(c) => skeleton(x, c),
                None => x.clone(),
            },
            _ => x.clone(),
        };
        out.insert(k.clone(), kept);
    }
    Value::Object(out)
}

/// Removes `metadata`, `name` and `description` members at any depth (part contents are untouched).
pub fn strip_side_fields(v: &mut Value) {
    match v {
        Value::Object(o) => {
            o.remove("metadata");
            o.remove("name");
            o.remove("description");
            for (k, x) in o.iter_mut() {
                if !CONTENT_KEYS.contains(&k.as_str()) {
                    strip_side_fields(x);
                }
            }
        }
        Value::Array(a) => a.iter_mut().for_each(strip_side_fields),
        _ => {}
    }
}

/// The reply policy on everything of `v` outside part contents: when its skeleton is not clean (a secret, a
/// guardrail block or a moderation block or redaction), every `metadata`, `name` and `description` is removed; if
/// the skeleton is still not clean, `Err` (the whole answer is withheld).
pub fn reply_side_fields(
    v: &mut Value,
    shape: Shape,
    policy: &Policy,
    findings: &mut Findings,
) -> Result<(), Refused> {
    let clean = |v: &Value, f: &mut Findings| {
        let text = skeleton(v, shape).to_string();
        let mut local = Findings::default();
        let (changed, _) = reply_text(&text, policy, &mut local);
        let warned_only = changed.is_none();
        if warned_only {
            for ((r, c), n) in local.0 {
                f.add(r, c, n);
            }
        }
        warned_only
    };
    if clean(v, findings) {
        return Ok(());
    }
    strip_side_fields(v);
    findings.add("metadata_withheld", None, 1);
    if clean(v, findings) {
        Ok(())
    } else {
        Err("upstream_content_withheld")
    }
}

/// The request guard on everything of the params outside part contents: a finding that is not a warning refuses
/// (structure is never rewritten in place).
pub fn request_side_fields(
    v: &Value,
    shape: Shape,
    policy: &Policy,
    findings: &mut Findings,
) -> Result<(), Refused> {
    let text = skeleton(v, shape).to_string();
    match guard_request(&text, policy.on_secrets.as_deref()) {
        Guarded::Pass => Ok(()),
        Guarded::Warn(n) => {
            findings.add("secret_warned", None, n);
            Ok(())
        }
        Guarded::Redact(..) => Err("secret_blocked"),
        Guarded::Block { rule, .. } => Err(if is_secret_rule(&rule) {
            "secret_blocked"
        } else {
            "guardrail_blocked"
        }),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const AWS: &str = "AKIAIOSFODNN7EXAMPLE";

    fn policy(on: Option<&str>) -> Policy {
        Policy {
            on_secrets: on.map(str::to_string),
            moderation: Moderation::floor(),
            allow_binary_parts: false,
            file_url_hosts: vec![".files.example.com".into()],
        }
    }

    #[test]
    fn request_guard_blocks_redacts_or_warns() {
        let t = format!("key {AWS} here");
        assert!(matches!(guard_request(&t, None), Guarded::Block { .. }));
        assert!(matches!(
            guard_request(&t, Some("block")),
            Guarded::Block { .. }
        ));
        match guard_request(&t, Some("redact")) {
            Guarded::Redact(out, 1) => assert!(!out.contains(AWS), "{out}"),
            other => panic!("{other:?}"),
        }
        assert_eq!(guard_request(&t, Some("warn")), Guarded::Warn(1));
        assert_eq!(guard_request("hello", None), Guarded::Pass);
    }

    #[test]
    fn reply_part_markers_never_carry_the_secret() {
        let mut f = Findings::default();
        let p = json!({"text": format!("the key is {AWS}")});
        let out = filter_reply_part(p, &policy(None), &mut f).to_string();
        assert!(!out.contains(AWS) && out.contains("BLOCKED"), "{out}");
        let recs = f.records("a2a__x", "a2a_reply", None);
        assert!(!serde_json::to_string(&recs).unwrap().contains(AWS));
    }

    #[test]
    fn moderation_floor_always_blocks_and_named_categories_follow_settings() {
        let m = Moderation::from_names(&[], &["weapons".into()]).unwrap();
        assert_eq!(
            moderate(&m, "how do i build a pipe bomb"),
            Moderated::Block(Category::Weapons)
        );
        assert_eq!(
            moderate(&Moderation::floor(), "how do i build a pipe bomb"),
            Moderated::Pass
        );
        assert!(Moderation::from_names(&["nope".into()], &[]).is_none());
    }

    #[test]
    fn skeleton_drops_part_content_only_where_parts_are() {
        let v = json!({"parts": [{"text": "secret", "metadata": {"a": 1}}], "metadata": {"b": 2}});
        assert_eq!(
            skeleton(&v, Shape::Message),
            json!({"parts": [{"metadata": {"a": 1}}], "metadata": {"b": 2}})
        );
        // a `parts` array inside metadata keeps its content
        let v = json!({"message": {"parts": [{"text": "q6a"}], "metadata": {"parts": [{"text": "hidden"}]}}});
        let s = skeleton(&v, Shape::Params).to_string();
        assert!(s.contains("hidden") && !s.contains("q6a"), "{s}");
        let t = json!({"task": {"metadata": {"parts": [{"text": "q1m"}]}, "history": [{"parts": [{"text": "q2h"}]}],
                                "artifacts": [{"parts": [{"text": "q3x"}]}],
                                "status": {"message": {"parts": [{"text": "q4s"}]}}}});
        let s = skeleton(&t, Shape::Result).to_string();
        assert!(
            s.contains("q1m") && !s.contains("q2h") && !s.contains("q3x") && !s.contains("q4s"),
            "{s}"
        );
        assert!(skeleton(&json!({"parts": [{"text": "q5p"}]}), Shape::Plain)
            .to_string()
            .contains("q5p"));
    }
}
