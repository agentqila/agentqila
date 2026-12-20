//! Six signals on every node of a run's timeline tree (decision record `2026-11-29-observe-run-signals`).
//!
//! Python reads raw per-turn / per-run facts (grouped SQL, one query per source) and calls [`signals`]; this module is the
//! only place that rolls them up and classifies them. The dashboard renders what it is given and never sums or classifies.
//!
//! Nodes: `agent` (the whole run family), `turn:<n>` (every request of the family in that turn, subagents included) and
//! `run:<id>` (one run of the family: the root's own agent, or a subagent). Turns and runs are two partitions of the same
//! family total, so a subagent's figure is also inside the turn that spawned it ("of which").
//!
//! Roll-up rules (a parent equals the roll-up of its children, plus an explicit `unattributed` remainder):
//! * every additive fact (cost, tokens saved, warned, blocked, requests per layer) sums;
//! * Quality is a weighted mean (sum of scores over count of scored requests), never a mean of means;
//! * Incident is a distinct count of incidents (an incident can touch several turns/runs, so a partition may
//!   over-count: the reconciliation says so rather than hiding it);
//! * Coverage layers are "any child touched the layer" (the sum of per-layer request counts is above zero);
//! * Cost tone of the agent is the worst tone of its turns.
//!
//! The agent's figure is the `total` the caller gives (the Runs list number: `cc_runs` counters, lifetime cost, the guard
//! view's counts) when there is one, else the sum of its children. What children do not account for is
//! `unattributed = total - sum(children)` (never silently dropped); a negative remainder is reported as not exact.

use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};

/// Threshold table: the one place the starting values of the decision record live (tune on real data).
pub mod thresholds {
    /// Quality (mean retention score of lossy requests): below this is bad.
    pub const QUALITY_BAD_BELOW: f64 = 0.6;
    /// Quality: below this is watch.
    pub const QUALITY_WATCH_BELOW: f64 = 0.85;
    /// Safety / Enforcement / Incident: this many events or more is watch (any block, or a high incident, is bad).
    pub const COUNT_WATCH_AT: f64 = 1.0;
    /// Cost: a node above this multiple of the median is watch.
    pub const COST_WATCH_X_MEDIAN: f64 = 3.0;
    /// Cost: a node above this multiple of the median is bad.
    pub const COST_BAD_X_MEDIAN: f64 = 10.0;
    /// Cost: fewest nodes with cost needed before a median means anything.
    pub const COST_MIN_PEERS: usize = 3;
    /// Coverage: this many of the three layers or fewer is watch.
    pub const COVERAGE_WATCH_AT: u32 = 2;
    /// Coverage: this many layers or fewer is bad.
    pub const COVERAGE_BAD_AT_MOST: u32 = 1;
    /// Incident severities that count as high (bad).
    pub const HIGH_SEVERITIES: [&str; 2] = ["confirmed", "critical"];
}

/// The signal names, in display order.
pub const SIGNALS: [&str; 6] = ["quality", "incident", "safety", "cost", "enforcement", "coverage"];

/// One-line definition of each signal (the chip hover); the dashboard shows it as given.
pub fn definition(signal: &str) -> &'static str {
    match signal {
        "quality" => "Quality: mean retention score of requests a lossy compression step rewrote; n/a when none did.",
        "incident" => "Incident: detector incidents linked to this run (turns: incidents whose time window overlaps the turn).",
        "safety" => "Safety: requests where the secret, PII or moderation checks warned or blocked (the Runs list Warnings number).",
        "cost" => "Cost: priced spend of this node and the tokens compression saved; subagents count in the turn that spawned them.",
        "enforcement" => "Enforcement: guard rule firings (warn or block) on this node (the Runs list Guard number).",
        "coverage" => "Coverage: how many of compression, guard and telemetry touched this node's requests (of 3).",
        _ => "",
    }
}

/// Additive raw facts of one cell; every field is a count or a sum, so cells add up.
#[derive(Debug, Clone, Default, Deserialize, Serialize, PartialEq)]
#[serde(default)]
pub struct Facts {
    /// Priced spend in USD.
    pub usd: f64,
    /// Billed requests behind `usd` (zero means the cost has no data).
    pub rows: f64,
    /// Tokens compression saved.
    pub saved: f64,
    /// Sum of quality scores of the lossy-rewritten requests.
    pub q_sum: f64,
    /// Count of those requests.
    pub q_n: f64,
    /// Warned count.
    pub warned: f64,
    /// Blocked count.
    pub blocked: f64,
    /// Requests seen (the Coverage denominator; also tells "none" from "zero").
    pub requests: f64,
    /// Requests the compression layer touched.
    pub c_compression: f64,
    /// Requests the guard layer touched.
    pub c_guard: f64,
    /// Requests with a telemetry packet.
    pub c_telemetry: f64,
    /// Requests all three layers touched.
    pub c_all3: f64,
}

impl Facts {
    fn zip(&self, o: &Facts, f: impl Fn(f64, f64) -> f64) -> Facts {
        Facts {
            usd: f(self.usd, o.usd),
            rows: f(self.rows, o.rows),
            saved: f(self.saved, o.saved),
            q_sum: f(self.q_sum, o.q_sum),
            q_n: f(self.q_n, o.q_n),
            warned: f(self.warned, o.warned),
            blocked: f(self.blocked, o.blocked),
            requests: f(self.requests, o.requests),
            c_compression: f(self.c_compression, o.c_compression),
            c_guard: f(self.c_guard, o.c_guard),
            c_telemetry: f(self.c_telemetry, o.c_telemetry),
            c_all3: f(self.c_all3, o.c_all3),
        }
    }
    fn add(&mut self, o: &Facts) {
        *self = self.zip(o, |a, b| a + b);
    }
    fn sub(&self, o: &Facts) -> Facts {
        self.zip(o, |a, b| a - b)
    }
    fn non_negative(&self) -> Facts {
        self.zip(&Facts::default(), |a, _| a.max(0.0))
    }
}

/// Facts of one (run, turn) cell. `turn: null` means the facts could not be tied to a turn.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct Cell {
    /// Run id the facts belong to.
    pub run: Option<String>,
    /// Turn number, or null when unknown.
    pub turn: Option<i64>,
    /// The facts.
    #[serde(flatten)]
    pub f: Facts,
}

/// One signal's raw input.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct SignalIn {
    /// The headline the Runs list / run page shows for the whole family (authoritative when present).
    pub total: Option<Facts>,
    /// The per-run figure the Runs list counters hold (authoritative per run when present).
    pub run_totals: Option<BTreeMap<String, Facts>>,
    /// Per (run, turn) facts from the finest source.
    pub cells: Vec<Cell>,
    /// False when the source cannot attribute `saved` to a turn (turn nodes then have no savings data).
    pub saved_by_turn: Option<bool>,
    /// True when the source could not be read at all (every node: no data).
    pub missing: bool,
}

/// One run of the family.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct RunIn {
    /// Run id.
    pub run_id: String,
}

/// One turn with its time window (epoch seconds).
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct TurnIn {
    /// Turn number.
    pub turn: i64,
    /// Window start.
    pub start: Option<f64>,
    /// Window end.
    pub end: Option<f64>,
}

/// One incident linked to a run of the family.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct IncidentIn {
    /// Incident id.
    pub id: i64,
    /// Linked run.
    pub run: String,
    /// Severity (`suspected`, `confirmed`, `critical`).
    pub severity: String,
    /// First seen (epoch seconds).
    pub first: Option<f64>,
    /// Last seen (epoch seconds).
    pub last: Option<f64>,
}

/// Everything [`signals`] reads.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct SignalsIn {
    /// Root run id.
    pub run_id: String,
    /// The family (the root first).
    pub runs: Vec<RunIn>,
    /// The turns of the timeline.
    pub turns: Vec<TurnIn>,
    /// Quality facts.
    pub quality: SignalIn,
    /// Safety facts.
    pub safety: SignalIn,
    /// Cost facts.
    pub cost: SignalIn,
    /// Enforcement facts.
    pub enforcement: SignalIn,
    /// Coverage facts.
    pub coverage: SignalIn,
    /// Incidents linked to the family; `None` when the detector tables could not be read.
    pub incidents: Option<Vec<IncidentIn>>,
}

/// Chip colour class; never the only carrier of the meaning (the chip also shows the number).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Tone {
    /// Fine.
    Good,
    /// Look at it.
    Watch,
    /// Act on it.
    Bad,
    /// No judgement (no data, or nothing to compare with).
    None,
}

/// One signal of one node.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct Sig {
    /// The number, or null when there is no data (never 0 for "no data").
    pub value: Option<f64>,
    /// Unit of `value`: usd, score, count, layers.
    pub unit: &'static str,
    /// Classification.
    pub tone: Tone,
    /// Whether anything was recorded for the node.
    pub has_data: bool,
    /// One short factual line for the hover (which number this is).
    pub detail: String,
    /// The parts behind `value` (warned, blocked, saved tokens, requests ...).
    pub parts: BTreeMap<String, f64>,
}

/// One node of the tree.
#[derive(Debug, Clone, Serialize)]
pub struct Node {
    /// `agent`, `turn:<n>`, `run:<id>`, `unattributed:turns` or `unattributed:runs`.
    pub id: String,
    /// `agent`, `turn`, `run` or `unattributed`.
    pub kind: &'static str,
    /// Turn number of a turn node.
    pub turn: Option<i64>,
    /// Run id of a run node (the root's id for the agent node).
    pub run_id: Option<String>,
    /// The six signals by name.
    pub signals: BTreeMap<&'static str, Sig>,
}

/// How a signal's children add up to its parent.
#[derive(Debug, Clone, Serialize)]
pub struct Recon {
    /// The agent's figure.
    pub total: Option<f64>,
    /// Sum of the turn nodes.
    pub turn_sum: Option<f64>,
    /// `total - turn_sum` (the unattributed-by-turn remainder).
    pub turn_unattributed: Option<f64>,
    /// Sum of the run nodes.
    pub run_sum: Option<f64>,
    /// `total - run_sum`.
    pub run_unattributed: Option<f64>,
    /// `turn_sum + turn_unattributed == total` and the remainder is not negative.
    pub exact_by_turn: bool,
    /// The same for runs.
    pub exact_by_run: bool,
    /// Why a partition is not exact, or empty.
    pub note: String,
}

/// The output of [`signals`].
#[derive(Debug, Clone, Serialize)]
pub struct SignalsOut {
    /// Root run id.
    pub run_id: String,
    /// Agent, turn and run nodes, then the two unattributed remainders.
    pub nodes: Vec<Node>,
    /// Per signal: how the children add up.
    pub reconciliation: BTreeMap<&'static str, Recon>,
    /// Hover definitions.
    pub definitions: BTreeMap<&'static str, &'static str>,
}

const EPS: f64 = 1e-6;

fn clean(x: f64) -> f64 {
    if x.abs() < EPS {
        0.0
    } else {
        x
    }
}

fn parts(pairs: &[(&str, f64)]) -> BTreeMap<String, f64> {
    pairs.iter().map(|(k, v)| (k.to_string(), clean(*v))).collect()
}

fn no_data(unit: &'static str, why: &str) -> Sig {
    Sig { value: None, unit, tone: Tone::None, has_data: false, detail: why.to_string(), parts: BTreeMap::new() }
}

fn count_tone(warned: f64, blocked: f64) -> Tone {
    if blocked > 0.0 {
        Tone::Bad
    } else if warned + blocked >= thresholds::COUNT_WATCH_AT {
        Tone::Watch
    } else {
        Tone::Good
    }
}

fn quality_sig(f: &Facts) -> Sig {
    if f.q_n <= 0.0 {
        return no_data("score", "no request here ran a lossy step");
    }
    let v = f.q_sum / f.q_n;
    let tone = if v < thresholds::QUALITY_BAD_BELOW {
        Tone::Bad
    } else if v < thresholds::QUALITY_WATCH_BELOW {
        Tone::Watch
    } else {
        Tone::Good
    };
    Sig {
        value: Some(v),
        unit: "score",
        tone,
        has_data: true,
        detail: format!("mean retention {:.2} over {} lossy request(s)", v, f.q_n as i64),
        parts: parts(&[("requests", f.q_n)]),
    }
}

fn counted_sig(f: &Facts, requests: f64, what: &str) -> Sig {
    let n = f.warned + f.blocked;
    if requests <= 0.0 && n <= 0.0 {
        return no_data("count", "no request recorded here");
    }
    Sig {
        value: Some(n),
        unit: "count",
        tone: count_tone(f.warned, f.blocked),
        has_data: true,
        detail: format!("{} {what}: {} warned, {} blocked", n as i64, f.warned as i64, f.blocked as i64),
        parts: parts(&[("warned", f.warned), ("blocked", f.blocked)]),
    }
}

fn coverage_sig(f: &Facts) -> Sig {
    if f.requests <= 0.0 {
        return no_data("layers", "no request recorded here");
    }
    let layers: Vec<&str> = [("compression", f.c_compression), ("guard", f.c_guard), ("telemetry", f.c_telemetry)]
        .iter()
        .filter(|(_, c)| *c > 0.0)
        .map(|(n, _)| *n)
        .collect();
    let n = layers.len() as u32;
    let tone = if n <= thresholds::COVERAGE_BAD_AT_MOST {
        Tone::Bad
    } else if n <= thresholds::COVERAGE_WATCH_AT {
        Tone::Watch
    } else {
        Tone::Good
    };
    Sig {
        value: Some(n as f64),
        unit: "layers",
        tone,
        has_data: true,
        detail: format!(
            "{n} of 3 layers ({}); {} of {} requests covered by all three",
            if layers.is_empty() { "none".to_string() } else { layers.join(", ") },
            f.c_all3 as i64,
            f.requests as i64
        ),
        parts: parts(&[
            ("requests", f.requests),
            ("all_three", f.c_all3),
            ("compression", f.c_compression),
            ("guard", f.c_guard),
            ("telemetry", f.c_telemetry),
        ]),
    }
}

fn median(mut v: Vec<f64>) -> f64 {
    v.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
    match v.len() {
        0 => 0.0,
        n if n % 2 == 1 => v[n / 2],
        n => (v[n / 2 - 1] + v[n / 2]) / 2.0,
    }
}

fn cost_tone(usd: f64, med: Option<f64>) -> Tone {
    match med {
        Some(m) if m > 0.0 => {
            if usd > m * thresholds::COST_BAD_X_MEDIAN {
                Tone::Bad
            } else if usd > m * thresholds::COST_WATCH_X_MEDIAN {
                Tone::Watch
            } else {
                Tone::Good
            }
        }
        _ => Tone::None,
    }
}

fn cost_sig(f: &Facts, tone: Tone, saved_known: bool) -> Sig {
    if f.rows <= 0.0 && f.usd <= 0.0 && !(saved_known && f.saved > 0.0) {
        return no_data("usd", "no priced request here");
    }
    let saved = if saved_known {
        format!("; {} tokens saved by compression", f.saved as i64)
    } else {
        "; savings not recorded per turn".to_string()
    };
    let mut p = parts(&[("requests", f.rows)]);
    if saved_known {
        p.insert("saved_tokens".into(), f.saved);
    }
    Sig { value: Some(f.usd), unit: "usd", tone, has_data: true, detail: format!("${:.4}{saved}", f.usd), parts: p }
}

fn incident_sig(n: usize, high: usize) -> Sig {
    let tone = if high > 0 {
        Tone::Bad
    } else if n as f64 >= thresholds::COUNT_WATCH_AT {
        Tone::Watch
    } else {
        Tone::Good
    };
    Sig {
        value: Some(n as f64),
        unit: "count",
        tone,
        has_data: true,
        detail: format!("{n} incident(s), {high} high severity"),
        parts: parts(&[("high", high as f64)]),
    }
}

struct Resolved {
    agent: Facts,
    turns: BTreeMap<i64, Facts>,
    runs: BTreeMap<String, Facts>,
    unatt_turn: Facts,
    unatt_run: Facts,
}

fn resolve(s: &SignalIn, runs: &[RunIn], turns: &[TurnIn]) -> Resolved {
    let mut turn_f: BTreeMap<i64, Facts> = turns.iter().map(|t| (t.turn, Facts::default())).collect();
    let mut all_cells = Facts::default();
    for c in &s.cells {
        all_cells.add(&c.f);
        if let Some(t) = c.turn {
            turn_f.entry(t).or_default().add(&c.f);
        }
    }
    let mut run_f: BTreeMap<String, Facts> = runs.iter().map(|r| (r.run_id.clone(), Facts::default())).collect();
    match &s.run_totals {
        Some(rt) => {
            for (k, v) in rt {
                run_f.insert(k.clone(), v.clone());
            }
        }
        None => {
            for c in &s.cells {
                if let Some(r) = &c.run {
                    run_f.entry(r.clone()).or_default().add(&c.f);
                }
            }
        }
    }
    let mut run_sum = Facts::default();
    run_f.values().for_each(|f| run_sum.add(f));
    let agent = match (&s.total, &s.run_totals) {
        (Some(t), _) => t.clone(),
        (None, Some(_)) => run_sum.clone(),
        (None, None) => all_cells,
    };
    let mut turn_sum = Facts::default();
    turn_f.values().for_each(|f| turn_sum.add(f));
    Resolved { unatt_turn: agent.sub(&turn_sum), unatt_run: agent.sub(&run_sum), agent, turns: turn_f, runs: run_f }
}

fn recon(total: f64, ts: f64, rs: f64, note_if_not_exact: &str) -> Recon {
    let (tu, ru) = (clean(total - ts), clean(total - rs));
    let (et, er) = (tu >= 0.0, ru >= 0.0);
    let note = if !et || !er { note_if_not_exact.to_string() } else { String::new() };
    Recon {
        total: Some(total),
        turn_sum: Some(ts),
        turn_unattributed: Some(tu),
        run_sum: Some(rs),
        run_unattributed: Some(ru),
        exact_by_turn: et,
        exact_by_run: er,
        note,
    }
}

fn pick_for(signal: &str) -> fn(&Facts) -> f64 {
    match signal {
        "cost" => |f| f.usd,
        "safety" | "enforcement" => |f| f.warned + f.blocked,
        "quality" => |f| f.q_n,
        _ => |f| f.requests,
    }
}

/// Roll up and classify the six signals for every node. Pure; see the module docs for the rules.
pub fn signals(i: &SignalsIn) -> SignalsOut {
    let q = resolve(&i.quality, &i.runs, &i.turns);
    let sf = resolve(&i.safety, &i.runs, &i.turns);
    let c = resolve(&i.cost, &i.runs, &i.turns);
    let e = resolve(&i.enforcement, &i.runs, &i.turns);
    let cv = resolve(&i.coverage, &i.runs, &i.turns);
    let saved_by_turn = i.cost.saved_by_turn.unwrap_or(true);
    let none = Facts::default();

    // Cost tone: a turn against the median turn, a run against the median run; the agent is its worst turn.
    let turn_costs: Vec<f64> = c.turns.values().filter(|f| f.rows > 0.0).map(|f| f.usd).collect();
    let run_costs: Vec<f64> = c.runs.values().filter(|f| f.rows > 0.0).map(|f| f.usd).collect();
    let tmed = (turn_costs.len() >= thresholds::COST_MIN_PEERS).then(|| median(turn_costs));
    let rmed = (run_costs.len() >= thresholds::COST_MIN_PEERS).then(|| median(run_costs));
    let tones: Vec<Tone> = c.turns.values().filter(|f| f.rows > 0.0).map(|f| cost_tone(f.usd, tmed)).collect();
    let agent_cost_tone =
        [Tone::Bad, Tone::Watch, Tone::Good].into_iter().find(|t| tones.contains(t)).unwrap_or(Tone::None);

    // Incidents: distinct ids per node.
    let inc = i.incidents.as_deref();
    let high = |x: &IncidentIn| thresholds::HIGH_SEVERITIES.contains(&x.severity.as_str());
    let inc_sig = |pred: &dyn Fn(&IncidentIn) -> bool| -> Sig {
        match inc {
            None => no_data("count", "incident data not readable"),
            Some(list) => {
                let ids: BTreeSet<i64> = list.iter().filter(|x| pred(x)).map(|x| x.id).collect();
                let h: BTreeSet<i64> = list.iter().filter(|x| pred(x) && high(x)).map(|x| x.id).collect();
                incident_sig(ids.len(), h.len())
            }
        }
    };
    let overlaps = |x: &IncidentIn, t: &TurnIn| match (t.start, t.end, x.first, x.last) {
        (Some(a), Some(b), Some(f), Some(l)) => f <= b && l >= a,
        _ => false,
    };

    let sigs = |qf: &Facts, sfa: &Facts, cf: &Facts, ctone: Tone, ef: &Facts, cvf: &Facts, incident: Sig, saved_known: bool| {
        let req = cvf.requests;
        let qs = if i.quality.missing { no_data("score", "quality data not readable") } else { quality_sig(qf) };
        let ss = if i.safety.missing {
            no_data("count", "safety data not readable")
        } else {
            counted_sig(sfa, req, "request(s) with a safety warning")
        };
        let cs = if i.cost.missing { no_data("usd", "cost data not readable") } else { cost_sig(cf, ctone, saved_known) };
        let es = if i.enforcement.missing {
            no_data("count", "guard data not readable")
        } else {
            counted_sig(ef, req, "guard firing(s)")
        };
        let vs = if i.coverage.missing { no_data("layers", "coverage data not readable") } else { coverage_sig(cvf) };
        [("quality", qs), ("incident", incident), ("safety", ss), ("cost", cs), ("enforcement", es), ("coverage", vs)]
    };
    let node = |id: String, kind: &'static str, turn: Option<i64>, run: Option<String>, s: [(&'static str, Sig); 6]| Node {
        id,
        kind,
        turn,
        run_id: run,
        signals: s.into_iter().collect(),
    };

    let mut nodes = vec![node(
        "agent".into(),
        "agent",
        None,
        Some(i.run_id.clone()),
        sigs(&q.agent, &sf.agent, &c.agent, agent_cost_tone, &e.agent, &cv.agent, inc_sig(&|_| true), true),
    )];
    let mut tnums: BTreeSet<i64> = i.turns.iter().map(|t| t.turn).collect();
    for r in [&q, &sf, &c, &e, &cv] {
        tnums.extend(r.turns.keys().copied());
    }
    for t in &tnums {
        let win = i.turns.iter().find(|x| x.turn == *t).cloned().unwrap_or_default();
        let cf = c.turns.get(t).unwrap_or(&none);
        let ct = if cf.rows > 0.0 { cost_tone(cf.usd, tmed) } else { Tone::None };
        nodes.push(node(
            format!("turn:{t}"),
            "turn",
            Some(*t),
            None,
            sigs(
                q.turns.get(t).unwrap_or(&none),
                sf.turns.get(t).unwrap_or(&none),
                cf,
                ct,
                e.turns.get(t).unwrap_or(&none),
                cv.turns.get(t).unwrap_or(&none),
                inc_sig(&|x| overlaps(x, &win)),
                saved_by_turn,
            ),
        ));
    }
    for r in i.runs.iter().map(|r| r.run_id.clone()) {
        let cf = c.runs.get(&r).unwrap_or(&none);
        let ct = if cf.rows > 0.0 { cost_tone(cf.usd, rmed) } else { Tone::None };
        nodes.push(node(
            format!("run:{r}"),
            "run",
            None,
            Some(r.clone()),
            sigs(
                q.runs.get(&r).unwrap_or(&none),
                sf.runs.get(&r).unwrap_or(&none),
                cf,
                ct,
                e.runs.get(&r).unwrap_or(&none),
                cv.runs.get(&r).unwrap_or(&none),
                inc_sig(&|x| x.run == r),
                true,
            ),
        ));
    }

    // The remainders: what the agent's figure holds beyond its children. An empty remainder has no data (it never
    // reads as a figure of zero).
    for (id, by_turn) in [("unattributed:turns", true), ("unattributed:runs", false)] {
        let pick = |x: &Resolved| if by_turn { x.unatt_turn.non_negative() } else { x.unatt_run.non_negative() };
        let mut s: BTreeMap<&'static str, Sig> = sigs(
            &pick(&q),
            &pick(&sf),
            &pick(&c),
            Tone::None,
            &pick(&e),
            &pick(&cv),
            no_data("count", "incidents are not part of a remainder"),
            saved_by_turn,
        )
        .into_iter()
        .collect();
        for (k, sig) in s.iter_mut() {
            if *k != "coverage" && sig.value == Some(0.0) && sig.parts.values().all(|v| *v == 0.0) {
                *sig = no_data(sig.unit, "nothing unattributed");
            }
        }
        nodes.push(Node { id: id.into(), kind: "unattributed", turn: None, run_id: None, signals: s });
    }

    let mut reconciliation = BTreeMap::new();
    for (name, r) in [("quality", &q), ("safety", &sf), ("cost", &c), ("enforcement", &e), ("coverage", &cv)] {
        let p = pick_for(name);
        let (ts, rs): (f64, f64) = (r.turns.values().map(p).sum(), r.runs.values().map(p).sum());
        let note = match name {
            "safety" => "the trace holds fewer rows than the Runs list counters (requests with no trace rows), or the children claim more than the counters",
            "cost" => "usage rows with no turn or run are not in the turn / run rows",
            _ => "the source rows do not add up to the headline",
        };
        reconciliation.insert(name, recon(p(&r.agent), ts, rs, note));
    }
    if let Some(list) = inc {
        let total: BTreeSet<i64> = list.iter().map(|x| x.id).collect();
        let per_turn: usize = i
            .turns
            .iter()
            .map(|t| list.iter().filter(|x| overlaps(x, t)).map(|x| x.id).collect::<BTreeSet<_>>().len())
            .sum();
        let per_run: usize = i
            .runs
            .iter()
            .map(|r| list.iter().filter(|x| x.run == r.run_id).map(|x| x.id).collect::<BTreeSet<_>>().len())
            .sum();
        reconciliation.insert(
            "incident",
            recon(
                total.len() as f64,
                per_turn as f64,
                per_run as f64,
                "an incident spanning several turns or linked to several runs is counted once per node, so the nodes can add up to more than the run",
            ),
        );
    }
    SignalsOut {
        run_id: i.run_id.clone(),
        nodes,
        reconciliation,
        definitions: SIGNALS.iter().map(|s| (*s, definition(s))).collect(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn run(v: serde_json::Value) -> SignalsOut {
        signals(&serde_json::from_value(v).unwrap())
    }
    fn sig<'a>(o: &'a SignalsOut, node: &str, s: &str) -> &'a Sig {
        o.nodes.iter().find(|n| n.id == node).unwrap().signals.get(s).unwrap()
    }

    fn base() -> serde_json::Value {
        json!({
          "run_id": "r1", "runs": [{"run_id": "r1"}, {"run_id": "s1"}],
          "turns": [{"turn": 1, "start": 0.0, "end": 10.0}, {"turn": 2, "start": 20.0, "end": 30.0}, {"turn": 3, "start": 40.0, "end": 50.0}],
          "cost": {"cells": [
            {"run": "r1", "turn": 1, "usd": 1.0, "rows": 2}, {"run": "r1", "turn": 2, "usd": 1.0, "rows": 2},
            {"run": "s1", "turn": 2, "usd": 1.0, "rows": 1}, {"run": "r1", "turn": 3, "usd": 25.0, "rows": 3}]},
          "coverage": {"cells": [
            {"run": "r1", "turn": 1, "requests": 2, "c_compression": 2, "c_guard": 2, "c_telemetry": 2, "c_all3": 2},
            {"run": "r1", "turn": 2, "requests": 2, "c_telemetry": 2},
            {"run": "s1", "turn": 2, "requests": 1, "c_telemetry": 1},
            {"run": "r1", "turn": 3, "requests": 3}]}
        })
    }

    #[test]
    fn no_data_is_not_zero() {
        let o = run(base());
        let q = sig(&o, "turn:1", "quality");
        assert!(!q.has_data && q.value.is_none() && q.tone == Tone::None);
        let s = sig(&o, "turn:1", "safety");
        assert!(s.has_data && s.value == Some(0.0) && s.tone == Tone::Good);
        let o = run(json!({"run_id": "r", "runs": [{"run_id": "r"}], "turns": [{"turn": 5}]}));
        assert!(!sig(&o, "turn:5", "safety").has_data);
        assert!(!sig(&o, "turn:5", "cost").has_data);
        assert!(!sig(&o, "turn:5", "coverage").has_data);
        assert!(!sig(&o, "agent", "incident").has_data);
        let o = run(json!({"run_id": "r", "runs": [{"run_id": "r"}], "turns": [], "incidents": []}));
        assert_eq!(sig(&o, "agent", "incident").value, Some(0.0));
    }

    #[test]
    fn quality_thresholds_and_weighted_rollup() {
        let mut v = base();
        v["quality"] = json!({"cells": [
            {"run": "r1", "turn": 1, "q_sum": 0.5, "q_n": 1},
            {"run": "r1", "turn": 2, "q_sum": 0.8, "q_n": 1},
            {"run": "s1", "turn": 2, "q_sum": 2.7, "q_n": 3}]});
        let o = run(v);
        assert_eq!(sig(&o, "turn:1", "quality").tone, Tone::Bad);
        let t2 = sig(&o, "turn:2", "quality");
        assert!((t2.value.unwrap() - 0.875).abs() < 1e-9 && t2.tone == Tone::Good);
        // agent = sum / count of all scored requests (4.0 / 5), not the mean of the turn means
        let a = sig(&o, "agent", "quality");
        assert!((a.value.unwrap() - 0.8).abs() < 1e-9 && a.tone == Tone::Watch);
        assert!(!sig(&o, "turn:3", "quality").has_data);
        assert!((sig(&o, "run:s1", "quality").value.unwrap() - 0.9).abs() < 1e-9);
    }

    #[test]
    fn safety_and_enforcement_tones() {
        let mut v = base();
        v["safety"] = json!({"cells": [{"run": "r1", "turn": 1, "warned": 2}, {"run": "r1", "turn": 2, "warned": 1, "blocked": 1}]});
        v["enforcement"] = json!({"cells": [{"run": "r1", "turn": 1, "warned": 1}]});
        let o = run(v);
        assert_eq!(sig(&o, "turn:1", "safety").tone, Tone::Watch);
        assert_eq!(sig(&o, "turn:2", "safety").tone, Tone::Bad);
        assert_eq!(sig(&o, "turn:3", "safety").tone, Tone::Good);
        assert_eq!(sig(&o, "agent", "safety").value, Some(4.0));
        assert_eq!(sig(&o, "agent", "safety").tone, Tone::Bad);
        assert_eq!(sig(&o, "turn:1", "enforcement").tone, Tone::Watch);
        assert_eq!(sig(&o, "turn:2", "enforcement").value, Some(0.0));
    }

    #[test]
    fn cost_tone_against_median_and_agent_is_worst_turn() {
        let o = run(base());
        // turn costs 1, 2, 25 -> median 2: 25 > 20 bad; 1 and 2 good
        assert_eq!(sig(&o, "turn:3", "cost").tone, Tone::Bad);
        assert_eq!(sig(&o, "turn:1", "cost").tone, Tone::Good);
        assert_eq!(sig(&o, "agent", "cost").tone, Tone::Bad);
        assert_eq!(sig(&o, "agent", "cost").value, Some(28.0));
        let o = run(json!({"run_id": "r", "runs": [{"run_id": "r"}], "turns": [{"turn": 1}],
                           "cost": {"cells": [{"run": "r", "turn": 1, "usd": 5.0, "rows": 1}]}}));
        let c = sig(&o, "turn:1", "cost");
        assert!(c.has_data && c.tone == Tone::None && c.value == Some(5.0));
        let mut v = base();
        v["cost"]["cells"][3]["usd"] = json!(7.0);
        assert_eq!(sig(&run(v), "turn:3", "cost").tone, Tone::Watch);
    }

    #[test]
    fn coverage_layers_and_rollup() {
        let o = run(base());
        let c1 = sig(&o, "turn:1", "coverage");
        assert_eq!((c1.value, c1.tone), (Some(3.0), Tone::Good));
        let c2 = sig(&o, "turn:2", "coverage");
        assert_eq!((c2.value, c2.tone), (Some(1.0), Tone::Bad));
        assert_eq!(sig(&o, "turn:3", "coverage").value, Some(0.0));
        let mut v = base();
        v["coverage"]["cells"][1]["c_guard"] = json!(2);
        assert_eq!(sig(&run(v), "turn:2", "coverage").tone, Tone::Watch);
        let a = sig(&o, "agent", "coverage");
        assert_eq!(a.value, Some(3.0));
        assert_eq!(a.parts["requests"], 8.0);
    }

    #[test]
    fn incidents_by_run_and_by_window() {
        let mut v = base();
        v["incidents"] = json!([
            {"id": 1, "run": "r1", "severity": "suspected", "first": 5.0, "last": 25.0},
            {"id": 2, "run": "s1", "severity": "confirmed", "first": 22.0, "last": 24.0}]);
        let o = run(v);
        let a = sig(&o, "agent", "incident");
        assert_eq!((a.value, a.tone), (Some(2.0), Tone::Bad));
        assert_eq!(sig(&o, "turn:1", "incident").value, Some(1.0));
        assert_eq!(sig(&o, "turn:1", "incident").tone, Tone::Watch);
        assert_eq!(sig(&o, "turn:2", "incident").value, Some(2.0));
        assert_eq!(sig(&o, "turn:3", "incident").value, Some(0.0));
        assert_eq!(sig(&o, "run:s1", "incident").value, Some(1.0));
        // incident 1 sits in two turns: the turn partition over-counts and says so
        let r = &o.reconciliation["incident"];
        assert_eq!(r.total, Some(2.0));
        assert!(!r.exact_by_turn && !r.note.is_empty());
        assert!(r.exact_by_run);
    }

    /// parent == roll-up of children + the explicit unattributed remainder.
    #[test]
    fn parent_equals_children_plus_unattributed() {
        let mut v = base();
        v["cost"]["cells"].as_array_mut().unwrap().push(json!({"run": "r1", "turn": null, "usd": 4.0, "rows": 1}));
        let o = run(v);
        let turn_sum: f64 = o.nodes.iter().filter(|n| n.kind == "turn").filter_map(|n| n.signals["cost"].value).sum();
        let un = o.nodes.iter().find(|n| n.id == "unattributed:turns").unwrap().signals["cost"].value.unwrap();
        let total = sig(&o, "agent", "cost").value.unwrap();
        assert!((turn_sum + un - total).abs() < 1e-9, "{turn_sum} + {un} != {total}");
        assert_eq!(un, 4.0);
        let run_sum: f64 = o.nodes.iter().filter(|n| n.kind == "run").filter_map(|n| n.signals["cost"].value).sum();
        assert!((run_sum - total).abs() < 1e-9);
        let r = &o.reconciliation["cost"];
        assert!(r.exact_by_turn && r.exact_by_run && r.turn_unattributed == Some(4.0));
    }

    /// With a headline (the Runs list number) the agent shows the headline; the gap to the children is the remainder.
    #[test]
    fn headline_is_the_agent_figure_and_the_gap_is_unattributed() {
        let mut v = base();
        v["safety"] = json!({
            "total": {"warned": 5, "blocked": 1},
            "run_totals": {"r1": {"warned": 4, "blocked": 1}, "s1": {"warned": 1}},
            "cells": [{"run": "r1", "turn": 1, "warned": 2}, {"run": "r1", "turn": 2, "warned": 1, "blocked": 1}]});
        let o = run(v);
        assert_eq!(sig(&o, "agent", "safety").value, Some(6.0));
        assert_eq!(sig(&o, "run:s1", "safety").value, Some(1.0));
        let un = o.nodes.iter().find(|n| n.id == "unattributed:turns").unwrap();
        assert_eq!(un.signals["safety"].value, Some(2.0));
        let r = &o.reconciliation["safety"];
        assert_eq!((r.total, r.turn_sum, r.turn_unattributed), (Some(6.0), Some(4.0), Some(2.0)));
        assert_eq!(r.run_unattributed, Some(0.0));
        assert!(r.exact_by_turn && r.exact_by_run);
        // children claim more than the headline: reported as not exact, never hidden
        let mut v = base();
        v["safety"] = json!({"total": {"warned": 1}, "cells": [{"run": "r1", "turn": 1, "warned": 3}]});
        let r = &run(v).reconciliation["safety"];
        assert!(!r.exact_by_turn && !r.note.is_empty());
    }

    #[test]
    fn missing_source_is_no_data_everywhere() {
        let mut v = base();
        v["safety"] = json!({"missing": true});
        let o = run(v);
        assert!(o.nodes.iter().filter(|n| n.kind != "unattributed").all(|n| !n.signals["safety"].has_data));
    }

    #[test]
    fn savings_without_turn_attribution_say_so() {
        let mut v = base();
        v["cost"]["saved_by_turn"] = json!(false);
        let o = run(v);
        let c = sig(&o, "turn:1", "cost");
        assert!(!c.parts.contains_key("saved_tokens") && c.detail.contains("not recorded per turn"));
        assert!(sig(&o, "agent", "cost").parts.contains_key("saved_tokens"));
    }

    /// The input the Python gatherer builds for a run with a subagent (python/tests/test_run_signals.py `fixture()`), with
    /// the Runs list numbers as headlines: the agent chip must equal them, and children + unattributed == total.
    #[test]
    fn run_with_a_subagent_reconciles_with_the_runs_list_numbers() {
        let o = run(json!({
          "run_id": "R", "runs": [{"run_id": "R"}, {"run_id": "S"}],
          "turns": [{"turn": 1, "start": 1795946400.0, "end": 1795946700.0}, {"turn": 2, "start": 1795947000.0, "end": 1795947300.0}],
          "cost": {"total": {"usd": 4.0, "rows": 8, "saved": 1000},
                   "run_totals": {"R": {"usd": 2.0, "rows": 4, "saved": 700}, "S": {"usd": 2.0, "rows": 4, "saved": 300}},
                   "cells": [{"run": "R", "turn": 1, "usd": 1.5, "rows": 3}, {"run": "R", "turn": 2, "usd": 0.5, "rows": 1},
                             {"run": "S", "turn": 2, "usd": 2.0, "rows": 4}, {"run": "R", "turn": 1, "saved": 600},
                             {"run": "R", "turn": 2, "saved": 100}, {"run": "S", "turn": 2, "saved": 250}]},
          "safety": {"total": {"warned": 4, "blocked": 1},
                     "run_totals": {"R": {"warned": 3, "blocked": 1}, "S": {"warned": 1}},
                     "cells": [{"run": "R", "turn": 1, "warned": 2}, {"run": "R", "turn": 2, "blocked": 1}, {"run": "S", "turn": 2, "warned": 1}]},
          "enforcement": {"total": {"warned": 3, "blocked": 1},
                          "cells": [{"run": "R", "turn": 1, "warned": 2}, {"run": "R", "turn": 2, "blocked": 1}, {"run": "S", "turn": null, "warned": 1}]},
          "coverage": {"cells": [{"run": "R", "turn": 1, "requests": 3, "c_compression": 3, "c_guard": 3, "c_telemetry": 3, "c_all3": 3},
                                 {"run": "R", "turn": 2, "requests": 1, "c_guard": 1, "c_telemetry": 1},
                                 {"run": "S", "turn": 2, "requests": 4, "c_telemetry": 4}]},
          "incidents": [{"id": 7, "run": "R", "severity": "confirmed", "first": 1795946520.0, "last": 1795947120.0}]
        }));
        let un = |s: &str| o.nodes.iter().find(|n| n.id == "unattributed:turns").unwrap().signals[s].clone();
        // agent == Runs list: Warnings = warned + blocked over the family; Guard = guard view; Cost = lifetime
        assert_eq!(sig(&o, "agent", "safety").value, Some(5.0));
        assert_eq!(sig(&o, "agent", "enforcement").value, Some(4.0));
        assert_eq!(sig(&o, "agent", "cost").value, Some(4.0));
        assert_eq!(sig(&o, "agent", "cost").parts["saved_tokens"], 1000.0);
        // the turns
        assert_eq!((sig(&o, "turn:1", "safety").value, sig(&o, "turn:2", "safety").value), (Some(2.0), Some(2.0)));
        assert_eq!((sig(&o, "turn:1", "enforcement").value, sig(&o, "turn:2", "enforcement").value), (Some(2.0), Some(1.0)));
        assert_eq!(sig(&o, "turn:2", "cost").value, Some(2.5));
        // what the trace does not hold is shown, not dropped
        assert_eq!(un("safety").value, Some(1.0));
        assert_eq!(un("enforcement").value, Some(1.0));
        assert_eq!(un("cost").parts["saved_tokens"], 50.0);
        assert_eq!(sig(&o, "run:S", "safety").value, Some(1.0));
        // children + unattributed == total, for every additive signal and both partitions
        for name in ["safety", "enforcement", "cost"] {
            let r = &o.reconciliation[name];
            assert!(r.exact_by_turn && r.exact_by_run, "{name}: {r:?}");
            assert!((r.turn_sum.unwrap() + r.turn_unattributed.unwrap() - r.total.unwrap()).abs() < 1e-9);
            assert!((r.run_sum.unwrap() + r.run_unattributed.unwrap() - r.total.unwrap()).abs() < 1e-9);
        }
        // a divergence (the trace holds more than the counters) is flagged, never hidden
        let o = run(json!({"run_id": "R", "runs": [{"run_id": "R"}], "turns": [{"turn": 1}],
            "safety": {"total": {"warned": 0}, "run_totals": {"R": {"warned": 0}}, "cells": [{"run": "R", "turn": 1, "warned": 2}]}}));
        assert!(!o.reconciliation["safety"].exact_by_turn && !o.reconciliation["safety"].note.is_empty());
    }

    #[test]
    fn definitions_cover_all_six() {
        let o = run(base());
        for s in SIGNALS {
            assert!(!o.definitions[s].is_empty());
        }
    }
}
