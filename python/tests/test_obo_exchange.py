"""OBO token exchange (Task 3): obo_exchange.Exchanger over the loopback fake token endpoint
(tests/fake_token_endpoint.py) and obo_exchange.SubjectVerifier over the local mock OIDC provider (tests/mock_oidc.py).
No Postgres: the verifier's settings and principal lookup are injected."""
from __future__ import annotations

import base64
import json
import logging
import threading
import time

import pytest

from context_compiler import obo_exchange
from context_compiler.obo_exchange import ExchangeRefused, Exchanger

from fake_token_endpoint import FakeTokenEndpoint

SUBJECT_A = "subject.token.of-ada-AAAAAA"
SUBJECT_B = "subject.token.of-bob-BBBBBB"
CLIENT_SECRET = "gw-client-secret-1"


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("CC_MCP_ALLOW_LOOPBACK_HTTP", "1")
    monkeypatch.setenv("CC_MCP_SECRET_OBO", CLIENT_SECRET)
    monkeypatch.delenv("CC_MCP_ALLOWED_HOSTS", raising=False)


@pytest.fixture
def idp():
    with FakeTokenEndpoint(client_secret=CLIENT_SECRET) as f:
        yield f


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def _row(idp, style="entra_obo", server_id="mcp_0123456789abcdef", **kw):
    row = {"server_id": server_id, "name": "github", "credential_mode": "exchange", "exchange_style": style,
           "token_endpoint": idp.url, "exchange_audience": "api://down/.default" if style == "entra_obo" else "api://down",
           "exchange_client_id": "gw-client", "exchange_secret_ref": "env:CC_MCP_SECRET_OBO",
           "allow_opaque_token": False, "credential_ref": None, "credential_header": None}
    row.update(kw)
    return row


def _aud(token):
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["aud"]


def _code(fn):
    with pytest.raises(ExchangeRefused) as e:
        fn()
    return e.value.code


# --- request shapes ------------------------------------------------------------------------------------------------

def test_obo_entra_request_shape(env, idp):
    ex = Exchanger()
    tok = ex.token_for(_row(idp), "dev", SUBJECT_A)
    assert tok == idp.issued[-1] and _aud(tok) == "api://down"
    form = idp.requests[-1]
    assert form["grant_type"] == "urn:ietf:params:oauth:grant-type:jwt-bearer"
    assert form["requested_token_use"] == "on_behalf_of" and form["assertion"] == SUBJECT_A
    assert form["scope"] == "api://down/.default" and form["client_id"] == "gw-client"
    assert form["client_secret"] == CLIENT_SECRET
    assert form["_content_type"] == "application/x-www-form-urlencoded"
    assert CLIENT_SECRET not in form["_path"] and SUBJECT_A not in form["_path"]


def test_rfc8693_exchange(env, idp):
    ex = Exchanger()
    tok = ex.token_for(_row(idp, "rfc8693"), "dev", SUBJECT_A)
    assert tok == idp.issued[-1] and _aud(tok) == "api://down"
    form = idp.requests[-1]
    assert form["grant_type"] == "urn:ietf:params:oauth:grant-type:token-exchange"
    assert form["subject_token"] == SUBJECT_A
    assert form["subject_token_type"] == "urn:ietf:params:oauth:token-type:access_token"
    assert form["audience"] == "api://down"


# --- refusals --------------------------------------------------------------------------------------------------------

def test_wrong_audience_answer_refused(env, idp):
    idp.fail("wrong_audience")
    assert _code(lambda: Exchanger().token_for(_row(idp), "dev", SUBJECT_A)) == "exchange_denied"


def test_exchange_denied_by_provider(env, idp):
    idp.fail("deny")
    assert _code(lambda: Exchanger().token_for(_row(idp), "dev", SUBJECT_A)) == "exchange_denied"


def test_endpoint_down_is_exchange_unavailable(env, idp):
    idp.fail("down")
    assert _code(lambda: Exchanger().token_for(_row(idp), "dev", SUBJECT_A)) == "exchange_unavailable"
    # nothing listening at all
    row = _row(idp, token_endpoint="http://127.0.0.1:9/token")
    assert _code(lambda: Exchanger().token_for(row, "dev", SUBJECT_A)) == "exchange_unavailable"


def test_endpoint_redirect_refused(env, idp):
    idp.fail("redirect")
    assert _code(lambda: Exchanger().token_for(_row(idp), "dev", SUBJECT_A)) == "exchange_unavailable"
    assert len(idp.requests) == 1  # never followed


def test_endpoint_slow_times_out(env, idp):
    idp.fail("slow", 3.0)
    t0 = time.monotonic()
    assert _code(lambda: Exchanger(timeout=0.5).token_for(_row(idp), "dev", SUBJECT_A)) == "exchange_unavailable"
    assert time.monotonic() - t0 < 2.5
    assert obo_exchange.TIMEOUT_S == 10.0


def test_oversized_answer_refused(env, idp):
    idp.fail("oversized")
    assert _code(lambda: Exchanger().token_for(_row(idp), "dev", SUBJECT_A)) == "exchange_unavailable"
    assert obo_exchange.MAX_ANSWER_BYTES == 64 * 1024


def test_exchange_http_endpoint_refused_without_loopback_switch(env, idp, monkeypatch):
    monkeypatch.delenv("CC_MCP_ALLOW_LOOPBACK_HTTP")
    assert _code(lambda: Exchanger().token_for(_row(idp), "dev", SUBJECT_A)) == "exchange_unavailable"
    assert idp.requests == []


def test_exchange_missing_or_bad_secret(env, idp, monkeypatch):
    monkeypatch.delenv("CC_MCP_SECRET_OBO")
    assert _code(lambda: Exchanger().token_for(_row(idp), "dev", SUBJECT_A)) == "exchange_unavailable"
    assert idp.requests == []
    monkeypatch.setenv("CC_MCP_SECRET_OBO", "rotated-wrong")
    assert _code(lambda: Exchanger().token_for(_row(idp), "dev", SUBJECT_A)) == "exchange_denied"


def test_exchange_secret_is_resolved_at_call_time(env, idp, monkeypatch):
    ex = Exchanger()
    ex.token_for(_row(idp), "dev", SUBJECT_A)
    monkeypatch.setenv("CC_MCP_SECRET_OBO", "rotated-wrong")
    ex.token_for(_row(idp), "dev", SUBJECT_A)  # cached: no call
    assert len(idp.requests) == 1
    assert _code(lambda: ex.token_for(_row(idp), "dev", SUBJECT_B)) == "exchange_denied"
    assert idp.requests[-1]["client_secret"] == "rotated-wrong"


def test_exchange_subject_missing_and_non_exchange_row(env, idp):
    ex = Exchanger()
    assert _code(lambda: ex.token_for(_row(idp), "dev", "")) == "exchange_subject_missing"
    assert _code(lambda: ex.token_for(_row(idp), "dev", None)) == "exchange_subject_missing"
    assert _code(lambda: ex.token_for(_row(idp), "dev", "a b")) == "exchange_subject_invalid"
    assert _code(lambda: ex.token_for(_row(idp, credential_mode="static"), "dev", SUBJECT_A)) == \
        "exchange_unavailable"
    assert idp.requests == []


# --- cache ------------------------------------------------------------------------------------------------------------

def test_cache_hit_makes_one_call(env, idp):
    ex = Exchanger(clock=Clock())
    a = ex.token_for(_row(idp), "dev", SUBJECT_A)
    b = ex.token_for(_row(idp), "dev", SUBJECT_A)
    assert a == b and len(idp.requests) == 1
    # another subject token, principal or server is another key
    ex.token_for(_row(idp), "dev", SUBJECT_B)
    ex.token_for(_row(idp), "ops", SUBJECT_A)
    ex.token_for(_row(idp, server_id="mcp_fedcba9876543210"), "dev", SUBJECT_A)
    assert len(idp.requests) == 4
    # a settings change is another key too
    ex.token_for(_row(idp, exchange_audience="api://other/.default"), "dev", SUBJECT_A)
    assert len(idp.requests) == 5


def test_cache_expires_before_token_expiry(env, idp):
    clock = Clock()
    idp.expires_in = 120
    ex = Exchanger(clock=clock)
    ex.token_for(_row(idp), "dev", SUBJECT_A)
    clock.t += 120 - obo_exchange.MARGIN_S - 1
    ex.token_for(_row(idp), "dev", SUBJECT_A)
    assert len(idp.requests) == 1
    clock.t += 1  # inside the margin before the token's own expiry
    ex.token_for(_row(idp), "dev", SUBJECT_A)
    assert len(idp.requests) == 2
    # a long-lived token is still re-exchanged after the cache cap
    idp.expires_in = 3600
    ex2 = Exchanger(clock=clock)
    ex2.token_for(_row(idp), "dev", SUBJECT_A)
    clock.t += obo_exchange.MAX_CACHE_S
    ex2.token_for(_row(idp), "dev", SUBJECT_A)
    assert len(idp.requests) == 4
    assert obo_exchange.MARGIN_S == 30 and obo_exchange.MAX_CACHE_S == 300


def test_exchange_cache_is_bounded(env, idp):
    ex = Exchanger(clock=Clock(), max_entries=3)
    for i in range(5):
        ex.token_for(_row(idp), f"p{i}", SUBJECT_A)
    assert ex.size() == 3
    assert obo_exchange.MAX_ENTRIES == 1024


def test_exchange_refusals_are_not_cached(env, idp):
    ex = Exchanger(clock=Clock())
    idp.fail("deny")
    assert _code(lambda: ex.token_for(_row(idp), "dev", SUBJECT_A)) == "exchange_denied"
    idp.fail()
    assert ex.token_for(_row(idp), "dev", SUBJECT_A)


def test_answer_without_expires_in_is_refused_and_not_cached(env, idp):
    ex = Exchanger(clock=Clock())
    idp.expires_in = None
    assert _code(lambda: ex.token_for(_row(idp), "dev", SUBJECT_A)) == "exchange_unavailable"
    assert ex.size() == 0
    n = len(idp.requests)
    assert _code(lambda: ex.token_for(_row(idp), "dev", SUBJECT_A)) == "exchange_unavailable"
    assert len(idp.requests) == n + 1  # nothing was cached, so the endpoint is asked again


def test_concurrent_callers_single_flight_and_no_cross_principal(env, idp):
    idp.fail("slow", 0.4)
    ex = Exchanger()
    got: dict = {}
    errors: list = []

    def run(who, subject, i):
        try:
            got[(who, i)] = ex.token_for(_row(idp), who, subject)
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    threads = [threading.Thread(target=run, args=(who, subj, i))
               for i in range(6) for who, subj in (("ada", SUBJECT_A), ("bob", SUBJECT_B))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert not errors
    assert len(idp.requests) == 2  # one exchange per (principal, subject)
    ada = {v for (who, _), v in got.items() if who == "ada"}
    bob = {v for (who, _), v in got.items() if who == "bob"}
    assert len(ada) == 1 and len(bob) == 1 and ada.isdisjoint(bob)
    by_subject = {r["assertion"]: r for r in idp.requests}
    assert set(by_subject) == {SUBJECT_A, SUBJECT_B}
    # the same subject token presented by another principal never gets the first principal's token
    other = ex.token_for(_row(idp), "bob", SUBJECT_A)
    assert other not in ada and len(idp.requests) == 3


def test_exchange_purge_principal_and_purge_all(env, idp):
    ex = Exchanger(clock=Clock())
    ex.token_for(_row(idp), "ada", SUBJECT_A)
    ex.token_for(_row(idp), "bob", SUBJECT_B)
    obo_exchange.purge_principal("ada")  # the module registry reaches every live exchanger
    ex.token_for(_row(idp), "bob", SUBJECT_B)
    assert len(idp.requests) == 2
    ex.token_for(_row(idp), "ada", SUBJECT_A)
    assert len(idp.requests) == 3
    ex.purge_all()
    assert ex.size() == 0


def test_exchange_never_logs_tokens(env, idp, caplog):
    caplog.set_level(logging.DEBUG)
    ex = Exchanger()
    tok = ex.token_for(_row(idp), "dev", SUBJECT_A)
    for kind in ("deny", "down", "oversized", "wrong_audience"):
        idp.fail()
        idp.fail(kind)
        with pytest.raises(ExchangeRefused) as e:
            ex.token_for(_row(idp), "dev", SUBJECT_B + kind)
        assert SUBJECT_B not in repr(e.value) and SUBJECT_B not in str(e.value)
    text = caplog.text
    for secret in [SUBJECT_A, SUBJECT_B, CLIENT_SECRET, tok, *idp.issued]:
        assert secret not in text
    assert obo_exchange.fingerprint(tok) == __import__("hashlib").sha256(tok.encode()).hexdigest()[:12]


# --- the gateway's own probe token (client credentials) -------------------------------------------------------------------

def test_probe_token_uses_client_credentials_and_is_cached(env, idp):
    clock = Clock()
    ex = Exchanger(clock=clock)
    a = ex.probe_token_for(_row(idp))
    form = idp.requests[-1]
    assert form["grant_type"] == "client_credentials" and form["client_id"] == "gw-client"
    assert form["client_secret"] == CLIENT_SECRET and form["scope"] == "api://down/.default"
    assert "assertion" not in form and CLIENT_SECRET not in form["_path"]
    assert a == idp.issued_cc[-1] and _aud(a) == "api://down"
    assert ex.probe_token_for(_row(idp)) == a and len(idp.requests) == 1
    # rfc8693 style asks for the audience
    ex.probe_token_for(_row(idp, "rfc8693"))
    assert idp.requests[-1]["audience"] == "api://down" and "scope" not in idp.requests[-1]
    # margin and cap as for any exchanged token; a settings change is another key
    clock.t += obo_exchange.MAX_CACHE_S
    assert ex.probe_token_for(_row(idp)) != a
    ex.purge_all()
    assert ex.size() == 0


def test_probe_token_and_user_tokens_never_collide(env, idp):
    ex = Exchanger(clock=Clock())
    own = ex.probe_token_for(_row(idp))
    user = ex.token_for(_row(idp), "dev", SUBJECT_A)
    assert own != user and ex.size() == 2
    assert ex.probe_token_for(_row(idp)) == own and ex.token_for(_row(idp), "dev", SUBJECT_A) == user
    obo_exchange.purge_principal("dev")  # a principal's purge never drops the gateway's own token
    assert ex.size() == 1 and ex.probe_token_for(_row(idp)) == own
    assert len(idp.requests) == 2


def test_probe_token_refusals_and_secret_at_call_time(env, idp, monkeypatch):
    ex = Exchanger(clock=Clock())
    assert ex.probe_token_for(_row(idp, exchange_client_id=None)) is None
    assert ex.probe_token_for(_row(idp, exchange_secret_ref=None)) is None
    assert _code(lambda: ex.probe_token_for(_row(idp, credential_mode="static"))) == "exchange_unavailable"
    assert idp.requests == []
    idp.fail("deny_client")
    assert _code(lambda: ex.probe_token_for(_row(idp))) == "exchange_denied"
    idp.fail()
    monkeypatch.setenv("CC_MCP_SECRET_OBO", "rotated-wrong")
    assert _code(lambda: ex.probe_token_for(_row(idp))) == "exchange_denied"  # refusals are not cached
    assert idp.requests[-1]["client_secret"] == "rotated-wrong"
    monkeypatch.delenv("CC_MCP_SECRET_OBO")
    assert _code(lambda: ex.probe_token_for(_row(idp))) == "exchange_unavailable"


# --- subject verification -------------------------------------------------------------------------------------------

def _sign(mock, claims):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    b = lambda d: base64.urlsafe_b64encode(d).rstrip(b"=").decode()  # noqa: E731
    head = b(json.dumps({"alg": "RS256", "typ": "JWT", "kid": mock.kid}).encode())
    body = b(json.dumps(claims).encode())
    sig = mock._key.sign(f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{head}.{body}.{b(sig)}"


def subject_token(mock, oid="oid-ada-0001", aud="gw-client", exp_in=3600, iss=None):
    now = int(time.time())
    return _sign(mock, {"iss": iss or mock.issuer, "aud": aud, "iat": now - 10, "nbf": now - 10, "exp": now + exp_in,
                        "oid": oid, "sub": "sub-" + oid})


class Directory:
    """The verifier's view of cc_principals: (source, external_id) -> (principal_id, kind, status)."""

    def __init__(self):
        self.rows = {("entra", "oid-ada-0001"): ("ada", "user", "active"),
                     ("entra", "oid-bob-0002"): ("bob", "user", "active")}

    def __call__(self, source, external_id):
        return self.rows.get((source, external_id))


@pytest.fixture
def oidc():
    pytest.importorskip("cryptography")
    from mock_oidc import MockOIDC
    with MockOIDC() as m:
        yield m


def _verifier(oidc, directory, **settings):
    s = {"provider_name": "entra", "issuer": oidc.issuer, "client_id": "cc-dashboard", "sso_enabled": True, **settings}
    return obo_exchange.SubjectVerifier(lambda: s, directory)


def test_obo_subject_verifier_accepts_own_token(env, oidc, idp):
    v = _verifier(oidc, Directory())
    v.verify(_row(idp), "ada", subject_token(oidc))


def test_obo_subject_verifier_refusals(env, oidc, idp):
    d = Directory()
    v = _verifier(oidc, d)
    row = _row(idp)
    bad = {
        "expired": subject_token(oidc, exp_in=-120),
        "other user": subject_token(oidc, oid="oid-bob-0002"),
        "unknown user": subject_token(oidc, oid="oid-nobody"),
        "wrong audience": subject_token(oidc, aud="someone-else"),
        "upstream audience": subject_token(oidc, aud="api://down"),
        "upstream audience /.default": subject_token(oidc, aud="api://down/.default"),
        "api uri for the gateway client": subject_token(oidc, aud="api://gw-client"),
        "wrong issuer": subject_token(oidc, iss="http://127.0.0.1:1/other"),
        "garbage": "not-a-jwt",
    }
    for what, tok in bad.items():
        assert _code(lambda: v.verify(row, "ada", tok)) == "exchange_subject_invalid", what
    # a disabled principal's own token fails at the next request
    d.rows[("entra", "oid-ada-0001")] = ("ada", "user", "disabled")
    assert _code(lambda: v.verify(row, "ada", subject_token(oidc))) == "exchange_subject_invalid"
    # SSO off: nothing to check against
    off = _verifier(oidc, Directory(), sso_enabled=False)
    assert _code(lambda: off.verify(row, "ada", subject_token(oidc))) == "exchange_subject_invalid"



def test_exchange_token_endpoint_query_is_kept(env, idp):
    Exchanger().token_for(_row(idp, token_endpoint=idp.url + "?api-version=2"), "dev", SUBJECT_A)
    assert idp.requests[-1]["_path"] == "/oauth2/token?api-version=2"


def test_obo_subject_verifier_from_pool_on_postgres(env, idp, oidc):
    """SubjectVerifier.from_pool's settings read and cc_principals lookup on a scratch database."""
    from _scratch_pg import POSTGRES_DSN, scratch_dsn
    if not POSTGRES_DSN:
        pytest.skip("CC_TEST_POSTGRES_DSN not set")
    import psycopg
    from psycopg_pool import ConnectionPool
    from context_compiler import catalog_store as store, idp_store
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_obo") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, [("alice", "admin", True)])
            c.commit()
            c.execute("UPDATE cc_idp_settings SET provider_name = 'entra', issuer = %s, client_id = 'cc-dashboard', "
                      "sso_enabled = TRUE", (oidc.issuer,))
            pid = idp_store.upsert_idp_user(c, "entra", "oid-ada-0001", "ada", "Ada", "ada@example.org", True)
            c.commit()
        pool = ConnectionPool(dsn, min_size=1, max_size=2, open=True)
        try:
            v = obo_exchange.SubjectVerifier.from_pool(pool)
            v.verify(_row(idp), pid, subject_token(oidc))
            assert _code(lambda: v.verify(_row(idp), "someone-else", subject_token(oidc))) == "exchange_subject_invalid"
            with psycopg.connect(dsn) as c:
                c.execute("UPDATE cc_principals SET status = 'disabled' WHERE principal_id = %s", (pid,))
                c.commit()
            assert _code(lambda: v.verify(_row(idp), pid, subject_token(oidc))) == "exchange_subject_invalid"
        finally:
            pool.close()
