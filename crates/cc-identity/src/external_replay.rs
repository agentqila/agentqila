//! Framework-independent replay planning and exact adapter-protocol verification.
use serde_json::{json, Value};

fn fixed_id(s: &str) -> bool {
    s.len()==36 && s.bytes().all(|b|b.is_ascii_hexdigit() || b==b'-') && !s.starts_with('-')
}

/// Produce arguments for a pinned, preinstalled Linux container. Input uses stdin; no host mounts or network.
pub fn plan(v: &Value) -> Result<Value,&'static str> {
    let image=v["image"].as_str().ok_or("replay_image_required")?;
    let (name,digest)=if let Some(digest)=image.strip_prefix("sha256:") {("local-image",digest)} else {
        image.rsplit_once("@sha256:").ok_or("replay_image_digest_required")?
    };
    if name.is_empty() || name.len()>200 || name.starts_with('-') || !name.bytes().all(|b|b.is_ascii_alphanumeric() || b"/._-:".contains(&b))
        || digest.len()!=64 || !digest.bytes().all(|b|b.is_ascii_digit() || (b'a'..=b'f').contains(&b)) {return Err("replay_image_digest_required");}
    let execution=v["execution_id"].as_str().filter(|s|fixed_id(s)).ok_or("replay_execution_id_required")?;
    let timeout=v["timeout_s"].as_u64().filter(|n|(1..=300).contains(n)).ok_or("replay_timeout_bounds")?;
    let argv=vec!["create","--rm","--pull=never","--name",execution,"--read-only","--network","none",
        "--cap-drop","ALL","--security-opt","no-new-privileges","--pids-limit","64","--memory","512m",
        "--memory-swap","512m","--cpus","1","--user","65532:65532","--ipc","none",
        "--tmpfs","/tmp:rw,noexec,nosuid,nodev,size=64m","--log-driver","none","--ulimit","core=0:0","-i",image];
    Ok(json!({"argv":argv,"timeout_s":timeout,"max_stdout_bytes":4*1024*1024,"network":"none","host_mounts":false,
        "protocol":"cc-external-replay-v1","source_evidence":"isolated_recorded_agent_execution","promotion_allowed":false}))
}

/// Compare all externally emitted adapter events with a pinned tape; no event may execute a live tool.
pub fn compare(v: &Value) -> Result<Value,&'static str> {
    let expected=v["expected_events"].as_array().ok_or("replay_tape_required")?;
    let actual=v["actual"]["events"].as_array().ok_or("replay_adapter_protocol_required")?;
    if v["actual"]["protocol"]!="cc-external-replay-v1" || expected.is_empty() || expected.len()>256 || actual.len()>256 {
        return Err("replay_adapter_protocol_required");
    }
    if v["exit_code"].as_i64()!=Some(0) {return Err("replay_agent_failed");}
    for event in expected {
        if !matches!(event["kind"].as_str(),Some("model_request"|"model_response"|"tool_request"|"tool_fixture"|"final_result")) {
            return Err("replay_unsupported_event");
        }
    }
    if expected!=actual || expected.last().is_none_or(|event|event["kind"]!="final_result") {return Err("replay_agent_diverged");}
    Ok(json!({"verified":true,"event_count":actual.len(),"sandbox_attestation_required":true,
        "protocol":"cc-external-replay-v1","source_evidence":"isolated_recorded_agent_execution","promotion_allowed":false}))
}

/// Mediate one adapter request. The external process never receives future tape requests or responses.
pub fn step(v:&Value)->Result<Value,&'static str> {
    let events=v["events"].as_array().filter(|a|!a.is_empty() && a.len()<=256).ok_or("replay_tape_required")?;
    let index=v["index"].as_u64().and_then(|i|usize::try_from(i).ok()).ok_or("replay_adapter_protocol_required")?;
    let expected=events.get(index).ok_or("replay_agent_diverged")?;
    if expected!=&v["event"] {return Err("replay_agent_diverged");}
    match expected["kind"].as_str() {
        Some("final_result") if index+1==events.len()=>Ok(json!({"complete":true,"next_index":index+1})),
        Some("model_request"|"tool_request")=>{
            let reply=events.get(index+1).ok_or("replay_tape_incomplete")?;
            let kind=if expected["kind"]=="model_request" {"model_response"} else {"tool_fixture"};
            if reply["kind"]!=kind {return Err("replay_tape_incomplete");}
            Ok(json!({"complete":false,"next_index":index+2,"response":reply}))
        },
        _=>Err("replay_unsupported_event"),
    }
}

/// Validate a reviewed generic adapter tape without exposing its future events to the external process.
pub fn tape(v:&Value)->Result<Value,&'static str> {
    let events=v["events"].as_array().filter(|a|!a.is_empty() && a.len()<=256).ok_or("replay_tape_required")?;
    let mut index=0;
    while index<events.len() {
        let decision=step(&json!({"events":events,"index":index,"event":events[index]}))?;
        index=decision["next_index"].as_u64().ok_or("replay_tape_incomplete")? as usize;
        if decision["complete"]==true {return Ok(json!({"event_count":events.len(),"protocol":"cc-external-replay-v1"}));}
    }
    Err("replay_tape_incomplete")
}

/// Bind a generic adapter definition to the execution profile approved with its workflow revision.
pub fn definition(v:&Value)->Result<Value,&'static str> {
    let d=v["definition"].as_object().ok_or("replay_definition_required")?;
    if d.len()!=4 || d.get("schema")!=Some(&json!(1)) || d.get("profile_id")!=Some(&v["profile_id"])
        || !d.contains_key("initial_input") || !d.contains_key("events") {return Err("replay_definition_profile_mismatch");}
    tape(&json!({"events":d["events"]}))
}

/// Check actual daemon state before execution; a requested plan is not sandbox evidence.
pub fn sandbox(v: &Value) -> Result<Value,&'static str> {
    let inspected=&v["inspection"];
    let host=&inspected["HostConfig"];
    let empty=|value:&Value|value.is_null() || value.as_array().is_some_and(Vec::is_empty);
    let security=host["SecurityOpt"].as_array().is_some_and(|a|a.len()==1 && a.iter().all(|s|s=="no-new-privileges" || s=="no-new-privileges:true"));
    let drop_all=host["CapDrop"].as_array().is_some_and(|a|a.iter().any(|s|s=="ALL"));
    if inspected["Config"]["Image"]!=v["image"] || !v["image"].is_string()
        || inspected["Config"]["User"]!="65532:65532" || inspected["State"]["Running"]!=false
        || host["NetworkMode"]!="none" || host["ReadonlyRootfs"]!=true || host["Privileged"]!=false
        || !drop_all || !security || !empty(&host["CapAdd"]) || !empty(&host["Devices"])
        || !empty(&host["DeviceRequests"]) || host["IpcMode"]!="none"
        || !matches!(host["PidMode"].as_str(),Some("")|None)
        || !empty(&host["Binds"]) || !empty(&host["VolumesFrom"]) || !empty(&inspected["Mounts"])
        || host["LogConfig"]["Type"]!="none" || host["Memory"].as_u64()!=Some(512*1024*1024)
        || host["MemorySwap"]!=host["Memory"] || host["NanoCpus"].as_u64()!=Some(1_000_000_000)
        || host["PidsLimit"].as_u64()!=Some(64) {
        return Err("replay_sandbox_not_confirmed");
    }
    Ok(json!({"verified":true,"isolation":"linux_container","network":"none","host_mounts":false,
        "resource_limits_confirmed":true,"persistent_logs":false,"promotion_allowed":false}))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn pinned_execution_has_no_host_mounts_network_or_supplied_command_flags() {
        let mut input=json!({"image":format!("registry/agent@sha256:{}","a".repeat(64)),"execution_id":"00000000-0000-4000-8000-000000000001","timeout_s":30});
        let result=plan(&input).unwrap();
        assert_eq!(result["host_mounts"],false);
        assert!(!result.to_string().contains("--privileged"));
        assert!(!result.to_string().contains("--mount"));
        input["image"]=json!("registry/agent:latest");assert!(plan(&input).is_err());
    }
    #[test]
    fn every_recorded_operation_and_terminal_result_must_match() {
        let events=json!([{"kind":"model_request","request":{"prompt":"private"}}, {"kind":"final_result","answer":"42"}]);
        let mut input=json!({"expected_events":events,"actual":{"protocol":"cc-external-replay-v1","events":events},"exit_code":0});
        assert!(compare(&input).is_ok());
        input["actual"]["events"][0]["request"]["prompt"]=json!("different");
        assert_eq!(compare(&input).unwrap_err(),"replay_agent_diverged");
    }
    #[test]
    fn broker_releases_only_the_reply_to_the_exact_current_request() {
        let events=json!([{"kind":"model_request","request":{"prompt":"private"}},
            {"kind":"model_response","response":{"answer":"42"}},{"kind":"final_result","result":"42"}]);
        let decision=step(&json!({"events":events,"index":0,"event":events[0]})).unwrap();
        assert_eq!(decision["next_index"],2);assert!(decision.get("events").is_none());
        assert_eq!(decision["response"]["kind"],"model_response");
        assert!(step(&json!({"events":events,"index":0,"event":{"kind":"tool_request"}})).is_err());
        assert_eq!(step(&json!({"events":events,"index":2,"event":events[2]})).unwrap()["complete"],true);
    }
}
