//! `cc-handoff` command line.

use cc_handoff::analysis::{build_report, report_json, Prices};
use cc_handoff::render::render_text;
use cc_handoff::transcript::load_session;
use std::path::Path;
use std::process::ExitCode;

const USAGE: &str = "usage: cc-handoff replay <main.jsonl> [--json <out.json>] [--all-kinds]";

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args.first().map(String::as_str) != Some("replay") {
        eprintln!("{USAGE}");
        return ExitCode::from(2);
    }
    let (mut path, mut json, mut all) = (None, None, false);
    let mut it = args[1..].iter();
    while let Some(a) = it.next() {
        match a.as_str() {
            "--all-kinds" => all = true,
            "--json" => match it.next() {
                Some(p) => json = Some(p.clone()),
                None => {
                    eprintln!("{USAGE}");
                    return ExitCode::from(2);
                }
            },
            x if !x.starts_with("--") && path.is_none() => path = Some(x.to_string()),
            _ => {
                eprintln!("{USAGE}");
                return ExitCode::from(2);
            }
        }
    }
    let Some(path) = path else {
        eprintln!("{USAGE}");
        return ExitCode::from(2);
    };
    let session = match load_session(Path::new(&path)) {
        Ok(s) => s,
        Err(e) => {
            eprintln!("cc-handoff: {path}: {e}");
            return ExitCode::from(1);
        }
    };
    let report = build_report(&session, &Prices::anthropic_opus());
    print!("{}", render_text(&session, &report, all));
    if let Some(out) = json {
        let v = match report_json(&session, &report) {
            Ok(v) => v,
            Err(e) => {
                eprintln!("cc-handoff: {e}");
                return ExitCode::from(1);
            }
        };
        if let Err(e) = std::fs::write(&out, serde_json::to_string_pretty(&v).unwrap_or_default()) {
            eprintln!("cc-handoff: {out}: {e}");
            return ExitCode::from(1);
        }
    }
    ExitCode::SUCCESS
}
