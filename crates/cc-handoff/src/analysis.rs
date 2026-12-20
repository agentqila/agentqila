//! Handoffs, stale reads and cost per handoff.

use crate::events::extract_events;
use crate::model::{FileEvent, Kind, Op};
use crate::transcript::Session;
use serde::Serialize;
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

/// Token prices in dollars per million tokens.
#[derive(Debug, Clone, Copy, PartialEq, Serialize)]
pub struct Prices {
    /// Fresh input price.
    pub input: f64,
    /// 5-minute cache write price (1.25x input).
    pub cache_write: f64,
    /// 1-hour cache write price (2x input).
    pub cache_write_1h: f64,
    /// Cache read price.
    pub cache_read: f64,
    /// Output price.
    pub output: f64,
}

impl Prices {
    /// Anthropic prices from input, cache read and output rates; cache writes
    /// are 1.25x input (5-minute) and 2x input (1-hour).
    pub fn anthropic(input: f64, cache_read: f64, output: f64) -> Self {
        Prices { input, cache_write: input * 1.25, cache_write_1h: input * 2.0, cache_read, output }
    }

    /// Anthropic Opus-class prices.
    pub fn anthropic_opus() -> Self {
        Prices::anthropic(4.0, 0.20, 20.0)
    }
}

/// Prices for a model, from THE price table (`cc_rules::cost::BUNDLED_PRICES`, the same one every cost gate and
/// `cost_tracker.MODEL_PRICING` read): the table's own lookup (exact name, then the fuzzy match), else the family's
/// alias row (`fable`, `sonnet`, `haiku`), else the Opus alias. A row without a listed write price uses 1.25x input
/// (5-minute) and every row 2x input for 1-hour writes.
pub fn model_prices(model: &str) -> Prices {
    static TABLE: std::sync::LazyLock<cc_rules::cost::Prices> =
        std::sync::LazyLock::new(|| cc_rules::cost::Prices::from_json(cc_rules::cost::BUNDLED_PRICES).unwrap_or_default());
    let m = model.to_lowercase();
    let alias = |name: &str| TABLE.lookup(name).map(|(p, _)| p);
    let row = TABLE.lookup(&m).map(|(p, _)| p).or_else(|| {
        if m.contains("fable") {
            alias("claude-fable")
        } else if m.contains("sonnet") {
            alias("claude-sonnet")
        } else if m.contains("haiku") {
            alias("claude-haiku")
        } else {
            None
        }
    });
    match row.or_else(|| alias("claude-opus")) {
        Some(p) => Prices {
            input: p.input,
            cache_write: p.cache_write.unwrap_or(p.input * 1.25),
            cache_write_1h: p.input * 2.0,
            cache_read: p.cached_input,
            output: p.output,
        },
        None => Prices::anthropic_opus(),
    }
}

/// A file passed from one agent to another.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Handoff {
    /// Agent that wrote the file.
    pub writer: String,
    /// Agent that read it.
    pub reader: String,
    /// File path.
    pub file: String,
    /// File kind.
    pub kind: Kind,
    /// Time of the write.
    pub write_time: String,
    /// Time of the read.
    pub read_time: String,
    /// Tokens loaded by the read.
    pub tokens: u32,
    /// Whether the read hash matches the write hash, when known.
    pub fresh: Option<bool>,
}

/// How sure a stale finding is.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Certainty {
    /// Hashes prove the versions differ.
    Certain,
    /// Probably stale, not proven.
    Likely,
}

/// An agent acted on a file after someone else changed it, without re-reading.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct StaleRead {
    /// Agent holding the stale copy.
    pub agent: String,
    /// File path.
    pub file: String,
    /// Time of the stale read.
    pub read_time: String,
    /// Agent that changed the file.
    pub changed_by: String,
    /// Time of the change.
    pub changed_time: String,
    /// Time the stale agent wrote the file.
    pub acted_time: String,
    /// Certainty of the finding.
    pub certainty: Certainty,
}

/// Cost summary of one handed-off file.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct HandoffCost {
    /// File path.
    pub file: String,
    /// Distinct readers.
    pub readers: u32,
    /// Total tokens loaded across readers.
    pub tokens: u32,
    /// Dollar cost.
    pub cost: f64,
    /// Human-readable note.
    pub note: String,
}

/// Full analysis result.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Report {
    /// Handoffs found.
    pub handoffs: Vec<Handoff>,
    /// Stale reads found.
    pub stale: Vec<StaleRead>,
    /// Cost per handed-off file.
    pub costs: Vec<HandoffCost>,
    /// Number of events analysed.
    pub events: usize,
    /// Events inferred from shell commands.
    pub uncertain_writes: usize,
    /// Tool calls whose input could not be read.
    pub skipped: u32,
    /// Per-agent statistics.
    pub agents: Vec<crate::agents::AgentStats>,
}

fn is_write(op: Op) -> bool {
    matches!(op, Op::Write | Op::Edit)
}

/// Cache (write, read) prices per million tokens charged when an agent loads a file.
pub type ReadPricer<'a> = dyn Fn(&str) -> (f64, f64) + 'a;

/// A pricer charging every reader the same 5-minute write and read prices.
pub fn flat(p: Prices) -> impl Fn(&str) -> (f64, f64) {
    move |_| (p.cache_write, p.cache_read)
}

/// Analyse time-sorted events. `later_turns` is keyed by (agent, read_time);
/// `pricer` gives each reader's cache prices.
///
/// Times are compared as strings, so they must all share one RFC3339 format and
/// zone (Claude Code's `...Z` timestamps).
pub fn analyze(
    events: &[FileEvent],
    later_turns: &BTreeMap<(String, String), u32>,
    pricer: &ReadPricer,
) -> Report {
    let evs: Vec<&FileEvent> = events.iter().filter(|e| !e.temp).collect();

    // Handoffs.
    let mut handoffs = Vec::new();
    for (i, r) in evs.iter().enumerate() {
        if r.op != Op::Read {
            continue;
        }
        let w = evs[..i].iter().rev().find(|w| is_write(w.op) && w.file == r.file);
        if let Some(w) = w.filter(|w| w.agent != r.agent) {
            let fresh = match (&r.hash, &w.hash) {
                (Some(a), Some(b)) => Some(a == b),
                _ => None,
            };
            handoffs.push(Handoff {
                writer: w.agent.clone(),
                reader: r.agent.clone(),
                file: r.file.clone(),
                kind: r.kind,
                write_time: w.time.clone(),
                read_time: r.time.clone(),
                tokens: r.tokens,
                fresh,
            });
        }
    }

    // Stale reads.
    let mut stale = Vec::new();
    let mut seen: BTreeSet<(String, String, String)> = BTreeSet::new();
    for b in evs.iter().filter(|e| is_write(e.op)) {
        let agents: BTreeSet<&str> = evs
            .iter()
            .filter(|e| e.file == b.file && e.agent != b.agent)
            .map(|e| e.agent.as_str())
            .collect();
        for a in agents {
            let mine: Vec<&&FileEvent> =
                evs.iter().filter(|e| e.file == b.file && e.agent == a).collect();
            let Some(read) = mine
                .iter()
                .rfind(|e| e.op == Op::Read && e.time < b.time)
            else {
                continue;
            };
            let Some(act) = mine.iter().find(|e| is_write(e.op) && e.time > b.time) else {
                continue;
            };
            let reread = mine
                .iter()
                .any(|e| e.op == Op::Read && e.time > read.time && e.time < act.time);
            if reread {
                continue;
            }
            if !seen.insert((a.to_string(), b.file.clone(), b.time.clone())) {
                continue;
            }
            let certain = matches!((&read.hash, &b.hash), (Some(x), Some(y)) if x != y);
            stale.push(StaleRead {
                agent: a.to_string(),
                file: b.file.clone(),
                read_time: read.time.clone(),
                changed_by: b.agent.clone(),
                changed_time: b.time.clone(),
                acted_time: act.time.clone(),
                certainty: if certain { Certainty::Certain } else { Certainty::Likely },
            });
        }
    }

    // Costs: first read per (reader, file).
    let mut per_file: BTreeMap<&str, Vec<&Handoff>> = BTreeMap::new();
    let mut firsts: HashSet<(&str, &str)> = HashSet::new();
    for h in &handoffs {
        if firsts.insert((h.reader.as_str(), h.file.as_str())) {
            per_file.entry(h.file.as_str()).or_default().push(h);
        }
    }
    let costs = per_file
        .into_iter()
        .map(|(file, hs)| {
            let mut tokens = 0u32;
            let mut cost = 0.0;
            for h in &hs {
                let later = *later_turns
                    .get(&(h.reader.clone(), h.read_time.clone()))
                    .unwrap_or(&0) as f64;
                let t = h.tokens as f64;
                let (write, read) = pricer(&h.reader);
                tokens += h.tokens;
                cost += (t * write + t * read * later) / 1e6;
            }
            let n = hs.len();
            HandoffCost {
                file: file.to_string(),
                readers: n as u32,
                tokens,
                cost,
                note: format!(
                    "loaded by {n} agent(s), {n} \u{d7} {} tokens written to cache",
                    hs[0].tokens
                ),
            }
        })
        .collect();

    Report {
        handoffs,
        stale,
        costs,
        events: evs.len(),
        uncertain_writes: evs.iter().filter(|e| e.uncertain).count(),
        skipped: 0,
        agents: Vec::new(),
    }
}

/// Extract events from a session and analyse them.
///
/// Each handoff read is priced with the reader's most frequent model (or
/// `fallback` when it has none), at the 1-hour cache write rate when most of
/// that reader's cache writes went to the 1-hour cache.
pub fn build_report(session: &Session, fallback: &Prices) -> Report {
    let agents = crate::agents::agent_stats(session);
    let per_agent: HashMap<String, (f64, f64)> = agents
        .iter()
        .map(|a| {
            let p = if a.model.is_empty() { *fallback } else { model_prices(&a.model) };
            let one_hour = a.cache_write_1h_tokens * 2 > a.cache_write_tokens;
            (a.agent.clone(), (if one_hour { p.cache_write_1h } else { p.cache_write }, p.cache_read))
        })
        .collect();
    let fb = *fallback;
    let pricer = move |agent: &str| {
        per_agent.get(agent).copied().unwrap_or((fb.cache_write, fb.cache_read))
    };
    let mut events = Vec::new();
    let mut skipped = 0u32;
    for t in &session.turns {
        let cwd = session
            .agents
            .iter()
            .find(|a| a.id == t.agent)
            .map(|a| a.cwd.as_str())
            .unwrap_or("");
        let (evs, sk) = extract_events(t, cwd);
        skipped += sk;
        events.extend(evs);
    }
    events.sort_by(|a, b| a.time.cmp(&b.time));
    let mut later = BTreeMap::new();
    for e in events.iter().filter(|e| e.op == Op::Read) {
        let n = session
            .turns
            .iter()
            .filter(|t| t.assistant && t.agent == e.agent && t.time > e.time)
            .count() as u32;
        later.insert((e.agent.clone(), e.time.clone()), n);
    }
    let mut report = analyze(&events, &later, &pricer);
    report.skipped = skipped;
    report.agents = agents;
    report
}

/// The `--json` document: session agents and load stats plus the report.
pub fn report_json(session: &Session, report: &Report) -> Result<serde_json::Value, serde_json::Error> {
    let agents: Vec<_> = session
        .agents
        .iter()
        .map(|a| {
            serde_json::json!({
                "id": a.id, "label": a.label, "parent": a.parent,
                "cwd": a.cwd, "first_time": a.first_time
            })
        })
        .collect();
    let st = &session.stats;
    let report = serde_json::to_value(report)?;
    Ok(serde_json::json!({
        "session": {"agents": agents, "stats": {
            "lines": st.lines, "bad_lines": st.bad_lines, "agents": st.agents,
            "linked_by_meta": st.linked_by_meta, "linked_by_prompt": st.linked_by_prompt,
            "unlinked": st.unlinked}},
        "report": report,
    }))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::transcript::load_session;

    fn ev(agent: &str, time: &str, file: &str, op: Op, hash: Option<&str>, tokens: u32) -> FileEvent {
        FileEvent {
            agent: agent.into(),
            time: time.into(),
            file: file.into(),
            op,
            kind: Kind::Document,
            hash: hash.map(String::from),
            uncertain: false,
            tokens,
            temp: false,
        }
    }

    fn none() -> BTreeMap<(String, String), u32> {
        BTreeMap::new()
    }

    fn approx(a: f64, b: f64) {
        assert!((a - b).abs() < 1e-9, "{a} != {b}");
    }

    #[test]
    fn simple_handoff() {
        let e = [
            ev("a", "1", "/f.md", Op::Write, Some("h"), 10),
            ev("b", "2", "/f.md", Op::Read, Some("h"), 10),
        ];
        let r = analyze(&e, &none(), &flat(Prices::anthropic_opus()));
        assert_eq!(r.handoffs.len(), 1);
        assert_eq!(r.handoffs[0].writer, "a");
        assert_eq!(r.handoffs[0].reader, "b");
        assert_eq!(r.handoffs[0].fresh, Some(true));
        assert_eq!(r.events, 2);
    }

    #[test]
    fn self_read_is_not_handoff() {
        let e = [
            ev("a", "1", "/f.md", Op::Write, None, 10),
            ev("a", "2", "/f.md", Op::Read, None, 10),
        ];
        assert!(analyze(&e, &none(), &flat(Prices::anthropic_opus())).handoffs.is_empty());
    }

    #[test]
    fn own_rewrite_after_other_writer_is_not_handoff() {
        let e = [
            ev("y", "1", "/f.md", Op::Write, Some("h1"), 10),
            ev("x", "2", "/f.md", Op::Write, Some("h2"), 10),
            ev("x", "3", "/f.md", Op::Read, Some("h2"), 10),
        ];
        assert!(analyze(&e, &none(), &flat(Prices::anthropic_opus())).handoffs.is_empty());
    }

    #[test]
    fn stale_end_to_end_through_build_report() {
        let p = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("tests/fixtures/stale/s2.jsonl");
        let s = load_session(&p).unwrap();
        let r = build_report(&s, &Prices::anthropic_opus());
        assert_eq!(r.stale.len(), 1, "{:?}", r.stale);
        let st = &r.stale[0];
        assert_eq!((st.agent.as_str(), st.changed_by.as_str()), ("a1", "b1"));
        assert_eq!(st.file, "/repo/notes.md");
        assert_eq!(st.certainty, Certainty::Likely);
    }

    #[test]
    fn fresh_variants() {
        let e = [
            ev("a", "1", "/f.md", Op::Write, Some("h1"), 10),
            ev("b", "2", "/f.md", Op::Read, Some("h2"), 10),
            ev("c", "3", "/f.md", Op::Read, None, 10),
        ];
        let r = analyze(&e, &none(), &flat(Prices::anthropic_opus()));
        assert_eq!(r.handoffs[0].fresh, Some(false));
        assert_eq!(r.handoffs[1].fresh, None);
    }

    #[test]
    fn temp_excluded() {
        let mut w = ev("a", "1", "/t.md", Op::Write, None, 10);
        let mut r = ev("b", "2", "/t.md", Op::Read, None, 10);
        w.temp = true;
        r.temp = true;
        let rep = analyze(&[w, r], &none(), &flat(Prices::anthropic_opus()));
        assert!(rep.handoffs.is_empty() && rep.stale.is_empty() && rep.costs.is_empty());
    }

    #[test]
    fn stale_certain() {
        let e = [
            ev("a", "1", "/f.md", Op::Read, Some("h1"), 10),
            ev("b", "2", "/f.md", Op::Write, Some("h2"), 10),
            ev("a", "3", "/f.md", Op::Write, Some("h3"), 10),
        ];
        let r = analyze(&e, &none(), &flat(Prices::anthropic_opus()));
        assert_eq!(r.stale.len(), 1);
        let s = &r.stale[0];
        assert_eq!((s.agent.as_str(), s.changed_by.as_str()), ("a", "b"));
        assert_eq!(
            (s.read_time.as_str(), s.changed_time.as_str(), s.acted_time.as_str()),
            ("1", "2", "3")
        );
        assert_eq!(s.certainty, Certainty::Certain);
    }

    #[test]
    fn stale_likely_for_edit_without_hash() {
        let e = [
            ev("a", "1", "/f.md", Op::Read, Some("h1"), 10),
            ev("b", "2", "/f.md", Op::Edit, None, 10),
            ev("a", "3", "/f.md", Op::Edit, None, 10),
        ];
        let r = analyze(&e, &none(), &flat(Prices::anthropic_opus()));
        assert_eq!(r.stale.len(), 1);
        assert_eq!(r.stale[0].certainty, Certainty::Likely);
    }

    #[test]
    fn not_stale_when_reread() {
        let e = [
            ev("a", "1", "/f.md", Op::Read, Some("h1"), 10),
            ev("b", "2", "/f.md", Op::Write, Some("h2"), 10),
            ev("a", "3", "/f.md", Op::Read, Some("h2"), 10),
            ev("a", "4", "/f.md", Op::Write, Some("h3"), 10),
        ];
        assert!(analyze(&e, &none(), &flat(Prices::anthropic_opus())).stale.is_empty());
    }

    #[test]
    fn cost_with_two_readers() {
        let e = [
            ev("a", "1", "/f.md", Op::Write, None, 1000),
            ev("b", "2", "/f.md", Op::Read, None, 1000),
            ev("b", "3", "/f.md", Op::Read, None, 1000),
            ev("c", "4", "/f.md", Op::Read, None, 2000),
        ];
        let mut later = BTreeMap::new();
        later.insert(("b".to_string(), "2".to_string()), 10);
        later.insert(("c".to_string(), "4".to_string()), 5);
        let r = analyze(&e, &later, &flat(Prices::anthropic_opus()));
        assert_eq!(r.costs.len(), 1);
        let c = &r.costs[0];
        assert_eq!((c.readers, c.tokens), (2, 3000));
        // b: 1000*5 + 1000*0.2*10 = 7000; c: 2000*5 + 2000*0.2*5 = 12000; per million
        approx(c.cost, 19000.0 / 1e6);
        assert!(c.note.starts_with("loaded by 2 agent(s)"));
    }

    #[test]
    fn cost_uses_each_readers_prices() {
        let e = [
            ev("a", "1", "/f.md", Op::Write, None, 1000),
            ev("b", "2", "/f.md", Op::Read, None, 1000),
            ev("c", "3", "/f.md", Op::Read, None, 1000),
        ];
        let pricer = |agent: &str| if agent == "b" { (2.5, 0.2) } else { (8.0, 0.2) };
        let r = analyze(&e, &none(), &pricer);
        approx(r.costs[0].cost, (1000.0 * 2.5 + 1000.0 * 8.0) / 1e6);
    }

    #[test]
    fn build_report_prices_reader_with_its_model() {
        let p = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("tests/fixtures/session/s1.jsonl");
        let r = build_report(&load_session(&p).unwrap(), &Prices::anthropic_opus());
        // a1 (sonnet, no 1h writes) reads brief.md: $2.50/M write + $0.20/M per later turn.
        let h = r.handoffs.iter().find(|h| h.reader == "a1" && h.file == "/repo/brief.md").unwrap();
        let c = r.costs.iter().find(|c| c.file == "/repo/brief.md").unwrap();
        let t = h.tokens as f64;
        let later = ((c.cost - t * 2.5 / 1e6) / (t * 0.2 / 1e6)).round();
        approx(c.cost, (t * 2.5 + t * 0.2 * later) / 1e6);
        assert!(c.cost < t * 5.0 / 1e6, "priced at opus: {}", c.cost);
    }

    #[test]
    fn uncertain_counted() {
        let mut w = ev("a", "1", "/f.md", Op::Write, None, 10);
        w.uncertain = true;
        assert_eq!(analyze(&[w], &none(), &flat(Prices::anthropic_opus())).uncertain_writes, 1);
    }

    #[test]
    fn skipped_calls_are_surfaced() {
        let d = std::env::temp_dir().join(format!("cc-handoff-skip-{}", std::process::id()));
        std::fs::create_dir_all(&d).unwrap();
        let p = d.join("m.jsonl");
        std::fs::write(&p, concat!(
            r#"{"type":"assistant","timestamp":"2026-01-01T00:00:01.000Z","message":{"role":"assistant","content":[{"type":"tool_use","id":"t1","name":"Read","input":{}}]}}"#, "
",
        )).unwrap();
        let r = build_report(&load_session(&p).unwrap(), &Prices::anthropic_opus());
        assert_eq!(r.skipped, 1);
        let _ = std::fs::remove_dir_all(&d);
    }

    #[test]
    fn fixture_report() {
        let p = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("tests/fixtures/session/s1.jsonl");
        let s = load_session(&p).unwrap();
        let r = build_report(&s, &Prices::anthropic_opus());
        assert!(r.handoffs.iter().any(|h| h.writer == "main" && h.reader == "a1" && h.file == "/repo/brief.md"));
        assert!(r.handoffs.iter().any(|h| h.writer == "a1" && h.reader == "b1" && h.file == "/repo/report.md"));
        assert!(r.stale.is_empty());
    }
}
