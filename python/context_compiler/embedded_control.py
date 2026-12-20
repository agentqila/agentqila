"""The embedded runtime's I/O with the control plane (`/api/runtime/*`, `/oauth/token`). Nothing is decided here: the
answers are carried to `context_compiler.embedded`, which hands them to the Rust core (`embedded_core`).

- URL rule: `https://` only; `http://` only to a loopback host and only with `CC_RUNTIME_ALLOW_LOOPBACK_HTTP=1`.
  Redirects are never followed (a 3xx is an error). Timeouts: connect 5 s, read 10 s.
- Credentials (EM5), in order: the `credential=` argument; `CC_TOKEN` (a `ccwt_` user or service principal token);
  `CC_CLIENT_ID` + `CC_CLIENT_SECRET` + `CC_WORKSPACE` (client credentials at `/oauth/token`; the 15-minute token is
  refreshed at 2/3 of its life); the `agentqila login` files (the `X-CC-Token` Claude Code's settings carry,
  and `runtime.url` / `runtime.iss` / `runtime.key_pins` in cc.config.json). A token is never logged, parsed beyond
  `token_parse` (its id), written to disk or put into an error message.
- Every request is one `Transport` call `(method, url, headers, body) -> (status, headers, body)`; tests inject an
  in-process fake (`python/tests/fake_control_plane.py`)."""
from __future__ import annotations

import http.client
import ipaddress
import json
import logging
import os
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT_S = 5.0
READ_TIMEOUT_S = 10.0
MAX_ANSWER_BYTES = 4 * 1024 * 1024
TOKEN_HEADER = "X-CC-Token"
USER_TOKEN_HEADER = "X-CC-User-Token"
HOST_HEADER, SDK_HEADER, BUILD_HEADER, BUNDLE_HEADER = "X-CC-Host", "X-CC-SDK", "X-CC-Core-Build", "X-CC-Bundle-Version"
IDEMPOTENCY_HEADER = "Idempotency-Key"
LOOPBACK_ENV = "CC_RUNTIME_ALLOW_LOOPBACK_HTTP"
#: A service principal token is refreshed at this share of its life.
SP_REFRESH_SHARE = 2 / 3
DEFAULT_SETTINGS = Path("~/.claude/settings.json")
DEFAULT_CONFIG = Path("~/.cc.config.json")

Transport = Callable[[str, str, dict, Optional[bytes]], tuple]


class ControlError(Exception):
    """A control-plane request that did not succeed. `code` is the server's fixed `error` code (never echoed input),
    or `unreachable` / `redirect_refused` / `invalid_answer` / `http_<status>`; `status` is 0 when no answer came."""

    def __init__(self, code: str, status: int = 0, retry_after: Optional[float] = None):
        super().__init__(code)
        self.code, self.status, self.retry_after = code, status, retry_after

    @property
    def refused(self) -> bool:
        """The server refused the credential or the request (a definite no, not an outage): 4xx except 408 / 429."""
        return 400 <= self.status < 500 and self.status not in (408, 429)


def _loopback(host: Optional[str]) -> bool:
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_url(url: Any, environ: Optional[dict] = None) -> str:
    """The control plane's base URL without a trailing slash, or ValueError (`runtime_url_invalid`): `https://` with a
    host, or `http://` to a loopback host when `CC_RUNTIME_ALLOW_LOOPBACK_HTTP=1`. No user info, query or fragment."""
    env = os.environ if environ is None else environ
    if not isinstance(url, str):
        raise ValueError("runtime_url_invalid")
    u = urllib.parse.urlsplit(url.strip())
    if not u.hostname or u.username or u.password or u.query or u.fragment:
        raise ValueError("runtime_url_invalid")
    if u.scheme == "https":
        pass
    elif u.scheme == "http" and _loopback(u.hostname) and str(env.get(LOOPBACK_ENV, "")).strip() == "1":
        pass
    else:
        raise ValueError("runtime_url_invalid")
    return urllib.parse.urlunsplit((u.scheme, u.netloc, u.path.rstrip("/"), "", ""))


class HttpTransport:
    """The default transport: `http.client`, one connection per request, connect 5 s then read 10 s, no redirects
    followed, answers capped at 4 MiB."""

    def __init__(self, connect_timeout: float = CONNECT_TIMEOUT_S, read_timeout: float = READ_TIMEOUT_S):
        self.connect_timeout, self.read_timeout = connect_timeout, read_timeout

    def __call__(self, method: str, url: str, headers: dict, body: Optional[bytes]) -> tuple:
        u = urllib.parse.urlsplit(url)
        cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
        conn = cls(u.hostname, u.port, timeout=self.connect_timeout)
        try:
            conn.connect()
            if conn.sock is not None:
                conn.sock.settimeout(self.read_timeout)
            path = u.path + (f"?{u.query}" if u.query else "")
            conn.request(method, path or "/", body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read(MAX_ANSWER_BYTES + 1)
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
        finally:
            conn.close()


def _retry_after(headers: dict) -> Optional[float]:
    raw = (headers or {}).get("retry-after")
    try:
        return max(0.0, float(raw)) if raw is not None else None
    except (TypeError, ValueError):
        return None


class ControlClient:
    """The control plane's routes. Each method answers the parsed JSON object or raises ControlError."""

    def __init__(self, base: str, transport: Optional[Transport] = None, sdk: str = "python/0", core_build: str = ""):
        self.base = base
        self.transport = transport or HttpTransport()
        self.sdk, self.core_build = sdk, core_build

    def _send(self, method: str, path: str, headers: dict, body: Optional[bytes] = None) -> dict:
        try:
            status, rh, data = self.transport(method, self.base + path, headers, body)
        except ControlError:
            raise
        except Exception as e:  # noqa: BLE001 - an outage, never a reason to forward ungoverned
            logger.warning("control plane unreachable: %s", type(e).__name__)
            raise ControlError("unreachable") from None
        rh = {str(k).lower(): v for k, v in (rh or {}).items()}
        if 300 <= status < 400:
            raise ControlError("redirect_refused", status)
        if not isinstance(data, (bytes, bytearray)) or len(data) > MAX_ANSWER_BYTES:
            raise ControlError("invalid_answer", status)
        try:
            out = json.loads(data) if data else {}
        except (ValueError, UnicodeDecodeError, RecursionError):
            out = None
        if not 200 <= status < 300:
            code = out.get("error") if isinstance(out, dict) and isinstance(out.get("error"), str) else None
            if code is None or not code.replace("_", "").isalnum() or len(code) > 64:
                code = f"http_{status}"
            raise ControlError(code, status, _retry_after(rh))
        if not isinstance(out, dict):
            raise ControlError("invalid_answer", status)
        return out

    def host_headers(self, host_id: str, bundle_version: int = 0) -> dict:
        return {HOST_HEADER: host_id, SDK_HEADER: self.sdk, BUILD_HEADER: self.core_build,
                BUNDLE_HEADER: str(int(bundle_version))}

    @staticmethod
    def _auth(token: str, user_token: Optional[str]) -> dict:
        h = {TOKEN_HEADER: token, "Accept": "application/json"}
        if user_token:
            h[USER_TOKEN_HEADER] = user_token
        return h

    def keys(self) -> dict:
        """`{iss, keys: [{kid, public}]}` (no credential)."""
        return self._send("GET", "/api/runtime/keys", {"Accept": "application/json"})

    def policy(self, token: str, user_token: Optional[str] = None, workspace: Optional[str] = None,
               host: Optional[dict] = None) -> dict:
        """`{bundle, now}`. `host`: this process's host headers for the workspace, when known (the control plane
        limits policy fetches per credential and host)."""
        q = f"?workspace={urllib.parse.quote(workspace, safe='')}" if workspace else ""
        # the capabilities this SDK supports (the control plane withholds what an SDK cannot honour)
        return self._send("GET", "/api/runtime/policy" + q, {**self._auth(token, user_token), **(host or {}),
                                                            "X-CC-SDK-Caps": "use_list"})

    def application(self, token: str, agent: Optional[str] = None) -> dict:
        q = "?agent=" + urllib.parse.quote(agent, safe="") if agent is not None else ""
        return self._send("GET", "/api/runtime/application" + q, self._auth(token, None))

    def propose_application(self, token: str, body: dict) -> dict:
        """Report the framework an unregistered credential runs (`POST /api/runtime/application/proposals`)."""
        return self._send('POST', '/api/runtime/application/proposals',
                          {**self._auth(token, None), 'Content-Type': 'application/json'}, json.dumps(body).encode())

    def propose_agent(self, token: str, body: dict) -> dict:
        """Report an agent id the application does not list (`POST /api/runtime/agent/proposals`)."""
        return self._send('POST', '/api/runtime/agent/proposals',
                          {**self._auth(token, None), 'Content-Type': 'application/json'}, json.dumps(body).encode())

    def skills(self, token: str, agent: Optional[str] = None) -> dict:
        """The skills the application's use list delivers (`GET /api/runtime/skills`)."""
        q = "?agent=" + urllib.parse.quote(agent, safe="") if agent is not None else ""
        return self._send("GET", "/api/runtime/skills" + q, self._auth(token, None))

    def evaluate_application(self, token: str, body: dict) -> dict:
        client = self
        if isinstance(self.transport, HttpTransport):
            client = ControlClient(self.base, HttpTransport(self.transport.connect_timeout, 150), self.sdk, self.core_build)
        return client._send('POST', '/api/runtime/application/evaluate',
                          {**self._auth(token, None), 'Content-Type': 'application/json'}, json.dumps(body).encode())

    def agent_heartbeat(self, token: str, body: dict) -> dict:
        client = self
        if isinstance(self.transport, HttpTransport):
            client = ControlClient(self.base, HttpTransport(2, 2), self.sdk, self.core_build)
        return client._send('POST', '/api/runtime/agents/heartbeat',
                          {**self._auth(token, None), 'Content-Type': 'application/json'}, json.dumps(body).encode())

    def epoch(self, token: str, host_id: Optional[str] = None) -> dict:
        """`{auth_epoch, policy_version, now}`. `host_id`: this process's poll id (the control plane limits epoch
        polls per credential and host)."""
        return self._send("GET", "/api/runtime/epoch", {**self._auth(token, None),
                                                       **({HOST_HEADER: host_id} if host_id else {})})

    def lease(self, token: str, user_token: Optional[str], host: dict, op: str,
              lease_id: Optional[str] = None) -> dict:
        """grant: `{lease (token | null), reason, now}`; settle: `{lease_id, state, now}`."""
        body = {"op": op} if lease_id is None else {"op": op, "lease_id": lease_id}
        h = {**self._auth(token, user_token), **host, "Content-Type": "application/json"}
        return self._send("POST", "/api/runtime/lease", h, json.dumps(body).encode())

    def records(self, token: str, user_token: Optional[str], host: dict, key: str, gz: bytes,
                sign: Optional[tuple] = None) -> dict:
        """`{accepted, refused, refusals: [{index, code}], replayed?}` for one gzip batch. `sign`: `(sequence number,
        signature)` of the batch (cc-embed signing), sent so the control plane can prove the batch is unaltered."""
        h = {**self._auth(token, user_token), **host, IDEMPOTENCY_HEADER: key, "Content-Type": "application/json",
             "Content-Encoding": "gzip"}
        if sign:
            h["X-CC-Batch-Seq"], h["X-CC-Batch-Sig"] = str(int(sign[0])), str(sign[1])
        return self._send("POST", "/api/runtime/records", h, gz)

    def evaluation(self, token: str, user_token: Optional[str], body: dict) -> dict:
        return self._send('POST', '/api/runtime/evaluations',
            {**self._auth(token, user_token), 'Content-Type': 'application/json'},
            json.dumps(body, allow_nan=False).encode())

    def client_credentials(self, client_id: str, client_secret: str, workspace: str) -> dict:
        """`{access_token, expires_in}` for a service principal (RFC 6749 client credentials)."""
        form = urllib.parse.urlencode({"grant_type": "client_credentials", "client_id": client_id,
                                       "client_secret": client_secret, "workspace": workspace}).encode()
        return self._send("POST", "/oauth/token", {"Content-Type": "application/x-www-form-urlencoded",
                                                   "Accept": "application/json"}, form)

    def workload_credentials(self, fields: dict) -> dict:
        """Exchange freshly obtained cloud identity proof; never persist that proof."""
        return self._send('POST', '/oauth/token', {'Content-Type': 'application/x-www-form-urlencoded',
                          'Accept': 'application/json'}, urllib.parse.urlencode(fields).encode())


# ---- credentials ----

def token_id(token: Any) -> Optional[str]:
    """The id of a well-formed `ccwt_` token (Rust `token_parse`), else None. Never echoes the token."""
    from context_compiler import catalog
    return catalog.token_parse(token) if isinstance(token, str) else None


class Credential:
    """A credential source. `current(client, now)` answers the token to present (refreshing it when due);
    `key` names the credential for sharing (the epoch poll) without holding a secret."""

    key: str = ""

    def current(self, client: ControlClient, now: float) -> str:  # pragma: no cover - interface
        raise NotImplementedError

    def refresh_due(self, now: float) -> bool:
        return False

    def reset_after_fork(self) -> None:
        pass

    def __repr__(self) -> str:
        return f"{type(self).__name__}(key={self.key!r})"


class TokenCredential(Credential):
    """A `ccwt_` user or service principal token given as is."""

    def __init__(self, token: str):
        tid = token_id(token)
        if tid is None:
            raise ValueError("runtime_credential_invalid")
        self._token, self.key = token, f"tok:{tid}"

    def current(self, client: ControlClient, now: float) -> str:
        return self._token


class ServicePrincipalCredential(Credential):
    """Client credentials: a 15-minute token from `/oauth/token`, refreshed at 2/3 of its life (in the runtime's
    background tick; on the call path only when it has expired). The secret stays in memory only."""

    def __init__(self, client_id: str, client_secret: str, workspace: str):
        if not all(isinstance(v, str) and v for v in (client_id, client_secret, workspace)):
            raise ValueError("runtime_credential_invalid")
        self._id, self._secret, self.workspace = client_id, client_secret, workspace
        self.key = f"sp:{client_id}:{workspace}"
        self._token: Optional[str] = None
        self._refresh_at = self._expires = 0.0
        self._lock = threading.Lock()

    def refresh_due(self, now: float) -> bool:
        return self._token is None or now >= self._refresh_at

    def reset_after_fork(self) -> None:
        self._lock = threading.Lock()

    def current(self, client: ControlClient, now: float) -> str:
        with self._lock:
            if self._token is not None and now < self._refresh_at:
                return self._token
            try:
                out = self.exchange(client)
            except ControlError:
                if self._token is not None and now < self._expires:
                    return self._token  # still valid; the next tick tries again
                raise
            tok, life = out.get("access_token"), out.get("expires_in")
            if token_id(tok) is None or isinstance(life, bool) or not isinstance(life, (int, float)) or life <= 0:
                raise ControlError("invalid_answer", 200)
            self._token, self._expires = tok, now + float(life)
            self._refresh_at = now + float(life) * SP_REFRESH_SHARE
            return tok

    def exchange(self, client: ControlClient) -> dict:
        return client.client_credentials(self._id, self._secret, self.workspace)


class WorkloadCredential(ServicePrincipalCredential):
    """Refreshable federation using a caller-supplied cloud identity provider.

    `proof` is called on each exchange and returns a fresh OIDC JWT string or, for
    aws_iam, the signed iam_request_* form fields accepted by the existing token endpoint.
    Cloud tokens/signatures stay in memory and never appear in repr or settings.
    """

    def __init__(self, workspace: str, proof: Callable[[], Any], *, provider: str = 'oidc'):
        if provider not in ('oidc', 'aws_iam') or not callable(proof):
            raise ValueError('runtime_workload_invalid')
        super().__init__('workload', 'unused', workspace)
        self._proof, self._provider = proof, provider
        # Credential-local epoch polling: do not merge unrelated workload identities.
        import uuid
        self.key = 'workload:' + uuid.uuid4().hex

    def exchange(self, client: ControlClient) -> dict:
        try:
            proof = self._proof()
        except Exception:
            raise ControlError('workload_proof_unavailable', 503) from None
        if self._provider == 'oidc':
            if not isinstance(proof, str) or not proof:
                raise ControlError('workload_proof_invalid', 400)
            fields = {'grant_type': 'urn:cc:params:oauth:grant-type:workload-oidc', 'subject_token': proof}
        else:
            allowed = {'iam_http_request_method', 'iam_request_url', 'iam_request_body', 'iam_request_headers'}
            if not isinstance(proof, dict) or set(proof) - allowed:
                raise ControlError('workload_proof_invalid', 400)
            fields = {**proof, 'grant_type': 'urn:cc:params:oauth:grant-type:aws-iam'}
        return client.workload_credentials({**fields, 'workspace': self.workspace})


def aws_workload_credential(workspace: str, audience: str, *, session: Any = None) -> WorkloadCredential:
    """Use boto3's standard credential chain to sign a fresh regional STS identity proof.

    The control plane validates the signature through STS. No AWS credential or AQ client secret is stored here.
    Requires the optional `aws` dependency. Audience must match the installation's configured workload audience.
    """
    import base64
    import boto3
    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest
    if not isinstance(audience, str) or not audience:
        raise ValueError('runtime_workload_audience_required')
    source = session or boto3.Session()
    def proof():
        credentials = source.get_credentials()
        if credentials is None:
            raise ValueError('aws_credentials_unavailable')
        region = source.region_name or 'us-east-1'
        if not all(c.isalnum() or c == '-' for c in region):
            raise ValueError('aws_region_invalid')
        url = f'https://sts.{region}.amazonaws.com'
        body = 'Action=GetCallerIdentity&Version=2011-06-15'
        request = AWSRequest(method='POST', url=url, data=body,
                             headers={'Content-Type': 'application/x-www-form-urlencoded', 'X-CC-Audience': audience})
        SigV4Auth(credentials.get_frozen_credentials(), 'sts', region).add_auth(request)
        def encoded(value):
            return base64.b64encode(value.encode()).decode()
        return {'iam_http_request_method': 'POST', 'iam_request_url': encoded(url),
                'iam_request_body': encoded(body), 'iam_request_headers': encoded(json.dumps(dict(request.headers)))}
    return WorkloadCredential(workspace, proof, provider='aws_iam')


def read_json(path: Path) -> Optional[dict]:
    try:
        text = path.read_text(encoding="utf-8")
        data = json.loads(text) if text.strip() else {}
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def login_token(settings: Optional[Path] = None) -> Optional[str]:
    """The `X-CC-Token` `agentqila login` wrote into Claude Code's settings (`env.ANTHROPIC_CUSTOM_HEADERS`)."""
    data = read_json((settings or DEFAULT_SETTINGS).expanduser())
    headers = str(((data or {}).get("env") or {}).get("ANTHROPIC_CUSTOM_HEADERS") or "")
    for line in headers.splitlines():
        name, _, value = line.partition(":")
        if name.strip().lower() == TOKEN_HEADER.lower() and token_id(value.strip()):
            return value.strip()
    return None


def runtime_config(config: Optional[Path] = None) -> dict:
    """cc.config.json's `runtime` object (`url`, `iss`, `key_pins`, `disk_cache`), or {}."""
    data = read_json((config or DEFAULT_CONFIG).expanduser()) or {}
    rt = data.get("runtime")
    return rt if isinstance(rt, dict) else {}


def credential_from_env(environ: Optional[dict] = None, settings: Optional[Path] = None) -> Optional[Credential]:
    """EM5's order after the argument: CC_TOKEN, then CC_CLIENT_ID + CC_CLIENT_SECRET + CC_WORKSPACE, then the login
    settings file. None when there is none. A malformed one raises ValueError (`runtime_credential_invalid`)."""
    env = os.environ if environ is None else environ
    tok = str(env.get("CC_TOKEN") or "").strip()
    if tok:
        return TokenCredential(tok)
    cid, secret, ws = (str(env.get(k) or "").strip() for k in ("CC_CLIENT_ID", "CC_CLIENT_SECRET", "CC_WORKSPACE"))
    if cid or secret:
        return ServicePrincipalCredential(cid, secret, ws)
    token_file = str(env.get('CC_WORKLOAD_TOKEN_FILE') or '').strip()
    if token_file:
        def proof():
            path = Path(token_file)
            if path.stat().st_size > 65536:
                raise ValueError('workload_token_too_large')
            return path.read_text(encoding='utf-8').strip()
        return WorkloadCredential(ws, proof)
    found = login_token(settings)
    return TokenCredential(found) if found else None


def as_credential(credential: Any) -> Credential:
    """A `Credential` from the argument: one already, a token string, or `{client_id, client_secret, workspace}`."""
    if isinstance(credential, Credential):
        return credential
    if isinstance(credential, str):
        return TokenCredential(credential)
    if isinstance(credential, dict):
        return ServicePrincipalCredential(credential.get("client_id"), credential.get("client_secret"),
                                          credential.get("workspace"))
    raise ValueError("runtime_credential_invalid")


def monotonic() -> float:
    return time.monotonic()
