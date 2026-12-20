use super::*;
use ring::rand::SystemRandom;
use ring::signature::{RsaKeyPair, RSA_PKCS1_SHA256};

const NOW: i64 = 1_700_000_000;
const SP: &str = "https://cc.example.com/auth/saml/metadata";
const ACS: &str = "https://cc.example.com/auth/saml/acs";
const IDP: &str = "https://sts.windows.net/tenant-1/";
const REQ: &str = "_req123";
const ALG256: &str = "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256";
const DIG256: &str = "http://www.w3.org/2001/04/xmlenc#sha256";

fn der(pem: &str) -> Vec<u8> {
    let b: String = pem.lines().filter(|l| !l.starts_with("-----")).collect();
    STANDARD.decode(b).unwrap()
}

fn cert_b64(pem: &str) -> String {
    STANDARD.encode(der(pem))
}

fn idp_cert() -> String {
    cert_b64(include_str!("../../tests/fixtures/idp_cert.pem"))
}

fn other_cert() -> String {
    cert_b64(include_str!("../../tests/fixtures/other_cert.pem"))
}

#[derive(Clone, Copy, PartialEq)]
enum Sign {
    No,
    Assertion,
    Response,
    Both,
}

#[derive(Clone)]
struct O {
    sign: Sign,
    key: &'static str,
    name_id: String,
    name_format: &'static str,
    audience: String,
    dest: String,
    irt: String,
    issuer: String,
    cond_nb: i64,
    cond_noa: i64,
    sc_noa: i64,
    recipient: String,
    extra_cond: &'static str,
    status: &'static str,
    sig_alg: &'static str,
    dig_alg: &'static str,
    ctx: &'static str,
    authn: bool,
}

fn opts() -> O {
    O {
        sign: Sign::Assertion,
        key: include_str!("../../tests/fixtures/idp_key.pem"),
        name_id: "alice@example.com".into(),
        name_format: "urn:oasis:names:tc:SAML:2.0:nameid-format:persistent",
        audience: SP.into(),
        dest: ACS.into(),
        irt: REQ.into(),
        issuer: IDP.into(),
        cond_nb: NOW - 10,
        cond_noa: NOW + 300,
        sc_noa: NOW + 300,
        recipient: ACS.into(),
        extra_cond: "",
        status: "urn:oasis:names:tc:SAML:2.0:status:Success",
        sig_alg: ALG256,
        dig_alg: DIG256,
        ctx: "http://schemas.microsoft.com/claims/multipleauthn",
        authn: true,
    }
}

fn unsigned(o: &O) -> String {
    let t = format_time;
    format!(
        "<samlp:Response xmlns:samlp=\"{NS_P}\" xmlns:saml=\"{NS_A}\" xmlns:ds=\"{NS_DS}\" ID=\"_r1\" Version=\"2.0\" IssueInstant=\"{iat}\" Destination=\"{dest}\" InResponseTo=\"{irt}\">\
<saml:Issuer>{issuer}</saml:Issuer><!--SIG_R--><samlp:Status><samlp:StatusCode Value=\"{status}\"/></samlp:Status>\
<saml:Assertion ID=\"_a1\" Version=\"2.0\" IssueInstant=\"{iat}\"><saml:Issuer>{issuer}</saml:Issuer><!--SIG_A-->\
<saml:Subject><saml:NameID Format=\"{fmt}\">{name}</saml:NameID><saml:SubjectConfirmation Method=\"urn:oasis:names:tc:SAML:2.0:cm:bearer\">\
<saml:SubjectConfirmationData Recipient=\"{rcpt}\" InResponseTo=\"{irt}\" NotOnOrAfter=\"{scnoa}\"/></saml:SubjectConfirmation></saml:Subject>\
<saml:Conditions NotBefore=\"{nb}\" NotOnOrAfter=\"{noa}\"><saml:AudienceRestriction><saml:Audience>{aud}</saml:Audience></saml:AudienceRestriction>{extra}</saml:Conditions>\
{authn}<saml:AttributeStatement><saml:Attribute Name=\"email\"><saml:AttributeValue>alice@example.com</saml:AttributeValue></saml:Attribute>\
<saml:Attribute Name=\"groups\"><saml:AttributeValue>g1</saml:AttributeValue><saml:AttributeValue>g2</saml:AttributeValue></saml:Attribute></saml:AttributeStatement>\
</saml:Assertion></samlp:Response>",
        iat = t(NOW - 5),
        dest = o.dest,
        irt = o.irt,
        issuer = o.issuer,
        status = o.status,
        fmt = o.name_format,
        name = o.name_id,
        rcpt = o.recipient,
        scnoa = t(o.sc_noa),
        nb = t(o.cond_nb),
        noa = t(o.cond_noa),
        aud = o.audience,
        extra = o.extra_cond,
        authn = if o.authn {
            format!("<saml:AuthnStatement AuthnInstant=\"{}\" SessionIndex=\"_s1\"><saml:AuthnContext><saml:AuthnContextClassRef>{}</saml:AuthnContextClassRef></saml:AuthnContext></saml:AuthnStatement>", t(NOW - 20), o.ctx)
        } else {
            String::new()
        },
    )
}

fn signature_xml(doc: &str, id: &str, o: &O) -> String {
    let d = Doc::parse(doc).unwrap();
    let target = (0..d.elems.len()).find(|&i| d.attr(i, "ID") == Some(id)).unwrap();
    let canon = d.exc_c14n(target, None, &[]);
    let h = match o.dig_alg {
        x if x.ends_with("sha256") => Sha256::digest(canon.as_bytes()).to_vec(),
        _ => Sha256::digest(canon.as_bytes()).to_vec(),
    };
    let si = format!(
        "<ds:SignedInfo><ds:CanonicalizationMethod Algorithm=\"{ALG_C14N}\"/><ds:SignatureMethod Algorithm=\"{}\"/><ds:Reference URI=\"#{id}\"><ds:Transforms><ds:Transform Algorithm=\"{ALG_ENVELOPED}\"/><ds:Transform Algorithm=\"{ALG_C14N}\"/></ds:Transforms><ds:DigestMethod Algorithm=\"{}\"/><ds:DigestValue>{}</ds:DigestValue></ds:Reference></ds:SignedInfo>",
        o.sig_alg,
        o.dig_alg,
        STANDARD.encode(h)
    );
    let standalone = Doc::parse(&format!("<ds:SignedInfo xmlns:ds=\"{NS_DS}\">{}", &si["<ds:SignedInfo>".len()..])).unwrap();
    let canon_si = standalone.exc_c14n(0, None, &[]);
    let kp = RsaKeyPair::from_pkcs8(&der(o.key)).unwrap();
    let mut sig = vec![0u8; kp.public().modulus_len()];
    kp.sign(&RSA_PKCS1_SHA256, &SystemRandom::new(), canon_si.as_bytes(), &mut sig).unwrap();
    format!("<ds:Signature>{si}<ds:SignatureValue>{}</ds:SignatureValue></ds:Signature>", STANDARD.encode(sig))
}

fn build(o: &O) -> String {
    let mut x = unsigned(o);
    if matches!(o.sign, Sign::Assertion | Sign::Both) {
        let s = signature_xml(&x, "_a1", o);
        x = x.replace("<!--SIG_A-->", &s);
    }
    if matches!(o.sign, Sign::Response | Sign::Both) {
        let s = signature_xml(&x, "_r1", o);
        x = x.replace("<!--SIG_R-->", &s);
    }
    x
}

fn check(xml: &str) -> Result<Validated, &'static str> {
    check_with(xml, &[idp_cert()])
}

fn check_with(xml: &str, certs: &[String]) -> Result<Validated, &'static str> {
    validate(&Input {
        response_b64: &STANDARD.encode(xml),
        certs,
        sp_entity_id: SP,
        acs_url: ACS,
        idp_entity_id: IDP,
        in_response_to: REQ,
        now: NOW,
    })
}

#[test]
fn signed_assertion_validates_and_yields_the_person() {
    let v = check(&build(&opts())).unwrap();
    assert_eq!(v.name_id, "alice@example.com");
    assert_eq!(v.assertion_id, "_a1");
    assert_eq!(v.session_index.as_deref(), Some("_s1"));
    assert_eq!(v.attributes["groups"], vec!["g1", "g2"]);
    assert_eq!(v.attributes["email"], vec!["alice@example.com"]);
    assert_eq!(v.authn_context, vec!["http://schemas.microsoft.com/claims/multipleauthn"]);
    assert_eq!(v.not_on_or_after, NOW + 300);
}

#[test]
fn signed_response_and_both_validate() {
    for s in [Sign::Response, Sign::Both] {
        let mut o = opts();
        o.sign = s;
        assert!(check(&build(&o)).is_ok());
    }
}

#[test]
fn rotated_certificate_list_accepts_the_matching_one() {
    let xml = build(&opts());
    assert!(check_with(&xml, &[other_cert(), idp_cert()]).is_ok());
}

#[test]
fn unsigned_is_refused() {
    let mut o = opts();
    o.sign = Sign::No;
    assert_eq!(check(&build(&o)), Err("unsigned"));
}

#[test]
fn signed_by_another_key_is_refused() {
    let mut o = opts();
    o.key = include_str!("../../tests/fixtures/other_key.pem");
    assert_eq!(check(&build(&o)), Err("bad_signature"));
    assert_eq!(check_with(&build(&opts()), &[other_cert()]), Err("bad_signature"));
    assert_eq!(check_with(&build(&opts()), &[]), Err("no_certs"));
    assert_eq!(check_with(&build(&opts()), &["bm90IGEgY2VydA==".to_string()]), Err("no_certs"));
}

#[test]
fn tampering_after_signing_is_refused() {
    let xml = build(&opts()).replace("alice@example.com</saml:NameID>", "admin@example.com</saml:NameID>");
    assert_eq!(check(&xml), Err("digest_mismatch"));
    let xml = build(&opts()).replace(&format_time(NOW + 300), &format_time(NOW + 3000));
    assert_eq!(check(&xml), Err("digest_mismatch"));
    // the signed value itself altered
    let xml = build(&opts());
    let at = xml.find("<ds:SignatureValue>").unwrap() + "<ds:SignatureValue>".len();
    let mut b = xml.into_bytes();
    b[at] = if b[at] == b'A' { b'B' } else { b'A' };
    assert_eq!(check(&String::from_utf8(b).unwrap()), Err("bad_signature"));
}

#[test]
fn comment_inside_the_name_id_does_not_change_the_subject() {
    // The comment is dropped by canonicalisation and by the reader: what was signed is what is read.
    let mut o = opts();
    o.name_id = "alice@example.com".into();
    let xml = build(&o).replace("alice@example.com</saml:NameID>", "alice@example.com<!--x-->.evil</saml:NameID>");
    // changed text: ".evil" is real text, so the digest no longer matches
    assert_eq!(check(&xml), Err("digest_mismatch"));
    let mut o = opts();
    o.name_id = "alice<!--c-->bob".into();
    assert_eq!(check(&build(&o)).unwrap().name_id, "alicebob");
}

#[test]
fn signature_wrapping_second_assertion_is_refused() {
    let xml = build(&opts());
    let evil = "<saml:Assertion ID=\"_evil\" Version=\"2.0\"><saml:Issuer>https://sts.windows.net/tenant-1/</saml:Issuer><saml:Subject><saml:NameID>admin@example.com</saml:NameID></saml:Subject></saml:Assertion>";
    let wrapped = xml.replace("</samlp:Response>", &format!("{evil}</samlp:Response>"));
    assert_eq!(check(&wrapped), Err("multiple_assertions"));
    let before = xml.replace("<saml:Assertion ID=\"_a1\"", &format!("{evil}<saml:Assertion ID=\"_a1\""));
    assert_eq!(check(&before), Err("multiple_assertions"));
}

#[test]
fn signature_wrapping_nested_assertion_in_extensions_is_refused() {
    // The genuine signed assertion is moved under an Extensions element and an unsigned one takes its place.
    let xml = build(&opts());
    let start = xml.find("<saml:Assertion ID=\"_a1\"").unwrap();
    let end = xml.find("</saml:Assertion>").unwrap() + "</saml:Assertion>".len();
    let genuine = &xml[start..end];
    let forged = "<saml:Assertion ID=\"_f\" Version=\"2.0\"><saml:Issuer>https://sts.windows.net/tenant-1/</saml:Issuer></saml:Assertion>";
    let wrapped = format!("{}<samlp:Extensions>{genuine}</samlp:Extensions>{forged}{}", &xml[..start], &xml[end..]);
    let r = check(&wrapped);
    assert!(matches!(r, Err("multiple_assertions")), "{r:?}");
}

#[test]
fn duplicate_ids_and_a_foreign_reference_are_refused() {
    let xml = build(&opts());
    // a signature whose reference names another element's ID
    let moved = xml.replace("URI=\"#_a1\"", "URI=\"#_r1\"");
    assert_eq!(check(&moved), Err("bad_reference"));
    let dup = xml.replace("ID=\"_r1\"", "ID=\"_a1\"");
    assert_eq!(check(&dup), Err("duplicate_id"));
}

#[test]
fn signature_in_the_wrong_place_is_refused() {
    let xml = build(&opts());
    let start = xml.find("<ds:Signature>").unwrap();
    let end = xml.find("</ds:Signature>").unwrap() + "</ds:Signature>".len();
    let sig = &xml[start..end];
    let moved = format!("{}{}", &xml[..start], &xml[end..]).replace("<samlp:Status>", &format!("<samlp:Extensions><x:y xmlns:x=\"u\">{sig}</x:y></samlp:Extensions><samlp:Status>"));
    assert_eq!(check(&moved), Err("bad_signature_position"));
}

#[test]
fn time_checks() {
    let mut o = opts();
    o.cond_noa = NOW - 120;
    o.sc_noa = NOW + 300;
    assert_eq!(check(&build(&o)), Err("expired"));
    let mut o = opts();
    o.sc_noa = NOW - 120;
    assert_eq!(check(&build(&o)), Err("expired"));
    let mut o = opts();
    o.cond_nb = NOW + 120;
    assert_eq!(check(&build(&o)), Err("not_yet_valid"));
    // inside the skew either side is fine
    let mut o = opts();
    o.cond_nb = NOW + 50;
    o.cond_noa = NOW - 50;
    o.sc_noa = NOW - 50;
    assert!(check(&build(&o)).is_ok());
    let mut o = opts();
    o.cond_noa = NOW + 7200;
    o.sc_noa = NOW + 7200;
    assert_eq!(check(&build(&o)), Err("assertion_too_long"));
}

#[test]
fn audience_destination_recipient_request_and_issuer() {
    let mut o = opts();
    o.audience = "https://other.example.com/".into();
    assert_eq!(check(&build(&o)), Err("wrong_audience"));
    let mut o = opts();
    o.dest = "https://evil.example.com/acs".into();
    assert_eq!(check(&build(&o)), Err("wrong_destination"));
    let mut o = opts();
    o.recipient = "https://evil.example.com/acs".into();
    assert_eq!(check(&build(&o)), Err("bad_confirmation"));
    let mut o = opts();
    o.irt = "_other".into();
    assert_eq!(check(&build(&o)), Err("wrong_in_response_to"));
    let mut o = opts();
    o.issuer = "https://evil.example.com/".into();
    assert_eq!(check(&build(&o)), Err("wrong_issuer"));
    // an unsolicited response (no request id remembered)
    let xml = build(&opts());
    let r = validate(&Input { response_b64: &STANDARD.encode(&xml), certs: &[idp_cert()], sp_entity_id: SP, acs_url: ACS, idp_entity_id: IDP, in_response_to: "", now: NOW });
    assert_eq!(r, Err("wrong_in_response_to"));
}

#[test]
fn doctype_and_entities_are_refused_before_anything_else() {
    let xml = build(&opts());
    let with_dtd = format!("<!DOCTYPE r [<!ENTITY x \"y\">]>{xml}");
    assert_eq!(check(&with_dtd), Err("forbidden_xml"));
    let with_entity = xml.replace("g1</saml:AttributeValue>", "&x;</saml:AttributeValue>");
    assert_eq!(check(&with_entity), Err("forbidden_xml"));
    let bomb = "<?xml version=\"1.0\"?><!DOCTYPE lolz [<!ENTITY lol \"lol\"><!ENTITY lol2 \"&lol;&lol;&lol;&lol;&lol;\">]><lolz>&lol2;</lolz>";
    assert_eq!(check(bomb), Err("forbidden_xml"));
}

#[test]
fn weak_algorithms_and_odd_status_and_shapes_are_refused() {
    let mut o = opts();
    o.sig_alg = "http://www.w3.org/2000/09/xmldsig#rsa-sha1";
    assert_eq!(check(&build(&o)), Err("unsupported_signature_algorithm"));
    let mut o = opts();
    o.dig_alg = "http://www.w3.org/2000/09/xmldsig#sha1";
    assert_eq!(check(&build(&o)), Err("unsupported_digest"));
    let mut o = opts();
    o.status = "urn:oasis:names:tc:SAML:2.0:status:Responder";
    assert_eq!(check(&build(&o)), Err("status_not_success"));
    let mut o = opts();
    o.name_format = NAMEID_TRANSIENT;
    assert_eq!(check(&build(&o)), Err("transient_name_id"));
    let mut o = opts();
    o.extra_cond = "<saml:Condition xsi:type=\"x\" xmlns:xsi=\"http://www.w3.org/2001/XMLSchema-instance\"/>";
    assert_eq!(check(&build(&o)), Err("unsupported_condition"));
    let mut o = opts();
    o.authn = false;
    assert_eq!(check(&build(&o)), Err("no_authn"));
    let enc = build(&opts()).replace("<samlp:Status>", "<saml:EncryptedAssertion/><samlp:Status>");
    assert_eq!(check(&enc), Err("encrypted_assertion_unsupported"));
    assert_eq!(check("<a/>"), Err("not_a_response"));
    assert_eq!(check("not xml"), Err("malformed"));
    let r = validate(&Input { response_b64: "!!!", certs: &[idp_cert()], sp_entity_id: SP, acs_url: ACS, idp_entity_id: IDP, in_response_to: REQ, now: NOW });
    assert_eq!(r, Err("malformed"));
    let big = "A".repeat(MAX_RESPONSE_BYTES + 1);
    let r = validate(&Input { response_b64: &STANDARD.encode(big), certs: &[idp_cert()], sp_entity_id: SP, acs_url: ACS, idp_entity_id: IDP, in_response_to: REQ, now: NOW });
    assert_eq!(r, Err("malformed"));
}

#[test]
fn time_parse_and_format_round_trip() {
    assert_eq!(parse_time("2023-11-14T22:13:20Z"), Some(NOW));
    assert_eq!(parse_time("2023-11-14T22:13:20.123Z"), Some(NOW));
    assert_eq!(parse_time("1970-01-01T00:00:00Z"), Some(0));
    assert_eq!(parse_time("2024-02-29T00:00:00Z"), Some(1709164800));
    assert_eq!(parse_time("2023-11-14T22:13:20+01:00"), None);
    assert_eq!(parse_time("2023-13-14T22:13:20Z"), None);
    assert_eq!(parse_time("garbage"), None);
    for t in [0, 951782400, 1709164800, NOW, 4102444800] {
        assert_eq!(parse_time(&format_time(t)), Some(t));
    }
}

#[test]
fn metadata_import() {
    let cert = idp_cert();
    let xml = format!(
        "<md:EntityDescriptor xmlns:md=\"{NS_MD}\" xmlns:ds=\"{NS_DS}\" entityID=\"{IDP}\"><md:IDPSSODescriptor WantAuthnRequestsSigned=\"false\" protocolSupportEnumeration=\"{NS_P}\">\
<md:KeyDescriptor use=\"signing\"><ds:KeyInfo><ds:X509Data><ds:X509Certificate>\n{cert}\n</ds:X509Certificate></ds:X509Data></ds:KeyInfo></md:KeyDescriptor>\
<md:KeyDescriptor use=\"encryption\"><ds:KeyInfo><ds:X509Data><ds:X509Certificate>{}</ds:X509Certificate></ds:X509Data></ds:KeyInfo></md:KeyDescriptor>\
<md:SingleSignOnService Binding=\"urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST\" Location=\"https://idp.example.com/post\"/>\
<md:SingleSignOnService Binding=\"{BINDING_REDIRECT}\" Location=\"https://idp.example.com/sso\"/></md:IDPSSODescriptor></md:EntityDescriptor>",
        other_cert()
    );
    let m = parse_metadata(&xml).unwrap();
    assert_eq!(m.entity_id, IDP);
    assert_eq!(m.sso_url, "https://idp.example.com/sso");
    assert_eq!(m.certs, vec![cert]);
    assert!(!m.wants_signed_requests);
    assert_eq!(parse_metadata("<a/>"), Err("not_metadata"));
    assert_eq!(parse_metadata("<!DOCTYPE a><a/>"), Err("forbidden_xml"));
    let no_redirect = xml.replace(BINDING_REDIRECT, "urn:x");
    assert_eq!(parse_metadata(&no_redirect), Err("no_redirect_binding"));
    let no_cert = xml.replace(&idp_cert(), "AAAA");
    let no_cert = no_cert.replace(&other_cert(), "AAAA");
    assert_eq!(parse_metadata(&no_cert), Err("no_signing_certificate"));
}

#[test]
fn request_and_sp_metadata() {
    let req = authn_request("_x1", SP, ACS, "https://idp.example.com/sso", NOW);
    let d = Doc::parse(&req).unwrap();
    assert!(d.is(0, NS_P, "AuthnRequest"));
    assert_eq!(d.attr(0, "ID"), Some("_x1"));
    assert_eq!(d.attr(0, "IssueInstant"), Some("2023-11-14T22:13:20Z"));
    assert_eq!(d.attr(0, "AssertionConsumerServiceURL"), Some(ACS));
    // the redirect encoding is a valid stored-block DEFLATE stream carrying the text back
    let enc = redirect_encode(&req);
    let raw = STANDARD.decode(enc).unwrap();
    assert_eq!(raw[0], 1);
    let len = u16::from_le_bytes([raw[1], raw[2]]) as usize;
    assert_eq!(u16::from_le_bytes([raw[3], raw[4]]), !(len as u16));
    assert_eq!(&raw[5..], req.as_bytes());
    let md = sp_metadata(SP, ACS);
    let d = Doc::parse(&md).unwrap();
    assert_eq!(d.attr(0, "entityID"), Some(SP));
    let acs = d.descendants(0).into_iter().find(|&i| d.is(i, NS_MD, "AssertionConsumerService")).unwrap();
    assert_eq!(d.attr(acs, "Location"), Some(ACS));
}
