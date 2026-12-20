//! OTLP protobuf decode: identical spans to the JSON encoding.
#[path = "support/make_pb.rs"]
mod make_pb;

use cc_embed::otlp::decode_json;
use cc_embed::otlp_pb::decode_protobuf;

fn path(name: &str) -> String {
    format!("{}/tests/fixtures/managed/{name}", env!("CARGO_MANIFEST_DIR"))
}

#[test]
fn committed_fixture_matches_generator() {
    let json = std::fs::read(path("otlp_genai.json")).unwrap();
    let want = make_pb::json_to_pb(&json);
    if std::env::var_os("CC_REGEN_PB").is_some() {
        std::fs::write(path("otlp_genai.pb"), &want).unwrap();
    }
    assert_eq!(std::fs::read(path("otlp_genai.pb")).unwrap(), want, "regenerate with CC_REGEN_PB=1");
}

#[test]
fn protobuf_and_json_decode_to_identical_spans() {
    let json = decode_json(&std::fs::read(path("otlp_genai.json")).unwrap()).unwrap();
    let pb = decode_protobuf(&std::fs::read(path("otlp_genai.pb")).unwrap()).unwrap();
    assert_eq!(json.len(), 6);
    assert_eq!(json, pb);
    let legacy = std::fs::read(path("otlp_legacy_attrs.json")).unwrap();
    assert_eq!(decode_json(&legacy).unwrap(), decode_protobuf(&make_pb::json_to_pb(&legacy)).unwrap());
}

#[test]
fn garbage_bytes_refused_bad_protobuf() {
    assert_eq!(decode_protobuf(&[0xff, 0xff, 0xff, 0xff, 0xff]), Err("bad_protobuf"));
    assert_eq!(decode_protobuf(&[0x0a, 0x7f, 0x01]), Err("bad_protobuf"));
}

#[test]
fn ids_are_lowercase_hex() {
    let pb = decode_protobuf(&std::fs::read(path("otlp_genai.pb")).unwrap()).unwrap();
    for s in &pb {
        assert_eq!(s.trace_id.len(), 32);
        assert_eq!(s.span_id.len(), 16);
        assert!(s.trace_id.bytes().chain(s.span_id.bytes()).all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)));
    }
}

#[test]
fn wrong_id_lengths_refused_and_keyless_kvlist_skipped() {
    use cc_embed::otlp_pb::*;
    use prost::Message;
    let span = |t: usize, s: usize| PbSpan { trace_id: vec![1; t], span_id: vec![2; s], ..Default::default() };
    let enc = |sp: PbSpan| ExportTraceServiceRequest { resource_spans: vec![ResourceSpans { resource: None, scope_spans: vec![ScopeSpans { spans: vec![sp] }] }] }.encode_to_vec();
    assert_eq!(decode_protobuf(&enc(span(15, 8))), Err("bad_trace_id"));
    assert_eq!(decode_protobuf(&enc(span(16, 9))), Err("bad_span_id"));
    let mut sp = span(16, 8);
    let kv = |k: &str, v: Option<any_value::Value>| KeyValue { key: k.into(), value: Some(AnyValue { value: v }) };
    sp.attributes = vec![kv("kv", Some(any_value::Value::KvlistValue(KeyValueList {
        values: vec![kv("", Some(any_value::Value::IntValue(1))), kv("a", Some(any_value::Value::IntValue(2)))] })))];
    let got = decode_protobuf(&enc(sp)).unwrap();
    assert_eq!(got[0].attrs["kv"], serde_json::json!({"a": 2}));
}
