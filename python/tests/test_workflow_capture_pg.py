"""Auto workflow capture (slice 2) against a throwaway PostgreSQL database: what one proxied run writes.

Skipped when CC_TEST_POSTGRES_DSN is unset (as every scratch-database test)."""
import json
import uuid

import pytest
from _scratch_pg import requires_postgres, scratch_dsn
from context_compiler import workflow_capture as wc, workflow_store as ws, privacy_mode as pm, key_management as km
from context_compiler import protection_settings as ps
from context_compiler.trace import TraceRecorder, TraceWriter

pytestmark = requires_postgres

SYSTEM = "You are agent CANARY-SYSTEM-7731. Be brief."
USER = "CANARY-USER-TURN-4410 please help"


@pytest.fixture(scope="module")
def dsn():
    import psycopg
    with scratch_dsn("cc_wf_capture") as value:
        with psycopg.connect(value, autocommit=True) as c:
            c.execute(ws.SCHEMA_SQL)
        yield value


class _Pool:
    def __init__(self, dsn):
        self.dsn = dsn

    def connection(self):
        import psycopg
        return psycopg.connect(self.dsn, autocommit=True)


class _Sink:
    def __init__(self, dsn):
        self._pool = _Pool(dsn)

    def emit_trace_steps(self, rows):
        pass


@pytest.fixture
def env(dsn, monkeypatch):
    monkeypatch.setenv("CC_WORKFLOW_VERSION_KEY", "11" * 32)
    monkeypatch.setenv("CC_ENCRYPTION_KEY", "22" * 32)
    monkeypatch.setenv("CC_PRIVACY_MODE", "standard")
    monkeypatch.setenv("CC_PROXY_STORE_CONTENT", "1")
    monkeypatch.delenv("CC_WORKFLOW_CAPTURE", raising=False)
    km.set_ring(None)
    pm.set_resolver(pm.PrivacyResolver())
    ps.set_settings_source(lambda: {})
    yield dsn
    ps.set_settings_source(None)
    km.set_ring(None)
    pm.set_resolver(pm.PrivacyResolver())


def _body(system=SYSTEM, tools=("read",)):
    return json.dumps({"model": "claude-x", "system": system, "max_tokens": 50,
                       "tools": [{"name": t, "input_schema": {"type": "object"}} for t in tools],
                       "messages": [{"role": "user", "content": USER}]}).encode()


def _run(dsn, level, workspace, body=None, privacy=None, agent="agent_a"):
    t = TraceRecorder(agent_id=agent)
    t.identity = {"workspace": workspace}
    t.run_id = "run_" + uuid.uuid4().hex[:8]
    lv = {"workflow_capture": level} if level else {}
    if privacy:
        lv["privacy_mode"] = privacy
    t.client_resolution = {"applied": True, "client": "claude_code", "protection_levels": lv}
    wc.note(t, "anthropic", body or _body())
    w = TraceWriter(_Sink(dsn))
    w.submit(t)
    assert w.drain()
    assert w.failed == 0
    return t


def _rows(dsn, sql, ws_id):
    import psycopg
    with psycopg.connect(dsn) as c:
        cur = c.execute(sql, (ws_id,))
        return [dict(zip([d.name for d in cur.description], r)) for r in cur.fetchall()]


def _ws():
    return "ws_" + uuid.uuid4().hex[:8]


def test_capture_off_writes_nothing(env):
    w = _ws()
    t = _run(env, None, w)
    assert getattr(t, "workflow_recorded", None) is None
    assert _rows(env, "SELECT * FROM cc_workflows WHERE workspace_id=%s", w) == []
    assert _rows(env, "SELECT * FROM cc_workflow_run_links WHERE workspace_id=%s", w) == []


def test_metadata_writes_ids_counts_and_digests_only(env):
    w = _ws()
    t = _run(env, "metadata", w)
    assert t.workflow_recorded["capture"] == "metadata"
    versions = _rows(env, "SELECT * FROM cc_workflow_versions WHERE workspace_id=%s", w)
    assert len(versions) == 1
    v = versions[0]
    assert (v["origin"], v["captures_content"], v["message_count"], v["event_count"]) == ("captured", False, 0, 0)
    assert v["run_id"] == t.run_id and len(v["definition_fingerprint"]) == 64
    assert _rows(env, "SELECT * FROM cc_workflow_artifacts WHERE workspace_id=%s", w) == []
    links = _rows(env, "SELECT * FROM cc_workflow_run_links WHERE workspace_id=%s", w)
    assert [(l["run_id"], str(l["version_id"])) for l in links] == [(t.run_id, str(v["version_id"]))]
    counts = links[0]["counts"]  # follow-up: content-free run counts on the link
    assert (counts["message_count"], counts["messages"], counts["turns"], counts["complete"]) == (1, {"user": 1}, 1, True)
    assert counts["request_bytes"] == len(_body()) and counts["response_bytes"] == 0
    every = json.dumps(versions + links, default=str)
    for canary in ("CANARY", "Be brief", "read", "claude-x", "agent_a"):
        assert canary not in every


def test_two_runs_same_definition_share_one_version_and_a_change_makes_one_more(env):
    w = _ws()
    a = _run(env, "metadata", w)
    b = _run(env, "metadata", w, body=_body().replace(b"please help", b"another turn"))
    assert (a.workflow_recorded["new_version"], b.workflow_recorded["new_version"]) == (True, False)
    assert a.workflow_recorded["version_id"] == b.workflow_recorded["version_id"]
    c = _run(env, "metadata", w, body=_body(tools=("read", "write")))
    assert c.workflow_recorded["new_version"] is True
    versions = _rows(env, "SELECT * FROM cc_workflow_versions WHERE workspace_id=%s ORDER BY ordinal", w)
    assert len(versions) == 2 and str(versions[1]["parent_version"]) == str(versions[0]["version_id"])
    links = _rows(env, "SELECT version_id FROM cc_workflow_run_links WHERE workspace_id=%s", w)
    assert sorted(str(l["version_id"]) for l in links).count(str(versions[0]["version_id"])) == 2
    # another agent in the same workspace gets its own workflow
    d = _run(env, "metadata", w, agent="agent_b")
    assert d.workflow_recorded["new_version"] is True and d.workflow_recorded["workflow_id"] != a.workflow_recorded["workflow_id"]


def test_content_is_ciphertext_only_and_refused_under_sealed(env):
    w = _ws()
    t = _run(env, "content", w)
    assert t.workflow_recorded["capture"] == "content"
    arts = _rows(env, "SELECT ciphertext FROM cc_workflow_artifacts WHERE workspace_id=%s", w)
    assert len(arts) == 1 and arts[0]["ciphertext"].startswith(("ccenc1:", "ccenc2:"))
    assert "CANARY" not in arts[0]["ciphertext"]
    import psycopg
    with psycopg.connect(env, autocommit=True) as c:
        row = ws.Store(c, w).get(t.workflow_recorded["workflow_id"], t.workflow_recorded["version_id"], content=True)
    assert row["snapshot"]["messages"][0]["content"] == SYSTEM
    assert USER not in json.dumps(row["snapshot"])  # message turns are never captured
    # the client profile seals its requests: content is refused, metadata still written, a notice is visible
    w2 = _ws()
    t2 = _run(env, "content", w2, privacy="sealed")
    assert t2.workflow_recorded["capture"] == "metadata"
    assert _rows(env, "SELECT * FROM cc_workflow_artifacts WHERE workspace_id=%s", w2) == []
    assert [n["code"] for n in _rows(env, "SELECT code FROM cc_workflow_capture_notices WHERE workspace_id=%s", w2)] == ["capture_content_sealed"]


def test_content_cap_stops_content_not_metadata(env, monkeypatch):
    monkeypatch.setenv("CC_WORKFLOW_CAPTURE_CONTENT_CAP_BYTES", "0")
    w = _ws()
    t = _run(env, "content", w)
    assert (t.workflow_recorded["capture"], t.workflow_recorded["notice"]) == ("metadata", "content_cap_reached")
    assert len(_rows(env, "SELECT * FROM cc_workflow_versions WHERE workspace_id=%s", w)) == 1
    assert _rows(env, "SELECT * FROM cc_workflow_artifacts WHERE workspace_id=%s", w) == []
    import psycopg
    with psycopg.connect(env, autocommit=True) as c:
        assert [n["code"] for n in ws.Store(c, w).capture_notices()] == ["content_cap_reached"]



def test_retention_expiry_dates(env):
    w = _ws()
    _run(env, "content", w)
    c = _rows(env, "SELECT expires_at - NOW() AS left FROM cc_workflow_artifacts WHERE workspace_id=%s", w)[0]["left"]
    m = _rows(env, "SELECT expires_at - NOW() AS left FROM cc_workflow_run_links WHERE workspace_id=%s", w)[0]["left"]
    assert 29 <= c.days <= 30 and 179 <= m.days <= 180


def test_dashboard_views_run_link_run_count_and_content_free_diff(env):
    """Slice 3: the run's version link, "N runs on this version" and a diff that names the changed part."""
    import psycopg
    w = _ws()
    a = _run(env, "metadata", w)
    _run(env, "metadata", w, body=_body().replace(b"please help", b"another turn"))
    c = _run(env, "metadata", w, body=_body(tools=("read", "write")))
    wf, v1, v2 = a.workflow_recorded["workflow_id"], a.workflow_recorded["version_id"], c.workflow_recorded["version_id"]
    with psycopg.connect(env, autocommit=True) as conn:
        s = ws.Store(conn, w)
        counts = {r["version_id"]: r["run_count"] for r in s.versions(wf)}
        assert (counts[v1], counts[v2]) == (2, 1)
        assert [(r["version_id"], r["origin"]) for r in s.run_versions(a.run_id)] == [(v1, "captured")]
        assert s.run_versions("run_none") == []
        d = s.definition_diff(wf, v1, v2)
        assert d["available"] is True and d["changed"] == ["tools"] and d["tools_added_count"] == 1
        assert "write" not in json.dumps(d) and "CANARY" not in json.dumps(d)
        assert s.capture_notices() == []


def test_leakage_cell_new_columns_hold_no_planted_canaries_with_capture_off_or_metadata(env):
    """Slice 5 leakage cell (workflow_metadata, ids_only): canaries planted in the system prompt, tool names and
    schemas, and message turns never reach the definition fingerprint, definition_record, run links (with counts),
    capture notices, approvals, promotions or their audit rows, with capture off or metadata."""
    import sys
    from pathlib import Path
    import psycopg
    root = str(Path(__file__).resolve().parents[2])
    if root not in sys.path:
        sys.path.insert(0, root)
    from scripts.sandbox_e2e.leakage import canary, matrix
    markers = canary.CanarySet()
    v = markers.for_path("workflow_capture")
    tool = "tool_" + v["TOOL_ARG"].replace("-", "_")[:40]

    def body(system_extra=""):
        return json.dumps({"model": "claude-x", "system": v["PROMPT"] + " " + v["SECRET"] + system_extra, "max_tokens": 9,
                           "tools": [{"name": tool, "description": v["TOOL_RESULT"], "input_schema": {"type": "object", "description": v["PII_EMAIL"]}},
                                     {"name": "mcp__" + tool + "__x", "input_schema": {"type": "object"}}],
                           "messages": [{"role": "user", "content": v["PII_PHONE"] + " " + v["ERROR"]},
                                        {"role": "assistant", "content": v["RESPONSE"]}]}).encode()

    off_ws, meta_ws = _ws(), _ws()
    _run(env, None, off_ws, body=body())
    a = _run(env, "metadata", meta_ws, body=body())
    b = _run(env, "metadata", meta_ws, body=body(" changed"))
    _run(env, "content", meta_ws, body=body(), privacy="sealed")  # refused: a notice row, still metadata
    wf, v1, v2 = a.workflow_recorded["workflow_id"], a.workflow_recorded["version_id"], b.workflow_recorded["version_id"]
    with psycopg.connect(env, autocommit=True) as conn:
        s = ws.Store(conn, meta_ws)
        try:
            with conn.transaction():
                s.approve(wf, v1, "reviewer@example.test")
                s.promote(wf, v1, "baseline", "reviewer@example.test")
            with conn.transaction():
                s.set_approval_policy("rule", "admin@example.test")
                s.promote(wf, v2, "regression_case", "reviewer@example.test")  # rule: only the prompt changed
        finally:
            with conn.transaction():
                s.set_approval_policy("manual", "admin@example.test")
        tables = [r[0] for r in conn.execute("SELECT table_name FROM information_schema.tables WHERE table_name LIKE 'cc_workflow%%'").fetchall()]
        cells, scanned = [], set()
        for table in tables:
            assert matrix.classify("db", f"{table}.x") == "workflow_metadata"
            rows = conn.execute(f"SELECT row_to_json(t)::text FROM {table} t WHERE workspace_id IN (%s,%s)", (off_ws, meta_ws)).fetchall()
            if rows:
                scanned.add(table)
            cells += [r[0] for r in rows]
        cells += [r[0] for r in conn.execute("SELECT row_to_json(t)::text FROM cc_audit_log t WHERE resource_id IN (%s,%s,%s)",
                                              (v1, v2, meta_ws)).fetchall()]
    assert {"cc_workflow_versions", "cc_workflow_run_links", "cc_workflow_capture_notices", "cc_workflow_approvals",
            "cc_workflow_promotions", "cc_workflow_approval_policy"} <= scanned
    assert any("definition_record" in c and '"counts"' not in c for c in cells) and any('"counts"' in c for c in cells)
    assert not markers.matcher().scan(json.dumps(cells))
    assert tool not in json.dumps(cells) and "claude-x" not in json.dumps(cells)
    assert not [c for c in cells if off_ws in c], "capture off writes no row"


def test_install_content_storage_off_refuses_content_with_profile_unset(env, monkeypatch):
    monkeypatch.setenv("CC_PROXY_STORE_CONTENT", "0")
    w = _ws()
    t = _run(env, "content", w)
    assert t.workflow_recorded["capture"] == "metadata"
    assert _rows(env, "SELECT * FROM cc_workflow_artifacts WHERE workspace_id=%s", w) == []
    assert [n["code"] for n in _rows(env, "SELECT code FROM cc_workflow_capture_notices WHERE workspace_id=%s", w)] == ["capture_content_storage_off"]


def test_workspace_content_storage_off_refuses_content(env):
    w = _ws()
    ps.set_settings_source(lambda: {w: {"store_content": False}})
    t = _run(env, "content", w)
    assert t.workflow_recorded["capture"] == "metadata"
    assert _rows(env, "SELECT * FROM cc_workflow_artifacts WHERE workspace_id=%s", w) == []


def test_install_capture_level_lowers_profile(env, monkeypatch):
    monkeypatch.setenv("CC_WORKFLOW_CAPTURE", "metadata")
    w = _ws()
    t = _run(env, "content", w)
    assert t.workflow_recorded["capture"] == "metadata"
    assert _rows(env, "SELECT * FROM cc_workflow_artifacts WHERE workspace_id=%s", w) == []


def test_interleaved_definitions_reuse_versions_and_volatile_lines_do_not_split(env):
    w = _ws()
    a1 = _run(env, "metadata", w, body=_body(system=SYSTEM + "\nToday's date is 2026-11-11."))
    b = _run(env, "metadata", w, body=_body(system="x-anthropic-billing-header: cc_version=1; cch=aa\nTitle helper."))
    a2 = _run(env, "metadata", w, body=_body(system=SYSTEM + "\nToday's date is 2026-11-12."))
    b2 = _run(env, "metadata", w, body=_body(system="x-anthropic-billing-header: cc_version=2; cch=bb\nTitle helper."))
    assert len(_rows(env, "SELECT * FROM cc_workflow_versions WHERE workspace_id=%s", w)) == 2
    assert a1.workflow_recorded["version_id"] == a2.workflow_recorded["version_id"]
    assert b.workflow_recorded["version_id"] == b2.workflow_recorded["version_id"] != a1.workflow_recorded["version_id"]
    assert (a2.workflow_recorded["new_version"], b2.workflow_recorded["new_version"]) == (False, False)
    # a real prompt or tool change is still a new version
    c = _run(env, "metadata", w, body=_body(system=SYSTEM + " Be careful.\nToday's date is 2026-11-12."))
    d = _run(env, "metadata", w, body=_body(tools=("read", "grep")))
    assert c.workflow_recorded["new_version"] is True and d.workflow_recorded["new_version"] is True
    assert len(_rows(env, "SELECT * FROM cc_workflow_versions WHERE workspace_id=%s", w)) == 4


def _notices(dsn, w):
    return [n["code"] for n in _rows(dsn, "SELECT code FROM cc_workflow_capture_notices WHERE workspace_id=%s", w)]


def test_oversized_body_is_skipped_with_a_notice(env, monkeypatch):
    monkeypatch.setenv("CC_WORKFLOW_CAPTURE_MAX_BODY_BYTES", "100")
    w = _ws()
    t = _run(env, "metadata", w)
    assert t.workflow_recorded == {"capture": "skipped", "reason": "capture_body_too_large"}
    assert _rows(env, "SELECT * FROM cc_workflow_versions WHERE workspace_id=%s", w) == []
    assert _notices(env, w) == ["capture_body_too_large"]
    assert wc.queued_bytes() == 0


def test_queue_budget_skips_and_is_released_after_the_writer(env, monkeypatch):
    body = _body()
    monkeypatch.setenv("CC_WORKFLOW_CAPTURE_QUEUE_BYTES", str(len(body) + 10))
    held = TraceRecorder(agent_id="x")
    held.client_resolution = {"applied": True, "client": "c", "protection_levels": {"workflow_capture": "metadata"}}
    wc.note(held, "anthropic", body)  # holds the budget (not yet written)
    assert wc.queued_bytes() == len(body)
    w = _ws()
    t = _run(env, "metadata", w, body=body)
    assert t.workflow_recorded == {"capture": "skipped", "reason": "capture_queue_budget_exhausted"}
    assert _notices(env, w) == ["capture_queue_budget_exhausted"]
    held.identity = {"workspace": w}
    wr = TraceWriter(_Sink(env))
    wr.submit(held)
    assert wr.drain()
    assert wc.queued_bytes() == 0 and held.workflow_recorded["capture"] == "metadata"
    t2 = _run(env, "metadata", w, body=body)  # budget released: captured again
    assert t2.workflow_recorded["capture"] == "metadata"
    assert wc.queued_bytes() == 0
