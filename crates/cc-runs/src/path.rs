//! The path a request or run reached the install by: through the proxy, through the embedded SDK, through a gateway
//! (MCP or A2A), or through more than one of them (`hybrid`).
//!
//! A path is a label set when a row is written. A row written before the label existed has none (`None`), and stays
//! that way: nothing here guesses a path for an old run. The merge rule is the one `cc_runs.path` applies in SQL
//! (`metrics.postgres._RUN_UPSERT_COLS`), and a Postgres test checks both give the same answers.

/// Where a request or run came in.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Path {
    /// The proxy served it.
    Proxy,
    /// An embedded SDK host made the call and uploaded the record.
    Embedded,
    /// An MCP or A2A gateway call.
    Gateway,
    /// More than one of the above reached the same run.
    Hybrid,
}

impl Path {
    /// The stored word.
    pub fn word(self) -> &'static str {
        match self {
            Path::Proxy => "proxy",
            Path::Embedded => "embedded",
            Path::Gateway => "gateway",
            Path::Hybrid => "hybrid",
        }
    }

    /// The path of a stored word; `None` for anything else (including the empty string).
    pub fn parse(s: &str) -> Option<Path> {
        Some(match s {
            "proxy" => Path::Proxy,
            "embedded" => Path::Embedded,
            "gateway" => Path::Gateway,
            "hybrid" => Path::Hybrid,
            _ => return None,
        })
    }
}

/// The path a run has after one more request of path `new`: no path yet takes `new`; the same path stays; two
/// different paths (proxy and embedded, a gateway call and a proxy call, ...) make it `hybrid`, and `hybrid` stays.
/// A request with no path leaves the run's path alone.
pub fn merge(current: Option<Path>, new: Option<Path>) -> Option<Path> {
    match (current, new) {
        (None, n) => n,
        (c, None) => c,
        (Some(c), Some(n)) if c == n => Some(c),
        _ => Some(Path::Hybrid),
    }
}

/// [`merge`] over stored words. An unknown word counts as no path.
pub fn merge_words(current: Option<&str>, new: Option<&str>) -> Option<&'static str> {
    merge(current.and_then(Path::parse), new.and_then(Path::parse)).map(Path::word)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn proxy_and_embedded_make_a_hybrid_run() {
        assert_eq!(merge(Some(Path::Proxy), Some(Path::Embedded)), Some(Path::Hybrid));
        assert_eq!(merge(Some(Path::Embedded), Some(Path::Proxy)), Some(Path::Hybrid));
    }

    #[test]
    fn same_path_stays_and_none_never_invents() {
        assert_eq!(merge(Some(Path::Proxy), Some(Path::Proxy)), Some(Path::Proxy));
        assert_eq!(merge(None, None), None);
        assert_eq!(merge(None, Some(Path::Gateway)), Some(Path::Gateway));
        assert_eq!(merge(Some(Path::Embedded), None), Some(Path::Embedded));
    }

    #[test]
    fn hybrid_is_absorbing() {
        for p in [Path::Proxy, Path::Embedded, Path::Gateway, Path::Hybrid] {
            assert_eq!(merge(Some(Path::Hybrid), Some(p)), Some(Path::Hybrid));
            assert_eq!(merge(Some(p), Some(Path::Hybrid)), Some(Path::Hybrid));
        }
    }

    #[test]
    fn words_round_trip_and_unknown_words_are_no_path() {
        for p in [Path::Proxy, Path::Embedded, Path::Gateway, Path::Hybrid] {
            assert_eq!(Path::parse(p.word()), Some(p));
        }
        assert_eq!(Path::parse(""), None);
        assert_eq!(merge_words(Some("proxy"), Some("bogus")), Some("proxy"));
        assert_eq!(merge_words(Some("proxy"), Some("embedded")), Some("hybrid"));
    }
}
