//! First-run onboarding rules (ten-minute setup): which agent clients a machine has and which of them `aq quickstart` wires,
//! the preset it applies, what a failed "governed: yes" proof points to, and the one-time sign-in link decision.
//!
//! Pure rules over facts the host passes in (paths that exist, environment variable NAMES, clock values). No file, network or
//! environment access, and no secret value ever enters: only key names are looked at.
#![allow(missing_docs)] // plain data rows; the names are the documentation

/// The clients quickstart knows about. The list is fixed; CLI choices and UI options come from here.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Client {
    ClaudeCode,
    Codex,
    Cursor,
    VsCode,
    Sdk,
}

impl Client {
    pub const ALL: [Client; 5] = [Client::ClaudeCode, Client::Codex, Client::Cursor, Client::VsCode, Client::Sdk];

    /// Stable id.
    pub fn id(self) -> &'static str {
        match self {
            Client::ClaudeCode => "claude_code",
            Client::Codex => "codex",
            Client::Cursor => "cursor",
            Client::VsCode => "vscode",
            Client::Sdk => "sdk",
        }
    }

    /// Name shown to people.
    pub fn label(self) -> &'static str {
        match self {
            Client::ClaudeCode => "Claude Code",
            Client::Codex => "Codex",
            Client::Cursor => "Cursor",
            Client::VsCode => "VS Code",
            Client::Sdk => "Anthropic / OpenAI SDK",
        }
    }

    pub fn from_id(id: &str) -> Option<Client> {
        Client::ALL.iter().copied().find(|c| c.id() == id)
    }
}

/// Operating systems with their own settings locations.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Os {
    Windows,
    MacOs,
    Linux,
}

impl Os {
    /// `windows`/`win32`, `macos`/`darwin`, `linux` (anything else is refused, not guessed).
    pub fn parse(raw: &str) -> Result<Os, String> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "windows" | "win32" | "nt" => Ok(Os::Windows),
            "macos" | "darwin" => Ok(Os::MacOs),
            "linux" => Ok(Os::Linux),
            other => Err(format!("unknown operating system {other:?}; choose one of windows, macos, linux")),
        }
    }
}

fn join(home: &str, rest: &str) -> String {
    format!("{}/{}", home.replace('\\', "/").trim_end_matches('/'), rest)
}

fn editor_dir(os: Os, home: &str, app: &str) -> String {
    match os {
        Os::Windows => join(home, &format!("AppData/Roaming/{app}/User")),
        Os::MacOs => join(home, &format!("Library/Application Support/{app}/User")),
        Os::Linux => join(home, &format!(".config/{app}/User")),
    }
}

/// The paths whose existence shows the client is present (the host checks which of them exist and passes those back). A
/// `cmd:<name>` entry means "the command is on PATH". Always `/` separated.
pub fn client_paths(client: Client, home: &str, os: Os) -> Vec<String> {
    match client {
        Client::ClaudeCode => vec![join(home, ".claude/settings.json"), join(home, ".claude"), "cmd:claude".to_string()],
        Client::Codex => vec![join(home, ".codex/config.toml"), join(home, ".codex"), "cmd:codex".to_string()],
        Client::Cursor => vec![format!("{}/settings.json", editor_dir(os, home, "Cursor")), editor_dir(os, home, "Cursor")],
        Client::VsCode => vec![format!("{}/settings.json", editor_dir(os, home, "Code")), editor_dir(os, home, "Code")],
        Client::Sdk => Vec::new(),
    }
}

/// The provider key variables that mean a plain SDK is in use (names only).
pub const SDK_KEY_VARS: [&str; 2] = ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"];

/// One row of the detection table.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Detected {
    pub client: Client,
    pub found: bool,
    pub will_wire: bool,
    pub reason: String,
}

fn norm(p: &str, os: Os) -> String {
    let s = p.replace('\\', "/");
    let s = s.trim_end_matches('/').to_string();
    if os == Os::Windows {
        s.to_ascii_lowercase()
    } else {
        s
    }
}

/// Which clients are present and which quickstart will wire. `existing_paths` are the entries of `client_paths` that exist.
/// Claude Code and Codex are wired by file edit; Cursor is detected but queued, VS Code points at `aq adopt apply vscode`; a plain SDK gets two
/// printed environment lines instead of file edits.
pub fn detect_clients(home: &str, os: &str, env_keys: &[String], existing_paths: &[String]) -> Result<Vec<Detected>, String> {
    let os = Os::parse(os)?;
    let have: Vec<String> = existing_paths.iter().map(|p| norm(p, os)).collect();
    let mut out = Vec::new();
    for c in Client::ALL {
        let found = match c {
            Client::Sdk => SDK_KEY_VARS.iter().any(|v| env_keys.iter().any(|k| k == v)),
            _ => client_paths(c, home, os).iter().any(|p| have.contains(&norm(p, os))),
        };
        let (will_wire, reason) = match (c, found) {
            (_, false) => (false, "not found".to_string()),
            (Client::ClaudeCode, true) => (true, "settings.json gets the proxy URL and a one-app token".to_string()),
            (Client::Codex, true) => (true, "config.toml gets the proxy URL".to_string()),
            (Client::VsCode, true) => (false, "found; wire it with `aq adopt apply vscode` (preview adopter, edits chatLanguageModels.json)".to_string()),
            (Client::Cursor, true) => (false, "found; wiring is queued (Cursor documents no settings file for its base URL)".to_string()),
            (Client::Sdk, true) => (false, "no file edit: two environment lines are printed for you to set".to_string()),
        };
        out.push(Detected { client: c, found, will_wire, reason });
    }
    Ok(out)
}

/// How an application is governed. The list is fixed; CLI choices, the `CC_DEPLOYMENT_MODE` setting's options and the
/// dashboard dropdown all come from here.
pub static MODES: [&str; 3] = ["proxy", "embedded", "hybrid"];

/// A mode id; anything else is refused with the choice list.
pub fn parse_mode(raw: &str) -> Result<&'static str, String> {
    let want = raw.trim().to_ascii_lowercase();
    MODES.iter().copied().find(|m| *m == want).ok_or_else(|| format!("unknown mode {raw:?}; choose one of {}", MODES.join(", ")))
}

/// The mode quickstart proposes when none is named: the preset's own default, except that a machine with a Python project
/// and no CLI agent (no Claude Code, no Codex) has nothing to put behind a proxy, so it proposes `embedded`. `hybrid` is
/// never proposed on its own: it is chosen.
pub fn propose_mode(preset_mode: &str, claude_code: bool, codex: bool, python_project: bool) -> &'static str {
    if !claude_code && !codex && python_project {
        return "embedded";
    }
    MODES.iter().copied().find(|m| *m == preset_mode).unwrap_or("proxy")
}

/// Does this mode start a proxy process? (`embedded` governs in the application's own process against the dashboard.)
pub fn mode_starts_proxy(mode: &str) -> bool {
    matches!(mode, "proxy" | "hybrid")
}

/// Does this mode govern in the application's process (needs `.env` credentials and the one import line)?
pub fn mode_is_embedded(mode: &str) -> bool {
    matches!(mode, "embedded" | "hybrid")
}

/// The one line an embedded or hybrid application adds.
pub const EMBEDDED_IMPORT_LINE: &str = "import context_compiler.autowire";

/// Hybrid refuses a project whose environment already points an SDK at the proxy: that SDK is the embedded application, and an
/// embedded client behind the proxy is refused on every call (`embedded_behind_proxy`). `pairs` are the `KEY=value` entries
/// of the project's `.env` (and the shell) whose names end in `_BASE_URL`; `proxy_url` is the proxy's address. The answer is
/// the refusal with its fix line, or None.
pub fn hybrid_guard(pairs: &[(String, String)], proxy_url: &str) -> Option<String> {
    let proxy = proxy_url.trim().trim_end_matches('/').to_ascii_lowercase();
    if proxy.is_empty() {
        return None;
    }
    pairs.iter().find(|(k, v)| {
        let v = v.trim().trim_matches(|c| c == '"' || c == '\'').trim_end_matches('/').to_ascii_lowercase();
        k.ends_with("_BASE_URL") && (v == proxy || v.starts_with(&format!("{proxy}/")))
    }).map(|(k, _)| {
        format!("{k} already points at the proxy ({proxy_url}); in hybrid mode that SDK is the embedded application and the embedded client refuses every call behind the proxy (embedded_behind_proxy). Remove {k} from the project's .env (or the shell), or use `aq quickstart --mode proxy`, then run `aq quickstart --mode hybrid` again")
    })
}

pub use crate::instance_settings::{preset, preset_choices, presets, Preset, DEFAULT_PRESET};

/// Why a governed proof failed: the stage, the doctor check that covers it and the one line that fixes it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Failure {
    pub stage: &'static str,
    pub check: &'static str,
    pub fix: &'static str,
}

static FAILURES: [Failure; 10] = [
    Failure { stage: "proxy_down", check: "proxy", fix: "run `aq up` to start the proxy, then `aq quickstart` again" },
    Failure { stage: "dashboard_down", check: "dashboard", fix: "run `aq up` to start the dashboard, then `aq quickstart` again" },
    Failure { stage: "no_provider_key", check: "provider_keys", fix: "export ANTHROPIC_API_KEY (or OPENAI_API_KEY) in this shell, `aq down`, then `aq quickstart`" },
    Failure { stage: "request_refused", check: "proxy_status", fix: "run `aq doctor` and read the failing line; the proxy refused the request" },
    Failure { stage: "run_missing", check: "proxy_status", fix: "the request went out but no run was recorded: run `aq doctor`; restart with `aq down` then `aq quickstart`" },
    Failure { stage: "embedded_not_active", check: "credential_valid", fix: "the app did not govern itself (its own warning is above): run `aq doctor --wiring --wiring-mode embedded`, then `aq quickstart --mode embedded` again" },
    Failure { stage: "embedded_no_sdk", check: "event_accepted", fix: "the app has no provider SDK to govern, so no call was made: `pip install openai` (or `anthropic`) in this environment, then `aq quickstart --mode embedded` again" },
    Failure { stage: "embedded_run_missing", check: "event_accepted", fix: "the app made its call but the dashboard recorded no embedded run: run `aq doctor --wiring --wiring-mode embedded`; restart with `aq down` then `aq quickstart --mode embedded`" },
    Failure { stage: "application_mismatch", check: "application_bound", fix: "the proxy run and the embedded run belong to different applications: `aq quickstart --undo`, then `aq quickstart --mode hybrid`" },
    Failure { stage: "embedded_behind_proxy", check: "env_present", fix: "an SDK in this project points at the proxy while the embedded client governs it: remove its *_BASE_URL from .env, or use `--mode proxy`" },
];

/// The failure for a stage; an unknown stage is `None`.
pub fn failure(stage: &str) -> Option<Failure> {
    FAILURES.iter().copied().find(|f| f.stage == stage)
}

/// Every stage a failure can name, in order.
pub fn failure_stages() -> Vec<&'static str> {
    FAILURES.iter().map(|f| f.stage).collect()
}

/// The proof line, exactly: `governed: yes  mode: observe  run: <url>` or `governed: no  check: <id>  fix: <line>`.
pub fn governed_line(ok: bool, mode: &str, run_url: &str, failure_stage: &str) -> String {
    if ok {
        return format!("governed: yes  mode: {mode}  run: {run_url}");
    }
    match failure(failure_stage) {
        Some(f) => format!("governed: no  check: {}  fix: {}", f.check, f.fix),
        None => "governed: no  check: proxy_status  fix: run `aq doctor`".to_string(),
    }
}

/// Which path a proof ran through.
pub const RUNTIMES: [&str; 2] = ["proxy", "embedded"];

/// What the provider said to the proof request, as extra proof text. `key_sent`: the request carried a real provider key;
/// `status`: the provider's HTTP status as the proxy relayed it (0 = unknown). Returns the field to append to the proof line
/// and, when a real key was rejected (401/403), the fix line. The run was still governed either way.
pub fn provider_field(key_sent: bool, status: u32) -> (String, Option<String>) {
    if !key_sent {
        return ("provider: not checked (no key)".to_string(), None);
    }
    match status {
        401 | 403 => (
            format!("provider: {status} (key rejected)"),
            Some("fix: the provider refused your API key; export a valid ANTHROPIC_API_KEY (or OPENAI_API_KEY), `aq down`, then `aq quickstart`".to_string()),
        ),
        0 => ("provider: not checked (no answer)".to_string(), None),
        s => (format!("provider: {s}"), None),
    }
}

/// The proof line of one path. The proxy path keeps the plain line (`governed: yes  mode: observe  run: <url>`); the embedded
/// path names its runtime (`governed: yes  mode: observe  runtime: embedded  run: <url>`). A failure is the same line for both.
pub fn governed_line_for(runtime: &str, ok: bool, mode: &str, run_url: &str, failure_stage: &str) -> String {
    if ok && runtime == "embedded" {
        return format!("governed: yes  mode: {mode}  runtime: embedded  run: {run_url}");
    }
    governed_line(ok, mode, run_url, failure_stage)
}

/// The line that closes a hybrid proof: both runs landed on one application.
pub fn hybrid_line(application_id: &str) -> String {
    format!("hybrid: yes  application: {application_id}  (the proxy run and the embedded run belong to it)")
}

/// How long a sign-in link lives.
pub const SIGNIN_TTL_SECS: u64 = 300;

/// What to do with a presented one-time sign-in link.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SigninDecision {
    Allow,
    Expired,
    Used,
    NotLoopback,
}

impl SigninDecision {
    pub fn as_str(self) -> &'static str {
        match self {
            SigninDecision::Allow => "allow",
            SigninDecision::Expired => "expired",
            SigninDecision::Used => "used",
            SigninDecision::NotLoopback => "not_loopback",
        }
    }
}

/// Decide a presented link: refused unless the request came from loopback, the link was not used, and it is within its
/// lifetime. A link is never valid before it was issued.
pub fn signin_decision(issued_at: u64, now: u64, used: bool, from_loopback: bool) -> SigninDecision {
    if !from_loopback {
        return SigninDecision::NotLoopback;
    }
    if used {
        return SigninDecision::Used;
    }
    if now < issued_at || now - issued_at > SIGNIN_TTL_SECS {
        return SigninDecision::Expired;
    }
    SigninDecision::Allow
}

/// Is this peer address loopback (`127.0.0.0/8`, `::1`, or the IPv4-mapped form)?
pub fn is_loopback_peer(addr: &str) -> bool {
    let a = addr.trim();
    let a = a.strip_prefix("::ffff:").unwrap_or(a);
    a == "::1" || a.starts_with("127.") && a.split('.').count() == 4 && a.split('.').all(|p| p.parse::<u8>().is_ok())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn s(v: &[&str]) -> Vec<String> {
        v.iter().map(|x| x.to_string()).collect()
    }

    fn row(d: &[Detected], c: Client) -> Detected {
        d.iter().find(|x| x.client == c).cloned().unwrap()
    }

    #[test]
    fn claude_code_found_by_settings_file_on_every_os() {
        for (os, home) in [("linux", "/home/u"), ("macos", "/Users/u"), ("windows", "C:\\Users\\u")] {
            let d = detect_clients(home, os, &[], &s(&[&format!("{}/.claude/settings.json", home.replace('\\', "/"))])).unwrap();
            let r = row(&d, Client::ClaudeCode);
            assert!(r.found && r.will_wire, "{os}");
            assert!(!row(&d, Client::Codex).found);
        }
    }

    #[test]
    fn claude_code_found_by_command_on_path() {
        let d = detect_clients("/home/u", "linux", &[], &s(&["cmd:claude"])).unwrap();
        assert!(row(&d, Client::ClaudeCode).found);
    }

    #[test]
    fn codex_found_by_config_dir() {
        let d = detect_clients("/home/u", "linux", &[], &s(&["/home/u/.codex/"])).unwrap();
        let r = row(&d, Client::Codex);
        assert!(r.found && r.will_wire);
    }

    #[test]
    fn editor_settings_dirs_follow_the_os_table() {
        assert_eq!(client_paths(Client::Cursor, "C:\\Users\\u", Os::Windows)[1], "C:/Users/u/AppData/Roaming/Cursor/User");
        assert_eq!(client_paths(Client::Cursor, "/Users/u", Os::MacOs)[1], "/Users/u/Library/Application Support/Cursor/User");
        assert_eq!(client_paths(Client::Cursor, "/home/u", Os::Linux)[1], "/home/u/.config/Cursor/User");
        assert_eq!(client_paths(Client::VsCode, "/home/u", Os::Linux)[0], "/home/u/.config/Code/User/settings.json");
        assert_eq!(client_paths(Client::VsCode, "/Users/u", Os::MacOs)[1], "/Users/u/Library/Application Support/Code/User");
        assert_eq!(client_paths(Client::VsCode, "C:/Users/u", Os::Windows)[1], "C:/Users/u/AppData/Roaming/Code/User");
    }

    #[test]
    fn cursor_and_vscode_are_found_but_not_wired_here() {
        let d = detect_clients("/home/u", "linux", &[], &s(&["/home/u/.config/Cursor/User", "/home/u/.config/Code/User/settings.json"])).unwrap();
        for c in [Client::Cursor, Client::VsCode] {
            let r = row(&d, c);
            assert!(r.found && !r.will_wire, "{:?}", c);
        }
        assert!(row(&d, Client::VsCode).reason.contains("aq adopt apply vscode"));
        assert!(row(&d, Client::Cursor).reason.contains("queued"));
    }

    #[test]
    fn windows_paths_match_case_insensitively_and_other_os_do_not() {
        let w = detect_clients("C:\\Users\\U", "windows", &[], &s(&["c:/users/u/.claude"])).unwrap();
        assert!(row(&w, Client::ClaudeCode).found);
        let l = detect_clients("/home/U", "linux", &[], &s(&["/home/u/.claude"])).unwrap();
        assert!(!row(&l, Client::ClaudeCode).found);
    }

    #[test]
    fn sdk_found_by_key_name_only_and_never_wired_by_file() {
        let d = detect_clients("/home/u", "linux", &s(&["OPENAI_API_KEY", "PATH"]), &[]).unwrap();
        let r = row(&d, Client::Sdk);
        assert!(r.found && !r.will_wire && r.reason.contains("environment lines"));
        let none = detect_clients("/home/u", "linux", &s(&["PATH"]), &[]).unwrap();
        assert!(!row(&none, Client::Sdk).found);
    }

    #[test]
    fn nothing_found_wires_nothing_and_the_table_is_complete() {
        let d = detect_clients("/home/u", "linux", &[], &[]).unwrap();
        assert_eq!(d.len(), Client::ALL.len());
        assert!(d.iter().all(|r| !r.found && !r.will_wire && r.reason == "not found"));
    }

    #[test]
    fn unknown_os_is_refused_with_the_choices() {
        let e = detect_clients("/home/u", "plan9", &[], &[]).unwrap_err();
        assert!(e.contains("windows, macos, linux"));
        assert_eq!(Os::parse("win32"), Ok(Os::Windows));
        assert_eq!(Os::parse("darwin"), Ok(Os::MacOs));
    }

    #[test]
    fn solo_is_the_default_preset_and_observes_only() {
        let p = preset(DEFAULT_PRESET).unwrap();
        assert_eq!((p.id, p.governance, p.level, p.mode, p.content_capture), ("solo", "observe", "O1", "proxy", false));
        let e = preset("enterprise").unwrap_err();
        assert!(e.contains("solo"));
    }

    #[test]
    fn governed_line_is_exact_and_failure_names_a_doctor_check() {
        assert_eq!(governed_line(true, "observe", "http://127.0.0.1:8741/runs/abc", ""), "governed: yes  mode: observe  run: http://127.0.0.1:8741/runs/abc");
        let no = governed_line(false, "observe", "", "proxy_down");
        assert!(no.starts_with("governed: no  check: proxy  fix: "));
        for st in failure_stages() {
            let f = failure(st).unwrap();
            assert!(!f.check.is_empty() && !f.fix.is_empty());
        }
        assert!(failure("nonsense").is_none());
        assert!(governed_line(false, "observe", "", "nonsense").starts_with("governed: no  check: "));
    }

    #[test]
    fn signin_link_is_single_use_short_lived_and_loopback_only() {
        assert_eq!(signin_decision(1000, 1000, false, true), SigninDecision::Allow);
        assert_eq!(signin_decision(1000, 1000 + SIGNIN_TTL_SECS, false, true), SigninDecision::Allow);
        assert_eq!(signin_decision(1000, 1001 + SIGNIN_TTL_SECS, false, true), SigninDecision::Expired);
        assert_eq!(signin_decision(1000, 999, false, true), SigninDecision::Expired);
        assert_eq!(signin_decision(1000, 1001, true, true), SigninDecision::Used);
        assert_eq!(signin_decision(1000, 1001, false, false), SigninDecision::NotLoopback);
        assert_eq!(signin_decision(1000, 1001, true, false), SigninDecision::NotLoopback);
        assert!(SIGNIN_TTL_SECS <= 300);
    }

    #[test]
    fn loopback_peers() {
        for a in ["127.0.0.1", "127.9.9.9", "::1", "::ffff:127.0.0.1"] {
            assert!(is_loopback_peer(a), "{a}");
        }
        for a in ["10.0.0.5", "192.168.1.2", "0.0.0.0", "unknown", "127.0.0", "127.a.b.c", ""] {
            assert!(!is_loopback_peer(a), "{a}");
        }
    }
    #[test]
    fn deployment_mode_is_fixed_set() {
        assert_eq!(MODES, ["proxy", "embedded", "hybrid"]);
        assert_eq!(parse_mode(" Embedded "), Ok("embedded"));
        let e = parse_mode("mesh").unwrap_err();
        assert!(e.contains("proxy, embedded, hybrid"), "{e}");
        assert!(mode_starts_proxy("proxy") && mode_starts_proxy("hybrid") && !mode_starts_proxy("embedded"));
        assert!(mode_is_embedded("embedded") && mode_is_embedded("hybrid") && !mode_is_embedded("proxy"));
        // every preset's default is one of the modes
        assert!(presets().iter().all(|p| MODES.contains(&p.mode)));
    }

    #[test]
    fn a_python_project_without_a_cli_agent_proposes_embedded() {
        assert_eq!(propose_mode("proxy", false, false, true), "embedded");
        assert_eq!(propose_mode("proxy", true, false, true), "proxy");
        assert_eq!(propose_mode("proxy", false, true, false), "proxy");
        assert_eq!(propose_mode("proxy", false, false, false), "proxy");
        assert_eq!(propose_mode("nonsense", true, false, false), "proxy");
        assert_ne!(propose_mode("proxy", true, true, true), "hybrid");
    }

    #[test]
    fn hybrid_refuses_an_sdk_already_pointed_at_the_proxy() {
        let p = |k: &str, v: &str| vec![(k.to_string(), v.to_string())];
        let proxy = "http://127.0.0.1:8760";
        let bad = hybrid_guard(&p("ANTHROPIC_BASE_URL", "http://127.0.0.1:8760"), proxy).unwrap();
        assert!(bad.contains("embedded_behind_proxy") && bad.contains("ANTHROPIC_BASE_URL") && bad.contains("Remove"));
        assert!(hybrid_guard(&p("OPENAI_BASE_URL", "\"http://127.0.0.1:8760/v1\""), proxy).is_some());
        assert!(hybrid_guard(&p("OPENAI_BASE_URL", "http://127.0.0.1:8760/"), proxy).is_some());
        assert!(hybrid_guard(&p("OPENAI_BASE_URL", "https://api.openai.com/v1"), proxy).is_none());
        assert!(hybrid_guard(&p("OPENAI_BASE_URL", "http://127.0.0.1:87601"), proxy).is_none());
        assert!(hybrid_guard(&p("OTHER", "http://127.0.0.1:8760"), proxy).is_none());
        assert!(hybrid_guard(&[], proxy).is_none());
    }

    #[test]
    fn each_path_has_its_own_proof_line() {
        assert_eq!(governed_line_for("proxy", true, "observe", "u", ""), "governed: yes  mode: observe  run: u");
        assert_eq!(governed_line_for("embedded", true, "observe", "u", ""), "governed: yes  mode: observe  runtime: embedded  run: u");
        for st in ["embedded_not_active", "embedded_no_sdk", "embedded_run_missing", "application_mismatch", "embedded_behind_proxy"] {
            let l = governed_line_for("embedded", false, "observe", "", st);
            assert!(l.starts_with("governed: no  check: ") && l.contains("fix: "), "{l}");
        }
        assert!(hybrid_line("app_1").contains("application: app_1"));
    }

    #[test]
    fn no_sdk_is_its_own_failure_and_names_the_install() {
        let l = governed_line_for("embedded", false, "observe", "", "embedded_no_sdk");
        assert!(l.contains("pip install openai") && !l.contains("made its call"), "{l}");
    }
}
