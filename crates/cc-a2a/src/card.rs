//! Agent card snapshots, diffs and republishing (decisions AG13, AG15, AG16).
//!
//! - [`CardSnapshot::build`] canonicalises an upstream A2A 1.0 agent card (and its extended card when the card
//!   declares `capabilities.extendedAgentCard`): `signatures`, `iconUrl` and `documentationUrl` removed, `skills`
//!   sorted by `id`, the extended card (canonicalised the same way) under `"extended"`, written as RFC 8785 JCS. The
//!   digest is the SHA-256 hex of that text; it covers every model-facing field (skills, descriptions, examples,
//!   modes) and every security-relevant one (interfaces, schemes, requirements, capabilities, extensions, provider).
//!   Errors: `invalid_card` (not an object, no `name`, `skills` not a list of objects with a non-empty string `id`, a
//!   duplicate skill id, a malformed `capabilities` / `supportedInterfaces` / `securitySchemes`, a top-level
//!   `extended` key), `card_too_large` (over 512 skills per card, 1 MiB canonical or 16 MiB of text),
//!   `extended_card_missing` (the card declares an extended card and none was given) and
//!   `unsupported_agent_protocol` (no `JSONRPC` interface at `protocolVersion` `1.0`).
//! - [`card_diff`] names what changed between two snapshots: skill ids, scheme names and extension URIs added /
//!   removed / changed, and changed flags for everything else. Never a definition or a description.
//! - [`republish`] rewrites an approved snapshot into the card the gateway serves (AG16) and returns the JCS signing
//!   input (A2A §8.4: the card without `signatures`); the JWS itself is added by `cc-identity`.

use crate::json::{self, jcs, utf16_cmp};
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;

/// Most skills in one card (the extended card counts separately).
pub const MAX_SKILLS: usize = 512;
/// Most bytes of canonical JSON (card and extended card together).
pub const MAX_CANONICAL_BYTES: usize = 1024 * 1024;
/// Most bytes of card text accepted at all (the upstream response cap, AG31).
pub const MAX_CARD_TEXT: usize = 16 * 1024 * 1024;
/// The only protocol binding and version the gateway speaks (AG3).
pub const BINDING: &str = "JSONRPC";
pub const PROTOCOL_VERSION: &str = "1.0";
/// CC's A2A extension (AG10).
pub const CC_EXTENSION: &str = "https://contextcompiler.dev/a2a/ext/delegation/v1";
/// The security scheme name of the republished card.
pub const CC_SCHEME: &str = "cc_credential";

const REMOVED: [&str; 3] = ["signatures", "iconUrl", "documentationUrl"];
const INVALID: &str = "invalid_card";
const TOO_LARGE: &str = "card_too_large";
const MAX_SKILL_ID_BYTES: usize = 256;
const MAX_URL_BYTES: usize = 2048;

/// Whether `uri` is in CC's own namespace (`http(s)://contextcompiler.dev/…`, any case), which only the gateway may
/// speak in (AG10).
pub fn is_cc_namespace(uri: &str) -> bool {
    let lower = uri.trim_start().to_ascii_lowercase();
    lower.starts_with("https://contextcompiler.dev/")
        || lower.starts_with("http://contextcompiler.dev/")
}

/// The interface the gateway forwards to: the card's first `JSONRPC` 1.0 entry.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Interface {
    pub url: String,
    pub tenant: Option<String>,
}

/// One canonicalised card (with its extended card), its digest and canonical text.
#[derive(Clone, Debug)]
pub struct CardSnapshot {
    digest: String,
    canonical: String,
    card: Map<String, Value>,
    extended: Option<Map<String, Value>>,
    interface: Interface,
    signed: bool,
}

fn obj_or_absent(o: &Map<String, Value>, key: &str) -> Result<(), &'static str> {
    match o.get(key) {
        None | Some(Value::Object(_)) => Ok(()),
        Some(_) => Err(INVALID),
    }
}

/// One card canonicalised in place: removals, shape checks, skills sorted by id.
fn normalize(v: Value) -> Result<(Map<String, Value>, bool), &'static str> {
    let Value::Object(mut o) = v else {
        return Err(INVALID);
    };
    let signed = matches!(o.get("signatures"), Some(Value::Array(a)) if !a.is_empty());
    for k in REMOVED {
        o.remove(k);
    }
    if !matches!(o.get("name"), Some(Value::String(s)) if !s.is_empty()) {
        return Err(INVALID);
    }
    obj_or_absent(&o, "securitySchemes")?;
    obj_or_absent(&o, "provider")?;
    obj_or_absent(&o, "capabilities")?;
    if let Some(Value::Object(c)) = o.get("capabilities") {
        match c.get("extensions") {
            None => {}
            Some(Value::Array(exts)) => {
                for e in exts {
                    if !matches!(e.get("uri"), Some(Value::String(u)) if !u.is_empty()) {
                        return Err(INVALID);
                    }
                }
            }
            Some(_) => return Err(INVALID),
        }
    }
    match o.get("supportedInterfaces") {
        None => {}
        Some(Value::Array(list)) => {
            if list.iter().any(|i| !i.is_object()) {
                return Err(INVALID);
            }
        }
        Some(_) => return Err(INVALID),
    }
    let Some(Value::Array(skills)) = o.get_mut("skills") else {
        return Err(INVALID);
    };
    if skills.len() > MAX_SKILLS {
        return Err(TOO_LARGE);
    }
    for s in skills.iter() {
        match s.get("id") {
            Some(Value::String(id)) if !id.is_empty() && id.len() <= MAX_SKILL_ID_BYTES => {}
            _ => return Err(INVALID),
        }
    }
    let id = |s: &Value| s.get("id").and_then(Value::as_str).unwrap_or("").to_owned();
    skills.sort_by(|a, b| utf16_cmp(&id(a), &id(b)));
    if skills.windows(2).any(|w| id(&w[0]) == id(&w[1])) {
        return Err(INVALID);
    }
    Ok((o, signed))
}

/// The card's first `JSONRPC` 1.0 interface.
fn interface_of(card: &Map<String, Value>) -> Result<Interface, &'static str> {
    let list = card
        .get("supportedInterfaces")
        .and_then(Value::as_array)
        .ok_or("unsupported_agent_protocol")?;
    let i = list
        .iter()
        .find(|i| {
            i.get("protocolBinding").and_then(Value::as_str) == Some(BINDING)
                && i.get("protocolVersion").and_then(Value::as_str) == Some(PROTOCOL_VERSION)
        })
        .ok_or("unsupported_agent_protocol")?;
    let url = match i.get("url") {
        Some(Value::String(u)) if !u.is_empty() && u.len() <= MAX_URL_BYTES => u.clone(),
        _ => return Err(INVALID),
    };
    let tenant = match i.get("tenant") {
        None | Some(Value::Null) => None,
        Some(Value::String(t)) => Some(t.clone()),
        Some(_) => return Err(INVALID),
    };
    Ok(Interface { url, tenant })
}

fn skill_ids(card: &Map<String, Value>) -> Vec<&str> {
    card.get("skills")
        .and_then(Value::as_array)
        .map(|s| {
            s.iter()
                .filter_map(|x| x.get("id").and_then(Value::as_str))
                .collect()
        })
        .unwrap_or_default()
}

fn caps(card: &Map<String, Value>) -> Option<&Map<String, Value>> {
    card.get("capabilities").and_then(Value::as_object)
}

fn flag(card: &Map<String, Value>, name: &str) -> bool {
    caps(card)
        .and_then(|c| c.get(name))
        .and_then(Value::as_bool)
        == Some(true)
}

fn extensions(card: &Map<String, Value>) -> Vec<&Value> {
    caps(card)
        .and_then(|c| c.get("extensions"))
        .and_then(Value::as_array)
        .map(|a| a.iter().collect())
        .unwrap_or_default()
}

impl CardSnapshot {
    /// From the upstream card and, when it declares one, its extended card (both as fetched).
    pub fn build(card: Value, extended: Option<Value>) -> Result<Self, &'static str> {
        let (card, signed) = normalize(card)?;
        if card.contains_key("extended") {
            return Err(INVALID);
        }
        let interface = interface_of(&card)?;
        let extended = if flag(&card, "extendedAgentCard") {
            match extended {
                None | Some(Value::Null) => return Err("extended_card_missing"),
                Some(e) => Some(normalize(e)?.0),
            }
        } else {
            None
        };
        let mut whole = card.clone();
        if let Some(e) = &extended {
            whole.insert("extended".into(), Value::Object(e.clone()));
        }
        let canonical = jcs(&Value::Object(whole));
        if canonical.len() > MAX_CANONICAL_BYTES {
            return Err(TOO_LARGE);
        }
        Ok(CardSnapshot {
            digest: json::sha256_hex(canonical.as_bytes()),
            canonical,
            card,
            extended,
            interface,
            signed,
        })
    }

    /// From card text (and extended card text) as fetched; text that is not JSON or repeats a key is
    /// `invalid_card`.
    pub fn from_text(card: &str, extended: Option<&str>) -> Result<Self, &'static str> {
        if card.len() > MAX_CARD_TEXT || extended.is_some_and(|e| e.len() > MAX_CARD_TEXT) {
            return Err(TOO_LARGE);
        }
        let card = json::parse_strict(card).ok_or(INVALID)?;
        let extended = match extended {
            None => None,
            Some(t) => Some(json::parse_strict(t).ok_or(INVALID)?),
        };
        Self::build(card, extended)
    }

    /// From a stored canonical snapshot (the card with the extended card under `"extended"`), checked again.
    pub fn from_canonical(v: Value) -> Result<Self, &'static str> {
        let Value::Object(mut o) = v else {
            return Err(INVALID);
        };
        let extended = o.remove("extended");
        Self::build(Value::Object(o), extended)
    }

    /// From a stored canonical snapshot's text.
    pub fn from_canonical_text(text: &str) -> Result<Self, &'static str> {
        if text.len() > MAX_CARD_TEXT {
            return Err(TOO_LARGE);
        }
        Self::from_canonical(json::parse_strict(text).ok_or(INVALID)?)
    }

    pub fn digest(&self) -> &str {
        &self.digest
    }
    /// The canonical JSON text the digest covers.
    pub fn canonical(&self) -> &str {
        &self.canonical
    }
    pub fn interface(&self) -> &Interface {
        &self.interface
    }
    /// Whether the fetched card carried signatures (not verified in this slice; recorded for the reviewer).
    pub fn signed(&self) -> bool {
        self.signed
    }
    pub fn has_extended(&self) -> bool {
        self.extended.is_some()
    }
    /// The card's skill ids, sorted.
    pub fn skills(&self) -> Vec<&str> {
        skill_ids(&self.card)
    }
    /// The extended card's skill ids, sorted (empty without one).
    pub fn extended_skills(&self) -> Vec<&str> {
        self.extended.as_ref().map(skill_ids).unwrap_or_default()
    }
    /// The URIs of the card's declared extensions.
    pub fn extension_uris(&self) -> Vec<&str> {
        extensions(&self.card)
            .into_iter()
            .filter_map(|e| e.get("uri").and_then(Value::as_str))
            .collect()
    }
    pub fn push_notifications(&self) -> bool {
        flag(&self.card, "pushNotifications")
    }
    pub fn streaming(&self) -> bool {
        flag(&self.card, "streaming")
    }

    /// The `card_snapshot` op's answer (no card body beyond the canonical text the host stores).
    pub fn to_answer(&self) -> Value {
        json!({
            "ok": true,
            "digest": self.digest,
            "canonical": self.canonical,
            "skills": self.skills(),
            "extended_skills": self.extended_skills(),
            "extended": self.has_extended(),
            "interface": {"url": self.interface.url, "tenant": self.interface.tenant},
            "extensions": self.extension_uris(),
            "push_notifications": self.push_notifications(),
            "streaming": self.streaming(),
            "signed": self.signed,
        })
    }
}

// ---- diff -------------------------------------------------------------------------------------------------------

/// Added / removed / changed keys between two keyed maps, each list sorted.
fn keyed_diff(old: &BTreeMap<String, &Value>, new: &BTreeMap<String, &Value>) -> Value {
    let added: Vec<&String> = new.keys().filter(|k| !old.contains_key(*k)).collect();
    let removed: Vec<&String> = old.keys().filter(|k| !new.contains_key(*k)).collect();
    let changed: Vec<&String> = new
        .iter()
        .filter(|(k, v)| old.get(*k).is_some_and(|o| o != *v))
        .map(|(k, _)| k)
        .collect();
    json!({"added": added, "removed": removed, "changed": changed})
}

fn skills_by_id(card: Option<&Map<String, Value>>) -> BTreeMap<String, &Value> {
    card.and_then(|c| c.get("skills"))
        .and_then(Value::as_array)
        .map(|a| {
            a.iter()
                .filter_map(|s| Some((s.get("id")?.as_str()?.to_owned(), s)))
                .collect()
        })
        .unwrap_or_default()
}

fn schemes_by_name(card: Option<&Map<String, Value>>) -> BTreeMap<String, &Value> {
    card.and_then(|c| c.get("securitySchemes"))
        .and_then(Value::as_object)
        .map(|m| m.iter().map(|(k, v)| (k.clone(), v)).collect())
        .unwrap_or_default()
}

fn extensions_by_uri(card: Option<&Map<String, Value>>) -> BTreeMap<String, &Value> {
    card.map(extensions)
        .unwrap_or_default()
        .into_iter()
        .filter_map(|e| Some((e.get("uri")?.as_str()?.to_owned(), e)))
        .collect()
}

/// `capabilities` without `extensions` (those are diffed by URI).
fn caps_rest(card: Option<&Map<String, Value>>) -> Option<Map<String, Value>> {
    card.and_then(caps).map(|c| {
        let mut c = c.clone();
        c.remove("extensions");
        c
    })
}

const NAMED_FIELDS: [&str; 10] = [
    "name",
    "description",
    "version",
    "provider",
    "supportedInterfaces",
    "securitySchemes",
    "securityRequirements",
    "capabilities",
    "skills",
    "defaultInputModes",
];

/// What changed from `old` (none: the first observation) to `new` (AG15), by skill id, scheme name and extension URI
/// plus changed flags. Never a definition, description or URL.
pub fn card_diff(old: Option<&CardSnapshot>, new: &CardSnapshot) -> Value {
    let oc = old.map(|o| &o.card);
    let nc = Some(&new.card);
    let field = |k: &str| oc.and_then(|c| c.get(k)) != nc.and_then(|c| c.get(k));
    let other_changed = {
        let keys: std::collections::BTreeSet<&String> = oc
            .map(|c| c.keys().collect::<Vec<_>>())
            .unwrap_or_default()
            .into_iter()
            .chain(new.card.keys())
            .filter(|k| !NAMED_FIELDS.contains(&k.as_str()) && k.as_str() != "defaultOutputModes")
            .collect();
        keys.into_iter().any(|k| field(k))
    };
    let oe = old.and_then(|o| o.extended.as_ref());
    let ne = new.extended.as_ref();
    json!({
        "changed": old.map(|o| o.digest != new.digest).unwrap_or(true),
        "skills": keyed_diff(&skills_by_id(oc), &skills_by_id(nc)),
        "extended_skills": keyed_diff(&skills_by_id(oe), &skills_by_id(ne)),
        "extended_changed": oe != ne,
        "interfaces_changed": field("supportedInterfaces"),
        "endpoint_changed": old.map(|o| o.interface != new.interface).unwrap_or(true),
        "security_schemes": keyed_diff(&schemes_by_name(oc), &schemes_by_name(nc)),
        "security_requirements_changed": field("securityRequirements"),
        "capabilities_changed": caps_rest(oc) != caps_rest(nc),
        "extensions": keyed_diff(&extensions_by_uri(oc), &extensions_by_uri(nc)),
        "provider_changed": field("provider"),
        "name_changed": field("name"),
        "description_changed": field("description"),
        "version_changed": field("version"),
        "modes_changed": field("defaultInputModes") || field("defaultOutputModes"),
        "other_changed": other_changed,
    })
}

// ---- republish --------------------------------------------------------------------------------------------------

/// The gateway's own URL for an agent (`CC_A2A_PUBLIC_URL/a2a/<ws>/<agent>` or the request's base URL): absolute
/// `https://` or `http://`, a host, no userinfo, query or fragment, printable ASCII, ≤ 2,048 bytes.
pub fn gateway_url_valid(url: &str) -> bool {
    let rest = match url
        .strip_prefix("https://")
        .or_else(|| url.strip_prefix("http://"))
    {
        Some(r) => r,
        None => return false,
    };
    let authority = rest.split('/').next().unwrap_or("");
    url.len() <= MAX_URL_BYTES
        && !authority.is_empty()
        && !authority.contains('@')
        && url.bytes().all(|b| (0x21..0x7f).contains(&b) && b != b'\\')
        && !url.contains(['?', '#'])
}

/// What the republished card says (AG16).
#[derive(Clone, Copy, Debug)]
pub struct Republish<'a> {
    /// The gateway URL the single interface points at.
    pub gateway_url: &'a str,
    /// Whether the push relay is enabled (AG24); the card offers push only when the upstream does too.
    pub push_enabled: bool,
    /// Whether the agent has delegation on: CC's extension is declared.
    pub delegation: bool,
    /// Republish the extended card (for `GetExtendedAgentCard`) instead of the public one.
    pub extended: bool,
}

/// The approved card rewritten for the gateway (AG16) and its JCS signing input (the card without `signatures`, A2A
/// §8.4). One `JSONRPC` 1.0 interface at the gateway URL (no tenant); one HTTP bearer scheme, "AgentQila
/// credential", required; push = upstream's ∧ the relay; extensions = the approved upstream ones (none in CC's
/// namespace) plus CC's when delegation is on. Skills keep their content but lose per-skill `securityRequirements`,
/// which name upstream schemes the republished card no longer has. Errors: `invalid_gateway_url`,
/// `no_extended_card`.
pub fn republish(
    snap: &CardSnapshot,
    opts: &Republish<'_>,
) -> Result<(Value, String), &'static str> {
    if !gateway_url_valid(opts.gateway_url) {
        return Err("invalid_gateway_url");
    }
    let mut card = if opts.extended {
        snap.extended.clone().ok_or("no_extended_card")?
    } else {
        snap.card.clone()
    };
    card.remove("signatures");
    card.insert(
        "supportedInterfaces".into(),
        json!([{"url": opts.gateway_url, "protocolBinding": BINDING, "protocolVersion": PROTOCOL_VERSION}]),
    );
    card.insert(
        "securitySchemes".into(),
        json!({CC_SCHEME: {"httpAuthSecurityScheme": {"scheme": "Bearer",
                                                       "description": "AgentQila credential"}}}),
    );
    card.insert(
        "securityRequirements".into(),
        json!([{"schemes": {CC_SCHEME: {"list": []}}}]),
    );
    let mut caps = card
        .get("capabilities")
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_default();
    let push =
        caps.get("pushNotifications").and_then(Value::as_bool) == Some(true) && opts.push_enabled;
    caps.insert("pushNotifications".into(), Value::Bool(push));
    let mut exts: Vec<Value> = caps
        .get("extensions")
        .and_then(Value::as_array)
        .map(|a| {
            a.iter()
                .filter(|e| {
                    !e.get("uri")
                        .and_then(Value::as_str)
                        .is_some_and(is_cc_namespace)
                })
                .cloned()
                .collect()
        })
        .unwrap_or_default();
    if opts.delegation {
        exts.push(json!({"uri": CC_EXTENSION,
                         "description": "AgentQila delegation: the task's ticket, id and chain depth",
                         "required": false}));
    }
    if exts.is_empty() {
        caps.remove("extensions");
    } else {
        caps.insert("extensions".into(), Value::Array(exts));
    }
    card.insert("capabilities".into(), Value::Object(caps));
    if let Some(Value::Array(skills)) = card.get_mut("skills") {
        for s in skills.iter_mut() {
            if let Value::Object(o) = s {
                o.remove("securityRequirements");
            }
        }
    }
    let card = Value::Object(card);
    let signing_input = jcs(&card);
    Ok((card, signing_input))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn card() -> Value {
        json!({
            "name": "Planner", "description": "Plans", "version": "1.0.0",
            "supportedInterfaces": [
                {"url": "https://grpc.example.com", "protocolBinding": "GRPC", "protocolVersion": "1.0"},
                {"url": "https://a.example.com/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}],
            "capabilities": {"streaming": true, "pushNotifications": true},
            "defaultInputModes": ["text/plain"], "defaultOutputModes": ["text/plain"],
            "skills": [{"id": "b", "name": "B", "description": "b"}, {"id": "a", "name": "A", "description": "a"}],
            "signatures": [{"protected": "x", "signature": "y"}],
            "iconUrl": "https://a.example.com/i.png"
        })
    }

    #[test]
    fn snapshot_sorts_skills_and_drops_signatures() {
        let s = CardSnapshot::build(card(), None).unwrap();
        assert_eq!(s.skills(), vec!["a", "b"]);
        assert!(s.signed());
        assert!(!s.canonical().contains("signatures"));
        assert!(!s.canonical().contains("iconUrl"));
        assert_eq!(s.interface().url, "https://a.example.com/a2a");
        let again = CardSnapshot::from_canonical_text(s.canonical()).unwrap();
        assert_eq!(again.digest(), s.digest());
    }

    #[test]
    fn republished_card_points_at_the_gateway() {
        let s = CardSnapshot::build(card(), None).unwrap();
        let (c, input) = republish(
            &s,
            &Republish {
                gateway_url: "https://cc.example.com/a2a/ws/planner",
                push_enabled: false,
                delegation: true,
                extended: false,
            },
        )
        .unwrap();
        assert_eq!(
            c["supportedInterfaces"][0]["url"],
            "https://cc.example.com/a2a/ws/planner"
        );
        assert_eq!(c["capabilities"]["pushNotifications"], false);
        assert_eq!(c["capabilities"]["extensions"][0]["uri"], CC_EXTENSION);
        assert_eq!(input, jcs(&c));
    }

    #[test]
    fn canonical_over_one_mib_is_too_large() {
        let mut c = card();
        c["skills"][0]["description"] = Value::String("x".repeat(MAX_CANONICAL_BYTES));
        assert_eq!(CardSnapshot::build(c, None).unwrap_err(), "card_too_large");
    }

    #[test]
    fn hostile_cards_never_panic() {
        for v in [
            json!(null),
            json!([]),
            json!({"name": 1}),
            json!({"name": "x", "skills": [1]}),
            json!({"name": "x", "skills": [], "capabilities": {"extensions": [{"uri": 3}]}}),
            json!({"name": "x", "skills": [], "supportedInterfaces": [1]}),
        ] {
            assert!(CardSnapshot::build(v, None).is_err());
        }
    }
}
