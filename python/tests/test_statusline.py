"""Claude Code status line script: formatting, proxy down, bad input (never fails)."""
import importlib.util
import io
from pathlib import Path

_DEMO = Path(__file__).resolve().parent.parent.parent / "demo"
spec = importlib.util.spec_from_file_location("cc_statusline", _DEMO / "cc_statusline.py")
sl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sl)
SID = "3f2a9c4e-1b7d-4e8a-9c0f-5d6e7a8b9c01"


def test_format_line():
    st = {"session": {"cost_usd": 12.4, "cache_warm_s": 2520, "warnings": 1, "blocks": 0}}
    assert sl.format_line(st) == "AQ $12.40 · cache warm 42m · ⚠ 1"
    assert sl.format_line(st, ascii_only=True) == "AQ $12.40 | cache warm 42m | ! 1"
    assert sl.format_line({"session": {"cost_usd": 0.5, "cache_warm_s": 0, "warnings": 0, "blocks": 2}}) == \
        "AQ $0.50 · cache cold · ⛔ 2"
    assert sl.format_line({"session": None}) == "AQ (no traffic yet)"
    assert sl.format_line(None) == "AQ proxy off"


def test_main_queries_the_session_and_never_fails(capsys):
    seen = []

    def fetch(sid):
        seen.append(sid)
        return {"session": {"cost_usd": 1, "cache_warm_s": 61, "warnings": 0, "blocks": 0}}
    assert sl.main(io.StringIO('{"session_id": "%s", "model": {}}' % SID), fetch=fetch) == 0
    assert seen == [SID] and capsys.readouterr().out.strip() == "AQ $1.00 · cache warm 1m"
    assert sl.main(io.StringIO("not json"), fetch=fetch) == 0
    assert capsys.readouterr().out.strip() == "AQ (no session)"

    def down(sid):
        raise OSError("refused")
    assert sl.main(io.StringIO('{"session_id": "%s"}' % SID), fetch=down) == 0
    assert capsys.readouterr().out.strip() == "AQ proxy off"


def test_under_a_minute_shows_less_than_one_minute():
    st = {"session": {"cost_usd": 1, "cache_warm_s": 45, "warnings": 0, "blocks": 0}}
    assert sl.format_line(st) == "AQ $1.00 · cache warm <1m"


def test_session_id_is_url_quoted(monkeypatch):
    urls = []

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n):
            return b'{"session": null}'

    def fake_urlopen(url, timeout):
        urls.append(url)
        return Resp()
    monkeypatch.setattr(sl.urllib.request, "urlopen", fake_urlopen)
    sl._fetch("a b&x=1/#?")
    assert urls[0].endswith("/__cc_status?session=a%20b%26x%3D1%2F%23%3F")


def test_format_line_says_whether_a_restart_keeps_the_cache():
    """C3 R3 CR17: the compile checkpoint's restart view."""
    s = {"cost_usd": 1, "cache_warm_s": 600, "warnings": 0, "blocks": 0}
    ok = {"session": s, "checkpoint": {"enabled": True, "restart": {"state": "recoverable"}}}
    assert sl.format_line(ok) == "AQ $1.00 · cache warm 10m · restart keeps cache"
    bad = {"session": s, "checkpoint": {"enabled": True, "restart": {"state": "unhealthy"}}}
    assert sl.format_line(bad, ascii_only=True) == "AQ $1.00 | cache warm 10m | ! checkpoint"
    cold = {"session": dict(s, cache_warm_s=0), "checkpoint": {"restart": {"state": "recoverable"}}}
    assert sl.format_line(cold) == "AQ $1.00 · cache cold"
    assert sl.format_line({"session": s, "checkpoint": {"enabled": False}}) == "AQ $1.00 · cache warm 10m"
