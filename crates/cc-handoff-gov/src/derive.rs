//! Derived copies (invariant I7): a compressed copy, a summary or a merge inherits every restriction of every
//! parent, lists every ancestor in `parent_ids`, and keeps the packages its parents arrived through, so a copy is
//! governed exactly like its sources — including the blocked-set check on its ancestors (I8).
use crate::package::{Form, Item, MAX_PACKAGE_BYTES};
use cc_compiler::{CompileError, ContextCompiler};
use cc_types::{CompilerConfig, OptLevel};

/// Why a copy could not be made.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum DeriveError {
    /// No parents given.
    NoParents,
    /// Not one of O0, O1, O2, O3, Os.
    UnknownLevel,
    /// The compiler refused: `content_blocked`, `budget_exceeded`, `constraint_violation` or `invalid_request`.
    Compile(&'static str),
    /// The content is larger than `MAX_PACKAGE_BYTES`; no package could carry it.
    TooLarge,
}

impl DeriveError {
    /// Stable code.
    pub fn code(&self) -> &'static str {
        match self {
            DeriveError::NoParents => "no_parents",
            DeriveError::UnknownLevel => "unknown_level",
            DeriveError::Compile(c) => c,
            DeriveError::TooLarge => "too_large",
        }
    }
}

fn push_unique(out: &mut Vec<String>, v: &str) {
    if !out.iter().any(|x| x == v) {
        out.push(v.to_string());
    }
}

/// A new item `id` with `content`, made from `parents` by `transformation`. `source_type` and `source_name` are
/// taken from the first parent. Content over `MAX_PACKAGE_BYTES` is `TooLarge`. The content is not re-scanned here:
/// the governor scans every item at import.
/// Restrictions are the merge of all
/// parents' (labels union, permissions only where all grant them); there is no way to pass fewer.
pub fn derive_item(id: &str, parents: &[&Item], content: String, transformation: &str) -> Result<Item, DeriveError> {
    let first = parents.first().ok_or(DeriveError::NoParents)?;
    if content.len() > MAX_PACKAGE_BYTES {
        return Err(DeriveError::TooLarge);
    }
    let restrictions = parents.iter().skip(1).fold(first.restrictions.clone(), |acc, p| acc.merge(&p.restrictions));
    let mut parent_ids = Vec::new();
    let mut received_via = Vec::new();
    for p in parents {
        push_unique(&mut parent_ids, &p.id);
        for a in &p.parent_ids {
            push_unique(&mut parent_ids, a);
        }
        for r in &p.received_via {
            push_unique(&mut received_via, r);
        }
    }
    let mut transformations = if parents.len() == 1 { first.transformations.clone() } else { Vec::new() };
    transformations.push(transformation.to_string());
    Ok(Item {
        id: id.to_string(),
        source_type: first.source_type.clone(),
        source_name: first.source_name.clone(),
        form: Form::Derived,
        content,
        restrictions,
        parent_ids,
        transformations,
        received_via,
    })
}

/// Compress `item` with the AgentQila at `level`; the copy is `<id>~<level>` and inherits everything.
/// Content over `MAX_PACKAGE_BYTES` is `TooLarge` before the compiler sees it. The compressed text is not re-scanned
/// here: the governor scans every item at import.
pub fn compress_item(item: &Item, level: &str) -> Result<Item, DeriveError> {
    let opt = match level {
        "O0" => OptLevel::O0,
        "O1" => OptLevel::O1,
        "O2" => OptLevel::O2,
        "O3" => OptLevel::O3,
        "Os" => OptLevel::Os,
        _ => return Err(DeriveError::UnknownLevel),
    };
    if item.content.len() > MAX_PACKAGE_BYTES {
        return Err(DeriveError::TooLarge);
    }
    let compiler = ContextCompiler::new(CompilerConfig { level: opt, ..CompilerConfig::default() }, 1_000_000);
    let out = compiler.compile(&item.content).map_err(|e| {
        DeriveError::Compile(match e {
            CompileError::ContentBlocked(_) => "content_blocked",
            CompileError::BudgetExceeded(_) => "budget_exceeded",
            CompileError::ConstraintViolation(_) => "constraint_violation",
            CompileError::InvalidRequest(_) => "invalid_request",
        })
    })?;
    derive_item(&format!("{}~{level}", item.id), &[item], out.output.to_text(), &format!("compress:{level}"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::package::Restrictions;

    fn item(id: &str, labels: &[&str], export: bool) -> Item {
        Item {
            id: id.into(),
            source_type: "doc".into(),
            source_name: "report".into(),
            form: Form::Original,
            content: "Revenue rose. Revenue rose. Costs fell.\n\n\n".into(),
            restrictions: Restrictions { labels: labels.iter().map(|s| s.to_string()).collect(), original_content: true, export },
            parent_ids: vec!["root".into()],
            transformations: vec!["compile:O1".into()],
            received_via: vec!["p0".into()],
        }
    }

    #[test]
    fn a_compressed_copy_inherits_restrictions_and_lineage() {
        let parent = item("f1", &["finance"], false);
        let c = compress_item(&parent, "O2").unwrap();
        assert_eq!(c.id, "f1~O2");
        assert_eq!(c.form, Form::Derived);
        assert_eq!(c.restrictions, parent.restrictions);
        assert_eq!(c.parent_ids, vec!["f1".to_string(), "root".to_string()]);
        assert_eq!(c.received_via, vec!["p0".to_string()]);
        assert_eq!(c.transformations, vec!["compile:O1".to_string(), "compress:O2".to_string()]);
        let cc = compress_item(&c, "O1").unwrap();
        assert_eq!(cc.parent_ids, vec!["f1~O2".to_string(), "f1".to_string(), "root".to_string()]);
        assert!(cc.restrictions.labels.contains("finance"));
    }

    #[test]
    fn a_merge_takes_every_parents_restrictions() {
        let a = item("a", &["finance"], true);
        let b = item("b", &["restricted"], false);
        let m = derive_item("sum", &[&a, &b], "summary".into(), "summarize").unwrap();
        assert_eq!(m.restrictions.labels.len(), 2);
        assert!(!m.restrictions.export);
        assert_eq!(m.transformations, vec!["summarize".to_string()]);
        assert_eq!(derive_item("x", &[], String::new(), "t").unwrap_err(), DeriveError::NoParents);
        assert_eq!(compress_item(&a, "O9").unwrap_err().code(), "unknown_level");
    }

    #[test]
    fn hostile_content_is_refused_or_compressed_without_panicking() {
        let mut big = item("big", &[], true);
        big.content = " ".repeat(MAX_PACKAGE_BYTES + 1);
        assert_eq!(compress_item(&big, "O1").unwrap_err(), DeriveError::TooLarge);
        assert_eq!(derive_item("d", &[&big], big.content.clone(), "t").unwrap_err().code(), "too_large");
        let mut nested = item("n", &[], true);
        nested.content = "[".repeat(10_000);
        let _ = compress_item(&nested, "O2");
        nested.content = format!("{}{}", "[".repeat(10_000), "]".repeat(10_000));
        let _ = compress_item(&nested, "O3");
        let mut empty = item("e", &[], true);
        empty.content = String::new();
        let _ = compress_item(&empty, "O1");
        assert_eq!(compress_item(&empty, "o1").unwrap_err(), DeriveError::UnknownLevel);
        assert_eq!(compress_item(&empty, "").unwrap_err(), DeriveError::UnknownLevel);
    }

    #[test]
    fn a_merge_lists_every_parent_and_ancestor_and_changes_the_content() {
        let mut a = item("a", &["finance"], true);
        a.parent_ids = vec!["root-a".into()];
        let mut b = item("b", &["restricted"], true);
        b.parent_ids = vec!["root-b".into()];
        let m = derive_item("sum", &[&a, &b], "short summary".into(), "summarize").unwrap();
        for id in ["a", "root-a", "b", "root-b"] {
            assert!(m.parent_ids.iter().any(|p| p == id), "{id}");
        }
        assert_eq!(m.source_type, a.source_type);
        let digest = |s: &str| blake3::hash(s.as_bytes());
        assert_ne!(digest(&m.content), digest(&a.content));
        assert_ne!(digest(&m.content), digest(&b.content));
    }
}
