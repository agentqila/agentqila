//! Production observer scope checks and measurable rollout gates. No operator scores become observations.
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Deserialize)]
#[serde(rename_all="snake_case")]
enum Category { Quality, Security, Cost, Reliability }
#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Observation {
    schema:u8, run_id:String, rollout_id:String, window_id:String, revision:String,
    arm:String, category:Category, measured_at:u64, value:u64, latency_ms:u64,
}
fn id(s:&str)->bool {s.len()==36 && s.bytes().enumerate().all(|(i,b)|if [8,13,18,23].contains(&i) {b==b'-'} else {b.is_ascii_digit() || (b'a'..=b'f').contains(&b)}) && s!="00000000-0000-0000-0000-000000000000"}
fn digest(s:&str)->bool {s.len()==64 && s.bytes().all(|b|b.is_ascii_digit() || (b'a'..=b'f').contains(&b))}
fn category(value:Category)->&'static str {match value {Category::Quality=>"quality",Category::Security=>"security",Category::Cost=>"cost",Category::Reliability=>"reliability"}}

/// Validate an already signature-verified observation against host-owned observer and execution records.
pub fn observation(v:&Value)->Result<Value,&'static str> {
    let o:Observation=serde_json::from_value(v["observation"].clone()).map_err(|_|"invalid_production_observation")?;
    let observer=&v["observer"];let execution=&v["execution"];let claims=&v["verified_claims"];
    let now=v["now"].as_u64().ok_or("trusted_clock_required")?;
    if o.schema!=1 || !id(&o.run_id) || !id(&o.rollout_id) || !id(&o.window_id) || !digest(&o.revision)
        || !matches!(o.arm.as_str(),"baseline"|"candidate") || o.measured_at>now.saturating_add(5)
        || now.saturating_sub(o.measured_at)>300 || o.latency_ms>86_400_000
        || if o.category==Category::Cost {o.value>1_000_000_000_000} else {o.value>1} {
        return Err("invalid_production_observation");
    }
    if observer["enabled"]!=true || observer["approved"]!=true || observer["revoked"]==true
        || !observer["categories"].as_array().is_some_and(|items|items.iter().any(|item|item==category(o.category)))
        || observer["id"]!=claims["issuer"] || claims["purpose"]!="production_outcome"
        || claims["object_id"]!=o.run_id || claims["revision"]!=o.revision {
        return Err("production_observer_not_authorized");
    }
    if observer["origin"].as_str().is_none_or(str::is_empty) || observer["origin"]==execution["producer_origin"]
        || observer["public_key"]==execution["producer_public_key"] {return Err("production_observer_not_independent");}
    if execution["observed"]!=true || execution["complete"]!=true || execution["environment"]!="production"
        || v["rollout_id"]!=o.rollout_id || v["window_id"]!=o.window_id
        || execution["run_id"]!=o.run_id || execution["rollout_id"]!=o.rollout_id || execution["window_id"]!=o.window_id
        || execution["revision"]!=o.revision || execution["arm"]!=o.arm
        || execution["workspace"]!=claims["workspace"] {
        return Err("production_execution_binding_missing");
    }
    if execution["completed_at"].as_u64().is_none_or(|t|t>o.measured_at)
        || execution["deployment_id"].as_str().is_none_or(|s|!id(s))
        || execution["deployment_id"]!=v["deployment"]["deployment_id"] || execution["window_id"]!=v["deployment"]["window_id"] {
        return Err("production_execution_binding_missing");
    }
    Ok(json!({"run_id":o.run_id,"rollout_id":o.rollout_id,"window_id":o.window_id,"revision":o.revision,"arm":o.arm,
        "category":category(o.category),"measured_at":o.measured_at,"value":o.value,"latency_ms":o.latency_ms,
        "observer_id":observer["id"],"observer_key":observer["public_key"],"observer_origin":observer["origin"],
        "observer_epoch":observer["epoch"],"deployment_id":execution["deployment_id"],"source_evidence":"authenticated_production_observer"}))
}

#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Policy {
    minimum_samples:u64, window_seconds:u64, minimum_quality_ppm:u64, minimum_success_ppm:u64,
    max_cost_ratio_ppm:u64, max_latency_ratio_ppm:u64, certificate_ttl_s:u64,
}
fn policy(v:&Value)->Result<Policy,&'static str> {
    let p:Policy=serde_json::from_value(v.clone()).map_err(|_|"invalid_rollout_policy")?;
    if !(20..=10_000).contains(&p.minimum_samples) || !(900..=86_400).contains(&p.window_seconds)
        || !(900_000..=1_000_000).contains(&p.minimum_quality_ppm) || !(950_000..=1_000_000).contains(&p.minimum_success_ppm)
        || !(1_000_000..=2_000_000).contains(&p.max_cost_ratio_ppm) || !(1_000_000..=2_000_000).contains(&p.max_latency_ratio_ppm)
        || !(30..=300).contains(&p.certificate_ttl_s) {return Err("invalid_rollout_policy");}
    Ok(p)
}

/// Create a rollout only for two approved, fingerprinted revisions and independent observer roots.
pub fn plan(v:&Value)->Result<Value,&'static str> {
    policy(&v["policy"])?;
    if !v["approval_policy"].is_object() || !matches!(v["approval_policy"]["policy"].as_str(),Some("manual"|"rule")) {
        return Err("production_approval_policy_required");
    }
    for reference in [&v["candidate"],&v["baseline"]] {
        if ["workflow_id","version_id"].iter().any(|k|reference[*k].as_str().is_none_or(|s|!id(s)))
            || ["digest","fingerprint"].iter().any(|k|reference[*k].as_str().is_none_or(|s|!digest(s))) {
            return Err("production_revision_fingerprint_required");
        }
    }
    if v["candidate"]["fingerprint"]==v["baseline"]["fingerprint"] {return Err("production_distinct_revisions_required");}
    let observers=v["observers"].as_array().filter(|a|a.len()>=3 && a.len()<=16).ok_or("independent_observers_missing")?;
    let mut seen=BTreeSet::new();let mut keys=BTreeSet::new();let mut origins=BTreeSet::new();let mut categories=BTreeSet::new();
    for observer in observers {
        let oid=observer.as_str().filter(|s|id(s)).ok_or("production_observer_not_authorized")?;
        if !seen.insert(oid) {return Err("duplicate_production_observer");}
        let config=&v["roots"][oid]["config"];
        keys.insert(config["public_key"].as_str().ok_or("production_observer_not_authorized")?);
        origins.insert(config["origin"].as_str().ok_or("production_observer_not_authorized")?);
        for c in config["categories"].as_array().ok_or("production_observer_not_authorized")? {
            categories.insert(c.as_str().ok_or("production_observer_not_authorized")?);
        }
    }
    let deployment=v["deployment_observer"].as_str().filter(|s|id(s)).ok_or("deployment_observer_not_authorized")?;
    if keys.len()<3 || origins.len()<3 || ["quality","security","cost","reliability"].iter().any(|c|!categories.contains(c))
        || !v["roots"][deployment]["config"]["categories"].as_array().is_some_and(|a|a.iter().any(|c|c=="deployment")) {
        return Err("independent_observers_missing");
    }
    Ok(json!({"candidate":v["candidate"],"baseline":v["baseline"],"policy":v["policy"],"observers":observers,
        "deployment_observer":deployment,"roots":v["roots"],"approval_policy":v["approval_policy"],"stage":0,"percent":0,"state":"planned","certified":false}))
}

/// Approval policy changes invalidate observed rollout state even if the old mode is later restored.
pub fn policy_current(v:&Value)->Result<Value,&'static str> {
    if !v["expected"].is_object() || v["expected"]!=v["current"] {return Err("production_policy_changed");}
    Ok(json!({"current":true}))
}

/// Select an arm from a host-generated run id with a host key. User-supplied scores never affect assignment.
pub fn assign(v:&Value,secret:Option<&[u8]>)->Result<Value,&'static str> {
    let key:&[u8;32]=secret.and_then(|s|s.try_into().ok()).ok_or("production_assignment_key_required")?;
    let run=v["run_id"].as_str().filter(|s|id(s)).ok_or("production_execution_binding_missing")?;
    let r=&v["rollout"];let d=&v["deployment"];
    let now=v["now"].as_u64().ok_or("trusted_clock_required")?;
    let p=policy(&r["policy"])?;
    if r["state"]!="canary" || d["window_id"]!=r["window_id"] || d["percent"]!=r["percent"]
        || d["revision"]!=r["candidate"]["digest"] || d["environment"]!="production"
        || r["started_at"].as_u64().is_none_or(|s|s>now || now>s.saturating_add(p.window_seconds)) {
        return Err("production_deployment_not_current");
    }
    let percent=r["percent"].as_u64().filter(|n|*n<=100).ok_or("invalid_rollout_stage")?;
    let input=serde_json::to_vec(&json!(["cc-production-assignment-v1",v["workspace"],v["rollout_id"],r["window_id"],run])).map_err(|_|"invalid_production_assignment")?;
    let h=blake3::keyed_hash(key,&input);let n=u64::from_le_bytes(h.as_bytes()[..8].try_into().unwrap())%100;
    let arm=if n<percent {"candidate"} else {"baseline"};
    Ok(json!({"arm":arm,"reference":r[arm],"window_id":r["window_id"],"deployment_id":d["deployment_id"]}))
}

/// Check a signed deployment observation against the exact stage, revision and observation window.
pub fn deployment(v:&Value)->Result<Value,&'static str> {
    let o=&v["observation"];let r=&v["rollout"];let claims=&v["verified_claims"];
    let now=v["now"].as_u64().ok_or("trusted_clock_required")?;
    let expected_revision=if r["state"]=="rollback_required" && o["percent"]==0 {&r["baseline"]["digest"]} else {&r["candidate"]["digest"]};
    if o.as_object().is_none_or(|m|m.len()!=10) || o["schema"]!=1 || o["rollout_id"]!=v["rollout_id"]
        || o["window_id"]!=r["window_id"] || o["revision"]!=*expected_revision || o["environment"]!="production"
        || o["deployment_id"].as_str().is_none_or(|s|!id(s)) || o["producer_origin"].as_str().is_none_or(str::is_empty)
        || o["producer_public_key"].as_str().is_none_or(str::is_empty)
        || o["observed_at"].as_u64().is_none_or(|t|t>now || now.saturating_sub(t)>300)
        || (o["percent"]!=r["percent"] && !(r["state"]=="rollback_required" && o["percent"]==0))
        || claims["purpose"]!="deployment_observation" || claims["object_id"]!=v["rollout_id"]
        || claims["revision"]!=o["revision"] || v["observer"]["origin"]==o["producer_origin"]
        || v["observer"]["public_key"]==o["producer_public_key"] {
        return Err("deployment_observation_invalid");
    }
    Ok(o.clone())
}

/// A certificate is valid only for its current trust epoch, deployment, workflow, revision and bounded window.
pub fn certificate(v:&Value)->Result<Value,&'static str> {
    let c=&v["certificate"];let r=&v["rollout"];
    let now=v["now"].as_u64().ok_or("trusted_clock_required")?;
    if v["state"]!="certified" || c["rollout_revision"]!=v["rollout_revision"] || c["candidate"]!=r["candidate"]
        || c["candidate"]["workflow_id"]!=v["workflow_id"] || c["candidate"]["version_id"]!=v["version_id"]
        || c["deployment_revision"]!=v["deployment_revision"] || c["window_id"]!=r["window_id"]
        || c["signer_public_key"]!=v["public_key"] || c["expires_at"].as_u64().is_none_or(|t|t<=now || t>now.saturating_add(300)) {
        return Err("production_certificate_invalid_or_expired");
    }
    Ok(json!({"certified":true}))
}

/// Aggregate only host-verified, current-observer-epoch records for the exact rollout/window.
pub fn evaluate(v:&Value)->Result<Value,&'static str> {
    let p=policy(&v["policy"])?;
    let now=v["now"].as_u64().ok_or("trusted_clock_required")?;
    let started=v["started_at"].as_u64().ok_or("rollout_window_required")?;
    let records=v["records"].as_array().filter(|r|r.len()<=80_000).ok_or("production_evidence_bounds")?;
    let assignments=v["assignments"].as_array().filter(|r|r.len()<=20_000).ok_or("production_assignments_required")?;
    let mut runs:BTreeMap<String,BTreeMap<Category,&Value>>=BTreeMap::new();
    let mut missing=BTreeSet::new();let mut keys=BTreeSet::new();let mut origins=BTreeSet::new();let mut security_failed=false;
    for record in records {
        if record["source_evidence"]!="authenticated_production_observer" || record["current_observer_epoch"]!=record["observer_epoch"]
            || record["observer_enabled"]!=true || record["rollout_id"]!=v["rollout_id"]
            || record["window_id"]!=if v["full_deployment"]==true && record["arm"]=="baseline" {v["baseline_window_id"].clone()} else {v["window_id"].clone()} {return Err("production_evidence_invalidated");}
        let kind:Category=serde_json::from_value(record["category"].clone()).map_err(|_|"invalid_production_observation")?;
        security_failed|=kind==Category::Security && record["value"].as_u64()==Some(0);
        let id=record["run_id"].as_str().ok_or("invalid_production_observation")?.to_owned();
        if runs.entry(id).or_default().insert(kind,record).is_some() {return Err("duplicate_production_measurement");}
        keys.insert(record["observer_key"].as_str().ok_or("production_observer_not_independent")?);
        origins.insert(record["observer_origin"].as_str().ok_or("production_observer_not_independent")?);
    }
    let mut n=[0u64;2];let mut quality=[0u64;2];let mut successful=[0u64;2];let mut cost=[0u128;2];
    let mut latencies=[Vec::<u64>::new(),Vec::<u64>::new()];let mut seen=BTreeSet::new();
    for assignment in assignments {
        let run=assignment["run_id"].as_str().ok_or("production_assignments_required")?;
        if !seen.insert(run) {return Err("duplicate_production_assignment");}
        let arm=match assignment["arm"].as_str() {Some("baseline")=>0,Some("candidate")=>1,_=>return Err("invalid_production_assignment")};
        let Some(values)=runs.get(run) else {missing.insert("unobserved_assigned_runs");continue;};
        if values.len()!=4 {missing.insert("production_measurements_missing");continue;}
        for record in values.values() {
            let earliest=if arm==0 && v["full_deployment"]==true {v["baseline_started_at"].as_u64().ok_or("production_baseline_window_missing")?} else {started};
            let expected_deployment=if arm==0 && v["full_deployment"]==true {&v["baseline_deployment_id"]} else {&v["deployment_id"]};
            if record["revision"]!=assignment["revision"] || record["arm"]!=assignment["arm"]
                || expected_deployment.as_str().is_none_or(|s|!id(s))
                || record["deployment_id"]!=assignment["deployment_id"] || record["deployment_id"]!=*expected_deployment
                || record["measured_at"].as_u64().is_none_or(|t|t<earliest || t>now) {return Err("production_execution_binding_missing");}
        }
        if values[&Category::Quality]["observer_key"]==values[&Category::Security]["observer_key"]
            || values[&Category::Quality]["observer_origin"]==values[&Category::Security]["observer_origin"] {
            return Err("production_observer_not_independent");
        }
        let value=|category:Category|values[&category]["value"].as_u64()
            .filter(|n|*n<=if category==Category::Cost {1_000_000_000_000} else {1}).ok_or("invalid_production_observation");
        n[arm]+=1;quality[arm]+=value(Category::Quality)?;successful[arm]+=value(Category::Reliability)?;
        cost[arm]+=value(Category::Cost)? as u128;
        security_failed|=value(Category::Security)?!=1;
        latencies[arm].push(values[&Category::Reliability]["latency_ms"].as_u64().ok_or("invalid_production_observation")?);
    }
    if runs.keys().any(|r|!seen.contains(r.as_str())) {return Err("unassigned_production_evidence");}
    if keys.len()<3 || origins.len()<3 {missing.insert("independent_observers_missing");}
    if now<started.saturating_add(p.window_seconds) {missing.insert("observation_window_incomplete");}
    if now>started.saturating_add(p.window_seconds).saturating_add(300) {missing.insert("observation_window_stale");}
    if v["full_deployment"]==true && v["baseline_started_at"].as_u64().is_none_or(|t|t>started || now.saturating_sub(t)>p.window_seconds.saturating_mul(3)) {
        missing.insert("production_baseline_evidence_stale");
    }
    if n.iter().any(|n|*n<p.minimum_samples) {missing.insert("production_samples_missing");}
    for values in &mut latencies {values.sort_unstable();}
    let p95=|a:&Vec<u64>|a.get((a.len()*95).div_ceil(100).saturating_sub(1)).copied().unwrap_or(0) as u128;
    let quality_pass=quality[1] as u128*1_000_000>=n[1] as u128*p.minimum_quality_ppm as u128
        && quality[1] as u128*n[0] as u128>=quality[0] as u128*n[1] as u128;
    let reliability_pass=successful[1] as u128*1_000_000>=n[1] as u128*p.minimum_success_ppm as u128
        && p95(&latencies[1])*1_000_000<=p95(&latencies[0])*p.max_latency_ratio_ppm as u128;
    let cost_pass=cost[1]*n[0] as u128*1_000_000<=cost[0]*n[1] as u128*p.max_cost_ratio_ppm as u128;
    let passed=missing.is_empty() && !security_failed && quality_pass && reliability_pass && cost_pass;
    Ok(json!({"passed":passed,"security_failed":security_failed,"missing":missing,"samples":n,
        "gates":{"quality":quality_pass,"security":!security_failed,"reliability":reliability_pass,"cost":cost_pass},
        "source_evidence":"authenticated_production_observers","certificate_ttl_s":p.certificate_ttl_s}))
}

/// Durable controller transition; the host locks the current rollout row and supplies verified deployment facts.
pub fn transition(v:&Value)->Result<Value,&'static str> {
    let state=v["state"].as_str().ok_or("invalid_rollout_state")?;
    let action=v["action"].as_str().ok_or("invalid_rollout_action")?;
    let stage=v["stage"].as_u64().filter(|s|*s<=4).ok_or("invalid_rollout_stage")?;
    let percentages=[5u64,25,50,95,100];
    if action=="abort" && matches!(state,"planned"|"canary"|"certified") {return Ok(json!({"state":"rollback_required","stage":stage,"percent":percentages[stage as usize],"certified":false}));}
    if action=="rollback_confirm" && state=="rollback_required" && v["baseline_deployment_verified"]==true {
        return Ok(json!({"state":"rolled_back","stage":stage,"percent":0,"certified":false}));
    }
    if v["approval_valid"]!=true || v["revision_current"]!=true || v["observers_current"]!=true {return Err("rollout_approval_or_trust_missing");}
    if state=="planned" && action=="start" {return Ok(json!({"state":"canary","stage":0,"percent":5,"certified":false}));}
    if state!="canary" || action!="advance" {return Err("invalid_rollout_transition");}
    if v["deployment_verified"]!=true || v["deployment_percent"].as_u64()!=Some(percentages[stage as usize]) {return Err("rollout_deployment_not_observed");}
    let mut input=v["evidence"].clone();
    input["full_deployment"]=json!(stage==4);
    if stage==4 && v["deployment_observed_at"].as_u64().is_none_or(|t|input["started_at"].as_u64().is_none_or(|start|start<t)) {
        return Err("rollout_full_deployment_window_missing");
    }
    let evidence=evaluate(&input)?;
    if evidence["security_failed"]==true || evidence["missing"].as_array().is_some_and(|a|a.iter().any(|v|v=="observation_window_stale"))
        || (evidence["missing"].as_array().is_some_and(Vec::is_empty) && evidence["passed"]!=true) {
        return Ok(json!({"state":"rollback_required","stage":stage,"percent":percentages[stage as usize],"certified":false,"evidence":evidence}));
    }
    if evidence["passed"]!=true {return Err("rollout_production_evidence_incomplete");}
    Ok(json!({"state":if stage==4 {"certified"} else {"canary"},"stage":(stage+1).min(4),
        "percent":percentages[((stage+1).min(4)) as usize],"certified":stage==4,"evidence":evidence}))
}

#[cfg(test)]
mod tests {
    use super::*;
    fn corpus()->Value {
        let mut records=Vec::new();let mut assignments=Vec::new();
        for arm in ["baseline","candidate"] {for i in 0..20 {
            let run=format!("{arm}_{i}");
            assignments.push(json!({"run_id":run,"arm":arm,"revision":"a".repeat(64),"deployment_id":"00000000-0000-4000-8000-000000000001"}));
            for kind in ["quality","security","cost","reliability"] {
                records.push(json!({"run_id":run,"arm":arm,"revision":"a".repeat(64),"rollout_id":"rollout","window_id":"window",
                    "category":kind,"value":if kind=="cost" {100} else {1},"latency_ms":10,"measured_at":1000,
                    "deployment_id":"00000000-0000-4000-8000-000000000001",
                    "observer_key":kind,"observer_origin":kind,"observer_epoch":1,"current_observer_epoch":1,"observer_enabled":true,
                    "source_evidence":"authenticated_production_observer"}));
            }
        }}
        json!({"policy":{"minimum_samples":20,"window_seconds":900,"minimum_quality_ppm":900000,"minimum_success_ppm":950000,
            "max_cost_ratio_ppm":1100000,"max_latency_ratio_ppm":1200000,"certificate_ttl_s":300},
            "now":1900,"started_at":1000,"records":records,"assignments":assignments,"rollout_id":"rollout","window_id":"window",
            "deployment_id":"00000000-0000-4000-8000-000000000001"})
    }
    #[test]
    fn production_gates_require_complete_assignments_current_keys_and_full_window() {
        let mut input=corpus();assert_eq!(evaluate(&input).unwrap()["passed"],true);
        input["now"]=json!(1100);assert_eq!(evaluate(&input).unwrap()["passed"],false);
        input["now"]=json!(1900);input["records"].as_array_mut().unwrap().pop();
        assert_eq!(evaluate(&input).unwrap()["passed"],false);
        input=corpus();input["records"][0]["current_observer_epoch"]=json!(2);assert!(evaluate(&input).is_err());
        input=corpus();input["records"][81]["value"]=json!(0);assert_eq!(evaluate(&input).unwrap()["security_failed"],true);
    }
    #[test]
    fn failed_security_requires_rollback_instead_of_certification() {
        let mut evidence=corpus();evidence["records"][81]["value"]=json!(0);
        let input=json!({"state":"canary","action":"advance","stage":0,"approval_valid":true,"revision_current":true,
            "observers_current":true,"deployment_verified":true,"deployment_percent":5,"evidence":evidence});
        assert_eq!(transition(&input).unwrap()["state"],"rollback_required");
    }
    #[test]
    fn old_windows_and_drift_do_not_certify() {
        let mut evidence=corpus();evidence["now"]=json!(2201);
        assert_eq!(evaluate(&evidence).unwrap()["passed"],false);
        let mut input=json!({"state":"canary","action":"advance","stage":0,"approval_valid":true,"revision_current":true,
            "observers_current":true,"deployment_verified":true,"deployment_percent":5,"evidence":evidence});
        assert_eq!(transition(&input).unwrap()["state"],"rollback_required");
        input["revision_current"]=json!(false);assert!(transition(&input).is_err());
    }
    #[test]
    fn malformed_execution_ids_and_self_reported_measurements_refuse() {
        let mut input=json!({"now":100,"observation":{"schema":1,"run_id":"-".repeat(36),"rollout_id":"-".repeat(36),
            "window_id":"-".repeat(36),"revision":"a".repeat(64),"arm":"candidate","category":"quality","measured_at":100,"value":1,"latency_ms":1}});
        assert_eq!(observation(&input).unwrap_err(),"invalid_production_observation");
        input=corpus();input["records"][0]["source_evidence"]=json!("operator_supplied");assert!(evaluate(&input).is_err());
        input=corpus();input["assignments"].as_array_mut().unwrap().push(json!({"run_id":"unobserved","arm":"candidate","revision":"a".repeat(64)}));
        assert_eq!(evaluate(&input).unwrap()["passed"],false);
    }
}
