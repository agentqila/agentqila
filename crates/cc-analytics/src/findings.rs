//! Team workflow state of "Needs attention" findings (docs/findings-state.md).
//!
//! A finding is identified by `detector:entity` ([`FindingKey`]), never by category alone, so dismissing one approval
//! cannot hide another. Each recorded state carries the evidence string seen when the action was taken; when the live
//! evidence differs, a fixed or dismissed finding is open again ("new evidence"). A snooze ends at its `until`.
//!
//! Everything here is pure: the caller (Python) loads the stored row, passes `now` and the live evidence, and writes
//! back what [`transition`] returns. The same inputs always give the same answer.

use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

/// Longest `detector:entity` key, in bytes.
pub const MAX_KEY_LEN: usize = 256;
/// Longest detector name, in bytes.
pub const MAX_DETECTOR_LEN: usize = 64;
/// Longest evidence string, in bytes.
pub const MAX_EVIDENCE_LEN: usize = 256;
/// Longest reason, in bytes.
pub const MAX_REASON_LEN: usize = 500;
/// Longest owner principal id, in bytes.
pub const MAX_OWNER_LEN: usize = 128;
/// Longest snooze, in milliseconds (30 days).
pub const MAX_SNOOZE_MS: i64 = 30 * 24 * 3600 * 1000;
/// The reason recorded when new evidence reopens a finding.
pub const REASON_NEW_EVIDENCE: &str = "new evidence";
/// The reason recorded when a snooze ran out.
pub const REASON_SNOOZE_EXPIRED: &str = "snooze expired";
/// Detector families whose state belongs to another service (approvals, incidents): only `ack` and `assign` apply
/// here. Matched case-insensitively as a prefix (`approval*`, `pending-approvals*`, `incident*`, `open-incidents*`).
pub const AUTHORITATIVE_ELSEWHERE: &[&str] = &["pending-approvals", "approval", "incident", "open-incidents"];

/// A finding's identity: which detector raised it about which entity.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct FindingKey {
    /// Detector name: `[A-Za-z0-9._@-]{1,64}` (the entity charset without `:`).
    pub detector: String,
    /// Entity key: letters, digits and `._:@-` (no `/`: the key is one URL path segment).
    pub entity: String,
}

impl FindingKey {
    /// Parse `detector:entity` (split at the first colon), or the refusal code.
    pub fn parse(raw: &str) -> Result<FindingKey, Refusal> {
        if raw.is_empty() || raw.len() > MAX_KEY_LEN {
            return Err(Refusal::new("bad_key", "the key is empty or too long"));
        }
        let (d, e) = raw.split_once(':').ok_or_else(|| Refusal::new("bad_key", "the key is not detector:entity"))?;
        let d_ok = !d.is_empty()
            && d.len() <= MAX_DETECTOR_LEN
            && d.bytes().all(|b| b.is_ascii_alphanumeric() || b"._@-".contains(&b));
        let e_ok = !e.is_empty() && e.bytes().all(|b| b.is_ascii_alphanumeric() || b"._:@-".contains(&b));
        if !d_ok || !e_ok {
            return Err(Refusal::new("bad_key", "the key has characters outside the allowed set"));
        }
        Ok(FindingKey { detector: d.to_string(), entity: e.to_string() })
    }

    /// The canonical `detector:entity` string.
    pub fn as_string(&self) -> String {
        format!("{}:{}", self.detector, self.entity)
    }

    /// Is this finding's real state kept by another service?
    pub fn authoritative_elsewhere(&self) -> bool {
        let d = self.detector.to_ascii_lowercase();
        AUTHORITATIVE_ELSEWHERE.iter().any(|p| d.starts_with(p))
    }
}

/// Workflow status.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(rename_all = "lowercase")]
pub enum Status {
    /// Needs a look (the default when nothing is recorded).
    #[default]
    Open,
    /// Someone has seen it.
    Acknowledged,
    /// Hidden until `snooze_until`.
    Snoozed,
    /// Marked fixed (reason required); reopens on new evidence.
    Fixed,
    /// Dismissed (reason required); reopens on new evidence.
    Dismissed,
}

/// A recorded state (one row of `cc_finding_state`). Times are Unix milliseconds.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize, Default)]
pub struct State {
    /// The status.
    pub status: Status,
    /// Owner principal id, or empty.
    #[serde(default)]
    pub owner: String,
    /// Reason of the last action, or empty.
    #[serde(default)]
    pub reason: String,
    /// End of the snooze (snoozed only).
    #[serde(default)]
    pub snooze_until: Option<i64>,
    /// Evidence recorded when the last action was taken.
    #[serde(default)]
    pub evidence: String,
    /// Row version (0: never stored).
    #[serde(default)]
    pub version: i64,
}

/// An action on a finding.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "action", rename_all = "lowercase")]
pub enum Action {
    /// Acknowledge.
    Ack,
    /// Snooze until a time (at most 30 days ahead).
    Snooze {
        /// End of the snooze, Unix ms.
        until: i64,
    },
    /// Mark fixed.
    Fix {
        /// Why (required).
        #[serde(default)]
        reason: String,
    },
    /// Dismiss.
    Dismiss {
        /// Why (required).
        #[serde(default)]
        reason: String,
    },
    /// Open again.
    Reopen,
    /// Set or clear the owner only.
    Assign,
}

impl Action {
    /// The action's name.
    pub fn name(&self) -> &'static str {
        match self {
            Action::Ack => "ack",
            Action::Snooze { .. } => "snooze",
            Action::Fix { .. } => "fix",
            Action::Dismiss { .. } => "dismiss",
            Action::Reopen => "reopen",
            Action::Assign => "assign",
        }
    }
}

/// Why an action was refused: a stable code and a fixed text.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Refusal {
    /// `invalid_transition`, `reason_required`, `bad_reason`, `oversized`, `bad_until`, `bad_owner`, `bad_key`, `bad_evidence`,
    /// `authoritative_elsewhere`.
    pub code: String,
    /// Fixed text for the answer body.
    pub message: String,
}

impl Refusal {
    fn new(code: &str, message: &str) -> Refusal {
        Refusal { code: code.to_string(), message: message.to_string() }
    }
}

fn check_evidence(e: &str) -> Result<(), Refusal> {
    if e.len() > MAX_EVIDENCE_LEN {
        return Err(Refusal::new("oversized", "the evidence is longer than 256 bytes"));
    }
    if e.chars().any(|c| c.is_control()) {
        return Err(Refusal::new("bad_evidence", "the evidence has control characters"));
    }
    Ok(())
}

/// Validate an owner principal id: empty (no owner) or up to 128 characters of `A-Za-z0-9._@:-`.
pub fn check_owner(o: &str) -> Result<(), Refusal> {
    if o.len() > MAX_OWNER_LEN {
        return Err(Refusal::new("oversized", "the owner is longer than 128 bytes"));
    }
    if !o.bytes().all(|b| b.is_ascii_alphanumeric() || b"._@:-".contains(&b)) {
        return Err(Refusal::new("bad_owner", "the owner is not a principal id"));
    }
    Ok(())
}

fn check_reason(r: &str, required: bool) -> Result<String, Refusal> {
    let r = r.trim();
    if r.len() > MAX_REASON_LEN {
        return Err(Refusal::new("oversized", "the reason is longer than 500 bytes"));
    }
    if required && r.is_empty() {
        return Err(Refusal::new("reason_required", "this action needs a reason"));
    }
    if r.chars().any(|c| c.is_control()) {
        return Err(Refusal::new("bad_reason", "the reason has control characters"));
    }
    Ok(r.to_string())
}

/// The state as it stands at `now` against the live `evidence`: a fixed or dismissed finding whose recorded evidence
/// differs is open ("new evidence"); a snooze past its end is open ("snooze expired"). Owner and version are kept.
pub fn effective(current: &State, now: i64, evidence: &str) -> State {
    let mut s = current.clone();
    match s.status {
        Status::Fixed | Status::Dismissed if s.evidence != evidence => {
            s.status = Status::Open;
            s.reason = REASON_NEW_EVIDENCE.to_string();
            s.snooze_until = None;
        }
        Status::Snoozed if s.snooze_until.map_or(true, |u| now >= u) => {
            s.status = Status::Open;
            s.reason = REASON_SNOOZE_EXPIRED.to_string();
            s.snooze_until = None;
        }
        _ => {}
    }
    s
}

/// Apply `action` to `current` at `now`, with the live `evidence` and an optional new `owner`. The current state is
/// first made [`effective`] (so a dismissed finding with new evidence can be acted on as open). The result records
/// the live evidence and has `version + 1`.
pub fn transition(current: &State, action: &Action, now: i64, evidence: &str, owner: Option<&str>) -> Result<State, Refusal> {
    check_evidence(evidence)?;
    if let Some(o) = owner {
        check_owner(o)?;
    }
    let cur = effective(current, now, evidence);
    let invalid = || Refusal::new("invalid_transition", "this action does not apply to the finding's status");
    let mut next = cur.clone();
    next.snooze_until = None;
    match action {
        Action::Ack => {
            if !matches!(cur.status, Status::Open | Status::Snoozed) {
                return Err(invalid());
            }
            next.status = Status::Acknowledged;
            next.reason = String::new();
        }
        Action::Snooze { until } => {
            if matches!(cur.status, Status::Fixed | Status::Dismissed) {
                return Err(invalid());
            }
            if *until <= now || *until - now > MAX_SNOOZE_MS {
                return Err(Refusal::new("bad_until", "a snooze ends in the future, at most 30 days ahead"));
            }
            next.status = Status::Snoozed;
            next.snooze_until = Some(*until);
            next.reason = String::new();
        }
        Action::Fix { reason } | Action::Dismiss { reason } => {
            let r = check_reason(reason, true)?;
            if matches!(cur.status, Status::Fixed | Status::Dismissed) {
                return Err(invalid());
            }
            next.status = if matches!(action, Action::Fix { .. }) { Status::Fixed } else { Status::Dismissed };
            next.reason = r;
        }
        Action::Reopen => {
            if cur.status == Status::Open {
                return Err(invalid());
            }
            next.status = Status::Open;
            next.reason = String::new();
        }
        Action::Assign => {
            if owner.is_none() {
                return Err(Refusal::new("bad_owner", "assign needs an owner (empty clears it)"));
            }
            next.snooze_until = cur.snooze_until;
        }
    }
    if let Some(o) = owner {
        next.owner = o.to_string();
    }
    next.evidence = evidence.to_string();
    next.version = cur.version + 1;
    Ok(next)
}

/// [`transition`] for a key: refuses `authoritative_elsewhere` for anything but `ack` and `assign` on a finding whose
/// state belongs to another service (approvals, incidents).
pub fn transition_key(key: &FindingKey, current: &State, action: &Action, now: i64, evidence: &str, owner: Option<&str>) -> Result<State, Refusal> {
    if key.authoritative_elsewhere() && !matches!(action, Action::Ack | Action::Assign) {
        return Err(Refusal::new(
            "authoritative_elsewhere",
            "this finding's state is kept by its own service; only acknowledge and owner apply here",
        ));
    }
    transition(current, action, now, evidence, owner)
}

/// A live item as the UI has it.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct LiveItem {
    /// `detector:entity`.
    pub key: String,
    /// The live evidence.
    #[serde(default)]
    pub evidence: String,
}

/// One answer per live item.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct View {
    /// `detector:entity`.
    pub key: String,
    /// Effective status.
    pub status: Status,
    /// Owner or empty.
    pub owner: String,
    /// Reason or empty.
    pub reason: String,
    /// Snooze end (snoozed only).
    pub until: Option<i64>,
    /// Row version (0: nothing stored).
    pub version: i64,
    /// Was the item reopened by new evidence or an expired snooze?
    pub reopened: bool,
}

/// For each live item, its effective status/owner/reason/until (no stored state: open, version 0). States are keyed
/// by `detector:entity`; a state with no live item is not reported. Output order is the items' order.
pub fn merge_view(items: &[LiveItem], states: &BTreeMap<String, State>, now: i64) -> Vec<View> {
    items
        .iter()
        .map(|it| {
            let stored = states.get(&it.key).cloned().unwrap_or_default();
            let e = effective(&stored, now, &it.evidence);
            View {
                key: it.key.clone(),
                status: e.status,
                owner: e.owner.clone(),
                reason: e.reason.clone(),
                until: e.snooze_until,
                version: e.version,
                reopened: e.status != stored.status,
            }
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    const NOW: i64 = 1_800_000_000_000;
    const DAY: i64 = 24 * 3600 * 1000;

    fn dismissed(ev: &str) -> State {
        transition(&State::default(), &Action::Dismiss { reason: "known".into() }, NOW, ev, None).unwrap()
    }

    #[test]
    fn key_parse_and_bounds() {
        let k = FindingKey::parse("pending-approvals:r1").unwrap();
        assert_eq!((k.detector.as_str(), k.entity.as_str()), ("pending-approvals", "r1"));
        assert!(k.authoritative_elsewhere());
        assert_eq!(FindingKey::parse("cost-spike:ws_a.run:9").unwrap().entity, "ws_a.run:9");
        for bad in ["", "nocolon", "d:a/b", ":e", "d:", "d d:e", "d:e e", "d:<x>", &format!("d:{}", "x".repeat(300))] {
            assert_eq!(FindingKey::parse(bad).unwrap_err().code, "bad_key", "{bad}");
        }
    }

    #[test]
    fn ack_snooze_fix_dismiss_reopen() {
        let s0 = State::default();
        let a = transition(&s0, &Action::Ack, NOW, "e", None).unwrap();
        assert_eq!((a.status, a.version), (Status::Acknowledged, 1));
        assert_eq!(transition(&a, &Action::Ack, NOW, "e", None).unwrap_err().code, "invalid_transition");
        let f = transition(&a, &Action::Fix { reason: "patched".into() }, NOW, "e", None).unwrap();
        assert_eq!((f.status, f.reason.as_str(), f.version), (Status::Fixed, "patched", 2));
        assert_eq!(transition(&f, &Action::Ack, NOW, "e", None).unwrap_err().code, "invalid_transition");
        let r = transition(&f, &Action::Reopen, NOW, "e", None).unwrap();
        assert_eq!(r.status, Status::Open);
        assert_eq!(transition(&r, &Action::Reopen, NOW, "e", None).unwrap_err().code, "invalid_transition");
    }

    #[test]
    fn reason_required() {
        for a in [Action::Fix { reason: "  ".into() }, Action::Dismiss { reason: String::new() }] {
            assert_eq!(transition(&State::default(), &a, NOW, "e", None).unwrap_err().code, "reason_required");
        }
    }

    #[test]
    fn reopen_on_new_evidence() {
        let d = dismissed("count=3");
        assert_eq!(effective(&d, NOW + DAY, "count=3").status, Status::Dismissed);
        let e = effective(&d, NOW + DAY, "count=4");
        assert_eq!((e.status, e.reason.as_str()), (Status::Open, REASON_NEW_EVIDENCE));
        // acting on it treats it as open: it can be dismissed again with the new evidence recorded
        let d2 = transition(&d, &Action::Dismiss { reason: "still known".into() }, NOW, "count=4", None).unwrap();
        assert_eq!((d2.status, d2.evidence.as_str()), (Status::Dismissed, "count=4"));
        // acknowledged is not reopened by evidence (it is still visible)
        let a = transition(&State::default(), &Action::Ack, NOW, "x", None).unwrap();
        assert_eq!(effective(&a, NOW, "y").status, Status::Acknowledged);
    }

    #[test]
    fn snooze_bounds_and_expiry() {
        let s0 = State::default();
        assert_eq!(transition(&s0, &Action::Snooze { until: NOW }, NOW, "e", None).unwrap_err().code, "bad_until");
        assert_eq!(transition(&s0, &Action::Snooze { until: NOW + 31 * DAY }, NOW, "e", None).unwrap_err().code, "bad_until");
        let s = transition(&s0, &Action::Snooze { until: NOW + DAY }, NOW, "e", None).unwrap();
        assert_eq!(effective(&s, NOW + DAY - 1, "e").status, Status::Snoozed);
        let x = effective(&s, NOW + DAY, "e");
        assert_eq!((x.status, x.reason.as_str(), x.snooze_until), (Status::Open, REASON_SNOOZE_EXPIRED, None));
        assert!(transition(&s0, &Action::Snooze { until: NOW + 30 * DAY }, NOW, "e", None).is_ok());
    }

    #[test]
    fn bounds_owner_evidence_reason() {
        let s0 = State::default();
        let long = "x".repeat(257);
        assert_eq!(transition(&s0, &Action::Ack, NOW, &long, None).unwrap_err().code, "oversized");
        assert_eq!(transition(&s0, &Action::Ack, NOW, "a\nb", None).unwrap_err().code, "bad_evidence");
        assert_eq!(transition(&s0, &Action::Ack, NOW, "e", Some(&"o".repeat(129))).unwrap_err().code, "oversized");
        assert_eq!(transition(&s0, &Action::Ack, NOW, "e", Some("bob smith")).unwrap_err().code, "bad_owner");
        let big = Action::Fix { reason: "r".repeat(501) };
        assert_eq!(transition(&s0, &big, NOW, "e", None).unwrap_err().code, "oversized");
        let a = transition(&s0, &Action::Assign, NOW, "e", Some("alice@x.io")).unwrap();
        assert_eq!((a.status, a.owner.as_str()), (Status::Open, "alice@x.io"));
        assert_eq!(transition(&a, &Action::Assign, NOW, "e", Some("")).unwrap().owner, "");
        assert_eq!(transition(&s0, &Action::Assign, NOW, "e", None).unwrap_err().code, "bad_owner");
    }

    #[test]
    fn authoritative_elsewhere_allows_only_annotations() {
        let k = FindingKey::parse("pending-approvals:r1").unwrap();
        let s0 = State::default();
        for a in [Action::Dismiss { reason: "x".into() }, Action::Fix { reason: "x".into() }, Action::Snooze { until: NOW + DAY }] {
            assert_eq!(transition_key(&k, &s0, &a, NOW, "e", None).unwrap_err().code, "authoritative_elsewhere");
        }
        assert!(transition_key(&k, &s0, &Action::Ack, NOW, "e", None).is_ok());
        assert!(transition_key(&k, &s0, &Action::Assign, NOW, "e", Some("bob")).is_ok());
        let other = FindingKey::parse("cost-spike:r1").unwrap();
        assert!(transition_key(&other, &s0, &Action::Dismiss { reason: "x".into() }, NOW, "e", None).is_ok());
    }

    #[test]
    fn merge_view_one_answer_per_item() {
        let mut states = BTreeMap::new();
        states.insert("stale-agents:r1".to_string(), dismissed("n=1"));
        states.insert("stale-agents:gone".to_string(), dismissed("n=1"));
        let items = vec![
            LiveItem { key: "stale-agents:r1".into(), evidence: "n=1".into() },
            LiveItem { key: "stale-agents:r2".into(), evidence: "n=1".into() },
            LiveItem { key: "stale-agents:r1x".into(), evidence: "n=2".into() },
        ];
        let v = merge_view(&items, &states, NOW);
        assert_eq!(v.len(), 3);
        assert_eq!((v[0].status, v[0].version), (Status::Dismissed, 1));
        assert_eq!((v[1].status, v[1].version), (Status::Open, 0)); // dismissing r1 does not hide r2
        assert_eq!(v[2].status, Status::Open);
        let mut later = items.clone();
        later[0].evidence = "n=2".into();
        let v2 = merge_view(&later, &states, NOW);
        assert!(v2[0].reopened && v2[0].status == Status::Open);
    }

    #[test]
    fn deterministic() {
        let s = dismissed("e");
        let a = transition(&s, &Action::Reopen, NOW, "e", Some("bob")).unwrap();
        let b = transition(&s, &Action::Reopen, NOW, "e", Some("bob")).unwrap();
        assert_eq!(a, b);
        let j: Action = serde_json::from_str(r#"{"action":"snooze","until":5}"#).unwrap();
        assert_eq!(j, Action::Snooze { until: 5 });
    }

    #[test]
    fn attention_p0_item_ids_parse() {
        let ids: Vec<String> = serde_json::from_str(include_str!("../../../fixtures/attention_item_ids.json")).unwrap();
        assert!(ids.len() > 20);
        for id in &ids {
            let k = FindingKey::parse(id).unwrap_or_else(|e| panic!("{id}: {e:?}"));
            assert_eq!(&k.as_string(), id);
        }
        assert!(FindingKey::parse("over-Budget_1:x").is_ok());
        assert_eq!(FindingKey::parse("a/b:x").unwrap_err().code, "bad_key");
        assert_eq!(FindingKey::parse(&format!("{}:x", "d".repeat(65))).unwrap_err().code, "bad_key");
    }

    #[test]
    fn authority_by_family_case_insensitive() {
        for d in ["approvals-unknown", "Pending-Approvals", "approval", "approvals", "incident", "incidents", "Incident-open", "open-incidents"] {
            assert!(FindingKey::parse(&format!("{d}:x")).unwrap().authoritative_elsewhere(), "{d}");
        }
        for d in ["cost-spike", "no-budget", "held", "guard-blocks"] {
            assert!(!FindingKey::parse(&format!("{d}:x")).unwrap().authoritative_elsewhere(), "{d}");
        }
    }

    #[test]
    fn reason_control_chars_are_bad_reason() {
        let a = Action::Fix { reason: "a\u{7}b".into() };
        assert_eq!(transition(&State::default(), &a, NOW, "e", None).unwrap_err().code, "bad_reason");
    }

    /// The JSON op used by the binding.
    #[test]
    fn op_json() {
        let out = op(r#"{"op":"transition","key":"cost-spike:a","action":{"action":"ack"},"now":1,"evidence":"e"}"#);
        assert!(out.contains("\"acknowledged\""), "{out}");
        let out = op(r#"{"op":"transition","key":"bad","action":{"action":"ack"},"now":1,"evidence":"e"}"#);
        assert!(out.contains("bad_key"), "{out}");
        assert!(op("nonsense").contains("bad_input"));
    }
}

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case")]
enum OpIn {
    Transition {
        key: String,
        #[serde(default)]
        current: Option<State>,
        action: Action,
        now: i64,
        #[serde(default)]
        evidence: String,
        #[serde(default)]
        owner: Option<String>,
    },
    MergeView {
        items: Vec<LiveItem>,
        #[serde(default)]
        states: BTreeMap<String, State>,
        now: i64,
    },
    ParseKey {
        key: String,
    },
}

/// The JSON entry point for bindings: `{"op": "transition" | "merge_view" | "parse_key", ...}`. Answers
/// `{"ok": true, ...}` or `{"ok": false, "refusal": {code, message}}`; never panics on bad input.
pub fn op(input: &str) -> String {
    let refused = |r: Refusal| serde_json::json!({"ok": false, "refusal": r}).to_string();
    let req: OpIn = match serde_json::from_str(input) {
        Ok(r) => r,
        Err(_) => return refused(Refusal::new("bad_input", "the request is not a findings op")),
    };
    match req {
        OpIn::ParseKey { key } => match FindingKey::parse(&key) {
            Ok(k) => serde_json::json!({"ok": true, "key": k.as_string(), "detector": k.detector, "entity": k.entity,
                                        "authoritative_elsewhere": k.authoritative_elsewhere()}).to_string(),
            Err(r) => refused(r),
        },
        OpIn::Transition { key, current, action, now, evidence, owner } => {
            let k = match FindingKey::parse(&key) {
                Ok(k) => k,
                Err(r) => return refused(r),
            };
            let cur = current.unwrap_or_default();
            let from = effective(&cur, now, &evidence).status;
            match transition_key(&k, &cur, &action, now, &evidence, owner.as_deref()) {
                Ok(s) => serde_json::json!({"ok": true, "from": from, "state": s, "action": action.name()}).to_string(),
                Err(r) => refused(r),
            }
        }
        OpIn::MergeView { items, states, now } => {
            serde_json::json!({"ok": true, "view": merge_view(&items, &states, now)}).to_string()
        }
    }
}
