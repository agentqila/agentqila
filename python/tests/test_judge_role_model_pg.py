"""A judge picks its model ONLY through Model connections (role `judge`): the binding resolves in Rust, the organization's model
allowlist is checked against the resolved model, the role's fallback replaces a per-judge one, and a breach is sent through a named
alert connector (fake post, no network). Stub client only: no provider, no key, no spend. Needs CC_TEST_POSTGRES_DSN."""
from __future__ import annotations

import pytest

from _judge_world import BODY, execs, jworld, make_judge, make_rule
from _e8_world import WS, Db, q, seed_run
from _scratch_pg import requires_postgres

pytestmark = requires_postgres

DEFAULT_BODY = {k: v for k, v in BODY.items() if k not in ("provider", "model", "price_in_per_mtok", "price_out_per_mtok")} | {"provider": "default"}
SCOPE = {"scope_kind": "workspace", "scope_id": WS, "org_id": "org_t", "workspace_id": WS}


@pytest.fixture(autouse=True)
def _never_the_live_database(monkeypatch):
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)


def bind(dsn, *models, fallback=None):
    import psycopg
    from context_compiler import models_store as ms
    with psycopg.connect(dsn, autocommit=True) as c:
        conn = ms.create_connection(c, {"name": "judge-c", "provider": "anthropic", "credential": "env:CC_MODEL_SECRET_TEST_ROLE", "data_class": "third_party",
                                        "content_allowed": "redacted", "models": list(models),
                                        "cost_table": {m: {"price_in": 3.0, "price_out": 15.0} for m in models}}, scope=SCOPE, actor="t")
        body = {"role": "judge", "connection_id": conn["connection_id"], "model": models[0], "handling": "redacted", "spend_cap_usd_day": 5.0}
        if fallback:
            body["fallback"] = {"connection_id": conn["connection_id"], "model": fallback}
        v = ms.bind_verdict(c, body, ms.op("scope_policy", {"privacy_mode": "standard", "content_storage": True, "ceiling": "content"}))
        assert v["verdict"]["allow"], v
        ms.set_binding(c, body, v, scope=SCOPE, actor="t")
        return conn["connection_id"]


def set_policy(dsn, policy):
    import psycopg
    from context_compiler import judge_config_store as cs
    with psycopg.connect(dsn, autocommit=True) as c:
        cs.save_policy(c, "org", "org_t", "org_t", None, policy, None, "t")


def test_the_judge_role_binding_supplies_the_model_price_and_key_reference():
    seen = []

    def factory(body, ctx):
        from context_compiler.judge_engine import StubJudgeClient
        seen.append((ctx.jvalues["judge_model"], ctx.jvalues["judge_key_env"], ctx.jvalues["judge_price_in"], ctx.jmodel.get("connection_id")))
        return StubJudgeClient()

    with jworld() as (dsn, eng, stub, clock):
        eng._factory = factory
        cid = bind(dsn, "claude-haiku-4-5")
        jid = make_judge(dsn, "bound", DEFAULT_BODY)
        make_rule(dsn, jid)
        seed_run(dsn)
        eng.tick_workspace(Db(dsn), WS)
        assert [e[2] for e in execs(dsn)] == ["done"]
        assert seen and seen[0] == ("claude-haiku-4-5", "CC_MODEL_SECRET_TEST_ROLE", "3.0", cid)


def test_without_a_binding_the_settings_model_stays_in_force():
    with jworld() as (dsn, eng, stub, clock):
        from context_compiler import judge_engine as je
        import psycopg
        with psycopg.connect(dsn, autocommit=True) as c:
            ctx = je.apply_role_model(c, je.EngineContext(WS, "org_t", jvalues={"judge_model": "fake-judge"}))
        assert ctx.jmodel["source"] == "settings" and ctx.jvalues["judge_model"] == "fake-judge"


def test_the_org_model_allowlist_is_checked_against_the_model_the_role_resolved_to():
    with jworld() as (dsn, eng, stub, clock):
        bind(dsn, "claude-sonnet-4-6")
        set_policy(dsn, {"allowed_models": ["claude-haiku-4-5"]})
        jid = make_judge(dsn, "blocked", DEFAULT_BODY)
        make_rule(dsn, jid)
        seed_run(dsn)
        eng.tick_workspace(Db(dsn), WS)
        assert stub.n_calls == 0
        assert [(e[2]) for e in execs(dsn)] == ["skipped_budget"]
        assert q(dsn, "SELECT skip_code FROM cc_judge_executions")[0][0] == "model_not_allowed"


def test_the_role_fallback_is_tried_once_when_the_bound_model_fails():
    from context_compiler.judge_engine import StubJudgeClient
    stub = StubJudgeClient(errors=["http_500"])
    with jworld(stub=stub) as (dsn, eng, stub, clock):
        bind(dsn, "claude-sonnet-4-6", "claude-haiku-4-5", fallback="claude-haiku-4-5")
        jid = make_judge(dsn, "fbrole", DEFAULT_BODY | {"config": {"reliability": {"retries": 0}}})
        make_rule(dsn, jid)
        seed_run(dsn)
        eng.tick_workspace(Db(dsn), WS)
        assert stub.n_calls == 2 and [e[2] for e in execs(dsn)] == ["done"]


def test_a_breach_is_sent_once_through_the_named_alert_connector_with_no_content():
    import psycopg
    from context_compiler import judge_alerts as ja
    sent = []
    with jworld() as (dsn, eng, stub, clock):
        with psycopg.connect(dsn, autocommit=True) as c:
            c.execute("INSERT INTO cc_integration_connectors (connector_id, kind, name, scope_kind, scope_id, org_id, workspace_id, config, failure_mode, enabled) "
                      "VALUES ('ic_ops','alert_webhook','ops','workspace',%s,'org_t',%s,%s::jsonb,'fail_open',true)", (WS, WS, '{"url": "https://hooks.example.org/x"}'))
            ev = ja.breach_event({"judge_id": "j1", "slug": "tone"}, 2, 0.5, 20, 0.8)
            res = ja.notify_breach(c, WS, "org_t", ["ic_ops", "ic_missing"], ev, env={"CC_CONNECTORS": "on"},
                                   post=lambda url, headers, body, timeout=10.0: (sent.append((url, body)) or ("ok", 5)))
        assert res[0]["delivered"] is True and res[1]["error_class"] == "not_available"
        assert len(sent) == 1 and "tone" in str(sent[0][1]) and "prompt" not in str(sent[0][1]).lower()
