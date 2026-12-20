"""Configurable, governed judges on a scratch Postgres with a stub judge client: no provider, no key, no socket, no spend.

Checks (design 2026-11-22): a check judge scores with no model call and no cost; a threshold decides pass and fail and the
fail actions are recorded (not in test mode); fail-open and fail-closed on a provider failure; retries and the fallback model;
evidence withheld and redacted before a model sees it; the judge cap, organization cap and rate limit in the spend gate; the
review lifecycle (a version's author cannot approve it, rollback repoints rules); the policy (allowlist, lock, per-workspace
enable list); saved test sets (refused without content storage, scrubbed, quality numbers); breach records.
Needs CC_TEST_POSTGRES_DSN."""
from __future__ import annotations

import json

import pytest

from _judge_world import BODY, execs, jworld, make_judge, make_rule, seed_runs
from _e8_world import WS, Db, q, seed_run
from _scratch_pg import requires_postgres

pytestmark = requires_postgres


@pytest.fixture(autouse=True)
def _never_the_live_database(monkeypatch):
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)


def tick(engine, dsn):
    return engine.tick_workspace(Db(dsn), WS)


def cfg_body(config, **over):
    return {**BODY, **over, "config": config}


def det_body(check, **config):
    return {"scale": "binary", "config": {"kind": "deterministic", "check": check, **config}}


def actions(dsn):
    return q(dsn, "SELECT action, tag, verdict FROM cc_judge_action_log ORDER BY action_id")


def conn(dsn):
    import psycopg
    return psycopg.connect(dsn, autocommit=True)


# ------------------------------------------------------------------------------------------------ check judges: free and local

def test_a_check_judge_scores_locally_with_no_model_call_and_no_cost():
    with jworld() as (dsn, eng, stub, clock):
        jid = make_judge(dsn, "polite", det_body({"type": "contains", "target": "output", "words": ["deploy"], "operator": "all"},
                                                  actions={"on_fail": ["flag"]}))
        make_rule(dsn, jid, pct=100.0)
        seed_run(dsn, answer="The deploy finished.")
        seed_run(dsn, answer="Nothing to report.")
        tick(eng, dsn)
        assert stub.n_calls == 0
        assert sorted(e[2] for e in execs(dsn)) == ["done", "done"]
        scores = sorted(q(dsn, "SELECT score, pass FROM cc_eval_scores WHERE judge_id IS NOT NULL"))
        assert scores == [(0.0, False), (1.0, True)]
        assert q(dsn, "SELECT COALESCE(SUM(settled_usd + reserved_usd), 0) FROM cc_judge_spend_day")[0][0] == 0
        assert [a[0] for a in actions(dsn)] == ["flag"]  # only the fail


def test_the_evidence_of_a_check_is_derived_from_what_it_reads():
    with jworld() as (dsn, eng, stub, clock):
        jid = make_judge(dsn, "ctxlen", det_body({"type": "length", "target": "context", "unit": "chars", "min": 5}), publish=True)
        body = q(dsn, "SELECT body FROM cc_judge_versions WHERE judge_id = %s", (jid,))[0][0]
        assert body["evidence"] == ["retrieval_context"]


# ------------------------------------------------------------------------------------------------ threshold, actions, test mode

def test_the_threshold_decides_and_fail_actions_are_recorded_but_not_in_test_mode():
    from context_compiler.judge_engine import StubJudgeClient
    stub = StubJudgeClient(score=2)  # 0.25 on the 0-1 scale
    with jworld(stub=stub) as (dsn, eng, stub, clock):
        live = make_judge(dsn, "strict", cfg_body({"pass_threshold": 0.5, "actions": {"on_fail": ["flag", "tag", "alert"], "tag": "needs-review"}}))
        test = make_judge(dsn, "shadow", cfg_body({"pass_threshold": 0.5, "run_mode": "test", "actions": {"on_fail": ["flag"]}}))
        make_rule(dsn, live, name="r1")
        make_rule(dsn, test, name="r2")
        seed_run(dsn)
        tick(eng, dsn)
        rows = q(dsn, "SELECT judge_id, pass FROM cc_eval_scores WHERE judge_id IS NOT NULL")
        assert sorted(r[1] for r in rows) == [False, False]
        acts = q(dsn, "SELECT judge_id, action, tag FROM cc_judge_action_log ORDER BY action_id")
        assert {a[0] for a in acts} == {live}, "test mode scores but takes no action"
        assert sorted(a[1] for a in acts) == ["alert", "flag", "tag"] and [a[2] for a in acts if a[1] == "tag"] == ["needs-review"]


def test_a_judge_saved_before_configuration_behaves_as_it_did():
    with jworld() as (dsn, eng, stub, clock):
        jid = make_judge(dsn)
        make_rule(dsn, jid)
        seed_run(dsn)
        tick(eng, dsn)
        assert stub.n_calls == 1 and actions(dsn) == []
        assert q(dsn, "SELECT pass FROM cc_eval_scores WHERE judge_id IS NOT NULL")[0][0] is True  # 0.75 against the default 0.5


# ------------------------------------------------------------------------------------------------ reliability

def test_fail_open_by_default_fail_closed_when_asked():
    from context_compiler.judge_engine import StubJudgeClient
    with jworld(stub=StubJudgeClient(errors=["http_400"])) as (dsn, eng, stub, clock):
        open_j = make_judge(dsn, "open", cfg_body({"actions": {"on_fail": ["flag"]}}))
        make_rule(dsn, open_j)
        seed_run(dsn)
        tick(eng, dsn)
        assert [e[2] for e in execs(dsn)] == ["failed"] and actions(dsn) == []
    with jworld(stub=StubJudgeClient(errors=["http_400"])) as (dsn, eng, stub, clock):
        closed = make_judge(dsn, "closed", cfg_body({"reliability": {"failure_policy": "fail_closed"}, "actions": {"on_fail": ["flag"]}}))
        make_rule(dsn, closed)
        seed_run(dsn)
        tick(eng, dsn)
        assert [e[2] for e in execs(dsn)] == ["failed"] and [a[0] for a in actions(dsn)] == ["flag"]


def test_the_fallback_model_is_tried_once_after_the_main_model_fails_and_is_capped_like_any_call():
    from context_compiler.judge_engine import StubJudgeClient
    stub = StubJudgeClient(errors=["http_500"], cost_usd=0.01)
    with jworld(stub=stub) as (dsn, eng, stub, clock):
        body = {**BODY, "provider": "anthropic", "model": "claude-sonnet-4-6", "price_in_per_mtok": 3.0, "price_out_per_mtok": 15.0,
                "config": {"reliability": {"fallback_model": "claude-haiku-4-5", "retries": 0}}}
        jid = make_judge(dsn, "fb", body)
        make_rule(dsn, jid)
        seed_run(dsn)
        tick(eng, dsn)
        assert stub.n_calls == 2 and [e[2] for e in execs(dsn)] == ["done"]
        assert q(dsn, "SELECT COUNT(*) FROM cc_eval_scores WHERE judge_id IS NOT NULL")[0][0] == 1
        assert q(dsn, "SELECT COALESCE(SUM(reserved_usd), 0) FROM cc_judge_spend_day")[0][0] == 0  # nothing left held


def test_retries_follow_the_judge_definition():
    from context_compiler.judge_engine import StubJudgeClient
    stub = StubJudgeClient(errors=["http_500"] * 5)
    with jworld(stub=stub) as (dsn, eng, stub, clock):
        jid = make_judge(dsn, "once", cfg_body({"reliability": {"retries": 0}}))
        make_rule(dsn, jid)
        seed_run(dsn)
        tick(eng, dsn)
        assert [e[2] for e in execs(dsn)] == ["dead"] and stub.n_calls == 1  # one attempt, no retry


# ------------------------------------------------------------------------------------------------ what a judge may see

def test_a_judge_receives_only_the_evidence_it_names_and_only_redacted_text():
    with jworld() as (dsn, eng, stub, clock):
        body = {**BODY, "prompt": "Q {input} A {output}", "evidence": ["input", "response"], "config": {}}
        jid = make_judge(dsn, "narrow", body)
        make_rule(dsn, jid)
        seed_run(dsn, question="Mail jane.doe@acme-corp.com about the deploy", answer="Done with sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGH",
                 context=("secret-context-text",), tools=("Bash",))
        tick(eng, dsn)
        seen = " ".join(stub.inputs_seen)
        assert stub.n_calls == 1
        assert "jane.doe@acme-corp.com" not in seen and "sk-ant-api03" not in seen, "PII and secrets never reach the judge"
        assert "secret-context-text" not in seen, "context was not named in the evidence, so it is withheld"


# ------------------------------------------------------------------------------------------------ spend gate additions

def test_a_judge_cap_stops_that_judge_only_and_writes_a_cap_event():
    from context_compiler.judge_engine import StubJudgeClient
    stub = StubJudgeClient(cost_usd=0.04)
    with jworld(stub=stub) as (dsn, eng, stub, clock):
        capped = make_judge(dsn, "capped", cfg_body({"spend": {"daily_cap_usd": 0.12}}))
        free = make_judge(dsn, "other", BODY)
        make_rule(dsn, capped, name="a", cap=5.0)
        make_rule(dsn, free, name="b", cap=5.0)
        seed_runs(dsn, 6)
        tick(eng, dsn)
        by = q(dsn, "SELECT judge_id, state, skip_code FROM cc_judge_executions")
        assert sum(1 for j, s, _ in by if j == free and s == "done") == 6
        assert sum(1 for j, s, _ in by if j == capped and s == "done") <= 2
        assert any(j == capped and c == "judge_cap" for j, _, c in by)
        assert q(dsn, "SELECT code FROM cc_judge_cap_events WHERE code = 'judge_cap'")


def test_the_organization_cap_and_the_rate_limit_apply_from_the_policy():
    from context_compiler import judge_config_store as cs
    from context_compiler.judge_engine import StubJudgeClient
    with jworld(stub=StubJudgeClient(cost_usd=0.04)) as (dsn, eng, stub, clock):
        with conn(dsn) as c:
            cs.save_policy(c, "org", "org_t", "org_t", None, {"org_daily_cap_usd": 0.1, "rate_limit_per_min": 100}, None, "admin")
        jid = make_judge(dsn, "orgbound")
        make_rule(dsn, jid, cap=5.0)
        seed_runs(dsn, 5)
        tick(eng, dsn)
        assert stub.n_calls <= 2
        assert any(e[3] == "org_cap" for e in execs(dsn, "state = 'skipped_budget'"))
    with jworld() as (dsn, eng, stub, clock):
        with conn(dsn) as c:
            cs.save_policy(c, "org", "org_t", "org_t", None, {"rate_limit_per_min": 1}, None, "admin")
        jid = make_judge(dsn, "ratelimited")
        make_rule(dsn, jid, cap=5.0)
        seed_runs(dsn, 3)
        tick(eng, dsn)
        assert stub.n_calls == 1 and any(e[3] == "rate_limit" for e in execs(dsn, "state = 'skipped_budget'"))


# ------------------------------------------------------------------------------------------------ lifecycle and separation of duties

def test_review_lifecycle_author_cannot_approve_and_rollback_repoints_rules():
    from context_compiler import judge_config_store as cs
    from context_compiler import judge_store as js
    with jworld() as (dsn, eng, stub, clock):
        req = {"require_approval": True}
        with conn(dsn) as c:
            j = js.create_judge(c, name="Rev", slug="rev", description="", scope_kind="workspace", scope_id=WS, org_id="org_t", workspace_id=WS,
                                owner="alice", body=BODY, actor="alice")
            jid = j["judge_id"]
            with pytest.raises(js.JudgeError) as e:
                js.publish(c, jid, 1, "alice", req)  # the one-step path is closed when review is required
            assert e.value.code == "review_required"
            cs.transition(c, jid, 1, "in_review", "alice", policy=req)
            with pytest.raises(js.JudgeError) as e:
                cs.transition(c, jid, 1, "approved", "alice", policy=req, approver=True)
            assert e.value.code == "self_approval" and e.value.status == 403
            with pytest.raises(js.JudgeError) as e:
                cs.transition(c, jid, 1, "approved", "bob", policy=req, approver=False)
            assert e.value.code == "approver_required"
            v1 = cs.transition(c, jid, 1, "approved", "bob", policy=req, approver=True)
            assert v1["stage"] == "approved" and v1["state"] == "published" and v1["approved_by"] == "bob"
            cs.transition(c, jid, 1, "active", "alice", policy=req)
            assert js.get_judge(c, jid)["active_version"] == 1
            # version 2: edit, review, approve, activate; a rule pinned to v1 follows a rollback
            r = make_rule(dsn, jid)
            d2 = js.new_draft(c, jid, 1, "carol")
            js.update_draft(c, jid, d2["version"], {**BODY, "config": {"pass_threshold": 0.9}}, "carol")
            cs.transition(c, jid, 2, "in_review", "carol", policy=req)
            cs.transition(c, jid, 2, "approved", "bob", policy=req, approver=True)
            with pytest.raises(js.JudgeError) as e:
                cs.transition(c, jid, 1, "retired", "bob", policy=req, approver=True)
            assert e.value.code == "in_use"  # an enabled rule runs v1
            cs.transition(c, jid, 2, "active", "carol", policy=req)
            assert [v["stage"] for v in js.list_versions(c, jid)] == ["active", "retired"]
            c.execute("UPDATE cc_judge_rules SET target_version = 2 WHERE rule_id = %s", (r,))
            back = cs.transition(c, jid, 1, "active", "bob", policy=req, approver=True)
            assert back["rolled_back_rules"] == 1
            assert js.get_judge(c, jid)["active_version"] == 1
            assert c.execute("SELECT target_version FROM cc_judge_rules WHERE rule_id = %s", (r,)).fetchone()[0] == 1
            hist = cs.history(c, jid)
            assert hist[0]["changed"] and any(ch["path"] == "config.pass_threshold" for ch in hist[0]["changes"])


def test_a_webhook_judge_always_needs_review_and_has_no_caller_by_default():
    from context_compiler import judge_config_store as cs
    from context_compiler import judge_store as js
    with jworld() as (dsn, eng, stub, clock):
        body = {"scale": "binary", "evidence": ["response"], "config": {"kind": "webhook", "webhook": {"url": "https://hooks.example.com/check"}}}
        with conn(dsn) as c:
            j = js.create_judge(c, name="Hook", slug="hook", description="", scope_kind="workspace", scope_id=WS, org_id="org_t", workspace_id=WS,
                                owner="a", body=body, actor="a")
            with pytest.raises(js.JudgeError) as e:
                js.publish(c, j["judge_id"], 1, "a", {})
            assert e.value.code == "review_required"
            with pytest.raises(js.JudgeError) as e:
                cs.transition(c, j["judge_id"], 1, "in_review", "a", policy={})  # not allowed by an empty policy: webhooks_allowed is off
            assert e.value.code == "policy_refused" and e.value.errors[0]["code"] == "webhook_not_allowed"


# ------------------------------------------------------------------------------------------------ policy

def test_the_policy_refuses_a_model_off_the_allowlist_a_locked_slug_and_stops_a_judge_at_run_time():
    from context_compiler import judge_config_store as cs
    from context_compiler import judge_store as js
    with jworld() as (dsn, eng, stub, clock):
        body = {**BODY, "provider": "anthropic", "model": "claude-opus-5-5", "price_in_per_mtok": 4.0, "price_out_per_mtok": 20.0}
        with conn(dsn) as c:
            cs.save_policy(c, "org", "org_t", "org_t", None, {"allowed_models": ["claude-haiku-4-5"], "locked_slugs": ["tone"]}, None, "admin")
            pol = cs.effective_policy(c, WS, "org_t")
            with pytest.raises(js.JudgeError) as e:
                js.create_judge(c, name="Big", slug="big", description="", scope_kind="workspace", scope_id=WS, org_id="org_t", workspace_id=WS,
                                owner="a", body=body, actor="a", policy=pol)
            assert e.value.code == "policy_refused" and e.value.errors[0]["code"] == "model_not_allowed"
            with pytest.raises(js.JudgeError) as e:
                js.create_judge(c, name="Tone", slug="tone", description="", scope_kind="workspace", scope_id=WS, org_id="org_t", workspace_id=WS,
                                owner="a", body=BODY, actor="a", policy=pol)
            assert e.value.code == "locked_by_org"
        # a version approved before the policy tightened is skipped at run time, with a code
        jid = make_judge(dsn, "legacy", body)
        make_rule(dsn, jid)
        seed_run(dsn)
        tick(eng, dsn)
        assert stub.n_calls == 0 and [e[3] for e in execs(dsn)] == ["model_not_allowed"]


def test_a_workspace_policy_can_only_tighten_and_has_an_enable_list():
    from context_compiler import judge_config_store as cs
    with jworld() as (dsn, eng, stub, clock):
        with conn(dsn) as c:
            cs.save_policy(c, "org", "org_t", "org_t", None, {"allowed_models": ["claude-haiku-4-5", "claude-sonnet-4-6"], "workspace_daily_cap_usd": 3.0}, None, "admin")
            cs.save_policy(c, "workspace", WS, "org_t", WS, {"allowed_models": ["claude-haiku-4-5"], "workspace_daily_cap_usd": 9.0, "usable_slugs": ["tone"]}, None, "admin")
            eff = cs.effective_policy(c, WS, "org_t")
        assert eff["allowed_models"] == ["claude-haiku-4-5"] and eff["workspace_daily_cap_usd"] == 3.0 and eff["usable_slugs"] == ["tone"]


# ------------------------------------------------------------------------------------------------ test sets, quality, breach

def test_saved_test_sets_need_content_storage_are_scrubbed_and_give_quality_numbers():
    from context_compiler import judge_config_store as cs
    from context_compiler import judge_store as js
    with jworld() as (dsn, eng, stub, clock):
        items = [{"item_id": f"i{n}", "input": "q jane.doe@acme-corp.com", "response": f"a {n}", "human": n % 2 == 0} for n in range(4)]
        with conn(dsn) as c:
            with pytest.raises(js.JudgeError) as e:
                cs.save_test_set(c, WS, "", "set", items, "a", False)
            assert e.value.code == "content_storage_off"
            s = cs.save_test_set(c, WS, "", "set", items, "a", True)
            text = json.dumps(s["items"])
            assert "jane.doe@acme-corp.com" not in text and s["items"][0]["human"] is True
            results = [{"item_id": it["item_id"], "value": 1.0 if it["human"] else 0.0} for it in s["items"]]
            qual = cs.quality_of(results, s["items"], 0.5)
            assert qual["agreement"] == 1.0 and qual["n"] == 4 and qual["status"] == "uncalibrated"  # fewer than 20 labels


def test_a_breach_is_recorded_once_a_day_and_failures_link_to_runs():
    from context_compiler.judge_engine import StubJudgeClient
    with jworld(stub=StubJudgeClient(score=1)) as (dsn, eng, stub, clock):
        jid = make_judge(dsn, "watched", cfg_body({"breach": {"min_pass_rate": 0.9, "min_samples": 3}}))
        make_rule(dsn, jid)
        runs = seed_runs(dsn, 4)
        tick(eng, dsn)
        rows = q(dsn, "SELECT judge_id, samples, pass_rate FROM cc_judge_breaches")
        assert len(rows) == 1 and rows[0][0] == jid and rows[0][2] == 0.0
        from context_compiler import judge_config_store as cs
        with conn(dsn) as c:
            f = cs.failures(c, WS, jid)
            assert sorted(x["run_id"] for x in f) == sorted(runs)
            t = cs.trend(c, WS, jid, 7)
            assert t and t[0]["pass_rate"] == 0.0


def test_the_dry_run_calls_nothing_and_shows_what_would_happen():
    from context_compiler import judge_engine as je
    body = {**BODY, "provider": "anthropic", "model": "claude-haiku-4-5", "price_in_per_mtok": 1.0, "price_out_per_mtok": 5.0,
            "config": {"pass_threshold": 0.7, "actions": {"on_fail": ["flag"]}}}
    r = je.dry_run(body, {"input": "q jane.doe@acme-corp.com", "response": "a"}, scripted={"score": 2}, slug="x")
    assert r["outcome"]["verdict"] == "fail" and r["outcome"]["actions"] == ["flag"] and r["scripted"] is True
    assert "jane.doe@acme-corp.com" not in r["rendered_prompt"] and r["estimate_usd"] > 0
    d = je.dry_run(det_body({"type": "regex", "target": "output", "pattern": "^ok$", "must": "match"}), {"input": "", "response": "ok"})
    assert d["value"] == 1.0 and d["outcome"]["verdict"] == "pass" and d["scripted"] is False
    w = je.dry_run({"scale": "binary", "evidence": ["response"], "config": {"kind": "webhook", "webhook": {"url": "https://h.example.com/x"}}},
                   {"input": "", "response": "a"}, scripted={"verdict": False})
    assert w["outcome"]["verdict"] == "fail"


def test_a_webhook_judge_fails_with_a_code_when_no_caller_exists_and_uses_a_supplied_one():
    with jworld() as (dsn, eng, stub, clock):
        body = {"scale": "binary", "evidence": ["response"], "config": {"kind": "webhook", "webhook": {"url": "https://hooks.example.com/check"}, "actions": {"on_fail": ["flag"]}}}
        import psycopg
        from context_compiler import judge_config_store as cs
        from context_compiler import judge_store as js
        with psycopg.connect(dsn, autocommit=True) as c:
            cs.save_policy(c, "org", "org_t", "org_t", None, {"webhooks_allowed": True}, None, "admin")
            j = js.create_judge(c, name="Hook", slug="hook", description="", scope_kind="workspace", scope_id=WS, org_id="org_t", workspace_id=WS, owner="a", body=body, actor="a",
                                policy=cs.effective_policy(c, WS, "org_t"))
            c.execute("UPDATE cc_judge_versions SET state='published', stage='active', approved_by='b' WHERE judge_id = %s", (j["judge_id"],))
        make_rule(dsn, j["judge_id"])
        seed_run(dsn)
        tick(eng, dsn)
        assert [(e[2], e[4]) for e in execs(dsn)] == [("failed", "webhook_unavailable")] and stub.n_calls == 0


def test_a_workspace_enable_list_blocks_an_inherited_judge_from_a_rule_but_not_its_own():
    from context_compiler import judge_config_store as cs
    from context_compiler import judge_store as js
    with jworld() as (dsn, eng, stub, clock):
        with conn(dsn) as c:
            org_j = js.create_judge(c, name="Tone", slug="tone", description="", scope_kind="org", scope_id="org_t", org_id="org_t", workspace_id=None,
                                    owner="admin", body=BODY, actor="admin")
            own = js.create_judge(c, name="Own", slug="own", description="", scope_kind="workspace", scope_id=WS, org_id="org_t", workspace_id=WS,
                                  owner="a", body=BODY, actor="a")
            cs.save_policy(c, "workspace", WS, "org_t", WS, {"usable_slugs": ["something-else"]}, None, "admin")
            with pytest.raises(js.JudgeError) as e:
                cs.assert_usable(c, WS, "org_t", {"target_kind": "judge", "target_id": org_j["judge_id"]})
            assert e.value.code == "not_enabled_here"
            cs.assert_usable(c, WS, "org_t", {"target_kind": "judge", "target_id": own["judge_id"]})  # its own judge is always usable
            cs.save_policy(c, "workspace", WS, "org_t", WS, {"usable_slugs": ["tone"]}, None, "admin")
            cs.assert_usable(c, WS, "org_t", {"target_kind": "judge", "target_id": org_j["judge_id"]})
