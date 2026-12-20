//! View precomputation for segments.

use crate::segment::{Kind, Segment, SentenceIdx, View};

/// Precompute all view levels for a segment.
///
/// Call once per new segment (results are cached by hash in the store).
/// Populates `segment.views` with Full + optional Extract + optional Header.
/// Ref is always available implicitly.
pub fn precompute_views(seg: &mut Segment, query: &str) {
    seg.views.clear();
    seg.views.push(View::Full);

    match seg.kind {
        Kind::Instruction => {
            // Never fold — only Full view
            return;
        }
        Kind::Filler => {
            // Filler gets dropped entirely; no intermediate views needed
            return;
        }
        _ => {}
    }

    // Extract view: BM25-selected sentences (only when query provided and segment is large enough)
    if seg.tokens > 15 && !query.is_empty() {
        let result = cc_middleend::select::select_relevant(&seg.raw, query, seg.tokens / 2);
        if result.selected_tokens < seg.tokens {
            let indices: Vec<SentenceIdx> = (0..result.kept_sentences).collect();
            if !indices.is_empty() {
                seg.views.push(View::Extract(indices));
            }
        }
    }

    // Header view: one-line kind-specific summary
    let header = build_header(seg);
    seg.views.push(View::Header(header));

    // Ref is always available (no storage cost — just the marker)
}

/// Build a one-line header for a segment, with kind-specific enrichment.
fn build_header(seg: &Segment) -> String {
    let kind_str = match seg.kind {
        Kind::Prose => "prose",
        Kind::Log => "log",
        Kind::Json => "json",
        Kind::Code => "code",
        Kind::Table => "table",
        Kind::Instruction => "instruction",
        Kind::Filler => "filler",
        Kind::ToolSchema => "tool",
    };

    let size = if seg.tokens >= 1000 {
        format!("{:.1}k tok", seg.tokens as f32 / 1000.0)
    } else {
        format!("{} tok", seg.tokens)
    };

    let first_line = seg.raw.lines().next().unwrap_or("").trim();
    let preview = if first_line.len() > 60 {
        format!("{}...", &first_line[..57])
    } else {
        first_line.to_string()
    };

    match seg.kind {
        Kind::Code => {
            // Extract function/class/method signatures
            let sigs: Vec<&str> = seg
                .raw
                .lines()
                .filter(|l| {
                    let t = l.trim();
                    t.starts_with("def ")
                        || t.starts_with("fn ")
                        || t.starts_with("class ")
                        || t.starts_with("function ")
                        || t.starts_with("pub fn ")
                        || t.starts_with("async fn ")
                        || t.starts_with("pub async fn ")
                })
                .take(3)
                .map(|l| l.trim())
                .collect();
            if !sigs.is_empty() {
                return format!("{kind_str}, {size}, {}", sigs.join(", "));
            }
        }
        Kind::Json => {
            // Count array items or describe object keys
            let trimmed = seg.raw.trim();
            if trimmed.starts_with('[') {
                let count = trimmed.matches('{').count();
                return format!("{kind_str}, {size}, array[{count}]");
            }
            // For objects, count top-level keys (simple heuristic)
            let key_count = trimmed.matches("\":").count();
            if key_count > 0 {
                return format!("{kind_str}, {size}, object[{key_count} keys]");
            }
        }
        Kind::Log => {
            let error_count = seg
                .raw
                .lines()
                .filter(|l| {
                    let lo = l.to_lowercase();
                    lo.contains("error") || lo.contains("fatal") || lo.contains("panic")
                })
                .count();
            return format!("{kind_str}, {size}, {error_count} errors");
        }
        Kind::Table => {
            // Count data rows (subtract header + separator lines)
            let rows = seg.raw.lines().count().saturating_sub(2);
            return format!("{kind_str}, {size}, {rows} rows");
        }
        _ => {}
    }

    format!("{kind_str}, {size}, \"{preview}\"")
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::segment::{Kind, Segment, Source, View};

    #[test]
    fn prose_gets_all_views() {
        let mut seg = Segment::new(
            "India beat West Indies by 8 wickets. Kohli scored 139. Weather was sunny. Tickets cost 500.",
            Source::User, 1, 5,
        );
        precompute_views(&mut seg, "cricket score");
        assert!(seg.views.len() >= 3, "prose should have Full, Extract, Header: {:?}", seg.views);
        assert!(seg.views.iter().any(|v| matches!(v, View::Full)));
        assert!(seg.views.iter().any(|v| matches!(v, View::Header(_))));
    }

    #[test]
    fn code_header_has_signatures() {
        let mut seg = Segment::new(
            "```python\ndef login(username, password):\n    pass\n\ndef signup(email):\n    pass\n```",
            Source::Tool { name: "code".into() }, 1, 5,
        );
        precompute_views(&mut seg, "auth");
        let header = seg.views.iter().find_map(|v| {
            if let View::Header(h) = v { Some(h.clone()) } else { None }
        }).unwrap();
        assert!(header.contains("login") || header.contains("signup"), "header: {header}");
    }

    #[test]
    fn json_header_has_schema() {
        let mut seg = Segment::new(
            r#"[{"name":"alice","age":30},{"name":"bob","age":25},{"name":"charlie","age":35}]"#,
            Source::Tool { name: "api".into() }, 1, 5,
        );
        precompute_views(&mut seg, "users");
        let header = seg.views.iter().find_map(|v| {
            if let View::Header(h) = v { Some(h.clone()) } else { None }
        }).unwrap();
        assert!(header.contains("3") || header.contains("array"), "header: {header}");
    }

    #[test]
    fn filler_has_no_extract() {
        let mut seg = Segment::new("Sure, here's what I found:", Source::Assistant, 1, 10);
        precompute_views(&mut seg, "");
        // Filler should only have Full (it gets dropped entirely, not demoted)
        assert!(seg.views.len() <= 2);
    }

    #[test]
    fn instruction_has_only_full() {
        let mut seg = Segment::new("You must always cite sources.", Source::System, 0, 0);
        seg.kind = Kind::Instruction;
        precompute_views(&mut seg, "");
        assert_eq!(seg.views.len(), 1);
        assert!(matches!(seg.views[0], View::Full));
    }
}
