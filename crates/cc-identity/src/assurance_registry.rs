//! Validation and approval of operator-owned assurance roots and execution profiles.
use base64::{engine::general_purpose::URL_SAFE_NO_PAD,Engine};
use serde::Deserialize;
use serde_json::{json,Value};
use std::collections::BTreeSet;

fn name(s:&str)->bool {!s.is_empty() && s.len()<=128 && s.bytes().all(|b|b.is_ascii_alphanumeric() || b"_-.@:/".contains(&b))}
fn key(s:&str)->bool {URL_SAFE_NO_PAD.decode(s).ok().is_some_and(|k|k.len()==32 && k.iter().any(|b|*b!=0) && URL_SAFE_NO_PAD.encode(k)==s)}
fn actor(v:&Value)->Result<&str,&'static str>{v.as_str().filter(|s|s.len()==64 && s.bytes().all(|b|b.is_ascii_hexdigit())).ok_or("authenticated_approver_required")}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Observer {origin:String,public_key:String,categories:Vec<String>}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Profile {origin:String,image:String,timeout_s:u64}

/// Proposals are inactive. Neither a supplied `approved` flag nor a self-approval can activate a trust root.
pub fn propose(v:&Value)->Result<Value,&'static str>{
    let author=actor(&v["actor_ref"])?;
    let data=match v["kind"].as_str(){
        Some("observer")=>{
            let o:Observer=serde_json::from_value(v["config"].clone()).map_err(|_|"invalid_observer_config")?;
            let categories:BTreeSet<_>=o.categories.iter().cloned().collect();
            if !name(&o.origin) || !key(&o.public_key) || categories.is_empty() || categories.len()!=o.categories.len()
                || categories.iter().any(|c|!matches!(c.as_str(),"quality"|"security"|"cost"|"reliability"|"deployment")) {return Err("invalid_observer_config");}
            json!({"origin":o.origin,"public_key":o.public_key,"categories":categories})
        },
        Some("replay_profile")=>{
            let p:Profile=serde_json::from_value(v["config"].clone()).map_err(|_|"invalid_replay_profile")?;
            if !name(&p.origin){return Err("invalid_replay_profile");}
            crate::external_replay::plan(&json!({"image":p.image,"timeout_s":p.timeout_s,"execution_id":"00000000-0000-4000-8000-000000000001"}))?;
            json!({"origin":p.origin,"image":p.image,"timeout_s":p.timeout_s})
        },
        _=>return Err("invalid_assurance_registry_kind"),
    };
    Ok(json!({"config":data,"proposed_by":author,"approved_by":null,"enabled":false,"approved":false,"revoked":false,"state":"pending"}))
}

/// A distinct authenticated administrator activates a proposal; any authorized administrator can withdraw it.
pub fn transition(v:&Value)->Result<Value,&'static str>{
    let author=actor(&v["actor_ref"])?;
    let mut record=v["record"].clone();
    if !record.is_object(){return Err("assurance_object_unavailable");}
    match v["action"].as_str(){
        Some("approve") if record["state"]=="pending" && record["proposed_by"]!=author=>{
            record["approved_by"]=json!(author);record["enabled"]=json!(true);record["approved"]=json!(true);record["state"]=json!("active");
        },
        Some("revoke")=>{record["enabled"]=json!(false);record["revoked"]=json!(true);record["state"]=json!("revoked");},
        _=>return Err("distinct_authenticated_approver_required"),
    }
    Ok(record)
}

/// Only active, independently approved registry revisions may be used by the data plane.
pub fn active(v:&Value)->Result<Value,&'static str>{
    let record=&v["record"];
    if record["state"]!="active" || record["enabled"]!=true || record["approved"]!=true || record["revoked"]==true
        || record["approved_by"]==record["proposed_by"] || record["approved_by"].as_str().is_none_or(str::is_empty) {
        return Err("assurance_registry_not_active");
    }
    Ok(json!({"config":record["config"]}))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn a_new_observer_or_image_does_not_approve_itself(){
        let input=json!({"kind":"observer","actor_ref":"a".repeat(64),"config":{"origin":"external-ci","public_key":URL_SAFE_NO_PAD.encode([7;32]),"categories":["quality"]}});
        let proposed=propose(&input).unwrap();assert_eq!(proposed["enabled"],false);
        assert!(transition(&json!({"record":proposed,"actor_ref":"a".repeat(64),"action":"approve"})).is_err());
        assert_eq!(transition(&json!({"record":proposed,"actor_ref":"b".repeat(64),"action":"approve"})).unwrap()["enabled"],true);
    }
}
