//! The pure value transforms behind the `mask` and `generalize` actions. No I/O, never panics.
use super::TimeBucket;

/// How many characters a mask keeps, and from which end.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Keep {
    /// Keep the first N characters.
    First(u32),
    /// Keep the last N characters.
    Last(u32),
}

/// Replace all but the kept characters with `*`. Counts characters (not bytes), so the result has exactly as many
/// characters as the input. A value with no more than N characters is fully masked, so a mask never passes a value
/// through unchanged.
pub fn mask(v: &str, keep: Keep) -> String {
    let n = v.chars().count();
    let k = match keep {
        Keep::First(k) | Keep::Last(k) => k as usize,
    };
    if n <= k {
        return "*".repeat(n);
    }
    match keep {
        Keep::First(_) => v.chars().enumerate().map(|(i, c)| if i < k { c } else { '*' }).collect(),
        Keep::Last(_) => v.chars().enumerate().map(|(i, c)| if i >= n - k { c } else { '*' }).collect(),
    }
}

/// Truncate a Unix-millisecond timestamp to the start of its UTC minute, hour or day.
pub fn generalize_ts(ms: u64, b: TimeBucket) -> u64 {
    let size: u64 = match b {
        TimeBucket::Minute => 60_000,
        TimeBucket::Hour => 3_600_000,
        TimeBucket::Day => 86_400_000,
    };
    ms - ms % size
}

/// Round `x` down to a multiple of `bucket`. An invalid bucket (zero, negative, NaN, infinite) or a non-finite `x`
/// gives `None`, which the caller must treat as "drop the value" (never as a pass).
pub fn generalize_num(x: f64, bucket: f64) -> Option<f64> {
    if !(bucket.is_finite() && bucket > 0.0 && x.is_finite()) {
        return None;
    }
    Some((x / bucket).floor() * bucket)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mask_last_4() {
        assert_eq!(mask("4111111111111111", Keep::Last(4)), "************1111");
        assert_eq!(mask("abcdef", Keep::First(2)), "ab****");
    }

    #[test]
    fn mask_shorter_than_keep_is_all_stars() {
        assert_eq!(mask("abc", Keep::Last(4)), "***");
        assert_eq!(mask("abcd", Keep::First(4)), "****");
        assert_eq!(mask("", Keep::Last(4)), "");
        assert_eq!(mask("secret", Keep::First(0)), "******");
    }

    #[test]
    fn mask_unicode_by_chars() {
        assert_eq!(mask("héllo wörld", Keep::Last(3)), "********rld");
        assert_eq!(mask("日本語テキスト", Keep::First(2)), "日本*****");
    }

    #[test]
    fn ts_bucket_hour_utc() {
        let ms = 1_794_652_632_345u64;
        assert_eq!(generalize_ts(ms, TimeBucket::Hour) % 3_600_000, 0);
        assert_eq!(generalize_ts(1_794_652_632_345, TimeBucket::Hour), 1_794_650_400_000);
        assert_eq!(generalize_ts(ms, TimeBucket::Minute), 1_794_652_620_000);
        assert_eq!(generalize_ts(ms, TimeBucket::Day), 1_794_614_400_000);
        assert_eq!(generalize_ts(0, TimeBucket::Day), 0);
        assert_eq!(generalize_ts(u64::MAX, TimeBucket::Day) % 86_400_000, 0);
    }

    #[test]
    fn number_bucket() {
        assert_eq!(generalize_num(1234.0, 100.0), Some(1200.0));
        assert_eq!(generalize_num(0.7, 0.5), Some(0.5));
        assert_eq!(generalize_num(-3.0, 5.0), Some(-5.0));
    }

    #[test]
    fn bucket_zero_is_invalid() {
        assert_eq!(generalize_num(5.0, 0.0), None);
        assert_eq!(generalize_num(5.0, -1.0), None);
        assert_eq!(generalize_num(5.0, f64::NAN), None);
        assert_eq!(generalize_num(f64::INFINITY, 1.0), None);
    }
}
