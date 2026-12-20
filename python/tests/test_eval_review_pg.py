"""Datasets and human review (evaluation v2, E3) on a scratch Postgres (never ccdb): drafts from recorded runs in the two
tiers, the judging gate, drafts blocked from runs, claims and concurrent labels, labels with a reason, and the calibration
view. A small app with the real routes; principal and workspace come from test headers. Needs CC_TEST_POSTGRES_DSN."""
from __future__ import annotations

import contextlib
import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from _scratch_pg import requires_postgres, scratch_dsn  # noqa: E402
from context_compiler import eval_datasets as ed  # noqa: E402
from context_compiler import eval_judge as ej  # noqa: E402
from context_compiler import eval_review as rv  # noqa: E402
from context_compiler import eval_review_api  # noqa: E402
from context_compiler import eval_runner as er  # noqa: E402


@pytest.fixture(autouse=True)
def _never_the_live_database(monkeypatch):
    """The machine environment may name the live database; nothing in this file may reach it."""
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)


pytestmark = requires_postgres
WS = "ws_a"
KEY_ENV = "CC_MODEL_SECRET_E3_JUDGE"  # the model-credential rule: only CC_MODEL_SECRET_<NAME> (or an operator-listed name) may be a judge key
SECRET = "sk-ant-api03-" + "A" * 40


class _Pool:
    def __init__(self, dsn):
        self.dsn = dsn

    @contextlib.contextmanager
    def connection(self):
        import psycopg
        with psycopg.connect(self.dsn, autocommit=True) as c:
            yield c


class _Db:
    def __init__(self, dsn):
        self._pool = _Pool(dsn)


@contextlib.contextmanager
def world(mode=("standard", True, "content"), environ=None, judge_factory=None, stored=None):
    """(client, dsn, audit rows). `stored` are judging settings kept for the workspace (a real cc_eval_judging_settings row)."""
    import psycopg
    from context_compiler import catalog_store, runs
    from context_compiler.metrics.postgres import SCHEMA_SQL
    from context_compiler.dashboard import access, scope
    with scratch_dsn("cc_e3") as dsn:
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute(SCHEMA_SQL)
            c.execute(runs.RUN_TABLES_SQL)
            catalog_store.ensure_schema(c)
            c.execute("INSERT INTO cc_organizations (org_id, name) VALUES ('org_t', 'T') ON CONFLICT DO NOTHING")
            c.execute("INSERT INTO cc_workspaces (workspace_id, org_id, name) VALUES ('ws_a', 'org_t', 'A'), ('ws_b', 'org_t', 'B') ON CONFLICT DO NOTHING")
            if stored:
                c.execute("INSERT INTO cc_eval_judging_settings (workspace_id, settings) VALUES (%s, %s::jsonb)", (WS, json.dumps(stored)))
        app = FastAPI()
        audit = []

        @app.middleware("http")
        async def ctx(request, call_next):
            role = {"read": "viewer", "content": "operator", "write": "operator"}.get(request.headers.get("x-perms", "read"), "viewer")
            t1 = access._principal.set({"sub": request.headers.get("x-user", "alice"), "role": role})
            t2 = scope._scope.set({"workspace": request.headers.get("x-ws", WS)})
            try:
                return await call_next(request)
            finally:
                access._principal.reset(t1)
                scope._scope.reset(t2)

        async def strict(actor, action, resource, request, detail=""):
            if getattr(app.state, "audit_down", False):
                raise RuntimeError("down")
            audit.append((actor, action, resource, detail))

        eval_review_api.register_routes(app, lambda: _Db(dsn), strict, lambda ws: mode,
                                        lambda: [{"username": "alice", "role": "operator"}, {"username": "bob", "role": "operator"}],
                                        environ=environ if environ is not None else {}, judge_factory=judge_factory)
        app.state.dsn = dsn
        yield TestClient(app), dsn, audit, app


def H(perms="read", user="alice"):
    return {"x-perms": perms, "x-user": user, "x-ws": WS}


def seed_runs(dsn, n=6, failed=(2,), client="agent-demo", ws=WS):
    """n runs with execution events (workflow, agent, tool calls) so they have recorded structure. Returns the run ids."""
    import psycopg
    ids = []
    with psycopg.connect(dsn, autocommit=True) as c:
        for i in range(n):
            rid = str(uuid.uuid4())
            ids.append(rid)
            c.execute("INSERT INTO cc_runs (run_id, client, started_at, input_tokens) VALUES (%s,%s,NOW() - make_interval(hours => %s),%s)",
                      (rid, client, i, 500 * (i + 1)))
            c.execute("INSERT INTO cc_run_workspaces (run_id, workspace_id) VALUES (%s,%s) ON CONFLICT DO NOTHING", (rid, ws))
            t0 = datetime.now(timezone.utc) - timedelta(hours=i)
            seq = [("workflow", "started", "triage", None), ("agent", "started", "triage-agent", None)]
            for k, tool in enumerate(("search_runbook", "query_logs")):
                bad = i in failed and tool == "query_logs"
                seq.append(("tool", "failed" if bad else "succeeded", None, {"tool": tool, **({"error_class": "timeout"} if bad else {})}))
            seq += [("agent", "succeeded", "triage-agent", None), ("workflow", "succeeded", "triage", None)]
            for k, (typ, phase, label, fact) in enumerate(seq):
                c.execute("INSERT INTO cc_exec_events (workspace_id, event_id, run_id, exec_id, type, phase, label, ts, fact) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)",
                          (ws, f"{rid}-{k}", rid, f"x{k}", typ, phase, label, t0 + timedelta(seconds=k), json.dumps(fact or {"v": 1})))
    return ids


def seed_content(dsn, run_id, text, protection="redacted", client_run=True):
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as c:
        for source, body in (("user_message", text), ("assistant_response", "the answer")):
            pid = str(uuid.uuid4())
            c.execute("INSERT INTO cc_telemetry(packet_id,agent_id,input_tokens,output_tokens,compression_ratio,quality_score,latency_ms,run_id,source_name) "
                      "VALUES (%s,'a',1,1,1,1,1,%s,%s)", (pid, run_id, source))
            c.execute("INSERT INTO cc_content(packet_id, original_text, compressed_text, original_tokens, compressed_tokens, source_type, source_name, protection) "
                      "VALUES (%s,%s,%s,1,1,'chat',%s,%s)", (pid, body, body, source, protection))


def store_for(dsn, ws="ws_a"):
    return er.PgStore(_Pool(dsn).connection, workspace_id=ws)


# --- (A) datasets from traces -------------------------------------------------------------------------------------

def test_metadata_tier_makes_draft_items_from_structure_only_with_provenance():
    with world() as (c, dsn, audit, _app):
        seed_runs(dsn, n=6, failed=(2,))
        r = c.post("/api/eval/datasets/from-traces", json={"name": "prod-triage", "tier": "metadata", "n": 10, "hours": 48}, headers=H("config"))
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["added"] == 6 and body["tier"] == "metadata" and body["status"] == "draft"
        assert [a[1] for a in audit] == ["eval_dataset_from_traces"], "audited before anything was written"
        ds = store_for(dsn).get_dataset("prod-triage")
        item = ds.items[0]
        assert item["input"]["text_stored"] is False and "prompt" not in json.dumps(item).lower().replace("no prompt text", "")
        assert [t["name"] for t in item["expected_tools"]] == ["search_runbook", "query_logs"] and item["expected_steps"] == 2
        prov = item["metadata"]["provenance"]
        assert set(prov) >= {"run_id", "sampled_at", "sampled_by", "filters"} and prov["sampled_by"] == "alice"
        failed = [i for i in ds.items if i["metadata"]["outcome"] == "failed"]
        assert len(failed) == 1 and failed[0]["metadata"]["errors"]["classes"] == ["timeout"]
        st = rv.statuses(store_for(dsn), "prod-triage")
        assert {v["status"] for v in st.values()} == {"draft"} and len(st) == 6
        again = c.post("/api/eval/datasets/from-traces", json={"name": "prod-triage", "tier": "metadata"}, headers=H("config")).json()
        assert again["added"] == 0 and again["skipped"]["already_in_dataset"] == 6


def test_filters_failed_only_agent_client_and_cap():
    with world() as (c, dsn, audit, _app):
        seed_runs(dsn, n=6, failed=(1, 4))
        seed_runs(dsn, n=2, client="other-client")
        got = c.post("/api/eval/datasets/from-traces", json={"name": "f", "tier": "metadata", "failed_only": True, "clients": ["agent-demo"]}, headers=H("config")).json()
        assert got["added"] == 2
        got = c.post("/api/eval/datasets/from-traces", json={"name": "g", "tier": "metadata", "n": 3}, headers=H("config")).json()
        assert got["added"] == 3 and got["candidates"] == 8
        assert c.post("/api/eval/datasets/from-traces", json={"name": "h", "tier": "metadata", "agent": "nobody"}, headers=H("config")).json()["added"] == 0
        assert c.post("/api/eval/datasets/from-traces", json={"name": "x", "tier": "bogus"}, headers=H("config")).status_code == 422


def test_content_tier_is_refused_unless_the_judging_gate_says_content_and_never_fails_open():
    # switch is metadata (the default): Rust's blockers come back as the reasons
    with world(mode=("standard", True, "content")) as (c, dsn, audit, _app):
        seed_runs(dsn, n=2)
        r = c.post("/api/eval/datasets/from-traces", json={"name": "c", "tier": "content"}, headers=H("config"))
        assert r.status_code == 403 and r.json()["error"] == "content_tier_not_allowed" and "switch is metadata" in r.json()["reasons"][0]
        assert audit == [] and store_for(dsn).get_dataset("c") is None
    # sealed: even a stored `content` switch is lowered by Rust
    stored = {"evaluation_judging": "content", "judge_model": "claude-haiku-5-5"}
    with world(mode=("sealed", True, "content"), environ={KEY_ENV: "k"}, stored={**stored, "judge_key_env": KEY_ENV}) as (c, dsn, audit, _app):
        seed_runs(dsn, n=2)
        r = c.post("/api/eval/datasets/from-traces", json={"name": "c", "tier": "content"}, headers=H("config"))
        assert r.status_code == 403 and any("Sealed" in x for x in r.json()["reasons"])
        opts = c.get("/api/eval/review/options", headers=H()).json()
        assert opts["tiers"]["content"]["allowed"] is False and opts["tiers"]["metadata"]["allowed"] is True


def test_content_tier_scrubs_text_first_and_skips_what_the_client_or_protection_forbids(monkeypatch):
    from context_compiler import eval_traces as et
    stored = {"evaluation_judging": "content", "judge_model": "claude-haiku-5-5", "judge_key_env": KEY_ENV}
    with world(environ={KEY_ENV: "k"}, stored=stored) as (c, dsn, audit, _app):
        ids = seed_runs(dsn, n=3)
        seed_content(dsn, ids[0], f"please rotate {SECRET} for me")
        seed_content(dsn, ids[1], "sealed text", protection="encrypted")
        # ids[2] has no stored content
        monkeypatch.setattr(et, "client_limits_from_profiles", lambda: {"agent-demo": {"store_content": True}})
        r = c.post("/api/eval/datasets/from-traces", json={"name": "c", "tier": "content"}, headers=H("config"))
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["tier"] == "content" and body["added"] == 1, str(body)
        assert body["skipped"]["sealed_or_unreadable"] == 1 and body["skipped"]["no_content"] == 1
        item = store_for(dsn).get_dataset("c").items[0]
        assert SECRET not in json.dumps(item) and "REDACTED" in item["input"] and item["metadata"]["secrets_redacted"] >= 1
        assert item["metadata"]["provenance"]["trace_id"] and "expected_output" not in {k for k, v in item.items() if v}
        # a client with no profile entry fails closed
        monkeypatch.setattr(et, "client_limits_from_profiles", lambda: {})
        r = c.post("/api/eval/datasets/from-traces", json={"name": "d", "tier": "content"}, headers=H("config")).json()
        assert r["added"] == 0 and r["skipped"]["client_keeps_no_content"] == 3


def test_a_change_the_audit_cannot_record_is_not_made():
    with world() as (c, dsn, audit, app):
        seed_runs(dsn, n=2)
        app.state.audit_down = True
        r = c.post("/api/eval/datasets/from-traces", json={"name": "a", "tier": "metadata"}, headers=H("config"))
        assert r.status_code == 503 and store_for(dsn).get_dataset("a") is None


# --- drafts are not run until reviewed ----------------------------------------------------------------------------------

def test_drafts_cannot_start_a_run_until_approved_and_rejected_never_run():
    with world() as (c, dsn, audit, _app):
        seed_runs(dsn, n=3, failed=())
        c.post("/api/eval/datasets/from-traces", json={"name": "g", "tier": "metadata"}, headers=H("config"))
        s = store_for(dsn)
        ds = s.get_dataset("g")
        cfg = lambda d: er.EvalConfig(dataset=d, target=er.CallableTarget(lambda x: "a"), judge=None, metrics=["reference_check"], workspace_id="ws_a", env={}, git_sha="")  # noqa: E731
        with pytest.raises(rv.DraftItems) as e:
            er.start_run(s, cfg(ds))
        assert len(e.value.errors) == 3
        ids = [i["item_id"] for i in ds.items]
        r = c.post("/api/eval/review/goldens", json={"dataset": "g", "item_ids": ids[:2], "decision": "approved"}, headers=H("write", "bob"))
        assert r.status_code == 200 and r.json()["decided"] == 2
        c.post("/api/eval/review/goldens", json={"dataset": "g", "item_ids": ids[2:], "decision": "rejected", "reason": "no tools"}, headers=H("write", "bob"))
        assert [a[1] for a in audit if a[1].startswith("eval_golden")] == ["eval_golden_approved", "eval_golden_rejected"]
        usable = rv.usable_dataset(s, ds)
        assert len(usable) == 2 and usable.version != ds.version
        with pytest.raises(rv.DraftItems):
            er.start_run(s, cfg(ds))  # the rejected one still blocks the full set
        s.put_dataset(usable, "ws_a")
        er.start_run(s, cfg(usable))
        # an imported dataset has no review rows: approved by default
        imp = ed.from_items("imported", [{"item_id": "a", "input": "q"}])
        er.start_run(s, cfg(imp))


# --- (C) queue, claims, labels ------------------------------------------------------------------------------------------

def judged_run(dsn, n=4, run_id="r1", ws="ws_a", wrong=()):
    ds = ed.from_items("qa", [{"item_id": f"i{k}", "input": f"question {k}", "expected_output": f"answer {k}"} for k in range(n)])
    out = {i["input"]: ("nope" if i["item_id"] in wrong else i["expected_output"]) for i in ds.items}
    s = store_for(dsn, ws)
    cfg = er.EvalConfig(dataset=ds, target=er.CallableTarget(lambda x: out[x]), judge=ej.StubRubricJudge(), metrics=["reference_check", "answer_correctness"],
                        env={}, git_sha="", run_id=run_id, workspace_id=ws)
    er.run(s, er.start_run(s, cfg), cfg)
    return s


def test_label_queue_hides_the_judge_then_reveals_it_after_the_label_with_a_required_reason():
    with world() as (c, dsn, audit, _app):
        judged_run(dsn)
        q = c.get("/api/eval/review/queue?mode=label&run_id=r1", headers=H("content", "alice")).json()
        assert len(q["queue"]) == 4 and q["progress"] == {"done": 0, "total": 4}
        assert not ({"score", "pass", "judge", "judge_label", "reason"} & set(q["queue"][0]))
        e = q["queue"][0]
        body = {"run_id": "r1", "item_id": e["item_id"], "metric": e["metric"], "label": 1}
        assert c.post("/api/eval/review/labels", json=body, headers=H("content")).status_code == 422  # reason required
        r = c.post("/api/eval/review/labels", json={**body, "reason": "  correct answer\n with a key " + SECRET}, headers=H("content"))
        assert r.status_code == 200, r.text
        rev = r.json()
        assert rev["human"] == 1 and rev["judge"]["label"] in (0, 1) and "agrees" in rev and rev["judge"]["model"]
        assert audit[-1][1] == "eval_label_write" and "a key" not in audit[-1][3]
        import psycopg
        with psycopg.connect(dsn) as conn:
            why = conn.execute("SELECT reason FROM cc_eval_labels WHERE run_id='r1' AND item_id=%s AND metric=%s", (e["item_id"], e["metric"])).fetchone()[0]
        assert why.startswith("correct answer with a key") and SECRET not in why
        q2 = c.get("/api/eval/review/queue?mode=label&run_id=r1", headers=H("content", "alice")).json()
        assert q2["progress"]["done"] == 1 and len(q2["queue"]) == 3
        assert all(not (x["item_id"] == e["item_id"] and x["metric"] == e["metric"]) for x in q2["queue"])
        # viewers cannot see content at all: the route table says `content` (checked in test_eval_review_routes)


def test_claims_exclude_other_reviewers_expire_after_fifteen_minutes_and_skips_leave_the_queue():
    with world() as (c, dsn, audit, _app):
        s = judged_run(dsn, n=2)
        q = c.get("/api/eval/review/queue?mode=label&run_id=r1", headers=H("content", "alice")).json()["queue"]
        e = q[0]
        r = c.post("/api/eval/review/claim", json={"mode": "label", "target": e["target"]}, headers=H("content", "alice"))
        assert r.status_code == 200 and r.json()["reviewer"] == "alice"
        other = c.get("/api/eval/review/queue?mode=label&run_id=r1", headers=H("content", "bob")).json()["queue"]
        assert e["target"] not in [x["target"] for x in other], "bob does not see what alice holds"
        assert c.post("/api/eval/review/claim", json={"mode": "label", "target": e["target"]}, headers=H("content", "bob")).status_code == 409
        # fifteen minutes later alice's claim is gone
        later = datetime.now(timezone.utc) + timedelta(minutes=rv.CLAIM_MINUTES + 1)
        assert rv.claim(s, "label", e["target"], "bob", now=later)["reviewer"] == "bob"
        # skip with a reason: leaves the skipper's queue only
        t2 = q[1]["target"]
        assert c.post("/api/eval/review/claim", json={"mode": "label", "target": t2, "action": "skip"}, headers=H("content", "alice")).status_code == 422
        assert c.post("/api/eval/review/claim", json={"mode": "label", "target": t2, "action": "skip", "reason": "unclear question"},
                      headers=H("content", "alice")).status_code == 200
        mine = [x["target"] for x in c.get("/api/eval/review/queue?mode=label&run_id=r1", headers=H("content", "alice")).json()["queue"]]
        theirs = [x["target"] for x in c.get("/api/eval/review/queue?mode=label&run_id=r1", headers=H("content", "bob")).json()["queue"]]
        assert t2 not in mine and t2 in theirs


def test_two_reviewers_racing_for_one_cell_label_it_once_unless_double_labelling_is_on():
    with world() as (c, dsn, audit, _app):
        s = judged_run(dsn, n=1)
        e = c.get("/api/eval/review/queue?mode=label&run_id=r1", headers=H("content", "alice")).json()["queue"][0]
        barrier = threading.Barrier(2)

        def label(who):
            barrier.wait()
            try:
                return rv.submit_label(s, "r1", e["item_id"], e["metric"], 1, "fine", who)["ok"]
            except rv.ReviewError as err:
                return err.code
        with ThreadPoolExecutor(max_workers=2) as pool:
            got = sorted(str(x) for x in pool.map(label, ["alice", "bob"]))
        assert got.count("True") == 1 and got[0] in ("True", "already_labelled") and len(s.list_labels()) == 1
        # the dataset says double: the other person may label it too, the same person never twice, nobody a third time
        assert c.put("/api/eval/datasets/qa/review-settings", json={"double_label": True}, headers=H("config")).status_code == 200
        assert audit[-1][1] == "eval_dataset_review_settings"
        who_left = "bob" if len(s.list_labels()) and s.list_labels()[0]["labeller"] == "alice" else "alice"
        assert rv.submit_label(s, "r1", e["item_id"], e["metric"], 0, "disagree", who_left)["ok"]
        with pytest.raises(rv.ReviewError) as boom:
            rv.submit_label(s, "r1", e["item_id"], e["metric"], 1, "again", "alice")
        assert boom.value.code in ("already_labelled_by_you", "already_labelled")
        with pytest.raises(rv.ReviewError):
            rv.submit_label(s, "r1", e["item_id"], e["metric"], 1, "third", "carol")
        assert len(s.list_labels()) == 2


def test_assignment_reserves_an_item_for_one_reviewer():
    with world() as (c, dsn, audit, _app):
        judged_run(dsn, n=2)
        q = c.get("/api/eval/review/queue?mode=label&run_id=r1", headers=H("content", "alice")).json()["queue"]
        t = q[0]["target"]
        assert c.post("/api/eval/review/assign", json={"mode": "label", "target": t, "assignee": "mallory"}, headers=H("config")).status_code == 422
        assert c.post("/api/eval/review/assign", json={"mode": "label", "target": t, "assignee": "bob"}, headers=H("config")).status_code == 200
        assert t not in [x["target"] for x in c.get("/api/eval/review/queue?mode=label&run_id=r1", headers=H("content", "alice")).json()["queue"]]
        assert t in [x["target"] for x in c.get("/api/eval/review/queue?mode=label&run_id=r1", headers=H("content", "bob")).json()["queue"]]
        assert [a[1] for a in audit] == ["eval_review_assign"]
        assert [r["username"] for r in c.get("/api/eval/review/reviewers", headers=H("content")).json()["reviewers"]] == ["alice", "bob"]


def test_golden_queue_lists_drafts_and_progress_and_decisions_drop_them():
    with world() as (c, dsn, audit, _app):
        seed_runs(dsn, n=3, failed=())
        c.post("/api/eval/datasets/from-traces", json={"name": "g", "tier": "metadata"}, headers=H("config"))
        q = c.get("/api/eval/review/queue?mode=golden", headers=H("content", "alice")).json()
        assert len(q["queue"]) == 3 and q["progress"] == {"done": 0, "total": 3, "draft": 3, "approved": 0, "rejected": 0}
        assert q["queue"][0]["tier"] == "metadata" and q["queue"][0]["input_structure"]["text_stored"] is False
        first = q["queue"][0]["item_id"]
        c.post("/api/eval/review/goldens", json={"dataset": "g", "item_ids": [first], "decision": "approved"}, headers=H("write"))
        q = c.get("/api/eval/review/queue?mode=golden", headers=H("content", "alice")).json()
        assert len(q["queue"]) == 2 and q["progress"]["done"] == 1 and first not in [x["item_id"] for x in q["queue"]]
        assert c.post("/api/eval/review/goldens", json={"dataset": "g", "item_ids": [first], "decision": "maybe"}, headers=H("write")).status_code == 422


# --- (D) calibration view -----------------------------------------------------------------------------------------------

def test_calibration_view_reports_too_few_labels_then_rusts_status_with_confusion_and_inter_annotator_agreement():
    with world() as (c, dsn, audit, _app):
        s = judged_run(dsn, n=32, wrong=("i3", "i4"))
        view = c.get("/api/eval/review/calibration", headers=H()).json()
        assert view["groups"] == [] and view["min_labels"] == 30 and view["inter_annotator"] == []
        cells = [(x["item_id"], x["metric"]) for x in s.list_scores("r1") if x["judge_model"] not in er.NON_JUDGE_MODELS and not x["unscored"]]
        assert len(cells) == 32
        for k, (item, metric) in enumerate(cells[:10]):
            rv.submit_label(s, "r1", item, metric, 1, "ok", "alice")
        view = c.get("/api/eval/review/calibration", headers=H()).json()
        g = view["groups"][0]
        assert g["n"] == 10 and g["status"] == "too_few_labels" and g["confusion"]
        for item, metric in cells[10:]:
            rv.submit_label(s, "r1", item, metric, 1 if item not in ("i3", "i4") else 0, "ok", "alice")
        view = c.get("/api/eval/review/calibration", headers=H()).json()
        g = view["groups"][0]
        assert g["n"] == 32 and g["status"] in ("judge_ok", "needs_human_review") and g["raw_agreement"] is not None
        assert sum(x["count"] for x in g["confusion"]) == 32
        # a second person on the same cells (double labelling) gives the agreement between people
        c.put("/api/eval/datasets/qa/review-settings", json={"double_label": True}, headers=H("config"))
        for item, metric in cells:
            rv.submit_label(s, "r1", item, metric, 1 if item not in ("i3", "i4") else 0, "ok", "bob")
        view = c.get("/api/eval/review/calibration", headers=H()).json()
        assert view["inter_annotator"][0]["n"] == 32 and view["inter_annotator"][0]["raw_agreement"] == 1.0


def test_disagreements_list_the_largest_gaps_with_the_judge_side_and_csv_is_safe_for_spreadsheets():
    with world() as (c, dsn, audit, _app):
        s = judged_run(dsn, n=3, wrong=("i1",))
        scores = {(x["item_id"], x["metric"]): x for x in s.list_scores("r1")}
        item, metric = next(k for k in scores if k[1] == "answer_correctness" and k[0] == "i1")
        jl = er.rust("judge_label", {"kind": "binary", "score": scores[(item, metric)]["score"], "pass": scores[(item, metric)]["pass"]})["label"]
        rv.submit_label(s, "r1", item, metric, 1 - jl, "=HYPERLINK(\"http://x\")", "alice")
        d = c.get("/api/eval/review/queue?mode=disagreements", headers=H("content")).json()
        assert len(d["items"]) == 1 and d["items"][0]["gap"] == 1 and d["items"][0]["detail"]["output"] == "nope"
        assert d["items"][0]["detail"]["judge"]["model"]
        csv_text = c.get("/api/eval/review/labels.csv", headers=H("content")).text
        assert csv_text.splitlines()[0].startswith("run_id,item_id,metric") and "'=HYPERLINK" in csv_text and ",no," in csv_text
        assert "question" not in csv_text and "nope" not in csv_text  # ids and labels only


# --- (B) synthetic generation through the route -----------------------------------------------------------------------

def _judge_settings(url, **over):
    return {"judge_provider": "openai_compatible", "judge_base_url": url, "judge_model": "fake-model", "judge_price_in": "1.0", "judge_price_out": "2.0",
            "judge_key_env": KEY_ENV, "daily_cap_usd": "1.00", **over}


GEN = {"name": "syn", "engine": "judge_llm", "n": 10, "target": {"description": "Triage agent", "tools": [{"name": "check_service_status", "args": ["service"]}],
                                                              "source_text": "runbook text " + SECRET}}


def test_template_generation_is_free_deterministic_audited_and_makes_drafts_with_provenance():
    with world() as (c, dsn, audit, _app):
        body = {"name": "t", "engine": "template", "n": 8, "seed": 3, "target": {"description": "d", "tools": [{"name": "a", "args": ["x"]}, {"name": "b"}]}}
        r = c.post("/api/eval/datasets/generate", json=body, headers=H("config"))
        assert r.status_code == 200, r.text
        got = r.json()
        assert got["added"] == 8 and got["spend_usd"] == 0 and got["status"] == "draft" and audit[-1][1] == "eval_dataset_generate"
        ds = store_for(dsn).get_dataset("t")
        meta = ds.items[0]["metadata"]
        assert meta["generator"] == "template" and meta["seed"] == 3 and meta["version"] == "template-v1" and meta["cost_usd"] == 0
        assert {v["status"] for v in rv.statuses(store_for(dsn), "t").values()} == {"draft"}
        assert c.post("/api/eval/datasets/generate", json={**body, "n": 51}, headers=H("config")).status_code == 422  # 50 per call
        again = c.post("/api/eval/datasets/generate", json=body, headers=H("config")).json()
        assert again["added"] == 0, "the same seed gives the same cases: nothing new"
        full = {**body, "name": "big", "n": 50, "target": {"tools": [{"name": f"t{i}", "args": ["x"]} for i in range(6)]}}
        for seed in range(1, 5):
            c.post("/api/eval/datasets/generate", json={**full, "seed": seed}, headers=H("config"))
        over = c.post("/api/eval/datasets/generate", json={**full, "seed": 99}, headers=H("config"))
        assert over.status_code == 409 and over.json()["error"] == "dataset_full"


def test_model_generation_shows_price_and_cap_first_and_refuses_unknown_price_or_missing_confirmation():
    from test_eval_synth import FakeJudge
    fake = FakeJudge()
    try:
        # the switch is metadata (default): a priced judge, a key, but no confirmation
        with world(environ={KEY_ENV: "k"}, stored=_judge_settings(fake.url), judge_factory=None) as (c, dsn, audit, _app):
            p = c.post("/api/eval/datasets/generate", json={**GEN, "preview": True, "spend": {"max_usd": 0.25}}, headers=H("config")).json()
            assert p["preview"] is True and p["model"] == "fake-model" and p["estimate"]["calls"] == 1 and p["cap_usd"] == pytest.approx(0.25)
            assert p["estimate"]["estimate_usd"] > 0 and p["switch_allows_spend"] is False
            no = c.post("/api/eval/datasets/generate", json=GEN, headers=H("config"))
            assert no.status_code == 403 and any("explicit spend confirmation" in x for x in no.json()["reasons"])
            assert fake.requests == [] and audit == [] and store_for(dsn).get_dataset("syn") is None
            ok = c.post("/api/eval/datasets/generate", json={**GEN, "spend": {"confirm": True, "max_usd": 0.25}}, headers=H("config"))
            assert ok.status_code == 200, ok.text
            got = ok.json()
            assert got["added"] == 10 and got["calls"] == 1 and got["spend_usd"] == pytest.approx(1000 * 1e-6 * 1.0 + 500 * 1e-6 * 2.0, rel=0.2) or got["spend_usd"] > 0
            sent = fake.requests[0]["messages"][0]["content"]
            assert SECRET not in sent
            meta = store_for(dsn).get_dataset("syn").items[0]["metadata"]
            assert meta["generator"] == "judge_llm" and meta["model"] == "fake-model" and meta["version"] == "synth-v1" and meta["cost_usd"] > 0
            assert audit[-1][1] == "eval_dataset_generate" and SECRET not in audit[-1][3] and "runbook" not in audit[-1][3]
            # a cap lower than the most one call can cost is refused before any request
            fake.requests.clear()
            low = c.post("/api/eval/datasets/generate", json={**GEN, "name": "low", "spend": {"confirm": True, "max_usd": 0.0000001}}, headers=H("config"))
            assert low.status_code == 403 and any("over the cap" in x for x in low.json()["reasons"]) and fake.requests == []
        # an unknown price: refused whatever is confirmed
        with world(environ={KEY_ENV: "k"}, stored=_judge_settings(fake.url, judge_price_in="", judge_price_out="", judge_provider="openai_compatible")) as (c, dsn, audit, _app):
            r = c.post("/api/eval/datasets/generate", json={**GEN, "spend": {"confirm": True, "max_usd": 5}}, headers=H("config"))
            assert r.status_code == 403 and any("price" in x for x in r.json()["reasons"]), r.text
            opts = c.get("/api/eval/review/options", headers=H()).json()["generate"]["engines"]["judge_llm"]
            assert opts["price_known"] is False
        # Sealed: never, even confirmed
        with world(mode=("sealed", True, "content"), environ={KEY_ENV: "k"}, stored=_judge_settings(fake.url)) as (c, dsn, audit, _app):
            r = c.post("/api/eval/datasets/generate", json={**GEN, "spend": {"confirm": True, "max_usd": 5}}, headers=H("config"))
            assert r.status_code == 403 and any("Sealed" in x for x in r.json()["reasons"])
        # the switch is content: no confirmation needed, and the daily cap still bounds it
        with world(environ={KEY_ENV: "k"}, stored=_judge_settings(fake.url, evaluation_judging="content")) as (c, dsn, audit, _app):
            assert c.get("/api/eval/review/options", headers=H()).json()["tiers"]["content"]["allowed"] is True
            assert c.post("/api/eval/datasets/generate", json=GEN, headers=H("config")).status_code == 200
    finally:
        fake.close()
