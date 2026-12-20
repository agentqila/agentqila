//! The export guard: what may leave, enforced. Every attribute set passes [`ExportGuard::filter`] before a host
//! hands it to its OpenTelemetry SDK. Uncatalogued keys, `local_only` fields and values that fail their kind are
//! dropped and counted; fields above the configured level are left out (volume, not sensitivity); pseudonymized
//! values leave only as [`crate::hmac::pseudonym`]. Thread-safe; never panics on bad values.
use crate::catalog::{Catalog, Field, BUILTIN_TOOLS, LEVELS, RECORDS_FIELD};
use crate::hmac::{pseudonym, KEY_LEN};
use regex::Regex;
use serde_json::{Map, Value};
use crate::rules::actions::{generalize_num, mask, Keep};
use crate::rules::{compile, validate as validate_profile, Action, Epoch, Floor, Profile, Rule, RuleError, RuleSet};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, OnceLock, RwLock};

fn re(p: &str) -> Regex {
    Regex::new(p).expect("static regex")
}

fn rx() -> &'static [Regex; 6] {
    static R: OnceLock<[Regex; 6]> = OnceLock::new();
    R.get_or_init(|| {
        [
            re(r"^[0-9a-f]{16}$"),
            re(r"^[a-z0-9][a-z0-9._\-]{0,63}$"),
            re(r"^[0-9][0-9A-Za-z.\-+]{0,31}$"),
            re(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$"),
            re(r"^mcp:[a-z0-9_\-]{1,32}$"),
            // a dated or bracketed variant of a priced model: claude-opus-5-5-20261001, claude-opus-5-5[1m]
            re(r"^(.+?)(?:-\d{8}|\[[0-9a-z]{1,8}\]|@[0-9a-z\-]{1,32})$"),
        ]
    })
}

/// Model names of the bundled price table (cc-rules data/prices.json, kept equal to cost_tracker.MODEL_PRICING).
pub fn priced_models() -> &'static HashSet<String> {
    static M: OnceLock<HashSet<String>> = OnceLock::new();
    M.get_or_init(|| {
        let v: Value = serde_json::from_str(cc_rules::cost::BUNDLED_PRICES).unwrap_or(Value::Null);
        v.get("models")
            .and_then(Value::as_array)
            .map(|a| a.iter().filter_map(|m| m.get(0).and_then(Value::as_str).map(str::to_string)).collect())
            .unwrap_or_default()
    })
}

/// Claude families whose unlisted members are priced as the family alias (cost_tracker's aliases).
pub const MODEL_FAMILIES: [&str; 4] = ["claude-opus", "claude-sonnet", "claude-haiku", "claude-fable"];

/// A model name as exported: a price-table key (exact, or after removing a date / bracket / `@` suffix), the family
/// alias for an unlisted member of a known family (`claude-opus-9` -> `claude-opus`), else `other`. Never the raw
/// value of an unknown model (a fine-tune id can name an organisation).
pub fn model_name(v: &str) -> String {
    let prices = priced_models();
    if prices.contains(v) {
        return v.to_string();
    }
    if let Some(c) = rx()[5].captures(v) {
        if prices.contains(&c[1]) {
            return c[1].to_string();
        }
    }
    for fam in MODEL_FAMILIES {
        if let Some(rest) = v.strip_prefix(fam).and_then(|r| r.strip_prefix('-')) {
            if rest.starts_with(|c: char| c.is_ascii_digit()) && prices.contains(fam) {
                return fam.to_string();
            }
        }
    }
    "other".into()
}

/// A tool name as exported: a built-in name, `mcp:<server>` (server `[a-z0-9_-]{1,32}`), `mcp:other`, or `other`.
pub fn bounded_tool(name: &str) -> String {
    if BUILTIN_TOOLS.contains(&name) {
        return name.to_string();
    }
    if let Some(rest) = name.strip_prefix("mcp__") {
        let parts: Vec<&str> = rest.split("__").collect();
        let server = if parts.len() >= 2 { parts[0] } else { "" };
        let ok = !server.is_empty()
            && server.len() <= 32
            && server.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_' || b == b'-');
        return if ok { format!("mcp:{server}") } else { "mcp:other".into() };
    }
    "other".into()
}

fn tool_value(v: &str) -> String {
    if BUILTIN_TOOLS.contains(&v) || v == "other" || v == "mcp:other" || rx()[4].is_match(v) {
        v.to_string()
    } else {
        "other".into()
    }
}

/// Distinct `mcp:<server>` values one guard sends; later servers leave as `mcp:other`. The server name is bounded
/// only by charset and length, so without a cap metric cardinality could grow with every server a user installs.
pub const MAX_MCP_SERVERS: usize = 16;

/// Built-in guard rule ids (cc-rules builtin::ids).
pub fn builtin_rule_ids() -> &'static HashSet<String> {
    static B: OnceLock<HashSet<String>> = OnceLock::new();
    B.get_or_init(|| cc_rules::builtin::ids().into_iter().collect())
}

/// A rule id as exported: a built-in id, else `custom` (custom rule ids and names are user text).
pub fn guard_rule(v: &str) -> String {
    if builtin_rule_ids().contains(v) {
        v.to_string()
    } else {
        "custom".into()
    }
}

/// (ok, value to send) for a field whose kind is not `pseudonym`. Mapping kinds (`model_name`, `tool`,
/// `guard_rule`) always succeed with a bounded value.
pub fn validate(cat: &Catalog, f: &Field, v: &Value) -> (bool, Value) {
    let s = v.as_str();
    let ok_str = |r: usize| s.is_some_and(|x| rx()[r].is_match(x));
    match f.kind {
        "enum" => (s.is_some_and(|x| f.values.iter().any(|a| a == x)), v.clone()),
        "enum_list" => (v.as_array().is_some_and(|a| !a.is_empty() && a.len() <= 8 && a.iter().all(|x| x.as_str().is_some_and(|x| f.values.iter().any(|y| y == x)))), v.clone()),
        "int" => (v.is_i64() || v.is_u64(), v.clone()),
        "float" => match v.as_f64() {
            Some(x) if x.is_finite() => (true, Value::from(x)),
            _ => (false, v.clone()),
        },
        "bool" => (v.is_boolean(), v.clone()),
        "model_name" => (true, Value::from(s.map_or_else(|| "other".to_string(), model_name))),
        "slug" => (ok_str(1), v.clone()),
        "version" => (ok_str(2), v.clone()),
        "identifier" => (ok_str(3), v.clone()),
        "tool" => (true, Value::from(s.map_or_else(|| "other".to_string(), tool_value))),
        "guard_rule" => (true, Value::from(s.map_or_else(|| "custom".to_string(), guard_rule))),
        "field_name" => (s.is_some_and(|x| x == "uncatalogued" || x == RECORDS_FIELD || cat.is_field_name(x)), v.clone()),
        _ => (false, v.clone()),
    }
}

/// True when `v` is a value the guard could have exported for `f` (pseudonyms: 16 hex characters).
pub fn conforms(cat: &Catalog, f: &Field, v: &Value) -> bool {
    if f.export_class == "local_only" || f.export_class == "restricted" {
        return false;
    }
    if f.kind == "pseudonym" {
        return v.as_str().is_some_and(|x| rx()[0].is_match(x));
    }
    let (ok, out) = validate(cat, f, v);
    ok && &out == v
}

/// Rank of a level (unknown levels rank above debug).
pub fn level_rank(level: &str) -> usize {
    LEVELS.iter().position(|l| *l == level).unwrap_or(LEVELS.len())
}

/// Filters attribute sets against the catalog.
pub struct ExportGuard {
    /// The catalog it enforces.
    pub catalog: Catalog,
    level: &'static str,
    key: Option<Vec<u8>>,
    dropped: Mutex<BTreeMap<(String, String, String), u64>>,
    dropped_total: AtomicU64,
    mcp_servers: Mutex<HashSet<String>>,
    profiles: RwLock<HashMap<String, Arc<Compiled>>>,
}

/// Who a record belongs to: the workspace whose profile applies, the client and principal for overrides, and the
/// record time (pseudonym epochs).
#[derive(Debug, Clone, Copy)]
pub struct Scope<'a> {
    /// Workspace id; one without a profile gets today's behaviour (the installation floor).
    pub workspace: &'a str,
    /// A `cc.client` value, for client overrides.
    pub client: Option<&'a str>,
    /// Principal id, for user overrides (tighten only).
    pub user: Option<&'a str>,
    /// Record time, Unix ms.
    pub at_ms: u64,
}

/// Resolved rules (field key -> rule) of one (client, user) pair.
type Resolved = HashMap<String, Option<Rule>>;
/// (client, user) of a cached resolution.
type ScopeKey = (Option<String>, Option<String>);

/// Most (client, user) pairs cached per workspace before the cache starts again.
const MAX_CACHED_SCOPES: usize = 4096;

/// One workspace's compiled profile plus its resolution cache. Swapped as a whole, so a record sees one set.
struct Compiled {
    set: RuleSet,
    cache: Mutex<HashMap<ScopeKey, Arc<Resolved>>>,
}

impl Compiled {
    fn resolved(&self, cat: &Catalog, client: Option<&str>, user: Option<&str>) -> Arc<Resolved> {
        let key = (client.map(str::to_string), user.map(str::to_string));
        let mut c = self.cache.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(r) = c.get(&key) {
            return r.clone();
        }
        let r: Resolved = cat
            .fields
            .iter()
            .map(|f| {
                let k = format!("{}:{}", f.signal, f.name);
                let rule = self.set.resolve(&k, client, user);
                (k, rule)
            })
            .collect();
        let r = Arc::new(r);
        if c.len() >= MAX_CACHED_SCOPES {
            c.clear();
        }
        c.insert(key, r.clone());
        r
    }
}

/// False when `action` may never run on `signal` (metric attributes refuse pseudonymize and encrypt: they would
/// make metric cardinality unbounded). Checked at export even though a save already refuses such a rule.
pub fn rule_applies_on(signal: &str, action: Action) -> bool {
    !(signal == "metric_attr" && matches!(action, Action::Pseudonymize | Action::Encrypt))
}

/// Keep the first `a` and last `b` characters, the rest `*` (a value no longer than `a + b` is fully masked).
fn mask_ends(v: &str, a: u32, b: u32) -> String {
    match (a, b) {
        (a, 0) => mask(v, Keep::First(a)),
        (0, b) => mask(v, Keep::Last(b)),
        (a, b) => {
            let n = v.chars().count();
            let (a, b) = (a as usize, b as usize);
            if n <= a + b {
                return "*".repeat(n);
            }
            v.chars().enumerate().map(|(i, c)| if i < a || i >= n - b { c } else { '*' }).collect()
        }
    }
}

/// A masked value still fits its field: free-text kinds keep their length bound and printable ASCII (the `*` is
/// allowed); every other kind must validate unchanged (a masked enum member is no member, so it is dropped).
fn mask_conforms(cat: &Catalog, f: &Field, m: &str) -> bool {
    let printable = |max: usize| !m.is_empty() && m.len() <= max && m.bytes().all(|b| b.is_ascii_graphic());
    match f.kind {
        "slug" | "identifier" => printable(64),
        "version" => printable(32),
        _ => {
            let v = Value::from(m);
            let (ok, out) = validate(cat, f, &v);
            ok && out == v
        }
    }
}

/// The text a pseudonymize / encrypt rule (and the legacy pseudonym) works on: strings, and integers for ids.
fn rule_text(v: &Value) -> Option<String> {
    match v {
        Value::String(s) if !s.is_empty() => Some(s.clone()),
        Value::Number(n) if n.is_i64() || n.is_u64() => Some(n.to_string()),
        _ => None,
    }
}

impl ExportGuard {
    /// A guard at `level` (an unknown level reads as `info`). `key`: the 32-byte HMAC key, or None when it could
    /// not be read or written (pseudonymized fields are then dropped as `no_key`, never sent in clear). A key that
    /// is not exactly [`KEY_LEN`] bytes (empty, truncated, padded) is treated as None: a short key makes small ids
    /// recoverable by brute force.
    pub fn new(catalog: Catalog, level: &str, key: Option<Vec<u8>>) -> ExportGuard {
        let level = LEVELS.iter().copied().find(|l| *l == level).unwrap_or("info");
        let key = key.filter(|k| k.len() == KEY_LEN);
        ExportGuard { catalog, level, key, dropped: Mutex::new(BTreeMap::new()), dropped_total: AtomicU64::new(0),
                      mcp_servers: Mutex::new(HashSet::new()), profiles: RwLock::new(HashMap::new()) }
    }

    /// The configured level.
    pub fn level(&self) -> &'static str {
        self.level
    }

    /// True when a key is set.
    pub fn pseudonyms_enabled(&self) -> bool {
        self.key.is_some()
    }

    /// The pseudonym `filter` would export for `value` in a pseudonymized field, or None without a key (the
    /// only way hosts reach the HMAC: the key length rule above always applies).
    pub fn pseudonym(&self, value: &str) -> Option<String> {
        self.key.as_ref().map(|k| pseudonym(k, value))
    }

    /// Fields dropped since the guard was made.
    pub fn dropped_total(&self) -> u64 {
        self.dropped_total.load(Ordering::Relaxed)
    }

    /// True when records of `level` are sent at the configured level.
    pub fn allows_level(&self, level: &str) -> bool {
        level_rank(level) <= level_rank(self.level)
    }

    /// Counts one dropped field (`take_dropped` reports it); builders use it for facts they cannot pass on.
    pub(crate) fn drop_field(&self, signal: &str, name: &str, reason: &str) {
        let mut d = self.dropped.lock().unwrap_or_else(|e| e.into_inner());
        *d.entry((signal.to_string(), name.to_string(), reason.to_string())).or_default() += 1;
        self.dropped_total.fetch_add(1, Ordering::Relaxed);
    }

    /// `v` (a bounded tool value), or `mcp:other` once [`MAX_MCP_SERVERS`] other servers were admitted.
    fn cap_mcp(&self, v: Value) -> Value {
        let Some(s) = v.as_str() else { return v };
        if !s.starts_with("mcp:") || s == "mcp:other" {
            return v;
        }
        let mut seen = self.mcp_servers.lock().unwrap_or_else(|e| e.into_inner());
        if seen.contains(s) {
            return v;
        }
        if seen.len() < MAX_MCP_SERVERS {
            seen.insert(s.to_string());
            return v;
        }
        Value::from("mcp:other")
    }

    /// The attributes of `attrs` that may leave on `signal`, with values validated and ids pseudonymized.
    /// `null` values are skipped silently (an absent fact).
    pub fn filter(&self, signal: &str, attrs: &Map<String, Value>) -> Map<String, Value> {
        let mut out = Map::new();
        for (k, v) in attrs {
            if v.is_null() {
                continue;
            }
            let Some(f) = self.catalog.field(signal, k) else {
                // the key itself may be sensitive: counted as "uncatalogued", never by name
                self.drop_field(signal, "uncatalogued", "uncatalogued");
                continue;
            };
            self.legacy_field(signal, k, f, v, &mut out);
        }
        out
    }

    /// Today's handling of one catalogued, non-null field (also what a field with no profile rule gets).
    fn legacy_field(&self, signal: &str, k: &str, f: &Field, v: &Value, out: &mut Map<String, Value>) {
        if f.export_class == "local_only" || f.export_class == "restricted" {
            // no export rule: a restricted field is dropped and counted exactly like a local_only one
            self.drop_field(signal, k, "local_only");
            return;
        }
        if !self.allows_level(f.level) {
            return;
        }
        if f.kind == "pseudonym" {
            match (&self.key, rule_text(v)) {
                (None, _) => self.drop_field(signal, k, "no_key"),
                (Some(_), None) => self.drop_field(signal, k, "kind"),
                (Some(key), Some(t)) => {
                    out.insert(k.to_string(), Value::from(pseudonym(key, &t)));
                }
            }
            return;
        }
        let (ok, value) = validate(&self.catalog, f, v);
        if ok {
            let value = if f.kind == "tool" { self.cap_mcp(value) } else { value };
            out.insert(k.to_string(), value);
        } else {
            self.drop_field(signal, k, "kind");
        }
    }

    /// Validates `profile`, compiles it under this guard's floor and installs it for `workspace` in one swap
    /// (records being filtered keep the set they started with). An invalid profile is refused; the previous set
    /// stays.
    ///
    /// Test only: builds its floor from the guard level and cannot see works_council/disabled; production callers use
    /// `set_profile_with_floor`.
    #[doc(hidden)]
    pub fn set_profile(&self, workspace: &str, profile: Profile) -> Result<(), Vec<RuleError>> {
        let floor = Floor { level: self.level.to_string(), works_council: false, disabled: false };
        self.set_profile_with_floor(workspace, profile, &floor)
    }

    /// [`ExportGuard::set_profile`] under the installation's real floor (works-council and disabled hosts resolve
    /// to the floor, never to `pass`).
    pub fn set_profile_with_floor(&self, workspace: &str, profile: Profile, floor: &Floor) -> Result<(), Vec<RuleError>> {
        validate_profile(&profile, &self.catalog)?;
        let set = compile(&profile, &self.catalog, floor);
        let compiled = Arc::new(Compiled { set, cache: Mutex::new(HashMap::new()) });
        self.profiles.write().unwrap_or_else(|e| e.into_inner()).insert(workspace.to_string(), compiled);
        Ok(())
    }

    /// Removes the installed profile of `workspace` (its rule cache goes with it): `filter_for` for that workspace is
    /// then exactly [`ExportGuard::filter`]. Absent profile: no-op.
    pub fn clear_profile(&self, workspace: &str) {
        self.profiles.write().unwrap_or_else(|e| e.into_inner()).remove(workspace);
    }

    /// [`ExportGuard::filter`] under the profile of `scope.workspace`: installation floor, workspace, client, user,
    /// each only tightening. A workspace without a profile gets exactly `filter`. A rule that cannot produce a value
    /// fitting the field drops it (`rule`, or `seal` for a failed encryption); a raw value never leaves instead.
    /// On the resource signal the workspace's static attributes are added after filtering.
    pub fn filter_for(&self, signal: &str, attrs: &Map<String, Value>, scope: &Scope) -> Map<String, Value> {
        let compiled = self.profiles.read().unwrap_or_else(|e| e.into_inner()).get(scope.workspace).cloned();
        let Some(compiled) = compiled else { return self.filter(signal, attrs) };
        let resolved = compiled.resolved(&self.catalog, scope.client, scope.user);
        let mut out = Map::new();
        for (k, v) in attrs {
            if v.is_null() {
                continue;
            }
            let Some(f) = self.catalog.field(signal, k) else {
                self.drop_field(signal, "uncatalogued", "uncatalogued");
                continue;
            };
            match resolved.get(&format!("{signal}:{k}")).cloned().flatten() {
                None => self.legacy_field(signal, k, f, v, &mut out),
                Some(r) => self.apply_rule(signal, k, f, v, &r, scope, &compiled.set, &mut out),
            }
        }
        if signal == "resource" {
            for (k, v) in &compiled.set.extra_attributes {
                out.entry(k.clone()).or_insert_with(|| Value::from(v.clone()));
            }
        }
        out
    }

    #[allow(clippy::too_many_arguments)]
    fn apply_rule(&self, signal: &str, k: &str, f: &Field, v: &Value, r: &Rule, scope: &Scope, set: &RuleSet,
                  out: &mut Map<String, Value>) {
        if f.export_class == "local_only" {
            return self.drop_field(signal, k, "local_only");
        }
        if !self.allows_level(f.level) {
            return;
        }
        if !rule_applies_on(signal, r.action) {
            return self.drop_field(signal, k, "rule");
        }
        let value = match r.action {
            Action::Redact => {
                // a restricted field left out counts as it does with no rule; other redactions are a choice
                if f.export_class == "restricted" {
                    self.drop_field(signal, k, "local_only");
                }
                return;
            }
            Action::Pass => {
                if f.export_class != "public" {
                    return self.drop_field(signal, k, "rule");
                }
                return self.legacy_field(signal, k, f, v, out);
            }
            Action::Pseudonymize => {
                let key = self.key.as_deref().and_then(|k| <&[u8; KEY_LEN]>::try_from(k).ok());
                match (key, rule_text(v)) {
                    (None, _) => return self.drop_field(signal, k, "no_key"),
                    (Some(_), None) => return self.drop_field(signal, k, "kind"),
                    (Some(key), Some(t)) => Value::from(crate::keys::pseudonymize(
                        key,
                        scope.workspace,
                        r.params.epoch.unwrap_or(Epoch::None),
                        scope.at_ms,
                        &t,
                    )),
                }
            }
            Action::Encrypt => {
                let rec = r.params.recipient.as_deref().and_then(|id| set.recipients.iter().find(|x| x.key_id == id));
                let (Some(rec), Some(t)) = (rec, rule_text(v)) else { return self.drop_field(signal, k, "rule") };
                match crate::seal::seal(&t, rec) {
                    Ok(tok) => Value::from(tok),
                    Err(_) => return self.drop_field(signal, k, "seal"),
                }
            }
            Action::Mask => {
                let Some(s) = v.as_str() else { return self.drop_field(signal, k, "rule") };
                let m = mask_ends(s, r.params.keep_first.unwrap_or(0), r.params.keep_last.unwrap_or(0));
                if !mask_conforms(&self.catalog, f, &m) {
                    return self.drop_field(signal, k, "rule");
                }
                Value::from(m)
            }
            Action::Generalize => {
                let g = match (v.as_f64(), r.params.number_bucket) {
                    (Some(x), Some(b)) => generalize_num(x, b).filter(|g| g.is_finite()),
                    _ => None,
                };
                let value = match (g, f.kind) {
                    (Some(g), "int") if g.fract() == 0.0 && g.abs() < 9.0e15 => Value::from(g as i64),
                    (Some(g), "float") => Value::from(g),
                    _ => return self.drop_field(signal, k, "rule"),
                };
                let (ok, checked) = validate(&self.catalog, f, &value);
                if !ok || checked != value {
                    return self.drop_field(signal, k, "rule");
                }
                value
            }
        };
        out.insert(k.to_string(), value);
    }

    /// Counts a batch of `signal` records lost to a panic (field [`RECORDS_FIELD`], reason `panic`). Hosts call it
    /// when they catch a panic at the binding boundary, so the loss shows in `cc.otel.dropped` instead of raising.
    pub fn count_panic(&self, signal: &str) {
        self.drop_field(signal, RECORDS_FIELD, "panic");
    }

    /// Test hook for the bindings' fail-open paths: panics while holding the drop-count lock (later calls must
    /// survive the poisoned lock).
    #[doc(hidden)]
    pub fn debug_panic_in_lock(&self) {
        let _d = self.dropped.lock().unwrap_or_else(|e| e.into_inner());
        panic!("cc-telemetry: test panic");
    }

    /// `(signal, field, reason, count)` dropped since the last call (hosts turn them into `cc.otel.dropped`).
    pub fn take_dropped(&self) -> Vec<(String, String, String, u64)> {
        let mut d = self.dropped.lock().unwrap_or_else(|e| e.into_inner());
        std::mem::take(&mut *d).into_iter().map(|((s, n, r), c)| (s, n, r, c)).collect()
    }
}
