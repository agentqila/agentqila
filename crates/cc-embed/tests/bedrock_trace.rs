//! Bedrock step trace -> records batch.
use cc_embed::bedrock_trace::*;
use cc_embed::ingest::{self, Facts};
use cc_embed::observe_only::ContentPolicy;
use serde_json::{json, Value};

fn fixture(name: &str) -> String {
    std::fs::read_to_string(format!("{}/tests/fixtures/managed/{name}", env!("CARGO_MANIFEST_DIR"))).unwrap()
}

fn input(store: bool) -> MapInput<'static> {
    MapInput { workspace: "ws_a", agent_id: "AGENT12345", session_id: "sess-0001", content: ContentPolicy { store_content: store } }
}

fn rows(o: &MapOutput) -> &Vec<Value> {
    o.batch.as_array().unwrap()
}

fn of_kind<'a>(o: &'a MapOutput, kind: &str) -> Vec<&'a Value> {
    rows(o).iter().filter(|r| r["kind"] == kind).collect()
}

#[test]
fn full_trace_gives_one_run_two_model_calls_one_tool_one_kb() {
    let o = map_trace(&fixture("bedrock_trace_full.json"), &input(false)).unwrap();
    assert_eq!(of_kind(&o, "run_begin").len(), 1);
    assert_eq!(of_kind(&o, "run_begin")[0]["client"], "bedrock_agent");
    let usage = of_kind(&o, "usage");
    assert_eq!(usage.len(), 2);
    assert_eq!(usage.iter().map(|u| u["input_tokens"].as_u64().unwrap()).sum::<u64>(), 2700);
    assert_eq!(usage.iter().map(|u| u["output_tokens"].as_u64().unwrap()).sum::<u64>(), 200);
    for u in &usage {
        assert_eq!(u["model"], "anthropic.claude-3-5-sonnet-20240620-v1:0");
        assert_eq!(u["family"], "bedrock");
    }
    let tools: Vec<&str> = rows(&o).iter().filter(|r| r["kind"] == "exec" && r["type"] == "tool").map(|r| r["label"].as_str().unwrap()).collect();
    assert_eq!(tools, ["orders./orders/{id}", "kb:KB12345678"]);
    assert_eq!(of_kind(&o, "run_end")[0]["outcome"], "completed");
    let label = of_kind(&o, "step").into_iter().find(|s| s["component"] == "observe_only").expect("observe_only label");
    assert_eq!(label["action"], "imported");
    assert_eq!(o.dropped, 0);
    assert!(o.refusals.is_empty());
}

#[test]
fn guardrail_becomes_aws_guardrail_step() {
    let o = map_trace(&fixture("bedrock_trace_full.json"), &input(false)).unwrap();
    let g: Vec<_> = of_kind(&o, "step").into_iter().filter(|s| s["component"] == "aws_guardrail").collect();
    assert_eq!(g.len(), 1);
    assert_eq!(g[0]["action"], "intervened");
}

#[test]
fn failure_trace_marks_run_error() {
    let o = map_trace(&fixture("bedrock_trace_failure.json"), &MapInput { session_id: "sess-0002", ..input(false) }).unwrap();
    assert_eq!(of_kind(&o, "run_end")[0]["outcome"], "error");
    assert!(!o.batch.to_string().contains("SECRET_MARKER_7f3a"));
}

#[test]
fn inference_profile_arn_reduced_to_model() {
    assert_eq!(model_id("arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-3-5-sonnet-20240620-v1:0"),
               "anthropic.claude-3-5-sonnet-20240620-v1:0");
    assert_eq!(model_id("arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-3-haiku-20240307-v1:0"), "anthropic.claude-3-haiku-20240307-v1:0");
    assert_eq!(model_id("amazon.titan-text-express-v1"), "amazon.titan-text-express-v1");
    // the first model call of the fixture is given as a profile ARN: no account id anywhere
    let o = map_trace(&fixture("bedrock_trace_full.json"), &input(false)).unwrap();
    assert!(!o.batch.to_string().contains("123456789012"));
}

#[test]
fn no_content_marker_in_batch_by_default() {
    let o = map_trace(&fixture("bedrock_trace_full.json"), &input(false)).unwrap();
    assert!(!o.batch.to_string().contains("SECRET_MARKER_7f3a"));
    assert!(of_kind(&o, "content").is_empty());
}

#[test]
fn content_rows_only_when_the_workspace_allows_it() {
    let o = map_trace(&fixture("bedrock_trace_full.json"), &input(true)).unwrap();
    assert_eq!(of_kind(&o, "content").len(), 4);
}

fn facts(content: bool) -> Facts {
    Facts { org: "org_a".into(), workspace: "ws_a".into(), principal: "sp_app".into(), chain: vec!["sp_app".into()],
            content_store: content, ..Facts::default() }
}

#[test]
fn batch_passes_ingest_check() {
    for (f, content) in [("bedrock_trace_full.json", false), ("bedrock_trace_full.json", true), ("bedrock_trace_failure.json", false)] {
        let o = map_trace(&fixture(f), &input(content)).unwrap();
        let a = ingest::check(&o.batch.to_string(), &facts(content)).unwrap();
        assert!(a.refused.is_empty(), "{:?}", a.refused);
        assert_eq!(a.accepted.len(), rows(&o).len());
        assert_eq!(o.record_span.len(), rows(&o).len());
        assert!(o.record_span.iter().flatten().all(|i| *i < o.span_keys.len()));
    }
}

#[test]
fn unknown_part_is_counted_dropped_not_refused() {
    let doc = json!({"trace": [{"trace": {"mysteryTrace": {"x": 1}}},
                               {"trace": {"orchestrationTrace": {"newThing": {}}}}]});
    let o = map_trace(&doc.to_string(), &input(false)).unwrap();
    assert_eq!(o.dropped, 2);
    assert!(o.refusals.is_empty());
    assert_eq!(map_trace("[1]", &input(false)).unwrap().refusals, vec![(0, "bad_event")]);
    assert_eq!(map_trace("nope", &input(false)).err(), Some("bad_trace"));
}

#[test]
fn cost_fields_absent() {
    let o = map_trace(&fixture("bedrock_trace_full.json"), &input(false)).unwrap();
    for r in rows(&o) {
        for k in r.as_object().unwrap().keys() {
            assert!(!k.contains("cost") && !k.contains("price"), "{k}");
        }
    }
}

#[test]
fn ids_are_stable_and_span_keys_are_digests() {
    let a = map_trace(&fixture("bedrock_trace_full.json"), &input(false)).unwrap();
    let b = map_trace(&fixture("bedrock_trace_full.json"), &input(false)).unwrap();
    assert_eq!(a.batch, b.batch);
    assert_eq!(a.span_keys, b.span_keys);
    assert!(a.span_keys.iter().all(|(t, s)| t.len() == 32 && s.len() == 32 && t.bytes().chain(s.bytes()).all(|c| c.is_ascii_hexdigit())));
    let other = map_trace(&fixture("bedrock_trace_full.json"), &MapInput { workspace: "ws_b", ..input(false) }).unwrap();
    assert_ne!(a.batch, other.batch);
}

#[test]
fn huge_timestamps_are_clamped_not_rejected() {
    let doc = json!({"ts": u64::MAX, "trace": [{"ts": u64::MAX, "trace": {"guardrailTrace": {"traceId": "g1", "action": "NONE"}}}]});
    let o = map_trace(&doc.to_string(), &input(false)).unwrap();
    let f = Facts { org: "org_a".into(), workspace: "ws_a".into(), principal: "sp_app".into(), chain: vec!["sp_app".into()], ..Facts::default() };
    assert!(ingest::check(&o.batch.to_string(), &f).unwrap().refused.is_empty());
}
