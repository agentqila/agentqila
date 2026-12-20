"""Dashboard credentials: loopback detection, the persistent token secret, the user store, startup refusals."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import stat
import subprocess
import sys
import threading
import time

import pytest

from context_compiler.dashboard import security
from context_compiler.dashboard.auth import (Role, UserStore, create_token, hash_password, verify_password,
                                             verify_token)
from context_compiler.dashboard.security import InsecureStartup


@pytest.mark.parametrize("host,ok", [
    ("127.0.0.1", True), ("127.8.9.1", True), ("::1", True), ("[::1]", True), ("localhost", True),
    ("LOCALHOST", True), ("0.0.0.0", False), ("::", False), ("192.168.1.5", False), ("testclient", False),
    ("", False), (None, False), ("127.0.0.1.evil.example", False),
    ("::ffff:127.0.0.1", True), ("[::ffff:127.9.0.1]", True), ("::ffff:10.0.0.1", False),
])
def test_is_loopback_host(host, ok):
    assert security.is_loopback_host(host) is ok


def test_local_request_needs_loopback_bind_peer_and_host_and_no_forwarding():
    h = {"host": "127.0.0.1:8741"}
    assert security.is_local_request("127.0.0.1", h, "127.0.0.1")
    assert security.is_local_request("::1", {"host": "[::1]:8741"}, "::1")
    assert security.is_local_request("127.0.0.1", {"host": "localhost:5173"}, "127.0.0.1")  # Vite dev proxy
    assert not security.is_local_request("127.0.0.1", h, "0.0.0.0")
    assert not security.is_local_request("10.0.0.2", h, "127.0.0.1")
    assert not security.is_local_request("127.0.0.1", {"host": "evil.example:8741"}, "127.0.0.1")
    assert not security.is_local_request("127.0.0.1", {}, "127.0.0.1")
    for fwd in ("forwarded", "x-forwarded-for", "x-real-ip"):
        assert not security.is_local_request("127.0.0.1", {**h, fwd: "203.0.113.9"}, "127.0.0.1")
        assert not security.is_local_request("127.0.0.1", {**h, fwd: ""}, "127.0.0.1")  # present but empty


def test_secret_file_is_created_once_and_owner_only(tmp_path):
    p = tmp_path / "sub" / "dashboard-secret.key"
    a = security.load_or_create_secret(p)
    b = security.load_or_create_secret(p)
    assert a == b and len(a) == 64
    if os.name == "posix":
        assert stat.S_IMODE(p.stat().st_mode) == 0o600


def test_secret_file_with_other_content_is_refused_and_kept(tmp_path):
    p = tmp_path / "dashboard-secret.key"
    p.write_text("not a key", encoding="ascii")
    with pytest.raises(InsecureStartup):
        security.load_or_create_secret(p)
    assert p.read_text(encoding="ascii") == "not a key"
    with pytest.raises(InsecureStartup):
        security.load_or_create_secret(tmp_path / "absent.key", create=False)


def test_env_secret_wins_and_a_token_from_another_secret_fails(monkeypatch):
    monkeypatch.setenv("CC_SECRET_KEY", "a" * 40)
    t = create_token("alice", "viewer")
    assert verify_token(t)["sub"] == "alice"
    monkeypatch.setenv("CC_SECRET_KEY", "b" * 40)
    assert verify_token(t) is None


def test_forged_tampered_expired_and_garbage_tokens_are_rejected():
    good = create_token("alice", "viewer")
    body, sig = good.split(".")
    forged_body = base64.urlsafe_b64encode(json.dumps(
        {"sub": "alice", "role": "admin", "exp": time.time() + 3600}).encode()).decode().rstrip("=")
    forged = forged_body + "." + hmac.new(b"guess", forged_body.encode(), hashlib.sha256).hexdigest()
    tampered = forged_body + "." + sig
    for bad in (forged, tampered, create_token("alice", "viewer", ttl_s=-1), "garbage", "", "a.b.c", body):
        assert verify_token(bad) is None, bad


def test_passwords_are_salted_scrypt_and_verified():
    h1, h2 = hash_password("correct horse battery"), hash_password("correct horse battery")
    assert h1 != h2 and h1.startswith("scrypt$")
    assert verify_password("correct horse battery", h1)
    assert not verify_password("wrong horse battery", h1)
    assert not verify_password("x", "sha256$legacy") and not verify_password("x", "")


def test_users_persist_hashed_in_an_owner_only_file(tmp_path):
    p = tmp_path / "users.json"
    UserStore(p).create_user("ana", "a-long-passphrase-1", Role.VIEWER)
    text = p.read_text(encoding="utf-8")
    assert "a-long-passphrase-1" not in text and "scrypt$" in text
    if os.name == "posix":
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert UserStore(p).authenticate("ana", "a-long-passphrase-1").role == Role.VIEWER


@pytest.mark.parametrize("pw", ["admin", "Password", "changeme", "ana", ""])
def test_default_passwords_are_refused(tmp_path, pw):
    with pytest.raises(ValueError):
        UserStore(tmp_path / "u.json").create_user("ana", pw, Role.VIEWER, min_length=1)


def test_unknown_role_short_password_and_bad_username_are_refused(tmp_path):
    s = UserStore(tmp_path / "u.json")
    with pytest.raises(ValueError):
        s.create_user("ana", "a-long-passphrase-1", "superuser")
    with pytest.raises(ValueError):
        s.create_user("ana", "short-pw", Role.VIEWER)
    with pytest.raises(ValueError):
        s.create_user("ana smith", "a-long-passphrase-1", Role.VIEWER)
    with pytest.raises(ValueError):
        s.set_password("nobody", "a-long-passphrase-1")


def test_corrupt_users_file_refuses_to_load(tmp_path):
    p = tmp_path / "u.json"
    p.write_text("{nope", encoding="utf-8")
    with pytest.raises(InsecureStartup):
        UserStore(p)
    p.write_text(json.dumps({"version": 1, "users": [
        {"username": "x", "password_hash": "scrypt$1$1$1$00$00", "role": "god"}]}), encoding="utf-8")
    with pytest.raises(InsecureStartup):
        UserStore(p)


def test_last_admin_cannot_be_deleted(tmp_path):
    s = UserStore(tmp_path / "u.json")
    s.create_user("root1", "a-long-passphrase-1", Role.ADMIN)
    assert s.delete_user("root1") is False
    s.create_user("root2", "a-long-passphrase-2", Role.ADMIN)
    assert s.delete_user("root1") is True


def test_loopback_first_start_generates_a_password_once(tmp_path, monkeypatch):
    monkeypatch.delenv("CC_ADMIN_PASSWORD", raising=False)
    p = tmp_path / "u.json"
    pw = UserStore(p).ensure_admin("127.0.0.1")
    assert pw and len(pw) >= 20
    again = UserStore(p)
    assert again.ensure_admin("127.0.0.1") is None
    assert again.authenticate("admin", pw).role == Role.ADMIN
    assert again.authenticate("admin", "admin") is None


def test_env_admin_password_wins_on_every_start(tmp_path, monkeypatch):
    p = tmp_path / "u.json"
    monkeypatch.setenv("CC_ADMIN_PASSWORD", "first-long-password")
    assert UserStore(p).ensure_admin("0.0.0.0") is None
    monkeypatch.setenv("CC_ADMIN_PASSWORD", "second-long-password")
    s = UserStore(p)
    assert s.ensure_admin("0.0.0.0") is None
    assert s.authenticate("admin", "second-long-password")
    assert s.authenticate("admin", "first-long-password") is None


@pytest.mark.parametrize("pw", ["admin", "ADMIN", "changeme"])
def test_default_admin_password_from_env_is_refused_everywhere(tmp_path, monkeypatch, pw):
    monkeypatch.setenv("CC_ADMIN_PASSWORD", pw)
    for host in ("127.0.0.1", "0.0.0.0"):
        with pytest.raises(InsecureStartup):
            UserStore(tmp_path / f"u-{host}.json").ensure_admin(host)


def test_short_env_admin_password_is_refused_off_loopback_only(tmp_path, monkeypatch):
    monkeypatch.setenv("CC_ADMIN_PASSWORD", "my-pass-7")
    assert UserStore(tmp_path / "a.json").ensure_admin("127.0.0.1") is None
    with pytest.raises(InsecureStartup):
        UserStore(tmp_path / "b.json").ensure_admin("0.0.0.0")


def test_public_bind_without_admin_password_creates_no_admin(tmp_path, monkeypatch):
    monkeypatch.delenv("CC_ADMIN_PASSWORD", raising=False)
    s = UserStore(tmp_path / "u.json")
    assert s.ensure_admin("0.0.0.0") is None and not s.has_admin()


def test_reset_admin_password_replaces_the_old_one(tmp_path, monkeypatch):
    monkeypatch.delenv("CC_ADMIN_PASSWORD", raising=False)
    s = UserStore(tmp_path / "u.json")
    first = s.ensure_admin("127.0.0.1")
    new = s.reset_admin_password()
    again = UserStore(tmp_path / "u.json")
    assert new != first and again.authenticate("admin", new) and again.authenticate("admin", first) is None


def test_check_startup_refuses_public_bind_with_missing_or_weak_credentials(tmp_path, monkeypatch):
    monkeypatch.delenv("CC_SECRET_KEY", raising=False)
    monkeypatch.delenv("CC_DASHBOARD_API_KEY", raising=False)
    monkeypatch.delenv("CC_DASHBOARD_PUSH_TOKEN", raising=False)
    monkeypatch.setenv("CC_DASHBOARD_SECRET_PATH", str(tmp_path / "absent.key"))
    s = UserStore(tmp_path / "u.json")
    with pytest.raises(InsecureStartup) as e:
        security.check_startup("0.0.0.0", s)
    assert "CC_SECRET_KEY" in str(e.value) and "CC_ADMIN_PASSWORD" in str(e.value)
    security.check_startup("127.0.0.1", s)  # loopback: nothing required
    s.create_user("admin", "a-very-long-pass", Role.ADMIN)
    monkeypatch.setenv("CC_SECRET_KEY", "short")
    with pytest.raises(InsecureStartup, match="shorter"):
        security.check_startup("0.0.0.0", s)
    monkeypatch.setenv("CC_SECRET_KEY", "s" * 40)
    security.check_startup("0.0.0.0", s)
    s.create_user("bob", "pw-bob-7", Role.VIEWER, min_length=1)
    with pytest.raises(InsecureStartup, match="bob"):
        security.check_startup("0.0.0.0", s)
    s.delete_user("bob")
    monkeypatch.setenv("CC_DASHBOARD_API_KEY", "k" * 8)
    with pytest.raises(InsecureStartup, match="CC_DASHBOARD_API_KEY"):
        security.check_startup("0.0.0.0", s)


def _run_together(n, fn):
    barrier, out, errors = threading.Barrier(n), [None] * n, []

    def run(i):
        try:
            barrier.wait()
            out[i] = fn(i)
        except BaseException as e:  # noqa: BLE001 - reported below
            errors.append(e)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert not errors, errors
    return out


def test_concurrent_secret_creators_agree_on_one_secret(tmp_path):
    p = tmp_path / "dashboard-secret.key"
    got = _run_together(8, lambda i: security.load_or_create_secret(p))
    assert len(set(got)) == 1 and p.read_text(encoding="ascii") == got[0]
    assert [x.name for x in tmp_path.iterdir()] == [p.name]  # no temp files left behind


def test_empty_secret_file_waits_briefly_then_is_refused_and_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(security, "SECRET_WAIT_S", 0.3)
    p = tmp_path / "dashboard-secret.key"
    p.write_text("", encoding="ascii")
    start = time.monotonic()
    with pytest.raises(InsecureStartup, match="empty or incomplete") as e:
        security.load_or_create_secret(p)
    assert str(p) in str(e.value) and time.monotonic() - start >= 0.3
    assert p.read_text(encoding="ascii") == ""


def test_secret_completed_during_the_wait_is_used(tmp_path, monkeypatch):
    monkeypatch.setattr(security, "SECRET_WAIT_S", 5.0)
    p = tmp_path / "dashboard-secret.key"
    p.write_text("ab" * 10, encoding="ascii")  # a writer that has not finished
    timer = threading.Timer(0.2, lambda: p.write_text("ab" * 32, encoding="ascii"))
    timer.start()
    try:
        assert security.load_or_create_secret(p) == "ab" * 32
    finally:
        timer.join()


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits; Windows keeps the profile's default ACL")
def test_existing_secret_readable_by_others_is_narrowed(tmp_path, caplog):
    p = tmp_path / "dashboard-secret.key"
    p.write_text("cd" * 32, encoding="ascii")
    os.chmod(p, 0o644)
    assert security.load_or_create_secret(p) == "cd" * 32
    assert stat.S_IMODE(p.stat().st_mode) == 0o600 and "narrowed" in caplog.text


def test_stale_tmp_file_never_receives_hashes(tmp_path):
    p = tmp_path / "users.json"
    stale = tmp_path / "users.json.tmp"
    stale.write_text("stale", encoding="utf-8")
    if os.name == "posix":
        os.chmod(stale, 0o644)
    UserStore(p).create_user("ana", "a-long-passphrase-1", Role.VIEWER)
    assert stale.read_text(encoding="utf-8") == "stale"
    assert sorted(x.name for x in tmp_path.iterdir()) == ["users.json", "users.json.lock", "users.json.tmp"]
    if os.name == "posix":
        assert stat.S_IMODE(p.stat().st_mode) == 0o600


def test_concurrent_saves_leave_a_whole_file(tmp_path):
    p = tmp_path / "users.json"
    stores = [UserStore(p) for _ in range(4)]
    _run_together(4, lambda i: stores[i].create_user(f"user{i}", f"a-long-passphrase-{i}", Role.VIEWER))
    names = {u["username"] for u in UserStore(p).list_users()}  # parses: no torn or interleaved write
    assert names == {f"user{i}" for i in range(4)}  # separate stores merge under the file lock (Task 3)
    assert sorted(x.name for x in tmp_path.iterdir()) == ["users.json", "users.json.lock"]  # no temp file left


def test_disabled_account_checks_the_password_like_any_other(tmp_path, monkeypatch):
    s = UserStore(tmp_path / "u.json")
    user = s.create_user("ana", "a-long-passphrase-1", Role.VIEWER)
    user.active = False
    calls = []
    real = type(user).check_password
    monkeypatch.setattr(type(user), "check_password", lambda self, pw: calls.append(pw) or real(self, pw))
    assert s.authenticate("ana", "a-long-passphrase-1") is None and calls == ["a-long-passphrase-1"]


def test_dummy_hash_is_made_on_first_unknown_sign_in_not_at_import(tmp_path, monkeypatch):
    out = subprocess.run([sys.executable, "-c", "import context_compiler.dashboard.auth as a; print(a._dummy_hash)"],
                         capture_output=True, text=True, timeout=120,
                         cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert out.returncode == 0 and out.stdout.strip() == "None", out.stderr
    from context_compiler.dashboard import auth
    monkeypatch.setattr(auth, "_dummy_hash", None)
    assert UserStore(tmp_path / "u.json").authenticate("nobody", "x") is None
    assert auth._dummy_hash and auth._dummy_hash.startswith("scrypt$")
