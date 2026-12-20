//! TOON (Token-Oriented Object Notation) encoder.
//!
//! Converts `serde_json::Value` to compact TOON format for reduced token usage.

use serde_json::Value;
use crate::store::SegmentStore;
use cc_hir::estimate_tokens;

/// Returns true if the string value needs quoting in TOON format.
///
/// Quoting is needed when the value:
/// - Contains `:` or `,`
/// - Has leading or trailing whitespace
/// - Looks like a number, boolean, or null (to avoid ambiguity)
pub fn needs_quote(s: &str) -> bool {
    if s.is_empty() {
        return true;
    }
    // Leading/trailing whitespace
    if s != s.trim() {
        return true;
    }
    // Contains structural characters
    if s.contains(':') || s.contains(',') {
        return true;
    }
    // Looks like a JSON primitive (number, bool, null)
    if s == "true" || s == "false" || s == "null" {
        return true;
    }
    // Looks like a number
    if s.parse::<f64>().is_ok() {
        return true;
    }
    false
}

/// Format a primitive JSON value as a TOON string, quoting if necessary.
fn format_primitive(v: &Value) -> String {
    match v {
        Value::String(s) => {
            if needs_quote(s) {
                format!("\"{}\"", s.replace('"', "\\\""))
            } else {
                s.clone()
            }
        }
        Value::Number(n) => n.to_string(),
        Value::Bool(b) => b.to_string(),
        Value::Null => "null".to_string(),
        _ => panic!("format_primitive called on non-primitive"),
    }
}

fn is_primitive(v: &Value) -> bool {
    matches!(v, Value::String(_) | Value::Number(_) | Value::Bool(_) | Value::Null)
}

/// Check if all values in an array are primitive.
fn all_primitive(arr: &[Value]) -> bool {
    arr.iter().all(is_primitive)
}

/// Check if all values in an array are objects with the same keys,
/// and all values in those objects are primitive.
fn is_uniform_object_array(arr: &[Value]) -> Option<Vec<String>> {
    if arr.is_empty() {
        return None;
    }
    let first = match &arr[0] {
        Value::Object(m) => m,
        _ => return None,
    };
    let keys: Vec<String> = first.keys().cloned().collect();
    for item in arr {
        let obj = match item {
            Value::Object(m) => m,
            _ => return None,
        };
        if obj.len() != keys.len() {
            return None;
        }
        for k in &keys {
            if !obj.contains_key(k) {
                return None;
            }
        }
        // All values must be primitive
        for v in obj.values() {
            if !is_primitive(v) {
                return None;
            }
        }
    }
    Some(keys)
}

/// Encode a JSON value to TOON format with a given indentation depth.
fn encode_value(v: &Value, depth: usize, key_context: Option<&str>) -> String {
    match v {
        Value::Object(map) => {
            if map.is_empty() {
                return "{}".to_string();
            }
            let indent = "  ".repeat(depth);
            let mut lines = Vec::new();
            for (k, val) in map {
                let val_str = match val {
                    Value::Object(_) | Value::Array(_) => {
                        let nested = encode_value(val, depth + 1, Some(k));
                        format!("{k}:\n{nested}")
                    }
                    _ => format!("{k}: {}", format_primitive(val)),
                };
                lines.push(format!("{indent}{val_str}"));
            }
            lines.join("\n")
        }
        Value::Array(arr) => {
            if arr.is_empty() {
                let key = key_context.unwrap_or("array");
                return format!("{key}[0]:");
            }
            let key = key_context.unwrap_or("items");
            let indent = "  ".repeat(depth);

            // Array of primitives → inline
            if all_primitive(arr) {
                let items: Vec<String> = arr.iter().map(format_primitive).collect();
                return format!("{indent}{key}[{}]: {}", arr.len(), items.join(","));
            }

            // Uniform object array → tabular
            if let Some(keys) = is_uniform_object_array(arr) {
                let header = keys.join(",");
                let mut rows = Vec::new();
                for item in arr {
                    if let Value::Object(map) = item {
                        let row: Vec<String> = keys.iter().map(|k| {
                            format_primitive(map.get(k).unwrap_or(&Value::Null))
                        }).collect();
                        rows.push(row.join(","));
                    }
                }
                let row_str = rows.join("\n");
                let n = arr.len();
                return format!("{indent}{key}[{n}]{{{header}}}:\n{row_str}");
            }

            // Non-uniform → list items
            let mut lines = Vec::new();
            for item in arr {
                let encoded = encode_value(item, depth + 1, None);
                // For simple primitives in non-uniform array, just use "- value"
                if is_primitive(item) {
                    lines.push(format!("{indent}- {}", format_primitive(item)));
                } else {
                    // Multi-line nested: prefix first line with "- ", rest indented
                    let item_lines: Vec<&str> = encoded.lines().collect();
                    if item_lines.is_empty() {
                        lines.push(format!("{indent}-"));
                    } else {
                        lines.push(format!("{indent}- {}", item_lines[0].trim_start()));
                        for l in &item_lines[1..] {
                            lines.push(format!("{indent}  {}", l.trim_start()));
                        }
                    }
                }
            }
            lines.join("\n")
        }
        _ => format_primitive(v),
    }
}

/// Flatten a JSON object into dotted key-value pairs.
///
/// `{"args":{"cmd":"test"}}` → `args.cmd: test`
pub fn flatten(obj: &Value, prefix: &str) -> Vec<(String, String)> {
    let mut result = Vec::new();
    match obj {
        Value::Object(map) => {
            for (k, v) in map {
                let full_key = if prefix.is_empty() {
                    k.clone()
                } else {
                    format!("{prefix}.{k}")
                };
                match v {
                    Value::Object(_) => {
                        result.extend(flatten(v, &full_key));
                    }
                    _ => {
                        result.push((full_key, format_primitive(v)));
                    }
                }
            }
        }
        _ => {
            let key = if prefix.is_empty() { "value".to_string() } else { prefix.to_string() };
            result.push((key, format_primitive(obj)));
        }
    }
    result
}

/// Convert a JSON value to TOON format.
///
/// This is the main public encoding function.
pub fn to_toon(value: &Value) -> String {
    match value {
        Value::Object(map) => {
            if map.is_empty() {
                return String::new();
            }
            let mut lines = Vec::new();
            for (k, v) in map {
                match v {
                    Value::Object(_) => {
                        let nested = encode_value(v, 1, Some(k));
                        lines.push(format!("{k}:"));
                        lines.push(nested);
                    }
                    Value::Array(arr) => {
                        if arr.is_empty() {
                            lines.push(format!("{k}[0]:"));
                        } else if all_primitive(arr) {
                            let items: Vec<String> = arr.iter().map(format_primitive).collect();
                            lines.push(format!("{k}[{}]: {}", arr.len(), items.join(",")));
                        } else if let Some(keys) = is_uniform_object_array(arr) {
                            let header = keys.join(",");
                            let mut rows = Vec::new();
                            for item in arr {
                                if let Value::Object(obj_map) = item {
                                    let row: Vec<String> = keys.iter().map(|key| {
                                        format_primitive(obj_map.get(key).unwrap_or(&Value::Null))
                                    }).collect();
                                    rows.push(row.join(","));
                                }
                            }
                            let row_str = rows.join("\n");
                            let n = arr.len();
                        lines.push(format!("{k}[{n}]{{{header}}}:\n{row_str}"));
                        } else {
                            lines.push(format!("{k}:"));
                            for item in arr {
                                if is_primitive(item) {
                                    lines.push(format!("- {}", format_primitive(item)));
                                } else {
                                    let encoded = encode_value(item, 1, None);
                                    let item_lines: Vec<&str> = encoded.lines().collect();
                                    if !item_lines.is_empty() {
                                        lines.push(format!("- {}", item_lines[0].trim_start()));
                                        for l in &item_lines[1..] {
                                            lines.push(format!("  {}", l.trim_start()));
                                        }
                                    }
                                }
                            }
                        }
                    }
                    _ => {
                        lines.push(format!("{k}: {}", format_primitive(v)));
                    }
                }
            }
            lines.join("\n")
        }
        Value::Array(_) => encode_value(value, 0, Some("items")),
        _ => format_primitive(value),
    }
}

/// Convert a JSON value to TOON format, replacing long string values with ref markers.
///
/// Any string value with more than `threshold` tokens will be ingested into `store`
/// and replaced with a `<ref:N>` marker.
pub fn to_toon_with_refs(value: &Value, store: &mut SegmentStore, threshold: u32) -> String {
    let transformed = replace_long_strings(value, store, threshold);
    to_toon(&transformed)
}

fn replace_long_strings(value: &Value, store: &mut SegmentStore, threshold: u32) -> Value {
    match value {
        Value::String(s) => {
            let tokens = estimate_tokens(s);
            if tokens > threshold {
                let id = store.ingest(
                    s,
                    crate::segment::Source::Retrieved { url: None },
                    0,
                    5,
                );
                let seg = store.get(id).unwrap();
                let ref_id = seg.ref_id.unwrap();
                Value::String(format!("<ref:{ref_id}>"))
            } else {
                value.clone()
            }
        }
        Value::Object(map) => {
            let new_map: serde_json::Map<String, Value> = map.iter().map(|(k, v)| {
                (k.clone(), replace_long_strings(v, store, threshold))
            }).collect();
            Value::Object(new_map)
        }
        Value::Array(arr) => {
            let new_arr: Vec<Value> = arr.iter().map(|v| replace_long_strings(v, store, threshold)).collect();
            Value::Array(new_arr)
        }
        _ => value.clone(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn object_to_toon() {
        let v = json!({"name": "alice", "age": 30});
        let out = to_toon(&v);
        assert!(out.contains("name: alice"), "got: {out}");
        assert!(out.contains("age: 30"), "got: {out}");
    }

    #[test]
    fn primitive_array_inline() {
        // When the array is nested under a key "ids"
        let v = json!({"ids": [1, 2, 3]});
        let out = to_toon(&v);
        assert!(out.contains("ids[3]: 1,2,3"), "got: {out}");
    }

    #[test]
    fn uniform_object_array_tabular() {
        let v = json!({"users": [
            {"id": 1, "name": "alice"},
            {"id": 2, "name": "bob"}
        ]});
        let out = to_toon(&v);
        // Should have tabular header
        assert!(out.contains("users[2]{id,name}:"), "got: {out}");
        // Should have data rows
        assert!(out.contains("1,alice"), "got: {out}");
        assert!(out.contains("2,bob"), "got: {out}");
    }

    #[test]
    fn non_uniform_array_list() {
        let v = json!({"items": [
            {"a": 1},
            {"b": 2}
        ]});
        let out = to_toon(&v);
        // Non-uniform: different keys
        assert!(out.contains("- "), "expected list items with '- ', got: {out}");
    }

    #[test]
    fn nested_object_indent() {
        let v = json!({"config": {"debug": true, "level": 3}});
        let out = to_toon(&v);
        // Nested keys should be indented by 2 spaces
        assert!(out.contains("config:"), "got: {out}");
        assert!(out.contains("  debug:"), "got: {out}");
        assert!(out.contains("  level: 3"), "got: {out}");
    }

    #[test]
    fn dotted_keys_flatten() {
        let v = json!({"a": {"b": "c"}});
        let pairs = flatten(&v, "");
        assert_eq!(pairs.len(), 1, "got: {pairs:?}");
        assert_eq!(pairs[0].0, "a.b");
        assert_eq!(pairs[0].1, "c");
    }

    #[test]
    fn smart_quoting() {
        // Colon in value → quoted
        assert!(needs_quote("key:value"));
        // Comma in value → quoted
        assert!(needs_quote("a,b"));
        // Plain string → no quote
        assert!(!needs_quote("hello"));
        // Bool literal → quoted (to avoid ambiguity)
        assert!(needs_quote("true"));
        assert!(needs_quote("false"));
        assert!(needs_quote("null"));
        // Numeric string → quoted
        assert!(needs_quote("42"));
        assert!(needs_quote("3.14"));
        // Normal identifier → not quoted
        assert!(!needs_quote("alice"));
        assert!(!needs_quote("rust-lang"));
    }

    #[test]
    fn chat_messages_compact() {
        let v = json!({"messages": [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "world"}
        ]});
        let out = to_toon(&v);
        // Should produce compact tabular format since same keys
        // Key order may vary by HashMap iteration; check both orderings
        let has_header = out.contains("messages[2]{role,content}:")
            || out.contains("messages[2]{content,role}:");
        assert!(has_header, "expected tabular header, got: {out}");
        // Data should appear in some order
        let has_user = out.contains("user,hello") || out.contains("hello,user");
        let has_assistant = out.contains("assistant,world") || out.contains("world,assistant");
        assert!(has_user, "missing user row, got: {out}");
        assert!(has_assistant, "missing assistant row, got: {out}");
    }

    #[test]
    fn long_content_becomes_ref() {
        let long_content = "word ".repeat(200); // ~200 tokens
        let v = json!({"content": long_content.trim()});
        let mut store = SegmentStore::new();
        let out = to_toon_with_refs(&v, &mut store, 50);
        // The long string should be replaced with a ref marker
        assert!(out.contains("<ref:"), "expected ref marker, got: {out}");
        // The store should have ingested the content
        assert!(store.segment_count() > 0);
    }

    #[test]
    fn quote_value_with_leading_space() {
        assert!(needs_quote(" leading"));
        assert!(needs_quote("trailing "));
    }

    #[test]
    fn empty_string_quoted() {
        assert!(needs_quote(""));
    }

    #[test]
    fn array_standalone_primitives() {
        let v = json!(["rust", "llm", "tokens"]);
        let out = to_toon(&v);
        // Standalone primitive array uses "items" as key context
        assert!(out.contains("items[3]:"), "got: {out}");
        assert!(out.contains("rust,llm,tokens"), "got: {out}");
    }
}
