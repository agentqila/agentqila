#![deny(missing_docs)]
//! Who is on the other end of a request — provider and client — and which
//! AgentQila rules apply to that pair. Built-in defaults per pair, with
//! per-rule overrides from `cc.config.json` (`"policies"`).

pub mod admin_flow;
pub mod auto_cache;
pub mod capabilities;
pub mod clients;
pub mod feature_control;
pub mod features;
pub mod onboarding;
pub mod ownership;
pub mod org_tree;
pub mod providers;
pub mod sample_org;
pub mod scope_prefs;
pub mod scope_ladders;
pub mod split_workspaces;
pub mod system_map;
pub mod upstreams;
pub mod view_scopes;

use serde::{Serialize, Serializer};
use std::collections::BTreeMap;

/// The API a request is sent to.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Provider {
    /// Anthropic Messages API.
    Anthropic,
    /// OpenAI Chat Completions or Responses API.
    OpenAi,
    /// Anything else.
    Generic,
}

/// The program sending the request.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Client {
    /// Anthropic's Claude Code CLI.
    ClaudeCode,
    /// OpenAI Codex CLI.
    Codex,
    /// Cursor editor.
    Cursor,
    /// An official SDK used by an application.
    Sdk,
    /// Not recognised.
    Unknown,
}

impl Provider {
    /// The registry family this wire dialect reads (`None` for [`Provider::Generic`]); the price table, the usage
    /// reader and the error shape come from that family's row in [`providers::FAMILIES`].
    pub fn family_name(&self) -> Option<&'static str> {
        match self { Provider::Anthropic => Some("anthropic"), Provider::OpenAi => Some("openai_chat"), Provider::Generic => None }
    }

    /// Stable lowercase name used in config keys and span metadata.
    pub fn as_str(&self) -> &'static str {
        match self { Provider::Anthropic => "anthropic", Provider::OpenAi => "openai", Provider::Generic => "generic" }
    }
}

impl Client {
    /// Stable lowercase name used in config keys and span metadata.
    pub fn as_str(&self) -> &'static str {
        match self {
            Client::ClaudeCode => "claude_code", Client::Codex => "codex", Client::Cursor => "cursor",
            Client::Sdk => "sdk", Client::Unknown => "unknown",
        }
    }
}

impl Serialize for Provider {
    fn serialize<S: Serializer>(&self, s: S) -> Result<S::Ok, S::Error> { s.serialize_str(self.as_str()) }
}
impl Serialize for Client {
    fn serialize<S: Serializer>(&self, s: S) -> Result<S::Ok, S::Error> { s.serialize_str(self.as_str()) }
}

/// What detection looks at: the request path, its headers, and the start of the system prompt.
pub struct RequestMeta<'a> {
    /// Request path, may include a query string.
    pub path: &'a str,
    /// Header (name, value) pairs; names are matched case-insensitively.
    pub headers: &'a [(&'a str, &'a str)],
    /// First few hundred characters of the system prompt, or "".
    pub system_prefix: &'a str,
}

fn header<'a>(meta: &'a RequestMeta, name: &str) -> Option<&'a str> {
    meta.headers.iter().find(|(k, _)| k.eq_ignore_ascii_case(name)).map(|(_, v)| *v)
}

/// Detect provider and client. Never fails: unknown inputs give `Generic` / `Unknown`.
pub fn detect(meta: &RequestMeta) -> (Provider, Client) {
    let path = meta.path.split('?').next().unwrap_or("").trim_end_matches('/');
    let provider = if path.ends_with("/v1/messages") && header(meta, "anthropic-version").is_some() {
        Provider::Anthropic
    } else if path.ends_with("/v1/chat/completions") || path.ends_with("/v1/responses") {
        Provider::OpenAi
    } else {
        Provider::Generic
    };
    let ua = header(meta, "user-agent").unwrap_or("").to_ascii_lowercase();
    let client = if ua.contains("claude-cli") || ua.contains("claude-code")
        || meta.system_prefix.trim_start().starts_with("You are Claude Code")
    {
        Client::ClaudeCode
    } else if ua.contains("codex") {
        Client::Codex
    } else if ua.contains("cursor") {
        Client::Cursor
    } else if ["anthropic-python", "anthropic-typescript", "openai-python", "openai/"].iter().any(|s| ua.contains(s)) {
        Client::Sdk
    } else {
        Client::Unknown
    };
    (provider, client)
}

/// Every rule id, in the spec's order.
pub const RULES: &[&str] = &[
    "cache_pricing", "history_byte_stable", "reminder_extraction", "compact_advice", "handoff_tracking", "ask_first",
    "auto_cache", "model_routing", "pii_redaction", "secrets_block",
];

/// The rules in force for one provider and client.
#[derive(Debug, Clone, Serialize)]
pub struct Policy {
    /// Detected provider.
    pub provider: Provider,
    /// Detected client.
    pub client: Client,
    /// Rule id → on/off.
    pub rules: BTreeMap<String, bool>,
    /// Price table to use: "anthropic", "openai" or none.
    pub pricing: Option<&'static str>,
    /// Auto cache mode: "advisory" (plan and report, request unchanged), "apply" (add the breakpoints) or "off".
    /// `rules["auto_cache"]` is true unless it is "off".
    pub auto_cache_mode: &'static str,
}

/// Auto cache modes, in a policy's `"auto_cache"` value (`true` means advisory, `false` off).
pub const AUTO_CACHE_MODES: &[&str] = &["advisory", "apply", "off"];

fn auto_cache_mode(v: &str) -> Option<&'static str> {
    AUTO_CACHE_MODES.iter().copied().find(|m| *m == v)
}

impl Policy {
    /// Whether a rule is on (unknown ids are off).
    pub fn on(&self, rule: &str) -> bool { self.rules.get(rule).copied().unwrap_or(false) }
}

fn defaults(provider: Provider, client: Client) -> BTreeMap<String, bool> {
    let cc = client == Client::ClaudeCode && provider == Provider::Anthropic;
    let known = provider != Provider::Generic;
    [
        ("cache_pricing", known),
        ("history_byte_stable", true),
        ("reminder_extraction", cc),
        ("compact_advice", cc),
        ("handoff_tracking", known),
        ("ask_first", known),
        // Only Anthropic needs explicit cache_control markers; OpenAI caches
        // automatically and unknown providers may not cache at all. Claude Code
        // places its own markers, so the proxy never adds any to its requests.
        ("auto_cache", provider == Provider::Anthropic && client != Client::ClaudeCode),
        // Prompt caches are per model, so switching models on Anthropic throws
        // the cache away. Switch only: no routing logic exists yet.
        ("model_routing", provider != Provider::Anthropic),
        // Claude Code works on the user's own files: masking emails and IPs before
        // Anthropic sees them makes Claude write the placeholders back into code.
        ("pii_redaction", !cc),
        // Blocking replaces a whole tool result; for Claude Code (any provider) a
        // secret-looking string is warned on and forwarded unchanged instead.
        ("secrets_block", client != Client::ClaudeCode),
    ]
    .into_iter()
    .map(|(k, v)| (k.to_string(), v))
    .collect()
}

const PROVIDERS: &[&str] = &["anthropic", "openai", "generic"];
const CLIENTS: &[&str] = &["claude_code", "codex", "cursor", "sdk", "unknown", "*"];

/// Built-in rules for the pair, with overrides applied (`<provider>+*` first,
/// then the exact pair). Returns warnings for unknown keys, rules or values;
/// every problem anywhere in the overrides is reported exactly once.
pub fn resolve(provider: Provider, client: Client, overrides: &serde_json::Value) -> (Policy, Vec<String>) {
    let mut rules = defaults(provider, client);
    // Auto cache is advisory wherever it is on by default; applying it is an explicit choice per pair.
    let mut mode: &'static str = if rules.get("auto_cache").copied().unwrap_or(false) { "advisory" } else { "off" };
    let mut warnings = Vec::new();
    let wildcard = format!("{}+*", provider.as_str());
    let exact = format!("{}+{}", provider.as_str(), client.as_str());
    match overrides {
        serde_json::Value::Null => {}
        serde_json::Value::Object(obj) => {
            // Validate every key and rule once; collect the valid values for our pair.
            let mut wild_set: Vec<(&String, bool, Option<&'static str>)> = Vec::new();
            let mut exact_set: Vec<(&String, bool, Option<&'static str>)> = Vec::new();
            for (key, set) in obj {
                let ok = key.split_once('+').is_some_and(|(p, c)| PROVIDERS.contains(&p) && CLIENTS.contains(&c));
                if !ok {
                    warnings.push(format!("unknown policy key '{key}'; ignored"));
                    continue;
                }
                let serde_json::Value::Object(set) = set else {
                    warnings.push(format!("policy '{key}' must be an object; ignored"));
                    continue;
                };
                for (rule, value) in set {
                    if !RULES.contains(&rule.as_str()) {
                        warnings.push(format!("unknown rule '{rule}' in '{key}'; ignored"));
                    } else if rule == "auto_cache" && value.is_string() {
                        match auto_cache_mode(value.as_str().unwrap_or("")) {
                            Some(m) => {
                                if *key == wildcard { wild_set.push((rule, m != "off", Some(m))); }
                                else if *key == exact { exact_set.push((rule, m != "off", Some(m))); }
                            }
                            None => warnings.push(format!(
                                "rule 'auto_cache' in '{key}' must be \"advisory\", \"apply\", \"off\", true or false; ignored")),
                        }
                    } else if let Some(b) = value.as_bool() {
                        if *key == wildcard { wild_set.push((rule, b, None)); }
                        else if *key == exact { exact_set.push((rule, b, None)); }
                    } else {
                        warnings.push(format!("rule '{rule}' in '{key}' must be true or false; ignored"));
                    }
                }
            }
            for (rule, b, m) in wild_set.into_iter().chain(exact_set) {
                rules.insert(rule.clone(), b);
                if rule == "auto_cache" {
                    mode = m.unwrap_or(if b { "advisory" } else { "off" });
                }
            }
        }
        _ => warnings.push("policies must be an object; ignored".to_string()),
    }
    let pricing = provider
        .family_name()
        .and_then(providers::family_info)
        .map(|f| f.pricing_key)
    .filter(|_| rules.get("cache_pricing").copied().unwrap_or(false));
    (Policy { provider, client, rules, pricing, auto_cache_mode: mode }, warnings)
}

/// Detect and resolve one request and describe it as JSON: provider, client,
/// model, rules, pricing and warnings. `overrides_json` is the raw `"policies"`
/// value from cc.config.json (`"null"` or blank when absent); invalid JSON
/// becomes a warning, never an error.
pub fn resolve_request(model: &str, meta: &RequestMeta, overrides_json: &str) -> serde_json::Value {
    let mut warnings = Vec::new();
    let overrides = if overrides_json.trim().is_empty() {
        serde_json::Value::Null
    } else {
        match serde_json::from_str::<serde_json::Value>(overrides_json) {
            Ok(v) => v,
            Err(e) => {
                warnings.push(format!("policies is not valid JSON ({e}); ignored"));
                serde_json::Value::Null
            }
        }
    };
    let (provider, client) = detect(meta);
    let (policy, w) = resolve(provider, client, &overrides);
    warnings.extend(w);
    serde_json::json!({
        "provider": policy.provider,
        "client": policy.client,
        "model": model,
        "rules": policy.rules,
        "modes": {"auto_cache": policy.auto_cache_mode},
        "pricing": policy.pricing,
        "warnings": warnings,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn meta<'a>(path: &'a str, headers: &'a [(&'a str, &'a str)], sys: &'a str) -> RequestMeta<'a> {
        RequestMeta { path, headers, system_prefix: sys }
    }

    #[test]
    fn detects_claude_code_on_anthropic() {
        let h = [("anthropic-version", "2023-06-01"), ("User-Agent", "claude-cli/2.1.291 (external, cli)")];
        assert_eq!(detect(&meta("/v1/messages?beta=true", &h, "")), (Provider::Anthropic, Client::ClaudeCode));
    }

    #[test]
    fn claude_code_fallback_from_system_prompt() {
        let h = [("anthropic-version", "2023-06-01")];
        let sys = "You are Claude Code, Anthropic's official CLI for Claude.";
        assert_eq!(detect(&meta("/v1/messages", &h, sys)).1, Client::ClaudeCode);
    }

    #[test]
    fn detects_sdk_and_openai_and_generic() {
        let h = [("anthropic-version", "2023-06-01"), ("user-agent", "anthropic-python/1.2.0")];
        assert_eq!(detect(&meta("/v1/messages", &h, "")), (Provider::Anthropic, Client::Sdk));
        let h = [("User-Agent", "OpenAI/Python 2.1.0")];
        assert_eq!(detect(&meta("/v1/chat/completions", &h, "")), (Provider::OpenAi, Client::Sdk));
        assert_eq!(detect(&meta("/v1/responses", &[], "")).0, Provider::OpenAi);
        assert_eq!(detect(&meta("/v1/messages", &[], "")), (Provider::Generic, Client::Unknown)); // no anthropic-version
        assert_eq!(detect(&meta("/api/generate", &[("User-Agent", "codex_cli_rs/0.40")], "")), (Provider::Generic, Client::Codex));
        assert_eq!(detect(&meta("/x", &[("User-Agent", "Cursor/1.7")], "")).1, Client::Cursor);
    }

    #[test]
    fn default_rules_match_the_spec_table() {
        let (p, w) = resolve(Provider::Anthropic, Client::ClaudeCode, &json!(null));
        assert!(w.is_empty());
        // Claude Code is the user's own agent: model_routing is off, and its traffic is not masked
        // (pii_redaction) and secrets in it are warned on rather than blocked (secrets_block).
        let off = ["auto_cache", "model_routing", "pii_redaction", "secrets_block"];
        for r in RULES.iter().filter(|r| !off.contains(*r)) { assert!(p.on(r), "{r} should be on for anthropic+claude_code"); }
        for r in off { assert!(!p.on(r), "{r} should be off for anthropic+claude_code"); }
        assert_eq!(p.pricing, Some("anthropic"));
        let (p, _) = resolve(Provider::Anthropic, Client::Sdk, &json!(null));
        assert!(!p.on("reminder_extraction") && !p.on("compact_advice") && p.on("handoff_tracking"));
        let (p, _) = resolve(Provider::OpenAi, Client::Unknown, &json!(null));
        assert_eq!(p.pricing, Some("openai"));
        assert!(p.on("ask_first") && !p.on("reminder_extraction"));
        let (p, _) = resolve(Provider::Generic, Client::Unknown, &json!(null));
        assert_eq!(p.pricing, None);
        assert!(p.on("history_byte_stable") && !p.on("handoff_tracking") && !p.on("ask_first"));
    }

    #[test]
    fn overrides_exact_pair_beats_wildcard_and_unknowns_warn() {
        let o = json!({
            "anthropic+*": {"compact_advice": false, "ask_first": false},
            "anthropic+claude_code": {"compact_advice": true},
            "anthropic+robot": {"ask_first": false},
            "openai+*": {"no_such_rule": true}
        });
        let (p, w) = resolve(Provider::Anthropic, Client::ClaudeCode, &o);
        assert!(p.on("compact_advice"));   // exact pair wins
        assert!(!p.on("ask_first"));        // wildcard applied
        assert_eq!(w.len(), 2, "{w:?}");    // unknown client "robot", unknown rule
        assert!(w.iter().any(|m| m.contains("robot")) && w.iter().any(|m| m.contains("no_such_rule")));
    }

    #[test]
    fn non_object_overrides_are_ignored_with_a_warning() {
        let (p, w) = resolve(Provider::Anthropic, Client::ClaudeCode, &json!(["x"]));
        assert!(p.on("compact_advice") && w.len() == 1);
        let (_, w) = resolve(Provider::Anthropic, Client::ClaudeCode, &json!({"anthropic+*": {"ask_first": "no"}}));
        assert_eq!(w.len(), 1); // non-bool value
    }

    #[test]
    fn auto_cache_and_model_routing_defaults() {
        let (p, _) = resolve(Provider::Anthropic, Client::ClaudeCode, &json!(null));
        assert!(!p.on("auto_cache") && !p.on("model_routing")); // Claude Code sets its own cache_control
        let (p, _) = resolve(Provider::Anthropic, Client::Sdk, &json!(null));
        assert!(p.on("auto_cache") && !p.on("model_routing"));
        let (p, _) = resolve(Provider::OpenAi, Client::Unknown, &json!(null));
        assert!(!p.on("auto_cache") && p.on("model_routing"));
        let (p, _) = resolve(Provider::Generic, Client::Unknown, &json!(null));
        assert!(!p.on("auto_cache") && p.on("model_routing"));
        let (p, w) = resolve(Provider::Anthropic, Client::Sdk, &json!({"anthropic+*": {"auto_cache": false}}));
        assert!(w.is_empty() && !p.on("auto_cache"));
    }

    #[test]
    fn auto_cache_is_advisory_by_default_and_apply_is_opt_in() {
        let (p, w) = resolve(Provider::Anthropic, Client::Sdk, &json!(null));
        assert!(w.is_empty() && p.on("auto_cache") && p.auto_cache_mode == "advisory");
        let (p, _) = resolve(Provider::Anthropic, Client::ClaudeCode, &json!(null));
        assert!(!p.on("auto_cache") && p.auto_cache_mode == "off");
        let o = json!({"anthropic+*": {"auto_cache": "off"}, "anthropic+sdk": {"auto_cache": "apply"}});
        let (p, w) = resolve(Provider::Anthropic, Client::Sdk, &o);
        assert!(w.is_empty() && p.on("auto_cache") && p.auto_cache_mode == "apply");
        let (p, _) = resolve(Provider::Anthropic, Client::Cursor, &o);
        assert!(!p.on("auto_cache") && p.auto_cache_mode == "off");
        let (p, _) = resolve(Provider::Anthropic, Client::Sdk, &json!({"anthropic+sdk": {"auto_cache": true}}));
        assert_eq!(p.auto_cache_mode, "advisory");
        let (p, w) = resolve(Provider::Anthropic, Client::Sdk, &json!({"anthropic+sdk": {"auto_cache": "always"}}));
        assert!(w.len() == 1 && w[0].contains("advisory") && p.auto_cache_mode == "advisory");
        let (_, w) = resolve(Provider::Anthropic, Client::Sdk, &json!({"anthropic+sdk": {"ask_first": "apply"}}));
        assert_eq!(w.len(), 1); // only auto_cache takes a mode
        let h = [("anthropic-version", "2023-06-01"), ("user-agent", "anthropic-python/1.0")];
        let v = resolve_request("m", &meta("/v1/messages", &h, ""), r#"{"anthropic+sdk": {"auto_cache": "apply"}}"#);
        assert_eq!(v["modes"]["auto_cache"], "apply");
    }

    #[test]
    fn pii_redaction_and_secrets_block_defaults() {
        let (p, _) = resolve(Provider::Anthropic, Client::ClaudeCode, &json!(null));
        assert!(!p.on("pii_redaction") && !p.on("secrets_block"));
        for (prov, client) in [
            (Provider::OpenAi, Client::Unknown), (Provider::OpenAi, Client::Sdk), (Provider::Generic, Client::Unknown),
            (Provider::Anthropic, Client::Sdk), (Provider::Anthropic, Client::Unknown), (Provider::Anthropic, Client::Cursor),
        ] {
            let (p, _) = resolve(prov, client, &json!(null));
            assert!(p.on("pii_redaction") && p.on("secrets_block"), "{prov:?}+{client:?}");
        }
        // Claude Code on any provider: secrets are warned on; PII masking only lifted on Anthropic.
        for prov in [Provider::OpenAi, Provider::Generic] {
            let (p, _) = resolve(prov, Client::ClaudeCode, &json!(null));
            assert!(!p.on("secrets_block") && p.on("pii_redaction"), "{prov:?}+claude_code");
        }
    }

    #[test]
    fn pii_redaction_and_secrets_block_overrides() {
        let o = json!({"anthropic+claude_code": {"pii_redaction": true, "secrets_block": true}});
        let (p, w) = resolve(Provider::Anthropic, Client::ClaudeCode, &o);
        assert!(w.is_empty() && p.on("pii_redaction") && p.on("secrets_block"));
        let o = json!({"openai+*": {"pii_redaction": false, "secrets_block": false}});
        let (p, w) = resolve(Provider::OpenAi, Client::Sdk, &o);
        assert!(w.is_empty() && !p.on("pii_redaction") && !p.on("secrets_block"));
    }

    #[test]
    fn resolve_request_json_shape() {
        let h = [("anthropic-version", "2023-06-01"), ("user-agent", "claude-cli/2.1.291")];
        let v = resolve_request("claude-opus-5-5", &meta("/v1/messages?beta=true", &h, ""), "null");
        assert_eq!(v["provider"], "anthropic");
        assert_eq!(v["client"], "claude_code");
        assert_eq!(v["model"], "claude-opus-5-5");
        assert_eq!(v["rules"]["auto_cache"], false);
        assert_eq!(v["rules"]["model_routing"], false);
        assert_eq!(v["rules"]["pii_redaction"], false);
        assert_eq!(v["rules"]["secrets_block"], false);
        assert_eq!(v["pricing"], "anthropic");
        assert!(v["warnings"].as_array().unwrap().is_empty());
        let v = resolve_request("m", &meta("/v1/messages", &h, ""), "{not json");
        assert_eq!(v["warnings"].as_array().unwrap().len(), 1);
        assert_eq!(v["rules"]["ask_first"], true);
        let v = resolve_request("m", &meta("/v1/messages", &h, ""), "  ");
        assert!(v["warnings"].as_array().unwrap().is_empty());
    }
}
