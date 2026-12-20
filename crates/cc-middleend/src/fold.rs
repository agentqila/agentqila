//! Type folds for code and diffs (C3 R3 CT24).
//!
//! Lossy passes that run only when an item is over its budget. Both are pure functions of their input: they walk
//! lines in order and sort candidates by (size, position), never by hash order, so the same text and parameters give
//! the same bytes in every process. Each fold appends one in-band note that says what was folded and how to get it
//! back. The lossless diff header step ([`strip_diff_index`]) runs at every level.

use cc_hir::estimate_tokens;

/// Context lines kept on each side of a changed line.
const DIFF_KEEP_CONTEXT: usize = 1;
/// Bodies shorter than this many lines are not worth a marker.
const MIN_BODY_LINES: usize = 6;
/// Estimated tokens a fold marker costs.
const MARKER_TOKENS: u32 = 14;

/// Result of [`fold_diff`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DiffFold {
    /// The folded diff, ending with the note.
    pub text: String,
    /// Unchanged context lines dropped.
    pub unchanged_lines: usize,
    /// Hunks that lost context lines.
    pub hunks: usize,
    /// Generated files whose hunks were collapsed.
    pub generated_files: usize,
}

/// Result of [`fold_code`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CodeFold {
    /// The folded code, ending with the note.
    pub text: String,
    /// Function bodies folded.
    pub bodies: usize,
    /// Lines inside those bodies.
    pub lines: usize,
}

/// `index <sha>..<sha>[ mode]` as git prints it between the `diff --git` line and the `---` line.
fn is_index_line(line: &str) -> bool {
    let Some(rest) = line.trim_end().strip_prefix("index ") else { return false };
    let Some((a, b)) = rest.split_once("..") else { return false };
    let hex = |s: &str| s.len() >= 4 && s.bytes().all(|c| c.is_ascii_hexdigit());
    let b = b.split(' ').next().unwrap_or("");
    hex(a) && hex(b)
}

/// The lossless diff header step: drops `index <sha>..<sha>` lines and nothing else. `None` when there are none.
/// A removed or context line starts with `-` or a space, so a content line can never match.
pub fn strip_diff_index(text: &str) -> Option<String> {
    if !text.lines().any(is_index_line) {
        return None;
    }
    let kept: Vec<&str> = text.split('\n').filter(|l| !is_index_line(l)).collect();
    Some(kept.join("\n"))
}

/// Paths whose diffs are machine output: lock files, minified bundles, snapshots, generated protobuf code.
fn is_generated_path(path: &str) -> bool {
    let p = path.to_ascii_lowercase();
    let name = p.rsplit('/').next().unwrap_or(&p);
    const NAMES: &[&str] = &[
        "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "cargo.lock", "poetry.lock", "pipfile.lock",
        "composer.lock", "gemfile.lock", "go.sum", "uv.lock", "bun.lockb",
    ];
    const SUFFIXES: &[&str] = &[".min.js", ".min.css", ".snap", ".pb.go", "_pb2.py", "_pb2_grpc.py", ".generated.ts", ".map"];
    NAMES.contains(&name)
        || SUFFIXES.iter().any(|s| name.ends_with(s))
        || p.contains("/generated/")
        || p.starts_with("generated/")
}

/// The new-side path named by a `diff --git a/x b/x` line.
fn git_path(line: &str) -> Option<&str> {
    let rest = line.strip_prefix("diff --git ")?;
    let (_, b) = rest.rsplit_once(" b/")?;
    Some(b.trim())
}

/// `(old_count, new_count)` of a `@@ -a[,b] +c[,d] @@` header.
fn hunk_counts(line: &str) -> Option<(usize, usize)> {
    let rest = line.strip_prefix("@@ -")?;
    let (old, rest) = rest.split_once(' ')?;
    let new = rest.strip_prefix('+')?.split(' ').next()?;
    let count = |s: &str| -> Option<usize> {
        match s.split_once(',') {
            Some((_, n)) => n.parse().ok(),
            None => s.parse::<usize>().ok().map(|_| 1),
        }
    };
    Some((count(old)?, count(new)?))
}

/// Folds an over-budget diff: unchanged context beyond [`DIFF_KEEP_CONTEXT`] lines from a change is dropped, and
/// the hunks of generated files collapse to one marker with their added and removed counts. **Changed lines
/// (`+` / `-`) of any other file are never dropped**; file headers and `@@` lines stay. `None` when nothing was
/// folded or the result is not smaller.
pub fn fold_diff(text: &str) -> Option<DiffFold> {
    let lines: Vec<&str> = text.split('\n').collect();
    let mut out: Vec<String> = Vec::with_capacity(lines.len());
    let (mut unchanged, mut hunks, mut generated_files) = (0usize, 0usize, 0usize);
    let mut generated = false;
    let mut marker_at: Option<usize> = None; // index in `out` of the current generated file's marker
    let (mut file_add, mut file_del) = (0usize, 0usize);

    let finish_marker = |out: &mut Vec<String>, at: &mut Option<usize>, add: &mut usize, del: &mut usize| {
        if let Some(i) = at.take() {
            out[i] = format!("[cc: generated file, +{add} -{del} lines collapsed]");
        }
        *add = 0;
        *del = 0;
    };

    let mut i = 0;
    while i < lines.len() {
        let line = lines[i];
        if line.starts_with("diff --git ") {
            finish_marker(&mut out, &mut marker_at, &mut file_add, &mut file_del);
            generated = git_path(line).is_some_and(is_generated_path);
        } else if line.starts_with("--- ") && lines.get(i + 1).is_some_and(|n| n.starts_with("+++ ")) {
            // A plain `---` / `+++` diff without a `diff --git` line names its file here.
            finish_marker(&mut out, &mut marker_at, &mut file_add, &mut file_del);
            let path = lines[i + 1][4..].trim().trim_start_matches("b/");
            generated = is_generated_path(path);
        }
        let Some((mut old_left, mut new_left)) = hunk_counts(line) else {
            out.push(line.to_string());
            i += 1;
            continue;
        };
        // A hunk: read exactly the lines its header counts.
        let header = line;
        let mut body: Vec<&str> = Vec::new();
        i += 1;
        while i < lines.len() && (old_left > 0 || new_left > 0) {
            let l = lines[i];
            match l.as_bytes().first() {
                Some(b' ') | None => {
                    old_left = old_left.saturating_sub(1);
                    new_left = new_left.saturating_sub(1);
                }
                Some(b'-') => old_left = old_left.saturating_sub(1),
                Some(b'+') => new_left = new_left.saturating_sub(1),
                Some(b'\\') => {}
                _ => break,
            }
            body.push(l);
            i += 1;
        }
        while i < lines.len() && lines[i].starts_with('\\') {
            body.push(lines[i]);
            i += 1;
        }
        // The text's own trailing newline is an empty last element, not a context line.
        let mut trailing_empty = false;
        if i >= lines.len() && body.last() == Some(&"") {
            body.pop();
            trailing_empty = true;
        }
        let changed = |l: &str| matches!(l.as_bytes().first(), Some(b'+' | b'-'));
        if generated {
            file_add += body.iter().filter(|l| l.starts_with('+')).count();
            file_del += body.iter().filter(|l| l.starts_with('-')).count();
            if marker_at.is_none() {
                generated_files += 1;
                marker_at = Some(out.len());
                out.push(String::new());
            }
        } else {
            let keep: Vec<bool> = (0..body.len())
                .map(|k| {
                    if !matches!(body[k].as_bytes().first(), Some(b' ') | None) {
                        return true;
                    }
                    let lo = k.saturating_sub(DIFF_KEEP_CONTEXT);
                    let hi = (k + DIFF_KEEP_CONTEXT + 1).min(body.len());
                    body[lo..hi].iter().any(|l| changed(l))
                })
                .collect();
            let dropped = keep.iter().filter(|k| !**k).count();
            if dropped > 0 {
                unchanged += dropped;
                hunks += 1;
                push_folded_hunk(&mut out, header, &body, &keep);
            } else {
                out.push(header.to_string());
                out.extend(body.iter().map(|l| (*l).to_string()));
            }
        }
        if trailing_empty {
            out.push(String::new());
        }
    }
    finish_marker(&mut out, &mut marker_at, &mut file_add, &mut file_del);
    if unchanged == 0 && generated_files == 0 {
        return None;
    }
    let mut parts: Vec<String> = Vec::new();
    if unchanged > 0 {
        parts.push(format!("{unchanged} unchanged lines folded in {hunks} hunks"));
    }
    if generated_files > 0 {
        parts.push(format!("{generated_files} generated files collapsed"));
    }
    let note = format!("[cc: {}; re-read the file for full context]", parts.join(", "));
    let folded = append_note(out.join("\n"), &note, text.ends_with('\n'));
    (estimate_tokens(&folded) < estimate_tokens(text)).then_some(DiffFold {
        text: folded,
        unchanged_lines: unchanged,
        hunks,
        generated_files,
    })
}

/// `(old_start, new_start, suffix)` of a `@@ -a[,b] +c[,d] @@ suffix` header; the suffix is what follows the
/// closing `@@` (a function context), with its leading space.
fn hunk_start(line: &str) -> Option<(usize, usize, &str)> {
    let rest = line.strip_prefix("@@ -")?;
    let (old, rest) = rest.split_once(' ')?;
    let (new, suffix) = rest.strip_prefix('+')?.split_once(" @@")?;
    let start = |s: &str| s.split(',').next()?.parse::<usize>().ok();
    Some((start(old)?, start(new)?, suffix))
}

/// Writes a hunk with the lines `keep` marks. Every run of kept lines becomes its own hunk with a header whose
/// start lines and counts match its body, so the result stays a valid unified diff (a dropped stretch of context
/// is a gap between hunks, never a miscounted hunk). A `\ No newline` line stays with the line before it.
fn push_folded_hunk(out: &mut Vec<String>, header: &str, body: &[&str], keep: &[bool]) {
    let Some((mut old_at, mut new_at, suffix)) = hunk_start(header) else {
        out.push(header.to_string());
        out.extend(body.iter().zip(keep).filter(|(_, k)| **k).map(|(l, _)| (*l).to_string()));
        return;
    };
    // A zero-count side of the original header names the line before the change; counting from there is
    // handled by the arithmetic below because the first body line then advances the other side only.
    let (old_count0, new_count0) = hunk_counts(header).unwrap_or((1, 1));
    if old_count0 == 0 {
        old_at += 1;
    }
    if new_count0 == 0 {
        new_at += 1;
    }
    let mut run: Vec<&str> = Vec::new();
    let (mut run_old, mut run_new, mut run_old_n, mut run_new_n) = (0usize, 0usize, 0usize, 0usize);
    let flush = |out: &mut Vec<String>, run: &mut Vec<&str>, ro: usize, rn: usize, on: usize, nn: usize| {
        if run.is_empty() {
            return;
        }
        // An empty side is written as the line before the change, as diff does.
        let os = if on == 0 { ro.saturating_sub(1) } else { ro };
        let ns = if nn == 0 { rn.saturating_sub(1) } else { rn };
        out.push(format!("@@ -{os},{on} +{ns},{nn} @@{suffix}"));
        out.extend(run.drain(..).map(str::to_string));
    };
    for (l, k) in body.iter().zip(keep) {
        let first = l.as_bytes().first().copied();
        let (does_old, does_new) = match first {
            Some(b'-') => (true, false),
            Some(b'+') => (false, true),
            Some(b'\\') => (false, false),
            _ => (true, true),
        };
        if *k {
            if run.is_empty() {
                run_old = old_at;
                run_new = new_at;
                run_old_n = 0;
                run_new_n = 0;
            }
            run.push(l);
            run_old_n += usize::from(does_old);
            run_new_n += usize::from(does_new);
        } else if first != Some(b'\\') {
            flush(out, &mut run, run_old, run_new, run_old_n, run_new_n);
        }
        old_at += usize::from(does_old);
        new_at += usize::from(does_new);
    }
    flush(out, &mut run, run_old, run_new, run_old_n, run_new_n);
}

/// Adds `note` on its own line at the end, keeping a final newline the text had.
fn append_note(mut body: String, note: &str, trailing_newline: bool) -> String {
    while body.ends_with('\n') {
        body.pop();
    }
    body.push('\n');
    body.push_str(note);
    if trailing_newline {
        body.push('\n');
    }
    body
}

/// Splits the line number off a line of `cat -n` / Read output (`   12\tcode` or `12→code`).
fn split_number(line: &str) -> Option<(u64, usize)> {
    let t = line.trim_start();
    let digits = t.bytes().take_while(u8::is_ascii_digit).count();
    if digits == 0 {
        return None;
    }
    let rest = &t[digits..];
    let sep = if rest.starts_with('\t') {
        1
    } else if rest.starts_with('→') {
        '→'.len_utf8()
    } else {
        return None;
    };
    let n: u64 = t[..digits].parse().ok()?;
    Some((n, line.len() - rest.len() + sep))
}

/// A function body that may be folded: lines `start..end` of the item, the signature just above.
struct Body {
    start: usize,
    end: usize,
}

const NOT_A_FUNCTION: &[&str] =
    &["if", "for", "while", "switch", "match", "else", "catch", "try", "impl", "class", "struct", "enum", "trait",
      "interface", "loop", "do", "return", "with", "mod", "namespace", "unsafe", "finally"];

fn is_function_signature(code: &str) -> bool {
    let t = code.trim_start();
    let mut rest = t;
    // Modifiers in front of the keyword.
    loop {
        let before = rest;
        for m in ["pub(crate) ", "pub(super) ", "pub ", "export ", "default ", "async ", "static ", "public ", "private ",
                  "protected ", "const ", "unsafe ", "final ", "abstract ", "override ", "extern \"C\" "] {
            if let Some(r) = rest.strip_prefix(m) {
                rest = r;
            }
        }
        if rest == before {
            break;
        }
    }
    if ["fn ", "def ", "function ", "function*", "func ", "fun "].iter().any(|k| rest.starts_with(k)) {
        return true;
    }
    // A method or C-style function: `name(args) {` / `Type name(args) {`.
    let first = rest.split(|c: char| !(c.is_alphanumeric() || c == '_')).next().unwrap_or("");
    t.trim_end().ends_with('{')
        && t.contains('(')
        && t.contains(')')
        && !NOT_A_FUNCTION.contains(&first)
        && !t.starts_with('}')
        && !t.starts_with("//")
        && !t.starts_with('#')
}

/// Net `{` minus `}` of a line, skipping double-quoted strings and `//` comments.
fn brace_delta(code: &str) -> i64 {
    let (mut d, mut in_str, mut prev) = (0i64, false, '\0');
    let mut chars = code.chars().peekable();
    while let Some(c) = chars.next() {
        if in_str {
            if c == '"' && prev != '\\' {
                in_str = false;
            }
        } else if c == '"' {
            in_str = true;
        } else if c == '/' && chars.peek() == Some(&'/') {
            break;
        } else if c == '{' {
            d += 1;
        } else if c == '}' {
            d -= 1;
        }
        prev = if prev == '\\' && c == '\\' { '\0' } else { c };
    }
    d
}

fn indent_of(code: &str) -> usize {
    code.len() - code.trim_start().len()
}

/// Folds an over-budget code item: function bodies are replaced by a marker with their line range, largest first,
/// until the item fits `budget_tokens`. Imports, declarations, signatures, closing braces and any body that
/// mentions a word of `task` are kept. Output of `cat -n` / the Read tool keeps its line numbers. `None` when
/// nothing could be folded or the result is not smaller.
pub fn fold_code(text: &str, task: Option<&str>, budget_tokens: u32) -> Option<CodeFold> {
    let lines: Vec<&str> = text.split('\n').collect();
    let nums: Vec<Option<(u64, usize)>> = lines.iter().map(|l| split_number(l)).collect();
    let non_empty = lines.iter().filter(|l| !l.trim().is_empty()).count();
    let numbered = non_empty >= 3 && nums.iter().flatten().count() * 10 >= non_empty * 8;
    let code = |i: usize| -> &str {
        match (numbered, nums[i]) {
            (true, Some((_, at))) => &lines[i][at..],
            _ => lines[i],
        }
    };

    let mut terms: Vec<String> = task
        .unwrap_or("")
        .split(|c: char| !(c.is_alphanumeric() || c == '_'))
        .filter(|w| w.chars().count() >= 3)
        .map(str::to_lowercase)
        .collect();
    terms.sort();
    terms.dedup();

    // Find the function bodies, outermost first.
    let mut bodies: Vec<Body> = Vec::new();
    let mut i = 0;
    while i < lines.len() {
        if !is_function_signature(code(i)) {
            i += 1;
            continue;
        }
        let sig_indent = indent_of(code(i));
        let python = {
            let t = code(i).trim_start();
            t.strip_prefix("async ").unwrap_or(t).starts_with("def ")
        };
        let sig_end = (i..lines.len().min(i + 6)).find(|&j| {
            let t = code(j).trim_end();
            t.ends_with('{') || (python && t.ends_with(':'))
        });
        let Some(j) = sig_end else {
            i += 1;
            continue;
        };
        let end = if !python {
            let mut depth = brace_delta(code(j));
            let mut k = j + 1;
            while k < lines.len() && depth > 0 {
                depth += brace_delta(code(k));
                k += 1;
            }
            // `k - 1` is the closing line, which stays.
            (depth <= 0).then_some(k - 1)
        } else {
            // Indented block: ends before the first non-blank line at or left of the signature's indent.
            let mut k = j + 1;
            while k < lines.len() && (code(k).trim().is_empty() || indent_of(code(k)) > sig_indent) {
                k += 1;
            }
            while k > j + 1 && code(k - 1).trim().is_empty() {
                k -= 1;
            }
            Some(k)
        };
        let Some(end) = end else {
            i += 1;
            continue;
        };
        let start = j + 1;
        if end > start && end - start >= MIN_BODY_LINES {
            let mentions = !terms.is_empty() && {
                let hay = lines[i..end].iter().map(|l| l.to_lowercase()).collect::<Vec<_>>().join("\n");
                terms.iter().any(|t| hay.contains(t.as_str()))
            };
            if !mentions {
                bodies.push(Body { start, end });
                i = end;
                continue;
            }
        }
        i += 1;
    }
    if bodies.is_empty() {
        return None;
    }

    // Largest first (ties by position) until the item fits.
    let mut order: Vec<usize> = (0..bodies.len()).collect();
    order.sort_by_key(|&b| (std::cmp::Reverse(bodies[b].end - bodies[b].start), bodies[b].start));
    let mut remaining = estimate_tokens(text);
    let mut chosen = vec![false; bodies.len()];
    for b in order {
        if remaining <= budget_tokens {
            break;
        }
        let body_tokens = estimate_tokens(&lines[bodies[b].start..bodies[b].end].join("\n"));
        remaining = remaining.saturating_sub(body_tokens.saturating_sub(MARKER_TOKENS));
        chosen[b] = true;
    }
    if !chosen.iter().any(|c| *c) {
        return None;
    }

    let mut out: Vec<String> = Vec::with_capacity(lines.len());
    let (mut n_bodies, mut n_lines) = (0usize, 0usize);
    let mut next = 0; // index into `bodies` (they are in position order)
    let mut i = 0;
    while i < lines.len() {
        while next < bodies.len() && bodies[next].start < i {
            next += 1;
        }
        if next < bodies.len() && bodies[next].start == i && chosen[next] {
            let b = &bodies[next];
            let number = |k: usize| nums[k].filter(|_| numbered).map_or(k as u64 + 1, |(n, _)| n);
            let prefix = if numbered { &lines[i][..nums[i].map_or(0, |(_, at)| at)] } else { "" };
            let indent = &code(i)[..indent_of(code(i))];
            out.push(format!("{prefix}{indent}... [cc: lines {}-{} folded]", number(b.start), number(b.end - 1)));
            n_bodies += 1;
            n_lines += b.end - b.start;
            i = b.end;
            next += 1;
            continue;
        }
        out.push(lines[i].to_string());
        i += 1;
    }
    let note = format!("[cc: {n_bodies} function bodies folded ({n_lines} lines); re-read the marked line ranges for the full code]");
    let folded = append_note(out.join("\n"), &note, text.ends_with('\n'));
    (estimate_tokens(&folded) < estimate_tokens(text)).then_some(CodeFold { text: folded, bodies: n_bodies, lines: n_lines })
}
