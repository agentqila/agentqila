//! Log collapse pass — collapses repetitive log lines into grouped summaries.

use cc_hir::estimate_tokens;
use cc_mir::TokenGraph;
use cc_types::OptLevel;
use regex::Regex;
use std::collections::HashMap;
use std::sync::LazyLock;

use crate::pass::Pass;

static TIMESTAMP_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}|\d{2}:\d{2}:\d{2}(?:\.\d+)?").unwrap()
});

static LOG_LEVEL_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\[(INFO|WARN(?:ING)?|ERROR|DEBUG|TRACE|FATAL|CRITICAL)\]|\b(ERROR|WARN(?:ING)?|INFO|DEBUG|TRACE|FATAL|CRITICAL)\b").unwrap()
});

static UUID_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}").unwrap()
});

static HEX_ID_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"\b[0-9a-fA-F]{8,}\b").unwrap()
});

static NUMBER_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"\b\d{4,}\b").unwrap()
});

/// Collapses repetitive log lines into grouped summaries with occurrence counts.
pub struct LogCollapsePass;

impl Pass for LogCollapsePass {
    fn name(&self) -> &str {
        "log_collapse"
    }

    fn native_level(&self) -> OptLevel {
        OptLevel::O2
    }

    fn run(&self, graph: &mut TokenGraph) {
        let ids: Vec<_> = graph.nodes().map(|n| n.id).collect();
        for id in ids {
            let content = match graph.get_node(id) {
                Some(n) => n.content.clone(),
                None => continue,
            };
            if !looks_like_logs(&content) {
                continue;
            }
            if let Some(collapsed) = collapse_logs(&content) {
                let new_tokens = estimate_tokens(&collapsed);
                let node = graph.get_node_mut(id).unwrap();
                if new_tokens < node.token_count {
                    node.content = collapsed;
                    node.token_count = new_tokens;
                }
            }
        }
    }
}

/// Check if content looks like log output.
/// Returns true if >50% of non-empty lines match timestamp patterns or contain log-level markers.
fn looks_like_logs(content: &str) -> bool {
    let lines: Vec<&str> = content.lines().filter(|l| !l.trim().is_empty()).collect();
    if lines.len() < 3 {
        return false;
    }
    let log_lines = lines
        .iter()
        .filter(|l| TIMESTAMP_RE.is_match(l) || LOG_LEVEL_RE.is_match(l))
        .count();
    (log_lines as f64 / lines.len() as f64) > 0.5
}

/// Normalize a log line for grouping: replace timestamps, UUIDs, large numbers.
fn normalize_line(line: &str) -> String {
    let mut result = TIMESTAMP_RE.replace_all(line, "<TS>").to_string();
    result = UUID_RE.replace_all(&result, "<ID>").to_string();
    result = HEX_ID_RE.replace_all(&result, "<ID>").to_string();
    result = NUMBER_RE.replace_all(&result, "<N>").to_string();
    result
}

/// Returns true if the line contains an ERROR, WARN, FATAL, or CRITICAL level marker.
fn is_important_line(line: &str) -> bool {
    let upper = line.to_uppercase();
    upper.contains("ERROR")
        || upper.contains("WARN")
        || upper.contains("FATAL")
        || upper.contains("CRITICAL")
        || upper.contains("PANIC")
}

/// Collapse repetitive log lines into a compact summary.
///
/// 1. Normalize each line (replace timestamps, UUIDs, numbers).
/// 2. Group by normalized form.
/// 3. For groups with >1 occurrence: keep one example + count.
/// 4. Preserve ERROR/WARN lines always.
/// 5. Output: unique lines + `[... N similar lines]` summaries.
fn collapse_logs(content: &str) -> Option<String> {
    let lines: Vec<&str> = content.lines().collect();
    if lines.len() < 4 {
        return None;
    }

    // Group lines by normalized form, preserving order of first occurrence.
    let mut groups: Vec<(String, Vec<&str>)> = Vec::new();
    let mut group_index: HashMap<String, usize> = HashMap::new();

    for line in &lines {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let normalized = normalize_line(trimmed);
        if let Some(&idx) = group_index.get(&normalized) {
            groups[idx].1.push(trimmed);
        } else {
            let idx = groups.len();
            group_index.insert(normalized.clone(), idx);
            groups.push((normalized, vec![trimmed]));
        }
    }

    let mut output = Vec::new();

    for (_normalized, members) in &groups {
        let representative = members[0];
        if is_important_line(representative) {
            // Always preserve every important line individually
            for &line in members {
                output.push(line.to_string());
            }
        } else if members.len() == 1 {
            output.push(representative.to_string());
        } else {
            // Collapsed group: keep first example + count
            output.push(representative.to_string());
            output.push(format!("[... {} similar lines]", members.len() - 1));
        }
    }

    let result = output.join("\n");
    // Only return if we actually reduced content
    if result.len() < content.len() {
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

    fn make_node(content: &str) -> GraphNode {
        GraphNode {
            id: GraphNodeId(0),
            content: content.to_string(),
            token_count: estimate_tokens(content),
            priority: 0.5,
            classification: Classification::default(),
            section: None,
            sources: vec![],
        }
    }

    #[test]
    fn collapses_repetitive_log_lines() {
        let input = (0..20)
            .map(|i| format!("2026-09-30T10:00:{:02} INFO health_check OK", i))
            .collect::<Vec<_>>()
            .join("\n");
        let mut graph = TokenGraph::new();
        graph.add_node(make_node(&input));

        let pass = LogCollapsePass;
        let before_tokens = graph.total_tokens();
        pass.run(&mut graph);
        let after_tokens = graph.total_tokens();

        assert!(
            after_tokens < before_tokens,
            "should reduce tokens: before={}, after={}",
            before_tokens,
            after_tokens
        );
        let content = &graph.nodes().next().unwrap().content;
        assert!(
            content.contains("similar lines"),
            "should have collapse marker: {}",
            content
        );
    }

    #[test]
    fn preserves_error_lines() {
        let mut lines = Vec::new();
        for i in 0..10 {
            lines.push(format!("2026-09-30T10:00:{:02} INFO ok", i));
        }
        lines.push("2026-09-30T10:00:10 ERROR database connection failed".to_string());
        lines.push("2026-09-30T10:00:11 WARN high latency detected".to_string());
        let input = lines.join("\n");

        let collapsed = collapse_logs(&input).unwrap();
        assert!(
            collapsed.contains("ERROR database connection failed"),
            "should preserve error: {}",
            collapsed
        );
        assert!(
            collapsed.contains("WARN high latency"),
            "should preserve warning: {}",
            collapsed
        );
    }

    #[test]
    fn detects_log_content() {
        let logs = "2026-09-30T10:00:00 INFO start\n\
                    2026-09-30T10:00:01 INFO request\n\
                    2026-09-30T10:00:02 ERROR fail\n\
                    2026-09-30T10:00:03 INFO done\n";
        assert!(looks_like_logs(logs));
    }

    #[test]
    fn rejects_non_log_content() {
        let prose = "This is a paragraph of text.\n\
                     It does not contain timestamps.\n\
                     Nor does it have log levels.\n";
        assert!(!looks_like_logs(prose));
    }

    #[test]
    fn no_collapse_when_too_few_lines() {
        let input = "2026-09-30T10:00:00 INFO start\n2026-09-30T10:00:01 INFO done\n";
        assert!(collapse_logs(input).is_none());
    }

    #[test]
    fn normalizes_uuids_and_timestamps() {
        let line = "2026-09-30T10:00:00 INFO request_id=a1b2c3d4-e5f6-7890-abcd-ef1234567890 handled";
        let normalized = normalize_line(line);
        assert!(normalized.contains("<TS>"), "timestamp not normalized: {}", normalized);
        assert!(normalized.contains("<ID>"), "UUID not normalized: {}", normalized);
    }
}
