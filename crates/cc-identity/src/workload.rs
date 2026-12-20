//! Workload identity: callers running in a cloud authenticate without a stored secret.
//!
//! **AWS IAM** (the Vault pattern). The caller presigns an STS `GetCallerIdentity` request with its role credentials
//! and sends the method, URL, body and headers. [`aws_check_request`] decides whether the request may be replayed to
//! AWS at all: only `https://sts.<region>.amazonaws.com/` (a regional endpoint; the global one and any other host are
//! refused), method POST, the exact `GetCallerIdentity` body, a SigV4 `Authorization` for service `sts` in the
//! endpoint's region, a signed `X-CC-Audience` header equal to this installation's audience (a request presigned for
//! another service cannot be replayed here), and an `X-Amz-Date` within [`MAX_AGE_SECONDS`]. Only the headers STS
//! needs are forwarded. The host replays that request and hands the XML answer to [`aws_identity`], which parses the
//! ARN (an assumed-role ARN becomes the role ARN plus the session name). AWS's answer is the proof: nothing the
//! caller sent is believed about who they are.
//!
//! **OIDC workload tokens** (Entra managed identity / workload tokens, GCP ID tokens) are validated by
//! [`crate::jwt::validate`]; this module only matches the verified subject.
//!
//! [`resolve`] picks the admin-configured mapping (role ARN or issuer + subject pattern to a service principal and
//! workspace). Zero or conflicting matches are refusals. A pattern may use `*` for any run of characters; a bare `*`
//! is never accepted as a mapping.
use crate::xml::Doc;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

/// How old a presigned request may be, in seconds (AWS itself allows 5 minutes).
pub const MAX_AGE_SECONDS: i64 = 300;
/// The exact request body of `GetCallerIdentity`.
pub const BODY: &str = "Action=GetCallerIdentity&Version=2011-06-15";
/// The header that binds a presigned request to this installation.
pub const AUDIENCE_HEADER: &str = "x-cc-audience";
const STS_NS: &str = "https://sts.amazonaws.com/doc/2011-06-15/";
const MAX_HEADER: usize = 4096;

/// A request the host may replay.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Replay {
    /// The URL to POST to.
    pub url: String,
    /// The headers to send (name, value), lowercased names.
    pub headers: Vec<(String, String)>,
    /// The body.
    pub body: String,
    /// The region of the endpoint.
    pub region: String,
    /// SHA-256 hex of the SigV4 signature: the replay-cache key (one presigned request, one use).
    pub request_id: String,
}

fn region_ok(r: &str) -> bool {
    // us-east-1, eu-west-2, ap-southeast-1, us-gov-west-1, ...
    let parts: Vec<&str> = r.split('-').collect();
    if parts.len() < 3 || parts.len() > 4 {
        return false;
    }
    let last = parts[parts.len() - 1];
    parts[0].len() == 2
        && parts[0].bytes().all(|b| b.is_ascii_lowercase())
        && parts[1..parts.len() - 1].iter().all(|p| !p.is_empty() && p.bytes().all(|b| b.is_ascii_lowercase()))
        && !last.is_empty()
        && last.len() <= 2
        && last.bytes().all(|b| b.is_ascii_digit())
}

/// The region of `https://sts.<region>.amazonaws.com/` and nothing else (no port, user, query, fragment).
fn sts_region(url: &str) -> Option<String> {
    let rest = url.strip_prefix("https://")?;
    let (host, path) = match rest.split_once('/') {
        Some((h, p)) => (h, p),
        None => (rest, ""),
    };
    if !path.is_empty() {
        return None;
    }
    let region = host.strip_prefix("sts.")?.strip_suffix(".amazonaws.com")?;
    region_ok(region).then(|| region.to_string())
}

fn header<'a>(headers: &'a [(String, String)], name: &str) -> Option<&'a str> {
    let mut found = headers.iter().filter(|(n, _)| n.eq_ignore_ascii_case(name));
    let first = found.next()?;
    if found.next().is_some() {
        return None; // a repeated header is ambiguous
    }
    Some(first.1.as_str())
}

fn amz_time(s: &str) -> Option<i64> {
    // 20240501T120000Z
    let b = s.as_bytes();
    if b.len() != 16 || b[8] != b'T' || b[15] != b'Z' {
        return None;
    }
    let iso = format!("{}-{}-{}T{}:{}:{}Z", &s[0..4], &s[4..6], &s[6..8], &s[9..11], &s[11..13], &s[13..15]);
    crate::saml::parse_time(&iso)
}

/// Decide whether a presigned request may be replayed to STS.
pub fn aws_check_request(
    method: &str,
    url: &str,
    body: &str,
    headers: &[(String, String)],
    audience: &str,
    now: i64,
) -> Result<Replay, &'static str> {
    if audience.is_empty() {
        return Err("no_audience");
    }
    if method != "POST" {
        return Err("bad_method");
    }
    let region = sts_region(url).ok_or("bad_endpoint")?;
    if body != BODY {
        return Err("bad_body");
    }
    for (n, v) in headers {
        if v.len() > MAX_HEADER || n.len() > 128 || v.bytes().any(|b| b < 0x20 || b == 0x7f) {
            return Err("bad_header");
        }
    }
    let auth = header(headers, "authorization").ok_or("missing_authorization")?;
    let amz_date = header(headers, "x-amz-date").ok_or("missing_date")?;
    let signed_at = amz_time(amz_date).ok_or("bad_date")?;
    if (now - signed_at).abs() > MAX_AGE_SECONDS {
        return Err("stale_request");
    }
    let rest = auth.strip_prefix("AWS4-HMAC-SHA256 ").ok_or("bad_authorization")?;
    let (mut cred, mut signed, mut sig) = (None, None, None);
    for part in rest.split(',') {
        let part = part.trim();
        if let Some(v) = part.strip_prefix("Credential=") {
            cred = Some(v);
        } else if let Some(v) = part.strip_prefix("SignedHeaders=") {
            signed = Some(v);
        } else if let Some(v) = part.strip_prefix("Signature=") {
            sig = Some(v);
        } else {
            return Err("bad_authorization");
        }
    }
    let (cred, signed, sig) = (
        cred.ok_or("bad_authorization")?,
        signed.ok_or("bad_authorization")?,
        sig.ok_or("bad_authorization")?,
    );
    // Credential=AKID/20240501/us-east-1/sts/aws4_request
    let scope: Vec<&str> = cred.split('/').collect();
    if scope.len() != 5 || scope[4] != "aws4_request" || scope[3] != "sts" {
        return Err("bad_scope");
    }
    if scope[2] != region || scope[1] != &amz_date[..8] {
        return Err("bad_scope");
    }
    if sig.len() != 64 || !sig.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)) {
        return Err("bad_authorization");
    }
    let signed: Vec<&str> = signed.split(';').collect();
    for need in ["host", "x-amz-date", AUDIENCE_HEADER] {
        if !signed.contains(&need) {
            return Err("audience_not_signed");
        }
    }
    for s in &signed {
        if !matches!(*s, "host" | "x-amz-date" | AUDIENCE_HEADER | "content-type" | "x-amz-security-token" | "content-length") {
            return Err("unsupported_signed_header");
        }
    }
    let got = header(headers, AUDIENCE_HEADER).ok_or("wrong_audience")?;
    if got != audience {
        return Err("wrong_audience");
    }
    let token = header(headers, "x-amz-security-token");
    if token.is_some() && !signed.contains(&"x-amz-security-token") {
        return Err("unsigned_token");
    }
    let mut out: Vec<(String, String)> = Vec::new();
    for name in ["authorization", "x-amz-date", "x-amz-security-token", "content-type", AUDIENCE_HEADER] {
        if let Some(v) = header(headers, name) {
            out.push((name.to_string(), v.to_string()));
        }
    }
    if let Some(ct) = header(headers, "content-type") {
        if !ct.starts_with("application/x-www-form-urlencoded") {
            return Err("bad_header");
        }
    }
    let request_id: String = Sha256::digest(sig.as_bytes()).iter().map(|b| format!("{b:02x}")).collect();
    Ok(Replay { url: url.to_string(), headers: out, body: BODY.to_string(), region, request_id })
}

/// What STS says the caller is.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct AwsIdentity {
    /// The ARN as STS returned it.
    pub arn: String,
    /// The 12-digit account.
    pub account: String,
    /// `assumed_role` or `user`.
    pub kind: &'static str,
    /// For an assumed role: `arn:<partition>:iam::<account>:role/<name>` (the form an admin configures).
    pub role_arn: Option<String>,
    /// For an assumed role: the session name.
    pub session: Option<String>,
}

/// Parse the `GetCallerIdentity` XML answer.
pub fn aws_identity(xml: &str) -> Result<AwsIdentity, &'static str> {
    let d = Doc::parse(xml).map_err(|_| "malformed")?;
    if !d.is(0, STS_NS, "GetCallerIdentityResponse") {
        return Err("malformed");
    }
    let res = d.kid(0, STS_NS, "GetCallerIdentityResult").ok_or("malformed")?;
    let get = |n: &str| d.kid(res, STS_NS, n).map(|e| d.text(e).trim().to_string());
    let arn = get("Arn").filter(|s| !s.is_empty()).ok_or("malformed")?;
    let account = get("Account").ok_or("malformed")?;
    if account.len() != 12 || !account.bytes().all(|b| b.is_ascii_digit()) {
        return Err("malformed");
    }
    // arn:partition:service::account:resource
    let parts: Vec<&str> = arn.splitn(6, ':').collect();
    if parts.len() != 6 || parts[0] != "arn" || !matches!(parts[1], "aws" | "aws-us-gov") || !parts[3].is_empty() {
        return Err("bad_arn");
    }
    if parts[4] != account {
        return Err("bad_arn");
    }
    let (partition, service, resource) = (parts[1], parts[2], parts[5]);
    if arn.bytes().any(|b| b < 0x21 || b > 0x7e) {
        return Err("bad_arn");
    }
    match (service, resource.split_once('/')) {
        ("sts", Some(("assumed-role", tail))) => {
            let (role, session) = tail.split_once('/').ok_or("bad_arn")?;
            if role.is_empty() || session.is_empty() || session.contains('/') {
                return Err("bad_arn");
            }
            Ok(AwsIdentity {
                role_arn: Some(format!("arn:{partition}:iam::{account}:role/{role}")),
                session: Some(session.to_string()),
                kind: "assumed_role",
                arn,
                account,
            })
        }
        ("iam", Some(("user", _))) => Ok(AwsIdentity { kind: "user", role_arn: None, session: None, arn, account }),
        _ => Err("bad_arn"),
    }
}

/// `*`-glob match (`*` is any run of characters, including none; everything else literal).
pub fn glob(pattern: &str, text: &str) -> bool {
    let p: Vec<char> = pattern.chars().collect();
    let t: Vec<char> = text.chars().collect();
    let (mut pi, mut ti, mut star, mut mark) = (0usize, 0usize, None::<usize>, 0usize);
    while ti < t.len() {
        if pi < p.len() && p[pi] == '*' {
            star = Some(pi);
            mark = ti;
            pi += 1;
        } else if pi < p.len() && p[pi] == t[ti] {
            pi += 1;
            ti += 1;
        } else if let Some(s) = star {
            pi = s + 1;
            mark += 1;
            ti = mark;
        } else {
            return false;
        }
    }
    while pi < p.len() && p[pi] == '*' {
        pi += 1;
    }
    pi == p.len()
}

/// An admin-configured mapping.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Mapping {
    /// The mapping's id.
    pub mapping_id: String,
    /// `aws_iam` or `oidc`.
    pub provider: String,
    /// `aws_iam`: the role ARN (exact). `oidc`: the subject pattern.
    #[serde(rename = "match")]
    pub matcher: String,
    /// `aws_iam`: a pattern for the session name (absent: any). `oidc`: unused.
    #[serde(default)]
    pub session_match: Option<String>,
    /// `oidc`: the issuer (exact). `aws_iam`: unused.
    #[serde(default)]
    pub issuer: Option<String>,
    /// `oidc`: the audience (exact). `aws_iam`: unused.
    #[serde(default)]
    pub audience: Option<String>,
    /// The service principal the identity becomes.
    pub principal_id: String,
    /// The workspace the token is for.
    pub workspace_id: String,
}

/// A verified workload identity.
#[derive(Debug, Clone, Deserialize)]
#[serde(tag = "provider", rename_all = "snake_case", deny_unknown_fields)]
pub enum Identity {
    /// An assumed AWS role.
    AwsIam {
        /// `arn:aws:iam::<account>:role/<name>`.
        role_arn: String,
        /// The session name.
        session: String,
    },
    /// A validated OIDC token.
    Oidc {
        /// The issuer.
        issuer: String,
        /// The audience the token was validated for.
        audience: String,
        /// The subject (`sub` or `oid`, as configured per mapping by the host's choice of claim).
        subject: String,
    },
}

/// Why a mapping is not acceptable.
pub fn check_mapping(m: &Mapping) -> Result<(), &'static str> {
    if m.matcher.is_empty() || m.matcher.len() > 512 || m.matcher.chars().all(|c| c == '*') {
        return Err("bad_match");
    }
    if m.principal_id.is_empty() || m.workspace_id.is_empty() {
        return Err("bad_target");
    }
    match m.provider.as_str() {
        "aws_iam" => {
            let ok = m.matcher.starts_with("arn:aws:iam::") || m.matcher.starts_with("arn:aws-us-gov:iam::");
            let parts: Vec<&str> = m.matcher.splitn(6, ':').collect();
            if !ok || parts.len() != 6 || parts[4].len() != 12 || !parts[4].bytes().all(|b| b.is_ascii_digit()) {
                return Err("bad_match");
            }
            if !parts[5].starts_with("role/") || parts[5].len() <= 5 || m.matcher.contains('*') {
                return Err("bad_match"); // the role itself is exact: only the session name may be a pattern
            }
            if m.session_match.as_deref().is_some_and(|s| s.is_empty() || s.len() > 128) {
                return Err("bad_match");
            }
            Ok(())
        }
        "oidc" => {
            if m.issuer.as_deref().is_none_or(|i| !i.starts_with("https://")) {
                return Err("bad_issuer");
            }
            if m.audience.as_deref().is_none_or(str::is_empty) {
                return Err("bad_audience");
            }
            Ok(())
        }
        _ => Err("bad_provider"),
    }
}

/// Pick the mapping for `identity`. Several matching mappings to different targets are `ambiguous_mapping`.
pub fn resolve<'a>(identity: &Identity, mappings: &'a [Mapping]) -> Result<&'a Mapping, &'static str> {
    let mut hits: Vec<&Mapping> = Vec::new();
    for m in mappings {
        if check_mapping(m).is_err() {
            continue;
        }
        let hit = match identity {
            Identity::AwsIam { role_arn, session } => {
                m.provider == "aws_iam"
                    && &m.matcher == role_arn
                    && m.session_match.as_deref().is_none_or(|p| glob(p, session))
            }
            Identity::Oidc { issuer, audience, subject } => {
                m.provider == "oidc"
                    && m.issuer.as_deref() == Some(issuer.as_str())
                    && m.audience.as_deref() == Some(audience.as_str())
                    && glob(&m.matcher, subject)
            }
        };
        if hit {
            hits.push(m);
        }
    }
    let first = hits.first().ok_or("no_mapping")?;
    if hits.iter().any(|h| h.principal_id != first.principal_id || h.workspace_id != first.workspace_id) {
        return Err("ambiguous_mapping");
    }
    Ok(first)
}

#[cfg(test)]
mod tests {
    use super::*;

    const NOW: i64 = 1_700_000_000; // 2023-11-14T22:13:20Z
    const URL: &str = "https://sts.us-east-1.amazonaws.com/";
    const AUD: &str = "https://cc.example.com";

    fn hdrs() -> Vec<(String, String)> {
        let sig = "a".repeat(64);
        vec![
            ("Authorization".into(), format!("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20231114/us-east-1/sts/aws4_request, SignedHeaders=content-type;host;x-amz-date;x-amz-security-token;x-cc-audience, Signature={sig}")),
            ("X-Amz-Date".into(), "20231114T221320Z".into()),
            ("X-Amz-Security-Token".into(), "tok".into()),
            ("Content-Type".into(), "application/x-www-form-urlencoded; charset=utf-8".into()),
            ("X-Cc-Audience".into(), AUD.into()),
            ("User-Agent".into(), "aws-sdk".into()),
            ("X-Forwarded-For".into(), "1.2.3.4".into()),
        ]
    }

    fn check(url: &str, h: &[(String, String)]) -> Result<Replay, &'static str> {
        aws_check_request("POST", url, BODY, h, AUD, NOW)
    }

    #[test]
    fn a_wellformed_regional_request_is_replayable_with_only_the_needed_headers() {
        let r = check(URL, &hdrs()).unwrap();
        assert_eq!(r.region, "us-east-1");
        assert_eq!(r.url, URL);
        assert_eq!(r.body, BODY);
        let names: Vec<&str> = r.headers.iter().map(|(n, _)| n.as_str()).collect();
        assert_eq!(names, ["authorization", "x-amz-date", "x-amz-security-token", "content-type", "x-cc-audience"]);
        assert_eq!(r.request_id.len(), 64);
        // other regions, GovCloud
        assert!(check("https://sts.eu-west-2.amazonaws.com/", &mut_scope(hdrs(), "eu-west-2")).is_ok());
        assert!(check("https://sts.us-gov-west-1.amazonaws.com", &mut_scope(hdrs(), "us-gov-west-1")).is_ok());
    }

    fn mut_scope(mut h: Vec<(String, String)>, region: &str) -> Vec<(String, String)> {
        h[0].1 = h[0].1.replace("us-east-1", region);
        h
    }

    #[test]
    fn only_regional_sts_endpoints_over_https() {
        for bad in [
            "https://sts.amazonaws.com/",
            "http://sts.us-east-1.amazonaws.com/",
            "https://sts.us-east-1.amazonaws.com.evil.com/",
            "https://evil.com/sts.us-east-1.amazonaws.com/",
            "https://sts.us-east-1.amazonaws.com:8443/",
            "https://u@sts.us-east-1.amazonaws.com/",
            "https://sts.us-east-1.amazonaws.com/?x=1",
            "https://sts.us-east-1.amazonaws.com/path",
            "https://sts.us-east-1.amazonaws.com#frag",
            "https://xsts.us-east-1.amazonaws.com/",
            "https://sts.us-east-1.amazonaws.com.cn/",
            "https://sts.localhost/",
            "https://169.254.169.254/",
            "https://sts.1.amazonaws.com/",
            "https://sts.Us-East-1.amazonaws.com/",
        ] {
            assert_eq!(check(bad, &hdrs()), Err("bad_endpoint"), "{bad}");
        }
    }

    #[test]
    fn method_body_audience_age_scope_and_headers() {
        assert_eq!(aws_check_request("GET", URL, BODY, &hdrs(), AUD, NOW), Err("bad_method"));
        assert_eq!(aws_check_request("POST", URL, "Action=AssumeRole", &hdrs(), AUD, NOW), Err("bad_body"));
        assert_eq!(aws_check_request("POST", URL, &format!("{BODY}&x=1"), &hdrs(), AUD, NOW), Err("bad_body"));
        assert_eq!(aws_check_request("POST", URL, BODY, &hdrs(), "https://other.example.com", NOW), Err("wrong_audience"));
        assert_eq!(aws_check_request("POST", URL, BODY, &hdrs(), "", NOW), Err("no_audience"));
        assert_eq!(aws_check_request("POST", URL, BODY, &hdrs(), AUD, NOW + 400), Err("stale_request"));
        assert_eq!(aws_check_request("POST", URL, BODY, &hdrs(), AUD, NOW - 400), Err("stale_request"));
        // audience header not signed
        let mut h = hdrs();
        h[0].1 = h[0].1.replace(";x-cc-audience", "");
        assert_eq!(check(URL, &h), Err("audience_not_signed"));
        // no audience header sent
        let h: Vec<_> = hdrs().into_iter().filter(|(n, _)| n != "X-Cc-Audience").collect();
        assert_eq!(check(URL, &h), Err("wrong_audience"));
        // credential scope for another service / region / date
        let mut h = hdrs();
        h[0].1 = h[0].1.replace("/sts/", "/s3/");
        assert_eq!(check(URL, &h), Err("bad_scope"));
        let mut h = hdrs();
        h[0].1 = h[0].1.replace("us-east-1", "eu-west-1");
        assert_eq!(check(URL, &h), Err("bad_scope"));
        let mut h = hdrs();
        h[0].1 = h[0].1.replace("20231114/", "20231113/");
        assert_eq!(check(URL, &h), Err("bad_scope"));
        // a signed header we would not forward
        let mut h = hdrs();
        h[0].1 = h[0].1.replace("x-cc-audience", "x-cc-audience;x-evil");
        assert_eq!(check(URL, &h), Err("unsupported_signed_header"));
        // a security token that is not signed; a repeated authorization header; control characters
        let mut h = hdrs();
        h[0].1 = h[0].1.replace(";x-amz-security-token", "");
        assert_eq!(check(URL, &h), Err("unsigned_token"));
        let mut h = hdrs();
        h.push(h[0].clone());
        assert_eq!(check(URL, &h), Err("missing_authorization"));
        let mut h = hdrs();
        h[4].1 = "https://cc.example.com\r\nX-Evil: 1".into();
        assert_eq!(check(URL, &h), Err("bad_header"));
        let mut h = hdrs();
        h[0].1 = "Bearer abc".into();
        assert_eq!(check(URL, &h), Err("bad_authorization"));
        let mut h = hdrs();
        h[3].1 = "text/plain".into();
        assert_eq!(check(URL, &h), Err("bad_header"));
    }

    fn sts_xml(arn: &str, account: &str) -> String {
        format!("<GetCallerIdentityResponse xmlns=\"{STS_NS}\"><GetCallerIdentityResult><Arn>{arn}</Arn><UserId>AROAEXAMPLE:sess</UserId><Account>{account}</Account></GetCallerIdentityResult><ResponseMetadata><RequestId>r</RequestId></ResponseMetadata></GetCallerIdentityResponse>")
    }

    #[test]
    fn identity_parsing_normalises_assumed_roles() {
        let i = aws_identity(&sts_xml("arn:aws:sts::123456789012:assumed-role/agent-role/session-1", "123456789012")).unwrap();
        assert_eq!(i.kind, "assumed_role");
        assert_eq!(i.role_arn.as_deref(), Some("arn:aws:iam::123456789012:role/agent-role"));
        assert_eq!(i.session.as_deref(), Some("session-1"));
        let u = aws_identity(&sts_xml("arn:aws:iam::123456789012:user/alice", "123456789012")).unwrap();
        assert_eq!(u.kind, "user");
        assert_eq!(u.role_arn, None);
    }

    #[test]
    fn identity_parsing_refuses_odd_answers() {
        for bad in [
            sts_xml("arn:aws:sts::123456789012:assumed-role/r/s", "999999999999"),
            sts_xml("arn:aws:sts::123456789012:assumed-role/r", "123456789012"),
            sts_xml("arn:aws:sts::123456789012:federated-user/x", "123456789012"),
            sts_xml("arn:evil:sts::123456789012:assumed-role/r/s", "123456789012"),
            sts_xml("arn:aws:iam::123456789012:root", "123456789012"),
            sts_xml("arn:aws:sts::123456789012:assumed-role/r/s", "12345"),
            "<GetCallerIdentityResponse/>".to_string(),
            "<!DOCTYPE a><a/>".to_string(),
            "<ErrorResponse xmlns=\"https://sts.amazonaws.com/doc/2011-06-15/\"><Error><Code>SignatureDoesNotMatch</Code></Error></ErrorResponse>".to_string(),
            "".to_string(),
        ] {
            assert!(aws_identity(&bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn glob_matching() {
        assert!(glob("abc", "abc"));
        assert!(glob("a*c", "abbbc"));
        assert!(glob("*", ""));
        assert!(glob("job-*-x", "job-42-x"));
        assert!(!glob("job-*-x", "job-42-y"));
        assert!(!glob("abc", "abcd"));
        assert!(glob("a*b*c", "aXbYc"));
        assert!(!glob("a*b*c", "aXbY"));
    }

    fn aws_map(id: &str, role: &str, session: Option<&str>, principal: &str) -> Mapping {
        Mapping { mapping_id: id.into(), provider: "aws_iam".into(), matcher: role.into(), session_match: session.map(Into::into), issuer: None, audience: None, principal_id: principal.into(), workspace_id: "ws_a".into() }
    }

    fn oidc_map(id: &str, subject: &str, principal: &str) -> Mapping {
        Mapping { mapping_id: id.into(), provider: "oidc".into(), matcher: subject.into(), session_match: None, issuer: Some("https://accounts.google.com".into()), audience: Some("cc".into()), principal_id: principal.into(), workspace_id: "ws_a".into() }
    }

    #[test]
    fn arn_mapping() {
        let role = "arn:aws:iam::123456789012:role/agent-role";
        let ms = vec![aws_map("m1", role, Some("ci-*"), "sp_1"), aws_map("m2", "arn:aws:iam::123456789012:role/other", None, "sp_2")];
        let id = |s: &str| Identity::AwsIam { role_arn: role.into(), session: s.into() };
        assert_eq!(resolve(&id("ci-77"), &ms).unwrap().mapping_id, "m1");
        assert_eq!(resolve(&id("laptop"), &ms), Err("no_mapping"));
        assert_eq!(resolve(&Identity::AwsIam { role_arn: "arn:aws:iam::999999999999:role/agent-role".into(), session: "ci-1".into() }, &ms), Err("no_mapping"));
        // two mappings to different targets are ambiguous; to the same target they are not
        let mut two = ms.clone();
        two.push(aws_map("m3", role, None, "sp_9"));
        assert_eq!(resolve(&id("ci-1"), &two), Err("ambiguous_mapping"));
        let mut same = ms.clone();
        same.push(aws_map("m3", role, None, "sp_1"));
        assert!(resolve(&id("ci-1"), &same).is_ok());
    }

    #[test]
    fn oidc_mapping_needs_issuer_audience_and_subject() {
        let ms = vec![oidc_map("g1", "1234567890*", "sp_g")];
        let id = |iss: &str, aud: &str, sub: &str| Identity::Oidc { issuer: iss.into(), audience: aud.into(), subject: sub.into() };
        assert!(resolve(&id("https://accounts.google.com", "cc", "1234567890123"), &ms).is_ok());
        assert_eq!(resolve(&id("https://evil.example.com", "cc", "1234567890123"), &ms), Err("no_mapping"));
        assert_eq!(resolve(&id("https://accounts.google.com", "other", "1234567890123"), &ms), Err("no_mapping"));
        assert_eq!(resolve(&id("https://accounts.google.com", "cc", "999"), &ms), Err("no_mapping"));
        // an AWS identity never matches an oidc mapping and the reverse
        assert_eq!(resolve(&Identity::AwsIam { role_arn: "1234567890".into(), session: "s".into() }, &ms), Err("no_mapping"));
    }

    #[test]
    fn mapping_validation() {
        let good = aws_map("m", "arn:aws:iam::123456789012:role/r", Some("*-ci"), "sp");
        assert!(check_mapping(&good).is_ok());
        for bad in [
            aws_map("m", "*", None, "sp"),
            aws_map("m", "arn:aws:iam::123456789012:role/*", None, "sp"),
            aws_map("m", "arn:aws:iam::123456789012:user/x", None, "sp"),
            aws_map("m", "arn:aws:iam::12345:role/r", None, "sp"),
            aws_map("m", "arn:aws:sts::123456789012:assumed-role/r/s", None, "sp"),
            aws_map("m", "arn:aws:iam::123456789012:role/r", Some(""), "sp"),
            aws_map("m", "arn:aws:iam::123456789012:role/r", None, ""),
        ] {
            assert!(check_mapping(&bad).is_err());
        }
        let mut o = oidc_map("o", "*", "sp");
        assert_eq!(check_mapping(&o), Err("bad_match"));
        o.matcher = "abc".into();
        o.issuer = Some("http://x".into());
        assert_eq!(check_mapping(&o), Err("bad_issuer"));
        o.issuer = Some("https://x".into());
        o.audience = None;
        assert_eq!(check_mapping(&o), Err("bad_audience"));
        o.provider = "azure".into();
        assert_eq!(check_mapping(&o), Err("bad_provider"));
    }
}
