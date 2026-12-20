//! On-behalf-of token exchange decisions: the form request a host sends to an identity provider's token endpoint
//! (Entra OBO or RFC 8693) and the validation of its answer. No I/O; every decision fails closed with one of four
//! fixed refusal codes. Tokens and secrets are never logged and never placed in a URL.
//!
//! The answer's audience is checked: a JWT access token's `aud` (string or array) must be the configured audience or
//! its resource (an Entra scope `<resource>/.default` maps to `<resource>`), and any `scope`/`aud`/`resource` field
//! in the answer must not contradict it; a mismatch is `exchange_denied`. An opaque (non-JWT) token cannot be
//! checked, so it is refused with `exchange_denied` unless the operator sets `allow_opaque_token` (an explicit
//! choice for RFC 8693 servers that issue opaque tokens).

/// Largest answer body read, in bytes.
pub const MAX_ANSWER_BYTES: usize = 64 * 1024;
/// Largest subject token accepted, in bytes.
const MAX_SUBJECT_BYTES: usize = 16 * 1024;
/// Largest lifetime accepted, in seconds.
const MAX_EXPIRES_IN: u64 = 86_400;

/// The caller's token is absent.
pub const SUBJECT_MISSING: &str = "exchange_subject_missing";
/// The caller's token is malformed.
pub const SUBJECT_INVALID: &str = "exchange_subject_invalid";
/// The provider refused the exchange.
pub const DENIED: &str = "exchange_denied";
/// The provider cannot be used right now (or answered with something unusable).
pub const UNAVAILABLE: &str = "exchange_unavailable";

/// Which exchange protocol the provider speaks.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Style {
    /// Microsoft Entra on-behalf-of (`jwt-bearer` grant).
    EntraObo,
    /// RFC 8693 token exchange.
    Rfc8693,
}

/// One provider's exchange settings.
#[derive(Clone, Debug)]
pub struct Config {
    /// Protocol.
    pub style: Style,
    /// The provider token endpoint (https; loopback http only when allowed).
    pub token_endpoint: String,
    /// The gateway's client id at the provider.
    pub client_id: String,
    /// Entra scope, or the RFC 8693 `audience`.
    pub audience: String,
    /// Allow `http://` to a loopback host.
    pub allow_loopback_http: bool,
    /// Accept an opaque (non-JWT) access token whose audience cannot be checked. Explicit operator choice.
    pub allow_opaque_token: bool,
}

/// A request for the host to send.
#[derive(Clone, PartialEq, Eq)]
pub struct Request {
    /// Endpoint URL (no secret in it).
    pub url: String,
    /// Always `application/x-www-form-urlencoded`.
    pub content_type: String,
    /// Form body, carrying the secret and the subject token.
    pub body: String,
}

/// A validated answer.
#[derive(Clone, PartialEq, Eq)]
pub struct Granted {
    /// The exchanged access token.
    pub access_token: String,
    /// Unix seconds when it expires.
    pub expires_at: u64,
}

impl std::fmt::Debug for Request {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Request").field("url", &self.url).field("body", &"<redacted>").finish()
    }
}

impl std::fmt::Debug for Granted {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Granted")
            .field("access_token", &"<redacted>")
            .field("expires_at", &self.expires_at)
            .finish()
    }
}

/// A refusal carrying its fixed code.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Refused(pub &'static str);

impl Refused {
    /// The fixed code string.
    pub fn code(&self) -> &'static str {
        self.0
    }
}

fn enc(s: &str) -> String {
    let mut o = String::with_capacity(s.len());
    for b in s.bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'.' | b'_' | b'~') {
            o.push(b as char);
        } else {
            o.push_str(&format!("%{b:02X}"));
        }
    }
    o
}

fn endpoint_ok(cfg: &Config) -> bool {
    let u = cfg.token_endpoint.as_str();
    if u.bytes().any(|b| b <= b' ' || b == 0x7f) {
        return false;
    }
    if let Some(rest) = u.strip_prefix("https://") {
        let auth = rest.split(['/', '?', '#']).next().unwrap_or("");
        return !auth.is_empty() && !auth.contains('@');
    }
    if cfg.allow_loopback_http {
        if let Some(rest) = u.strip_prefix("http://") {
            let auth = rest.split(['/', '?', '#']).next().unwrap_or("");
            if auth.contains('@') {
                return false;
            }
            let host = if let Some(h) = auth.strip_prefix('[') {
                h.split(']').next().unwrap_or("")
            } else {
                auth.split(':').next().unwrap_or("")
            };
            return matches!(host, "localhost" | "127.0.0.1" | "::1");
        }
    }
    false
}

/// Builds the exchange request for `subject_token` using `client_secret`.
pub fn build_request(cfg: &Config, subject_token: &str, client_secret: &str) -> Result<Request, Refused> {
    if subject_token.is_empty() {
        return Err(Refused(SUBJECT_MISSING));
    }
    if subject_token.len() > MAX_SUBJECT_BYTES
        || subject_token.bytes().any(|b| b <= b' ' || b == 0x7f)
    {
        return Err(Refused(SUBJECT_INVALID));
    }
    if !endpoint_ok(cfg) || cfg.client_id.is_empty() || cfg.audience.is_empty() || client_secret.is_empty() {
        return Err(Refused(UNAVAILABLE));
    }
    let mut pairs: Vec<(&str, &str)> = Vec::new();
    match cfg.style {
        Style::EntraObo => {
            pairs.push(("grant_type", "urn:ietf:params:oauth:grant-type:jwt-bearer"));
            pairs.push(("requested_token_use", "on_behalf_of"));
            pairs.push(("scope", &cfg.audience));
            pairs.push(("assertion", subject_token));
        }
        Style::Rfc8693 => {
            pairs.push(("grant_type", "urn:ietf:params:oauth:grant-type:token-exchange"));
            pairs.push(("subject_token", subject_token));
            pairs.push(("subject_token_type", "urn:ietf:params:oauth:token-type:access_token"));
            pairs.push(("requested_token_type", "urn:ietf:params:oauth:token-type:access_token"));
            pairs.push(("audience", &cfg.audience));
        }
    }
    pairs.push(("client_id", &cfg.client_id));
    pairs.push(("client_secret", client_secret));
    let body = pairs
        .iter()
        .map(|(k, v)| format!("{k}={}", enc(v)))
        .collect::<Vec<_>>()
        .join("&");
    Ok(Request {
        url: cfg.token_endpoint.clone(),
        content_type: "application/x-www-form-urlencoded".into(),
        body,
    })
}

/// Builds the gateway's own token request (OAuth client-credentials grant, no subject token) used for its probe
/// identity. Entra takes `scope=<audience>`; RFC 8693 style takes `audience`, a provider extension (not in RFC 6749):
/// an IdP that ignores it issues a token for another audience, which [`read_answer`] refuses closed (`exchange_denied`).
pub fn build_client_credentials_request(cfg: &Config, client_secret: &str) -> Result<Request, Refused> {
    if !endpoint_ok(cfg) || cfg.client_id.is_empty() || cfg.audience.is_empty() || client_secret.is_empty() {
        return Err(Refused(UNAVAILABLE));
    }
    let target = match cfg.style {
        Style::EntraObo => ("scope", cfg.audience.as_str()),
        Style::Rfc8693 => ("audience", cfg.audience.as_str()),
    };
    let pairs = [
        ("grant_type", "client_credentials"),
        target,
        ("client_id", cfg.client_id.as_str()),
        ("client_secret", client_secret),
    ];
    let body = pairs.iter().map(|(k, v)| format!("{k}={}", enc(v))).collect::<Vec<_>>().join("&");
    Ok(Request {
        url: cfg.token_endpoint.clone(),
        content_type: "application/x-www-form-urlencoded".into(),
        body,
    })
}

/// Validates the provider's answer. `now` is Unix seconds.
pub fn read_answer(cfg: &Config, status: u16, body: &str, now: u64) -> Result<Granted, Refused> {
    if body.len() > MAX_ANSWER_BYTES {
        return Err(Refused(UNAVAILABLE));
    }
    match status {
        200..=299 => {}
        400 | 401 | 403 => return Err(Refused(DENIED)),
        _ => return Err(Refused(UNAVAILABLE)),
    }
    let v: serde_json::Value = serde_json::from_str(body).map_err(|_| Refused(UNAVAILABLE))?;
    let token = v
        .get("access_token")
        .and_then(|t| t.as_str())
        .filter(|t| !t.is_empty())
        .ok_or(Refused(UNAVAILABLE))?;
    let ty = v.get("token_type").and_then(|t| t.as_str()).unwrap_or("");
    if !ty.eq_ignore_ascii_case("bearer") {
        return Err(Refused(UNAVAILABLE));
    }
    if cfg.style == Style::Rfc8693 {
        if let Some(it) = v.get("issued_token_type") {
            let ok = it.as_str().is_some_and(|s| {
                s == "urn:ietf:params:oauth:token-type:access_token" || s == "urn:ietf:params:oauth:token-type:jwt"
            });
            if !ok {
                return Err(Refused(UNAVAILABLE));
            }
        }
    }
    check_audience(cfg, &v, token)?;
    let secs = match v.get("expires_in") {
        Some(serde_json::Value::Number(n)) => n.as_u64(),
        Some(serde_json::Value::String(s)) => s.parse::<u64>().ok(),
        _ => None,
    }
    .filter(|n| (1..=MAX_EXPIRES_IN).contains(n))
    .ok_or(Refused(UNAVAILABLE))?;
    Ok(Granted { access_token: token.to_string(), expires_at: now.saturating_add(secs) })
}

fn resource_of(aud: &str) -> &str {
    aud.strip_suffix("/.default").unwrap_or(aud)
}

fn aud_matches(cfg: &Config, got: &str) -> bool {
    got == cfg.audience || got == resource_of(&cfg.audience)
}

fn check_audience(cfg: &Config, answer: &serde_json::Value, token: &str) -> Result<(), Refused> {
    use base64::Engine;
    let denied = Refused(DENIED);
    let any_match = |v: &serde_json::Value| match v {
        serde_json::Value::String(s) => aud_matches(cfg, s),
        serde_json::Value::Array(a) => a.iter().any(|x| x.as_str().is_some_and(|s| aud_matches(cfg, s))),
        _ => false,
    };
    for k in ["aud", "resource"] {
        if let Some(v) = answer.get(k) {
            if !any_match(v) {
                return Err(denied);
            }
        }
    }
    if let Some(sc) = answer.get("scope") {
        let res = resource_of(&cfg.audience);
        let ok = sc.as_str().is_some_and(|s| {
            s.split_whitespace().any(|t| aud_matches(cfg, t) || t.strip_prefix(res).is_some_and(|r| r.starts_with('/')))
        });
        if !ok {
            return Err(denied);
        }
    }
    let parts: Vec<&str> = token.split('.').collect();
    let claims = (parts.len() == 3)
        .then(|| base64::engine::general_purpose::URL_SAFE_NO_PAD.decode(parts[1].trim_end_matches('=')).ok())
        .flatten()
        .and_then(|b| serde_json::from_slice::<serde_json::Value>(&b).ok())
        .filter(|c| c.is_object());
    match claims {
        Some(c) => match c.get("aud") {
            Some(a) if any_match(a) => Ok(()),
            _ => Err(denied),
        },
        None if cfg.allow_opaque_token => Ok(()),
        None => Err(denied),
    }
}

fn parse_style(s: &str) -> Option<Style> {
    match s {
        "entra_obo" => Some(Style::EntraObo),
        "rfc8693" => Some(Style::Rfc8693),
        _ => None,
    }
}

fn parse_config(json: &str) -> Result<Config, Refused> {
    let v: serde_json::Value = serde_json::from_str(json).map_err(|_| Refused(UNAVAILABLE))?;
    let s = |k: &str| v.get(k).and_then(|x| x.as_str()).map(str::to_string);
    Ok(Config {
        style: s("style").as_deref().and_then(parse_style).ok_or(Refused(UNAVAILABLE))?,
        token_endpoint: s("token_endpoint").ok_or(Refused(UNAVAILABLE))?,
        client_id: s("client_id").ok_or(Refused(UNAVAILABLE))?,
        audience: s("audience").ok_or(Refused(UNAVAILABLE))?,
        allow_loopback_http: v.get("allow_loopback_http").and_then(|x| x.as_bool()).unwrap_or(false),
        allow_opaque_token: v.get("allow_opaque_token").and_then(|x| x.as_bool()).unwrap_or(false),
    })
}

fn refused_json(r: Refused) -> String {
    serde_json::json!({"ok": false, "code": r.0}).to_string()
}

/// JSON form of [`build_request`]: `config_json` has `style` (`entra_obo`|`rfc8693`), `token_endpoint`, `client_id`,
/// `audience`, optional `allow_loopback_http`. Returns `{"ok":true,"url","content_type","body"}` or `{"ok":false,"code"}`.
pub fn build_request_json(config_json: &str, subject_token: &str, client_secret: &str) -> String {
    match parse_config(config_json).and_then(|c| build_request(&c, subject_token, client_secret)) {
        Ok(r) => serde_json::json!({"ok": true, "url": r.url, "content_type": r.content_type, "body": r.body})
            .to_string(),
        Err(e) => refused_json(e),
    }
}

/// JSON form of [`build_client_credentials_request`] (same `config_json` and answer shape as [`build_request_json`]).
pub fn build_client_credentials_request_json(config_json: &str, client_secret: &str) -> String {
    match parse_config(config_json).and_then(|c| build_client_credentials_request(&c, client_secret)) {
        Ok(r) => serde_json::json!({"ok": true, "url": r.url, "content_type": r.content_type, "body": r.body})
            .to_string(),
        Err(e) => refused_json(e),
    }
}

/// JSON form of [`read_answer`]: `{"ok":true,"access_token","expires_at"}` or `{"ok":false,"code"}`.
pub fn read_answer_json(config_json: &str, status: u16, body: &str, now: u64) -> String {
    match parse_config(config_json).and_then(|c| read_answer(&c, status, body, now)) {
        Ok(g) => serde_json::json!({"ok": true, "access_token": g.access_token, "expires_at": g.expires_at})
            .to_string(),
        Err(e) => refused_json(e),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn cfg(style: Style) -> Config {
        Config {
            style,
            token_endpoint: "https://idp.example/token".into(),
            client_id: "gw".into(),
            audience: "api://down/.default".into(),
            allow_loopback_http: false,
            allow_opaque_token: false,
        }
    }

    fn jwt(aud: &str) -> String {
        use base64::Engine;
        let e = |s: &str| base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(s);
        format!("{}.{}.sig", e("{\"alg\":\"none\"}"), e(&format!("{{\"aud\":{aud}}}")))
    }

    fn ans(token: &str) -> String {
        format!(r#"{{"access_token":"{token}","token_type":"Bearer","expires_in":3600}}"#)
    }

    #[test]
    fn entra_request_uses_jwt_bearer_grant() {
        let r = build_request(&cfg(Style::EntraObo), "sub.tok", "s3").unwrap();
        assert!(r.body.contains("grant_type=urn%3Aietf%3Aparams%3Aoauth%3Agrant-type%3Ajwt-bearer"));
        assert!(r.body.contains("requested_token_use=on_behalf_of"));
        assert!(r.body.contains("scope=api%3A%2F%2Fdown%2F.default"));
        assert!(r.body.contains("assertion=sub.tok"));
        assert_eq!(r.content_type, "application/x-www-form-urlencoded");
    }

    #[test]
    fn rfc8693_request_uses_token_exchange_grant() {
        let r = build_request(&cfg(Style::Rfc8693), "sub.tok", "s3").unwrap();
        assert!(r.body.contains("grant_type=urn%3Aietf%3Aparams%3Aoauth%3Agrant-type%3Atoken-exchange"));
        assert!(r.body.contains("subject_token=sub.tok"));
        assert!(r.body.contains("subject_token_type=urn%3Aietf%3Aparams%3Aoauth%3Atoken-type%3Aaccess_token"));
        assert!(r.body.contains("audience=api%3A%2F%2Fdown%2F.default"));
    }

    #[test]
    fn subject_missing_and_invalid() {
        assert_eq!(build_request(&cfg(Style::EntraObo), "", "s").unwrap_err().code(), SUBJECT_MISSING);
        assert_eq!(build_request(&cfg(Style::EntraObo), "a b", "s").unwrap_err().code(), SUBJECT_INVALID);
    }

    fn ok_body() -> String {
        ans(&jwt(r#""api://down""#))
    }

    #[test]
    fn answer_ok_returns_token_and_expiry() {
        let b = ok_body();
        let g = read_answer(&cfg(Style::EntraObo), 200, &b, 1000).unwrap();
        assert_eq!(g, Granted { access_token: jwt(r#""api://down""#), expires_at: 4600 });
    }

    #[test]
    fn answer_without_expires_in_refused() {
        let b = format!(r#"{{"access_token":"{}","token_type":"Bearer"}}"#, jwt(r#""api://down""#));
        assert_eq!(read_answer(&cfg(Style::EntraObo), 200, &b, 1).unwrap_err().code(), UNAVAILABLE);
    }

    #[test]
    fn answer_non_bearer_type_refused() {
        let b = r#"{"access_token":"AT","token_type":"mac","expires_in":60}"#;
        assert!(read_answer(&cfg(Style::EntraObo), 200, b, 1).is_err());
        let b = r#"{"access_token":"AT","token_type":"Bearer","expires_in":60,"issued_token_type":"urn:x:refresh_token"}"#;
        assert!(read_answer(&cfg(Style::Rfc8693), 200, b, 1).is_err());
    }

    #[test]
    fn answer_400_is_denied() {
        let e = read_answer(&cfg(Style::EntraObo), 400, r#"{"error":"invalid_grant"}"#, 1).unwrap_err();
        assert_eq!(e.code(), DENIED);
    }

    #[test]
    fn answer_5xx_is_unavailable() {
        assert_eq!(read_answer(&cfg(Style::EntraObo), 503, "", 1).unwrap_err().code(), UNAVAILABLE);
    }

    #[test]
    fn answer_over_64k_unavailable() {
        let big = format!(r#"{{"access_token":"{}","token_type":"Bearer","expires_in":60}}"#, "a".repeat(70_000));
        assert_eq!(read_answer(&cfg(Style::EntraObo), 200, &big, 1).unwrap_err().code(), UNAVAILABLE);
    }

    #[test]
    fn non_https_endpoint_refused_unless_loopback_flag() {
        let mut c = cfg(Style::EntraObo);
        c.token_endpoint = "http://idp.example/token".into();
        assert!(build_request(&c, "t", "s").is_err());
        c.token_endpoint = "http://127.0.0.1:9/token".into();
        assert!(build_request(&c, "t", "s").is_err());
        c.allow_loopback_http = true;
        assert!(build_request(&c, "t", "s").is_ok());
        c.token_endpoint = "http://idp.example/token".into();
        assert!(build_request(&c, "t", "s").is_err());
        c.token_endpoint = "http://127.0.0.1@evil.example/token".into();
        assert!(build_request(&c, "t", "s").is_err());
    }

    #[test]
    fn secret_never_in_url() {
        let r = build_request(&cfg(Style::Rfc8693), "t", "TOPSECRET").unwrap();
        assert!(!r.url.contains("TOPSECRET"));
        assert!(r.body.contains("client_secret=TOPSECRET"));
    }

    #[test]
    fn json_wrappers() {
        let c = r#"{"style":"entra_obo","token_endpoint":"https://i/t","client_id":"g","audience":"a"}"#;
        assert!(build_request_json(c, "t", "s").contains(r#""ok":true"#));
        assert_eq!(build_request_json(c, "", "s"), r#"{"code":"exchange_subject_missing","ok":false}"#);
        assert!(read_answer_json(c, 200, &ans(&jwt(r#""a""#)), 5).contains(r#""expires_at":3605"#));
        assert!(read_answer_json("nope", 200, &ans("AT"), 5).contains("exchange_unavailable"));
    }

    fn code(r: Result<Granted, Refused>) -> &'static str {
        r.unwrap_err().code()
    }

    #[test]
    fn audience_checks() {
        let c = cfg(Style::EntraObo);
        assert_eq!(code(read_answer(&c, 200, &ans(&jwt(r#""api://other""#)), 1)), DENIED);
        assert!(read_answer(&c, 200, &ans(&jwt(r#""api://down""#)), 1).is_ok());
        assert!(read_answer(&c, 200, &ans(&jwt(r#"["x","api://down"]"#)), 1).is_ok());
        assert!(read_answer(&c, 200, &ans(&jwt(r#""api://down/.default""#)), 1).is_ok());
        assert_eq!(code(read_answer(&c, 200, &ans(&jwt(r#"["x"]"#)), 1)), DENIED);
    }

    #[test]
    fn adversarial_audiences_refused() {
        let c = cfg(Style::EntraObo);
        for bad in ["api://down.evil", "API://down", "api://DOWN", "api://down/", "api://down/.default/", "api://downx", " api://down", "api://down\\u0000"] {
            let t = jwt(&format!("\"{bad}\""));
            assert_eq!(code(read_answer(&c, 200, &ans(&t), 1)), DENIED, "audience {bad:?} must be refused");
        }
    }

    #[test]
    fn opaque_token_refused_unless_allowed() {
        let mut c = cfg(Style::Rfc8693);
        assert_eq!(code(read_answer(&c, 200, &ans("AT"), 1)), DENIED);
        c.allow_opaque_token = true;
        assert!(read_answer(&c, 200, &ans("AT"), 1).is_ok());
        let j = r#"{"allow_opaque_token":true,"style":"rfc8693","token_endpoint":"https://i/t","client_id":"g","audience":"a"}"#;
        assert!(read_answer_json(j, 200, &ans("AT"), 1).contains(r#""ok":true"#));
    }

    #[test]
    fn contradicting_fields_denied() {
        let mut c = cfg(Style::EntraObo);
        c.allow_opaque_token = true;
        let t = |extra: &str| format!(r#"{{"access_token":"AT","token_type":"Bearer","expires_in":60,{extra}}}"#);
        assert_eq!(code(read_answer(&c, 200, &t(r#""scope":"api://other/x""#), 1)), DENIED);
        assert!(read_answer(&c, 200, &t(r#""scope":"api://down/user_impersonation""#), 1).is_ok());
        assert_eq!(code(read_answer(&c, 200, &t(r#""aud":"zzz""#), 1)), DENIED);
        assert_eq!(code(read_answer(&c, 200, &t(r#""resource":["zzz"]"#), 1)), DENIED);
    }

    #[test]
    fn debug_redacts_secrets() {
        let r = build_request(&cfg(Style::EntraObo), "SUBJ", "TOPSECRET").unwrap();
        let d = format!("{r:?}");
        assert!(!d.contains("TOPSECRET") && !d.contains("SUBJ"));
        let g = Granted { access_token: "LIVETOKEN".into(), expires_at: 1 };
        assert!(!format!("{g:?}").contains("LIVETOKEN"));
    }

    #[test]
    fn https_userinfo_refused_with_code() {
        let mut c = cfg(Style::EntraObo);
        c.token_endpoint = "https://u:p@idp.example/t".into();
        assert_eq!(build_request(&c, "t", "s").unwrap_err().code(), UNAVAILABLE);
        c.token_endpoint = "http://idp.example/t".into();
        assert_eq!(build_request(&c, "t", "s").unwrap_err().code(), UNAVAILABLE);
    }

    #[test]
    fn encoding_of_special_characters() {
        let r = build_request(&cfg(Style::EntraObo), "a&b=c%d", "x&y=z%").unwrap();
        assert!(r.body.contains("assertion=a%26b%3Dc%25d"));
        assert!(r.body.contains("client_secret=x%26y%3Dz%25"));
        assert_eq!(r.body.matches('&').count(), 5);
    }

    #[test]
    fn answer_edge_cases() {
        let c = cfg(Style::EntraObo);
        let j = jwt(r#""api://down""#);
        let t = |e: &str| format!(r#"{{"access_token":"{j}","token_type":"Bearer",{e}}}"#);
        assert_eq!(code(read_answer(&c, 200, &t(r#""expires_in":0"#), 1)), UNAVAILABLE);
        assert_eq!(code(read_answer(&c, 200, &t(r#""expires_in":99999"#), 1)), UNAVAILABLE);
        assert_eq!(code(read_answer(&c, 200, &t(r#""x":1"#), 1)), UNAVAILABLE);
        assert_eq!(read_answer(&c, 200, &t(r#""expires_in":"60""#), 1).unwrap().expires_at, 61);
        assert_eq!(code(read_answer(&c, 200, r#"{"token_type":"Bearer","expires_in":60}"#, 1)), UNAVAILABLE);
        assert_eq!(code(read_answer(&c, 200, "not json", 1)), UNAVAILABLE);
        let mac = format!(r#"{{"access_token":"{j}","token_type":"mac","expires_in":60}}"#);
        assert_eq!(code(read_answer(&c, 200, &mac, 1)), UNAVAILABLE);
        for st in [401, 403] {
            assert_eq!(code(read_answer(&c, st, "", 1)), DENIED);
        }
        assert_eq!(code(read_answer(&c, 302, "", 1)), UNAVAILABLE);
        let g = read_answer(&c, 200, &t(r#""expires_in":60"#), u64::MAX).unwrap();
        assert_eq!(g.expires_at, u64::MAX);
    }

    #[test]
    fn client_credentials_request_entra_and_rfc() {
        let r = build_client_credentials_request(&cfg(Style::EntraObo), "s3").unwrap();
        assert!(r.body.contains("grant_type=client_credentials"));
        assert!(r.body.contains("scope=api%3A%2F%2Fdown%2F.default"));
        assert!(r.body.contains("client_id=gw") && r.body.contains("client_secret=s3"));
        assert!(!r.body.contains("assertion") && !r.body.contains("requested_token_use"));
        assert_eq!(r.content_type, "application/x-www-form-urlencoded");
        let r = build_client_credentials_request(&cfg(Style::Rfc8693), "s3").unwrap();
        assert!(r.body.contains("grant_type=client_credentials"));
        assert!(r.body.contains("audience=api%3A%2F%2Fdown%2F.default"));
        assert!(!r.body.contains("scope=") && !r.body.contains("subject_token"));
    }

    #[test]
    fn client_credentials_secret_never_in_url_and_https_only() {
        let r = build_client_credentials_request(&cfg(Style::Rfc8693), "TOPSECRET").unwrap();
        assert!(!r.url.contains("TOPSECRET") && r.body.contains("client_secret=TOPSECRET"));
        assert!(!format!("{r:?}").contains("TOPSECRET"));
        let mut c = cfg(Style::EntraObo);
        c.token_endpoint = "http://idp.example/token".into();
        assert_eq!(build_client_credentials_request(&c, "s").unwrap_err().code(), UNAVAILABLE);
        c.token_endpoint = "http://127.0.0.1:9/token".into();
        assert!(build_client_credentials_request(&c, "s").is_err());
        c.allow_loopback_http = true;
        assert!(build_client_credentials_request(&c, "s").is_ok());
        assert_eq!(build_client_credentials_request(&cfg(Style::EntraObo), "").unwrap_err().code(), UNAVAILABLE);
    }

    #[test]
    fn client_credentials_answer_uses_the_same_validator() {
        let c = cfg(Style::EntraObo);
        assert_eq!(code(read_answer(&c, 200, &ans(&jwt(r#""api://other""#)), 1)), DENIED);
        let j = r#"{"style":"entra_obo","token_endpoint":"https://i/t","client_id":"g","audience":"a"}"#;
        assert!(build_client_credentials_request_json(j, "s").contains(r#""ok":true"#));
        assert!(build_client_credentials_request_json(j, "").contains("exchange_unavailable"));
        assert!(build_client_credentials_request_json("nope", "s").contains("exchange_unavailable"));
    }

    #[test]
    fn empty_secret_or_client_id_unavailable() {
        let c = cfg(Style::EntraObo);
        assert_eq!(build_request(&c, "t", "").unwrap_err().code(), UNAVAILABLE);
        let mut c2 = cfg(Style::EntraObo);
        c2.client_id.clear();
        assert_eq!(build_request(&c2, "t", "s").unwrap_err().code(), UNAVAILABLE);
    }
}
