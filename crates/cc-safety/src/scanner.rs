//! Safety scanner: scan content for PII, secrets, and hot list matches.

use crate::hotlist::HotList;
use crate::moderation::{Moderator, Severity};
use crate::patterns::{built_in_pii_patterns, built_in_secret_patterns, luhn_check};
use crate::types::*;
use regex::Regex;

/// Content safety scanner with PII detection, secret detection, and hot list enforcement.
pub struct SafetyScanner {
    pii_patterns: Vec<(String, Regex)>,
    secret_patterns: Vec<(String, Regex)>,
    block_rules: Vec<(String, BlockRule)>,
    flag_rules: Vec<(String, FlagRule)>,
    max_workers: usize,
}

enum BlockRule {
    Pattern(Regex),
    Keywords(Vec<String>),
}

enum FlagRule {
    Pattern(Regex),
    Keywords(Vec<String>),
}

/// Which matches `SafetyScanner::redact` replaces.
#[derive(Clone, Copy, PartialEq, Eq)]
enum RedactMode {
    /// PII and secrets.
    All,
    /// PII only; secrets stay verbatim for the guardrail.
    PiiOnly,
    /// Secrets only; PII stays verbatim (the storage gate tokenizes it next).
    SecretsOnly,
}

impl SafetyScanner {
    /// Create a scanner with built-in PII and secret patterns only.
    pub fn new() -> Self {
        Self {
            pii_patterns: built_in_pii_patterns(),
            secret_patterns: built_in_secret_patterns(),
            block_rules: Vec::new(),
            flag_rules: Vec::new(),
            max_workers: 3,
        }
    }

    /// Bound scan workers for large inputs. Use one for serial scanning or when
    /// the caller already parallelizes requests. Values below one become one.
    pub fn with_max_workers(mut self, workers: usize) -> Self {
        self.max_workers = workers.max(1);
        self
    }

    /// Create a scanner with built-in patterns plus a hot list.
    pub fn with_hotlist(hotlist: HotList) -> Result<Self, SafetyError> {
        let mut scanner = Self::new();

        // Add custom PII patterns
        for entry in &hotlist.pii {
            let re = Regex::new(&entry.pattern).map_err(|e| SafetyError::InvalidPattern {
                name: entry.name.clone(),
                pattern: entry.pattern.clone(),
                error: e.to_string(),
            })?;
            scanner.pii_patterns.push((entry.name.clone(), re));
        }

        // Add custom secret patterns
        for entry in &hotlist.secrets {
            let re = Regex::new(&entry.pattern).map_err(|e| SafetyError::InvalidPattern {
                name: entry.name.clone(),
                pattern: entry.pattern.clone(),
                error: e.to_string(),
            })?;
            scanner.secret_patterns.push((entry.name.clone(), re));
        }

        // Add block rules
        for entry in &hotlist.block {
            let rule = if let Some(ref pat) = entry.pattern {
                BlockRule::Pattern(Regex::new(pat).map_err(|e| SafetyError::InvalidPattern {
                    name: entry.name.clone(),
                    pattern: pat.clone(),
                    error: e.to_string(),
                })?)
            } else {
                BlockRule::Keywords(entry.keywords.clone())
            };
            scanner.block_rules.push((entry.name.clone(), rule));
        }

        // Add flag rules
        for entry in &hotlist.flag {
            let rule = if let Some(ref pat) = entry.pattern {
                FlagRule::Pattern(Regex::new(pat).map_err(|e| SafetyError::InvalidPattern {
                    name: entry.name.clone(),
                    pattern: pat.clone(),
                    error: e.to_string(),
                })?)
            } else {
                FlagRule::Keywords(entry.keywords.clone())
            };
            scanner.flag_rules.push((entry.name.clone(), rule));
        }

        Ok(scanner)
    }

    /// Scan content for PII, secrets, hot list matches and content moderation.
    pub fn scan(&self, content: &str) -> ScanResult {
        self.scan_inner(content, true)
    }

    /// [`SafetyScanner::scan`] without the content moderation pass (`moderation` stays empty, `safety_score` 1.0):
    /// for callers that only need PII and secrets, such as tokenization.
    pub fn scan_pii_and_secrets(&self, content: &str) -> ScanResult {
        self.scan_inner(content, false)
    }

    fn scan_inner(&self, content: &str, moderate: bool) -> ScanResult {
        let mut result = ScanResult::default();

        // Check block rules first (fail fast)
        for (name, rule) in &self.block_rules {
            match rule {
                BlockRule::Pattern(re) => {
                    if let Some(m) = re.find(content) {
                        result.blocked = Some(BlockMatch {
                            name: name.clone(),
                            matched: m.as_str().to_string(),
                        });
                        return result;
                    }
                }
                BlockRule::Keywords(kws) => {
                    let lower = content.to_lowercase();
                    for kw in kws {
                        if lower.contains(&kw.to_lowercase()) {
                            result.blocked = Some(BlockMatch {
                                name: name.clone(),
                                matched: kw.clone(),
                            });
                            return result;
                        }
                    }
                }
            }
        }

        // Check flag rules
        for (name, rule) in &self.flag_rules {
            match rule {
                FlagRule::Pattern(re) => {
                    if let Some(m) = re.find(content) {
                        result.flags.push(FlagMatch {
                            name: name.clone(),
                            matched: m.as_str().to_string(),
                        });
                    }
                }
                FlagRule::Keywords(kws) => {
                    let lower = content.to_lowercase();
                    for kw in kws {
                        if lower.contains(&kw.to_lowercase()) {
                            result.flags.push(FlagMatch {
                                name: name.clone(),
                                matched: kw.clone(),
                            });
                        }
                    }
                }
            }
        }

        // Large documents benefit from independent pattern scans. Keep a bounded
        // worker count and collect in pattern order, preserving exact match offsets.
        let workers =
            std::thread::available_parallelism().map_or(1, |n| n.get().min(self.max_workers));
        let scan_patterns = |patterns: &[(String, Regex)]| {
            let mut matches = Vec::new();
            for (pii_type, re) in patterns {
                for m in re.find_iter(content) {
                    matches.push(PIIMatch {
                        pii_type: pii_type.clone(),
                        matched: m.as_str().to_string(),
                        start: m.start(),
                        end: m.end(),
                    });
                }
            }
            matches
        };
        result.pii = if content.len() >= 262_144 && workers > 1 {
            std::thread::scope(|scope| {
                let size = self.pii_patterns.len().div_ceil(workers).max(1);
                let handles: Vec<_> = self
                    .pii_patterns
                    .chunks(size)
                    .map(|patterns| scope.spawn(move || scan_patterns(patterns)))
                    .collect();
                handles
                    .into_iter()
                    .flat_map(|h| h.join().expect("PII scanner worker panicked"))
                    .collect()
            })
        } else {
            scan_patterns(&self.pii_patterns)
        };

        // Post-filter: validate credit card matches with Luhn algorithm. SSN-shaped values are kept whatever their
        // area/group/serial (`ssn_check` is not applied): ITINs (9xx) and test or unissued ranges are still tax-id
        // shaped, and a storage gate that let them through stored them in clear (leakage harness, slice 2).
        result.pii.retain(|m| m.pii_type != "credit_card" || luhn_check(&m.matched));

        // Scan secrets. Patterns can overlap (an Anthropic key also looks like an
        // OpenAI one); the first pattern to claim a span wins, so one key counts once.
        for (secret_type, re) in &self.secret_patterns {
            for m in re.find_iter(content) {
                if !crate::patterns::plausible_secret(secret_type, m.as_str())
                    || result.secrets.iter().any(|s| m.start() < s.end && s.start < m.end())
                {
                    continue;
                }
                result.secrets.push(SecretMatch {
                    secret_type: secret_type.clone(),
                    matched: m.as_str().to_string(),
                    start: m.start(),
                    end: m.end(),
                });
            }
        }

        if !moderate {
            return result;
        }
        // Content moderation (crate::moderation): categories and offsets only, never the matched text.
        for h in Moderator::builtin().scan(content) {
            result.moderation.push(ModerationMatch {
                category: h.category.as_str().to_string(),
                matched: String::new(),
                start: h.start,
                end: h.end,
            });
        }

        // Compute safety score: 1.0 = clean, 0.0 = very unsafe
        let mod_count = result.moderation.len();
        let has_severe = result.moderation.iter().any(|m| {
            crate::moderation::Category::parse(&m.category).is_some_and(|c| c.severity() >= Severity::High)
        });
        result.safety_score = if has_severe { 0.0 }
            else if mod_count > 5 { 0.1 }
            else if mod_count > 0 { 1.0 - (mod_count as f32 * 0.15).min(0.9) }
            else { 1.0 };

        result
    }

    /// Scan and redact PII/secrets in one pass.
    /// Returns (redacted_content, scan_result).
    /// Placeholder counters reset per call.
    pub fn scan_and_redact(&self, content: &str) -> (String, ScanResult) {
        self.redact(content, RedactMode::All)
    }

    /// Scan and redact PII only; secrets are left in place, verbatim, for the
    /// guardrail to block or warn on. A PII match overlapping a secret is left
    /// with it (the merged span counts as the secret).
    pub fn scan_and_redact_pii(&self, content: &str) -> (String, ScanResult) {
        self.redact(content, RedactMode::PiiOnly)
    }

    /// Scan and redact secrets only (`[REDACTED_SECRET_n]`); PII is left verbatim. A PII match overlapping a
    /// secret is redacted with it (the merged span counts as the secret). Used by `storage::protect_for_storage`
    /// before PII is tokenized, so a secret never reaches the vault.
    pub fn scan_and_redact_secrets(&self, content: &str) -> (String, ScanResult) {
        self.redact(content, RedactMode::SecretsOnly)
    }

    fn redact(&self, content: &str, mode: RedactMode) -> (String, ScanResult) {
        let scan = self.scan(content);

        if scan.pii.is_empty() && scan.secrets.is_empty() {
            return (content.to_string(), scan);
        }

        // Collect raw matches: (start, end, is_secret, type_name)
        enum MatchKind {
            Pii(String),
            Secret,
        }
        let mut raw: Vec<(usize, usize, MatchKind)> = Vec::new();

        for m in &scan.pii {
            raw.push((m.start, m.end, MatchKind::Pii(m.pii_type.clone())));
        }
        for m in &scan.secrets {
            raw.push((m.start, m.end, MatchKind::Secret));
        }

        // Sort by start ascending, then by length descending (wider wins ties).
        raw.sort_by(|a, b| a.0.cmp(&b.0).then(b.1.cmp(&a.1)));

        // Remove overlapping ranges (keep the one with earlier start).
        let mut non_overlapping: Vec<(usize, usize, MatchKind)> = Vec::new();
        for rep in raw {
            if let Some(last) = non_overlapping.last_mut() {
                if rep.0 < last.1 {
                    last.1 = last.1.max(rep.1);
                    if matches!(rep.2, MatchKind::Secret) {
                        last.2 = MatchKind::Secret;
                    }
                    continue; // overlaps — skip
                }
            }
            non_overlapping.push(rep);
        }

        // Assign placeholder numbers in left-to-right order (already sorted).
        let mut pii_counters: std::collections::HashMap<String, u32> =
            std::collections::HashMap::new();
        let mut secret_counter: u32 = 0;
        let mut replacements: Vec<(usize, usize, String)> = Vec::new();
        for (start, end, kind) in non_overlapping {
            let placeholder = match kind {
                MatchKind::Pii(_) if mode == RedactMode::SecretsOnly => continue,
                MatchKind::Pii(pii_type) => {
                    let count = pii_counters.entry(pii_type.clone()).or_insert(0);
                    *count += 1;
                    format!("[{}_{}]", pii_type.to_uppercase(), count)
                }
                MatchKind::Secret if mode == RedactMode::PiiOnly => continue,
                MatchKind::Secret => {
                    secret_counter += 1;
                    format!("[REDACTED_SECRET_{}]", secret_counter)
                }
            };
            replacements.push((start, end, placeholder));
        }

        // Build once; repeated replace_range shifts the suffix for every match.
        let mut redacted = String::with_capacity(content.len());
        let mut cursor = 0;
        for (start, end, placeholder) in replacements {
            redacted.push_str(&content[cursor..start]);
            redacted.push_str(&placeholder);
            cursor = end;
        }
        redacted.push_str(&content[cursor..]);

        (redacted, scan)
    }
}

impl Default for SafetyScanner {
    fn default() -> Self {
        Self::new()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn scan_detects_email() {
        let scanner = SafetyScanner::new();
        let result = scanner.scan("Contact alice@example.com for help");
        assert_eq!(result.pii.len(), 1);
        assert_eq!(result.pii[0].pii_type, "email");
        assert_eq!(result.pii[0].matched, "alice@example.com");
    }

    #[test]
    fn scan_detects_multiple_pii() {
        let scanner = SafetyScanner::new();
        let result = scanner.scan("Email: alice@example.com, SSN: 123-45-6789");
        assert!(result.pii.len() >= 2);
    }

    #[test]
    fn scan_detects_ssn_shaped_values_outside_the_issued_ranges() {
        // ITINs (9xx), 666 and 000 areas are still tax-id shaped: a storage gate must not keep them.
        let scanner = SafetyScanner::new();
        for v in ["912-34-5678", "666-45-6789", "000-45-6789", "123-00-6789", "123-45-0000"] {
            let r = scanner.scan(&format!("SSN {v} here"));
            assert!(r.pii.iter().any(|m| m.pii_type == "ssn" && m.matched == v), "{v} not detected");
            let (red, _) = scanner.scan_and_redact_pii(&format!("SSN {v} here"));
            assert!(!red.contains(v), "{v} kept: {red}");
        }
    }

    #[test]
    fn scan_does_not_take_near_miss_shapes_for_an_ssn() {
        let scanner = SafetyScanner::new();
        for v in ["12-345-6789", "1234-56-789", "9123-45-67890", "1123-45-6789", "123-45-67890", "123456789"] {
            let r = scanner.scan(&format!("ref {v} end"));
            assert!(!r.pii.iter().any(|m| m.pii_type == "ssn"), "{v} taken for an SSN: {:?}", r.pii);
        }
    }

    #[test]
    fn scan_detects_secret() {
        let scanner = SafetyScanner::new();
        let result = scanner.scan(r#"config: password = "supersecret123""#);
        assert_eq!(result.secrets.len(), 1);
        assert_eq!(result.secrets[0].secret_type, "generic_secret");
    }

    #[test]
    fn scan_clean_content() {
        let scanner = SafetyScanner::new();
        let result = scanner.scan("def hello():\n    print('hello world')");
        assert!(result.is_clean());
    }

    #[test]
    fn redact_replaces_emails() {
        let scanner = SafetyScanner::new();
        let (redacted, result) =
            scanner.scan_and_redact("Contact alice@example.com or bob@example.com");
        assert!(redacted.contains("[EMAIL_1]"));
        assert!(redacted.contains("[EMAIL_2]"));
        assert!(!redacted.contains("alice@example.com"));
        assert_eq!(result.pii.len(), 2);
    }

    #[test]
    fn redact_replaces_secrets() {
        let scanner = SafetyScanner::new();
        let (redacted, _) = scanner.scan_and_redact(r#"token = "sk-abc123def456ghi789jkl""#);
        assert!(redacted.contains("[REDACTED_SECRET_1]"));
    }

    #[test]
    fn redact_pii_only_keeps_secrets_verbatim() {
        let scanner = SafetyScanner::new();
        let email = ["bob", "example.org"].join("@");
        let key = format!("{}{}", ["sk", "-ant-", "api03-"].concat(), "Z".repeat(30));
        let text = format!("mail {email} key {key} end");
        let (redacted, scan) = scanner.scan_and_redact_pii(&text);
        assert_eq!(scan.secrets.len(), 1);
        assert!(!redacted.contains(&email), "{redacted}");
        assert!(redacted.contains("[EMAIL_1]"));
        assert!(redacted.contains(&key));
        // The full redaction still replaces both.
        let (both, _) = scanner.scan_and_redact(&text);
        assert!(!both.contains(&key) && !both.contains(&email));
    }

    #[test]
    fn redact_numbering_resets_per_call() {
        let scanner = SafetyScanner::new();
        let (r1, _) = scanner.scan_and_redact("alice@a.com");
        let (r2, _) = scanner.scan_and_redact("bob@b.com");
        // Both should use [EMAIL_1], not [EMAIL_1] and [EMAIL_2]
        assert!(r1.contains("[EMAIL_1]"));
        assert!(r2.contains("[EMAIL_1]"));
    }

    #[test]
    fn scan_empty_content() {
        let scanner = SafetyScanner::new();
        let result = scanner.scan("");
        assert!(result.is_clean());
    }

    #[test]
    fn scanner_is_send_sync() {
        fn assert_send_sync<T: Send + Sync>() {}
        assert_send_sync::<SafetyScanner>();
    }

    #[test]
    fn profanity_alone_is_not_moderated() {
        let scanner = SafetyScanner::new();
        let result = scanner.scan("this build is a damn mess");
        assert!(result.moderation.is_empty());
        assert_eq!(result.safety_score, 1.0);
    }

    #[test]
    fn clean_content_scores_1() {
        let scanner = SafetyScanner::new();
        let result = scanner.scan("This is a normal business email about Q3 results.");
        assert!(result.moderation.is_empty());
        assert_eq!(result.safety_score, 1.0);
    }

    #[test]
    fn detects_harassment_without_keeping_the_text() {
        let scanner = SafetyScanner::new();
        let result = scanner.scan("nobody likes you, just go away");
        assert!(result.moderation.iter().any(|m| m.category == "harassment" && m.matched.is_empty()));
        assert!(result.safety_score < 1.0);
    }

    #[test]
    fn high_severity_scores_zero_and_pii_scan_skips_moderation() {
        let scanner = SafetyScanner::new();
        let text = "how do i make a pipe bomb";
        assert_eq!(scanner.scan(text).safety_score, 0.0);
        assert!(scanner.scan_pii_and_secrets(text).moderation.is_empty());
    }
}
