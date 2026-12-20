//! Allow-listed command heads for shell tool calls.
//!
//! A shell tool call carries arbitrary text. This module reduces it to at most three heads, each an executable
//! (`cargo`) or an executable plus subcommand (`cargo test`), and nothing else. Safe by construction: every token it
//! can return is looked up in the embedded allow-list (`data/command_heads.json`); arguments, flags, paths, URLs and
//! environment assignments are never copied to the output. Anything inside quotes is opaque, and shell wrappers
//! (`bash`, `sudo`, `env`, ...) are not in the list, so they yield nothing.

use serde_json::Value;
use std::collections::HashMap;
use std::sync::OnceLock;

const ALLOW_LIST: &str = include_str!("../data/command_heads.json");
const MAX_HEADS: usize = 3;
/// Only the first part of a very long command is examined.
const MAX_SCAN_BYTES: usize = 32 * 1024;

struct AllowList {
    executables: Vec<String>,
    subcommands: HashMap<String, Vec<String>>,
}

fn allow_list() -> &'static AllowList {
    static LIST: OnceLock<AllowList> = OnceLock::new();
    LIST.get_or_init(|| {
        let v: Value = serde_json::from_str(ALLOW_LIST).expect("embedded command_heads.json is valid");
        let strings = |x: &Value| -> Vec<String> {
            x.as_array().map(|a| a.iter().filter_map(|s| s.as_str().map(str::to_string)).collect()).unwrap_or_default()
        };
        let subcommands = v["subcommands"]
            .as_object()
            .map(|m| m.iter().map(|(k, s)| (k.clone(), strings(s))).collect())
            .unwrap_or_default();
        AllowList { executables: strings(&v["executables"]), subcommands }
    })
}

/// True for the tool names whose input is a shell command: `Bash`, `shell`, `exec_command`, `local_shell`.
pub fn is_shell_tool(tool_name: &str) -> bool {
    matches!(tool_name, "Bash" | "shell" | "exec_command" | "local_shell")
}

/// Extract the allow-listed command heads (at most three, in order) from a shell tool call's JSON input.
///
/// The command is read from `command` (string) or `cmd` (string, or array of strings joined with spaces). Returns an
/// empty list for a non-shell tool, invalid JSON, a missing or non-string command, or when nothing is allow-listed.
pub fn command_heads(tool_name: &str, input_json: &str) -> Vec<String> {
    if !is_shell_tool(tool_name) {
        return Vec::new();
    }
    let Ok(v) = serde_json::from_str::<Value>(input_json) else { return Vec::new() };
    let Some(command) = read_command(&v) else { return Vec::new() };
    heads_of(truncate(&command))
}

fn read_command(v: &Value) -> Option<String> {
    for key in ["command", "cmd"] {
        match v.get(key) {
            Some(Value::String(s)) => return Some(s.clone()),
            Some(Value::Array(a)) => {
                let parts: Option<Vec<&str>> = a.iter().map(Value::as_str).collect();
                if let Some(p) = parts {
                    return Some(p.join(" "));
                }
            }
            _ => {}
        }
    }
    None
}

fn truncate(s: &str) -> &str {
    if s.len() <= MAX_SCAN_BYTES {
        return s;
    }
    let mut end = MAX_SCAN_BYTES;
    while !s.is_char_boundary(end) {
        end -= 1;
    }
    &s[..end]
}

/// Split on `&&`, `||`, `;`, `|`, `&` and newlines that sit outside quotes. An unterminated quote makes the rest opaque.
fn segments(s: &str) -> Vec<&str> {
    let b = s.as_bytes();
    let (mut out, mut start, mut i, mut quote) = (Vec::new(), 0, 0, 0u8);
    while i < b.len() {
        let c = b[i];
        if quote != 0 {
            if c == quote {
                quote = 0;
            }
        } else if c == b'"' || c == b'\'' || c == b'`' {
            quote = c;
        } else if matches!(c, b';' | b'|' | b'&' | b'\n' | b'\r') {
            out.push(&s[start..i]);
            start = i + 1;
        }
        i += 1;
    }
    out.push(&s[start..]);
    out
}

/// Whitespace-separated tokens; whitespace inside quotes does not split.
fn tokens(seg: &str) -> Vec<&str> {
    let b = seg.as_bytes();
    let (mut out, mut start, mut quote) = (Vec::new(), None::<usize>, 0u8);
    for (i, &c) in b.iter().enumerate() {
        if quote != 0 {
            if c == quote {
                quote = 0;
            }
            continue;
        }
        if c.is_ascii_whitespace() {
            if let Some(s) = start.take() {
                out.push(&seg[s..i]);
            }
        } else {
            if start.is_none() {
                start = Some(i);
            }
            if c == b'"' || c == b'\'' || c == b'`' {
                quote = c;
            }
        }
    }
    if let Some(s) = start {
        out.push(&seg[s..]);
    }
    out
}

fn is_env_assignment(tok: &str) -> bool {
    match tok.split_once('=') {
        Some((name, _)) => {
            let mut ch = name.chars();
            matches!(ch.next(), Some(c) if c.is_ascii_alphabetic() || c == '_')
                && ch.all(|c| c.is_ascii_alphanumeric() || c == '_')
        }
        None => false,
    }
}

fn exe_name(tok: &str) -> String {
    let base = tok.rsplit(|c| c == '/' || c == '\\').next().unwrap_or("").to_ascii_lowercase();
    base.strip_suffix(".exe").map(str::to_string).unwrap_or(base)
}

fn head_of(seg: &str) -> Option<String> {
    let toks = tokens(seg);
    let mut it = toks.into_iter().skip_while(|t| is_env_assignment(t));
    let first = it.next()?;
    if first.starts_with(['"', '\'', '`']) {
        return None;
    }
    let exe = exe_name(first);
    if matches!(exe.as_str(), "cd" | "pushd" | "set" | "export") {
        return None;
    }
    let list = allow_list();
    let exe = list.executables.iter().find(|e| **e == exe)?;
    let sub = it.next().map(str::to_ascii_lowercase).and_then(|s| {
        list.subcommands.get(exe.as_str()).and_then(|subs| subs.iter().find(|x| **x == s)).cloned()
    });
    Some(match sub {
        Some(s) => format!("{exe} {s}"),
        None => exe.clone(),
    })
}

fn heads_of(command: &str) -> Vec<String> {
    segments(command).into_iter().filter_map(head_of).take(MAX_HEADS).collect()
}

/// The fixed text that replaces a credential value in a captured command (one-way: nothing is kept to restore it).
pub const REDACTED: &str = "[REDACTED_SECRET]";

/// The full command of a shell tool call with credential values replaced one-way, for the opt-in full-command capture.
///
/// `None` for a non-shell tool, invalid JSON or a missing command. The text is cut to the first 32 KiB. Replaced:
/// values of credential-named flags (`--token=x`, `--password x`, `--api-key x`), values of environment assignments
/// (`API_KEY=x`, any upper-case `NAME=x`, also `'password=x'` inside a quote), `-u user:pass` / `-uuser:pass`, `-pX` (any
/// tool), `-p X` / `-p=X` (mysql, mariadb, sshpass, docker), `-a X` / `--pass X` (redis-cli), `-w X` (ldapsearch and
/// ldap* tools); flags are case-sensitive, so `-P 3306` and psql / redis-cli `-p` ports stay. Credential-named headers
/// and JSON pairs (plain or shell-escaped `\"token\":\"x\"`; keys include pass, passwd, password), `Authorization:` / `Bearer` / `Basic` values, URL user info
/// (`scheme://user:pass@`) and key-shaped tokens (`sk-...`, `ghp_...`, ...). This is a first pass only: the caller
/// still runs the secret guard and the storage gate. Over-redaction is accepted; a leak is not.
pub fn command_text(tool_name: &str, input_json: &str) -> Option<String> {
    if !is_shell_tool(tool_name) {
        return None;
    }
    let v: Value = serde_json::from_str(input_json).ok()?;
    let command = read_command(&v)?;
    Some(redact_command_secrets(truncate(&command)))
}

fn scrub_rules() -> &'static Vec<(regex::Regex, String)> {
    static RULES: OnceLock<Vec<(regex::Regex, String)>> = OnceLock::new();
    RULES.get_or_init(|| {
        let v = r#"(?:"[^"]*"?|'[^']*'?|[^\s"']+)"#;
        let name = r"[A-Za-z0-9_.-]*(?:token|passw(?:or)?d|pwd|secret|api[-_]?key|apikey|access[-_]?key|private[-_]?key|auth|credential|cookie|session)[A-Za-z0-9_.-]*";
        let hname = r"[A-Za-z0-9_-]*(?:key|token|secret|auth|cookie|passw|session|credential)[A-Za-z0-9_-]*\s*:";
        let jname = r#""[A-Za-z0-9_.-]*(?:pass(?:w(?:or)?d)?|pwd|token|secret|api[-_]?key|apikey|auth|credential|cookie|session)[A-Za-z0-9_.-]*"\s*:\s*"#;
        let jname_esc = r#""[A-Za-z0-9_.-]*(?:pass(?:w(?:or)?d)?|pwd|token|secret|api[-_]?key|apikey|auth|credential|cookie|session)[A-Za-z0-9_.-]*"#;
        let vc = r#"(?:"[^"]*:[^"]*"?|'[^']*:[^']*'?|[^\s"']*:[^\s"']*)"#;
        // a value not yet redacted (so a repeated pass moves on to the next flag)
        let vp = r#"(?:"[^"]*"?|'[^']*'?|[^\s"'\[][^\s"']*)"#;
        // (executables, case-sensitive password flags): only where the flag really takes a password
        let pw_flags = |exes: &str, flags: &str| {
            format!(r"(^|[\s;&|(])((?i:(?:[^\s;&|]*[/\\])?(?:{exes})(?:\.exe)?)\s(?:[^;&|\r\n]*?\s)?(?:{flags})(?:=|\s+)){vp}")
        };
        [
            // headers whose name looks like a credential: -H "X-Api-Key: v", --header 'Cookie: v', -H Name:v
            (format!(r#"(?i)(^|\s)(-H|--header)(=|\s*)"({hname})[^"]*"?"#), format!("${{1}}${{2}}${{3}}\"${{4}} {REDACTED}\"")),
            (format!(r#"(?i)(^|\s)(-H|--header)(=|\s*)'({hname})[^']*'?"#), format!("${{1}}${{2}}${{3}}'${{4}} {REDACTED}'")),
            (format!(r#"(?i)(^|\s)(-H|--header)(=|\s+)({hname})[^\s"']*"#), format!("${{1}}${{2}}${{3}}${{4}}{REDACTED}")),
            // shell-escaped JSON pairs inside a double-quoted argument: \"password\":\"v\"
            (format!(r#"(?i)(\\{jname_esc}\\"\s*:\s*)(?:\\"(?:[^"\\]|\\[^"])*(?:\\")?|[^\s",}}\]\\]+)"#), format!("${{1}}\\\"{REDACTED}\\\"")),
            // JSON-ish pairs: "password":"v", "token": "v", "api_key": 123
            (format!(r#"(?i)({jname})"[^"]*"?"#), format!("${{1}}\"{REDACTED}\"")),
            (format!(r#"(?i)({jname})[^\s",}}\]]+"#), format!("${{1}}{REDACTED}")),
            // user:password credentials: curl -u / --user / --proxy-user (value redacted whole)
            (format!(r"(^|\s)(-u|--user|--proxy-user|-U)(=|\s+){vc}"), format!("${{1}}${{2}}${{3}}{REDACTED}")),
            // attached user:password (curl -ubob:pw)
            (r#"(^|\s)-u([^\s"'=:-][^\s"':]*):[^\s"']*"#.to_string(), format!("${{1}}-u{REDACTED}")),
            // separate password flags, case-sensitive (mysql -P is a port): -p for mysql/mariadb/sshpass/docker,
            // -a / --pass for redis-cli, -w for ldapsearch; psql and redis-cli -p are ports and stay
            (pw_flags("mysql|mariadb|sshpass|docker", "-p"), format!("${{1}}${{2}}{REDACTED}")),
            (pw_flags("redis-cli", "-a|--pass"), format!("${{1}}${{2}}{REDACTED}")),
            (pw_flags("ldapsearch|ldapmodify|ldapadd|ldapdelete|ldapwhoami", "-w"), format!("${{1}}${{2}}{REDACTED}")),
            // a password attached to a short flag (mysql -pS3cret): any -p<value>, over-redacting by design
            (r#"(^|\s)-p[^\s"'=-][^\s"']*"#.to_string(), format!("${{1}}-p{REDACTED}")),
            // URL user info: scheme://user:pass@host
            (r"(?i)([a-z][a-z0-9+.-]*://)[^\s/@'\x22]+@".to_string(), format!("${{1}}{REDACTED}@")),
            // Authorization header values, Bearer / Basic credentials (to the end of the quoted or bare value)
            (r#"(?i)\b(authorization\s*[:=]\s*)(?:"[^"]*"?|'[^']*'?|[^"'\r\n]+)"#.to_string(), format!("${{1}}{REDACTED}")),
            (r#"(?i)\b((?:bearer|basic|token)\s+)[A-Za-z0-9._~+/=-]{4,}"#.to_string(), format!("${{1}}{REDACTED}")),
            // credential-named flags: --token=x, --password x, -p? (named only)
            (format!(r"(?i)(^|\s)(--?{name})(=|\s+){v}"), format!("${{1}}${{2}}${{3}}{REDACTED}")),
            // environment assignments: any NAME=value whose name looks like a credential, and any upper-case NAME
            (format!(r#"(?i)(^|[\s;&|("'])({name})={v}"#), format!("${{1}}${{2}}={REDACTED}")),
            (format!(r"(^|[\s;&|(])([A-Z_][A-Z0-9_]*)={v}"), format!("${{1}}${{2}}={REDACTED}")),
            // key-shaped tokens anywhere
            (r"\b(?:sk|pk|rk)[-_][A-Za-z0-9_-]{4,}|\b(?:ghp|gho|ghs|ghu|github_pat|glpat|xox[abprs])[-_][A-Za-z0-9_-]{4,}|\bAKIA[A-Z0-9]{12,}|\beyJ[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]+)*".to_string(), REDACTED.to_string()),
        ]
        .into_iter()
        .map(|(p, r)| (regex::Regex::new(&p).expect("valid scrub pattern"), r))
        .collect()
    })
}

/// Replace credential values in a command line (see [`command_text`]). Never panics; any input yields a string.
pub fn redact_command_secrets(command: &str) -> String {
    let mut out = command.to_string();
    for (re, rep) in scrub_rules() {
        // a few passes: a rule that matched one flag of a segment can then reach the next one
        for _ in 0..8 {
            let next = re.replace_all(&out, rep.as_str()).into_owned();
            if next == out {
                break;
            }
            out = next;
        }
    }
    out
}

#[cfg(test)]
mod capture_tests {
    use super::*;

    fn r(s: &str) -> String {
        redact_command_secrets(s)
    }

    #[test]
    fn credentials_are_replaced() {
        for (cmd, leak) in [
            ("cargo test --token=sk-live-123456", "123456"),
            ("cargo test --token sk-live-123456", "123456"),
            ("API_KEY=hunter2xyz cargo test", "hunter2xyz"),
            ("db_password=hunter2xyz run", "hunter2xyz"),
            (r#"curl -H "Authorization: Bearer abc123def" https://x"#, "abc123def"),
            ("curl -H 'authorization: basic Zm9vOmJhcg==' x", "Zm9vOmJhcg"),
            ("psql postgres://bob:pa55word@db/x", "pa55word"),
            ("tool --password s3cr3tv4lue", "s3cr3tv4lue"),
            ("git push https://user1:abcdef123456@example.com/x", "abcdef123456"),
            ("echo sk-ant-api03-zzzzzzzz", "zzzzzzzz"),
            ("curl -u bob:hunter2pw https://x", "hunter2pw"),
            ("curl --user bob:hunter2pw https://x", "hunter2pw"),
            ("mysql -uroot -pS3cretPw db", "S3cretPw"),
            (r#"curl -H "X-Api-Key: abc123xyz" https://x"#, "abc123xyz"),
            ("curl -H 'Cookie: sid=abc123xyz' https://x", "abc123xyz"),
            (r#"curl --header "X-Auth-Thing: abc123xyz" x"#, "abc123xyz"),
            (r#"curl -d '{"password":"abc123xyz"}' x"#, "abc123xyz"),
            (r#"curl -d '{"token": "abc123xyz"}' x"#, "abc123xyz"),
            (r#"echo {"api_key":"abc123xyz"}"#, "abc123xyz"),
            ("tool --token abc123xyz", "abc123xyz"),
            ("tool --secret abc123xyz", "abc123xyz"),
            (r#"curl -d "{\"password\":\"hunter2xyz\"}" x"#, "hunter2xyz"),
            (r#"curl -d "{\"token\": \"hunter2xyz\"}" x"#, "hunter2xyz"),
            (r#"curl -d "{\"api_key\":\"hunter2xyz\"}" x"#, "hunter2xyz"),
            (r#"curl -d "{\"secret\":\"hunter2xyz\"}" x"#, "hunter2xyz"),
            ("curl -d 'password=hunter2xyz' x", "hunter2xyz"),
            (r#"curl -d "password=hunter2xyz" x"#, "hunter2xyz"),
            ("docker login -u bob -p hunter2xyz", "hunter2xyz"),
            ("sshpass -p hunter2xyz ssh host", "hunter2xyz"),
            ("mysql -u root -p hunter2xyz db", "hunter2xyz"),
            ("mysql -h h -P 3306 -p pw1234", "pw1234"),
            ("mysql -h h -p pw1234 -P 3306", "pw1234"),
            ("mysql -P 3306 -p pw1234 -P 1 -p pw5678 db", "pw5678"),
            ("mysql -P 3306 -p pw1234 -P 1 -p pw5678 db", "pw1234"),
            ("redis-cli -a pw1234", "pw1234"),
            ("redis-cli -h h -p 6379 -a pw1234", "pw1234"),
            ("redis-cli --pass pw1234", "pw1234"),
            ("redis-cli -a=pw1234", "pw1234"),
            ("ldapsearch -w pw1234 -D cn=x", "pw1234"),
            ("ldapsearch -x -D cn=x -w pw1234", "pw1234"),
            ("docker login -p=pw1234", "pw1234"),
            ("curl -ubob:pw1234 https://x", "pw1234"),
            (r#"curl -d '{"pass":"pw1234"}' x"#, "pw1234"),
            (r#"curl -d '{"passwd":"pw1234"}' x"#, "pw1234"),
            (r#"curl -d "{\"pass\":\"pw1234\"}" x"#, "pw1234"),
        ] {
            let out = r(cmd);
            assert!(!out.contains(leak), "{cmd} -> {out}");
            assert!(out.contains(REDACTED), "{cmd} -> {out}");
        }
    }

    #[test]
    fn plain_commands_are_kept() {
        assert_eq!(r("cargo test -p cc-safety --release"), "cargo test -p cc-safety --release");
        assert_eq!(r("git status && ls -la"), "git status && ls -la");
        assert_eq!(r("cargo test -p pkg"), "cargo test -p pkg");
        assert_eq!(r("pytest -p plugin"), "pytest -p plugin");
        assert_eq!(r("git push -u origin main"), "git push -u origin main");
        assert_eq!(r("psql -h h -p 5432 db"), "psql -h h -p 5432 db");
        assert_eq!(r("redis-cli -p 6379 ping"), "redis-cli -p 6379 ping");
        assert_eq!(r("mysql -h h -P 3306 db"), "mysql -h h -P 3306 db");
    }

    #[test]
    fn command_text_reads_shell_tools_only() {
        assert_eq!(command_text("Bash", r#"{"command":"git status"}"#).as_deref(), Some("git status"));
        assert_eq!(command_text("Read", r#"{"command":"git status"}"#), None);
        assert_eq!(command_text("Bash", "not json"), None);
        assert_eq!(command_text("Bash", r#"{"other":1}"#), None);
        let long = format!(r#"{{"command":"{}"}}"#, "é".repeat(40_000));
        assert!(command_text("Bash", &long).unwrap().len() <= MAX_SCAN_BYTES);
    }
}
