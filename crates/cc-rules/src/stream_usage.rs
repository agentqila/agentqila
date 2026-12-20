//! Usage on OpenAI chat-completions streams. A provider sends a streamed reply's usage only in a final chunk
//! (`choices: []` with `usage`) and only when the request set `stream_options.include_usage`; without it the request
//! cannot be recorded or charged. So a host asks for it when the client did not ([`needs_usage`], [`add_usage`]) and
//! keeps that chunk from a client that did not ask ([`is_usage_chunk`]), which then sees the bytes it would have
//! seen without the host. Only the request and chunk shapes are read; nothing here does I/O.
use serde::de::{Deserializer as _, MapAccess, Visitor};
use serde_json::value::RawValue;
use serde_json::{Map, Value};

/// True when `body` is a streamed chat-completions request that does not ask for usage: `stream` is `true` and
/// `stream_options` is absent, null, or an object whose `include_usage` is not `true`. A `stream_options` of another
/// type is the client's error and is left to the provider (false).
pub fn needs_usage(body: &Value) -> bool {
    if body.get("stream") != Some(&Value::Bool(true)) {
        return false;
    }
    match body.get("stream_options") {
        None | Some(Value::Null) => true,
        Some(Value::Object(o)) => o.get("include_usage") != Some(&Value::Bool(true)),
        Some(_) => false,
    }
}

/// [`needs_usage`] over JSON text (false when the text is not JSON).
pub fn needs_usage_json(body_json: &str) -> bool {
    serde_json::from_str::<Value>(body_json).is_ok_and(|b| needs_usage(&b))
}

/// Sets `stream_options.include_usage = true` when [`needs_usage`] says so (other `stream_options` keys kept).
/// True when the body was changed: the host then keeps the usage chunk from the client.
pub fn add_usage(body: &mut Value) -> bool {
    if !needs_usage(body) {
        return false;
    }
    let Some(obj) = body.as_object_mut() else { return false };
    let opts = obj.entry("stream_options").or_insert_with(|| Value::Object(Map::new()));
    if opts.is_null() {
        *opts = Value::Object(Map::new());
    }
    match opts.as_object_mut() {
        Some(o) => {
            o.insert("include_usage".into(), Value::Bool(true));
            true
        }
        None => false,
    }
}

/// The top-level members of a JSON object text, each value as its raw slice of `text` (None: not an object).
fn members(text: &str) -> Option<Vec<(String, &RawValue)>> {
    struct V;
    impl<'de> Visitor<'de> for V {
        type Value = Vec<(String, &'de RawValue)>;
        fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
            f.write_str("a JSON object")
        }
        fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
            let mut out = Vec::new();
            while let Some((k, v)) = map.next_entry::<String, &'de RawValue>()? {
                out.push((k, v));
            }
            Ok(out)
        }
    }
    let mut de = serde_json::Deserializer::from_str(text);
    let m = de.deserialize_map(V).ok()?;
    de.end().ok()?;
    Some(m)
}

/// The byte offset of `part` (a slice of `whole`) in `whole`.
fn offset(whole: &str, part: &str) -> usize {
    part.as_ptr() as usize - whole.as_ptr() as usize
}

/// `text` with `insert` put before the closing `}` of the object that ends `text` (after its last member: a comma
/// first unless the object is empty).
fn append_member(text: &str, member: &str) -> Option<String> {
    let body = text.trim_end();
    let inner = body.strip_suffix('}')?;
    let empty = inner.trim_end().ends_with('{');
    let at = inner.len();
    Some(format!("{}{}{}{}", &text[..at], if empty { "" } else { "," }, member, &text[at..]))
}

/// [`add_usage`] over the request's bytes, keeping every other byte as the client sent it: only the inserted
/// `stream_options` member (or `include_usage` member, or the replaced value) differs. None when the body needs no
/// change (or is not JSON). A body whose shape the byte edit cannot place (duplicate keys) is re-serialised whole.
pub fn add_usage_bytes(body: &[u8]) -> Option<Vec<u8>> {
    let text = std::str::from_utf8(body).ok()?;
    let mut value: Value = serde_json::from_str(text).ok()?;
    if !needs_usage(&value) {
        return None;
    }
    let edited = (|| {
        let top = members(text)?;
        let opts: Vec<&&RawValue> = top.iter().filter(|(k, _)| k == "stream_options").map(|(_, v)| v).collect();
        match opts.as_slice() {
            [] => append_member(text, r#""stream_options":{"include_usage":true}"#),
            [raw] => {
                let raw = raw.get();
                let (start, end) = (offset(text, raw), offset(text, raw) + raw.len());
                let new_opts = if raw == "null" {
                    r#"{"include_usage":true}"#.to_string()
                } else {
                    let inner = members(raw)?;
                    let flags: Vec<&&RawValue> =
                        inner.iter().filter(|(k, _)| k == "include_usage").map(|(_, v)| v).collect();
                    match flags.as_slice() {
                        [] => append_member(raw, r#""include_usage":true"#)?,
                        [flag] => {
                            let f = flag.get();
                            let at = offset(raw, f);
                            format!("{}true{}", &raw[..at], &raw[at + f.len()..])
                        }
                        _ => return None,
                    }
                };
                Some(format!("{}{}{}", &text[..start], new_opts, &text[end..]))
            }
            _ => None,
        }
    })();
    match edited {
        Some(t) if serde_json::from_str::<Value>(&t).is_ok_and(|v| !needs_usage(&v)) => Some(t.into_bytes()),
        _ => {
            add_usage(&mut value);
            serde_json::to_vec(&value).ok()
        }
    }
}

/// True for the usage-only chunk of a chat-completions stream: `choices` is an empty array and `usage` an object.
pub fn is_usage_chunk(chunk: &Value) -> bool {
    chunk.get("choices").and_then(Value::as_array).is_some_and(Vec::is_empty)
        && chunk.get("usage").is_some_and(Value::is_object)
}

/// [`is_usage_chunk`] over JSON text (false when the text is not JSON).
pub fn is_usage_chunk_json(chunk_json: &str) -> bool {
    serde_json::from_str::<Value>(chunk_json).is_ok_and(|c| is_usage_chunk(&c))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn a_stream_without_usage_asks_for_it() {
        for b in [json!({"stream": true}), json!({"stream": true, "stream_options": null}),
                  json!({"stream": true, "stream_options": {}}),
                  json!({"stream": true, "stream_options": {"include_usage": false}})] {
            assert!(needs_usage(&b), "{b}");
            let mut m = b.clone();
            assert!(add_usage(&mut m));
            assert_eq!(m["stream_options"]["include_usage"], true);
            assert!(!needs_usage(&m));
        }
        let mut kept = json!({"stream": true, "stream_options": {"x": 1}});
        assert!(add_usage(&mut kept));
        assert_eq!(kept["stream_options"], json!({"x": 1, "include_usage": true}));
    }

    #[test]
    fn everything_else_is_left_alone() {
        for b in [json!({}), json!({"stream": false}), json!({"stream": "true"}), json!([1]),
                  json!({"stream": true, "stream_options": {"include_usage": true}}),
                  json!({"stream": true, "stream_options": "x"})] {
            assert!(!needs_usage(&b), "{b}");
            let mut m = b.clone();
            assert!(!add_usage(&mut m));
            assert_eq!(m, b);
        }
        assert!(!needs_usage_json("not json"));
        assert!(needs_usage_json(r#"{"model":"m","stream":true}"#));
    }

    #[test]
    fn the_byte_edit_changes_only_the_usage_bytes() {
        let cases = [
            (r#"{"model": "m",  "stream": true, "x": "é ż"}"#,
             r#"{"model": "m",  "stream": true, "x": "é ż","stream_options":{"include_usage":true}}"#),
            ("{\"stream\":true}
", "{\"stream\":true,\"stream_options\":{\"include_usage\":true}}
"),
            (r#"{"stream": true, "stream_options": null, "n": 1.50}"#,
             r#"{"stream": true, "stream_options": {"include_usage":true}, "n": 1.50}"#),
            (r#"{"stream": true, "stream_options": { }}"#, r#"{"stream": true, "stream_options": { "include_usage":true}}"#),
            (r#"{"stream": true, "stream_options": {"x": 1 }}"#,
             r#"{"stream": true, "stream_options": {"x": 1 ,"include_usage":true}}"#),
            (r#"{"stream": true, "stream_options": {"include_usage": false, "y": 2}}"#,
             r#"{"stream": true, "stream_options": {"include_usage": true, "y": 2}}"#),
        ];
        for (input, want) in cases {
            let got = add_usage_bytes(input.as_bytes()).expect(input);
            assert_eq!(String::from_utf8(got).unwrap(), want, "{input}");
        }
        for unchanged in [r#"{"stream": false}"#, r#"{"stream": true, "stream_options": {"include_usage": true}}"#,
                          "not json", r#"{"stream": true, "stream_options": "x"}"#] {
            assert_eq!(add_usage_bytes(unchanged.as_bytes()), None, "{unchanged}");
        }
        // duplicate keys: re-serialised whole, still asking for usage
        let dup = add_usage_bytes(br#"{"stream": true, "stream_options": {}, "stream_options": null}"#).unwrap();
        assert!(!needs_usage(&serde_json::from_slice(&dup).unwrap()));
    }

    #[test]
    fn only_the_usage_only_chunk_is_one() {
        assert!(is_usage_chunk(&json!({"id": "c", "choices": [], "usage": {"prompt_tokens": 1}})));
        assert!(is_usage_chunk_json(r#"{"choices":[],"usage":{}}"#));
        for c in [json!({"choices": [{"delta": {}}], "usage": {"prompt_tokens": 1}}), json!({"choices": []}),
                  json!({"choices": [], "usage": null}), json!({"usage": {}})] {
            assert!(!is_usage_chunk(&c), "{c}");
        }
        assert!(!is_usage_chunk_json("[DONE]"));
    }
}
