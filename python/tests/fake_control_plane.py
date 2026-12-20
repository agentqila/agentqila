"""A pure in-process fake of the control plane's runtime routes (`/api/runtime/*`, `/oauth/token`), answering as
`runtime_api.py` does, for the embedded runtime's unit tests. Bundles and leases are signed with the real Rust core
(identity contract 4), from the golden world's bundle (crates/cc-embed/tests/runtime/world.json), so the runtime
verifies them exactly as it verifies the real ones. Every request is counted per route.

    cp = FakeControlPlane()
    tok = cp.token("fin")                         # a ccwt_ token for principal fin in ws_fin
    rt = Runtime(cp.url, tok, "ws_fin", transport=cp, background=False)"""
from __future__ import annotations

import copy
import gzip
import json
import time
import urllib.parse
import uuid
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Optional

from context_compiler import catalog, embedded_core as ec

ROOT = Path(__file__).resolve().parents[2]
WORLD = ROOT / "crates" / "cc-embed" / "tests" / "runtime" / "world.json"
SEED = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8="
ISS = "inst_test"


def world_bundle() -> dict:
    return json.loads(WORLD.read_text(encoding="utf-8"))["bundle"]


class FakeControlPlane:
    """`__call__(method, url, headers, body) -> (status, headers, body)`: the `embedded_control.Transport` shape."""

    url = "https://cc.example.test"

    def __init__(self, now: Optional[Callable[[], float]] = None, ttl_s: int = 120):
        self.now = now or time.time
        self.ttl_s = ttl_s
        key = ec.runtime_keygen(SEED)
        self.kid, self.public = key["kid"], key["public_b64"]
        self.auth_epoch, self.policy_version = 1, 1
        self.bundle_epoch: Optional[tuple] = None  # served instead of the current epoch (a lagging replica)
        self.tokens: dict = {}          # token -> {id, principal, workspace, kind}
        self.revoked: set = set()
        self.placement = "proxy_or_embedded"
        self.budget: Optional[dict] = None   # {limit_micros, warn_pct, enforce}
        self.spent_micros = 0
        self.leases: dict = {}
        self.lease_ttl_s = 60
        self.records: list = []
        self.batches: list = []
        self.idempotency: set = set()
        self.settled: list = []
        self.hosts: dict = {}
        self.calls: Counter = Counter()
        self.log: list = []
        self.down = False
        self.mode = "shared"
        self.sp = {}  # client_id -> (secret, principal, workspace)
        self.sp_life = 900
        self.compression_level = 0
        self.bundle_body: dict = {}  # merged into the signed bundle's body (proxy_urls, guard, workspace_name, ...)
        # fault and tamper hooks (test_embedded_faults.py)
        self.broken: dict = {}  # path -> an HTTP status to answer, "down" (connection error) or ("slow", seconds)
        self.bundle_fields: dict = {}  # merged into the signed bundle's top level (iss, aud, iat, ...)
        self.sign_seed: Optional[str] = None  # sign bundles and leases with another key (an unknown kid)
        self.tamper: Optional[Callable[[str], str]] = None  # applied to the signed bundle token
        self.lease_tamper: Optional[Callable[[str], str]] = None  # applied to the signed lease token
        self.published: Optional[list] = None  # the keys /api/runtime/keys publishes (default: the signing key)
        self.served: list = []  # every signed bundle token served
        self.served_leases: list = []  # every signed lease token served

    # -- set-up --

    def token(self, principal: str = "fin", workspace: str = "ws_fin") -> str:
        t = catalog.token_mint()
        self.tokens[t["token"]] = {"id": t["token_id"], "principal": principal, "workspace": workspace}
        return t["token"]

    def token_id(self, token: str) -> str:
        return self.tokens[token]["id"]

    @property
    def keys(self) -> list:
        if self.published is not None:
            return [dict(k) for k in self.published]
        return [{"kid": self.kid, "public": self.public}]

    @staticmethod
    def key_of(seed: str) -> dict:
        k = ec.runtime_keygen(seed)
        return {"kid": k["kid"], "public": k["public_b64"]}

    def requests(self, *paths: str) -> int:
        return sum(n for p, n in self.calls.items() if not paths or p in paths)

    # -- transport --

    def __call__(self, method: str, url: str, headers: dict, body: Optional[bytes]) -> tuple:
        u = urllib.parse.urlsplit(url)
        path = u.path
        self.calls[path] += 1
        h = {str(k).lower(): v for k, v in headers.items()}
        self.log.append((method, path, h))
        if self.down:
            raise ConnectionError("down")
        fault = self.broken.get(path)
        if fault == "down":
            raise ConnectionError("down")
        if isinstance(fault, tuple) and fault[0] == "slow":
            time.sleep(fault[1])
        elif isinstance(fault, int):
            return self._answer(fault, {"error": "upstream_error"} if fault >= 500 else {"error": "refused"},
                                {"location": "https://elsewhere.test/"} if 300 <= fault < 400 else None)
        if self.mode != "shared":
            return self._answer(404, {"error": "runtime_shared_only"})
        if path == "/oauth/token":
            return self._oauth(body)
        if path == "/api/runtime/keys":
            return self._answer(200, {"iss": ISS, "keys": self.keys})
        caller = self._caller(h)
        if isinstance(caller, tuple):
            return caller
        q = urllib.parse.parse_qs(u.query)
        if "workspace" in q and q["workspace"][0] != caller["workspace"]:
            return self._answer(403, {"error": "workspace_not_permitted"})
        if path == "/api/runtime/policy":
            return self._policy(caller)
        if path == "/api/runtime/epoch":
            return self._answer(200, {"auth_epoch": self.auth_epoch, "policy_version": self.policy_version,
                                      "now": int(self.now())})
        if path == "/api/runtime/lease":
            return self._lease(caller, h, json.loads(body or b"null"))
        if path == "/api/runtime/records":
            return self._records(caller, h, body)
        return self._answer(404, {"error": "not_found"})

    @staticmethod
    def _answer(status: int, body: dict, headers: Optional[dict] = None) -> tuple:
        return status, dict(headers or {}), json.dumps(body).encode()

    def _caller(self, h: dict) -> Any:
        tok = h.get("x-cc-token")
        ent = self.tokens.get(tok)
        if ent is None or tok in self.revoked:
            return self._answer(401, {"error": "invalid_credential"})
        caller = {"principal": ent["principal"], "workspace": ent["workspace"], "aud": [ent["id"]],
                  "chain": [ent["principal"]], "person": None}
        ut = h.get("x-cc-user-token")
        if ut is not None:
            p = self.tokens.get(ut)
            if p is None or ut in self.revoked:
                return self._answer(401, {"error": "invalid_credential"})
            caller.update(workspace=p["workspace"], aud=[ent["id"], p["id"]], chain=[p["principal"], ent["principal"]],
                          person=p["principal"])
        return caller

    def _policy(self, caller: dict) -> tuple:
        if self.placement != "proxy_or_embedded":
            return self._answer(403, {"error": "embedded_not_permitted"})
        now = int(self.now())
        b = copy.deepcopy(world_bundle())
        epoch = self.bundle_epoch or (self.auth_epoch, self.policy_version)
        b.update(iss=ISS, aud=caller["aud"], sub=caller["chain"][0], chain=caller["chain"],
                 workspace=caller["workspace"], credential_id=caller["aud"][0], iat=now, ttl_s=self.ttl_s,
                 auth_epoch=epoch[0], policy_version=epoch[1])
        b["body"]["compression_level"] = self.compression_level
        b["body"].update(copy.deepcopy(self.bundle_body))
        if self.budget is not None:
            b["body"]["budget"] = {"has_budget": True, "enforce": self.budget["enforce"],
                                   "warn_pct": self.budget["warn_pct"]}
        b.update(copy.deepcopy(self.bundle_fields))
        out = ec.runtime_sign(kind="bundle", **self._signer(), payload=b)
        assert out["ok"], out
        token = self.tamper(out["token"]) if self.tamper else out["token"]
        self.served.append(token)
        return self._answer(200, {"bundle": token, "now": now})

    def _signer(self) -> dict:
        if self.sign_seed is None:
            return {"seed": SEED, "kid": self.kid}
        return {"seed": self.sign_seed, "kid": ec.runtime_keygen(self.sign_seed)["kid"]}

    def _host(self, h: dict, caller: dict) -> Optional[tuple]:
        hid = h.get("x-cc-host")
        if not hid or not h.get("x-cc-sdk", "").startswith("python/"):
            return self._answer(400, {"error": "host_required"})
        bound = self.hosts.setdefault(hid, (caller["workspace"], caller["principal"]))
        if bound != (caller["workspace"], caller["chain"][-1]) and bound != (caller["workspace"], caller["principal"]):
            return self._answer(409, {"error": "host_conflict"})
        return None

    def _lease(self, caller: dict, h: dict, body: dict) -> tuple:
        bad = self._host(h, caller)
        if bad:
            return bad
        now = int(self.now())
        if body.get("op") == "settle":
            self.settled.append(body["lease_id"])
            return self._answer(200, {"lease_id": body["lease_id"], "state": "settled", "now": now})
        if self.placement != "proxy_or_embedded":
            return self._answer(403, {"error": "embedded_not_permitted"})
        if self.budget is None:
            return self._answer(200, {"lease": None, "reason": "no_budget", "now": now})
        period = time.strftime("%Y-%m", time.gmtime(now))
        reserved = sum(v["micros"] for v in self.leases.values() if v["state"] == "active")
        out = ec.handle("lease_size", workspace=caller["workspace"], period=period, spent_micros=self.spent_micros,
                        reserved_micros=reserved, **self.budget)
        assert out["ok"], out
        lease_id = "lse_" + uuid.uuid4().hex[:20]
        self.leases[lease_id] = {**out["lease"], "state": "active", "host": h.get("x-cc-host")}
        payload = {**out["lease"], "lease_id": lease_id, "iat": now, "ttl_s": self.lease_ttl_s, "iss": ISS,
                   "aud": caller["aud"]}
        signed = ec.runtime_sign(kind="lease", **self._signer(), payload=payload)
        assert signed["ok"], signed
        token = self.lease_tamper(signed["token"]) if self.lease_tamper else signed["token"]
        self.served_leases.append(token)
        return self._answer(200, {"lease": token, "reason": out["reason"], "now": now})

    def _records(self, caller: dict, h: dict, body: Optional[bytes]) -> tuple:
        bad = self._host(h, caller)
        if bad:
            return bad
        key = h.get("idempotency-key")
        if not key:
            return self._answer(400, {"error": "idempotency_key_required"})
        if key in self.idempotency:
            return self._answer(200, {"accepted": 0, "refused": 0, "refusals": [], "replayed": True})
        raw = gzip.decompress(body) if h.get("content-encoding") == "gzip" else body
        batch = json.loads(raw)
        facts = {"org": "org_default", "workspace": caller["workspace"], "principal": caller["chain"][-1],
                 "chain": [caller["chain"][-1]]}
        if caller["person"]:
            facts["user_chain"] = caller["chain"]
        out = ec.handle("ingest_check", batch=batch, facts=facts)
        assert out["ok"], out
        self.idempotency.add(key)
        self.batches.append({"key": key, "host": h.get("x-cc-host"), "user": h.get("x-cc-user-token") is not None,
                             "records": batch})
        self.records.extend(out.get("accepted") or ())
        refusals = [{"index": r["index"], "code": r["code"]} for r in out.get("refused") or ()]
        return self._answer(200, {"accepted": len(out.get("accepted") or ()), "refused": len(refusals),
                                  "refusals": refusals})

    def _oauth(self, body: Optional[bytes]) -> tuple:
        form = {k: v[0] for k, v in urllib.parse.parse_qs((body or b"").decode()).items()}
        ent = self.sp.get(form.get("client_id"))
        if form.get("grant_type") != "client_credentials" or ent is None or ent[0] != form.get("client_secret") \
                or ent[2] != form.get("workspace"):
            return self._answer(401, {"error": "invalid_client"})
        tok = self.token(ent[1], ent[2])
        return self._answer(200, {"access_token": tok, "token_type": "Bearer", "expires_in": self.sp_life})
