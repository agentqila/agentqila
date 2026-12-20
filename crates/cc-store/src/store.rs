//! Append-only content-addressed segment store.

use crate::segment::{RefId, Segment, SegmentId, Source, View};
use std::collections::HashMap;

/// Append-only segment store. Segments are never mutated or deleted.
pub struct SegmentStore {
    segments: HashMap<SegmentId, Segment>,
    refs: HashMap<RefId, SegmentId>,
    next_ref: RefId,
    /// Freeze map for prefix stability. Once a segment is frozen at a view
    /// level, it cannot be promoted (only further demoted).
    frozen: HashMap<SegmentId, View>,
}

impl SegmentStore {
    /// Create an empty store.
    pub fn new() -> Self {
        Self {
            segments: HashMap::new(),
            refs: HashMap::new(),
            next_ref: 1,
            frozen: HashMap::new(),
        }
    }

    /// Ingest content. Returns the SegmentId (reuses existing on hash match).
    ///
    /// If identical content was already ingested the existing segment is returned
    /// unchanged — the store is append-only and content-addressed.
    pub fn ingest(&mut self, content: &str, source: Source, turn: u32, priority: u8) -> SegmentId {
        let id = SegmentId::from_content(content);
        if !self.segments.contains_key(&id) {
            let mut seg = Segment::new(content, source, turn, priority);
            let ref_id = self.next_ref;
            self.next_ref += 1;
            seg.ref_id = Some(ref_id);
            self.refs.insert(ref_id, id);
            self.segments.insert(id, seg);
        }
        id
    }

    /// Get a segment by content-addressed ID.
    pub fn get(&self, id: SegmentId) -> Option<&Segment> {
        self.segments.get(&id)
    }

    /// Get a mutable segment by content-addressed ID.
    pub fn get_mut(&mut self, id: SegmentId) -> Option<&mut Segment> {
        self.segments.get_mut(&id)
    }

    /// Resolve a session-scoped ref to a segment.
    pub fn resolve_ref(&self, ref_id: RefId) -> Option<&Segment> {
        self.refs.get(&ref_id).and_then(|id| self.segments.get(id))
    }

    /// Expand a ref with a mode filter. Returns the requested content slice.
    ///
    /// Modes:
    /// - `"full"` — full original content
    /// - `"lines:N-M"` — lines N through M (1-indexed, inclusive)
    /// - `"grep:pattern"` — lines containing the pattern
    pub fn expand(&self, ref_id: RefId, mode: &str) -> Option<String> {
        let seg = self.resolve_ref(ref_id)?;
        let raw = &*seg.raw;

        if mode == "full" || mode.is_empty() {
            return Some(raw.to_string());
        }

        if let Some(range) = mode.strip_prefix("lines:") {
            let parts: Vec<&str> = range.split('-').collect();
            if parts.len() == 2 {
                let start: usize = parts[0].parse().ok()?;
                let end: usize = parts[1].parse().ok()?;
                let selected: Vec<&str> = raw
                    .lines()
                    .enumerate()
                    .filter(|(i, _)| *i + 1 >= start && *i < end)
                    .map(|(_, l)| l)
                    .collect();
                return Some(selected.join("\n"));
            }
        }

        if let Some(pattern) = mode.strip_prefix("grep:") {
            let matching: Vec<&str> = raw.lines().filter(|l| l.contains(pattern)).collect();
            return Some(matching.join("\n"));
        }

        // Unknown mode — return full
        Some(raw.to_string())
    }

    /// Number of unique segments in the store.
    pub fn segment_count(&self) -> usize {
        self.segments.len()
    }

    /// Iterate over all segments.
    pub fn segments(&self) -> impl Iterator<Item = &Segment> {
        self.segments.values()
    }

    /// Freeze a segment at a view level for prefix stability.
    ///
    /// Once frozen at a level, the segment cannot be promoted to a higher
    /// detail level in future renders (it can only be further demoted).
    /// Calling freeze with a higher-level view on an already-frozen segment
    /// has no effect.
    pub fn freeze(&mut self, id: SegmentId, view: View) {
        let existing = self.frozen.get(&id);
        match existing {
            Some(existing_view) if existing_view.level() <= view.level() => {
                // Already frozen at the same or a lower level — do not promote.
            }
            _ => {
                self.frozen.insert(id, view);
            }
        }
    }

    /// Check if a segment has a frozen view.
    pub fn is_frozen(&self, id: SegmentId) -> bool {
        self.frozen.contains_key(&id)
    }

    /// Return the frozen view for a segment, if one exists.
    pub fn frozen_view(&self, id: SegmentId) -> Option<&View> {
        self.frozen.get(&id)
    }
}

impl Default for SegmentStore {
    fn default() -> Self {
        Self::new()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::segment::Source;

    #[test]
    fn ingest_returns_segment_id() {
        let mut store = SegmentStore::new();
        let id = store.ingest("hello world", Source::User, 1, 5);
        assert!(store.get(id).is_some());
    }

    #[test]
    fn ingest_deduplicates_same_content() {
        let mut store = SegmentStore::new();
        let id1 = store.ingest("same content", Source::User, 1, 5);
        let id2 = store.ingest("same content", Source::Tool { name: "web".into() }, 2, 3);
        assert_eq!(id1, id2, "same content = same segment");
        assert_eq!(store.segment_count(), 1);
    }

    #[test]
    fn ingest_assigns_ref_ids() {
        let mut store = SegmentStore::new();
        store.ingest("first", Source::User, 1, 5);
        store.ingest("second", Source::User, 2, 5);
        let seg1 = store
            .get(crate::segment::SegmentId::from_content("first"))
            .unwrap();
        let seg2 = store
            .get(crate::segment::SegmentId::from_content("second"))
            .unwrap();
        assert_eq!(seg1.ref_id, Some(1));
        assert_eq!(seg2.ref_id, Some(2));
    }

    #[test]
    fn resolve_ref() {
        let mut store = SegmentStore::new();
        store.ingest("content here", Source::User, 1, 5);
        let seg = store.resolve_ref(1).unwrap();
        assert_eq!(&*seg.raw, "content here");
    }

    #[test]
    fn resolve_missing_ref() {
        let store = SegmentStore::new();
        assert!(store.resolve_ref(999).is_none());
    }

    #[test]
    fn expand_full() {
        let mut store = SegmentStore::new();
        store.ingest("hello world", Source::User, 1, 5);
        let text = store.expand(1, "full").unwrap();
        assert_eq!(text, "hello world");
    }

    #[test]
    fn expand_lines() {
        let mut store = SegmentStore::new();
        store.ingest("line1\nline2\nline3\nline4\nline5", Source::User, 1, 5);
        let text = store.expand(1, "lines:2-4").unwrap();
        assert_eq!(text, "line2\nline3\nline4");
    }

    #[test]
    fn expand_grep() {
        let mut store = SegmentStore::new();
        store.ingest("apple\nbanana\napricot\ncherry", Source::User, 1, 5);
        let text = store.expand(1, "grep:ap").unwrap();
        assert!(text.contains("apple"));
        assert!(text.contains("apricot"));
        assert!(!text.contains("banana"));
    }

    #[test]
    fn ingest_empty_content() {
        let mut store = SegmentStore::new();
        let id = store.ingest("", Source::User, 1, 5);
        let seg = store.get(id).unwrap();
        assert_eq!(seg.tokens, 0);
    }

    #[test]
    fn freeze_and_check() {
        let mut store = SegmentStore::new();
        let id = store.ingest("content", Source::User, 1, 5);
        assert!(!store.is_frozen(id));
        store.freeze(id, View::Header("test".into()));
        assert!(store.is_frozen(id));
        assert!(matches!(store.frozen_view(id), Some(View::Header(_))));
    }

    #[test]
    fn frozen_view_not_promoted() {
        let mut store = SegmentStore::new();
        let id = store.ingest("content", Source::User, 1, 5);
        store.freeze(id, View::Ref);
        // Attempting to freeze at a higher level should not promote
        store.freeze(id, View::Full);
        assert!(
            matches!(store.frozen_view(id), Some(View::Ref)),
            "frozen view should not be promoted"
        );
    }
}
