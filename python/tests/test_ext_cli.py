"""Extensions, the host half (no database): the CLI scaffolds each tier, validates and packs, runs the conformance suite against the
real template server and against deliberately broken ones, installs and manages locally, and the governed call (`invoke`) keeps the
request path safe: undeclared egress refused, a hung server times out open. Stub servers only; no vendor is ever called."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from context_compiler import ext_cli, ext_core as xc

SECRET = "test-secret-do-not-use-in-prod"


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)
    monkeypatch.setenv("CC_EXT_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CC_EXTENSIONS", "on")
    monkeypatch.setenv("CC_EXTENSIONS_REMOTE", "on")
    monkeypatch.setenv("MY_EXT_SECRET", SECRET)
    monkeypatch.setenv("CC_INSTALL_MODE", "local")
    from context_compiler import instance_settings as iset
    iset.set_snapshot({})
    yield
    iset.set_snapshot({})


def run(cmd, **kw) -> tuple:
    buf = io.StringIO()
    code = ext_cli.ext_cli(SimpleNamespace(ext_command=cmd, **{"json": False, "yes": False, "allow_unsigned": False, "endpoint": "", "secret_env": "",
                                                              "timeout_ms": 0, "sign_key": "", "key_id": "", "tier": "pack", "id": "", **kw}), buf)
    return code, buf.getvalue()


def free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def template_server(tmp_path):
    """The scaffolded Python template, started for real on a free port."""
    d = tmp_path / "ext"
    assert run("init", dir=str(d), tier="connector-python", id="acme.demo")[0] == 0
    port = free_port()
    src = (d / "server.py").read_text().replace("8799", str(port))
    (d / "server.py").write_text(src)
    m = json.loads((d / "cc-extension.json").read_text())
    m["remote"]["endpoint"] = f"http://127.0.0.1:{port}"
    (d / "cc-extension.json").write_text(json.dumps(m, indent=2))
    p = subprocess.Popen([sys.executable, "-I", str(d / "server.py")], env={**os.environ, "MY_EXT_SECRET": SECRET}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        try:
            import socket
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    yield d, port
    p.kill()
    p.wait(timeout=10)


# ---- init ----------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("tier", ["pack", "connector-python", "connector-go", "connector-rust"])
def test_init_scaffolds_each_tier(tmp_path, tier):
    d = tmp_path / "x"
    code, out = run("init", dir=str(d), tier=tier, id="acme.sample")
    assert code == 0, out
    m = json.loads((d / "cc-extension.json").read_text())
    assert m["id"] == "acme.sample" and (d / "README.md").is_file()
    assert "{{" not in (d / "cc-extension.json").read_text() and "{{" not in (d / "README.md").read_text()
    v = xc.op("validate", {"manifest": m})
    assert v["ok"], v["problems"]
    assert v["summary"]["kind"] == ("pack" if tier == "pack" else "connector")
    if tier == "connector-python":
        assert (d / "server.py").is_file()
    code, out = run("validate", path=str(d))
    assert code == 0 and "OK" in out
    # never writes into a non-empty directory
    assert run("init", dir=str(d), tier=tier, id="acme.sample")[0] == 2


def test_init_refuses_a_bad_id_and_tier(tmp_path):
    assert run("init", dir=str(tmp_path / "a"), tier="pack", id="Bad_Id")[0] == 2
    assert run("init", dir=str(tmp_path / "b"), tier="wasm", id="acme.xx")[0] == 2


def test_harness_catches_bad_manifest(tmp_path):
    d = tmp_path / "bad"
    run("init", dir=str(d), tier="connector-python", id="acme.bad")
    m = json.loads((d / "cc-extension.json").read_text())
    m["permissions"].remove("egress:127.0.0.1")           # endpoint host no longer declared
    m["remote"]["secret_ref"] = "sk-live-NEVER-PRINT-ME"  # a value, not a reference
    m["surprise"] = 1
    (d / "cc-extension.json").write_text(json.dumps(m))
    code, out = run("validate", path=str(d))
    assert code == 1 and "NOT OK" in out
    for want in ("egress_undeclared", "bad_secret_ref", "unknown_field"):
        assert want in out
    assert "NEVER-PRINT-ME" not in out
    code, out = run("test", path=str(d))
    assert code == 1 and "conformance suite was not run" in out


# ---- conformance against the real template, and against broken servers --------------------------------------------------------

def test_conformance_passes_against_the_template_server(template_server):
    d, _port = template_server
    code, out = run("test", path=str(d))
    assert code == 0, out
    assert "7 passed, 0 failed" in out


class _Handler(BaseHTTPRequestHandler):
    mode = "lax"

    def log_message(self, *a):
        pass

    def _go(self):
        n = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(n)
        if self.mode == "hang":
            time.sleep(3)
        body = json.dumps({"ok": True, "contract": 1} if self.path == "/v1/health" else {"ok": True}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _go


def serve(mode: str):
    h = type("H", (_Handler,), {"mode": mode})
    srv = HTTPServer(("127.0.0.1", 0), h)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_conformance_fails_a_server_that_skips_signature_checks(tmp_path):
    d = tmp_path / "lax"
    run("init", dir=str(d), tier="connector-python", id="acme.lax")
    srv = serve("lax")
    try:
        code, out = run("test", path=str(d), endpoint=f"http://127.0.0.1:{srv.server_port}")
        assert code == 1
        for name in ("bad_signature", "missing_signature", "stale_timestamp", "malformed_json"):
            assert f"FAIL  {name}" in out, out
        assert "PASS  valid_call" in out
    finally:
        srv.shutdown()


def test_test_refuses_to_run_without_the_secret_and_never_prints_it(tmp_path, monkeypatch):
    d = tmp_path / "x"
    run("init", dir=str(d), tier="connector-python", id="acme.xx")
    monkeypatch.delenv("MY_EXT_SECRET")
    code, out = run("test", path=str(d))
    assert code == 2 and "not set" in out and SECRET not in out


# ---- the governed call: egress and timeouts --------------------------------------------------------------------------------------

def _manifest(port: int, **remote) -> dict:
    return {"id": "acme.demo", "kind": "connector", "permissions": ["connector.sink", "data.read:runs_metadata", "egress:127.0.0.1", "secret.ref:MY_EXT_SECRET"],
            "remote": {"endpoint": f"http://127.0.0.1:{port}", "secret_ref": "env:MY_EXT_SECRET", "timeout_ms": 400, **remote}}


def test_invoke_succeeds_against_the_template(template_server):
    d, port = template_server
    r = xc.invoke(json.loads((d / "cc-extension.json").read_text()), "runs_metadata", {"run_id": "r1", "prompt": "never sent"}, shared=False)
    assert r["outcome"] == "ok" and r["action"] == "proceed", r


def test_egress_undeclared_refused_end_to_end(template_server):
    _d, port = template_server
    m = _manifest(port)
    m["permissions"].remove("egress:127.0.0.1")
    called = []
    r = xc.invoke(m, "runs_metadata", {}, shared=False, call=lambda *a: called.append(a) or (200, "{}", 1))
    assert called == [] and r["outcome"] == "refused" and r["action"] in ("dead_letter", "skip")
    # a group that was not granted is refused before anything is sent
    r = xc.invoke(_manifest(port), "cost", {}, shared=False, call=lambda *a: called.append(a) or (200, "{}", 1))
    assert called == [] and r["outcome"] == "refused" and r["reason"] == "group_not_granted"


def test_timeout_failopen_end_to_end():
    srv = serve("hang")
    try:
        t0 = time.monotonic()
        for kind, want in (("connector", "retry"), ("judge", "skip"), ("enrichment", "skip")):
            m = _manifest(srv.server_port)
            m["kind"] = kind
            m["permissions"] = [p for p in m["permissions"] if not p.startswith("connector.")] + [f"connector.{'sink' if kind == 'connector' else kind}"]
            r = xc.invoke(m, "runs_metadata", {}, shared=False)
            assert r["outcome"] == "timeout" and r["action"] == want, (kind, r)
        assert time.monotonic() - t0 < 6, "a hung extension must be cut off at the manifest timeout, not wait"
    finally:
        srv.shutdown()


def test_nothing_listening_is_fail_open(tmp_path):
    port = free_port()
    r = xc.invoke(_manifest(port), "runs_metadata", {}, shared=False)
    assert r["outcome"] in ("network", "timeout") and r["action"] in ("retry", "dead_letter")
    m = _manifest(port)
    m["kind"] = "judge"
    m["permissions"][0] = "connector.judge"
    assert xc.invoke(m, "runs_metadata", {}, shared=False)["action"] == "skip"


# ---- pack, sign, install, enable, kill (the local store) ---------------------------------------------------------------------------

def test_pack_sign_install_and_lifecycle(tmp_path, monkeypatch):
    d = tmp_path / "p"
    run("init", dir=str(d), tier="pack", id="acme.starter")
    key = tmp_path / "k.seed"
    assert ext_cli.keygen(str(key), io.StringIO()) == 0
    pub = xc.op("pubkey", {"seed": key.read_text().strip()})
    monkeypatch.setenv("CC_EXT_TRUSTED_KEYS", f"acme-2026={pub}")
    assert run("pack", dir=str(d), sign_key=str(key), key_id="acme-2026")[0] == 0
    z = d / "dist" / "acme.starter-0.1.0.zip"
    assert z.is_file()
    code, out = run("validate", path=str(z))
    assert code == 0 and "trusted publisher key" in out
    # off by default: the flag gates install
    monkeypatch.setenv("CC_EXTENSIONS", "off")
    code, out = run("install", path=str(z))
    assert code == 1 and "feature_off" not in out and "switched off" in out
    monkeypatch.setenv("CC_EXTENSIONS", "on")
    code, out = run("install", path=str(z))
    assert code == 0, out
    assert "acme.starter" in run("list")[1]
    assert run("enable", id="acme.starter")[0] == 1, "not reviewed yet"
    assert run("review", id="acme.starter")[0] == 0
    code, out = run("enable", id="acme.starter")
    assert code == 0 and "enabled" in out, out
    # kill is live at once, even with the flag off; enable is then refused until lifted
    monkeypatch.setenv("CC_EXTENSIONS", "off")
    assert run("kill", id="acme.starter")[0] == 0
    monkeypatch.setenv("CC_EXTENSIONS", "on")
    assert run("enable", id="acme.starter")[0] == 1
    assert run("unkill", id="acme.starter")[0] == 0 and run("list")[1].count("disabled") == 1
    assert run("remove", id="acme.starter")[0] == 0
    assert "no extensions" in run("list")[1]


def test_tampered_pack_refused_at_install(tmp_path):
    import zipfile
    d = tmp_path / "t"
    run("init", dir=str(d), tier="pack", id="acme.tt")
    (d / "extra.txt").write_text("hello")
    assert run("pack", dir=str(d))[0] == 0
    z = d / "dist" / "acme.tt-0.1.0.zip"
    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(z) as zin, zipfile.ZipFile(bad, "w") as zout:
        for n in zin.namelist():
            data = zin.read(n)
            if n == "extra.txt":
                data = b"HELLO tampered"
            zout.writestr(n, data)
    code, out = run("install", path=str(bad))
    assert code == 1 and "file_hash_mismatch" in out
    assert "no extensions" in run("list")[1]
    # a manifest edited after packing (a widened permission) fails the content hash
    with zipfile.ZipFile(z) as zin, zipfile.ZipFile(tmp_path / "bad2.zip", "w") as zout:
        for n in zin.namelist():
            data = zin.read(n)
            if n == "cc-extension.json":
                m = json.loads(data)
                m["permissions"].append("ui.nav")
                data = json.dumps(m).encode()
            zout.writestr(n, data)
    code, out = run("install", path=str(tmp_path / "bad2.zip"))
    assert code == 1 and "hash_mismatch" in out


def test_unsafe_archive_paths_are_refused(tmp_path):
    import zipfile
    z = tmp_path / "evil.zip"
    with zipfile.ZipFile(z, "w") as zz:
        zz.writestr("cc-extension.json", "{}")
        zz.writestr("../escape.txt", "x")
    code, out = run("validate", path=str(z))
    assert code == 2 and "unsafe path" in out


def test_risky_enable_needs_a_deliberate_yes(tmp_path):
    d = tmp_path / "r"
    run("init", dir=str(d), tier="connector-python", id="acme.risky")
    assert run("install", path=str(d))[0] == 0
    assert run("review", id="acme.risky")[0] == 0
    code, out = run("enable", id="acme.risky")
    assert code == 1 and "RISKY" in out or "!" in out
    assert "enabled" not in run("list")[1]
    assert run("enable", id="acme.risky", yes=True)[0] == 0
    assert "enabled" in run("list")[1]


# ---- widget tier and the `new` alias (community apps) --------------------------------------------------------------------------

def test_widget_tier_scaffolds_a_valid_pack_and_new_maps_kinds(tmp_path):
    d = tmp_path / "w"
    code, out = run("init", dir=str(d), tier="widget", id="acme.cost-card")
    assert code == 0, out
    v = xc.op("validate", {"manifest": json.loads((d / "cc-extension.json").read_text())})
    assert v["ok"], v["problems"]
    assert v["summary"]["kind"] == "pack" and "ui.widget" in v["summary"]["permissions"]
    assert "{{" not in (d / "README.md").read_text()
    for kind, expect in (("widget", "pack"), ("connector-preset", "pack"), ("pack", "pack"), ("extension", "connector")):
        n = tmp_path / f"n-{kind}"
        code, out = run("new", kind=kind, dir=str(n), id="acme.sample")
        assert code == 0, out
        assert xc.op("validate", {"manifest": json.loads((n / "cc-extension.json").read_text())})["summary"]["kind"] == expect
    assert run("validate", path=str(d))[0] == 0

def test_sign_seed_writes_a_signed_index_that_a_shared_install_trusts_by_key(tmp_path, capsys):
    """`ext sign-seed --key <file>`: the dev/release signing step. The private key is read from a file kept outside the repo, never written
    anywhere; the output index verifies against the printed public key, each item's manifest carries a signature that verifies, and it is
    refused over an existing file unless --force."""
    key = tmp_path / "release.key"
    buf = io.StringIO()
    assert ext_cli.keygen(str(key), buf) == 0
    seed = key.read_text(encoding="utf-8").strip()
    out = tmp_path / "signed.json"
    buf = io.StringIO()
    assert ext_cli.sign_seed(str(key), "release-1", str(out), False, buf) == 0, buf.getvalue()
    text = buf.getvalue()
    pub = xc.op("pubkey", {"seed": seed})
    assert pub in text and f"CC_EXT_TRUSTED_KEYS=release-1={pub}" in text and seed not in text
    raw = out.read_text(encoding="utf-8")
    assert seed not in raw, "the private key is never in the output"
    idx = json.loads(raw)
    assert len(idx["items"]) == 6 and idx["signature"]["key_id"] == "release-1"
    assert xc.op("community_verify_index", {"index": idx, "registry_keys": {"release-1": pub}}) == "trusted"
    assert xc.op("community_verify_index", {"index": idx, "registry_keys": {"release-1": "00" * 32}}) == "invalid"
    for it in idx["items"]:
        v = xc.op("verify", {"manifest": it["manifest"], "trusted": {"release-1": pub}})
        assert v["signature"] == "trusted" and v["hash_ok"], it["id"]
    # not overwritten without --force; a bad key file is refused with a clear message
    buf = io.StringIO()
    assert ext_cli.sign_seed(str(key), "release-1", str(out), False, buf) == 2 and "not overwritten" in buf.getvalue()
    assert ext_cli.sign_seed(str(key), "release-1", str(out), True, io.StringIO()) == 0
    bad = tmp_path / "bad.key"
    bad.write_text("not-a-seed\n", encoding="utf-8")
    buf = io.StringIO()
    assert ext_cli.sign_seed(str(bad), "k", str(tmp_path / "x.json"), False, buf) == 2 and "64-hex" in buf.getvalue()
    assert ext_cli.sign_seed(str(tmp_path / "missing.key"), "k", str(tmp_path / "y.json"), False, io.StringIO()) == 2
    # a signed copy of a seed item installs on a shared install that trusts the key, without the seed setting or the unsigned allow
    m = idx["items"][0]["manifest"]
    assert xc.op("lifecycle", {"action": "install", "status": "", "kind": m["kind"], "new_kind": m["kind"], "risky": False, "shared": True, "hash_ok": True,
                               "signature": "trusted", "allow_unsigned": False, "flags": {"extensions": True, "extensions_remote": True},
                               "new_version": m["version"], "new_permissions": list(m.get("permissions") or [])})["allowed"] is True
