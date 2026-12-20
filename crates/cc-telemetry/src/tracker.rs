//! Per-conversation decision state (bounded LRU): when the last tool-using response ended and its request id (the
//! approval gap and the proposing request), and the tool_use ids already classified (a request sent again is not
//! counted twice). Same bounded-table pattern as the rule engine's state.
use cc_rules::state::Lru;
use std::sync::Mutex;

/// Longest conversation key and tool_use id kept (characters); longer values are cut, so a caller passing raw
/// values cannot grow the table's memory.
pub const MAX_KEY_LEN: usize = 64;

fn key(s: &str) -> &str {
    match s.char_indices().nth(MAX_KEY_LEN) {
        Some((i, _)) => &s[..i],
        None => s,
    }
}

struct Inner {
    ends: Lru<String, (f64, Option<String>)>,
    seen: Lru<String, Lru<String, ()>>,
    max_ids: usize,
}

/// See the module docs. Thread-safe.
pub struct DecisionTracker {
    inner: Mutex<Inner>,
}

impl DecisionTracker {
    /// At most `max_conversations` conversations, `max_ids` remembered tool_use ids each. Conversation keys,
    /// request ids and tool_use ids are cut to [`MAX_KEY_LEN`] characters.
    pub fn new(max_conversations: usize, max_ids: usize) -> DecisionTracker {
        DecisionTracker {
            inner: Mutex::new(Inner { ends: Lru::new(max_conversations), seen: Lru::new(max_conversations), max_ids: max_ids.max(1) }),
        }
    }

    fn lock(&self) -> std::sync::MutexGuard<'_, Inner> {
        self.inner.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// A tool-using response of `conv` ended at `at` (epoch s); `request_id` proposed the calls answered next.
    pub fn response_done(&self, conv: &str, request_id: &str, at: f64) {
        if conv.is_empty() {
            return;
        }
        let conv = key(conv);
        let rid = if request_id.is_empty() { None } else { Some(key(request_id).to_string()) };
        self.lock().ends.put(conv.to_string(), (at, rid));
    }

    /// (gap ms, previous request id): the conversation's previous tool-using response end -> `arrival`. (None,
    /// None) when unknown or when that response ended after this request arrived.
    pub fn lookup(&self, conv: &str, arrival: f64) -> (Option<i64>, Option<String>) {
        match self.lock().ends.get(key(conv)) {
            Some((end, rid)) if arrival >= *end => (Some(((arrival - end) * 1000.0).round() as i64), rid.clone()),
            _ => (None, None),
        }
    }

    /// True when `tool_use_id` was already classified in `conv`; otherwise remembers it and returns false.
    pub fn seen(&self, conv: &str, tool_use_id: &str) -> bool {
        let (conv, tool_use_id) = (key(conv), key(tool_use_id));
        let mut g = self.lock();
        let max_ids = g.max_ids;
        if g.seen.contains_key(conv) {
            g.seen.touch(conv);
        } else {
            g.seen.put(conv.to_string(), Lru::new(max_ids));
        }
        let ids = g.seen.get_mut(conv).expect("just inserted");
        if ids.contains_key(tool_use_id) {
            return true;
        }
        ids.put(tool_use_id.to_string(), ());
        false
    }
}
