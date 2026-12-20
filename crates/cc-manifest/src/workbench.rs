//! Bounded, operator-supplied investigation cases. No execution or filesystem access.
//! A preserved unit is already-authorized context supplied by the operator, never a policy bypass.

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::BTreeSet;

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Unit {
    id: String,
    before: String,
    after: String,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Fixture {
    name: String,
    arguments: Value,
    result: String,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Case {
    schema: u32,
    workspace: String,
    source_request_id: String,
    source_run_id: Option<String>,
    author: String,
    hypothesis: String,
    input: String,
    units: Vec<Unit>,
    preserve_unit: String,
    tools: Vec<Value>,
    fixtures: Vec<Fixture>,
    check: Value,
    model: String,
    endpoint: String,
    input_usd_per_million: f64,
    output_usd_per_million: f64,
    max_input_tokens: u32,
    max_run_usd: f64,
    trials: u32,
    max_steps: u32,
    max_output_tokens: u32,
}

fn bounded(s: &str, max: usize) -> bool {
    !s.trim().is_empty() && s.len() <= max
}
fn identifier(s: &str) -> bool {
    bounded(s, 128)
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"_-.".contains(&b))
}
fn uuid(s: &str) -> bool {
    s.len() == 36
        && s.bytes().enumerate().all(|(i, b)| {
            if [8, 13, 18, 23].contains(&i) {
                b == b'-'
            } else {
                b.is_ascii_hexdigit()
            }
        })
}
fn case(v: &Value) -> Result<Case, String> {
    let c: Case = serde_json::from_value(v.clone()).map_err(|_| "invalid_case_schema")?;
    if c.schema != 1
        || !identifier(&c.workspace)
        || !uuid(&c.source_request_id)
        || c.source_run_id.as_ref().is_some_and(|s| !uuid(s))
        || !identifier(&c.author)
        || !bounded(&c.hypothesis, 4096)
        || !bounded(&c.input, 65536)
        || !bounded(&c.model, 128)
        || c.trials == 0
        || c.trials > 20
        || !bounded(&c.endpoint, 2048)
        || c.max_input_tokens < 1024
        || c.max_input_tokens > 262144
        || !c.input_usd_per_million.is_finite()
        || c.input_usd_per_million <= 0.0
        || !c.output_usd_per_million.is_finite()
        || c.output_usd_per_million <= 0.0
        || !c.max_run_usd.is_finite()
        || c.max_run_usd <= 0.0
        || c.max_run_usd > 100.0
        || c.max_steps == 0
        || c.max_steps > 16
        || c.max_output_tokens == 0
        || c.max_output_tokens > 8192
        || c.units.is_empty()
        || c.units.len() > 128
        || c.tools.len() > 32
        || c.fixtures.len() > 128
    {
        return Err("invalid_case_bounds".into());
    }
    let mut ids = BTreeSet::new();
    for u in &c.units {
        if !identifier(&u.id)
            || !ids.insert(&u.id)
            || !bounded(&u.before, 65536)
            || u.after.len() > 65536
        {
            return Err("invalid_context_unit".into());
        }
    }
    if !c
        .units
        .iter()
        .any(|u| u.id == c.preserve_unit && u.before != u.after)
    {
        return Err("intervention_requires_changed_unit".into());
    }
    let mut names = BTreeSet::new();
    for t in &c.tools {
        let name = t
            .pointer("/function/name")
            .and_then(Value::as_str)
            .unwrap_or("");
        if t.get("type").and_then(Value::as_str) != Some("function")
            || !identifier(name)
            || !names.insert(name)
            || !t
                .pointer("/function/parameters")
                .is_some_and(Value::is_object)
        {
            return Err("invalid_tool_definition".into());
        }
    }
    for f in &c.fixtures {
        if !names.contains(f.name.as_str()) || !f.arguments.is_object() || f.result.len() > 65536 {
            return Err("invalid_fixture".into());
        }
    }
    // This first adapter intentionally uses one mechanically auditable checker.
    if c.check.get("type").and_then(Value::as_str) != Some("exact")
        || !c.check.get("expected").is_some_and(Value::is_string)
        || c.check.as_object().is_none_or(|m| m.len() != 2)
    {
        return Err("exact_reference_check_required".into());
    }
    Ok(c)
}

fn canonical(v: &Value) -> Value {
    match v {
        Value::Object(m) => {
            let sorted: std::collections::BTreeMap<_, _> =
                m.iter().map(|(k, v)| (k.clone(), canonical(v))).collect();
            serde_json::to_value(sorted).expect("serializable")
        }
        Value::Array(a) => Value::Array(a.iter().map(canonical).collect()),
        _ => v.clone(),
    }
}

fn digest(key: &[u8; 32], c: &Case) -> String {
    let key = blake3::derive_key(
        "cc-workbench-case-v1",
        &[key.as_slice(), c.workspace.as_bytes()].concat(),
    );
    blake3::keyed_hash(
        &key,
        &serde_json::to_vec(&canonical(&serde_json::to_value(c).expect("serializable")))
            .expect("serializable"),
    )
    .to_hex()
    .to_string()
}

/// JSON operations shared by the local host and native tests. Errors contain no input text.
/// `key` is a private local 32-byte secret; digests are keyed and workspace-bound.
pub fn call(op: &str, v: &Value, key: &[u8; 32]) -> Result<Value, String> {
    if op=="release_assess" { return assess_release(v,key); }
    let c = case(v.get("case").ok_or("case_required")?)?;
    let hash = digest(key, &c);
    match op {
        "replay" => replay(v,&c,key),
        "case_evidence" => case_evidence(v,&c,key),
        "budget" => {
            let reserve = 2.0
                * f64::from(c.trials * c.max_steps)
                * (f64::from(c.max_input_tokens) * c.input_usd_per_million
                    + f64::from(c.max_output_tokens) * c.output_usd_per_million)
                / 1_000_000.0;
            if reserve > c.max_run_usd {
                return Err("budget_reservation_exceeds_cap".into());
            }
            Ok(
                json!({"reserved_usd":reserve,"max_calls":c.trials*2*c.max_steps,"pricing_evidence":"operator_supplied"}),
            )
        }
        "validate" => Ok(
            json!({"digest": hash, "case": c, "source_evidence": "operator_supplied", "replay_mode": "controlled_model_calls_fixture_tools"}),
        ),
        "review" => {
            let reviewer = v
                .get("reviewer")
                .and_then(Value::as_str)
                .ok_or("reviewer_required")?;
            if !identifier(reviewer) || reviewer == c.author {
                return Err("distinct_reviewer_required".into());
            }
            Ok(
                json!({"digest": hash, "reviewer": reviewer, "author": c.author, "kind": "local_operator_attestation"}),
            )
        }
        "plan" => {
            let review = v.get("review").ok_or("review_required")?;
            let reviewer = review.get("reviewer").and_then(Value::as_str).unwrap_or("");
            if review.get("digest").and_then(Value::as_str) != Some(&hash)
                || review.get("author").and_then(Value::as_str) != Some(&c.author)
                || review.get("kind").and_then(Value::as_str) != Some("local_operator_attestation")
                || !identifier(reviewer)
                || reviewer == c.author
            {
                return Err("review_invalidated".into());
            }
            let arm = v.get("arm").and_then(Value::as_str).ok_or("arm_required")?;
            if arm != "baseline" && arm != "candidate" {
                return Err("invalid_arm".into());
            }
            let context = c
                .units
                .iter()
                .map(|u| {
                    if arm == "candidate" && u.id == c.preserve_unit {
                        u.before.as_str()
                    } else {
                        u.after.as_str()
                    }
                })
                .collect::<Vec<_>>()
                .join("\n\n");
            Ok(
                json!({"digest": hash, "model": c.model, "temperature": 0, "max_tokens": c.max_output_tokens,
                "messages": [{"role":"system","content":context},{"role":"user","content":c.input}], "tools": c.tools}),
            )
        }
        "fixture" => {
            let index = v
                .get("index")
                .and_then(Value::as_u64)
                .ok_or("fixture_index_required")? as usize;
            let f = c.fixtures.get(index).ok_or("fixture_missing")?;
            if v.get("name").and_then(Value::as_str) != Some(&f.name)
                || v.get("arguments") != Some(&f.arguments)
            {
                return Err("fixture_diverged".into());
            }
            Ok(json!({"result": f.result}))
        }
        "summary" => {
            let rows = v
                .get("trials")
                .and_then(Value::as_array)
                .ok_or("trials_required")?;
            if rows.len() > (c.trials * 2) as usize {
                return Err("invalid_trial_count".into());
            }
            let mut counts = [0u32; 2];
            let mut passed = [0u32; 2];
            let mut seen = BTreeSet::new();
            let mut blocked = false;
            for r in rows {
                let arm = match r.get("arm").and_then(Value::as_str) {
                    Some("baseline") => 0,
                    Some("candidate") => 1,
                    _ => return Err("invalid_trial_arm".into()),
                };
                let trial = r
                    .get("trial")
                    .and_then(Value::as_u64)
                    .ok_or("invalid_trial_id")?;
                if trial >= c.trials as u64 || !seen.insert((arm, trial)) {
                    return Err("invalid_trial_id".into());
                }
                counts[arm] += 1;
                if r.get("blocked_code").is_some_and(|code| !code.is_null()) {
                    blocked = true;
                }
                match r.get("score").and_then(Value::as_f64) {
                    Some(1.0) => passed[arm] += 1,
                    Some(0.0) => (),
                    _ => blocked = true,
                }
            }
            let complete = counts == [c.trials; 2] && !blocked;
            let finding = if !complete {
                "incomplete"
            } else if passed[1] > passed[0] {
                "candidate_improved_this_case"
            } else if passed[1] < passed[0] {
                "candidate_regressed_this_case"
            } else {
                "no_observed_improvement"
            };
            Ok(
                json!({"case_digest": hash, "finding": finding, "baseline_passed": passed[0], "candidate_passed": passed[1],
                "baseline_trials": counts[0], "candidate_trials": counts[1], "independent_cases":1,
                "release_gate":"insufficient_independent_cases", "promotion_allowed":false,
                "source_evidence":"operator_supplied", "tool_evidence":"fixture_playback", "model_evidence":"observed_during_experiment"}),
            )
        }
        _ => Err("unknown_workbench_operation".into()),
    }
}

fn replay(v:&Value,c:&Case,key:&[u8;32])->Result<Value,String> {
    let arm=v["arm"].as_str().ok_or("replay_arm_required")?;
    let mut plan=call("plan",&json!({"case":v["case"],"review":v["review"],"arm":arm}),key)?;
    // plan carries a diagnostic digest, which is not part of the provider request.
    plan.as_object_mut().expect("plan").remove("digest");
    if plan["tools"].as_array().is_some_and(Vec::is_empty) {
        plan.as_object_mut().expect("plan").remove("tools");
    }
    let transcript=&v["transcript"];
    let calls=transcript["model_calls"].as_array().ok_or("replay_transcript_required")?;
    let fixtures=transcript["fixture_results"].as_array().ok_or("replay_fixtures_required")?;
    if calls.is_empty() || calls.len()>c.max_steps as usize { return Err("replay_call_bounds".into()); }
    let mut fixture_index=0usize;
    let mut input=0u64; let mut output=0u64; let mut usage_known=true;
    for (index,record) in calls.iter().enumerate() {
        if record["request"]!=plan { return Err("replay_request_diverged".into()); }
        let reply=&record["response"];
        let choice=reply.pointer("/choices/0").ok_or("replay_reply_incomplete")?;
        let message=&choice["message"];
        if message["role"]!="assistant" { return Err("replay_reply_incomplete".into()); }
        if !message["tool_calls"].is_null() && !message["tool_calls"].is_array() {return Err("replay_tool_invalid".into());}
        match (reply["usage"]["prompt_tokens"].as_u64(),reply["usage"]["completion_tokens"].as_u64()) {
            (Some(a),Some(b)) if a<=c.max_input_tokens as u64 && b<=c.max_output_tokens as u64 => { input+=a;output+=b; },
            _=>usage_known=false,
        }
        let tools=message["tool_calls"].as_array().filter(|a|!a.is_empty());
        if tools.is_none() {
            if choice["finish_reason"]!="stop" || index+1!=calls.len() || fixture_index!=fixtures.len() {
                return Err("replay_reply_incomplete".into());
            }
            let answer=message["content"].as_str().ok_or("replay_reply_incomplete")?;
            let score=if answer.trim()==c.check["expected"].as_str().expect("validated").trim() {1.0} else {0.0};
            return Ok(json!({"case_digest":digest(key,c),"arm":arm,"status":"complete","score":score,
                "model_calls":calls.len(),"fixture_calls":fixture_index,"network_calls":0,"side_effects":0,
                "input_tokens":if usage_known {Some(input)} else {None},"output_tokens":if usage_known {Some(output)} else {None},
                "source_evidence":"recorded_operator_supplied","tool_evidence":"exact_fixture_playback","promotion_allowed":false}));
        }
        if choice["finish_reason"]!="tool_calls" || tools.expect("some").len()>32 { return Err("replay_reply_incomplete".into()); }
        plan["messages"].as_array_mut().expect("messages").push(json!({"role":"assistant","content":message["content"],"tool_calls":message["tool_calls"]}));
        for tool in tools.expect("some") {
            if tool["type"]!="function" || !tool["id"].is_string() { return Err("replay_tool_invalid".into()); }
            let name=tool.pointer("/function/name").and_then(Value::as_str).ok_or("replay_tool_invalid")?;
            let arguments:Value=serde_json::from_str(tool.pointer("/function/arguments").and_then(Value::as_str).ok_or("replay_tool_invalid")?)
                .map_err(|_|"replay_arguments_invalid")?;
            let fixture=call("fixture",&json!({"case":v["case"],"index":fixture_index,"name":name,"arguments":arguments}),key)?;
            let recorded=fixtures.get(fixture_index).ok_or("replay_fixture_missing")?;
            if recorded["tool_call_id"]!=tool["id"] || recorded["name"]!=name || recorded["arguments"]!=arguments || recorded["result"]!=fixture["result"] {
                return Err("replay_fixture_diverged".into());
            }
            plan["messages"].as_array_mut().expect("messages").push(json!({"role":"tool","tool_call_id":tool["id"],"content":fixture["result"]}));
            fixture_index+=1;
        }
    }
    Err("replay_terminal_response_missing".into())
}

fn evidence_digest(value:&Value,key:&[u8;32])->String {
    let key=blake3::derive_key("cc-reviewed-release-evidence-v1",key);
    blake3::keyed_hash(&key,&serde_json::to_vec(&canonical(value)).expect("json")).to_hex().to_string()
}

fn case_evidence(v:&Value,c:&Case,key:&[u8;32])->Result<Value,String> {
    let trials=v["report"]["trials"].as_array().ok_or("evidence_trials_required")?;
    if trials.len()>40 { return Err("evidence_trial_limit".into()); }
    let mut missing=BTreeSet::new(); let mut arms=Vec::new();
    for arm in ["baseline","candidate"] {
        let mut passed=0.0; let mut cost=0.0; let mut latencies=Vec::new(); let mut complete=0;
        for trial in 0..c.trials {
            let matches:Vec<_>=trials.iter().filter(|r|r["arm"]==arm && r["trial"].as_u64()==Some(trial as u64)).collect();
            if matches.len()!=1 {missing.insert("missing_or_duplicate_trials");continue;}
            let row=matches[0];
            let replay=replay(&json!({"case":v["case"],"review":v["review"],"arm":arm,"transcript":row["transcript"]}),c,key);
            let Ok(replay)=replay else {missing.insert("replay_incomplete_or_diverged");continue;};
            complete+=1;passed+=replay["score"].as_f64().unwrap_or(0.0);
            match (replay["input_tokens"].as_u64(),replay["output_tokens"].as_u64()) {
                (Some(input),Some(output))=>cost+=(input as f64*c.input_usd_per_million+output as f64*c.output_usd_per_million)/1_000_000.0,
                _=>{missing.insert("usage_missing");},
            }
            match row["latency_ms"].as_f64().filter(|n|n.is_finite() && *n>=0.0) {
                Some(n)=>latencies.push(n),None=>{missing.insert("latency_missing");},
            }
        }
        arms.push(json!({"arm":arm,"passed":passed,"trials":c.trials,"complete":complete,"cost_usd":cost,"latencies_ms":latencies}));
    }
    let config=json!({"model":c.model,"endpoint":c.endpoint,"tools":c.tools,"preserve_unit":c.preserve_unit,
        "max_steps":c.max_steps,"max_output_tokens":c.max_output_tokens,"input_rate":c.input_usd_per_million,"output_rate":c.output_usd_per_million});
    let problem=json!({"workspace":c.workspace,"input":c.input,"check":c.check,"fixtures":c.fixtures,
        "units":c.units.iter().map(|u|json!({"before":u.before,"after":u.after})).collect::<Vec<_>>()});
    let mut receipt=json!({"schema":1,"workspace":c.workspace,"case_digest":digest(key,c),"input_digest":evidence_digest(&problem,key),
        "configuration_digest":evidence_digest(&config,key),"evaluator_version":"exact-trim-fixture-replay-v1",
        "arms":arms,"missing":missing,"source_evidence":"recorded_operator_supplied","security_scope":"fixture_isolation_only"});
    receipt["signature"]=json!(evidence_digest(&receipt,key));
    Ok(receipt)
}

fn assess_release(v:&Value,key:&[u8;32])->Result<Value,String> {
    let criteria=v.get("criteria").and_then(Value::as_object).ok_or("invalid_release_criteria")?;
    for (name,value) in criteria {
        if !matches!(name.as_str(),"minimum_cases"|"minimum_quality"|"max_cost_ratio"|"max_latency_ratio")
            || if name=="minimum_cases" {value.as_u64().is_none()} else {value.as_f64().is_none()} {
            return Err("invalid_release_criteria".into());
        }
    }
    let receipts=v["receipts"].as_array().ok_or("evidence_receipts_required")?;
    if receipts.is_empty() || receipts.len()>100 { return Err("evidence_case_bounds".into()); }
    let minimum=v["criteria"]["minimum_cases"].as_u64().unwrap_or(20);
    let quality=v["criteria"]["minimum_quality"].as_f64().unwrap_or(0.9);
    let cost_ratio=v["criteria"]["max_cost_ratio"].as_f64().unwrap_or(1.1);
    let latency_ratio=v["criteria"]["max_latency_ratio"].as_f64().unwrap_or(1.2);
    if !(3..=100).contains(&minimum) || !(0.0..=1.0).contains(&quality) || !(1.0..=10.0).contains(&cost_ratio) || !(1.0..=10.0).contains(&latency_ratio) {
        return Err("invalid_release_criteria".into());
    }
    let mut seen=BTreeSet::new(); let mut configurations=BTreeSet::new(); let mut missing=BTreeSet::new();
    let mut passed=[0.0;2];let mut count=[0u64;2];let mut costs=[0.0;2];let mut latencies=[Vec::new(),Vec::new()];
    for receipt in receipts {
        let mut body=receipt.clone();let signature=body.as_object_mut().ok_or("invalid_evidence_receipt")?.remove("signature");
        if signature!=Some(json!(evidence_digest(&body,key))) || body["workspace"]!=v["workspace"] || body["evaluator_version"]!="exact-trim-fixture-replay-v1" {
            return Err("evidence_receipt_invalidated".into());
        }
        if !seen.insert(body["input_digest"].as_str().ok_or("invalid_evidence_receipt")?.to_owned()) {missing.insert("duplicate_case_inputs");}
        configurations.insert(body["configuration_digest"].as_str().ok_or("invalid_evidence_receipt")?.to_owned());
        if body["missing"].as_array().is_none_or(|a|!a.is_empty()) {missing.insert("case_measurements_missing");}
        for (i,arm) in body["arms"].as_array().ok_or("invalid_evidence_receipt")?.iter().enumerate() {
            if i>1 {return Err("invalid_evidence_receipt".into());}
            passed[i]+=arm["passed"].as_f64().ok_or("invalid_evidence_receipt")?;
            count[i]+=arm["trials"].as_u64().ok_or("invalid_evidence_receipt")?;
            costs[i]+=arm["cost_usd"].as_f64().ok_or("invalid_evidence_receipt")?;
            latencies[i].extend(arm["latencies_ms"].as_array().ok_or("invalid_evidence_receipt")?.iter().filter_map(Value::as_f64));
            if arm["complete"]!=arm["trials"] {missing.insert("incomplete_trials");}
        }
    }
    if seen.len()<minimum as usize {missing.insert("insufficient_distinct_cases");}
    if configurations.len()!=1 {missing.insert("configuration_mismatch");}
    let scores=[passed[0]/count[0].max(1) as f64,passed[1]/count[1].max(1) as f64];
    for values in &mut latencies {values.sort_by(f64::total_cmp);}
    let p95=|a:&Vec<f64>|a.get(((a.len() as f64*0.95).ceil() as usize).saturating_sub(1)).copied().unwrap_or(0.0);
    let quality_pass=scores[1]>=quality && scores[1]>=scores[0];
    let cost_pass=costs[1]<=costs[0]*cost_ratio;
    let reliability_pass=missing.is_empty() && p95(&latencies[1])<=p95(&latencies[0])*latency_ratio;
    let mut result=json!({"schema":1,"workspace":v["workspace"],"evaluator_version":"exact-trim-fixture-replay-v1",
        "distinct_cases":seen.len(),"configuration_digest":configurations.iter().next(),
        "criteria":{"minimum_cases":minimum,"minimum_quality":quality,"max_cost_ratio":cost_ratio,"max_latency_ratio":latency_ratio},
        "gates":{"quality":quality_pass,"cost":cost_pass,"reliability":reliability_pass,"fixture_isolation":missing.is_empty()},
        "quality":scores,"cost_usd":costs,"p95_latency_ms":[p95(&latencies[0]),p95(&latencies[1])],"missing":missing,
        "status":if quality_pass && cost_pass && reliability_pass {"diagnostic_gates_passed"} else {"refused"},
        "source_evidence":"recorded_operator_supplied","pricing_evidence":"pinned_operator_rates",
        "independence":"distinct_inputs_require_corpus_review","promotion_allowed":false,
        "promotion_gate":"production_policy_execution_and_rollout_evidence_required"});
    result["decision_digest"]=json!(evidence_digest(&result,key));
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;
    fn transcript(case: &Value, review: &Value, arm: &str, key: &[u8;32]) -> Value {
        let mut request=call("plan", &json!({"case":case,"review":review,"arm":arm}), key).unwrap();
        request.as_object_mut().unwrap().remove("digest");
        if request["tools"].as_array().is_some_and(Vec::is_empty) {request.as_object_mut().unwrap().remove("tools");}
        json!({"model_calls":[{"request":request,"response":{"choices":[{"message":{"role":"assistant","content":" 42 "},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":2}}}],"fixture_results":[]})
    }
    #[test]
    fn recorded_replay_verifies_requests_and_corpus_evidence_is_fail_closed() {
        let key=[7;32]; let mut receipts=Vec::new();
        for i in 0..3 {
            let mut case=sample();case["input"]=json!(format!("question {i}"));case["trials"]=json!(1);case["tools"]=json!([]);case["fixtures"]=json!([]);
            let review=call("review",&json!({"case":case,"reviewer":"bob"}),&key).unwrap();
            let mut trials=Vec::new();
            for arm in ["baseline","candidate"] {
                let tape=transcript(&case,&review,arm,&key);
                let replay=call("replay",&json!({"case":case,"review":review,"arm":arm,"transcript":tape}),&key).unwrap();
                assert_eq!(replay["score"],1.0);assert_eq!(replay["network_calls"],0);assert_eq!(replay["promotion_allowed"],false);
                let mut tampered=tape.clone();tampered["model_calls"][0]["request"]["model"]=json!("changed");
                assert!(call("replay",&json!({"case":case,"review":review,"arm":arm,"transcript":tampered}),&key).is_err());
                trials.push(json!({"arm":arm,"trial":0,"latency_ms":10.0,"transcript":tape}));
            }
            receipts.push(call("case_evidence",&json!({"case":case,"review":review,"report":{"trials":trials}}),&key).unwrap());
        }
        let assess=|receipts:&Vec<Value>|call("release_assess",&json!({"workspace":"test","receipts":receipts,"criteria":{"minimum_cases":3}}),&key);
        let result=assess(&receipts).unwrap();assert_eq!(result["status"],"diagnostic_gates_passed");assert_eq!(result["promotion_allowed"],false);
        assert_eq!(result["criteria"]["max_cost_ratio"],1.1);
        let original=receipts[1].clone();receipts[1]=receipts[0].clone();
        assert_eq!(assess(&receipts).unwrap()["status"],"refused");
        receipts[1]=original;receipts[1]["workspace"]=json!("other");assert!(assess(&receipts).is_err());
    }
    fn sample() -> Value {
        json!({"schema":1,"workspace":"test","source_request_id":"00000000-0000-4000-8000-000000000001","source_run_id":null,
        "author":"alice","hypothesis":"removed answer","input":"what is the code?","units":[{"id":"u1","before":"code: 42","after":""}],
        "preserve_unit":"u1","tools":[{"type":"function","function":{"name":"read","parameters":{"type":"object"}}}],
        "fixtures":[{"name":"read","arguments":{"path":"a"},"result":"42"}],"check":{"type":"exact","expected":"42"},
        "model":"test","endpoint":"http://127.0.0.1:9999/v1/chat/completions","input_usd_per_million":1.0,
        "output_usd_per_million":2.0,"max_input_tokens":4096,"max_run_usd":1.0,"trials":2,"max_steps":3,"max_output_tokens":32})
    }
    #[test]
    fn review_pins_all_inputs_and_preserve_is_only_change() {
        let c = sample();
        let key = [7; 32];
        let review = call("review", &json!({"case":c,"reviewer":"bob"}), &key).unwrap();
        let a = call(
            "plan",
            &json!({"case":c,"review":review,"arm":"baseline"}),
            &key,
        )
        .unwrap();
        let b = call(
            "plan",
            &json!({"case":c,"review":review,"arm":"candidate"}),
            &key,
        )
        .unwrap();
        assert_eq!(a["messages"][0]["content"], "");
        assert_eq!(b["messages"][0]["content"], "code: 42");
        for field in ["tools", "model", "temperature", "max_tokens"] {
            assert_eq!(a[field], b[field]);
        }
        let mut edited = c.clone();
        edited["max_steps"] = json!(4);
        assert_eq!(
            call(
                "plan",
                &json!({"case":edited,"review":review,"arm":"candidate"}),
                &key
            )
            .unwrap_err(),
            "review_invalidated"
        );
        assert!(call(
            "plan",
            &json!({"case":c,"review":review,"arm":"candidate"}),
            &[8; 32]
        )
        .is_err());
        assert!(call("review", &json!({"case":c,"reviewer":"alice"}), &key).is_err());
    }
    #[test]
    fn fixtures_are_exact_and_sequential() {
        let c = sample();
        assert!(call(
            "fixture",
            &json!({"case":c,"index":0,"name":"read","arguments":{"path":"a"}}),
            &[0; 32]
        )
        .is_ok());
        assert_eq!(
            call(
                "fixture",
                &json!({"case":c,"index":0,"name":"read","arguments":{"path":"b"}}),
                &[0; 32]
            )
            .unwrap_err(),
            "fixture_diverged"
        );
        assert_eq!(
            call(
                "fixture",
                &json!({"case":c,"index":1,"name":"read","arguments":{"path":"a"}}),
                &[0; 32]
            )
            .unwrap_err(),
            "fixture_missing"
        );
    }
    #[test]
    fn repeat_trials_never_authorize_release() {
        let c = sample();
        let rows = json!([
            {"arm":"baseline","trial":0,"score":0},{"arm":"candidate","trial":0,"score":1},
            {"arm":"baseline","trial":1,"score":0},{"arm":"candidate","trial":1,"score":1}]);
        let r = call("summary", &json!({"case":c,"trials":rows}), &[0; 32]).unwrap();
        assert_eq!(r["finding"], "candidate_improved_this_case");
        assert_eq!(r["promotion_allowed"], false);
        assert_eq!(
            call("summary", &json!({"case":c,"trials":[]}), &[0; 32]).unwrap()["finding"],
            "incomplete"
        );
    }
    #[test]
    fn workspace_and_every_config_field_are_bound() {
        let c = sample();
        let a = call("validate", &json!({"case":c}), &[0; 32]).unwrap();
        let mut d = c.clone();
        d["workspace"] = json!("other");
        assert_ne!(
            a["digest"],
            call("validate", &json!({"case":d}), &[0; 32]).unwrap()["digest"]
        );
        d = c;
        d["unexpected"] = json!(true);
        assert_eq!(
            call("validate", &json!({"case":d}), &[0; 32]).unwrap_err(),
            "invalid_case_schema"
        );
    }
}
