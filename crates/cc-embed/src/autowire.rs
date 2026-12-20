//! The decisions behind `cc init` and `cc doctor` (`application_config` actions `autowire_*`).
//!
//! The CLI gathers facts (which clients are installed, what answered) and writes files; this module decides what the
//! wiring is for a mode and what a failed check means. No I/O, and errors never echo input.
//!
//! - `autowire_plan` `{mode, dashboard_url, proxy_url?, detected: {claude_code?, codex?, python_sdks?: [..]}}` ->
//!   `{mode, dotenv: [entry], client_edits: [entry], notes: [code]}`. An entry is `{key, value}` (a literal) or
//!   `{key, source, secret}` where `source` names a value the host resolves (`workspace`, `application`, `client_id`,
//!   `client_secret`, `proxy_token`); `template` (with `{}`) wraps it. A `secret` entry is never shown in a diff.
//! - `autowire_doctor` `{mode, facts: {id: true | false | null}}` -> `{verdict, rows: [{id, status, fix}]}` where status
//!   is `ok`, `fail`, `skip` (not applicable or a prerequisite failed) and `verdict` is `ok`, `warn` or `fail`.
use serde_json::{json, Value};

const MODES: [&str; 3] = ["embedded", "proxy", "hybrid"];

/// The Codex custom provider id the plan writes (`model_provider` + `[model_providers.agentqila]`).
pub(crate) const CODEX_PROVIDER: &str = "agentqila";

fn url(v: Option<&Value>, default: &str) -> Result<String, &'static str> {
    let s = match v {
        None | Some(Value::Null) => default,
        Some(Value::String(s)) if s.trim().is_empty() => default,
        Some(Value::String(s)) => s.trim(),
        _ => return Err("invalid_url"),
    };
    let ok = (s.starts_with("http://") || s.starts_with("https://"))
        && s.len() <= 512
        && !s.chars().any(|c| c.is_control() || c.is_whitespace() || c == '"' || c == '\'' || c == '\\');
    if ok {
        Ok(s.trim_end_matches('/').to_string())
    } else {
        Err("invalid_url")
    }
}

/// `http://` to a loopback host: the embedded runtime only talks plain http to such a host when
/// `CC_RUNTIME_ALLOW_LOOPBACK_HTTP=1` is set, so the plan writes it for exactly this URL (never for https or a remote host).
fn is_loopback_http(u: &str) -> bool {
    let Some(rest) = u.strip_prefix("http://") else { return false };
    let auth = rest.split(['/', '?', '#']).next().unwrap_or("");
    let host = if let Some(inner) = auth.strip_prefix('[') {
        inner.split(']').next().unwrap_or("")
    } else {
        auth.split(':').next().unwrap_or("")
    };
    host == "localhost" || host.parse::<std::net::IpAddr>().map_or(false, |ip| ip.is_loopback())
}

fn mode_of(input: &Value) -> Result<&'static str, &'static str> {
    let m = input.get("mode").and_then(Value::as_str).ok_or("invalid_mode")?;
    MODES.iter().copied().find(|x| *x == m).ok_or("invalid_mode")
}

fn lit(key: &str, value: &str) -> Value {
    json!({"key": key, "value": value})
}

fn src(key: &str, source: &str, secret: bool) -> Value {
    json!({"key": key, "source": source, "secret": secret})
}

fn plan(input: &Value) -> Result<Value, &'static str> {
    let mode = mode_of(input)?;
    let dashboard = url(input.get("dashboard_url"), "")?;
    let proxy = url(input.get("proxy_url"), "http://127.0.0.1:8760")?;
    if input.get("dashboard_url").map_or(true, |v| v.as_str().map_or(true, |s| s.trim().is_empty())) && mode != "proxy" {
        return Err("invalid_url");
    }
    let det = input.get("detected").and_then(Value::as_object).ok_or("invalid_detected")?;
    let flag = |k: &str| det.get(k).and_then(Value::as_bool).unwrap_or(false);
    let sdks: Vec<&str> = det
        .get("python_sdks")
        .and_then(Value::as_array)
        .map(|a| a.iter().filter_map(Value::as_str).collect())
        .unwrap_or_default();
    let embedded = mode == "embedded" || mode == "hybrid";
    let proxied = mode == "proxy" || mode == "hybrid";
    let mut dotenv: Vec<Value> = Vec::new();
    let mut edits: Vec<Value> = Vec::new();
    let mut notes: Vec<&str> = Vec::new();
    if embedded {
        dotenv.push(lit("CC_URL", &dashboard));
        dotenv.push(src("CC_WORKSPACE", "workspace", false));
        dotenv.push(src("CC_CLIENT_ID", "client_id", false));
        dotenv.push(src("CC_CLIENT_SECRET", "client_secret", true));
        dotenv.push(src("CC_APPLICATION", "application", false));
        if is_loopback_http(&dashboard) {
            dotenv.push(lit("CC_RUNTIME_ALLOW_LOOPBACK_HTTP", "1"));
        }
    }
    if proxied {
        if flag("claude_code") {
            edits.push(json!({"target": "claude_code_settings", "key_path": ["env", "ANTHROPIC_BASE_URL"], "value": proxy}));
            edits.push(json!({"target": "claude_code_settings", "key_path": ["env", "ANTHROPIC_CUSTOM_HEADERS"],
                              "source": "proxy_token", "template": "X-CC-Token: {}", "secret": true}));
        }
        if flag("codex") {
            // A custom provider, not the top-level `openai_base_url`: with the built-in openai provider Codex (0.179) talks
            // the Responses API over a WebSocket the proxy refuses, and sends no AgentQila credential. A custom provider uses
            // HTTP + SSE and carries the proxy token as a header (verified on Codex CLI 0.179.0, 2026-12-18).
            let t = |k: &str| json!(["model_providers", CODEX_PROVIDER, k]);
            edits.push(json!({"target": "codex_config", "key_path": ["model_provider"], "value": CODEX_PROVIDER}));
            edits.push(json!({"target": "codex_config", "key_path": t("name"), "value": "AgentQila proxy"}));
            edits.push(json!({"target": "codex_config", "key_path": t("base_url"), "value": format!("{proxy}/v1")}));
            edits.push(json!({"target": "codex_config", "key_path": t("wire_api"), "value": "responses"}));
            edits.push(json!({"target": "codex_config", "key_path": ["model_providers", CODEX_PROVIDER, "http_headers", "X-CC-Token"],
                              "source": "proxy_token", "secret": true}));
        }
        if !flag("claude_code") && !flag("codex") && sdks.is_empty() {
            notes.push("no_client_detected");
        }
        // Python SDKs in this project are pointed at the proxy only in proxy mode. In hybrid they are the embedded
        // application: a client whose base URL is the proxy is refused `embedded_behind_proxy`, so they keep the provider's
        // own URL and only the clients (Claude Code, Codex) go through the proxy.
        if mode == "proxy" {
            if sdks.contains(&"anthropic") {
                dotenv.push(lit("ANTHROPIC_BASE_URL", &proxy));
            }
            if sdks.contains(&"openai") {
                dotenv.push(lit("OPENAI_BASE_URL", &format!("{proxy}/v1")));
            }
            if !sdks.is_empty() {
                dotenv.push(src("CC_PROXY_TOKEN", "proxy_token", true));
                notes.push("set_sdk_key_to_proxy_token");
                // the provider SDKs read OPENAI_BASE_URL / ANTHROPIC_BASE_URL from the process environment, never from
                // .env: a program that does not load .env itself calls the provider directly (real installs, 2026-12-18)
                notes.push("load_dotenv_in_program");
            }
        }
    }
    if mode == "hybrid" {
        notes.push("one_application_two_credentials");
    }
    // inside WSL, 127.0.0.1 is the Linux side's own loopback, not Windows': a stack started on the other side is not there
    let loopback = |u: &str| {
        let rest = u.strip_prefix("http://").or_else(|| u.strip_prefix("https://")).unwrap_or(u);
        let auth = rest.split(['/', '?', '#']).next().unwrap_or("");
        let host = if let Some(inner) = auth.strip_prefix('[') { inner.split(']').next().unwrap_or("") } else { auth.split(':').next().unwrap_or("") };
        host == "localhost" || host.parse::<std::net::IpAddr>().map_or(false, |ip| ip.is_loopback())
    };
    if flag("wsl") && (loopback(&dashboard) || loopback(&proxy)) {
        notes.push("wsl_loopback");
    }
    Ok(json!({"mode": mode, "dashboard_url": dashboard, "proxy_url": proxy, "dotenv": dotenv, "client_edits": edits,
              "notes": notes}))
}

/// (id, applies to modes, prerequisite ids, fix sentence, optional: null means "not installed" -> skip)
const CHECKS: [(&str, [bool; 3], &[&str], &str); 10] = [
    ("env_present", [true, false, true], &[],
     "CC_URL and a credential were not found: run `cc init --embedded` (it writes .env) or export CC_URL, CC_CLIENT_ID, CC_CLIENT_SECRET and CC_WORKSPACE"),
    ("dashboard_reachable", [true, true, true], &["env_present"],
     "the dashboard did not answer: start it with `cc up` (or `cc-dashboard`) or correct CC_URL"),
    ("credential_valid", [true, false, true], &["dashboard_reachable"],
     "the credential was refused: mint a new one in the dashboard (Applications > credentials) or run `cc init` again"),
    ("application_bound", [true, false, true], &["credential_valid"],
     "the credential belongs to no application, so runs are attributed to the workspace only: run `cc init` to create one"),
    ("bundle_fetched", [true, false, true], &["credential_valid"],
     "the policy bundle could not be fetched or verified: check the workspace runtime placement allows embedded and the dashboard has a runtime signing key"),
    ("event_accepted", [true, false, true], &["bundle_fetched"],
     "a test event was not accepted: check the dashboard log; the credential's workspace may refuse uploads"),
    ("proxy_reachable", [false, true, true], &[],
     "the proxy did not answer on its port: start it with `cc up` (or `cc proxy`) or correct the proxy URL"),
    ("claude_code_configured", [false, true, true], &[],
     "Claude Code does not point at the proxy: run `cc init --proxy` (it shows the change before writing)"),
    ("codex_configured", [false, true, true], &[],
     "Codex does not point at the proxy: run `cc init --proxy` (it shows the change before writing)"),
    ("proxy_token_valid", [false, true, true], &["proxy_reachable"],
     "the proxy refused the token (unknown, revoked or expired): run `cc init` again to mint a new one"),
];

fn doctor(input: &Value) -> Result<Value, &'static str> {
    let mode = mode_of(input)?;
    let idx = MODES.iter().position(|m| *m == mode).unwrap_or(0);
    let facts = input.get("facts").and_then(Value::as_object).ok_or("invalid_facts")?;
    let mut status: Vec<(&str, &str)> = Vec::new();
    let mut rows: Vec<Value> = Vec::new();
    let (mut any_fail, mut any_warn) = (false, false);
    for (id, modes, needs, fix) in CHECKS.iter() {
        if !modes[idx] {
            continue;
        }
        let blocked = needs.iter().any(|n| status.iter().any(|(i, s)| i == n && *s != "ok"));
        let fact = facts.get(*id).and_then(Value::as_bool);
        let (st, text) = if blocked {
            ("skip", "fix the check above first")
        } else {
            match fact {
                Some(true) => ("ok", ""),
                // a client that is not installed is not a failure; a check nothing could measure is not one either
                None => ("skip", "not applicable here"),
                Some(false) => ("fail", *fix),
            }
        };
        // a missing application binding is a warning: the app runs, attribution is workspace-level
        let st = if st == "fail" && *id == "application_bound" { "warn" } else { st };
        any_fail |= st == "fail";
        any_warn |= st == "warn";
        status.push((id, st));
        rows.push(json!({"id": id, "status": st, "fix": text}));
    }
    let verdict = if any_fail { "fail" } else if any_warn { "warn" } else { "ok" };
    Ok(json!({"verdict": verdict, "rows": rows}))
}

/// The `autowire_*` actions of `application_config`.
pub fn call(action: &str, input: &Value) -> Result<Value, &'static str> {
    match action {
        "autowire_plan" => plan(input),
        "autowire_doctor" => doctor(input),
        _ => Err("unknown_action"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn p(mode: &str, det: Value) -> Value {
        call("autowire_plan", &json!({"mode": mode, "dashboard_url": "http://127.0.0.1:8741/", "detected": det})).unwrap()
    }

    #[test]
    fn embedded_writes_only_the_runtime_env_and_no_client_edit() {
        let v = p("embedded", json!({"claude_code": true, "codex": true}));
        let keys: Vec<&str> = v["dotenv"].as_array().unwrap().iter().map(|e| e["key"].as_str().unwrap()).collect();
        assert_eq!(keys, ["CC_URL", "CC_WORKSPACE", "CC_CLIENT_ID", "CC_CLIENT_SECRET", "CC_APPLICATION", "CC_RUNTIME_ALLOW_LOOPBACK_HTTP"]);
        assert_eq!(v["dotenv"][0]["value"], "http://127.0.0.1:8741");
        assert_eq!(v["dotenv"][3]["secret"], true);
        assert!(v["client_edits"].as_array().unwrap().is_empty());
    }

    #[test]
    fn plain_http_is_allowed_only_for_a_loopback_dashboard() {
        let keys = |url: &str| -> Vec<String> {
            let v = call("autowire_plan", &json!({"mode": "embedded", "dashboard_url": url, "detected": {}})).unwrap();
            v["dotenv"].as_array().unwrap().iter().map(|e| e["key"].as_str().unwrap().to_string()).collect()
        };
        for yes in ["http://127.0.0.1:8741", "http://localhost:8741/", "http://[::1]:8741", "http://127.0.0.2"] {
            assert!(keys(yes).contains(&"CC_RUNTIME_ALLOW_LOOPBACK_HTTP".to_string()), "{yes}");
        }
        for no in ["https://127.0.0.1:8741", "http://cc.example.com", "http://10.0.0.5:8741", "http://127.evil.com"] {
            assert!(!keys(no).contains(&"CC_RUNTIME_ALLOW_LOOPBACK_HTTP".to_string()), "{no}");
        }
    }

    #[test]
    fn a_wsl_shell_with_loopback_urls_gets_the_wsl_note_and_nothing_else_changes() {
        let v = p("embedded", json!({"wsl": true}));
        assert!(v["notes"].as_array().unwrap().iter().any(|n| n == "wsl_loopback"));
        let plain = p("embedded", json!({}));
        assert!(plain["notes"].as_array().unwrap().is_empty());
        let remote = call("autowire_plan", &json!({"mode": "embedded", "dashboard_url": "https://cc.example.com",
                                                   "proxy_url": "https://px.example.com", "detected": {"wsl": true}})).unwrap();
        assert!(remote["notes"].as_array().unwrap().is_empty());
    }

    #[test]
    fn proxy_points_detected_clients_at_the_proxy_and_hides_the_token() {
        let v = p("proxy", json!({"claude_code": true, "codex": true, "python_sdks": ["openai"]}));
        let e = v["client_edits"].as_array().unwrap();
        assert_eq!(e[0]["value"], "http://127.0.0.1:8760");
        assert_eq!(e[1]["secret"], true);
        assert_eq!(e[1]["template"], "X-CC-Token: {}");
        // Codex: a custom provider (HTTP + SSE, token header), never the top-level openai_base_url (Responses WebSocket)
        assert!(!e.iter().any(|x| x["key_path"][0] == "openai_base_url"));
        assert_eq!(e[2]["key_path"], json!(["model_provider"]));
        assert_eq!(e[2]["value"], "agentqila");
        let cx = |k: &str| e.iter().find(|x| x["target"] == "codex_config" && x["key_path"][2] == k).unwrap().clone();
        assert_eq!(cx("base_url")["value"], "http://127.0.0.1:8760/v1");
        assert_eq!(cx("wire_api")["value"], "responses");
        let h = cx("http_headers");
        assert_eq!(h["key_path"], json!(["model_providers", "agentqila", "http_headers", "X-CC-Token"]));
        assert_eq!(h["source"], "proxy_token");
        assert_eq!(h["secret"], true);
        assert!(h.get("value").is_none());
        assert!(v["dotenv"].as_array().unwrap().iter().any(|d| d["key"] == "OPENAI_BASE_URL"));
        assert!(v["notes"].as_array().unwrap().iter().any(|n| n == "set_sdk_key_to_proxy_token"));
        assert!(v["notes"].as_array().unwrap().iter().any(|n| n == "load_dotenv_in_program"));
        let none = p("proxy", json!({}));
        assert_eq!(none["notes"][0], "no_client_detected");
        assert!(none["client_edits"].as_array().unwrap().is_empty());
    }

    #[test]
    fn hybrid_is_both_and_refuses_bad_input() {
        let v = p("hybrid", json!({"claude_code": true, "python_sdks": ["anthropic", "openai"]}));
        assert_eq!(v["dotenv"][0]["key"], "CC_URL");
        // the embedded application keeps the provider's own URL: no proxy base URL, no proxy token in its .env
        assert!(v["dotenv"].as_array().unwrap().iter().all(|d| d["key"].as_str().unwrap().starts_with("CC_") && d["key"] != "CC_PROXY_TOKEN"));
        assert_eq!(v["client_edits"].as_array().unwrap().len(), 2);
        for bad in [
            json!({"mode": "x", "dashboard_url": "http://a", "detected": {}}),
            json!({"mode": "embedded", "detected": {}}),
            json!({"mode": "embedded", "dashboard_url": "ftp://a", "detected": {}}),
            json!({"mode": "proxy", "dashboard_url": "http://a", "proxy_url": "http://a\"b", "detected": {}}),
            json!({"mode": "proxy", "dashboard_url": "http://a"}),
        ] {
            assert!(call("autowire_plan", &bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn doctor_says_what_to_fix_per_mode_and_skips_what_depends_on_it() {
        let d = |mode: &str, facts: Value| call("autowire_doctor", &json!({"mode": mode, "facts": facts})).unwrap();
        let v = d("embedded", json!({"env_present": true, "dashboard_reachable": false}));
        assert_eq!(v["verdict"], "fail");
        assert_eq!(v["rows"][1]["status"], "fail");
        assert!(v["rows"][1]["fix"].as_str().unwrap().contains("dashboard"));
        assert_eq!(v["rows"][2]["status"], "skip"); // credential check waits for the dashboard
        assert!(v["rows"].as_array().unwrap().iter().all(|r| r["id"] != "proxy_reachable"));
        let ok = d("embedded", json!({"env_present": true, "dashboard_reachable": true, "credential_valid": true,
                                      "application_bound": true, "bundle_fetched": true, "event_accepted": true}));
        assert_eq!(ok["verdict"], "ok");
        let warn = d("embedded", json!({"env_present": true, "dashboard_reachable": true, "credential_valid": true,
                                        "application_bound": false, "bundle_fetched": true, "event_accepted": true}));
        assert_eq!(warn["verdict"], "warn");
        let px = d("proxy", json!({"dashboard_reachable": true, "proxy_reachable": true, "claude_code_configured": false,
                                   "codex_configured": null, "proxy_token_valid": true}));
        assert_eq!(px["verdict"], "fail");
        let ids: Vec<&str> = px["rows"].as_array().unwrap().iter().map(|r| r["id"].as_str().unwrap()).collect();
        assert!(!ids.contains(&"env_present") && ids.contains(&"claude_code_configured"));
        assert!(px["rows"].as_array().unwrap().iter().any(|r| r["id"] == "codex_configured" && r["status"] == "skip"));
        let hy = d("hybrid", json!({}));
        assert!(hy["rows"].as_array().unwrap().len() >= 9);
        assert!(call("autowire_doctor", &json!({"mode": "embedded"})).is_err());
    }
}
