//! Federated actor mapping and hop restrictions after signature verification against a pinned peer key.
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::BTreeSet;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Envelope {
    schema:u8, request_id:String, chain_id:String, target_install:String, target_workspace:String,
    target_asset:String, chain:Vec<String>, visited:Vec<String>, request:Value,
}
fn token(s:&str)->bool { !s.is_empty() && s.len()<=128 && s.bytes().all(|b|b.is_ascii_alphanumeric() || b"_-.@:/".contains(&b)) }
fn uuid(s:&str)->bool {s.len()==36 && s.bytes().enumerate().all(|(i,b)|if [8,13,18,23].contains(&i) {b==b'-'} else {b.is_ascii_digit() || (b'a'..=b'f').contains(&b)}) && s!="00000000-0000-0000-0000-000000000000"}

/// Apply local peer registration and map every foreign actor explicitly. This never grants catalog access.
pub fn accept(v:&Value)->Result<Value,&'static str> {
    let a=&v["agreement"];let claims=&v["verified_claims"];
    let now=v["now"].as_u64().ok_or("trusted_clock_required")?;
    if a["enabled"]!=true || a["local_approved"]!=true || a["remote_approved"]!=true || a["revoked"]==true
        || a["expires_at"].as_u64().is_none_or(|end|end<=now) {return Err("peer_agreement_not_active");}
    if a["remote_install"]!=claims["issuer"] || a["local_install"]!=claims["audience"]
        || a["revision"]!=claims["revision"] || a["remote_workspace"]!=claims["workspace"] || claims["purpose"]!="peer_call" {
        return Err("peer_assertion_scope_mismatch");
    }
    let e:Envelope=serde_json::from_value(v["envelope"].clone()).map_err(|_|"invalid_peer_envelope")?;
    if e.schema!=1 || !uuid(&e.request_id) || !uuid(&e.chain_id) || claims["object_id"]!=e.request_id
        || a["local_install"]!=e.target_install || a["local_workspace"]!=e.target_workspace || !token(&e.target_asset)
        || !a["allowed_assets"].as_array().is_some_and(|assets|assets.iter().any(|asset|asset==&e.target_asset)) {
        return Err("peer_target_not_authorized");
    }
    let max_hops=a["max_hops"].as_u64().filter(|n|(1..=8).contains(n)).ok_or("invalid_peer_hop_limit")?;
    if e.chain.is_empty() || e.chain.len()>8 || e.visited.is_empty() || e.visited.len()>max_hops as usize
        || e.visited.last().is_none_or(|last|a["remote_install"]!=last.as_str())
        || e.visited.iter().any(|install|install==&e.target_install || !token(install))
        || e.visited.iter().collect::<BTreeSet<_>>().len()!=e.visited.len() {return Err("peer_cycle_or_depth");}
    let mappings=a["principal_mappings"].as_object().ok_or("peer_principal_unmapped")?;
    let mut mapped=Vec::new();let mut unique=BTreeSet::new();
    for principal in e.chain {
        if !token(&principal) {return Err("peer_principal_unmapped");}
        let local=mappings.get(&principal).and_then(Value::as_str).filter(|p|token(p)).ok_or("peer_principal_unmapped")?;
        if !unique.insert(local.to_owned()) {return Err("peer_cycle_or_depth");}
        mapped.push(local.to_owned());
    }
    if mapped.iter().any(|p|p==&e.target_asset) {return Err("peer_cycle_or_depth");}
    if e.request["jsonrpc"]!="2.0" || !matches!(e.request["method"].as_str(),Some("SendMessage"|"GetTask"|"CancelTask")) {return Err("invalid_peer_a2a_request");}
    let mut visited=e.visited;visited.push(e.target_install);
    Ok(json!({"workspace":e.target_workspace,"target_asset":e.target_asset,"chain":mapped,"visited":visited,
        "chain_id":e.chain_id,"foreign_request_id":e.request_id,"request":e.request,
        "catalog_authorization_required":true,"profile_authorization_required":true,"consume_nonce_required":true,
        "role_ceiling":"operator"}))
}

/// Distributed request counters are host-owned database facts, never supplied by a peer.
pub fn budget(v:&Value)->Result<Value,&'static str> {
    let a=&v["agreement"];
    if v["requests"].as_u64().is_none_or(|n|a["rpm"].as_u64().is_none_or(|limit|limit==0 || n>=limit))
        || v["running"].as_u64().is_none_or(|n|a["concurrency"].as_u64().is_none_or(|limit|limit==0 || n>=limit)) {
        return Err("peer_rate_or_concurrency_limit");
    }
    Ok(json!({"allowed":true}))
}

/// Fixed, content-free federation lineage carried by host-issued delegation tickets.
pub fn lineage(v:&Value)->Result<Value,&'static str> {
    let l=&v["lineage"];
    if l.as_object().is_none_or(|m|m.len()!=2) || l["chain_id"].as_str().is_none_or(|s|!uuid(s)) {
        return Err("peer_cycle_or_depth");
    }
    let visited=l["visited"].as_array().filter(|a|!a.is_empty() && a.len()<=8).ok_or("peer_cycle_or_depth")?;
    let mut seen=BTreeSet::new();
    for item in visited {
        if !seen.insert(item.as_str().filter(|s|token(s)).ok_or("peer_cycle_or_depth")?) {return Err("peer_cycle_or_depth");}
    }
    Ok(l.clone())
}

/// Key rotation, withdrawal or expiry invalidates an agreement before either direction can execute.
pub fn active(v:&Value)->Result<Value,&'static str> {
    let a=&v["agreement"];
    let now=v["now"].as_u64().ok_or("trusted_clock_required")?;
    if a["enabled"]!=true || a["local_approved"]!=true || a["remote_approved"]!=true || a["revoked"]==true
        || a["expires_at"].as_u64().is_none_or(|t|t<=now) || a["local_public_key"]!=v["public_key"] || a["local_install"]!=v["install_id"] {
        return Err("peer_agreement_not_active");
    }
    Ok(json!({"active":true}))
}

/// Validate explicit bilateral registration fields; URL resolution and transport use the existing checked network client.
pub fn propose(v:&Value)->Result<Value,&'static str> {
    let c=v["config"].as_object().ok_or("invalid_peer_config")?;
    let fields=["remote_install","remote_workspace","remote_url","remote_public_key","local_asset_id","allowed_assets","remote_allowed_assets",
        "principal_mappings","max_hops","expires_at","rpm","concurrency","link_revision","local_card_revision","remote_card_revision"];
    if c.len()!=fields.len() || fields.iter().any(|k|!c.contains_key(*k)) {return Err("invalid_peer_config");}
    let now=v["now"].as_u64().ok_or("trusted_clock_required")?;
    let url=c["remote_url"].as_str().ok_or("invalid_peer_url")?;
    let local_http=v["allow_loopback"]==true && (url.starts_with("http://127.0.0.1:") || url.starts_with("http://localhost:"));
    if !(url.starts_with("https://") || local_http) || url.len()>2048
        || !url.bytes().all(|b|b.is_ascii_alphanumeric() || b"-._:/[]".contains(&b)) || url.contains("..") {return Err("invalid_peer_url");}
    for field in ["remote_install","remote_workspace","local_asset_id"] {
        if c[field].as_str().is_none_or(|s|!token(s)) {return Err("invalid_peer_config");}
    }
    for field in ["link_revision","local_card_revision","remote_card_revision"] {
        if c[field].as_str().is_none_or(|s|s.len()!=64 || !s.bytes().all(|b|b.is_ascii_digit() || (b'a'..=b'f').contains(&b))) {return Err("invalid_peer_config");}
    }
    use base64::{engine::general_purpose::URL_SAFE_NO_PAD,Engine};
    let key=URL_SAFE_NO_PAD.decode(c["remote_public_key"].as_str().ok_or("invalid_peer_key")?).map_err(|_|"invalid_peer_key")?;
    if key.len()!=32 || key.iter().all(|b|*b==0) {return Err("invalid_peer_key");}
    for field in ["allowed_assets","remote_allowed_assets"] {
        let assets=c[field].as_array().filter(|a|!a.is_empty() && a.len()<=100).ok_or("invalid_peer_config")?;
        if assets.iter().any(|a|a.as_str().is_none_or(|s|!token(s))) {return Err("invalid_peer_config");}
    }
    let mappings=c["principal_mappings"].as_object().filter(|m|!m.is_empty() && m.len()<=1000).ok_or("peer_principal_unmapped")?;
    if mappings.iter().any(|(k,value)|!token(k) || value.as_str().is_none_or(|s|!token(s))) {return Err("peer_principal_unmapped");}
    if c["max_hops"].as_u64().is_none_or(|n|!(1..=8).contains(&n)) || c["rpm"].as_u64().is_none_or(|n|!(1..=600).contains(&n))
        || c["concurrency"].as_u64().is_none_or(|n|!(1..=64).contains(&n))
        || c["expires_at"].as_u64().is_none_or(|end|end<=now || end>now.saturating_add(31_536_000))
        || c["remote_install"]==v["local_install"] {return Err("invalid_peer_config");}
    let mut result=Value::Object(c.clone());
    result["local_install"]=v["local_install"].clone();result["local_workspace"]=v["workspace"].clone();
    result["local_public_key"]=v["local_public_key"].clone();result["local_url"]=v["local_url"].clone();
    result["revision"]=c["link_revision"].clone();result["local_approved"]=json!(true);result["remote_approved"]=json!(false);
    result["enabled"]=json!(false);result["revoked"]=json!(false);result["state"]=json!("pending");
    Ok(result)
}

/// Body of a short-lived approval proof. Principal mappings stay private to the installation that owns them.
pub fn invitation(v:&Value)->Result<Value,&'static str> {
    let a=&v["agreement"];
    if a["local_approved"]!=true || a["revoked"]==true {return Err("peer_local_approval_required");}
    Ok(json!({"schema":1,"sender":a["local_install"],"receiver":a["remote_install"],"sender_workspace":a["local_workspace"],
        "receiver_workspace":a["remote_workspace"],"sender_public_key":a["local_public_key"],"receiver_public_key":a["remote_public_key"],
        "sender_url":a["local_url"],"receiver_url":a["remote_url"],"sender_assets":a["allowed_assets"],"receiver_assets":a["remote_allowed_assets"],
        "sender_card_revision":a["local_card_revision"],"receiver_card_revision":a["remote_card_revision"],"revision":a["revision"]}))
}

/// Accept only a counterparty approval that mirrors the locally pinned identity, endpoint, cards and asset sets.
pub fn confirm(v:&Value)->Result<Value,&'static str> {
    let mut a=v["agreement"].clone();let body=&v["proof"];let claims=&v["verified_claims"];
    if claims["purpose"]!="peer_agreement" || claims["issuer"]!=a["remote_install"] || claims["audience"]!=a["local_install"]
        || claims["revision"]!=a["revision"] || a["revoked"]==true || a["local_approved"]!=true || body["schema"]!=1 {return Err("peer_remote_approval_invalid");}
    for (field,expected) in [("sender","remote_install"),("receiver","local_install"),("sender_workspace","remote_workspace"),
        ("receiver_workspace","local_workspace"),("sender_public_key","remote_public_key"),("receiver_public_key","local_public_key"),
        ("sender_url","remote_url"),("receiver_url","local_url"),("sender_assets","remote_allowed_assets"),("receiver_assets","allowed_assets"),
        ("sender_card_revision","remote_card_revision"),("receiver_card_revision","local_card_revision"),("revision","revision")] {
        if body[field]!=a[expected] {return Err("peer_remote_approval_invalid");}
    }
    a["remote_approved"]=json!(true);a["enabled"]=json!(true);a["state"]=json!("active");
    Ok(a)
}

#[cfg(test)]
mod tests {
    use super::*;
    fn request()->Value {
        json!({"now":100,"agreement":{"enabled":true,"local_approved":true,"remote_approved":true,"expires_at":1000,
            "local_install":"b","remote_install":"a","revision":"revision","remote_workspace":"wa","local_workspace":"wb",
            "allowed_assets":["asset_worker"],"max_hops":3,"principal_mappings":{"foreign_user":"local_user","foreign_agent":"local_agent"}},
            "verified_claims":{"issuer":"a","audience":"b","workspace":"wa","revision":"revision","purpose":"peer_call","object_id":"00000000-0000-4000-8000-000000000001"},
            "envelope":{"schema":1,"request_id":"00000000-0000-4000-8000-000000000001","chain_id":"00000000-0000-4000-8000-000000000002",
                "target_install":"b","target_workspace":"wb","target_asset":"asset_worker","chain":["foreign_user","foreign_agent"],"visited":["a"],
                "request":{"jsonrpc":"2.0","method":"SendMessage","params":{}}}})
    }
    #[test]
    fn foreign_roles_are_never_authority_and_every_actor_needs_mapping() {
        let mut v=request();let result=accept(&v).unwrap();
        assert_eq!(result["chain"],json!(["local_user","local_agent"]));
        assert_eq!(result["catalog_authorization_required"],true);
        v["envelope"]["chain"]=json!(["foreign_admin"]);assert_eq!(accept(&v).unwrap_err(),"peer_principal_unmapped");
        v=request();v["envelope"]["visited"]=json!(["b","a"]);assert_eq!(accept(&v).unwrap_err(),"peer_cycle_or_depth");
        v=request();v["agreement"]["remote_approved"]=json!(false);assert!(accept(&v).is_err());
    }
}
