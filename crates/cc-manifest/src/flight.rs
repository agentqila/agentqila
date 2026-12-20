//! Metadata-only flight recorder. No prompt, arguments, output or arbitrary labels cross this boundary.
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};

fn uuid(v: &Value) -> Option<String> {
    uuid::Uuid::parse_str(v.as_str()?).ok().filter(|v| !v.is_nil()).map(|v| v.to_string())
}
fn digest(v: &Value) -> Value {
    v.as_str().filter(|s| s.len() == 64 && s.bytes().all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase()))
        .map(|s| json!(s)).unwrap_or(Value::Null)
}
fn count(v: &Value) -> u64 { v.as_u64().unwrap_or(0).min(1_000_000_000) }
fn word<'a>(v: &'a Value, allowed: &[&str]) -> &'a str {
    v.as_str().filter(|s| allowed.contains(s)).unwrap_or("unknown")
}

/// Create one safe recorder event from trusted host context and a structural projection only.
pub fn record(v: &Value, key: Option<&[u8;32]>) -> Result<Value, String> {
    let request = uuid(&v["request_id"]).ok_or("flight_request_required")?;
    let run = uuid(&v["run_id"]).ok_or("flight_run_required")?;
    let workspace = v["workspace"].as_str().filter(|s| !s.is_empty() && s.len() <= 64)
        .or_else(|| (v["mode"] == "local").then_some("ws_default")).ok_or("flight_workspace_required")?;
    let time = v["observed_at"].as_f64().filter(|t| t.is_finite() && *t >= 0.0 && *t < 40_000_000_000.0)
        .ok_or("flight_time_required")?;
    let kind = v["kind"].as_str().ok_or("flight_kind_required")?;
    let payload = match kind {
        "request" => {
            let items = v["messages"].as_array().ok_or("flight_messages_required")?;
            let messages: Vec<Value> = items.iter().take(512).enumerate().map(|(i,m)| json!({
                "position":i, "role":word(&m["role"], &["system","developer","user","assistant","tool"]),
                "blocks":count(&m["blocks"])
            })).collect();
            json!({"kind":"request", "family":word(&v["family"], &["anthropic","openai_chat","openai_responses"]),
                "messages":messages,"truncated":items.len()>512 || v["truncated"]==true})
        },
        "proposal" | "result" => {
            let identity = crate::correlation::identify(&request, workspace, v["call_id"].as_str(), key, Some(&run));
            json!({"kind":kind,"tool_call_ref":identity.tool_call_ref,
                "evidence": if kind=="proposal" { "proxy_observed" } else if v["provider_result"]==true { "provider_reported" } else { "client_reported" },
                "outcome":if kind=="proposal" { "proposed" } else if v["is_error"]==true { "reported_error" } else { "reported_result" }})
        },
        _ => return Err("flight_kind_invalid".into()),
    };
    Ok(json!({"event_id":uuid(&v["event_id"]).ok_or("flight_event_required")?,"request_id":request,
        "run_id":run,"workspace_id":workspace,"observed_at":time,"payload":payload}))
}

/// Assemble a bounded timeline using exact request identities, never time-based causal joins.
pub fn build(v: &Value) -> Result<Value,String> {
    let allowed: BTreeSet<String> = v["runs"].as_array().ok_or("flight_runs_required")?.iter().filter_map(uuid).collect();
    if allowed.len()>1000 { return Err("flight_run_limit".into()); }
    let mut requests: BTreeMap<String,Value> = BTreeMap::new();
    let mut dropped = 0u64;
    for row in v["requests"].as_array().ok_or("flight_requests_required")?.iter().take(1000) {
        let (Some(id),Some(run))=(uuid(&row["request_id"]),uuid(&row["run_id"])) else { dropped+=1; continue; };
        if !allowed.contains(&run) { dropped+=1; continue; }
        requests.insert(id.clone(),json!({"request_id":id,"run_id":run,"recorded_at":row["recorded_at"].as_f64(),
            "messages":[],"stages":[],"tools":[],"policies":[],"usage":[]}));
    }
    for (source, destination) in [("events","tools"),("stages","stages"),("policies","policies"),("usage","usage")] {
        let rows=v[source].as_array().ok_or("flight_rows_required")?;
        if rows.len()>5000 { return Err("flight_row_limit".into()); }
        for row in rows {
            let Some(id)=uuid(&row["request_id"]) else { dropped+=1; continue; };
            let Some(request)=requests.get_mut(&id) else { dropped+=1; continue; };
            let item=match source {
                "events" => {
                    let p=&row["payload"];
                    if p["kind"]=="request" {
                        let messages:Vec<Value>=p["messages"].as_array().into_iter().flatten().take(512).enumerate().map(|(i,m)|
                            json!({"position":i,"role":word(&m["role"], &["system","developer","user","assistant","tool"]),"blocks":count(&m["blocks"])})).collect();
                        request["messages"]=json!(messages);
                        request["messages_truncated"]=json!(p["truncated"]==true);
                        continue;
                    }
                    if !matches!(p["kind"].as_str(),Some("proposal"|"result")) { dropped+=1; continue; }
                    json!({"kind":p["kind"],"tool_call_ref":digest(&p["tool_call_ref"]),
                        "evidence":if p["kind"]=="proposal" {"proxy_observed"} else {word(&p["evidence"], &["provider_reported","client_reported"])},
                        "outcome":word(&p["outcome"], &["proposed","reported_error","reported_result"]),"observed_at":row["observed_at"].as_f64()})
                },
                "stages" => json!({"seq":count(&row["seq"]),"component":word(&row["component"], &[
                    "attribution","provider_policy","run_tracker","tool_filter","budget","tool_decisions","responses_store","ask_first","prompt_scoring",
                    "secret_guard","content_moderation","pii_vault","json_toon","html_extract","log_collapse","bm25_select","dictionary","dedup","compiler",
                    "stale_truncate","checkpoint","cache_check","runaway_guard","rule_actions","cache_guard","auto_cache","debug_hold","forward","tool_withhold",
                    "response_scan","tool_calls","reply_moderation","vault_restore","usage_record","recording","content_store","decision_summary"]),
                    "action":word(&row["action"], &["applied","passed","warned","blocked","error","skipped","changed"]),
                    "tokens_before":count(&row["tokens_before"]),"tokens_after":count(&row["tokens_after"]),"duration_ms":row["duration_ms"].as_f64()}),
                "policies" => json!({"rule_digest":digest(&row["rule_digest"]),"rule_version":count(&row["rule_version"]),
                    "history_available":row["history_available"]==true,"tool_call_ref":digest(&row["tool_call_ref"]),
                    "outcome":word(&row["outcome"], &["done","shadow","overridden","applied"]),
                    "trigger":word(&row["trigger"], &["before_request","after_response","tool_call","tool_result","tick"])}),
                _ => json!({"input_tokens":count(&row["input_tokens"]),"output_tokens":count(&row["output_tokens"]),
                    "cache_read_tokens":count(&row["cache_read_tokens"]),"cache_write_tokens":count(&row["cache_write_tokens"]),
                    "latency_ms":row["latency_ms"].as_f64(),"estimated":row["estimated"]==true}),
            };
            request[destination].as_array_mut().expect("array").push(item);
        }
    }
    let mut rows:Vec<Value>=requests.into_values().collect();
    rows.sort_by(|a,b| a["recorded_at"].as_f64().unwrap_or(0.0).total_cmp(&b["recorded_at"].as_f64().unwrap_or(0.0)));
    let mut chains:BTreeMap<String,Value>=BTreeMap::new();
    for request in &rows {
        for (field,destination) in [("tools","observations"),("policies","policies")] {
            for event in request[field].as_array().expect("array") {
                let Some(reference)=event["tool_call_ref"].as_str() else { continue; };
                let chain=chains.entry(reference.into()).or_insert_with(||json!({"tool_call_ref":reference,"observations":[],"policies":[]}));
                chain[destination].as_array_mut().expect("array").push(json!({"request_id":request["request_id"],"event":event}));
            }
        }
    }
    Ok(json!({"requests":rows,"tool_chains":chains.into_values().collect::<Vec<_>>(),"dropped":dropped,"truncated":v["truncated"]==true,
        "content_stored":false,"correlation":"exact_request_uuid","causality":"not_inferred"}))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn joins_require_exact_request_ids_and_tool_refs_not_timestamps() {
        let run="00000000-0000-4000-8000-000000000001";
        let a="00000000-0000-4000-8000-000000000002";
        let b="00000000-0000-4000-8000-000000000003";
        let reference="a".repeat(64);
        let input=json!({"runs":[run],"requests":[{"request_id":a,"run_id":run,"recorded_at":1},{"request_id":b,"run_id":run,"recorded_at":1}],
            "events":[{"request_id":a,"payload":{"kind":"proposal","tool_call_ref":reference,"evidence":"proxy_observed","outcome":"proposed"}},
                {"request_id":b,"payload":{"kind":"result","tool_call_ref":reference,"evidence":"client_reported","outcome":"reported_result"}}],
            "policies":[{"request_id":a,"tool_call_ref":reference,"rule_digest":"b".repeat(64),"rule_version":3,"history_available":false},
                {"request_id":"00000000-0000-4000-8000-000000000099","rule_version":99}],"stages":[],"usage":[]});
        let result=build(&input).unwrap();
        assert_eq!(result["tool_chains"].as_array().unwrap().len(),1);
        assert_eq!(result["tool_chains"][0]["observations"].as_array().unwrap().len(),2);
        assert_eq!(result["dropped"],1);
        assert_eq!(result["requests"][0]["policies"][0]["history_available"],false);
        assert_eq!(result["causality"],"not_inferred");
    }
    #[test]
    fn recording_drops_content_and_distinguishes_reported_results() {
        let mut v=json!({"event_id":"00000000-0000-4000-8000-000000000001","request_id":"00000000-0000-4000-8000-000000000002",
            "run_id":"00000000-0000-4000-8000-000000000003","mode":"local","observed_at":1.0,"kind":"result",
            "call_id":"private_call_123","arguments":"private args","output":"private output"});
        let event=record(&v,Some(&[1;32])).unwrap();
        assert_eq!(event["payload"]["evidence"],"client_reported");
        assert!(!event.to_string().contains("private"));
        v["mode"]=json!("shared");
        assert!(record(&v,None).is_err());
        v["workspace"]=json!("ws_a");v["provider_result"]=json!(true);
        assert_eq!(record(&v,None).unwrap()["payload"]["evidence"],"provider_reported");
    }
}
