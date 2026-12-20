//! The debugger: breakpoints, per-session state and the held requests. No I/O and no clock: the host passes time in,
//! waits for the answer however it likes (an event, a poll) and carries out the [`Release`] it gets.
//!
//! A request is [`admit`](Debugger::admit)ted before it leaves for the provider. It passes, is refused, or is held
//! (`Paused`). The host then [`poll`](Debugger::poll)s the held id until it is released; an authorised caller
//! [`resolve`](Debugger::resolve)s it from another thread. Every state change appends a [`DebugEvent`] for the
//! audit trail ([`drain_events`](Debugger::drain_events)).
use crate::breakpoint::{should_pause, BreakReason, Breakpoint, Scope};
use crate::facts::{Mode, RequestFacts, SessionState};
use cc_rules::Prices;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{BTreeMap, HashMap};

/// What happens to a held request nobody resumed in time.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TimeoutAction {
    /// Refuse it with a clear message (fail closed).
    #[default]
    Reject,
    /// Forward it.
    Release,
}

/// Debugger settings.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Config {
    /// Off by default.
    pub enabled: bool,
    /// Seconds a request may be held (default 120, shorter than typical client timeouts).
    pub timeout_s: f64,
    /// What happens at the timeout.
    pub on_timeout: TimeoutAction,
    /// Most requests held at once; one more is refused.
    pub max_paused: usize,
}

impl Default for Config {
    fn default() -> Self {
        Config { enabled: false, timeout_s: 120.0, on_timeout: TimeoutAction::Reject, max_paused: 8 }
    }
}

/// Who a request belongs to, as the host knows it (for authorisation, not for conditions).
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct HoldCtx {
    /// The run's owner (principal id).
    pub owner: String,
    /// The workspace.
    pub workspace: String,
    /// The namespace the run is assigned to (empty: unknown).
    pub namespace: String,
}

/// The answer to "may this request leave?".
#[derive(Debug, Clone, PartialEq)]
pub enum Admission {
    /// Forward it.
    Pass,
    /// Hold it: poll this id.
    Hold {
        /// The held id.
        id: String,
        /// Why.
        reason: BreakReason,
    },
    /// Refuse it.
    Reject {
        /// A short code (`debug_stopped`, `debug_limit`).
        code: &'static str,
        /// For the client, in plain words.
        message: String,
    },
}

/// What a caller does to a held request.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Action {
    /// Forward it; run until the next matching break.
    Continue,
    /// Forward it; hold the next request of the session.
    Step,
    /// Forward it as edited by the caller. The host must re-run redaction and the secret guard on the edit first.
    EditContinue,
    /// Refuse it.
    Reject,
    /// Refuse it and stop the session (a checkpoint is requested in the audit event).
    Stop,
}

impl Action {
    /// The name used in audit rows.
    pub fn audit_kind(self) -> &'static str {
        match self {
            Action::Continue => "resume",
            Action::Step => "step",
            Action::EditContinue => "edit",
            Action::Reject => "reject",
            Action::Stop => "stop",
        }
    }
}

/// What the host does with a held request once released.
#[derive(Debug, Clone, PartialEq)]
pub enum Release {
    /// Send it upstream.
    Forward {
        /// The body was edited by the caller.
        edited: bool,
    },
    /// Refuse it.
    Reject {
        /// A short code.
        code: &'static str,
        /// For the client.
        message: String,
    },
}

/// The authorisation decision the caller already got from [`crate::authorize`].
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Authz {
    /// Allowed or not.
    pub allowed: bool,
    /// Why (`owner`, `grant`, `org_admin`, `no_grant`, ...).
    pub reason: String,
}

/// Why a resolve did not happen.
#[derive(Debug, Clone, PartialEq)]
pub enum ResolveError {
    /// No such held request (never held, or already released).
    NotFound,
    /// The caller may not.
    Unauthorised(String),
}

/// The state of waiting for a held request.
#[derive(Debug, Clone, PartialEq)]
pub enum Poll {
    /// Still held; wait at most this long, then poll again.
    Waiting {
        /// Seconds to the timeout.
        remaining_s: f64,
    },
    /// Released: carry it out. The id is gone.
    Released(Release),
    /// Unknown id.
    Gone,
}

/// One audit-worthy change. Ids, names and numbers only.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct DebugEvent {
    /// Epoch seconds the host passed.
    pub at: f64,
    /// `pause`, `resume`, `step`, `edit`, `reject`, `stop`, `timeout`, `denied`, `limit`, `breakpoints`, `clear_stop`, `config`, `refused`.
    pub kind: String,
    /// Who (principal id); `system` for the debugger itself.
    pub actor: String,
    /// The session.
    pub session: String,
    /// The run.
    pub run_id: String,
    /// The held id.
    pub held_id: String,
    /// The decision reason (authorisation reason, or why the debugger acted).
    pub reason: String,
    /// More ids and numbers.
    pub detail: Value,
}

#[derive(Debug, Clone)]
struct Held {
    id: String,
    facts: RequestFacts,
    ctx: HoldCtx,
    reason: BreakReason,
    since: f64,
    deadline: f64,
    est_cost: f64,
    session_cost: f64,
    decision: Option<Release>,
    /// How it was decided: `resume`, `step`, `edit`, `reject`, `stop` or `timeout` (empty while held).
    outcome: &'static str,
}

/// Who may be asked about a breakpoint change or a held request.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Target {
    /// The workspace.
    pub workspace: String,
    /// The namespace of the run; `None` is the organization.
    pub namespace: Option<String>,
    /// The run's owner, when it is a run-level target.
    pub owner: Option<String>,
}

/// The debugger.
#[derive(Debug)]
pub struct Debugger {
    cfg: Config,
    breakpoints: Vec<Breakpoint>,
    sessions: HashMap<String, SessionState>,
    held: BTreeMap<u64, Held>,
    next_id: u64,
    prices: Prices,
    events: Vec<DebugEvent>,
    /// Handoff checkpoint drafts made by a stop, by held id, until the host takes them.
    checkpoints: BTreeMap<String, Value>,
    /// Trace steps of released requests, by held id, until the host takes them.
    steps: BTreeMap<String, Value>,
}

const MAX_PENDING: usize = 1024;
const MAX_SESSIONS: usize = 4096;

impl Default for Debugger {
    fn default() -> Self {
        Debugger::new(Config::default())
    }
}

impl Debugger {
    /// A debugger with settings and the default price table.
    pub fn new(cfg: Config) -> Self {
        Debugger {
            cfg,
            breakpoints: Vec::new(),
            sessions: HashMap::new(),
            held: BTreeMap::new(),
            next_id: 1,
            prices: Prices::default(),
            events: Vec::new(),
            checkpoints: BTreeMap::new(),
            steps: BTreeMap::new(),
        }
    }

    /// The settings.
    pub fn config(&self) -> &Config {
        &self.cfg
    }

    /// Replaces the settings. Turning debug mode off releases nothing by itself: held requests still time out or are
    /// resolved. Sessions that were stepping or stopped go back to running.
    pub fn set_config(&mut self, cfg: Config, actor: &str, reason: &str, now: f64) {
        if !cfg.enabled {
            for s in self.sessions.values_mut() {
                s.mode = Mode::Running;
            }
        }
        self.events.push(event(now, "config", actor, "", "", "", reason, json!({"enabled": cfg.enabled,
            "timeout_s": cfg.timeout_s, "on_timeout": cfg.on_timeout, "max_paused": cfg.max_paused})));
        self.cfg = cfg;
    }

    /// The breakpoints.
    pub fn breakpoints(&self) -> &[Breakpoint] {
        &self.breakpoints
    }

    /// Replaces the breakpoints (already validated by [`crate::parse`]) and clears the stop of `clear_stop` sessions.
    pub fn set_breakpoints(&mut self, list: Vec<Breakpoint>, clear_stop: &[String], actor: &str, reason: &str, now: f64) {
        let ids: Vec<&str> = list.iter().map(|b| b.id.as_str()).collect();
        self.events.push(event(now, "breakpoints", actor, "", "", "", reason, json!({"ids": ids, "count": list.len()})));
        for key in clear_stop {
            if let Some(s) = self.sessions.get_mut(key) {
                if s.mode == Mode::Stopped {
                    s.mode = Mode::Running;
                    let run = s.run_id.clone();
                    self.events.push(event(now, "clear_stop", actor, key, &run, "", reason, json!({})));
                }
            }
        }
        self.breakpoints = list;
    }

    /// The people to ask before `list` replaces the breakpoints (and `clear_stop` is cleared): the organization for an
    /// `all` or `agent` break or an unknown run or session, else the run's namespace.
    pub fn breakpoint_targets(&self, list: &[Breakpoint], clear_stop: &[String]) -> Vec<Target> {
        let org = |ws: &str| Target { workspace: ws.to_string(), namespace: None, owner: None };
        let of = |s: &SessionState| Target {
            workspace: s.workspace.clone(),
            namespace: Some(s.namespace.clone()).filter(|n| !n.is_empty()),
            owner: Some(s.owner.clone()).filter(|o| !o.is_empty()),
        };
        let mut out: Vec<Target> = Vec::new();
        let mut add = |t: Target| {
            if !out.contains(&t) {
                out.push(t);
            }
        };
        for b in list {
            match &b.scope {
                Scope::All | Scope::Agent(_) => add(org("")),
                Scope::Session(k) => add(self.sessions.get(k).map(of).unwrap_or_else(|| org(""))),
                Scope::Run(id) => add(self.sessions.values().find(|s| &s.run_id == id).map(of).unwrap_or_else(|| org(""))),
            }
        }
        for k in clear_stop {
            add(self.sessions.get(k).map(of).unwrap_or_else(|| org("")));
        }
        out
    }

    /// Decides whether the request may leave.
    pub fn admit(&mut self, req: &RequestFacts, ctx: &HoldCtx, now: f64) -> Admission {
        if !self.cfg.enabled {
            return Admission::Pass;
        }
        if !self.sessions.contains_key(&req.session) && self.sessions.len() >= MAX_SESSIONS {
            // bounded memory: forget sessions that are idle and running (nothing held for them)
            let busy: Vec<String> = self.held.values().map(|h| h.facts.session.clone()).collect();
            self.sessions.retain(|k, s| s.mode != Mode::Running || busy.contains(k));
        }
        let est = req.est_cost_usd(&self.prices);
        let s = self.sessions.entry(req.session.clone()).or_default();
        if !ctx.owner.is_empty() {
            s.owner = ctx.owner.clone();
        }
        if !ctx.workspace.is_empty() {
            s.workspace = ctx.workspace.clone();
        }
        if !ctx.namespace.is_empty() {
            s.namespace = ctx.namespace.clone();
        }
        s.run_id = req.run_id.clone();
        if s.mode == Mode::Stopped {
            let (sess, run) = (req.session.clone(), req.run_id.clone());
            self.events.push(event(now, "refused", "system", &sess, &run, "", "session_stopped", json!({})));
            return Admission::Reject {
                code: "debug_stopped",
                message: "AgentQila debug mode: this session was stopped by a debugger. Ask an authorised user to clear the stop.".into(),
            };
        }
        let why = if s.mode == Mode::Stepping {
            Some(BreakReason::step())
        } else {
            should_pause(&self.breakpoints, req, s, &self.prices)
        };
        let Some(reason) = why else {
            s.requests += 1;
            s.turns = s.turns.max(req.turn);
            s.cost_usd += est;
            return Admission::Pass;
        };
        let session_cost = s.cost_usd + est;
        s.turns = s.turns.max(req.turn);
        if self.held.len() >= self.cfg.max_paused {
            let (sess, run) = (req.session.clone(), req.run_id.clone());
            let max = self.cfg.max_paused;
            self.events.push(event(now, "limit", "system", &sess, &run, "", "max_paused", json!({"max_paused": max})));
            return Admission::Reject {
                code: "debug_limit",
                message: format!("AgentQila debug mode: {max} requests are already paused; this one was refused instead of queued."),
            };
        }
        let n = self.next_id;
        self.next_id += 1;
        let id = format!("dbg_{n}");
        self.events.push(event(
            now,
            "pause",
            "system",
            &req.session,
            &req.run_id,
            &id,
            &reason.kind,
            json!({"breakpoint": reason.breakpoint_id, "agent": req.agent, "turn": req.turn, "bytes_sent": req.bytes_sent}),
        ));
        self.held.insert(
            n,
            Held {
                id: id.clone(),
                facts: req.clone(),
                ctx: ctx.clone(),
                reason: reason.clone(),
                since: now,
                deadline: now + self.cfg.timeout_s.max(0.0),
                est_cost: est,
                session_cost,
                decision: None,
                outcome: "",
            },
        );
        Admission::Hold { id, reason }
    }

    fn key(id: &str) -> Option<u64> {
        id.strip_prefix("dbg_")?.parse().ok()
    }

    /// Who to ask before resolving or reading a held request; `None` for an unknown id.
    pub fn target_of(&self, id: &str) -> Option<Target> {
        let h = self.held.get(&Self::key(id)?)?;
        Some(Target {
            workspace: h.ctx.workspace.clone(),
            namespace: Some(h.ctx.namespace.clone()).filter(|n| !n.is_empty()),
            owner: Some(h.ctx.owner.clone()).filter(|o| !o.is_empty()),
        })
    }

    /// Everything held, oldest first, as content-free views (`content` is included only when asked for).
    pub fn list(&self, now: f64, include_content: bool) -> Vec<Value> {
        self.held.values().map(|h| self.view(h, now, include_content)).collect()
    }

    /// The targets of every held request (for reading only the ones a caller may see).
    pub fn held_targets(&self) -> Vec<(String, Target)> {
        self.held
            .values()
            .filter_map(|h| self.target_of(&h.id).map(|t| (h.id.clone(), t)))
            .collect()
    }

    /// One held request's view.
    pub fn view_of(&self, id: &str, now: f64, include_content: bool) -> Option<Value> {
        self.held.get(&Self::key(id)?).map(|h| self.view(h, now, include_content))
    }

    fn view(&self, h: &Held, now: f64, include_content: bool) -> Value {
        let f = &h.facts;
        let saved = if f.bytes_original > 0 { (f.bytes_original - f.bytes_sent) as f64 * 100.0 / f.bytes_original as f64 } else { 0.0 };
        let mut v = json!({
            "id": h.id, "session": f.session, "run_id": f.run_id, "agent": f.agent, "model": f.model, "turn": f.turn,
            "held_for_s": (now - h.since).max(0.0), "timeout_in_s": (h.deadline - now).max(0.0),
            "reason": h.reason, "bytes_original": f.bytes_original, "bytes_sent": f.bytes_sent,
            "saved_pct": (saved * 10.0).round() / 10.0, "est_input_tokens": f.input_tokens_est(),
            "est_cost_usd": h.est_cost, "session_cost_usd": h.session_cost, "cost_is_estimate": true,
            "guard_verdict": if f.guard_verdict.is_empty() { "ok" } else { f.guard_verdict.as_str() },
            "guard_rules": f.guard_rules, "tool_name": f.tool_name, "tool_results": f.tool_results,
            "body_hash": f.body_hash, "state": "paused",
        });
        if include_content {
            if let (Some(text), Some(o)) = (&f.content, v.as_object_mut()) {
                o.insert("content".into(), json!(text));
            }
        }
        v
    }

    /// Resolves a held request. The caller's authorisation is passed in; a denial is recorded and changes nothing.
    pub fn resolve(&mut self, id: &str, action: Action, actor: &str, authz: &Authz, now: f64) -> Result<(), ResolveError> {
        let Some(k) = Self::key(id) else { return Err(ResolveError::NotFound) };
        let Some(h) = self.held.get(&k) else { return Err(ResolveError::NotFound) };
        let (session, run) = (h.facts.session.clone(), h.facts.run_id.clone());
        if !authz.allowed {
            self.events.push(event(now, "denied", actor, &session, &run, id, &authz.reason, json!({"action": action.audit_kind()})));
            return Err(ResolveError::Unauthorised(authz.reason.clone()));
        }
        let release = match action {
            Action::Continue | Action::Step => Release::Forward { edited: false },
            Action::EditContinue => Release::Forward { edited: true },
            Action::Reject => Release::Reject { code: "debug_rejected", message: "AgentQila debug mode: this request was rejected by a debugger.".into() },
            Action::Stop => Release::Reject { code: "debug_stopped", message: "AgentQila debug mode: this session was stopped by a debugger.".into() },
        };
        if let Some(h) = self.held.get_mut(&k) {
            h.decision = Some(release);
            h.outcome = action.audit_kind();
        }
        let mode = match action {
            Action::Continue | Action::EditContinue => Some(Mode::Running),
            Action::Step => Some(Mode::Stepping),
            Action::Stop => Some(Mode::Stopped),
            Action::Reject => None,
        };
        if let (Some(m), Some(s)) = (mode, self.sessions.get_mut(&session)) {
            s.mode = m;
        }
        if action == Action::Stop {
            // the rest of the session's held requests go with it
            for other in self.held.values_mut().filter(|o| o.facts.session == session && o.decision.is_none()) {
                other.outcome = "stop";
                other.decision = Some(Release::Reject {
                    code: "debug_stopped",
                    message: "AgentQila debug mode: this session was stopped by a debugger.".into(),
                });
            }
        }
        if action == Action::Stop {
            if let Some(draft) = self.held.get(&k).map(|h| self.checkpoint_draft(h, actor, now)) {
                cap(&mut self.checkpoints);
                self.checkpoints.insert(id.to_string(), json!({"draft": draft, "session": session, "run_id": run}));
            }
        }
        let detail = if action == Action::Stop { json!({"checkpoint": true}) } else { json!({}) };
        self.events.push(event(now, action.audit_kind(), actor, &session, &run, id, &authz.reason, detail));
        Ok(())
    }

    /// Waits for a held request: its release once resolved or timed out.
    pub fn poll(&mut self, id: &str, now: f64) -> Poll {
        let Some(k) = Self::key(id) else { return Poll::Gone };
        let Some(h) = self.held.get(&k) else { return Poll::Gone };
        let release = match &h.decision {
            Some(r) => r.clone(),
            None if now >= h.deadline => {
                let rel = match self.cfg.on_timeout {
                    TimeoutAction::Reject => Release::Reject {
                        code: "debug_timeout",
                        message: format!(
                            "AgentQila debug mode: no one resumed this request within {} s, so it was refused.",
                            self.cfg.timeout_s
                        ),
                    },
                    TimeoutAction::Release => Release::Forward { edited: false },
                };
                if let Some(h) = self.held.get_mut(&k) {
                    h.outcome = "timeout";
                }
                let h = &self.held[&k];
                let (sess, run, held_s) = (h.facts.session.clone(), h.facts.run_id.clone(), now - h.since);
                let how = if matches!(rel, Release::Forward { .. }) { "released" } else { "rejected" };
                self.events.push(event(now, "timeout", "system", &sess, &run, id, how, json!({"held_s": held_s})));
                rel
            }
            None => return Poll::Waiting { remaining_s: h.deadline - now },
        };
        if let Some(h) = self.held.remove(&k) {
            let step = trace_step(&h, &release, now);
            cap(&mut self.steps);
            self.steps.insert(h.id.clone(), step);
            if matches!(release, Release::Forward { .. }) {
                if let Some(s) = self.sessions.get_mut(&h.facts.session) {
                    s.requests += 1;
                    s.cost_usd += h.est_cost;
                }
            }
        }
        Poll::Released(release)
    }

    fn checkpoint_draft(&self, h: &Held, actor: &str, now: f64) -> Value {
        let f = &h.facts;
        let s = self.sessions.get(&f.session);
        let facts = json!({
            "kind": "debug_stop_checkpoint", "session": f.session, "run_id": f.run_id, "agent": f.agent, "model": f.model,
            "client": f.client, "turn": f.turn, "bytes_original": f.bytes_original, "bytes_sent": f.bytes_sent,
            "tools_count": f.tools_count, "tool_name": f.tool_name, "tool_results": f.tool_results,
            "guard_verdict": f.guard_verdict, "guard_rules": f.guard_rules, "body_hash": f.body_hash,
            "break_kind": h.reason.kind, "breakpoint": h.reason.breakpoint_id, "held_s": (now - h.since).max(0.0),
            "stopped_by": actor, "session_requests": s.map_or(0, |s| s.requests), "session_turns": s.map_or(0, |s| s.turns),
            "session_cost_usd_estimate": s.map_or(0.0, |s| s.cost_usd), "at": now,
        });
        json!({
            "package_id": format!("dbgchk-{}-{}", h.id, now.max(0.0) as u64),
            "sender": "cc-debug",
            "recipients": [id_safe(actor)],
            "ttl_s": 7 * 24 * 3600,
            "items": [{
                "id": format!("debug-stop-{}", h.id), "source_type": "debug", "source_name": "stop_checkpoint",
                "form": "derived", "content": facts.to_string(),
                "restrictions": {"labels": [], "original_content": true, "export": false},
                "parent_ids": [], "transformations": ["debug:facts_only"], "received_via": [],
            }],
        })
    }

    /// The handoff draft a stop of `id` made, as `{draft, session, run_id}` (`draft` is a `cc-handoff-gov`
    /// `PackageDraft`: ids, numbers and names only, never message text). Taken once.
    pub fn take_checkpoint_draft(&mut self, id: &str) -> Option<Value> {
        self.checkpoints.remove(id)
    }

    /// The trace step of a released request (`debug_hold`), taken once: `{component, action, decision, duration_ms,
    /// detail}`; ids, numbers and codes only.
    pub fn take_trace_step(&mut self, id: &str) -> Option<Value> {
        self.steps.remove(id)
    }

    /// Records the outcome of the checkpoint a stop asked for: sealed (`code` empty) or why not.
    #[allow(clippy::too_many_arguments)]
    pub fn record_checkpoint(&mut self, held_id: &str, session: &str, run_id: &str, actor: &str, package_id: &str, code: &str, now: f64) {
        let ok = code.is_empty();
        let reason = if ok { "sealed" } else { code };
        self.events.push(event(now, "checkpoint", actor, session, run_id, held_id, reason, json!({"ok": ok, "package_id": package_id})));
    }

    /// The state of a session, if the debugger has seen it.
    pub fn session(&self, key: &str) -> Option<&SessionState> {
        self.sessions.get(key)
    }

    /// Takes the audit events recorded since the last call.
    pub fn drain_events(&mut self) -> Vec<DebugEvent> {
        std::mem::take(&mut self.events)
    }

    /// Records a denial the host decided before reaching a held request (a breakpoint change, a read).
    pub fn record_denied(&mut self, actor: &str, what: &str, reason: &str, now: f64) {
        self.events.push(event(now, "denied", actor, "", "", "", reason, json!({"action": what})));
    }
}

fn cap<T>(m: &mut BTreeMap<String, T>) {
    while m.len() >= MAX_PENDING {
        let Some(k) = m.keys().next().cloned() else { break };
        m.remove(&k);
    }
}

/// An id the handoff package accepts (`[A-Za-z0-9._:~@+-]`, 1-128).
fn id_safe(s: &str) -> String {
    let t: String = s.chars().map(|c| if c.is_ascii_alphanumeric() || "._:~@+-".contains(c) { c } else { '_' }).take(128).collect();
    if t.is_empty() {
        "unknown".into()
    } else {
        t
    }
}

/// The `debug_hold` trace step of a released request: forwarded is `applied` (the stage held the request), refused is
/// `blocked`. Content-free.
fn trace_step(h: &Held, release: &Release, now: f64) -> Value {
    let held_s = (now - h.since).max(0.0);
    let (action, how) = match (release, h.outcome) {
        (Release::Forward { .. }, "timeout") => ("applied", "released at timeout"),
        (Release::Forward { .. }, "step") => ("applied", "continued one step"),
        (Release::Forward { .. }, _) => ("applied", "continued"),
        (Release::Reject { .. }, "timeout") => ("blocked", "refused at timeout"),
        (Release::Reject { .. }, "stop") => ("blocked", "session stopped"),
        (Release::Reject { .. }, _) => ("blocked", "rejected"),
    };
    json!({
        "component": "debug_hold", "action": action,
        "decision": format!("held {:.0} s ({}): {}", held_s, h.reason.kind, how),
        "duration_ms": held_s * 1000.0,
        "detail": {"held_s": held_s, "outcome": if h.outcome.is_empty() { "released" } else { h.outcome }, "reason": h.reason.kind,
                   "breakpoint": h.reason.breakpoint_id, "held_id": h.id},
    })
}

#[allow(clippy::too_many_arguments)]
fn event(at: f64, kind: &str, actor: &str, session: &str, run_id: &str, held_id: &str, reason: &str, detail: Value) -> DebugEvent {
    DebugEvent {
        at,
        kind: kind.into(),
        actor: actor.into(),
        session: session.into(),
        run_id: run_id.into(),
        held_id: held_id.into(),
        reason: reason.into(),
        detail,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::breakpoint::parse;

    fn on(cfg: Config) -> Debugger {
        Debugger::new(Config { enabled: true, ..cfg })
    }

    fn req(n: i64) -> RequestFacts {
        RequestFacts {
            run_id: "r1".into(),
            session: "s1".into(),
            model: "claude-opus-5".into(),
            turn: n,
            bytes_original: 50_000,
            bytes_sent: 40_000,
            ..Default::default()
        }
    }

    fn all() -> Vec<Breakpoint> {
        parse(r#"[{"id":"all","scope":"all","on":"every_request"}]"#).unwrap()
    }

    fn ok() -> Authz {
        Authz { allowed: true, reason: "grant".into() }
    }

    fn hold(d: &mut Debugger, n: i64, now: f64) -> String {
        match d.admit(&req(n), &HoldCtx::default(), now) {
            Admission::Hold { id, .. } => id,
            other => panic!("expected a hold, got {other:?}"),
        }
    }

    #[test]
    fn off_by_default_passes_everything_and_keeps_no_state() {
        let mut d = Debugger::default();
        d.set_breakpoints(all(), &[], "a", "t", 0.0);
        assert_eq!(d.admit(&req(1), &HoldCtx::default(), 1.0), Admission::Pass);
        assert!(d.list(1.0, false).is_empty());
        assert!(d.session("s1").is_none());
    }

    #[test]
    fn a_matching_request_is_held_and_listed_without_content() {
        let mut d = on(Config::default());
        d.set_breakpoints(all(), &[], "a", "t", 0.0);
        let mut r = req(1);
        r.content = Some("secret prompt text".into());
        let Admission::Hold { id, reason } = d.admit(&r, &HoldCtx::default(), 10.0) else { panic!() };
        assert_eq!(reason.breakpoint_id, "all");
        let list = d.list(12.0, false);
        assert_eq!(list.len(), 1);
        assert_eq!(list[0]["id"], id);
        assert_eq!(list[0]["held_for_s"], 2.0);
        assert!(!list[0].to_string().contains("secret prompt text"), "content must be off by default");
        assert!(d.list(12.0, true)[0].to_string().contains("secret prompt text"));
        assert_eq!(list[0]["saved_pct"], 20.0);
    }

    #[test]
    fn continue_releases_and_runs_until_the_next_matching_break() {
        let mut d = on(Config::default());
        let bps = parse(r#"[{"id":"t3","scope":"all","on":"when","when":{"metric":"session.turns","op":">=","value":3}}]"#).unwrap();
        d.set_breakpoints(bps, &[], "a", "t", 0.0);
        assert_eq!(d.admit(&req(1), &HoldCtx::default(), 1.0), Admission::Pass);
        assert_eq!(d.admit(&req(2), &HoldCtx::default(), 2.0), Admission::Pass);
        let id = hold(&mut d, 3, 3.0);
        d.resolve(&id, Action::Continue, "u", &ok(), 4.0).unwrap();
        assert_eq!(d.poll(&id, 4.0), Poll::Released(Release::Forward { edited: false }));
        // continue does not skip the break for later requests that still match it
        assert!(matches!(d.admit(&req(4), &HoldCtx::default(), 5.0), Admission::Hold { .. }));
        assert_eq!(d.session("s1").unwrap().requests, 3);
    }

    #[test]
    fn step_lets_exactly_one_request_through_then_holds_again() {
        let mut d = on(Config::default());
        d.set_breakpoints(all(), &[], "a", "t", 0.0);
        let id = hold(&mut d, 1, 1.0);
        d.resolve(&id, Action::Step, "u", &ok(), 2.0).unwrap();
        assert_eq!(d.poll(&id, 2.0), Poll::Released(Release::Forward { edited: false }));
        // no breakpoints left: only the step arms the next hold
        d.set_breakpoints(vec![], &[], "a", "t", 2.5);
        let Admission::Hold { id: next, reason } = d.admit(&req(2), &HoldCtx::default(), 3.0) else { panic!("second request must be held") };
        assert_eq!(reason.kind, "step");
        d.resolve(&next, Action::Continue, "u", &ok(), 4.0).unwrap();
        assert!(matches!(d.poll(&next, 4.0), Poll::Released(_)));
        assert_eq!(d.admit(&req(3), &HoldCtx::default(), 5.0), Admission::Pass, "continue leaves stepping");
    }

    #[test]
    fn step_repeatedly_walks_one_request_at_a_time() {
        let mut d = on(Config::default());
        d.set_breakpoints(all(), &[], "a", "t", 0.0);
        let mut id = hold(&mut d, 1, 0.0);
        for turn in 2..6 {
            d.resolve(&id, Action::Step, "u", &ok(), turn as f64).unwrap();
            assert!(matches!(d.poll(&id, turn as f64), Poll::Released(Release::Forward { .. })));
            id = hold(&mut d, turn, turn as f64);
        }
        assert_eq!(d.list(9.0, false).len(), 1, "never more than the one request in hand");
    }

    #[test]
    fn reject_refuses_and_leaves_the_session_alone() {
        let mut d = on(Config::default());
        d.set_breakpoints(all(), &[], "a", "t", 0.0);
        let id = hold(&mut d, 1, 1.0);
        d.resolve(&id, Action::Reject, "u", &ok(), 2.0).unwrap();
        let Poll::Released(Release::Reject { code, .. }) = d.poll(&id, 2.0) else { panic!() };
        assert_eq!(code, "debug_rejected");
        assert_eq!(d.session("s1").unwrap().requests, 0, "a refused request did not leave");
        assert!(matches!(d.admit(&req(2), &HoldCtx::default(), 3.0), Admission::Hold { .. }), "the break still holds");
    }

    #[test]
    fn stop_refuses_the_session_until_cleared_and_asks_for_a_checkpoint() {
        let mut d = on(Config { max_paused: 8, ..Config::default() });
        d.set_breakpoints(all(), &[], "a", "t", 0.0);
        let first = hold(&mut d, 1, 1.0);
        let sibling = hold(&mut d, 2, 1.5);
        d.drain_events();
        d.resolve(&first, Action::Stop, "u", &ok(), 2.0).unwrap();
        let ev = d.drain_events();
        assert_eq!(ev[0].kind, "stop");
        assert_eq!(ev[0].detail["checkpoint"], true);
        assert!(matches!(d.poll(&first, 2.0), Poll::Released(Release::Reject { code: "debug_stopped", .. })));
        assert!(matches!(d.poll(&sibling, 2.0), Poll::Released(Release::Reject { code: "debug_stopped", .. })), "the session's other held request goes too");
        assert!(matches!(d.admit(&req(3), &HoldCtx::default(), 3.0), Admission::Reject { code: "debug_stopped", .. }));
        d.set_breakpoints(all(), &["s1".to_string()], "admin", "t", 4.0);
        assert!(matches!(d.admit(&req(4), &HoldCtx::default(), 5.0), Admission::Hold { .. }), "cleared: back to the break");
    }

    #[test]
    fn edit_continue_forwards_marked_as_edited() {
        let mut d = on(Config::default());
        d.set_breakpoints(all(), &[], "a", "t", 0.0);
        let id = hold(&mut d, 1, 1.0);
        d.resolve(&id, Action::EditContinue, "u", &ok(), 2.0).unwrap();
        assert_eq!(d.poll(&id, 2.0), Poll::Released(Release::Forward { edited: true }));
    }

    #[test]
    fn waiting_reports_the_time_left_then_the_timeout_rejects_by_default() {
        let mut d = on(Config { timeout_s: 30.0, ..Config::default() });
        d.set_breakpoints(all(), &[], "a", "t", 0.0);
        let id = hold(&mut d, 1, 100.0);
        assert_eq!(d.poll(&id, 110.0), Poll::Waiting { remaining_s: 20.0 });
        let Poll::Released(Release::Reject { code, message }) = d.poll(&id, 130.0) else { panic!() };
        assert_eq!(code, "debug_timeout");
        assert!(message.contains("30 s"));
        assert_eq!(d.poll(&id, 131.0), Poll::Gone);
        assert!(d.list(131.0, false).is_empty());
        let ev = d.drain_events();
        assert!(ev.iter().any(|e| e.kind == "timeout" && e.reason == "rejected"));
    }

    #[test]
    fn the_timeout_can_release_instead() {
        let mut d = on(Config { timeout_s: 1.0, on_timeout: TimeoutAction::Release, ..Config::default() });
        d.set_breakpoints(all(), &[], "a", "t", 0.0);
        let id = hold(&mut d, 1, 0.0);
        assert_eq!(d.poll(&id, 2.0), Poll::Released(Release::Forward { edited: false }));
        assert_eq!(d.session("s1").unwrap().requests, 1);
    }

    #[test]
    fn the_concurrent_limit_refuses_instead_of_queueing() {
        let mut d = on(Config { max_paused: 2, ..Config::default() });
        d.set_breakpoints(all(), &[], "a", "t", 0.0);
        hold(&mut d, 1, 1.0);
        hold(&mut d, 2, 1.0);
        let Admission::Reject { code, message } = d.admit(&req(3), &HoldCtx::default(), 1.0) else { panic!() };
        assert_eq!(code, "debug_limit");
        assert!(message.contains("2 requests"));
        assert_eq!(d.list(1.0, false).len(), 2);
        assert!(d.drain_events().iter().any(|e| e.kind == "limit"));
    }

    #[test]
    fn an_unauthorised_resume_changes_nothing_and_is_recorded() {
        let mut d = on(Config::default());
        d.set_breakpoints(all(), &[], "a", "t", 0.0);
        let id = hold(&mut d, 1, 1.0);
        d.drain_events();
        let no = Authz { allowed: false, reason: "insufficient".into() };
        assert_eq!(d.resolve(&id, Action::Continue, "mallory", &no, 2.0), Err(ResolveError::Unauthorised("insufficient".into())));
        assert_eq!(d.poll(&id, 2.0), Poll::Waiting { remaining_s: 119.0 });
        assert_eq!(d.session("s1").unwrap().mode, Mode::Running);
        let ev = d.drain_events();
        assert_eq!((ev[0].kind.as_str(), ev[0].actor.as_str(), ev[0].reason.as_str()), ("denied", "mallory", "insufficient"));
    }

    #[test]
    fn resolving_an_unknown_or_released_id_is_not_found() {
        let mut d = on(Config::default());
        assert_eq!(d.resolve("dbg_9", Action::Continue, "u", &ok(), 1.0), Err(ResolveError::NotFound));
        assert_eq!(d.resolve("nonsense", Action::Continue, "u", &ok(), 1.0), Err(ResolveError::NotFound));
        d.set_breakpoints(all(), &[], "a", "t", 0.0);
        let id = hold(&mut d, 1, 1.0);
        d.resolve(&id, Action::Continue, "u", &ok(), 2.0).unwrap();
        d.poll(&id, 2.0);
        assert_eq!(d.resolve(&id, Action::Continue, "u", &ok(), 3.0), Err(ResolveError::NotFound), "no double release");
    }

    #[test]
    fn every_change_reaches_the_event_log_with_actor_and_reason() {
        let mut d = on(Config::default());
        d.set_breakpoints(all(), &[], "ann", "grant", 0.0);
        let id = hold(&mut d, 1, 1.0);
        d.resolve(&id, Action::Step, "bob", &Authz { allowed: true, reason: "owner".into() }, 2.0).unwrap();
        d.poll(&id, 2.0);
        let ev = d.drain_events();
        let kinds: Vec<_> = ev.iter().map(|e| (e.kind.as_str(), e.actor.as_str(), e.reason.as_str())).collect();
        assert_eq!(kinds, vec![("breakpoints", "ann", "grant"), ("pause", "system", "every_request"), ("step", "bob", "owner")]);
        assert!(d.drain_events().is_empty());
    }

    #[test]
    fn spend_breaks_use_what_the_session_has_spent_so_far() {
        let mut d = on(Config::default());
        // opus default price: 40_000 bytes = 10_000 tokens
        let bps = parse(r#"[{"id":"spend","scope":"all","on":"when","when":{"metric":"session.cost_usd","op":">=","value":0.05}}]"#).unwrap();
        d.set_breakpoints(bps, &[], "a", "t", 0.0);
        let mut turn = 0;
        let held = loop {
            turn += 1;
            assert!(turn < 100, "the estimate must add up");
            if let Admission::Hold { id, .. } = d.admit(&req(turn), &HoldCtx::default(), turn as f64) {
                break id;
            }
        };
        assert!(turn > 1, "the first request alone is under the limit");
        assert!(d.session("s1").unwrap().cost_usd < 0.05);
        assert!(d.view_of(&held, 99.0, false).unwrap()["session_cost_usd"].as_f64().unwrap() >= 0.05);
    }

    #[test]
    fn breakpoint_targets_ask_the_organization_for_wide_breaks() {
        let mut d = on(Config::default());
        let ctx = HoldCtx { owner: "ann".into(), workspace: "ws_fin".into(), namespace: "ns_pay".into() };
        d.admit(&req(1), &ctx, 1.0);
        let list = parse(r#"[{"id":"a","scope":"all","on":"every_request"},
                             {"id":"r","scope":{"run":"r1"},"on":"every_request"},
                             {"id":"x","scope":{"run":"unknown"},"on":"every_request"}]"#).unwrap();
        let t = d.breakpoint_targets(&list, &[]);
        assert_eq!(t.len(), 2, "all and unknown runs share the organization target: {t:?}");
        assert!(t.iter().any(|t| t.namespace.is_none()));
        assert!(t.iter().any(|t| t.namespace.as_deref() == Some("ns_pay") && t.owner.as_deref() == Some("ann")));
    }

    #[test]
    fn held_request_targets_carry_workspace_namespace_and_owner() {
        let mut d = on(Config::default());
        d.set_breakpoints(all(), &[], "a", "t", 0.0);
        let ctx = HoldCtx { owner: "ann".into(), workspace: "ws_fin".into(), namespace: "ns_pay".into() };
        let Admission::Hold { id, .. } = d.admit(&req(1), &ctx, 1.0) else { panic!() };
        let t = d.target_of(&id).unwrap();
        assert_eq!((t.workspace.as_str(), t.namespace.as_deref(), t.owner.as_deref()), ("ws_fin", Some("ns_pay"), Some("ann")));
        assert!(d.target_of("dbg_999").is_none());
    }

    #[test]
    fn stop_makes_a_content_free_checkpoint_draft_once() {
        let mut d = on(Config::default());
        d.set_breakpoints(all(), &[], "a", "t", 0.0);
        let id = hold(&mut d, 1, 1.0);
        d.resolve(&id, Action::Stop, "user one", &ok(), 41.0).unwrap();
        let v = d.take_checkpoint_draft(&id).unwrap();
        assert_eq!((v["session"].as_str(), v["run_id"].as_str()), (Some("s1"), Some("r1")));
        let draft = &v["draft"];
        assert_eq!(draft["recipients"][0], "user_one", "an actor id is made a valid package id");
        assert_eq!(draft["items"][0]["restrictions"]["export"], false);
        let content = draft["items"][0]["content"].as_str().unwrap();
        assert!(content.contains("\"held_s\":40") && content.contains("debug_stop_checkpoint"));
        assert!(d.take_checkpoint_draft(&id).is_none(), "taken once");
        d.record_checkpoint(&id, "s1", "r1", "user one", "dbgchk-x", "", 42.0);
        d.record_checkpoint(&id, "s1", "r1", "user one", "", "invalid", 42.0);
        let ev = d.drain_events();
        let cps: Vec<_> = ev.iter().filter(|e| e.kind == "checkpoint").collect();
        assert_eq!((cps[0].reason.as_str(), cps[0].detail["package_id"].as_str()), ("sealed", Some("dbgchk-x")));
        assert_eq!((cps[1].reason.as_str(), cps[1].detail["ok"].as_bool()), ("invalid", Some(false)));
    }

    #[test]
    fn a_released_request_leaves_a_debug_hold_step_with_its_duration() {
        let mut d = on(Config { timeout_s: 60.0, ..Config::default() });
        d.set_breakpoints(all(), &[], "a", "t", 0.0);
        let a = hold(&mut d, 1, 1.0);
        d.resolve(&a, Action::Continue, "u", &ok(), 41.0).unwrap();
        d.poll(&a, 41.0);
        let st = d.take_trace_step(&a).unwrap();
        assert_eq!((st["component"].as_str(), st["action"].as_str()), (Some("debug_hold"), Some("applied")));
        assert_eq!(st["duration_ms"].as_f64(), Some(40_000.0));
        assert!(st["decision"].as_str().unwrap().starts_with("held 40 s"));
        assert!(d.take_trace_step(&a).is_none());
        let b = hold(&mut d, 2, 50.0);
        d.poll(&b, 200.0);
        let st = d.take_trace_step(&b).unwrap();
        assert_eq!((st["action"].as_str(), st["detail"]["outcome"].as_str()), (Some("blocked"), Some("timeout")));
        let c = hold(&mut d, 3, 300.0);
        d.resolve(&c, Action::Stop, "u", &ok(), 305.0).unwrap();
        d.poll(&c, 305.0);
        assert_eq!(d.take_trace_step(&c).unwrap()["detail"]["outcome"], "stop");
    }
}
