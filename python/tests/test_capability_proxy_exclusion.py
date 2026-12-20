"""Capabilities through the proxy's request path: an excluded optional feature does nothing and writes nothing
(docs/capabilities.md). Zero config (nothing excluded) behaves as before, which the control run of each test shows.
The exclusion is simulated at the one question the proxy asks (`capabilities.check_feature`); no real API is called."""
import threading

from context_compiler import capabilities as caps
from test_proxy_trace import _post, _Upstream, live, proxy  # noqa: F401  (fixtures)
from test_proxy_pipeline_wiring import _rows, _settled
from test_stale_truncate_proxy import COLD, SDK, _convo, _setup


def _workers():
    """Long-lived threads only: a request-handler thread that is still unwinding after its response is not a worker
    the quality monitor would have started."""
    return sorted(t.name for t in threading.enumerate() if "process_request_thread" not in t.name)


def _exclude(monkeypatch, *names):
    refusal = {"code": "capability_excluded", "id": "feature:x", "level": "org", "rule": "test"}
    real = caps.check_feature
    monkeypatch.setattr(caps, "check_feature", lambda n: refusal if n in names else real(n))


def test_stale_truncate_excluded_does_nothing_and_writes_no_trace_row(live, monkeypatch):
    proxy, addr, sink, _ = live
    _setup(proxy, monkeypatch, "on")
    assert _post(addr, _convo(8), SDK)[0] == 200  # control: the step is on and records a row
    assert _settled(proxy, 1)
    assert len(_rows(sink, "stale_truncate")) == 1
    _setup(proxy, monkeypatch, "off")
    assert _post(addr, _convo(8), SDK)[0] == 200  # the bytes with the step off
    assert _settled(proxy, 2)
    off_bytes = _Upstream.bodies[1]
    _setup(proxy, monkeypatch, "on")
    _exclude(monkeypatch, "stale-truncate")
    assert _post(addr, _convo(8), SDK)[0] == 200
    assert _settled(proxy, 3)
    assert len(_rows(sink, "stale_truncate")) == 1, "no new row for the excluded run"
    assert _Upstream.bodies[2] == off_bytes, "forwarded exactly as if the step were off"


def test_cache_guard_excluded_runs_no_check_and_no_record(live, monkeypatch):
    proxy, addr, sink, _ = live
    _setup(proxy, monkeypatch, "off")
    calls = []
    real_check, real_obs = proxy.CACHE_GUARD.check, proxy.CACHE_GUARD.observe_usage
    monkeypatch.setattr(proxy.CACHE_GUARD, "check", lambda *a, **k: (calls.append("check"), real_check(*a, **k))[1])
    monkeypatch.setattr(proxy.CACHE_GUARD, "observe_usage",
                        lambda *a, **k: (calls.append("usage"), real_obs(*a, **k))[1])
    assert _post(addr, _convo(4), SDK)[0] == 200  # control: the guard checks
    assert _settled(proxy, 1)
    assert "check" in calls
    calls.clear()
    before = len(_rows(sink, "cache_guard"))
    _exclude(monkeypatch, "cache-guard")
    assert _post(addr, _convo(4), SDK)[0] == 200
    assert _settled(proxy, 2)
    assert calls == [], "no guard check and no usage record"
    assert len(_rows(sink, "cache_guard")) == before


def test_quality_monitor_excluded_gives_no_gate_and_starts_no_thread(live, monkeypatch):
    proxy, addr, sink, _ = live
    _setup(proxy, monkeypatch, "on")
    monkeypatch.delenv("CC_QUALITY_MONITOR", raising=False)
    monkeypatch.setattr(proxy, "_QUALITY_GATE", None)
    _exclude(monkeypatch, "quality-monitor")
    threads = _workers()
    assert proxy._quality_gate() is None
    assert proxy._QUALITY_GATE is None and _workers() == threads
    assert _post(addr, _convo(8), SDK)[0] == 200  # the stale step does not run without its off-switch
    assert _settled(proxy, 1)
    assert _rows(sink, "stale_truncate") == []
    assert proxy._QUALITY_GATE is None and _workers() == threads


def test_compression_shadow_excluded_builds_no_recorder_and_records_nothing(live, monkeypatch):
    """feature:compression-shadow excluded: with CC_COMPRESSION_SHADOW=all the request is still forwarded unchanged,
    but no recorder is built and no row is written. The control run (not excluded) records rows."""
    import test_compression_shadow as shadow
    proxy, addr, sink, pg = live
    rows = shadow._arm(proxy, monkeypatch, pg, "all")
    assert _post(addr, shadow._convo(), SDK)[0] == 200  # control: not excluded -> recorded
    assert _settled(proxy, 1)
    shadow._wait_rows(rows, 1)
    proxy._SHADOW.drain()
    assert rows.rows, "control: the recorder records when the capability is on"
    control_bytes = _Upstream.bodies[0]
    rows2 = shadow._arm(proxy, monkeypatch, pg, "all")
    _exclude(monkeypatch, "compression-shadow")
    assert _post(addr, shadow._convo(), SDK)[0] == 200
    assert _settled(proxy, 2)
    assert _Upstream.bodies[1] == control_bytes, "forwarded exactly as with the recorder on"
    assert proxy._SHADOW is None, "excluded: the recorder is never built"
    assert rows2.rows == []
