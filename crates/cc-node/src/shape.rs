//! Node.js binding of the request and reply slot walkers (`cc_shape`, C3 R3 CT3): glue only. The same surface as the
//! Python binding (`crates/cc-python/src/shape.rs`): JSON text through `cc_shape::json`; an invalid input throws the
//! fixed `cc_shape::json::Error` code (`bad_family`, `bad_body`, `bad_edits`), never the input.
use cc_shape::json as sj;
use napi::bindgen_prelude::Buffer;
use napi::{Error, Result, Status};
use napi_derive::napi;

fn err(e: sj::Error) -> Error {
    Error::new(Status::InvalidArg, e.code().to_string())
}

/// Every request text slot of `family` (`anthropic`, `openai_chat`, `openai_responses`): JSON `[{path, inner, role, source, typed,
/// tool_input, mode, text}]`.
#[napi]
pub fn shape_slots(family: String, body: String) -> Result<String> {
    sj::slots(&family, &body).map_err(err)
}

/// The slots compression visits (mode `compress`), in order.
#[napi]
pub fn shape_compress_slots(family: String, body: String) -> Result<String> {
    sj::compress_slots(&family, &body).map_err(err)
}

/// The slots scanned but never compressed (CT7).
#[napi]
pub fn shape_scan_only_slots(family: String, body: String) -> Result<String> {
    sj::scan_only_slots(&family, &body).map_err(err)
}

/// What the request secret guard reads (every slot).
#[napi]
pub fn shape_guard_pieces(family: String, body: String) -> Result<String> {
    sj::guard_pieces(&family, &body).map_err(err)
}

/// What request moderation reads.
#[napi]
pub fn shape_moderation_pieces(family: String, body: String) -> Result<String> {
    sj::moderation_pieces(&family, &body).map_err(err)
}

/// What the request PII vault tokenizes.
#[napi]
pub fn shape_vault_slots(family: String, body: String) -> Result<String> {
    sj::vault_slots(&family, &body).map_err(err)
}

/// Every text slot of a whole reply (CT9).
#[napi]
pub fn shape_reply_slots(family: String, reply: String) -> Result<String> {
    sj::reply_slots(&family, &reply).map_err(err)
}

/// The output items of a Responses reply the walker does not know (RA20): JSON `[{index, item}]`.
#[napi]
pub fn shape_reply_unknown_items(reply: String) -> Result<String> {
    sj::reply_unknown_items(&reply).map_err(err)
}

/// The annotations of a Responses reply after its text changed (RA21), `mode` `rebase` or `drop`.
#[napi]
pub fn shape_rebase_annotations(before: String, after: String, mode: String) -> Result<String> {
    sj::rebase_annotations(&before, &after, &mode).map_err(err)
}

/// The request's tool starts and results (CT18).
#[napi]
pub fn shape_tool_events(family: String, body: String) -> Result<String> {
    sj::tool_events(&family, &body).map_err(err)
}

/// The JSON value the conversation key hashes (CT17).
#[napi]
pub fn shape_conversation_key_input(family: String, body: String) -> Result<String> {
    sj::conversation_key_input(&family, &body).map_err(err)
}

/// Whether the request starts a turn.
#[napi]
pub fn shape_starts_turn(family: String, body: String) -> Result<bool> {
    sj::starts_turn(&family, &body).map_err(err)
}

/// The body with the moderation notice added to the last user message, as JSON.
#[napi]
pub fn shape_add_moderation_notice(family: String, body: String, text: String) -> Result<String> {
    sj::add_moderation_notice(&family, &body, &text).map_err(err)
}

/// Writes `[{path, inner?, text}]` into the body: JSON `{body, changed}`. Tool call arguments are re-serialised
/// (compact, key order kept) only when a value changed.
#[napi]
pub fn shape_set_slots(body: String, edits: String) -> Result<String> {
    sj::set_slots(&body, &edits).map_err(err)
}

/// The route of a request to the Responses API or the Conversations API item paths (RA1): `create`, `count`,
/// `retrieve`, `input_items`, `cancel`, `delete`, `conversation_items`, `unsupported` or `other`.
#[napi]
pub fn shape_route(method: String, path: String) -> String {
    sj::route(&method, &path)
}

/// The slots after the family's refusal rules (RA7): JSON `{ok: true, slots, unknown_fields}` or `{ok: false,
/// refused: {code, kind?}}`. Hosts call this first and use the infallible views only after it accepted the body.
#[napi]
pub fn shape_try_slots(family: String, body: String) -> Result<String> {
    sj::try_slots(&family, &body).map_err(err)
}

/// The Responses request facts and the workspace policy's verdict (RA10-RA17): JSON `{facts, refuse, force_store_off}`.
/// `policy` is `{server_history?, store?}` or empty; one that does not parse is an `InvalidArg` error (`bad_policy`).
#[napi]
pub fn responses_policy(body: String, policy: String, count: bool) -> Result<String> {
    sj::responses_policy(&body, &policy, count).map_err(err)
}

/// The `cc_llm_usage` row (JSON) of a provider usage object (RA32): `family` is `anthropic`, `openai_chat`,
/// `openai_responses` or empty (detect the shape).
#[napi]
pub fn usage_row(family: String, model: String, usage_json: String) -> Result<String> {
    cc_rules::cost::usage_row_json(&family, &model, &usage_json).map_err(|e| Error::new(Status::InvalidArg, e))
}

/// True when any JSON object in the raw request bytes repeats a key at any depth (C3 R4 follow-up): a Responses or
/// Conversations body with one is refused 400 `invalid_body`.
#[napi]
pub fn shape_has_duplicate_keys(body: Buffer) -> bool {
    cc_shape::dupkeys::has_duplicate_keys(&body)
}

/// A call's output tokens split into thinking, acting and answering (JSON); `blocks_json` carries the byte counts per
/// block type. Error `bad_blocks`.
#[napi]
pub fn split_output(family: String, usage_json: String, blocks_json: String) -> Result<String> {
    cc_rules::output_split::split_output_json(&family, &usage_json, &blocks_json).map_err(|e| Error::new(Status::InvalidArg, e))
}

/// The calling harness label of a User-Agent (a fixed set; never the raw value).
#[napi]
pub fn classify_harness(user_agent: String) -> String {
    cc_rules::output_split::classify_harness(&user_agent).to_string()
}

/// Sets this thread's unknown-items scope for the request it handles (decision W20): the client profile's policy
/// (`refuse` / `scan_and_forward`; anything else is `refuse`), its id and the User-Agent (only a sanitised version is
/// kept). The same call as the Python binding's `shape_unknown_items_scope`.
#[napi]
pub fn shape_unknown_items_scope(policy: String, client: String, user_agent: String) {
    let p = cc_shape::unknown_items::Policy::parse(&policy).unwrap_or_default();
    cc_shape::unknown_items::set_scope(p, &client, &user_agent);
}

/// The content-free unknown-items table (`/__cc_status.unknown_items`): JSON text.
#[napi]
pub fn shape_unknown_items_status() -> String {
    cc_shape::unknown_items::status().to_string()
}

/// Empties the unknown-items table (tests).
#[napi]
pub fn shape_unknown_items_reset() {
    cc_shape::unknown_items::reset();
}
