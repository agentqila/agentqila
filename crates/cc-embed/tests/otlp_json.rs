//! OTLP JSON decode and GenAI span mapping.
use cc_embed::otlp::*;
use serde_json::{json, Value};

fn fixture(name: &str) -> Vec<u8> {
    std::fs::read(format!("{}/tests/fixtures/managed/{name}", env!("CARGO_MANIFEST_DIR"))).unwrap()
}

fn doc(spans: Value) -> Vec<u8> {
    json!({"resourceSpans": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "svc"}}]},
                              "scopeSpans": [{"spans": spans}]}]}).to_string().into_bytes()
}

fn span(trace: &str, id: &str, attrs: Value) -> Value {
    json!({"traceId": trace, "spanId": id, "name": "s", "startTimeUnixNano": "1", "endTimeUnixNano": "2", "attributes": attrs})
}

const T: &str = "5b8efff798038103d269b633813fc60c";

#[test]
fn json_decodes_hex_ids_and_any_values() {
    let attrs = json!([
        {"key": "s", "value": {"stringValue": "x"}},
        {"key": "i", "value": {"intValue": "42"}},
        {"key": "i2", "value": {"intValue": 7}},
        {"key": "d", "value": {"doubleValue": 1.5}},
        {"key": "b", "value": {"boolValue": true}},
        {"key": "a", "value": {"arrayValue": {"values": [{"stringValue": "p"}, {"intValue": "1"}]}}}]);
    let mut s = span(&T.to_uppercase(), "EEE19B7EC3C1B174", attrs);
    s["parentSpanId"] = json!("eee19b7ec3c1b175");
    s["status"] = json!({"code": 2});
    let v = decode_json(&doc(json!([s]))).unwrap();
    assert_eq!(v.len(), 1);
    let s = &v[0];
    assert_eq!((s.trace_id.as_str(), s.span_id.as_str()), (T, "eee19b7ec3c1b174"));
    assert_eq!(s.parent.as_deref(), Some("eee19b7ec3c1b175"));
    assert_eq!((s.start_ns, s.end_ns, s.status_error), (1, 2, true));
    assert_eq!(s.attrs["s"], json!("x"));
    assert_eq!(s.attrs["i"], json!(42));
    assert_eq!(s.attrs["i2"], json!(7));
    assert_eq!(s.attrs["d"], json!(1.5));
    assert_eq!(s.attrs["b"], json!(true));
    assert_eq!(s.attrs["a"], json!(["p", 1]));
}

#[test]
fn resource_service_name_is_carried() {
    let v = decode_json(&fixture("otlp_genai.json")).unwrap();
    assert_eq!(v.len(), 6);
    assert!(v.iter().all(|s| s.service == "support-bot"));
    let bare = json!({"resourceSpans": [{"scopeSpans": [{"spans": [span(T, "eee19b7ec3c1b174", json!([]))]}]}]});
    assert_eq!(decode_json(bare.to_string().as_bytes()).unwrap()[0].service, "unknown_service");
}

#[test]
fn over_max_spans_is_error_too_many_spans() {
    let spans: Vec<Value> = (0..10_001).map(|_| span(T, "eee19b7ec3c1b174", json!([]))).collect();
    assert_eq!(decode_json(&doc(json!(spans))), Err("too_many_spans"));
    let ok: Vec<Value> = (0..10_000).map(|_| span(T, "eee19b7ec3c1b174", json!([]))).collect();
    assert_eq!(decode_json(&doc(json!(ok))).unwrap().len(), 10_000);
}

#[test]
fn bad_trace_id_length_refused() {
    assert_eq!(decode_json(&doc(json!([span("abcd", "eee19b7ec3c1b174", json!([]))]))), Err("bad_trace_id"));
    assert_eq!(decode_json(&doc(json!([span(&"0".repeat(32), "eee19b7ec3c1b174", json!([]))]))), Err("bad_trace_id"));
    assert_eq!(decode_json(&doc(json!([span(T, "short", json!([]))]))), Err("bad_span_id"));
    assert_eq!(decode_json(b"not json"), Err("bad_json"));
}

#[test]
fn over_max_attrs_truncates_and_counts() {
    let attrs: Vec<Value> = (0..130).map(|i| json!({"key": format!("k{i}"), "value": {"intValue": i}})).collect();
    let v = decode_json(&doc(json!([span(T, "eee19b7ec3c1b174", json!(attrs))]))).unwrap();
    assert_eq!((v[0].attrs.len(), v[0].attrs_dropped), (128, 2));
}

// --- GenAI mapping -------------------------------------------------------------------------------------------------

use cc_embed::bedrock_trace::MapOutput;
use cc_embed::ingest::{self, Facts};
use cc_embed::observe_only::ContentPolicy;

fn mapped(file: &str, store: bool) -> MapOutput {
    let spans = decode_json(&fixture(file)).unwrap();
    map_spans(spans, &OtlpMapInput { workspace: "ws_a", content: ContentPolicy { store_content: store } })
}

fn rows(o: &MapOutput) -> Vec<&Value> {
    o.batch.as_array().unwrap().iter().collect()
}

fn of_kind<'a>(o: &'a MapOutput, kind: &str) -> Vec<&'a Value> {
    rows(o).into_iter().filter(|r| r["kind"] == kind).collect()
}

#[test]
fn genai_fixture_maps_to_one_run_two_calls_one_tool() {
    let o = mapped("otlp_genai.json", false);
    assert_eq!(of_kind(&o, "run_begin").len(), 1);
    assert_eq!(of_kind(&o, "run_begin")[0]["client"], "otlp:support-bot");
    assert_eq!(of_kind(&o, "usage").len(), 2);
    let agent: Vec<_> = of_kind(&o, "exec").into_iter().filter(|e| e["type"] == "agent").collect();
    assert_eq!((agent.len(), agent[0]["label"].as_str()), (1, Some("support")));
    let tools: Vec<_> = of_kind(&o, "exec").into_iter().filter(|e| e["type"] == "tool").collect();
    assert_eq!((tools.len(), tools[0]["label"].as_str()), (1, Some("lookup_order")));
    assert_eq!(of_kind(&o, "exec").iter().filter(|e| e["type"] == "model_call").count(), 2);
    assert_eq!(of_kind(&o, "run_end")[0]["outcome"], "completed");
    assert_eq!(of_kind(&o, "run_end")[0]["requests"], 2);
    assert!(of_kind(&o, "step").iter().any(|s| s["component"] == "observe_only"));
}

#[test]
fn http_child_of_tool_becomes_exec_step() {
    let o = mapped("otlp_genai.json", false);
    let s: Vec<_> = of_kind(&o, "step").into_iter().filter(|s| s["component"] == "exec").collect();
    assert_eq!(s.len(), 1);
    assert_eq!(s[0]["action"], "get");
}

#[test]
fn unrelated_span_dropped_and_counted() {
    let o = mapped("otlp_genai.json", false);
    assert_eq!(o.dropped, 1);
    assert!(!o.batch.to_string().contains("health"));
}

#[test]
fn legacy_prompt_tokens_names_accepted() {
    let o = mapped("otlp_legacy_attrs.json", false);
    let u = of_kind(&o, "usage");
    assert_eq!(u.len(), 1);
    assert_eq!((u[0]["input_tokens"].as_u64(), u[0]["output_tokens"].as_u64()), (Some(300), Some(30)));
    assert_eq!((u[0]["model"].as_str(), u[0]["family"].as_str()), (Some("gpt-4o"), Some("openai")));
    // no gen_ai.agent.name: the agent is the service name
    let a = of_kind(&o, "exec").into_iter().find(|e| e["type"] == "agent").unwrap();
    assert_eq!(a["label"], "legacy-app");
}

#[test]
fn response_model_preferred_over_request_model() {
    let o = mapped("otlp_genai.json", false);
    let models: Vec<&str> = of_kind(&o, "usage").iter().map(|u| u["model"].as_str().unwrap()).collect();
    assert_eq!(models, ["claude-3-5-sonnet-20241022", "claude-3-5-sonnet"]);
}

#[test]
fn span_cost_attrs_ignored() {
    let o = mapped("otlp_genai.json", false);
    assert!(!o.batch.to_string().contains("99.5"));
    for r in rows(&o) {
        for k in r.as_object().unwrap().keys() {
            assert!(!k.contains("cost") && !k.contains("price"), "{k}");
        }
    }
}

#[test]
fn content_marker_absent_by_default() {
    let o = mapped("otlp_genai.json", false);
    assert!(!o.batch.to_string().contains("SECRET_MARKER_7f3a"));
    assert!(of_kind(&o, "content").is_empty());
    let on = mapped("otlp_genai.json", true);
    assert_eq!(of_kind(&on, "content").len(), 6);
}

#[test]
fn error_status_marks_call_error() {
    let mut spans = decode_json(&fixture("otlp_genai.json")).unwrap();
    spans[1].status_error = true;
    let o = map_spans(spans, &OtlpMapInput { workspace: "ws_a", content: ContentPolicy { store_content: false } });
    let m: Vec<_> = of_kind(&o, "exec").into_iter().filter(|e| e["type"] == "model_call").collect();
    assert_eq!((m[0]["phase"].as_str(), m[1]["phase"].as_str()), (Some("failed"), Some("succeeded")));
}

#[test]
fn batch_passes_ingest_check() {
    for (file, store) in [("otlp_genai.json", false), ("otlp_genai.json", true), ("otlp_legacy_attrs.json", false)] {
        let o = mapped(file, store);
        let f = Facts { org: "org_a".into(), workspace: "ws_a".into(), principal: "sp_app".into(), chain: vec!["sp_app".into()],
                        content_store: store, ..Facts::default() };
        let a = ingest::check(&o.batch.to_string(), &f).unwrap();
        assert!(a.refused.is_empty(), "{:?}", a.refused);
        assert_eq!(a.accepted.len(), rows(&o).len());
    }
}

#[test]
fn span_keys_list_every_mapped_span() {
    let o = mapped("otlp_genai.json", false);
    let spans = decode_json(&fixture("otlp_genai.json")).unwrap();
    let mut want: Vec<(String, String)> = spans[..5].iter().map(|s| (s.trace_id.clone(), s.span_id.clone())).collect();
    let mut got = o.span_keys.clone();
    want.sort();
    got.sort();
    assert_eq!(got, want);
    assert_eq!(o.record_span.len(), rows(&o).len());
    // a replay maps to the same rows
    assert_eq!(mapped("otlp_genai.json", false).batch, o.batch);
}

#[test]
fn second_agent_span_is_dropped_and_children_reparented() {
    let mut spans = decode_json(&fixture("otlp_genai.json")).unwrap();
    // a nested invoke_agent under the root, with the tool as its child
    let mut nested = spans[0].clone();
    nested.span_id = "aaaaaaaaaaaaaaaa".into();
    nested.parent = Some(spans[0].span_id.clone());
    spans[2].parent = Some(nested.span_id.clone());
    spans.push(nested);
    let o = map_spans(spans, &OtlpMapInput { workspace: "ws_a", content: ContentPolicy { store_content: false } });
    assert_eq!(o.dropped, 2);
    let ids: Vec<&str> = rows(&o).iter().filter(|r| r["kind"] == "exec").map(|r| r["exec_id"].as_str().unwrap()).collect();
    for r in rows(&o).iter().filter(|r| r["kind"] == "exec") {
        if let Some(p) = r["parent_exec_id"].as_str() {
            assert!(ids.contains(&p), "dangling parent {p}");
        }
    }
}

#[test]
fn duplicate_span_ids_map_once() {
    let mut spans = decode_json(&fixture("otlp_genai.json")).unwrap();
    spans.push(spans[1].clone());
    let o = map_spans(spans, &OtlpMapInput { workspace: "ws_a", content: ContentPolicy { store_content: false } });
    assert_eq!(o.dropped, 2);
    let mut ids: Vec<String> = rows(&o).iter().filter(|r| r["kind"] == "exec").map(|r| r["event_id"].to_string()).collect();
    let n = ids.len();
    ids.sort();
    ids.dedup();
    assert_eq!(ids.len(), n);
    assert_eq!(of_kind(&o, "usage").len(), 2);
}

#[test]
fn keyless_kvlist_entries_and_huge_ints() {
    let attrs = json!([
        {"key": "kv", "value": {"kvlistValue": {"values": [{"value": {"stringValue": "x"}}, {"key": "a", "value": {"intValue": 1}}]}}},
        {"key": "big", "value": {"intValue": "18446744073709551615"}},
        {"key": "big2", "value": {"intValue": 18446744073709551615u64}}]);
    let v = decode_json(&doc(json!([span(T, "eee19b7ec3c1b174", attrs)]))).unwrap();
    assert_eq!(v[0].attrs["kv"], json!({"a": 1}));
    assert_eq!(v[0].attrs["big"], json!(i64::MAX));
    assert_eq!(v[0].attrs["big2"], json!(i64::MAX));
}
