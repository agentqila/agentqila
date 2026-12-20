"""Isolation suite, embedded cases (C3 R3 Task 11): two workspaces with marker names, an embedded host in each (and a
person acting through each), against the real dashboard routes on a scratch Postgres.

- 0 bytes of the other workspace's names or ids in any bundle a host holds (its own and its person's);
- 0 rows of the other workspace from uploads: every run, charge, host and decision lands in the uploader's workspace;
  records naming the other workspace are refused; a host id cannot be reused across workspaces; a lease of the other
  workspace can be neither settled nor charged; a person of the other workspace cannot be acted for;
- cache keys never collide (memory: per person and workspace; disk: per control plane, credential, workspace);
- no prompt or reply text is stored anywhere."""
from __future__ import annotations

import gzip
import json
import secrets
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
pytest.importorskip("fastapi")

sys.path.insert(0, str(Path(__file__).resolve().parent))

import _embedded_pg as epg  # noqa: E402

from context_compiler import embedded, embedded_core as ec, identity, idp_store, project_store, runtime_api  # noqa: E402
from context_compiler import cost_store as cs  # noqa: E402
from context_compiler import runtime_store as rs  # noqa: E402
from context_compiler import workspace_store as wstore  # noqa: E402
from context_compiler.embedded import Refused  # noqa: E402

MARK = {"a": "ZZ_ALPHA_MARK", "b": "ZZ_BRAVO_MARK"}


@pytest.fixture
def two(monkeypatch):
    import psycopg
    seed = runtime_api.new_seed()
    for k, v in epg.runtime_env(seed).items():
        monkeypatch.setenv(k, v)
    with scratch_dsn("cc_emb_iso") as dsn:
        epg.schema(dsn)
        app = epg.app_for(dsn)
        side = {}
        with psycopg.connect(dsn) as conn:
            wstore.mirror_users(conn, [("zzalphaperson", "viewer", True), ("zzbravoperson", "viewer", True)], complete=False)
            for s, person in (("a", "zzalphaperson"), ("b", "zzbravoperson")):
                ws = wstore.create_workspace(conn, f"{MARK[s]} team", "", [], None, [person], [], False, "setup")
                sp = idp_store.create_service_principal(conn, f"{MARK[s].lower()}-sp", "setup")["principal_id"]
                wstore.set_member(conn, ws, sp, "user", "setup")
                rs.set_runtime(conn, ws, {"placement": "proxy_or_embedded"}, "setup")
                prj = project_store.create_project(conn, ws, f"{MARK[s]} project", [person, sp], [], "setup")
                cs.put_budget(conn, ws, "50", 80, "block", "setup")
                side[s] = SimpleNamespace(
                    ws=ws, sp=sp, person=person, prj=prj,
                    sp_tok=wstore.create_token(conn, ws, sp, "rt", 30),
                    person_tok=wstore.create_token(conn, ws, person, "rt", 30))
            conn.commit()
        c = epg.client_for(app)
        yield SimpleNamespace(dsn=dsn, app=app, c=c, **side)
        identity.close_auth_events()
        resolver = app.state.runtime_resolver()
        if resolver is not None:
            resolver.close()


def _sql(t, q, args=()):
    import psycopg
    with psycopg.connect(t.dsn) as conn:
        cur = conn.execute(q, args)
        return cur.fetchall() if cur.description else []


def _rt(t, s, **kw):
    return epg.runtime_for(t.c, getattr(t, s).sp_tok["token"], getattr(t, s).ws, **kw)


def _payloads(t, rt) -> list:
    """The verified canonical payload of every bundle the runtime holds."""
    k = t.c.get("/api/runtime/keys").json()
    out = []
    for h in rt._held.values():
        aud = [ec_token_id(rt._cred._token)] + ([ec_token_id(h.user_token)] if h.user_token else [])
        v = ec.runtime_verify(token=h.token, keys=k["keys"], expect={"kind": "bundle", "iss": k["iss"], "aud": aud})
        assert v.get("ok"), v
        out.append(v["payload"] if isinstance(v["payload"], str) else json.dumps(v["payload"]))
    return out


def ec_token_id(tok):
    from context_compiler import embedded_control as ctl
    return ctl.token_id(tok)


def test_bundles_hold_zero_bytes_of_the_other_workspace(two):
    for s, other in (("a", "b"), ("b", "a")):
        me = getattr(two, s)
        rt = _rt(two, s)
        epg.call(rt, project=me.prj)
        with rt.acting_as(user_token=me.person_tok["token"], project=me.prj):
            epg.call(rt)
        payloads = _payloads(two, rt)
        assert len(payloads) == 2
        theirs = getattr(two, other)
        forbidden = (MARK[other], MARK[other].lower(), theirs.ws, theirs.sp, theirs.prj, theirs.person,
                     theirs.sp_tok["token_id"], theirs.person_tok["token_id"])
        for p in payloads:
            assert MARK[s] in p  # the bundle does carry its own workspace's name (control for the check below)
            for needle in forbidden:
                assert needle not in p, (s, needle)
            for tok in rt._held.values():
                assert all(needle not in tok.token for needle in forbidden)
        rt.close()


def test_uploads_land_only_in_the_uploaders_workspace(two):
    rts = {s: _rt(two, s) for s in ("a", "b")}
    for s, rt in rts.items():
        me = getattr(two, s)
        for _ in range(3):
            epg.call(rt, project=me.prj)
        with rt.acting_as(user_token=me.person_tok["token"], project=me.prj):
            epg.call(rt)
        rt.close()
    for s, other in (("a", "b"), ("b", "a")):
        me, them = getattr(two, s), getattr(two, other)
        hosts = {h for (h,) in _sql(two, "SELECT host_id FROM cc_runtime_hosts WHERE workspace_id = %s", (me.ws,))}
        assert hosts and hosts == set(rts[s]._hosts.values())
        # every charge from this side's hosts is this side's
        assert _sql(two, "SELECT count(*) FROM cc_runtime_charges WHERE host_id = ANY(%s) AND workspace_id <> %s",
                    (list(hosts), me.ws)) == [(0,)]
        assert _sql(two, "SELECT count(*) FROM cc_runtime_charges WHERE workspace_id = %s", (me.ws,)) == [(4,)]
        # runs: attributed to this workspace, with this side's principals only
        runs = _sql(two, "SELECT principal_id, chain FROM cc_run_workspaces WHERE workspace_id = %s", (me.ws,))
        assert runs and all(p in (me.sp, me.person) and set(c or []) <= {me.sp, me.person} for p, c in runs)
        assert all(them.sp not in (c or []) and them.person not in (c or []) for _, c in runs)
        # decision summaries stored for this side's requests name this side's workspace only (4 calls)
        details = [d for (d,) in _sql(two, """SELECT s.detail FROM cc_trace_steps s JOIN cc_run_workspaces w
                                              ON w.run_id = s.run_id WHERE s.component = 'decision_summary'
                                              AND w.workspace_id = %s""", (me.ws,)) if "summary" in (d or {})]
        assert len(details) == 4
        for detail in details:
            summary = json.loads(detail["summary"]) if isinstance(detail["summary"], str) else detail["summary"]
            assert summary["identify"]["workspace"] == me.ws and summary["identify"]["principal"] in (me.sp,
                                                                                                    me.person)
    assert epg.text_columns_containing(two.dsn, "hello there") == []  # no prompt text stored anywhere
    assert epg.text_columns_containing(two.dsn, '"hi"') == []


def _upload(t, s, records, host=None, user=None):
    me = getattr(t, s)
    h = {"X-CC-Token": me.sp_tok["token"], "X-CC-Host": host or "host_" + secrets.token_hex(6),
         "X-CC-SDK": "python/0.2.0", "X-CC-Core-Build": "t", "Idempotency-Key": secrets.token_hex(8),
         "Content-Encoding": "gzip", "Content-Type": "application/json"}
    if user:
        h["X-CC-User-Token"] = user
    return t.c.post("/api/runtime/records", content=gzip.compress(json.dumps(records).encode()), headers=h)


def _usage(rid, **kw):
    return {"kind": "usage", "request_id": rid, "ts": int(time.time() * 1000), "model": epg.MODEL,
            "input_tokens": 100, "output_tokens": 10, **kw}


def test_records_hosts_leases_and_people_of_the_other_workspace_are_refused(two):
    a, b = two.a, two.b
    before = _sql(two, "SELECT count(*) FROM cc_runtime_charges WHERE workspace_id = %s", (b.ws,))
    r = _upload(two, "a", [_usage("x1", workspace=b.ws, org="org_default"), _usage("x2", principal=b.sp),
                           _usage("x3", chain=[b.person, a.sp], principal=b.person),
                           {"kind": "run_begin", "run_id": "r1", "ts": 1, "project": b.prj}])
    assert r.status_code == 200 and r.json()["accepted"] == 0
    assert {x["code"] for x in r.json()["refusals"]} == {"record_scope_mismatch"}
    # B's person token presented by A's runtime: A's principal is not a member of B
    r = _upload(two, "a", [_usage("x4")], user=b.person_tok["token"])
    assert r.status_code == 403 and r.json() == {"error": "workspace_not_permitted"}
    rt = _rt(two, "a")
    with rt.acting_as(user_token=b.person_tok["token"]):
        with pytest.raises(Refused) as e:
            rt.begin("/v1/messages", {}, epg.body())
    assert e.value.code == "workspace_not_permitted"
    # a host id is bound to its first workspace
    bh = "host_" + secrets.token_hex(6)
    assert _upload(two, "b", [_usage("y1")], host=bh).json()["accepted"] == 1
    r = _upload(two, "a", [_usage("y2")], host=bh)
    assert r.status_code == 409 and r.json() == {"error": "host_conflict"}
    # B's lease: A can neither settle it nor charge usage to it
    rb = _rt(two, "b")
    epg.call(rb, project=b.prj)
    b_lease = rb._held[""].lease.lease_id
    lease_h = {"X-CC-Token": a.sp_tok["token"], "X-CC-Host": "host_" + secrets.token_hex(6), "X-CC-SDK": "python/0",
               "X-CC-Core-Build": "t"}
    r = two.c.post("/api/runtime/lease", json={"op": "settle", "lease_id": b_lease}, headers=lease_h)
    assert (r.status_code, r.json()) == (404, {"error": "lease_not_found"})
    r = _upload(two, "a", [_usage("z1", lease_id=b_lease)])
    assert r.json()["refusals"] == [{"index": 0, "code": "lease_not_found"}]
    used = _sql(two, "SELECT used_micros FROM cc_runtime_charges c JOIN cc_budget_leases l USING (lease_id) "
                     "WHERE l.lease_id = %s", (b_lease,))
    assert _sql(two, "SELECT state, requests FROM cc_budget_leases WHERE lease_id = %s", (b_lease,)) == [
        ("active", len(used))]  # still active, and only B's own requests on it
    after = _sql(two, "SELECT count(*) FROM cc_runtime_charges WHERE workspace_id = %s", (b.ws,))
    assert after[0][0] == before[0][0] + 1  # only B's own y1
    rb.close()


def test_cache_keys_never_collide(two, tmp_path):
    d = tmp_path / "runtime"
    ra, rb = _rt(two, "a", disk_cache_dir=str(d)), _rt(two, "b", disk_cache_dir=str(d))
    epg.call(ra, project=two.a.prj)
    epg.call(rb, project=two.b.prj)
    files = sorted(p.name for p in d.glob("bundle-*.json"))
    assert len(files) == 2  # one per (control plane, credential, workspace)
    assert ra._disk_path("") != rb._disk_path("")
    # memory: the runtime's own bundle and each person's are separate entries
    with ra.acting_as(user_token=two.a.person_tok["token"]):
        epg.call(ra, project=two.a.prj)
    person_key = ra._key(embedded._Acting(two.a.person_tok["token"], two.a.person_tok["token_id"]))
    assert sorted(ra._held) == sorted(["", person_key])
    assert two.a.person_tok["token_id"] not in person_key  # keyed by an HMAC of the whole token, not its public id
    # B's cache file under A's name is not used by A (audience), A fetches its own
    pa = ra._disk_path("")
    pa.write_text(rb._disk_path("").read_text(encoding="utf-8"), encoding="utf-8")
    fetches = sum(1 for _, p in ra._client.transport.requests if p == "/api/runtime/policy")
    a2 = _rt(two, "a", disk_cache_dir=str(d))
    epg.call(a2, project=two.a.prj)
    assert sum(1 for _, p in a2._client.transport.requests if p == "/api/runtime/policy") == 1
    assert a2._held[""].workspace == two.a.ws
    for rt in (ra, rb, a2):
        rt.close()
    assert fetches == 2


def test_the_epoch_poll_answers_counters_and_a_clock_only(two):
    """GET /api/runtime/epoch is install-wide counters: no name, id or row of either workspace (Task 12 coverage)."""
    for s in ("a", "b"):
        me = getattr(two, s)
        r = two.c.get("/api/runtime/epoch", headers={"X-CC-Token": me.sp_tok["token"], "X-CC-Host": "host_" + secrets.token_hex(6),
                                                     "X-CC-SDK": "python/0.2.0", "X-CC-Core-Build": "t"})
        assert r.status_code == 200 and set(r.json()) == {"auth_epoch", "policy_version", "now"}, r.text
        assert not any(x in r.text for x in (*MARK.values(), two.a.ws, two.b.ws)), r.text


def test_the_application_and_skills_reads_answer_only_the_callers_application(two):
    """GET /api/runtime/application and GET /api/runtime/skills (Task 12 coverage): an application of each workspace,
    called with its own credential, shows its own application and none of the other workspace's name, id or workspace;
    a credential bound to no application is refused, never answered with another workspace's."""
    import psycopg
    from context_compiler import application_store
    apps = {}
    with psycopg.connect(two.dsn) as conn:
        for s in ("a", "b"):
            me = getattr(two, s)
            app = application_store.create(conn, me.ws, {"name": f"{MARK[s]}_application", "client_profile": "claude_code"},
                                           "setup")
            apps[s] = (app, wstore.create_token(conn, me.ws, app["principal_id"], "rt", 30))
        conn.commit()

    def get(path, token):
        return two.c.get(path, headers={"X-CC-Token": token, "X-CC-Host": "host_" + secrets.token_hex(6),
                                        "X-CC-SDK": "python/0.2.0", "X-CC-Core-Build": "t"})

    for s, other in (("a", "b"), ("b", "a")):
        foreign = [MARK[other], getattr(two, other).ws, apps[other][0]["application_id"], apps[other][0]["principal_id"]]
        mine = apps[s][0]
        r = get("/api/runtime/application", apps[s][1]["token"])
        assert r.status_code == 200 and mine["application_id"] in r.text, r.text
        assert not any(x in r.text for x in foreign), r.text
        r = get("/api/runtime/skills", apps[s][1]["token"])
        assert r.status_code in (200, 404), r.text
        assert not any(x in r.text for x in foreign), r.text
        for path in ("/api/runtime/application", "/api/runtime/skills"):  # the workspace's unbound service principal
            r = get(path, getattr(two, s).sp_tok["token"])
            assert r.status_code in (403, 404), r.text
            assert not any(x in r.text for x in foreign), r.text


def _post(two, s, path, body):
    me = getattr(two, s)
    return two.c.post(path, json=body, headers={"X-CC-Token": me.sp_tok["token"], "X-CC-Host": "host_" + secrets.token_hex(6),
                                                "X-CC-SDK": "python/0.2.0", "X-CC-Core-Build": "t"})


def test_the_write_routes_of_applications_agents_and_evaluations_never_reach_the_other_workspace(two):
    """POST /api/runtime/agents/heartbeat, /api/runtime/application/proposals, /api/runtime/application/evaluate and
    /api/runtime/evaluations (Task 12 coverage). B has a run, an application with a named agent bound to its service
    principal and an evaluation source; A's credential names B's agent and B's run id: every answer is a refusal that
    carries nothing of B, and the rows each route writes land in the caller's own workspace only."""
    import psycopg
    a, b = two.a, two.b
    from context_compiler import application_store
    with psycopg.connect(two.dsn) as conn:
        app = application_store.create(conn, b.ws, {"name": f"{MARK['b']}_application", "client_profile": "codex",
                                                    "agents": {"researcher": {}}}, "setup")
        conn.execute("UPDATE cc_applications SET principal_id = %s WHERE application_id = %s", (b.sp, app["application_id"]))
        conn.commit()
    assert _upload(two, "b", [_usage("e1", run_id="run1")]).status_code == 200  # B's run "run1"
    foreign = [MARK["b"], b.ws, b.sp, b.prj, app["application_id"]]

    def clean(r):
        assert not any(x in r.text for x in foreign), r.text
        return r

    beat = {"agent": "researcher", "instance_id": "instance_1234567890", "sdk_version": "python/test",
            "config_version": 1, "workspace_config_version": 0, "sequence": 1, "health": {"queued_records": 1}}
    assert _post(two, "b", "/api/runtime/agents/heartbeat", beat).status_code == 200  # the control: B's own works
    assert clean(_post(two, "a", "/api/runtime/agents/heartbeat", beat)).status_code in (400, 403)
    assert clean(_post(two, "a", "/api/runtime/agents/heartbeat", {**beat, "workspace_id": b.ws})).status_code in (400, 403)
    assert {w for (w,) in _sql(two, "SELECT workspace_id FROM cc_agent_instances")} == {b.ws}

    prop = {"framework": "langgraph", "name": "alpha-proposed"}
    r = clean(_post(two, "a", "/api/runtime/application/proposals", prop))
    assert r.status_code == 200 and r.json()["state"] == "pending", r.text
    assert _sql(two, "SELECT workspace_id FROM cc_application_proposals WHERE name = 'alpha-proposed'") == [(a.ws,)]
    assert _sql(two, "SELECT count(*) FROM cc_application_proposals WHERE workspace_id = %s", (b.ws,)) == [(0,)]

    evaluation = {"run_id": "run1", "evaluator": "contract", "version": 1, "dataset": "incident", "synthetic": True,
                  "checks": {"correct": True}}
    for path, body in (("/api/runtime/application/evaluate", {"run_id": "run1"}), ("/api/runtime/evaluations", evaluation)):
        mine = _post(two, "b", path, body)
        assert mine.status_code != 404, mine.text  # B's own run is found (its own gates may still refuse)
        theirs = clean(_post(two, "a", path, body))
        assert theirs.status_code == 404 and theirs.json()["error"] == "evaluation_source_not_found", theirs.text


def test_the_agent_proposal_and_bedrock_routes_land_in_the_callers_workspace_only(two):
    """POST /api/runtime/agent/proposals, /api/runtime/managed/bedrock/tool-check and /api/runtime/managed/bedrock/traces:
    none takes a workspace id; the credential names it. B has an application with a registered agent and a recorded
    check; A calls each route with its own credential (and B's names in the body): no answer carries anything of B, no
    5xx, and the rows each route writes are never in B's workspace."""
    import psycopg
    a, b = two.a, two.b
    from context_compiler import application_store
    with psycopg.connect(two.dsn) as conn:
        app_a = application_store.create(conn, a.ws, {"name": f"{MARK['a']}_application", "client_profile": "codex",
                                                      "agents": {"alpha-registered": {}}}, "setup")
        app_b = application_store.create(conn, b.ws, {"name": f"{MARK['b']}_application", "client_profile": "codex",
                                                      "agents": {"beta-registered": {}}}, "setup")
        conn.execute("UPDATE cc_applications SET principal_id = %s WHERE application_id = %s", (a.sp, app_a["application_id"]))
        conn.execute("UPDATE cc_applications SET principal_id = %s WHERE application_id = %s", (b.sp, app_b["application_id"]))
        conn.commit()
    foreign = [MARK["b"], b.ws, b.sp, b.prj, app_b["application_id"], "beta-registered"]

    def clean(r):
        assert r.status_code < 500, (r.status_code, r.text)
        assert not any(x in r.text for x in foreign), r.text
        return r

    def b_rows():
        tables = ("cc_agent_proposals", "cc_managed_checks", "cc_otlp_spans_seen")
        return {t: _sql(two, f"SELECT count(*) FROM {t} WHERE workspace_id = %s", (b.ws,)) for t in tables}

    before = b_rows()
    clean(_post(two, "a", "/api/runtime/agent/proposals", {"agent": "alpha-proposed", "framework": "langgraph",
                                                            "workspace_id": b.ws, "application_id": app_b["application_id"]}))
    event = {"messageVersion": "1.0", "agent": {"name": "beta-registered"}, "actionGroup": "grp",
             "function": "refund_payment", "parameters": [], "workspace_id": b.ws}
    clean(_post(two, "a", "/api/runtime/managed/bedrock/tool-check", {"event": event, "agent": "beta-registered"}))
    clean(_post(two, "a", "/api/runtime/managed/bedrock/traces", {"workspace_id": b.ws, "traces": []}))
    assert b_rows() == before, "a call with A's credential wrote into B's workspace"
    assert _sql(two, "SELECT count(*) FROM cc_agent_proposals WHERE agent = 'alpha-proposed' AND workspace_id = %s", (b.ws,)) == [(0,)]
