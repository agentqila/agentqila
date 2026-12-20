use super::*;
use crate::clients;

const TWO: &str = r#"{"upstreams": [
  {"id": "anthropic", "base": "https://api.anthropic.com", "family": "anthropic", "default_for": ["anthropic"]},
  {"id": "openai", "base": "https://api.openai.com", "family": "openai_responses", "default_for": ["openai_responses", "openai_chat"]},
  {"id": "chatgpt", "base": "https://chatgpt.com/backend-api/codex", "family": "openai_responses", "enabled": false}
]}"#;

fn table(text: &str) -> Table {
    Table::parse(text, false).expect("accepted")
}

fn codes(text: &str, sandbox: bool) -> Vec<&'static str> {
    match Table::parse(text, sandbox) {
        Ok(_) => vec![],
        Err(a) => a.issues.iter().map(|i| i.code).collect(),
    }
}

fn route(t: &Table, path: &str, ua: &str) -> Route {
    t.route(path, ua, &clients::Table::builtin())
}

#[test]
fn path_family_is_from_the_path_only() {
    assert_eq!(path_family("/v1/messages"), Some("anthropic"));
    assert_eq!(path_family("/v1/messages/count_tokens?beta=true"), Some("anthropic"));
    assert_eq!(path_family("/v1/complete"), Some("anthropic"));
    assert_eq!(path_family("/v1/responses"), Some("openai_responses"));
    assert_eq!(path_family("/v1/responses/resp_1/input_items"), Some("openai_responses"));
    assert_eq!(path_family("/v1/conversations/c_1"), Some("openai_responses"));
    assert_eq!(path_family("/v1/chat/completions"), Some("openai_chat"));
    assert_eq!(path_family("/v1/embeddings"), Some("openai_chat"));
    assert_eq!(path_family("/v1/models"), None);
    assert_eq!(path_family("/v1/files/file_1"), None);
    // an absolute-URI request line names no family of its own: only its path counts, a host is never read
    assert_eq!(path_family("http://api.openai.com/v1/messages"), Some("anthropic"));
}

#[test]
fn the_plan_table_loads_and_routes_each_family_to_its_default() {
    let t = table(TWO);
    let r = route(&t, "/v1/messages", "claude-cli/2.0.1 (external, cli)");
    assert_eq!((r.upstream.as_deref(), r.family, r.client.as_str(), r.refusal), (Some("anthropic"), Some("anthropic"), "claude_code", None));
    let r = route(&t, "/v1/responses", "codex_cli_rs/0.50.0");
    assert_eq!((r.upstream.as_deref(), r.family, r.client.as_str(), r.refusal), (Some("openai"), Some("openai_responses"), "codex", None));
    let r = route(&t, "/v1/chat/completions", "python-httpx/0.27");
    assert_eq!((r.upstream.as_deref(), r.refusal), (Some("openai"), None));
    let u = t.get("chatgpt").unwrap();
    assert_eq!((u.scheme.as_str(), u.host.as_str(), u.base_path.as_str(), u.enabled), ("https", "chatgpt.com", "/backend-api/codex", false));
}

#[test]
fn no_cross_family_forwarding_even_when_a_profile_says_so() {
    let t = table(TWO);
    let profiles = clients::Table::builtin()
        .with_operator(r#"{"clients": {"claude_code": {"upstream": "openai"}}}"#).unwrap().0;
    let r = t.route("/v1/messages", "claude-cli/2.0", &profiles);
    assert_eq!((r.upstream, r.refusal), (None, Some("unsupported_provider")));
}

#[test]
fn a_profile_naming_an_unlisted_or_disabled_upstream_is_refused() {
    let t = table(TWO);
    let unknown = clients::Table::builtin().with_operator(r#"{"clients": {"codex": {"upstream": "groq"}}}"#).unwrap().0;
    assert_eq!(t.route("/v1/responses", "codex_cli_rs/0.50", &unknown).refusal, Some("unsupported_provider"));
    let off = clients::Table::builtin().with_operator(r#"{"clients": {"codex": {"upstream": "chatgpt"}}}"#).unwrap().0;
    let r = t.route("/v1/responses", "codex_cli_rs/0.50", &off);
    assert_eq!((r.upstream, r.refusal), (None, Some("provider_disabled")));
}

#[test]
fn a_family_with_no_default_is_refused() {
    let t = table(r#"{"upstreams": [{"id": "anthropic", "base": "https://api.anthropic.com", "family": "anthropic", "default_for": ["anthropic"]}]}"#);
    let r = route(&t, "/v1/responses", "python-httpx");
    assert_eq!((r.upstream, r.refusal), (None, Some("unsupported_provider")));
    // Codex's built-in profile names `openai`, which this table does not list
    assert_eq!(route(&t, "/v1/responses", "codex_cli_rs/0.50").refusal, Some("unsupported_provider"));
}

#[test]
fn client_headers_never_choose_the_upstream() {
    // the route takes the path and the User-Agent only; a forged UA selects at most another profile on the same path
    let t = table(TWO);
    let a = route(&t, "/v1/messages", "codex_cli_rs/0.50");
    assert_eq!((a.upstream.as_deref(), a.family), (Some("anthropic"), Some("anthropic")));
    let b = route(&t, "/v1/responses", "claude-cli/2.0");
    assert_eq!((b.upstream.as_deref(), b.family), (Some("openai"), Some("openai_responses")));
    // a query string naming another upstream is only part of the path
    let c = route(&t, "/v1/messages?upstream=openai&host=api.openai.com", "claude-cli/2.0");
    assert_eq!(c.upstream.as_deref(), Some("anthropic"));
}

#[test]
fn an_ambiguous_path_follows_the_profile_its_user_agent_names_else_the_anthropic_default() {
    let t = table(TWO);
    let r = route(&t, "/v1/models", "codex_cli_rs/0.50.0");
    assert_eq!((r.upstream.as_deref(), r.family, r.client.as_str()), (Some("openai"), Some("openai_responses"), "codex"));
    let r = route(&t, "/v1/models", "claude-cli/2.0.1");
    assert_eq!((r.upstream.as_deref(), r.family, r.client.as_str()), (Some("anthropic"), Some("anthropic"), "claude_code"));
    let r = route(&t, "/v1/files/file_1", "curl/8.4");
    assert_eq!((r.upstream.as_deref(), r.family), (Some("anthropic"), Some("anthropic")));
    let openai_only = table(r#"{"upstreams": [{"id": "openai", "base": "https://api.openai.com", "family": "openai_responses", "default_for": ["openai_responses", "openai_chat"]}]}"#);
    assert_eq!(route(&openai_only, "/v1/models", "curl/8.4").upstream.as_deref(), Some("openai"));
}

#[test]
fn rows_failing_the_provider_check_are_refused_and_the_rest_serve() {
    let t = table(r#"{"upstreams": [
      {"id": "anthropic", "base": "https://api.anthropic.com", "family": "anthropic", "default_for": ["anthropic"]},
      {"id": "odd", "base": "https://llm.unknown-vendor.example.org", "family": "openai_responses", "default_for": ["openai_responses"]},
      {"id": "bedrock", "base": "https://bedrock-runtime.us-east-1.amazonaws.com", "family": "openai_chat", "default_for": ["openai_chat"]}
    ]}"#);
    assert_eq!(t.get("odd").unwrap().refusal, Some("unsupported_provider"));
    assert_eq!(t.get("bedrock").unwrap().refusal, Some("unsupported_provider"));
    assert_eq!(route(&t, "/v1/responses", "x").refusal, Some("unsupported_provider"));
    assert_eq!(route(&t, "/v1/messages", "x").refusal, None);
}

#[test]
fn a_base_whose_provider_is_another_family_is_refused() {
    let t = table(r#"{"upstreams": [{"id": "anthropic", "base": "https://api.openai.com", "family": "anthropic", "default_for": ["anthropic"]}]}"#);
    assert_eq!(t.get("anthropic").unwrap().refusal, Some("unsupported_provider"));
}

#[test]
fn https_only_except_loopback_under_the_sandbox() {
    let plain = r#"{"upstreams": [{"id": "a", "base": "http://api.anthropic.com", "family": "anthropic", "default_for": ["anthropic"]}]}"#;
    assert_eq!(codes(plain, false), vec!["insecure_base"]);
    assert_eq!(codes(plain, true), vec!["insecure_base"]);
    let local = r#"{"upstreams": [{"id": "a", "base": "http://127.0.0.1:8790", "family": "anthropic", "default_for": ["anthropic"]}]}"#;
    assert_eq!(codes(local, false), vec!["insecure_base"]);
    assert_eq!(codes(local, true), Vec::<&str>::new());
    let t = Table::parse(local, true).unwrap();
    let u = t.get("a").unwrap();
    assert_eq!((u.scheme.as_str(), u.host.as_str(), u.refusal), ("http", "127.0.0.1:8790", None));
}

#[test]
fn malformed_tables_are_refused_with_content_free_codes() {
    assert_eq!(codes("not json", false), vec!["unparseable"]);
    assert_eq!(codes(r#"{"upstreams": []}"#, false), vec!["no_upstreams"]);
    assert_eq!(codes(r#"{"upstreams": [], "extra": 1}"#, false), vec!["unknown_field", "no_upstreams"]);
    let row = |extra: &str| format!(r#"{{"upstreams": [{{"id": "a", "base": "https://api.anthropic.com", "family": "anthropic"{extra}}}]}}"#);
    assert_eq!(codes(&row(r#", "api_key": "sk-ant-xyz""#), false), vec!["secret_in_config"]);
    assert_eq!(codes(&row(r#", "colour": "red""#), false), vec!["unknown_field"]);
    assert_eq!(codes(&row(r#", "default_for": ["openai_chat"]"#), false), vec!["bad_default_for"]);
    assert_eq!(codes(&row(r#", "key": "sk-ant-abcdefabcdef""#), false), vec!["secret_in_config"]);
    assert_eq!(codes(&row(r#", "key": {"env": "ANTHROPIC_API_KEY"}"#), false), Vec::<&str>::new());
    assert_eq!(codes(&row(r#", "key": {"env": "lower-case"}"#), false), vec!["bad_key"]);
    assert_eq!(codes(&row(r#", "refs": {"team_a": {"file": "C:/keys/a.txt"}}"#), false), Vec::<&str>::new());
    assert_eq!(codes(&row(r#", "timeouts": {"connect": 2, "idle": 30}"#), false), Vec::<&str>::new());
    assert_eq!(codes(&row(r#", "timeouts": {"connect": -1}"#), false), vec!["bad_timeouts"]);
    assert_eq!(codes(&row(r#", "timeouts": {"verify": false}"#), false), vec!["bad_timeouts"]);
    assert_eq!(codes(&row(r#", "insecure": true"#), false), vec!["unknown_field"]);
    let bad_base = |b: &str| codes(&format!(r#"{{"upstreams": [{{"id": "a", "base": "{b}", "family": "anthropic"}}]}}"#), false);
    assert_eq!(bad_base("https://user:pw@api.anthropic.com"), vec!["bad_base"]);
    assert_eq!(bad_base("https://api.anthropic.com/?x=1"), vec!["bad_base"]);
    assert_eq!(bad_base("ftp://api.anthropic.com"), vec!["bad_base"]);
    assert_eq!(codes(r#"{"upstreams": [{"id": "a", "base": "https://api.anthropic.com", "family": "gemini"}]}"#, false), vec!["bad_family"]);
    assert_eq!(codes(r#"{"upstreams": [{"id": "A!", "base": "https://api.anthropic.com", "family": "anthropic"}]}"#, false), vec!["bad_id"]);
    let dup = r#"{"upstreams": [
      {"id": "a", "base": "https://api.anthropic.com", "family": "anthropic", "default_for": ["anthropic"]},
      {"id": "a", "base": "https://api.anthropic.com", "family": "anthropic"}]}"#;
    assert_eq!(codes(dup, false), vec!["duplicate_id"]);
    let two_defaults = r#"{"upstreams": [
      {"id": "a", "base": "https://api.anthropic.com", "family": "anthropic", "default_for": ["anthropic"]},
      {"id": "b", "base": "https://api.anthropic.com", "family": "anthropic", "default_for": ["anthropic"]}]}"#;
    assert_eq!(codes(two_defaults, false), vec!["duplicate_default"]);
}

#[test]
fn issues_never_carry_values() {
    let a = Table::parse(r#"{"upstreams": [{"id": "a", "base": "https://sk-ant-secretvalue@api.anthropic.com", "family": "anthropic", "token": "sk-ant-zzz"}]}"#, false).unwrap_err();
    let text = a.to_json();
    assert!(!text.contains("sk-ant"), "{text}");
    assert!(!text.contains("secretvalue"), "{text}");
}

#[test]
fn a_chatgpt_style_base_path_replaces_the_v1_prefix() {
    let t = Table::parse(r#"{"upstreams": [{"id": "chatgpt", "base": "https://chatgpt.com/backend-api/codex/", "family": "openai_responses", "default_for": ["openai_responses"]}]}"#, false).unwrap();
    let u = t.get("chatgpt").unwrap();
    assert_eq!(u.target("/v1/responses"), "/backend-api/codex/responses");
    assert_eq!(u.target("/v1/responses/compact?x=1"), "/backend-api/codex/responses/compact?x=1");
    let plain = table(TWO);
    assert_eq!(plain.get("openai").unwrap().target("/v1/responses"), "/v1/responses");
}

#[test]
fn the_global_table_is_off_until_loaded_and_a_refused_file_fails_closed() {
    reset();
    assert!(!is_loaded());
    let a = load(TWO, false);
    assert!(a.ok);
    assert!(is_loaded());
    let v: serde_json::Value = serde_json::from_str(&route_json("/v1/responses", "codex_cli_rs/0.5")).unwrap();
    assert_eq!(v["upstream"], "openai");
    assert_eq!(v["family"], "openai_responses");
    assert_eq!(v["client"], "codex");
    let a = load("{", false);
    assert!(!a.ok);
    let v: serde_json::Value = serde_json::from_str(&route_json("/v1/messages", "claude-cli/2")).unwrap();
    assert_eq!(v["refusal"], "upstreams_file_invalid");
    assert!(v["upstream"].is_null());
    reset();
}

#[test]
fn a_credential_names_its_provider_by_shape_only_when_unmistakable() {
    assert_eq!(credential_provider("sk-ant-api03-abcdef"), Some("anthropic"));
    assert_eq!(credential_provider("Bearer sk-ant-oat01-abcdef"), Some("anthropic"));
    assert_eq!(credential_provider("bearer  sk-proj-abc123"), Some("openai"));
    assert_eq!(credential_provider("sk-svcacct-abc"), Some("openai"));
    assert_eq!(credential_provider("Bearer sk-abcT3BlbkFJxyz"), Some("openai"));
    // anything else is not judged: gateway keys, JWTs (ChatGPT sign-in), plain tokens
    assert_eq!(credential_provider("sk-1234"), None);
    assert_eq!(credential_provider("Bearer eyJhbGciOi.x.y"), None);
    assert_eq!(credential_provider(""), None);
    assert!(credential_mismatch("openai_responses", "Bearer sk-ant-api03-x"));
    assert!(credential_mismatch("anthropic", "sk-proj-x"));
    assert!(!credential_mismatch("anthropic", "sk-ant-api03-x"));
    assert!(!credential_mismatch("openai_chat", "Bearer sk-proj-x"));
    assert!(!credential_mismatch("anthropic", "Bearer eyJhbGciOi.x.y"));
}

const BASED: &str = r#"{"upstreams": [
  {"id": "anthropic", "base": "https://api.anthropic.com", "family": "anthropic", "default_for": ["anthropic"]},
  {"id": "chatgpt", "base": "https://api.openai.com/backend-api/codex", "family": "openai_responses", "default_for": ["openai_responses", "openai_chat"]}
]}"#;

#[test]
fn escaping_paths_are_refused_before_any_route() {
    let t = table(BASED);
    for p in ["/v1/responses/../../x", "//v1/messages", "/v1/responses/..%2f..", "/v1/responses/%2E%2E/x",
              "/v1/responses/a%2Fb", "/V1/messages", r"/v1\messages", "/v1/./messages", "/x/v1/messages",
              "/openai/v1/responses", "/v1", "http://api.openai.com/v1/messages", "v1/messages"] {
        let r = route(&t, p, "codex_cli_rs/0.5");
        assert_eq!((r.upstream.as_deref(), r.refusal), (None, Some("unsupported_path")), "{p}");
    }
}

#[test]
fn the_family_is_anchored_at_the_start_of_the_path() {
    assert_eq!(path_family("/v1/responses/v1/messages"), Some("openai_responses"));
    assert_eq!(path_family("/v1/files/v1/messages"), None);
    assert_eq!(path_family("/v1/messages_x"), None);
    let t = table(BASED);
    let r = route(&t, "/v1/responses/v1/messages", "codex_cli_rs/0.5");
    assert_eq!((r.upstream.as_deref(), r.refusal, r.client.as_str()), (Some("chatgpt"), None, "unknown"));
    assert_eq!(t.get("chatgpt").unwrap().target("/v1/responses/v1/messages"), "/backend-api/codex/responses/v1/messages");
}

#[test]
fn the_core_target_is_the_one_the_proxy_uses() {
    reset();
    assert!(load(BASED, false).ok);
    assert_eq!(target_of("chatgpt", "/v1/responses?x=1").as_deref(), Some("/backend-api/codex/responses?x=1"));
    assert_eq!(target_of("anthropic", "/v1/messages").as_deref(), Some("/v1/messages"));
    assert_eq!(target_of("nope", "/v1/messages"), None);
    reset();
}

#[test]
fn private_link_local_metadata_and_loopback_hosts_are_refused() {
    let one = |b: &str, sandbox: bool| codes(&format!(r#"{{"upstreams": [{{"id": "a", "base": "{b}", "family": "anthropic"}}]}}"#), sandbox);
    for b in ["https://10.0.0.5", "https://172.16.3.4", "https://192.168.1.1", "https://169.254.169.254",
              "https://100.64.0.1", "https://0.0.0.0", "https://127.0.0.1", "https://[::1]", "https://[fe80::1]",
              "https://[fd00::1]", "https://[::ffff:10.0.0.1]", "https://metadata.google.internal", "https://localhost"] {
        assert_eq!(one(b, false), vec!["private_host"], "{b}");
    }
    assert_eq!(one("https://169.254.169.254", true), vec!["private_host"]);
    assert_eq!(one("http://127.0.0.1:8795", true), Vec::<&str>::new());
    assert_eq!(one("https://api.anthropic.com:443", false), Vec::<&str>::new());
    for b in ["https://api.anthropic.com:0", "https://api.anthropic.com:99999", "https://api.anthropic.com:44:3",
              "https://api.anthropic.com:x", "https://api.anthropic.com:"] {
        assert_eq!(one(b, false), vec!["bad_base"], "{b}");
    }
}

#[test]
fn fragments_double_encoding_controls_and_non_ascii_are_refused() {
    for p in ["/v1/responses#/../../x", "/v1/responses%23/../x", "/v1/responses/%252e%252e/x", "/v1/responses%00",
              "/v1/responses%0d%0aX-Injected:%201", "/v1/responses/\u{e9}t\u{e9}", "/v1/responses?q=%0A",
              "/v1/responses?x=\u{fc}"] {
        assert!(!path_ok(p), "{p}");
    }
    assert!(path_ok("/v1/responses?after=resp_1&limit=2"));
    assert!(path_ok("/v1/messages/count_tokens"));
}

#[test]
fn row_hosts_with_a_trailing_dot_or_numeric_tricks_are_refused() {
    let one = |b: &str| codes(&format!(r#"{{"upstreams": [{{"id": "a", "base": "{b}", "family": "anthropic"}}]}}"#), false);
    assert_eq!(one("https://api.anthropic.com."), vec!["bad_base"]);
    for b in ["https://2130706433", "https://0x7f000001", "https://127.1", "https://0177.0.0.1", "https://10.1",
              "https://[64:ff9b::a00:1]", "https://[2002:a00:1::]", "https://[2001:0:4136:e378:8000:63bf:f5ff:fffe]"] {
        assert_eq!(one(b), vec!["private_host"], "{b}");
    }
    assert_eq!(one("https://[2606:4700::6810:84e5]"), Vec::<&str>::new());
}

#[test]
fn state_scope_keeps_old_anthropic_keys_and_separates_everything_else() {
    assert_eq!(state_scope("anthropic", "anthropic", "api.anthropic.com"), "");
    assert_eq!(state_scope("anthropic", "anthropic", "API.anthropic.com:443"), "");
    // `default` is no longer special here (the proxy answers "" for the legacy upstream itself) and is reserved
    assert_eq!(state_scope("anthropic", "default", "anything"), "anthropic.default");
    // the empty prefix is the built-in Anthropic API's only: a row named `anthropic` elsewhere gets its own scope
    assert_eq!(state_scope("anthropic", "anthropic", "127.0.0.1:8795"), "anthropic.anthropic");
    assert_eq!(state_scope("anthropic", "anthropic", "llm-gw.example.org"), "anthropic.anthropic");
    assert_eq!(state_scope("openai_chat", "openai", "api.openai.com"), "openai_chat.openai");
    assert_eq!(state_scope("anthropic", "anthropic_eu", "api.anthropic.com"), "anthropic.anthropic_eu");
    assert_ne!(state_scope("openai_chat", "openai", "h"), state_scope("openai_chat", "azure", "h"));
    assert_ne!(state_scope("openai_chat", "openai", "h"), state_scope("openai_responses", "openai", "h"));
}

#[test]
fn the_id_default_is_reserved() {
    assert_eq!(codes(r#"{"upstreams": [{"id": "default", "base": "https://api.anthropic.com", "family": "anthropic"}]}"#, false),
               vec!["reserved_id"]);
}

// ---- S8: the ChatGPT account-backend row ----

const CHATGPT: &str = r#"{"upstreams": [
  {"id": "anthropic", "base": "https://api.anthropic.com", "family": "anthropic", "default_for": ["anthropic"]},
  {"id": "openai", "base": "https://api.openai.com", "family": "openai_responses", "default_for": ["openai_responses", "openai_chat"]},
  {"id": "chatgpt", "base": "https://chatgpt.com/backend-api/codex", "family": "openai_responses"}
]}"#;

/// A JWT-shaped token whose claims name OpenAI's auth (`{"https://api.openai.com/auth":{}}`); not a real token.
const CHATGPT_JWT: &str = "Bearer eyJhbGciOiJub25lIn0.eyJodHRwczovL2FwaS5vcGVuYWkuY29tL2F1dGgiOnt9fQ.sig";

#[test]
fn chatgpt_com_is_an_account_backend_row_with_codex_paths_only() {
    let t = table(CHATGPT);
    let u = t.get("chatgpt").unwrap();
    assert_eq!((u.provider.as_deref(), u.account_backend, u.refusal), (Some("chatgpt"), true, None));
    assert_eq!(u.paths, vec!["/v1/responses".to_string(), "/v1/responses/compact".to_string(), "/v1/alpha/search".to_string()]);
    assert_eq!(u.target("/v1/responses/compact"), "/backend-api/codex/responses/compact");
    assert!(!t.get("openai").unwrap().account_backend);
    for base in ["https://chatgpt.com", "https://chatgpt.com/other", "https://chatgpt.com/backend-api/codex/responses"] {
        assert_eq!(codes(&format!(r#"{{"upstreams":[{{"id":"c","base":"{base}","family":"openai_responses"}}]}}"#), false),
                   vec!["account_base_path"]);
    }
}

#[test]
fn a_chatgpt_row_can_narrow_its_paths_from_the_closed_list() {
    let row = |extra: &str| format!(r#"{{"upstreams": [{{"id": "chatgpt", "base": "https://chatgpt.com/backend-api/codex", "family": "openai_responses"{extra}}}]}}"#);
    let t = table(&row(r#", "paths": ["/v1/responses"]"#));
    assert_eq!(t.get("chatgpt").unwrap().paths, vec!["/v1/responses".to_string()]);
    assert_eq!(route(&t, "/v1/alpha/search", "codex_vscode/0.167.0").refusal, Some("unsupported_path"));
    for bad in [r#", "paths": ["/v1/files"]"#, r#", "paths": []"#, r#", "paths": ["/v1/responses", "/v1/responses"]"#, r#", "paths": "x""#] {
        assert_eq!(codes(&row(bad), false), vec!["bad_paths"], "{bad}");
    }
    // a plain API row has no path allow-list to set
    assert_eq!(codes(r#"{"upstreams": [{"id": "openai", "base": "https://api.openai.com", "family": "openai_responses", "paths": ["/v1/responses"]}]}"#, false),
               vec!["paths_not_allowed"]);
    assert!(field_options()["paths"].as_array().unwrap().iter().any(|p| p == "/v1/alpha/search"));
}

#[test]
fn codex_routes_to_the_chatgpt_row_when_it_exists_and_is_enabled() {
    let t = table(CHATGPT);
    let r = route(&t, "/v1/responses", "codex_cli_rs/0.50.0");
    assert_eq!((r.upstream.as_deref(), r.refusal, r.client.as_str()), (Some("chatgpt"), None, "codex"));
    assert_eq!(route(&t, "/v1/responses/compact", "codex_cli_rs/0.50.0").upstream.as_deref(), Some("chatgpt"));
    let s = route(&t, "/v1/alpha/search", "codex_vscode/0.167.0");
    assert_eq!((s.upstream.as_deref(), s.refusal), (Some("chatgpt"), None));
    assert_eq!(t.get("chatgpt").unwrap().target("/v1/alpha/search"), "/backend-api/codex/alpha/search");
    assert_eq!(route(&t, "/v1/alpha/other", "codex_vscode/0.167.0").refusal, Some("unsupported_path"));
    // other clients keep the family default; Claude Code is untouched
    assert_eq!(route(&t, "/v1/responses", "python-httpx/0.27").upstream.as_deref(), Some("openai"));
    assert_eq!(route(&t, "/v1/messages", "claude-cli/2.0").upstream.as_deref(), Some("anthropic"));
    // disabled row: Codex keeps the `openai` row (TWO lists chatgpt disabled)
    assert_eq!(route(&table(TWO), "/v1/responses", "codex_cli_rs/0.50").upstream.as_deref(), Some("openai"));
    // an operator naming another upstream for Codex is honoured
    let p = clients::Table::builtin().with_operator(r#"{"clients": {"codex": {"upstream": "openai2"}}}"#).unwrap().0;
    assert_eq!(t.route("/v1/responses", "codex_cli_rs/0.50", &p).refusal, Some("unsupported_provider"));
}

#[test]
fn the_chatgpt_row_carries_only_the_responses_endpoints_codex_calls() {
    let t = table(CHATGPT);
    // a path both families have follows the Codex profile to the row, which refuses it
    let r = route(&t, "/v1/models", "codex_cli_rs/0.50");
    assert_eq!((r.upstream, r.refusal), (None, Some("unsupported_path")));
    // paths no profile matches never reach the account row (the family default serves them)
    for p in ["/v1/responses/resp_1", "/v1/responses/resp_1/input_items", "/v1/conversations/c1"] {
        assert_eq!(route(&t, p, "codex_cli_rs/0.50").upstream.as_deref(), Some("openai"), "{p}");
    }
    // a profile naming the row directly: still only the listed paths
    let p = clients::Table::builtin().with_operator(r#"{"default_client": {"upstream": "chatgpt"}}"#).unwrap().0;
    assert_eq!(t.route("/v1/responses/resp_1", "x", &p).refusal, Some("unsupported_path"));
    assert_eq!(t.route("/v1/responses", "x", &p).upstream.as_deref(), Some("chatgpt"));
    assert_eq!(route(&t, "/v1/responses?x=1", "codex_cli_rs/0.50").upstream.as_deref(), Some("chatgpt"));
    // Codex on another family never reaches the account backend
    assert_eq!(route(&t, "/v1/chat/completions", "codex_cli_rs/0.50").upstream.as_deref(), Some("openai"));
}

#[test]
fn an_account_backend_row_holds_no_key_and_no_key_auth_reaches_it() {
    let row = |extra: &str| format!(r#"{{"upstreams": [{{"id": "chatgpt", "base": "https://chatgpt.com/backend-api/codex", "family": "openai_responses"{extra}}}]}}"#);
    assert_eq!(codes(&row(r#", "key": {"env": "OPENAI_API_KEY"}"#), false), vec!["key_not_allowed"]);
    assert_eq!(codes(&row(r#", "refs": {"team": {"env": "TEAM_KEY"}}"#), false), vec!["key_not_allowed"]);
    // a route prompt would refuse /v1/responses/compact and /v1/alpha/search on this row: it is not accepted on it
    assert_eq!(codes(&row(r#", "prompt": "greeter@production""#), false), vec!["bad_prompt"]);
    let t = table(CHATGPT);
    for auth in ["proxy_key", "ref:team"] {
        let p = clients::Table::builtin().with_operator(&format!(r#"{{"clients": {{"codex": {{"auth": "{auth}"}}}}}}"#)).unwrap().0;
        let r = t.route("/v1/responses", "codex_cli_rs/0.50", &p);
        assert_eq!((r.upstream, r.refusal), (None, Some("auth_not_supported")), "{auth}");
    }
}

#[test]
fn a_row_provider_names_the_hosts_own_provider_or_a_sandbox_fake() {
    let row = |base: &str, prov: &str| format!(r#"{{"upstreams": [{{"id": "c", "base": "{base}", "family": "openai_responses", "provider": "{prov}"}}]}}"#);
    // never re-labels a real host
    assert_eq!(codes(&row("https://api.openai.com", "chatgpt"), false), vec!["provider_mismatch"]);
    assert_eq!(codes(&row("https://chatgpt.com/backend-api/codex", "chatgpt"), false), Vec::<&str>::new());
    // loopback fake under the sandbox only
    assert_eq!(codes(&row("http://127.0.0.1:8795/fake-chatgpt/backend-api/codex", "chatgpt"), false), vec!["insecure_base"]);
    let t = Table::parse(&row("http://127.0.0.1:8795/fake-chatgpt/backend-api/codex", "chatgpt"), true).unwrap();
    assert!(t.get("c").unwrap().account_backend);
    assert_eq!(codes(&row("http://127.0.0.1:8795/x", "nosuch"), true), vec!["bad_provider"]);
    assert_eq!(codes(&row("http://127.0.0.1:8795/x", "Bad-Id"), true), vec!["bad_provider"]);
}

#[test]
fn chatgpt_credentials_stay_on_the_account_row_and_others_stay_off_it() {
    // toward the account backend: its own sign-in only
    assert!(!credential_refused(true, "openai_responses", "Authorization", CHATGPT_JWT));
    assert!(!credential_refused(true, "openai_responses", "chatgpt-account-id", "acct_1"));
    assert!(credential_refused(true, "openai_responses", "Authorization", "Bearer sk-proj-abc"));
    assert!(credential_refused(true, "openai_responses", "Authorization", "Bearer sk-ant-api03-x"));
    assert!(credential_refused(true, "openai_responses", "x-api-key", "anything"));
    // never toward another row
    for fam in ["anthropic", "openai_responses", "openai_chat"] {
        assert!(credential_refused(false, fam, "Authorization", CHATGPT_JWT), "{fam}");
        assert!(credential_refused(false, fam, "x-api-key", CHATGPT_JWT), "{fam}");
        assert!(credential_refused(false, fam, "chatgpt-account-id", "acct_1"), "{fam}");
    }
    // the S3 shape rule is kept for other rows; unrelated headers are not judged
    assert!(!credential_refused(false, "openai_responses", "Authorization", "Bearer sk-proj-abc"));
    assert!(credential_refused(false, "anthropic", "Authorization", "Bearer sk-proj-abc"));
    assert!(!credential_refused(false, "anthropic", "x-api-key", "sk-ant-api03-x"));
    assert!(!credential_refused(false, "anthropic", "anthropic-version", "2023-06-01"));
    // a JWT that is not OpenAI's is not judged (gateway tokens)
    assert!(!chatgpt_token("Bearer eyJhbGciOiJub25lIn0.eyJpc3MiOiJodHRwczovL2lkcC5leGFtcGxlLm9yZyJ9.sig"));
    assert!(chatgpt_token(CHATGPT_JWT));
    assert!(!chatgpt_token("Bearer not.a!.jwt"));
    assert!(!chatgpt_token("☃☃☃☃"));
    // A string merely mentioning the issuer is not an issuer claim.
    assert!(!chatgpt_token("eyJhbGciOiJub25lIn0.eyJub3RlIjoiaHR0cHM6Ly9hdXRoLm9wZW5haS5jb20ifQ.sig"));
}

#[test]
fn field_options_match_the_row_parser() {
    let o = field_options();
    let fams: Vec<&str> = o["family"].as_array().unwrap().iter().map(|v| v.as_str().unwrap()).collect();
    assert_eq!(fams, PATH_FAMILIES);
    for f in &fams {
        let row = format!(r#"{{"upstreams": [{{"id": "a", "base": "https://api.openai.com", "family": "{f}"}}]}}"#);
        assert!(!codes(&row, false).contains(&"bad_family"), "{f}");
    }
    assert_eq!(o["wire"]["openai_chat"], "openai");
    assert_eq!(o["wire"]["anthropic"], "anthropic");
    assert_eq!(o["timeouts"].as_array().unwrap().len(), TIMEOUT_KEYS.len());
    assert_eq!(o["key_env"]["anthropic"], "ANTHROPIC_API_KEY");
    let bases = o["bases"].as_array().unwrap();
    assert!(bases.iter().any(|b| b["base"] == "https://api.anthropic.com" && b["family"] == "anthropic"));
    assert!(bases.iter().all(|b| PATH_FAMILIES.contains(&b["family"].as_str().unwrap())));
}

#[test]
fn a_row_can_carry_a_registry_prompt_with_the_header_grammar() {
    let row = |extra: &str| format!(r#"{{"upstreams": [{{"id": "anthropic", "base": "https://api.anthropic.com", "family": "anthropic"{extra}}}]}}"#);
    for ok in ["greeter@production", "greeter@my-label_2", "greeter:v1", "a:v123456789", "g_r-1@staging"] {
        let t = table(&row(&format!(r#", "prompt": "{ok}""#)));
        assert_eq!(t.get("anthropic").unwrap().prompt.as_deref(), Some(ok), "{ok}");
        assert_eq!(t.to_json()["upstreams"][0]["prompt"], ok);
    }
    assert_eq!(table(&row("")).get("anthropic").unwrap().prompt, None);
    assert_eq!(table(&row(r#", "prompt": null"#)).get("anthropic").unwrap().prompt, None);
    assert!(table(&row("")).to_json()["upstreams"][0].get("prompt").is_none());
    let long = format!("{}@x", "a".repeat(65));
    let toolong = format!("{}@{}", "a".repeat(64), "b".repeat(33));
    for bad in ["", "greeter", "Greeter@production", "greeter@Production", "greeter@", "@production", "greeter:v0", "greeter:v01",
                "greeter:v1234567890", "greeter:1", "greeter@a@b", "schema@production", "1greeter@x", " greeter@x", "greeter@x ", "gr\u{e9}eter@x",
                "greeter@prod\nuction", long.as_str(), toolong.as_str()] {
        let text = row(&format!(r#", "prompt": {}"#, serde_json::to_string(bad).unwrap()));
        assert_eq!(codes(&text, false), vec!["bad_prompt"], "{bad:?}");
    }
    for bad in ["1", "true", "[]", r#"{"a":1}"#] {
        assert_eq!(codes(&row(&format!(r#", "prompt": {bad}"#)), false), vec!["bad_prompt"], "{bad}");
    }
    // the refusal names the row and a fixed code only: never the value
    let a = Table::parse(&row(r#", "prompt": "Bad Value Secret""#), false).unwrap_err();
    assert!(!a.to_json().contains("Secret"));
}
