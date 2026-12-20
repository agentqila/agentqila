//! CSV/Tabular data extractor — preserves structure, dedup rows, summarize.
//!
//! Handles CSV, TSV, and pipe-separated data. Output:
//! ```text
//! [table: 1,000 rows × 5 columns | 847 unique rows]
//! | Name | Age | City | Score | Grade |
//! |------|-----|------|-------|-------|
//! | Alice | 30 | New York | 95 | A |
//! | Bob | 25 | London | 87 | B |
//! ... (showing top 20 rows by relevance)
//! [stats] Age: min=18, max=65, avg=32.4 | Score: min=45, max=100, avg=78.2
//! [duplicates] 153 duplicate rows removed
//! ```

use std::collections::HashSet;

/// Configuration for CSV extraction.
#[derive(Debug, Clone)]
pub struct CsvExtractConfig {
    /// Maximum rows to output.
    pub max_rows: usize,
    /// Whether to compute column statistics.
    pub compute_stats: bool,
    /// Whether to deduplicate rows.
    pub dedup_rows: bool,
    /// Sampling (C3 R3 Task 13): when rows exceed `max_rows`, keep the rows that match `task_terms` first, then the
    /// first and last rows, and show the kept rows in their original order with one `[cc: ...]` note of the counts.
    /// Off: the first `max_rows` rows, as before.
    pub sample: bool,
    /// Lowercase task terms for row matching (used when `sample` is on).
    pub task_terms: Vec<String>,
    /// The delimiter, when the caller knows it (`None`: detected).
    pub delimiter: Option<char>,
}

impl Default for CsvExtractConfig {
    fn default() -> Self {
        Self {
            max_rows: 30,
            compute_stats: true,
            dedup_rows: true,
            sample: false,
            task_terms: Vec::new(),
            delimiter: None,
        }
    }
}

/// How many distinct `terms` a row's text mentions: a word equal to the term, or (for terms of 4 or more letters)
/// starting with it. Case-insensitive.
pub fn match_score(text: &str, terms: &[String]) -> usize {
    if terms.is_empty() {
        return 0;
    }
    let lower = text.to_lowercase();
    let words: Vec<&str> = lower.split(|c: char| !c.is_alphanumeric()).filter(|w| !w.is_empty()).collect();
    // A term with punctuation inside (`ord-9000`) is split the way the words are (on every non-alphanumeric) and
    // matches when each of its parts matches a word; a term without inner punctuation is its own single part.
    let part_hits = |p: &str| words.iter().any(|w| *w == p || (p.len() >= 4 && w.starts_with(p)));
    terms
        .iter()
        .filter(|t| {
            let mut parts = t.split(|c: char| !c.is_alphanumeric()).filter(|p| !p.is_empty()).peekable();
            if parts.peek().is_none() {
                part_hits(t.as_str())
            } else {
                parts.all(part_hits)
            }
        })
        .count()
}

/// Which of `scores.len()` rows to keep (`keep` of them), as sorted indices: rows with a score above zero first
/// (best score first, ties by original order), then the first and last rows working inwards (first, last, second,
/// second to last, ...). Deterministic; no hashing.
pub fn pick_rows(scores: &[usize], keep: usize) -> Vec<usize> {
    let n = scores.len();
    if keep >= n {
        return (0..n).collect();
    }
    let mut chosen = vec![false; n];
    let mut left = keep;
    let mut matched: Vec<usize> = (0..n).filter(|&i| scores[i] > 0).collect();
    matched.sort_by(|&a, &b| scores[b].cmp(&scores[a]).then(a.cmp(&b)));
    for i in matched.into_iter().take(left) {
        chosen[i] = true;
        left -= 1;
    }
    let (mut lo, mut hi) = (0usize, n);
    while left > 0 && lo < hi {
        for take_first in [true, false] {
            if left == 0 || lo >= hi {
                break;
            }
            let i = if take_first { lo } else { hi - 1 };
            if take_first {
                lo += 1;
            } else {
                hi -= 1;
            }
            if !chosen[i] {
                chosen[i] = true;
                left -= 1;
            }
        }
    }
    (0..n).filter(|&i| chosen[i]).collect()
}

/// The result of [`extract_csv_report`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CsvReport {
    /// The summary text.
    pub text: String,
    /// Rows parsed (duplicates included).
    pub total_rows: usize,
    /// Rows left after removing duplicates (or all rows when not deduplicating).
    pub candidate_rows: usize,
    /// Rows shown.
    pub shown_rows: usize,
    /// Shown rows that matched a task term.
    pub matched_rows: usize,
}

/// Detect the delimiter used in the data.
fn detect_delimiter(input: &str) -> char {
    let first_lines: Vec<&str> = input.lines().take(5).collect();
    if first_lines.is_empty() {
        return ',';
    }

    let counts: Vec<(char, usize)> = vec![
        (',', first_lines.iter().map(|l| l.matches(',').count()).sum()),
        ('\t', first_lines.iter().map(|l| l.matches('\t').count()).sum()),
        ('|', first_lines.iter().map(|l| l.matches('|').count()).sum()),
        (';', first_lines.iter().map(|l| l.matches(';').count()).sum()),
    ];

    counts.into_iter()
        .max_by_key(|(_, count)| *count)
        .map(|(ch, _)| ch)
        .unwrap_or(',')
}

/// Parse a CSV line respecting quoted fields.
fn parse_csv_line(line: &str, delimiter: char) -> Vec<String> {
    let mut fields = Vec::new();
    let mut current = String::new();
    let mut in_quotes = false;

    for ch in line.chars() {
        if ch == '"' {
            in_quotes = !in_quotes;
        } else if ch == '|' && delimiter == '|' && current.ends_with('\\') {
            // an escaped pipe in a Markdown table (`\|`) is part of the cell, not a column break
            current.pop();
            current.push('|');
        } else if ch == delimiter && !in_quotes {
            fields.push(current.trim().to_string());
            current = String::new();
        } else {
            current.push(ch);
        }
    }
    fields.push(current.trim().to_string());
    fields
}

/// A cell as it is written into the Markdown table: a `|` inside the cell becomes `\|`, so it cannot be read as a
/// column separator (C3 R3 Task 15). Nothing else is touched: a cell without `|` keeps its bytes.
fn md_cell(cell: &str) -> String {
    if cell.contains('|') {
        cell.replace('|', "\\|")
    } else {
        cell.to_string()
    }
}

/// A row as a Markdown table line: `| a | b |`.
fn md_row<'a>(cells: impl Iterator<Item = &'a str>) -> String {
    format!("| {} |", cells.map(md_cell).collect::<Vec<_>>().join(" | "))
}

/// Extract structured summary from CSV/tabular data.
pub fn extract_csv(input: &str, config: &CsvExtractConfig) -> String {
    extract_csv_report(input, config).text
}

/// A parsed table: the rows, the duplicate removal and the column statistics, done once so that rendering the same
/// table for several row limits (sampling a table down to a token budget tries many) never parses it again. The
/// task-term scores of the candidate rows are computed on first use.
pub struct ParsedCsv {
    header: Vec<String>,
    rows: Vec<Vec<String>>,
    /// Indexes into `rows` of the rows that are displayed candidates (the first of each distinct row, or all rows).
    display: Vec<usize>,
    unique_rows: usize,
    dup_count: usize,
    stats: Option<String>,
    task_terms: Vec<String>,
    sample: bool,
    scores: std::cell::OnceCell<Vec<usize>>,
}

impl ParsedCsv {
    /// Parses `input` (`None` when it has no lines). `config`'s `max_rows` is not used here: [`Self::render`] takes it.
    pub fn parse(input: &str, config: &CsvExtractConfig) -> Option<ParsedCsv> {
        let lines: Vec<&str> = input.lines().filter(|l| !l.trim().is_empty()).collect();
        if lines.is_empty() {
            return None;
        }
        let delimiter = config.delimiter.unwrap_or_else(|| detect_delimiter(input));
        let header = parse_csv_line(lines[0], delimiter);
        let col_count = header.len();
        let mut rows: Vec<Vec<String>> = Vec::new();
        for line in &lines[1..] {
            let row = parse_csv_line(line, delimiter);
            if row.len() >= col_count.saturating_sub(1) {
                rows.push(row);
            }
        }
        // Dedup rows
        let mut unique: Vec<usize> = Vec::new();
        let mut seen = HashSet::new();
        for (i, row) in rows.iter().enumerate() {
            // the unit separator, not `|`: a cell containing `|` must not make ["a|b", "c"] equal ["a", "b|c"]
            if seen.insert(row.join("\u{1f}")) {
                unique.push(i);
            }
        }
        let dup_count = rows.len() - unique.len();
        let unique_rows = unique.len();
        let display = if config.dedup_rows { unique } else { (0..rows.len()).collect() };
        // Column statistics
        let stats = if config.compute_stats && !rows.is_empty() {
            let mut stats = Vec::new();
            for (i, col_name) in header.iter().enumerate() {
                let values: Vec<f64> = rows.iter().filter_map(|r| r.get(i)).filter_map(|v| v.parse::<f64>().ok()).collect();
                if values.len() > rows.len() / 3 {
                    // Mostly numeric column
                    let min = values.iter().cloned().fold(f64::INFINITY, f64::min);
                    let max = values.iter().cloned().fold(f64::NEG_INFINITY, f64::max);
                    let avg = values.iter().sum::<f64>() / values.len() as f64;
                    stats.push(format!("{}: min={:.1}, max={:.1}, avg={:.1}", col_name, min, max, avg));
                }
            }
            (!stats.is_empty()).then(|| format!("[stats] {}", stats.join(" | ")))
        } else {
            None
        };
        Some(ParsedCsv {
            header,
            rows,
            display,
            unique_rows,
            dup_count,
            stats,
            task_terms: config.task_terms.clone(),
            sample: config.sample,
            scores: std::cell::OnceCell::new(),
        })
    }

    /// Rows left after removing duplicates (or all rows when not deduplicating).
    pub fn candidate_rows(&self) -> usize {
        self.display.len()
    }

    /// The report for a limit of `max_rows` shown rows. The header and the column statistics are always kept.
    pub fn render(&self, max_rows: usize) -> CsvReport {
        let col_count = self.header.len();
        let total_rows = self.rows.len();
        let mut output = Vec::new();
        // Summary
        output.push(format!("[table: {} rows × {} columns | {} unique rows]", total_rows, col_count, self.unique_rows));
        // Header
        output.push(md_row(self.header.iter().map(String::as_str)));
        output.push(format!("|{}|", self.header.iter().map(|_| "---").collect::<Vec<_>>().join("|")));
        // Rows (limited)
        let candidates = self.display.len();
        let sampling = self.sample && candidates > max_rows;
        let scores: &[usize] = if sampling {
            self.scores.get_or_init(|| {
                self.display.iter().map(|&i| match_score(&self.rows[i].join(" "), &self.task_terms)).collect()
            })
        } else {
            &[]
        };
        let shown: Vec<usize> =
            if sampling { pick_rows(scores, max_rows) } else { (0..candidates.min(max_rows)).collect() };
        for &ri in &shown {
            let row = &self.rows[self.display[ri]];
            output.push(md_row((0..col_count).map(|i| row.get(i).map_or("", String::as_str))));
        }
        let matched_rows = if sampling { shown.iter().filter(|&&i| scores[i] > 0).count() } else { 0 };
        if sampling {
            let how = if self.task_terms.is_empty() {
                "first and last rows".to_string()
            } else {
                format!("{matched_rows} matched the task, then first and last rows")
            };
            output.push(format!(
                "[cc: {} of {} rows kept ({how}); {} dropped; the stats cover all {} rows]",
                shown.len(),
                candidates,
                candidates - shown.len(),
                total_rows
            ));
        } else if candidates > max_rows {
            output.push(format!("... ({} more rows)", candidates - max_rows));
        }
        if let Some(stats) = &self.stats {
            output.push(stats.clone());
        }
        // Dedup info
        if self.dup_count > 0 {
            output.push(format!("[duplicates] {} duplicate rows removed", self.dup_count));
        }
        CsvReport {
            text: output.join("\n"),
            total_rows,
            candidate_rows: candidates,
            shown_rows: shown.len(),
            matched_rows,
        }
    }
}

/// [`extract_csv`] with the row counts. The header and the column statistics are always kept.
pub fn extract_csv_report(input: &str, config: &CsvExtractConfig) -> CsvReport {
    match ParsedCsv::parse(input, config) {
        Some(p) => p.render(config.max_rows),
        None => CsvReport { text: String::new(), total_rows: 0, candidate_rows: 0, shown_rows: 0, matched_rows: 0 },
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_csv() {
        let input = "Name,Age,City\nAlice,30,New York\nBob,25,London\n";
        let result = extract_csv(input, &CsvExtractConfig::default());
        assert!(result.contains("2 rows"), "result: {}", result);
        assert!(result.contains("Alice"), "result: {}", result);
        assert!(result.contains("Bob"), "result: {}", result);
    }

    #[test]
    fn detects_tsv() {
        let input = "Name\tAge\tCity\nAlice\t30\tNew York\nBob\t25\tLondon\n";
        let result = extract_csv(input, &CsvExtractConfig::default());
        assert!(result.contains("Alice"));
        assert!(result.contains("Bob"));
    }

    #[test]
    fn deduplicates_rows() {
        let input = "Name,Age\nAlice,30\nAlice,30\nAlice,30\nBob,25\n";
        let result = extract_csv(input, &CsvExtractConfig::default());
        assert!(result.contains("2 unique rows"), "result: {}", result);
        assert!(result.contains("2 duplicate rows"), "result: {}", result);
    }

    #[test]
    fn computes_statistics() {
        let input = "Name,Score\nAlice,95\nBob,85\nCharlie,75\n";
        let result = extract_csv(input, &CsvExtractConfig::default());
        assert!(result.contains("[stats]"), "result: {}", result);
        assert!(result.contains("min=75"), "result: {}", result);
    }

    #[test]
    fn limits_output_rows() {
        let mut input = "ID,Value\n".to_string();
        for i in 0..100 {
            input.push_str(&format!("{},{}\n", i, i * 10));
        }
        let config = CsvExtractConfig { max_rows: 5, ..Default::default() };
        let result = extract_csv(&input, &config);
        // Header + separator + 5 data rows + "more rows" + stats = ~9 lines
        assert!(result.lines().count() < 15, "lines: {}", result.lines().count());
        assert!(result.contains("more rows"), "result: {}", result);
    }

    fn big() -> String {
        let mut input = "id,city,amount\n".to_string();
        for i in 0..100 {
            let city = if i == 57 || i == 71 { "Oslo" } else { "Paris" };
            input.push_str(&format!("{i},{city},{}\n", i * 3));
        }
        input
    }

    #[test]
    fn sampling_keeps_task_rows_then_first_and_last() {
        let config = CsvExtractConfig {
            max_rows: 6,
            sample: true,
            task_terms: vec!["oslo".to_string()],
            ..Default::default()
        };
        let r = extract_csv_report(&big(), &config);
        assert_eq!(r.shown_rows, 6);
        assert_eq!(r.matched_rows, 2);
        let t = &r.text;
        assert!(t.contains("| 57 | Oslo | 171 |") && t.contains("| 71 | Oslo | 213 |"), "{t}");
        assert!(t.contains("| 0 | Paris | 0 |") && t.contains("| 99 | Paris | 297 |"), "{t}");
        assert!(t.contains("| id | city | amount |"));
        assert!(t.contains("[stats]"));
        assert!(t.contains("[cc: 6 of 100 rows kept (2 matched the task, then first and last rows); 94 dropped;"), "{t}");
        assert!(t.find("| 0 |").unwrap() < t.find("| 57 |").unwrap());
        assert!(t.find("| 57 |").unwrap() < t.find("| 99 |").unwrap());
    }

    #[test]
    fn pick_rows_is_deterministic_and_ties_go_by_order() {
        assert_eq!(pick_rows(&[1, 1, 1, 1, 1], 2), vec![0, 1]);
        assert_eq!(pick_rows(&[0, 0, 0, 0, 0], 3), vec![0, 1, 4]);
        assert_eq!(pick_rows(&[0, 2, 0, 1, 0], 2), vec![1, 3]);
        assert_eq!(pick_rows(&[0, 0, 0], 9), vec![0, 1, 2]);
    }

    #[test]
    fn a_term_with_a_hyphen_matches_the_row_that_holds_it() {
        let terms = vec!["ord-9000".to_string()];
        assert_eq!(match_score("ORD-9000,east,ok,773", &terms), 1);
        assert_eq!(match_score("ORD-9000 east", &terms), 1);
        assert_eq!(match_score("ord-9001,east", &terms), 0, "every part must match");
        assert_eq!(match_score("ord only", &terms), 0);
        assert_eq!(match_score("x", &["a.b-c".to_string()]), 0);
        // a plain term behaves as before
        assert_eq!(match_score("Reykjavik,12", &["reykjavik".to_string()]), 1);
    }

    #[test]
    fn empty_input() {
        let result = extract_csv("", &CsvExtractConfig::default());
        assert!(result.is_empty());
    }

    #[test]
    fn a_pipe_in_a_cell_is_escaped_in_the_table() {
        let input = "name,cmd,n\nalpha,\"ls | wc\",1\nbeta,echo,2\ngamma,\"a|b|c\",3\n";
        let t = extract_csv(input, &CsvExtractConfig::default());
        assert!(t.contains("| alpha | ls \\| wc | 1 |"), "{t}");
        assert!(t.contains("| gamma | a\\|b\\|c | 3 |"), "{t}");
        assert!(t.contains("| beta | echo | 2 |"), "a cell without a pipe keeps its bytes: {t}");
        // every row still has exactly the header's number of unescaped separators (4 for 3 columns)
        for line in t.lines().filter(|l| l.starts_with("| ")) {
            let unescaped = line.replace("\\|", "").matches('|').count();
            assert_eq!(unescaped, 4, "{line}");
        }
    }

    #[test]
    fn a_pipe_in_the_header_is_escaped_and_rows_with_pipes_do_not_dedupe_together() {
        let input = "a|b,c\nx|y,z\nx,y|z\n";
        // the delimiter is named: a text with as many pipes as commas would be detected as pipe-separated
        let t = extract_csv(input, &CsvExtractConfig { delimiter: Some(','), ..Default::default() });
        assert!(t.contains("| a\\|b | c |"), "{t}");
        assert!(t.contains("| x\\|y | z |") && t.contains("| x | y\\|z |"), "{t}");
        assert!(t.contains("2 unique rows") && !t.contains("[duplicates]"), "{t}");
    }

    #[test]
    fn an_escaped_pipe_in_a_markdown_cell_reads_back_as_one_cell() {
        let cfg = CsvExtractConfig { delimiter: Some('|'), ..Default::default() };
        let t = extract_csv("name | cmd\nalpha | ls \\| wc\nbeta | echo\n", &cfg);
        assert!(t.contains("| alpha | ls \\| wc |"), "{t}");
        assert!(t.contains("[table: 2 rows × 2 columns"), "{t}");
    }

    #[test]
    fn handles_quoted_fields() {
        let input = "Name,City\n\"Alice, Jr.\",\"New York, NY\"\nBob,London\n";
        let result = extract_csv(input, &CsvExtractConfig::default());
        assert!(result.contains("Alice, Jr."), "result: {}", result);
        assert!(result.contains("New York, NY"), "result: {}", result);
    }
}
