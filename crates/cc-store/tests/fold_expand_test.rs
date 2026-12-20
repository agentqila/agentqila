//! End-to-end fold/expand integration tests.
//!
//! These tests exercise the full pipeline:
//!   ingest → precompute_views → plan → render → expand

use cc_store::planner::plan;
use cc_store::renderer::render;
use cc_store::segment::{Source, View};
use cc_store::store::SegmentStore;
use cc_store::views::precompute_views;
use cc_store::window::Window;

/// render(plan(window, u32::MAX)) must contain all original content — lossless invariant.
#[test]
fn full_pipeline_lossless_at_max_budget() {
    let mut store = SegmentStore::new();
    let mut window = Window::new();

    let contents = [
        (
            "You are a helpful assistant.",
            Source::System,
            0u32,
            0u8,
        ),
        (
            "What's the latest India cricket score?",
            Source::User,
            1,
            0,
        ),
        (
            "India beat WI by 8 wickets. Kohli 139*, Gill 102. Chased 296 in 45 overs.",
            Source::Tool {
                name: "news_search".into(),
            },
            1,
            5,
        ),
        (
            "The Wankhede Stadium was built in 1975. Capacity 33000. Weather was 30C.",
            Source::Tool {
                name: "web_fetch".into(),
            },
            1,
            8,
        ),
    ];

    for (text, source, turn, priority) in &contents {
        let id = store.ingest(text, source.clone(), *turn, *priority);
        precompute_views(store.get_mut(id).unwrap(), "cricket score");
        window.add(id, View::Full);
    }

    // Unlimited budget = all content preserved.
    let planned = plan(&window, &store, u32::MAX, "cricket score");
    let rendered = render(&planned, &store);

    for (text, _, _, _) in &contents {
        assert!(
            rendered.contains(text),
            "lossless: should contain '{text}'; rendered:\n{rendered}"
        );
    }
}

/// Under a tight budget, low-priority segments get folded while priority-0
/// segments (system prompt, last user turn) are always kept verbatim.
#[test]
fn tight_budget_folds_low_priority_keeps_system() {
    let mut store = SegmentStore::new();
    let mut window = Window::new();

    let id_sys = store.ingest("You are a helpful assistant.", Source::System, 0, 0);
    precompute_views(store.get_mut(id_sys).unwrap(), "");
    window.add(id_sys, View::Full);

    let id_user = store.ingest("cricket score?", Source::User, 1, 0);
    precompute_views(store.get_mut(id_user).unwrap(), "cricket");
    window.add(id_user, View::Full);

    let id_tool = store.ingest(
        "India beat WI by 8 wickets. Kohli 139*. Weather was 30C. Stadium capacity 33000. Tickets 500-5000.",
        Source::Tool { name: "web".into() },
        1,
        8,
    );
    precompute_views(store.get_mut(id_tool).unwrap(), "cricket score");
    window.add(id_tool, View::Full);

    let planned = plan(&window, &store, 30, "cricket score");
    let rendered = render(&planned, &store);

    // Priority-0 system prompt must survive verbatim.
    assert!(
        rendered.contains("helpful assistant"),
        "system prompt must survive: {rendered}"
    );
    // Priority-0 user question must survive verbatim.
    assert!(
        rendered.contains("cricket score"),
        "user question must survive: {rendered}"
    );
    // Tool result (priority 8) should be folded — ref marker or header present.
    assert!(
        rendered.contains("ref") || rendered.contains("web") || rendered.contains("r3"),
        "tool result should be folded: {rendered}"
    );
}

/// expand() always returns the exact original content regardless of what
/// view the segment was rendered at.
#[test]
fn expand_retrieves_folded_content() {
    let mut store = SegmentStore::new();
    let original = "Full original content that was folded into a ref marker.";
    store.ingest(original, Source::Tool { name: "test".into() }, 1, 8);

    let expanded = store.expand(1, "full").unwrap();
    assert_eq!(expanded, original);
}

/// expand() with grep mode returns only matching lines.
#[test]
fn expand_with_grep() {
    let mut store = SegmentStore::new();
    store.ingest(
        "ERROR: disk full\nINFO: retrying\nERROR: timeout\nINFO: success",
        Source::Tool { name: "logs".into() },
        1,
        5,
    );

    let errors = store.expand(1, "grep:ERROR").unwrap();
    assert!(errors.contains("disk full"), "should find disk full error");
    assert!(errors.contains("timeout"), "should find timeout error");
    assert!(!errors.contains("success"), "should not include INFO lines");
}

/// expand() with lines mode returns the specified line range (1-indexed, inclusive).
#[test]
fn expand_with_lines() {
    let mut store = SegmentStore::new();
    store.ingest(
        "line1\nline2\nline3\nline4\nline5",
        Source::User,
        1,
        5,
    );

    let slice = store.expand(1, "lines:2-3").unwrap();
    assert_eq!(slice, "line2\nline3");
}
