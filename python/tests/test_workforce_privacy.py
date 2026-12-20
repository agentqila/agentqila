"""The restrictive profile is enforced at startup and over actual proxy HTTP calls."""
import json
import logging
import os

import pytest

from context_compiler import workforce_privacy as wp


def test_profile_locks_recorders_and_rejects_unsupported_deployments():
    env = {wp.PROFILE_ENV: wp.PROFILE, "CC_PROXY_STORE_CONTENT": "1", "CC_PROXY_OTEL": "1",
           "CC_OTEL_ENDPOINT": "https://collector.invalid", "CC_PROXY_HOST": "localhost"}
    assert wp.apply(env)
    assert all(env[k] == v for k, v in wp.LOCKED.items())
    assert "CC_OTEL_ENDPOINT" not in env
    for extra in ({"CC_INSTALL_MODE": "shared"}, {"CC_PROXY_HOST": "0.0.0.0"}, {wp.PROFILE_ENV: "typo"}):
        with pytest.raises(ValueError):
            wp.apply({wp.PROFILE_ENV: wp.PROFILE, **extra})
    assert not wp.apply({})


def test_rights_manifest_requires_explicit_reviewed_scope():
    from context_compiler.privacy_requests import validate
    good = {"case_id": "case-1", "org_id": "org_a", "workspace_id": "ws_a", "run_ids": ["run-a"]}
    assert validate(good)["run_ids"] == ["run-a"]
    for invalid in ([], {**good, "run_ids": []}, {**good, "run_ids": ["'; DROP TABLE cc_runs"]},
                    {**good, "workspace_id": ""}, {**good, "run_ids": "run-a"}, {**good, "principal_id": "someone"}):
        with pytest.raises(ValueError):
            validate(invalid)


def test_no_capture_profile_forwards_but_has_no_activity_read_or_write_surface(monkeypatch):
    import proxy_session as ps
    previous_disable = logging.root.manager.disable
    for key in (*wp.LOCKED, wp.PROFILE_ENV, "CC_OTEL_ENDPOINT"):
        monkeypatch.setenv(key, os.environ.get(key, ""))
    monkeypatch.setenv(wp.PROFILE_ENV, wp.PROFILE)
    monkeypatch.setenv("CC_PROXY_HOST", "localhost")
    monkeypatch.setenv("CC_INSTALL_MODE", "local")
    # Hostile inherited settings are overridden before any recorder opens.
    monkeypatch.setenv("CC_PROXY_STORE_CONTENT", "1")
    monkeypatch.setenv("CC_PROXY_DEBUG_LOG", "must-not-be-created.log")
    session = None
    try:
        proxy = ps.load_proxy("cc_workforce_test")
        assert proxy.WORKFORCE_PRIVATE
        assert proxy.pg_sink is None and proxy.trace_writer is None and proxy.pusher is None
        assert not proxy.STORE_CONTENT and proxy.DEBUG_LOG_PATH is None and not proxy.PROMPT_CFG.enabled
        assert proxy.otel_exporter is None and not proxy.CHECKPOINT.enabled
        assert proxy._readiness_mode() == "off"
        assert proxy._rule_runner is None
        session = ps.start(proxy, monkeypatch, None, cc=proxy.cc)
        # start() normally adds test recorders; restore this installation's actual settings.
        monkeypatch.setattr(proxy, "pg_sink", None)
        monkeypatch.setattr(proxy, "TRACE_ENABLED", False)
        monkeypatch.setattr(proxy, "_rule_runner", None)
        status, _ = session.post({"model": "claude-test", "max_tokens": 8,
                                  "messages": [{"role": "user", "content": "hello"}]})
        assert status == 200 and ps.Upstream.parsed
        assert proxy.mem_sink.packets == []
        status, body = session.get("/__cc_status")
        assert status == 200 and json.loads(body) == wp.status()
        assert session.get("/__cc_live")[0] == 200
        for path in ("/v1/debug/paused", "/api/runs", "/v1/responses/resp_private"):
            assert session.get(path)[0] == 403
        assert session.post({}, path="/__cc_shutdown")[0] == 403
        assert session.post({}, path="/v1/debug/breakpoints")[0] == 403
    finally:
        if session:
            session.close()
        logging.disable(previous_disable)
