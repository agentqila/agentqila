//! Python binding of the request and reply slot walkers (`cc_shape`, C3 R3 CT3): glue only. JSON text crosses the
//! boundary through `cc_shape::json` (the same calls the Node binding makes); every walk is made in Rust and releases
//! the GIL. An invalid input raises `ValueError(code)` with a fixed `cc_shape::json::Error` code (`bad_family`,
//! `bad_body`, `bad_edits`), never the input; `cc_shape` does not panic.

// pyo3 0.22's #[pyfunction] expansion converts PyErr into PyErr on every PyResult return.
#![allow(clippy::useless_conversion)]

use cc_shape::json as sj;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

fn err(e: sj::Error) -> PyErr {
    PyValueError::new_err(e.code())
}

/// Every request text slot of `family` (`anthropic`, `openai_chat`, `openai_responses`): JSON `[{path, inner, role, source, typed,
/// tool_input, mode, text}]`.
#[pyfunction]
pub fn shape_slots(py: Python<'_>, family: &str, body: &str) -> PyResult<String> {
    py.detach(|| sj::slots(family, body)).map_err(err)
}

/// The slots compression visits (mode `compress`), in order.
#[pyfunction]
pub fn shape_compress_slots(py: Python<'_>, family: &str, body: &str) -> PyResult<String> {
    py.detach(|| sj::compress_slots(family, body)).map_err(err)
}

/// The slots scanned but never compressed (CT7).
#[pyfunction]
pub fn shape_scan_only_slots(py: Python<'_>, family: &str, body: &str) -> PyResult<String> {
    py.detach(|| sj::scan_only_slots(family, body)).map_err(err)
}

/// What the request secret guard reads (every slot).
#[pyfunction]
pub fn shape_guard_pieces(py: Python<'_>, family: &str, body: &str) -> PyResult<String> {
    py.detach(|| sj::guard_pieces(family, body)).map_err(err)
}

/// What request moderation reads.
#[pyfunction]
pub fn shape_moderation_pieces(py: Python<'_>, family: &str, body: &str) -> PyResult<String> {
    py.detach(|| sj::moderation_pieces(family, body)).map_err(err)
}

/// What the request PII vault tokenizes.
#[pyfunction]
pub fn shape_vault_slots(py: Python<'_>, family: &str, body: &str) -> PyResult<String> {
    py.detach(|| sj::vault_slots(family, body)).map_err(err)
}

/// Every text slot of a whole reply (CT9).
#[pyfunction]
pub fn shape_reply_slots(py: Python<'_>, family: &str, reply: &str) -> PyResult<String> {
    py.detach(|| sj::reply_slots(family, reply)).map_err(err)
}

/// The output items of a Responses reply the walker does not know (RA20): JSON `[{index, item}]`, `item` the notice
/// message item that replaces it.
#[pyfunction]
pub fn shape_reply_unknown_items(py: Python<'_>, reply: &str) -> PyResult<String> {
    py.detach(|| sj::reply_unknown_items(reply)).map_err(err)
}

/// The annotations of a Responses reply after its text changed (RA21), `mode` `rebase` (restored values) or `drop`
/// (replaced or withheld text): JSON `[{path, annotations}]` for the parts that changed.
#[pyfunction]
pub fn shape_rebase_annotations(py: Python<'_>, before: &str, after: &str, mode: &str) -> PyResult<String> {
    py.detach(|| sj::rebase_annotations(before, after, mode)).map_err(err)
}

/// The request's tool starts and results (CT18): JSON `[{kind: "start", message, id, name, input} | {kind:
/// "result", message, id, is_error}]`.
#[pyfunction]
pub fn shape_tool_events(py: Python<'_>, family: &str, body: &str) -> PyResult<String> {
    py.detach(|| sj::tool_events(family, body)).map_err(err)
}

/// The JSON value the conversation key hashes (CT17).
#[pyfunction]
pub fn shape_conversation_key_input(py: Python<'_>, family: &str, body: &str) -> PyResult<String> {
    py.detach(|| sj::conversation_key_input(family, body)).map_err(err)
}

/// Whether the request starts a turn.
#[pyfunction]
pub fn shape_starts_turn(py: Python<'_>, family: &str, body: &str) -> PyResult<bool> {
    py.detach(|| sj::starts_turn(family, body)).map_err(err)
}

/// The body with the moderation notice added to the last user message, as JSON.
#[pyfunction]
pub fn shape_add_moderation_notice(py: Python<'_>, family: &str, body: &str, text: &str) -> PyResult<String> {
    py.detach(|| sj::add_moderation_notice(family, body, text)).map_err(err)
}

/// Writes `[{path, inner?, text}]` into the body: JSON `{body, changed}`. Tool call arguments are re-serialised
/// (compact, key order kept, `ensure_ascii=False`) only when a value changed.
#[pyfunction]
pub fn shape_set_slots(py: Python<'_>, body: &str, edits: &str) -> PyResult<String> {
    py.detach(|| sj::set_slots(body, edits)).map_err(err)
}

/// The route of a request to the Responses API or the Conversations API item paths (RA1): `create`, `count`,
/// `retrieve`, `input_items`, `cancel`, `delete`, `conversation_items`, `unsupported` or `other`.
#[pyfunction]
pub fn shape_route(py: Python<'_>, method: &str, path: &str) -> String {
    py.detach(|| sj::route(method, path))
}

/// The slots after the family's refusal rules (RA7): JSON `{ok: true, slots, unknown_fields}` or `{ok: false,
/// refused: {code, kind?}}`. Hosts call this first and use the infallible views only after it accepted the body.
#[pyfunction]
pub fn shape_try_slots(py: Python<'_>, family: &str, body: &str) -> PyResult<String> {
    py.detach(|| sj::try_slots(family, body)).map_err(err)
}

/// The Responses request facts and the workspace policy's verdict (RA10-RA17): JSON `{facts, refuse, force_store_off}`.
/// `policy` is `{server_history?, store?}` or empty; one that does not parse raises `ValueError(bad_policy)`.
#[pyfunction]
pub fn responses_policy(py: Python<'_>, body: &str, policy: &str, count: bool) -> PyResult<String> {
    py.detach(|| sj::responses_policy(body, policy, count)).map_err(err)
}

/// The tool starts and results of a whole Responses reply (RA38), as `shape_tool_events`.
#[pyfunction]
pub fn responses_reply_tool_events(py: Python<'_>, reply: &str) -> PyResult<String> {
    py.detach(|| sj::responses_reply_tool_events(reply)).map_err(err)
}

/// The keys of a body's top-level `metadata` (C3 R4 Task 13 follow-up): a JSON array of strings.
#[pyfunction]
pub fn responses_metadata_keys(py: Python<'_>, body: &str) -> PyResult<String> {
    py.detach(|| sj::responses_metadata_keys(body)).map_err(err)
}

/// A Conversations write's walker view (C3 R4 Task 13): JSON `{view, refuse}`; `kind` is the path kind.
#[pyfunction]
pub fn responses_conversation_view(py: Python<'_>, kind: &str, body: &str) -> PyResult<String> {
    py.detach(|| sj::responses_conversation_view(kind, body)).map_err(err)
}

/// The built-in tool facts of a Responses body or reply (RA29, RA35): JSON `{builtin_calls, mcp_authorization_present,
/// mcp_server_ungoverned}`; `gateways` is a JSON array of MCP gateway base URLs or empty.
#[pyfunction]
#[pyo3(signature = (body, gateways=""))]
pub fn responses_builtin_facts(py: Python<'_>, body: &str, gateways: &str) -> PyResult<String> {
    py.detach(|| sj::responses_builtin_facts(body, gateways)).map_err(err)
}

/// A Responses create's run identity inputs (RA36): JSON `{conversation, previous_response_id, key_input, messages}`.
#[pyfunction]
pub fn responses_run_view(py: Python<'_>, body: &str) -> PyResult<String> {
    py.detach(|| sj::responses_run_view(body)).map_err(err)
}

/// True when any JSON object in the raw request bytes repeats a key at any depth (C3 R4 follow-up): a Responses or
/// Conversations body with one is refused 400 `invalid_body`.
#[pyfunction]
pub fn shape_has_duplicate_keys(py: Python<'_>, body: &[u8]) -> bool {
    py.detach(|| cc_shape::dupkeys::has_duplicate_keys(body))
}

/// Sets this thread's unknown-items scope for the request it handles (decision W20): the client profile's policy
/// (`refuse` / `scan_and_forward`; anything else is `refuse`), its id and the User-Agent (only a sanitised version is
/// kept). The proxy calls it on every request, so a reused thread never keeps the previous request's policy.
#[pyfunction]
pub fn shape_unknown_items_scope(policy: &str, client: &str, user_agent: &str) {
    let p = cc_shape::unknown_items::Policy::parse(policy).unwrap_or_default();
    cc_shape::unknown_items::set_scope(p, client, user_agent);
}

/// The content-free unknown-items table (`/__cc_status.unknown_items`): JSON text.
#[pyfunction]
pub fn shape_unknown_items_status() -> String {
    cc_shape::unknown_items::status().to_string()
}

/// Empties the unknown-items table (tests).
#[pyfunction]
pub fn shape_unknown_items_reset() {
    cc_shape::unknown_items::reset();
}

/// Add the shape functions to `_core`.
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(shape_slots, m)?)?;
    m.add_function(wrap_pyfunction!(shape_compress_slots, m)?)?;
    m.add_function(wrap_pyfunction!(shape_scan_only_slots, m)?)?;
    m.add_function(wrap_pyfunction!(shape_guard_pieces, m)?)?;
    m.add_function(wrap_pyfunction!(shape_moderation_pieces, m)?)?;
    m.add_function(wrap_pyfunction!(shape_vault_slots, m)?)?;
    m.add_function(wrap_pyfunction!(shape_reply_slots, m)?)?;
    m.add_function(wrap_pyfunction!(shape_reply_unknown_items, m)?)?;
    m.add_function(wrap_pyfunction!(shape_rebase_annotations, m)?)?;
    m.add_function(wrap_pyfunction!(shape_tool_events, m)?)?;
    m.add_function(wrap_pyfunction!(shape_conversation_key_input, m)?)?;
    m.add_function(wrap_pyfunction!(shape_starts_turn, m)?)?;
    m.add_function(wrap_pyfunction!(shape_add_moderation_notice, m)?)?;
    m.add_function(wrap_pyfunction!(shape_set_slots, m)?)?;
    m.add_function(wrap_pyfunction!(usage_row, m)?)?;
    m.add_function(wrap_pyfunction!(split_output, m)?)?;
    m.add_function(wrap_pyfunction!(classify_harness, m)?)?;
    m.add_function(wrap_pyfunction!(shape_route, m)?)?;
    m.add_function(wrap_pyfunction!(shape_has_duplicate_keys, m)?)?;
    m.add_function(wrap_pyfunction!(shape_try_slots, m)?)?;
    m.add_function(wrap_pyfunction!(shape_unknown_items_scope, m)?)?;
    m.add_function(wrap_pyfunction!(shape_unknown_items_status, m)?)?;
    m.add_function(wrap_pyfunction!(shape_unknown_items_reset, m)?)?;
    m.add_function(wrap_pyfunction!(responses_policy, m)?)?;
    m.add_function(wrap_pyfunction!(responses_run_view, m)?)?;
    m.add_function(wrap_pyfunction!(responses_reply_tool_events, m)?)?;
    m.add_function(wrap_pyfunction!(responses_builtin_facts, m)?)?;
    m.add_function(wrap_pyfunction!(responses_conversation_view, m)?)?;
    m.add_function(wrap_pyfunction!(responses_metadata_keys, m)?)?;
    Ok(())
}

/// The `cc_llm_usage` row (JSON) of a provider usage object (RA32): `family` is `anthropic`, `openai_chat`,
/// `openai_responses` or empty (detect the shape). Raises `ValueError(bad_family | bad_usage)`.
#[pyfunction]
pub fn usage_row(py: Python<'_>, family: &str, model: &str, usage_json: &str) -> PyResult<String> {
    py.detach(|| cc_rules::cost::usage_row_json(family, model, usage_json)).map_err(PyValueError::new_err)
}

/// A call's output tokens split into thinking, acting and answering (JSON). `blocks_json` carries the byte counts per
/// block type. Raises `ValueError(bad_blocks)`.
#[pyfunction]
pub fn split_output(py: Python<'_>, family: &str, usage_json: &str, blocks_json: &str) -> PyResult<String> {
    py.detach(|| cc_rules::output_split::split_output_json(family, usage_json, blocks_json)).map_err(PyValueError::new_err)
}

/// The calling harness label of a User-Agent (a fixed set; never the raw value).
#[pyfunction]
pub fn classify_harness(user_agent: &str) -> &'static str {
    cc_rules::output_split::classify_harness(user_agent)
}
