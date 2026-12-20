//! Node.js binding of the provider profile registry (`cc_policy::providers`): glue only, the same surface as the
//! Python binding (`crates/cc-python/src/providers.rs`).
use napi::{Error, Result, Status};
use napi_derive::napi;

/// What `target` (a base URL or a host) is, as JSON: `{"status": "profile"|"local"|"disabled"|"unknown"|"invalid", ...}`.
#[napi]
pub fn providers_detect(target: String) -> String {
    cc_policy::providers::detect_json(&target)
}

/// The refusal code for a call to `target` (`unsupported_provider`, `provider_disabled`) or `null` when it may be
/// forwarded: a listed provider or a host that cannot leave the machine.
#[napi]
pub fn providers_check(target: String) -> Option<String> {
    cc_policy::providers::check_target(&target).map(str::to_string)
}

/// Offers an operator table (JSON or YAML text). Returns the content-free audit as JSON; the previous table stays in
/// force when `ok` is false.
#[napi]
pub fn providers_load(text: String) -> String {
    cc_policy::providers::load(&text).to_json()
}

/// [`providers_load`] from a file path.
#[napi]
pub fn providers_load_file(path: String) -> String {
    cc_policy::providers::load_file(&path).to_json()
}

/// The effective table (built-in plus operator rows, each with its source) as JSON.
#[napi]
pub fn providers_effective() -> String {
    cc_policy::providers::effective_json()
}

/// The audit of the last load as JSON, or `null` when no operator table was ever offered.
#[napi]
pub fn providers_audit() -> Option<String> {
    cc_policy::providers::last_audit().map(|a| a.to_json())
}

/// Back to the built-in table (tests).
#[napi]
pub fn providers_reset() {
    cc_policy::providers::reset();
}

/// The `cc_llm_usage` row (JSON) of a usage object read through provider profile `profile`. Throws `bad_profile` or
/// `bad_usage`.
#[napi]
pub fn usage_row_profile(profile: String, model: String, usage_json: String) -> Result<String> {
    cc_rules::cost::usage_row_profile_json(&profile, &model, &usage_json).map_err(|e| Error::new(Status::InvalidArg, e))
}
