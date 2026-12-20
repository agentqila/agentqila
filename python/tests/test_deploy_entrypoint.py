"""deploy/docker/entrypoint.sh (Docker secrets as NAME_FILE) and deploy/docker/healthcheck.py: the secret is read from the
file when the variable is unset, an explicit variable wins, an unreadable file stops the container, and the health
check answers 0 only for a 200."""
from __future__ import annotations

import http.server
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ENTRY = ROOT / "deploy" / "docker" / "entrypoint.sh"
HEALTH = ROOT / "deploy" / "docker" / "healthcheck.py"
SH = shutil.which("sh")

needs_sh = pytest.mark.skipif(SH is None, reason="no POSIX sh on PATH")


def _run(env_extra, *cmd):
    env = {k: v for k, v in os.environ.items() if not k.startswith("CC_")}
    env.update(env_extra)
    return subprocess.run([SH, str(ENTRY), *cmd], env=env, capture_output=True, text=True)


@needs_sh
def test_the_secret_is_read_from_the_file_without_the_trailing_newline(tmp_path):
    f = tmp_path / "secret"
    f.write_bytes(b"a-long-secret-value\n")
    r = _run({"CC_SECRET_KEY_FILE": str(f)}, "sh", "-c", 'printf "%s|%s" "$CC_SECRET_KEY" "${#CC_SECRET_KEY}"')
    assert r.returncode == 0 and r.stdout == "a-long-secret-value|19"


@needs_sh
def test_an_explicit_variable_wins_and_an_unreadable_file_stops_the_start(tmp_path):
    f = tmp_path / "secret"
    f.write_text("from-file")
    r = _run({"CC_SECRET_KEY": "explicit", "CC_SECRET_KEY_FILE": str(f)}, "sh", "-c", 'printf "%s" "$CC_SECRET_KEY"')
    assert r.stdout == "explicit"
    r = _run({"CC_ADMIN_PASSWORD_FILE": str(tmp_path / "missing")}, "true")
    assert r.returncode == 78 and "CC_ADMIN_PASSWORD_FILE" in r.stderr


def test_the_health_check_is_0_for_200_and_1_otherwise():
    state = {"code": 200, "host": None}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            state["host"] = self.headers.get("Host")
            self.send_response(state["code"])
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    env = {**os.environ, "CC_DASHBOARD_PORT": str(srv.server_port), "CC_DASHBOARD_ALLOWED_HOSTS": "dash.example.com,x"}
    try:
        assert subprocess.run([sys.executable, str(HEALTH), "dashboard"], env=env).returncode == 0
        assert state["host"] == "dash.example.com"  # the Host header the dashboard's allow-list accepts
        state["code"] = 503
        assert subprocess.run([sys.executable, str(HEALTH), "dashboard"], env=env).returncode == 1
    finally:
        srv.shutdown()
    assert subprocess.run([sys.executable, str(HEALTH), "dashboard"], env=env).returncode == 1  # nothing listening


@needs_sh
def test_init_secrets_writes_consistent_random_files_and_never_overwrites(tmp_path):
    script = ROOT / "deploy" / "prod" / "init-secrets.sh"
    d = tmp_path / "secrets"
    r = subprocess.run([SH, str(script), str(d)], capture_output=True, text=True)
    assert r.returncode == 0
    pw = (d / "pg_password").read_text()
    assert len(pw) == 32 and (d / "cc_dsn").read_text() == f"postgresql://cc:{pw}@postgres:5432/ccdb"
    for k in ("cc_secret_key", "cc_encryption_key", "cc_vault_key", "cc_single_use_key", "cc_checkpoint_key"):
        v = (d / k).read_text()
        assert len(v) == 64 and int(v, 16) >= 0, k
    assert pw not in r.stdout and (d / "cc_secret_key").read_text() not in r.stdout  # values are never printed
    before = {p.name: p.read_text() for p in d.iterdir() if p.is_file()}
    r2 = subprocess.run([SH, str(script), str(d)], capture_output=True, text=True)
    assert r2.returncode == 0 and before == {p.name: p.read_text() for p in d.iterdir() if p.is_file()}
