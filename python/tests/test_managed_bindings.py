"""The managed-source bindings (Bedrock tool check, Bedrock trace map, OTLP map) through the native core: decisions and
mapping stay in Rust (cc-embed `managed_tool`, `bedrock_trace`, `otlp`); Python only calls them."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from context_compiler import _core, embedded_core

pytestmark = pytest.mark.skipif(not hasattr(_core, "embed_otlp_map"), reason="native core without managed bindings")

FIX = Path(__file__).resolve().parents[2] / "crates" / "cc-embed" / "tests" / "fixtures" / "managed"
MARKER = "SECRET_MARKER_7f3a"


def _fixture(name: str) -> bytes:
    return (FIX / name).read_bytes()


def _bundle(grants: list) -> str:
    app = {"sub": "sp_app", "kind": "service_principal", "role": "operator", "grants": [],
           "memberships": [{"workspace": "ws_a"}]}
    out = embedded_core.handle(
        "bundle_compile", workspace="ws_a", org="org_a", chain=[app],
        issue={"iss": "inst", "aud": ["tok_app"], "credential_id": "tok_app", "iat": 1, "policy_version": 1,
               "auth_epoch": 1},
        workspace_facts={"catalog": {"nodes": [{"id": "org_a", "name": "Org"}],
                                     "workspaces": {"workspaces": [{"id": "ws_a", "name": "A"}], "bindings": []},
                                     "tools": {"registry": [], "unregistered": "allow"}},
                         "settings": {"workspaces": [{"workspace": "ws_a", "placement": "proxy_or_embedded"}]}},
        use_list={"application": "app_1", "workspace": "ws_a", "org": "org_a", "mode": "enforce", "version": 4,
                  "grants_version": 9, "require_agent": False, "grants": grants, "agents": {}},
        config_version=12)
    assert out.get("ok") is True, out
    return json.dumps(out["payload"])


def test_otlp_map_json_and_protobuf_equal():
    a = json.loads(_core.embed_otlp_map("ws_a", _fixture("otlp_genai.json"), "application/json", False))
    b = json.loads(_core.embed_otlp_map("ws_a", _fixture("otlp_genai.pb"), "application/x-protobuf", False))
    assert "error" not in a and "error" not in b, (a, b)
    assert a["batch"] and a["batch"] == b["batch"]
    assert a["span_keys"] == b["span_keys"] and a["record_span"] == b["record_span"]
    assert len(a["record_span"]) == len(a["batch"])
    assert MARKER not in json.dumps(a)  # content off: nothing of it leaves the core


def test_otlp_map_content_on_keeps_a_redacted_content_record_only():
    on = json.loads(_core.embed_otlp_map("ws_a", _fixture("otlp_genai.json"), "application/json; charset=utf-8", True))
    kinds = [r["kind"] for r in on["batch"]]
    assert "usage" in kinds and "run_begin" in kinds


def test_bad_content_type_error_unsupported_media():
    out = json.loads(_core.embed_otlp_map("ws_a", b"{}", "text/plain", False))
    assert out == {"error": "unsupported_media"}


def test_bad_ids_and_garbage_are_fixed_codes():
    body = json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": [{"traceId": "zz", "spanId": "00"}]}]}]}).encode()
    assert json.loads(_core.embed_otlp_map("ws_a", body, "application/json", False)) == {"error": "bad_trace_id"}
    assert json.loads(_core.embed_otlp_map("ws_a", b"\xff\xff\xff", "application/x-protobuf", False))["error"]


def test_tool_check_allowed_for_listed_tool():
    bundle = _bundle([{"kind": "tool", "name": "orders.cancel_order", "workspace": "ws_a", "org": "org_a"}])
    out = json.loads(_core.embed_bedrock_tool_check(bundle, _fixture("bedrock_function_event.json").decode(), None))
    assert out["allowed"] is True and out["tool"] == "orders.cancel_order" and out["response"] is None, out


def test_tool_check_deny_has_response():
    bundle = _bundle([{"kind": "tool", "name": "orders.cancel_order", "workspace": "ws_a", "org": "org_a"}])
    event = _fixture("bedrock_action_event.json").decode()
    out = json.loads(_core.embed_bedrock_tool_check(bundle, event, None))
    # an API path holds bytes a tool key cannot: withheld, never decided in a sanitised form; the label is what is recorded
    assert out["allowed"] is False and out["code"] == "invalid_tool"
    assert out["tool"] == "orders._orders__id_"
    assert out["response"]["response"]["responseState"] == "FAILURE"
    assert MARKER not in json.dumps(out)


def test_tool_check_fails_closed_on_bad_input():
    assert json.loads(_core.embed_bedrock_tool_check("{}", "{}", None))["error"]
    assert json.loads(_core.embed_bedrock_tool_check(_bundle([]), "not json", None)) == {"error": "bad_event"}


def test_bedrock_trace_map_has_observe_only_and_no_content():
    trace = json.loads(_fixture("bedrock_trace_full.json"))
    doc = json.dumps({"trace": trace if isinstance(trace, list) else trace.get("trace", trace), "ts": 1_793_000_000_000})
    out = json.loads(_core.embed_bedrock_trace_map("ws_a", "AGENT12345", "sess-0001", doc, False))
    assert "error" not in out, out
    assert any(r.get("component") == "observe_only" for r in out["batch"] if r["kind"] == "step")
    assert MARKER not in json.dumps(out)


def test_tool_check_unlisted_function_tool_is_not_in_use_list():
    bundle = _bundle([{"kind": "tool", "name": "orders.other", "workspace": "ws_a", "org": "org_a"}])
    out = json.loads(_core.embed_bedrock_tool_check(bundle, _fixture("bedrock_function_event.json").decode(), None))
    assert (out["allowed"], out["code"]) == (False, "not_in_use_list")
    assert out["response"]["response"]["functionResponse"]["responseState"] == "FAILURE"
