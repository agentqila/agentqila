//! Slot-Frame representation — fill known templates from structured data.
//!
//! For structured content (CSV rows, JSON objects, API responses, medical records,
//! log entries), represent data as filled frames. More compact than raw text,
//! machine-parseable, and LLM-friendly.
//!
//! Best for: CSV/Excel, JSON/API, logs, medical records, emails, bookings.

use crate::pass::Pass;
use cc_mir::TokenGraph;
use cc_types::{ContentType, OptLevel};

/// A filled frame — a template with slots filled from data.
#[derive(Debug, Clone)]
pub struct Frame {
    /// Frame type (e.g., "flight_booking", "medical_record", "error_log").
    pub frame_type: String,
    /// Filled slots: name → value.
    pub slots: Vec<(String, String)>,
}

impl Frame {
    /// Create a new frame.
    pub fn new(frame_type: &str) -> Self {
        Self {
            frame_type: frame_type.to_string(),
            slots: Vec::new(),
        }
    }

    /// Add a slot value.
    pub fn add(&mut self, name: &str, value: &str) {
        if !value.trim().is_empty() {
            self.slots.push((name.to_string(), value.to_string()));
        }
    }

    /// Render as compact notation.
    pub fn to_compact(&self) -> String {
        let slots: Vec<String> = self.slots.iter()
            .map(|(k, v)| format!("{}={}", k, v))
            .collect();
        format!("[{}] {}", self.frame_type, slots.join(" | "))
    }

    /// Render as key-value block.
    pub fn to_block(&self) -> String {
        let mut lines = vec![format!("[{}]", self.frame_type)];
        for (k, v) in &self.slots {
            lines.push(format!("  {}: {}", k, v));
        }
        lines.join("\n")
    }
}

/// A collection of frames with optional summary.
#[derive(Debug, Clone, Default)]
pub struct FrameSet {
    /// The frames.
    pub frames: Vec<Frame>,
    /// Frame type name.
    pub frame_type: String,
    /// Column/slot names.
    pub slot_names: Vec<String>,
}

impl FrameSet {
    /// Create a new frame set.
    pub fn new(frame_type: &str) -> Self {
        Self {
            frames: Vec::new(),
            frame_type: frame_type.to_string(),
            slot_names: Vec::new(),
        }
    }

    /// Add a frame.
    pub fn add(&mut self, frame: Frame) {
        self.frames.push(frame);
    }

    /// Render as compact table notation.
    pub fn to_compact(&self, max_rows: usize) -> String {
        if self.frames.is_empty() {
            return String::new();
        }

        let mut lines = Vec::new();
        lines.push(format!("[{}: {} records]", self.frame_type, self.frames.len()));

        let show = self.frames.len().min(max_rows);
        for frame in &self.frames[..show] {
            lines.push(format!("  {}", frame.to_compact()));
        }

        if self.frames.len() > max_rows {
            lines.push(format!("  ... +{} more", self.frames.len() - max_rows));
        }

        lines.join("\n")
    }
}

/// Extract frames from CSV-like data.
///
/// First row = headers (slot names), subsequent rows = frame instances.
pub fn csv_to_frames(text: &str, frame_type: &str) -> FrameSet {
    let lines: Vec<&str> = text.lines().filter(|l| !l.trim().is_empty()).collect();
    if lines.is_empty() {
        return FrameSet::new(frame_type);
    }

    let delimiter = detect_delimiter(lines[0]);
    let headers: Vec<String> = parse_row(lines[0], delimiter);

    let mut frameset = FrameSet::new(frame_type);
    frameset.slot_names = headers.clone();

    for line in &lines[1..] {
        let values = parse_row(line, delimiter);
        let mut frame = Frame::new(frame_type);
        for (i, header) in headers.iter().enumerate() {
            let value = values.get(i).map(|v| v.as_str()).unwrap_or("");
            frame.add(header, value);
        }
        frameset.add(frame);
    }

    frameset
}

/// Extract frames from JSON array: one frame per object, its fields as `(key, value)` pairs in the object's own
/// order (an ordered list, not a map: a `HashMap`'s order differs per map and per process, and so would the frame).
pub fn json_to_frames(items: &[Vec<(String, String)>], frame_type: &str) -> FrameSet {
    let mut frameset = FrameSet::new(frame_type);

    for item in items {
        let mut frame = Frame::new(frame_type);
        for (key, value) in item {
            frame.add(key, value);
        }
        frameset.add(frame);
    }

    frameset
}

/// Extract frames from key-value text (email, config, log entry).
pub fn kv_to_frame(text: &str, frame_type: &str) -> Frame {
    let mut frame = Frame::new(frame_type);

    for line in text.lines() {
        let trimmed = line.trim();
        // Key: Value patterns
        if let Some(colon_pos) = trimmed.find(':') {
            let key = trimmed[..colon_pos].trim();
            let value = trimmed[colon_pos + 1..].trim();
            if !key.is_empty() && !value.is_empty() && key.len() < 30 {
                frame.add(key, value);
            }
        }
        // Key = Value patterns
        else if let Some(eq_pos) = trimmed.find('=') {
            let key = trimmed[..eq_pos].trim();
            let value = trimmed[eq_pos + 1..].trim();
            if !key.is_empty() && !value.is_empty() && key.len() < 30 {
                frame.add(key, value);
            }
        }
    }

    frame
}

// Helpers

fn detect_delimiter(line: &str) -> char {
    let counts = [
        (',', line.matches(',').count()),
        ('\t', line.matches('\t').count()),
        ('|', line.matches('|').count()),
        (';', line.matches(';').count()),
    ];
    counts.into_iter().max_by_key(|(_, c)| *c).map(|(ch, _)| ch).unwrap_or(',')
}

fn parse_row(line: &str, delimiter: char) -> Vec<String> {
    let mut fields = Vec::new();
    let mut current = String::new();
    let mut in_quotes = false;

    for ch in line.chars() {
        if ch == '"' {
            in_quotes = !in_quotes;
        } else if ch == delimiter && !in_quotes {
            fields.push(current.trim().to_string());
            current = String::new();
        } else {
            current.push(ch);
        }
    }
    fields.push(current.trim().to_string());
    fields
}

/// SlotFrame pass — compress structured/tabular data into frame notation.
pub struct SlotFramePass;

impl Pass for SlotFramePass {
    fn name(&self) -> &str {
        "slot_frame"
    }
    fn native_level(&self) -> OptLevel {
        OptLevel::O2
    }

    fn run(&self, graph: &mut TokenGraph) {
        let ids: Vec<_> = graph.nodes().map(|n| n.id).collect();
        for id in ids {
            let (content, ctype, tokens) = match graph.get_node(id) {
                Some(n) => (n.content.clone(), n.classification.content_type, n.token_count),
                None => continue,
            };
            // Only structured/tabular data
            if !matches!(
                ctype,
                ContentType::TabularData
                    | ContentType::Config
                    | ContentType::ApiResponse
                    | ContentType::DataSchema
            ) {
                continue;
            }
            // Try CSV/TSV first
            if let Some(frames) = csv_to_frames_opt(&content) {
                let compact = frames.to_compact(50);
                let new_tokens = cc_hir::estimate_tokens(&compact);
                if new_tokens < tokens {
                    let node = graph.get_node_mut(id).unwrap();
                    node.content = compact;
                    node.token_count = new_tokens;
                }
                continue;
            }
            // Try JSON array
            if let Ok(val) = serde_json::from_str::<serde_json::Value>(content.trim()) {
                if let Some(arr) = val.as_array() {
                    let items: Vec<Vec<(String, String)>> = arr
                        .iter()
                        .filter_map(|v| {
                            v.as_object().map(|obj| {
                                obj.iter()
                                    .map(|(k, v)| {
                                        (k.clone(), match v {
                                            serde_json::Value::String(s) => s.clone(),
                                            other => other.to_string(),
                                        })
                                    })
                                    .collect()
                            })
                        })
                        .collect();
                    if !items.is_empty() {
                        let frames = json_to_frames(&items, "data");
                        let compact = frames.to_compact(50);
                        let new_tokens = cc_hir::estimate_tokens(&compact);
                        if new_tokens < tokens {
                            let node = graph.get_node_mut(id).unwrap();
                            node.content = compact;
                            node.token_count = new_tokens;
                        }
                    }
                }
            }
        }
    }
}

/// Try to parse text as CSV/TSV. Returns None if it doesn't look tabular.
fn csv_to_frames_opt(text: &str) -> Option<FrameSet> {
    let lines: Vec<&str> = text.lines().collect();
    if lines.len() < 2 {
        return None;
    }
    let first = lines[0];
    let has_delim = first.contains('\t')
        || first.contains('|')
        || first.matches(',').count() >= 2;
    if !has_delim {
        return None;
    }
    Some(csv_to_frames(text, "data"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn json_frames_keep_the_json_key_order_in_every_process() {
        // HashMap iteration order differs per map and per process; the frame must not.
        let rows: Vec<String> = (0..3)
            .map(|i| format!(r#"{{"zeta": "z{i}", "alpha": "a{i}", "mid": "m{i}", "beta": "b{i}", "omega": "o{i}", "kappa": "k{i}", "delta": "d{i}", "gamma": "g{i}"}}"#))
            .collect();
        let items: Vec<serde_json::Value> = serde_json::from_str(&format!("[{}]", rows.join(","))).unwrap();
        let expected = "  [data] alpha=a0 | beta=b0 | delta=d0 | gamma=g0 | kappa=k0 | mid=m0 | omega=o0 | zeta=z0";
        for _ in 0..8 {
            let frames = json_to_frames(&json_items(&items), "data");
            let compact = frames.to_compact(50);
            assert_eq!(compact.lines().nth(1).unwrap(), expected);
        }
    }

    fn json_items(arr: &[serde_json::Value]) -> Vec<Vec<(String, String)>> {
        arr.iter()
            .filter_map(|v| v.as_object().map(|o| o.iter().map(|(k, v)| (k.clone(), v.as_str().unwrap().to_string())).collect()))
            .collect()
    }

    #[test]
    fn csv_to_frames_basic() {
        let csv = "Name,Age,City\nAlice,30,New York\nBob,25,London";
        let frameset = csv_to_frames(csv, "person");
        assert_eq!(frameset.frames.len(), 2);
        assert_eq!(frameset.frame_type, "person");
    }

    #[test]
    fn frame_compact_rendering() {
        let mut frame = Frame::new("person");
        frame.add("name", "Alice");
        frame.add("age", "30");
        frame.add("city", "New York");
        let compact = frame.to_compact();
        assert!(compact.contains("[person]"));
        assert!(compact.contains("name=Alice"));
    }

    #[test]
    fn frameset_compact_with_limit() {
        let csv = "ID,Value\n1,a\n2,b\n3,c\n4,d\n5,e";
        let frameset = csv_to_frames(csv, "item");
        let compact = frameset.to_compact(3);
        assert!(compact.contains("+2 more"), "compact: {}", compact);
    }

    #[test]
    fn kv_to_frame_email() {
        let email = "From: john@example.com\nTo: team@company.com\nSubject: Update\nDate: 2026-09-27";
        let frame = kv_to_frame(email, "email");
        assert_eq!(frame.slots.len(), 4);
        assert!(frame.slots.iter().any(|(k, v)| k == "From" && v == "john@example.com"));
    }

    #[test]
    fn kv_to_frame_config() {
        let config = "PORT = 8080\nHOST = localhost\nDEBUG = true";
        let frame = kv_to_frame(config, "config");
        assert_eq!(frame.slots.len(), 3);
    }

    #[test]
    fn json_to_frames_basic() {
        let items = vec![
            vec![("name".to_string(), "Alice".to_string()), ("age".to_string(), "30".to_string())],
            vec![("name".to_string(), "Bob".to_string()), ("age".to_string(), "25".to_string())],
        ];
        let frameset = json_to_frames(&items, "user");
        assert_eq!(frameset.frames.len(), 2);
    }

    #[test]
    fn empty_values_skipped() {
        let mut frame = Frame::new("test");
        frame.add("filled", "value");
        frame.add("empty", "");
        frame.add("spaces", "   ");
        assert_eq!(frame.slots.len(), 1);
    }

    #[test]
    fn frame_block_rendering() {
        let mut frame = Frame::new("error");
        frame.add("status", "failed");
        frame.add("message", "connection refused");
        let block = frame.to_block();
        assert!(block.contains("[error]"));
        assert!(block.contains("status: failed"));
    }
}
