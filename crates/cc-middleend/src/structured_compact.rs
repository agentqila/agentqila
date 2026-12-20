//! Structured data compaction pass — losslessly compacts JSON, config, and tables.

use cc_hir::estimate_tokens;
use cc_mir::TokenGraph;
use cc_types::{ContentType, OptLevel};

use crate::pass::Pass;

/// Detects the output format the downstream task expects.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TargetFormat {
    /// Task explicitly requests JSON output.
    Json,
    /// Task requests tabular output or no preference specified.
    Table,
}

/// Losslessly compacts structured data (JSON arrays/objects, tables) in graph nodes.
///
/// Format-aware: if the downstream task requests JSON, compaction stays within JSON.
/// Otherwise, uses the most token-efficient representation (typically a table).
pub struct StructuredCompactPass {
    target_format: TargetFormat,
}

impl StructuredCompactPass {
    /// Create a pass that auto-detects format from a task description.
    pub fn from_task(task: Option<&str>) -> Self {
        Self {
            target_format: detect_format(task),
        }
    }

    /// Create a pass with an explicit target format.
    pub fn new(target_format: TargetFormat) -> Self {
        Self { target_format }
    }
}

impl Default for StructuredCompactPass {
    fn default() -> Self {
        Self {
            target_format: TargetFormat::Table,
        }
    }
}

impl Pass for StructuredCompactPass {
    fn name(&self) -> &str {
        "structured_compact"
    }

    fn native_level(&self) -> OptLevel {
        OptLevel::O1
    }

    fn run(&self, graph: &mut TokenGraph) {
        let ids: Vec<_> = graph.nodes().map(|n| n.id).collect();
        for id in ids {
            let (content, ctype) = match graph.get_node(id) {
                Some(n) => (n.content.clone(), n.classification.content_type),
                None => continue,
            };
            // Skip content types where structural changes could break semantics
            if matches!(
                ctype,
                ContentType::SourceCode | ContentType::WebContent | ContentType::Conversation
            ) {
                continue;
            }
            // Try JSON compaction first, then table compaction
            let compacted = compact_json(&content, self.target_format)
                .or_else(|| compact_table(&content));
            if let Some(compact) = compacted {
                let new_tokens = estimate_tokens(&compact);
                let node = graph.get_node_mut(id).unwrap();
                if new_tokens < node.token_count {
                    node.content = compact;
                    node.token_count = new_tokens;
                }
            }
        }
    }
}

/// Detect whether the task string requests a specific output format.
pub fn detect_format(task: Option<&str>) -> TargetFormat {
    let task = match task {
        Some(t) => t.to_lowercase(),
        None => return TargetFormat::Table,
    };
    if task.contains("json")
        || task.contains("as json")
        || task.contains("json output")
        || task.contains("json format")
    {
        TargetFormat::Json
    } else {
        TargetFormat::Table
    }
}

/// Compact a JSON string losslessly. Returns `None` if input is not valid JSON
/// or if compaction would not save tokens.
pub fn compact_json(input: &str, format: TargetFormat) -> Option<String> {
    let trimmed = input.trim();
    let val: serde_json::Value = serde_json::from_str(trimmed).ok()?;
    match &val {
        serde_json::Value::Array(arr) if !arr.is_empty() && arr.iter().all(|v| v.is_object()) => {
            compact_json_array(arr, format)
        }
        serde_json::Value::Object(obj) if !obj.is_empty() => compact_json_object(obj, format),
        _ => None,
    }
}

/// Compact a JSON array of objects.
fn compact_json_array(
    arr: &[serde_json::Value],
    format: TargetFormat,
) -> Option<String> {
    use serde_json::{Map, Value};
    use std::collections::BTreeSet;

    // Collect all keys in insertion order (BTreeSet for determinism)
    let mut all_keys = BTreeSet::new();
    for item in arr {
        if let Value::Object(obj) = item {
            for k in obj.keys() {
                all_keys.insert(k.clone());
            }
        }
    }
    let keys: Vec<String> = all_keys.into_iter().collect();
    if keys.is_empty() {
        return None;
    }

    // Find common values: keys where every object has the same value
    let mut common: Map<String, Value> = Map::new();
    let mut varying_keys: Vec<String> = Vec::new();
    for key in &keys {
        let first = arr[0].get(key);
        let all_same = arr.iter().all(|item| item.get(key) == first);
        match first {
            Some(v) if all_same && arr.len() > 1 => {
                common.insert(key.clone(), v.clone());
            }
            _ => varying_keys.push(key.clone()),
        }
    }

    match format {
        TargetFormat::Table => {
            let mut lines = Vec::new();
            // Emit common values
            if !common.is_empty() {
                let pairs: Vec<String> = common
                    .iter()
                    .map(|(k, v)| format!("{}={}", k, display_value(v)))
                    .collect();
                lines.push(format!("[common] {}", pairs.join(", ")));
            }
            // Emit table header for varying keys
            let cols = if varying_keys.is_empty() { &keys } else { &varying_keys };
            lines.push(cols.join(" | "));
            // Emit rows
            for item in arr {
                let vals: Vec<String> = cols
                    .iter()
                    .map(|k| display_cell(item, k))
                    .collect();
                lines.push(vals.join(" | "));
            }
            let result = lines.join("\n");
            if estimate_tokens(&result) < estimate_tokens(&serde_json::to_string_pretty(arr).unwrap_or_default()) {
                Some(result)
            } else {
                None
            }
        }
        TargetFormat::Json => {
            // Stay within JSON: factor common fields into _common
            if common.is_empty() {
                // Just minify
                let minified = serde_json::to_string(arr).ok()?;
                Some(minified)
            } else {
                let mut items = Vec::new();
                for item in arr {
                    if let Value::Object(obj) = item {
                        let mut reduced = Map::new();
                        for key in &varying_keys {
                            if let Some(v) = obj.get(key) {
                                reduced.insert(key.clone(), v.clone());
                            }
                        }
                        items.push(Value::Object(reduced));
                    }
                }
                let mut wrapper = Map::new();
                wrapper.insert("_common".to_string(), Value::Object(common));
                wrapper.insert("items".to_string(), Value::Array(items));
                let result = serde_json::to_string(&Value::Object(wrapper)).ok()?;
                Some(result)
            }
        }
    }
}

/// Compact a flat JSON object to key: value lines or minified JSON.
fn compact_json_object(
    obj: &serde_json::Map<String, serde_json::Value>,
    format: TargetFormat,
) -> Option<String> {
    match format {
        TargetFormat::Table => {
            let lines: Vec<String> = obj
                .iter()
                .map(|(k, v)| format!("{}: {}", k, display_value(v)))
                .collect();
            let result = lines.join("\n");
            Some(result)
        }
        TargetFormat::Json => {
            let result = serde_json::to_string(obj).ok()?;
            Some(result)
        }
    }
}

/// Render a JSON value as a compact display string with pipe escaping.
fn display_value(v: &serde_json::Value) -> String {
    let raw = match v {
        serde_json::Value::String(s) => s.clone(),
        serde_json::Value::Null => "null".to_string(),
        serde_json::Value::Bool(b) => b.to_string(),
        serde_json::Value::Number(n) => n.to_string(),
        // Nested structures: use minified JSON
        other => serde_json::to_string(other).unwrap_or_default(),
    };
    // Escape pipe characters so they don't break table rendering
    raw.replace('|', r"\|")
}

/// Render a value for a table cell, distinguishing missing keys from explicit null.
fn display_cell(item: &serde_json::Value, key: &str) -> String {
    match item.get(key) {
        None => "-".to_string(),             // key absent from this object
        Some(v) => display_value(v),         // present (including explicit null)
    }
}

/// Compact a markdown/CSV table by stripping alignment padding.
/// Returns `None` if input is not a table or compaction would not save tokens.
pub fn compact_table(input: &str) -> Option<String> {
    let lines: Vec<&str> = input.lines().collect();
    if lines.len() < 2 {
        return None;
    }
    // Detect markdown table: lines with | delimiters
    let is_md_table = lines.iter().all(|l| l.contains('|'));
    if !is_md_table {
        return None;
    }
    let mut output_lines = Vec::new();
    for line in &lines {
        let trimmed = line.trim();
        // Skip separator rows (|---|---|)
        if trimmed.chars().all(|c| c == '|' || c == '-' || c == ':' || c == ' ') {
            continue;
        }
        // Strip leading/trailing pipe and trim each cell
        let cells: Vec<&str> = trimmed
            .trim_matches('|')
            .split('|')
            .map(|c| c.trim())
            .collect();
        output_lines.push(cells.join(" | "));
    }
    let result = output_lines.join("\n");
    if result.len() < input.len() {
        Some(result)
    } else {
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use cc_mir::{GraphNode, GraphNodeId, TokenGraph};
    use cc_types::Classification;

    fn make_node(content: &str, content_type: ContentType) -> GraphNode {
        GraphNode {
            id: GraphNodeId(0),
            content: content.to_string(),
            token_count: estimate_tokens(content),
            priority: 0.5,
            classification: Classification {
                content_type,
                ..Default::default()
            },
            section: None,
            sources: vec![],
        }
    }

    // ── JSON array compaction ──────────────────────────────────

    #[test]
    fn compacts_json_array_of_objects_to_table() {
        let input = r#"[
  {"service": "auth", "region": "us-east-1", "timeout": 30},
  {"service": "billing", "region": "us-east-1", "timeout": 45},
  {"service": "notify", "region": "us-east-1", "timeout": 60}
]"#;
        let result = compact_json(input, TargetFormat::Table).unwrap();
        // Should produce a pipe-delimited table
        assert!(result.contains("service"), "missing header: {result}");
        assert!(result.contains("region"), "missing header: {result}");
        assert!(result.contains("timeout"), "missing header: {result}");
        assert!(result.contains("auth"), "missing value: {result}");
        assert!(result.contains("billing"), "missing value: {result}");
        assert!(result.contains("60"), "missing value: {result}");
        // Must be shorter
        assert!(
            estimate_tokens(&result) < estimate_tokens(input),
            "compacted ({}) should be fewer tokens than original ({})",
            estimate_tokens(&result),
            estimate_tokens(input)
        );
    }

    #[test]
    fn factors_common_values_from_json_array() {
        let input = r#"[
  {"service": "auth", "region": "us-east-1", "retries": 3, "tls": true},
  {"service": "billing", "region": "us-east-1", "retries": 3, "tls": true},
  {"service": "notify", "region": "us-east-1", "retries": 3, "tls": true}
]"#;
        let result = compact_json(input, TargetFormat::Table).unwrap();
        // Common values should be factored out
        assert!(
            result.contains("us-east-1"),
            "common value should appear: {result}"
        );
        // "us-east-1" should appear only once (factored), not 3 times
        let count = result.matches("us-east-1").count();
        assert_eq!(count, 1, "common value should appear once, got {count}: {result}");
    }

    #[test]
    fn preserves_all_values_in_json_array_compaction() {
        let input = r#"[
  {"name": "alice", "age": 30, "active": true},
  {"name": "bob", "age": 25, "active": false}
]"#;
        let result = compact_json(input, TargetFormat::Table).unwrap();
        for val in &["alice", "bob", "30", "25", "true", "false"] {
            assert!(result.contains(val), "missing value {val}: {result}");
        }
    }

    // ── JSON object compaction ────────────────────────────────

    #[test]
    fn compacts_flat_json_object() {
        let input = r#"{
  "host": "db.example.com",
  "port": 5432,
  "database": "myapp",
  "ssl": true
}"#;
        let result = compact_json(input, TargetFormat::Table).unwrap();
        // Should produce key: value lines
        assert!(result.contains("host"), "missing key: {result}");
        assert!(result.contains("db.example.com"), "missing value: {result}");
        assert!(result.contains("5432"), "missing value: {result}");
        assert!(
            estimate_tokens(&result) < estimate_tokens(input),
            "compacted ({}) should be fewer tokens than original ({})",
            estimate_tokens(&result),
            estimate_tokens(input)
        );
    }

    // ── Table compaction ──────────────────────────────────────

    #[test]
    fn compacts_padded_markdown_table() {
        let input = "\
| Name      | Age   | City          |
|-----------|-------|---------------|
| Alice     | 30    | New York      |
| Bob       | 25    | San Francisco |";
        let result = compact_table(input).unwrap();
        assert!(result.contains("Alice"), "missing value: {result}");
        assert!(result.contains("San Francisco"), "missing value: {result}");
        // Should be shorter (less padding)
        assert!(
            result.len() < input.len(),
            "compacted ({}) should be shorter than original ({})",
            result.len(),
            input.len()
        );
    }

    // ── Format detection ──────────────────────────────────────

    #[test]
    fn detects_json_format_from_task() {
        assert_eq!(detect_format(Some("return the data as JSON")), TargetFormat::Json);
        assert_eq!(detect_format(Some("give me JSON output")), TargetFormat::Json);
        assert_eq!(detect_format(Some("format as json")), TargetFormat::Json);
    }

    #[test]
    fn defaults_to_table_when_no_json_requested() {
        assert_eq!(detect_format(None), TargetFormat::Table);
        assert_eq!(detect_format(Some("summarize the services")), TargetFormat::Table);
        assert_eq!(detect_format(Some("list everything")), TargetFormat::Table);
    }

    // ── Format-aware JSON compaction ──────────────────────────

    #[test]
    fn keeps_json_format_when_requested() {
        let input = r#"[
  {"service": "auth", "region": "us-east-1", "timeout": 30},
  {"service": "billing", "region": "us-east-1", "timeout": 45}
]"#;
        let result = compact_json(input, TargetFormat::Json).unwrap();
        // Result must be valid JSON
        let _parsed: serde_json::Value = serde_json::from_str(&result)
            .expect("output must be valid JSON when TargetFormat::Json");
        // Must contain all values
        let text = result.to_string();
        assert!(text.contains("auth"), "missing value: {text}");
        assert!(text.contains("billing"), "missing value: {text}");
        assert!(text.contains("30"), "missing value: {text}");
        assert!(text.contains("45"), "missing value: {text}");
        // Should be shorter
        assert!(
            estimate_tokens(&result) < estimate_tokens(input),
            "compacted ({}) should be fewer tokens than original ({})",
            estimate_tokens(&result),
            estimate_tokens(input)
        );
    }

    // ── Safety: skip certain content types ────────────────────

    #[test]
    fn skips_source_code_nodes() {
        let json_in_code = r#"let data = [{"a": 1}, {"a": 2}];"#;
        let mut graph = TokenGraph::new();
        graph.add_node(make_node(json_in_code, ContentType::SourceCode));

        let pass = StructuredCompactPass::default();
        let before = graph.nodes().next().unwrap().content.clone();
        pass.run(&mut graph);
        let after = graph.nodes().next().unwrap().content.clone();

        assert_eq!(before, after, "source code should not be modified");
    }

    #[test]
    fn skips_web_content_nodes() {
        let json_content = r#"[{"a": 1}, {"a": 2}]"#;
        let mut graph = TokenGraph::new();
        graph.add_node(make_node(json_content, ContentType::WebContent));

        let pass = StructuredCompactPass::default();
        let before = graph.nodes().next().unwrap().content.clone();
        pass.run(&mut graph);
        let after = graph.nodes().next().unwrap().content.clone();

        assert_eq!(before, after, "web content should not be modified");
    }

    #[test]
    fn does_not_expand_content() {
        // A minimal JSON that can't really be compacted further
        let input = r#"{"a":1}"#;
        let mut graph = TokenGraph::new();
        graph.add_node(make_node(input, ContentType::Config));

        let pass = StructuredCompactPass::default();
        pass.run(&mut graph);

        let after = &graph.nodes().next().unwrap().content;
        assert!(
            estimate_tokens(after) <= estimate_tokens(input),
            "should never expand: before={}, after={}",
            estimate_tokens(input),
            estimate_tokens(after)
        );
    }

    // ── Pass integration ──────────────────────────────────────

    // ── Pipe escaping ──────────────────────────────────────────

    #[test]
    fn escapes_pipe_in_values() {
        let input = r#"[
  {"name": "foo|bar", "count": 1},
  {"name": "baz", "count": 2}
]"#;
        let result = compact_json(input, TargetFormat::Table).unwrap();
        // Pipe in value must be escaped so it doesn't break the table
        assert!(
            result.contains(r"foo\|bar") || result.contains("foo\\|bar"),
            "pipe in value must be escaped: {result}"
        );
        assert!(result.contains("baz"), "other values preserved: {result}");
    }

    // ── Null vs missing distinction ─────────────────────────────

    #[test]
    fn distinguishes_null_from_missing() {
        let input = r#"[
  {"name": "alice", "age": 30, "email": null},
  {"name": "bob", "age": 25}
]"#;
        let result = compact_json(input, TargetFormat::Table).unwrap();
        // Explicit null should show as "null"
        assert!(result.contains("null"), "explicit null should appear: {result}");
        // Missing key should show as "-" (distinct from null)
        assert!(result.contains("-"), "missing key should show as '-': {result}");
    }

    #[test]
    fn missing_key_uses_dash_not_null() {
        let input = r#"[
  {"a": 1, "b": 2},
  {"a": 3}
]"#;
        let result = compact_json(input, TargetFormat::Table).unwrap();
        let lines: Vec<&str> = result.lines().collect();
        // Second data row should have "-" for missing "b", not "null"
        let last_line = lines.last().unwrap();
        assert!(
            last_line.contains("-") && !last_line.contains("null"),
            "missing should be '-' not 'null': {last_line}"
        );
    }

    // ── Pass integration ──────────────────────────────────────

    #[test]
    fn compacts_json_node_in_graph() {
        let input = r#"[
  {"service": "auth", "region": "us-east-1", "timeout": 30},
  {"service": "billing", "region": "us-east-1", "timeout": 45},
  {"service": "notify", "region": "us-east-1", "timeout": 60}
]"#;
        let mut graph = TokenGraph::new();
        graph.add_node(make_node(input, ContentType::Config));

        let pass = StructuredCompactPass::default();
        pass.run(&mut graph);

        let after = &graph.nodes().next().unwrap().content;
        assert!(after.contains("auth"), "value preserved: {after}");
        assert!(after.contains("60"), "value preserved: {after}");
        assert!(
            estimate_tokens(after) < estimate_tokens(input),
            "should be smaller"
        );
    }
}
