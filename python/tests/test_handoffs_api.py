"""Handoff report endpoints; no database needed."""
from __future__ import annotations
import shutil
from pathlib import Path

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

FIX = Path(__file__).resolve().parents[2] / "crates/cc-handoff/tests/fixtures/session"


@pytest.fixture
def client(tmp_path, monkeypatch):
    from context_compiler.dashboard import server
    from context_compiler.dashboard.auth import create_token

    root = tmp_path / "projects"
    proj = root / "c--my project"
    proj.mkdir(parents=True)
    shutil.copy(FIX / "s1.jsonl", proj / "s1.jsonl")
    shutil.copytree(FIX / "s1", proj / "s1")
    (proj / "solo.jsonl").write_text(
        '{"type":"user","timestamp":"2026-01-01T00:00:01.000Z","message":{"role":"user","content":'
        '[{"type":"text","text":"<system-reminder>skip me</system-reminder>Hello solo"}]}}\n',
        encoding="utf-8",
    )
    (proj / "bad.jsonl").write_bytes(b"\xff\xfe not json\n{oops\n")
    monkeypatch.setattr(server, "_claude_projects_root", lambda: root)
    monkeypatch.setattr(server, "_HANDOFF_CACHE", {})
    c = TestClient(server.create_app(""))
    c.headers["Authorization"] = "Bearer " + create_token("test", "admin")
    return c


def test_listing(client):
    d = client.get("/api/handoffs/sessions?limit=50").json()
    assert "root" not in d  # no absolute paths leak to the browser
    by_id = {s["id"]: s for s in d["sessions"]}
    assert by_id["s1"]["subagents"] == 2
    assert by_id["s1"]["title"] == "start"
    assert by_id["s1"]["project"] == "c--my project"
    assert by_id["solo"]["subagents"] == 0
    assert by_id["solo"]["title"] == "Hello solo"
    for k in ("id", "project", "modified", "size_mb", "subagents", "title"):
        assert k in by_id["s1"]
    assert "path" not in by_id["s1"]
    mods = [s["modified"] for s in d["sessions"]]
    assert mods == sorted(mods, reverse=True)
    assert len(client.get("/api/handoffs/sessions?limit=1").json()["sessions"]) == 1


def test_report(client):
    r = client.get("/api/handoffs/session/c--my project/s1")
    assert r.status_code == 200
    d = r.json()
    assert len(d["report"]["handoffs"]) == 2
    assert d["session"]["agents"]
    assert client.get("/api/handoffs/session/c--my project/s1").json() == d  # cached


def _counting(monkeypatch):
    from context_compiler.dashboard import server
    calls = []
    real = server._core.handoff_report
    monkeypatch.setattr(server._core, "handoff_report", lambda p: calls.append(p) or real(p))
    return calls


def test_cache_hit_then_invalidate_on_subagent_and_main_change(client, tmp_path, monkeypatch):
    calls = _counting(monkeypatch)
    url = "/api/handoffs/session/c--my project/s1"
    proj = tmp_path / "projects" / "c--my project"
    client.get(url)
    client.get(url)
    assert len(calls) == 1
    sub = next((proj / "s1" / "subagents").glob("agent-*.jsonl"))
    with open(sub, "ab") as f:
        f.write(b"x")
    client.get(url)
    assert len(calls) == 2
    with open(proj / "s1.jsonl", "ab") as f:
        f.write(b"x")
    client.get(url)
    assert len(calls) == 3


def test_base_exception_from_core_becomes_error_200(client, monkeypatch):
    from context_compiler.dashboard import server

    class Boom(BaseException):
        pass

    def boom(p):
        raise Boom("rust panic")

    monkeypatch.setattr(server._core, "handoff_report", boom)
    r = client.get("/api/handoffs/session/c--my project/s1")
    assert r.status_code == 200 and "error" in r.json()


def test_rejects_colon_and_non_jsonl(client, tmp_path):
    assert client.get("/api/handoffs/session/c--my project/C:s1").status_code == 404
    (tmp_path / "projects" / "c--my project" / "notes.txt.jsonl").mkdir()
    assert client.get("/api/handoffs/session/c--my project/notes.txt").status_code == 404


@pytest.mark.parametrize("url", [
    "/api/handoffs/session/..%2F..%2Fx/s1",
    "/api/handoffs/session/c--my project/..%2Fs1",
    "/api/handoffs/session/c--my project/..",
    "/api/handoffs/session/../s1",
    "/api/handoffs/session/c--my%5Cproject/s1",
    "/api/handoffs/session/c--my project/nonexistent",
])
def test_traversal_and_missing_404(client, url):
    assert client.get(url).status_code == 404


def test_malformed_transcript_returns_error_200(client):
    r = client.get("/api/handoffs/session/c--my project/bad")
    assert r.status_code == 200
    d = r.json()
    assert "error" in d


ODD_LINES = [
    '{"type":"user","message":"hi"}',                                   # message is a string
    '{"type":"user","message":{"content":[{"type":"text","text":5}]}}',  # non-string text
    '{"type":"user","message":{"content":[5, null, "x"]}}',             # non-dict blocks
    '{"type":"user","message":null}',
    '[1, 2]',
    '"just a string"',
    '{"type":"user","isMeta":true,"message":{"role":"user","content":"Caveat: meta"}}',
    '{"type":"user","message":{"role":"user","content":"<command-name>/clear</command-name>"}}',
    '{"type":"user","message":{"role":"user","content":"<local-command-stdout></local-command-stdout>"}}',
    '{"type":"user","message":{"role":"user","content":[{"type":"text","text":"Real prompt"}]}}',
]


def test_listing_tolerates_odd_transcript_shapes(client, tmp_path):
    proj = tmp_path / "projects" / "c--my project"
    (proj / "odd.jsonl").write_text("\n".join(ODD_LINES) + "\n", encoding="utf-8")
    r = client.get("/api/handoffs/sessions?limit=50")
    assert r.status_code == 200
    by_id = {s["id"]: s for s in r.json()["sessions"]}
    assert by_id["odd"]["title"] == "Real prompt"


@pytest.mark.parametrize("line", ODD_LINES[:-1])
def test_session_title_never_raises(tmp_path, line):
    from context_compiler.dashboard.server import _session_title
    p = tmp_path / "t.jsonl"
    p.write_text(line + "\n", encoding="utf-8")
    assert _session_title(p) == ""


def test_listing_skips_projects_resolving_outside_root(client, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "leak.jsonl").write_text('{"type":"user","message":{"content":"x"}}\n', encoding="utf-8")
    link = tmp_path / "projects" / "linked"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        import subprocess
        import sys
        if sys.platform != "win32" or subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(outside)], capture_output=True).returncode:
            pytest.skip("cannot create a directory link here")
    ids = {s["id"] for s in client.get("/api/handoffs/sessions").json()["sessions"]}
    assert "leak" not in ids and "s1" in ids


def test_cache_invalidates_on_meta_change(client, tmp_path, monkeypatch):
    calls = _counting(monkeypatch)
    url = "/api/handoffs/session/c--my project/s1"
    client.get(url)
    meta = next((tmp_path / "projects" / "c--my project" / "s1" / "subagents").glob("agent-*.meta.json"))
    with open(meta, "ab") as f:
        f.write(b" ")
    client.get(url)
    assert len(calls) == 2


def test_errors_are_not_cached(client, monkeypatch):
    calls = _counting(monkeypatch)
    url = "/api/handoffs/session/c--my project/bad"
    assert "error" in client.get(url).json()
    assert "error" in client.get(url).json()
    assert len(calls) == 2


def test_requires_auth(client):
    client.headers.pop("Authorization")
    assert client.get("/api/handoffs/sessions").status_code in (401, 403)


def test_report_lists_are_newest_first(client):
    from context_compiler.dashboard.server import _time_key
    d = client.get("/api/handoffs/session/c--my project/s1").json()
    for key, field in (("handoffs", "read_time"), ("stale", "read_time"), ("agents", "start")):
        times = [_time_key(x.get(field)) for x in d["report"].get(key) or []]
        assert times == sorted(times, reverse=True), key
    starts = [_time_key(a.get("start")) for a in d["session"]["agents"]]
    assert starts == sorted(starts, reverse=True)


def test_newest_first_report_orders_handoffs_stale_and_agents():
    from context_compiler.dashboard.server import _newest_first_report
    r = _newest_first_report({
        "report": {"handoffs": [{"read_time": "2026-01-01T00:00:01Z", "n": 1}, {"read_time": "2026-01-01T00:00:09Z", "n": 2}],
                   "stale": [{"read_time": "2026-01-01T00:00:03Z", "n": 1}, {"read_time": "2026-01-01T00:00:05Z", "n": 2}],
                   "agents": [{"start": "2026-01-01T00:00:00Z", "n": 1}, {"start": "2026-01-01T00:00:30Z", "n": 2}]},
        "session": {"agents": [{"start": "2026-01-01T00:00:00Z", "n": 1}, {"start": "2026-01-01T00:00:30Z", "n": 2}]}})
    assert [x["n"] for x in r["report"]["handoffs"]] == [2, 1]
    assert [x["n"] for x in r["report"]["stale"]] == [2, 1]
    assert [x["n"] for x in r["report"]["agents"]] == [2, 1]
    assert [x["n"] for x in r["session"]["agents"]] == [2, 1]
