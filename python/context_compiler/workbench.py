"""Local, opt-in agent investigations; Rust owns validation, fixtures and findings.

No dashboard credentials, database, arbitrary Python targets or live tools are used.
Only the pinned Chat Completions endpoint receives model requests. Artifacts are
operator-supplied diagnostic reproductions, not reconstructed production runs.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
from pathlib import Path
import sys
import time
import urllib.parse
import urllib.request

MAX_BYTES = 4 << 20


class Refused(ValueError):
    """Content-free refusal code safe for the terminal and result artifact."""


class SafeParser(argparse.ArgumentParser):
    """Argparse errors must not echo accidental sensitive command arguments."""

    def error(self, message):
        raise Refused("invalid_cli_arguments")


def native(op, secret, **payload):
    from context_compiler import _core
    fn = getattr(_core, "workbench_op", None)
    if fn is None:
        raise Refused("workbench_core_required")
    return json.loads(fn(op, json.dumps(payload, allow_nan=False), secret))


def local_content_gate(allow_content, workspace=None):
    from context_compiler import privacy_mode
    if not allow_content:
        raise Refused("explicit_content_opt_in_required")
    if os.environ.get("CC_INSTALL_MODE", "").lower().strip() == "shared":
        raise Refused("local_adapter_unavailable_in_shared_mode")
    if privacy_mode.current_mode(workspace) != "standard":
        raise Refused("local_adapter_requires_standard_privacy")


def read_json(path):
    with Path(path).open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise Refused("artifact_too_large")
    return json.loads(raw)


def write_json(path, value):
    """Exclusive create: never replace an earlier case, review or experiment."""
    raw = (json.dumps(value, indent=2, allow_nan=False) + "\n").encode()
    if len(raw) > MAX_BYTES:
        raise Refused("artifact_too_large")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw)


def scrub(value):
    """Scrub keys as well as values before a new content artifact is written."""
    from context_compiler.eval_judge import scrub as redact
    if isinstance(value, str):
        return redact(value)[0]
    if isinstance(value, list):
        return [scrub(v) for v in value]
    if isinstance(value, dict):
        result = {}
        for key, val in value.items():
            clean = redact(key)[0]
            if clean in result:
                raise Refused("redaction_key_collision")
            result[clean] = scrub(val)
        return result
    return value


def prepare(raw, secret, *, allow_content=False):
    # Validate before redaction to reject arbitrary fields, then seal the exact
    # redacted context and routing config the reviewer and model will use.
    local_content_gate(allow_content, raw.get("workspace"))
    native("validate", secret, case=raw)
    # The endpoint is routing configuration, not captured context. Keep its IP
    # literal usable, but refuse credentials and redactable material elsewhere
    # in the URL instead of silently routing to a redaction placeholder.
    endpoint = raw["endpoint"]
    try:
        parsed = urllib.parse.urlsplit(endpoint)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment or any(ord(c) < 33 for c in endpoint)):
            raise Refused("invalid_endpoint_configuration")
        parsed.port  # validate the port before saving
        probe = endpoint
        try:
            ipaddress.ip_address(parsed.hostname)
            probe = endpoint.replace(parsed.hostname, "model-host", 1)
        except ValueError:
            pass
        if scrub(probe) != probe:
            raise Refused("endpoint_contains_sensitive_material")
    except Refused:
        raise
    except (ValueError, TypeError):
        raise Refused("invalid_endpoint_configuration") from None
    clean = scrub({k: v for k, v in raw.items() if k != "endpoint"})
    clean["endpoint"] = endpoint
    return native("validate", secret, case=clean)


def _request(plan, case, api_key, transport, recordings=None, transcript_budget=None):
    from context_compiler import eval_net
    encoded = json.dumps(plan, allow_nan=False).encode()
    # Conservative byte bound for this UTF-8/BPE adapter, plus protocol overhead.
    # Pricing is operator-supplied: this is a reservation, not a billing guarantee.
    if len(encoded) + 1024 > case["max_input_tokens"]:
        raise Refused("input_reservation_exceeded")
    reply_limit = (256 << 10) if recordings is not None else (1 << 20)
    if recordings is not None:
        if transcript_budget["used"] + len(encoded) + 6 * reply_limit > transcript_budget["limit"]:
            raise Refused("workflow_transcript_capacity_reached")
        record = {"request": json.loads(encoded), "response": None}
        recordings.append(record)
        transcript_budget["used"] += len(encoded)
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    req = urllib.request.Request(case["endpoint"], data=encoded, headers=headers, method="POST")
    try:
        raw = (transport or eval_net.fetch)(req, timeout=30, max_bytes=reply_limit)
        reply = json.loads(raw)
        if recordings is not None:
            record["response"] = reply
            transcript_budget["used"] += len(json.dumps(reply).encode())
        choice = reply["choices"][0]
        message = choice["message"]
        if message.get("role") != "assistant" or choice.get("finish_reason") not in ("stop", "tool_calls"):
            raise Refused("incomplete_model_response")
        if (choice["finish_reason"] == "tool_calls") != bool(message.get("tool_calls")):
            raise Refused("invalid_model_response")
        return message, reply.get("usage")
    except Refused:
        raise
    except Exception:
        raise Refused("model_request_failed") from None


def trial(case, review, secret, arm, number, *, api_key="", transport=None, transcript_budget=None):
    plan = native("plan", secret, case=case, review=review, arm=arm)
    plan.pop("digest")
    if not plan["tools"]:
        plan.pop("tools")
    index, calls = 0, 0
    prompt_tokens, completion_tokens = 0, 0
    usage_known = True
    started = time.perf_counter()
    code, score = None, None
    recordings = [] if transcript_budget is not None else None
    fixture_events = []
    try:
        for _ in range(case["max_steps"]):
            calls += 1
            msg, usage = _request(plan, case, api_key, transport, recordings, transcript_budget)
            if (isinstance(usage, dict) and type(usage.get("prompt_tokens")) is int
                    and type(usage.get("completion_tokens")) is int
                    and 0 <= usage["prompt_tokens"] <= case["max_input_tokens"]
                    and 0 <= usage["completion_tokens"] <= case["max_output_tokens"]):
                prompt_tokens += usage["prompt_tokens"]
                completion_tokens += usage["completion_tokens"]
            else:
                usage_known = False
            tool_calls = msg.get("tool_calls")
            if not tool_calls:
                if not isinstance(msg.get("content"), str):
                    raise Refused("invalid_model_response")
                from context_compiler.eval_datasets import rust
                checked = rust("reference_check", {"check": case["check"], "answer": msg["content"]})
                score = checked.get("value") if checked.get("scored") is True else None
                if score is None:
                    raise Refused("reference_check_unmeasurable")
                break
            if not isinstance(tool_calls, list) or len(tool_calls) > 32:
                raise Refused("invalid_tool_calls")
            # Rebuild the assistant message: do not echo provider extensions.
            plan["messages"].append({"role": "assistant", "content": msg.get("content"), "tool_calls": tool_calls})
            for call in tool_calls:
                if not isinstance(call.get("id"), str) or call.get("type") != "function":
                    raise Refused("invalid_tool_calls")
                fn = call["function"]
                try:
                    fixture = native("fixture", secret, case=case, index=index,
                                     name=fn["name"], arguments=json.loads(fn["arguments"]))
                except (ValueError, KeyError, TypeError):
                    raise Refused("fixture_missing_or_diverged") from None
                if recordings is not None:
                    event = {"tool_call_id": call["id"], "name": fn["name"], "arguments": json.loads(fn["arguments"]), "result": fixture["result"]}
                    size = len(json.dumps(event).encode())
                    if transcript_budget["used"] + size > transcript_budget["limit"]:
                        raise Refused("workflow_transcript_capacity_reached")
                    transcript_budget["used"] += size
                    fixture_events.append(event)
                index += 1
                plan["messages"].append({"role": "tool", "tool_call_id": call["id"], "content": fixture["result"]})
        else:
            code = "step_limit_reached"
    except Refused as error:
        code = str(error)
    except Exception:
        code = "adapter_failed"
    result = {"arm": arm, "trial": number, "score": score, "blocked_code": code,
            "model_calls": calls, "fixture_calls": index, "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "prompt_tokens": prompt_tokens if usage_known else None,
            "completion_tokens": completion_tokens if usage_known else None}
    if recordings is not None:
        result["transcript"] = {"model_calls": recordings, "fixture_results": fixture_events, "evidence": "local_adapter_reported"}
    return result


def experiment(case, review, secret, *, allow_content=False, allow_model_calls=False, api_key="", transport=None, record_transcript=False):
    local_content_gate(allow_content, case.get("workspace"))
    if not allow_model_calls:
        raise Refused("explicit_model_calls_opt_in_required")
    # Both arms must be reviewed before the first external request.
    for arm in ("baseline", "candidate"):
        native("plan", secret, case=case, review=review, arm=arm)
    reservation = native("budget", secret, case=case)
    endpoint = urllib.parse.urlsplit(case["endpoint"])
    if endpoint.query or endpoint.fragment or endpoint.username or endpoint.password:
        raise Refused("endpoint_credentials_or_query_refused")
    if api_key and endpoint.scheme != "https":
        raise Refused("api_key_requires_https")
    rows = []
    transcript_budget = {"used": 0, "limit": 3 << 20} if record_transcript else None
    for number in range(case["trials"]):
        # Alternate which arm runs first, reducing systematic ordering effects.
        for arm in (("baseline", "candidate") if number % 2 == 0 else ("candidate", "baseline")):
            row = trial(case, review, secret, arm, number, api_key=api_key, transport=transport, transcript_budget=transcript_budget)
            rows.append(row)
            if row["blocked_code"]:
                break
        if rows[-1]["blocked_code"]:
            break
    summary = native("summary", secret, case=case, trials=rows)
    from context_compiler import _core
    build = _core.build_info()
    return {"schema": 1, "summary": summary, "reservation": reservation, "trials": rows,
            "engine": {"adapter": "chat_completions_fixture_v1", "native_version": build["version"],
                       "native_source_digest": build["source_digest"]},
            "source_reference": {"workspace": case["workspace"], "request_id": case["source_request_id"],
                                 "run_id": case["source_run_id"], "evidence": "operator_supplied"},
            "intervention": {"type": "preserve_unit", "unit_id": case["preserve_unit"]},
            "limits": ["one operator-supplied case", "local reviewer attestation, not authenticated approval",
                       "fixture tools only", "operator-supplied prices", "no production promotion"]}


def main(argv=None):
    parser = SafeParser(description=__doc__)
    parser.add_argument("--key", required=True, help="private local 32-byte secret file (never export)")
    parser.add_argument("--allow-content", action="store_true", help="explicitly allow reading/writing reviewed redacted local artifacts")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init-key")
    p = sub.add_parser("prepare")
    p.add_argument("--input", required=True)
    p.add_argument("--out", required=True)
    p = sub.add_parser("review")
    p.add_argument("--case", required=True)
    p.add_argument("--reviewer", required=True)
    p.add_argument("--out", required=True)
    p = sub.add_parser("run")
    p.add_argument("--case", required=True)
    p.add_argument("--review", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--allow-model-calls", action="store_true")
    p = sub.add_parser("run-version", help="run an approved stored workflow revision without plaintext artifact files")
    p.add_argument("--server", required=True)
    p.add_argument("--workspace", required=True)
    p.add_argument("--workflow", required=True)
    p.add_argument("--version", required=True)
    p.add_argument("--allow-model-calls", action="store_true")
    try:
        args = parser.parse_args(argv)
        if args.command == "init-key":
            fd = os.open(args.key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(os.urandom(32))
            print('{"status":"key_created"}')
            return 0
        local_content_gate(args.allow_content)
        with Path(args.key).open("rb") as stream:
            secret = stream.read(33)
        if len(secret) != 32:
            raise Refused("invalid_key_length")
        if args.command == "run-version":
            from context_compiler.workflow_client import run_version
            result = run_version(args.server, args.workspace, args.workflow, args.version, secret,
                                 allow_content=args.allow_content, allow_model_calls=args.allow_model_calls)
            print(json.dumps(result))
            return 2 if result["summary"]["finding"] == "incomplete" else 0
        if Path(args.out).exists():
            raise Refused("output_already_exists")
        if args.command == "prepare":
            result = prepare(read_json(args.input), secret, allow_content=args.allow_content)
        else:
            artifact = read_json(args.case)
            case = artifact["case"]
            local_content_gate(args.allow_content, case.get("workspace"))
            # Every read checks the content digest; do not trust an editable envelope.
            checked = native("validate", secret, case=case)
            if checked["digest"] != artifact["digest"]:
                raise Refused("case_digest_mismatch")
            if args.command == "review":
                if scrub(args.reviewer) != args.reviewer:
                    raise Refused("reviewer_must_be_content_free_identifier")
                result = native("review", secret, case=case, reviewer=args.reviewer)
            else:
                result = experiment(case, read_json(args.review), secret,
                                    allow_content=args.allow_content,
                                    allow_model_calls=args.allow_model_calls,
                                    api_key=os.environ.get("CC_WORKBENCH_API_KEY", ""))
        write_json(args.out, result)
        print(json.dumps(result.get("summary", {"status": "artifact_created"})))
        return 2 if result.get("summary", {}).get("finding") == "incomplete" else 0
    except Exception as error:
        # IO, parser, upstream and native exceptions can embed content. Only our
        # fixed refusal codes are printed, never arbitrary exception messages.
        code = str(error) if isinstance(error, Refused) else "workbench_operation_failed"
        print(json.dumps({"error": code}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
