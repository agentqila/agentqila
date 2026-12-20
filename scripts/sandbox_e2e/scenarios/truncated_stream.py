"""truncated_stream (plan H7, D5, D10, D14): the upstream resets the stream before its terminal event.

Anthropic (no message_stop), Responses (no response.completed) and Chat Completions (no finish_reason, no [DONE]).
Each protocol first runs a POSITIVE CONTROL: a complete stream, whose usage row must be written today, so a missing
row in the truncated variant is the truncation gap, not a protocol the proxy never records. When a control shows
the proxy writes no row even for a complete stream (Chat on today's proxy, see the task-1 report), that protocol's
truncated row checks are skipped with that finding, and only what hardening owns is asserted (no invented terminal
event, one attempt).

Truncated call: the client never gets an invented terminal event; its usage row says response_ok=false (stored as
completion != 'complete'), completion=incomplete, termination=eof, and keeps the partial usage it saw (Anthropic:
message_start's input tokens; Responses / Chat, whose usage comes only at the end: partial or estimated). One
upstream attempt each."""
from . import _hardening as H

NAME = "truncated_stream"
DESCRIPTION = "upstream reset before message_stop / response.completed / [DONE]: incomplete, eof, partial kept"
REQUIRES = "hardening Tasks 7-8"
CAPABILITY = "completion"  # the /__cc_status section that task adds

TEXT = {"type": "text", "text": "abcdefghijkl", "chunks": 6}


def _now(ctx):
    return ctx.sql("SELECT now() AS t")[0]["t"]


def _rows_by_model(ctx, model, t0, timeout=15):
    return ctx.wait_rows("SELECT * FROM cc_llm_usage WHERE model=%s AND created_at >= %s", (model, t0),
                         timeout=timeout)


def _anthropic(ctx, truncate):
    c = ctx.claude()
    tag = "anthropic" + ("" if truncate else "-control")
    mark = H.marker(ctx, tag)
    reply = {"blocks": [dict(TEXT)], "usage": {"input_tokens": 40411 if truncate else 40401, "output_tokens": 25}}
    if truncate:
        reply["truncate_after"] = 5  # message_start, ping, content_block_start, 2 deltas
    ctx.fake.enqueue("messages", reply)
    rep = Reply.from_raw(c.messages([{"role": "user", "content": mark}], raw=True))
    H.one_attempt(ctx, ctx, "messages", mark)
    rows = ctx.wait_rows("SELECT * FROM cc_llm_usage WHERE run_id=%s", (c.session_id,), timeout=15)
    return rep, rows


def _responses(ctx, truncate):
    t0 = _now(ctx)
    tag = "responses" + ("" if truncate else "-control")
    model = f"gpt-5-codex-sbx{ctx.nonce}{'t' if truncate else 'c'}"
    mark = H.marker(ctx, tag)
    reply = {"blocks": [{"type": "message", "text": "abcdefghijkl", "chunks": 6}],
             "usage": {"input_tokens": 40511, "output_tokens": 26}}
    if truncate:
        reply["truncate_after"] = 6  # created, in_progress, item.added, part.added, 2 deltas
    ctx.fake.enqueue("responses", reply)
    rep = Reply.from_raw(ctx.codex().responses([{"type": "message", "role": "user", "content": [
        {"type": "input_text", "text": mark}]}], model=model, raw=True))
    H.one_attempt(ctx, ctx, "responses", mark)
    return rep, _rows_by_model(ctx, model, t0)


def _chat(ctx, truncate):
    t0 = _now(ctx)
    tag = "chat" + ("" if truncate else "-control")
    model = f"gpt-4o-mini-sbx{ctx.nonce}{'t' if truncate else 'c'}"
    mark = H.marker(ctx, tag)
    reply = {"blocks": [dict(TEXT)], "usage": {"prompt_tokens": 40611, "completion_tokens": 27}}
    if truncate:
        reply["truncate_after"] = 3  # role chunk + 2 content chunks: no finish_reason, no [DONE]
    ctx.fake.enqueue("chat", reply)
    rep = Reply.from_raw(ctx.claude().chat([{"role": "user", "content": mark}], model=model, raw=True))
    H.one_attempt(ctx, ctx, "chat", mark)
    return rep, _rows_by_model(ctx, model, t0)


TERMINAL = {"anthropic": "message_stop", "responses": "response.completed", "chat": "[DONE]"}


def run(ctx):
    global Reply
    from ..harness import Reply
    ctx.proxy_env(H.SHORT_LIMITS)
    for proto, call in (("anthropic", _anthropic), ("responses", _responses), ("chat", _chat)):
        # positive control: a complete stream is relayed in full and recorded today
        rep, rows = call(ctx, False)
        ctx.check(f"{proto} control: complete stream relayed with {TERMINAL[proto]}",
                  TERMINAL[proto] in H.sse_names(rep.raw), H.sse_names(rep.raw)[-4:])
        recorded = len(rows) == 1
        if proto == "chat" and not rows:
            ctx.skip_check("chat control: a complete Chat stream writes a usage row",
                           "FINDING: the proxy writes NO usage row even for a complete Chat Completions stream: "
                           "not a hardening gap; the truncated Chat row checks are skipped")
        else:
            ctx.eq(f"{proto} control: exactly one usage row for a complete stream", len(rows), 1)

        # the truncated stream
        rep, rows = call(ctx, True)
        names = H.sse_names(rep.raw)
        ctx.check(f"{proto}: the client never gets an invented {TERMINAL[proto]}", TERMINAL[proto] not in names,
                  names)
        if not recorded:
            ctx.skip_check(f"{proto}: truncated usage row", "the control wrote no row for this protocol")
            continue
        ctx.eq(f"{proto}: exactly one usage row (D10: an incomplete stream keeps a row)", len(rows), 1)
        row = rows[0] if rows else {}
        basis = "partial" if proto == "anthropic" else ("partial", "estimated")
        H.verify_completion(ctx, proto, row, completion="incomplete", termination="eof", usage_basis=basis)
        if proto == "anthropic":
            ctx.eq("anthropic: partial input tokens kept", row.get("input_tokens"), 40411)
            ctx.ge("anthropic: partial output tokens kept", row.get("output_tokens"), 1)
        else:
            ctx.ge(f"{proto}: partial input tokens kept (> 0)", row.get("input_tokens"), 1)
    H.recovered(ctx)
