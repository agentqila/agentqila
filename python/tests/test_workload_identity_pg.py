"""Workload identity (identity hardening) on a scratch Postgres database: AWS IAM presigned-STS requests and cloud OIDC
tokens (Entra managed identity / GCP ID tokens) exchanged at `POST /oauth/token` for the normal 15-minute `sp_access`
workspace token. No AWS call is made: `workload_api.sts_post` is replaced by a fake STS, and the OIDC issuer's discovery
and JWKS come from a fake fetch. The mapping admin API, the replay and allow-list refusals, and the failure limiter."""
from __future__ import annotations

import base64
import json
import time
from types import SimpleNamespace

import pytest

from _scratch_pg import requires_postgres, scratch_dsn

pytestmark = requires_postgres
fastapi = pytest.importorskip("fastapi")
pytest.importorskip("cryptography")

from cryptography.hazmat.primitives import hashes  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import padding, rsa  # noqa: E402

from context_compiler import catalog_store as store  # noqa: E402
from context_compiler import idp_store as ids  # noqa: E402
from context_compiler import workload_api  # noqa: E402
from context_compiler import workspace_store as ws  # noqa: E402
from context_compiler.dashboard import server  # noqa: E402
from context_compiler.dashboard.access import ROUTE_PERMISSIONS  # noqa: E402
from context_compiler.dashboard.scope import ACCOUNT, ROUTE_SCOPES  # noqa: E402
from context_compiler.oidc_api import ProviderCache  # noqa: E402
from _dash import auth, make_user, remote_client  # noqa: E402

AUD = "http://dash.example:8741"  # the audience: the public URL of the dashboard
TOKEN = "/oauth/token"
ADMIN = "/api/account/identity/workload-mappings"
AWS = workload_api.AWS_GRANT
OIDC = workload_api.OIDC_GRANT
ROLE = "arn:aws:iam::123456789012:role/agent-role"
STS_URL = "https://sts.us-east-1.amazonaws.com/"
BODY = "Action=GetCallerIdentity&Version=2011-06-15"
ISSUER = "https://idp.cc-test.invalid/tenant-1/v2.0"
GOOGLE = "https://accounts.google.com.cc-test.invalid"


def _sts_xml(arn: str, account: str = "123456789012") -> str:
    return ("<GetCallerIdentityResponse xmlns=\"https://sts.amazonaws.com/doc/2011-06-15/\"><GetCallerIdentityResult>"
            f"<Arn>{arn}</Arn><UserId>AROAEXAMPLE:s</UserId><Account>{account}</Account></GetCallerIdentityResult>"
            "<ResponseMetadata><RequestId>r</RequestId></ResponseMetadata></GetCallerIdentityResponse>")


class FakeSTS:
    """Stands in for `workload_api.sts_post`: records the call, answers like STS would for the presigned request."""

    def __init__(self):
        self.calls = []
        self.arn = "arn:aws:sts::123456789012:assumed-role/agent-role/ci-77"
        self.status = 200
        self.fail = None

    def __call__(self, url, headers, body):
        self.calls.append(SimpleNamespace(url=url, headers=dict(headers), body=body))
        if self.fail:
            raise self.fail
        if self.status != 200:
            return self.status, "<ErrorResponse><Error><Code>SignatureDoesNotMatch</Code></Error></ErrorResponse>"
        return 200, _sts_xml(self.arn)


_n = [0]


def presigned(*, audience=AUD, region="us-east-1", at=None, url=None, body=BODY, scope_service="sts", extra=None):
    """The three base64 form fields of a presigned GetCallerIdentity request (the signature value is random: the fake
    STS does not verify it, and each call is a new request)."""
    _n[0] += 1
    now = at if at is not None else time.time()
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
    sig = f"{_n[0]:08x}" + "ab" * 28
    headers = {
        "Authorization": f"AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/{stamp[:8]}/{region}/{scope_service}/aws4_request, "
                         f"SignedHeaders=content-type;host;x-amz-date;x-amz-security-token;x-cc-audience, Signature={sig}",
        "X-Amz-Date": stamp, "X-Amz-Security-Token": "session-token",
        "Content-Type": "application/x-www-form-urlencoded; charset=utf-8", "X-Cc-Audience": audience,
        "User-Agent": "aws-sdk-test", "X-Forwarded-For": "6.6.6.6"}
    headers.update(extra or {})
    b = lambda v: base64.b64encode(v.encode()).decode()  # noqa: E731
    return {"iam_request_url": b(url or f"https://sts.{region}.amazonaws.com/"), "iam_request_body": b(body),
            "iam_request_headers": b(json.dumps(headers))}


def _int_b64(n: int) -> str:
    return base64.urlsafe_b64encode(n.to_bytes((n.bit_length() + 7) // 8, "big")).rstrip(b"=").decode()


class Issuer:
    """A cloud OIDC issuer: its own key, discovery document, JWKS, and signed tokens."""

    def __init__(self, issuer: str, kid: str = "k1"):
        self.issuer, self.kid = issuer, kid
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.jwks_hits = 0

    def jwks(self):
        n = self.key.public_key().public_numbers()
        return {"keys": [{"kty": "RSA", "kid": self.kid, "use": "sig", "alg": "RS256", "n": _int_b64(n.n),
                          "e": _int_b64(n.e)}]}

    def token(self, *, sub="1234567890123", aud="cc-workload", exp_in=600, key=None, iss=None, kid=None):
        b = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()  # noqa: E731
        now = int(time.time())
        head = b({"alg": "RS256", "typ": "JWT", "kid": kid or self.kid})
        payload = b({"iss": iss or self.issuer, "sub": sub, "aud": aud, "iat": now, "exp": now + exp_in})
        sig = (key or self.key).sign(f"{head}.{payload}".encode(), padding.PKCS1v15(), hashes.SHA256())
        return f"{head}.{payload}.{base64.urlsafe_b64encode(sig).rstrip(b'=').decode()}"


@pytest.fixture
def s(monkeypatch):
    import psycopg
    from context_compiler.metrics.postgres import SCHEMA_SQL
    with scratch_dsn("cc_wl") as dsn:
        with psycopg.connect(dsn) as c:
            c.execute(SCHEMA_SQL)
            store.ensure_schema(c)
            store.apply_r2_migration(c, [("alice", "admin", True)])
            c.commit()
        monkeypatch.setenv("CC_INSTALL_MODE", "shared")
        monkeypatch.setattr(server, "_proxy_status", lambda: {"reachable": False})
        sts = FakeSTS()
        monkeypatch.setattr(workload_api, "sts_post", sts)
        app = server.create_app(dsn)
        admin, viewer = make_user(app, "admin"), make_user(app, "viewer")
        issuers = {ISSUER: Issuer(ISSUER), GOOGLE: Issuer(GOOGLE, "g1")}

        def fetch(url, form=None):
            for iss in issuers.values():
                if url == iss.issuer.rstrip("/") + "/.well-known/openid-configuration":
                    return {"issuer": iss.issuer, "authorization_endpoint": iss.issuer + "/auth",
                            "token_endpoint": iss.issuer + "/token", "jwks_uri": iss.issuer + "/jwks"}
                if url == iss.issuer + "/jwks":
                    iss.jwks_hits += 1
                    return iss.jwks()
            raise OSError("no such host")

        app.state.oidc_cache = ProviderCache(fetch=fetch)
        with psycopg.connect(dsn) as c:
            ws.mirror_users(c, [(admin.name, "admin", True), (viewer.name, "viewer", True)], complete=False)
            sp = ids.create_service_principal(c, "agent-on-aws", "alice")
            ws.set_member(c, "ws_default", sp["principal_id"], "user", "alice")
            c.commit()
        yield SimpleNamespace(app=app, dsn=dsn, admin=admin, viewer=viewer, sp=sp, sts=sts, issuers=issuers,
                              c=remote_client(app))


def _db(s, sql, params=()):
    import psycopg
    with psycopg.connect(s.dsn) as c:
        cur = c.execute(sql, params)
        rows = cur.fetchall() if cur.description else None
        c.commit()
        return rows


def _map(s, **body):
    body = {"provider": "aws_iam", "match": ROLE, "principal_id": s.sp["principal_id"], "workspace_id": "ws_default",
            **body}
    r = s.c.post(ADMIN, json=body, headers=auth(s.admin.token))
    assert r.status_code == 200, r.text
    return r.json()


def _oidc_map(s, issuer=ISSUER, **body):
    return _map(s, **{"provider": "oidc", "match": "1234567890*", "issuer": issuer, "audience": "cc-workload", **body}) \
        if "match" not in body else _map(s, **{"provider": "oidc", "issuer": issuer, "audience": "cc-workload", **body})


def _aws(s, fields=None, **kw):
    return s.c.post(TOKEN, data={"grant_type": AWS, **(fields or presigned(**kw))})


def _ok_token(r):
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["token_type"] == "Bearer" and b["expires_in"] == 900 and b["access_token"].startswith("ccwt_")
    return b["access_token"]


# ── AWS IAM ─────────────────────────────────────────────────────────────────────────────────────────────────────

def test_aws_iam_exchanges_a_presigned_request_for_a_workspace_token(s):
    m = _map(s)
    token = _ok_token(_aws(s))
    row = _db(s, "SELECT principal_id, workspace_id, kind FROM cc_workspace_tokens WHERE kind = 'sp_access'")
    assert row == [(s.sp["principal_id"], "ws_default", "sp_access")]
    assert len(s.sts.calls) == 1
    call = s.sts.calls[0]
    assert call.url == STS_URL and call.body == BODY
    names = {k.lower() for k in call.headers}
    assert names == {"authorization", "x-amz-date", "x-amz-security-token", "content-type", "x-cc-audience"}  # nothing else
    audit = _db(s, "SELECT actor, detail FROM cc_audit_log WHERE action = 'oauth_token_issued'")
    assert audit and f"mapping={m['mapping_id']}" in audit[-1][1] and "grant=aws_iam" in audit[-1][1]
    assert token not in repr(_db(s, "SELECT detail FROM cc_audit_log"))


def test_session_pattern_selects_and_a_second_mapping_to_another_target_is_refused_as_ambiguous(s):
    _map(s, session_match="ci-*")
    _ok_token(_aws(s))
    s.sts.arn = "arn:aws:sts::123456789012:assumed-role/agent-role/laptop"
    assert _aws(s).status_code == 401
    s.sts.arn = "arn:aws:sts::123456789012:assumed-role/agent-role/ci-9"
    import psycopg
    with psycopg.connect(s.dsn) as c:
        other = ids.create_service_principal(c, "other", "alice")
        c.commit()
    _map(s, principal_id=other["principal_id"])  # same role, no session pattern, different principal
    assert _aws(s).status_code == 401


def test_a_presigned_request_is_used_once(s):
    _map(s)
    fields = presigned()
    _ok_token(_aws(s, fields))
    again = _aws(s, fields)
    assert again.status_code == 401 and again.json()["error"] == "invalid_client"
    assert len(s.sts.calls) == 1  # the replay never reached AWS
    assert _db(s, "SELECT count(*) FROM cc_workspace_tokens WHERE kind = 'sp_access'")[0][0] == 1


@pytest.mark.parametrize("kw", [
    {"url": "https://sts.amazonaws.com/"},                        # the global endpoint
    {"url": "http://sts.us-east-1.amazonaws.com/"},                # not https
    {"url": "https://evil.example.com/"},                          # another host
    {"url": "https://sts.us-east-1.amazonaws.com.evil.example.com/"},
    {"url": "https://sts.us-east-1.amazonaws.com:8443/"},
    {"url": "https://sts.us-east-1.amazonaws.com/?Action=AssumeRole"},
    {"body": "Action=AssumeRole&Version=2011-06-15"},
    {"audience": "https://other-service.example.com"},              # presigned for another service
    {"at": time.time() - 3600},                                    # stale
    {"scope_service": "s3"},
    {"region": "eu-west-1", "url": STS_URL},                       # scope region differs from the endpoint
    {"extra": {"X-Cc-Audience": ""}},
])
def test_requests_outside_the_allow_list_never_reach_aws(s, kw):
    _map(s)
    r = _aws(s, **kw)
    assert r.status_code == 401 and r.json()["error"] == "invalid_client"
    assert s.sts.calls == []
    assert _db(s, "SELECT count(*) FROM cc_workspace_tokens WHERE kind = 'sp_access'")[0][0] == 0


def test_no_mapping_iam_user_and_aws_refusal(s):
    r = _aws(s)  # no mapping at all
    assert r.status_code == 401
    _map(s)
    s.sts.arn = "arn:aws:iam::123456789012:user/alice"
    assert _aws(s).status_code == 401  # an IAM user is not a workload role
    s.sts.arn = "arn:aws:sts::999999999999:assumed-role/agent-role/s"
    assert _aws(s).status_code == 401  # another account's role of the same name
    s.sts.arn = "arn:aws:sts::123456789012:assumed-role/agent-role/s"
    s.sts.status = 403  # AWS says the signature is wrong
    assert _aws(s).status_code == 401
    assert _db(s, "SELECT count(*) FROM cc_workspace_tokens WHERE kind = 'sp_access'")[0][0] == 0


def test_sts_outage_is_a_503_not_an_authentication_failure(s):
    _map(s)
    s.sts.fail = TimeoutError("sts down")
    r = _aws(s)
    assert r.status_code == 503 and r.json()["error"] == "temporarily_unavailable"


def test_malformed_form_fields(s):
    _map(s)
    for fields in ({}, {"iam_request_url": "!!!", "iam_request_body": "x", "iam_request_headers": "y"},
                   {**presigned(), "iam_request_headers": base64.b64encode(b"[1]").decode()}):
        r = s.c.post(TOKEN, data={"grant_type": AWS, **fields})
        assert r.status_code == 400 and r.json()["error"] == "invalid_request"
    r = s.c.post(TOKEN, data={"grant_type": AWS, **presigned(), "iam_http_request_method": "GET"})
    assert r.status_code == 401
    assert s.sts.calls == []


def test_workspace_must_be_the_mapped_one_and_a_disabled_principal_gets_nothing(s):
    _map(s)
    r = s.c.post(TOKEN, data={"grant_type": AWS, **presigned(), "workspace": "ws_other"})
    assert r.status_code == 400 and r.json()["error"] == "unauthorized_client"
    r = s.c.post(TOKEN, data={"grant_type": AWS, **presigned(), "workspace": "ws_default"})
    _ok_token(r)
    ids_ = _db(s, "SELECT principal_id FROM cc_principals WHERE principal_id = %s", (s.sp["principal_id"],))
    _db(s, "UPDATE cc_principals SET status = 'disabled' WHERE principal_id = %s", (s.sp["principal_id"],))
    assert ids_ and _aws(s).status_code == 401


def test_failures_are_limited_per_address(s):
    _map(s)
    codes = [_aws(s, url="https://evil.example.com/").status_code for _ in range(25)]
    assert codes[0] == 401 and 429 in codes  # the token endpoint's own failure limiter


# ── OIDC workload tokens ────────────────────────────────────────────────────────────────────────────────────────

def test_oidc_entra_and_gcp_tokens_are_exchanged(s):
    _oidc_map(s, ISSUER, match="1234567890*")
    _oidc_map(s, GOOGLE, match="9876543210")
    for iss, sub in ((ISSUER, "1234567890123"), (GOOGLE, "9876543210")):
        tok = s.issuers[iss].token(sub=sub)
        r = s.c.post(TOKEN, data={"grant_type": OIDC, "subject_token": tok})
        _ok_token(r)
    audit = _db(s, "SELECT detail FROM cc_audit_log WHERE action = 'oauth_token_issued'")
    assert len(audit) == 2 and all("grant=workload_oidc" in a[0] for a in audit)
    assert tok not in repr(_db(s, "SELECT detail FROM cc_audit_log"))


def test_oidc_refusals(s):
    _oidc_map(s, ISSUER, match="1234567890*")
    iss = s.issuers[ISSUER]
    other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    for tok in (iss.token(sub="555"),                        # subject not mapped
                iss.token(aud="another-audience"),           # audience not mapped
                iss.token(exp_in=-3600),                     # expired
                iss.token(key=other_key),                    # signed by another key
                iss.token(iss="https://evil.example.com/"),  # issuer not mapped
                iss.token(kid="nope"),                       # unknown kid (one forced refetch, then refused)
                "not.a.jwt", "x.y.z"):
        r = s.c.post(TOKEN, data={"grant_type": OIDC, "subject_token": tok})
        assert r.status_code == 401 and r.json()["error"] == "invalid_client", tok[:20]
    assert s.c.post(TOKEN, data={"grant_type": OIDC}).status_code == 400
    assert _db(s, "SELECT count(*) FROM cc_workspace_tokens WHERE kind = 'sp_access'")[0][0] == 0


def test_oidc_unknown_kid_refetches_the_jwks_once(s):
    _oidc_map(s, ISSUER, match="1234567890*")
    iss = s.issuers[ISSUER]
    _ok_token(s.c.post(TOKEN, data={"grant_type": OIDC, "subject_token": iss.token()}))
    hits = iss.jwks_hits
    iss.kid = "rotated"  # the issuer rotated its key id
    _ok_token(s.c.post(TOKEN, data={"grant_type": OIDC, "subject_token": iss.token()}))
    assert iss.jwks_hits == hits + 1


# ── the mapping API ─────────────────────────────────────────────────────────────────────────────────────────────

def test_mapping_api_validates_lists_and_revokes(s):
    h = auth(s.admin.token)
    sp = s.sp["principal_id"]
    good = {"provider": "aws_iam", "match": ROLE, "principal_id": sp, "workspace_id": "ws_default"}
    for bad in ({**good, "match": "arn:aws:iam::123456789012:role/*"},          # the role is exact
                {**good, "match": "*"},
                {**good, "match": "arn:aws:iam::123456789012:user/alice"},
                {**good, "principal_id": "nobody"},
                {**good, "workspace_id": "ws_missing"},
                {**good, "provider": "azure"},
                {**good, "extra": "x"},
                {"provider": "oidc", "match": "*", "issuer": "https://x.example", "audience": "a",
                 "principal_id": sp, "workspace_id": "ws_default"},
                {"provider": "oidc", "match": "sub", "issuer": "http://x.example", "audience": "a",
                 "principal_id": sp, "workspace_id": "ws_default"},
                {"provider": "oidc", "match": "sub", "issuer": "https://x.example",
                 "principal_id": sp, "workspace_id": "ws_default"}):
        assert s.c.post(ADMIN, json=bad, headers=h).status_code == 400, bad
    m = _map(s)
    listing = s.c.get(ADMIN, headers=h).json()
    assert listing["audience"] == AUD and [x["mapping_id"] for x in listing["mappings"]] == [m["mapping_id"]]
    assert listing["mappings"][0]["revoked_at"] is None
    _ok_token(_aws(s))
    assert s.c.delete(f"{ADMIN}/{m['mapping_id']}", headers=h).status_code == 200
    assert s.c.delete(f"{ADMIN}/{m['mapping_id']}", headers=h).status_code == 404
    assert s.c.delete(f"{ADMIN}/not-an-id", headers=h).status_code == 404
    assert _aws(s).status_code == 401  # revoked
    actions = [r[0] for r in _db(s, "SELECT action FROM cc_audit_log WHERE action LIKE 'workload_mapping_%%' ORDER BY id")]
    assert actions == ["workload_mapping_create", "workload_mapping_revoke"]


def test_mapping_api_is_admin_only_and_in_both_tables(s):
    v = auth(s.viewer.token)
    assert s.c.get(ADMIN, headers=v).status_code == 403
    assert s.c.post(ADMIN, json={}, headers=v).status_code == 403
    assert s.c.delete(f"{ADMIN}/wm_{'0' * 16}", headers=v).status_code == 403
    assert s.c.get(ADMIN).status_code == 401
    for k in (("GET", ADMIN), ("POST", ADMIN), ("DELETE", ADMIN + "/{mapping_id}")):
        assert ROUTE_PERMISSIONS[k] == "users" and ROUTE_SCOPES[k] == ACCOUNT


def test_the_token_endpoint_still_serves_client_credentials(s):
    r = s.c.post(TOKEN, data={"grant_type": "client_credentials", "client_id": s.sp["client_id"],
                              "client_secret": s.sp["client_secret"], "workspace": "ws_default"})
    _ok_token(r)
    assert s.c.post(TOKEN, data={"grant_type": "urn:cc:params:oauth:grant-type:other"}).status_code == 400
