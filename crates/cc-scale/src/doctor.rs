//! `cc doctor` verdicts (plan `docs/superpowers/plans/2026-11-05-operate-and-connect.md`, OC2 and decision D11).
//!
//! The host (Python) only gathers facts: sockets, database answers, environment names and values, file modes. This
//! module decides what they mean: each check takes a JSON facts object and answers `{id, status, code, items,
//! detail}` with `status` one of `pass`, `warn`, `fail`, `na` (not applicable). `code` is a stable word, `items` are
//! further codes or names (never values), `detail` is a fixed sentence that may carry numbers.
//!
//! Nothing here prints or returns a configuration value: the config check reads values to judge them and reports only
//! the variable name and a code. Nothing here does I/O or panics on any input; a facts object of the wrong shape
//! answers a `fail` with code `bad_facts`.
use serde_json::{json, Map, Value};

include!("doctor_names.rs");

/// The outcome of one check.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub enum Status {
    /// Nothing to do.
    Pass,
    /// Works, but look at it (exit code 1).
    Warn,
    /// Broken (exit code 2).
    Fail,
    /// Does not apply here (local mode has no shared tables, `--network` not given): never a failure.
    Na,
}

impl Status {
    /// `pass`, `warn`, `fail` or `na`.
    pub fn word(self) -> &'static str {
        match self {
            Status::Pass => "pass",
            Status::Warn => "warn",
            Status::Fail => "fail",
            Status::Na => "na",
        }
    }

    fn parse(s: &str) -> Option<Status> {
        Some(match s {
            "pass" => Status::Pass,
            "warn" => Status::Warn,
            "fail" => Status::Fail,
            "na" => Status::Na,
            _ => return None,
        })
    }
}

/// The answer of one check.
#[derive(Debug, Clone, PartialEq)]
pub struct Verdict {
    /// The check id.
    pub id: String,
    /// The outcome.
    pub status: Status,
    /// A stable code word (the worst finding's, `ok` for a pass).
    pub code: String,
    /// Every finding's code or a name (never a value).
    pub items: Vec<Value>,
    /// A fixed sentence, numbers allowed.
    pub detail: String,
}

impl Verdict {
    /// `{id, status, code, items, detail}`.
    pub fn to_json(&self) -> Value {
        json!({"id": self.id, "status": self.status.word(), "code": self.code, "items": self.items,
               "detail": self.detail})
    }
}

/// The process exit code for a set of statuses: 0 all pass (or not applicable), 1 any warning, 2 any failure.
pub fn exit_code(statuses: &[Status]) -> i32 {
    if statuses.contains(&Status::Fail) {
        2
    } else if statuses.contains(&Status::Warn) {
        1
    } else {
        0
    }
}

/// `{exit, pass, warn, fail, na}` for a JSON array of status words (an unknown word counts as a failure).
pub fn summarize_text(statuses_json: &str) -> String {
    let words: Vec<String> = serde_json::from_str(statuses_json).unwrap_or_default();
    let (mut p, mut w, mut f, mut n) = (0, 0, 0, 0);
    let mut all = Vec::new();
    for x in &words {
        let st = Status::parse(x).unwrap_or(Status::Fail);
        match st {
            Status::Pass => p += 1,
            Status::Warn => w += 1,
            Status::Fail => f += 1,
            Status::Na => n += 1,
        }
        all.push(st);
    }
    json!({"exit": exit_code(&all), "pass": p, "warn": w, "fail": f, "na": n}).to_string()
}

/// Every check id this module judges, in report order.
pub const CHECKS: &[&str] = &[
    "database", "proxy", "proxy_status", "dashboard", "build", "keys", "key_files", "config", "outbound", "ports",
    "tls", "clock", "disk", "replicas", "identity.listener", "content", "provider_keys", "provider_network",
    "compression.level_o0", "install.admins",
];

/// Evaluate one check over its facts.
pub fn evaluate(check: &str, facts: &Value) -> Verdict {
    let mut r = Findings::default();
    let known = match check {
        "database" => database(facts, &mut r),
        "proxy" => service(facts, &mut r, true),
        "dashboard" => service(facts, &mut r, false),
        "proxy_status" => proxy_status(facts, &mut r),
        "build" => build(facts, &mut r),
        "keys" => keys(facts, &mut r),
        "key_files" => key_files(facts, &mut r),
        "config" => config(facts, &mut r),
        "outbound" => outbound(facts, &mut r),
        "ports" => ports(facts, &mut r),
        "tls" => tls(facts, &mut r),
        "clock" => clock(facts, &mut r),
        "disk" => disk(facts, &mut r),
        "replicas" => replicas(facts, &mut r),
        "identity.listener" => identity_listener(facts, &mut r),
        "compression.level_o0" => compression_level_o0(facts, &mut r),
        "install.admins" => install_admins(facts, &mut r),
        "content" => content(facts, &mut r),
        "provider_keys" => provider_keys(facts, &mut r),
        "provider_network" => provider_network(facts, &mut r),
        _ => None,
    };
    if known.is_none() {
        r = Findings::default();
        r.add(Status::Fail, if CHECKS.contains(&check) { "bad_facts" } else { "unknown_check" });
    }
    r.finish(check)
}

/// [`evaluate`] over JSON text, answering JSON text (a facts text that does not parse is `bad_facts`).
pub fn evaluate_text(check: &str, facts_json: &str) -> String {
    let facts: Value = serde_json::from_str(facts_json).unwrap_or(Value::Null);
    evaluate(check, &facts).to_json().to_string()
}

// ── accumulating findings ────────────────────────────────────────────────────────────────────────────────────────

#[derive(Default)]
struct Findings {
    list: Vec<(Status, String)>,
    items: Vec<Value>,
    na: Option<String>,
    extra: String,
}

impl Findings {
    fn add(&mut self, st: Status, code: &str) {
        self.list.push((st, code.to_string()));
        self.items.push(Value::String(code.to_string()));
    }
    fn add_named(&mut self, st: Status, code: &str, name: &str) {
        self.list.push((st, code.to_string()));
        self.items.push(json!({"code": code, "name": name}));
    }
    fn not_applicable(&mut self, code: &str) {
        self.na = Some(code.to_string());
    }
    fn finish(self, id: &str) -> Verdict {
        let worst = self.list.iter().max_by_key(|(s, _)| *s);
        let (status, code) = match (worst, &self.na) {
            (Some((s, c)), _) => (*s, c.clone()),
            (None, Some(c)) => (Status::Na, c.clone()),
            (None, None) => (Status::Pass, "ok".to_string()),
        };
        let mut detail = message(&code).to_string();
        if !self.extra.is_empty() {
            detail.push_str(&self.extra);
        }
        Verdict { id: id.to_string(), status, code, items: self.items, detail }
    }
}

fn message(code: &str) -> &'static str {
    match code {
        "ok" => "ok",
        "bad_facts" => "the facts for this check could not be read",
        "unknown_check" => "no such check",
        // database
        "db_not_configured" => "no database is configured; the proxy would not start in shared mode",
        "db_not_configured_local" => "no database configured (local mode keeps its state in files)",
        "db_unreachable" => "the database did not answer",
        "schema_missing" => "required tables are missing; start the dashboard once to apply the schema",
        // services
        "unreachable" => "nothing answered on the port",
        "dashboard_down" => "the dashboard did not answer (it is not on the request path)",
        "live_failed" => "the liveness probe did not answer 200 within 5 s",
        "ready_failed" => "the readiness probe did not answer 200 within 5 s",
        "not_ready" => "the service answers but is not ready",
        "draining" => "the service is draining (shutting down)",
        // proxy status
        "proxy_status_unavailable" => "the proxy's /__cc_status was not read",
        "no_version_block" => "the proxy reports no version (older than the version surfaces): restart it",
        "core_mismatch" => "the proxy's package and native core are different versions",
        "version_differs" => "the proxy runs another version than this command",
        "core_incompatible" => "the proxy's native core does not match its package",
        "core_stale" => "the proxy's native core was built from other sources than the tree",
        "core_build_warnings" => "the proxy's core build differs from the standard build",
        "loader_failures" => "the proxy's settings loader reported failed loads",
        "rules_error" => "the stored rule set was not fully used",
        "guard_off" => "the guard is switched off (CC_PROXY_GUARD=0)",
        "tool_decisions_off" => "tool decisions are switched off (CC_PROXY_TOOL_DECISIONS=0)",
        "secret_guard_missing" => "the native core lacks the secret guard",
        // build
        "version_mismatch" => "the package and the loaded native core are different versions",
        "stale" => "the native extension was built from other sources than the tree on disk",
        "incompatible" => "the native extension does not match this package",
        "build_warnings" => "the core build differs from the standard build",
        "proxy_other_build" => "the running proxy was built from another commit than this command",
        // keys
        "no_shared_keys" => "local mode: no replica rows to compare",
        "no_replicas" => "no replica has published key fingerprints",
        "key_mismatch" => "replicas hold different keys (named below)",
        "key_mismatch_allowed" => "replicas hold different keys; CC_ALLOW_KEY_MISMATCH=1 allows it",
        "checkpoint_key_missing" => "no replica has a checkpoint key",
        // key files
        "perms_not_checked" => "file modes are not meaningful on this platform",
        "no_key_files" => "no key file exists",
        "key_file_open_perms" => "key files readable by group or others (named below); chmod 600",
        // config
        "bad_value" => "a setting has a value the proxy does not accept",
        "clamped" => "a setting is outside its range and is clamped or ignored",
        "unknown_name" => "an unknown CC_* name looks like a typo",
        "deprecated" => "a deprecated name is set",
        "flag_not_off" => "this flag only switches off with 0; the value given leaves it on",
        // outbound
        "outbound_invalid" => "CC_OUTBOUND_PROXY is not an acceptable proxy URL",
        "trusted_invalid" => "CC_TRUSTED_PROXIES has entries that are not addresses or CIDRs",
        "outbound_unset" => "no outbound proxy or trusted proxies set (the default)",
        "trusted_wide" => "CC_TRUSTED_PROXIES trusts every address",
        // ports
        "port_invalid" => "a port is not a number from 1 to 65535",
        "port_collision" => "the proxy and the dashboard use the same port",
        // tls
        "plain_http" => "TLS is not terminated here",
        "tls_needs_terminator" => "non-loopback bind without a TLS terminator in front",
        // clock
        "clock_unknown" => "the database clock was not read",
        "clock_skew" => "the clock differs from the database's",
        "clock_skew_large" => "the clock differs from the database's by a lot (time-based windows will refuse)",
        // disk
        "disk_low" => "free space is low",
        "disk_critical" => "free space is nearly gone",
        "disk_unknown" => "free space could not be read",
        // replicas
        "replicas_none" => "no live proxy replica rows",
        "listener_local" => "local mode: no auth listener (no shared credentials)",
        "level_o0_profiles" => "client profiles at level O0 now forward tool output whole, never cut to the token budget (before revision 9 O0 still cut it; set level O1 for that)",
        "listener_unknown" => "the proxy did not report its auth listener (not reachable, older, or no resolver)",
        "install_admins_local" => "local mode: every admin is an install administrator",
        "install_admins_one_org" => "one organization: every org admin is an install administrator",
        "install_admins_orgs_unknown" => "the organizations could not be counted (database not reachable)",
        "install_admins_default" => "more than one organization and CC_INSTALL_ADMINS is unset: only the bootstrap admin account may change provider keys, instance settings, upstreams, features and extensions",
        "install_admin_invalid" => "a named install administrator does not exist, is disabled or lacks the admin role: they cannot use the install-wide pages",
        "listener_unhealthy_brief" => "the auth listener is unhealthy for less than a minute (starting, or a database blip)",
        "listener_unhealthy" => "the auth listener has been unhealthy for over a minute: revocations are seen by lookups only and withdrawals are not acknowledged",
        "replica_not_ready" => "a live replica is not ready",
        "replica_silent" => "a replica row has not been refreshed recently",
        "replica_sync_errors" => "a replica reports sync errors",
        // content
        "content_off" => "message content is not stored",
        "content_on_tokenized" => "content is stored with personal data tokenized",
        "content_on_redacted" => "content is stored with personal data redacted",
        "privacy_no_key" => "privacy mode needs CC_ENCRYPTION_KEY (64 hex) and it is missing",
        "privacy_bad" => "the privacy mode is not standard, encrypted or sealed",
        // providers
        "client_supplied" => "no provider key is held here; callers bring their own",
        "keys_held" => "a provider key is held by this install",
        "needs_network" => "not checked: pass --network to probe the provider host",
        "provider_unreachable" => "the provider host did not answer",
        "timeout" => "the check did not finish in time",
        _ => "",
    }
}

// ── fact readers (a wrong type reads as absent) ──────────────────────────────────────────────────────────────────

fn obj(v: &Value) -> Option<&Map<String, Value>> {
    v.as_object()
}
fn get_s<'a>(v: &'a Value, k: &str) -> Option<&'a str> {
    v.get(k).and_then(Value::as_str)
}
fn get_b(v: &Value, k: &str) -> Option<bool> {
    v.get(k).and_then(Value::as_bool)
}
fn get_i(v: &Value, k: &str) -> Option<i64> {
    v.get(k).and_then(Value::as_i64)
}
fn get_f(v: &Value, k: &str) -> Option<f64> {
    v.get(k).and_then(Value::as_f64).filter(|x| x.is_finite())
}
fn get_strs(v: &Value, k: &str) -> Vec<String> {
    v.get(k)
        .and_then(Value::as_array)
        .map(|a| a.iter().filter_map(|x| x.as_str().map(str::to_string)).collect())
        .unwrap_or_default()
}
fn get_arr<'a>(v: &'a Value, k: &str) -> &'a [Value] {
    v.get(k).and_then(Value::as_array).map(Vec::as_slice).unwrap_or(&[])
}
/// Present and not false, null, zero or empty.
fn truthy(v: Option<&Value>) -> bool {
    match v {
        None | Some(Value::Null) | Some(Value::Bool(false)) => false,
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Number(n)) => n.as_f64().map_or(true, |x| x != 0.0),
        Some(_) => true,
    }
}
fn shared(v: &Value) -> bool {
    get_s(v, "mode") == Some("shared")
}

// ── database ─────────────────────────────────────────────────────────────────────────────────────────────────────

/// Facts `{mode, configured, reachable, missing_tables: [name], migrations}`.
fn database(f: &Value, r: &mut Findings) -> Option<()> {
    obj(f)?;
    if !get_b(f, "configured")? {
        if shared(f) {
            r.add(Status::Fail, "db_not_configured");
        } else {
            r.not_applicable("db_not_configured_local");
        }
        return Some(());
    }
    if get_b(f, "reachable") != Some(true) {
        r.add(Status::Fail, "db_unreachable");
        return Some(());
    }
    for t in get_strs(f, "missing_tables") {
        r.add_named(Status::Fail, "schema_missing", &t);
    }
    if let Some(n) = get_i(f, "migrations") {
        r.extra = format!(" ({n} migrations recorded)");
    }
    Some(())
}

// ── proxy and dashboard reachability ─────────────────────────────────────────────────────────────────────────────

/// Facts `{reachable, live, ready, ready_checks: [code]}` (`live` and `ready` are HTTP statuses).
fn service(f: &Value, r: &mut Findings, is_proxy: bool) -> Option<()> {
    obj(f)?;
    if get_b(f, "reachable")? == false {
        // The proxy is on the request path; the dashboard is not.
        r.add(if is_proxy { Status::Fail } else { Status::Warn }, if is_proxy { "unreachable" } else { "dashboard_down" });
        return Some(());
    }
    if get_i(f, "live") != Some(200) {
        r.add(Status::Fail, "live_failed");
    }
    match get_i(f, "ready") {
        Some(200) => {}
        Some(503) => {
            let checks = get_strs(f, "ready_checks");
            if checks.len() == 1 && checks[0] == "draining" {
                r.add(Status::Warn, "draining");
            } else {
                r.add(Status::Fail, "not_ready");
                for c in checks {
                    r.items.push(Value::String(c));
                }
            }
        }
        _ => r.add(Status::Fail, "ready_failed"),
    }
    Some(())
}

// ── the proxy's /__cc_status ─────────────────────────────────────────────────────────────────────────────────────

/// Facts `{available, doctor_version, version: {match, version, core, commit}, core_build: {status, warnings},
/// loader: {failures, last_error, rules_error}, rules: {error}, guard_enabled, tool_decisions: {enabled},
/// secret_guard: {available}}`.
fn proxy_status(f: &Value, r: &mut Findings) -> Option<()> {
    obj(f)?;
    if !get_b(f, "available")? {
        r.not_applicable("proxy_status_unavailable");
        return Some(());
    }
    match f.get("version").filter(|v| v.is_object()) {
        None => r.add(Status::Warn, "no_version_block"),
        Some(v) => {
            if get_b(v, "match") != Some(true) {
                r.add(Status::Fail, "core_mismatch");
            }
            if let (Some(mine), Some(theirs)) = (get_s(f, "doctor_version"), get_s(v, "version")) {
                if mine != theirs {
                    r.add(Status::Warn, "version_differs");
                }
            }
        }
    }
    if let Some(b) = f.get("core_build").filter(|v| v.is_object()) {
        match get_s(b, "status") {
            Some("incompatible") | Some("error") => r.add(Status::Fail, "core_incompatible"),
            Some("stale") => r.add(Status::Warn, "core_stale"),
            _ => {}
        }
        if !get_arr(b, "warnings").is_empty() {
            r.add(Status::Warn, "core_build_warnings");
        }
    }
    if let Some(l) = f.get("loader").filter(|v| v.is_object()) {
        let failures = get_i(l, "failures").unwrap_or(0);
        if failures > 0 || truthy(l.get("last_error")) || get_b(l, "error") == Some(true) {
            r.add(Status::Warn, "loader_failures");
            r.extra = format!(" ({failures} failed loads)");
        }
        if truthy(l.get("rules_error")) {
            r.add(Status::Warn, "rules_error");
        }
    }
    if get_b(f, "guard_enabled") == Some(false) {
        r.add(Status::Warn, "guard_off");
    }
    if f.get("tool_decisions").and_then(|t| get_b(t, "enabled")) == Some(false) {
        r.add(Status::Warn, "tool_decisions_off");
    }
    if f.get("secret_guard").and_then(|t| get_b(t, "available")) == Some(false) {
        r.add(Status::Fail, "secret_guard_missing");
    }
    Some(())
}

// ── build handshake ──────────────────────────────────────────────────────────────────────────────────────────────

/// Facts `{version, core_version, commit, build_status, build_warnings: [..], strict, proxy: {core, commit}}`.
fn build(f: &Value, r: &mut Findings) -> Option<()> {
    obj(f)?;
    let status = get_s(f, "build_status")?;
    if status == "incompatible" || status == "error" {
        r.add(Status::Fail, "incompatible");
    } else if status == "stale" {
        r.add(if get_b(f, "strict") == Some(true) { Status::Fail } else { Status::Warn }, "stale");
    }
    if let (Some(v), Some(c)) = (get_s(f, "version"), get_s(f, "core_version")) {
        if v != c {
            r.add(Status::Fail, "version_mismatch");
        }
    }
    if !get_arr(f, "build_warnings").is_empty() {
        r.add(Status::Warn, "build_warnings");
    }
    if let (Some(p), Some(mine)) = (f.get("proxy").filter(|p| p.is_object()), get_s(f, "commit")) {
        let theirs = get_s(p, "commit").unwrap_or("unknown");
        if mine != "unknown" && theirs != "unknown" && mine != theirs {
            r.add(Status::Warn, "proxy_other_build");
        }
    }
    Some(())
}

// ── key fingerprints ─────────────────────────────────────────────────────────────────────────────────────────────

const KEY_NAMES: [&str; 4] = ["checkpoint", "vault", "single_use", "token_secret"];

/// Facts `{mode, allow_mismatch, replicas: [{replica, kind, key_fps: {name: 8hex}}], status_mismatch: [name]|null}`.
/// Fingerprints are compared with each other only; no key and no fingerprint is echoed.
fn keys(f: &Value, r: &mut Findings) -> Option<()> {
    obj(f)?;
    if !shared(f) {
        r.not_applicable("no_shared_keys");
        return Some(());
    }
    let reps: Vec<&Value> = get_arr(f, "replicas")
        .iter()
        .filter(|x| get_s(x, "kind").unwrap_or("proxy") == "proxy")
        .filter(|x| x.get("key_fps").and_then(Value::as_object).map_or(false, |m| !m.is_empty()))
        .collect();
    let bad_level = if get_b(f, "allow_mismatch") == Some(true) { Status::Warn } else { Status::Fail };
    let code = if bad_level == Status::Warn { "key_mismatch_allowed" } else { "key_mismatch" };
    let mut flagged: Vec<String> = Vec::new();
    if reps.is_empty() {
        r.add(Status::Warn, "no_replicas");
    } else {
        for name in KEY_NAMES {
            let seen: Vec<Option<&str>> =
                reps.iter().map(|x| x.get("key_fps").and_then(|m| m.get(name)).and_then(Value::as_str)).collect();
            if seen.iter().any(|s| *s != seen[0]) {
                flagged.push(name.to_string());
            }
        }
        if reps.iter().all(|x| x.get("key_fps").and_then(|m| m.get("checkpoint")).is_none()) {
            r.add_named(Status::Fail, "checkpoint_key_missing", "checkpoint");
        }
    }
    if let Some(m) = f.get("status_mismatch").and_then(Value::as_array) {
        for n in m.iter().filter_map(Value::as_str) {
            if !flagged.iter().any(|x| x == n) {
                flagged.push(n.to_string());
            }
        }
    }
    for n in &flagged {
        r.add_named(bad_level, code, n);
    }
    Some(())
}

// ── key file permissions ─────────────────────────────────────────────────────────────────────────────────────────

/// Facts `{posix, files: [{name, exists, mode}]}` (`mode` is the st_mode permission bits).
fn key_files(f: &Value, r: &mut Findings) -> Option<()> {
    obj(f)?;
    if !get_b(f, "posix")? {
        r.not_applicable("perms_not_checked");
        return Some(());
    }
    let present: Vec<&Value> = get_arr(f, "files").iter().filter(|x| get_b(x, "exists") == Some(true)).collect();
    if present.is_empty() {
        r.not_applicable("no_key_files");
        return Some(());
    }
    for x in present {
        if let (Some(name), Some(mode)) = (get_s(x, "name"), get_i(x, "mode")) {
            if mode & 0o077 != 0 {
                r.add_named(Status::Warn, "key_file_open_perms", name);
            }
        }
    }
    Some(())
}

// ── configuration ────────────────────────────────────────────────────────────────────────────────────────────────

enum Rule {
    /// A TCP port: the proxy fails to start on a non-number.
    Port,
    /// Exactly these words (lower-cased); anything else is silently the default.
    Words(&'static [&'static str]),
    /// Switches off only with `0`; any other value leaves it on.
    FlagZeroOff,
    /// A boolean read as true/false words.
    FlagWords,
    /// Integer in range; outside it the value is clamped or the default is used.
    Int(i64, i64),
    /// Float in range.
    Float(f64, f64),
    /// 64 hex characters.
    Hex64,
    /// `warn`, `off` or `block_above_usd=N`.
    CacheAction,
    /// Install mode: the proxy exits on another word.
    InstallMode,
}

const TRUE_WORDS: [&str; 4] = ["1", "true", "yes", "on"];
const FALSE_WORDS: [&str; 5] = ["", "0", "false", "no", "off"];

// Rules verified against the readers named in docs/where-to-run.md (proxy/cc_proxy.py, pipeline_steps.py, scale.py).
const RULES: &[(&str, Rule)] = &[
    ("CC_PROXY_PORT", Rule::Port),
    ("CC_DASHBOARD_PORT", Rule::Port),
    ("CC_INSTALL_MODE", Rule::InstallMode),
    ("CC_LOCAL_WORKSPACES", Rule::FlagWords),
    ("CC_PROXY_GUARD", Rule::FlagZeroOff),
    ("CC_PROXY_TRACE", Rule::FlagZeroOff),
    ("CC_PROXY_TOOL_DECISIONS", Rule::FlagZeroOff),
    ("CC_MODERATION", Rule::FlagZeroOff),
    ("CC_PROXY_OTEL", Rule::FlagZeroOff),
    ("CC_PROXY_STORE_CONTENT", Rule::FlagWords),
    ("CC_DASHBOARD_READ_ONLY", Rule::FlagWords),
    ("CC_MODERATION_FAIL", Rule::Words(&["", "closed", "open"])),
    ("CC_STALE_TRUNCATE", Rule::Words(&["", "off", "shadow", "on"])),
    ("CC_STALE_TRUNCATE_ON_RISK", Rule::Words(&["", "warn", "block"])),
    ("CC_STALE_TRUNCATE_THRESHOLD", Rule::Int(0, i64::MAX)),
    ("CC_STALE_TRUNCATE_KEEP", Rule::Int(0, i64::MAX)),
    ("CC_STALE_TRUNCATE_RECENT_TURNS", Rule::Int(0, i64::MAX)),
    ("CC_STALE_TRUNCATE_HORIZON", Rule::Int(0, i64::MAX)),
    ("CC_STALE_TRUNCATE_MAX_EXTRA_USD", Rule::Float(0.0, f64::MAX)),
    ("CC_STALE_TRUNCATE_MONTH_EXTRA_USD", Rule::Float(0.0, f64::MAX)),
    ("CC_CACHE_MISS_ACTION", Rule::CacheAction),
    ("CC_CACHE_MISS_ALERT_USD", Rule::Float(0.0, f64::MAX)),
    ("CC_PRIVACY_MODE", Rule::Words(&["", "standard", "encrypted", "sealed"])),
    ("CC_CHECKPOINT_STORE", Rule::Words(&["", "file", "postgres"])),
    ("CC_CHECKPOINT_TTL_S", Rule::Int(600, 172_800)),
    ("CC_DRAIN_S", Rule::Float(0.0, 300.0)),
    ("CC_PROXY_POOL_MAX", Rule::Int(1, 10_000)),
    ("CC_PROXY_DEBUG_LOG_MAX_MB", Rule::Int(1, 100_000)),
    ("CC_MCP_MAX_STREAM_S", Rule::Int(0, i64::MAX)),
    ("CC_TOKEN_EXPIRY_HOURS", Rule::Int(1, 100_000)),
    ("CC_ENCRYPTION_KEY", Rule::Hex64),
];

/// Names that are still read but have a replacement.
const DEPRECATED: &[(&str, &str)] = &[
    ("CC_OTEL_ENABLED", "the otel section of cc.config.json"),
    ("CC_OTEL_PROTOCOL", "the otel section of cc.config.json"),
    ("CC_OTEL_ENDPOINT", "the otel section of cc.config.json"),
    ("CC_OTEL_SERVICE_NAME", "the otel section of cc.config.json"),
];

/// Prefixes of name families (one per upstream, per key id): never judged as typos.
const FAMILIES: &[&str] = &[
    "CC_MCP_SECRET_", "CC_A2A_SECRET_", "CC_GW_SECRET_", "CC_A2A_KEY_", "CC_RUNTIME_KEY_", "CC_QUALITY_", "CC_OIDC_",
    "CC_DBX_", "CC_GAIN_GATE_", "CC_OTEL_", "CC_FW_", "CC_BUILD_", "CC_SOURCE_", "CC_UPDATE_", "CC_RECORD_",
    "CC_PG_", "CC_RUSTC_", "CC_MCP_", "CC_TEST",
];

fn edit_distance(a: &str, b: &str) -> usize {
    let (a, b): (Vec<char>, Vec<char>) = (a.chars().collect(), b.chars().collect());
    let mut prev: Vec<usize> = (0..=b.len()).collect();
    for (i, ca) in a.iter().enumerate() {
        let mut cur = vec![i + 1];
        for (j, cb) in b.iter().enumerate() {
            let sub = prev[j] + usize::from(ca != cb);
            cur.push(sub.min(prev[j + 1] + 1).min(cur[j] + 1));
        }
        prev = cur;
    }
    prev[b.len()]
}

/// The nearest known name within 2 edits (3 for names of 20 characters or more); `None` for a known name, a family
/// member or a name with nothing near.
fn nearest_known(name: &str) -> Option<&'static str> {
    if KNOWN.contains(&name) || FAMILIES.iter().any(|p| name.starts_with(p)) || name.len() < 8 {
        return None;
    }
    let limit = if name.len() >= 20 { 3 } else { 2 };
    KNOWN
        .iter()
        .map(|k| (edit_distance(name, k), *k))
        .filter(|(d, _)| *d > 0 && *d <= limit)
        .min_by_key(|(d, k)| (*d, *k))
        .map(|(_, k)| k)
}

fn judge(rule: &Rule, raw: &str) -> Option<(Status, &'static str)> {
    let v = raw.trim();
    let lower = v.to_lowercase();
    match rule {
        Rule::Port => match v.parse::<i64>() {
            Ok(p) if (1..=65_535).contains(&p) => None,
            _ => Some((Status::Fail, "bad_value")),
        },
        Rule::InstallMode => match lower.as_str() {
            "" | "local" | "shared" => None,
            _ => Some((Status::Fail, "bad_value")),
        },
        Rule::Words(ws) => (!ws.contains(&lower.as_str())).then_some((Status::Warn, "bad_value")),
        Rule::FlagZeroOff => {
            // Only the exact word 0 switches these off: false / no / off leave them on.
            (v != "0" && !v.is_empty() && FALSE_WORDS.contains(&lower.as_str())).then_some((Status::Warn, "flag_not_off"))
        }
        Rule::FlagWords => (!TRUE_WORDS.contains(&lower.as_str()) && !FALSE_WORDS.contains(&lower.as_str()))
            .then_some((Status::Warn, "bad_value")),
        Rule::Int(lo, hi) => match v.parse::<i64>() {
            Ok(n) if n >= *lo && n <= *hi => None,
            Ok(_) => Some((Status::Warn, "clamped")),
            Err(_) => Some((Status::Warn, "bad_value")),
        },
        Rule::Float(lo, hi) => match v.parse::<f64>() {
            Ok(n) if n.is_finite() && n >= *lo && n <= *hi => None,
            Ok(_) => Some((Status::Warn, "clamped")),
            Err(_) => Some((Status::Warn, "bad_value")),
        },
        Rule::Hex64 => (!v.is_empty() && !(v.len() == 64 && v.chars().all(|c| c.is_ascii_hexdigit())))
            .then_some((Status::Warn, "bad_value")),
        Rule::CacheAction => {
            let ok = lower.is_empty()
                || lower == "warn"
                || lower == "off"
                || lower.strip_prefix("block_above_usd=").map_or(false, |n| n.parse::<f64>().map_or(false, |x| x.is_finite() && x >= 0.0));
            (!ok).then_some((Status::Warn, "bad_value"))
        }
    }
}

/// Facts `{env: {NAME: value}}` (CC_* names only matter). The answer names variables and codes, never values.
fn config(f: &Value, r: &mut Findings) -> Option<()> {
    let env = f.get("env").and_then(Value::as_object)?;
    let mut names: Vec<&String> = env.keys().filter(|k| k.starts_with("CC_")).collect();
    names.sort();
    for name in names {
        let raw = env[name].as_str().unwrap_or("");
        if let Some((_, why)) = DEPRECATED.iter().find(|(n, _)| n == name) {
            r.add_named(Status::Warn, "deprecated", name);
            if let Some(Value::Object(m)) = r.items.last_mut() {
                m.insert("use".into(), Value::String((*why).to_string()));
            }
        }
        if let Some((_, rule)) = RULES.iter().find(|(n, _)| n == name) {
            if let Some((st, code)) = judge(rule, raw) {
                r.add_named(st, code, name);
            }
        } else if let Some(near) = nearest_known(name) {
            r.add_named(Status::Warn, "unknown_name", name);
            if let Some(Value::Object(m)) = r.items.last_mut() {
                m.insert("suggest".into(), Value::String(near.to_string()));
            }
        }
    }
    Some(())
}

// ── outbound settings ────────────────────────────────────────────────────────────────────────────────────────────

/// Facts `{outbound: {set, valid}, trusted: {set, entries, invalid, wildcard}}`. The URL and the addresses are parsed
/// by the host with the same functions the services use (`outbound_proxy_check`, `ip_network`); this judges.
fn outbound(f: &Value, r: &mut Findings) -> Option<()> {
    obj(f)?;
    let o = f.get("outbound")?;
    let t = f.get("trusted")?;
    if get_b(o, "set")? && get_b(o, "valid") != Some(true) {
        r.add_named(Status::Fail, "outbound_invalid", "CC_OUTBOUND_PROXY");
    }
    if get_b(t, "set")? {
        if get_i(t, "invalid").unwrap_or(0) > 0 {
            r.add_named(Status::Fail, "trusted_invalid", "CC_TRUSTED_PROXIES");
        }
        if get_b(t, "wildcard") == Some(true) {
            r.add_named(Status::Warn, "trusted_wide", "CC_TRUSTED_PROXIES");
        }
    }
    if !get_b(o, "set")? && !get_b(t, "set")? {
        r.not_applicable("outbound_unset");
    }
    Some(())
}

// ── ports and TLS ────────────────────────────────────────────────────────────────────────────────────────────────

/// Facts `{proxy_port, dashboard_port}` (integers, or null for an unparsable value).
fn ports(f: &Value, r: &mut Findings) -> Option<()> {
    obj(f)?;
    let (p, d) = (get_i(f, "proxy_port"), get_i(f, "dashboard_port"));
    for (name, v) in [("proxy", p), ("dashboard", d)] {
        if !v.map_or(false, |x| (1..=65_535).contains(&x)) {
            r.add_named(Status::Fail, "port_invalid", name);
        }
    }
    if p.is_some() && p == d {
        r.add(Status::Fail, "port_collision");
    }
    Some(())
}

/// Facts `{loopback_bind, terminator_declared}`. The proxy serves plain HTTP (no TLS option); the dashboard takes
/// `--ssl-cert/--ssl-key` which doctor cannot see, so only a non-loopback bind without a declared terminator warns.
fn tls(f: &Value, r: &mut Findings) -> Option<()> {
    obj(f)?;
    if get_b(f, "loopback_bind")? {
        r.not_applicable("plain_http");
    } else if get_b(f, "terminator_declared") != Some(true) {
        r.add(Status::Warn, "tls_needs_terminator");
    }
    Some(())
}

// ── clock, disk ──────────────────────────────────────────────────────────────────────────────────────────────────

/// Warn above this many seconds of skew against the database.
pub const CLOCK_WARN_S: f64 = 2.0;
/// Fail above this many seconds.
pub const CLOCK_FAIL_S: f64 = 30.0;

/// Facts `{configured, skew_s}` (database now() minus the local clock, round trip compensated; null: not read).
fn clock(f: &Value, r: &mut Findings) -> Option<()> {
    obj(f)?;
    if !get_b(f, "configured")? {
        r.not_applicable("db_not_configured_local");
        return Some(());
    }
    match get_f(f, "skew_s") {
        None => r.add(Status::Warn, "clock_unknown"),
        Some(s) if s.abs() > CLOCK_FAIL_S => r.add(Status::Fail, "clock_skew_large"),
        Some(s) if s.abs() > CLOCK_WARN_S => r.add(Status::Warn, "clock_skew"),
        Some(_) => {}
    }
    if let Some(s) = get_f(f, "skew_s") {
        r.extra = format!(" (skew {s:+.2} s)");
    }
    Some(())
}

/// Warn below this many bytes free.
pub const DISK_WARN_BYTES: i64 = 1 << 30;
/// Fail below this many bytes free.
pub const DISK_FAIL_BYTES: i64 = 100 << 20;

/// Facts `{paths: [{name, free_bytes}]}` (`free_bytes` null: not read). Names are labels, not paths.
fn disk(f: &Value, r: &mut Findings) -> Option<()> {
    obj(f)?;
    let mut lowest: Option<i64> = None;
    for p in get_arr(f, "paths") {
        let name = get_s(p, "name").unwrap_or("path");
        match get_i(p, "free_bytes") {
            None => r.add_named(Status::Warn, "disk_unknown", name),
            Some(b) if b < DISK_FAIL_BYTES => {
                r.add_named(Status::Fail, "disk_critical", name);
                lowest = Some(lowest.map_or(b, |l| l.min(b)));
            }
            Some(b) if b < DISK_WARN_BYTES => {
                r.add_named(Status::Warn, "disk_low", name);
                lowest = Some(lowest.map_or(b, |l| l.min(b)));
            }
            Some(_) => {}
        }
    }
    if let Some(b) = lowest {
        r.extra = format!(" (lowest {} MiB free)", b / (1 << 20));
    }
    Some(())
}

// ── replicas ─────────────────────────────────────────────────────────────────────────────────────────────────────

/// A replica row older than this many seconds (heartbeat) is silent (`scale.LIVE_S` is 5; rows are written each tick).
pub const REPLICA_SILENT_S: f64 = 30.0;

/// Facts `{mode, replicas: [{replica, kind, ready, heartbeat_age_s, sync_errors}]}`.
fn replicas(f: &Value, r: &mut Findings) -> Option<()> {
    obj(f)?;
    if !shared(f) {
        r.not_applicable("no_shared_keys");
        return Some(());
    }
    let rows: Vec<&Value> =
        get_arr(f, "replicas").iter().filter(|x| get_s(x, "kind").unwrap_or("proxy") == "proxy").collect();
    if rows.is_empty() {
        r.add(Status::Warn, "replicas_none");
        return Some(());
    }
    for x in rows {
        let id = get_s(x, "replica").unwrap_or("?");
        if get_f(x, "heartbeat_age_s").map_or(true, |a| a > REPLICA_SILENT_S) {
            r.add_named(Status::Warn, "replica_silent", id);
            continue;
        }
        if get_b(x, "ready") != Some(true) {
            r.add_named(Status::Warn, "replica_not_ready", id);
        }
        if get_i(x, "sync_errors").unwrap_or(0) > 0 {
            r.add_named(Status::Warn, "replica_sync_errors", id);
        }
    }
    Some(())
}

// ── the auth listener (revocation safety) ─────────────────────────────────────────────────────────────────────

/// An auth listener unhealthy for longer than this (seconds since its last healthy keepalive began, or since it started
/// when it never was) is a sustained outage: a failure. Shorter is a startup race or a database blip: a warning.
pub const LISTENER_SUSTAINED_S: f64 = 60.0;

/// Facts `{mode, listener: {healthy, seconds_since_healthy, unhealthy_episodes} | null}` from the proxy's
/// `/__cc_status.attribution.listener`. Local mode: not applicable. Shared mode: unknown (the proxy did not answer or
/// does not report it) is a warning; unhealthy is a warning, and a failure once sustained past
/// [`LISTENER_SUSTAINED_S`] (cached credential facts are bypassed meanwhile, but no withdrawal can be acknowledged).
fn identity_listener(f: &Value, r: &mut Findings) -> Option<()> {
    obj(f)?;
    if !shared(f) {
        r.not_applicable("listener_local");
        return Some(());
    }
    match f.get("listener").filter(|v| v.is_object()) {
        None => r.add(Status::Warn, "listener_unknown"),
        Some(l) if get_b(l, "healthy") != Some(true) => {
            if get_f(l, "seconds_since_healthy").map_or(false, |s| s > LISTENER_SUSTAINED_S) {
                r.add(Status::Fail, "listener_unhealthy");
            } else {
                r.add(Status::Warn, "listener_unhealthy_brief");
            }
        }
        Some(_) => {}
    }
    Some(())
}

// ── install administrators ──────────────────────────────────────────────────────────────────────────────────────

/// Facts `{mode, several_orgs: bool | null, env_set: bool, admins: [{name, ok}]}`: the install administrators in
/// force (CC_INSTALL_ADMINS, else the bootstrap `admin`) and whether each is an active local account with the admin
/// role. Only shared mode with more than one organization has install administrators apart from the org admins:
/// the default list in force is a warning (an upgrade may have locked operators out), an unusable name a failure.
fn install_admins(f: &Value, r: &mut Findings) -> Option<()> {
    obj(f)?;
    if !shared(f) {
        r.not_applicable("install_admins_local");
        return Some(());
    }
    match get_b(f, "several_orgs") {
        None => {
            r.add(Status::Warn, "install_admins_orgs_unknown");
            return Some(());
        }
        Some(false) => {
            r.not_applicable("install_admins_one_org");
            return Some(());
        }
        Some(true) => {}
    }
    if get_b(f, "env_set") != Some(true) {
        r.add(Status::Warn, "install_admins_default");
    }
    for a in get_arr(f, "admins") {
        if get_b(a, "ok") != Some(true) {
            r.add_named(Status::Fail, "install_admin_invalid", get_s(a, "name").unwrap_or(""));
        }
    }
    Some(())
}

// ── compression levels ──────────────────────────────────────────────────────────────────────────────────────────

/// Facts `{o0_profiles: [name, ...]}`: the client profiles in force whose level is O0 (names only). Since pipeline
/// revision 9 O0 keeps tool output whole; before, it still cut it to the budget (what O1 does now). A warning lists
/// them so an operator can choose O1 to keep the old behaviour.
fn compression_level_o0(f: &Value, r: &mut Findings) -> Option<()> {
    let names = f.get("o0_profiles")?.as_array()?;
    for n in names.iter().filter_map(Value::as_str) {
        r.add_named(Status::Warn, "level_o0_profiles", n);
    }
    Some(())
}

// ── content storage and privacy ──────────────────────────────────────────────────────────────────────────────────

/// Facts `{store_content, content_protection, privacy_mode, has_encryption_key}`.
fn content(f: &Value, r: &mut Findings) -> Option<()> {
    obj(f)?;
    let mode = get_s(f, "privacy_mode").unwrap_or("standard");
    if !["standard", "encrypted", "sealed"].contains(&mode) {
        r.add(Status::Warn, "privacy_bad");
    } else if mode != "standard" && get_b(f, "has_encryption_key") != Some(true) {
        r.add(Status::Warn, "privacy_no_key");
    }
    let code = if get_b(f, "store_content")? {
        if get_s(f, "content_protection") == Some("tokenized") {
            "content_on_tokenized"
        } else {
            "content_on_redacted"
        }
    } else {
        "content_off"
    };
    r.extra = format!(" ({}; privacy mode {})", message(code), if mode.len() < 12 { mode } else { "?" });
    Some(())
}

// ── providers ────────────────────────────────────────────────────────────────────────────────────────────────────

/// Facts `{anthropic, openai, config_refs}` (booleans: a key is held; never a value).
fn provider_keys(f: &Value, r: &mut Findings) -> Option<()> {
    obj(f)?;
    let any = ["anthropic", "openai", "config_refs"].iter().any(|k| get_b(f, k) == Some(true));
    if !any {
        r.not_applicable("client_supplied");
    } else {
        r.extra = " (presence only)".to_string();
    }
    Some(())
}

/// Facts `{network, results: [{host, reachable}]}`.
fn provider_network(f: &Value, r: &mut Findings) -> Option<()> {
    obj(f)?;
    if !get_b(f, "network")? {
        r.not_applicable("needs_network");
        return Some(());
    }
    for x in get_arr(f, "results") {
        if get_b(x, "reachable") != Some(true) {
            r.add_named(Status::Warn, "provider_unreachable", get_s(x, "host").unwrap_or("?"));
        }
    }
    Some(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ev(check: &str, facts: Value) -> Verdict {
        evaluate(check, &facts)
    }

    #[test]
    fn exit_codes_follow_the_worst_status() {
        assert_eq!(exit_code(&[Status::Pass, Status::Na]), 0);
        assert_eq!(exit_code(&[Status::Pass, Status::Warn, Status::Na]), 1);
        assert_eq!(exit_code(&[Status::Warn, Status::Fail]), 2);
        assert_eq!(exit_code(&[]), 0);
        let s: Value = serde_json::from_str(&summarize_text(r#"["pass","warn","na","bogus"]"#)).unwrap();
        assert_eq!((s["exit"].as_i64(), s["warn"].as_i64(), s["fail"].as_i64(), s["na"].as_i64()), (Some(2), Some(1), Some(1), Some(1)));
    }

    #[test]
    fn database_states() {
        let ok = ev("database", json!({"mode": "shared", "configured": true, "reachable": true, "missing_tables": [], "migrations": 3}));
        assert_eq!(ok.status, Status::Pass);
        assert!(ok.detail.contains("3 migrations"));
        assert_eq!(ev("database", json!({"mode": "local", "configured": false})).status, Status::Na);
        assert_eq!(ev("database", json!({"mode": "shared", "configured": false})).code, "db_not_configured");
        assert_eq!(ev("database", json!({"mode": "local", "configured": true, "reachable": false})).status, Status::Fail);
        let m = ev("database", json!({"mode": "local", "configured": true, "reachable": true, "missing_tables": ["cc_runs"]}));
        assert_eq!((m.status, m.code.as_str()), (Status::Fail, "schema_missing"));
    }

    #[test]
    fn services_proxy_fails_dashboard_warns_when_down() {
        let down = json!({"reachable": false});
        assert_eq!(ev("proxy", down.clone()).status, Status::Fail);
        assert_eq!(ev("dashboard", down).status, Status::Warn);
        assert_eq!(ev("proxy", json!({"reachable": true, "live": 200, "ready": 200})).status, Status::Pass);
        let d = ev("proxy", json!({"reachable": true, "live": 200, "ready": 503, "ready_checks": ["draining"]}));
        assert_eq!(d.status, Status::Warn);
        let n = ev("proxy", json!({"reachable": true, "live": 200, "ready": 503, "ready_checks": ["policy_not_loaded"]}));
        assert_eq!(n.status, Status::Fail);
        assert!(n.items.contains(&json!("policy_not_loaded")));
        assert_eq!(ev("dashboard", json!({"reachable": true, "live": 500, "ready": 200})).code, "live_failed");
    }

    #[test]
    fn proxy_status_findings() {
        assert_eq!(ev("proxy_status", json!({"available": false})).status, Status::Na);
        let ok = json!({"available": true, "doctor_version": "1", "version": {"match": true, "version": "1"},
            "core_build": {"status": "match", "warnings": []}, "loader": {"failures": 0, "last_error": null, "rules_error": null},
            "guard_enabled": true, "tool_decisions": {"enabled": true}, "secret_guard": {"available": true}});
        assert_eq!(ev("proxy_status", ok.clone()).status, Status::Pass);
        let mut bad = ok.clone();
        bad["version"]["match"] = json!(false);
        assert_eq!(ev("proxy_status", bad).status, Status::Fail);
        let mut stale = ok.clone();
        stale["core_build"]["status"] = json!("stale");
        stale["guard_enabled"] = json!(false);
        stale["loader"]["failures"] = json!(2);
        let v = ev("proxy_status", stale);
        assert_eq!(v.status, Status::Warn);
        assert!(v.items.contains(&json!("core_stale")) && v.items.contains(&json!("guard_off")) && v.items.contains(&json!("loader_failures")));
        let mut old = ok.clone();
        old["doctor_version"] = json!("2");
        assert_eq!(ev("proxy_status", old).items, vec![json!("version_differs")]);
        let mut quiet = ok.clone();
        quiet["loader"] = json!({"failures": 0, "last_error": false, "rules_error": false, "error": false});
        assert_eq!(ev("proxy_status", quiet).status, Status::Pass);
        let mut nov = ok;
        nov.as_object_mut().unwrap().remove("version");
        assert_eq!(ev("proxy_status", nov).code, "no_version_block");
    }

    #[test]
    fn build_handshake() {
        let m = json!({"build_status": "match", "version": "0.2.0", "core_version": "0.2.0", "commit": "abc", "build_warnings": []});
        assert_eq!(ev("build", m.clone()).status, Status::Pass);
        let mut x = m.clone();
        x["build_status"] = json!("incompatible");
        assert_eq!(ev("build", x).status, Status::Fail);
        let mut x = m.clone();
        x["build_status"] = json!("stale");
        assert_eq!(ev("build", x.clone()).status, Status::Warn);
        x["strict"] = json!(true);
        assert_eq!(ev("build", x).status, Status::Fail);
        let mut x = m.clone();
        x["core_version"] = json!("0.1.0");
        assert_eq!(ev("build", x).code, "version_mismatch");
        let mut x = m.clone();
        x["proxy"] = json!({"commit": "def"});
        assert_eq!(ev("build", x).code, "proxy_other_build");
        let mut x = m;
        x["proxy"] = json!({"commit": "unknown"});
        assert_eq!(ev("build", x).status, Status::Pass);
    }

    fn rep(id: &str, fps: Value) -> Value {
        json!({"replica": id, "kind": "proxy", "key_fps": fps})
    }

    #[test]
    fn key_fingerprints_agree_or_not() {
        let fp = json!({"checkpoint": "aaaaaaaa", "vault": "bbbbbbbb"});
        assert_eq!(ev("keys", json!({"mode": "local"})).status, Status::Na);
        let agree = json!({"mode": "shared", "replicas": [rep("a", fp.clone()), rep("b", fp.clone())]});
        assert_eq!(ev("keys", agree).status, Status::Pass);
        let differ = json!({"mode": "shared", "replicas": [rep("a", fp.clone()), rep("b", json!({"checkpoint": "aaaaaaaa", "vault": "cccccccc"}))]});
        let v = ev("keys", differ.clone());
        assert_eq!((v.status, v.code.as_str()), (Status::Fail, "key_mismatch"));
        assert_eq!(v.items, vec![json!({"code": "key_mismatch", "name": "vault"})]);
        let mut allowed = differ;
        allowed["allow_mismatch"] = json!(true);
        assert_eq!(ev("keys", allowed).status, Status::Warn);
        // a key set on one replica only differs
        let one = json!({"mode": "shared", "replicas": [rep("a", fp.clone()), rep("b", json!({"checkpoint": "aaaaaaaa"}))]});
        assert_eq!(ev("keys", one).status, Status::Fail);
        let none = json!({"mode": "shared", "replicas": [rep("a", json!({"vault": "bbbbbbbb"}))]});
        assert_eq!(ev("keys", none).code, "checkpoint_key_missing");
        assert_eq!(ev("keys", json!({"mode": "shared", "replicas": []})).code, "no_replicas");
        let st = json!({"mode": "shared", "replicas": [rep("a", fp)], "status_mismatch": ["single_use"]});
        assert_eq!(ev("keys", st).status, Status::Fail);
    }

    #[test]
    fn key_fingerprints_are_never_echoed() {
        let a = json!({"mode": "shared", "replicas": [rep("a", json!({"checkpoint": "deadbeef"})), rep("b", json!({"checkpoint": "cafef00d"}))]});
        let text = ev("keys", a).to_json().to_string();
        assert!(!text.contains("deadbeef") && !text.contains("cafef00d"));
    }

    #[test]
    fn key_file_modes() {
        assert_eq!(ev("key_files", json!({"posix": false, "files": []})).status, Status::Na);
        assert_eq!(ev("key_files", json!({"posix": true, "files": [{"name": "vault", "exists": false}]})).status, Status::Na);
        assert_eq!(ev("key_files", json!({"posix": true, "files": [{"name": "vault", "exists": true, "mode": 0o600}]})).status, Status::Pass);
        let w = ev("key_files", json!({"posix": true, "files": [{"name": "vault", "exists": true, "mode": 0o644}]}));
        assert_eq!((w.status, w.code.as_str()), (Status::Warn, "key_file_open_perms"));
    }

    fn cfg(pairs: &[(&str, &str)]) -> Verdict {
        let env: Map<String, Value> = pairs.iter().map(|(k, v)| (k.to_string(), json!(v))).collect();
        ev("config", json!({"env": env}))
    }

    #[test]
    fn config_valid_values_pass() {
        let v = cfg(&[("CC_PROXY_PORT", "8760"), ("CC_STALE_TRUNCATE", "shadow"), ("CC_PROXY_GUARD", "0"), ("CC_DRAIN_S", "10"),
                      ("CC_CACHE_MISS_ACTION", "block_above_usd=2.5"), ("CC_ENCRYPTION_KEY", &"ab".repeat(32)), ("PATH", "x")]);
        assert_eq!((v.status, v.items.len()), (Status::Pass, 0));
    }

    #[test]
    fn config_bad_values_and_ranges() {
        assert_eq!(cfg(&[("CC_PROXY_PORT", "http")]).status, Status::Fail);
        assert_eq!(cfg(&[("CC_PROXY_PORT", "70000")]).status, Status::Fail);
        assert_eq!(cfg(&[("CC_INSTALL_MODE", "multi")]).status, Status::Fail);
        assert_eq!(cfg(&[("CC_STALE_TRUNCATE", "yes")]).status, Status::Warn);
        assert_eq!(cfg(&[("CC_CHECKPOINT_TTL_S", "5")]).code, "clamped");
        assert_eq!(cfg(&[("CC_DRAIN_S", "999")]).code, "clamped");
        assert_eq!(cfg(&[("CC_DRAIN_S", "soon")]).code, "bad_value");
        assert_eq!(cfg(&[("CC_CACHE_MISS_ACTION", "block")]).status, Status::Warn);
        assert_eq!(cfg(&[("CC_ENCRYPTION_KEY", "short")]).status, Status::Warn);
        let g = cfg(&[("CC_PROXY_GUARD", "false")]);
        assert_eq!((g.status, g.code.as_str()), (Status::Warn, "flag_not_off"));
        assert_eq!(cfg(&[("CC_PROXY_STORE_CONTENT", "maybe")]).status, Status::Warn);
    }

    #[test]
    fn config_typos_get_a_suggestion_and_unknown_far_names_are_quiet() {
        let v = cfg(&[("CC_PROXY_PROT", "1")]);
        assert_eq!(v.status, Status::Warn);
        assert_eq!(v.items[0]["suggest"], json!("CC_PROXY_PORT"));
        assert_eq!(cfg(&[("CC_SOMETHING_ELSE_ENTIRELY", "1")]).status, Status::Pass);
        assert_eq!(cfg(&[("CC_MCP_SECRET_GITHUB", "x")]).status, Status::Pass);
        assert_eq!(cfg(&[("CC_PROXY_PORT", "8760")]).status, Status::Pass);
    }

    #[test]
    fn config_deprecated_names() {
        let v = cfg(&[("CC_OTEL_ENDPOINT", "http://x")]);
        assert_eq!((v.status, v.code.as_str()), (Status::Warn, "deprecated"));
    }

    #[test]
    fn config_never_echoes_a_value() {
        let secret = "s3cr3t-value-zzz";
        for (k, v) in [("CC_SECRET_KEY", secret), ("CC_PROXY_PORT", secret), ("CC_ENCRYPTION_KEY", secret), ("CC_PROXY_DSN", secret),
                       ("CC_DRAIN_S", secret), ("CC_PROXY_PROT", secret)] {
            let text = cfg(&[(k, v)]).to_json().to_string();
            assert!(!text.contains(secret), "{k} leaked");
        }
    }

    #[test]
    fn outbound_settings() {
        assert_eq!(ev("outbound", json!({"outbound": {"set": false}, "trusted": {"set": false}})).status, Status::Na);
        assert_eq!(ev("outbound", json!({"outbound": {"set": true, "valid": true}, "trusted": {"set": false}})).status, Status::Pass);
        assert_eq!(ev("outbound", json!({"outbound": {"set": true, "valid": false}, "trusted": {"set": false}})).status, Status::Fail);
        assert_eq!(ev("outbound", json!({"outbound": {"set": false}, "trusted": {"set": true, "invalid": 1}})).code, "trusted_invalid");
        assert_eq!(ev("outbound", json!({"outbound": {"set": false}, "trusted": {"set": true, "invalid": 0, "wildcard": true}})).status, Status::Warn);
    }

    #[test]
    fn ports_and_tls() {
        assert_eq!(ev("ports", json!({"proxy_port": 8760, "dashboard_port": 8741})).status, Status::Pass);
        assert_eq!(ev("ports", json!({"proxy_port": 8760, "dashboard_port": 8760})).code, "port_collision");
        assert_eq!(ev("ports", json!({"proxy_port": null, "dashboard_port": 8741})).code, "port_invalid");
        assert_eq!(ev("tls", json!({"loopback_bind": true})).status, Status::Na);
        assert_eq!(ev("tls", json!({"loopback_bind": false, "terminator_declared": false})).status, Status::Warn);
        assert_eq!(ev("tls", json!({"loopback_bind": false, "terminator_declared": true})).status, Status::Pass);
    }

    #[test]
    fn clock_skew_thresholds() {
        assert_eq!(ev("clock", json!({"configured": false})).status, Status::Na);
        assert_eq!(ev("clock", json!({"configured": true, "skew_s": 0.4})).status, Status::Pass);
        assert_eq!(ev("clock", json!({"configured": true, "skew_s": -3.0})).status, Status::Warn);
        assert_eq!(ev("clock", json!({"configured": true, "skew_s": 45.0})).status, Status::Fail);
        assert_eq!(ev("clock", json!({"configured": true, "skew_s": null})).status, Status::Warn);
    }

    #[test]
    fn disk_thresholds() {
        let g = 1i64 << 30;
        assert_eq!(ev("disk", json!({"paths": [{"name": "state", "free_bytes": 5 * g}]})).status, Status::Pass);
        assert_eq!(ev("disk", json!({"paths": [{"name": "state", "free_bytes": g / 2}]})).status, Status::Warn);
        assert_eq!(ev("disk", json!({"paths": [{"name": "state", "free_bytes": 1000}]})).status, Status::Fail);
        assert_eq!(ev("disk", json!({"paths": [{"name": "state", "free_bytes": null}]})).code, "disk_unknown");
    }

    #[test]
    fn replica_rows() {
        assert_eq!(ev("replicas", json!({"mode": "local"})).status, Status::Na);
        assert_eq!(ev("replicas", json!({"mode": "shared", "replicas": []})).code, "replicas_none");
        let ok = json!({"replica": "a", "kind": "proxy", "ready": true, "heartbeat_age_s": 1.0, "sync_errors": 0});
        assert_eq!(ev("replicas", json!({"mode": "shared", "replicas": [ok.clone()]})).status, Status::Pass);
        let mut nr = ok.clone();
        nr["ready"] = json!(false);
        assert_eq!(ev("replicas", json!({"mode": "shared", "replicas": [nr]})).code, "replica_not_ready");
        let mut old = ok.clone();
        old["heartbeat_age_s"] = json!(120.0);
        assert_eq!(ev("replicas", json!({"mode": "shared", "replicas": [old]})).code, "replica_silent");
        let mut se = ok;
        se["sync_errors"] = json!(4);
        assert_eq!(ev("replicas", json!({"mode": "shared", "replicas": [se]})).code, "replica_sync_errors");
    }

    #[test]
    fn content_and_privacy() {
        let off = ev("content", json!({"store_content": false, "privacy_mode": "standard"}));
        assert_eq!(off.status, Status::Pass);
        assert!(off.detail.contains("not stored"));
        assert_eq!(ev("content", json!({"store_content": true, "content_protection": "tokenized", "privacy_mode": "standard"})).status, Status::Pass);
        assert_eq!(ev("content", json!({"store_content": false, "privacy_mode": "sealed", "has_encryption_key": false})).code, "privacy_no_key");
        assert_eq!(ev("content", json!({"store_content": false, "privacy_mode": "bogus"})).code, "privacy_bad");
    }

    #[test]
    fn provider_checks() {
        assert_eq!(ev("provider_keys", json!({"anthropic": false, "openai": false, "config_refs": false})).status, Status::Na);
        assert_eq!(ev("provider_keys", json!({"anthropic": true})).status, Status::Pass);
        assert_eq!(ev("provider_network", json!({"network": false})).status, Status::Na);
        assert_eq!(ev("provider_network", json!({"network": true, "results": [{"host": "api.anthropic.com", "reachable": true}]})).status, Status::Pass);
        assert_eq!(ev("provider_network", json!({"network": true, "results": [{"host": "api.anthropic.com", "reachable": false}]})).status, Status::Warn);
    }

    #[test]
    fn compression_level_o0_findings() {
        assert_eq!(ev("compression.level_o0", json!({"o0_profiles": []})).status, Status::Pass);
        let w = ev("compression.level_o0", json!({"o0_profiles": ["ci_bot", "default"]}));
        assert_eq!((w.status, w.code.as_str()), (Status::Warn, "level_o0_profiles"));
        let s = serde_json::to_string(&w.items).unwrap();
        assert!(s.contains("ci_bot") && s.contains("default"), "{s}");
        assert!(w.detail.contains("whole"), "{}", w.detail);
        assert_eq!(ev("compression.level_o0", json!({})).code, "bad_facts");
    }

    #[test]
    fn install_admins_findings() {
        assert_eq!(ev("install.admins", json!({"mode": "local"})).status, Status::Na);
        let one = json!({"mode": "shared", "several_orgs": false, "env_set": false, "admins": []});
        assert_eq!(ev("install.admins", one).code, "install_admins_one_org");
        let unknown = ev("install.admins", json!({"mode": "shared", "several_orgs": null}));
        assert_eq!((unknown.status, unknown.code.as_str()), (Status::Warn, "install_admins_orgs_unknown"));
        let dflt = ev("install.admins", json!({"mode": "shared", "several_orgs": true, "env_set": false,
                                               "admins": [{"name": "admin", "ok": true}]}));
        assert_eq!((dflt.status, dflt.code.as_str()), (Status::Warn, "install_admins_default"));
        let ok = json!({"mode": "shared", "several_orgs": true, "env_set": true, "admins": [{"name": "ops", "ok": true}]});
        assert_eq!(ev("install.admins", ok).status, Status::Pass);
        let bad = ev("install.admins", json!({"mode": "shared", "several_orgs": true, "env_set": true,
                                              "admins": [{"name": "ops", "ok": true}, {"name": "gone", "ok": false}]}));
        assert_eq!((bad.status, bad.code.as_str()), (Status::Fail, "install_admin_invalid"));
        assert!(serde_json::to_string(&bad.items).unwrap().contains("gone"));
    }

    #[test]
    fn identity_listener_findings() {
        assert_eq!(ev("identity.listener", json!({"mode": "local", "listener": null})).status, Status::Na);
        let ok = json!({"mode": "shared", "listener": {"healthy": true, "seconds_since_healthy": 0.5, "unhealthy_episodes": 0}});
        assert_eq!(ev("identity.listener", ok).status, Status::Pass);
        let unknown = ev("identity.listener", json!({"mode": "shared", "listener": null}));
        assert_eq!((unknown.status, unknown.code.as_str()), (Status::Warn, "listener_unknown"));
    }

    fn unhealthy_for(since: Value) -> Verdict {
        ev("identity.listener", json!({"mode": "shared",
            "listener": {"healthy": false, "seconds_since_healthy": since, "unhealthy_episodes": 1}}))
    }

    #[test]
    fn identity_listener_sustained_boundary() {
        assert_eq!(LISTENER_SUSTAINED_S, 60.0);
        for (since, status, code) in [
            (json!(0.0), Status::Warn, "listener_unhealthy_brief"),
            (json!(59.9), Status::Warn, "listener_unhealthy_brief"),
            (json!(60.0), Status::Warn, "listener_unhealthy_brief"), // at the bound: not yet sustained
            (json!(60.001), Status::Fail, "listener_unhealthy"),
            (json!(3600), Status::Fail, "listener_unhealthy"),
            (Value::Null, Status::Warn, "listener_unhealthy_brief"), // no duration known: never a failure
        ] {
            let v = unhealthy_for(since.clone());
            assert_eq!((v.status, v.code.as_str()), (status, code), "since {since}");
        }
    }

    #[test]
    fn wrong_shapes_fail_closed_never_panic() {
        for c in CHECKS {
            for facts in [Value::Null, json!("x"), json!([]), json!({})] {
                let v = ev(c, facts);
                assert!(matches!(v.status, Status::Fail | Status::Na | Status::Pass | Status::Warn));
            }
        }
        assert_eq!(ev("database", Value::Null).code, "bad_facts");
        assert_eq!(ev("nope", json!({})).code, "unknown_check");
        assert_eq!(serde_json::from_str::<Value>(&evaluate_text("database", "not json")).unwrap()["code"], json!("bad_facts"));
    }

    #[test]
    fn edit_distance_basics() {
        assert_eq!(edit_distance("kitten", "sitting"), 3);
        assert_eq!(edit_distance("abc", "abc"), 0);
        assert_eq!(edit_distance("", "ab"), 2);
    }
}
