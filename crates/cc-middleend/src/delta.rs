//! Delta encoding — only send what changed since last turn.
//!
//! Tracks content across turns via hash fingerprints. On subsequent calls,
//! emits only new/changed/removed content. First call emits everything.
//!
//! Savings: 90%+ after turn 1 for conversations with stable system prompts.

use cc_mir::TokenGraph;
use std::collections::{HashMap, HashSet};
use std::hash::{Hash, Hasher};
use std::collections::hash_map::DefaultHasher;

/// A delta between two states of the context.
#[derive(Debug, Clone, Default)]
pub struct ContentDelta {
    /// New content not seen before.
    pub added: Vec<String>,
    /// Content that was present before but changed.
    pub modified: Vec<(String, String)>, // (old, new)
    /// Content that was removed.
    pub removed: Vec<String>,
    /// Content unchanged (can be referenced by hash).
    pub unchanged_count: usize,
    /// Total content hashes in the current state.
    pub current_hashes: HashSet<u64>,
}

impl ContentDelta {
    /// Whether anything changed.
    pub fn has_changes(&self) -> bool {
        !self.added.is_empty() || !self.modified.is_empty() || !self.removed.is_empty()
    }

    /// Render the delta as compact context for the LLM.
    pub fn to_compact(&self) -> String {
        let mut parts = Vec::new();

        if !self.added.is_empty() {
            parts.push(format!("[new content ({} items)]", self.added.len()));
            for item in &self.added {
                parts.push(item.clone());
            }
        }

        if !self.modified.is_empty() {
            parts.push(format!("[updated ({} items)]", self.modified.len()));
            for (old, new) in &self.modified {
                parts.push(format!("  was: {}", truncate(old, 80)));
                parts.push(format!("  now: {}", new));
            }
        }

        if !self.removed.is_empty() {
            parts.push(format!("[removed ({} items)]", self.removed.len()));
            for item in &self.removed {
                parts.push(format!("  - {}", truncate(item, 80)));
            }
        }

        if self.unchanged_count > 0 {
            parts.push(format!("[unchanged: {} items from prior context]", self.unchanged_count));
        }

        parts.join("\n")
    }
}

/// Tracks content state across turns for delta computation.
#[derive(Debug, Clone, Default)]
pub struct DeltaTracker {
    /// Hash → content for the previous state.
    previous: HashMap<u64, String>,
}

impl DeltaTracker {
    /// Create a new tracker.
    pub fn new() -> Self {
        Self::default()
    }

    /// Compute the delta between the previous state and the current content.
    /// Updates the tracker's state to the current content.
    pub fn compute_delta(&mut self, current_items: &[String]) -> ContentDelta {
        let mut delta = ContentDelta::default();
        let mut current_map: HashMap<u64, String> = HashMap::new();

        // Hash current items
        for item in current_items {
            let hash = hash_content(item);
            current_map.insert(hash, item.clone());
            delta.current_hashes.insert(hash);
        }

        // Find added (in current but not previous)
        for (hash, content) in &current_map {
            if !self.previous.contains_key(hash) {
                delta.added.push(content.clone());
            } else {
                delta.unchanged_count += 1;
            }
        }

        // Find removed (in previous but not current)
        for (hash, content) in &self.previous {
            if !current_map.contains_key(hash) {
                delta.removed.push(content.clone());
            }
        }

        // Update state
        self.previous = current_map;

        delta
    }

    /// Reset the tracker (next call will emit everything).
    pub fn reset(&mut self) {
        self.previous.clear();
    }

    /// Number of items in the previous state.
    pub fn previous_count(&self) -> usize {
        self.previous.len()
    }
}

/// Compute delta on a token graph — compare node contents between calls.
pub fn compute_graph_delta(
    graph: &TokenGraph,
    previous_hashes: &HashSet<u64>,
) -> (ContentDelta, HashSet<u64>) {
    let mut delta = ContentDelta::default();
    let mut current_hashes = HashSet::new();

    for node in graph.nodes() {
        if node.content.trim().is_empty() {
            continue;
        }
        let hash = hash_content(&node.content);
        current_hashes.insert(hash);

        if previous_hashes.contains(&hash) {
            delta.unchanged_count += 1;
        } else {
            delta.added.push(node.content.clone());
        }
    }

    for hash in previous_hashes {
        if !current_hashes.contains(hash) {
            delta.removed.push(format!("[removed content hash: {}]", hash));
        }
    }

    delta.current_hashes = current_hashes.clone();
    (delta, current_hashes)
}

fn hash_content(content: &str) -> u64 {
    let mut hasher = DefaultHasher::new();
    // Normalize whitespace for stable hashing
    let normalized: String = content.split_whitespace().collect::<Vec<_>>().join(" ");
    normalized.hash(&mut hasher);
    hasher.finish()
}

fn truncate(s: &str, max: usize) -> &str {
    if s.len() <= max {
        return s;
    }
    let mut idx = max;
    while idx > 0 && !s.is_char_boundary(idx) {
        idx -= 1;
    }
    &s[..idx]
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn first_call_returns_all_as_added() {
        let mut tracker = DeltaTracker::new();
        let items = vec!["hello".to_string(), "world".to_string()];
        let delta = tracker.compute_delta(&items);
        assert_eq!(delta.added.len(), 2);
        assert!(delta.removed.is_empty());
        assert_eq!(delta.unchanged_count, 0);
    }

    #[test]
    fn unchanged_content_not_re_added() {
        let mut tracker = DeltaTracker::new();
        let items = vec!["hello".to_string(), "world".to_string()];
        tracker.compute_delta(&items);

        let delta2 = tracker.compute_delta(&items);
        assert!(delta2.added.is_empty(), "nothing new");
        assert!(delta2.removed.is_empty());
        assert_eq!(delta2.unchanged_count, 2);
    }

    #[test]
    fn detects_new_content() {
        let mut tracker = DeltaTracker::new();
        tracker.compute_delta(&["hello".to_string()]);

        let delta = tracker.compute_delta(&["hello".to_string(), "new stuff".to_string()]);
        assert_eq!(delta.added.len(), 1);
        assert_eq!(delta.added[0], "new stuff");
        assert_eq!(delta.unchanged_count, 1);
    }

    #[test]
    fn detects_removed_content() {
        let mut tracker = DeltaTracker::new();
        tracker.compute_delta(&["hello".to_string(), "world".to_string()]);

        let delta = tracker.compute_delta(&["hello".to_string()]);
        assert_eq!(delta.removed.len(), 1);
        assert_eq!(delta.unchanged_count, 1);
    }

    #[test]
    fn compact_output() {
        let mut tracker = DeltaTracker::new();
        tracker.compute_delta(&["old fact".to_string()]);

        let delta = tracker.compute_delta(&["old fact".to_string(), "new fact".to_string()]);
        let compact = delta.to_compact();
        assert!(compact.contains("[new content"));
        assert!(compact.contains("new fact"));
        assert!(compact.contains("[unchanged: 1"));
    }

    #[test]
    fn whitespace_normalization() {
        let mut tracker = DeltaTracker::new();
        tracker.compute_delta(&["hello   world".to_string()]);

        let delta = tracker.compute_delta(&["hello world".to_string()]);
        assert_eq!(delta.unchanged_count, 1, "whitespace difference should be normalized");
        assert!(delta.added.is_empty());
    }

    #[test]
    fn reset_clears_state() {
        let mut tracker = DeltaTracker::new();
        tracker.compute_delta(&["hello".to_string()]);
        tracker.reset();

        let delta = tracker.compute_delta(&["hello".to_string()]);
        assert_eq!(delta.added.len(), 1, "after reset, everything is new");
    }
}
