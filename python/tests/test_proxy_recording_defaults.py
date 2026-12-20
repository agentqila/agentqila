"""What a proxy writes to disk (spec S5, S6): nothing by default; redacted, capped text when asked.
Each case imports proxy/cc_proxy.py in a fresh interpreter, because the settings are read at import."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from _leak_corpus import CORPUS, TEXT

DEMO = Path(__file__).resolve().parents[2] / "proxy"
PROBE = r'''
import json, logging, sys
sys.path.insert(0, sys.argv[1])
import cc_proxy as p
if sys.argv[3] == "write":
    p._log_transform("message", "llm_call", "user_message", sys.argv[2], sys.argv[2] + " (compressed)")
class _Rec:
    calls = []
    def __getattr__(self, name):
        if name.startswith("emit"):
            return lambda *a, **k: _Rec.calls.append(name)
        raise AttributeError(name)
if sys.argv[3] == "traffic":
    p.cc._sink = _Rec()
    p.cc.intercept_value(sys.argv[2], source="llm_call", name="user_message")
h = [x for x in p.debug_logger.handlers if isinstance(x, logging.FileHandler)]
print("PROBE" + json.dumps({
    "emit_content_calls": _Rec.calls.count("emit_content"),
    "store": p.cc._content_store is not None,
    "handlers": [type(x).__name__ for x in h],
    "max_bytes": [getattr(x, "maxBytes", None) for x in h],
    "backups": [getattr(x, "backupCount", None) for x in h],
    "path": str(p.DEBUG_LOG_PATH) if p.DEBUG_LOG_PATH else None,
    "legacy": str(p.LEGACY_DEBUG_LOG_PATH),
    "recording": p._recording_status(),
    "bind": p._bind_address(),
}))
'''


def _probe(tmp_path, write=True, traffic=False, expect_fail=False, **env):
    e = {k: v for k, v in os.environ.items()
         if k not in ("CC_PROXY_STORE_CONTENT", "CC_PROXY_DEBUG_LOG", "CC_PROXY_DEBUG_LOG_MAX_MB", "CC_PROXY_HOST")}
    e.update({"CC_PROXY_NO_DB": "1", "CC_DASHBOARD_URL": "http://localhost:9", "CC_PROXY_PROMPT_SCORING": "0"})
    e.update(env)
    r = subprocess.run([sys.executable, "-c", PROBE, str(DEMO), TEXT, "write" if write else ("traffic" if traffic else "no")], env=e,
                       cwd=tmp_path, capture_output=True, text=True, timeout=600)
    if expect_fail:
        return r
    assert r.returncode == 0, r.stderr[-3000:]
    out = json.loads([ln for ln in r.stdout.splitlines() if ln.startswith("PROBE")][-1][5:])
    out["stderr"] = r.stderr
    return out


def _stat(p: Path):
    return (p.stat().st_size, p.stat().st_mtime_ns) if p.exists() else None


def test_fresh_proxy_stores_no_content_and_writes_no_debug_log(tmp_path):
    legacy = DEMO / "cc_proxy_debug.log"
    before = _stat(legacy)
    out = _probe(tmp_path)
    assert out["store"] is False and out["handlers"] == [] and out["path"] is None
    assert {k: out["recording"][k] for k in ("store_content", "content_protection", "debug_log")} == {
        "store_content": False, "content_protection": None, "debug_log": False}
    assert out["recording"]["content_withheld_since_start"] == 0 and out["recording"]["encryption_key_missing"] is False
    assert _stat(legacy) == before  # the old log is never touched


def test_fresh_proxy_traffic_emits_no_content_and_creates_no_log_file(tmp_path):
    """S5 acceptance: a request through the interceptor with no recording env leaves nothing on disk."""
    new_log = DEMO / "cc_proxy_debug.redacted.log"
    before = (_stat(DEMO / "cc_proxy_debug.log"), _stat(new_log))
    out = _probe(tmp_path, write=False, traffic=True)
    assert out["emit_content_calls"] == 0
    assert not list(tmp_path.glob("cc_proxy_debug*")) and not list(DEMO.glob("cc_proxy_debug*.log.*"))
    assert (_stat(DEMO / "cc_proxy_debug.log"), _stat(new_log)) == before


def test_store_content_flag_turns_on_redacted_storage(tmp_path):
    out = _probe(tmp_path, write=False, CC_PROXY_STORE_CONTENT="1")
    assert out["store"] is True
    assert {k: out["recording"][k] for k in ("store_content", "content_protection", "debug_log")} == {
        "store_content": True, "content_protection": "redacted", "debug_log": False}


def test_debug_log_on_writes_a_new_redacted_capped_file(tmp_path):
    log = tmp_path / "dbg.log"
    out = _probe(tmp_path, CC_PROXY_DEBUG_LOG=str(log), CC_PROXY_DEBUG_LOG_MAX_MB="2")
    assert out["handlers"] == ["RotatingFileHandler"]
    assert out["max_bytes"] == [2 * 1024 * 1024] and out["backups"] == [3]
    written = log.read_text(encoding="utf-8")
    assert "BEFORE" in written and "[EMAIL_1]" in written
    assert not any(v in written for v in CORPUS)


def test_default_debug_path_is_not_the_legacy_file(tmp_path):
    out = _probe(tmp_path, write=False, CC_PROXY_DEBUG_LOG="1")
    assert out["path"].endswith("cc_proxy_debug.redacted.log") and out["path"] != out["legacy"]


def test_debug_log_pointed_at_the_legacy_file_is_redirected(tmp_path):
    out = _probe(tmp_path, write=False, CC_PROXY_DEBUG_LOG=str(DEMO / "cc_proxy_debug.log"))
    assert out["path"].endswith("cc_proxy_debug.redacted.log")


def test_bad_size_cap_falls_back_to_50_mb(tmp_path):
    out = _probe(tmp_path, CC_PROXY_DEBUG_LOG=str(tmp_path / "d.log"), CC_PROXY_DEBUG_LOG_MAX_MB="lots")
    assert out["max_bytes"] == [50 * 1024 * 1024]


# S8: the proxy binds to loopback unless told otherwise. Nothing here binds a port.
def test_proxy_binds_loopback_by_default(tmp_path):
    out = _probe(tmp_path, write=False)
    assert out["bind"] == "127.0.0.1"


def test_proxy_host_override_and_non_loopback_warning(tmp_path):
    out = _probe(tmp_path, write=False, CC_PROXY_HOST="0.0.0.0")
    assert out["bind"] == "0.0.0.0"
    assert "reachable from the network" in out["stderr"]
    loop = _probe(tmp_path, write=False, CC_PROXY_HOST="localhost")
    assert loop["bind"] == "localhost" and "reachable from the network" not in loop["stderr"]


def test_ipv6_proxy_host_fails_fast(tmp_path):
    r = _probe(tmp_path, write=False, expect_fail=True, CC_PROXY_HOST="::1")
    assert r.returncode != 0
    assert "IPv6 addresses are not supported" in r.stderr
