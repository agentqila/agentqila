//! Greedy budget planner — demotes views to fit a token budget.
//!
//! The planner takes a [`Window`] and a token budget and returns a new
//! [`Window`] where views have been demoted as needed. Priority 0 segments
//! are never demoted. Filler segments are dropped entirely. Other segments
//! are demoted in order from Full → Extract → Header → Ref, targeting the
//! least-important (highest priority number), oldest-turn, largest segments
//! first.

use crate::segment::{AgentMode, Kind, View};
use crate::store::SegmentStore;
use crate::window::Window;
use std::cmp::Ordering;
use std::collections::BinaryHeap;

/// An entry in the demotion priority heap.
/// Higher score = should be demoted first.
struct DemotionCandidate {
    /// Index into the window's entries vec.
    index: usize,
    /// Combined demotion score (higher = demote first).
    /// Chat mode: priority + time_decay - recency
    /// Deep mode: priority - task_relevance
    demotion_score: u32,
    /// Conversation turn (for tiebreaking).
    turn: u32,
    /// Current token cost at this view level.
    tokens: u32,
    /// Current view level.
    #[allow(dead_code)]
    current_level: u8,
}

/// Compute the time decay factor for chat mode (0.0 = fresh, 1.0 = stale).
fn time_decay(age_secs: f64) -> f32 {
    if age_secs < 60.0 { 0.0 }         // < 1 min: never demote
    else if age_secs < 300.0 { 0.3 }    // < 5 min: mild
    else if age_secs < 1800.0 { 0.6 }   // < 30 min: moderate
    else if age_secs < 7200.0 { 0.8 }   // < 2 hr: strong
    else { 1.0 }                         // > 2 hr: fully stale
}

/// Compute demotion score for a segment.
/// Higher = should be demoted first.
fn compute_demotion_score(seg: &crate::segment::Segment, mode: AgentMode, now: f64) -> u32 {
    match mode {
        AgentMode::Chat => {
            // Chat: priority + time_decay factor
            let age = (now - seg.created_at).max(0.0);
            let td = time_decay(age);
            let score = seg.priority as f32 + td * 10.0;
            score as u32
        }
        AgentMode::DeepTask => {
            // Deep task: priority only, task_relevant segments get massive bonus (lower score)
            if seg.task_relevant {
                // Task-relevant content: very hard to demote
                (seg.priority as u32).saturating_sub(5)
            } else {
                // Not task-relevant: easy to demote
                seg.priority as u32 + 5
            }
        }
    }
}

impl Ord for DemotionCandidate {
    fn cmp(&self, other: &Self) -> Ordering {
        // BinaryHeap is max-heap. Higher demotion_score = demote first.
        self.demotion_score
            .cmp(&other.demotion_score)
            .then_with(|| other.turn.cmp(&self.turn))
            .then_with(|| self.tokens.cmp(&other.tokens))
    }
}

impl PartialOrd for DemotionCandidate {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl PartialEq for DemotionCandidate {
    fn eq(&self, other: &Self) -> bool {
        self.index == other.index
    }
}

impl Eq for DemotionCandidate {}

/// Demote a view one step down the hierarchy.
///
/// Consults `seg.views` to find the next available lower view.
/// Falls back to `View::Ref` if no intermediate view exists.
fn demote_view(seg: &crate::segment::Segment, current: &View) -> Option<View> {
    match current {
        View::Full => {
            // Full → Extract → Summary → Header → Ref
            seg.views
                .iter()
                .find(|v| matches!(v, View::Extract(_)))
                .cloned()
                .or_else(|| {
                    seg.views
                        .iter()
                        .find(|v| matches!(v, View::Summary(_)))
                        .cloned()
                })
                .or_else(|| {
                    seg.views
                        .iter()
                        .find(|v| matches!(v, View::Header(_)))
                        .cloned()
                })
                .or(Some(View::Ref))
        }
        View::Extract(_) => {
            // Extract → Summary → Header → Ref
            seg.views
                .iter()
                .find(|v| matches!(v, View::Summary(_)))
                .cloned()
                .or_else(|| {
                    seg.views
                        .iter()
                        .find(|v| matches!(v, View::Header(_)))
                        .cloned()
                })
                .or(Some(View::Ref))
        }
        View::Summary(_) => {
            // Summary → Header → Ref
            seg.views
                .iter()
                .find(|v| matches!(v, View::Header(_)))
                .cloned()
                .or(Some(View::Ref))
        }
        View::Header(_) => Some(View::Ref),
        View::Ref => None, // already at minimum — cannot demote further
    }
}

/// Plan a window to fit within a token budget.
///
/// Returns a new [`Window`] with views demoted as needed:
/// 1. Filler segments (`Kind::Filler`) are always dropped first.
/// 2. If still over budget, segments are demoted in priority order
///    (highest priority number first, then oldest turn, then largest tokens).
/// 3. Priority 0 segments are never demoted.
/// 4. When `budget == u32::MAX`, all views stay Full (lossless invariant).
///
/// Plan a window to fit within a token budget.
///
/// Uses mode-dependent scoring:
/// - Chat: time decay + priority (old stale content folds first)
/// - DeepTask: task relevance + priority (irrelevant content folds, findings stay)
pub fn plan(window: &Window, store: &SegmentStore, budget: u32, _query: &str) -> Window {
    plan_with_mode(window, store, budget, _query, AgentMode::Chat)
}

/// Plan with explicit agent mode.
pub fn plan_with_mode(
    window: &Window,
    store: &SegmentStore,
    budget: u32,
    _query: &str,
    mode: AgentMode,
) -> Window {
    let mut result = window.clone();

    // Step 1: Drop filler segments — they have no informational value.
    result.retain(|id, _| {
        store
            .get(*id)
            .is_none_or(|seg| seg.kind != Kind::Filler)
    });

    // Step 2: Fast path — already within budget.
    if result.total_tokens(store) <= budget {
        return result;
    }

    // Step 3: Collect demotion candidates with mode-aware scoring.
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0);

    let mut heap: BinaryHeap<DemotionCandidate> = BinaryHeap::new();
    for (i, (id, view)) in result.entries().enumerate() {
        if let Some(seg) = store.get(*id) {
            if seg.priority == 0 {
                continue; // never demote priority-0 segments
            }
            if view.level() == 0 {
                continue; // already at Ref — nothing to demote
            }
            heap.push(DemotionCandidate {
                index: i,
                demotion_score: compute_demotion_score(seg, mode, now),
                turn: seg.turn,
                tokens: view.token_cost(seg.tokens),
                current_level: view.level(),
            });
        }
    }

    // Step 4: Greedily demote until within budget or nothing left to demote.
    while result.total_tokens(store) > budget {
        let candidate = match heap.pop() {
            Some(c) => c,
            None => break, // nothing demotion-eligible remains
        };

        // We need to re-read the current view from result (it may have been
        // updated by a previous demotion of the same index).
        let (seg_id, current_view) = result
            .entries()
            .nth(candidate.index)
            .expect("index within bounds");
        let seg_id = *seg_id;
        let current_view = current_view.clone();

        let seg = match store.get(seg_id) {
            Some(s) => s,
            None => continue,
        };

        if let Some(new_view) = demote_view(seg, &current_view) {
            let new_tokens = new_view.token_cost(seg.tokens);
            let new_level = new_view.level();
            result.set_view(candidate.index, new_view);

            // Re-enqueue if this entry can be demoted further.
            if new_level > 0 {
                heap.push(DemotionCandidate {
                    index: candidate.index,
                    demotion_score: candidate.demotion_score,
                    turn: candidate.turn,
                    tokens: new_tokens,
                    current_level: new_level,
                });
            }
        }
    }

    result
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::segment::{Kind, Source, View};
    use crate::store::SegmentStore;
    use crate::views::precompute_views;
    use crate::window::Window;

    fn setup_store() -> (SegmentStore, Window) {
        let mut store = SegmentStore::new();
        let mut window = Window::new();

        // Low priority (high number = demote first), old turn, large
        let id1 = store.ingest(
            "This is a long paragraph about weather and temperature and humidity and various other irrelevant topics that nobody cares about in this context.",
            Source::Tool { name: "web".into() },
            1,
            8,
        );
        precompute_views(store.get_mut(id1).unwrap(), "cricket");
        window.add(id1, View::Full);

        // Moderate priority, recent
        let id2 = store.ingest(
            "India beat West Indies by 8 wickets.",
            Source::User,
            5,
            2,
        );
        precompute_views(store.get_mut(id2).unwrap(), "cricket");
        window.add(id2, View::Full);

        // Priority 0 — never fold
        let id3 = store.ingest(
            "You are a cricket assistant.",
            Source::System,
            0,
            0,
        );
        precompute_views(store.get_mut(id3).unwrap(), "");
        window.add(id3, View::Full);

        (store, window)
    }

    #[test]
    fn unlimited_budget_is_lossless() {
        let (store, window) = setup_store();
        let planned = plan(&window, &store, u32::MAX, "cricket");
        for (_, view) in planned.entries() {
            assert!(matches!(view, View::Full), "unlimited budget = all Full");
        }
    }

    #[test]
    fn tight_budget_demotes_low_priority() {
        let (store, window) = setup_store();
        let planned = plan(&window, &store, 30, "cricket");
        let entries: Vec<_> = planned.entries().collect();
        assert!(
            entries.iter().any(|(_, v)| !matches!(v, View::Full)),
            "tight budget should demote something"
        );
    }

    #[test]
    fn priority_zero_never_demoted() {
        let (store, window) = setup_store();
        let planned = plan(&window, &store, 1, "cricket"); // extremely tight
        for (id, view) in planned.entries() {
            let seg = store.get(*id).unwrap();
            if seg.priority == 0 {
                assert!(
                    matches!(view, View::Full),
                    "priority 0 must stay Full"
                );
            }
        }
    }

    #[test]
    fn budget_exactly_equal_no_demotion() {
        let (store, window) = setup_store();
        let total = window.total_tokens(&store);
        let planned = plan(&window, &store, total, "cricket");
        for (_, view) in planned.entries() {
            assert!(matches!(view, View::Full));
        }
    }

    #[test]
    fn filler_dropped_first() {
        let mut store = SegmentStore::new();
        let mut window = Window::new();

        let id1 = store.ingest("Important cricket facts here.", Source::User, 1, 3);
        precompute_views(store.get_mut(id1).unwrap(), "cricket");
        window.add(id1, View::Full);

        let id2 = store.ingest(
            "Sure, here's what I found:",
            Source::Assistant,
            1,
            10,
        );
        precompute_views(store.get_mut(id2).unwrap(), "");
        window.add(id2, View::Full);

        let planned = plan(&window, &store, 20, "cricket");
        let has_filler = planned.entries().any(|(id, _)| {
            store
                .get(*id)
                .is_some_and(|s| s.kind == Kind::Filler)
        });
        assert!(!has_filler, "filler should be dropped");
    }
}
