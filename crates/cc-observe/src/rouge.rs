//! ROUGE-L scoring using Longest Common Subsequence.
//!
//! Pure Rust, no dependencies. Computes precision, recall, and F1
//! between a reference string and a candidate string at the word level.

/// Compute ROUGE-L precision, recall, and F1 between reference and candidate.
///
/// Both strings are split on whitespace. Returns `(precision, recall, f1)`.
///
/// - Precision = LCS_length / candidate_length
/// - Recall    = LCS_length / reference_length
/// - F1        = 2 * P * R / (P + R)
///
/// Returns `(0.0, 0.0, 0.0)` if either string is empty.
pub fn rouge_l(reference: &str, candidate: &str) -> (f32, f32, f32) {
    let ref_tokens: Vec<&str> = reference.split_whitespace().collect();
    let cand_tokens: Vec<&str> = candidate.split_whitespace().collect();

    if ref_tokens.is_empty() || cand_tokens.is_empty() {
        return (0.0, 0.0, 0.0);
    }

    let lcs_len = lcs_length(&ref_tokens, &cand_tokens);

    let precision = lcs_len as f32 / cand_tokens.len() as f32;
    let recall = lcs_len as f32 / ref_tokens.len() as f32;
    let f1 = if precision + recall > 0.0 {
        2.0 * precision * recall / (precision + recall)
    } else {
        0.0
    };

    (precision, recall, f1)
}

/// Compute the length of the Longest Common Subsequence.
fn lcs_length(a: &[&str], b: &[&str]) -> usize {
    let mut dp = vec![vec![0u32; b.len() + 1]; a.len() + 1];
    for i in 1..=a.len() {
        for j in 1..=b.len() {
            dp[i][j] = if a[i - 1] == b[j - 1] {
                dp[i - 1][j - 1] + 1
            } else {
                dp[i - 1][j].max(dp[i][j - 1])
            };
        }
    }
    dp[a.len()][b.len()] as usize
}

#[cfg(test)]
mod tests {
    use super::*;

    fn approx_eq(a: f32, b: f32) -> bool {
        (a - b).abs() < 0.001
    }

    #[test]
    fn identical_strings_score_1() {
        let (p, r, f1) = rouge_l("the cat sat on the mat", "the cat sat on the mat");
        assert!(approx_eq(p, 1.0), "precision={p}");
        assert!(approx_eq(r, 1.0), "recall={r}");
        assert!(approx_eq(f1, 1.0), "f1={f1}");
    }

    #[test]
    fn completely_different_score_0() {
        let (p, r, f1) = rouge_l("hello world", "foo bar baz");
        assert!(approx_eq(p, 0.0), "precision={p}");
        assert!(approx_eq(r, 0.0), "recall={r}");
        assert!(approx_eq(f1, 0.0), "f1={f1}");
    }

    #[test]
    fn partial_overlap() {
        let (p, r, f1) = rouge_l("the cat sat on the mat", "the cat on the mat");
        // LCS = "the cat on the mat" = 5 words
        // ref has 6 words, cand has 5 words
        assert!(approx_eq(p, 1.0), "precision={p}");       // 5/5
        assert!(approx_eq(r, 5.0 / 6.0), "recall={r}");    // 5/6
        assert!(f1 > 0.9, "f1={f1}");
    }

    #[test]
    fn empty_reference() {
        let (p, r, f1) = rouge_l("", "some candidate text");
        assert_eq!((p, r, f1), (0.0, 0.0, 0.0));
    }

    #[test]
    fn empty_candidate() {
        let (p, r, f1) = rouge_l("some reference text", "");
        assert_eq!((p, r, f1), (0.0, 0.0, 0.0));
    }

    #[test]
    fn both_empty() {
        let (p, r, f1) = rouge_l("", "");
        assert_eq!((p, r, f1), (0.0, 0.0, 0.0));
    }

    #[test]
    fn single_word_match() {
        let (_p, _r, f1) = rouge_l("hello", "hello");
        assert!(approx_eq(f1, 1.0));
    }

    #[test]
    fn candidate_longer_than_reference() {
        let (p, r, _f1) = rouge_l("cat", "the cat sat");
        // LCS = "cat" = 1 word, cand = 3 words, ref = 1 word
        assert!(approx_eq(p, 1.0 / 3.0), "precision={p}");
        assert!(approx_eq(r, 1.0), "recall={r}");
    }
}
