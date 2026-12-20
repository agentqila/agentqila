"""A tiny local OpenID Connect provider for tests (C3 R3): discovery, JWKS, an authorization endpoint that redirects
straight back with `code` and `state` (remembering `nonce`, the S256 challenge and the redirect URI), and a token
endpoint that checks the client secret, the redirect URI and the PKCE `code_verifier` before returning an RS256 ID
token. Runs on a thread at http://127.0.0.1:<free port>; nothing leaves the machine.

Test knobs (attributes): `claims` (merged into every ID token: `sub`, `oid`, `email`, `name`, ...), `aud`
(override), `nonce` (override), `tamper` (flip the payload after signing), `rotate_key()` (a new signing key and
kid; the JWKS then lists only it), and the counters `jwks_hits` / `token_hits`; `last_id_token` is the last token
issued (for asserting it never shows up anywhere)."""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional
from urllib.parse import parse_qs, urlencode, urlsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _int_b64(n: int) -> str:
    return _b64(n.to_bytes((n.bit_length() + 7) // 8, "big"))


class MockOIDC:
    def __init__(self, client_id: str = "cc-dashboard", client_secret: str = "s3cret-value-for-tests"):
        self.client_id, self.client_secret = client_id, client_secret
        self.claims: dict = {"sub": "sub-ada", "oid": "oid-ada-0001", "email": "ada" + "@" + "example.org",
                             "name": "Ada Lovelace", "preferred_username": "ada"}
        self.aud: Optional[Any] = None
        self.nonce: Optional[str] = None
        self.tamper = False
        self.jwks_hits = self.token_hits = 0
        self.last_id_token: Optional[str] = None
        self._codes: dict = {}
        self._lock = threading.Lock()
        self.rotate_key()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.issuer = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    # ── lifecycle ──
    def __enter__(self) -> "MockOIDC":
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._server.shutdown()
        self._server.server_close()

    def rotate_key(self) -> None:
        self._key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.kid = "k-" + secrets.token_hex(4)

    # ── documents ──
    def discovery(self) -> dict:
        return {"issuer": self.issuer, "authorization_endpoint": self.issuer + "/authorize",
                "token_endpoint": self.issuer + "/token", "jwks_uri": self.issuer + "/jwks",
                "response_types_supported": ["code"], "id_token_signing_alg_values_supported": ["RS256"],
                "code_challenge_methods_supported": ["S256"]}

    def jwks(self) -> dict:
        pub = self._key.public_key().public_numbers()
        return {"keys": [{"kty": "RSA", "kid": self.kid, "use": "sig", "alg": "RS256",
                          "n": _int_b64(pub.n), "e": _int_b64(pub.e)}]}

    def id_token(self, nonce: str) -> str:
        now = int(time.time())
        claims = {"iss": self.issuer, "aud": self.client_id if self.aud is None else self.aud, "iat": now,
                  "exp": now + 3600, "nonce": nonce if self.nonce is None else self.nonce, **self.claims}
        header = _b64(json.dumps({"alg": "RS256", "typ": "JWT", "kid": self.kid}).encode())
        payload = _b64(json.dumps(claims).encode())
        sig = self._key.sign(f"{header}.{payload}".encode(), padding.PKCS1v15(), hashes.SHA256())
        if self.tamper:
            payload = _b64(json.dumps({**claims, "oid": "oid-mallory"}).encode())
        return f"{header}.{payload}.{_b64(sig)}"

    # ── HTTP ──
    def _handler(self) -> type:
        mock = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:  # quiet
                pass

            def _json(self, status: int, body: dict) -> None:
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                url = urlsplit(self.path)
                q = {k: v[0] for k, v in parse_qs(url.query).items()}
                if url.path == "/.well-known/openid-configuration":
                    return self._json(200, mock.discovery())
                if url.path == "/jwks":
                    with mock._lock:
                        mock.jwks_hits += 1
                    return self._json(200, mock.jwks())
                if url.path == "/authorize":
                    if (q.get("response_type") != "code" or q.get("client_id") != mock.client_id
                            or q.get("code_challenge_method") != "S256" or not q.get("code_challenge")
                            or not q.get("redirect_uri") or not q.get("state") or not q.get("nonce")):
                        return self._json(400, {"error": "invalid_request"})
                    code = secrets.token_urlsafe(16)
                    with mock._lock:
                        mock._codes[code] = {"nonce": q["nonce"], "challenge": q["code_challenge"],
                                             "redirect_uri": q["redirect_uri"]}
                    self.send_response(302)
                    self.send_header("Location", q["redirect_uri"] + "?" + urlencode({"code": code,
                                                                                      "state": q["state"]}))
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return None
                return self._json(404, {"error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                if urlsplit(self.path).path != "/token":
                    return self._json(404, {"error": "not_found"})
                n = int(self.headers.get("Content-Length") or 0)
                form = {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode()).items()}
                with mock._lock:
                    mock.token_hits += 1
                    grant = mock._codes.pop(form.get("code", ""), None)
                if form.get("grant_type") != "authorization_code" or grant is None:
                    return self._json(400, {"error": "invalid_grant"})
                if form.get("client_id") != mock.client_id or form.get("client_secret") != mock.client_secret:
                    return self._json(401, {"error": "invalid_client"})
                if form.get("redirect_uri") != grant["redirect_uri"]:
                    return self._json(400, {"error": "invalid_grant"})
                verifier = form.get("code_verifier", "")
                if _b64(hashlib.sha256(verifier.encode()).digest()) != grant["challenge"]:
                    return self._json(400, {"error": "invalid_grant"})
                token = mock.id_token(grant["nonce"])
                mock.last_id_token = token
                return self._json(200, {"access_token": "at-" + secrets.token_hex(8), "token_type": "Bearer",
                                        "expires_in": 3600, "id_token": token})

        return Handler
