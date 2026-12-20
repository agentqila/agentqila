# {{name}} (Rust)

This tier is a note: write the server in any language. The contract is plain HTTP and JSON.

1. Copy `cc-extension.json` (it is the same manifest as the Python template).
2. Implement `GET /v1/health` and `POST /v1/event` as described in the "Build a connector" guide: verify
   `X-CC-Signature = "v1=" + hex(HMAC-SHA256(secret, timestamp + "." + call_id + "." + body))` (Rust: the `hmac` and `sha2`
   crates, `verify_slice` for the constant-time compare), reject a stale timestamp, answer `{"ok": true}`.
3. Run `cc ext test .` against your server until the conformance suite passes.
