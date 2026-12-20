"""A loopback OAuth token endpoint for the OBO exchange tests: answers Entra on-behalf-of (`jwt-bearer` grant with
`requested_token_use=on_behalf_of`) and RFC 8693 token exchange, each in its own answer shape. Nothing leaves the
machine.

Knobs: `audience` (the `aud` of issued tokens; default derived from the request's scope / audience), `expires_in`,
`client_secret` (a wrong one answers 401 invalid_client), `fail(kind, value)` with kind one of `down` (the connection
is closed without an answer), `slow` (seconds to sleep before answering), `redirect` (302 to another URL), `oversized`
(a 200 answer past 64 KiB), `wrong_audience` (tokens for another audience), `deny` (400 invalid_grant), `deny_client`
(400 invalid_grant for the client-credentials grant only: the gateway's own probe identity). `issued_cc` holds the
tokens handed out for the client-credentials grant (also in `issued`).
`requests` holds every parsed form; `issued` every access token handed out."""
from __future__ import annotations

import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional
from urllib.parse import parse_qs

JWT_BEARER = "urn:ietf:params:oauth:grant-type:jwt-bearer"
CLIENT_CREDENTIALS = "client_credentials"
TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
ACCESS_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unsigned_jwt(claims: dict) -> str:
    """A JWT-shaped token (the gateway checks its `aud`, never its signature: the upstream does that)."""
    return f"{_b64(json.dumps({'alg': 'none'}).encode())}.{_b64(json.dumps(claims).encode())}.sig"


class _Quiet(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:  # a dropped connection is expected
        pass


class FakeTokenEndpoint:
    def __init__(self, *, client_secret: str = "gw-client-secret-1", expires_in: int = 3600):
        self.client_secret, self.expires_in = client_secret, expires_in
        self.audience: Optional[str] = None
        self.requests: list = []
        self.issued: list = []
        self.issued_cc: list = []
        self._fails: dict = {}
        self._lock = threading.Lock()
        self._n = 0
        self._server = _Quiet(("127.0.0.1", 0), self._handler())
        self._thread = threading.Thread(target=self._server.serve_forever, name="fake-token", daemon=True)

    def __enter__(self) -> "FakeTokenEndpoint":
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._server.shutdown()
        self._server.server_close()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}/oauth2/token"

    def fail(self, kind: Optional[str] = None, value: Any = True) -> None:
        with self._lock:
            if kind is None:
                self._fails.clear()
            else:
                self._fails[kind] = value

    def _answer(self, form: dict) -> tuple:
        with self._lock:
            fails = dict(self._fails)
            self.requests.append(form)
            self._n += 1
            n = self._n
        if fails.get("slow"):
            time.sleep(float(fails["slow"]))
        if fails.get("redirect"):
            return 302, {"error": "moved"}, {"Location": "http://127.0.0.1:9/elsewhere"}
        if fails.get("deny") or (fails.get("deny_client") and form.get("grant_type") == CLIENT_CREDENTIALS):
            return 400, {"error": "invalid_grant"}, {}
        if form.get("client_secret") != self.client_secret:
            return 401, {"error": "invalid_client"}, {}
        grant = form.get("grant_type")
        if grant == JWT_BEARER:
            if form.get("requested_token_use") != "on_behalf_of" or not form.get("assertion"):
                return 400, {"error": "invalid_request"}, {}
            wanted = form.get("scope", "")
            aud = wanted[:-len("/.default")] if wanted.endswith("/.default") else wanted
        elif grant == CLIENT_CREDENTIALS:
            if form.get("assertion") or form.get("subject_token"):
                return 400, {"error": "invalid_request"}, {}
            wanted = form.get("scope") or form.get("audience") or ""
            aud = wanted[:-len("/.default")] if wanted.endswith("/.default") else wanted
        elif grant == TOKEN_EXCHANGE:
            if not form.get("subject_token") or form.get("subject_token_type") != ACCESS_TOKEN_TYPE:
                return 400, {"error": "invalid_request"}, {}
            aud = form.get("audience", "")
        else:
            return 400, {"error": "unsupported_grant_type"}, {}
        if self.audience is not None:
            aud = self.audience
        if fails.get("wrong_audience"):
            aud = "api://somebody-else"
        subject = form.get("assertion") or form.get("subject_token") or ""
        token = unsigned_jwt({"aud": aud, "n": n, "sub_hint": subject[-6:]})
        with self._lock:
            self.issued.append(token)
            if grant == CLIENT_CREDENTIALS:
                self.issued_cc.append(token)
        body: dict = {"access_token": token, "token_type": "Bearer"}
        if self.expires_in is not None:  # `expires_in = None` answers without the field
            body["expires_in"] = self.expires_in
        if grant == TOKEN_EXCHANGE:
            body["issued_token_type"] = ACCESS_TOKEN_TYPE
        else:
            body["ext_expires_in"] = self.expires_in
        if fails.get("oversized"):
            body["padding"] = "x" * (70 * 1024)
        return 200, body, {}

    def _handler(self) -> type:
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                pass

            def do_POST(self) -> None:  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n).decode("utf-8")
                form = {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}
                form["_content_type"] = self.headers.get("Content-Type")
                form["_path"] = self.path
                with owner._lock:
                    down = owner._fails.get("down")
                if down:
                    with owner._lock:
                        owner.requests.append(form)
                    self.close_connection = True
                    try:
                        self.connection.shutdown(2)
                    except OSError:
                        pass
                    return
                status, body, headers = owner._answer(form)
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

        return Handler
