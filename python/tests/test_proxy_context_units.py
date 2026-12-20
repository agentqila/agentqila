"""Workbench M2a: the proxy records every compressed slot and the turn's references for cc_context_manifest; the row
the core builds from them carries no text (fake upstream, no real API, no Postgres)."""
import json

from context_compiler import context_units as cu
from context_compiler.trace import TraceWriter
from test_proxy_trace import LOG, _post, _request, _settled, live, proxy  # noqa: F401  (fixtures)

TID = "toolu_0123456789"


def _req():
    return json.loads(json.dumps(_request()).replace('"toolu_1"', json.dumps(TID)))


def _capture(monkeypatch):
    seen = []
    monkeypatch.setattr(TraceWriter, "_context_manifest",
                        lambda self, t: seen.append((list(t.context_units), list(t.context_refs), t.context_secret)))
    return seen


def test_anthropic_request_records_units_and_references(live, monkeypatch):
    proxy, port, sink, _ = live
    seen = _capture(monkeypatch)
    status, _ = _post(port, _req())
    assert status == 200 and _settled(proxy)
    units, refs, _secret = seen[0]
    assert [u["position"] for u in units] == ["system", "m0", "m2.0"]
    tool = units[-1]
    assert tool["reference"] == TID and tool["before"]
    assert refs == [TID]
    t = type("T", (), {"context_units": units, "request_id": "00000000-0000-4000-8000-000000000000",
                       "context_refs": refs})()
    row = cu.build_row(t, bytes(32), workspace="")
    blob = json.dumps(row)
    assert TID not in blob and LOG[:40] not in blob and "run the server tests" not in blob
    assert row["referenced"] == [row["units"][-1]["ref_key"]]


def test_turn_references_read_only_the_last_two_messages(live, monkeypatch):
    proxy, port, _, _ = live
    _capture(monkeypatch)
    got = []
    real = proxy._core.context_units_turn_refs
    monkeypatch.setattr(proxy._core, "context_units_turn_refs", lambda s: (got.append(s), real(s))[1])
    body = _req()
    body["messages"] = [{"role": "user", "content": "early turn " + "q" * 5000},
                        {"role": "assistant", "content": "early answer"}] + body["messages"]
    body["messages"][-1]["content"][0]["content"] = "r" * 300_000  # a huge last tool_result
    status, _ = _post(port, body)
    assert status == 200 and _settled(proxy)
    assert len(json.loads(got[0])["messages"]) == 2 and "q" * 100 not in got[0]
    assert len(got[0]) < 1000, "only ids are serialised"


def test_recording_leaves_the_forwarded_bytes_unchanged(live, monkeypatch):
    proxy, port, _, _ = live
    _capture(monkeypatch)
    from test_proxy_trace import _Upstream
    _post(port, _req())
    on = _Upstream.bodies[-1] if hasattr(_Upstream, "bodies") else None
    monkeypatch.setattr(proxy, "_ctx_unit", lambda *a, **k: None)
    monkeypatch.setattr(proxy, "_ctx_turn_refs", lambda *a, **k: None)
    _post(port, _req())
    assert _settled(proxy, 2)
    off = _Upstream.bodies[-1] if hasattr(_Upstream, "bodies") else None
    assert on is not None and on == off
