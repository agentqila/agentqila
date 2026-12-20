//! Export rules: per workspace (with per-client and per-user overrides) what each catalogued field becomes when it
//! leaves (pass, redact, mask, pseudonymize, generalize, encrypt).
//!
//! Spec: docs/superpowers/specs/2026-11-14-telemetry-schema-rules-design.md. This module is the pure model: serde
//! types (unknown keys refused), [`validate`] (what a save checks), [`compile`] (the per-export view, which ignores
//! any rule that fails a check, so a bad rule never loosens anything), [`options`] (the UI dropdowns) and
//! [`preset`]. Resolution order: installation floor, workspace, client, user; each step may only tighten the
//! previous one ([`stricter_or_equal`]), except that a client override may enable a field the workspace left at
//! its default, within the field's class. Users never enable.
//!
//! Field keys are `<signal>:<name>`, for example `span:cc.run.id` (one name can live on several signals).
use crate::catalog::{Catalog, Field, CATALOG_VERSION, CLIENTS, LEVELS};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

pub mod actions;
use std::collections::BTreeMap;

/// `<signal>:<name>` of a catalogued field.
pub type FieldKey = String;

/// The profile schema version this code reads.
pub const PROFILE_VERSION: u32 = 1;
/// At most this many static resource attributes.
pub const MAX_EXTRA_ATTRIBUTES: usize = 16;
/// Longest extra-attribute key or value.
pub const MAX_SLUG: usize = 64;
/// Largest `keep_first` / `keep_last` of a mask.
pub const MAX_MASK_KEEP: u32 = 32;
/// Preset ids, in dropdown order.
pub const PRESETS: [(&str, &str); 3] =
    [("standard", "Standard"), ("pseudonymised", "Pseudonymised (works council)"), ("strict", "Strict")];

/// What a field becomes.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Action {
    /// Sent as is (after the kind check).
    Pass,
    /// Dropped.
    Redact,
    /// First and/or last N characters kept, the rest replaced; strings only.
    Mask,
    /// Keyed HMAC pseudonym (16 hex), key per workspace and epoch; strings only.
    Pseudonymize,
    /// Numbers to a bucket, timestamps to a time bucket.
    Generalize,
    /// Sealed to a recipient public key (`enc1:<key id>:<box>`); strings only.
    Encrypt,
}

/// Every action, strictest first.
pub const ACTIONS: [Action; 6] =
    [Action::Redact, Action::Encrypt, Action::Pseudonymize, Action::Mask, Action::Generalize, Action::Pass];

impl Action {
    /// The JSON name.
    pub fn as_str(self) -> &'static str {
        match self {
            Action::Pass => "pass",
            Action::Redact => "redact",
            Action::Mask => "mask",
            Action::Pseudonymize => "pseudonymize",
            Action::Generalize => "generalize",
            Action::Encrypt => "encrypt",
        }
    }
    fn rank(self) -> u8 {
        match self {
            Action::Redact => 5,
            Action::Encrypt => 4,
            Action::Pseudonymize => 3,
            Action::Mask => 2,
            Action::Generalize => 1,
            Action::Pass => 0,
        }
    }
}

/// Pseudonym epoch: pseudonyms stop being linkable across UTC calendar boundaries.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Epoch {
    /// One key for ever.
    None,
    /// UTC day.
    Daily,
    /// ISO week.
    Weekly,
    /// Calendar month.
    Monthly,
    /// Calendar quarter.
    Quarterly,
}

/// Every epoch, in dropdown order.
pub const EPOCHS: [&str; 5] = ["none", "daily", "weekly", "monthly", "quarterly"];

impl Epoch {
    /// Shorter epoch = stricter (less linkable).
    fn rank(self) -> u8 {
        match self {
            Epoch::Daily => 4,
            Epoch::Weekly => 3,
            Epoch::Monthly => 2,
            Epoch::Quarterly => 1,
            Epoch::None => 0,
        }
    }
}

/// Time bucket of `generalize` on a timestamp.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TimeBucket {
    /// Truncate to the minute.
    Minute,
    /// Truncate to the hour.
    Hour,
    /// Truncate to the day.
    Day,
}

/// Every time bucket.
pub const TIME_BUCKETS: [&str; 3] = ["minute", "hour", "day"];

impl TimeBucket {
    fn rank(self) -> u8 {
        match self {
            TimeBucket::Minute => 0,
            TimeBucket::Hour => 1,
            TimeBucket::Day => 2,
        }
    }
}

/// Parameters of an action; only those the action uses may be set.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Params {
    /// mask: characters kept at the start.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub keep_first: Option<u32>,
    /// mask: characters kept at the end.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub keep_last: Option<u32>,
    /// pseudonymize: epoch (default `none`).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub epoch: Option<Epoch>,
    /// generalize on a timestamp.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub time_bucket: Option<TimeBucket>,
    /// generalize on a number: bucket size (> 0).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub number_bucket: Option<f64>,
    /// encrypt: recipient key id.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub recipient: Option<String>,
}

/// One field's rule.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Rule {
    /// What the field becomes.
    pub action: Action,
    /// Its parameters.
    #[serde(default)]
    pub params: Params,
}

/// Works-council mode of a profile.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Mode {
    /// No stored-data restrictions beyond the export rules.
    #[default]
    Standard,
    /// Nothing recorded (the existing `works_council` profile); exports nothing.
    RecordNothing,
    /// Team-level figures only, groups of at least `min_group_size`.
    AggregateOnly,
    /// Pseudonyms only, custodian key, dual-control re-identification.
    PseudonymisedControlled,
}

/// A public key `encrypt` seals to; the private key is never stored here.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Recipient {
    /// Short slug naming the key.
    pub key_id: String,
    /// X25519 public key, base64url without padding (43 characters).
    pub public_key: String,
}

fn default_min_group() -> u32 {
    10
}

fn default_storage_epoch() -> Epoch {
    Epoch::Monthly
}

/// Default and bounds of how long stored pseudonymous rows are kept.
pub const DEFAULT_RETENTION_DAYS: u32 = 90;
/// Shortest retention a profile may set.
pub const MIN_RETENTION_DAYS: u32 = 7;
/// Longest retention a profile may set.
pub const MAX_RETENTION_DAYS: u32 = 3650;

fn default_retention_days() -> u32 {
    DEFAULT_RETENTION_DAYS
}

/// A workspace's telemetry schema profile (`cc_workspace_settings.settings["telemetry_schema"]`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Profile {
    /// Profile schema version ([`PROFILE_VERSION`]).
    pub version: u32,
    /// Catalog version the rules were written against.
    pub catalog_version: String,
    /// Works-council mode.
    #[serde(default)]
    pub mode: Mode,
    /// Preset it was started from.
    #[serde(default)]
    pub preset: Option<String>,
    /// Smallest group shown in `aggregate_only`.
    #[serde(default = "default_min_group")]
    pub min_group_size: u32,
    /// Epoch of the pseudonyms of stored data (pseudonymous modes).
    #[serde(default = "default_storage_epoch")]
    pub storage_epoch: Epoch,
    /// Days stored pseudonymous rows are kept ([`MIN_RETENTION_DAYS`]..=[`MAX_RETENTION_DAYS`]).
    #[serde(default = "default_retention_days")]
    pub retention_days: u32,
    /// Workspace rules.
    #[serde(default)]
    pub fields: BTreeMap<FieldKey, Rule>,
    /// Per-client overrides (key: a `cc.client` value).
    #[serde(default)]
    pub clients: BTreeMap<String, BTreeMap<FieldKey, Rule>>,
    /// Per-principal overrides; tighten only.
    #[serde(default)]
    pub users: BTreeMap<String, BTreeMap<FieldKey, Rule>>,
    /// Static resource attributes the admin typed.
    #[serde(default)]
    pub extra_attributes: BTreeMap<String, String>,
    /// Encryption recipients.
    #[serde(default)]
    pub recipients: Vec<Recipient>,
}

impl Profile {
    /// An empty profile for this catalog (behaves like no profile).
    pub fn empty() -> Profile {
        Profile {
            version: PROFILE_VERSION,
            catalog_version: CATALOG_VERSION.to_string(),
            mode: Mode::Standard,
            preset: None,
            min_group_size: default_min_group(),
            storage_epoch: default_storage_epoch(),
            retention_days: default_retention_days(),
            fields: BTreeMap::new(),
            clients: BTreeMap::new(),
            users: BTreeMap::new(),
            extra_attributes: BTreeMap::new(),
            recipients: Vec::new(),
        }
    }
}

/// The installation floor: wins over every profile rule.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Floor {
    /// Export level (error | warn | info | debug); fields above it never leave.
    pub level: String,
    /// The zero-recording works-council profile is on: nothing leaves.
    pub works_council: bool,
    /// Export is globally disabled: nothing leaves.
    pub disabled: bool,
}

/// One validation problem.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct RuleError {
    /// The field key, client, principal or attribute concerned.
    pub field: Option<String>,
    /// Stable code (`unknown_field`, `local_only`, `restricted`, `metric_attr`, `kind`, `params`, `loosens`, ...).
    pub code: String,
    /// Human text naming the field.
    pub message: String,
}

fn err(field: &str, code: &str, message: String) -> RuleError {
    RuleError { field: Some(field.to_string()), code: code.into(), message }
}

/// True when `a` lets out no more than `b`. Across actions: redact > encrypt > pseudonymize > mask > generalize >
/// pass. Within pseudonymize a shorter epoch is stricter; within mask keeping fewer characters; within generalize a
/// larger bucket. Two parameter sets that are not comparable are not stricter.
pub fn stricter_or_equal(a: &Rule, b: &Rule) -> bool {
    if a.action != b.action {
        return a.action.rank() > b.action.rank();
    }
    let (p, q) = (&a.params, &b.params);
    match a.action {
        Action::Pass | Action::Redact | Action::Encrypt => true,
        Action::Pseudonymize => {
            p.epoch.unwrap_or(Epoch::None).rank() >= q.epoch.unwrap_or(Epoch::None).rank()
        }
        Action::Mask => {
            p.keep_first.unwrap_or(0) <= q.keep_first.unwrap_or(0) && p.keep_last.unwrap_or(0) <= q.keep_last.unwrap_or(0)
        }
        Action::Generalize => {
            let n = match (p.number_bucket, q.number_bucket) {
                (Some(x), Some(y)) => x >= y,
                (None, None) => true,
                _ => false,
            };
            let t = match (p.time_bucket, q.time_bucket) {
                (Some(x), Some(y)) => x.rank() >= y.rank(),
                (None, None) => true,
                _ => false,
            };
            n && t
        }
    }
}

fn is_number(kind: &str) -> bool {
    matches!(kind, "int" | "float")
}

fn is_string(kind: &str) -> bool {
    !is_number(kind) && kind != "bool"
}

/// What a field becomes with no rule: today's class behaviour.
fn class_default(f: &Field) -> Rule {
    let action = match f.export_class {
        "public" => Action::Pass,
        "pseudonymized" => Action::Pseudonymize,
        _ => Action::Redact,
    };
    Rule { action, params: Params::default() }
}

/// Actions the field's signal, kind and class allow, strictest first (the UI dropdown).
pub fn allowed_actions(f: &Field) -> Vec<Action> {
    ACTIONS.iter().copied().filter(|a| action_allowed(f, *a).is_ok()).collect()
}

fn action_allowed(f: &Field, a: Action) -> Result<(), (&'static str, String)> {
    let key = format!("{}:{}", f.signal, f.name);
    if a == Action::Redact {
        return Ok(());
    }
    match f.export_class {
        "local_only" => return Err(("local_only", format!("{key} is content or a local-only value and is never exported"))),
        "restricted" if a == Action::Pass => {
            return Err(("restricted", format!("{key} is restricted: only pseudonymize, mask, generalize, encrypt or redact")))
        }
        "pseudonymized" if !matches!(a, Action::Pseudonymize | Action::Encrypt) => {
            return Err(("class", format!("{key} is an identifier: only pseudonymize, encrypt or redact")))
        }
        _ => {}
    }
    if f.signal == "metric_attr" && matches!(a, Action::Pseudonymize | Action::Encrypt) {
        return Err(("metric_attr", format!("{key} is a metric attribute: {} is refused", a.as_str())));
    }
    let ok = match a {
        Action::Pass | Action::Redact => true,
        Action::Mask | Action::Pseudonymize | Action::Encrypt => is_string(f.kind),
        Action::Generalize => is_number(f.kind),
    };
    if !ok {
        return Err(("kind", format!("{key} has kind {}: {} does not apply", f.kind, a.as_str())));
    }
    Ok(())
}

fn check_params(key: &str, r: &Rule, recipients: &[Recipient]) -> Result<(), RuleError> {
    let p = &r.params;
    let bad = |m: &str| Err(err(key, "params", format!("{key}: {m}")));
    let used: [bool; 6] = [
        p.keep_first.is_some(),
        p.keep_last.is_some(),
        p.epoch.is_some(),
        p.time_bucket.is_some(),
        p.number_bucket.is_some(),
        p.recipient.is_some(),
    ];
    let allowed: [bool; 6] = match r.action {
        Action::Mask => [true, true, false, false, false, false],
        Action::Pseudonymize => [false, false, true, false, false, false],
        Action::Generalize => [false, false, false, true, true, false],
        Action::Encrypt => [false, false, false, false, false, true],
        Action::Pass | Action::Redact => [false; 6],
    };
    if used.iter().zip(allowed.iter()).any(|(u, a)| *u && !*a) {
        return bad(&format!("a parameter that {} does not use is set", r.action.as_str()));
    }
    match r.action {
        Action::Mask => {
            if p.keep_first.is_none() && p.keep_last.is_none() {
                return bad("mask needs keep_first or keep_last");
            }
            if p.keep_first.unwrap_or(0) > MAX_MASK_KEEP || p.keep_last.unwrap_or(0) > MAX_MASK_KEEP {
                return bad(&format!("mask keeps at most {MAX_MASK_KEEP} characters at each end"));
            }
        }
        Action::Generalize => match (p.number_bucket, p.time_bucket) {
            (Some(b), None) if b.is_finite() && b > 0.0 => {}
            (None, Some(_)) => {}
            _ => return bad("generalize needs one positive number_bucket or one time_bucket"),
        },
        Action::Encrypt => {
            let id = p.recipient.as_deref().unwrap_or("");
            if !recipients.iter().any(|x| x.key_id == id) {
                return Err(err(key, "unknown_recipient", format!("{key}: recipient {id:?} is not configured")));
            }
        }
        _ => {}
    }
    Ok(())
}

fn lookup<'c>(cat: &'c Catalog, key: &str) -> Option<&'c Field> {
    let (signal, name) = key.split_once(':')?;
    cat.field(signal, name)
}

/// Checks one rule on its own: known field, class, signal, kind and parameters.
fn check_rule<'c>(cat: &'c Catalog, key: &str, r: &Rule, recipients: &[Recipient]) -> Result<&'c Field, RuleError> {
    let f = lookup(cat, key).ok_or_else(|| err(key, "unknown_field", format!("{key} is not a catalogued <signal>:<name>")))?;
    action_allowed(f, r.action).map_err(|(code, m)| err(key, code, m))?;
    if r.action == Action::Generalize && r.params.time_bucket.is_some() {
        // No catalogued field is a timestamp yet.
        return Err(err(key, "kind", format!("{key} has kind {}: a time bucket does not apply", f.kind)));
    }
    check_params(key, r, recipients)?;
    Ok(f)
}

fn is_slug(s: &str) -> bool {
    let b = s.as_bytes();
    !b.is_empty()
        && b.len() <= MAX_SLUG
        && (b[0].is_ascii_lowercase() || b[0].is_ascii_digit())
        && b.iter().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || matches!(c, b'.' | b'_' | b'-'))
}

fn is_principal(s: &str) -> bool {
    !s.is_empty() && s.len() <= 128 && s.bytes().all(|c| c.is_ascii_graphic())
}

fn is_b64url_key(s: &str) -> bool {
    s.len() == 43 && s.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'-' || c == b'_')
}

/// Checks a profile before it is saved. Every problem is reported, each naming its field.
pub fn validate(profile: &Profile, cat: &Catalog) -> Result<(), Vec<RuleError>> {
    let mut out = Vec::new();
    let top = |code: &str, m: String| RuleError { field: None, code: code.into(), message: m };
    if profile.version != PROFILE_VERSION {
        out.push(top("version", format!("profile version {} is not {PROFILE_VERSION}", profile.version)));
    }
    if profile.catalog_version != CATALOG_VERSION.to_string() {
        out.push(top(
            "catalog_version",
            format!("rules were written for catalog {} but this is catalog {CATALOG_VERSION}", profile.catalog_version),
        ));
    }
    if profile.min_group_size < 2 {
        out.push(top("min_group_size", "min_group_size must be at least 2".into()));
    }
    if !(MIN_RETENTION_DAYS..=MAX_RETENTION_DAYS).contains(&profile.retention_days) {
        out.push(top(
            "retention_days",
            format!("retention_days must be between {MIN_RETENTION_DAYS} and {MAX_RETENTION_DAYS}"),
        ));
    }
    if let Some(p) = &profile.preset {
        if !PRESETS.iter().any(|(id, _)| id == p) {
            out.push(top("preset", format!("unknown preset {p:?}")));
        }
    }
    let mut ids = std::collections::HashSet::new();
    for r in &profile.recipients {
        if !is_slug(&r.key_id) || !ids.insert(r.key_id.as_str()) {
            out.push(err(&r.key_id, "recipient", format!("recipient key id {:?} must be a unique slug", r.key_id)));
        }
        if !is_b64url_key(&r.public_key) {
            out.push(err(&r.key_id, "recipient", format!("recipient {:?}: public key must be 43 base64url characters", r.key_id)));
        }
    }
    if profile.extra_attributes.len() > MAX_EXTRA_ATTRIBUTES {
        out.push(top("too_many_extra_attributes", format!("at most {MAX_EXTRA_ATTRIBUTES} extra attributes")));
    }
    for (k, v) in &profile.extra_attributes {
        if !is_slug(k) {
            out.push(err(k, "extra_attribute_key", format!("attribute name {k:?} must be a lowercase slug of at most {MAX_SLUG} characters")));
        } else if cat.is_field_name(k) {
            out.push(err(k, "extra_attribute_shadows_field", format!("{k} is a catalogued field and cannot be set as a static attribute")));
        }
        if !is_slug(v) {
            out.push(err(k, "extra_attribute_value", format!("{k}: value must be a lowercase slug of at most {MAX_SLUG} characters")));
        }
    }
    let rec = &profile.recipients;
    // Workspace.
    let mut ws: BTreeMap<&str, Rule> = BTreeMap::new();
    for (k, r) in &profile.fields {
        match check_rule(cat, k, r, rec) {
            Ok(_) => {
                ws.insert(k, r.clone());
            }
            Err(e) => out.push(e),
        }
    }
    let base = |k: &str, f: &Field| ws.get(k).cloned().unwrap_or_else(|| class_default(f));
    // Clients: tighten an explicit workspace rule; may enable within the class where the workspace is silent.
    for (client, rules) in &profile.clients {
        if !CLIENTS.contains(&client.as_str()) {
            out.push(err(client, "unknown_client", format!("{client:?} is not a known client")));
            continue;
        }
        for (k, r) in rules {
            match check_rule(cat, k, r, rec) {
                Ok(_) => {
                    if let Some(w) = ws.get(k.as_str()) {
                        if !stricter_or_equal(r, w) {
                            out.push(err(k, "loosens", format!("client {client}: {k} would loosen the workspace rule")));
                        }
                    }
                }
                Err(e) => out.push(e),
            }
        }
    }
    // Users: tighten only, never enable.
    for (user, rules) in &profile.users {
        if !is_principal(user) {
            out.push(err(user, "principal", format!("{user:?} is not a principal id")));
            continue;
        }
        for (k, r) in rules {
            match check_rule(cat, k, r, rec) {
                Ok(f) => {
                    if !stricter_or_equal(r, &base(k, f)) {
                        out.push(err(k, "loosens", format!("user {user}: {k} can only be made stricter")));
                    }
                }
                Err(e) => out.push(e),
            }
        }
    }
    if out.is_empty() {
        Ok(())
    } else {
        Err(out)
    }
}

/// A compiled profile under an installation floor: what each field becomes at export.
#[derive(Debug, Clone)]
pub struct RuleSet {
    blocked: bool,
    max_level: usize,
    fields: BTreeMap<FieldKey, (Field, Option<Rule>)>,
    clients: BTreeMap<String, BTreeMap<FieldKey, Rule>>,
    users: BTreeMap<String, BTreeMap<FieldKey, Rule>>,
    /// Static resource attributes that passed validation.
    pub extra_attributes: BTreeMap<String, String>,
    /// Encryption recipients.
    pub recipients: Vec<Recipient>,
}

fn redact() -> Rule {
    Rule { action: Action::Redact, params: Params::default() }
}

/// Compiles `profile` under `floor`. Any rule that fails its own check is left out; overrides that would loosen are
/// ignored by [`RuleSet::resolve`]. An unknown floor level, a disabled export, the works-council profile or
/// `record_nothing` mode redacts everything.
pub fn compile(profile: &Profile, cat: &Catalog, floor: &Floor) -> RuleSet {
    let level = LEVELS.iter().position(|l| *l == floor.level);
    let blocked = floor.disabled
        || floor.works_council
        || level.is_none()
        || profile.mode == Mode::RecordNothing
        || profile.version != PROFILE_VERSION
        || profile.catalog_version != CATALOG_VERSION.to_string();
    let rec = &profile.recipients;
    let keep = |m: &BTreeMap<FieldKey, Rule>| -> BTreeMap<FieldKey, Rule> {
        m.iter().filter(|(k, r)| check_rule(cat, k, r, rec).is_ok()).map(|(k, r)| (k.clone(), r.clone())).collect()
    };
    let ws = keep(&profile.fields);
    let fields = cat
        .fields
        .iter()
        .map(|f| {
            let k = format!("{}:{}", f.signal, f.name);
            let r = ws.get(&k).cloned();
            (k, (f.clone(), r))
        })
        .collect();
    let clients =
        profile.clients.iter().filter(|(c, _)| CLIENTS.contains(&c.as_str())).map(|(c, m)| (c.clone(), keep(m))).collect();
    let users = profile.users.iter().filter(|(u, _)| is_principal(u)).map(|(u, m)| (u.clone(), keep(m))).collect();
    let extra_attributes = if profile.extra_attributes.len() > MAX_EXTRA_ATTRIBUTES {
        BTreeMap::new()
    } else {
        profile
            .extra_attributes
            .iter()
            .filter(|(k, v)| is_slug(k) && is_slug(v) && !cat.is_field_name(k))
            .map(|(k, v)| (k.clone(), v.clone()))
            .collect()
    };
    RuleSet {
        blocked,
        max_level: level.unwrap_or(0),
        fields,
        clients,
        users,
        extra_attributes,
        recipients: profile.recipients.clone(),
    }
}

impl RuleSet {
    /// The rule for `key` (`<signal>:<name>`) for this client and principal. `None` means no rule applies and the
    /// field keeps today's behaviour; `Some(redact)` when a floor forbids it, the key is unknown, or an override that
    /// was ignored would otherwise have been the only rule.
    pub fn resolve(&self, key: &str, client: Option<&str>, user: Option<&str>) -> Option<Rule> {
        let Some((f, ws)) = self.fields.get(key) else { return Some(redact()) };
        let lvl = LEVELS.iter().position(|l| *l == f.level).unwrap_or(usize::MAX);
        if self.blocked || lvl > self.max_level {
            return Some(redact());
        }
        let mut eff = ws.clone();
        let mut ignored = false;
        if let Some(c) = client.and_then(|c| self.clients.get(c)).and_then(|m| m.get(key)) {
            match &eff {
                Some(w) if !stricter_or_equal(c, w) => ignored = true,
                _ => eff = Some(c.clone()),
            }
        }
        if let Some(u) = user.and_then(|u| self.users.get(u)).and_then(|m| m.get(key)) {
            let base = eff.clone().unwrap_or_else(|| class_default(f));
            if stricter_or_equal(u, &base) {
                eff = Some(u.clone());
            } else {
                ignored = true;
            }
        }
        if eff.is_none() && (ignored || f.export_class == "local_only") {
            // A refused override or a content field resolves to its class floor, never to "pass".
            return Some(class_default(f));
        }
        eff
    }
}

/// The minimum group sizes the editor offers (2 and 3 are weak: the UI warns, the engine accepts them).
pub const MIN_GROUP_SIZES: [u32; 6] = [2, 3, 5, 10, 20, 50];

/// The UI's option lists: allowed actions per catalogued field, presets, epochs, time buckets, modes, clients.
pub fn options(cat: &Catalog) -> Value {
    let fields: Vec<Value> = cat
        .fields
        .iter()
        .map(|f| {
            json!({
                "key": format!("{}:{}", f.signal, f.name),
                "name": f.name,
                "signal": f.signal,
                "kind": f.kind,
                "class": f.export_class,
                "level": f.level,
                "default": class_default(f).action.as_str(),
                "allowed": allowed_actions(f).iter().map(|a| a.as_str()).collect::<Vec<_>>(),
            })
        })
        .collect();
    json!({
        "profile_version": PROFILE_VERSION,
        "catalog_version": CATALOG_VERSION.to_string(),
        "actions": ACTIONS.iter().map(|a| a.as_str()).collect::<Vec<_>>(),
        "presets": PRESETS.iter().map(|(id, label)| json!({"id": id, "label": label})).collect::<Vec<_>>(),
        "epochs": EPOCHS,
        "storage_epochs": EPOCHS,
        "retention_days": {"min": MIN_RETENTION_DAYS, "max": MAX_RETENTION_DAYS, "default": DEFAULT_RETENTION_DAYS},
        "time_buckets": TIME_BUCKETS,
        "modes": ["standard", "record_nothing", "aggregate_only", "pseudonymised_controlled"],
        "min_group_sizes": MIN_GROUP_SIZES,
        "clients": CLIENTS,
        "max_extra_attributes": MAX_EXTRA_ATTRIBUTES,
        "max_mask_keep": MAX_MASK_KEEP,
        "fields": fields,
    })
}

const ID_FIELDS: [&str; 3] = ["cc.run.id", "cc.request.id", "gen_ai.conversation.id"];
const PERSON_FIELDS: [&str; 2] = ["enduser.id", "user.email"];

/// A preset profile: `standard` (no rules: today's behaviour), `pseudonymised` (identifiers pseudonymised monthly,
/// host and client dropped), `strict` (every identifier redacted).
pub fn preset(name: &str, cat: &Catalog) -> Option<Profile> {
    let mut p = Profile::empty();
    p.preset = Some(name.to_string());
    let key = |f: &Field| format!("{}:{}", f.signal, f.name);
    let monthly = Rule { action: Action::Pseudonymize, params: Params { epoch: Some(Epoch::Monthly), ..Params::default() } };
    match name {
        "standard" => {}
        "pseudonymised" => {
            p.mode = Mode::PseudonymisedControlled;
            for f in &cat.fields {
                if ID_FIELDS.contains(&f.name) || PERSON_FIELDS.contains(&f.name) {
                    p.fields.insert(key(f), monthly.clone());
                } else if f.name == "host.name" || f.name == "cc.client" {
                    p.fields.insert(key(f), redact());
                }
            }
        }
        "strict" => {
            for f in &cat.fields {
                if ID_FIELDS.contains(&f.name)
                    || PERSON_FIELDS.contains(&f.name)
                    || f.name == "host.name"
                    || f.name == "cc.client"
                {
                    p.fields.insert(key(f), redact());
                }
            }
        }
        _ => return None,
    }
    Some(p)
}
