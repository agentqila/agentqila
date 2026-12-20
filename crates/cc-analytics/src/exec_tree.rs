//! The execution tree of an embedded run (`exec` lifecycle events folded into nodes, edges, statuses, coverage and
//! rollups). A pure function over rows the caller loaded: no I/O, no clock.
//!
//! Rules (spec "Meaning of automatic instrumentation"):
//! - events are sorted by `(ts, event_id)` before folding and a repeated `event_id` is ignored, so duplicates and any
//!   arrival order give the same tree;
//! - a node is `incomplete` until a terminal phase is seen; the first terminal phase is sticky (a later `started` or
//!   `running` never overwrites it). Nodes with `attempt` numbers take their status from the final attempt;
//! - parentage is only what an event states (`parent_exec_id`, `links`). A parent that never arrives leaves the node
//!   under the synthetic [`UNATTACHED`] node with `missing_parent`; a parentless non-root node is an orphan, hung there
//!   too. An edge that would close a cycle is refused (counted in `coverage.cycle_refused`);
//! - cost is counted once per `request_id` and only on the node named by the usage row's `exec_id`. A row without a
//!   known cost makes the figure `partial`, never zero.
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

/// The id of the synthetic node that holds nodes with an unseen, absent or refused parent.
pub const UNATTACHED: &str = "unattached";

/// One `exec` lifecycle event (the stored record; scope and unknown keys are ignored).
#[derive(Debug, Clone, Deserialize)]
pub struct Event {
    /// Stable id of this event (dedup key).
    pub event_id: String,
    /// Event time, Unix ms.
    #[serde(default)]
    pub ts: u64,
    /// The execution this event is about.
    pub exec_id: String,
    /// `workflow|team|agent|model_call|tool|approval|custom`.
    #[serde(rename = "type")]
    pub ty: String,
    /// The lifecycle phase.
    pub phase: String,
    /// The primary parent execution.
    #[serde(default)]
    pub parent_exec_id: Option<String>,
    /// Dependency or handoff links.
    #[serde(default)]
    pub links: Vec<String>,
    /// The logical role.
    #[serde(default)]
    pub label: Option<String>,
    /// The retried operation.
    #[serde(default)]
    pub op_id: Option<String>,
    /// The attempt number under `op_id`.
    #[serde(default)]
    pub attempt: Option<u64>,
    /// `sdk|tool|workflow`.
    #[serde(default)]
    pub retry_layer: Option<String>,
    /// Short retry reason.
    #[serde(default)]
    pub retry_reason: Option<String>,
    /// Back-off before the next attempt.
    #[serde(default)]
    pub backoff_ms: Option<u64>,
    /// Error class name.
    #[serde(default)]
    pub error_class: Option<String>,
    /// How long it ran.
    #[serde(default)]
    pub duration_ms: Option<u64>,
    /// The physical model call.
    #[serde(default)]
    pub request_id: Option<String>,
    /// The `tool_decision` this execution follows.
    #[serde(default)]
    pub policy_request_id: Option<String>,
    /// The tool key.
    #[serde(default)]
    pub tool: Option<String>,
    /// `observed|explicit`.
    #[serde(default)]
    pub basis: Option<String>,
    /// Whether the decision was verified.
    #[serde(default)]
    pub decision_verified: Option<bool>,
}

/// One physical model call's usage row.
#[derive(Debug, Clone, Deserialize)]
pub struct Usage {
    /// The physical call (dedup key).
    pub request_id: String,
    /// The execution it belongs to (absent: unlinked).
    #[serde(default)]
    pub exec_id: Option<String>,
    /// Priced cost; absent means unknown.
    #[serde(default)]
    pub cost_usd: Option<f64>,
    /// Input tokens.
    #[serde(default)]
    pub input_tokens: u64,
    /// Output tokens.
    #[serde(default)]
    pub output_tokens: u64,
    /// `measured|inferred|unknown` (absent with a cost: measured).
    #[serde(default)]
    pub cost_basis: Option<String>,
}

/// One `tool_decision` row.
#[derive(Debug, Clone, Deserialize)]
pub struct Decision {
    /// The decision's request id.
    pub request_id: String,
    /// `allowed|withheld|unregistered|replaced`.
    #[serde(default)]
    pub outcome: Option<String>,
}

/// Usage figures of one node or subtree.
#[derive(Debug, Clone, Default, PartialEq, Serialize)]
pub struct UsageSum {
    /// Distinct physical calls.
    pub requests: u64,
    /// Input tokens.
    pub input_tokens: u64,
    /// Output tokens.
    pub output_tokens: u64,
    /// Sum of the known costs; null when there are calls and none has a known cost.
    pub cost_usd: Option<f64>,
    /// Calls whose cost is unknown (their cost is not in `cost_usd`).
    pub unknown_cost_requests: u64,
    /// True when `cost_usd` leaves out calls with unknown cost.
    pub partial: bool,
    /// `none|measured|inferred|unknown|partial` (any mixture is `partial`).
    pub cost_basis: String,
    #[serde(skip)]
    known_cost: f64,
    #[serde(skip)]
    known_requests: u64,
    #[serde(skip)]
    bases: [bool; 3],
}

impl UsageSum {
    fn add(&mut self, o: &UsageSum) {
        self.requests += o.requests;
        self.input_tokens += o.input_tokens;
        self.output_tokens += o.output_tokens;
        self.unknown_cost_requests += o.unknown_cost_requests;
        self.known_cost += o.known_cost;
        self.known_requests += o.known_requests;
        for i in 0..3 {
            self.bases[i] |= o.bases[i];
        }
        self.finish();
    }

    fn finish(&mut self) {
        self.cost_usd = if self.requests == 0 {
            Some(0.0)
        } else if self.known_requests == 0 {
            None
        } else {
            Some(self.known_cost)
        };
        self.partial = self.unknown_cost_requests > 0;
        let n = self.bases.iter().filter(|b| **b).count();
        self.cost_basis = match (n, self.bases) {
            (0, _) => "none",
            (1, [true, _, _]) => "measured",
            (1, [_, true, _]) => "inferred",
            (1, _) => "unknown",
            _ => "partial",
        }
        .into();
    }
}

/// One retry attempt of a node.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Attempt {
    /// The operation the attempts retry.
    pub op_id: Option<String>,
    /// The attempt number.
    pub attempt: u64,
    /// Terminal status of this attempt, else `incomplete`.
    pub status: String,
    /// `sdk|tool|workflow`.
    pub retry_layer: Option<String>,
    /// Short retry reason.
    pub retry_reason: Option<String>,
    /// Back-off.
    pub backoff_ms: Option<u64>,
    /// Error class.
    pub error_class: Option<String>,
    /// Duration; null for an attempt that never executed.
    pub duration_ms: Option<u64>,
    /// The physical model call.
    pub request_id: Option<String>,
    /// False when the attempt was only denied.
    pub executed: bool,
}

/// One step of an approval's history.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct ApprovalStep {
    /// `requested|approved|rejected|resumed|expired|...`.
    pub phase: String,
    /// When.
    pub ts: u64,
}

/// One execution.
#[derive(Debug, Clone, Serialize)]
pub struct Node {
    /// The execution id.
    pub exec_id: String,
    /// Its type.
    #[serde(rename = "type")]
    pub ty: String,
    /// Logical role.
    pub label: Option<String>,
    /// Effective parent (a seen execution, [`UNATTACHED`], or null for the root).
    pub parent: Option<String>,
    /// The parent the events stated (may be unseen or refused).
    pub stated_parent: Option<String>,
    /// The stated parent never arrived.
    pub missing_parent: bool,
    /// The stated parent edge would have closed a cycle.
    pub cycle_refused: bool,
    /// Terminal status, else `incomplete`.
    pub status: String,
    /// Whether the status is terminal.
    pub terminal: bool,
    /// Whether the thing ran (false when it was only denied).
    pub executed: bool,
    /// A later attempt succeeded after an earlier one failed.
    pub recovered_failure: bool,
    /// Retry attempts (only when events carry `attempt`).
    pub attempts: Vec<Attempt>,
    /// Approval history (approval nodes).
    pub approvals: Vec<ApprovalStep>,
    /// The latest approval decision phase: `requested|approved|rejected|expired`, `none` for any other node. Kept
    /// apart from `status` (the last phase), so a rejection stays a rejection after the run resumed.
    pub decision: String,
    /// An approval whose history contains `resumed`.
    pub resumed: bool,
    /// What the application reported the execution ended as, through an explicit lifecycle event (`basis: explicit`,
    /// phase `rejected`) on a non-approval node: `rejected`, else `none`. Never derived from approvals: the status
    /// stays the lifecycle fact (a workflow can return normally yet have been stopped by a rejection).
    pub outcome: String,
    /// Error class of the final failure.
    pub error_class: Option<String>,
    /// Duration of the final execution.
    pub duration_ms: Option<u64>,
    /// Earliest event time.
    pub first_ts: u64,
    /// Latest event time.
    pub last_ts: u64,
    /// The tool key.
    pub tool: Option<String>,
    /// The `tool_decision` it follows.
    pub policy_request_id: Option<String>,
    /// That decision's outcome when its row is present.
    pub policy_outcome: Option<String>,
    /// Whether the decision was verified.
    pub decision_verified: Option<bool>,
    /// `observed|explicit`.
    pub basis: String,
    /// The physical model call (model_call nodes).
    pub request_id: Option<String>,
    /// Usage attributed to this node.
    pub self_usage: UsageSum,
    /// Usage of this node and its descendants.
    pub rollup_usage: UsageSum,
}

/// A parent or link edge.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Edge {
    /// Source execution.
    pub from: String,
    /// Target execution.
    pub to: String,
    /// `parent` (from is the parent) or `link`.
    pub kind: String,
    /// Whether the other end is a seen execution.
    pub resolved: bool,
}

/// How much of the tree was observed to the end.
#[derive(Debug, Clone, Default, PartialEq, Serialize)]
pub struct Coverage {
    /// Executions seen.
    pub nodes: u64,
    /// With a terminal status.
    pub with_terminal: u64,
    /// Not terminal because the latest phase is `requested` or `waiting` (an intentional pause, e.g. for an
    /// approval), not a missing end. Still counted in `nodes - with_terminal`.
    pub waiting: u64,
    /// Paused segments (`paused_resumed`): ended `waiting`, and every approval recorded below them was resumed
    /// afterwards. Counted as ended (the run continued in the segment that answers the approval), not as waiting.
    pub resumed: u64,
    /// `with_terminal / nodes` (0 for an empty tree).
    pub ratio: f64,
    /// Parentless nodes other than the root.
    pub orphans: u64,
    /// Nodes whose stated parent never arrived.
    pub missing_parent: u64,
    /// Parent edges refused because they would close a cycle.
    pub cycle_refused: u64,
    /// Usage rows naming no seen execution.
    pub unlinked_usage: u64,
}

/// Whole-tree figures.
#[derive(Debug, Clone, Default, Serialize)]
pub struct Rollup {
    /// All linked usage, each physical call once.
    pub usage: UsageSum,
    /// Nodes per status.
    pub by_status: BTreeMap<String, u64>,
    /// Attempts across nodes.
    pub attempts: u64,
    /// Nodes that failed first and then succeeded.
    pub recovered_failures: u64,
    /// Nodes denied without running.
    pub denied: u64,
}

/// The reduced tree.
#[derive(Debug, Clone, Serialize)]
pub struct ExecTree {
    /// The root workflow (or the first parentless node), if any.
    pub root: Option<String>,
    /// Nodes by first event time, then id; [`UNATTACHED`] last when present.
    pub nodes: Vec<Node>,
    /// Parent and link edges.
    pub edges: Vec<Edge>,
    /// Completeness.
    pub coverage: Coverage,
    /// Totals.
    pub rollup: Rollup,
}

const TERMINAL: [&str; 6] = ["succeeded", "failed", "cancelled", "timed_out", "denied", "expired"];
const APPROVAL_OPEN: [&str; 5] = ["started", "running", "waiting", "requested", "incomplete"];

fn is_terminal(phase: &str) -> bool {
    TERMINAL.contains(&phase)
}

fn first<T>(evs: &[&Event], f: impl Fn(&Event) -> Option<T>) -> Option<T> {
    evs.iter().find_map(|e| f(e))
}

fn attempts_of(evs: &[&Event]) -> Vec<Attempt> {
    let mut groups: BTreeMap<(Option<String>, u64), Vec<&Event>> = BTreeMap::new();
    for e in evs {
        if let Some(a) = e.attempt {
            groups.entry((e.op_id.clone(), a)).or_default().push(e);
        }
    }
    groups
        .into_iter()
        .map(|((op_id, attempt), g)| {
            let term = g.iter().find(|e| is_terminal(&e.phase));
            let executed = g.iter().any(|e| e.phase != "denied");
            Attempt {
                op_id,
                attempt,
                status: term.map_or("incomplete", |e| e.phase.as_str()).to_string(),
                retry_layer: first(&g, |e| e.retry_layer.clone()),
                retry_reason: first(&g, |e| e.retry_reason.clone()),
                backoff_ms: first(&g, |e| e.backoff_ms),
                error_class: first(&g, |e| e.error_class.clone()),
                duration_ms: if executed { term.and_then(|e| e.duration_ms).or_else(|| first(&g, |e| e.duration_ms)) } else { None },
                request_id: first(&g, |e| e.request_id.clone()),
                executed,
            }
        })
        .collect()
}

/// Fold events, usage rows and tool decisions into the execution tree.
pub fn exec_tree(events: &[Event], usage: &[Usage], decisions: &[Decision]) -> ExecTree {
    // order-independent input: sort, then drop repeated event ids
    let mut sorted: Vec<&Event> = events.iter().collect();
    sorted.sort_by(|a, b| (a.ts, &a.event_id, &a.exec_id, &a.phase, a.attempt).cmp(&(b.ts, &b.event_id, &b.exec_id, &b.phase, b.attempt)));
    let mut seen_ids = HashSet::new();
    sorted.retain(|e| seen_ids.insert(e.event_id.as_str()));

    let mut by_exec: BTreeMap<&str, Vec<&Event>> = BTreeMap::new();
    for e in &sorted {
        by_exec.entry(e.exec_id.as_str()).or_default().push(e);
    }

    // usage: each physical call once, attributed only to the execution it names
    let mut rows: Vec<&Usage> = usage.iter().collect();
    rows.sort_by(|a, b| {
        (&a.request_id, a.exec_id.is_none(), a.cost_usd.is_none(), &a.exec_id)
            .cmp(&(&b.request_id, b.exec_id.is_none(), b.cost_usd.is_none(), &b.exec_id))
    });
    let mut seen_req = HashSet::new();
    rows.retain(|u| seen_req.insert(u.request_id.as_str()));
    let mut self_usage: HashMap<&str, UsageSum> = HashMap::new();
    let mut unlinked = 0u64;
    for u in rows {
        let Some(x) = u.exec_id.as_deref().filter(|x| by_exec.contains_key(x)) else {
            unlinked += 1;
            continue;
        };
        let s = self_usage.entry(x).or_default();
        s.requests += 1;
        s.input_tokens += u.input_tokens;
        s.output_tokens += u.output_tokens;
        let basis = u.cost_basis.as_deref().unwrap_or(if u.cost_usd.is_some() { "measured" } else { "unknown" });
        match (u.cost_usd, basis) {
            (Some(c), "measured" | "inferred") => {
                s.known_cost += c;
                s.known_requests += 1;
                s.bases[usize::from(basis == "inferred")] = true;
            }
            _ => {
                s.unknown_cost_requests += 1;
                s.bases[2] = true;
            }
        }
        s.finish();
    }

    let outcomes: HashMap<&str, &str> =
        decisions.iter().filter_map(|d| Some((d.request_id.as_str(), d.outcome.as_deref()?))).collect();

    // nodes
    let mut nodes: Vec<Node> = Vec::new();
    for (id, evs) in &by_exec {
        let ty = evs[0].ty.clone();
        let attempts = attempts_of(evs);
        let (mut status, terminal, recovered, error_class, duration_ms, approvals);
        let (mut decision, mut resumed) = ("none".to_string(), false);
        if ty == "approval" {
            let mut steps: Vec<ApprovalStep> = Vec::new();
            for e in evs {
                // a replayed callback repeats the last phase: one step
                if steps.last().is_none_or(|s| s.phase != e.phase) {
                    steps.push(ApprovalStep { phase: e.phase.clone(), ts: e.ts });
                }
            }
            let last = steps.last().map_or("incomplete", |s| s.phase.as_str());
            terminal = !APPROVAL_OPEN.contains(&last);
            status = if terminal { last.to_string() } else { "incomplete".to_string() };
            if let Some(d) = steps.iter().rev().find(|s| matches!(s.phase.as_str(), "requested" | "approved" | "rejected" | "expired")) {
                decision = d.phase.clone();
            }
            resumed = steps.iter().any(|s| s.phase == "resumed");
            recovered = false;
            error_class = first(evs, |e| e.error_class.clone());
            duration_ms = first(evs, |e| e.duration_ms);
            approvals = steps;
        } else if let Some(last) = attempts.iter().max_by_key(|a| a.attempt) {
            status = last.status.clone();
            terminal = is_terminal(&status);
            recovered = status == "succeeded" && attempts.iter().any(|a| matches!(a.status.as_str(), "failed" | "timed_out"));
            error_class = if matches!(status.as_str(), "failed" | "timed_out") { last.error_class.clone() } else { None };
            duration_ms = last.duration_ms;
            approvals = Vec::new();
        } else {
            let term = evs.iter().find(|e| is_terminal(&e.phase));
            status = term.map_or("incomplete", |e| e.phase.as_str()).to_string();
            terminal = term.is_some();
            recovered = false;
            error_class = term.and_then(|e| e.error_class.clone());
            duration_ms = term.and_then(|e| e.duration_ms);
            approvals = Vec::new();
        }
        // not ended, but the latest phase says it is paused on purpose: waiting, not a missing end
        if !terminal && matches!(evs.last().map(|e| e.phase.as_str()), Some("requested" | "waiting")) {
            status = "waiting".to_string();
        }
        let ty_is_approval = ty == "approval";
        let outcome = if evs.iter().any(|e| e.phase == "rejected" && e.basis.as_deref() == Some("explicit")) {
            "rejected".to_string()
        } else {
            "none".to_string()
        };
        let executed = evs.iter().any(|e| e.phase != "denied");
        let policy_request_id = first(evs, |e| e.policy_request_id.clone());
        let mut su = self_usage.get(id).cloned().unwrap_or_default();
        su.finish();
        nodes.push(Node {
            exec_id: id.to_string(),
            ty,
            label: first(evs, |e| e.label.clone()),
            parent: None,
            stated_parent: first(evs, |e| e.parent_exec_id.clone()),
            missing_parent: false,
            cycle_refused: false,
            status,
            terminal,
            executed,
            recovered_failure: recovered,
            attempts,
            approvals,
            decision,
            resumed,
            outcome: if ty_is_approval { "none".into() } else { outcome },
            error_class,
            duration_ms: if executed { duration_ms } else { None },
            first_ts: evs.iter().map(|e| e.ts).min().unwrap_or(0),
            last_ts: evs.iter().map(|e| e.ts).max().unwrap_or(0),
            tool: first(evs, |e| e.tool.clone()),
            policy_outcome: policy_request_id.as_deref().and_then(|p| outcomes.get(p)).map(|s| s.to_string()),
            policy_request_id,
            decision_verified: first(evs, |e| e.decision_verified),
            basis: first(evs, |e| e.basis.clone()).unwrap_or_else(|| "observed".into()),
            request_id: first(evs, |e| e.request_id.clone()),
            rollup_usage: su.clone(),
            self_usage: su,
        });
    }

    // parents: accept in id order, refusing any edge that would close a cycle
    let index: HashMap<String, usize> = nodes.iter().enumerate().map(|(i, n)| (n.exec_id.clone(), i)).collect();
    let mut accepted: Vec<Option<usize>> = vec![None; nodes.len()];
    let mut cycle_refused = 0u64;
    for i in 0..nodes.len() {
        // nodes are in id order (BTreeMap), so the refused edge is the same for any arrival order
        let Some(p) = nodes[i].stated_parent.clone() else { continue };
        let Some(&pi) = index.get(&p) else {
            nodes[i].missing_parent = true;
            continue;
        };
        let mut cur = Some(pi);
        let mut closes = false;
        while let Some(c) = cur {
            if c == i {
                closes = true;
                break;
            }
            cur = accepted[c];
        }
        if closes {
            nodes[i].cycle_refused = true;
            cycle_refused += 1;
        } else {
            accepted[i] = Some(pi);
        }
    }

    // root: the first parentless workflow, else the first parentless node with nothing wrong with its parent
    let mut roots: Vec<usize> = (0..nodes.len())
        .filter(|i| accepted[*i].is_none() && !nodes[*i].missing_parent && !nodes[*i].cycle_refused)
        .collect();
    roots.sort_by(|a, b| {
        (nodes[*a].ty != "workflow", nodes[*a].first_ts, &nodes[*a].exec_id).cmp(&(nodes[*b].ty != "workflow", nodes[*b].first_ts, &nodes[*b].exec_id))
    });
    let root = roots.first().copied();
    let (mut orphans, mut missing) = (0u64, 0u64);
    let mut hung = false;
    for i in 0..nodes.len() {
        match accepted[i] {
            Some(p) => nodes[i].parent = Some(nodes[p].exec_id.clone()),
            None if Some(i) == root => {}
            None => {
                if nodes[i].missing_parent {
                    missing += 1;
                } else if !nodes[i].cycle_refused {
                    orphans += 1;
                }
                nodes[i].parent = Some(UNATTACHED.into());
                hung = true;
            }
        }
    }

    // A segment that paused (latest phase waiting) and has approvals below it, every one answered by a later `resumed`
    // event, was continued by the segment that answers the approval: ended, not waiting. Only recorded parent edges
    // and approval histories are read.
    let mut last_waiting: Vec<bool> = vec![false; nodes.len()];
    let mut open: Vec<bool> = vec![false; nodes.len()];
    let mut answered: Vec<bool> = vec![false; nodes.len()];
    let mut waiting_since: Vec<u64> = vec![0; nodes.len()];
    for i in 0..nodes.len() {
        if nodes[i].ty != "approval" && !nodes[i].terminal && nodes[i].status == "waiting" {
            last_waiting[i] = true;
            waiting_since[i] = nodes[i].last_ts;
        }
    }
    for a in 0..nodes.len() {
        if nodes[a].ty != "approval" {
            continue;
        }
        let resumed_ts = nodes[a].approvals.iter().rev().find(|s| s.phase == "resumed").map(|s| s.ts);
        let mut cur = accepted[a];
        let mut hops = 0;
        while let Some(c) = cur {
            if last_waiting[c] {
                match resumed_ts {
                    Some(ts) if ts >= waiting_since[c] => {
                        answered[c] = true;
                    }
                    _ => open[c] = true,
                }
            }
            hops += 1;
            if hops > nodes.len() {
                break;
            }
            cur = accepted[c];
        }
    }
    let mut resumed_segments = 0u64;
    for i in 0..nodes.len() {
        if last_waiting[i] && answered[i] && !open[i] {
            nodes[i].status = "paused_resumed".into();
            nodes[i].terminal = true;
            resumed_segments += 1;
        }
    }

    // rollups: children before parents (BFS from the parentless nodes, folded in reverse)
    let mut kids: Vec<Vec<usize>> = vec![Vec::new(); nodes.len()];
    for (i, p) in accepted.iter().enumerate() {
        if let Some(p) = p {
            kids[*p].push(i);
        }
    }
    let mut bfs: Vec<usize> = (0..nodes.len()).filter(|i| accepted[*i].is_none()).collect();
    let mut h = 0;
    while h < bfs.len() {
        let c = bfs[h];
        bfs.extend(kids[c].iter().copied());
        h += 1;
    }
    for &c in bfs.iter().rev() {
        if let Some(p) = accepted[c] {
            let child = nodes[c].rollup_usage.clone();
            nodes[p].rollup_usage.add(&child);
        }
    }

    // totals
    let mut total = UsageSum::default();
    let mut rollup = Rollup::default();
    for n in &nodes {
        total.add(&n.self_usage);
        *rollup.by_status.entry(n.status.clone()).or_default() += 1;
        rollup.attempts += n.attempts.len() as u64;
        rollup.recovered_failures += u64::from(n.recovered_failure);
        rollup.denied += u64::from(n.status == "denied");
    }
    total.finish();
    rollup.usage = total;
    let n_nodes = nodes.len() as u64;
    let with_terminal = nodes.iter().filter(|n| n.terminal).count() as u64;
    let coverage = Coverage {
        nodes: n_nodes,
        with_terminal,
        waiting: nodes.iter().filter(|n| !n.terminal && n.status == "waiting").count() as u64,
        resumed: resumed_segments,
        ratio: if n_nodes == 0 { 0.0 } else { with_terminal as f64 / n_nodes as f64 },
        orphans,
        missing_parent: missing,
        cycle_refused,
        unlinked_usage: unlinked,
    };

    // edges
    let mut edges: Vec<Edge> = Vec::new();
    for n in &nodes {
        if let Some(p) = &n.parent {
            edges.push(Edge { from: p.clone(), to: n.exec_id.clone(), kind: "parent".into(), resolved: p != UNATTACHED });
        }
        let links: BTreeSet<&String> = by_exec[n.exec_id.as_str()].iter().flat_map(|e| e.links.iter()).collect();
        for l in links {
            edges.push(Edge { from: n.exec_id.clone(), to: l.clone(), kind: "link".into(), resolved: index.contains_key(l) });
        }
    }

    let root_id = root.map(|i| nodes[i].exec_id.clone());
    nodes.sort_by(|a, b| (a.first_ts, &a.exec_id).cmp(&(b.first_ts, &b.exec_id)));
    if hung {
        let mut u = UsageSum::default();
        u.finish();
        nodes.push(Node {
            exec_id: UNATTACHED.into(),
            ty: "unattached".into(),
            label: None,
            parent: None,
            stated_parent: None,
            missing_parent: false,
            cycle_refused: false,
            status: "incomplete".into(),
            terminal: false,
            executed: false,
            recovered_failure: false,
            attempts: Vec::new(),
            approvals: Vec::new(),
            decision: "none".into(),
            resumed: false,
            outcome: "none".into(),
            error_class: None,
            duration_ms: None,
            first_ts: 0,
            last_ts: 0,
            tool: None,
            policy_request_id: None,
            policy_outcome: None,
            decision_verified: None,
            basis: "observed".into(),
            request_id: None,
            self_usage: u.clone(),
            rollup_usage: u,
        });
    }
    ExecTree { root: root_id, nodes, edges, coverage, rollup }
}
