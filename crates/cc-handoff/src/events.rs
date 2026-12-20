//! File-event extraction from turns.

use crate::model::*;
use regex::Regex;
use std::sync::LazyLock;

static LINE_PREFIX: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^\s*\d+\t").unwrap());
static SHELL_RES: LazyLock<Vec<Regex>> = LazyLock::new(|| {
    vec![
        Regex::new(r#"(?m)(?:^|[\s;|&])(?:cat|echo|printf)[^\n>]*?>{1,2}\s*['"]?([^\s'";|&<>]+)"#).unwrap(),
        Regex::new(r#"(?m)\btee\s+(?:-a\s+)?['"]?([^\s'";|&<>]+)"#).unwrap(),
        Regex::new(r#"(?i)\b(?:Set-Content|Out-File|Add-Content)\b[^\n]*?(?:-(?:Path|FilePath)\s+)?['"]?([A-Za-z]:[^\s'";|]+|[\w./\\-]+\.\w{1,6})"#).unwrap(),
    ]
});

/// Script output lines such as `wrote /c/x/brief.md: 446 lines`.
static REPORTED_RE: LazyLock<Regex> = LazyLock::new(|| {
    let abs = r#"(?:[A-Za-z]:[\\/]|/)[^\s'",]+"#;
    let rel = r#"[^\s'",:]*[\\/][^\s'",:]*|[^\s'",:/\\]+\.[A-Za-z]\w{0,5}\b"#;
    Regex::new(&format!(
        r#"(?im)^(?:(?:wrote|written to|saved to)\s+['"]?({abs}|{rel})|created\s+['"]?({abs}))"#
    ))
    .unwrap()
});
static REMINDER_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?s)<system-reminder>.*?</system-reminder>").unwrap());

const DOC_EXTS: [&str; 6] = ["md", "txt", "json", "yaml", "yml", "toml"];

/// Normalize a path to a canonical forward-slash form, joined with `cwd` if relative.
pub fn normalize_path(path: &str, cwd: &str) -> String {
    // git-bash/MSYS drive paths: /c/foo or /c -> c:/foo
    let msys;
    let pb = path.as_bytes();
    let path = if pb.len() >= 2
        && pb[0] == b'/'
        && pb[1].is_ascii_alphabetic()
        && (pb.len() == 2 || pb[2] == b'/')
    {
        msys = format!("{}:{}", pb[1] as char, &path[2..]);
        msys.as_str()
    } else {
        path
    };
    let b = path.as_bytes();
    let absolute = path.starts_with('/')
        || path.starts_with('\\')
        || (b.len() >= 2 && b[0].is_ascii_alphabetic() && b[1] == b':');
    let joined = if !absolute && !cwd.is_empty() {
        format!("{}/{}", cwd, path)
    } else {
        path.to_string()
    };
    let s = joined.replace('\\', "/");
    let sb = s.as_bytes();
    let drive = sb.len() >= 2 && sb[0].is_ascii_alphabetic() && sb[1] == b':';
    let leading = s.starts_with('/');
    let mut parts: Vec<&str> = Vec::new();
    for seg in s.split('/') {
        match seg {
            "" | "." => {}
            ".." => {
                if parts.last().is_some_and(|p| *p != ".." && !(drive && parts.len() == 1)) {
                    parts.pop();
                } else if !leading && !drive {
                    parts.push("..");
                }
            }
            x => parts.push(x),
        }
    }
    let mut out = parts.join("/");
    if leading {
        out.insert(0, '/');
    }
    if drive {
        out = out.to_lowercase();
    }
    if drive && out.len() == 2 {
        out.push('/');
    }
    out
}

/// Classify a path as a document or code by extension.
pub fn kind_of(path: &str) -> Kind {
    match path.rsplit_once('.') {
        Some((_, ext)) if DOC_EXTS.contains(&ext.to_lowercase().as_str()) => Kind::Document,
        _ => Kind::Code,
    }
}

/// Blake3 hex hash of text, first 16 chars.
pub fn content_hash(text: &str) -> String {
    blake3::hash(text.as_bytes()).to_hex()[..16].to_string()
}

/// Hash of a Read tool result with line-number prefixes stripped.
pub fn read_hash(tool_result: &str) -> String {
    let cleaned = REMINDER_RE.replace_all(tool_result, "");
    let stripped: Vec<String> = cleaned
        .split('\n')
        .map(|l| LINE_PREFIX.replace(l, "").into_owned())
        .collect();
    content_hash(&stripped.join("\n"))
}

fn tokens_of(text: &str) -> u32 {
    text.chars().count().div_ceil(4) as u32
}

fn is_temp(norm: &str) -> bool {
    norm.contains("/appdata/local/temp/") || norm.contains("/tmp/") || norm.contains("/scratchpad/")
}

fn str_field<'a>(v: &'a serde_json::Value, key: &str) -> Option<&'a str> {
    v.get(key).and_then(|x| x.as_str())
}

/// Extract file events from a turn. Returns events and the count of skipped calls.
pub fn extract_events(turn: &Turn, cwd: &str) -> (Vec<FileEvent>, u32) {
    let mut out = Vec::new();
    let mut skipped = 0u32;
    let mk = |path: &str, op: Op, hash: Option<String>, uncertain: bool, tokens: u32| {
        let file = normalize_path(path, cwd);
        FileEvent {
            agent: turn.agent.clone(),
            time: turn.time.clone(),
            kind: kind_of(&file),
            temp: is_temp(&file),
            file,
            op,
            hash,
            uncertain,
            tokens,
        }
    };
    for c in &turn.calls {
        let inp = &c.input;
        match c.name.as_str() {
            "Read" => match str_field(inp, "file_path") {
                Some(p) => {
                    let r = turn.results.get(&c.id);
                    let partial = inp.get("offset").is_some() || inp.get("limit").is_some();
                    let bad = r.is_some_and(|t| {
                        t.contains("<system-reminder>")
                            || t.starts_with("Error")
                            || t.starts_with("<tool_use_error>")
                    });
                    out.push(mk(p, Op::Read, r.filter(|_| !partial && !bad).map(|t| read_hash(t)), false, r.map_or(0, |t| tokens_of(t))));
                }
                None => skipped += 1,
            },
            "Write" => match (str_field(inp, "file_path"), str_field(inp, "content")) {
                (Some(p), Some(t)) => out.push(mk(p, Op::Write, Some(content_hash(t)), false, tokens_of(t))),
                _ => skipped += 1,
            },
            "Edit" | "MultiEdit" | "NotebookEdit" => {
                match str_field(inp, "file_path").or_else(|| str_field(inp, "notebook_path")) {
                    Some(p) => out.push(mk(p, Op::Edit, None, false, 0)),
                    None => skipped += 1,
                }
            }
            "Bash" | "PowerShell" => {
                let first = out.len();
                if let Some(cmd) = str_field(inp, "command") {
                    for re in SHELL_RES.iter() {
                        for cap in re.captures_iter(cmd) {
                            let t = &cap[1];
                            if t == "/dev/null" || t.eq_ignore_ascii_case("nul") || t.contains('$') {
                                continue;
                            }
                            out.push(mk(t, Op::Write, None, true, 0));
                        }
                    }
                }
                if let Some(res) = turn.results.get(&c.id) {
                    for cap in REPORTED_RE.captures_iter(res) {
                        let t = cap.get(1).or(cap.get(2)).map_or("", |m| m.as_str()).trim_end_matches([':', '.', ';', ')']);
                        if t.is_empty() {
                            continue;
                        }
                        let ev = mk(t, Op::Write, None, true, 0);
                        if out[first..].iter().any(|e| e.file == ev.file) {
                            continue;
                        }
                        out.push(ev);
                    }
                }
            }
            name => {
                let Some(p) = str_field(inp, "path").or_else(|| str_field(inp, "file_path")) else { continue };
                let n = name.to_lowercase();
                let op = if n.contains("read") {
                    Op::Read
                } else if n.contains("write") || n.contains("create") || n.contains("save") {
                    Op::Write
                } else if n.contains("edit") || n.contains("replace") || n.contains("patch") {
                    Op::Edit
                } else {
                    continue;
                };
                let content = str_field(inp, "content");
                out.push(mk(p, op, content.map(content_hash), false, content.map_or(0, tokens_of)));
            }
        }
    }
    (out, skipped)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn turn(calls: Vec<ToolCall>, results: &[(&str, &str)]) -> Turn {
        Turn { agent: "main".into(), time: "2026-10-09T10:00:00Z".into(), calls, assistant: true,
               results: results.iter().map(|(k, v)| (k.to_string(), v.to_string())).collect() }
    }
    fn call(id: &str, name: &str, input: serde_json::Value) -> ToolCall {
        ToolCall { id: id.into(), name: name.into(), input }
    }

    #[test]
    fn windows_paths_normalise_to_one_file() {
        assert_eq!(normalize_path(r"C:\a\B.md", ""), normalize_path("c:/a/b.md", ""));
        assert_eq!(normalize_path(r"docs\x.md", r"C:\repo"), normalize_path(r"C:\repo\docs\x.md", ""));
        assert_eq!(normalize_path("/home/u/a/../b.md", ""), "/home/u/b.md");
    }

    #[test]
    fn msys_drive_paths_and_drive_roots() {
        let w = normalize_path(r"C:\Users\X\a.md", "");
        assert_eq!(normalize_path("/c/Users/X/a.md", ""), w);
        assert_eq!(w, "c:/users/x/a.md");
        assert_eq!(normalize_path("/c", ""), "c:/");
        assert_eq!(normalize_path(r"C:\", ""), "c:/");
        assert_eq!(normalize_path("C:", ""), "c:/");
        let t = turn(vec![call("w", "Write", json!({"file_path": "/c/Users/u/AppData/Local/Temp/x.py", "content": ""}))], &[]);
        let ev = &extract_events(&t, "").0[0];
        assert!(ev.temp);
        assert_eq!(ev.file, "c:/users/u/appdata/local/temp/x.py");
    }

    #[test]
    fn kinds() {
        assert_eq!(kind_of("a/plan.MD"), Kind::Document);
        assert_eq!(kind_of("x.yml"), Kind::Document);
        assert_eq!(kind_of("src/lib.rs"), Kind::Code);
    }

    #[test]
    fn read_write_edit_events() {
        let t = turn(vec![
            call("r1", "Read", json!({"file_path": r"C:\repo\brief.md"})),
            call("w1", "Write", json!({"file_path": r"C:\repo\report.md", "content": "hello"})),
            call("e1", "Edit", json!({"file_path": r"C:\repo\src\x.py", "old_string": "a", "new_string": "b"})),
            call("g1", "Grep", json!({"pattern": "x"})),
        ], &[("r1", "     1\tline one\n     2\tline two")]);
        let (ev, skipped) = extract_events(&t, r"C:\repo");
        assert_eq!(skipped, 0);
        assert_eq!(ev.len(), 3);
        assert_eq!(ev[0].op, Op::Read);
        assert_eq!(ev[0].hash.as_deref(), Some(content_hash("line one\nline two").as_str()));
        assert_eq!(ev[1].op, Op::Write);
        assert_eq!(ev[1].hash.as_deref(), Some(content_hash("hello").as_str()));
        assert_eq!(ev[2].op, Op::Edit);
        assert!(ev[2].hash.is_none() && ev[2].kind == Kind::Code);
    }

    #[test]
    fn shell_writes_are_uncertain_events() {
        let t = turn(vec![
            call("b1", "Bash", json!({"command": "cat > .superpowers/sdd/x/progress.md <<'EOF'\nhi\nEOF"})),
            call("b2", "Bash", json!({"command": "echo done >> notes.txt"})),
            call("p1", "PowerShell", json!({"command": "Set-Content -Path out.json -Value 1"})),
            call("b3", "Bash", json!({"command": "ls -la"})),
        ], &[]);
        let (ev, _) = extract_events(&t, "/repo");
        let files: Vec<_> = ev.iter().map(|e| e.file.clone()).collect();
        assert_eq!(files, vec!["/repo/.superpowers/sdd/x/progress.md", "/repo/notes.txt", "/repo/out.json"]);
        assert!(ev.iter().all(|e| e.uncertain && e.op == Op::Write));
    }

    #[test]
    fn missing_or_odd_inputs_are_skipped_not_panics() {
        let t = turn(vec![
            call("r1", "Read", json!({})),
            call("w1", "Write", json!({"file_path": 5})),
            call("f1", "write_file", json!({"path": "a.md", "content": "x"})),
        ], &[]);
        let (ev, skipped) = extract_events(&t, "/r");
        assert_eq!(skipped, 2);
        assert_eq!(ev.len(), 1); // OpenAI-style function call by name
        assert_eq!(ev[0].op, Op::Write);
    }

    fn reported(cmd: &str, res: &str) -> Vec<FileEvent> {
        let t = turn(vec![call("b", "Bash", json!({"command": cmd}))], &[("b", res)]);
        extract_events(&t, r"C:\repo").0
    }

    #[test]
    fn script_reported_paths_become_uncertain_writes() {
        let ev = reported("bash task-brief plan.md 3",
            "wrote /c/contextcompiler/.superpowers/sdd/x/task-3-brief.md: 446 lines\n");
        assert_eq!(ev.len(), 1);
        assert_eq!(ev[0].file, "c:/contextcompiler/.superpowers/sdd/x/task-3-brief.md");
        assert!(ev[0].uncertain && ev[0].op == Op::Write && ev[0].hash.is_none() && ev[0].tokens == 0);

        let ev = reported("bash review-diff a b",
            "wrote /c/contextcompiler/.superpowers/sdd/x/review-aea69a93..693fbb24.diff: 1 commit(s), 13375 bytes");
        assert_eq!(ev.len(), 1);
        assert_eq!(ev[0].file, "c:/contextcompiler/.superpowers/sdd/x/review-aea69a93..693fbb24.diff");

        let ev = reported("run.ps1", "Wrote C:\\repo\\a.md\n");
        assert_eq!(ev.len(), 1);
        assert_eq!(ev[0].file, "c:/repo/a.md");

        let ev = reported("run.sh", "saved to out/b.json, done");
        assert_eq!(ev[0].file, "c:/repo/out/b.json");
    }

    #[test]
    fn mid_sentence_wrote_is_ignored() {
        assert!(reported("ls", "I wrote the code\nfile was written to disk").is_empty());
    }

    #[test]
    fn reported_path_is_deduped_against_command_write() {
        let ev = reported("echo hi > /c/repo/a.md", "wrote /c/repo/a.md: 1 lines");
        assert_eq!(ev.len(), 1);
    }

    #[test]
    fn partial_and_error_reads_have_no_hash() {
        let mk_read = |inp: serde_json::Value, res: &str| {
            let t = turn(vec![call("r", "Read", inp)], &[("r", res)]);
            extract_events(&t, "").0.remove(0)
        };
        let full = mk_read(json!({"file_path": "/a/b.md"}), "     1\tx");
        assert!(full.hash.is_some());
        assert!(mk_read(json!({"file_path": "/a/b.md", "offset": 5}), "     1\tx").hash.is_none());
        assert!(mk_read(json!({"file_path": "/a/b.md", "limit": 5}), "     1\tx").hash.is_none());
        assert!(mk_read(json!({"file_path": "/a/b.md"}), "Error: File does not exist").hash.is_none());
        assert!(mk_read(json!({"file_path": "/a/b.md"}), "<tool_use_error>nope</tool_use_error>").hash.is_none());
        assert!(mk_read(json!({"file_path": "/a/b.md"}), "     1\tx\n<system-reminder>w</system-reminder>").hash.is_none());
        assert_eq!(read_hash("     1\tx\n<system-reminder>w</system-reminder>"), read_hash("     1\tx\n"));
    }

    #[test]
    fn prose_and_indented_lines_are_not_reported_paths() {
        assert!(reported("git log", "    Created docs/plan.md\n").is_empty());
        assert!(reported("cat x", "Created README.md for the crate\n").is_empty());
        assert!(reported("x", "Wrote 1.2.3\n").is_empty());
        assert!(reported("x", "  wrote /c/repo/a.md\n").is_empty());
        assert_eq!(reported("x", "Created /c/repo/a.md\n").len(), 1);
    }

    #[test]
    fn temp_paths_are_marked() {
        let t = turn(vec![call("w", "Write", json!({"file_path": r"C:\Users\u\AppData\Local\Temp\claude\x\scratchpad\a.py", "content": ""}))], &[]);
        assert!(extract_events(&t, "").0[0].temp);
    }
}
