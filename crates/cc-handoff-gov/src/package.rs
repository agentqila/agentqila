//! The governed package: what travels between agents, the restrictions each item carries, and how the package's
//! integrity is proved. Old `ContextPackage` JSON (no `version`) parses as an unverified legacy package.
use crate::canonical::{canonical_json, Keys};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::BTreeSet;
use std::fmt;

/// The governed package format version. Legacy `ContextPackage` JSON is version 1 (it has no `version` field).
pub const PACKAGE_VERSION: u16 = 2;
/// Larger package JSON is refused before parsing.
pub const MAX_PACKAGE_BYTES: usize = 16 * 1024 * 1024;
/// Longest time-to-live a sender may give a package: 7 days.
pub const MAX_TTL_S: u64 = 7 * 24 * 3600;
/// The label every item of a legacy package carries, so the fact that it was never verified travels with it.
pub const LEGACY_LABEL: &str = "unverified";

/// Whether an item's content is the original or something made from it.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Form {
    /// The content as its owner had it.
    #[default]
    Original,
    /// Compressed, redacted, withheld or summarised.
    Derived,
}

/// What an item requires wherever it goes. Restrictions only accumulate: [`Restrictions::merge`] never drops one.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Restrictions {
    /// Sensitivity labels, e.g. `finance`, `restricted`, `unverified`.
    pub labels: BTreeSet<String>,
    /// May the original (un-derived) content leave its owner? False: only a derived form may be sealed.
    pub original_content: bool,
    /// May a recipient pass the item (or anything derived from it) on in a new package?
    pub export: bool,
}

impl Default for Restrictions {
    fn default() -> Self {
        Self { labels: BTreeSet::new(), original_content: true, export: true }
    }
}

impl Restrictions {
    /// The union of two restriction sets: every label of both; a permission only where both grant it.
    pub fn merge(&self, other: &Restrictions) -> Restrictions {
        Restrictions {
            labels: self.labels.union(&other.labels).cloned().collect(),
            original_content: self.original_content && other.original_content,
            export: self.export && other.export,
        }
    }
}

/// One piece of context in a package.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Item {
    /// Stable id (the interceptor's packet id, or `<parent>~<level>` for a compressed copy).
    pub id: String,
    /// Where it came from: `tool`, `doc`, ...
    #[serde(default)]
    pub source_type: String,
    /// The source's name.
    #[serde(default)]
    pub source_name: String,
    /// Original or derived.
    #[serde(default)]
    pub form: Form,
    /// The text.
    pub content: String,
    /// What it requires.
    #[serde(default)]
    pub restrictions: Restrictions,
    /// Every ancestor id, nearest first.
    #[serde(default)]
    pub parent_ids: Vec<String>,
    /// What was done to it, in order: `compress:O2`, `redact:pii`, `withhold:label.restricted`, ...
    #[serde(default)]
    pub transformations: Vec<String>,
    /// The packages it arrived through. Non-empty means a recipient holds it, so `export` applies.
    #[serde(default)]
    pub received_via: Vec<String>,
}

/// A sealed package. `mac` is the keyed blake3 MAC (hex) of the canonical JSON of every other field.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct GovernedPackage {
    /// [`PACKAGE_VERSION`] (1 for a parsed legacy package, which is never sealed).
    pub version: u16,
    /// Unique id chosen by the sender.
    pub package_id: String,
    /// The project it belongs to (`local` on a single-user install).
    pub project: String,
    /// The sending agent.
    pub sender: String,
    /// The agents allowed to import it.
    pub recipients: Vec<String>,
    /// Unix seconds when sealed.
    pub issued_at: u64,
    /// Unix seconds after which it is refused.
    pub expires_at: u64,
    /// Digest of the handoff policy in force when sealed.
    pub policy_digest: String,
    /// The items.
    pub items: Vec<Item>,
    /// The MAC; empty before sealing and on legacy packages.
    #[serde(default)]
    pub mac: String,
}

/// What a sender asks to seal.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PackageDraft {
    /// Unique id (the host makes one, e.g. a uuid4).
    pub package_id: String,
    /// The sending agent.
    pub sender: String,
    /// The agents allowed to import it.
    pub recipients: Vec<String>,
    /// Time to live in seconds, 1 to [`MAX_TTL_S`].
    pub ttl_s: u64,
    /// The items.
    pub items: Vec<Item>,
}

/// Why a draft cannot be sealed.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SealError {
    /// A field is malformed (the message never repeats the value).
    Invalid(&'static str),
    /// `ttl_s` is 0 or above [`MAX_TTL_S`].
    BadTtl,
    /// No recipients.
    NoRecipients,
    /// This received item (or a copy of one) may not be passed on.
    ExportNotPermitted(String),
    /// This item is an original whose restrictions forbid the original leaving.
    OriginalNotPermitted(String),
}

impl SealError {
    /// Stable code for hosts and tests.
    pub fn code(&self) -> &'static str {
        match self {
            SealError::Invalid(_) => "invalid",
            SealError::BadTtl => "bad_ttl",
            SealError::NoRecipients => "no_recipients",
            SealError::ExportNotPermitted(_) => "export_not_permitted",
            SealError::OriginalNotPermitted(_) => "original_not_permitted",
        }
    }
}

impl fmt::Display for SealError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            SealError::Invalid(what) => write!(f, "invalid: {what}"),
            SealError::BadTtl => write!(f, "bad_ttl: ttl_s must be 1 to {MAX_TTL_S}"),
            SealError::NoRecipients => write!(f, "no_recipients: a package needs at least one recipient"),
            SealError::ExportNotPermitted(id) => write!(f, "export_not_permitted: item {id} may not be passed on"),
            SealError::OriginalNotPermitted(id) => {
                write!(f, "original_not_permitted: item {id} may only travel in a derived form")
            }
        }
    }
}

/// Ids (packages, items, agents, projects, rules): 1-128 of `[A-Za-z0-9._:~@+-]`. Anything else is refused, so an
/// id can never smuggle content into a decision record.
pub fn valid_id(s: &str) -> bool {
    !s.is_empty() && s.len() <= 128 && s.chars().all(|c| c.is_ascii_alphanumeric() || "._:~@+-".contains(c))
}

/// Labels and roles: 1-64 of `[a-z0-9_.-]`.
pub fn valid_label(s: &str) -> bool {
    !s.is_empty() && s.len() <= 64 && s.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b"_.-".contains(&b))
}

pub(crate) fn check_items(items: &[Item]) -> Result<(), &'static str> {
    let mut seen = BTreeSet::new();
    for it in items {
        if !valid_id(&it.id) {
            return Err("item id");
        }
        if !seen.insert(it.id.as_str()) {
            return Err("duplicate item id");
        }
        if !it.restrictions.labels.iter().all(|l| valid_label(l)) {
            return Err("label");
        }
        if !it.parent_ids.iter().chain(&it.received_via).all(|p| valid_id(p)) {
            return Err("parent or package id");
        }
    }
    Ok(())
}

impl GovernedPackage {
    fn mac_input(&self) -> String {
        let mut unsigned = self.clone();
        unsigned.mac = String::new();
        canonical_json(&serde_json::to_value(&unsigned).expect("a package always serializes"))
            .expect("a package is a few levels deep")
    }

    /// True when `mac` is the MAC of this package under `keys` (constant-time comparison).
    pub fn verify(&self, keys: &Keys) -> bool {
        // `Hash::from_hex` also takes uppercase; the MAC this crate writes is lowercase, so only that is accepted.
        if self.mac.bytes().any(|b| b.is_ascii_uppercase()) {
            return false;
        }
        match blake3::Hash::from_hex(&self.mac) {
            Ok(mac) => mac == keys.mac(self.mac_input().as_bytes()),
            Err(_) => false,
        }
    }

    /// The canonical JSON of the whole package (MAC included): what the record's keyed `package_digest` is over.
    pub fn canonical(&self) -> String {
        canonical_json(&serde_json::to_value(self).expect("a package always serializes"))
            .expect("a package is a few levels deep")
    }
}

/// Seal a draft for `project` at `now` (unix seconds). Refuses originals that may not leave and received items
/// that may not be passed on: restrictions are enforced here, not left to the host.
pub fn seal(draft: PackageDraft, keys: &Keys, project: &str, policy_digest: &str, now: u64) -> Result<GovernedPackage, SealError> {
    if !valid_id(&draft.package_id) {
        return Err(SealError::Invalid("package id"));
    }
    if !valid_id(project) {
        return Err(SealError::Invalid("project"));
    }
    if !valid_id(&draft.sender) {
        return Err(SealError::Invalid("sender"));
    }
    if draft.recipients.is_empty() {
        return Err(SealError::NoRecipients);
    }
    if !draft.recipients.iter().all(|r| valid_id(r)) {
        return Err(SealError::Invalid("recipient"));
    }
    if draft.ttl_s == 0 || draft.ttl_s > MAX_TTL_S {
        return Err(SealError::BadTtl);
    }
    check_items(&draft.items).map_err(SealError::Invalid)?;
    for it in &draft.items {
        if it.form == Form::Original && !it.restrictions.original_content {
            return Err(SealError::OriginalNotPermitted(it.id.clone()));
        }
        if !it.restrictions.export && !it.received_via.is_empty() {
            return Err(SealError::ExportNotPermitted(it.id.clone()));
        }
    }
    let mut pkg = GovernedPackage {
        version: PACKAGE_VERSION,
        package_id: draft.package_id,
        project: project.to_string(),
        sender: draft.sender,
        recipients: draft.recipients,
        issued_at: now,
        expires_at: now.saturating_add(draft.ttl_s),
        policy_digest: policy_digest.to_string(),
        items: draft.items,
        mac: String::new(),
    };
    pkg.mac = keys.mac(pkg.mac_input().as_bytes()).to_hex().to_string();
    Ok(pkg)
}

#[derive(Deserialize)]
struct LegacyEntry {
    packet_id: String,
    #[serde(default)]
    source_type: String,
    #[serde(default)]
    source_name: String,
    compressed_text: String,
}

#[derive(Deserialize)]
struct LegacyPackage {
    package_id: String,
    source_agent_id: String,
    entries: Vec<LegacyEntry>,
}

/// What an incoming JSON document turned out to be.
#[derive(Debug, Clone, PartialEq)]
pub enum Incoming {
    /// A version-2 package (not yet verified: the governor checks the MAC).
    Governed(GovernedPackage),
    /// Old `ContextPackage` JSON, converted: version 1, no MAC, every item labelled [`LEGACY_LABEL`].
    Legacy(GovernedPackage),
    /// A `version` other than [`PACKAGE_VERSION`].
    Unsupported,
    /// Not JSON, too large, wrong shape, or a malformed id or label.
    Malformed,
}

/// Classify and parse incoming package JSON. Never panics.
pub fn parse_incoming(json: &str) -> Incoming {
    if json.len() > MAX_PACKAGE_BYTES {
        return Incoming::Malformed;
    }
    let Ok(v) = serde_json::from_str::<Value>(json) else { return Incoming::Malformed };
    let Some(obj) = v.as_object() else { return Incoming::Malformed };
    if let Some(ver) = obj.get("version") {
        if ver.as_u64() != Some(PACKAGE_VERSION as u64) {
            return Incoming::Unsupported;
        }
        return match serde_json::from_value::<GovernedPackage>(v) {
            Ok(p)
                if valid_id(&p.package_id)
                    && valid_id(&p.project)
                    && valid_id(&p.sender)
                    && p.recipients.iter().all(|r| valid_id(r))
                    && p.expires_at > p.issued_at
                    && p.expires_at - p.issued_at <= MAX_TTL_S
                    && check_items(&p.items).is_ok() =>
            {
                Incoming::Governed(p)
            }
            _ => Incoming::Malformed,
        };
    }
    if !obj.contains_key("entries") {
        return Incoming::Malformed;
    }
    let Ok(legacy) = serde_json::from_value::<LegacyPackage>(v) else { return Incoming::Malformed };
    let items: Vec<Item> = legacy
        .entries
        .into_iter()
        .map(|e| Item {
            id: e.packet_id,
            source_type: e.source_type,
            source_name: e.source_name,
            form: Form::Derived,
            content: e.compressed_text,
            restrictions: Restrictions { labels: [LEGACY_LABEL.to_string()].into(), ..Restrictions::default() },
            parent_ids: Vec::new(),
            transformations: vec!["legacy_import".to_string()],
            received_via: Vec::new(),
        })
        .collect();
    if !valid_id(&legacy.package_id) || !valid_id(&legacy.source_agent_id) || check_items(&items).is_err() {
        return Incoming::Malformed;
    }
    Incoming::Legacy(GovernedPackage {
        version: 1,
        package_id: legacy.package_id,
        project: String::new(),
        sender: legacy.source_agent_id,
        recipients: Vec::new(),
        issued_at: 0,
        expires_at: 0,
        policy_digest: String::new(),
        items,
        mac: String::new(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn item(id: &str, content: &str) -> Item {
        Item {
            id: id.into(),
            source_type: "tool".into(),
            source_name: "fetch".into(),
            form: Form::Original,
            content: content.into(),
            restrictions: Restrictions::default(),
            parent_ids: vec![],
            transformations: vec![],
            received_via: vec![],
        }
    }

    fn draft(items: Vec<Item>) -> PackageDraft {
        PackageDraft { package_id: "p1".into(), sender: "agent-a".into(), recipients: vec!["agent-b".into()], ttl_s: 60, items }
    }

    fn keys() -> Keys {
        Keys::new(&[9u8; 32])
    }

    #[test]
    fn a_sealed_package_verifies_and_round_trips_through_json() {
        let p = seal(draft(vec![item("i1", "hello")]), &keys(), "local", "pd", 1000).unwrap();
        assert_eq!((p.version, p.issued_at, p.expires_at), (PACKAGE_VERSION, 1000, 1060));
        assert!(p.verify(&keys()));
        let back = match parse_incoming(&serde_json::to_string(&p).unwrap()) {
            Incoming::Governed(b) => b,
            other => panic!("{other:?}"),
        };
        assert!(back.verify(&keys()));
    }

    #[test]
    fn any_change_or_another_key_fails_verification() {
        let p = seal(draft(vec![item("i1", "hello")]), &keys(), "local", "pd", 1000).unwrap();
        assert!(!p.verify(&Keys::new(&[8u8; 32])));
        let mut q = p.clone();
        q.items[0].content = "hellO".into();
        assert!(!q.verify(&keys()));
        let mut r = p.clone();
        r.items[0].restrictions.labels.clear();
        r.items[0].restrictions.labels.insert("x".into());
        assert!(!r.verify(&keys()));
        let mut s = p.clone();
        s.expires_at += 1;
        assert!(!s.verify(&keys()));
        let mut t = p;
        t.mac = "zz".into();
        assert!(!t.verify(&keys()));
    }

    #[test]
    fn json_key_order_and_whitespace_do_not_matter() {
        let p = seal(draft(vec![item("i1", "hello")]), &keys(), "local", "pd", 1000).unwrap();
        let v = serde_json::to_value(&p).unwrap();
        let reordered = serde_json::to_string_pretty(&v).unwrap();
        match parse_incoming(&reordered) {
            Incoming::Governed(b) => assert!(b.verify(&keys())),
            other => panic!("{other:?}"),
        }
    }

    #[test]
    fn seal_refuses_bad_drafts() {
        let k = keys();
        let mut d = draft(vec![item("i1", "x")]);
        d.recipients.clear();
        assert_eq!(seal(d, &k, "local", "", 0).unwrap_err(), SealError::NoRecipients);
        let mut d = draft(vec![item("i1", "x")]);
        d.ttl_s = MAX_TTL_S + 1;
        assert_eq!(seal(d, &k, "local", "", 0).unwrap_err(), SealError::BadTtl);
        let d = draft(vec![item("i1", "x"), item("i1", "y")]);
        assert_eq!(seal(d, &k, "local", "", 0).unwrap_err().code(), "invalid");
        let d = draft(vec![item("alice@example.com is here", "x")]);
        let e = seal(d, &k, "local", "", 0).unwrap_err();
        assert_eq!(e.code(), "invalid");
        assert!(!e.to_string().contains("alice"));
    }

    #[test]
    fn an_uppercase_mac_is_refused_even_though_it_decodes() {
        let mut p = seal(draft(vec![item("i1", "hello")]), &keys(), "local", "pd", 1000).unwrap();
        assert!(p.verify(&keys()));
        p.mac = p.mac.to_uppercase();
        assert!(!p.verify(&keys()));
    }

    #[test]
    fn an_empty_or_missing_mac_never_verifies() {
        let p = seal(draft(vec![item("i1", "hello")]), &keys(), "local", "pd", 1000).unwrap();
        let mut empty = p.clone();
        empty.mac = String::new();
        assert!(!empty.verify(&keys()));
        let mut v = serde_json::to_value(&p).unwrap();
        v.as_object_mut().unwrap().remove("mac");
        match parse_incoming(&v.to_string()) {
            Incoming::Governed(b) => {
                assert!(b.mac.is_empty());
                assert!(!b.verify(&keys()));
            }
            other => panic!("{other:?}"),
        }
    }

    #[test]
    fn changing_any_restriction_field_fails_verification() {
        let p = seal(draft(vec![item("i1", "hello")]), &keys(), "local", "pd", 1000).unwrap();
        let mut a = p.clone();
        a.items[0].restrictions.export = false;
        assert!(!a.verify(&keys()));
        let mut b = p.clone();
        b.items[0].restrictions.original_content = false;
        assert!(!b.verify(&keys()));
        let mut c = p;
        c.items[0].form = Form::Derived;
        assert!(!c.verify(&keys()));
    }

    #[test]
    fn non_ascii_and_escaped_strings_survive_a_pretty_print_round_trip() {
        let text = "caf\u{e9} \u{65e5}\u{672c}\u{8a9e} \u{1F600} \"quoted\" back\\slash\ttab\nnewline \u{7} \u{2028}";
        let p = seal(draft(vec![item("i1", text)]), &keys(), "local", "pd", 1000).unwrap();
        let pretty = serde_json::to_string_pretty(&serde_json::to_value(&p).unwrap()).unwrap();
        match parse_incoming(&pretty) {
            Incoming::Governed(b) => {
                assert_eq!(b.items[0].content, text);
                assert!(b.verify(&keys()));
            }
            other => panic!("{other:?}"),
        }
    }

    #[test]
    fn ttl_zero_is_refused_and_a_package_over_the_maximum_life_is_malformed() {
        let mut d = draft(vec![item("i1", "x")]);
        d.ttl_s = 0;
        assert_eq!(seal(d, &keys(), "local", "", 0).unwrap_err(), SealError::BadTtl);
        let mut d = draft(vec![item("i1", "x")]);
        d.ttl_s = MAX_TTL_S;
        let p = seal(d, &keys(), "local", "", 5).unwrap();
        assert!(matches!(parse_incoming(&serde_json::to_string(&p).unwrap()), Incoming::Governed(_)));
        let mut v = serde_json::to_value(&p).unwrap();
        v["expires_at"] = json!(5 + MAX_TTL_S + 1);
        assert_eq!(parse_incoming(&v.to_string()), Incoming::Malformed);
        // A life of zero or less is not a package `seal` can produce.
        for expires_at in [5u64, 4] {
            v["expires_at"] = json!(expires_at);
            assert_eq!(parse_incoming(&v.to_string()), Incoming::Malformed, "expires_at {expires_at}");
        }
    }

    #[test]
    fn seal_refuses_a_malformed_project() {
        let e = seal(draft(vec![item("i1", "x")]), &keys(), "bad project!", "", 0).unwrap_err();
        assert_eq!(e, SealError::Invalid("project"));
        assert!(seal(draft(vec![item("i1", "x")]), &keys(), "", "", 0).is_err());
    }

    #[test]
    fn a_mac_key_nested_inside_an_item_is_refused() {
        let p = seal(draft(vec![item("i1", "x")]), &keys(), "local", "", 0).unwrap();
        let mut v = serde_json::to_value(&p).unwrap();
        v["items"][0]["mac"] = json!("");
        assert_eq!(parse_incoming(&v.to_string()), Incoming::Malformed);
    }

    #[test]
    fn original_and_export_permissions_are_separate() {
        let k = keys();
        let mut original = item("i1", "x");
        original.restrictions.original_content = false;
        assert_eq!(seal(draft(vec![original.clone()]), &k, "local", "", 0).unwrap_err(), SealError::OriginalNotPermitted("i1".into()));
        original.form = Form::Derived;
        assert!(seal(draft(vec![original]), &k, "local", "", 0).is_ok());

        let mut no_export = item("i2", "x");
        no_export.restrictions.export = false;
        assert!(seal(draft(vec![no_export.clone()]), &k, "local", "", 0).is_ok(), "the owner may send it");
        no_export.received_via.push("p0".into());
        assert_eq!(seal(draft(vec![no_export]), &k, "local", "", 0).unwrap_err(), SealError::ExportNotPermitted("i2".into()));
    }

    #[test]
    fn merge_only_adds_restrictions() {
        let a = Restrictions { labels: ["finance".to_string()].into(), original_content: true, export: false };
        let b = Restrictions { labels: ["restricted".to_string()].into(), original_content: false, export: true };
        let m = a.merge(&b);
        assert_eq!(m.labels.len(), 2);
        assert!(!m.original_content && !m.export);
    }

    #[test]
    fn legacy_context_package_json_parses_as_unverified() {
        let old = json!({
            "package_id": "5b1d", "source_agent_id": "default", "span_id": "s", "created_at": 1.5,
            "entries": [{"packet_id": "k1", "source_type": "tool", "source_name": "fetch",
                         "compressed_text": "hello", "tokens": 3}],
            "total_tokens": 3, "compression_summary": {"original_tokens": 4}
        });
        match parse_incoming(&old.to_string()) {
            Incoming::Legacy(p) => {
                assert_eq!((p.version, p.sender.as_str(), p.items.len()), (1, "default", 1));
                assert!(p.items[0].restrictions.labels.contains(LEGACY_LABEL));
                assert_eq!(p.items[0].form, Form::Derived);
                assert!(p.mac.is_empty());
            }
            other => panic!("{other:?}"),
        }
    }

    #[test]
    fn unknown_versions_fields_and_garbage_are_refused() {
        assert_eq!(parse_incoming(r#"{"version": 3}"#), Incoming::Unsupported);
        assert_eq!(parse_incoming("not json"), Incoming::Malformed);
        assert_eq!(parse_incoming("[1,2]"), Incoming::Malformed);
        assert_eq!(parse_incoming(r#"{"hello": 1}"#), Incoming::Malformed);
        let p = seal(draft(vec![item("i1", "x")]), &keys(), "local", "", 0).unwrap();
        let mut v = serde_json::to_value(&p).unwrap();
        v["extra"] = json!(1);
        assert_eq!(parse_incoming(&v.to_string()), Incoming::Malformed);
        assert_eq!(parse_incoming(&" ".repeat(MAX_PACKAGE_BYTES + 1)), Incoming::Malformed);
    }
}
