//! Text rendering of a replay report.

use crate::analysis::{Certainty, Report};
use crate::model::Kind;
use crate::transcript::Session;
use std::fmt::Write;

fn label<'a>(s: &'a Session, id: &'a str) -> &'a str {
    s.agents.iter().find(|a| a.id == id).map(|a| a.label.as_str()).unwrap_or(id)
}

fn depth(s: &Session, id: &str) -> usize {
    let mut d = 0;
    let mut cur = id.to_string();
    while let Some(p) = s.agents.iter().find(|a| a.id == cur).and_then(|a| a.parent.clone()) {
        d += 1;
        cur = p;
        if d > 32 {
            break;
        }
    }
    d
}

fn rel(s: &Session, file: &str) -> String {
    let root = s.agents.iter().find(|a| a.parent.is_none()).filter(|a| !a.cwd.is_empty()).map(|a| crate::events::normalize_path(&a.cwd, ""));
    let f = file.replace('\\', "/");
    if let Some(r) = root {
        let r = r.trim_end_matches('/');
        if !r.is_empty() {
            let (fl, rl) = (f.to_lowercase(), r.to_lowercase());
            if fl.len() == f.len() && rl.len() == r.len() && fl.starts_with(&rl) && f.as_bytes().get(r.len()) == Some(&b'/') {
                return f[r.len() + 1..].to_string();
            }
        }
    }
    f
}

/// Render the human-readable replay report.
pub fn render_text(session: &Session, report: &Report, all_kinds: bool) -> String {
    let mut o = String::new();
    let _ = writeln!(o, "Session");
    for a in &session.agents {
        let _ = writeln!(o, "{}{} [{}] {}", "  ".repeat(depth(session, &a.id) + 1), a.label, a.id, a.first_time);
    }
    let _ = writeln!(o, "\nAgents");
    let mut ag: Vec<_> = report.agents.iter().collect();
    ag.sort_by(|a, b| b.cost.partial_cmp(&a.cost).unwrap_or(std::cmp::Ordering::Equal));
    let mut agent_total = 0.0;
    for a in ag {
        agent_total += a.cost;
        let _ = writeln!(
            o,
            "  {} [{}]  {}  {:.0}s  in {} / cache read {} / cache write {} / out {} tokens  ${:.4}",
            a.label,
            a.agent,
            if a.model.is_empty() { "-" } else { a.model.as_str() },
            a.duration_s,
            a.input_tokens,
            a.cache_read_tokens,
            a.cache_write_tokens,
            a.output_tokens,
            a.cost
        );
    }
    let _ = writeln!(o, "  total cost: ${:.4}", agent_total);
    let _ = writeln!(o, "\nHandoffs");
    let hs: Vec<_> = report.handoffs.iter().filter(|h| all_kinds || h.kind == Kind::Document).collect();
    if hs.is_empty() {
        let _ = writeln!(o, "  none");
    }
    for h in hs {
        let fresh = match h.fresh {
            Some(true) => "yes",
            Some(false) => "no",
            None => "?",
        };
        let _ = writeln!(
            o,
            "  {}  {} -> {}  {}  {} tokens  fresh: {}",
            h.write_time,
            label(session, &h.writer),
            label(session, &h.reader),
            rel(session, &h.file),
            h.tokens,
            fresh
        );
    }
    if report.stale.is_empty() {
        let _ = writeln!(o, "\nStale reads: none");
    } else {
        let _ = writeln!(o, "\nStale reads: {}", report.stale.len());
        for x in &report.stale {
            let c = match x.certainty {
                Certainty::Certain => "certain",
                Certainty::Likely => "likely",
            };
            let _ = writeln!(
                o,
                "  {} read {} at {}; changed by {} at {}; acted at {} ({})",
                label(session, &x.agent),
                rel(session, &x.file),
                x.read_time,
                label(session, &x.changed_by),
                x.changed_time,
                x.acted_time,
                c
            );
        }
    }
    let _ = writeln!(o, "\nCost per handoff file");
    let mut cs: Vec<_> = report.costs.iter().collect();
    cs.sort_by(|a, b| b.cost.partial_cmp(&a.cost).unwrap_or(std::cmp::Ordering::Equal));
    let mut total = 0.0;
    for c in cs {
        total += c.cost;
        let _ = writeln!(
            o,
            "  {}  readers: {}  {} tokens  ${:.4}  {}",
            rel(session, &c.file),
            c.readers,
            c.tokens,
            c.cost,
            c.note
        );
    }
    let _ = writeln!(o, "  total: ${:.4}", total);
    let st = &session.stats;
    let _ = writeln!(o, "\nStats");
    let _ = writeln!(
        o,
        "  lines: {}, bad lines: {}, agents: {}, linked by meta: {}, linked by prompt: {}, unlinked: {}, unreadable: {}, events: {}, uncertain shell writes: {}, skipped tool calls: {}",
        st.lines, st.bad_lines, st.agents, st.linked_by_meta, st.linked_by_prompt, st.unlinked, st.unreadable, report.events, report.uncertain_writes, report.skipped
    );
    o
}
