"""MFA for local password sign-in (security review F-12): enrolment (secret shown once, otpauth URI), confirmation with
a TOTP code, recovery codes (hashed, single use), the sign-in step, the installation policy, the sign-in lockout, the
admin reset and the sealed storage format. The TOTP code is computed here with the standard library (RFC 6238), so the
Rust core is checked against an independent implementation."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import struct
import time

import pytest

fastapi = pytest.importorskip("fastapi")

from context_compiler import mfa  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.auth import UserStore  # noqa: E402
from _dash import AlertJobsStub, auth, make_user, remote_client  # noqa: E402


class _Pool:
    @contextlib.contextmanager
    def connection(self):
        yield None


class FakeDB(AlertJobsStub):
    read_only = False
    _pool = _Pool()

    def reap_stale_spans(self, *a, **k):
        return 0

    def log_audit(self, **kw):
        FakeDB.audit.append(kw)

    audit: list = []

    def guard_settings(self):
        from context_compiler.guard_store import settings_rows
        return settings_rows([])


def totp(secret_b32: str, at: float, digits: int = 6) -> str:
    key = base64.b32decode(secret_b32 + "=" * (-len(secret_b32) % 8))
    mac = hmac.new(key, struct.pack(">Q", int(at // 30)), hashlib.sha1).digest()
    o = mac[-1] & 15
    return str((struct.unpack(">I", mac[o:o + 4])[0] & 0x7FFFFFFF) % 10 ** digits).zfill(digits)


@pytest.fixture
def app(monkeypatch):
    FakeDB.audit = []
    monkeypatch.setattr(server, "_get_db", lambda dsn: FakeDB())
    monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
    return server.create_app("")


def _login(c, user, **extra):
    return c.post("/api/auth/login", json={"username": user.name, "password": user.password, **extra})


def _enrol(c, user):
    r = c.post("/api/auth/mfa/enrol", json={"username": user.name, "password": user.password})
    assert r.status_code == 200, r.text
    return r.json()


def _confirm(c, user, secret, at=None):
    return c.post("/api/auth/mfa/confirm", json={"username": user.name, "password": user.password,
                                                  "otp": totp(secret, at or time.time())})


def _active(app, c, role="operator"):
    """A user with MFA enrolled and confirmed: `(user, secret, recovery codes)`."""
    u = make_user(app, role)
    e = _enrol(c, u)
    r = _confirm(c, u, e["secret"])
    assert r.status_code == 200, r.text
    return u, e["secret"], r.json()["recovery_codes"]


# ── enrolment ───────────────────────────────────────────────────────────────────────────────────────────────────

def test_enrolment_shows_the_secret_once_and_stores_it_sealed(app):
    c = remote_client(app)
    u = make_user(app, "operator")
    e = _enrol(c, u)
    assert e["uri"].startswith("otpauth://totp/AgentQila:" + u.name.replace("@", "%40"))
    assert f"secret={e['secret']}" in e["uri"] and len(e["secret"]) == 32
    rec = app.state.users.get_user(u.name).mfa
    assert rec["pending"] is True and rec["v"] == 1
    assert rec["secret"].startswith("mfa1:") and e["secret"] not in json.dumps(rec)  # never at rest in the clear
    assert mfa.unseal(rec["secret"]) == e["secret"]
    # a pending enrolment does not change sign-in yet
    assert _login(c, u).status_code == 200


def test_confirm_needs_a_valid_code_and_returns_ten_recovery_codes_once(app):
    c = remote_client(app)
    u = make_user(app, "operator")
    e = _enrol(c, u)
    bad = c.post("/api/auth/mfa/confirm", json={"username": u.name, "password": u.password, "otp": "000000"})
    assert bad.status_code == 400 and bad.json()["error"] == "invalid_otp"
    ok = _confirm(c, u, e["secret"])
    assert ok.status_code == 200
    codes = ok.json()["recovery_codes"]
    assert len(codes) == 10 and len(set(codes)) == 10
    rec = app.state.users.get_user(u.name).mfa
    assert rec["pending"] is False and len(rec["recovery"]) == 10
    assert all(code not in json.dumps(rec) for code in codes)  # only hashes are stored
    # enrolling again while active is refused
    assert c.post("/api/auth/mfa/enrol", json={"username": u.name, "password": u.password}).status_code == 409


def test_enrolment_authenticates_with_the_password(app):
    c = remote_client(app)
    u = make_user(app, "viewer")
    r = c.post("/api/auth/mfa/enrol", json={"username": u.name, "password": "wrong-wrong-wrong"})
    assert r.status_code == 401
    assert c.post("/api/auth/mfa/enrol", json=[1]).status_code == 400
    assert app.state.users.get_user(u.name).mfa is None


# ── sign-in ─────────────────────────────────────────────────────────────────────────────────────────────────────

def test_enrolled_account_needs_the_code(app):
    c = remote_client(app)
    u, secret, _ = _active(app, c)
    r = _login(c, u)
    assert r.status_code == 401 and r.json() == {"error": "mfa_required", "mfa": True}
    r = _login(c, u, otp="123456")
    assert r.status_code == 401 and r.json()["error"] == "invalid_otp"
    # a fresh step: the confirmation consumed the current one, so the next window step is used
    r = _login(c, u, otp=totp(secret, time.time() + 30))
    assert r.status_code == 200 and r.json()["username"] == u.name and r.json()["token"]


def test_a_code_works_once(app):
    c = remote_client(app)
    u, secret, _ = _active(app, c)
    code = totp(secret, time.time() + 30)
    assert _login(c, u, otp=code).status_code == 200
    again = _login(c, u, otp=code)
    assert again.status_code == 401 and again.json()["error"] == "invalid_otp"
    # the code used at confirmation is spent as well
    assert _login(c, u, otp=totp(secret, time.time())).status_code == 401


def test_wrong_password_never_reaches_the_code_step(app):
    c = remote_client(app)
    u, secret, _ = _active(app, c)
    r = c.post("/api/auth/login", json={"username": u.name, "password": "nope-nope-nope",
                                        "otp": totp(secret, time.time() + 30)})
    assert r.status_code == 401 and r.json() == {"error": "Invalid credentials"}


def test_recovery_codes_are_single_use_and_hashed(app):
    c = remote_client(app)
    u, _, codes = _active(app, c)
    r = _login(c, u, otp=codes[0])
    assert r.status_code == 200
    assert len(app.state.users.get_user(u.name).mfa["recovery"]) == 9
    again = _login(c, u, otp=codes[0])
    assert again.status_code == 401 and again.json()["error"] == "invalid_otp"
    assert _login(c, u, otp=codes[1].lower().replace("-", " ")).status_code == 200  # forgiving about case and spaces


def test_wrong_codes_lock_the_account_out_with_the_signin_limiter(app):
    c = remote_client(app)
    u, secret, _ = _active(app, c)
    for _ in range(11):  # the limiter refuses once an address or account has had more than 10 failures a minute
        assert _login(c, u, otp="000000").status_code == 401
    r = _login(c, u, otp=totp(secret, time.time() + 30))  # even the right code: blocked for the minute
    assert r.status_code == 429 and r.headers["retry-after"] == "60"


def test_a_missing_code_is_not_counted_as_a_failure(app):
    c = remote_client(app)
    u, secret, _ = _active(app, c)
    for _ in range(15):
        assert _login(c, u).json()["error"] == "mfa_required"
    assert _login(c, u, otp=totp(secret, time.time() + 30)).status_code == 200


def test_failures_are_audited_without_the_code(app):
    c = remote_client(app)
    u, _, _ = _active(app, c)
    _login(c, u, otp="654321")
    rows = [a for a in FakeDB.audit if a["action"] == "mfa_failed"]
    assert rows and all("654321" not in json.dumps(a) for a in FakeDB.audit)


# ── policy and admin ────────────────────────────────────────────────────────────────────────────────────────────

def test_required_policy_sends_unenrolled_accounts_to_enrol_and_admin_can_reset(app):
    c = remote_client(app)
    admin = make_user(app, "admin")
    op = make_user(app, "operator")
    assert c.get("/api/auth/mfa-policy", headers=auth(op.token)).status_code == 403  # config is not an operator action
    r = c.put("/api/auth/mfa-policy", json={"required": True}, headers=auth(admin.token))
    assert r.status_code == 200 and r.json() == {"required": True}
    assert c.put("/api/auth/mfa-policy", json={"required": "yes"}, headers=auth(admin.token)).status_code == 400
    r = _login(c, op)
    assert r.status_code == 403 and r.json()["error"] == "mfa_enrolment_required"
    e = _enrol(c, op)
    assert _confirm(c, op, e["secret"]).status_code == 200
    assert _login(c, op, otp=totp(e["secret"], time.time() + 30)).status_code == 200
    # the policy survives a restart of the store (it is in the users file)
    assert UserStore(app.state.users._path).mfa_required is True
    # lost device: an admin resets, the account must enrol again
    assert c.post(f"/api/auth/users/{op.name}/mfa-reset", headers=auth(op.token)).status_code == 403
    assert c.post(f"/api/auth/users/{op.name}/mfa-reset", headers=auth(admin.token)).status_code == 200
    assert c.post(f"/api/auth/users/{op.name}/mfa-reset", headers=auth(admin.token)).status_code == 404
    assert _login(c, op).status_code == 403
    assert c.put("/api/auth/mfa-policy", json={"required": False}, headers=auth(admin.token)).status_code == 200
    assert _login(c, op).status_code == 200
    me = c.get("/api/auth/mfa", headers=auth(op.token)).json()
    assert me == {"enrolled": False, "required": False}


def test_users_list_says_who_has_mfa(app):
    c = remote_client(app)
    admin = make_user(app, "admin")
    u, _, _ = _active(app, c)
    rows = {r["username"]: r for r in c.get("/api/auth/users", headers=auth(admin.token)).json()}
    assert rows[u.name]["mfa"] is True and rows[admin.name]["mfa"] is False


# ── storage ─────────────────────────────────────────────────────────────────────────────────────────────────────

def test_sealed_format_is_versioned_keyed_and_tamper_evident(monkeypatch):
    monkeypatch.delenv("CC_ENCRYPTION_KEY", raising=False)
    blob = mfa.seal("JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP")
    assert blob.startswith("mfa1:k:") and "JBSWY3DP" not in blob
    assert mfa.unseal(blob) == "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
    assert mfa.unseal(blob[:-4] + "AAAA") is None  # a changed ciphertext is no secret
    assert mfa.unseal("mfa2:k:" + blob[7:]) is None and mfa.unseal(None) is None and mfa.unseal("plain") is None
    # with the installation encryption key the marker is `e`; a blob sealed under the other key is not guessed at
    monkeypatch.setenv("CC_ENCRYPTION_KEY", "ab" * 32)
    keyed = mfa.seal("JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP")
    assert keyed.startswith("mfa1:e:") and mfa.unseal(keyed) == "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
    assert mfa.unseal(blob) is None
    monkeypatch.setenv("CC_ENCRYPTION_KEY", "cd" * 32)
    assert mfa.unseal(keyed) is None


def test_store_operations_are_atomic_and_survive_reload(tmp_path):
    p = tmp_path / "users.json"
    s = UserStore(p)
    s.create_user("zed", "a-long-enough-password!", "operator")
    s.mfa_begin("zed", {"v": 1, "secret": "mfa1:k:x", "pending": True, "recovery": [], "last_step": -1,
                        "enrolled_at": 0.0})
    assert s.mfa_activate("zed", "mfa1:k:other", ["h1"], 5) is False  # not the pending secret
    assert s.mfa_activate("zed", "mfa1:k:x", ["h1", "h2"], 5) is True
    with pytest.raises(ValueError):
        s.mfa_begin("zed", {"v": 1})  # already active
    other = UserStore(p)  # a second process view of the same file
    assert other.mfa_accept_step("zed", 6) is True and s.mfa_accept_step("zed", 6) is False
    assert s.mfa_accept_step("zed", 5) is False
    assert s.mfa_consume_recovery("zed", "h1") is True and other.mfa_consume_recovery("zed", "h1") is False
    assert UserStore(p).get_user("zed").mfa["recovery"] == ["h2"]
    assert UserStore(p).get_user("zed").mfa["last_step"] == 6
    assert s.mfa_reset("zed") is True and UserStore(p).get_user("zed").mfa is None
    # an older users file (no mfa keys) loads unchanged
    legacy = tmp_path / "legacy.json"
    legacy.write_text(json.dumps({"version": 1, "users": [{"username": "a", "password_hash": "x", "role": "viewer"}]}))
    assert UserStore(legacy).get_user("a").mfa is None and UserStore(legacy).mfa_required is False
