"""error_body_sanitized (plan H9, D9): the upstream refuses connections.

Every proxy-written 502 has the public body `{error:{type:proxy_error, code:upstream_unreachable, message,
request_id}}` and the `x-cc-request-id` header, and holds no exception text (`Errno`, `WinError`, `Traceback`, an
exception class name), host or port. Messages streamed and not, and Responses. Nothing reached the upstream."""
from . import _hardening as H

NAME = "error_body_sanitized"
DESCRIPTION = "upstream refuses connections -> 502 with code + request_id, no Errno/host/port/Traceback/class"
REQUIRES = "hardening Task 9"
CAPABILITY = "public_errors"  # the /__cc_status section that task adds


def run(ctx):
    from ..harness import Reply
    ctx.proxy_env(H.SHORT_LIMITS)
    port = ctx.cfg.upstream_port
    ctx.fake.refuse_connections()
    try:
        calls = {
            "messages stream": lambda m: ctx.claude().messages([{"role": "user", "content": m}], raw=True),
            "messages json": lambda m: ctx.claude().messages([{"role": "user", "content": m}], stream=False,
                                                             raw=True),
            "responses stream": lambda m: ctx.codex().responses([{"type": "message", "role": "user", "content": [
                {"type": "input_text", "text": m}]}], raw=True),
        }
        marks = {}
        for label, call in calls.items():
            marks[label] = H.marker(ctx, label.replace(" ", "_"))
            rep = Reply.from_raw(call(marks[label]))
            H.verify_public_error(ctx, label, rep.status, rep.headers, rep.raw, expected_status=502,
                                  code="upstream_unreachable", port=port)
    finally:
        ctx.fake.resume_connections()
    # No attempt-count check here: with the listening socket closed the fake cannot accept (or count) a connect,
    # so "0 requests seen" would hold whatever the proxy did. The one-attempt rule is checked where the fake can see
    # attempts (every other hardening scenario).
    H.recovered(ctx)
