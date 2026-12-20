//! OpenID Connect ID-token validation: a compact JWS signed with RS256 by a key of the provider's JWKS.
//!
//! Order of checks (the first failure is the reason): shape and a header without `crit` (`malformed`), `alg` (`unsupported_alg`, RS256 only), key
//! (`unknown_kid`), signature (`bad_signature`), then the claims: `iss` exact (`wrong_issuer`), `aud` equal to or an
//! array containing the client id (`wrong_audience`), `exp` (valid only while `exp > now - 60`; a missing `exp` is
//! expired), `nbf` / `iat` (`not_yet_valid` when either is `> now + 60`), `nonce` (`nonce_mismatch`, only when one is
//! requested). No I/O: the host fetches and caches the JWKS and passes it in.
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine;
use ring::signature::{RsaPublicKeyComponents, RSA_PKCS1_2048_8192_SHA256};
use serde::Serialize;
use serde_json::{Map, Value};

/// Clock skew allowed on `exp`, `nbf` and `iat`, in seconds.
pub const SKEW_SECONDS: i64 = 60;

/// Why a token is not valid.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Invalid {
    /// Not three base64url segments of JSON, a header with `crit`, or a claim of the wrong type.
    Malformed,
    /// A header `alg` other than `RS256`.
    UnsupportedAlg,
    /// No RSA signing key in the JWKS has the header's `kid`.
    UnknownKid,
    /// The signature does not verify with that key.
    BadSignature,
    /// `iss` is not exactly the configured issuer.
    WrongIssuer,
    /// `aud` is not, and does not contain, the client id.
    WrongAudience,
    /// `exp` is more than the skew in the past (or missing).
    Expired,
    /// `nbf` or `iat` is more than the skew in the future.
    NotYetValid,
    /// A nonce was requested and the token's differs (or is missing).
    NonceMismatch,
}

/// The claims a host may use; every other claim of the token is dropped.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Claims {
    /// The subject (always present).
    pub sub: String,
    /// The provider's immutable object id (Entra `oid`).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub oid: Option<String>,
    /// The email address, when the token carries one.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub email: Option<String>,
    /// The display name.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub name: Option<String>,
    /// The sign-in name.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub preferred_username: Option<String>,
    /// The group ids, when the token carries them.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub groups: Option<Vec<String>>,
    /// The authentication methods (`amr`), when the token carries them.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub amr: Option<Vec<String>>,
    /// The authentication context class (`acr`), when the token carries one.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub acr: Option<String>,
}

/// What the token must satisfy.
pub struct Expect<'a> {
    /// The configured issuer, compared exactly.
    pub issuer: &'a str,
    /// The client id the audience must name.
    pub audience: &'a str,
    /// The nonce sent with the authorization request, when there was one.
    pub nonce: Option<&'a str>,
    /// The current time, unix seconds.
    pub now: i64,
}

fn decode(segment: &str) -> Result<Vec<u8>, Invalid> {
    URL_SAFE_NO_PAD
        .decode(segment)
        .map_err(|_| Invalid::Malformed)
}

fn json_object(segment: &str) -> Result<Map<String, Value>, Invalid> {
    match serde_json::from_slice(&decode(segment)?) {
        Ok(Value::Object(m)) => Ok(m),
        _ => Err(Invalid::Malformed),
    }
}

/// The big-endian integer without leading zero bytes (ring wants the minimal encoding).
fn minimal(bytes: &[u8]) -> &[u8] {
    let start = bytes.iter().position(|b| *b != 0).unwrap_or(bytes.len());
    &bytes[start..]
}

/// The `(n, e)` of the RSA signing key with this `kid`, decoded.
fn find_key(jwks: &Value, kid: &str) -> Option<(Vec<u8>, Vec<u8>)> {
    let keys = jwks.get("keys")?.as_array()?;
    let key = keys.iter().find(|k| {
        k.get("kid").and_then(Value::as_str) == Some(kid)
            && k.get("kty").and_then(Value::as_str) == Some("RSA")
            && k.get("use").is_none_or(|u| u.as_str() == Some("sig"))
            && k.get("alg").is_none_or(|a| a.as_str() == Some("RS256"))
    })?;
    let n = URL_SAFE_NO_PAD.decode(key.get("n")?.as_str()?).ok()?;
    let e = URL_SAFE_NO_PAD.decode(key.get("e")?.as_str()?).ok()?;
    Some((n, e))
}

/// Which way a fractional date is rounded: always toward refusing the token.
#[derive(Clone, Copy)]
enum Round {
    /// `exp`: an earlier expiry.
    Down,
    /// `nbf`, `iat`: a later start.
    Up,
}

/// A numeric date claim: absent is `Ok(None)`, a non-number is malformed.
fn date(claims: &Map<String, Value>, name: &str, round: Round) -> Result<Option<i64>, Invalid> {
    match claims.get(name) {
        None | Some(Value::Null) => Ok(None),
        Some(v) => v
            .as_i64()
            .or_else(|| {
                v.as_f64().filter(|f| f.is_finite()).map(|f| match round {
                    Round::Down => f.floor() as i64,
                    Round::Up => f.ceil() as i64,
                })
            })
            .map(Some)
            .ok_or(Invalid::Malformed),
    }
}

fn text(claims: &Map<String, Value>, name: &str) -> Result<Option<String>, Invalid> {
    match claims.get(name) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(s)) => Ok(Some(s.clone())),
        Some(_) => Err(Invalid::Malformed),
    }
}

fn groups(claims: &Map<String, Value>) -> Result<Option<Vec<String>>, Invalid> {
    match claims.get("groups") {
        None | Some(Value::Null) => Ok(None),
        Some(Value::Array(a)) => a
            .iter()
            .map(|g| g.as_str().map(str::to_owned).ok_or(Invalid::Malformed))
            .collect::<Result<Vec<_>, _>>()
            .map(Some),
        Some(_) => Err(Invalid::Malformed),
    }
}

fn string_list(claims: &Map<String, Value>, name: &str) -> Result<Option<Vec<String>>, Invalid> {
    match claims.get(name) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::Array(a)) => a
            .iter()
            .map(|g| g.as_str().map(str::to_owned).ok_or(Invalid::Malformed))
            .collect::<Result<Vec<_>, _>>()
            .map(Some),
        Some(_) => Err(Invalid::Malformed),
    }
}

fn audience_ok(aud: Option<&Value>, client: &str) -> bool {
    match aud {
        Some(Value::String(s)) => s == client,
        Some(Value::Array(a)) => a.iter().any(|x| x.as_str() == Some(client)),
        _ => false,
    }
}

/// Validate `token` against `jwks` and `expect`; the kept claims, or why the token is refused.
pub fn validate(token: &str, jwks: &Value, expect: &Expect<'_>) -> Result<Claims, Invalid> {
    let parts: Vec<&str> = token.split('.').collect();
    let [h, p, s] = parts[..] else {
        return Err(Invalid::Malformed);
    };
    let header = json_object(h)?;
    let claims = json_object(p)?;
    let signature = decode(s)?;
    if header.contains_key("crit") {
        return Err(Invalid::Malformed);
    }

    if header.get("alg").and_then(Value::as_str) != Some("RS256") {
        return Err(Invalid::UnsupportedAlg);
    }
    let kid = header
        .get("kid")
        .and_then(Value::as_str)
        .ok_or(Invalid::UnknownKid)?;
    let (n, e) = find_key(jwks, kid).ok_or(Invalid::UnknownKid)?;
    let key = RsaPublicKeyComponents {
        n: minimal(&n),
        e: minimal(&e),
    };
    let signing_input = &token.as_bytes()[..h.len() + 1 + p.len()];
    key.verify(&RSA_PKCS1_2048_8192_SHA256, signing_input, &signature)
        .map_err(|_| Invalid::BadSignature)?;

    if claims.get("iss").and_then(Value::as_str) != Some(expect.issuer) {
        return Err(Invalid::WrongIssuer);
    }
    if !audience_ok(claims.get("aud"), expect.audience) {
        return Err(Invalid::WrongAudience);
    }
    match date(&claims, "exp", Round::Down)? {
        Some(exp) if exp > expect.now.saturating_sub(SKEW_SECONDS) => {}
        _ => return Err(Invalid::Expired),
    }
    let latest = expect.now.saturating_add(SKEW_SECONDS);
    for name in ["nbf", "iat"] {
        if date(&claims, name, Round::Up)?.is_some_and(|t| t > latest) {
            return Err(Invalid::NotYetValid);
        }
    }
    if let Some(want) = expect.nonce {
        let got = claims.get("nonce").and_then(Value::as_str);
        if want.is_empty() || got != Some(want) {
            return Err(Invalid::NonceMismatch);
        }
    }

    let sub = match text(&claims, "sub")? {
        Some(s) if !s.is_empty() => s,
        _ => return Err(Invalid::Malformed),
    };
    Ok(Claims {
        sub,
        oid: text(&claims, "oid")?,
        email: text(&claims, "email")?,
        name: text(&claims, "name")?,
        preferred_username: text(&claims, "preferred_username")?,
        groups: groups(&claims)?,
        amr: string_list(&claims, "amr")?,
        acr: text(&claims, "acr")?,
    })
}

/// The principal's immutable external id: `oid` when present and non-empty, else `sub` (`None` when neither is a
/// non-empty string). People are never matched by username or email.
pub fn subject_key(claims: &Value) -> Option<String> {
    let field = |k: &str| {
        claims
            .get(k)
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .map(str::to_owned)
    };
    field("oid").or_else(|| field("sub"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn fractional_dates_round_toward_refusal() {
        let m = json!({"exp": 100.5, "nbf": 100.2})
            .as_object()
            .unwrap()
            .clone();
        assert_eq!(date(&m, "exp", Round::Down), Ok(Some(100)));
        assert_eq!(date(&m, "nbf", Round::Up), Ok(Some(101)));
        assert_eq!(date(&m, "iat", Round::Up), Ok(None));
    }

    #[test]
    fn padded_segments_are_malformed() {
        assert_eq!(decode("eyJ9"), Ok(vec![123, 34, 125]));
        assert_eq!(decode("eyI="), Err(Invalid::Malformed));
    }

    #[test]
    fn leading_zero_bytes_are_stripped() {
        assert_eq!(minimal(&[0, 0, 1, 0]), &[1, 0]);
        assert_eq!(minimal(&[0]), &[] as &[u8]);
    }

    #[test]
    fn subject_key_prefers_a_non_empty_oid() {
        assert_eq!(
            subject_key(&json!({"sub": "s", "oid": "o"})).as_deref(),
            Some("o")
        );
        assert_eq!(
            subject_key(&json!({"sub": "s", "oid": ""})).as_deref(),
            Some("s")
        );
        assert_eq!(subject_key(&json!({"sub": ""})), None);
    }

    #[test]
    fn a_key_for_encryption_is_not_a_signing_key() {
        let jwks =
            json!({"keys": [{"kty": "RSA", "kid": "k", "use": "enc", "n": "AQAB", "e": "AQAB"}]});
        assert!(find_key(&jwks, "k").is_none());
    }
}
