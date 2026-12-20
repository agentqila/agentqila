//! Exact rule revisions. Hosts encrypt canonical content before persistence.
use crate::rule::Rule;

/// Canonical effective rule JSON. Parsing into Rule resolves defaults first.
pub fn canonical(rule: &Rule) -> String {
    let mut rule = rule.clone();
    rule.builtin = rule.id.starts_with("builtin.");
    serde_json::to_value(rule).expect("rule is serializable").to_string()
}

/// Installation-keyed, domain-separated revision reference; never an unkeyed content hash.
pub fn digest(secret: &[u8; 32], rule: &Rule) -> String {
    let key = blake3::derive_key("cc rule revision v1/install-global", secret);
    blake3::keyed_hash(&key, canonical(rule).as_bytes()).to_hex().to_string()
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn revision_binds_policy_and_key_without_retaining_plaintext() {
        let first = crate::moderation::default_rules().into_iter().next().unwrap();
        let mut second = first.clone();
        second.name = "changed private label".into();
        assert_ne!(digest(&[1; 32], &first), digest(&[1; 32], &second));
        assert_ne!(digest(&[1; 32], &first), digest(&[2; 32], &first));
        assert_eq!(digest(&[1; 32], &first).len(), 64);
        let restored: Rule = serde_json::from_str(&canonical(&first)).unwrap();
        assert_eq!(digest(&[1; 32], &first), digest(&[1; 32], &restored));
    }
}
