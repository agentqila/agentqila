//! Per-kind context budgets (C3 R3 CT25): how many tokens one item may keep before a lossy pass may fold it.
//!
//! A workspace sets `{tool: {"*": n, "<name>": n}, code, document, table}`. A value is a whole number of tokens in
//! `MIN_TOKENS..=MAX_TOKENS`, or `null` for "no budget". A key left out takes the default; a value outside the bounds
//! (or of another type) is ignored, so a bad setting can only fall back to the default, never to a wild limit.
//! Resolution reads sorted maps and fixed fields only: it cannot depend on hash order (determinism comes first).

use serde_json::Value;
use std::collections::BTreeMap;

/// Default budget of one tool output: today's BM25 selection trigger.
pub const DEFAULT_TOOL_TOKENS: u32 = 6000;
/// Default budget of a code item.
pub const DEFAULT_CODE_TOKENS: u32 = 4000;
/// Default budget of a document item.
pub const DEFAULT_DOCUMENT_TOKENS: u32 = 6000;
/// Default budget of a table item.
pub const DEFAULT_TABLE_TOKENS: u32 = 2000;
/// Smallest budget a setting may name.
pub const MIN_TOKENS: u32 = 200;
/// Largest budget a setting may name.
pub const MAX_TOKENS: u32 = 200_000;

/// One setting.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum Limit {
    /// Not set: the default applies.
    #[default]
    Default,
    /// `null`: no budget.
    Off,
    /// A budget in tokens.
    Tokens(u32),
}

impl Limit {
    fn resolve(self, default: u32) -> Option<u32> {
        match self {
            Limit::Default => Some(default),
            Limit::Off => None,
            Limit::Tokens(n) => Some(n),
        }
    }

    fn parse(v: &Value) -> Option<Limit> {
        match v {
            Value::Null => Some(Limit::Off),
            Value::Number(n) => n
                .as_u64()
                .filter(|n| (u64::from(MIN_TOKENS)..=u64::from(MAX_TOKENS)).contains(n))
                .map(|n| Limit::Tokens(n as u32)),
            _ => None,
        }
    }
}

/// A workspace's budgets.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct Budgets {
    /// Per tool name; the key `*` is every other tool.
    pub tool: BTreeMap<String, Limit>,
    /// Code items.
    pub code: Limit,
    /// Document items.
    pub document: Limit,
    /// Table items.
    pub table: Limit,
    /// The host's hard safety ceiling for one tool output (fix round 3: its share of the model window), within
    /// `MIN_TOKENS..=MAX_TOKENS`; the core's own ceiling applies when it is lower or unset.
    pub ceiling: Option<u32>,
}

impl Budgets {
    /// Reads the settings object; anything unusable is left at its default. Not an object: all defaults.
    pub fn from_value(v: &Value) -> Budgets {
        let mut b = Budgets::default();
        let Some(o) = v.as_object() else { return b };
        if let Some(tools) = o.get("tool").and_then(Value::as_object) {
            for (name, v) in tools {
                if let Some(l) = Limit::parse(v) {
                    b.tool.insert(name.clone(), l);
                }
            }
        }
        if let Some(Limit::Tokens(n)) = o.get("ceiling").and_then(Limit::parse) {
            b.ceiling = Some(n);
        }
        for (key, slot) in [("code", &mut b.code), ("document", &mut b.document), ("table", &mut b.table)] {
            if let Some(l) = o.get(key).and_then(Limit::parse) {
                *slot = l;
            }
        }
        b
    }

    /// [`Budgets::from_value`] over JSON text (invalid text: all defaults).
    pub fn from_json(text: &str) -> Budgets {
        serde_json::from_str::<Value>(text).map(|v| Budgets::from_value(&v)).unwrap_or_default()
    }

    /// The setting for one tool: its own name, then `*`.
    fn tool_limit(&self, name: &str) -> Limit {
        self.tool.get(name).or_else(|| self.tool.get("*")).copied().unwrap_or_default()
    }

    /// The token count above which BM25 selection may fire on a tool output (`None`: never). Only the tool
    /// settings apply, as before kinds existed.
    pub fn select_trigger(&self, source_name: &str) -> Option<u32> {
        self.tool_limit(source_name).resolve(crate::config::current().budget_tool_tokens)
    }

    /// The budget of one item (`None`: no budget). Tool and agent output: the tool's own setting, then `*`, then
    /// the kind's, then the tool default. Other sources: the kind's, and none for kinds without a budget.
    pub fn limit(&self, source_type: &str, source_name: &str, kind: &str) -> Option<u32> {
        let cfg = crate::config::current();
        let by_kind = match kind {
            "code" => Some(self.code.resolve(cfg.budget_code_tokens)),
            "document" => Some(self.document.resolve(cfg.budget_document_tokens)),
            "table" => Some(self.table.resolve(cfg.budget_table_tokens)),
            _ => None,
        };
        if matches!(source_type, "tool" | "agent") {
            let explicit = self.tool.get(source_name).or_else(|| self.tool.get("*")).copied();
            return match (explicit, by_kind) {
                (Some(l), _) => l.resolve(cfg.budget_tool_tokens),
                (None, Some(k)) => k,
                (None, None) => Some(cfg.budget_tool_tokens),
            };
        }
        by_kind.flatten()
    }
}

/// The select trigger of a request: `budgets` when set, else the default (callers without budgets keep today's
/// behaviour).
pub fn select_trigger(budgets: Option<&Budgets>, source_name: &str) -> Option<u32> {
    match budgets {
        Some(b) => b.select_trigger(source_name),
        None => Some(crate::config::current().budget_tool_tokens),
    }
}

/// [`Budgets::limit`] with the defaults when `budgets` is `None`.
pub fn limit(budgets: Option<&Budgets>, source_type: &str, source_name: &str, kind: &str) -> Option<u32> {
    match budgets {
        Some(b) => b.limit(source_type, source_name, kind),
        None => Budgets::default().limit(source_type, source_name, kind),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn resolution_order() {
        let b = Budgets::from_value(&json!({"tool": {"*": 3000, "Read": 9000, "Grep": null}, "code": 1000, "table": null}));
        assert_eq!(b.limit("tool", "Read", "text"), Some(9000));
        assert_eq!(b.limit("tool", "Bash", "text"), Some(3000));
        assert_eq!(b.limit("tool", "Grep", "text"), None);
        assert_eq!(b.select_trigger("Grep"), None);
        assert_eq!(b.select_trigger("Bash"), Some(3000));
        // explicit tool settings beat the kind
        assert_eq!(b.limit("tool", "Read", "code"), Some(9000));
        assert_eq!(b.limit("llm_call", "user", "code"), Some(1000));
        assert_eq!(b.limit("llm_call", "user", "table"), None);
        assert_eq!(b.limit("llm_call", "user", "document"), Some(DEFAULT_DOCUMENT_TOKENS));
        assert_eq!(b.limit("llm_call", "user", "text"), None);
    }

    #[test]
    fn defaults_and_bad_values() {
        let d = Budgets::default();
        assert_eq!(d.limit("tool", "x", "text"), Some(6000));
        assert_eq!(d.limit("tool", "x", "code"), Some(4000));
        assert_eq!(d.limit("tool", "x", "table"), Some(2000));
        let b = Budgets::from_value(&json!({"tool": {"*": 5}, "code": 999_999, "document": "x", "table": 1.5}));
        assert_eq!(b, Budgets::default());
        assert_eq!(Budgets::from_json("not json"), Budgets::default());
    }
}
