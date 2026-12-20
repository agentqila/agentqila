use cc_safety::{HotList, SafetyScanner};

#[test]
fn overlapping_redactions_cover_the_union() {
    let mut rules = HotList::default();
    rules.add_pii("left", "abcde");
    rules.add_secret("right", "defghi");
    let scanner = SafetyScanner::with_hotlist(rules).unwrap();
    let (redacted, _) = scanner.scan_and_redact("before abcdefghi after");
    assert_eq!(redacted, "before [REDACTED_SECRET_1] after");
}

#[test]
fn large_parallel_scan_equals_serial_patterns_including_unicode_offsets() {
    let input = format!(
        "{} τέλος alice@example.com 123-45-6789 192.168.1.1",
        "文 text 42; ".repeat(40_000)
    );
    let actual = SafetyScanner::new().scan(&input).pii;
    let expected: Vec<_> = cc_safety::patterns::built_in_pii_patterns()
        .into_iter()
        .flat_map(|(name, re)| {
            re.find_iter(&input)
                .map(|m| cc_safety::PIIMatch {
                    pii_type: name.clone(),
                    matched: m.as_str().into(),
                    start: m.start(),
                    end: m.end(),
                })
                .collect::<Vec<_>>()
        })
        .collect();
    assert_eq!(actual, expected);
}
