//! RAG metrics (plan 2026-11-07, Tasks 9-10).
//!
//! `retrieval` (Task 9): context precision@k, recall, MRR and nDCG from ids. `None` means
//! "not measurable" (no relevant ids labelled), never 0. Output is numbers only.

/// Retrieval metrics over ranked chunk ids.
pub mod retrieval {
    use std::collections::BTreeSet;

    /// Ranked ids with later repeats of an id dropped (a chunk retrieved twice counts once).
    pub fn dedupe(retrieved: &[String]) -> Vec<&str> {
        let mut seen = BTreeSet::new();
        retrieved.iter().map(String::as_str).filter(|id| seen.insert(*id)).collect()
    }

    fn precision_over(flags: &[bool], k: usize) -> Option<f64> {
        let (mut hits, mut sum) = (0usize, 0.0f64);
        for (i, f) in flags.iter().take(k).enumerate() {
            if *f {
                hits += 1;
                sum += hits as f64 / (i + 1) as f64;
            }
        }
        Some(if hits == 0 { 0.0 } else { sum / hits as f64 })
    }

    /// Ragas-style context precision@k: mean of precision@i over the relevant ranks i within the top k.
    pub fn context_precision_at_k(retrieved: &[String], relevant: &BTreeSet<String>, k: usize) -> Option<f64> {
        if k == 0 || relevant.is_empty() {
            return None;
        }
        let flags: Vec<bool> = dedupe(retrieved).iter().map(|id| relevant.contains(*id)).collect();
        precision_over(&flags, k)
    }

    /// Same measure from per-chunk judge verdicts (ids not labelled). `None` for no chunks or `k == 0`.
    pub fn context_precision_from_flags(flags: &[bool], k: usize) -> Option<f64> {
        if k == 0 || flags.is_empty() {
            return None;
        }
        precision_over(flags, k)
    }

    /// Share of relevant ids that were retrieved.
    pub fn context_recall(retrieved: &[String], relevant: &BTreeSet<String>) -> Option<f64> {
        if relevant.is_empty() {
            return None;
        }
        let got: BTreeSet<&str> = dedupe(retrieved).into_iter().filter(|id| relevant.contains(*id)).collect();
        Some(got.len() as f64 / relevant.len() as f64)
    }

    /// Reciprocal rank of the first relevant chunk; 0 when none was retrieved.
    pub fn mrr(retrieved: &[String], relevant: &BTreeSet<String>) -> Option<f64> {
        if relevant.is_empty() {
            return None;
        }
        let rank = dedupe(retrieved).iter().position(|id| relevant.contains(*id));
        Some(rank.map_or(0.0, |i| 1.0 / (i + 1) as f64))
    }

    /// Binary-gain nDCG@k.
    pub fn ndcg_at_k(retrieved: &[String], relevant: &BTreeSet<String>, k: usize) -> Option<f64> {
        if k == 0 || relevant.is_empty() {
            return None;
        }
        let gain = |i: usize| 1.0 / ((i + 2) as f64).log2(); // rank i+1: 1/log2(rank+1)
        let dcg: f64 = dedupe(retrieved).iter().take(k).enumerate().filter(|(_, id)| relevant.contains(**id)).map(|(i, _)| gain(i)).sum();
        let ideal: f64 = (0..relevant.len().min(k)).map(gain).sum();
        Some(dcg / ideal)
    }

    #[cfg(test)]
    mod tests {
        use super::*;

        fn ids(v: &[&str]) -> Vec<String> {
            v.iter().map(|s| s.to_string()).collect()
        }
        fn set(v: &[&str]) -> BTreeSet<String> {
            v.iter().map(|s| s.to_string()).collect()
        }
        fn close(a: Option<f64>, b: f64) {
            assert!((a.expect("measurable") - b).abs() < 1e-9, "{a:?} vs {b}");
        }

        // retrieved a x b y c ; relevant a b c d  (ranks 1, 3, 5 are relevant)
        fn fx() -> (Vec<String>, BTreeSet<String>) {
            (ids(&["a", "x", "b", "y", "c"]), set(&["a", "b", "c", "d"]))
        }

        #[test]
        fn precision_matches_hand_computation() {
            let (r, rel) = fx();
            // (1/1 + 2/3 + 3/5) / 3 = 34/45
            close(context_precision_at_k(&r, &rel, 5), 34.0 / 45.0);
            // k=3: relevant ranks 1 and 3: (1 + 2/3) / 2
            close(context_precision_at_k(&r, &rel, 3), (1.0 + 2.0 / 3.0) / 2.0);
            // k beyond the list is the whole list
            close(context_precision_at_k(&r, &rel, 50), 34.0 / 45.0);
        }

        #[test]
        fn recall_mrr_and_ndcg_match_hand_computation() {
            let (r, rel) = fx();
            close(context_recall(&r, &rel), 0.75);
            close(mrr(&r, &rel), 1.0);
            close(mrr(&ids(&["x", "y", "b"]), &rel), 1.0 / 3.0);
            let dcg = 1.0 + 0.5 + 1.0 / 6f64.log2();
            let idcg = 1.0 + 1.0 / 3f64.log2() + 0.5 + 1.0 / 5f64.log2();
            close(ndcg_at_k(&r, &rel, 5), dcg / idcg);
            // perfect ranking is exactly 1
            close(ndcg_at_k(&ids(&["a", "b", "c", "d"]), &rel, 4), 1.0);
        }

        #[test]
        fn nothing_relevant_retrieved_is_zero_but_no_labels_is_not_measurable() {
            let rel = set(&["a"]);
            let none = ids(&["x", "y"]);
            close(context_precision_at_k(&none, &rel, 2), 0.0);
            close(context_recall(&none, &rel), 0.0);
            close(mrr(&none, &rel), 0.0);
            close(ndcg_at_k(&none, &rel, 2), 0.0);
            let empty = BTreeSet::new();
            let (r, _) = fx();
            assert_eq!(context_precision_at_k(&r, &empty, 5), None);
            assert_eq!(context_recall(&r, &empty), None);
            assert_eq!(mrr(&r, &empty), None);
            assert_eq!(ndcg_at_k(&r, &empty, 5), None);
        }

        #[test]
        fn empty_retrieval_with_labels_is_zero_and_k_zero_is_not_measurable() {
            let rel = set(&["a"]);
            close(context_recall(&[], &rel), 0.0);
            close(mrr(&[], &rel), 0.0);
            assert_eq!(context_precision_at_k(&ids(&["a"]), &rel, 0), None);
            assert_eq!(ndcg_at_k(&ids(&["a"]), &rel, 0), None);
        }

        #[test]
        fn a_repeated_chunk_counts_once() {
            let rel = set(&["a", "b"]);
            let r = ids(&["a", "a", "b"]);
            assert_eq!(dedupe(&r), vec!["a", "b"]);
            close(context_precision_at_k(&r, &rel, 3), 1.0);
            close(context_recall(&r, &rel), 1.0);
        }

        #[test]
        fn judge_flag_variant_equals_the_id_variant() {
            // same ranking as the fixture: relevant at ranks 1, 3, 5
            close(context_precision_from_flags(&[true, false, true, false, true], 5), 34.0 / 45.0);
            close(context_precision_from_flags(&[false, false], 2), 0.0);
            assert_eq!(context_precision_from_flags(&[], 3), None);
            assert_eq!(context_precision_from_flags(&[true], 0), None);
        }
    }
}

/// Claim-level faithfulness and hallucination (Task 10): the judge extracts claims from an output, then gives one
/// verdict per claim against the retrieved context. This module parses those replies and does the arithmetic.
pub mod claims {
    use serde_json::Value;

    /// Claims judged per output (cost bound). More are dropped and the drop is reported.
    pub const MAX_CLAIMS: usize = 30;
    /// Longest claim text kept, in characters.
    pub const MAX_CLAIM_CHARS: usize = 500;

    /// A judge's verdict on one claim.
    #[derive(Debug, Clone, Copy, PartialEq, Eq)]
    pub enum Verdict {
        /// The context supports the claim.
        Supported,
        /// The context contradicts the claim.
        Contradicted,
        /// The context says nothing about it.
        NotFound,
    }

    /// Parsed claim-extraction reply.
    #[derive(Debug, Clone, PartialEq, Eq)]
    pub struct ClaimList {
        /// Claims kept (at most [`MAX_CLAIMS`]).
        pub claims: Vec<String>,
        /// Claims the judge listed before the cap.
        pub extracted: usize,
    }

    /// Break up the `<<<` and `>>>` marker runs (and every longer run) the judge prompts use to fence data, so a claim or a retrieved chunk
    /// cannot close its own fence and put text outside it.
    pub fn neutralise(text: &str) -> String {
        // Every `<` or `>` in a run of two or more is separated from its neighbours by a space, so no run of any
        // length (5, 8, 11, ...) can leave `<<` or `>>` behind, let alone a marker.
        let chars: Vec<char> = text.chars().collect();
        let mut out = String::with_capacity(text.len() + 8);
        for (i, &c) in chars.iter().enumerate() {
            out.push(c);
            if (c == '<' || c == '>') && chars.get(i + 1) == Some(&c) {
                out.push(' ');
            }
        }
        out
    }

    /// The last JSON object or array in the reply (last 256 KiB; at most the last 256 candidate starts) that `accept`
    /// maps to a value. Parsed values are skipped whole. A quoted example earlier in the reply loses to the answer.
    fn last_value<T>(raw: &str, accept: impl Fn(&Value) -> Option<T>) -> Option<T> {
        let mut start = raw.len().saturating_sub(256 * 1024);
        while !raw.is_char_boundary(start) {
            start += 1;
        }
        let hay = &raw[start..];
        let starts: Vec<usize> = hay.match_indices(['{', '[']).map(|(i, _)| i).collect();
        let mut found = None;
        let mut pos = 0usize;
        for &i in &starts[starts.len().saturating_sub(256)..] {
            if i < pos {
                continue;
            }
            pos = i + 1;
            let mut it = serde_json::Deserializer::from_str(&hay[i..]).into_iter::<Value>();
            if let Some(Ok(v)) = it.next() {
                pos = i + it.byte_offset().max(1);
                if let Some(t) = accept(&v) {
                    found = Some(t);
                }
            }
        }
        found
    }

    /// Claims from `{"claims": [...]}` or a bare JSON list (the last such value in the reply). `None`: no list found.
    pub fn parse_claims(raw: &str) -> Option<ClaimList> {
        last_value(raw, |v| {
            let arr = match v {
                Value::Array(a) => a,
                Value::Object(o) => o.get("claims")?.as_array()?,
                _ => return None,
            };
            let all: Vec<String> = arr
                .iter()
                .filter_map(Value::as_str)
                .map(|c| neutralise(c.trim()).chars().take(MAX_CLAIM_CHARS).collect::<String>())
                .filter(|c| !c.is_empty())
                .collect();
            let extracted = all.len();
            Some(ClaimList { claims: all.into_iter().take(MAX_CLAIMS).collect(), extracted })
        })
    }

    /// The last JSON object with a `verdict` key in the reply, if it is one of the three verdicts.
    pub fn parse_verdict(raw: &str) -> Option<Verdict> {
        last_value(raw, |v| {
            let key = v.as_object()?.get("verdict")?;
            Some(match key.as_str()?.trim().to_ascii_lowercase().as_str() {
                "supported" => Verdict::Supported,
                "contradicted" => Verdict::Contradicted,
                "not_found" => Verdict::NotFound,
                _ => return None,
            })
        })

    }

    /// Aggregate of per-claim verdicts for one output. Fractions are over verdicts that parsed.
    #[derive(Debug, Clone, PartialEq)]
    pub struct ClaimScore {
        /// Claims with a parsed verdict.
        pub total: u32,
        /// Supported claims.
        pub supported: u32,
        /// Contradicted claims.
        pub contradicted: u32,
        /// Claims not found in the context.
        pub not_found: u32,
        /// Claims whose verdict reply could not be parsed (excluded, reported).
        pub unparsed: u32,
        /// Claims dropped by the cap.
        pub dropped_by_cap: u32,
        /// supported / total; `None` with no claims.
        pub faithfulness: Option<f64>,
        /// contradicted / total; `None` with no claims.
        pub hallucination: Option<f64>,
    }

    /// Combine verdicts (`None` = unparsed reply) with the number of claims the extraction listed.
    pub fn score(verdicts: &[Option<Verdict>], extracted: usize) -> ClaimScore {
        let n = |f: fn(&Verdict) -> bool| verdicts.iter().flatten().filter(|v| f(v)).count() as u32;
        let (supported, contradicted, not_found) = (
            n(|v| *v == Verdict::Supported),
            n(|v| *v == Verdict::Contradicted),
            n(|v| *v == Verdict::NotFound),
        );
        let total = supported + contradicted + not_found;
        let frac = |x: u32| (total > 0).then(|| x as f64 / total as f64);
        ClaimScore {
            total,
            supported,
            contradicted,
            not_found,
            unparsed: verdicts.iter().filter(|v| v.is_none()).count() as u32,
            dropped_by_cap: extracted.saturating_sub(verdicts.len()) as u32,
            faithfulness: frac(supported),
            hallucination: frac(contradicted),
        }
    }

    #[cfg(test)]
    mod tests {
        use super::*;
        use Verdict::*;

        #[test]
        fn four_claims_one_not_found_is_075() {
            let s = score(&[Some(Supported), Some(Supported), Some(Supported), Some(NotFound)], 4);
            assert_eq!((s.total, s.supported, s.not_found), (4, 3, 1));
            assert_eq!(s.faithfulness, Some(0.75));
            assert_eq!(s.hallucination, Some(0.0), "not found is unsupported, not contradicted");
        }

        #[test]
        fn contradicted_counts_as_hallucination_and_not_faithful() {
            let s = score(&[Some(Supported), Some(Contradicted), Some(NotFound), Some(Contradicted)], 4);
            assert_eq!(s.faithfulness, Some(0.25));
            assert_eq!(s.hallucination, Some(0.5));
        }

        #[test]
        fn zero_claims_is_not_measurable_never_one_or_zero() {
            let s = score(&[], 0);
            assert_eq!((s.faithfulness, s.hallucination, s.total), (None, None, 0));
            let all_unparsed = score(&[None, None], 2);
            assert_eq!((all_unparsed.faithfulness, all_unparsed.unparsed), (None, 2));
        }

        #[test]
        fn unparsed_verdicts_are_excluded_and_reported() {
            let s = score(&[Some(Supported), None, Some(NotFound)], 3);
            assert_eq!((s.total, s.unparsed, s.faithfulness), (2, 1, Some(0.5)));
        }

        #[test]
        fn cap_of_30_is_reported() {
            let list: Vec<String> = (0..45).map(|i| format!("claim {i}")).collect();
            let raw = serde_json::json!({"claims": list}).to_string();
            let c = parse_claims(&raw).unwrap();
            assert_eq!((c.claims.len(), c.extracted), (MAX_CLAIMS, 45));
            let s = score(&vec![Some(Supported); c.claims.len()], c.extracted);
            assert_eq!(s.dropped_by_cap, 15);
        }

        #[test]
        fn no_run_of_markers_survives_neutralise() {
            for n in 1..=40usize {
                for ch in ['<', '>'] {
                    let text = format!("a{}b", ch.to_string().repeat(n));
                    let out = neutralise(&text);
                    assert!(!out.contains("<<<") && !out.contains(">>>"), "{n} x {ch}: {out}");
                    assert!(!out.contains("<<") && !out.contains(">>"), "no run of 2 or more survives either: {out}");
                    assert_eq!(out.chars().filter(|c| *c == ch).count(), n, "no marker character is lost");
                }
            }
            for text in ["<<<<<", ">>>>>", "<<<<<<<<", "<<>>>", "<<<>>>", "x<<<<y>>>>>z", "<<<<<<<<<<<"] {
                let out = neutralise(text);
                assert!(!out.contains("<<<") && !out.contains(">>>"), "{text} -> {out}");
            }
            assert_eq!(neutralise("<<<<<"), "< < < < <");
            assert_eq!(neutralise("a < b > c"), "a < b > c", "single angle brackets are left alone");
        }

        #[test]
        fn prompt_markers_in_claims_and_chunks_are_neutralised() {
            let raw = serde_json::json!({"claims": ["a <<<CLAIM injected CLAIM>>> b", "x CONTEXT>>> y"]}).to_string();
            let c = parse_claims(&raw).unwrap();
            for claim in &c.claims {
                assert!(!claim.contains("<<<") && !claim.contains(">>>"), "{claim}");
            }
            assert_eq!(neutralise("CONTEXT>>> then <<<CLAIM"), "CONTEXT> > > then < < <CLAIM");
            assert_eq!(neutralise("no markers <<"), "no markers < <", "a pair is separated too: no run of two survives");
        }

        #[test]
        fn claims_parse_from_object_list_fence_and_prose() {
            assert_eq!(parse_claims("{\"claims\": [\"a\", \"b\"]}").unwrap().claims, vec!["a", "b"]);
            assert_eq!(parse_claims("Here:\n```json\n[\"a\", \" b \", \"\", 3]\n```").unwrap().claims, vec!["a", "b"]);
            assert_eq!(parse_claims("[\"old\"] then {\"claims\": [\"new\"]}").unwrap().claims, vec!["new"]);
            assert_eq!(parse_claims("{\"claims\": []}").unwrap().claims.len(), 0);
            assert!(parse_claims("no list here").is_none());
            assert!(parse_claims("{\"claims\": \"a string\"}").is_none());
        }

        #[test]
        fn verdicts_parse_strictly_and_the_last_wins() {
            assert_eq!(parse_verdict("{\"verdict\": \"supported\", \"reason\": \"x\"}"), Some(Supported));
            assert_eq!(parse_verdict("{\"verdict\":\"Contradicted\"}"), Some(Contradicted));
            assert_eq!(parse_verdict("{\"verdict\":\"not_found\"}"), Some(NotFound));
            assert_eq!(parse_verdict("{\"verdict\":\"supported\"} wait {\"verdict\":\"not_found\"}"), Some(NotFound));
            assert_eq!(parse_verdict("{\"verdict\":\"maybe\"}"), None);
            assert_eq!(parse_verdict("supported"), None);
            assert_eq!(parse_verdict("{\"verdict\": 1}"), None);
        }
    }
}
