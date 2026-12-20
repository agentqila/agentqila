//! Renderer: turns a [`Window`] into a text string with ref markers.
//!
//! Full-view segments emit their raw content verbatim. Extract/Header/Ref
//! views emit compact markers. A folded-index block is appended when any
//! segments are folded, listing all ref IDs so the model can call `expand`.

use crate::segment::{Source, View};
use crate::store::SegmentStore;
use crate::window::Window;

/// Render a [`Window`] to a text string.
///
/// - `View::Full` — emits the raw content verbatim.
/// - `View::Extract(indices)` — emits selected lines (sentence indices mapped
///   to lines for simplicity; falls back to Full if selection is empty).
/// - `View::Header(h)` — emits `[rN | source | header]`.
/// - `View::Ref` — emits `[ref rN | source | N tok]`.
///
/// After all content, if any entries were folded (Header or Ref), appends:
/// `[folded: r1 ..., r2 ... — use expand(ref) to retrieve]`
pub fn render(window: &Window, store: &SegmentStore) -> String {
    let mut parts: Vec<String> = Vec::new();
    let mut folded_refs: Vec<(u32, String)> = Vec::new();

    for (id, view) in window.entries() {
        let seg = match store.get(*id) {
            Some(s) => s,
            None => continue,
        };
        let ref_id = seg.ref_id.unwrap_or(0);

        let source_label = format_source(&seg.source);

        match view {
            View::Full => {
                parts.push(seg.raw.to_string());
            }
            View::Extract(indices) => {
                // Map sentence indices to lines (1:1 approximation).
                let lines: Vec<&str> = seg.raw.lines().collect();
                let selected: Vec<&str> = indices
                    .iter()
                    .filter_map(|&i| lines.get(i as usize).copied())
                    .collect();
                if selected.is_empty() {
                    // Fallback: emit full content if indices map to nothing.
                    parts.push(seg.raw.to_string());
                } else {
                    parts.push(selected.join("\n"));
                }
            }
            View::Summary(summary) => {
                // Model-generated summary — emit with a [summary] tag
                parts.push(format!("[summary r{ref_id} | {source_label}]\n{summary}"));
            }
            View::Header(header) => {
                let marker = format!("[r{ref_id} | {source_label} | {header}]");
                parts.push(marker);
                folded_refs.push((ref_id, header.clone()));
            }
            View::Ref => {
                let size = format_size(seg.tokens);
                let marker = format!("[ref r{ref_id} | {source_label} | {size}]");
                parts.push(marker);
                folded_refs.push((ref_id, size));
            }
        }
    }

    // Append folded index block when any content is folded.
    if !folded_refs.is_empty() {
        let items: Vec<String> = folded_refs
            .iter()
            .map(|(id, desc)| format!("r{id} {desc}"))
            .collect();
        parts.push(format!(
            "\n[folded: {} — use expand(ref) to retrieve]",
            items.join(", ")
        ));
    }

    parts.join("\n")
}

/// Format a `Source` into a short label string.
fn format_source(source: &Source) -> String {
    match source {
        Source::System => "system".to_string(),
        Source::User => "user".to_string(),
        Source::Assistant => "assistant".to_string(),
        Source::Tool { name } => format!("tool:{name}"),
        Source::Retrieved { url } => url.as_deref().unwrap_or("retrieved").to_string(),
    }
}

/// Format a token count into a human-readable size string.
fn format_size(tokens: u32) -> String {
    if tokens >= 1000 {
        format!("{:.1}k tok", tokens as f32 / 1000.0)
    } else {
        format!("{tokens} tok")
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::planner::plan;
    use crate::segment::{Source, View};
    use crate::store::SegmentStore;
    use crate::views::precompute_views;
    use crate::window::Window;

    #[test]
    fn render_full_view() {
        let mut store = SegmentStore::new();
        let id = store.ingest("Hello, world!", Source::User, 1, 5);
        let mut window = Window::new();
        window.add(id, View::Full);
        let text = render(&window, &store);
        assert_eq!(text.trim(), "Hello, world!");
    }

    #[test]
    fn render_ref_view_has_marker() {
        let mut store = SegmentStore::new();
        let id = store.ingest(
            "Some long content here.",
            Source::Tool {
                name: "web_fetch".into(),
            },
            1,
            5,
        );
        let mut window = Window::new();
        window.add(id, View::Ref);
        let text = render(&window, &store);
        assert!(text.contains("ref"), "should contain ref marker: {text}");
        assert!(text.contains("r1"), "should contain ref id: {text}");
    }

    #[test]
    fn render_header_view() {
        let mut store = SegmentStore::new();
        let id = store.ingest("India beat West Indies.", Source::User, 1, 5);
        precompute_views(store.get_mut(id).unwrap(), "cricket");
        let header = store
            .get(id)
            .unwrap()
            .views
            .iter()
            .find_map(|v| {
                if let View::Header(h) = v {
                    Some(h.clone())
                } else {
                    None
                }
            })
            .unwrap();
        let mut window = Window::new();
        window.add(id, View::Header(header));
        let text = render(&window, &store);
        assert!(
            text.contains("prose") || text.contains("India"),
            "header should render: {text}"
        );
    }

    #[test]
    fn unlimited_budget_render_equals_original() {
        let mut store = SegmentStore::new();
        let mut window = Window::new();

        let texts = ["First segment.", "Second segment.", "Third segment."];
        for (i, t) in texts.iter().enumerate() {
            let id = store.ingest(t, Source::User, i as u32, 5);
            precompute_views(store.get_mut(id).unwrap(), "");
            window.add(id, View::Full);
        }

        let planned = plan(&window, &store, u32::MAX, "");
        let rendered = render(&planned, &store);
        for t in &texts {
            assert!(
                rendered.contains(t),
                "lossless render should contain '{t}': {rendered}"
            );
        }
    }

    #[test]
    fn every_ref_resolves() {
        let mut store = SegmentStore::new();
        let mut window = Window::new();

        let id = store.ingest(
            "Content that will be folded.",
            Source::Tool { name: "test".into() },
            1,
            8,
        );
        precompute_views(store.get_mut(id).unwrap(), "");
        window.add(id, View::Ref);

        let text = render(&window, &store);
        // Extract ref ids from markers like "r1" appearing in tokens.
        for part in text.split_whitespace() {
            let stripped = part.trim_end_matches(|c: char| !c.is_ascii_alphanumeric());
            if stripped.starts_with('r') && stripped[1..].chars().all(|c| c.is_ascii_digit()) && stripped.len() > 1 {
                let ref_id: u32 = stripped[1..].parse().unwrap();
                let expanded = store.expand(ref_id, "full");
                assert!(expanded.is_some(), "ref {stripped} must resolve");
                assert_eq!(
                    expanded.unwrap(),
                    "Content that will be folded."
                );
            }
        }
    }

    #[test]
    fn render_includes_folded_index() {
        let mut store = SegmentStore::new();
        let mut window = Window::new();

        let id = store.ingest(
            "Folded content here.",
            Source::Tool { name: "web".into() },
            1,
            8,
        );
        precompute_views(store.get_mut(id).unwrap(), "");
        window.add(id, View::Ref);

        let id2 = store.ingest("Current question.", Source::User, 5, 0);
        window.add(id2, View::Full);

        let text = render(&window, &store);
        assert!(
            text.contains("expand"),
            "should mention expand: {text}"
        );
    }
}
