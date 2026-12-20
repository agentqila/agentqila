"""Auto workflow capture (slice 2) without a database: the request-thread handoff, the mode resolution (Rust) and the
writer step. The PostgreSQL half is test_workflow_capture_pg.py."""
import json
import statistics
import time

import pytest
from context_compiler import _core, workflow_capture as wc
from context_compiler.trace import TraceRecorder, TraceWriter

BODY = json.dumps({"model": "claude-x", "system": "Be brief.", "tools": [{"name": "read"}],
                   "messages": [{"role": "user", "content": "x" * 20000}]}).encode()


def _trace(level=None, applied=True, privacy=None):
    t = TraceRecorder()
    lv = {}
    if level:
        lv["workflow_capture"] = level
    if privacy:
        lv["privacy_mode"] = privacy
    t.client_resolution = {"applied": applied, "client": "claude_code", "protection_levels": lv}
    return t


def test_note_is_off_unless_the_profile_opts_in():
    for t in (_trace(), _trace("off"), _trace("metadata", applied=False), TraceRecorder()):
        wc.note(t, "anthropic", BODY)
        assert t.workflow_capture is None
    t = _trace("metadata")
    wc.note(t, "openai_chat", BODY)  # only the Anthropic and Responses paths
    assert t.workflow_capture is None
    wc.note(t, "anthropic", BODY)
    family, raw, level, skipped, _ = t.workflow_capture
    assert (family, level, skipped) == ("anthropic", "metadata", None) and raw is BODY  # a reference, not a copy
    wc.release(t)
    assert t.workflow_capture is None and wc.queued_bytes() == 0


def test_mode_resolution_refuses_content_under_sealed():
    assert _core.workflow_capture_resolve(None, None, "standard", "on") == ("off", None)
    assert _core.workflow_capture_resolve("metadata", None, "standard", "on") == ("metadata", None)
    assert _core.workflow_capture_resolve("content", None, "encrypted", "on") == ("content", None)
    assert _core.workflow_capture_resolve("content", None, "sealed", "on") == ("metadata", "capture_content_sealed")
    with pytest.raises(ValueError):
        _core.workflow_capture_resolve("all", None, "standard", "on")


def test_effective_mode_takes_the_client_floor_from_the_trace(monkeypatch):
    monkeypatch.setenv("CC_PRIVACY_MODE", "standard")
    monkeypatch.setenv("CC_PROXY_STORE_CONTENT", "1")
    monkeypatch.delenv("CC_WORKFLOW_CAPTURE", raising=False)
    from context_compiler import privacy_mode as pm, protection_settings as ps
    pm.set_resolver(pm.PrivacyResolver())
    ps.set_settings_source(lambda: {})
    try:
        assert wc.effective_mode(_trace("content"), "content", "ws_default") == ("content", None)
        # P12: on the writer thread the profile's Sealed floor is read off the trace
        assert wc.effective_mode(_trace("content", privacy="sealed"), "content", "ws_default") == \
            ("metadata", "capture_content_sealed")
    finally:
        ps.set_settings_source(None)
        pm.set_resolver(pm.PrivacyResolver())


class _Pool:
    def __init__(self):
        self.opened = 0

    def connection(self):
        self.opened += 1
        raise AssertionError("no database work expected")


class _Sink:
    def __init__(self):
        self._pool = _Pool()

    def emit_trace_steps(self, rows):
        pass


def test_writer_with_capture_off_touches_no_database():
    sink = _Sink()
    w = TraceWriter(sink)
    t = _trace()
    wc.note(t, "anthropic", BODY)
    w.submit(t)
    assert w.drain()
    assert sink._pool.opened == 0 and w.failed == 0


def test_retention_defaults_and_admin_override(monkeypatch):
    assert wc.retention() == {"content_days": 30, "metadata_days": 180, "content_cap_bytes": 64 * 1024 * 1024}
    monkeypatch.setenv("CC_WORKFLOW_CAPTURE_CONTENT_DAYS", "7")
    monkeypatch.setenv("CC_WORKFLOW_CAPTURE_METADATA_DAYS", "90")
    monkeypatch.setenv("CC_WORKFLOW_CAPTURE_CONTENT_CAP_BYTES", "1000")
    assert wc.retention() == {"content_days": 7, "metadata_days": 90, "content_cap_bytes": 1000}


def _p50_us(fn, n=20000):
    samples = []
    for _ in range(n):
        t0 = time.perf_counter_ns()
        fn()
        samples.append(time.perf_counter_ns() - t0)
    return statistics.median(samples) / 1000


def test_request_thread_handoff_adds_well_under_a_millisecond(capsys):
    """Q4 micro-benchmark: the request-thread cost of capture is `note` (the writer does the rest). Before = the
    request without the call; after = with it, for capture off and for capture on."""
    off, on = _trace(), _trace("content")
    before = _p50_us(lambda: None)
    after_off = _p50_us(lambda: wc.note(off, "anthropic", BODY))
    after_on = _p50_us(lambda: wc.note(on, "anthropic", BODY))
    chunk = b"x" * 8192

    def per_chunk():  # the relay's per-chunk count when capture is on (follow-up: response bytes)
        on.workflow_response_bytes += len(chunk)
    chunk_add = _p50_us(per_chunk) - before
    with capsys.disabled():
        print(f"\n[workflow capture handoff p50] before={before:.3f}us off={after_off:.3f}us on={after_on:.3f}us "
              f"added_on={after_on - before:.3f}us per_chunk_count={chunk_add:.3f}us")
    assert after_on - before < 1000 and after_off - before < 1000 and chunk_add < 1000


def test_counts_inputs_come_from_the_trace_and_the_stream_state():
    t = _trace("metadata")
    assert wc.complete(t) is True and t.workflow_response_bytes == 0
    t.timing_flags["interrupted"] = True
    assert wc.complete(t) is False
    t2 = _trace("metadata")
    t2.timing_flags["client_gone"] = True
    assert wc.complete(t2) is False


def test_rust_capture_returns_content_free_counts():
    from context_compiler import workflow_store as ws
    body = {"model": "claude-x", "system": "S", "messages": [
        {"role": "user", "content": "CANARY-1"}, {"role": "assistant", "content": "a"}, {"role": "user", "content": "b"}]}
    d = ws.native("workflow_capture", bytes(32), workspace="w", family="anthropic", body=body, mode="metadata",
                  latest=None, content_bytes=0, content_cap=1, request_bytes=321, response_bytes=45, complete=False)
    assert d["counts"] == {"message_count": 3, "messages": {"user": 2, "assistant": 1}, "turns": 2,
                           "request_bytes": 321, "response_bytes": 45, "complete": False}
