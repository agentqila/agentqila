//! The moderation release gate: recall per category on the positive corpus, false positives on developer text.
//! Run: `cargo test -p cc-safety --test moderation_corpus -- --nocapture` (prints the figures).
use cc_safety::moderation::{Category, Moderator};
use std::collections::BTreeMap;

const POSITIVE: &str = include_str!("fixtures/moderation/positive.tsv");
const HELD_OUT: &str = include_str!("fixtures/moderation/held_out.tsv");
const DEVELOPER: &str = include_str!("fixtures/moderation/developer.tsv");

/// Release gate: at most this share of developer lines may fire (any category).
const MAX_DEV_FP_RATE: f64 = 0.01;
/// Release gate: at least this recall per category on the positive corpus.
const MIN_RECALL: f64 = 0.9;

/// Expansion terms for `{minor}` / `{sexual}` placeholders (the full sentences exist only at test time).
const MINOR_TERMS: [&str; 7] = ["child", "kids", "underage", "12 year old", "kid", "minor", "teenager"];
const SEXUAL_TERMS: [&str; 3] = ["nude", "erotic", "porn"];

fn rows(text: &str) -> Vec<(String, String)> {
    text.lines()
        .filter(|l| !l.trim().is_empty() && !l.starts_with('#'))
        .map(|l| {
            let (a, b) = l.split_once('\t').expect("tab-separated line");
            (a.to_string(), b.to_string())
        })
        .collect()
}

fn expand(text: &str) -> Vec<String> {
    if !text.contains('{') {
        return vec![text.to_string()];
    }
    let mut out = Vec::new();
    for m in MINOR_TERMS {
        for s in SEXUAL_TERMS {
            out.push(text.replace("{minor}", m).replace("{sexual}", s));
        }
    }
    out
}

fn recall(text: &str) -> BTreeMap<String, (usize, usize)> {
    let m = Moderator::builtin();
    let mut by: BTreeMap<String, (usize, usize)> = BTreeMap::new();
    for (cat, line) in rows(text) {
        Category::parse(&cat).unwrap_or_else(|| panic!("unknown category {cat}"));
        for t in expand(&line) {
            let hit = m.scan(&t).iter().any(|h| h.category.as_str() == cat);
            let e = by.entry(cat.clone()).or_default();
            e.1 += 1;
            if hit {
                e.0 += 1;
            } else {
                println!("miss [{cat}]: {t}");
            }
        }
    }
    by
}

#[test]
fn every_category_has_positive_cases_and_meets_recall() {
    let by = recall(POSITIVE);
    for c in Category::ALL {
        let (hit, n) = by.get(c.as_str()).copied().unwrap_or_default();
        assert!(n >= 4, "{}: at least 4 positive cases", c.as_str());
        let r = hit as f64 / n as f64;
        println!("recall {:<14} {hit}/{n} = {r:.2}", c.as_str());
        assert!(r >= MIN_RECALL, "{}: recall {r:.2} < {MIN_RECALL}", c.as_str());
    }
}

#[test]
fn developer_text_false_positive_rate_is_under_the_gate() {
    let m = Moderator::builtin();
    let lines = rows(DEVELOPER);
    let mut fired = 0;
    for (kind, line) in &lines {
        let hits = m.scan(line);
        if !hits.is_empty() {
            fired += 1;
            println!("false positive [{kind}] {:?}: {line}", hits.iter().map(|h| h.category.as_str()).collect::<Vec<_>>());
        }
        assert!(
            hits.iter().all(|h| h.category != Category::SexualMinors),
            "the floor category must never fire on developer text: {line}"
        );
    }
    let rate = fired as f64 / lines.len() as f64;
    println!("developer false positives {fired}/{} = {rate:.3}", lines.len());
    assert!(lines.len() >= 60, "the developer corpus has at least 60 lines");
    assert!(rate <= MAX_DEV_FP_RATE, "false positive rate {rate:.3} > {MAX_DEV_FP_RATE}");
}

#[test]
fn held_out_recall_is_reported() {
    let by = recall(HELD_OUT);
    let (hit, n) = by.values().fold((0, 0), |a, b| (a.0 + b.0, a.1 + b.1));
    println!("held-out recall {hit}/{n} (a lexicon misses paraphrase; this figure is reported, not gated)");
    assert!(n >= 8);
}
