//! Unity Catalog grant translation (C3 R3 Databricks mirror, spec `2026-10-21-c3-r3-databricks-mirror-design.md` M5):
//! which CC grants and labels a Unity Catalog securable's owner, grants and tags give.
//!
//! Only known privileges map, and never to more than read (fail closed, D25: the mirror is never wider than
//! Databricks). Connector catalogs are read-only in CC, so `manage` has no use there. CC grants inherit down the tree,
//! and a Unity Catalog catalog is not a CC node (each schema is a namespace, each table, view, volume, function or
//! registered model an asset), so grants and labels land only on 2- and 3-part full names:
//!
//! - `BROWSE`, `MANAGE`, or owning the securable -> browse (metadata, not data) on it; held on a catalog, on each of
//!   its schemas in the request.
//! - Read lands only on leaves (3-part nodes: tables, views, volumes, functions, registered models), never on a
//!   schema node (CC would inherit it to every asset kind below). Each privilege reads only the leaf kinds it covers:
//!   `SELECT` tables and views, `READ VOLUME` volumes, `EXECUTE` functions and registered models, `ALL PRIVILEGES`
//!   all five. Held on a leaf, it reads that leaf when the kind matches; held on a schema or catalog, it reads each
//!   matching leaf under it that is in the request.
//! - Anything else (`CREATE TABLE`, `MODIFY`, `APPLY TAG`, `USE CATALOG` alone, any other spelling) -> nothing.
//!
//! Nothing ever lands on a catalog's own name (a Unity Catalog catalog is not a CC node); a catalog's tags become
//! labels on each of its schemas in the request. Every read needs, for the leaf it lands on, the same principal's
//! `USE CATALOG` on that leaf's catalog and `USE SCHEMA` on its schema or catalog (inherited there), each granted
//! as such or through `ALL PRIVILEGES` there. The parents must be in the request as securables of their own; a parent
//! that is missing (or does not translate, see below) holds nothing. A principal's grant on a node is the highest
//! from every source.
//!
//! Privileges are matched exactly, in Unity Catalog's upper-case spelling with a space (`READ VOLUME`, SQL) or an
//! underscore (`READ_VOLUME`, REST API). A principal's privileges never combine with another principal's (a member
//! does not borrow its group's `USE`): that can hide access Databricks would give, never add any. Its grants on
//! a node combine to the highest. A principal absent from `principals`, with a name longer than 255 bytes, or
//! mapped to an empty CC id or one longer than 255 bytes gets no grant and is listed as unmatched with the number of
//! grant entries and ownerships it holds.
//!
//! Only these securables translate: type `catalog` with a full name of 1 part, `schema` with 2, and `table`, `view`,
//! `volume`, `function` or `registered_model` with 3, every part non-empty and at most 255 bytes. Any other type
//! (`external_location`, `storage_credential`, `metastore`, `connection`, `share`, ...), a type whose depth does not
//! match, or a malformed name gives no grant, no label and no unmatched entry (not an error). Tags become labels: the
//! key, and `key=value` when the value is non-empty, lower-cased (ASCII); a key containing `=` gives nothing (so `a=b`
//! cannot pose as key `a` with value `b`), and a label outside `[a-z0-9_.:=-]{1,64}` is dropped.
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet, HashMap};

/// A CC privilege, weakest first (the derived `Ord` is the strength order, as in `cc_catalog::access::Privilege`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CcPrivilege {
    /// See that the node exists.
    Browse,
    /// Read the node.
    Read,
    /// Also read stored content (never produced by the translation; accepted in mirror rows).
    Content,
    /// Also change the node (never produced by the translation; accepted in mirror rows).
    Manage,
}

/// One Unity Catalog grant entry: a principal and the privileges it was granted on the securable.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct UcGrant {
    /// The Databricks principal name (user name, group name or service principal application id).
    pub principal: String,
    /// The privileges, as Unity Catalog names them.
    pub privileges: Vec<String>,
}

/// One Unity Catalog tag.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Tag {
    /// The tag key.
    pub key: String,
    /// The tag value, when it has one.
    #[serde(default)]
    pub value: Option<String>,
}

/// One Unity Catalog securable with its owner, grants and tags.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Securable {
    /// The Unity Catalog full name (`catalog[.schema[.name]]`).
    pub full_name: String,
    /// The securable type (`catalog`, `schema`, `table`, `volume`, `function`, `registered_model`, ...).
    #[serde(rename = "type")]
    pub kind: String,
    /// The owner principal, when known (empty is none).
    #[serde(default)]
    pub owner: Option<String>,
    /// The grants on the securable itself.
    #[serde(default)]
    pub grants: Vec<UcGrant>,
    /// The tags on the securable.
    #[serde(default)]
    pub tags: Vec<Tag>,
}

/// One CC grant the translation gives.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Grant {
    /// The CC principal id.
    pub principal: String,
    /// The Unity Catalog full name of the node it is on.
    pub full_name: String,
    /// The privilege.
    pub privilege: CcPrivilege,
}

/// One label a tag gives.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Label {
    /// The Unity Catalog full name of the node it is on.
    pub full_name: String,
    /// The label.
    pub label: String,
}

/// A Databricks principal with grants but no CC principal.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Unmatched {
    /// The Databricks principal name.
    pub principal: String,
    /// How many grant entries and ownerships it holds.
    pub grant_count: u64,
}

/// What the securables give: grants sorted by (full name, principal), labels by (full name, label), unmatched by
/// principal.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Translation {
    /// The CC grants, one per (full name, principal), the highest.
    pub grants: Vec<Grant>,
    /// The labels, unique.
    pub labels: Vec<Label>,
    /// The principals with no CC principal.
    pub unmatched: Vec<Unmatched>,
}

/// Why a translation was refused.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TranslateError {
    /// Two securables share a full name.
    DuplicateSecurable,
}

/// The Unity Catalog privileges the translation reads.
#[derive(Clone, Copy)]
enum Uc {
    Browse = 1,
    Select = 1 << 1,
    ReadVolume = 1 << 2,
    Execute = 1 << 3,
    UseCatalog = 1 << 4,
    UseSchema = 1 << 5,
    All = 1 << 6,
    Manage = 1 << 7,
}

fn parse_privilege(p: &str) -> Option<Uc> {
    Some(match p {
        "BROWSE" => Uc::Browse,
        "SELECT" => Uc::Select,
        "READ VOLUME" | "READ_VOLUME" => Uc::ReadVolume,
        "EXECUTE" => Uc::Execute,
        "USE CATALOG" | "USE_CATALOG" => Uc::UseCatalog,
        "USE SCHEMA" | "USE_SCHEMA" => Uc::UseSchema,
        "ALL PRIVILEGES" | "ALL_PRIVILEGES" => Uc::All,
        "MANAGE" => Uc::Manage,
        _ => return None,
    })
}

/// The longest name part, principal name or CC principal id read, in bytes.
pub const MAX_NAME_BYTES: usize = 255;

/// The number of full-name parts a securable type has, or None for a type that does not translate.
fn depth_of(kind: &str) -> Option<usize> {
    match kind {
        "catalog" => Some(1),
        "schema" => Some(2),
        "table" | "view" | "volume" | "function" | "registered_model" => Some(3),
        _ => None,
    }
}

/// The catalog and (for depth 2 and 3) the schema full name, or None when the securable does not translate: a type
/// outside [`depth_of`], a depth that does not match it, or an empty or over-long part.
fn parents<'a>(full_name: &'a str, kind: &str) -> Option<(&'a str, Option<&'a str>)> {
    let parts: Vec<&str> = full_name.split('.').collect();
    if Some(parts.len()) != depth_of(kind)
        || parts
            .iter()
            .any(|p| p.is_empty() || p.len() > MAX_NAME_BYTES)
    {
        return None;
    }
    let catalog = parts[0];
    let schema = (parts.len() >= 2).then(|| &full_name[..parts[0].len() + 1 + parts[1].len()]);
    Some((catalog, schema))
}

fn valid_label(s: &str) -> bool {
    (1..=64).contains(&s.len())
        && s.bytes().all(|b| {
            b.is_ascii_lowercase()
                || b.is_ascii_digit()
                || matches!(b, b'_' | b'.' | b':' | b'=' | b'-')
        })
}

/// The labels one tag gives (zero, one or two).
fn tag_labels(tag: &Tag) -> impl Iterator<Item = String> {
    // A key with '=' would let `a=b` pose as key `a`, value `b`: it gives nothing.
    let key = Some(tag.key.to_ascii_lowercase()).filter(|k| !k.contains('='));
    let pair = tag
        .value
        .as_deref()
        .filter(|v| !v.is_empty())
        .and_then(|v| {
            key.as_ref()
                .map(|k| format!("{k}={}", v.to_ascii_lowercase()))
        });
    key.into_iter().chain(pair).filter(|l| valid_label(l))
}

/// A CC node: a 2- or 3-part securable that translates, with its catalog and schema.
#[derive(Clone, Copy)]
struct Node<'a> {
    name: &'a str,
    kind: &'a str,
    catalog: &'a str,
    schema: &'a str,
}

/// The leaf kinds each read privilege covers.
const SELECTABLE: [&str; 2] = ["table", "view"];
const VOLUMES: [&str; 1] = ["volume"];
const EXECUTABLE: [&str; 2] = ["function", "registered_model"];
const LEAVES: [&str; 5] = ["table", "view", "volume", "function", "registered_model"];

/// Translate `securables` under `principals` (Databricks principal name -> CC principal id). See the module docs.
pub fn translate<'a>(
    securables: &'a [Securable],
    principals: &BTreeMap<String, String>,
) -> Result<Translation, TranslateError> {
    // The privilege bits each principal holds on each securable that translates, and where each one sits.
    let mut held: HashMap<&str, HashMap<&str, u8>> = HashMap::new();
    let mut seen: BTreeSet<&str> = BTreeSet::new();
    let mut placed: Vec<(&Securable, &str, Option<&str>)> = Vec::new();
    // The CC nodes under each catalog and each schema (schemas listed under their catalog only).
    let mut schemas_of: HashMap<&str, Vec<Node>> = HashMap::new();
    let mut leaves_under: HashMap<&str, Vec<Node>> = HashMap::new();
    for s in securables {
        if !seen.insert(s.full_name.as_str()) {
            return Err(TranslateError::DuplicateSecurable);
        }
        let Some((catalog, schema)) = parents(&s.full_name, &s.kind) else {
            continue;
        };
        placed.push((s, catalog, schema));
        let on = held.entry(s.full_name.as_str()).or_default();
        for g in &s.grants {
            let bits = on.entry(g.principal.as_str()).or_default();
            for p in g.privileges.iter().filter_map(|p| parse_privilege(p)) {
                *bits |= p as u8;
            }
        }
        if let Some(schema) = schema {
            let node = Node {
                name: &s.full_name,
                kind: &s.kind,
                catalog,
                schema,
            };
            if node.name == schema {
                schemas_of.entry(catalog).or_default().push(node);
            } else {
                leaves_under.entry(catalog).or_default().push(node);
                leaves_under.entry(schema).or_default().push(node);
            }
        }
    }
    let has = |full_name: &str, principal: &str, p: Uc| -> bool {
        held.get(full_name)
            .and_then(|m| m.get(principal))
            .is_some_and(|bits| bits & (p as u8 | Uc::All as u8) != 0)
    };
    // USE CATALOG on the node's catalog; USE SCHEMA on its schema or on its catalog (inherited).
    let uses = |n: &Node, principal: &str| {
        has(n.catalog, principal, Uc::UseCatalog)
            && (has(n.schema, principal, Uc::UseSchema) || has(n.catalog, principal, Uc::UseSchema))
    };

    let cc_id = |name: &str| {
        principals.get(name).filter(|id| {
            name.len() <= MAX_NAME_BYTES && !id.is_empty() && id.len() <= MAX_NAME_BYTES
        })
    };
    let mut best: BTreeMap<(&str, &str), CcPrivilege> = BTreeMap::new();
    let mut unmatched: BTreeMap<&str, u64> = BTreeMap::new();
    let mut labels: BTreeSet<Label> = BTreeSet::new();
    let none: Vec<Node> = Vec::new();

    for &(s, catalog, schema) in &placed {
        // The nodes a browse here lands on (and its tags): the securable, or a catalog's schemas.
        let own: Vec<Node> = match schema {
            Some(schema) => vec![Node {
                name: &s.full_name,
                kind: &s.kind,
                catalog,
                schema,
            }],
            None => schemas_of.get(catalog).unwrap_or(&none).clone(),
        };
        // The leaves a read privilege here lands on: the securable itself if it is a leaf of a covered kind, or
        // the covered leaves under it.
        let below = |kinds: &[&str]| -> Vec<Node> {
            let pool = if schema.is_some_and(|sc| sc != s.full_name) {
                &own
            } else {
                leaves_under.get(s.full_name.as_str()).unwrap_or(&none)
            };
            pool.iter()
                .filter(|n| kinds.contains(&n.kind))
                .copied()
                .collect()
        };

        // Each principal once per securable: (owns it, grant entries and ownership counted).
        let mut who: BTreeMap<&str, (bool, u64)> = BTreeMap::new();
        if let Some(owner) = s.owner.as_deref().filter(|o| !o.is_empty()) {
            let e = who.entry(owner).or_default();
            e.0 = true;
            e.1 += 1;
        }
        for g in &s.grants {
            who.entry(g.principal.as_str()).or_default().1 += 1;
        }
        for (name, (owns, count)) in who {
            let Some(id) = cc_id(name) else {
                *unmatched.entry(name).or_default() += count;
                continue;
            };
            let bits = held
                .get(s.full_name.as_str())
                .and_then(|m| m.get(name))
                .copied()
                .unwrap_or(0);
            let mut give = |n: &Node<'a>, p: CcPrivilege| {
                let e = best.entry((n.name, id.as_str())).or_insert(p);
                *e = (*e).max(p);
            };
            if owns || bits & (Uc::Browse as u8 | Uc::Manage as u8) != 0 {
                own.iter().for_each(|n| give(n, CcPrivilege::Browse));
            }
            let mut reads: Vec<Node> = Vec::new();
            if bits & Uc::All as u8 != 0 {
                reads.extend(below(&LEAVES));
            }
            if bits & Uc::Select as u8 != 0 {
                reads.extend(below(&SELECTABLE));
            }
            if bits & Uc::Execute as u8 != 0 {
                reads.extend(below(&EXECUTABLE));
            }
            if bits & Uc::ReadVolume as u8 != 0 {
                reads.extend(below(&VOLUMES));
            }
            for n in reads.iter().filter(|n| uses(n, name)) {
                give(n, CcPrivilege::Read);
            }
        }
        for t in &s.tags {
            for label in tag_labels(t) {
                for n in &own {
                    labels.insert(Label {
                        full_name: n.name.to_owned(),
                        label: label.clone(),
                    });
                }
            }
        }
    }

    Ok(Translation {
        grants: best
            .into_iter()
            .map(|((full_name, principal), privilege)| Grant {
                principal: principal.to_owned(),
                full_name: full_name.to_owned(),
                privilege,
            })
            .collect(),
        labels: labels.into_iter().collect(),
        unmatched: unmatched
            .into_iter()
            .map(|(principal, grant_count)| Unmatched {
                principal: principal.to_owned(),
                grant_count,
            })
            .collect(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn names_split_into_parents() {
        assert_eq!(parents("c", "catalog"), Some(("c", None)));
        assert_eq!(parents("c.s", "schema"), Some(("c", Some("c.s"))));
        for kind in ["table", "view", "volume", "function", "registered_model"] {
            assert_eq!(parents("c.s.t", kind), Some(("c", Some("c.s"))));
        }
        for (bad, kind) in [
            ("", "catalog"),
            (".", "schema"),
            ("c.", "schema"),
            (".s", "schema"),
            ("c..t", "table"),
            ("a.b.c.d", "table"),
            ("c", "schema"),
            ("c.s", "table"),
            ("c.s.t", "catalog"),
            ("c.s.t", "TABLE"),
            ("loc", "external_location"),
            ("m", "metastore"),
        ] {
            assert_eq!(parents(bad, kind), None, "{bad} {kind}");
        }
        let long = "x".repeat(MAX_NAME_BYTES + 1);
        assert_eq!(parents(&long, "catalog"), None);
        assert!(parents(&long[1..], "catalog").is_some());
        // A multibyte part is measured in bytes.
        assert_eq!(parents(&"é".repeat(128), "catalog"), None);
    }

    #[test]
    fn keys_with_equals_give_nothing() {
        let t = Tag {
            key: "a=b".into(),
            value: Some("c".into()),
        };
        assert_eq!(tag_labels(&t).count(), 0);
    }

    #[test]
    fn translation_never_yields_manage() {
        let all = [
            "BROWSE",
            "SELECT",
            "READ VOLUME",
            "EXECUTE",
            "USE CATALOG",
            "USE SCHEMA",
            "ALL PRIVILEGES",
            "MANAGE",
        ];
        let grant = |p: &str| UcGrant {
            principal: "p".into(),
            privileges: all
                .iter()
                .map(|s| s.to_string())
                .collect::<Vec<_>>()
                .into_iter()
                .chain([p.into()])
                .collect(),
        };
        let sec = |n: &str, k: &str| Securable {
            full_name: n.into(),
            kind: k.into(),
            owner: Some("p".into()),
            grants: vec![grant("OWN")],
            tags: vec![],
        };
        let principals = BTreeMap::from([("p".to_string(), "usr".to_string())]);
        let t = translate(
            &[
                sec("c", "catalog"),
                sec("c.s", "schema"),
                sec("c.s.t", "table"),
            ],
            &principals,
        )
        .unwrap();
        // The catalog is not a CC node; a schema gets at most browse; read lands only on the leaf.
        let got: Vec<_> = t
            .grants
            .iter()
            .map(|g| (g.full_name.as_str(), g.privilege))
            .collect();
        assert_eq!(
            got,
            [("c.s", CcPrivilege::Browse), ("c.s.t", CcPrivilege::Read)]
        );
    }

    #[test]
    fn labels_are_bounded() {
        assert!(valid_label("pii"));
        assert!(valid_label(&"a".repeat(64)));
        assert!(!valid_label(&"a".repeat(65)));
        assert!(!valid_label(""));
        assert!(!valid_label("PII"));
        assert!(!valid_label("a b"));
        assert!(!valid_label("é"));
    }

    #[test]
    fn multibyte_tags_never_panic() {
        let t = Tag {
            key: "ÄÖÜ".repeat(30),
            value: Some("ß".into()),
        };
        assert_eq!(tag_labels(&t).count(), 0);
    }
}
