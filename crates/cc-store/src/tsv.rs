//! TSV (Tab-Separated Values) encoder for uniform JSON arrays.

use serde_json::Value;

fn is_primitive(v: &Value) -> bool {
    matches!(v, Value::String(_) | Value::Number(_) | Value::Bool(_) | Value::Null)
}

fn primitive_to_string(v: &Value) -> String {
    match v {
        Value::String(s) => s.replace('\t', "\\t"),
        Value::Number(n) => n.to_string(),
        Value::Bool(b) => b.to_string(),
        Value::Null => String::new(),
        _ => String::new(),
    }
}

/// Extract uniform keys from an array of objects.
/// Returns None if the array is not uniform (different keys or non-object items).
fn extract_uniform_keys(arr: &[Value]) -> Option<Vec<String>> {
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
            match obj.get(k) {
                Some(v) if is_primitive(v) => {}
                _ => return None,
            }
        }
    }
    Some(keys)
}

/// Convert a JSON array of uniform objects to tab-separated format.
///
/// Returns `None` if the value is not a uniform array of objects.
///
/// Output format:
/// ```text
/// key1\tkey2\tkey3
/// val1\tval2\tval3
/// ```
pub fn to_tsv(value: &Value) -> Option<String> {
    let arr = match value {
        Value::Array(a) => a,
        _ => return None,
    };
    let keys = extract_uniform_keys(arr)?;

    let mut lines = Vec::new();
    lines.push(keys.join("\t"));

    for item in arr {
        if let Value::Object(map) = item {
            let row: Vec<String> = keys.iter().map(|k| {
                primitive_to_string(map.get(k).unwrap_or(&Value::Null))
            }).collect();
            lines.push(row.join("\t"));
        }
    }

    Some(lines.join("\n"))
}

/// Convert a JSON array of uniform objects to TSV, factoring out common values.
///
/// Values that are identical across all rows are extracted to a `[common]` header line.
/// Only varying columns appear in the TSV section.
///
/// Returns `None` if the value is not a uniform array of objects.
pub fn to_tsv_with_common(value: &Value) -> Option<String> {
    let arr = match value {
        Value::Array(a) => a,
        _ => return None,
    };
    let keys = extract_uniform_keys(arr)?;

    // Find which keys have the same value across all rows
    let mut common: Vec<(String, String)> = Vec::new();
    let mut varying: Vec<String> = Vec::new();

    for key in &keys {
        let first_val = match arr.first()?.as_object()?.get(key) {
            Some(v) => primitive_to_string(v),
            None => continue,
        };
        let all_same = arr.iter().all(|item| {
            item.as_object()
                .and_then(|m| m.get(key))
                .map(|v| primitive_to_string(v) == first_val)
                .unwrap_or(false)
        });
        if all_same && arr.len() > 1 {
            common.push((key.clone(), first_val));
        } else {
            varying.push(key.clone());
        }
    }

    let mut result = String::new();

    // Emit [common] block if there are common values
    if !common.is_empty() {
        result.push_str("[common]\n");
        for (k, v) in &common {
            result.push_str(&format!("{k}: {v}\n"));
        }
    }

    if varying.is_empty() {
        // All columns were common — nothing to tabulate
        return Some(result.trim_end().to_string());
    }

    // Emit varying columns as TSV
    result.push_str(&varying.join("\t"));
    result.push('\n');

    for item in arr {
        if let Value::Object(map) = item {
            let row: Vec<String> = varying.iter().map(|k| {
                primitive_to_string(map.get(k).unwrap_or(&Value::Null))
            }).collect();
            result.push_str(&row.join("\t"));
            result.push('\n');
        }
    }

    Some(result.trim_end().to_string())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn uniform_array_to_tsv() {
        let v = json!([
            {"id": 1, "name": "alice"},
            {"id": 2, "name": "bob"}
        ]);
        let out = to_tsv(&v).expect("should produce TSV");
        let lines: Vec<&str> = out.lines().collect();
        assert_eq!(lines[0], "id\tname", "header: {}", lines[0]);
        assert_eq!(lines[1], "1\talice", "row 1: {}", lines[1]);
        assert_eq!(lines[2], "2\tbob", "row 2: {}", lines[2]);
    }

    #[test]
    fn non_uniform_returns_none() {
        let v = json!([
            {"a": 1},
            {"b": 2}
        ]);
        assert!(to_tsv(&v).is_none(), "non-uniform should return None");
    }

    #[test]
    fn non_array_returns_none() {
        let v = json!({"a": 1});
        assert!(to_tsv(&v).is_none());
    }

    #[test]
    fn common_values_factored() {
        let v = json!([
            {"model": "gpt-4", "role": "user", "content": "hello"},
            {"model": "gpt-4", "role": "assistant", "content": "world"}
        ]);
        let out = to_tsv_with_common(&v).expect("should produce output");
        // model is common
        assert!(out.contains("[common]"), "missing [common] block: {out}");
        assert!(out.contains("model: gpt-4"), "missing common value: {out}");
        // role and content vary
        assert!(out.contains("role\tcontent") || out.contains("content\trole"), "missing varying header: {out}");
        assert!(out.contains("user\thello") || out.contains("hello\tuser"), "missing row data: {out}");
    }

    #[test]
    fn escapes_tabs_in_values() {
        let v = json!([
            {"key": "val\tue"}
        ]);
        let out = to_tsv(&v).expect("should produce TSV");
        // Tab in value should be escaped as \t
        assert!(out.contains("val\\tue"), "tab not escaped: {out}");
    }

    #[test]
    fn empty_array_returns_none() {
        let v = json!([]);
        assert!(to_tsv(&v).is_none(), "empty array should return None");
    }

    #[test]
    fn single_row() {
        let v = json!([{"x": 10, "y": 20}]);
        let out = to_tsv(&v).expect("should produce TSV");
        let lines: Vec<&str> = out.lines().collect();
        assert_eq!(lines.len(), 2);
        assert!(lines[0].contains("x"));
        assert!(lines[0].contains("y"));
    }

    #[test]
    fn common_with_single_row_no_factoring() {
        // With only one row, nothing should be factored out
        let v = json!([{"model": "gpt-4", "content": "hi"}]);
        let out = to_tsv_with_common(&v).expect("should produce output");
        // Single row: nothing is "common" (all_same check requires len > 1)
        assert!(!out.contains("[common]"), "single row should not factor: {out}");
    }

    #[test]
    fn null_values_in_tsv() {
        let v = json!([
            {"id": 1, "name": null},
            {"id": 2, "name": "bob"}
        ]);
        let out = to_tsv(&v).expect("should produce TSV");
        // null renders as empty string
        let lines: Vec<&str> = out.lines().collect();
        assert_eq!(lines[1], "1\t", "null should be empty: {}", lines[1]);
    }
}
