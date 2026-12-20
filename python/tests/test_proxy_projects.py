"""C3 v3: the proxy runs every token request inside a project and records project and conversation. The two scope
headers are read here and never forwarded; every refusal that could reveal whether a project exists is the same bytes."""
from __future__ import annotations

import json
import socket
import uuid

import pytest

import proxy_session as ps
from _scratch_pg import requires_postgres
from context_compiler import project_store, workspace_store as ws
from test_proxy_workspace_tokens import (  # noqa: F401 (fixtures)
    KEYS, PATHS, _payload, _token, _withdraw_and_ack, _write, db, proxy, shared)

SCOPE = ("x-cc-project", "x-cc-conversation")


def _upstream_has_scope_headers() -> bool:
    return any(name.lower() in SCOPE for _, _, pairs in ps.Upstream.requests for name, _ in pairs)


def _bob(db) -> str:
    """One token per module database (a person holds at most 20 active tokens)."""
    if "bob_token" not in db:
        db["bob_token"] = _token(db["dsn"])
    return db["bob_token"]


def _team_project(dsn, workspace, members, name="Close"):
    name = f"{name} {uuid.uuid4().hex[:6]}"  # the database is shared by the module: names are unique per workspace
    return _write(dsn, lambda c: project_store.create_project(c, workspace, name, members, [], "alice"))


def _personal(dsn, workspace, principal):
    return _write(dsn, lambda c: project_store.personal_project(c, workspace, principal))


def _raw_post(session, headers_raw: bytes) -> tuple:
    """POST /v1/messages with the given raw header lines (what http.client refuses to send)."""
    import json
    body = json.dumps(_payload()).encode()
    req = (b"POST /v1/messages HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
           b"anthropic-version: 2023-06-01\r\nContent-Length: " + str(len(body)).encode() + b"\r\n"
           + headers_raw + b"\r\n" + body)
    with socket.create_connection(session.addr, timeout=10) as sock:
        sock.sendall(req)
        data = b""
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
            if b"\r\n\r\n" in data:
                head, _, rest = data.partition(b"\r\n\r\n")
                length = [int(x.split(b":")[1]) for x in head.split(b"\r\n") if x.lower().startswith(b"content-length")]
                if length and len(rest) >= length[0]:
                    break
    return int(data.split(b" ", 2)[1]), data.partition(b"\r\n\r\n")[2]


@requires_postgres
def test_no_header_means_the_personal_project(shared):
    s, sink, db = shared
    status, _ = s.post(_payload(), headers={"x-api-key": _bob(db)})
    assert status == 200 and s.settle(1)
    (row,) = sink.run_projects
    assert row["project"].startswith("prj_") and row["conversation"] == ""
    assert not _upstream_has_scope_headers()


@requires_postgres
def test_an_empty_header_value_is_the_same_as_no_header(shared):
    s, sink, db = shared
    status, _ = s.post(_payload(), headers={"x-api-key": _bob(db), "X-CC-Project": "",
                                            "X-CC-Conversation": ""})
    assert status == 200 and s.settle(1)
    (row,) = sink.run_projects
    assert row["project"] == _personal(db["dsn"], "ws_default", "bob") and row["conversation"] == ""
    assert not _upstream_has_scope_headers()


@requires_postgres
def _keyed(proxy, monkeypatch, workspace, conv):
    """C3 R3 SO24: the stored conversation is keyed by workspace (the single-use key), never the header value."""
    from context_compiler import scale
    monkeypatch.setattr(proxy, "_TRACE_CONV_KEY", [CONV_KEY])
    return scale.stored_conversation(workspace, conv, CONV_KEY)


CONV_KEY = "11" * 32


def test_a_team_project_member_is_attributed_with_the_conversation(shared, proxy, monkeypatch):
    s, sink, db = shared
    want = _keyed(proxy, monkeypatch, "ws_default", "conv-42")
    pid = _team_project(db["dsn"], "ws_default", ["bob"], "Close A")
    status, _ = s.post(_payload(), headers={"x-api-key": _bob(db), "X-CC-Project": pid,
                                            "X-CC-Conversation": "conv-42"})
    assert status == 200 and s.settle(1)
    (row,) = sink.run_projects
    assert (row["project"], row["conversation"]) == (pid, want) and want not in ("", "conv-42")
    assert not _upstream_has_scope_headers()


@requires_postgres
def test_shared_mode_spans_carry_the_keyed_conversation_id(shared, proxy, monkeypatch):
    """C3 R3 SO24: the conversation, run and tool spans of a token request carry the keyed (workspace, conversation)
    id, never the unkeyed first-message key."""
    s, sink, db = shared
    convs = []
    monkeypatch.setattr(proxy.cc, "_emit_span_start",
                        lambda sid, name, st, parent, kind, conv, **kw: convs.append((kind, conv)))
    payload = _payload("a first message both workspaces could send")
    raw = proxy.RunTracker._conv_key(payload["messages"])
    want = _keyed(proxy, monkeypatch, "ws_default", raw)
    status, _ = s.post(payload, headers={"x-api-key": _bob(db)})
    assert status == 200 and s.settle(1)
    assert {k for k, _ in convs} >= {"conversation", "run"} and {c for _, c in convs} == {want}
    assert raw != want


@requires_postgres
def test_the_run_row_lands_in_cc_run_projects(shared, proxy, monkeypatch):
    import psycopg
    s, sink, db = shared
    want = _keyed(proxy, monkeypatch, "ws_default", "c-pg")
    pid = _team_project(db["dsn"], "ws_default", ["bob"], "Close Pg")
    from context_compiler.metrics.postgres import PostgresSink
    status, _ = s.post(_payload(), headers={"x-api-key": _bob(db), "X-CC-Project": pid,
                                            "X-CC-Conversation": "c-pg"})
    assert status == 200 and s.settle(1)
    row = sink.run_projects[0]
    with psycopg.connect(db["dsn"]) as c:
        project_store.attribute_run(c, row)
        c.commit()
        got = c.execute("SELECT project_id, conversation_id FROM cc_run_projects WHERE run_id = %s::uuid",
                        (row["run_id"],)).fetchone()
    assert got == (pid, want) and hasattr(PostgresSink, "emit_run_project")


@requires_postgres
def _without_request_id(body: bytes) -> bytes:
    """A refusal body with its per-request id removed (two refusals agree when only that differs)."""
    doc = json.loads(body)
    (doc.get("error") or {}).pop("request_id", None)
    return json.dumps(doc, sort_keys=True).encode()



@pytest.mark.parametrize("family", ["anthropic", "openai"])
def test_unknown_foreign_and_not_member_answer_the_same(shared, family):
    s, _, db = shared
    not_member = _team_project(db["dsn"], "ws_default", [], "Nobody")
    other_ws = _team_project(db["dsn"], db["ws_b"], ["bob"], "Team B project")
    someone_elses = _personal(db["dsn"], "ws_default", "carol")
    archived_foreign = _team_project(db["dsn"], db["ws_b"], ["bob"], "Archived B")
    archived_not_member = _team_project(db["dsn"], "ws_default", [], "Archived none")
    for pid in (archived_foreign, archived_not_member):  # an archived project is not revealed to a stranger either
        _write(db["dsn"], lambda c, pid=pid: project_store.archive(c, pid, "alice"))
    results = set()
    for pid in ("prj_doesnotexist0", not_member, other_ws, someone_elses, archived_foreign, archived_not_member):
        status, body = s.post(_payload(family=family), path=PATHS[family],
                              headers={"x-api-key": _bob(db), "X-CC-Project": pid})
        assert status == 403
        results.add(_without_request_id(body))
    assert len(results) == 1 and b"project_not_permitted" in next(iter(results))
    assert ps.Upstream.requests == []


@requires_postgres
@pytest.mark.parametrize("who", ["alice", "bob"])
def test_a_token_never_enters_a_project_of_another_workspace(shared, who, monkeypatch):
    """alice is an org admin, bob belongs to both workspaces: a token for ws_default naming a project of Team B is
    refused exactly like an unknown project, even when the principal could enter it from a Team B token."""
    s, _, db = shared
    monkeypatch.setattr(db["ident"].resolvers[0], "_role_of", lambda p: "admin" if p == "alice" else "viewer")
    if f"{who}_token" not in db:
        db[f"{who}_token"] = _token(db["dsn"], who)
    _write(db["dsn"], lambda c: ws.set_member(c, db["ws_b"], "alice", "user", "alice"))
    foreign = _team_project(db["dsn"], db["ws_b"], ["bob", "alice"], "Foreign B")
    status, body = s.post(_payload(), headers={"x-api-key": db[f"{who}_token"], "X-CC-Project": foreign})
    status2, unknown = s.post(_payload(), headers={"x-api-key": db[f"{who}_token"], "X-CC-Project": "prj_doesnotexist0"})
    assert status == status2 == 403 and _without_request_id(body) == _without_request_id(unknown) and b"project_not_permitted" in body
    assert ps.Upstream.requests == []


@requires_postgres
def test_an_archived_project_is_refused_apart(shared):
    s, _, db = shared
    pid = _team_project(db["dsn"], "ws_default", ["bob"], "Old")
    _write(db["dsn"], lambda c: project_store.archive(c, pid, "alice"))
    status, body = s.post(_payload(), headers={"x-api-key": _bob(db), "X-CC-Project": pid})
    assert status == 403 and b"project_archived" in body and ps.Upstream.requests == []


@requires_postgres
@pytest.mark.parametrize("conv", ["x" * 300, "x" * 65, "../etc", "a b", "a/b", "a\x01b"])
def test_a_bad_conversation_id_is_refused(shared, conv):
    s, sink, db = shared
    status, body = s.post(_payload(), headers={"x-api-key": _bob(db), "X-CC-Conversation": conv})
    assert status == 400 and b"invalid_conversation" in body
    assert ps.Upstream.requests == [] and sink.run_projects == []


@requires_postgres
def test_a_conversation_id_with_a_newline_is_refused(shared):
    s, sink, db = shared
    status, body = _raw_post(s, b"x-api-key: " + _bob(db).encode() + b"\r\nX-CC-Conversation: a\r\n b\r\n")
    assert status == 400 and b"invalid_conversation" in body
    assert ps.Upstream.requests == [] and sink.run_projects == []


@requires_postgres
def test_a_bad_conversation_id_is_refused_in_the_openai_shape(shared):
    s, _, db = shared
    status, body = s.post(_payload(family="openai"), path=PATHS["openai"],
                          headers={"x-api-key": _bob(db), "X-CC-Conversation": "../x"})
    assert status == 400 and b'"code": "invalid_conversation"' in body and ps.Upstream.requests == []


@pytest.mark.parametrize("mode", ["local", "flagged"])
def test_local_and_flagged_paths_strip_the_headers(request, proxy, monkeypatch, mode):
    hdrs = {"X-CC-Project": "prj_whatever", "X-CC-Conversation": "c1", "x-cc-conversation-x": "kept"}
    if mode == "local":
        from context_compiler.trace import TraceWriter
        sink = ps.Sink()
        s = ps.start(proxy, monkeypatch, TraceWriter(sink))
        monkeypatch.setattr(proxy, "INSTALL_MODE", "local")
        try:
            status, _ = s.post(_payload(), headers=hdrs)
            assert status == 200 and s.settle(1)
            assert not _upstream_has_scope_headers()
            assert dict((k.lower(), v) for k, v in ps.Upstream.requests[-1][2]).get("x-cc-conversation-x") == "kept"
            assert sink.run_projects == []
        finally:
            s.close()
        return
    dsn = request.getfixturevalue("db")["dsn"]
    s, sink, _ = request.getfixturevalue("shared")
    _withdraw_and_ack(dsn, lambda c: ws.put_settings(
        c, {"unattributed_requests": "flag", "allow_client_provider_keys": True}, "alice"))
    try:
        status, _ = s.post(_payload(), headers={**hdrs, "x-api-key": "sk-ant-client-key"})
        assert status == 200 and s.settle(1)
        assert not _upstream_has_scope_headers()
        assert sink.run_projects == []
    finally:
        _withdraw_and_ack(dsn, lambda c: ws.put_settings(
            c, {"unattributed_requests": "refuse", "allow_client_provider_keys": False}, "alice"))


@requires_postgres
def test_get_and_delete_do_not_forward_the_headers_either(shared):
    s, _, db = shared
    for method in ("GET", "DELETE"):
        status, _ = s.get("/v1/models", headers={"x-api-key": _bob(db), "X-CC-Project": "",
                                                 "X-CC-Conversation": "c1"}, method=method)
        assert status in (200, 204, 404)
    assert ps.Upstream.requests and not _upstream_has_scope_headers()


def test_a_resolved_token_without_a_workspace_is_refused_attribution_unavailable(proxy):
    """Fail closed: `_scope` never asks the core about a project when the token resolved to no workspace."""
    from types import SimpleNamespace
    refusals = []

    class Stub:
        def _refuse(self, trace, family, status, reason, **kw):
            refusals.append((status, reason))

    for missing in ("", None):
        res = SimpleNamespace(workspace=missing, credential_id="cred", principal_id="alice", principal=None)
        assert proxy.CCProxyHandler._scope(Stub(), None, "anthropic", [], res) is None
    assert refusals == [(503, "attribution_unavailable")] * 2
