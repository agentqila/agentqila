//! Test helper: builds an OTLP protobuf request from the JSON encoding of the same data (the fixture
//! `otlp_genai.pb` is generated once with it and committed; `committed_fixture_matches_generator` keeps them in step).
use cc_embed::otlp_pb::{any_value::Value as V, *};
use prost::Message;
use serde_json::Value;

fn unhex(s: &str) -> Vec<u8> {
    (0..s.len() / 2).map(|i| u8::from_str_radix(&s[2 * i..2 * i + 2], 16).unwrap()).collect()
}

fn any(v: &Value) -> AnyValue {
    let o = v.as_object().unwrap();
    let value = if let Some(s) = o.get("stringValue") {
        Some(V::StringValue(s.as_str().unwrap().into()))
    } else if let Some(b) = o.get("boolValue") {
        Some(V::BoolValue(b.as_bool().unwrap()))
    } else if let Some(i) = o.get("intValue") {
        Some(V::IntValue(i.as_str().map(|s| s.parse().unwrap()).unwrap_or_else(|| i.as_i64().unwrap())))
    } else if let Some(d) = o.get("doubleValue") {
        Some(V::DoubleValue(d.as_f64().unwrap()))
    } else if let Some(a) = o.get("arrayValue") {
        Some(V::ArrayValue(ArrayValue { values: a["values"].as_array().unwrap().iter().map(any).collect() }))
    } else {
        o.get("kvlistValue").map(|k| V::KvlistValue(KeyValueList { values: kvs(&k["values"]) }))
    };
    AnyValue { value }
}

fn kvs(v: &Value) -> Vec<KeyValue> {
    v.as_array().map(|a| a.as_slice()).unwrap_or_default().iter()
        .map(|kv| KeyValue { key: kv["key"].as_str().unwrap().into(), value: Some(any(&kv["value"])) }).collect()
}

fn nano(v: &Value) -> u64 {
    v.as_str().map(|s| s.parse().unwrap()).or_else(|| v.as_u64()).unwrap_or(0)
}

/// The protobuf encoding of an OTLP JSON `ExportTraceServiceRequest`.
pub fn json_to_pb(json: &[u8]) -> Vec<u8> {
    let doc: Value = serde_json::from_slice(json).unwrap();
    let mut req = ExportTraceServiceRequest::default();
    for rs in doc["resourceSpans"].as_array().unwrap() {
        let mut r = ResourceSpans { resource: rs.get("resource").map(|r| Resource { attributes: kvs(&r["attributes"]) }), scope_spans: vec![] };
        for ss in rs["scopeSpans"].as_array().unwrap() {
            let spans = ss["spans"].as_array().unwrap().iter().map(|s| PbSpan {
                trace_id: unhex(s["traceId"].as_str().unwrap()),
                span_id: unhex(s["spanId"].as_str().unwrap()),
                parent_span_id: unhex(s["parentSpanId"].as_str().unwrap_or("")),
                name: s["name"].as_str().unwrap().into(),
                start_time_unix_nano: nano(&s["startTimeUnixNano"]),
                end_time_unix_nano: nano(&s["endTimeUnixNano"]),
                attributes: kvs(&s["attributes"]),
                status: s.get("status").map(|st| Status { code: st["code"].as_i64().unwrap() as i32 }),
            }).collect();
            r.scope_spans.push(ScopeSpans { spans });
        }
        req.resource_spans.push(r);
    }
    req.encode_to_vec()
}
