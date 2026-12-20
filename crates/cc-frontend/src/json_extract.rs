//! JSON/API response extractor — compress structure, preserve values.
//!
//! Handles JSON objects and arrays. Output:
//! ```text
//! [json: object | 3 keys | 2 nested]
//! status: "success"
//! data.count: 42
//! data.items[0].name: "test"
//! data.items[0].created: "2026-09-27"
//! data.items[1].name: "test2"
//! ... (5 more items)
//! [null_fields] 3 null fields removed: description, notes, metadata
//! ```

use serde_json::Value;

/// Configuration for JSON extraction.
#[derive(Debug, Clone)]
pub struct JsonExtractConfig {
    /// Maximum output lines.
    pub max_lines: usize,
    /// Maximum array items to show.
    pub max_array_items: usize,
    /// Remove null/empty fields.
    pub strip_nulls: bool,
    /// Flatten nested objects to dot notation.
    pub flatten: bool,
}

impl Default for JsonExtractConfig {
    fn default() -> Self {
        Self {
            max_lines: 50,
            max_array_items: 5,
            strip_nulls: true,
            flatten: true,
        }
    }
}

/// Extract structured summary from JSON content.
pub fn extract_json(input: &str, config: &JsonExtractConfig) -> String {
    let trimmed = input.trim();
    if trimmed.is_empty() {
        return String::new();
    }

    let value: Value = match serde_json::from_str(trimmed) {
        Ok(v) => v,
        Err(_) => {
            // Not valid JSON — return as-is
            return input.to_string();
        }
    };

    let mut output = Vec::new();
    let mut null_fields = Vec::new();
    let mut line_count = 0;

    // Summary header
    let summary = match &value {
        Value::Object(map) => {
            let nested = map.values().filter(|v| v.is_object() || v.is_array()).count();
            format!("[json: object | {} keys | {} nested]", map.len(), nested)
        }
        Value::Array(arr) => {
            format!("[json: array | {} items]", arr.len())
        }
        _ => "[json: scalar]".to_string(),
    };
    output.push(summary);
    line_count += 1;

    // Flatten and extract
    if config.flatten {
        flatten_value(&value, "", &mut output, &mut null_fields, &mut line_count, config);
    } else {
        // Simple pretty-print with limits
        let pretty = serde_json::to_string_pretty(&value).unwrap_or_default();
        for line in pretty.lines().take(config.max_lines) {
            output.push(line.to_string());
        }
    }

    // Null fields summary
    if !null_fields.is_empty() {
        output.push(format!(
            "[null_fields] {} null/empty fields removed: {}",
            null_fields.len(),
            null_fields.join(", ")
        ));
    }

    output.join("\n")
}

fn flatten_value(
    value: &Value,
    prefix: &str,
    output: &mut Vec<String>,
    null_fields: &mut Vec<String>,
    line_count: &mut usize,
    config: &JsonExtractConfig,
) {
    if *line_count >= config.max_lines {
        return;
    }

    match value {
        Value::Object(map) => {
            for (key, val) in map {
                let path = if prefix.is_empty() {
                    key.clone()
                } else {
                    format!("{}.{}", prefix, key)
                };

                match val {
                    Value::Null => {
                        if config.strip_nulls {
                            null_fields.push(key.clone());
                        } else {
                            output.push(format!("{}: null", path));
                            *line_count += 1;
                        }
                    }
                    Value::String(s) if s.is_empty() => {
                        if config.strip_nulls {
                            null_fields.push(key.clone());
                        }
                    }
                    Value::Object(_) | Value::Array(_) => {
                        flatten_value(val, &path, output, null_fields, line_count, config);
                    }
                    _ => {
                        let val_str = match val {
                            Value::String(s) => format!("\"{}\"", s),
                            _ => val.to_string(),
                        };
                        output.push(format!("{}: {}", path, val_str));
                        *line_count += 1;
                    }
                }

                if *line_count >= config.max_lines {
                    return;
                }
            }
        }
        Value::Array(arr) => {
            let show = arr.len().min(config.max_array_items);
            for (i, item) in arr.iter().take(show).enumerate() {
                let path = format!("{}[{}]", prefix, i);
                flatten_value(item, &path, output, null_fields, line_count, config);
            }
            if arr.len() > show {
                output.push(format!("... ({} more items in {})", arr.len() - show, prefix));
                *line_count += 1;
            }
        }
        _ => {
            let val_str = match value {
                Value::String(s) => format!("\"{}\"", s),
                _ => value.to_string(),
            };
            if prefix.is_empty() {
                output.push(val_str);
            } else {
                output.push(format!("{}: {}", prefix, val_str));
            }
            *line_count += 1;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn extracts_flat_object() {
        let input = r#"{"status": "ok", "count": 42, "name": "test"}"#;
        let result = extract_json(input, &JsonExtractConfig::default());
        assert!(result.contains("status: \"ok\""), "result: {}", result);
        assert!(result.contains("count: 42"), "result: {}", result);
    }

    #[test]
    fn flattens_nested() {
        let input = r#"{"data": {"user": {"name": "Alice", "age": 30}}}"#;
        let result = extract_json(input, &JsonExtractConfig::default());
        assert!(result.contains("data.user.name: \"Alice\""), "result: {}", result);
        assert!(result.contains("data.user.age: 30"), "result: {}", result);
    }

    #[test]
    fn limits_array_items() {
        let input = r#"{"items": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]}"#;
        let config = JsonExtractConfig { max_array_items: 3, ..Default::default() };
        let result = extract_json(input, &config);
        assert!(result.contains("7 more items"), "result: {}", result);
    }

    #[test]
    fn strips_null_fields() {
        let input = r#"{"name": "test", "description": null, "notes": null, "active": true}"#;
        let result = extract_json(input, &JsonExtractConfig::default());
        assert!(result.contains("[null_fields]"), "result: {}", result);
        assert!(result.contains("description"), "result: {}", result);
        assert!(result.contains("active: true"), "result: {}", result);
    }

    #[test]
    fn handles_invalid_json() {
        let input = "not json at all";
        let result = extract_json(input, &JsonExtractConfig::default());
        assert_eq!(result, "not json at all");
    }

    #[test]
    fn empty_input() {
        let result = extract_json("", &JsonExtractConfig::default());
        assert!(result.is_empty());
    }

    #[test]
    fn api_response_format() {
        let input = r#"{
            "status": "success",
            "data": {
                "items": [
                    {"id": 1, "name": "Widget", "price": 9.99},
                    {"id": 2, "name": "Gadget", "price": 19.99}
                ],
                "total": 2
            },
            "metadata": null,
            "request_id": "abc123"
        }"#;
        let result = extract_json(input, &JsonExtractConfig::default());
        assert!(result.contains("[json: object"), "result: {}", result);
        assert!(result.contains("status: \"success\""), "result: {}", result);
        assert!(result.contains("Widget"), "result: {}", result);
        assert!(result.contains("[null_fields]"), "result: {}", result);
    }
}
