//! Window: ordered sequence of (segment_id, view) pairs.

use crate::segment::{SegmentId, View};
use crate::store::SegmentStore;

/// The rendering window — an ordered sequence of (segment_id, view).
///
/// The window represents which segments are in the current context and at
/// what detail level they are rendered. The planner demotes views in the
/// window to fit a token budget.
#[derive(Debug, Clone)]
pub struct Window {
    entries: Vec<(SegmentId, View)>,
}

impl Window {
    /// Create an empty window.
    pub fn new() -> Self {
        Self {
            entries: Vec::new(),
        }
    }

    /// Add a segment at a given view level.
    pub fn add(&mut self, id: SegmentId, view: View) {
        self.entries.push((id, view));
    }

    /// Number of entries in the window.
    pub fn len(&self) -> usize {
        self.entries.len()
    }

    /// Returns true if the window has no entries.
    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }

    /// Total token cost across all entries at their current view level.
    pub fn total_tokens(&self, store: &SegmentStore) -> u32 {
        self.entries
            .iter()
            .map(|(id, view)| {
                store
                    .get(*id)
                    .map(|seg| view.token_cost(seg.tokens))
                    .unwrap_or(0)
            })
            .sum()
    }

    /// Iterate over all (segment_id, view) entries.
    pub fn entries(&self) -> impl Iterator<Item = &(SegmentId, View)> {
        self.entries.iter()
    }

    /// Replace the view at a specific index.
    pub fn set_view(&mut self, index: usize, view: View) {
        if index < self.entries.len() {
            self.entries[index].1 = view;
        }
    }

    /// Retain only entries matching the predicate.
    pub fn retain(&mut self, f: impl Fn(&SegmentId, &View) -> bool) {
        self.entries.retain(|(id, view)| f(id, view));
    }
}

impl Default for Window {
    fn default() -> Self {
        Self::new()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::segment::{Source, View};
    use crate::store::SegmentStore;

    #[test]
    fn empty_window() {
        let store = SegmentStore::new();
        let window = Window::new();
        assert_eq!(window.total_tokens(&store), 0);
        assert_eq!(window.len(), 0);
    }

    #[test]
    fn window_tracks_entries() {
        let mut store = SegmentStore::new();
        let id = store.ingest("hello world content here", Source::User, 1, 5);
        let mut window = Window::new();
        window.add(id, View::Full);
        assert_eq!(window.len(), 1);
        assert!(window.total_tokens(&store) > 0);
    }

    #[test]
    fn window_set_view() {
        let mut store = SegmentStore::new();
        let id = store.ingest("some content", Source::User, 1, 5);
        let mut window = Window::new();
        window.add(id, View::Full);
        window.set_view(0, View::Ref);
        let (_, view) = window.entries().next().unwrap();
        assert!(matches!(view, View::Ref));
    }

    #[test]
    fn window_retain() {
        let mut store = SegmentStore::new();
        let id1 = store.ingest("first entry", Source::User, 1, 5);
        let id2 = store.ingest("second entry", Source::User, 2, 5);
        let mut window = Window::new();
        window.add(id1, View::Full);
        window.add(id2, View::Ref);
        window.retain(|_, v| matches!(v, View::Full));
        assert_eq!(window.len(), 1);
    }
}
