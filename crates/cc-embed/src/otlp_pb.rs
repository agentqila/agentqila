//! OTLP/HTTP protobuf decoding (ruling 6): derive-only `prost` structs for the trace subset of opentelemetry-proto
//! v1.3 (field numbers as in `trace.proto`, `common.proto`, `resource.proto`, `trace_service.proto`; fields this
//! mapping does not read are left out, and prost skips them on the wire). No `protoc`, no build script.
use crate::observe_only::{MAX_ATTRS, MAX_BODY, MAX_SPANS};
use crate::otlp::{hex_id, Span, MAX_DEPTH};
use prost::Message;
use serde_json::{Map, Number, Value};

/// `ExportTraceServiceRequest`.
#[derive(Clone, PartialEq, Message)]
pub struct ExportTraceServiceRequest {
    /// `resource_spans = 1`.
    #[prost(message, repeated, tag = "1")]
    pub resource_spans: Vec<ResourceSpans>,
}

/// `ResourceSpans`.
#[derive(Clone, PartialEq, Message)]
pub struct ResourceSpans {
    /// `resource = 1`.
    #[prost(message, optional, tag = "1")]
    pub resource: Option<Resource>,
    /// `scope_spans = 2`.
    #[prost(message, repeated, tag = "2")]
    pub scope_spans: Vec<ScopeSpans>,
}

/// `Resource`.
#[derive(Clone, PartialEq, Message)]
pub struct Resource {
    /// `attributes = 1`.
    #[prost(message, repeated, tag = "1")]
    pub attributes: Vec<KeyValue>,
}

/// `ScopeSpans`.
#[derive(Clone, PartialEq, Message)]
pub struct ScopeSpans {
    /// `spans = 2`.
    #[prost(message, repeated, tag = "2")]
    pub spans: Vec<PbSpan>,
}

/// `Span`.
#[derive(Clone, PartialEq, Message)]
pub struct PbSpan {
    /// `trace_id = 1`.
    #[prost(bytes = "vec", tag = "1")]
    pub trace_id: Vec<u8>,
    /// `span_id = 2`.
    #[prost(bytes = "vec", tag = "2")]
    pub span_id: Vec<u8>,
    /// `parent_span_id = 4`.
    #[prost(bytes = "vec", tag = "4")]
    pub parent_span_id: Vec<u8>,
    /// `name = 5`.
    #[prost(string, tag = "5")]
    pub name: String,
    /// `start_time_unix_nano = 7`.
    #[prost(fixed64, tag = "7")]
    pub start_time_unix_nano: u64,
    /// `end_time_unix_nano = 8`.
    #[prost(fixed64, tag = "8")]
    pub end_time_unix_nano: u64,
    /// `attributes = 9`.
    #[prost(message, repeated, tag = "9")]
    pub attributes: Vec<KeyValue>,
    /// `status = 15`.
    #[prost(message, optional, tag = "15")]
    pub status: Option<Status>,
}

/// `Status`.
#[derive(Clone, PartialEq, Message)]
pub struct Status {
    /// `code = 3` (`STATUS_CODE_ERROR` = 2).
    #[prost(int32, tag = "3")]
    pub code: i32,
}

/// `KeyValue`.
#[derive(Clone, PartialEq, Message)]
pub struct KeyValue {
    /// `key = 1`.
    #[prost(string, tag = "1")]
    pub key: String,
    /// `value = 2`.
    #[prost(message, optional, tag = "2")]
    pub value: Option<AnyValue>,
}

/// `AnyValue`.
#[derive(Clone, PartialEq, Message)]
pub struct AnyValue {
    /// The `value` oneof.
    #[prost(oneof = "any_value::Value", tags = "1, 2, 3, 4, 5, 6, 7")]
    pub value: Option<any_value::Value>,
}

/// The `AnyValue` oneof.
pub mod any_value {
    use prost::Oneof;

    /// `AnyValue.value`.
    #[derive(Clone, PartialEq, Oneof)]
    pub enum Value {
        /// `string_value = 1`.
        #[prost(string, tag = "1")]
        StringValue(String),
        /// `bool_value = 2`.
        #[prost(bool, tag = "2")]
        BoolValue(bool),
        /// `int_value = 3`.
        #[prost(int64, tag = "3")]
        IntValue(i64),
        /// `double_value = 4`.
        #[prost(double, tag = "4")]
        DoubleValue(f64),
        /// `array_value = 5`.
        #[prost(message, tag = "5")]
        ArrayValue(super::ArrayValue),
        /// `kvlist_value = 6`.
        #[prost(message, tag = "6")]
        KvlistValue(super::KeyValueList),
        /// `bytes_value = 7`.
        #[prost(bytes, tag = "7")]
        BytesValue(Vec<u8>),
    }
}

/// `ArrayValue`.
#[derive(Clone, PartialEq, Message)]
pub struct ArrayValue {
    /// `values = 1`.
    #[prost(message, repeated, tag = "1")]
    pub values: Vec<AnyValue>,
}

/// `KeyValueList`.
#[derive(Clone, PartialEq, Message)]
pub struct KeyValueList {
    /// `values = 1`.
    #[prost(message, repeated, tag = "1")]
    pub values: Vec<KeyValue>,
}

fn base64(b: &[u8]) -> String {
    const A: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(b.len().div_ceil(3) * 4);
    for c in b.chunks(3) {
        let n = (u32::from(c[0]) << 16) | (u32::from(*c.get(1).unwrap_or(&0)) << 8) | u32::from(*c.get(2).unwrap_or(&0));
        for i in 0..4 {
            if i <= c.len() {
                out.push(A[(n >> (18 - 6 * i) & 63) as usize] as char);
            } else {
                out.push('=');
            }
        }
    }
    out
}

fn value(v: &AnyValue, depth: usize) -> Value {
    use any_value::Value as V;
    if depth > MAX_DEPTH {
        return Value::Null;
    }
    match &v.value {
        None => Value::Null,
        Some(V::StringValue(s)) => Value::String(s.clone()),
        Some(V::BoolValue(b)) => Value::Bool(*b),
        Some(V::IntValue(i)) => Value::Number((*i).into()),
        Some(V::DoubleValue(d)) => Number::from_f64(*d).map(Value::Number).unwrap_or(Value::Null),
        Some(V::ArrayValue(a)) => Value::Array(a.values.iter().map(|x| value(x, depth + 1)).collect()),
        Some(V::KvlistValue(k)) => {
            let mut m = Map::new();
            for kv in k.values.iter().filter(|kv| !kv.key.is_empty()) {
                m.insert(kv.key.clone(), kv.value.as_ref().map(|x| value(x, depth + 1)).unwrap_or(Value::Null));
            }
            Value::Object(m)
        }
        Some(V::BytesValue(b)) => Value::String(base64(b)),
    }
}

fn hex(b: &[u8]) -> String {
    b.iter().map(|x| format!("{x:02x}")).collect()
}

fn attrs(list: &[KeyValue]) -> (Map<String, Value>, u32) {
    let mut m = Map::new();
    let mut dropped = 0u32;
    for kv in list {
        if kv.key.is_empty() {
            continue;
        }
        if m.len() >= MAX_ATTRS && !m.contains_key(&kv.key) {
            dropped = dropped.saturating_add(1);
            continue;
        }
        m.insert(kv.key.clone(), kv.value.as_ref().map(|x| value(x, 0)).unwrap_or(Value::Null));
    }
    (m, dropped)
}

fn service(list: &[KeyValue]) -> String {
    list.iter()
        .find(|kv| kv.key == "service.name")
        .and_then(|kv| match kv.value.as_ref()?.value.as_ref()? {
            any_value::Value::StringValue(s) if !s.is_empty() => Some(s.clone()),
            _ => None,
        })
        .unwrap_or_else(|| "unknown_service".to_string())
}

/// Decodes an OTLP/HTTP protobuf `ExportTraceServiceRequest` into the same spans [`crate::otlp::decode_json`] gives
/// for the JSON encoding of the same data. Errors (fixed codes): `too_large`, `bad_protobuf`, `too_many_spans`,
/// `bad_trace_id`, `bad_span_id`.
pub fn decode_protobuf(body: &[u8]) -> Result<Vec<Span>, &'static str> {
    if body.len() > MAX_BODY {
        return Err("too_large");
    }
    let req = ExportTraceServiceRequest::decode(body).map_err(|_| "bad_protobuf")?;
    let mut out = Vec::new();
    for rs in &req.resource_spans {
        let svc = service(rs.resource.as_ref().map(|r| r.attributes.as_slice()).unwrap_or_default());
        for ss in &rs.scope_spans {
            for s in &ss.spans {
                if out.len() >= MAX_SPANS {
                    return Err("too_many_spans");
                }
                if s.trace_id.len() != 16 {
                    return Err("bad_trace_id");
                }
                if s.span_id.len() != 8 || !(s.parent_span_id.is_empty() || s.parent_span_id.len() == 8) {
                    return Err("bad_span_id");
                }
                let trace_id = hex_id(&hex(&s.trace_id), 32).ok_or("bad_trace_id")?;
                let span_id = hex_id(&hex(&s.span_id), 16).ok_or("bad_span_id")?;
                let parent = if s.parent_span_id.is_empty() { None } else { Some(hex_id(&hex(&s.parent_span_id), 16).ok_or("bad_span_id")?) };
                let (attrs, attrs_dropped) = attrs(&s.attributes);
                out.push(Span {
                    trace_id,
                    span_id,
                    parent,
                    name: s.name.clone(),
                    start_ns: s.start_time_unix_nano,
                    end_ns: s.end_time_unix_nano,
                    status_error: s.status.as_ref().is_some_and(|st| st.code == 2),
                    service: svc.clone(),
                    attrs,
                    attrs_dropped,
                });
            }
        }
    }
    Ok(out)
}
