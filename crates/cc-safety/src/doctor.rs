//! The setup doctor's check model (ten-minute setup design 7): the seven ways a first install breaks, each a `Check` with a status,
//! the reason, the fix and whether `aq doctor --fix` may apply it. The host only gathers `Facts` (sockets, files, versions);
//! what they mean is decided here. Nothing in a check carries a secret or a configuration value.
use serde::{Deserialize, Serialize};

/// The outcome of one check.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Status {
    /// Nothing to do.
    Pass,
    /// Works, but look at it.
    Warn,
    /// Broken.
    Fail,
    /// Does not apply here (nothing wired, nothing running).
    Na,
}

/// One check: what it found, why it matters, the fix, and whether the fix may be applied without a person.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Check {
    /// A stable id, one of [`IDS`].
    pub id: &'static str,
    /// The outcome.
    pub status: Status,
    /// Why it is a problem (empty on pass and na).
    pub why: String,
    /// What fixes it, in words a person can follow (empty on pass and na).
    pub fix: String,
    /// True when `aq doctor --fix --yes` applies the fix itself.
    pub auto_fixable: bool,
}

/// The check ids, in report order: the seven failures of the design.
pub const IDS: [&str; 7] = [
    "client_not_routed",
    "proxy_stale",
    "port_busy",
    "provider_key_missing",
    "admin_password_mismatch",
    "embedded_db_failed",
    "dashboard_bundle_missing",
];

/// Whether the client `aq` wired still sends its requests through the proxy.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct ClientFacts {
    /// `aq` recorded wiring this client (`.cc/init.json`).
    pub wired: bool,
    /// The client's settings still carry the wiring.
    pub wiring_present: bool,
    /// The proxy has seen a request from the client since it was wired.
    pub request_seen: bool,
}

/// The running proxy and the installed package.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct ProxyFacts {
    /// A proxy answers.
    pub running: bool,
    /// The version the running proxy reports (empty when unknown).
    pub running_version: String,
    /// The version installed now.
    pub installed_version: String,
}

/// One port `aq` wants.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct PortFacts {
    /// `dashboard` or `proxy`.
    pub name: String,
    /// The port.
    pub port: u16,
    /// Something that is not this install's service holds it.
    pub busy_by_other: bool,
    /// The next free port after it (0 when none was found).
    pub next_free: u16,
}

/// Whether the proxy has a provider key to use.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct ProviderFacts {
    /// The client sends its own key.
    pub client_sends_key: bool,
    /// A provider key variable is set in the proxy's environment.
    pub env_key: bool,
    /// A provider key is stored in the proxy's configuration.
    pub config_key: bool,
}

/// The admin sign-in.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct AdminFacts {
    /// A dashboard answers.
    pub dashboard_up: bool,
    /// The one-time password file is on disk.
    pub password_file: bool,
    /// The dashboard accepts the password on file (None: not tried).
    pub db_accepts: Option<bool>,
}

/// The embedded database.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct EmbeddedDbFacts {
    /// This install uses the embedded database.
    pub used: bool,
    /// The `pgserver` package is importable (the `[local]` extra).
    pub pgserver_installed: bool,
    /// The database answers.
    pub started: bool,
    /// A lock file of a dead process is in its data directory.
    pub lock_stale: bool,
}

/// What the host found, grouped by failure.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default)]
pub struct Facts {
    /// The wired client.
    pub client: ClientFacts,
    /// The proxy and the package version.
    pub proxy: ProxyFacts,
    /// The ports.
    pub ports: Vec<PortFacts>,
    /// The provider key.
    pub provider: ProviderFacts,
    /// The admin sign-in.
    pub admin: AdminFacts,
    /// The embedded database.
    pub embedded_db: EmbeddedDbFacts,
    /// The dashboard bundle ships with this install.
    pub bundle_present: bool,
}

fn check(id: &'static str, status: Status, why: &str, fix: &str, auto_fixable: bool) -> Check {
    Check { id, status, why: why.to_string(), fix: fix.to_string(), auto_fixable }
}

fn ok(id: &'static str) -> Check {
    check(id, Status::Pass, "", "", false)
}

fn na(id: &'static str) -> Check {
    check(id, Status::Na, "", "", false)
}

/// All seven checks over the facts, in [`IDS`] order.
pub fn evaluate(f: &Facts) -> Vec<Check> {
    vec![client(f), stale_proxy(f), ports(f), provider_key(f), admin_password(f), embedded_db(f), bundle(f)]
}

fn client(f: &Facts) -> Check {
    let id = IDS[0];
    let c = &f.client;
    if !c.wired {
        return na(id);
    }
    if !c.wiring_present {
        return check(id, Status::Fail, "the wiring was removed from the client's settings, so its requests bypass the proxy",
                     "re-wire it (`aq doctor --fix --yes`), then restart the client", true);
    }
    if !c.request_seen {
        return check(id, Status::Warn, "the client is wired but no request has reached the proxy: it has probably not been restarted",
                     "restart the client (Claude Code or your editor) so it reads the new settings", false);
    }
    ok(id)
}

fn stale_proxy(f: &Facts) -> Check {
    let id = IDS[1];
    let p = &f.proxy;
    if !p.running || p.running_version.is_empty() || p.installed_version.is_empty() {
        return na(id);
    }
    if p.running_version != p.installed_version {
        return check(id, Status::Warn,
                     &format!("the running proxy is version {} but version {} is installed: it is still running the old code", p.running_version, p.installed_version),
                     "restart the proxy (`aq doctor --fix --yes`, or `aq down` then `aq up`)", true);
    }
    ok(id)
}

fn ports(f: &Facts) -> Check {
    let id = IDS[2];
    let busy: Vec<&PortFacts> = f.ports.iter().filter(|p| p.busy_by_other).collect();
    if busy.is_empty() {
        return ok(id);
    }
    let why = busy.iter().map(|p| format!("port {} (the {}) is used by another program", p.port, p.name)).collect::<Vec<_>>().join("; ");
    let all_have_free = busy.iter().all(|p| p.next_free != 0);
    let fix = if all_have_free {
        let moves = busy.iter().map(|p| format!("{} to {}", p.name, p.next_free)).collect::<Vec<_>>().join(", ");
        format!("move {moves} and rewrite the wiring (`aq doctor --fix --yes`)")
    } else {
        "stop the other program, or start with `aq up --proxy-port N --dashboard-port N` on free ports".to_string()
    };
    check(id, Status::Fail, &why, &fix, all_have_free)
}

fn provider_key(f: &Facts) -> Check {
    let id = IDS[3];
    if !f.proxy.running {
        return na(id);
    }
    let k = &f.provider;
    if k.client_sends_key || k.env_key || k.config_key {
        return ok(id);
    }
    check(id, Status::Warn, "the client sends no provider key and the proxy has none, so its first request is refused (provider_key_missing)",
          "export ANTHROPIC_API_KEY (or OPENAI_API_KEY) in the shell that starts the proxy, then `aq down` and `aq up`; aq never writes a key into a file",
          false)
}

fn admin_password(f: &Facts) -> Check {
    let id = IDS[4];
    let a = &f.admin;
    if !a.dashboard_up {
        return na(id);
    }
    if !a.password_file {
        return check(id, Status::Fail, "there is no admin password on file, so you cannot sign in", "issue a new one-time sign-in link (`aq doctor --fix --yes`)", true);
    }
    if a.db_accepts == Some(false) {
        return check(id, Status::Fail, "the password on file is not the one the dashboard has, so signing in is refused",
                     "issue a new one-time sign-in link (`aq doctor --fix --yes`)", true);
    }
    ok(id)
}

fn embedded_db(f: &Facts) -> Check {
    let id = IDS[5];
    let d = &f.embedded_db;
    if !d.used {
        return na(id);
    }
    if !d.pgserver_installed {
        return check(id, Status::Fail, "the embedded database needs the pgserver package, which the local extra installs",
                     "pip install \"agentqila[local]\"", false);
    }
    if d.lock_stale {
        return check(id, Status::Fail, "a dead process left its lock in the database's data directory, so the database cannot start",
                     "make sure no other `aq up` is running (`aq down`), then remove the stale postmaster.pid in the data directory and run `aq up`", false);
    }
    if !d.started {
        return check(id, Status::Fail, "the embedded database did not start", "read logs/postgres.log in the aq home, fix what it names, then `aq up`", false);
    }
    ok(id)
}

fn bundle(f: &Facts) -> Check {
    let id = IDS[6];
    if f.bundle_present {
        return ok(id);
    }
    check(id, Status::Fail, "this install was built from source and has no dashboard bundle, so the dashboard cannot show pages",
          "install the wheel instead: pip install agentqila", false)
}

/// The action `aq doctor --fix --yes` takes for a check id: `free_port`, `restart_proxy`, `rewire` or `signin_link`; None when
/// the fix is manual.
pub fn action_for(id: &str) -> Option<&'static str> {
    match id {
        "port_busy" => Some("free_port"),
        "proxy_stale" => Some("restart_proxy"),
        "client_not_routed" => Some("rewire"),
        "admin_password_mismatch" => Some("signin_link"),
        _ => None,
    }
}

/// The checks as JSON: `[{id, status, why, fix, auto_fixable}]`. A facts object of the wrong shape is refused.
pub fn evaluate_json(facts_json: &str) -> Result<String, String> {
    let facts: Facts = serde_json::from_str(facts_json).map_err(|e| format!("bad_facts: {e}"))?;
    serde_json::to_string(&evaluate(&facts)).map_err(|e| e.to_string())
}

/// The exit code of a run: 0 when every check passes or does not apply, 1 for warnings, 2 for failures.
pub fn exit_code(checks: &[Check]) -> i32 {
    if checks.iter().any(|c| c.status == Status::Fail) {
        2
    } else if checks.iter().any(|c| c.status == Status::Warn) {
        1
    } else {
        0
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn one(f: &Facts, id: &str) -> Check {
        evaluate(f).into_iter().find(|c| c.id == id).unwrap()
    }

    fn clean() -> Facts {
        Facts {
            client: ClientFacts { wired: true, wiring_present: true, request_seen: true },
            proxy: ProxyFacts { running: true, running_version: "1.0".into(), installed_version: "1.0".into() },
            ports: vec![PortFacts { name: "proxy".into(), port: 8760, busy_by_other: false, next_free: 0 }],
            provider: ProviderFacts { env_key: true, ..Default::default() },
            admin: AdminFacts { dashboard_up: true, password_file: true, db_accepts: Some(true) },
            embedded_db: EmbeddedDbFacts { used: true, pgserver_installed: true, started: true, lock_stale: false },
            bundle_present: true,
        }
    }

    #[test]
    fn the_ids_are_the_seven_failures_in_order_and_a_clean_install_passes_all() {
        let all = evaluate(&clean());
        assert_eq!(all.iter().map(|c| c.id).collect::<Vec<_>>(), IDS);
        assert!(all.iter().all(|c| c.status == Status::Pass && c.why.is_empty() && c.fix.is_empty() && !c.auto_fixable), "{all:?}");
        assert_eq!(exit_code(&all), 0);
    }

    #[test]
    fn nothing_wired_and_nothing_running_is_not_applicable_never_a_failure() {
        let all = evaluate(&Facts { bundle_present: true, ..Default::default() });
        for id in ["client_not_routed", "proxy_stale", "provider_key_missing", "admin_password_mismatch", "embedded_db_failed"] {
            assert_eq!(all.iter().find(|c| c.id == id).unwrap().status, Status::Na, "{id}");
        }
        assert_eq!(exit_code(&all), 0);
    }

    #[test]
    fn client_not_routed_wiring_removed_is_a_fixable_failure_and_not_restarted_is_a_manual_warning() {
        let mut f = clean();
        f.client.wiring_present = false;
        let c = one(&f, "client_not_routed");
        assert_eq!((c.status, c.auto_fixable), (Status::Fail, true));
        assert!(c.why.contains("bypass the proxy") && c.fix.contains("re-wire") && c.fix.contains("restart the client"));
        let mut f = clean();
        f.client.request_seen = false;
        let c = one(&f, "client_not_routed");
        assert_eq!((c.status, c.auto_fixable), (Status::Warn, false));
        assert!(c.fix.contains("restart the client"));
    }

    #[test]
    fn a_stale_proxy_after_an_upgrade_is_fixed_by_a_restart() {
        let mut f = clean();
        f.proxy.running_version = "0.9".into();
        let c = one(&f, "proxy_stale");
        assert_eq!((c.status, c.auto_fixable), (Status::Warn, true));
        assert!(c.why.contains("0.9") && c.why.contains("1.0") && c.fix.contains("restart the proxy"));
        f.proxy.running_version = String::new(); // unknown version: not judged
        assert_eq!(one(&f, "proxy_stale").status, Status::Na);
    }

    #[test]
    fn a_busy_port_names_the_next_free_one_and_is_fixable_only_when_one_exists() {
        let mut f = clean();
        f.ports = vec![PortFacts { name: "proxy".into(), port: 8760, busy_by_other: true, next_free: 8761 }];
        let c = one(&f, "port_busy");
        assert_eq!((c.status, c.auto_fixable), (Status::Fail, true));
        assert!(c.why.contains("8760") && c.fix.contains("proxy to 8761"));
        f.ports[0].next_free = 0;
        let c = one(&f, "port_busy");
        assert_eq!((c.status, c.auto_fixable), (Status::Fail, false));
        assert!(c.fix.contains("--proxy-port"));
        f.ports[0].busy_by_other = false; // our own service on it is not a conflict
        assert_eq!(one(&f, "port_busy").status, Status::Pass);
    }

    #[test]
    fn no_provider_key_is_explained_and_never_auto_fixed() {
        let mut f = clean();
        f.provider = ProviderFacts::default();
        let c = one(&f, "provider_key_missing");
        assert_eq!((c.status, c.auto_fixable), (Status::Warn, false));
        assert!(c.fix.contains("ANTHROPIC_API_KEY") && c.fix.contains("never writes a key"));
        for k in [ProviderFacts { client_sends_key: true, ..Default::default() }, ProviderFacts { config_key: true, ..Default::default() }] {
            f.provider = k;
            assert_eq!(one(&f, "provider_key_missing").status, Status::Pass);
        }
        f.proxy.running = false;
        f.provider = ProviderFacts::default();
        assert_eq!(one(&f, "provider_key_missing").status, Status::Na);
    }

    #[test]
    fn a_lost_or_mismatched_admin_password_gets_a_new_sign_in_link() {
        let mut f = clean();
        f.admin.db_accepts = Some(false);
        let c = one(&f, "admin_password_mismatch");
        assert_eq!((c.status, c.auto_fixable), (Status::Fail, true));
        assert!(c.fix.contains("sign-in link"));
        f.admin = AdminFacts { dashboard_up: true, password_file: false, db_accepts: None };
        assert_eq!(one(&f, "admin_password_mismatch").status, Status::Fail);
        f.admin = AdminFacts { dashboard_up: true, password_file: true, db_accepts: None }; // not tried: not judged a failure
        assert_eq!(one(&f, "admin_password_mismatch").status, Status::Pass);
    }

    #[test]
    fn the_embedded_database_failures_print_their_own_fix_and_are_manual() {
        let mut f = clean();
        f.embedded_db.pgserver_installed = false;
        let c = one(&f, "embedded_db_failed");
        assert_eq!((c.status, c.auto_fixable), (Status::Fail, false));
        assert!(c.fix.contains("agentqila[local]"));
        f.embedded_db = EmbeddedDbFacts { used: true, pgserver_installed: true, started: false, lock_stale: true };
        assert!(one(&f, "embedded_db_failed").fix.contains("postmaster.pid"));
        f.embedded_db.lock_stale = false;
        assert!(one(&f, "embedded_db_failed").fix.contains("logs/postgres.log"));
        f.embedded_db.used = false;
        assert_eq!(one(&f, "embedded_db_failed").status, Status::Na);
    }

    #[test]
    fn a_source_build_without_the_bundle_says_to_install_the_wheel() {
        let mut f = clean();
        f.bundle_present = false;
        let c = one(&f, "dashboard_bundle_missing");
        assert_eq!((c.status, c.auto_fixable), (Status::Fail, false));
        assert!(c.fix.contains("pip install agentqila"));
    }

    #[test]
    fn auto_fixable_checks_each_have_an_action_and_manual_ones_do_not() {
        let mut f = clean();
        f.client.wiring_present = false;
        f.proxy.running_version = "0.9".into();
        f.ports = vec![PortFacts { name: "proxy".into(), port: 8760, busy_by_other: true, next_free: 8761 }];
        f.provider = ProviderFacts::default();
        f.admin.db_accepts = Some(false);
        f.embedded_db.pgserver_installed = false;
        f.bundle_present = false;
        for c in evaluate(&f) {
            assert_eq!(action_for(c.id).is_some(), c.auto_fixable, "{}", c.id);
            assert!(c.status != Status::Pass && !c.why.is_empty() && !c.fix.is_empty(), "{}", c.id);
        }
        assert_eq!(exit_code(&evaluate(&f)), 2);
    }

    #[test]
    fn json_round_trip_and_bad_facts() {
        let out = evaluate_json(r#"{"bundle_present": false}"#).unwrap();
        let v: serde_json::Value = serde_json::from_str(&out).unwrap();
        assert_eq!(v.as_array().unwrap().len(), 7);
        let b = v.as_array().unwrap().iter().find(|c| c["id"] == "dashboard_bundle_missing").unwrap();
        assert_eq!((b["status"].as_str(), b["auto_fixable"].as_bool()), (Some("fail"), Some(false)));
        assert!(evaluate_json("[1]").unwrap_err().starts_with("bad_facts"));
    }
}
