//! Node.js binding of governed telemetry (`cc-telemetry`): glue only. Attribute sets, records and request bodies cross
//! as JSON text and every decision is made in Rust; `sdk/nodejs/telemetry.js` turns the text into objects. The raw
//! HMAC is never exposed: pseudonyms come only from a guard (`TelemetryGuard.pseudonym`, `filter`).
//!
//! The same safe defaults as the Python binding: every entry point runs under catch_unwind, and a panic gives the
//! answer that exports nothing: empty records carrying a counted `cc.otel.dropped{cc.reason="panic"}`, an empty
//! attribute set (counted), `false`, `null` or `"other"`; the classifier, tracker and allow-rule policy give an
//! empty classification, `"other"`, `""`, `null`, `[null, null]` or `false`, each counted in
//! `telemetryBindingPanics`. Constructors and catalog renderers, which have no safe default, throw `engine_error`.
//! The guard and tracker are not poisoned by a panic: their locks recover by design (the drop counts and the LRU
//! are only ever added to), and every call after a panic still exports only what the catalog allows.
use cc_telemetry::catalog::{Catalog, Facts};
use cc_telemetry::classify::{classify, client_version, command_class, default_patterns, Classification};
use cc_telemetry::guard::{bounded_tool, conforms, model_name, ExportGuard, Scope};
use cc_telemetry::rules::{self, Floor, Profile};
use cc_telemetry::records::{build_firings, build_request, panicked, Records, RequestFacts};
use cc_telemetry::tracker::DecisionTracker;
use cc_telemetry::{datasheet, safety};
use napi::bindgen_prelude::Buffer;
use napi::{Error, Result, Status};
use napi_derive::napi;
use serde_json::{json, Map, Value};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};

/// Token for `TelemetryGuard.armTestPanic` (tests only: a call without it cannot arm the hook by accident).
const TEST_PANIC_TOKEN: &str = "cc-telemetry: panic on the next guard call (tests only)";

/// Token for `telemetryArmClassifyPanic` (tests only).
const CLASSIFY_PANIC_TOKEN: &str = "cc-telemetry: panic on the next classify call (tests only)";

/// Armed by `telemetryArmClassifyPanic`: the next `telemetryClassify` panics inside its shield.
static CLASSIFY_TEST_PANIC: AtomicBool = AtomicBool::new(false);

/// Panics caught in the classifier / tracker / policy entry points (no guard to count them against).
static BINDING_PANICS: AtomicU64 = AtomicU64::new(0);

/// `f()`, or `fallback()` when it panics.
fn shield<T>(f: impl FnOnce() -> T, fallback: impl FnOnce() -> T) -> T {
    catch_unwind(AssertUnwindSafe(f)).unwrap_or_else(|_| fallback())
}

/// `f()`, or `fallback()` when it panics, counted in [`BINDING_PANICS`].
fn shield_counted<T>(f: impl FnOnce() -> T, fallback: impl FnOnce() -> T) -> T {
    shield(f, || {
        BINDING_PANICS.fetch_add(1, Ordering::Relaxed);
        fallback()
    })
}

fn engine_error() -> Error {
    Error::new(Status::GenericFailure, "engine_error".to_string())
}

/// `f()`, or `engine_error` when it panics (calls with no safe default).
fn shield_err<T>(f: impl FnOnce() -> Result<T>) -> Result<T> {
    catch_unwind(AssertUnwindSafe(f)).unwrap_or_else(|_| Err(engine_error()))
}

fn facts(json: &str) -> Result<Facts> {
    serde_json::from_str(json).map_err(|_| Error::new(Status::InvalidArg, "invalid telemetry facts".to_string()))
}

/// JSON text as a value (`null` when it does not parse: the callers treat that as an absent input).
fn value(json: &str) -> Value {
    serde_json::from_str(json).unwrap_or(Value::Null)
}

fn map_of(json: &str) -> Map<String, Value> {
    match value(json) {
        Value::Object(m) => m,
        _ => Map::new(),
    }
}

/// A one-error `{field, code}` list as JSON text (the shape `set_profile` answers; the Python binding's `err_json`).
fn err_json(code: &str) -> String {
    json!([{ "field": Value::Null, "code": code }]).to_string()
}

fn rule_errors_json(e: &[rules::RuleError]) -> String {
    Value::Array(e.iter().map(|e| json!({ "field": e.field, "code": e.code })).collect()).to_string()
}

fn text<T: serde::Serialize>(v: &T) -> String {
    serde_json::to_string(v).unwrap_or_else(|_| "null".to_string())
}

/// `ExportGuard` over the catalog built from `factsJson` (`{"components": [...], "actions": [...]}`).
#[napi(js_name = "TelemetryGuard")]
pub struct NodeTelemetryGuard {
    inner: ExportGuard,
    test_panic: AtomicBool,
}

impl NodeTelemetryGuard {
    /// An armed test hook panics here, inside the guard's lock (callers run it inside their shield).
    fn maybe_test_panic(&self) {
        if self.test_panic.swap(false, Ordering::SeqCst) {
            self.inner.debug_panic_in_lock();
        }
    }

    /// Records built by `f`, or (on a panic) empty records with the panic counted against `signal`.
    fn records(&self, signal: &str, f: impl FnOnce() -> Records) -> String {
        let r = shield(
            || {
                self.maybe_test_panic();
                f()
            },
            || shield(|| panicked(&self.inner, signal), Records::default),
        );
        text(&r)
    }
}

#[napi]
impl NodeTelemetryGuard {
    /// `new TelemetryGuard(factsJson, level = "info", key?)`: an unknown level reads as info; a key that is not
    /// exactly 32 bytes is no key (pseudonymized fields are then dropped, never sent in clear).
    #[napi(constructor)]
    pub fn new(facts_json: String, level: Option<String>, key: Option<Buffer>) -> Result<Self> {
        shield_err(|| {
            let cat = Catalog::new(&facts(&facts_json)?);
            Ok(NodeTelemetryGuard {
                inner: ExportGuard::new(cat, level.as_deref().unwrap_or("info"), key.map(|k| k.to_vec())),
                test_panic: AtomicBool::new(false),
            })
        })
    }

    /// Tests only: the next `filter` / `buildRequest` / `buildFirings` call panics inside the guard's lock. Needs
    /// the exact token, so nothing arms it by accident.
    #[napi]
    pub fn arm_test_panic(&self, token: String) -> Result<()> {
        if token != TEST_PANIC_TOKEN {
            return Err(Error::new(Status::InvalidArg, "not a test".to_string()));
        }
        self.test_panic.store(true, Ordering::SeqCst);
        Ok(())
    }

    #[napi(getter)]
    pub fn level(&self) -> &'static str {
        self.inner.level()
    }

    #[napi(getter)]
    pub fn pseudonyms_enabled(&self) -> bool {
        self.inner.pseudonyms_enabled()
    }

    #[napi(getter)]
    pub fn dropped_total(&self) -> i64 {
        i64::try_from(self.inner.dropped_total()).unwrap_or(i64::MAX)
    }

    #[napi]
    pub fn allows_level(&self, level: String) -> bool {
        shield(|| self.inner.allows_level(&level), || false)
    }

    /// The attributes of `attrsJson` (an object) that may leave on `signal`, as JSON text (`{}` on a panic,
    /// counted; `{}` for anything that is not an object).
    #[napi]
    pub fn filter(&self, signal: String, attrs_json: String) -> String {
        let out = shield(
            || {
                self.maybe_test_panic();
                self.inner.filter(&signal, &map_of(&attrs_json))
            },
            || {
                shield(|| self.inner.count_panic(&signal), || ());
                Map::new()
            },
        );
        text(&out)
    }

    /// `filter` under the profile of `workspace`, narrowed for `client` and `user` (tighten only). A workspace
    /// without a profile gets exactly `filter`. Same panic shield as `filter`; the same answer as the Python binding.
    #[napi]
    pub fn filter_for(&self, signal: String, attrs_json: String, workspace: String, client: Option<String>,
                      user: Option<String>, at_ms: Option<i64>) -> String {
        let at_ms = at_ms.and_then(|t| u64::try_from(t).ok()).unwrap_or(0);
        let out = shield(
            || {
                self.maybe_test_panic();
                self.inner.filter_for(&signal, &map_of(&attrs_json),
                    &Scope { workspace: &workspace, client: client.as_deref(), user: user.as_deref(), at_ms })
            },
            || {
                shield(|| self.inner.count_panic(&signal), || ());
                Map::new()
            },
        );
        text(&out)
    }

    /// Installs `profileJson` for `workspace` under the installation floor `floorJson`
    /// (`{"level", "works_council", "disabled"}`). Returns the JSON list of `{field, code}` errors; `"[]"` when
    /// installed. An invalid profile leaves the previous one in place. A panic is reported as an error.
    #[napi]
    pub fn set_profile(&self, workspace: String, profile_json: String, floor_json: String) -> String {
        shield(
            || match (serde_json::from_str::<Profile>(&profile_json), serde_json::from_str::<Floor>(&floor_json)) {
                (Ok(p), Ok(f)) => match self.inner.set_profile_with_floor(&workspace, p, &f) {
                    Ok(()) => "[]".to_string(),
                    Err(e) => rule_errors_json(&e),
                },
                (Err(_), _) => err_json("invalid_profile"),
                (_, Err(_)) => err_json("invalid_floor"),
            },
            || err_json("panic"),
        )
    }

    /// Removes the profile installed for `workspace` (it then gets the installation floor only).
    #[napi]
    pub fn clear_profile(&self, workspace: String) {
        shield(|| self.inner.clear_profile(&workspace), || ());
    }

    /// The 16-hex pseudonym a pseudonymized field of `value` is exported as; null without a 32-byte key.
    #[napi]
    pub fn pseudonym(&self, value: String) -> Option<String> {
        shield(|| self.inner.pseudonym(&value), || None)
    }

    /// `[[signal, field, reason, count]]` dropped since the last call, as JSON text.
    #[napi]
    pub fn take_dropped(&self) -> String {
        text(&shield(|| self.inner.take_dropped(), Vec::new))
    }

    /// True when `valueJson` is something the guard could have exported for the field.
    #[napi]
    pub fn conforms(&self, signal: String, name: String, value_json: String) -> bool {
        shield(
            || self.inner.catalog.field(&signal, &name).is_some_and(|f| conforms(&self.inner.catalog, f, &value(&value_json))),
            || false,
        )
    }

    /// Records (`{"spans", "metrics", "logs"}`, JSON text) of one finished request; `factsJson` is a RequestFacts
    /// object. Throws `invalid request facts` for facts that do not read; a panic while reading them gives the same
    /// empty records with a counted `panic` drop as one while building.
    #[napi]
    pub fn build_request(&self, facts_json: String) -> Result<String> {
        let read = catch_unwind(AssertUnwindSafe(|| {
            self.maybe_test_panic(); // the hook fires on the facts read, the first step of a request's records
            serde_json::from_str::<RequestFacts>(&facts_json)
        }));
        let f = match read {
            Ok(r) => r.map_err(|_| Error::new(Status::InvalidArg, "invalid request facts".to_string()))?,
            Err(_) => return Ok(text(&shield(|| panicked(&self.inner, "span"), Records::default))),
        };
        Ok(self.records("span", || build_request(&self.inner, &f)))
    }

    /// Records (JSON text) of a batch of guard firings (engine Outcome / Decision `firings`, a JSON array).
    #[napi]
    pub fn build_firings(&self, firings_json: String, at: f64, ids_json: Option<String>) -> String {
        self.records("log_attr", || {
            let fs = match value(&firings_json) {
                Value::Array(a) => a,
                _ => Vec::new(),
            };
            let ids = ids_json.as_deref().map(value).unwrap_or(Value::Null);
            build_firings(&self.inner, &fs, at, &ids)
        })
    }
}

/// The catalog as JSON text. Throws for facts that do not read.
#[napi]
pub fn telemetry_catalog_json(facts_json: String) -> Result<String> {
    shield_err(|| Ok(Catalog::new(&facts(&facts_json)?).to_json().to_string()))
}

/// A model name as exported (`other` on a panic).
#[napi]
pub fn telemetry_model_name(name: String) -> String {
    shield(|| model_name(&name), || "other".to_string())
}

/// A tool name as exported (`other` on a panic).
#[napi]
pub fn telemetry_bounded_tool(name: String) -> String {
    shield(|| bounded_tool(&name), || "other".to_string())
}

/// The data sheet (`md`, the default, or `json`).
#[napi]
pub fn telemetry_datasheet(facts_json: String, fmt: Option<String>) -> Result<String> {
    shield_err(|| {
        let cat = Catalog::new(&facts(&facts_json)?);
        Ok(if fmt.as_deref() == Some("json") { datasheet::render_json(&cat) } else { datasheet::render_md(&cat) })
    })
}

/// A Bash command's class (`other` on a panic).
#[napi]
pub fn telemetry_command_class(command: String) -> String {
    shield_counted(|| command_class(&command), || "other".to_string())
}

/// The client version from a User-Agent (`""` on a panic).
#[napi]
pub fn telemetry_client_version(user_agent: String) -> String {
    shield_counted(|| client_version(&user_agent), String::new)
}

/// The `permissions.allow` entry for (tool, class), or null (never suggested; also on a panic). The policy is
/// allowlist-only and lives in Rust (`cc_telemetry::safety::allow_entry`); hosts never extend it.
#[napi]
pub fn telemetry_allow_entry(tool: String, cls: String) -> Option<String> {
    shield_counted(|| safety::allow_entry(&tool, &cls), || None)
}

/// The policy lists as JSON text, for display only (`allowEntry` is the only gate).
#[napi]
pub fn telemetry_safety_lists() -> Result<String> {
    shield_err(|| {
        Ok(json!({
            "classes": &safety::NEVER_SUGGEST_CLASSES[..],
            "tools": &safety::NEVER_SUGGEST_TOOLS[..],
            "no_prompt": &safety::NO_PROMPT_TOOLS[..],
            "mcp_read_verbs": &safety::MCP_READ_VERBS[..],
            "suggestible_classes": &safety::SUGGESTIBLE_CLASSES[..],
            "suggestible_tools": &safety::SUGGESTIBLE_TOOLS[..],
            "mcp_deny_words": &safety::MCP_DENY_WORDS[..],
        })
        .to_string())
    })
}

/// Classifies the tool results of `bodyJson`'s newest user turn: JSON text
/// `{"decisions", "unclassified_errors", "interrupted", "unclassified"}`; the empty classification for a body that
/// does not parse or on a panic (the panic counted in `telemetryBindingPanics`).
#[napi]
pub fn telemetry_classify(body_json: String, client: Option<String>, version: Option<String>, keep_unclassified: Option<bool>) -> String {
    let c = shield_counted(
        || {
            if CLASSIFY_TEST_PANIC.swap(false, Ordering::SeqCst) {
                panic!("cc-telemetry: test panic in classify");
            }
            let body = value(&body_json);
            classify(
                &&body,
                client.as_deref().unwrap_or("claude_code"),
                version.as_deref().unwrap_or(""),
                default_patterns(),
                keep_unclassified.unwrap_or(false),
            )
        },
        Classification::default,
    );
    text(&c)
}

/// Tests only: the next `telemetryClassify` call panics inside its shield. Needs the exact token.
#[napi]
pub fn telemetry_arm_classify_panic(token: String) -> Result<()> {
    if token != CLASSIFY_PANIC_TOKEN {
        return Err(Error::new(Status::InvalidArg, "not a test".to_string()));
    }
    CLASSIFY_TEST_PANIC.store(true, Ordering::SeqCst);
    Ok(())
}

/// Panics caught so far in the classifier, tracker and policy entry points.
#[napi]
pub fn telemetry_binding_panics() -> i64 {
    i64::try_from(BINDING_PANICS.load(Ordering::Relaxed)).unwrap_or(i64::MAX)
}

/// Per-conversation gap and dedupe state (bounded LRU, thread-safe). A panic gives `[null, null]` / `false`.
#[napi(js_name = "DecisionTracker")]
pub struct NodeDecisionTracker {
    inner: DecisionTracker,
}

#[napi]
impl NodeDecisionTracker {
    /// `new DecisionTracker(maxConversations = 4096, maxIds = 256)`.
    #[napi(constructor)]
    pub fn new(max_conversations: Option<u32>, max_ids: Option<u32>) -> Result<Self> {
        shield_err(|| {
            Ok(NodeDecisionTracker {
                inner: DecisionTracker::new(max_conversations.unwrap_or(4096) as usize, max_ids.unwrap_or(256) as usize),
            })
        })
    }

    /// A tool-using response of `conv` ended at `at` (epoch s); `requestId` proposed the calls answered next.
    #[napi]
    pub fn response_done(&self, conv: String, request_id: String, at: f64) {
        shield_counted(|| self.inner.response_done(&conv, &request_id, at), || ())
    }

    /// `[gap ms | null, previous request id | null]` (JSON text) from the conversation's previous tool-using response
    /// end to `arrival`.
    #[napi]
    pub fn lookup(&self, conv: String, arrival: f64) -> String {
        text(&shield_counted(|| self.inner.lookup(&conv, arrival), || (None, None)))
    }

    /// True when `toolUseId` was already classified in `conv`; otherwise remembers it and returns false.
    #[napi]
    pub fn seen(&self, conv: String, tool_use_id: String) -> bool {
        shield_counted(|| self.inner.seen(&conv, &tool_use_id), || false)
    }
}

/// The canonical, content-free decision JSON of a request's steps (`cc_telemetry::decision`). Throws on bad input.
#[napi]
pub fn telemetry_decision_summary(steps_json: String) -> Result<String> {
    shield_err(|| Ok(cc_telemetry::decision::decision_summary(&steps_json)))?
        .map_err(|e| Error::new(Status::InvalidArg, e))
}

/// The decision-summary input of one request (`cc_telemetry::decision::decision_steps`): JSON text of the identity
/// (object or null) and of the trace steps -> JSON text of `[{component, action, detail?}]`. Throws on bad input.
#[napi]
pub fn telemetry_decision_steps(identity_json: String, steps_json: String) -> Result<String> {
    shield_err(|| Ok(cc_telemetry::decision::decision_steps(&identity_json, &steps_json)))?
        .map_err(|e| Error::new(Status::InvalidArg, e))
}
