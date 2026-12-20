//! Node.js binding of the capabilities switchboard (`cc_policy::capabilities`): glue only, the same surface as the
//! Python binding (`crates/cc-python/src/capabilities.rs`).
use napi_derive::napi;

fn refusal(r: Option<cc_policy::capabilities::Refusal>) -> Option<String> {
    r.map(|r| r.to_json())
}

/// Offers one level's section (`install`, `org` or `workspace`) as JSON or YAML text; returns the audit as JSON.
#[napi]
pub fn capabilities_load(level: String, text: String) -> String {
    cc_policy::capabilities::load(&level, &text).to_json()
}

/// [`capabilities_load`] from a file path.
#[napi]
pub fn capabilities_load_file(level: String, path: String) -> String {
    cc_policy::capabilities::load_file(&level, &path).to_json()
}

/// Offers all three levels at once (JSON `{install, org, workspace}`).
#[napi]
pub fn capabilities_set_levels(levels_json: String) -> String {
    cc_policy::capabilities::set_levels(&levels_json).to_json()
}

/// Clears one level.
#[napi]
pub fn capabilities_clear(level: String) {
    cc_policy::capabilities::clear(&level);
}

/// Back to zero config and no plugins (tests).
#[napi]
pub fn capabilities_reset() {
    cc_policy::capabilities::reset();
}

/// The audit of the last offer as JSON, or `null`.
#[napi]
pub fn capabilities_audit() -> Option<String> {
    cc_policy::capabilities::last_audit().map(|a| a.to_json())
}

/// Stateless evaluation for the conformance fixture.
#[napi]
pub fn capabilities_evaluate(levels_json: String, ids_json: String) -> String {
    cc_policy::capabilities::evaluate_json(&levels_json, &ids_json)
}

/// The refusal (JSON) for capability `id`, or `null` when it is on.
#[napi]
pub fn capabilities_check(id: String) -> Option<String> {
    refusal(cc_policy::capabilities::check(&id))
}

/// The capability refusal for a call to `target`, or `null`.
#[napi]
pub fn capabilities_check_provider(target: String) -> Option<String> {
    refusal(cc_policy::capabilities::check_provider_target(&target))
}

/// The refusal for attaching framework helper `name`, or `null`.
#[napi]
pub fn capabilities_check_framework(name: String) -> Option<String> {
    refusal(cc_policy::capabilities::check_framework(&name))
}

/// The refusal for gateway `name`, or `null`.
#[napi]
pub fn capabilities_check_gateway(name: String) -> Option<String> {
    refusal(cc_policy::capabilities::check_gateway(&name))
}

/// The refusal for dashboard page `name`, or `null`.
#[napi]
pub fn capabilities_check_ui(name: String) -> Option<String> {
    refusal(cc_policy::capabilities::check_ui(&name))
}

/// The refusal for connector `kind`, or `null`.
#[napi]
pub fn capabilities_check_connector(kind: String) -> Option<String> {
    refusal(cc_policy::capabilities::check_connector(&kind))
}

/// Every id with its state and deciding level, as JSON.
#[napi]
pub fn capabilities_list() -> String {
    cc_policy::capabilities::list_json()
}

/// The decision for `id` with the rule that made it, as JSON.
#[napi]
pub fn capabilities_explain(id: String) -> String {
    cc_policy::capabilities::explain_json(&id)
}

/// Registers a plugin manifest (JSON); returns the audit as JSON.
#[napi]
pub fn capabilities_register_plugin(manifest_json: String) -> String {
    cc_policy::capabilities::register_plugin(&manifest_json).to_json()
}
