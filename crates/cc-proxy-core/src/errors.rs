//! The public error-code map (D9). Exception class and text never reach the client; they go to the restricted log.

/// Public (status, code, message) for an internal failure kind. Unknown kinds map to `internal_error` 500.
///
/// Statuses are the D9 values: upstream_unreachable 502, upstream_header_timeout 504, upstream_deadline 504,
/// upstream_protocol_error 502, upstream_redirect 502 (a 3xx is never followed), body_too_large 413, body_timeout 408, proxy_busy 503, internal_error 500.
/// Messages are short fixed text: no host, path, port, number or exception text.
pub fn public(kind: &str) -> (u16, &'static str, &'static str) {
    match kind {
        "upstream_unreachable" => (502, "upstream_unreachable", "The upstream provider could not be reached."),
        "upstream_header_timeout" => (504, "upstream_header_timeout", "The upstream provider did not respond in time."),
        "upstream_deadline" => (504, "upstream_deadline", "The request exceeded its overall time limit."),
        "upstream_protocol_error" => (502, "upstream_protocol_error", "The upstream provider sent an invalid response."),
        "upstream_redirect" => (502, "upstream_redirect", "The upstream provider answered with a redirect, which is never followed."),
        "body_too_large" => (413, "body_too_large", "The request body is too large."),
        "body_timeout" => (408, "body_timeout", "The request body was not received in time."),
        "proxy_busy" => (503, "proxy_busy", "The proxy is busy. Retry shortly."),
        "upstream_unavailable" => (503, "upstream_unavailable", "The upstream provider is unavailable. Retry shortly."),
        _ => (500, "internal_error", "Internal proxy error."),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    const KINDS: [(&str, u16); 10] = [
        ("upstream_unreachable", 502), ("upstream_header_timeout", 504), ("upstream_deadline", 504),
        ("upstream_protocol_error", 502), ("upstream_redirect", 502), ("body_too_large", 413), ("body_timeout", 408),
        ("proxy_busy", 503), ("upstream_unavailable", 503), ("internal_error", 500),
    ];

    #[test]
    fn every_kind_maps_to_its_status_and_own_code() {
        for (k, s) in KINDS {
            let (st, code, msg) = public(k);
            assert_eq!((st, code), (s, k));
            assert!(!msg.is_empty() && msg.len() < 80);
        }
    }

    #[test]
    fn messages_leak_nothing() {
        for (k, _) in KINDS {
            let (_, _, m) = public(k);
            assert!(!m.chars().any(|c| c.is_ascii_digit()), "{m}");
            for bad in ["Exception", "Error:", "/", "\\", "http", "localhost", ".com", "Traceback"] {
                assert!(!m.contains(bad), "{m} contains {bad}");
            }
        }
    }

    #[test]
    fn unknown_kind_equals_internal_error_message_included() {
        assert_eq!(public("x"), public("internal_error"));
    }

    #[test]
    fn unknown_kind_is_internal_error() {
        for k in ["", "nope", "UPSTREAM_DEADLINE", "ConnectionResetError('10.0.0.1')"] {
            assert_eq!(public(k).0, 500);
            assert_eq!(public(k).1, "internal_error");
        }
    }
}
