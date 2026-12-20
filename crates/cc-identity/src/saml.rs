//! SAML 2.0 service-provider decisions: the AuthnRequest we send, the IdP metadata we import, and the validation of
//! the Response the IdP posts back (web browser SSO profile, HTTP-Redirect request / HTTP-POST response).
//!
//! No I/O. The host passes the pinned IdP certificates, its own entity id and ACS URL, the request id it remembered
//! and the clock; the answer is the person the IdP vouches for or a fixed refusal code. Every check fails closed:
//!
//! - the XML is read by [`crate::xml`] (no DOCTYPE, no entities, bounded);
//! - the Response must be a `samlp:Response` with `Version` 2.0, `Destination` equal to our ACS URL, `InResponseTo`
//!   equal to the request we sent, and a `Success` status; an `EncryptedAssertion` is refused;
//! - exactly one `Assertion`, a direct child of the Response; every `ds:Signature` must sit directly under the
//!   Response or the Assertion and verify (RSA with SHA-256/384/512 over exclusive c14n; SHA-1 refused), its single
//!   `Reference` must point at its own parent by an `ID` that is unique in the document (signature wrapping), and the
//!   Assertion must be covered by its own signature or by the Response's;
//! - the Assertion's `Issuer` is the configured IdP, the bearer `SubjectConfirmationData` names our ACS URL and our
//!   request id and is unexpired, `Conditions` carry a validity window and an `AudienceRestriction` that lists our
//!   entity id, and an `AuthnStatement` exists. Skew is [`SKEW_SECONDS`]. A `transient` NameID is refused (no stable
//!   subject to key a person by).
use crate::x509;
use crate::xml::{Doc, XML_NS};
use base64::engine::general_purpose::STANDARD;
use base64::Engine;
use ring::signature::{
    RsaPublicKeyComponents, RSA_PKCS1_2048_8192_SHA256, RSA_PKCS1_2048_8192_SHA384,
    RSA_PKCS1_2048_8192_SHA512,
};
use sha2::{Digest, Sha256, Sha384, Sha512};
use std::collections::BTreeMap;
use subtle::ConstantTimeEq;

/// Clock skew allowed on every time check, in seconds.
pub const SKEW_SECONDS: i64 = 60;
/// Longest assertion validity accepted from now, in seconds.
pub const MAX_LIFETIME_SECONDS: i64 = 3600;
/// Largest response accepted (decoded), in bytes.
pub const MAX_RESPONSE_BYTES: usize = 256 * 1024;

const NS_P: &str = "urn:oasis:names:tc:SAML:2.0:protocol";
const NS_A: &str = "urn:oasis:names:tc:SAML:2.0:assertion";
const NS_DS: &str = "http://www.w3.org/2000/09/xmldsig#";
const NS_MD: &str = "urn:oasis:names:tc:SAML:2.0:metadata";
const NS_EC: &str = "http://www.w3.org/2001/10/xml-exc-c14n#";
const ALG_C14N: &str = "http://www.w3.org/2001/10/xml-exc-c14n#";
const ALG_ENVELOPED: &str = "http://www.w3.org/2000/09/xmldsig#enveloped-signature";
const STATUS_OK: &str = "urn:oasis:names:tc:SAML:2.0:status:Success";
const CM_BEARER: &str = "urn:oasis:names:tc:SAML:2.0:cm:bearer";
const NAMEID_TRANSIENT: &str = "urn:oasis:names:tc:SAML:2.0:nameid-format:transient";
const BINDING_REDIRECT: &str = "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect";

/// What the host passes in.
pub struct Input<'a> {
    /// The `SAMLResponse` form value (base64 of the XML).
    pub response_b64: &'a str,
    /// The IdP signing certificates (base64 of DER).
    pub certs: &'a [String],
    /// Our entity id (the audience).
    pub sp_entity_id: &'a str,
    /// Our assertion consumer service URL.
    pub acs_url: &'a str,
    /// The IdP's entity id (the issuer).
    pub idp_entity_id: &'a str,
    /// The id of the AuthnRequest this answers.
    pub in_response_to: &'a str,
    /// Now, unix seconds.
    pub now: i64,
}

/// The person the IdP vouches for.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Validated {
    /// The NameID.
    pub name_id: String,
    /// Its format, when given.
    pub name_id_format: Option<String>,
    /// The `SessionIndex` of the first AuthnStatement.
    pub session_index: Option<String>,
    /// Every `AuthnContextClassRef`.
    pub authn_context: Vec<String>,
    /// Attribute name to its values.
    pub attributes: BTreeMap<String, Vec<String>>,
    /// The assertion's id (for the replay cache).
    pub assertion_id: String,
    /// When the bearer confirmation expires (unix seconds): the replay cache keeps the id until then plus skew.
    pub not_on_or_after: i64,
}

/// Parse `YYYY-MM-DDTHH:MM:SS[.fff]Z` to unix seconds (UTC only, as SAML requires).
pub fn parse_time(t: &str) -> Option<i64> {
    let b = t.trim().as_bytes();
    if b.len() < 20 || *b.last()? != b'Z' {
        return None;
    }
    let num = |r: std::ops::Range<usize>| -> Option<i64> {
        let s = std::str::from_utf8(b.get(r)?).ok()?;
        if !s.bytes().all(|c| c.is_ascii_digit()) {
            return None;
        }
        s.parse().ok()
    };
    if b[4] != b'-' || b[7] != b'-' || b[10] != b'T' || b[13] != b':' || b[16] != b':' {
        return None;
    }
    let (y, m, d) = (num(0..4)?, num(5..7)?, num(8..10)?);
    let (hh, mm, ss) = (num(11..13)?, num(14..16)?, num(17..19)?);
    if !(1..=12).contains(&m) || !(1..=31).contains(&d) || hh > 23 || mm > 59 || ss > 60 {
        return None;
    }
    let frac = &b[19..b.len() - 1];
    if !frac.is_empty() && (frac[0] != b'.' || frac.len() < 2 || !frac[1..].iter().all(u8::is_ascii_digit)) {
        return None;
    }
    // days from civil (Howard Hinnant)
    let y2 = if m <= 2 { y - 1 } else { y };
    let era = y2.div_euclid(400);
    let yoe = y2 - era * 400;
    let doy = (153 * (if m > 2 { m - 3 } else { m + 9 }) + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    let days = era * 146097 + doe - 719468;
    Some(days * 86400 + hh * 3600 + mm * 60 + ss)
}

/// Format unix seconds as `YYYY-MM-DDTHH:MM:SSZ`.
pub fn format_time(t: i64) -> String {
    let days = t.div_euclid(86400);
    let secs = t.rem_euclid(86400);
    let z = days + 719468;
    let era = z.div_euclid(146097);
    let doe = z - era * 146097;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = if m <= 2 { y + 1 } else { y };
    format!("{y:04}-{m:02}-{d:02}T{:02}:{:02}:{:02}Z", secs / 3600, secs % 3600 / 60, secs % 60)
}

fn strip_ws(s: &str) -> String {
    s.chars().filter(|c| !c.is_whitespace()).collect()
}

fn b64(s: &str) -> Option<Vec<u8>> {
    STANDARD.decode(strip_ws(s)).ok()
}

enum Hash {
    S256,
    S384,
    S512,
}

fn digest(h: &Hash, data: &[u8]) -> Vec<u8> {
    match h {
        Hash::S256 => Sha256::digest(data).to_vec(),
        Hash::S384 => Sha384::digest(data).to_vec(),
        Hash::S512 => Sha512::digest(data).to_vec(),
    }
}

fn digest_alg(uri: &str) -> Option<Hash> {
    match uri {
        "http://www.w3.org/2001/04/xmlenc#sha256" => Some(Hash::S256),
        "http://www.w3.org/2001/04/xmldsig-more#sha384" => Some(Hash::S384),
        "http://www.w3.org/2001/04/xmlenc#sha512" => Some(Hash::S512),
        _ => None,
    }
}

fn sig_alg(uri: &str) -> Option<Hash> {
    match uri {
        "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256" => Some(Hash::S256),
        "http://www.w3.org/2001/04/xmldsig-more#rsa-sha384" => Some(Hash::S384),
        "http://www.w3.org/2001/04/xmldsig-more#rsa-sha512" => Some(Hash::S512),
        _ => None,
    }
}

fn inclusive_prefixes(d: &Doc, holder: usize) -> Result<Vec<String>, &'static str> {
    let mut out = Vec::new();
    for k in d.kids(holder) {
        if d.is(k, NS_EC, "InclusiveNamespaces") {
            let list = d.attr(k, "PrefixList").unwrap_or("");
            for p in list.split_whitespace() {
                out.push(if p == "#default" { String::new() } else { p.to_string() });
            }
        } else {
            return Err("unsupported_transform");
        }
    }
    Ok(out)
}

/// Verify one `ds:Signature` element; returns the element it covers (its parent).
fn verify_signature(d: &Doc, sig: usize, keys: &[x509::RsaKey]) -> Result<usize, &'static str> {
    let target = d.elems[sig].parent.ok_or("bad_signature_position")?;
    let signed_info = d.kid(sig, NS_DS, "SignedInfo").ok_or("bad_signature")?;
    let value = d.kid(sig, NS_DS, "SignatureValue").ok_or("bad_signature")?;
    let cm = d.kid(signed_info, NS_DS, "CanonicalizationMethod").ok_or("unsupported_transform")?;
    if d.attr(cm, "Algorithm") != Some(ALG_C14N) {
        return Err("unsupported_transform");
    }
    let si_inclusive = inclusive_prefixes(d, cm)?;
    let sm = d.kid(signed_info, NS_DS, "SignatureMethod").ok_or("unsupported_signature_algorithm")?;
    let hash = sig_alg(d.attr(sm, "Algorithm").unwrap_or("")).ok_or("unsupported_signature_algorithm")?;
    let refs: Vec<usize> = d.kids_named(signed_info, NS_DS, "Reference").collect();
    if refs.len() != 1 {
        return Err("bad_reference");
    }
    let r = refs[0];
    let uri = d.attr(r, "URI").ok_or("bad_reference")?;
    let id = uri.strip_prefix('#').filter(|i| !i.is_empty()).ok_or("bad_reference")?;
    // The reference must be to the element the signature sits in, and that ID must be unique in the document.
    if d.attr(target, "ID") != Some(id) {
        return Err("bad_reference");
    }
    let same_id = d.elems.iter().enumerate().filter(|(i, _)| d.attr(*i, "ID") == Some(id)).count();
    if same_id != 1 {
        return Err("duplicate_id");
    }
    let mut enveloped = false;
    let mut ref_inclusive = Vec::new();
    let mut c14n_seen = false;
    if let Some(ts) = d.kid(r, NS_DS, "Transforms") {
        for t in d.kids_named(ts, NS_DS, "Transform") {
            match d.attr(t, "Algorithm") {
                Some(ALG_ENVELOPED) => enveloped = true,
                Some(ALG_C14N) => {
                    c14n_seen = true;
                    ref_inclusive = inclusive_prefixes(d, t)?;
                }
                _ => return Err("unsupported_transform"),
            }
        }
        if d.kids(ts).any(|k| !d.is(k, NS_DS, "Transform")) {
            return Err("unsupported_transform");
        }
    }
    if !enveloped || !c14n_seen {
        return Err("unsupported_transform");
    }
    let dm = d.kid(r, NS_DS, "DigestMethod").ok_or("unsupported_digest")?;
    let dh = digest_alg(d.attr(dm, "Algorithm").unwrap_or("")).ok_or("unsupported_digest")?;
    let dv = d.kid(r, NS_DS, "DigestValue").ok_or("digest_mismatch")?;
    let want = b64(&d.text(dv)).ok_or("digest_mismatch")?;
    let got = digest(&dh, d.exc_c14n(target, Some(sig), &ref_inclusive).as_bytes());
    if want.len() != got.len() || !bool::from(want.ct_eq(&got)) {
        return Err("digest_mismatch");
    }
    let signed = d.exc_c14n(signed_info, None, &si_inclusive);
    let sigbytes = b64(&d.text(value)).ok_or("bad_signature")?;
    let params = match hash {
        Hash::S256 => &RSA_PKCS1_2048_8192_SHA256,
        Hash::S384 => &RSA_PKCS1_2048_8192_SHA384,
        Hash::S512 => &RSA_PKCS1_2048_8192_SHA512,
    };
    for k in keys {
        let key = RsaPublicKeyComponents { n: k.n.as_slice(), e: k.e.as_slice() };
        if key.verify(params, signed.as_bytes(), &sigbytes).is_ok() {
            return Ok(target);
        }
    }
    Err("bad_signature")
}

fn text_of(d: &Doc, i: usize) -> String {
    d.text(i).trim().to_string()
}

/// Validate a posted Response.
pub fn validate(input: &Input<'_>) -> Result<Validated, &'static str> {
    let keys: Vec<x509::RsaKey> = input
        .certs
        .iter()
        .filter_map(|c| b64(c).and_then(|der| x509::rsa_key(&der)))
        .collect();
    if keys.is_empty() {
        return Err("no_certs");
    }
    let raw = b64(input.response_b64).ok_or("malformed")?;
    if raw.len() > MAX_RESPONSE_BYTES {
        return Err("malformed");
    }
    let text = String::from_utf8(raw).map_err(|_| "malformed")?;
    let d = Doc::parse(&text).map_err(|e| match e {
        crate::xml::XmlError::Forbidden => "forbidden_xml",
        _ => "malformed",
    })?;
    let resp = d.root();
    if !d.is(resp, NS_P, "Response") {
        return Err("not_a_response");
    }
    if d.attr(resp, "Version") != Some("2.0") {
        return Err("bad_version");
    }
    if d.attr(resp, "Destination") != Some(input.acs_url) {
        return Err("wrong_destination");
    }
    if d.attr(resp, "InResponseTo") != Some(input.in_response_to) || input.in_response_to.is_empty() {
        return Err("wrong_in_response_to");
    }
    let status = d.kid(resp, NS_P, "Status").and_then(|s| d.kid(s, NS_P, "StatusCode"));
    if status.and_then(|s| d.attr(s, "Value")) != Some(STATUS_OK) {
        return Err("status_not_success");
    }
    if d.kid(resp, NS_A, "EncryptedAssertion").is_some() {
        return Err("encrypted_assertion_unsupported");
    }
    let assertions: Vec<usize> = d.kids_named(resp, NS_A, "Assertion").collect();
    let all_assertions = d.descendants(resp).into_iter().filter(|&i| d.is(i, NS_A, "Assertion")).count();
    if assertions.is_empty() {
        return Err("no_assertion");
    }
    if assertions.len() != 1 || all_assertions != 1 {
        return Err("multiple_assertions");
    }
    let asr = assertions[0];
    // Every signature in the document must be a direct child of the Response or the Assertion, and verify.
    let mut covered: Vec<usize> = Vec::new();
    for e in std::iter::once(resp).chain(d.descendants(resp)) {
        if d.is(e, NS_DS, "Signature") {
            let parent = d.elems[e].parent.ok_or("bad_signature_position")?;
            if parent != resp && parent != asr {
                return Err("bad_signature_position");
            }
            covered.push(verify_signature(&d, e, &keys)?);
        }
    }
    if !covered.contains(&asr) && !covered.contains(&resp) {
        return Err("unsigned");
    }
    // Issuer
    let issuer = d.kid(asr, NS_A, "Issuer").ok_or("wrong_issuer")?;
    if text_of(&d, issuer) != input.idp_entity_id {
        return Err("wrong_issuer");
    }
    if let Some(ri) = d.kid(resp, NS_A, "Issuer") {
        if text_of(&d, ri) != input.idp_entity_id {
            return Err("wrong_issuer");
        }
    }
    let assertion_id = d.attr(asr, "ID").filter(|s| !s.is_empty()).ok_or("malformed")?.to_string();
    if d.attr(asr, "Version") != Some("2.0") {
        return Err("bad_version");
    }
    // Subject
    let subject = d.kid(asr, NS_A, "Subject").ok_or("no_subject")?;
    let nid = d.kid(subject, NS_A, "NameID").ok_or("no_subject")?;
    let name_id = text_of(&d, nid);
    if name_id.is_empty() || name_id.len() > 512 {
        return Err("no_subject");
    }
    let name_id_format = d.attr(nid, "Format").map(str::to_string);
    if name_id_format.as_deref() == Some(NAMEID_TRANSIENT) {
        return Err("transient_name_id");
    }
    let now = input.now;
    let mut bearer_expiry: Option<i64> = None;
    let mut confirmation_error = "bad_confirmation";
    for sc in d.kids_named(subject, NS_A, "SubjectConfirmation") {
        if d.attr(sc, "Method") != Some(CM_BEARER) {
            continue;
        }
        let Some(scd) = d.kid(sc, NS_A, "SubjectConfirmationData") else { continue };
        if d.attr(scd, "Recipient") != Some(input.acs_url) || d.attr(scd, "InResponseTo") != Some(input.in_response_to) {
            continue;
        }
        let Some(exp) = d.attr(scd, "NotOnOrAfter").and_then(parse_time) else { continue };
        if exp <= now - SKEW_SECONDS {
            confirmation_error = "expired";
            continue;
        }
        if let Some(nb) = d.attr(scd, "NotBefore") {
            match parse_time(nb) {
                Some(nb) if nb <= now + SKEW_SECONDS => {}
                _ => {
                    confirmation_error = "not_yet_valid";
                    continue;
                }
            }
        }
        bearer_expiry = Some(exp);
        break;
    }
    let not_on_or_after = bearer_expiry.ok_or(confirmation_error)?;
    // Conditions
    let cond = d.kid(asr, NS_A, "Conditions").ok_or("no_conditions")?;
    match d.attr(cond, "NotBefore").map(parse_time) {
        None => {}
        Some(Some(nb)) if nb <= now + SKEW_SECONDS => {}
        _ => return Err("not_yet_valid"),
    }
    let cexp = d.attr(cond, "NotOnOrAfter").and_then(parse_time).ok_or("no_conditions")?;
    if cexp <= now - SKEW_SECONDS || not_on_or_after <= now - SKEW_SECONDS {
        return Err("expired");
    }
    if cexp > now + MAX_LIFETIME_SECONDS + SKEW_SECONDS || not_on_or_after > now + MAX_LIFETIME_SECONDS + SKEW_SECONDS {
        return Err("assertion_too_long");
    }
    let mut restrictions = 0;
    for c in d.kids(cond) {
        if d.is(c, NS_A, "AudienceRestriction") {
            restrictions += 1;
            let ok = d.kids_named(c, NS_A, "Audience").any(|a| text_of(&d, a) == input.sp_entity_id);
            if !ok {
                return Err("wrong_audience");
            }
        } else if !(d.is(c, NS_A, "OneTimeUse") || d.is(c, NS_A, "ProxyRestriction")) {
            return Err("unsupported_condition");
        }
    }
    if restrictions == 0 {
        return Err("wrong_audience");
    }
    // AuthnStatement(s)
    let mut authn_context = Vec::new();
    let mut session_index = None;
    let mut statements = 0;
    for st in d.kids_named(asr, NS_A, "AuthnStatement") {
        statements += 1;
        if session_index.is_none() {
            session_index = d.attr(st, "SessionIndex").map(str::to_string);
        }
        if let Some(ctx) = d.kid(st, NS_A, "AuthnContext") {
            for r in d.kids_named(ctx, NS_A, "AuthnContextClassRef") {
                authn_context.push(text_of(&d, r));
            }
        }
    }
    if statements == 0 {
        return Err("no_authn");
    }
    // Attributes
    let mut attributes: BTreeMap<String, Vec<String>> = BTreeMap::new();
    let mut count = 0;
    for st in d.kids_named(asr, NS_A, "AttributeStatement") {
        for at in d.kids_named(st, NS_A, "Attribute") {
            let Some(name) = d.attr(at, "Name") else { continue };
            for v in d.kids_named(at, NS_A, "AttributeValue") {
                count += 1;
                if count > 500 {
                    return Err("malformed");
                }
                attributes.entry(name.to_string()).or_default().push(text_of(&d, v));
            }
        }
    }
    Ok(Validated { name_id, name_id_format, session_index, authn_context, attributes, assertion_id, not_on_or_after })
}

fn esc(s: &str) -> String {
    s.replace('&', "&amp;").replace('<', "&lt;").replace('>', "&gt;").replace('"', "&quot;")
}

/// How many of `certs` (base64 DER) read as usable RSA keys.
pub fn usable_certs(certs: &[String]) -> usize {
    certs.iter().filter(|c| b64(c).and_then(|der| x509::rsa_key(&der)).is_some()).count()
}

/// A fresh request id (`_` + 32 hex characters, a valid XML ID).
pub fn new_id() -> Option<String> {
    use ring::rand::{SecureRandom, SystemRandom};
    let mut b = [0u8; 16];
    SystemRandom::new().fill(&mut b).ok()?;
    Some(format!("_{}", b.iter().map(|x| format!("{x:02x}")).collect::<String>()))
}

/// A new AuthnRequest with the given `id` (the host remembers it to check `InResponseTo`).
pub fn authn_request(id: &str, sp_entity_id: &str, acs_url: &str, destination: &str, now: i64) -> String {
    format!(
        "<samlp:AuthnRequest xmlns:samlp=\"{NS_P}\" xmlns:saml=\"{NS_A}\" ID=\"{}\" Version=\"2.0\" IssueInstant=\"{}\" Destination=\"{}\" AssertionConsumerServiceURL=\"{}\" ProtocolBinding=\"urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST\"><saml:Issuer>{}</saml:Issuer><samlp:NameIDPolicy AllowCreate=\"true\"/></samlp:AuthnRequest>",
        esc(id),
        format_time(now),
        esc(destination),
        esc(acs_url),
        esc(sp_entity_id)
    )
}

/// Raw DEFLATE using stored blocks (valid DEFLATE, no compression) then base64: the HTTP-Redirect `SAMLRequest`.
pub fn redirect_encode(xml: &str) -> String {
    let data = xml.as_bytes();
    let mut out = Vec::with_capacity(data.len() + 16);
    if data.is_empty() {
        out.extend_from_slice(&[1, 0, 0, 0xff, 0xff]);
    }
    let chunks: Vec<&[u8]> = data.chunks(65535).collect();
    for (i, c) in chunks.iter().enumerate() {
        out.push(u8::from(i + 1 == chunks.len()));
        let len = c.len() as u16;
        out.extend_from_slice(&len.to_le_bytes());
        out.extend_from_slice(&(!len).to_le_bytes());
        out.extend_from_slice(c);
    }
    STANDARD.encode(out)
}

/// Our metadata document.
pub fn sp_metadata(sp_entity_id: &str, acs_url: &str) -> String {
    format!(
        "<?xml version=\"1.0\" encoding=\"UTF-8\"?><md:EntityDescriptor xmlns:md=\"{NS_MD}\" entityID=\"{}\"><md:SPSSODescriptor AuthnRequestsSigned=\"false\" WantAssertionsSigned=\"true\" protocolSupportEnumeration=\"{NS_P}\"><md:NameIDFormat>urn:oasis:names:tc:SAML:2.0:nameid-format:persistent</md:NameIDFormat><md:NameIDFormat>urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress</md:NameIDFormat><md:AssertionConsumerService Binding=\"urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST\" Location=\"{}\" index=\"0\" isDefault=\"true\"/></md:SPSSODescriptor></md:EntityDescriptor>",
        esc(sp_entity_id),
        esc(acs_url)
    )
}

/// What an IdP metadata document gives.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Metadata {
    /// The IdP's entity id.
    pub entity_id: String,
    /// The HTTP-Redirect single sign-on URL.
    pub sso_url: String,
    /// Signing certificates (base64 DER, whitespace removed), only those that read as RSA keys.
    pub certs: Vec<String>,
    /// The IdP wants signed AuthnRequests (we do not sign them: the host should warn).
    pub wants_signed_requests: bool,
}

/// Read IdP metadata (an `EntityDescriptor`, or the first one of an `EntitiesDescriptor`). The metadata's own
/// signature is not verified: the admin pasted it, and the certificates are pins they can read.
pub fn parse_metadata(xml: &str) -> Result<Metadata, &'static str> {
    let d = Doc::parse(xml).map_err(|e| match e {
        crate::xml::XmlError::Forbidden => "forbidden_xml",
        _ => "malformed",
    })?;
    let ent = if d.is(0, NS_MD, "EntityDescriptor") {
        0
    } else if d.is(0, NS_MD, "EntitiesDescriptor") {
        d.kids_named(0, NS_MD, "EntityDescriptor").next().ok_or("malformed")?
    } else {
        return Err("not_metadata");
    };
    let entity_id = d.attr(ent, "entityID").filter(|s| !s.is_empty()).ok_or("malformed")?.to_string();
    let idp = d.kid(ent, NS_MD, "IDPSSODescriptor").ok_or("not_an_idp")?;
    let sso_url = d
        .kids_named(idp, NS_MD, "SingleSignOnService")
        .find(|&s| d.attr(s, "Binding") == Some(BINDING_REDIRECT))
        .and_then(|s| d.attr(s, "Location"))
        .filter(|l| !l.is_empty())
        .ok_or("no_redirect_binding")?
        .to_string();
    let mut certs = Vec::new();
    for kd in d.kids_named(idp, NS_MD, "KeyDescriptor") {
        if d.attr(kd, "use").is_some_and(|u| u != "signing") {
            continue;
        }
        for e in d.descendants(kd) {
            if d.is(e, NS_DS, "X509Certificate") {
                let c = strip_ws(&d.text(e));
                if b64(&c).and_then(|der| x509::rsa_key(&der)).is_some() && !certs.contains(&c) {
                    certs.push(c);
                }
            }
        }
    }
    if certs.is_empty() {
        return Err("no_signing_certificate");
    }
    let wants_signed_requests = d.attr(idp, "WantAuthnRequestsSigned") == Some("true");
    let _ = XML_NS;
    Ok(Metadata { entity_id, sso_url, certs, wants_signed_requests })
}

#[cfg(test)]
mod tests;
