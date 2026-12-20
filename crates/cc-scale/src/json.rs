//! JSON text in and out for the bindings (Python `_core.scale_*`, Node `scale*`): one place that parses and prints,
//! so both hosts answer byte-identically. Every parse refuses unknown fields; errors are [`Error`] codes that never
//! echo the input.
use crate::{freshness, gauge, quota, schema, single_use, window, Error, View};
use serde::Serialize;

fn to_text<T: Serialize>(v: &T) -> String {
    // Serializing these plain structs cannot fail; an empty object is the total fallback.
    serde_json::to_string(v).unwrap_or_else(|_| "{}".to_string())
}

fn parse<'a, T: serde::Deserialize<'a>>(text: &'a str) -> Result<T, Error> {
    serde_json::from_str(text).map_err(|_| Error::BadInput)
}

/// A limit given as a signed host integer: negative counts as 0 (refuse).
pub fn limit_of(limit: i64) -> u64 {
    u64::try_from(limit).unwrap_or(0)
}

/// A view as `{count, limit, mode}`.
pub fn view_text(v: &View) -> String {
    to_text(v)
}

/// [`window::Book::take_deltas`] as `[{scope, key, window_start, delta}]`.
pub fn window_take_deltas(b: &window::Book) -> String {
    to_text(&b.take_deltas())
}

/// [`window::Book::restore_deltas`] from `[{scope, key, window_start, delta}]`.
pub fn window_restore_deltas(b: &window::Book, deltas: &str) -> Result<(), Error> {
    let d: Vec<window::Delta> = parse(deltas)?;
    b.restore_deltas(&d)
}

/// [`window::Book::set_shared`] from `{live, totals: [{scope, key, window_start, total}]}`.
pub fn window_set_shared(b: &window::Book, shared: &str, read_at: f64) -> Result<(), Error> {
    let s: window::Shared = parse(shared)?;
    b.set_shared(&s, read_at)
}

/// [`gauge::Book::current`] as `[{scope, key, value}]`.
pub fn gauge_current(b: &gauge::Book) -> String {
    to_text(&b.current())
}

/// [`gauge::Book::set_shared`] from `{replica, live: [ids], rows: [{scope, key, replica, value}]}`.
pub fn gauge_set_shared(b: &gauge::Book, shared: &str, read_at: f64) -> Result<(), Error> {
    let s: gauge::Shared = parse(shared)?;
    b.set_shared(&s, read_at)
}

/// [`schema::plan`] from `{db_version, code_version, auto_migrate, baseline_current?}`, as `{action, from, to, pending}`.
pub fn schema_plan(inputs: &str) -> Result<String, Error> {
    let i: schema::Inputs = parse(inputs)?;
    Ok(to_text(&schema::plan(&i)?))
}

/// [`freshness::decide`] from the gate inputs, as `{action, stale}`.
pub fn freshness(inputs: &str) -> Result<String, Error> {
    let i: freshness::Inputs = parse(inputs)?;
    Ok(to_text(&freshness::decide(&i)))
}

/// [`single_use::decide`] with the shared outcome named (`inserted`, `conflict`, `error`, `timeout`, `skipped`); the
/// outcome's name (`admit`, `replay`, `unavailable`). An unknown name is [`Error::BadInput`] (the host then refuses).
pub fn single_use_decide(local_hit: bool, shared: &str) -> Result<&'static str, Error> {
    let s: single_use::Shared = serde_json::from_value(serde_json::Value::String(shared.to_string()))
        .map_err(|_| Error::BadInput)?;
    Ok(match single_use::decide(local_hit, s) {
        single_use::Outcome::Admit => "admit",
        single_use::Outcome::Replay => "replay",
        single_use::Outcome::Unavailable => "unavailable",
    })
}

/// [`single_use::digest`] as 32 hex characters.
pub fn single_use_digest(key_hex: &str, kind: &str, value: &str) -> Result<String, Error> {
    let key = single_use::key_from_hex(key_hex)?;
    let kind = single_use::Kind::parse(kind)?;
    Ok(single_use::to_hex(&single_use::digest(&key, kind, value.as_bytes())))
}

/// [`single_use::derive_key`] as 64 hex characters.
pub fn single_use_derive_key(checkpoint_key_hex: &str) -> Result<String, Error> {
    let key = single_use::key_from_hex(checkpoint_key_hex)?;
    Ok(single_use::to_hex(&single_use::derive_key(&key)))
}

/// [`single_use::fingerprint`] (8 hex characters).
pub fn single_use_fingerprint(key_hex: &str) -> Result<String, Error> {
    Ok(single_use::fingerprint(&single_use::key_from_hex(key_hex)?))
}

/// [`single_use::conversation_digest`] under a 64-hex key (16 hex characters).
pub fn conversation_digest(key_hex: &str, workspace: &str, conversation: &str) -> Result<String, Error> {
    Ok(single_use::conversation_digest(&single_use::key_from_hex(key_hex)?, workspace, conversation))
}

/// [`quota::facts`] as `{workspace_requests_per_min, workspace_active_streams}` (negative totals count as 0).
pub fn quota_facts(window_total: i64, gauge_total: i64) -> String {
    to_text(&quota::facts(limit_of(window_total), limit_of(gauge_total)))
}

/// [`quota::check`] from the facts and `{rpm, streams}` (nulls: none), as `{"decision": "allow"}` or
/// `{"decision": "over", "quota", "retry_after"}`.
pub fn quota_check(facts: &str, limits: &str, streaming: bool, now: f64) -> Result<String, Error> {
    let f: quota::Facts = parse(facts)?;
    let l: quota::Limits = parse(limits)?;
    Ok(to_text(&quota::check(&f, &l, streaming, now)))
}
