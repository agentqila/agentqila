//! Log file extractor — collapses repeated patterns, extracts errors.
//!
//! Reduces thousands of log lines to a compact summary:
//! - Groups identical/similar lines with occurrence counts
//! - Extracts errors and warnings with timestamps
//! - Detects patterns (repeated messages, frequency)
//! - Preserves first/last occurrence for context
//!
//! Output format:
//! ```text
//! [log_summary: 10,247 lines | 14 errors | 203 warnings | timespan: 10:15:00–10:45:32]
//! [error] 10:15:32 database: connection refused (14 occurrences, last: 10:15:45)
//! [warning] 10:20:15 connection_pool: timeout (203 occurrences)
//! [pattern] INFO health_check OK — 8,932 occurrences (87%)
//! [pattern] DEBUG request_handler: processed — 1,098 occurrences (11%)
//! [unique] 10:30:00 INFO deployment started version=2.1.0
//! ```

use regex::Regex;
use std::collections::HashMap;
use std::sync::LazyLock;

static TIMESTAMP_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}|\d{2}:\d{2}:\d{2}(?:\.\d+)?|\d{10,13})").unwrap()
});

static LOG_LEVEL_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\b(ERROR|WARN(?:ING)?|INFO|DEBUG|TRACE|FATAL|CRITICAL|PANIC)\b").unwrap()
});

/// Line classes that are pure progress noise. Only consecutive runs of the
/// same class are collapsed; every other line is kept verbatim, in order.
static NOISE_CLASSES: LazyLock<Vec<(&'static str, Regex)>> = LazyLock::new(|| {
    [
        ("passing test", r"::\S+ PASSED\b"),
        ("passing test", r"^test \S+ \.\.\. ok$"),
        ("test progress", r"^[.sx]+\s*\[\s*\d+%\]$"),
        ("build step", r"^\s*(Compiling|Checking|Fresh|Downloaded|Downloading|Documenting) \S+ v?\d"),
        ("package download", r"^\s*(Collecting|Downloading|Using cached|Requirement already satisfied|Obtaining|Building wheel)\b"),
        ("successful request", r#""(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS) \S+ HTTP/\d(\.\d)?" [23]\d\d\b"#),
    ]
    .into_iter()
    .map(|(name, re)| (name, Regex::new(re).unwrap()))
    .collect()
});

/// A line mentioning any of these is never collapsed, whatever its class.
static IMPORTANT_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)error|fail|warn|panic|traceback|exception|assert|fatal|critical|denied|refused|timeout|killed").unwrap()
});

/// Minimum run length worth collapsing, and how many lines of a run to keep (the compression configuration's
/// `log_*` settings; the defaults are what the constants were).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CollapseConfig {
    /// A run of at least this many lines is collapsed.
    pub min_run: usize,
    /// Lines kept from the start of a run.
    pub keep_head: usize,
    /// Lines kept from the end of a run.
    pub keep_tail: usize,
}

impl Default for CollapseConfig {
    fn default() -> Self {
        Self { min_run: 5, keep_head: 2, keep_tail: 1 }
    }
}

fn noise_class(line: &str) -> Option<&'static str> {
    let t = line.trim_end();
    if IMPORTANT_RE.is_match(t) {
        return None;
    }
    NOISE_CLASSES.iter().find(|(_, re)| re.is_match(t)).map(|(name, _)| *name)
}

/// Collapse runs of progress noise (passing tests, build steps, downloads,
/// 2xx/3xx access-log lines) in build, test and log output.
///
/// Unlike [`extract_logs`], this never reorders or drops a meaningful line:
/// a run of at least `MIN_RUN` consecutive lines of the same noise class
/// keeps its first `KEEP_HEAD` and last `KEEP_TAIL` lines, with a marker
/// giving the count in between. Lines mentioning errors, failures,
/// warnings, tracebacks and the like are never part of a run. Deterministic,
/// so the same input always yields the same bytes (prompt-cache safe).
pub fn collapse_noise(input: &str) -> String {
    collapse_noise_with(input, CollapseConfig::default())
}

/// [`collapse_noise`] with the run thresholds of `cfg` (`keep_head + keep_tail` must be below `min_run`).
pub fn collapse_noise_with(input: &str, cfg: CollapseConfig) -> String {
    let (min_run, keep_head, keep_tail) = (cfg.min_run, cfg.keep_head, cfg.keep_tail);
    // Lines keep their own endings (\n or \r\n), so every line that is not
    // collapsed comes back byte-for-byte.
    let lines: Vec<&str> = input.split_inclusive('\n').collect();
    let body = |l: &str| l.trim_end_matches(['\n', '\r']).to_string();
    let mut out = String::with_capacity(input.len());
    let mut i = 0;
    while i < lines.len() {
        let Some(class) = noise_class(&body(lines[i])) else {
            out.push_str(lines[i]);
            i += 1;
            continue;
        };
        let mut j = i + 1;
        while j < lines.len() && noise_class(&body(lines[j])) == Some(class) {
            j += 1;
        }
        let run = &lines[i..j];
        if run.len() >= min_run {
            run[..keep_head].iter().for_each(|l| out.push_str(l));
            let eol = if run[0].ends_with("\r\n") { "\r\n" } else { "\n" };
            let hidden = run.len() - keep_head - keep_tail;
            out.push_str(&format!("[... {hidden} more similar lines ({class}) ...]{eol}"));
            run[run.len() - keep_tail..].iter().for_each(|l| out.push_str(l));
        } else {
            run.iter().for_each(|l| out.push_str(l));
        }
        i = j;
    }
    out
}

/// Configuration for log extraction.
#[derive(Debug, Clone)]
pub struct LogExtractConfig {
    /// Maximum output lines.
    pub max_output_lines: usize,
    /// Similarity threshold for grouping lines (0.0–1.0).
    pub group_threshold: f32,
    /// Always show errors regardless of dedup.
    pub always_show_errors: bool,
}

impl Default for LogExtractConfig {
    fn default() -> Self {
        Self {
            max_output_lines: 50,
            group_threshold: 0.8,
            always_show_errors: true,
        }
    }
}

/// Log level classification.
#[derive(Debug, Clone, PartialEq, Eq, Hash, PartialOrd, Ord)]
enum LogLevel {
    Fatal,
    Error,
    Warning,
    Info,
    Debug,
    Trace,
    Unknown,
}

impl LogLevel {
    fn from_str(s: &str) -> Self {
        match s.to_uppercase().as_str() {
            "FATAL" | "CRITICAL" | "PANIC" => Self::Fatal,
            "ERROR" | "ERR" => Self::Error,
            "WARN" | "WARNING" => Self::Warning,
            "INFO" => Self::Info,
            "DEBUG" => Self::Debug,
            "TRACE" => Self::Trace,
            _ => Self::Unknown,
        }
    }

    fn tag(&self) -> &str {
        match self {
            Self::Fatal | Self::Error => "[error]",
            Self::Warning => "[warning]",
            Self::Info | Self::Debug | Self::Trace => "[pattern]",
            Self::Unknown => "[log]",
        }
    }
}

/// A group of similar log lines.
#[derive(Debug, Clone)]
struct LogGroup {
    /// Index of the group in order of first occurrence (the tie-break of the output order).
    first_line: usize,
    /// Representative line (first occurrence).
    representative: String,
    /// Log level.
    level: LogLevel,
    /// Number of occurrences.
    count: u32,
    /// First timestamp.
    first_ts: String,
    /// Last timestamp.
    last_ts: String,
    /// Normalized form (without timestamps/IDs) for grouping.
    #[allow(dead_code)]
    normalized: String,
}

/// Normalize a log line for grouping — strip timestamps, request IDs, numbers.
fn normalize_line(line: &str) -> String {
    let mut result = TIMESTAMP_RE.replace_all(line, "<TS>").to_string();
    // Replace hex IDs
    static HEX_RE: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"\b[0-9a-f]{8,}\b").unwrap()
    });
    result = HEX_RE.replace_all(&result, "<ID>").to_string();
    // Replace numbers (but keep small ones that might be error codes)
    static NUM_RE: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"\b\d{4,}\b").unwrap()
    });
    result = NUM_RE.replace_all(&result, "<N>").to_string();
    result
}

/// Extract timestamp from a log line.
fn extract_timestamp(line: &str) -> String {
    TIMESTAMP_RE.find(line)
        .map(|m| m.as_str().to_string())
        .unwrap_or_default()
}

/// Extract log level from a log line.
fn extract_level(line: &str) -> LogLevel {
    LOG_LEVEL_RE.captures(line)
        .and_then(|c| c.get(1))
        .map(|m| LogLevel::from_str(m.as_str()))
        .unwrap_or(LogLevel::Unknown)
}

/// Extract structured summary from log content.
///
/// Groups similar lines, counts occurrences, extracts errors/warnings,
/// and produces a compact summary suitable for LLM consumption.
pub fn extract_logs(input: &str, config: &LogExtractConfig) -> String {
    let lines: Vec<&str> = input.lines().collect();
    if lines.is_empty() {
        return String::new();
    }

    let total_lines = lines.len();
    let mut groups: HashMap<String, LogGroup> = HashMap::new();
    let mut error_count = 0u32;
    let mut warning_count = 0u32;
    let mut first_ts = String::new();
    let mut last_ts = String::new();

    for line in &lines {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }

        let ts = extract_timestamp(trimmed);
        let level = extract_level(trimmed);
        let normalized = normalize_line(trimmed);

        if first_ts.is_empty() && !ts.is_empty() {
            first_ts = ts.clone();
        }
        if !ts.is_empty() {
            last_ts = ts.clone();
        }

        match level {
            LogLevel::Fatal | LogLevel::Error => error_count += 1,
            LogLevel::Warning => warning_count += 1,
            _ => {}
        }

        if let Some(group) = groups.get_mut(&normalized) {
            group.count += 1;
            if !ts.is_empty() {
                group.last_ts = ts;
            }
        } else {
            let first_line = groups.len();
            groups.insert(normalized.clone(), LogGroup {
                first_line,
                representative: trimmed.to_string(),
                level,
                count: 1,
                first_ts: ts.clone(),
                last_ts: ts,
                normalized,
            });
        }
    }

    // Build output
    let mut output = Vec::new();

    // Summary header
    let timespan = if !first_ts.is_empty() && !last_ts.is_empty() {
        format!(" | timespan: {}–{}", first_ts, last_ts)
    } else {
        String::new()
    };
    output.push(format!(
        "[log_summary: {} lines | {} unique patterns | {} errors | {} warnings{}]",
        total_lines, groups.len(), error_count, warning_count, timespan
    ));

    // Sort groups: errors first, then by count descending, then by first occurrence (HashMap order differs per
    // map and per process; the summary must not).
    let mut sorted_groups: Vec<&LogGroup> = groups.values().collect();
    sorted_groups.sort_by(|a, b| {
        a.level.cmp(&b.level)
            .then(b.count.cmp(&a.count))
            .then(a.first_line.cmp(&b.first_line))
    });

    // Output groups
    // lines_written starts at 1: the header counts as one line
    for (lines_written, group) in (1..).zip(sorted_groups) {
        if lines_written >= config.max_output_lines {
            break;
        }

        let ts_info = if !group.first_ts.is_empty() {
            format!("{} ", group.first_ts)
        } else {
            String::new()
        };

        let count_info = if group.count > 1 {
            let pct = (group.count as f32 / total_lines as f32 * 100.0) as u32;
            if group.count > 1 && !group.last_ts.is_empty() && group.first_ts != group.last_ts {
                format!(" ({} occurrences, {}%, last: {})", group.count, pct, group.last_ts)
            } else {
                format!(" ({} occurrences, {}%)", group.count, pct)
            }
        } else {
            " [unique]".to_string()
        };

        // Truncate long lines
        let rep = if group.representative.len() > 150 {
            format!("{}...", &group.representative[..147])
        } else {
            group.representative.clone()
        };

        output.push(format!("{} {}{}{}", group.level.tag(), ts_info, rep, count_info));
    }

    output.join("\n")
}

#[cfg(test)]
mod collapse_tests {
    use super::*;

    #[test]
    fn keeps_important_lines_in_order_and_collapses_noise() {
        let mut lines: Vec<String> = (0..30).map(|i| format!("test t{i} ... ok")).collect();
        lines.push("test bad ... FAILED".into());
        lines.extend((30..60).map(|i| format!("test t{i} ... ok")));
        lines.push("test result: FAILED. 60 passed; 1 failed".into());
        let input = lines.join("\n");
        let out = collapse_noise(&input);
        let o: Vec<&str> = out.lines().collect();
        assert!(o.len() < 15, "{out}");
        let a = o.iter().position(|l| *l == "test bad ... FAILED").unwrap();
        let b = o.iter().position(|l| l.starts_with("test result: FAILED")).unwrap();
        assert!(a < b);
        assert!(o.contains(&"test t29 ... ok") && o.contains(&"test t59 ... ok"));
    }

    #[test]
    fn noise_with_an_error_word_is_kept() {
        let input = (0..10).map(|i| format!("Downloading pkg{i}-1.0.tar.gz (timeout retry)")).collect::<Vec<_>>().join("\n");
        assert_eq!(collapse_noise(&input), input);
    }

    #[test]
    fn crlf_lines_are_kept_byte_for_byte() {
        let mut input: String = (0..6).map(|i| format!("test t{i} ... ok\r\n")).collect();
        input.push_str("error: something broke\r\n  at line 3\r\n");
        let out = collapse_noise(&input);
        assert!(out.ends_with("test t5 ... ok\r\nerror: something broke\r\n  at line 3\r\n"), "{out:?}");
        assert!(out.contains("[... 3 more similar lines (passing test) ...]\r\n"));
        assert!(!out.replace("\r\n", "").contains('\n'), "no bare LF introduced: {out:?}");
    }

    #[test]
    fn deterministic_and_preserves_trailing_newline() {
        let input = (0..8).map(|i| format!("   Compiling c{i} v0.1.0")).collect::<Vec<_>>().join("\n") + "\n";
        let a = collapse_noise(&input);
        assert_eq!(a, collapse_noise(&input));
        assert!(a.ends_with('\n') && a.contains("[... 5 more similar lines (build step) ...]"));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn equal_groups_keep_first_occurrence_order() {
        // Same level, same count: HashMap order differs per map and per process; the summary must not.
        let words = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel", "india", "juliet"];
        let input: String = words.iter().map(|w| format!("INFO {w} service started
")).collect();
        let config = LogExtractConfig::default();
        let first = extract_logs(&input, &config);
        let order: Vec<usize> = words.iter().map(|w| first.find(&format!("{w} service")).unwrap()).collect();
        assert!(order.windows(2).all(|p| p[0] < p[1]), "first-occurrence order: {first}");
        for _ in 0..8 {
            assert_eq!(extract_logs(&input, &config), first);
        }
    }

    #[test]
    fn groups_identical_lines() {
        let input = "INFO health_check OK\n".repeat(100);
        let result = extract_logs(&input, &LogExtractConfig::default());
        assert!(result.contains("100 occurrences"), "result: {}", result);
        assert!(result.lines().count() < 10, "should be compact");
    }

    #[test]
    fn extracts_errors_first() {
        let input = "INFO ok\nINFO ok\nERROR database connection failed\nINFO ok\n";
        let result = extract_logs(input, &LogExtractConfig::default());
        let lines: Vec<&str> = result.lines().collect();
        // Error should appear before info patterns
        let error_pos = lines.iter().position(|l| l.contains("[error]"));
        let info_pos = lines.iter().position(|l| l.contains("[pattern]"));
        assert!(error_pos.is_some(), "should have error");
        assert!(error_pos < info_pos, "error should come before info");
    }

    #[test]
    fn counts_errors_and_warnings() {
        let input = "ERROR fail1\nERROR fail2\nWARN slow\nINFO ok\n";
        let result = extract_logs(input, &LogExtractConfig::default());
        assert!(result.contains("2 errors"), "result: {}", result);
        assert!(result.contains("1 warnings"), "result: {}", result);
    }

    #[test]
    fn normalizes_timestamps() {
        let input = "2026-09-27T10:15:32 INFO request handled OK\n\
                     2026-09-27T10:15:33 INFO request handled OK\n\
                     2026-09-27T10:15:34 INFO request handled OK\n";
        let result = extract_logs(input, &LogExtractConfig::default());
        // All three should be grouped (same pattern, different timestamps)
        assert!(result.contains("3 occurrences"), "result: {}", result);
    }

    #[test]
    fn preserves_unique_lines() {
        let input = "INFO deployment started version=2.1.0\n\
                     INFO database migration complete\n";
        let result = extract_logs(input, &LogExtractConfig::default());
        assert!(result.contains("deployment started"), "result: {}", result);
        assert!(result.contains("migration complete"), "result: {}", result);
    }

    #[test]
    fn empty_input() {
        let result = extract_logs("", &LogExtractConfig::default());
        assert!(result.is_empty());
    }

    #[test]
    fn massive_log_stays_compact() {
        let mut input = String::new();
        for i in 0..10000 {
            input.push_str(&format!("2026-09-27T10:{:02}:{:02} INFO health_check OK request_id={:08x}\n", i / 3600, (i / 60) % 60, i));
        }
        input.push_str("ERROR database: connection refused\n");
        let result = extract_logs(&input, &LogExtractConfig::default());
        assert!(result.lines().count() <= 50, "lines: {}", result.lines().count());
        assert!(result.contains("[error]"), "should have error");
        assert!(result.contains("10001 lines"), "should have summary, result: {}...", &result[..200.min(result.len())]);
    }
}
