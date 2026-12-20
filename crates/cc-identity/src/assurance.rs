//! Purpose-separated, body-bound attestations for federation and production assurance.
//! No I/O, ambient clock, trust discovery or authorization by self-declared keys.
use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine};
use ring::signature::{Ed25519KeyPair, KeyPair, UnparsedPublicKey, ED25519};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

const DOMAIN: &[u8] = b"context-compiler-assurance-v1\0";
const MAX_BODY: usize = 4 * 1024 * 1024;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum Purpose { PeerCall, PeerReply, PeerAgreement, ProductionOutcome, ReplayExecution, DeploymentObservation, RolloutCertificate }

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Claims {
    schema: u8,
    purpose: Purpose,
    issuer: String,
    audience: String,
    workspace: String,
    object_id: String,
    nonce: String,
    revision: String,
    issued_at: u64,
    expires_at: u64,
}

fn identifier(s: &str) -> bool {
    !s.is_empty() && s.len() <= 128 && s.bytes().all(|c|c.is_ascii_alphanumeric() || b"_-.:/".contains(&c))
}
fn uuid(s: &str) -> bool {
    // Keep one canonical spelling without adding a second UUID dependency here.
    s.len()==36 && s.bytes().enumerate().all(|(i,c)| if [8,13,18,23].contains(&i) {c==b'-'} else {c.is_ascii_digit() || (b'a'..=b'f').contains(&c)})
        && s!="00000000-0000-0000-0000-000000000000"
}
fn validate(c: &Claims, now: u64) -> Result<(), &'static str> {
    let lifetime=if matches!(c.purpose,Purpose::PeerCall|Purpose::PeerReply) {60} else {300};
    if c.schema!=1 || !identifier(&c.issuer) || !identifier(&c.audience) || !identifier(&c.workspace)
        || !uuid(&c.object_id) || !uuid(&c.nonce) || c.revision.len()!=64
        || !c.revision.bytes().all(|b|b.is_ascii_digit() || (b'a'..=b'f').contains(&b)) {
        return Err("invalid_attestation_claims");
    }
    if c.issued_at>now.saturating_add(5) || c.expires_at<=now || c.expires_at<=c.issued_at
        || c.expires_at-c.issued_at>lifetime {return Err("attestation_expired_or_invalid_window");}
    Ok(())
}
fn message(claims: &[u8], body: &[u8]) -> Vec<u8> {
    let mut value=Vec::with_capacity(DOMAIN.len()+16+claims.len()+body.len());
    value.extend_from_slice(DOMAIN);
    value.extend_from_slice(&(claims.len() as u64).to_le_bytes());value.extend_from_slice(claims);
    value.extend_from_slice(&(body.len() as u64).to_le_bytes());value.extend_from_slice(body);
    value
}
fn canonical(c: &Claims) -> Result<String,&'static str> {
    crate::runtime_sign::canonical(&serde_json::to_value(c).map_err(|_|"invalid_attestation_claims")?)
        .ok_or("invalid_attestation_claims")
}

/// Native JSON boundary. The secret is a host-held signing seed, never part of the JSON request.
/// Verification uses a public key supplied by the host's approved registry, not by token claims.
pub fn call(v: &Value, secret: Option<&[u8]>) -> Result<Value, &'static str> {
    let op=v["op"].as_str().ok_or("invalid_assurance_operation")?;
    if op=="record_digest" || op=="record_verify" {
        let key: &[u8;32]=secret.and_then(|s|s.try_into().ok()).ok_or("assurance_revision_key_required")?;
        fn sorted(value:&Value)->Value {
            match value {
                Value::Object(map)=>{
                    let items:std::collections::BTreeMap<_,_>=map.iter().map(|(k,v)|(k.clone(),sorted(v))).collect();
                    Value::Object(items.into_iter().collect())
                },
                Value::Array(items)=>Value::Array(items.iter().map(sorted).collect()),
                _=>value.clone(),
            }
        }
        let domain=blake3::derive_key("cc-assurance-record-revision-v1",key);
        let bytes=serde_json::to_vec(&sorted(&v["value"])).map_err(|_|"invalid_assurance_record")?;
        let digest=blake3::keyed_hash(&domain,&bytes).to_hex().to_string();
        if op=="record_verify" {
            use subtle::ConstantTimeEq;
            let expected=v["digest"].as_str().ok_or("assurance_record_integrity_failure")?;
            if !bool::from(digest.as_bytes().ct_eq(expected.as_bytes())) || v["value"]["schema"]!=1
                || ["kind","object_id","workspace","record_id","epoch","state","actor_ref"].iter()
                    .any(|field|v["metadata"][*field].is_null() || v["metadata"][*field]!=v["value"][*field]) {
                return Err("assurance_record_integrity_failure");
            }
            return Ok(json!({"verified":true}));
        }
        return Ok(json!({"digest":digest}));
    }
    if op=="replay_plan" {return crate::external_replay::plan(v);}
    if op=="replay_compare" {return crate::external_replay::compare(v);}
    if op=="replay_step" {return crate::external_replay::step(v);}
    if op=="replay_tape_validate" {return crate::external_replay::tape(v);}
    if op=="replay_definition" {return crate::external_replay::definition(v);}
    if op=="replay_sandbox_check" {return crate::external_replay::sandbox(v);}
    if op=="production_observation" {return crate::production::observation(v);}
    if op=="rollout_plan" {return crate::production::plan(v);}
    if op=="rollout_policy_current" {return crate::production::policy_current(v);}
    if op=="production_assignment" {return crate::production::assign(v,secret);}
    if op=="deployment_validate" {return crate::production::deployment(v);}
    if op=="certificate_validate" {return crate::production::certificate(v);}
    if op=="production_evaluate" {return crate::production::evaluate(v);}
    if op=="rollout_transition" {return crate::production::transition(v);}
    if op=="peer_accept" {return crate::peer::accept(v);}
    if op=="peer_budget" {return crate::peer::budget(v);}
    if op=="peer_lineage" {return crate::peer::lineage(v);}
    if op=="peer_active" {return crate::peer::active(v);}
    if op=="peer_propose" {return crate::peer::propose(v);}
    if op=="peer_invitation" {return crate::peer::invitation(v);}
    if op=="peer_confirm" {return crate::peer::confirm(v);}
    if op=="registry_propose" {return crate::assurance_registry::propose(v);}
    if op=="registry_transition" {return crate::assurance_registry::transition(v);}
    if op=="registry_active" {return crate::assurance_registry::active(v);}
    if op=="public_key" {
        let pair=Ed25519KeyPair::from_seed_unchecked(secret.ok_or("signing_key_required")?).map_err(|_|"invalid_signing_key")?;
        return Ok(json!({"public_key":URL_SAFE_NO_PAD.encode(pair.public_key().as_ref())}));
    }
    let now=v["now"].as_u64().ok_or("trusted_clock_required")?;
    let body=v["body"].as_str().ok_or("attestation_body_required")?.as_bytes();
    if body.len()>MAX_BODY {return Err("attestation_body_limit");}
    match op {
        "sign"=>{
            let c:Claims=serde_json::from_value(v["claims"].clone()).map_err(|_|"invalid_attestation_claims")?;
            validate(&c,now)?;
            let payload=canonical(&c)?;
            let pair=Ed25519KeyPair::from_seed_unchecked(secret.ok_or("signing_key_required")?).map_err(|_|"invalid_signing_key")?;
            let signature=pair.sign(&message(payload.as_bytes(),body));
            Ok(json!({"token":format!("ccas1.{}.{}",URL_SAFE_NO_PAD.encode(payload.as_bytes()),URL_SAFE_NO_PAD.encode(signature.as_ref()))}))
        },
        "verify"=>{
            let token=v["token"].as_str().filter(|t|t.len()<=4096).ok_or("invalid_attestation")?;
            let parts:Vec<_>=token.split('.').collect();
            if parts.len()!=3 || parts[0]!="ccas1" {return Err("invalid_attestation");}
            let payload=URL_SAFE_NO_PAD.decode(parts[1]).map_err(|_|"invalid_attestation")?;
            let signature=URL_SAFE_NO_PAD.decode(parts[2]).map_err(|_|"invalid_attestation")?;
            let key=URL_SAFE_NO_PAD.decode(v["public_key"].as_str().ok_or("trusted_key_required")?).map_err(|_|"trusted_key_required")?;
            if key.len()!=32 || signature.len()!=64 {return Err("invalid_attestation");}
            UnparsedPublicKey::new(&ED25519,key).verify(&message(&payload,body),&signature).map_err(|_|"invalid_attestation_signature")?;
            let c:Claims=serde_json::from_slice(&payload).map_err(|_|"invalid_attestation_claims")?;
            if canonical(&c)?.as_bytes()!=payload {return Err("noncanonical_attestation");}
            validate(&c,now)?;
            let expected:Purpose=serde_json::from_value(v["purpose"].clone()).map_err(|_|"attestation_purpose_required")?;
            if c.purpose!=expected || Some(c.issuer.as_str())!=v["issuer"].as_str() || Some(c.audience.as_str())!=v["audience"].as_str()
                || Some(c.workspace.as_str())!=v["workspace"].as_str() || Some(c.revision.as_str())!=v["revision"].as_str()
                || Some(c.object_id.as_str())!=v["object_id"].as_str() {return Err("attestation_scope_mismatch");}
            Ok(json!({"verified":true,"claims":c,"replay_consumption_required":true}))
        },
        _=>Err("invalid_assurance_operation"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn signatures_bind_body_purpose_scope_revision_and_clock() {
        let seed=[7;32];
        let public=call(&json!({"op":"public_key"}),Some(&seed)).unwrap()["public_key"].clone();
        let claims=json!({"schema":1,"purpose":"peer_call","issuer":"install_a","audience":"install_b","workspace":"ws_a",
            "object_id":"00000000-0000-4000-8000-000000000001","nonce":"00000000-0000-4000-8000-000000000002",
            "revision":"a".repeat(64),"issued_at":100,"expires_at":160});
        let signed=call(&json!({"op":"sign","claims":claims,"now":100,"body":"private prompt"}),Some(&seed)).unwrap();
        assert!(!signed.to_string().contains("private"));
        let mut request=json!({"op":"verify","public_key":public,"token":signed["token"],"body":"private prompt","now":101,
            "issuer":"install_a","audience":"install_b","workspace":"ws_a","object_id":claims["object_id"],"revision":claims["revision"],"purpose":"peer_call"});
        assert_eq!(call(&request,None).unwrap()["verified"],true);
        for (field,value) in [("body",json!("changed")),("purpose",json!("production_outcome")),("workspace",json!("ws_other")),("revision",json!("b".repeat(64))),("now",json!(160))] {
            let old=request[field].clone();request[field]=value;assert!(call(&request,None).is_err());request[field]=old;
        }
        assert!(call(&request,Some(&[8;32])).is_ok()); // verification never trusts a supplied signing seed
    }
}
