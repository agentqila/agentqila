//! SCIM 2.0 (RFC 7644) decisions: the filters a provisioning client sends to find a resource, and PATCH operations
//! applied to our stored view of a User or Group.
//!
//! Filters: only `eq` clauses joined by `and`, on `userName`, `externalId`, `displayName` and `id` (attribute names and
//! the keywords are case-insensitive), with double-quoted string values (`\"` and `\\` escapes). Anything else is
//! `invalid_filter`.
//!
//! PATCH: `add`, `replace` and `remove` (case-insensitive) on the paths `active`, `userName`, `displayName`,
//! `externalId`, `emails[type eq "work"].value` and `emails[primary eq true].value` (both the stored `email`) for a
//! User; `displayName`, `members` and `members[value eq "<id>"]` for a Group; and the path-less form whose `value` is an
//! object of path -> value (Entra sends `{"op": "Replace", "value": {"active": false}}`). Any other path is
//! `unsupported_path`; a bad operation or value is `invalid_patch`. Paths may carry the core schema URN prefix.
use serde::{Deserialize, Serialize};
use serde_json::Value;

/// The most `and` clauses a filter may have.
pub const MAX_CLAUSES: usize = 8;

/// One `attr eq "value"` clause.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Clause {
    /// The attribute, in its canonical spelling (`userName`, `externalId`, `displayName`, `id`).
    pub attr: &'static str,
    /// The value to compare with.
    pub value: String,
}

/// A literal on the right of `eq`.
#[derive(Debug, Clone, PartialEq, Eq)]
enum Literal {
    Str(String),
    Bool(bool),
}

/// A tiny cursor over the filter text.
struct Cursor<'a> {
    s: &'a [u8],
    i: usize,
}

impl<'a> Cursor<'a> {
    fn new(s: &'a str) -> Self {
        Cursor {
            s: s.as_bytes(),
            i: 0,
        }
    }
    fn at_end(&self) -> bool {
        self.i >= self.s.len()
    }
    /// Skip spaces; whether at least one was skipped.
    fn spaces(&mut self) -> bool {
        let start = self.i;
        while self.s.get(self.i) == Some(&b' ') {
            self.i += 1;
        }
        self.i > start
    }
    /// A word of ASCII letters, digits and `_ . : -` (an attribute name or a keyword).
    fn word(&mut self) -> Option<&'a str> {
        let start = self.i;
        while self
            .s
            .get(self.i)
            .is_some_and(|b| b.is_ascii_alphanumeric() || b"_.:-".contains(b))
        {
            self.i += 1;
        }
        (self.i > start).then(|| std::str::from_utf8(&self.s[start..self.i]).ok())?
    }
    /// A double-quoted string with `\"` and `\\` escapes.
    fn quoted(&mut self) -> Option<String> {
        if self.s.get(self.i) != Some(&b'"') {
            return None;
        }
        self.i += 1;
        let mut out = Vec::new();
        loop {
            match *self.s.get(self.i)? {
                b'"' => {
                    self.i += 1;
                    return String::from_utf8(out).ok();
                }
                b'\\' => {
                    let next = *self.s.get(self.i + 1)?;
                    if next != b'"' && next != b'\\' {
                        return None;
                    }
                    out.push(next);
                    self.i += 2;
                }
                b => {
                    out.push(b);
                    self.i += 1;
                }
            }
        }
    }
    fn literal(&mut self) -> Option<Literal> {
        if self.s.get(self.i) == Some(&b'"') {
            return self.quoted().map(Literal::Str);
        }
        match self.word()?.to_ascii_lowercase().as_str() {
            "true" => Some(Literal::Bool(true)),
            "false" => Some(Literal::Bool(false)),
            _ => None,
        }
    }
    /// `attr SP eq SP literal`, the attribute lowercased.
    fn clause(&mut self) -> Option<(String, Literal)> {
        let attr = self.word()?.to_ascii_lowercase();
        if !self.spaces() || !self.word()?.eq_ignore_ascii_case("eq") || !self.spaces() {
            return None;
        }
        Some((attr, self.literal()?))
    }
}

fn filter_attr(lower: &str) -> Option<&'static str> {
    Some(match lower {
        "username" => "userName",
        "externalid" => "externalId",
        "displayname" => "displayName",
        "id" => "id",
        _ => return None,
    })
}

/// Parse a filter into its clauses; `None` is `invalid_filter`.
pub fn parse_filter(filter: &str) -> Option<Vec<Clause>> {
    let mut c = Cursor::new(filter);
    let mut out = Vec::new();
    c.spaces();
    loop {
        let (attr, value) = c.clause()?;
        let Literal::Str(value) = value else {
            return None;
        };
        out.push(Clause {
            attr: filter_attr(&attr)?,
            value,
        });
        if out.len() > MAX_CLAUSES {
            return None;
        }
        let spaced = c.spaces();
        if c.at_end() {
            return Some(out);
        }
        if !spaced || !c.word()?.eq_ignore_ascii_case("and") || !c.spaces() {
            return None;
        }
    }
}

/// Our stored view of a SCIM User.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields, rename_all = "camelCase")]
pub struct UserView {
    /// The sign-in name.
    #[serde(default)]
    pub user_name: Option<String>,
    /// The provider's id for the person (Entra object id).
    #[serde(default)]
    pub external_id: Option<String>,
    /// The display name.
    #[serde(default)]
    pub display_name: Option<String>,
    /// The work email.
    #[serde(default)]
    pub email: Option<String>,
    /// Whether the account may sign in.
    pub active: bool,
}

/// Our stored view of a SCIM Group.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields, rename_all = "camelCase")]
pub struct GroupView {
    /// The display name.
    #[serde(default)]
    pub display_name: Option<String>,
    /// The member ids.
    #[serde(default)]
    pub members: Vec<String>,
}

/// Why a PATCH was refused.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PatchError {
    /// A malformed operation or a value of the wrong type.
    Invalid,
    /// A path this view does not hold.
    UnsupportedPath,
}

impl PatchError {
    /// The wire code.
    pub fn code(self) -> &'static str {
        match self {
            PatchError::Invalid => "invalid_patch",
            PatchError::UnsupportedPath => "unsupported_path",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Kind {
    Add,
    Replace,
    Remove,
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum Path {
    Active,
    UserName,
    DisplayName,
    ExternalId,
    Email,
    /// A standard SCIM attribute this view does not store: accepted and ignored.
    Ignored,
    Members,
    Member(String),
}

const CORE_USER: &str = "urn:ietf:params:scim:schemas:core:2.0:user:";
const CORE_GROUP: &str = "urn:ietf:params:scim:schemas:core:2.0:group:";
const ENTERPRISE_USER: &str = "urn:ietf:params:scim:schemas:extension:enterprise:2.0:user:";
/// Standard attributes (first path segment, lowercase) that a client may send but we do not store.
const IGNORED_ATTRS: [&str; 12] = [
    "name",
    "title",
    "nickname",
    "preferredlanguage",
    "locale",
    "timezone",
    "phonenumbers",
    "addresses",
    "ims",
    "photos",
    "usertype",
    "profileurl",
];

fn strip_prefix_ci<'a>(s: &'a str, prefix: &str) -> &'a str {
    match s.get(..prefix.len()) {
        Some(head) if head.eq_ignore_ascii_case(prefix) => &s[prefix.len()..],
        _ => s,
    }
}

fn parse_path(raw: &str) -> Result<Path, PatchError> {
    let trimmed = raw.trim();
    let bare = &ENTERPRISE_USER[..ENTERPRISE_USER.len() - 1];
    if trimmed.eq_ignore_ascii_case(bare)
        || (trimmed.len() > ENTERPRISE_USER.len()
            && trimmed
                .get(..ENTERPRISE_USER.len())
                .is_some_and(|h| h.eq_ignore_ascii_case(ENTERPRISE_USER)))
    {
        return Ok(Path::Ignored);
    }
    let head = strip_prefix_ci(trimmed, CORE_USER)
        .split(['.', '['])
        .next()
        .unwrap_or("")
        .to_ascii_lowercase();
    if IGNORED_ATTRS.contains(&head.as_str()) {
        return Ok(Path::Ignored);
    }
    let p = strip_prefix_ci(strip_prefix_ci(raw.trim(), CORE_USER), CORE_GROUP);
    let Some(open) = p.find('[') else {
        return Ok(match p.to_ascii_lowercase().as_str() {
            "active" => Path::Active,
            "username" => Path::UserName,
            "displayname" => Path::DisplayName,
            "externalid" => Path::ExternalId,
            "members" => Path::Members,
            _ => return Err(PatchError::UnsupportedPath),
        });
    };
    let close = p.rfind(']').ok_or(PatchError::UnsupportedPath)?;
    if close < open {
        return Err(PatchError::UnsupportedPath);
    }
    let (attr, inner, rest) = (
        p[..open].to_ascii_lowercase(),
        p[open + 1..close].trim(),
        p[close + 1..].to_ascii_lowercase(),
    );
    let mut c = Cursor::new(inner);
    let clause = c.clause().filter(|_| c.at_end());
    match (attr.as_str(), clause, rest.as_str()) {
        ("emails", Some((a, Literal::Str(v))), ".value") if a == "type" && v == "work" => {
            Ok(Path::Email)
        }
        ("emails", Some((a, Literal::Bool(true))), ".value") if a == "primary" => Ok(Path::Email),
        ("members", Some((a, Literal::Str(id))), "") if a == "value" && !id.is_empty() => {
            Ok(Path::Member(id))
        }
        _ => Err(PatchError::UnsupportedPath),
    }
}

fn kind_of(op: &Value) -> Result<Kind, PatchError> {
    match op
        .get("op")
        .and_then(Value::as_str)
        .map(str::to_ascii_lowercase)
        .as_deref()
    {
        Some("add") => Ok(Kind::Add),
        Some("replace") => Ok(Kind::Replace),
        Some("remove") => Ok(Kind::Remove),
        _ => Err(PatchError::Invalid),
    }
}

/// Each operation as `(kind, path, value)`: a path-less add or replace becomes one entry per key of its object.
fn expand(operations: &[Value]) -> Result<Vec<(Kind, Path, Value)>, PatchError> {
    if operations.is_empty() {
        return Err(PatchError::Invalid);
    }
    let mut out = Vec::new();
    for op in operations {
        if !op.is_object() {
            return Err(PatchError::Invalid);
        }
        let kind = kind_of(op)?;
        let value = op.get("value").cloned().unwrap_or(Value::Null);
        match op.get("path") {
            None | Some(Value::Null) => {
                let (Kind::Add | Kind::Replace, Value::Object(m)) = (kind, value) else {
                    return Err(PatchError::Invalid);
                };
                if m.is_empty() {
                    return Err(PatchError::Invalid);
                }
                for (k, v) in m {
                    out.push((kind, parse_path(&k)?, v));
                }
            }
            Some(Value::String(p)) if !p.trim().is_empty() => {
                out.push((kind, parse_path(p)?, value))
            }
            Some(_) => return Err(PatchError::Invalid),
        }
    }
    Ok(out)
}

fn boolean(v: &Value) -> Result<bool, PatchError> {
    match v {
        Value::Bool(b) => Ok(*b),
        Value::String(s) if s.eq_ignore_ascii_case("true") => Ok(true),
        Value::String(s) if s.eq_ignore_ascii_case("false") => Ok(false),
        _ => Err(PatchError::Invalid),
    }
}

fn optional_text(v: &Value) -> Result<Option<String>, PatchError> {
    match v {
        Value::String(s) => Ok(Some(s.clone())),
        Value::Null => Ok(None),
        _ => Err(PatchError::Invalid),
    }
}

fn required_text(v: &Value) -> Result<String, PatchError> {
    match v {
        Value::String(s) if !s.trim().is_empty() => Ok(s.clone()),
        _ => Err(PatchError::Invalid),
    }
}

/// Apply PATCH operations to a User; the next view.
pub fn patch_user(current: &UserView, operations: &[Value]) -> Result<UserView, PatchError> {
    let mut next = current.clone();
    for (kind, path, value) in expand(operations)? {
        let remove = kind == Kind::Remove;
        match path {
            Path::Active if !remove => next.active = boolean(&value)?,
            Path::UserName if !remove => next.user_name = Some(required_text(&value)?),
            Path::Active | Path::UserName => return Err(PatchError::Invalid),
            Path::DisplayName => {
                next.display_name = if remove { None } else { optional_text(&value)? }
            }
            Path::ExternalId => {
                next.external_id = if remove { None } else { optional_text(&value)? }
            }
            Path::Email => next.email = if remove { None } else { optional_text(&value)? },
            Path::Ignored => {}
            Path::Members | Path::Member(_) => return Err(PatchError::UnsupportedPath),
        }
    }
    Ok(next)
}

/// The member ids of a `members` value: an array of `{"value": "<id>", ...}` (or one such object).
fn member_ids(v: &Value) -> Result<Vec<String>, PatchError> {
    let one = |m: &Value| required_text(m.get("value").unwrap_or(&Value::Null));
    match v {
        Value::Array(a) => a.iter().map(one).collect(),
        Value::Object(_) => Ok(vec![one(v)?]),
        _ => Err(PatchError::Invalid),
    }
}

fn push_unique(list: &mut Vec<String>, id: String) {
    if !list.contains(&id) {
        list.push(id);
    }
}

/// A Group after PATCH, with the net member changes against the current view.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct GroupPatch {
    /// The next view.
    pub next: GroupView,
    /// Ids in the next view that the current one lacks, in next-view order.
    pub added: Vec<String>,
    /// Ids of the current view that the next one lacks, in current-view order.
    pub removed: Vec<String>,
}

/// Apply PATCH operations to a Group.
pub fn patch_group(current: &GroupView, operations: &[Value]) -> Result<GroupPatch, PatchError> {
    let mut next = current.clone();
    let mut members = Vec::new();
    for id in current.members.iter().cloned() {
        push_unique(&mut members, id);
    }
    for (kind, path, value) in expand(operations)? {
        match (kind, path) {
            (_, Path::Ignored) => {}
            (Kind::Remove, Path::DisplayName) => return Err(PatchError::Invalid),
            (_, Path::DisplayName) => next.display_name = Some(required_text(&value)?),
            (Kind::Add, Path::Members) => {
                for id in member_ids(&value)? {
                    push_unique(&mut members, id);
                }
            }
            (Kind::Replace, Path::Members) => {
                let mut fresh = Vec::new();
                for id in member_ids(&value)? {
                    push_unique(&mut fresh, id);
                }
                members = fresh;
            }
            (Kind::Remove, Path::Members) if value.is_null() => members.clear(),
            (Kind::Remove, Path::Members) => {
                let gone = member_ids(&value)?;
                members.retain(|m| !gone.contains(m));
            }
            (Kind::Remove, Path::Member(id)) => members.retain(|m| *m != id),
            (_, Path::Member(_)) => return Err(PatchError::Invalid),
            _ => return Err(PatchError::UnsupportedPath),
        }
    }
    let added = members
        .iter()
        .filter(|m| !current.members.contains(m))
        .cloned()
        .collect();
    let mut removed = Vec::new();
    for m in &current.members {
        if !members.contains(m) {
            push_unique(&mut removed, m.clone());
        }
    }
    next.members = members;
    Ok(GroupPatch {
        next,
        added,
        removed,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn filter_shapes() {
        assert!(parse_filter("  userName eq \"a\"  ").is_some());
        assert!(parse_filter("userName  eq  \"a\"").is_some());
        assert!(parse_filter("userName eq \"a\"and id eq \"b\"").is_none());
        assert!(parse_filter("userName eq \"a\" and").is_none());
        assert!(parse_filter("userName eq true").is_none());
        assert!(parse_filter("userName eq \"a\\n\"").is_none());
        let many = ["id eq \"x\""; MAX_CLAUSES + 1].join(" and ");
        assert!(parse_filter(&many).is_none());
    }

    #[test]
    fn paths() {
        assert_eq!(parse_path("emails[primary eq true].value"), Ok(Path::Email));
        assert_eq!(
            parse_path("EMAILS[TYPE EQ \"work\"].VALUE"),
            Ok(Path::Email)
        );
        assert_eq!(
            parse_path("emails[type eq \"home\"].value"),
            Err(PatchError::UnsupportedPath)
        );
        assert_eq!(
            parse_path("members[value eq \"U1\"]"),
            Ok(Path::Member("U1".into()))
        );
        assert_eq!(
            parse_path("urn:ietf:params:scim:schemas:core:2.0:User:active"),
            Ok(Path::Active)
        );
        assert_eq!(
            parse_path("members[value eq \"\"]"),
            Err(PatchError::UnsupportedPath)
        );
    }

    #[test]
    fn remove_without_path_is_invalid() {
        let user = UserView {
            user_name: Some("a".into()),
            external_id: None,
            display_name: None,
            email: None,
            active: true,
        };
        assert_eq!(
            patch_user(&user, &[json!({"op": "remove"})]),
            Err(PatchError::Invalid)
        );
        assert_eq!(patch_user(&user, &[]), Err(PatchError::Invalid));
        assert_eq!(
            patch_user(
                &user,
                &[json!({"op": "replace", "path": "userName", "value": ""})]
            ),
            Err(PatchError::Invalid)
        );
    }

    #[test]
    fn add_then_remove_is_no_net_change() {
        let g = GroupView {
            display_name: None,
            members: vec!["u1".into()],
        };
        let out = patch_group(
            &g,
            &[
                json!({"op": "add", "path": "members", "value": [{"value": "u2"}]}),
                json!({"op": "remove", "path": "members[value eq \"u2\"]"}),
            ],
        )
        .unwrap();
        assert!(out.added.is_empty() && out.removed.is_empty());
        assert_eq!(out.next.members, vec!["u1".to_string()]);
    }
}
