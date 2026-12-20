//! Thinking, answering and tool-request time of one model call: measured at the proxy when the stream was observed,
//! otherwise estimated from the existing token split ([`OutputSplit`]) and an output speed.
//!
//! Measured time is the first-to-last delta per block type as seen at the proxy (time to first token is separate and
//! not part of these). An estimate is `tokens / tokens_per_s * 1000` per category, where the speed is the 7-day median
//! of measured speeds ([`median_speed`]) or, below the sample floor, a per-family default ([`default_tokens_per_s`]).
//! Estimates are always labelled `estimated`, never `measured`.
//!
//! Category mapping from [`OutputSplit`]: `thinking` -> thinking, `text` (answering) -> answer, `tool` (acting, the
//! tool-call blocks the model writes) -> tool-request. Only counts and times are handled here, never content.
use crate::output_split::OutputSplit;

/// Largest estimate stored, in milliseconds (one day); larger estimates saturate here instead of wrapping.
pub const MAX_ESTIMATE_MS: u64 = 86_400_000;

/// Times measured at the proxy for one call, per block type.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct Measured {
    /// Thinking blocks, first-to-last delta.
    pub thinking_ms: u64,
    /// Text (answering) blocks, first-to-last delta.
    pub answer_ms: u64,
    /// Tool-call blocks, first-to-last delta.
    pub tool_request_ms: u64,
}

/// How the timing was obtained.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TimingBasis {
    /// Observed on the stream.
    Measured,
    /// Tokens divided by an output speed.
    Estimated,
    /// Nothing to go on.
    None,
}

impl TimingBasis {
    /// The stored label (`output_timing_basis`).
    pub fn as_str(self) -> &'static str {
        match self {
            TimingBasis::Measured => "measured",
            TimingBasis::Estimated => "estimated",
            TimingBasis::None => "none",
        }
    }
}

/// Output time per category; all three are `Some` unless the basis is `None`, when all are `None`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct OutputTiming {
    /// Thinking time.
    pub thinking_ms: Option<u64>,
    /// Answering time.
    pub answer_ms: Option<u64>,
    /// Tool-request time.
    pub tool_request_ms: Option<u64>,
    /// How it was obtained.
    pub basis: TimingBasis,
}

/// Conservative output speed (tokens per second) for a model id, matched case-insensitively by substring:
/// `opus` 30, `sonnet` 50, `haiku` 100, anything else 40. These are placeholders replaced by measured medians once
/// at least 20 samples exist; conservative (low) so estimates lean long rather than flattering.
pub fn default_tokens_per_s(model: &str) -> f64 {
    let f = model.to_ascii_lowercase();
    if f.contains("opus") {
        30.0
    } else if f.contains("sonnet") {
        50.0
    } else if f.contains("haiku") {
        100.0
    } else {
        40.0
    }
}

fn est_ms(tokens: u64, speed: f64) -> u64 {
    let ms = tokens as f64 / speed * 1000.0;
    if !ms.is_finite() || ms >= MAX_ESTIMATE_MS as f64 {
        MAX_ESTIMATE_MS
    } else {
        ms.round() as u64
    }
}

/// The call's output timing. Measured wins; else a split gives an estimate at `tokens_per_s`, the measured median
/// speed (`None` below 20 samples). A missing, zero, negative, NaN or infinite speed falls back to
/// `default_tokens_per_s(model)`, where `model` is the call's model id. Without a split, basis `none` and all fields
/// `None`.
pub fn output_timing(measured: Option<Measured>, split: Option<&OutputSplit>, tokens_per_s: Option<f64>, model: &str) -> OutputTiming {
    if let Some(m) = measured {
        return OutputTiming {
            thinking_ms: Some(m.thinking_ms),
            answer_ms: Some(m.answer_ms),
            tool_request_ms: Some(m.tool_request_ms),
            basis: TimingBasis::Measured,
        };
    }
    let Some(s) = split else {
        return OutputTiming { thinking_ms: None, answer_ms: None, tool_request_ms: None, basis: TimingBasis::None };
    };
    let speed = tokens_per_s.filter(|v| v.is_finite() && *v > 0.0).unwrap_or_else(|| default_tokens_per_s(model));
    OutputTiming {
        thinking_ms: Some(est_ms(s.thinking, speed)),
        answer_ms: Some(est_ms(s.text, speed)),
        tool_request_ms: Some(est_ms(s.tool, speed)),
        basis: TimingBasis::Estimated,
    }
}

/// Median output speed in tokens per second over `(output_tokens, gen_ms)` samples, ignoring zero-token and
/// non-positive, NaN or infinite durations; `None` below `min_n` usable samples (callers use 20). Even counts average
/// the middle two. Computed in f64, so huge values do not overflow.
pub fn median_speed(samples: &[(u64, f64)], min_n: usize) -> Option<f64> {
    let mut v: Vec<f64> = samples
        .iter()
        .filter(|(t, ms)| *t > 0 && ms.is_finite() && *ms > 0.0)
        .map(|(t, ms)| *t as f64 / (*ms / 1000.0))
        .filter(|s| s.is_finite())
        .collect();
    if v.is_empty() || v.len() < min_n {
        return None;
    }
    v.sort_by(f64::total_cmp);
    let n = v.len();
    Some(if n % 2 == 1 { v[n / 2] } else { v[n / 2 - 1] / 2.0 + v[n / 2] / 2.0 })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::output_split::Basis;

    fn split(thinking: u64, text: u64, tool: u64) -> OutputSplit {
        OutputSplit { thinking, text, tool, basis: Basis::Estimated }
    }

    #[test]
    fn measured_wins_over_split() {
        let m = Measured { thinking_ms: 1200, answer_ms: 800, tool_request_ms: 300 };
        let t = output_timing(Some(m), Some(&split(1000, 1000, 1000)), Some(50.0), "");
        assert_eq!(t, OutputTiming { thinking_ms: Some(1200), answer_ms: Some(800), tool_request_ms: Some(300), basis: TimingBasis::Measured });
        assert_eq!(t.basis.as_str(), "measured");
    }

    #[test]
    fn estimated_math() {
        // speed 50 tok/s: thinking 500/50*1000 = 10000 ms; text 125/50*1000 = 2500 ms; tool 25/50*1000 = 500 ms.
        let t = output_timing(None, Some(&split(500, 125, 25)), Some(50.0), "");
        assert_eq!(t, OutputTiming { thinking_ms: Some(10_000), answer_ms: Some(2_500), tool_request_ms: Some(500), basis: TimingBasis::Estimated });
        assert_eq!(t.basis.as_str(), "estimated");
    }

    #[test]
    fn no_split_no_measured_is_none() {
        let t = output_timing(None, None, Some(50.0), "");
        assert_eq!(t, OutputTiming { thinking_ms: None, answer_ms: None, tool_request_ms: None, basis: TimingBasis::None });
        assert_eq!(t.basis.as_str(), "none");
    }

    #[test]
    fn bad_speed_falls_back_to_model_default() {
        // 300 thinking tokens: opus 300/30*1000 = 10000; sonnet 300/50*1000 = 6000; haiku 300/100*1000 = 3000;
        // other 300/40*1000 = 7500.
        let cases = [("claude-opus-4-1", 10_000), ("claude-sonnet-4-5", 6_000), ("claude-3-5-haiku", 3_000), ("", 7_500)];
        for (model, want) in cases {
            for s in [Some(0.0), Some(-5.0), Some(f64::NAN), Some(f64::INFINITY), None] {
                let t = output_timing(None, Some(&split(300, 0, 0)), s, model);
                assert_eq!(t.thinking_ms, Some(want), "model {model} speed {s:?}");
                assert_eq!(t.basis, TimingBasis::Estimated);
            }
        }
    }

    #[test]
    fn valid_speed_wins_over_model_default() {
        // measured median 60 tok/s beats the opus default 30: 300/60*1000 = 5000 (not 10000).
        let t = output_timing(None, Some(&split(300, 0, 0)), Some(60.0), "claude-opus-4-1");
        assert_eq!(t.thinking_ms, Some(5_000));
    }

    #[test]
    fn family_substring_matching() {
        assert_eq!(default_tokens_per_s("claude-OPUS-4-1"), 30.0);
        assert_eq!(default_tokens_per_s("us.anthropic.claude-sonnet-4-5"), 50.0);
        assert_eq!(default_tokens_per_s("Claude-3-5-Haiku"), 100.0);
        assert_eq!(default_tokens_per_s("gpt-4o"), 40.0);
        assert_eq!(default_tokens_per_s(""), 40.0);
    }

    #[test]
    fn median_below_min_is_none() {
        let s: Vec<(u64, f64)> = (0..19).map(|_| (100, 1000.0)).collect();
        assert_eq!(median_speed(&s, 20), None);
        assert_eq!(median_speed(&[], 0), None);
    }

    #[test]
    fn median_odd_and_even() {
        // speeds 10, 20, 30 tok/s -> 20.
        assert_eq!(median_speed(&[(10, 1000.0), (30, 1000.0), (20, 1000.0)], 3), Some(20.0));
        // speeds 10, 20, 30, 40 -> (20+30)/2 = 25.
        assert_eq!(median_speed(&[(40, 1000.0), (10, 1000.0), (30, 1000.0), (20, 1000.0)], 4), Some(25.0));
    }

    #[test]
    fn median_ignores_bad_samples() {
        let s = [(0, 1000.0), (50, 0.0), (50, -1.0), (50, f64::NAN), (50, f64::INFINITY), (10, 1000.0), (30, 1000.0)];
        // usable: 10 and 30 tok/s -> 20; only 2 usable, so min 3 gives None.
        assert_eq!(median_speed(&s, 2), Some(20.0));
        assert_eq!(median_speed(&s, 3), None);
    }

    #[test]
    fn median_huge_values() {
        // u64::MAX as f64 = 2^64. (2^64 tok, 1000 ms) -> 2^64 tok/s; (2^64 tok, 2000 ms) -> 2^63 tok/s;
        // (2^64 tok, MIN_POSITIVE ms) overflows to inf and is dropped. Median of two = (2^64 + 2^63)/2 = 1.5 * 2^63.
        let s = [(u64::MAX, f64::MIN_POSITIVE), (u64::MAX, 1000.0), (u64::MAX, 2000.0)];
        assert_eq!(median_speed(&s, 2), Some(13_835_058_055_282_163_712.0));
    }

    #[test]
    fn huge_estimate_saturates() {
        // u64::MAX tokens at 1e-300 tok/s is far beyond one day: capped at MAX_ESTIMATE_MS.
        let t = output_timing(None, Some(&split(u64::MAX, u64::MAX, 0)), Some(1e-300), "");
        assert_eq!(t.thinking_ms, Some(MAX_ESTIMATE_MS));
        assert_eq!(t.answer_ms, Some(MAX_ESTIMATE_MS));
        assert_eq!(t.tool_request_ms, Some(0));
    }

    #[test]
    fn fields_consistent_with_basis() {
        let cases = [
            output_timing(Some(Measured::default()), None, None, ""),
            output_timing(None, Some(&split(1, 2, 3)), Some(10.0), ""),
            output_timing(None, None, None, ""),
        ];
        for t in cases {
            let all_some = t.thinking_ms.is_some() && t.answer_ms.is_some() && t.tool_request_ms.is_some();
            let all_none = t.thinking_ms.is_none() && t.answer_ms.is_none() && t.tool_request_ms.is_none();
            match t.basis {
                TimingBasis::None => assert!(all_none),
                _ => assert!(all_some),
            }
        }
        assert_eq!(cases[0].basis, TimingBasis::Measured);
        assert_eq!(cases[1].basis, TimingBasis::Estimated);
    }
}
