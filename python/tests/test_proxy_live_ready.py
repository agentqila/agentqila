"""Proxy liveness and readiness probes (no database): /__cc_live always answers 200 while the process is up;
/__cc_ready (local mode: READY is None) is 200, and 503 `core_unavailable` when the native core binding is unusable."""
from __future__ import annotations

import json

import proxy_session as ps
from context_compiler.trace import TraceWriter


def _start(monkeypatch):
    proxy = ps.load_proxy("cc_proxy_live_ready_test")
    return proxy, ps.start(proxy, monkeypatch, TraceWriter(ps.Sink()))


def test_live_is_200_and_ready_is_200_in_local_mode(monkeypatch):
    proxy, s = _start(monkeypatch)
    try:
        status, raw = s.get("/__cc_live")
        assert status == 200 and json.loads(raw) == {"live": True}
        status, raw = s.get("/__cc_ready")
        assert status == 200 and json.loads(raw) == {"ready": True, "checks": []}
    finally:
        s.close()


def test_ready_is_503_when_the_core_binding_is_unusable_but_live_stays_200(monkeypatch):
    proxy, s = _start(monkeypatch)
    monkeypatch.setattr(proxy, "_core_unavailable", lambda: True)
    try:
        status, raw = s.get("/__cc_ready")
        assert status == 503 and json.loads(raw) == {"ready": False, "checks": ["core_unavailable"]}
        assert s.get("/__cc_live")[0] == 200  # a bad core takes the replica out of rotation, it does not restart it
    finally:
        s.close()
