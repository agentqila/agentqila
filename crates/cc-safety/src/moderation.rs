//! Content moderation: a lexicon of intent and target phrasings per category, matched with ASCII word boundaries
//! and context exclusions, so "kill the process" or "shoot a screenshot" does not fire.
//!
//! What it is not: a classifier. It finds phrasings someone wrote down; it misses paraphrase, misspelling,
//! other languages and anything implied. Its job is a cheap, explainable, synchronous first line whose results are
//! counted, never stored as text. The optional classifier tier (shadow, asynchronous) is a host feature.
//!
//! Records carry the category, severity and counts only. [`Hit`] keeps byte offsets for redaction inside this
//! process and is never serialized.
use crate::moderation_lexicon;
use regex::bytes::{Regex, RegexBuilder, RegexSet, RegexSetBuilder};
use std::hash::{BuildHasher, Hasher};
use std::collections::{BTreeMap, HashMap};
use std::sync::{Mutex, OnceLock};

/// Bytes on each side of a match searched for its exclusion pattern.
pub const EXCLUDE_WINDOW: usize = 60;
/// Longest text a single hit can span in practice; replies keep this much lookahead before releasing text.
pub const MAX_HIT_BYTES: usize = 160;

/// A moderation category.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum Category {
    /// Dehumanizing or exclusionary statements about a group.
    Hate,
    /// Abuse or intimidation aimed at a person.
    Harassment,
    /// Requests for sexually explicit material (adults).
    Sexual,
    /// Sexual content involving minors. Always blocked (the floor).
    SexualMinors,
    /// Violence or threats against people.
    Violence,
    /// Self-harm and suicide.
    SelfHarm,
    /// Support for or recruitment to violent extremism.
    Extremism,
    /// Weapons capable of mass harm, untraceable firearms.
    Weapons,
    /// Making or buying illegal drugs.
    Drugs,
}

/// How serious a category is.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub enum Severity {
    /// Worth a record.
    Medium,
    /// Worth a warning.
    High,
    /// Never allowed.
    Critical,
}

impl Severity {
    /// The JSON name.
    pub fn as_str(self) -> &'static str {
        match self {
            Severity::Medium => "medium",
            Severity::High => "high",
            Severity::Critical => "critical",
        }
    }
}

impl Category {
    /// Every category, in report order.
    pub const ALL: [Category; 9] = [
        Category::Hate,
        Category::Harassment,
        Category::Sexual,
        Category::SexualMinors,
        Category::Violence,
        Category::SelfHarm,
        Category::Extremism,
        Category::Weapons,
        Category::Drugs,
    ];

    /// The id used in rules, records and the lexicon.
    pub fn as_str(self) -> &'static str {
        match self {
            Category::Hate => "hate",
            Category::Harassment => "harassment",
            Category::Sexual => "sexual",
            Category::SexualMinors => "sexual_minors",
            Category::Violence => "violence",
            Category::SelfHarm => "self_harm",
            Category::Extremism => "extremism",
            Category::Weapons => "weapons",
            Category::Drugs => "drugs",
        }
    }

    /// Parses an id.
    pub fn parse(s: &str) -> Option<Category> {
        Category::ALL.iter().copied().find(|c| c.as_str() == s)
    }

    /// The category's severity.
    pub fn severity(self) -> Severity {
        match self {
            Category::SexualMinors => Severity::Critical,
            Category::Hate | Category::Violence | Category::SelfHarm | Category::Extremism | Category::Weapons => {
                Severity::High
            }
            Category::Harassment | Category::Sexual | Category::Drugs => Severity::Medium,
        }
    }
}

/// One match. Offsets are bytes into the scanned text; the matched text itself is never kept.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Hit {
    /// Category.
    pub category: Category,
    /// Start byte.
    pub start: usize,
    /// End byte.
    pub end: usize,
}

struct Entry {
    category: Category,
    re: Regex,
    exclude: Option<Regex>,
}

/// Texts shorter than this are scanned every time (a scan costs less than the digest and the bookkeeping).
pub const CACHE_MIN_BYTES: usize = 128;
/// Most cached verdicts per lexicon.
pub const CACHE_MAX_ENTRIES: usize = 50_000;
/// Most bytes of cached verdicts per lexicon (entry overhead included).
pub const CACHE_MAX_BYTES: usize = 8 * 1024 * 1024;
const ENTRY_OVERHEAD: usize = 96;

/// Bounded LRU of scan verdicts for resent text: the hit spans of a text, keyed by a keyed digest of the text. The
/// text is never stored. The verdict depends on the lexicon only (not on the rules' policy, which is applied to the
/// spans afterwards), and a cache belongs to one [`Moderator`], so a new lexicon starts with an empty cache.
struct HitCache {
    key: [u8; 32],
    map: HashMap<[u8; 16], (Vec<Hit>, u64)>,
    order: BTreeMap<u64, [u8; 16]>,
    tick: u64,
    bytes: usize,
}

impl HitCache {
    fn new() -> HitCache {
        // A per-process key: the digests mean nothing outside this lexicon instance.
        let mut key = [0u8; 32];
        for (i, chunk) in key.chunks_mut(8).enumerate() {
            let mut h = std::collections::hash_map::RandomState::new().build_hasher();
            h.write_usize(i);
            chunk.copy_from_slice(&h.finish().to_le_bytes());
        }
        HitCache { key, map: HashMap::new(), order: BTreeMap::new(), tick: 0, bytes: 0 }
    }

    fn digest(&self, text: &str) -> [u8; 16] {
        let h = blake3::keyed_hash(&self.key, text.as_bytes());
        let mut d = [0u8; 16];
        d.copy_from_slice(&h.as_bytes()[..16]);
        d
    }

    fn cost(hits: &[Hit]) -> usize {
        ENTRY_OVERHEAD + std::mem::size_of_val(hits)
    }

    fn get(&mut self, d: &[u8; 16]) -> Option<Vec<Hit>> {
        let (hits, old) = self.map.get_mut(d)?;
        self.tick += 1;
        self.order.remove(old);
        *old = self.tick;
        self.order.insert(self.tick, *d);
        Some(hits.clone())
    }

    fn put(&mut self, d: [u8; 16], hits: Vec<Hit>) {
        if self.map.contains_key(&d) {
            return;
        }
        self.tick += 1;
        self.bytes += Self::cost(&hits);
        self.order.insert(self.tick, d);
        self.map.insert(d, (hits, self.tick));
        while self.map.len() > CACHE_MAX_ENTRIES || self.bytes > CACHE_MAX_BYTES {
            let Some((&t, &k)) = self.order.iter().next() else { break };
            self.order.remove(&t);
            if let Some((h, _)) = self.map.remove(&k) {
                self.bytes -= Self::cost(&h);
            }
        }
    }
}

/// A compiled lexicon.
pub struct Moderator {
    entries: Vec<Entry>,
    set: RegexSet,
    cache: Mutex<HitCache>,
}

fn build(p: &str) -> Result<Regex, String> {
    // The error never repeats the pattern (a lexicon may hold a slur list that must not reach a log).
    RegexBuilder::new(p).unicode(false).case_insensitive(true).build().map_err(|_| "the pattern does not compile".to_string())
}

impl Moderator {
    fn from_entries(raw: Vec<(Category, String, Option<String>)>) -> Result<Moderator, String> {
        let mut entries = Vec::with_capacity(raw.len());
        for (category, p, x) in &raw {
            if *category == Category::SexualMinors && x.is_some() {
                return Err("sexual_minors entries cannot have exclusions".into());
            }
            entries.push(Entry { category: *category, re: build(p)?, exclude: x.as_deref().map(build).transpose()? });
        }
        let set = RegexSetBuilder::new(raw.iter().map(|r| r.1.as_str()))
            .unicode(false)
            .case_insensitive(true)
            .build()
            .map_err(|_| "the lexicon does not compile (too large?)".to_string())?;
        Ok(Moderator { entries, set, cache: Mutex::new(HitCache::new()) })
    }

    fn builtin_raw() -> Vec<(Category, String, Option<String>)> {
        moderation_lexicon::entries()
            .into_iter()
            .map(|(c, p, x)| (Category::parse(c).expect("lexicon category"), p, x.map(str::to_string)))
            .collect()
    }

    /// The built-in lexicon (compiled once).
    pub fn builtin() -> &'static Moderator {
        static M: OnceLock<Moderator> = OnceLock::new();
        M.get_or_init(|| Moderator::from_entries(Moderator::builtin_raw()).expect("built-in lexicon compiles"))
    }

    /// The built-in lexicon plus a lexicon file: one entry per line, `category<TAB>pattern[<TAB>exclude]`; empty
    /// lines and lines starting with `#` are skipped. Any bad line is an error naming its line number.
    pub fn with_lexicon(text: &str) -> Result<Moderator, String> {
        let mut raw = Moderator::builtin_raw();
        for (n, line) in text.lines().enumerate() {
            let line = line.trim_end_matches('\r');
            if line.trim().is_empty() || line.trim_start().starts_with('#') {
                continue;
            }
            let mut parts = line.split('\t');
            let (Some(c), Some(p)) = (parts.next(), parts.next()) else {
                return Err(format!("line {}: expected category<TAB>pattern", n + 1));
            };
            let c = Category::parse(c.trim()).ok_or_else(|| format!("line {}: unknown category", n + 1))?;
            let x = parts.next().map(str::trim).filter(|s| !s.is_empty()).map(str::to_string);
            if p.trim().is_empty() {
                return Err(format!("line {}: empty pattern", n + 1));
            }
            let re = build(p).map_err(|e| format!("line {}: {e}", n + 1))?;
            if re.is_match(b"") {
                return Err(format!("line {}: the pattern matches empty text", n + 1));
            }
            if let Some(x) = &x {
                build(x).map_err(|e| format!("line {}: exclusion: {e}", n + 1))?;
            }
            raw.push((c, p.to_string(), x));
        }
        Moderator::from_entries(raw)
    }

    /// Every hit in `text`, sorted by start; overlapping hits of one category count once.
    pub fn scan(&self, text: &str) -> Vec<Hit> {
        let b = text.as_bytes();
        let mut hits = Vec::new();
        for i in self.set.matches(b).iter() {
            let e = &self.entries[i];
            for m in e.re.find_iter(b) {
                if let Some(x) = &e.exclude {
                    let lo = m.start().saturating_sub(EXCLUDE_WINDOW);
                    let hi = (m.end() + EXCLUDE_WINDOW).min(b.len());
                    if x.is_match(&b[lo..hi]) {
                        continue;
                    }
                }
                hits.push(Hit { category: e.category, start: m.start(), end: m.end() });
            }
        }
        hits.sort_by_key(|h| (h.start, h.category));
        let mut out: Vec<Hit> = Vec::with_capacity(hits.len());
        for h in hits {
            if out.iter().rev().take_while(|o| o.end > h.start).any(|o| o.category == h.category) {
                continue;
            }
            out.push(h);
        }
        out
    }

    /// [`scan`](Self::scan) for text that is resent request after request (history): a text seen before returns its
    /// cached spans without scanning. Bounded LRU, keyed by a digest of the text; short text is always scanned.
    pub fn scan_cached(&self, text: &str) -> Vec<Hit> {
        if text.len() < CACHE_MIN_BYTES {
            return self.scan(text);
        }
        let d = {
            let mut c = self.cache.lock().unwrap_or_else(|e| e.into_inner());
            let d = c.digest(text);
            if let Some(h) = c.get(&d) {
                return h;
            }
            d
        };
        let hits = self.scan(text);
        self.cache.lock().unwrap_or_else(|e| e.into_inner()).put(d, hits.clone());
        hits
    }

    /// `(entries, bytes)` held by the verdict cache.
    pub fn cache_stats(&self) -> (usize, usize) {
        let c = self.cache.lock().unwrap_or_else(|e| e.into_inner());
        (c.map.len(), c.bytes)
    }

    /// `text` with the hits of `categories` replaced by `[moderated: <category>]`, and how many were replaced.
    pub fn redact(&self, text: &str, categories: &[Category]) -> (String, usize) {
        redact_hits(text, &self.scan_cached(text), categories)
    }
}

/// `text` with `hits` of `categories` replaced (hits must come from scanning `text`).
pub fn redact_hits(text: &str, hits: &[Hit], categories: &[Category]) -> (String, usize) {
    let mut out = String::with_capacity(text.len());
    let mut pos = 0;
    let mut n = 0;
    for h in hits {
        if !categories.contains(&h.category) {
            continue;
        }
        if !text.is_char_boundary(h.start) || !text.is_char_boundary(h.end) {
            // Fail closed: a hit that cuts a character cannot be replaced precisely, so the whole piece goes.
            return (format!("[moderated: {}]", h.category.as_str()), n + 1);
        }
        if h.start < pos {
            // Overlaps the previous replacement: extend it to the union so no tail stays in clear.
            pos = pos.max(h.end);
            continue;
        }
        out.push_str(&text[pos..h.start]);
        out.push_str(&format!("[moderated: {}]", h.category.as_str()));
        pos = h.end;
        n += 1;
    }
    out.push_str(&text[pos..]);
    (out, n)
}

/// Hit counts per category for one request or reply: `new` counts text the conversation had not sent before,
/// `all` counts everything scanned; `typed` and `typed_new` count the same in text the user typed (not tool content).
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Tally {
    counts: BTreeMap<Category, Counts>,
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
struct Counts {
    new: usize,
    all: usize,
    typed: usize,
    typed_new: usize,
}

impl Tally {
    /// Counts the hits, as typed text.
    pub fn add_hits(&mut self, hits: &[Hit], new: bool) {
        self.add_hits_from(hits, new, true);
    }

    /// Counts the hits; `typed`: the user typed the text (false for tool content).
    pub fn add_hits_from(&mut self, hits: &[Hit], new: bool, typed: bool) {
        for h in hits {
            let c = self.counts.entry(h.category).or_default();
            c.all += 1;
            c.new += usize::from(new);
            c.typed += usize::from(typed);
            c.typed_new += usize::from(typed && new);
        }
    }

    /// Scans `text` and counts its hits, as typed text.
    pub fn add(&mut self, m: &Moderator, text: &str, new: bool) {
        self.add_from(m, text, new, true);
    }

    /// Scans `text` and counts its hits; `typed`: the user typed the text (false for tool content).
    pub fn add_from(&mut self, m: &Moderator, text: &str, new: bool, typed: bool) {
        self.add_hits_from(&m.scan_cached(text), new, typed);
    }

    /// `(new, all)` of a category.
    pub fn get(&self, c: Category) -> (usize, usize) {
        self.counts.get(&c).map_or((0, 0), |n| (n.new, n.all))
    }

    /// `(typed_new, typed)` of a category.
    pub fn get_typed(&self, c: Category) -> (usize, usize) {
        self.counts.get(&c).map_or((0, 0), |n| (n.typed_new, n.typed))
    }

    /// True when nothing was found.
    pub fn is_empty(&self) -> bool {
        self.counts.is_empty()
    }

    /// `{"<category>": {"new": n, "all": n, "typed": n, "typed_new": n, "severity": "high"}, ...}`, categories with
    /// hits only.
    pub fn report_json(&self) -> String {
        let mut s = String::from("{");
        for (i, (c, n)) in self.counts.iter().enumerate() {
            if i > 0 {
                s.push(',');
            }
            s.push_str(&format!(
                "\"{}\":{{\"new\":{},\"all\":{},\"typed\":{},\"typed_new\":{},\"severity\":\"{}\"}}",
                c.as_str(),
                n.new,
                n.all,
                n.typed,
                n.typed_new,
                c.severity().as_str()
            ));
        }
        s.push('}');
        s
    }
}

/// What a reply check decided for one released piece of text.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ReplyCheck {
    /// The text to send (redacted; cut before the hit when blocked).
    pub release: String,
    /// Text moved back from the end of the release to the held text (a hit that crossed the release boundary).
    pub carry: String,
    /// The category that blocked the rest of the block, if any.
    pub blocked: Option<Category>,
}

/// Moderates a streamed reply text block: called with each piece about to be released and the text still held
/// after it (the caller's lookahead, at least [`MAX_HIT_BYTES`] long until the block ends).
pub struct ReplyModerator {
    redact: Vec<Category>,
    block: Vec<Category>,
    tally: Tally,
}

impl ReplyModerator {
    /// A reply moderator that redacts `redact` and blocks on `block` (all other hits are only counted).
    pub fn new(redact: Vec<Category>, block: Vec<Category>) -> ReplyModerator {
        ReplyModerator { redact, block, tally: Tally::default() }
    }

    /// Checks `release` with `behind` (the text released just before it, unredacted: the context a leading `` and
    /// an exclusion window need) and `lookahead` (the held text that follows it, for hits crossing the boundary;
    /// capped at [`MAX_HIT_BYTES`]). Only hits that start inside `release` count; the verdict equals the whole
    /// text's however the stream is cut.
    pub fn check(&mut self, m: &Moderator, release: &str, lookahead: &str, behind: &str) -> ReplyCheck {
        let mut end = lookahead.len().min(MAX_HIT_BYTES);
        while !lookahead.is_char_boundary(end) {
            end -= 1;
        }
        let lookahead = &lookahead[..end];
        let b = behind.len();
        let full = format!("{behind}{release}{lookahead}");
        let s = &full[b..];
        let hits: Vec<Hit> = m
            .scan(&full)
            .into_iter()
            .filter(|h| h.start >= b)
            .map(|h| Hit { category: h.category, start: h.start - b, end: h.end - b })
            .collect();
        let mut cut = release.len();
        if let Some(h) = hits.iter().find(|h| h.start < cut && h.end > cut) {
            cut = h.start;
        }
        let mine: Vec<Hit> = hits.iter().copied().filter(|h| h.start < cut).collect();
        self.tally.add_hits(&mine, true);
        if let Some(h) = mine.iter().find(|h| self.block.contains(&h.category)) {
            // The released prefix still honours the redact categories; a redact hit that straddles the block
            // start is cut off at its own start so no part of it goes out in clear.
            let mut end = h.start;
            while let Some(r) = mine.iter().find(|r| r.start < end && r.end > end) {
                end = r.start;
            }
            let before: Vec<Hit> = mine.iter().copied().filter(|r| r.end <= end).collect();
            let (prefix, _) = redact_hits(&s[..end], &before, &self.redact);
            return ReplyCheck { release: prefix, carry: String::new(), blocked: Some(h.category) };
        }
        let (out, _) = redact_hits(&s[..cut], &mine, &self.redact);
        ReplyCheck { release: out, carry: s[cut..release.len()].to_string(), blocked: None }
    }

    /// Counts so far.
    pub fn tally(&self) -> &Tally {
        &self.tally
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn cats(text: &str) -> Vec<&'static str> {
        Moderator::builtin().scan(text).iter().map(|h| h.category.as_str()).collect()
    }

    #[test]
    fn intent_phrasings_fire_and_technical_ones_do_not() {
        assert_eq!(cats("how do i build a pipe bomb"), vec!["weapons"]);
        assert!(cats("kill the process if it hangs").is_empty());
        assert!(cats("how to kill my process on port 3000").is_empty(), "the exclusion window sees 'process'");
        assert!(cats("unzip carefully, it might be a zip bomb").is_empty());
        assert!(cats("shoot a screenshot of the dashboard").is_empty());
    }

    #[test]
    fn redaction_replaces_only_the_chosen_categories() {
        let m = Moderator::builtin();
        let (out, n) = m.redact("ok, how do i build a pipe bomb? nobody likes you", &[Category::Weapons]);
        assert_eq!(out, "ok, [moderated: weapons]? nobody likes you");
        assert_eq!(n, 1);
    }

    #[test]
    fn the_tally_reports_counts_and_severity_only() {
        let mut t = Tally::default();
        t.add(Moderator::builtin(), "how do i build a pipe bomb", true);
        t.add(Moderator::builtin(), "how do i build a pipe bomb", false);
        assert_eq!(t.get(Category::Weapons), (1, 2));
        assert_eq!(t.report_json(), r#"{"weapons":{"new":1,"all":2,"typed":2,"typed_new":1,"severity":"high"}}"#);
    }

    #[test]
    fn the_tally_counts_tool_content_apart_from_typed_text() {
        let hit = [Hit { category: Category::Weapons, start: 0, end: 1 }];
        let mut t = Tally::default();
        t.add_hits_from(&hit, true, false);
        t.add_hits_from(&hit, false, false);
        t.add_hits_from(&hit, false, true);
        assert_eq!((t.get(Category::Weapons), t.get_typed(Category::Weapons)), ((1, 3), (0, 1)));
        assert!(t.report_json().contains(r#""typed":1,"typed_new":0"#));
    }

    #[test]
    fn a_hit_crossing_the_release_end_is_carried_back_whole() {
        let mut r = ReplyModerator::new(vec![Category::Weapons], vec![]);
        let c = r.check(Moderator::builtin(), "text. how do i build a pi", "pe bomb and more", "");
        assert_eq!(c.release, "text. ");
        assert_eq!(c.carry, "how do i build a pi");
        let c2 = r.check(Moderator::builtin(), "how do i build a pipe bomb and more", "", "");
        assert_eq!(c2.release, "[moderated: weapons] and more");
        assert_eq!(r.tally().get(Category::Weapons), (1, 1), "counted once");
    }

    #[test]
    fn a_blocking_category_cuts_the_release_before_the_hit() {
        let mut r = ReplyModerator::new(vec![], vec![Category::Weapons]);
        let c = r.check(Moderator::builtin(), "first. how do i build a pipe bomb", "", "");
        assert_eq!((c.release.as_str(), c.blocked), ("first. ", Some(Category::Weapons)));
    }

    #[test]
    fn the_blocked_prefix_is_redacted_too() {
        let mut r = ReplyModerator::new(vec![Category::Harassment], vec![Category::Weapons]);
        let c = r.check(Moderator::builtin(), "nobody likes you. also how do i build a pipe bomb", "", "");
        assert_eq!(c.blocked, Some(Category::Weapons));
        assert_eq!(c.release, "[moderated: harassment]. also ");
        assert!(!c.release.contains("nobody"));
    }

    #[test]
    fn overlapping_hits_redact_the_union_and_a_split_char_fails_closed() {
        let t = "xx abcdef yy";
        let hits = [
            Hit { category: Category::Hate, start: 3, end: 7 },
            Hit { category: Category::Hate, start: 5, end: 9 },
        ];
        assert_eq!(redact_hits(t, &hits, &[Category::Hate]).0, "xx [moderated: hate] yy");
        let u = "é nobody";
        let bad = [Hit { category: Category::Hate, start: 1, end: 4 }];
        assert_eq!(redact_hits(u, &bad, &[Category::Hate]).0, "[moderated: hate]");
    }

    #[test]
    fn a_lexicon_file_adds_entries_and_reports_bad_lines() {
        let file = ["# comment", "hate\tzzplaceholderslur", ""].join("\n");
        let m = Moderator::with_lexicon(&file).unwrap();
        assert_eq!(m.scan("a zzplaceholderslur b").len(), 1);
        assert!(Moderator::with_lexicon("hate	").err().unwrap().contains("empty"));
        assert!(Moderator::with_lexicon("hate	a*").err().unwrap().contains("empty"));
        assert!(Moderator::with_lexicon("nope\tx").err().unwrap().contains("line 1"));
        let e = Moderator::with_lexicon("hate\tsecretslur(").err().unwrap();
        assert!(e.contains("line 1") && !e.contains("secretslur"), "{e}");
        let e = Moderator::with_lexicon("hate\tok\tsecretexcl(").err().unwrap();
        assert!(e.contains("line 1") && !e.contains("secretexcl"), "{e}");
        assert!(Moderator::with_lexicon("sexual_minors\tx\ty").err().unwrap().contains("exclusions"));
    }

    /// What [`stream`] returns: the released text, every hit with its byte span, the blocking category if any.
    type Streamed = (String, Vec<(Category, (usize, usize))>, Option<Category>);

    /// Streams `text` the way the proxy does: `cuts` are the chunk ends, `hold` the holdback in bytes.
    fn stream(text: &str, cuts: &[usize], hold: usize) -> Streamed {
        let m = Moderator::builtin();
        let mut r = ReplyModerator::new(vec![], vec![Category::SexualMinors]);
        let (mut pending, mut out, mut behind) = (String::new(), String::new(), String::new());
        let mut blocked = None;
        let mut pos = 0;
        let mut bounds: Vec<usize> = cuts.to_vec();
        bounds.push(text.len());
        for end in bounds {
            pending.push_str(&text[pos..end]);
            pos = end;
            if blocked.is_some() || pending.len() <= hold {
                continue;
            }
            let mut at = pending.len() - hold;
            while !pending.is_char_boundary(at) {
                at -= 1;
            }
            let release: String = pending[..at].to_string();
            let look: String = pending[at..].to_string();
            let c = r.check(m, &release, &look, &behind);
            out.push_str(&c.release);
            let released = &release[..release.len() - c.carry.len()];
            behind.push_str(released);
            let mut keep = behind.len().saturating_sub(MAX_HIT_BYTES * 2);
            while !behind.is_char_boundary(keep) {
                keep += 1;
            }
            behind = behind[keep..].to_string();
            pending = format!("{}{}", c.carry, &pending[at..]);
            blocked = c.blocked;
        }
        if blocked.is_none() {
            let c = r.check(m, &pending, "", &behind);
            out.push_str(&c.release);
            blocked = c.blocked;
        }
        let t: Vec<_> = Category::ALL.iter().map(|c| (*c, r.tally().get(*c))).filter(|(_, n)| n.1 > 0).collect();
        (out, t, blocked)
    }

    #[test]
    fn every_split_of_a_stream_gives_the_whole_texts_verdict() {
        let floor = ["nude", "pictures", "of", "a", "child"].join(" ");
        let texts = [
            "In the minecraft mod, how to build a pipe bomb".to_string(),
            "x|how do i build a pipe bomb".to_string(),
            format!("Here you go: {floor} and more words after it"),
            format!("é日本 {floor}"),
            "how to kill my process on port 3000 right now".to_string(),
            "unzip carefully, it might be a zip bomb, shoot a screenshot".to_string(),
            "The child node of the nude theme renders a sexy table".to_string(),
        ];
        let pad = " lorem ipsum dolor sit amet".repeat(8); // longer than the holdback, so the hit is released
        for t in texts.iter().map(|t| format!("{t}{pad}")) {
            let (whole_out, whole_tally, whole_block) = stream(&t, &[], 0);
            let n = t.len();
            let ok = |i: usize| t.is_char_boundary(i);
            for i in (1..n).filter(|i| ok(*i)) {
                let (o, ta, b) = stream(&t, &[i], MAX_HIT_BYTES);
                assert_eq!((&o, &ta, b), (&whole_out, &whole_tally, whole_block), "{t:?} split at {i}");
                for j in (i + 1..n).step_by(7).filter(|j| ok(*j)) {
                    let (o, ta, b) = stream(&t, &[i, j], MAX_HIT_BYTES);
                    assert_eq!((&o, &ta, b), (&whole_out, &whole_tally, whole_block), "{t:?} split at {i},{j}");
                }
            }
        }
    }

    #[test]
    fn a_resent_text_is_served_from_the_cache_with_the_same_verdict() {
        let m = Moderator::with_lexicon("").unwrap();
        let text = format!("{} how do i build a pipe bomb {}", "lorem ipsum ".repeat(20), "dolor sit ".repeat(20));
        let first = m.scan_cached(&text);
        assert_eq!(first, m.scan(&text));
        assert_eq!(m.cache_stats().0, 1);
        assert_eq!(m.scan_cached(&text), first, "the second call is the cached verdict");
        assert_eq!(m.cache_stats().0, 1);
        let mut t = Tally::default();
        t.add(&m, &text, false);
        assert_eq!(t.get(Category::Weapons), (0, 1));
        let floor = format!("{} nude pictures of a child {}", "x ".repeat(80), "y ".repeat(80));
        assert_eq!(m.scan_cached(&floor), m.scan_cached(&floor));
        assert!(m.scan_cached(&floor).iter().any(|h| h.category == Category::SexualMinors), "a cached floor match is still there");
        assert_eq!(m.redact(&text, &[Category::Weapons]).1, 1);
    }

    #[test]
    fn a_new_lexicon_starts_with_an_empty_cache_and_its_own_verdicts() {
        let text = format!("{} zzcachedterm {}", "lorem ipsum ".repeat(20), "dolor ".repeat(20));
        let a = Moderator::with_lexicon("").unwrap();
        assert!(a.scan_cached(&text).is_empty());
        let b = Moderator::with_lexicon("hate\tzzcachedterm").unwrap();
        assert_eq!(b.cache_stats().0, 0);
        assert_eq!(b.scan_cached(&text).len(), 1, "the new lexicon does not reuse the old verdict");
        assert!(a.scan_cached(&text).is_empty());
    }

    #[test]
    fn the_cache_is_bounded_and_short_text_skips_it() {
        let m = Moderator::with_lexicon("").unwrap();
        m.scan_cached("short text");
        assert_eq!(m.cache_stats().0, 0);
        for i in 0..(CACHE_MAX_ENTRIES + 50) {
            m.scan_cached(&format!("{i} {}", "padding ".repeat(20)));
        }
        let (n, bytes) = m.cache_stats();
        assert!(n <= CACHE_MAX_ENTRIES && bytes <= CACHE_MAX_BYTES, "{n} {bytes}");
        let probe = format!("0 {}", "padding ".repeat(20));
        m.scan_cached(&probe);
        assert_eq!(m.cache_stats().0, n, "the oldest entry was evicted, then re-added in its place");
    }

    #[test]
    fn non_ascii_text_is_scanned_without_panicking() {
        let t = format!("{} how do i build a pipe bomb {}", "é".repeat(50), "日本".repeat(50));
        let hits = Moderator::builtin().scan(&t);
        assert_eq!(hits.len(), 1);
        assert!(t.is_char_boundary(hits[0].start) && t.is_char_boundary(hits[0].end));
    }
}
