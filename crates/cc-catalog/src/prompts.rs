//! Prompt registry core (Confident AI parity, Slice 4, Task 7).
//!
//! A prompt is a catalog asset of kind `prompt` under a Namespace, so the one policy engine covers it (the ops in
//! [`crate::api`] decide with `asset_decide`; nothing here invents a parallel permission system). Everything in this
//! module is pure: functions take the current [`PromptState`] and return the next one plus the audit [`Event`] for the
//! caller to persist; the store makes the read-modify-write atomic (`base` is the compare-and-set token).
//!
//! - Versions are an append-only list, numbered 1..n without gaps, immutable and content-hashed ([`version_id`]).
//!   No function takes a version mutably; [`validate_state`] recomputes every hash, so an edited body is `corrupt_state`.
//! - Labels are movable pointers (`staging`, `prod`, ...). `latest` is virtual (the highest version) and can never be
//!   set; `v<digits>` is refused so a label never collides with a version number.
//! - Rollback moves a label back to an earlier existing version and is audited; no version is ever deleted.
//! - Rendering is closed substitution of `{{name}}` placeholders: no code, no recursion, no expressions; values are
//!   never re-scanned. The gateway resolves a prompt only on opt-in and never rewrites messages implicitly.
//! - Mode (Task 8b), fixed when the prompt is created and never changed by any op: `inline` (the default; the
//!   registry holds the text) or `reference` (the text lives in the owner's own git or secrets store). A reference
//!   version is created from the content hash and the variable list the owner's CI reports ([`content_hash`]
//!   computes it with the same domain tag as an inline version, so the ids agree); the core never receives or
//!   stores text for it, `prompt_resolve` answers metadata only and `prompt_render` is `reference_mode`. A state
//!   whose versions do not match its mode (text in a reference version, none in an inline one) is `corrupt_state`,
//!   so flipping the mode of a stored state cannot pass.
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet};

/// The asset kind a prompt is stored under.
pub const KIND: &str = "prompt";
/// The most bytes one prompt body may hold.
pub const MAX_BODY_BYTES: usize = 65_536;
/// The most bytes the serialised `params` of a version may hold.
pub const MAX_PARAMS_BYTES: usize = 16_384;
/// The deepest nesting `params` may have.
pub const MAX_PARAMS_DEPTH: usize = 8;
/// The most versions one prompt may hold.
pub const MAX_VERSIONS: usize = 10_000;
/// The most labels one prompt may hold.
pub const MAX_LABELS: usize = 64;
/// The most variables one template may use.
pub const MAX_VARIABLES: usize = 128;
/// The most bytes one rendered value may hold.
pub const MAX_VALUE_BYTES: usize = 65_536;
/// The most bytes a rendered prompt may hold.
pub const MAX_RENDER_BYTES: usize = 262_144;
/// The ops [`apply`] answers; [`crate::api`] decides access to the prompt asset before calling it.
pub const PROMPT_OPS: [&str; 6] = [
    "prompt_version",
    "prompt_label",
    "prompt_rollback",
    "prompt_archive",
    "prompt_resolve",
    "prompt_render",
];
/// The virtual label that always names the highest version.
pub const LATEST: &str = "latest";
/// The longest `ref_label` (the owner's source reference of a reference version, e.g. a git tag or commit).
pub const MAX_REF_LABEL: usize = 128;

/// Where a prompt's text lives. Fixed at creation.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Mode {
    /// The registry holds the text.
    #[default]
    Inline,
    /// The registry holds metadata only (hash, variables, labels); the text is the owner's.
    Reference,
}

impl Mode {
    fn is_inline(&self) -> bool {
        *self == Mode::Inline
    }
    /// The wire name.
    pub fn as_str(self) -> &'static str {
        match self {
            Mode::Inline => "inline",
            Mode::Reference => "reference",
        }
    }
}

/// A named failure: `code` is stable and machine-readable, `detail` names the offending variable, label or version.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PromptError {
    /// The stable error code (`missing_var`, `reserved_label`, ...).
    pub code: &'static str,
    /// What the error is about (a variable, label, version or limit), when there is one.
    pub detail: Option<String>,
    /// For `duplicate_version`: the number of the existing version with the same content hash (a structured field,
    /// so a caller never parses `detail`).
    pub duplicate_of: Option<u32>,
}

impl PromptError {
    fn new(code: &'static str) -> Self {
        PromptError { code, detail: None, duplicate_of: None }
    }
    fn with(code: &'static str, detail: impl Into<String>) -> Self {
        PromptError {
            code,
            detail: Some(detail.into()),
            duplicate_of: None,
        }
    }
}

impl std::fmt::Display for PromptError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match &self.detail {
            Some(d) => write!(f, "{}: {}", self.code, d),
            None => f.write_str(self.code),
        }
    }
}

/// One immutable version of a prompt.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PromptVersion {
    /// 1-based, gap-free.
    pub number: u32,
    /// The content hash ([`version_id`]).
    pub id: String,
    /// The body (empty, and absent on the wire, in a reference version).
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub template: String,
    /// The canonical params (`variables`, `metadata_schema`).
    pub params: Value,
    /// Reference versions only: the owner's source reference (a git tag or commit), when reported.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ref_label: Option<String>,
    /// Who created it.
    pub created_by: String,
    /// When, in epoch milliseconds.
    pub created_at_ms: i64,
    /// An archived version is a hash-only stub (Task 8c): `number` and `id` stay recorded, the template, params,
    /// author and time moved to the store's append-only archive (the stub holds `null`, `""` and 0). A label can
    /// never point at it and it cannot be resolved.
    #[serde(default, skip_serializing_if = "is_false")]
    pub archived: bool,
}

fn is_false(b: &bool) -> bool {
    !*b
}

/// The catalog asset a prompt state belongs to. Every op requires it to equal the asset the policy engine decided on.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PromptAsset {
    /// The asset id (`asset_...`).
    pub id: String,
    /// The namespace it lives in.
    pub namespace: String,
}

/// The whole state of one prompt asset.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PromptState {
    /// The asset this state is bound to.
    pub asset: PromptAsset,
    /// The asset kind; always `prompt`.
    #[serde(default = "kind_default")]
    pub kind: String,
    /// The prompt name.
    pub name: String,
    /// Where the text lives (absent on the wire for `inline`, so existing states are unchanged).
    #[serde(default, skip_serializing_if = "Mode::is_inline")]
    pub mode: Mode,
    /// The versions, oldest first.
    #[serde(default)]
    pub versions: Vec<PromptVersion>,
    /// Label to version number.
    #[serde(default)]
    pub labels: BTreeMap<String, u32>,
}

fn kind_default() -> String {
    KIND.to_string()
}

/// One audit event for the caller to persist.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Event {
    /// `prompt_version`, `prompt_label`, `prompt_rollback` or `prompt_archive`.
    pub action: String,
    /// The prompt name.
    pub prompt: String,
    /// The prompt asset id.
    pub asset: String,
    /// The namespace of the asset.
    pub namespace: String,
    /// The workspace the request was made in (filled by [`apply`]).
    #[serde(default)]
    pub workspace: String,
    /// The subjects of the whole delegation chain, origin first (filled by [`apply`]).
    #[serde(default)]
    pub chain: Vec<String>,
    /// The label moved, if any.
    pub label: Option<String>,
    /// The version the label pointed at before (or `None`).
    pub from: Option<u32>,
    /// The version created or the label now points at.
    pub to: u32,
    /// Who did it.
    pub actor: String,
    /// When, in epoch milliseconds.
    pub at_ms: i64,
}

/// A resolved prompt version.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Resolved {
    /// The version number.
    pub number: u32,
    /// The content hash.
    pub id: String,
    /// The body.
    pub template: String,
    /// The canonical params.
    pub params: Value,
}

/// The next state and the audit event of one change.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Change {
    /// The state after the change.
    pub state: PromptState,
    /// The event to persist.
    pub event: Event,
}


// ---------------------------------------------------------------- names, labels, bodies

/// Whether `n` is a valid prompt name: `[a-z][a-z0-9_-]{0,63}` (so it never contains the selector separators).
pub fn valid_name(n: &str) -> bool {
    let b = n.as_bytes();
    !b.is_empty()
        && b.len() <= 64
        && b[0].is_ascii_lowercase()
        && b.iter()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || *c == b'_' || *c == b'-')
}

fn valid_label_syntax(l: &str) -> bool {
    let b = l.as_bytes();
    !b.is_empty()
        && b.len() <= 32
        && b[0].is_ascii_lowercase()
        && b.iter()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || *c == b'_' || *c == b'-')
}

fn is_version_like(l: &str) -> bool {
    l.strip_prefix('v')
        .is_some_and(|d| !d.is_empty() && d.bytes().all(|b| b.is_ascii_digit()))
}

/// A label that may be set: valid syntax, not `latest`, not `v<digits>`.
fn settable_label(l: &str) -> Result<(), PromptError> {
    if !valid_label_syntax(l) {
        return Err(PromptError::with("invalid_label", clip(l)));
    }
    if l == LATEST || is_version_like(l) {
        return Err(PromptError::with("reserved_label", l));
    }
    Ok(())
}

fn valid_var(v: &str) -> bool {
    let b = v.as_bytes();
    !b.is_empty()
        && b.len() <= 64
        && b[0].is_ascii_lowercase()
        && b.iter()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || *c == b'_')
}

fn check_var(v: &str) -> Result<(), PromptError> {
    if !valid_var(v) {
        return Err(PromptError::with("bad_placeholder", clip(v)));
    }
    if v.starts_with("aq_") {
        return Err(PromptError::with("reserved_variable", v));
    }
    Ok(())
}

fn clip(s: &str) -> String {
    s.chars().filter(|c| !c.is_control()).take(48).collect()
}

/// Bidi controls and zero-width or line-separator format characters: refused in bodies, values and wherever a name
/// is checked. Ordinary whitespace (space, tab, newline, CR) and other Unicode text stay allowed.
fn is_invisible(c: char) -> bool {
    matches!(
        c,
        '\u{200b}'..='\u{200f}'
            | '\u{2028}'..='\u{202e}'
            | '\u{2060}'..='\u{2064}'
            | '\u{2066}'..='\u{2069}'
            | '\u{feff}'
    )
}

fn bad_char(c: char) -> bool {
    (c.is_control() && !matches!(c, '\n' | '\r' | '\t'))
        || is_invisible(c)
}

fn check_body(t: &str) -> Result<(), PromptError> {
    if t.trim().is_empty() {
        return Err(PromptError::new("empty_body"));
    }
    if t.len() > MAX_BODY_BYTES {
        return Err(PromptError::with("body_too_large", format!("max {MAX_BODY_BYTES} bytes")));
    }
    if t.chars().any(bad_char) {
        return Err(PromptError::new("control_character"));
    }
    Ok(())
}

fn check_actor(actor: &str, at_ms: i64) -> Result<(), PromptError> {
    if actor.is_empty() || actor.len() > 128 || actor.chars().any(char::is_control) {
        return Err(PromptError::new("invalid_actor"));
    }
    if at_ms < 0 {
        return Err(PromptError::new("invalid_time"));
    }
    Ok(())
}

// ---------------------------------------------------------------- template parsing

enum Seg {
    Lit(String),
    Var(String),
}

/// Parse `{{name}}` placeholders. `{{{{` and `}}}}` are literal `{{` and `}}`; single braces are literal; every
/// other `{{` or `}}` is an error. Pure single pass, no recursion.
fn parse(t: &str) -> Result<Vec<Seg>, PromptError> {
    let mut segs = Vec::new();
    let mut lit = String::new();
    let mut i = 0;
    while i < t.len() {
        let rest = &t[i..];
        if let Some(after) = rest.strip_prefix("{{") {
            if rest.starts_with("{{{{") {
                lit.push_str("{{");
                i += 4;
                continue;
            }
            let Some(end) = after.find("}}") else {
                return Err(PromptError::new("unbalanced_braces"));
            };
            let name = &after[..end];
            check_var(name)?;
            if !lit.is_empty() {
                segs.push(Seg::Lit(std::mem::take(&mut lit)));
            }
            segs.push(Seg::Var(name.to_string()));
            i += 2 + end + 2;
        } else if rest.starts_with("}}") {
            if rest.starts_with("}}}}") {
                lit.push_str("}}");
                i += 4;
            } else {
                return Err(PromptError::new("unbalanced_braces"));
            }
        } else {
            let c = rest.chars().next().unwrap_or('\0');
            lit.push(c);
            i += c.len_utf8();
        }
    }
    if !lit.is_empty() {
        segs.push(Seg::Lit(lit));
    }
    Ok(segs)
}

fn used_vars(segs: &[Seg]) -> Result<BTreeSet<String>, PromptError> {
    let used: BTreeSet<String> = segs
        .iter()
        .filter_map(|s| match s {
            Seg::Var(v) => Some(v.clone()),
            Seg::Lit(_) => None,
        })
        .collect();
    if used.len() > MAX_VARIABLES {
        return Err(PromptError::with("too_many_variables", format!("max {MAX_VARIABLES}")));
    }
    Ok(used)
}

// ---------------------------------------------------------------- params and hashing

fn depth(v: &Value) -> usize {
    match v {
        Value::Array(a) => 1 + a.iter().map(depth).max().unwrap_or(0),
        Value::Object(m) => 1 + m.values().map(depth).max().unwrap_or(0),
        _ => 0,
    }
}

fn canon(v: &Value) -> Value {
    match v {
        Value::Object(m) => {
            let sorted: BTreeMap<&String, Value> = m.iter().map(|(k, x)| (k, canon(x))).collect();
            Value::Object(sorted.into_iter().map(|(k, x)| (k.clone(), x)).collect())
        }
        Value::Array(a) => Value::Array(a.iter().map(canon).collect()),
        other => other.clone(),
    }
}

/// The content hash of a version: SHA-256 (hex) over a length-framed body and the canonical params (object keys
/// sorted at every level, the `variables` list sorted), so it covers body, variables and metadata schema and is
/// stable across serialisation order.
pub fn version_id(template: &str, params: &Value) -> String {
    let mut p = canon(params);
    if let Some(Value::Array(vars)) = p.get_mut("variables") {
        vars.sort_by_key(ToString::to_string);
    }
    let mut h = Sha256::new();
    h.update(b"aq-prompt-v1\n");
    h.update(template.len().to_string().as_bytes());
    h.update(b":");
    h.update(template.as_bytes());
    h.update(b"\n");
    h.update(p.to_string().as_bytes());
    h.finalize().iter().map(|b| format!("{b:02x}")).collect()
}

/// Validate caller params against the variables the template uses and return the canonical stored form.
fn normalise_params(params: &Value, used: &BTreeSet<String>) -> Result<Value, PromptError> {
    let empty = Map::new();
    let obj = match params {
        Value::Null => &empty,
        Value::Object(m) => m,
        _ => return Err(PromptError::with("invalid_params", "params must be an object")),
    };
    if depth(params) > MAX_PARAMS_DEPTH {
        return Err(PromptError::new("params_too_deep"));
    }
    if params.to_string().len() > MAX_PARAMS_BYTES {
        return Err(PromptError::with("params_too_large", format!("max {MAX_PARAMS_BYTES} bytes")));
    }
    if let Some(k) = obj.keys().find(|k| !matches!(k.as_str(), "variables" | "metadata_schema")) {
        return Err(PromptError::with("invalid_params", format!("unknown key {}", clip(k))));
    }
    let variables: Vec<String> = match obj.get("variables") {
        None => used.iter().cloned().collect(),
        Some(Value::Array(a)) => {
            let mut seen = BTreeSet::new();
            for v in a {
                let name = v.as_str().ok_or_else(|| PromptError::with("invalid_params", "variables must be strings"))?;
                check_var(name)?;
                if !seen.insert(name.to_string()) {
                    return Err(PromptError::with("duplicate_variable", name));
                }
            }
            if let Some(u) = seen.difference(used).next() {
                return Err(PromptError::with("unused_variable", u.as_str()));
            }
            if let Some(u) = used.difference(&seen).next() {
                return Err(PromptError::with("undeclared_variable", u.as_str()));
            }
            seen.into_iter().collect()
        }
        Some(_) => return Err(PromptError::with("invalid_params", "variables must be a list")),
    };
    let mut out = Map::new();
    out.insert("variables".into(), json!(variables));
    match obj.get("metadata_schema") {
        None => {}
        Some(m @ Value::Object(_)) => {
            out.insert("metadata_schema".into(), canon(m));
        }
        Some(_) => return Err(PromptError::with("invalid_params", "metadata_schema must be an object")),
    }
    Ok(Value::Object(out))
}

// ---------------------------------------------------------------- state

/// Check a state: kind, name, gap-free numbering, every hash recomputed, labels pointing at existing versions.
/// Any problem is `corrupt_state` (an edited version cannot pass).
pub fn validate_state(s: &PromptState) -> Result<(), PromptError> {
    let bad = |why: &str| Err(PromptError::with("corrupt_state", why));
    if s.kind != KIND {
        return bad("kind");
    }
    if !valid_name(&s.name) {
        return bad("name");
    }
    if !crate::scope::is_asset_id(&s.asset.id)
        || s.asset.namespace.is_empty()
        || s.asset.namespace.len() > 128
        || s.asset.namespace.chars().any(|c| c.is_control() || is_invisible(c))
    {
        return bad("asset");
    }
    if s.versions.len() > MAX_VERSIONS {
        return bad("too many versions");
    }
    for (i, v) in s.versions.iter().enumerate() {
        if v.number as usize != i + 1 {
            return bad("version numbering");
        }
        if v.archived {
            let stub = v.template.is_empty()
                && v.params.is_null()
                && v.ref_label.is_none()
                && v.created_by.is_empty()
                && v.created_at_ms == 0
                && is_hash(&v.id)
                && i + 1 < s.versions.len(); // the latest version is never archived
            if !stub {
                return bad("archived version");
            }
            continue;
        }
        if s.mode == Mode::Reference {
            let ok = v.template.is_empty()
                && is_hash(&v.id)
                && v.ref_label.as_deref().map_or(true, valid_ref_label)
                && reference_params(v.params.get("variables").unwrap_or(&Value::Null)).is_ok_and(|p| p == v.params);
            if !ok {
                return bad("reference version");
            }
            continue;
        }
        if v.ref_label.is_some() {
            return bad("version params");
        }
        if check_body(&v.template).is_err() || v.id != version_id(&v.template, &v.params) {
            return bad("version hash");
        }
        let shape_ok = parse(&v.template)
            .and_then(|segs| used_vars(&segs))
            .and_then(|used| normalise_params(&v.params, &used))
            .is_ok_and(|n| n == v.params);
        if !shape_ok {
            return bad("version params");
        }
    }
    if s.labels.len() > MAX_LABELS {
        return bad("too many labels");
    }
    for (l, n) in &s.labels {
        if settable_label(l).is_err()
            || *n == 0
            || *n as usize > s.versions.len()
            || s.versions[*n as usize - 1].archived
        {
            return bad("label");
        }
    }
    Ok(())
}

fn event(action: &str, s: &PromptState, label: Option<&str>, from: Option<u32>, to: u32, actor: &str, at_ms: i64) -> Event {
    Event {
        action: action.into(),
        prompt: s.name.clone(),
        asset: s.asset.id.clone(),
        namespace: s.asset.namespace.clone(),
        workspace: String::new(),
        chain: Vec::new(),
        label: label.map(str::to_string),
        from,
        to,
        actor: actor.into(),
        at_ms,
    }
}

/// Append a version. `base` is the latest version number the caller saw (0 for the very first version); a different
/// current latest is `stale_base` (the store makes the read-modify-write atomic). Identical content to an existing
/// version is `duplicate_version`.
pub fn new_version(
    s: &PromptState,
    base: u32,
    template: &str,
    params: &Value,
    actor: &str,
    at_ms: i64,
) -> Result<Change, PromptError> {
    validate_state(s)?;
    check_actor(actor, at_ms)?;
    let latest = s.versions.len() as u32;
    if base != latest {
        return Err(PromptError::with("stale_base", format!("latest is {latest}")));
    }
    if s.mode == Mode::Reference {
        return Err(PromptError::new("text_in_reference_mode"));
    }
    check_body(template)?;
    let segs = parse(template)?;
    let params = normalise_params(params, &used_vars(&segs)?)?;
    if s.versions.len() >= MAX_VERSIONS {
        return Err(PromptError::with("too_many_versions", format!("max {MAX_VERSIONS}")));
    }
    let id = version_id(template, &params);
    if let Some(v) = s.versions.iter().find(|v| v.id == id && !v.archived) {
        let mut e = PromptError::with("duplicate_version", format!("same as version {}", v.number));
        e.duplicate_of = Some(v.number);
        return Err(e);
    }
    let number = latest + 1;
    let mut state = s.clone();
    state.versions.push(PromptVersion {
        number,
        id,
        template: template.to_string(),
        params,
        ref_label: None,
        created_by: actor.into(),
        created_at_ms: at_ms,
        archived: false,
    });
    let ev = event("prompt_version", s, None, None, number, actor, at_ms);
    Ok(Change { state, event: ev })
}

/// Whether `h` is a content hash: 64 lowercase hex characters (SHA-256, as [`version_id`] writes it).
pub fn is_hash(h: &str) -> bool {
    h.len() == 64 && h.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

fn valid_ref_label(r: &str) -> bool {
    let b = r.as_bytes();
    !b.is_empty()
        && b.len() <= MAX_REF_LABEL
        && b[0].is_ascii_alphanumeric()
        && b.iter().all(|c| c.is_ascii_alphanumeric() || b"._/:@+-".contains(c))
}

/// The canonical params of a reference version: `{"variables": [sorted names]}`, each name by the template grammar,
/// no repeat, at most [`MAX_VARIABLES`].
fn reference_params(variables: &Value) -> Result<Value, PromptError> {
    let Value::Array(a) = variables else {
        return Err(PromptError::with("invalid_params", "variables must be a list"));
    };
    if a.len() > MAX_VARIABLES {
        return Err(PromptError::with("too_many_variables", format!("max {MAX_VARIABLES}")));
    }
    let mut seen = BTreeSet::new();
    for v in a {
        let name = v.as_str().ok_or_else(|| PromptError::with("invalid_params", "variables must be strings"))?;
        check_var(name)?;
        if !seen.insert(name.to_string()) {
            return Err(PromptError::with("duplicate_variable", name));
        }
    }
    Ok(json!({"variables": seen.into_iter().collect::<Vec<_>>()}))
}

/// What the owner's CI reports for a reference version: the content hash of `template` with `params` (the same
/// hash an inline version of the same text and params gets, so a prompt can move between modes by re-registering)
/// and the canonical variable list. The text is validated exactly as an inline save validates it.
pub fn content_hash(template: &str, params: &Value) -> Result<(String, Vec<String>), PromptError> {
    check_body(template)?;
    let segs = parse(template)?;
    let params = normalise_params(params, &used_vars(&segs)?)?;
    let vars = params["variables"]
        .as_array()
        .map(|a| a.iter().filter_map(|v| v.as_str().map(str::to_string)).collect())
        .unwrap_or_default();
    Ok((version_id(template, &params), vars))
}

/// Append a reference version from the reported content hash and variable list (no text). Same `base` rule as
/// [`new_version`]. A malformed hash is `invalid_hash`; a hash already present with the same variables is
/// `duplicate_version` (with `duplicate_of`), with different variables `hash_conflict` (one hash, one content).
#[allow(clippy::too_many_arguments)]
pub fn new_reference_version(
    s: &PromptState,
    base: u32,
    hash: &str,
    variables: &Value,
    ref_label: Option<&str>,
    actor: &str,
    at_ms: i64,
) -> Result<Change, PromptError> {
    validate_state(s)?;
    check_actor(actor, at_ms)?;
    if s.mode != Mode::Reference {
        return Err(PromptError::new("not_reference_mode"));
    }
    let latest = s.versions.len() as u32;
    if base != latest {
        return Err(PromptError::with("stale_base", format!("latest is {latest}")));
    }
    if !is_hash(hash) {
        return Err(PromptError::new("invalid_hash"));
    }
    let params = reference_params(variables)?;
    if let Some(r) = ref_label {
        if !valid_ref_label(r) {
            return Err(PromptError::with("invalid_ref_label", clip(r)));
        }
    }
    if s.versions.len() >= MAX_VERSIONS {
        return Err(PromptError::with("too_many_versions", format!("max {MAX_VERSIONS}")));
    }
    if let Some(v) = s.versions.iter().find(|v| v.id == hash && !v.archived) {
        if v.params != params {
            return Err(PromptError::with("hash_conflict", format!("version {} has this hash", v.number)));
        }
        let mut e = PromptError::with("duplicate_version", format!("same as version {}", v.number));
        e.duplicate_of = Some(v.number);
        return Err(e);
    }
    let number = latest + 1;
    let mut state = s.clone();
    state.versions.push(PromptVersion {
        number,
        id: hash.to_string(),
        template: String::new(),
        params,
        ref_label: ref_label.map(str::to_string),
        created_by: actor.into(),
        created_at_ms: at_ms,
        archived: false,
    });
    let ev = event("prompt_version", s, None, None, number, actor, at_ms);
    Ok(Change { state, event: ev })
}

fn check_base(s: &PromptState, label: &str, base: u32) -> Result<(), PromptError> {
    let current = s.labels.get(label).copied().unwrap_or(0);
    if base != current {
        return Err(PromptError::with("stale_base", format!("{label} is at {current}")));
    }
    Ok(())
}

fn check_exists(s: &PromptState, v: u32) -> Result<(), PromptError> {
    if v == 0 || v as usize > s.versions.len() {
        return Err(PromptError::with("unknown_version", v.to_string()));
    }
    if s.versions[v as usize - 1].archived {
        return Err(PromptError::with("archived_version", v.to_string()));
    }
    Ok(())
}

/// Archive (Task 8c): replace every unarchived version numbered `1..=upto` by a hash-only stub (number, id and
/// `archived: true`) and return the removed versions in full, for the store to append to its archive table in the
/// same transaction. The latest version is never archived (`cannot_archive_latest`) and a version a label points at
/// is refused (`labelled_version`, naming the label), so a label can never point at a stub and `latest` always
/// resolves. `base` is the latest version number the caller saw (as for a new version). Nothing to archive (all of
/// `1..=upto` already stubs) is `nothing_to_archive`. Version ids stay in the state, so a stub still counts for
/// duplicate detection.
pub fn archive(
    s: &PromptState,
    base: u32,
    upto: u32,
    actor: &str,
    at_ms: i64,
) -> Result<(Change, Vec<PromptVersion>), PromptError> {
    validate_state(s)?;
    check_actor(actor, at_ms)?;
    let latest = s.versions.len() as u32;
    if base != latest {
        return Err(PromptError::with("stale_base", format!("latest is {latest}")));
    }
    if upto == 0 || upto > latest {
        return Err(PromptError::with("unknown_version", upto.to_string()));
    }
    if upto == latest {
        return Err(PromptError::with("cannot_archive_latest", format!("latest is {latest}")));
    }
    if let Some((l, n)) = s.labels.iter().find(|(_, n)| **n <= upto) {
        return Err(PromptError::with("labelled_version", format!("{l} is at {n}")));
    }
    let mut state = s.clone();
    let mut removed = Vec::new();
    for v in state.versions.iter_mut().take(upto as usize).filter(|v| !v.archived) {
        let stub = PromptVersion {
            number: v.number,
            id: v.id.clone(),
            template: String::new(),
            params: Value::Null,
            ref_label: None,
            created_by: String::new(),
            created_at_ms: 0,
            archived: true,
        };
        removed.push(std::mem::replace(v, stub));
    }
    if removed.is_empty() {
        return Err(PromptError::with("nothing_to_archive", format!("1..{upto} are archived")));
    }
    let ev = event("prompt_archive", s, None, None, upto, actor, at_ms);
    Ok((Change { state, event: ev }, removed))
}

/// Point `label` at an existing version (creating or moving it).
/// `base` is the version the label pointed at when the caller read it (0 when it did not exist); anything else is
/// `stale_base`, so a concurrent move is never lost silently.
pub fn set_label(s: &PromptState, label: &str, base: u32, version: u32, actor: &str, at_ms: i64) -> Result<Change, PromptError> {
    validate_state(s)?;
    check_actor(actor, at_ms)?;
    settable_label(label)?;
    check_base(s, label, base)?;
    check_exists(s, version)?;
    if !s.labels.contains_key(label) && s.labels.len() >= MAX_LABELS {
        return Err(PromptError::with("too_many_labels", format!("max {MAX_LABELS}")));
    }
    let from = s.labels.get(label).copied();
    let mut state = s.clone();
    state.labels.insert(label.to_string(), version);
    let ev = event("prompt_label", s, Some(label), from, version, actor, at_ms);
    Ok(Change { state, event: ev })
}

/// Move an existing label back to an earlier existing version. Versions are never deleted.
/// `base` is the version the label pointed at when the caller read it; anything else is `stale_base`.
pub fn rollback(s: &PromptState, label: &str, base: u32, to: u32, actor: &str, at_ms: i64) -> Result<Change, PromptError> {
    validate_state(s)?;
    check_actor(actor, at_ms)?;
    settable_label(label)?;
    check_base(s, label, base)?;
    let current = *s.labels.get(label).ok_or_else(|| PromptError::with("unknown_label", label))?;
    check_exists(s, to)?;
    if to >= current {
        return Err(PromptError::with("not_a_rollback", format!("{label} is at {current}")));
    }
    let mut state = s.clone();
    state.labels.insert(label.to_string(), to);
    let ev = event("prompt_rollback", s, Some(label), Some(current), to, actor, at_ms);
    Ok(Change { state, event: ev })
}

/// Resolve `name@label` (`latest` is the highest version) or `name#version`.
pub fn resolve(s: &PromptState, selector: &str) -> Result<Resolved, PromptError> {
    validate_state(s)?;
    let bad = || PromptError::with("bad_selector", clip(selector));
    if selector.bytes().filter(|b| matches!(b, b'@' | b'#')).count() != 1 {
        return Err(bad());
    }
    let pos = selector.find(['@', '#']).ok_or_else(bad)?;
    let (name, rest) = (&selector[..pos], &selector[pos + 1..]);
    if !valid_name(name) {
        return Err(bad());
    }
    let number = if selector.as_bytes()[pos] == b'@' {
        if !valid_label_syntax(rest) {
            return Err(bad());
        }
        if name != s.name {
            return Err(PromptError::with("name_mismatch", name));
        }
        if rest == LATEST {
            check_exists(s, s.versions.len() as u32)?;
            s.versions.len() as u32
        } else {
            *s.labels.get(rest).ok_or_else(|| PromptError::with("unknown_label", rest))?
        }
    } else {
        let digits = !rest.is_empty()
            && rest.len() <= 9
            && rest.bytes().all(|b| b.is_ascii_digit())
            && (rest.len() == 1 || !rest.starts_with('0'));
        if !digits {
            return Err(bad());
        }
        if name != s.name {
            return Err(PromptError::with("name_mismatch", name));
        }
        let n: u32 = rest.parse().map_err(|_| bad())?;
        check_exists(s, n)?;
        n
    };
    let v = &s.versions[number as usize - 1];
    Ok(Resolved {
        number,
        id: v.id.clone(),
        template: v.template.clone(),
        params: v.params.clone(),
    })
}

/// Closed substitution of `{{name}}` placeholders: strings, numbers and booleans only; a missing variable is
/// `missing_var`, an unused one `unknown_var`; values are never re-scanned.
pub fn render(template: &str, vars: &Map<String, Value>) -> Result<String, PromptError> {
    check_body(template)?;
    let segs = parse(template)?;
    let used = used_vars(&segs)?;
    if let Some(m) = used.iter().find(|u| !vars.contains_key(*u)) {
        return Err(PromptError::with("missing_var", m.as_str()));
    }
    if let Some(k) = vars.keys().find(|k| !used.contains(*k)) {
        return Err(PromptError::with("unknown_var", clip(k)));
    }
    let mut text: BTreeMap<&str, String> = BTreeMap::new();
    for (k, v) in vars {
        let s = match v {
            Value::String(s) => s.clone(),
            Value::Number(n) => n.to_string(),
            Value::Bool(b) => b.to_string(),
            _ => return Err(PromptError::with("bad_var_value", k.as_str())),
        };
        if s.len() > MAX_VALUE_BYTES {
            return Err(PromptError::with("value_too_large", k.as_str()));
        }
        if s.chars().any(bad_char) {
            return Err(PromptError::with("control_character", k.as_str()));
        }
        text.insert(k.as_str(), s);
    }
    let mut out = String::new();
    for seg in &segs {
        match seg {
            Seg::Lit(l) => out.push_str(l),
            Seg::Var(v) => out.push_str(&text[v.as_str()]),
        }
        if out.len() > MAX_RENDER_BYTES {
            return Err(PromptError::with("render_too_large", format!("max {MAX_RENDER_BYTES} bytes")));
        }
    }
    Ok(out)
}

// ---------------------------------------------------------------- JSON ops

/// What the host knows about one request, never taken from the request body: the asset the policy engine approved,
/// its namespace when known, the workspace, the acting subject, the whole chain and the server clock.
pub struct Ctx<'a> {
    /// The asset id the policy decision was made on.
    pub asset: &'a str,
    /// The namespace the host knows that asset in (`None` when it does not know it).
    pub namespace: Option<&'a str>,
    /// The workspace of the request.
    pub workspace: &'a str,
    /// The acting subject (the chain's first link).
    pub actor: &'a str,
    /// Every subject of the chain, origin first.
    pub chain: &'a [String],
    /// The server clock, epoch milliseconds.
    pub now_ms: i64,
}

/// The server clock in epoch milliseconds (0 if the clock is before the epoch).
pub fn now_ms() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0, |d| i64::try_from(d.as_millis()).unwrap_or(i64::MAX))
}

fn bad_req(why: &str) -> PromptError {
    PromptError::with("invalid_request", why)
}

fn only(o: &Map<String, Value>, allowed: &[&str]) -> Result<(), PromptError> {
    match o.keys().find(|k| !allowed.contains(&k.as_str())) {
        Some(k) => Err(bad_req(&format!("unknown field {}", clip(k)))),
        None => Ok(()),
    }
}

fn state_of(o: &Map<String, Value>, ctx: &Ctx) -> Result<PromptState, PromptError> {
    let v = o.get("state").ok_or_else(|| bad_req("missing state"))?;
    let s: PromptState = serde_json::from_value(v.clone()).map_err(|_| bad_req("state"))?;
    if s.asset.id != ctx.asset || ctx.namespace.is_some_and(|n| n != s.asset.namespace) {
        return Err(PromptError::new("state_asset_mismatch"));
    }
    Ok(s)
}

fn str_of<'a>(o: &'a Map<String, Value>, k: &str) -> Result<&'a str, PromptError> {
    o.get(k).and_then(Value::as_str).ok_or_else(|| bad_req(&format!("missing {k}")))
}

fn num_of(o: &Map<String, Value>, k: &str) -> Result<u32, PromptError> {
    o.get(k)
        .and_then(Value::as_u64)
        .and_then(|n| u32::try_from(n).ok())
        .ok_or_else(|| bad_req(&format!("missing {k}")))
}

/// `base` is required on every change: its absence is `base_required`.
fn base_of(o: &Map<String, Value>) -> Result<u32, PromptError> {
    match o.get("base") {
        None | Some(Value::Null) => Err(PromptError::new("base_required")),
        Some(b) => b
            .as_u64()
            .and_then(|n| u32::try_from(n).ok())
            .ok_or_else(|| bad_req("base")),
    }
}

fn changed(c: Change, ctx: &Ctx) -> Value {
    let mut ev = c.event;
    ev.workspace = ctx.workspace.to_string();
    ev.chain = ctx.chain.to_vec();
    json!({"state": c.state, "event": ev})
}

/// The ops of the prompt registry as JSON in and out (pure; authorisation is decided by the caller in
/// [`crate::api`], which passes what it knows in `ctx`). The request carries only the op's own fields; `actor` and
/// `at_ms` are refused (`invalid_request`), the audit identity and time come from `ctx`. `prompt_version`,
/// `prompt_label`, `prompt_rollback` need `base` (`base_required`) and return the next `state` and the audit
/// `event` (asset, namespace, workspace, actor, chain, time; never the body); `prompt_resolve` and `prompt_render`
/// return the resolved `version` (and the rendered `text`). Extra render variables are rejected by design (no
/// optional or default variables).
pub fn apply(op: &str, req: &Value, ctx: &Ctx) -> Result<Value, PromptError> {
    let o = req.as_object().ok_or_else(|| bad_req("not an object"))?;
    match op {
        "prompt_version" => {
            only(o, &["state", "template", "params", "base", "content_hash", "variables", "ref_label"])?;
            let state = state_of(o, ctx)?;
            let c = if state.mode == Mode::Reference {
                if o.contains_key("template") || o.contains_key("params") {
                    return Err(PromptError::new("text_in_reference_mode"));
                }
                let ref_label = match o.get("ref_label") {
                    None | Some(Value::Null) => None,
                    Some(Value::String(r)) => Some(r.as_str()),
                    Some(_) => return Err(bad_req("ref_label")),
                };
                let vars = o.get("variables").ok_or_else(|| bad_req("missing variables"))?;
                new_reference_version(&state, base_of(o)?, str_of(o, "content_hash")?, vars, ref_label, ctx.actor, ctx.now_ms)?
            } else {
                if ["content_hash", "variables", "ref_label"].iter().any(|k| o.contains_key(*k)) {
                    return Err(PromptError::new("not_reference_mode"));
                }
                let params = o.get("params").cloned().unwrap_or(Value::Null);
                new_version(&state, base_of(o)?, str_of(o, "template")?, &params, ctx.actor, ctx.now_ms)?
            };
            let v = c.state.versions.last().map(|v| json!({"number": v.number, "id": v.id}));
            let mut out = changed(c, ctx);
            out["version"] = v.unwrap_or(Value::Null);
            Ok(out)
        }
        "prompt_label" => {
            only(o, &["state", "label", "base", "version"])?;
            let state = state_of(o, ctx)?;
            let c = set_label(&state, str_of(o, "label")?, base_of(o)?, num_of(o, "version")?, ctx.actor, ctx.now_ms)?;
            Ok(changed(c, ctx))
        }
        "prompt_rollback" => {
            only(o, &["state", "label", "base", "to"])?;
            let state = state_of(o, ctx)?;
            let c = rollback(&state, str_of(o, "label")?, base_of(o)?, num_of(o, "to")?, ctx.actor, ctx.now_ms)?;
            Ok(changed(c, ctx))
        }
        "prompt_archive" => {
            only(o, &["state", "base", "upto"])?;
            let state = state_of(o, ctx)?;
            let (c, removed) = archive(&state, base_of(o)?, num_of(o, "upto")?, ctx.actor, ctx.now_ms)?;
            let mut out = changed(c, ctx);
            out["archived"] = serde_json::to_value(&removed).map_err(|_| bad_req("archive"))?;
            Ok(out)
        }
        "prompt_resolve" => {
            only(o, &["state", "selector"])?;
            let state = state_of(o, ctx)?;
            let r = resolve(&state, str_of(o, "selector")?)?;
            if state.mode == Mode::Reference {
                // metadata only: there is no text, and the answer never has a `template` field
                let rl = state.versions[r.number as usize - 1].ref_label.clone();
                return Ok(json!({"version": {"number": r.number, "id": r.id, "params": r.params, "mode": "reference",
                                             "ref_label": rl}}));
            }
            Ok(json!({"version": r}))
        }
        "prompt_render" => {
            only(o, &["state", "selector", "vars"])?;
            let state = state_of(o, ctx)?;
            let r = resolve(&state, str_of(o, "selector")?)?;
            if state.mode == Mode::Reference {
                return Err(PromptError::new("reference_mode"));
            }
            let empty = Map::new();
            let vars = match o.get("vars") {
                None => &empty,
                Some(Value::Object(m)) => m,
                Some(_) => return Err(bad_req("vars")),
            };
            let text = render(&r.template, vars)?;
            Ok(json!({"version": {"number": r.number, "id": r.id}, "text": text}))
        }
        _ => Err(PromptError::new("unknown_op")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn empty() -> PromptState {
        PromptState {
            asset: PromptAsset { id: "asset_p1".into(), namespace: "ns_payroll".into() },
            kind: KIND.into(),
            name: "greeter".into(),
            mode: Mode::Inline,
            versions: vec![],
            labels: BTreeMap::new(),
        }
    }
    // Wrappers: the tests below read the current base from the state, as an honest caller would.
    fn new_version(s: &PromptState, base: Option<u32>, t: &str, p: &Value, a: &str, at: i64) -> Result<Change, PromptError> {
        super::new_version(s, base.unwrap_or(s.versions.len() as u32), t, p, a, at)
    }
    fn set_label(s: &PromptState, l: &str, v: u32, a: &str, at: i64) -> Result<Change, PromptError> {
        super::set_label(s, l, s.labels.get(l).copied().unwrap_or(0), v, a, at)
    }
    fn rollback(s: &PromptState, l: &str, to: u32, a: &str, at: i64) -> Result<Change, PromptError> {
        super::rollback(s, l, s.labels.get(l).copied().unwrap_or(0), to, a, at)
    }
    fn code<T: std::fmt::Debug>(r: Result<T, PromptError>) -> &'static str {
        r.expect_err("expected an error").code
    }
    fn add(s: &PromptState, body: &str) -> PromptState {
        new_version(s, None, body, &json!({}), "ann", 1).unwrap().state
    }
    fn vars(v: Value) -> Map<String, Value> {
        v.as_object().unwrap().clone()
    }

    #[test]
    fn version_id_is_stable_and_param_sensitive() {
        let a = version_id("hi {{name}}", &json!({"variables": ["name"]}));
        assert_eq!(a, version_id("hi {{name}}", &json!({"variables": ["name"]})));
        assert_eq!(a.len(), 64);
        assert!(a.bytes().all(|b| b.is_ascii_hexdigit()));
        assert_ne!(a, version_id("hi {{name}}", &json!({"variables": ["name"], "metadata_schema": {"t": 1}})));
        assert_ne!(a, version_id("hi {{name}}!", &json!({"variables": ["name"]})));
    }

    #[test]
    fn version_id_ignores_key_order_and_variable_order() {
        let x: Value = serde_json::from_str(r#"{"metadata_schema":{"b":1,"a":{"y":1,"x":2}},"variables":["b","a"]}"#).unwrap();
        let y: Value = serde_json::from_str(r#"{"variables":["a","b"],"metadata_schema":{"a":{"x":2,"y":1},"b":1}}"#).unwrap();
        assert_eq!(version_id("{{a}}{{b}}", &x), version_id("{{a}}{{b}}", &y));
    }

    #[test]
    fn version_id_has_no_boundary_collisions() {
        // body/params framing: moving text across the boundary must change the hash
        assert_ne!(version_id("a", &json!({"variables": []})), version_id("a\0{\"variables\":[]}", &json!({})));
        assert_ne!(version_id("ab", &json!({})), version_id("a", &json!({})));
    }

    #[test]
    fn new_version_numbers_without_gaps_and_records_event() {
        let c = new_version(&empty(), None, "hello", &json!({}), "ann", 5).unwrap();
        assert_eq!(c.state.versions[0].number, 1);
        assert_eq!(c.state.versions[0].id, version_id("hello", &json!({"variables": []})));
        assert_eq!(c.event.action, "prompt_version");
        assert_eq!((c.event.to, c.event.actor.as_str(), c.event.at_ms), (1, "ann", 5));
        let c2 = new_version(&c.state, Some(1), "hello 2", &json!({}), "bob", 6).unwrap();
        assert_eq!(c2.state.versions.len(), 2);
        assert_eq!(c2.state.versions[1].number, 2);
        // the original state is untouched (pure)
        assert_eq!(c.state.versions.len(), 1);
    }

    #[test]
    fn stale_base_is_refused() {
        let s = add(&empty(), "one");
        let s = add(&s, "two");
        assert_eq!(code(new_version(&s, Some(1), "three", &json!({}), "a", 1)), "stale_base");
        assert_eq!(code(new_version(&empty(), Some(1), "three", &json!({}), "a", 1)), "stale_base");
        assert!(new_version(&empty(), Some(0), "three", &json!({}), "a", 1).is_ok());
    }

    #[test]
    fn identical_content_is_a_duplicate() {
        let s = add(&empty(), "same");
        assert_eq!(code(new_version(&s, None, "same", &json!({}), "a", 1)), "duplicate_version");
        let e = new_version(&s, None, "same", &json!({}), "a", 1).unwrap_err();
        assert_eq!(e.duplicate_of, Some(1), "the existing version is a field, not only message text");
        // same body, different params is a new version
        assert!(new_version(&s, None, "same", &json!({"metadata_schema": {"k": "string"}}), "a", 1).is_ok());
    }

    #[test]
    fn body_limits_and_characters() {
        let s = empty();
        assert_eq!(code(new_version(&s, None, "", &json!({}), "a", 1)), "empty_body");
        assert_eq!(code(new_version(&s, None, "  \n\t ", &json!({}), "a", 1)), "empty_body");
        let big = "x".repeat(MAX_BODY_BYTES + 1);
        assert_eq!(code(new_version(&s, None, &big, &json!({}), "a", 1)), "body_too_large");
        assert!(new_version(&s, None, &"x".repeat(MAX_BODY_BYTES), &json!({}), "a", 1).is_ok());
        assert_eq!(code(new_version(&s, None, "a\0b", &json!({}), "a", 1)), "control_character");
        assert_eq!(code(new_version(&s, None, "a\u{1b}[31m", &json!({}), "a", 1)), "control_character");
        assert_eq!(code(new_version(&s, None, "a\u{202e}b", &json!({}), "a", 1)), "control_character");
        assert_eq!(code(new_version(&s, None, "a\u{85}b", &json!({}), "a", 1)), "control_character");
        // ordinary unicode and whitespace controls are fine
        assert!(new_version(&s, None, "héllo 世界 😀\n\tok\r\n", &json!({}), "a", 1).is_ok());
    }

    #[test]
    fn placeholder_syntax_edge_cases() {
        let s = empty();
        for (body, want) in [
            ("hi {{name", "unbalanced_braces"),
            ("hi name}}", "unbalanced_braces"),
            ("hi {{a}}}}}", "unbalanced_braces"),
            ("{{}}", "bad_placeholder"),
            ("{{ name }}", "bad_placeholder"),
            ("{{{name}}}", "bad_placeholder"),
            ("{{a{{b}}}}", "bad_placeholder"),
            ("{{a.b}}", "bad_placeholder"),
            ("{{__import__('os')}}", "bad_placeholder"),
            ("{{a|upper}}", "bad_placeholder"),
            ("{{Name}}", "bad_placeholder"),
            ("{{1abc}}", "bad_placeholder"),
            ("{{aq_secret}}", "reserved_variable"),
            ("{{name\u{0}}}", "control_character"),
        ] {
            assert_eq!(code(new_version(&s, None, body, &json!({}), "a", 1)), want, "body {body:?}");
        }
        // single braces (JSON), escapes and repeats are fine
        assert!(new_version(&s, None, r#"{"k": "{{v}}"} and {{v}} again"#, &json!({}), "a", 1).is_ok());
        let c = new_version(&s, None, "literal {{{{x}}}} and {{y}}", &json!({}), "a", 1).unwrap();
        assert_eq!(c.state.versions[0].params["variables"], json!(["y"]));
    }

    #[test]
    fn variables_are_inferred_declared_and_checked() {
        let s = empty();
        let c = new_version(&s, None, "{{b}} {{a}} {{b}}", &json!({}), "a", 1).unwrap();
        assert_eq!(c.state.versions[0].params["variables"], json!(["a", "b"]));
        // declared must match the placeholders
        assert_eq!(code(new_version(&s, None, "{{a}}", &json!({"variables": ["a", "a"]}), "a", 1)), "duplicate_variable");
        assert_eq!(code(new_version(&s, None, "{{a}}", &json!({"variables": ["a", "b"]}), "a", 1)), "unused_variable");
        assert_eq!(code(new_version(&s, None, "{{a}} {{b}}", &json!({"variables": ["a"]}), "a", 1)), "undeclared_variable");
        assert_eq!(code(new_version(&s, None, "x", &json!({"variables": ["aq_x"]}), "a", 1)), "reserved_variable");
        assert_eq!(code(new_version(&s, None, "x", &json!({"variables": ["Bad Name"]}), "a", 1)), "bad_placeholder");
        assert_eq!(code(new_version(&s, None, "x", &json!({"variables": "a"}), "a", 1)), "invalid_params");
        assert_eq!(code(new_version(&s, None, "x", &json!({"surprise": 1}), "a", 1)), "invalid_params");
        assert_eq!(code(new_version(&s, None, "x", &json!([1]), "a", 1)), "invalid_params");
        assert_eq!(code(new_version(&s, None, "x", &json!({"metadata_schema": 5}), "a", 1)), "invalid_params");
    }

    #[test]
    fn params_size_and_depth_are_capped() {
        let s = empty();
        let big = json!({"metadata_schema": {"k": "x".repeat(MAX_PARAMS_BYTES)}});
        assert_eq!(code(new_version(&s, None, "x", &big, "a", 1)), "params_too_large");
        let mut deep = json!(1);
        for _ in 0..(MAX_PARAMS_DEPTH + 2) {
            deep = json!({ "n": deep });
        }
        assert_eq!(code(new_version(&s, None, "x", &json!({"metadata_schema": deep}), "a", 1)), "params_too_deep");
    }

    #[test]
    fn actor_and_time_are_checked() {
        let s = empty();
        assert_eq!(code(new_version(&s, None, "x", &json!({}), "", 1)), "invalid_actor");
        assert_eq!(code(new_version(&s, None, "x", &json!({}), "a\nb", 1)), "invalid_actor");
        assert_eq!(code(new_version(&s, None, "x", &json!({}), &"a".repeat(129), 1)), "invalid_actor");
        assert_eq!(code(new_version(&s, None, "x", &json!({}), "a", -1)), "invalid_time");
    }

    #[test]
    fn version_cap() {
        let mut s = empty();
        for i in 1..=MAX_VERSIONS as u32 {
            s.versions.push(PromptVersion {
                number: i,
                id: version_id(&format!("b{i}"), &json!({"variables": []})),
                template: format!("b{i}"),
                params: json!({"variables": []}),
                ref_label: None,
                created_by: "a".into(),
                created_at_ms: 0,
                archived: false,
            });
        }
        assert_eq!(code(new_version(&s, None, "one more", &json!({}), "a", 1)), "too_many_versions");
    }

    #[test]
    fn label_regex_rejects_uppercase() {
        let s = add(&empty(), "one");
        for bad in ["Prod", "PROD", "pRod"] {
            assert_eq!(code(set_label(&s, bad, 1, "a", 1)), "invalid_label", "{bad}");
        }
        for bad in ["", " prod", "prod ", "pro d", "9prod", "-prod", "prod!", "pro\nd", "prod\0", "pród", &"a".repeat(33)] {
            assert_eq!(code(set_label(&s, bad, 1, "a", 1)), "invalid_label", "{bad:?}");
        }
        assert!(set_label(&s, "prod", 1, "a", 1).is_ok());
        assert!(set_label(&s, "a", 1, "a", 1).is_ok());
        assert!(set_label(&s, &"a".repeat(32), 1, "a", 1).is_ok());
        assert!(set_label(&s, "blue-green_2", 1, "a", 1).is_ok());
    }

    #[test]
    fn label_latest_cannot_be_set() {
        let s = add(&empty(), "one");
        assert_eq!(code(set_label(&s, "latest", 1, "a", 1)), "reserved_label");
        assert_eq!(code(rollback(&s, "latest", 1, "a", 1)), "reserved_label");
    }

    #[test]
    fn labels_cannot_collide_with_version_numbers() {
        let s = add(&empty(), "one");
        for bad in ["v3", "v1", "v0", "v123", "v007"] {
            assert_eq!(code(set_label(&s, bad, 1, "a", 1)), "reserved_label", "{bad}");
        }
        // only the exact pattern v<digits> is reserved
        assert!(set_label(&s, "v", 1, "a", 1).is_ok());
        assert!(set_label(&s, "v3x", 1, "a", 1).is_ok());
        assert!(set_label(&s, "version", 1, "a", 1).is_ok());
    }

    #[test]
    fn set_label_moves_and_audits() {
        let s = add(&add(&empty(), "one"), "two");
        let c = set_label(&s, "prod", 1, "ann", 10).unwrap();
        assert_eq!(c.state.labels["prod"], 1);
        assert_eq!((c.event.action.as_str(), c.event.from, c.event.to), ("prompt_label", None, 1));
        assert_eq!(c.event.label.as_deref(), Some("prod"));
        let c2 = set_label(&c.state, "prod", 2, "ann", 11).unwrap();
        assert_eq!(c2.state.labels["prod"], 2);
        assert_eq!(c2.event.from, Some(1));
        assert_eq!(c2.state.versions, s.versions);
    }

    #[test]
    fn label_to_nonexistent_version_is_refused() {
        let s = add(&empty(), "one");
        assert_eq!(code(set_label(&s, "prod", 2, "a", 1)), "unknown_version");
        assert_eq!(code(set_label(&s, "prod", 0, "a", 1)), "unknown_version");
        assert_eq!(code(set_label(&empty(), "prod", 1, "a", 1)), "unknown_version");
    }

    #[test]
    fn label_cap() {
        let s = add(&empty(), "one");
        let mut s = s;
        for i in 0..MAX_LABELS {
            s.labels.insert(format!("l{}", "a".repeat(i % 20) + &i.to_string()), 1);
        }
        assert_eq!(s.labels.len(), MAX_LABELS);
        assert_eq!(code(set_label(&s, "extra", 1, "a", 1)), "too_many_labels");
        // moving an existing label is not a new label
        let existing = s.labels.keys().next().unwrap().clone();
        assert!(set_label(&s, &existing, 1, "a", 1).is_ok());
    }

    #[test]
    fn rollback_moves_label_to_previous_version() {
        let s = add(&add(&add(&empty(), "one"), "two"), "three");
        let s = set_label(&s, "prod", 3, "ann", 1).unwrap().state;
        let c = rollback(&s, "prod", 1, "bob", 20).unwrap();
        assert_eq!(c.state.labels["prod"], 1);
        assert_eq!(c.state.versions.len(), 3, "rollback never deletes versions");
        assert_eq!(c.state.versions, s.versions);
        assert_eq!(c.event.action, "prompt_rollback");
        assert_eq!((c.event.from, c.event.to), (Some(3), 1));
        assert_eq!((c.event.actor.as_str(), c.event.at_ms), ("bob", 20));
    }

    #[test]
    fn rollback_refusals() {
        let s = add(&add(&add(&empty(), "one"), "two"), "three");
        let s = set_label(&s, "prod", 2, "ann", 1).unwrap().state;
        assert_eq!(code(rollback(&s, "prod", 3, "a", 1)), "not_a_rollback");
        assert_eq!(code(rollback(&s, "prod", 2, "a", 1)), "not_a_rollback");
        assert_eq!(code(rollback(&s, "prod", 9, "a", 1)), "unknown_version");
        assert_eq!(code(rollback(&s, "staging", 1, "a", 1)), "unknown_label");
        assert_eq!(code(rollback(&s, "Prod", 1, "a", 1)), "invalid_label");
    }

    #[test]
    fn resolve_by_label_and_version() {
        let s = add(&add(&empty(), "one"), "two");
        let s = set_label(&s, "prod", 1, "a", 1).unwrap().state;
        let r = resolve(&s, "greeter@prod").unwrap();
        assert_eq!((r.number, r.template.as_str()), (1, "one"));
        let r = resolve(&s, "greeter@latest").unwrap();
        assert_eq!((r.number, r.template.as_str()), (2, "two"));
        let r = resolve(&s, "greeter#2").unwrap();
        assert_eq!(r.number, 2);
        assert_eq!(r.id, s.versions[1].id);
    }

    #[test]
    fn resolve_refusals() {
        let s = set_label(&add(&empty(), "one"), "prod", 1, "a", 1).unwrap().state;
        assert_eq!(code(resolve(&s, "greeter@nope")), "unknown_label");
        assert_eq!(code(resolve(&s, "greeter#9")), "unknown_version");
        assert_eq!(code(resolve(&s, "greeter#0")), "unknown_version");
        assert_eq!(code(resolve(&s, "other@prod")), "name_mismatch");
        assert_eq!(code(resolve(&empty(), "greeter@latest")), "unknown_version");
        for bad in ["greeter", "", "@prod", "#1", "greeter@", "greeter#", "greeter@prod#1", "greeter#1@prod", "greeter#v1", "greeter#01", "greeter#-1", "greeter# 1", "greeter@Prod", "greeter#99999999999", " greeter@prod", "greeter@prod\n"] {
            assert_eq!(code(resolve(&s, bad)), "bad_selector", "{bad:?}");
        }
    }

    #[test]
    fn render_substitutes() {
        let out = render("Hi {{name}}, you are {{age}} ({{ok}})", &vars(json!({"name": "Ann", "age": 7, "ok": true}))).unwrap();
        assert_eq!(out, "Hi Ann, you are 7 (true)");
        assert_eq!(render("{{a}}{{a}}", &vars(json!({"a": "x"}))).unwrap(), "xx");
        assert_eq!(render("{{{{a}}}} {\"k\": 1}", &vars(json!({}))).unwrap(), "{{a}} {\"k\": 1}");
    }

    #[test]
    fn render_missing_var_errors() {
        let e = render("Hi {{name}}", &vars(json!({}))).unwrap_err();
        assert_eq!(e.code, "missing_var");
        assert_eq!(e.detail.as_deref(), Some("name"));
    }

    #[test]
    fn render_unknown_var_errors() {
        let e = render("Hi {{name}}", &vars(json!({"name": "a", "extra": "b"}))).unwrap_err();
        assert_eq!((e.code, e.detail.as_deref()), ("unknown_var", Some("extra")));
    }

    #[test]
    fn render_never_rescans_values() {
        let out = render("{{a}} {{b}}", &vars(json!({"a": "{{b}}", "b": "{{a}}"}))).unwrap();
        assert_eq!(out, "{{b}} {{a}}");
        let out = render("{{a}}", &vars(json!({"a": "}} {{ {{{{"}))).unwrap();
        assert_eq!(out, "}} {{ {{{{");
    }

    #[test]
    fn render_rejects_bad_values_and_templates() {
        assert_eq!(code(render("{{a}}", &vars(json!({"a": null})))), "bad_var_value");
        assert_eq!(code(render("{{a}}", &vars(json!({"a": [1]})))), "bad_var_value");
        assert_eq!(code(render("{{a}}", &vars(json!({"a": {"k": 1}})))), "bad_var_value");
        assert_eq!(code(render("{{a}}", &vars(json!({"a": "x\0y"})))), "control_character");
        assert_eq!(code(render("{{a}}", &vars(json!({"a": "x".repeat(MAX_VALUE_BYTES + 1)})))), "value_too_large");
        assert_eq!(code(render("{{a", &vars(json!({"a": "x"})))), "unbalanced_braces");
        assert_eq!(code(render("{{ a }}", &vars(json!({"a": "x"})))), "bad_placeholder");
        assert_eq!(code(render("{{aq_x}}", &vars(json!({"aq_x": "x"})))), "reserved_variable");
        let tpl = "{{a}}".repeat(5);
        assert_eq!(code(render(&tpl, &vars(json!({"a": "x".repeat(MAX_VALUE_BYTES)})))), "render_too_large");
    }

    #[test]
    fn values_with_unicode_and_newlines_pass() {
        assert_eq!(render("{{a}}", &vars(json!({"a": "é\n世界\t😀"}))).unwrap(), "é\n世界\t😀");
    }

    #[test]
    fn versions_cannot_be_edited_and_tampering_is_detected() {
        // the only way to change a version is to build a new state by hand; validate_state catches it
        let s = add(&empty(), "one");
        assert!(validate_state(&s).is_ok());
        let mut t = s.clone();
        t.versions[0].template = "edited".into();
        assert_eq!(code(validate_state(&t)), "corrupt_state");
        let mut t = s.clone();
        t.versions[0].params = json!({"variables": ["x"]});
        assert_eq!(code(validate_state(&t)), "corrupt_state");
        // every change function refuses a corrupt state
        assert_eq!(code(new_version(&t, None, "two", &json!({}), "a", 1)), "corrupt_state");
        assert_eq!(code(set_label(&t, "prod", 1, "a", 1)), "corrupt_state");
        assert_eq!(code(resolve(&t, "greeter#1")), "corrupt_state");
    }

    #[test]
    fn state_validation_rejects_gaps_and_dangling_labels() {
        let mut s = add(&add(&add(&empty(), "one"), "two"), "three");
        s.versions.remove(1);
        assert_eq!(code(validate_state(&s)), "corrupt_state");
        let mut s = add(&empty(), "one");
        s.labels.insert("prod".into(), 4);
        assert_eq!(code(validate_state(&s)), "corrupt_state");
        let mut s = add(&empty(), "one");
        s.labels.insert("latest".into(), 1);
        assert_eq!(code(validate_state(&s)), "corrupt_state");
        let mut s = add(&empty(), "one");
        s.name = "Bad Name".into();
        assert_eq!(code(validate_state(&s)), "corrupt_state");
        let mut s = add(&empty(), "one");
        s.kind = "tool".into();
        assert_eq!(code(validate_state(&s)), "corrupt_state");
    }

    #[test]
    fn name_validation() {
        for ok in ["a", "greeter", "my-prompt_2"] {
            assert!(valid_name(ok), "{ok}");
        }
        for bad in ["", "A", "a b", "a@b", "a#b", "1a", "-a", "a/b", &"a".repeat(65)] {
            assert!(!valid_name(bad), "{bad:?}");
        }
    }

    const CHAIN: [&str; 2] = ["ann", "bot"];
    fn ctx_for<'a>(chain: &'a [String]) -> Ctx<'a> {
        Ctx { asset: "asset_p1", namespace: Some("ns_payroll"), workspace: "ws_fin", actor: "ann", chain, now_ms: 99 }
    }
    fn run(op: &str, req: Value) -> Result<Value, PromptError> {
        let chain: Vec<String> = CHAIN.iter().map(|s| s.to_string()).collect();
        apply(op, &req, &ctx_for(&chain))
    }
    fn st0() -> Value {
        json!({"kind": "prompt", "name": "greeter", "asset": {"id": "asset_p1", "namespace": "ns_payroll"}})
    }

    #[test]
    fn json_ops_round_trip() {
        let r = run("prompt_version", json!({"state": st0(), "template": "Hi {{name}}", "base": 0})).unwrap();
        let st = r["state"].clone();
        assert_eq!(r["event"]["action"], "prompt_version");
        let r = run("prompt_label", json!({"state": st, "label": "prod", "base": 0, "version": 1})).unwrap();
        let st = r["state"].clone();
        let r = run("prompt_resolve", json!({"state": st, "selector": "greeter@prod"})).unwrap();
        assert_eq!(r["version"]["number"], 1);
        let r = run("prompt_render", json!({"state": st, "selector": "greeter@prod", "vars": {"name": "Ann"}})).unwrap();
        assert_eq!(r["text"], "Hi Ann");
        let r = run("prompt_render", json!({"state": st, "selector": "greeter@prod", "vars": {}}));
        assert_eq!(code(r), "missing_var");
        assert_eq!(code(run("prompt_nope", json!({}))), "unknown_op");
        assert_eq!(code(run("prompt_resolve", json!({"selector": "x@y"}))), "invalid_request");
        assert_eq!(code(run("prompt_resolve", json!({"state": st, "selector": "greeter@prod", "bogus": 1}))), "invalid_request");
    }

    #[test]
    fn json_rollback_op() {
        let mut st = st0();
        for (i, b) in ["a", "b"].iter().enumerate() {
            st = run("prompt_version", json!({"state": st, "template": b, "base": i})).unwrap()["state"].clone();
        }
        st = run("prompt_label", json!({"state": st, "label": "prod", "base": 0, "version": 2})).unwrap()["state"].clone();
        let r = run("prompt_rollback", json!({"state": st, "label": "prod", "base": 2, "to": 1})).unwrap();
        assert_eq!(r["state"]["labels"]["prod"], 1);
        assert_eq!(r["event"]["action"], "prompt_rollback");
    }

    #[test]
    fn base_is_required_on_every_change_and_checked() {
        let one = run("prompt_version", json!({"state": st0(), "template": "a", "base": 0})).unwrap()["state"].clone();
        for (op, extra) in [
            ("prompt_version", json!({"template": "b"})),
            ("prompt_label", json!({"label": "prod", "version": 1})),
            ("prompt_rollback", json!({"label": "prod", "to": 1})),
        ] {
            let mut r = extra.clone();
            r["state"] = one.clone();
            assert_eq!(code(run(op, r.clone())), "base_required", "{op}");
            r["base"] = Value::Null;
            assert_eq!(code(run(op, r.clone())), "base_required", "{op} null");
            r["base"] = json!("0");
            assert_eq!(code(run(op, r)), "invalid_request", "{op} string");
        }
        // the very first version needs base 0
        assert_eq!(code(run("prompt_version", json!({"state": st0(), "template": "a", "base": 1}))), "stale_base");
        assert_eq!(code(run("prompt_version", json!({"state": one, "template": "b", "base": 0}))), "stale_base");
    }

    #[test]
    fn two_writers_moving_a_label_second_one_is_stale() {
        let s = add(&add(&add(&empty(), "one"), "two"), "three");
        let s = super::set_label(&s, "prod", 0, 3, "ann", 1).unwrap().state;
        // both writers read prod=3; the first rolls back to 2
        let first = super::rollback(&s, "prod", 3, 2, "ann", 2).unwrap().state;
        // the second wrote against the state it read (prod=3) but the store now holds first's result
        assert_eq!(code(super::rollback(&first, "prod", 3, 1, "bob", 3)), "stale_base");
        assert_eq!(code(super::set_label(&first, "prod", 3, 1, "bob", 3)), "stale_base");
        // creating a label that another writer just created
        let other = super::set_label(&s, "stage", 0, 1, "ann", 2).unwrap().state;
        assert_eq!(code(super::set_label(&other, "stage", 0, 2, "bob", 3)), "stale_base");
        // a concurrent first-version creation
        assert_eq!(code(super::new_version(&s, 0, "zzz", &json!({}), "bob", 3)), "stale_base");
    }

    #[test]
    fn state_must_be_bound_to_the_decided_asset() {
        let mut other = st0();
        other["asset"]["id"] = json!("asset_p2");
        assert_eq!(code(run("prompt_version", json!({"state": other, "template": "a", "base": 0}))), "state_asset_mismatch");
        let mut ns = st0();
        ns["asset"]["namespace"] = json!("ns_other");
        assert_eq!(code(run("prompt_resolve", json!({"state": ns, "selector": "greeter@latest"}))), "state_asset_mismatch");
        let mut none = st0();
        none.as_object_mut().unwrap().remove("asset");
        assert_eq!(code(run("prompt_resolve", json!({"state": none, "selector": "greeter@latest"}))), "invalid_request");
        // a state for B, built honestly, cannot be written under A
        let mut b = empty();
        b.asset.id = "asset_p2".into();
        let b = add(&b, "secret b");
        assert_eq!(code(run("prompt_label", json!({"state": b, "label": "prod", "base": 0, "version": 1}))), "state_asset_mismatch");
        // the asset id itself must be well formed
        let mut bad = empty();
        bad.asset.id = "p1".into();
        assert_eq!(code(validate_state(&bad)), "corrupt_state");
    }

    #[test]
    fn events_carry_asset_workspace_actor_chain_and_server_time_but_no_body() {
        let r = run("prompt_version", json!({"state": st0(), "template": "TOP SECRET {{x}}", "base": 0})).unwrap();
        let e = &r["event"];
        assert_eq!(e["asset"], "asset_p1");
        assert_eq!(e["namespace"], "ns_payroll");
        assert_eq!(e["workspace"], "ws_fin");
        assert_eq!(e["actor"], "ann");
        assert_eq!(e["chain"], json!(["ann", "bot"]));
        assert_eq!(e["at_ms"], 99);
        assert!(!e.to_string().contains("SECRET"));
        assert_eq!(r["state"]["versions"][0]["created_at_ms"], 99);
    }

    #[test]
    fn caller_cannot_supply_time_or_actor() {
        for extra in [json!({"at_ms": 5}), json!({"actor": "mallory"})] {
            let mut r = json!({"state": st0(), "template": "a", "base": 0});
            r.as_object_mut().unwrap().extend(extra.as_object().unwrap().clone());
            assert_eq!(code(run("prompt_version", r)), "invalid_request");
        }
        assert_eq!(code(run("prompt_resolve", json!({"state": st0(), "selector": "greeter@latest", "at_ms": 1}))), "invalid_request");
        assert!(now_ms() > 1_700_000_000_000);
    }

    #[test]
    fn invisible_unicode_is_refused_in_bodies_and_values() {
        let s = empty();
        for c in ['\u{200b}', '\u{200d}', '\u{200f}', '\u{2028}', '\u{2029}', '\u{2060}', '\u{2064}', '\u{feff}', '\u{202a}', '\u{2069}'] {
            let body = format!("a{c}b");
            assert_eq!(code(new_version(&s, None, &body, &json!({}), "a", 1)), "control_character", "{c:?}");
            assert_eq!(code(render("{{a}}", &vars(json!({"a": body})))), "control_character", "{c:?}");
        }
        // names and labels are ASCII-only, so invisible characters never get that far
        assert!(!valid_name("a\u{200b}b"));
        let s = add(&s, "one");
        assert_eq!(code(set_label(&s, "pro\u{200b}d", 1, "a", 1)), "invalid_label");
        assert_eq!(code(set_label(&s, "prod\u{feff}", 1, "a", 1)), "invalid_label");
        // zero-width joiner sequences in emoji are a known casualty; ordinary text is fine
        assert!(new_version(&empty(), None, "caf\u{e9} \u{4e16}\u{754c}", &json!({}), "a", 1).is_ok());
    }

    #[test]
    fn stored_params_shape_is_validated() {
        let mut s = add(&empty(), "hello {{x}}");
        // hash-consistent but malformed params (extra key) are corrupt
        let bad = json!({"variables": ["x"], "evil": 1});
        s.versions[0].params = bad.clone();
        s.versions[0].id = version_id("hello {{x}}", &bad);
        assert_eq!(code(validate_state(&s)), "corrupt_state");
        // variables that do not match the body
        let mut s = add(&empty(), "hello {{x}}");
        let bad = json!({"variables": ["y"]});
        s.versions[0].params = bad.clone();
        s.versions[0].id = version_id("hello {{x}}", &bad);
        assert_eq!(code(validate_state(&s)), "corrupt_state");
    }

    // ------------------------------------------------------------ reference mode (Task 8b)

    fn reference() -> PromptState {
        let mut s = empty();
        s.mode = Mode::Reference;
        s
    }
    fn rctx() -> Ctx<'static> {
        Ctx { asset: "asset_p1", namespace: Some("ns_payroll"), workspace: "ws_fin", actor: "ann", chain: &[], now_ms: 5 }
    }

    #[test]
    fn reference_version_stores_metadata_only_with_the_inline_hash() {
        let (h, vars) = content_hash("Hi {{name}}", &json!({})).unwrap();
        assert_eq!(h, version_id("Hi {{name}}", &json!({"variables": ["name"]})));
        assert_eq!(vars, vec!["name".to_string()]);
        let c = new_reference_version(&reference(), 0, &h, &json!(["name"]), Some("git:v1.2.0"), "a", 1).unwrap();
        let v = &c.state.versions[0];
        assert!(v.template.is_empty() && v.id == h && v.ref_label.as_deref() == Some("git:v1.2.0"));
        let wire = serde_json::to_string(&c.state).unwrap();
        assert!(wire.contains("\"mode\":\"reference\"") && !wire.contains("template"));
        validate_state(&c.state).unwrap();
        // the same hash in an inline prompt of the same text: the ids agree (migration by re-registering)
        assert_eq!(new_version(&empty(), None, "Hi {{name}}", &json!({}), "a", 1).unwrap().state.versions[0].id, h);
    }

    #[test]
    fn reference_resolve_answers_metadata_and_render_is_refused() {
        let (h, _) = content_hash("Hi {{name}}", &json!({})).unwrap();
        let st = new_reference_version(&reference(), 0, &h, &json!(["name"]), None, "a", 1).unwrap().state;
        let r = apply("prompt_resolve", &json!({"state": st, "selector": "greeter@latest"}), &rctx()).unwrap();
        assert_eq!(r["version"]["mode"], "reference");
        assert_eq!(r["version"]["id"], h);
        assert_eq!(r["version"]["params"]["variables"], json!(["name"]));
        assert!(r["version"].get("template").is_none());
        let e = apply("prompt_render", &json!({"state": st, "selector": "greeter@latest", "vars": {"name": "A"}}), &rctx());
        assert_eq!(code(e), "reference_mode");
    }

    #[test]
    fn reference_mode_refuses_text_and_inline_refuses_reference_fields() {
        let h = "a".repeat(64);
        let r = apply("prompt_version", &json!({"state": reference(), "template": "x", "base": 0}), &rctx());
        assert_eq!(code(r), "text_in_reference_mode");
        let r = apply("prompt_version", &json!({"state": reference(), "content_hash": h, "variables": [], "params": {}, "base": 0}), &rctx());
        assert_eq!(code(r), "text_in_reference_mode");
        let r = apply("prompt_version", &json!({"state": empty(), "template": "x", "content_hash": h, "base": 0}), &rctx());
        assert_eq!(code(r), "not_reference_mode");
        assert_eq!(code(new_reference_version(&empty(), 0, &h, &json!([]), None, "a", 1)), "not_reference_mode");
        let ok = apply("prompt_version", &json!({"state": reference(), "content_hash": h, "variables": ["b", "a"], "base": 0}), &rctx()).unwrap();
        assert_eq!(ok["version"]["number"], 1);
        assert_eq!(ok["state"]["versions"][0]["params"]["variables"], json!(["a", "b"]));
    }

    #[test]
    fn malformed_hashes_variables_and_ref_labels_are_refused() {
        let s = reference();
        for h in ["", "abc", &"A".repeat(64), &"g".repeat(64), &"a".repeat(63), &"a".repeat(65), &format!("{}\u{200b}", "a".repeat(63))] {
            assert_eq!(code(new_reference_version(&s, 0, h, &json!([]), None, "a", 1)), "invalid_hash", "{h:?}");
        }
        let h = "b".repeat(64);
        assert_eq!(code(new_reference_version(&s, 0, &h, &json!(["Bad"]), None, "a", 1)), "bad_placeholder");
        assert_eq!(code(new_reference_version(&s, 0, &h, &json!(["aq_x"]), None, "a", 1)), "reserved_variable");
        assert_eq!(code(new_reference_version(&s, 0, &h, &json!(["x", "x"]), None, "a", 1)), "duplicate_variable");
        assert_eq!(code(new_reference_version(&s, 0, &h, &json!("x"), None, "a", 1)), "invalid_params");
        assert_eq!(code(new_reference_version(&s, 0, &h, &json!([1]), None, "a", 1)), "invalid_params");
        let many: Vec<String> = (0..=MAX_VARIABLES).map(|i| format!("v{i}")).collect();
        assert_eq!(code(new_reference_version(&s, 0, &h, &json!(many), None, "a", 1)), "too_many_variables");
        for r in ["", " x", "a b", "a\nb", "-x", &"a".repeat(129), "caf\u{e9}"] {
            assert_eq!(code(new_reference_version(&s, 0, &h, &json!([]), Some(r), "a", 1)), "invalid_ref_label", "{r:?}");
        }
    }

    #[test]
    fn duplicate_hash_conflict_and_stale_base() {
        let h = "c".repeat(64);
        let s1 = new_reference_version(&reference(), 0, &h, &json!(["x"]), None, "a", 1).unwrap().state;
        let e = new_reference_version(&s1, 1, &h, &json!(["x"]), None, "a", 1).unwrap_err();
        assert_eq!((e.code, e.duplicate_of), ("duplicate_version", Some(1)));
        assert_eq!(code(new_reference_version(&s1, 1, &h, &json!(["y"]), None, "a", 1)), "hash_conflict");
        assert_eq!(code(new_reference_version(&s1, 0, &"d".repeat(64), &json!([]), None, "a", 1)), "stale_base");
        // labels and rollback work as in inline mode
        let s2 = new_reference_version(&s1, 1, &"d".repeat(64), &json!([]), None, "a", 1).unwrap().state;
        let s3 = super::set_label(&s2, "prod", 0, 2, "a", 1).unwrap().state;
        assert_eq!(super::rollback(&s3, "prod", 2, 1, "a", 1).unwrap().state.labels["prod"], 1);
    }

    #[test]
    fn a_mode_flip_of_a_stored_state_is_corrupt() {
        let inline = add(&empty(), "Hi {{x}}");
        let mut flipped = inline.clone();
        flipped.mode = Mode::Reference;
        assert_eq!(code(validate_state(&flipped)), "corrupt_state");
        let r = new_reference_version(&reference(), 0, &"e".repeat(64), &json!([]), None, "a", 1).unwrap().state;
        let mut flipped = r.clone();
        flipped.mode = Mode::Inline;
        assert_eq!(code(validate_state(&flipped)), "corrupt_state");
        // text smuggled into a stored reference version is corrupt too
        let mut smuggled = r;
        smuggled.versions[0].template = "secret text".into();
        assert_eq!(code(validate_state(&smuggled)), "corrupt_state");
        // every change op keeps the mode
        let st = new_reference_version(&reference(), 0, &"f".repeat(64), &json!([]), None, "a", 1).unwrap().state;
        assert_eq!(super::set_label(&st, "prod", 0, 1, "a", 1).unwrap().state.mode, Mode::Reference);
        // an existing inline state on the wire has no `mode` and stays inline
        let wire = serde_json::to_value(&inline).unwrap();
        assert!(wire.get("mode").is_none());
        assert_eq!(serde_json::from_value::<PromptState>(wire).unwrap().mode, Mode::Inline);
        assert!(serde_json::from_value::<PromptState>(json!({"asset": {"id": "asset_p1", "namespace": "n"}, "name": "g", "mode": "hosted"})).is_err());
    }

    /// Review M-5, the actual rule: a missing `mode` means inline. A stored reference state with versions whose `mode`
    /// was stripped is corrupt (its versions have no text); an EMPTY one becomes an inline prompt, which only a direct
    /// database edit can cause (the store writes `mode` at creation and no op removes it). Documented, not normalised.
    #[test]
    fn a_missing_mode_is_inline_and_cannot_hide_reference_versions() {
        let r = new_reference_version(&reference(), 0, &"a".repeat(64), &json!([]), None, "a", 1).unwrap().state;
        let mut wire = serde_json::to_value(&r).unwrap();
        wire.as_object_mut().unwrap().remove("mode");
        let stripped: PromptState = serde_json::from_value(wire).unwrap();
        assert_eq!(code(validate_state(&stripped)), "corrupt_state");
        let mut wire = serde_json::to_value(reference()).unwrap();
        wire.as_object_mut().unwrap().remove("mode");
        let empty: PromptState = serde_json::from_value(wire).unwrap();
        assert_eq!(empty.mode, Mode::Inline);
        validate_state(&empty).unwrap();
    }

    // ---------------------------------------------------------------- archive (Task 8c)

    fn five() -> PromptState {
        ["one", "two", "three", "four", "five"].iter().fold(empty(), |s, b| add(&s, b))
    }

    #[test]
    fn archive_replaces_old_versions_by_hash_only_stubs_and_returns_them() {
        let s = five();
        let ids: Vec<String> = s.versions.iter().map(|v| v.id.clone()).collect();
        let (c, removed) = archive(&s, 5, 3, "root", 7).unwrap();
        assert_eq!(removed.iter().map(|v| v.number).collect::<Vec<_>>(), vec![1, 2, 3]);
        assert_eq!(removed[0].template, "one");
        for (i, v) in c.state.versions.iter().enumerate() {
            assert_eq!((v.number as usize, &v.id), (i + 1, &ids[i]));
            assert_eq!(v.archived, i < 3);
            assert_eq!(v.template.is_empty(), i < 3);
        }
        assert_eq!(c.event.action, "prompt_archive");
        assert_eq!((c.event.to, c.event.at_ms, c.event.actor.as_str()), (3, 7, "root"));
        validate_state(&c.state).unwrap();
        // the wire form of a stub is hash-only
        let w = serde_json::to_value(&c.state.versions[0]).unwrap();
        assert_eq!(w["archived"], json!(true));
        assert!(w.get("template").is_none());
        assert!(serde_json::from_value::<PromptState>(serde_json::to_value(&c.state).unwrap()).is_ok());
    }

    #[test]
    fn archived_versions_cannot_be_labelled_resolved_or_rolled_back_to() {
        let s = set_label(&five(), "prod", 5, "a", 1).unwrap().state;
        let (c, _) = archive(&s, 5, 3, "a", 2).unwrap();
        let st = c.state;
        assert_eq!(code(set_label(&st, "staging", 2, "a", 3)), "archived_version");
        assert_eq!(code(resolve(&st, "greeter#2")), "archived_version");
        assert_eq!(code(rollback(&st, "prod", 1, "a", 3)), "archived_version");
        assert!(resolve(&st, "greeter#4").is_ok() && resolve(&st, "greeter@latest").is_ok());
        // archived content is not live: saving it again creates a fresh live version (it can be labelled)
        let again = new_version(&st, None, "one", &json!({}), "a", 3).unwrap().state;
        assert_eq!(again.versions.len(), 6);
        assert!(!again.versions[5].archived && again.versions[5].id == again.versions[0].id);
        assert_eq!(set_label(&again, "prod", 6, "a", 4).unwrap().state.labels["prod"], 6);
        assert_eq!(resolve(&again, "greeter#6").unwrap().template, "one");
        // a live duplicate is still a duplicate, naming the live version
        let e = new_version(&again, None, "one", &json!({}), "a", 5).unwrap_err();
        assert_eq!((e.code, e.duplicate_of), ("duplicate_version", Some(6)));
    }

    #[test]
    fn reference_content_of_an_archived_version_creates_a_fresh_live_version() {
        let h = "a".repeat(64);
        let mut s = reference();
        for (i, hash) in [h.clone(), "b".repeat(64), "c".repeat(64)].iter().enumerate() {
            s = new_reference_version(&s, i as u32, hash, &json!(["x"]), None, "a", 1).unwrap().state;
        }
        let (c, _) = archive(&s, 3, 1, "a", 2).unwrap();
        // the same hash, even with other variables, is not a duplicate or a conflict of a stub
        let n = new_reference_version(&c.state, 3, &h, &json!(["y"]), None, "a", 3).unwrap().state;
        assert_eq!(n.versions.len(), 4);
        assert!(!n.versions[3].archived && n.versions[3].id == h);
        assert_eq!(super::set_label(&n, "prod", 0, 4, "a", 4).unwrap().state.labels["prod"], 4);
        let e = new_reference_version(&n, 4, &h, &json!(["y"]), None, "a", 5).unwrap_err();
        assert_eq!((e.code, e.duplicate_of), ("duplicate_version", Some(4)));
        let e = new_reference_version(&n, 4, &h, &json!(["z"]), None, "a", 5).unwrap_err();
        assert_eq!(e.code, "hash_conflict");
    }

    #[test]
    fn archive_refuses_labelled_latest_stale_and_empty() {
        let s = set_label(&five(), "prod", 2, "a", 1).unwrap().state;
        assert_eq!(code(archive(&s, 5, 3, "a", 2)), "labelled_version");
        assert!(archive(&s, 5, 1, "a", 2).is_ok()); // below the label: fine
        assert_eq!(code(archive(&five(), 5, 5, "a", 2)), "cannot_archive_latest");
        assert_eq!(code(archive(&five(), 5, 0, "a", 2)), "unknown_version");
        assert_eq!(code(archive(&five(), 5, 6, "a", 2)), "unknown_version");
        assert_eq!(code(archive(&five(), 4, 2, "a", 2)), "stale_base");
        let (c, _) = archive(&five(), 5, 3, "a", 2).unwrap();
        assert_eq!(code(archive(&c.state, 5, 2, "a", 2)), "nothing_to_archive");
        assert!(archive(&c.state, 5, 4, "a", 2).is_ok()); // widening archives only the rest
    }

    #[test]
    fn a_hand_built_stub_with_content_or_a_label_is_corrupt() {
        let (c, _) = archive(&five(), 5, 2, "a", 2).unwrap();
        let mut t = c.state.clone();
        t.versions[0].template = "smuggled".into();
        assert_eq!(code(validate_state(&t)), "corrupt_state");
        let mut t = c.state.clone();
        t.labels.insert("prod".into(), 1);
        assert_eq!(code(validate_state(&t)), "corrupt_state");
        let mut t = c.state.clone();
        t.versions[4].archived = true; // the latest is never a stub
        t.versions[4].template.clear();
        t.versions[4].params = Value::Null;
        t.versions[4].created_by.clear();
        t.versions[4].created_at_ms = 0;
        assert_eq!(code(validate_state(&t)), "corrupt_state");
    }

    #[test]
    fn json_archive_op_needs_base_and_upto_and_returns_the_removed_versions() {
        let mut st = serde_json::to_value(five()).unwrap();
        st["asset"] = json!({"id": "asset_p1", "namespace": "ns_payroll"});
        assert_eq!(code(run("prompt_archive", json!({"state": st, "upto": 2}))), "base_required");
        assert_eq!(code(run("prompt_archive", json!({"state": st, "base": 5}))), "invalid_request");
        assert_eq!(code(run("prompt_archive", json!({"state": st, "base": 5, "upto": 2, "at_ms": 1}))), "invalid_request");
        let r = run("prompt_archive", json!({"state": st, "base": 5, "upto": 2})).unwrap();
        assert_eq!(r["archived"].as_array().unwrap().len(), 2);
        assert_eq!(r["archived"][1]["template"], json!("two"));
        assert_eq!(r["event"]["action"], json!("prompt_archive"));
        assert!(r["event"].to_string().find("two").is_none()); // the event carries no body
        assert_eq!(r["state"]["versions"][0]["archived"], json!(true));
    }
}
