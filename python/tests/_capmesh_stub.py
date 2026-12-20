"""A stub CapMesh REST server on 127.0.0.1 (ephemeral port) for the CapMesh integration tests: the routes the sync
reads (`/v1/snapshot`, `/v1/changes`, `.../versions/{v}`, `.../health`), with the same reply shapes as capmesh-serve
(names in the change feed are `{org, namespace, name}` objects). `fail` makes every route answer 503; `seen_auth` keeps
the Authorization headers it received."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

D = "sha256:" + "1" * 64
D2 = "sha256:" + "2" * 64


class Stub:
    def __init__(self, token: str = "cmk_test_secret"):
        self.token = token
        self.generation = 0
        self.versions: dict = {}  # (full, version) -> {digest, state, kind, protocol}
        self.changes: list = []
        self.fail = False
        self.seen_auth: list = []
        self.lock = threading.Lock()
        self.gate = None  # an Event: snapshot replies wait for it (set `entered` when one arrives)
        self.entered = threading.Event()
        self.snapshots = 0
        stub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body):
                raw = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                stub.seen_auth.append(self.headers.get("Authorization", ""))
                if stub.fail:
                    return self._send(503, {"error": "store_unavailable"})
                if self.headers.get("Authorization") != "Bearer " + stub.token:
                    return self._send(401, {"error": "unauthenticated"})
                u = urlsplit(self.path)
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                parts = [unquote(p) for p in u.path.split("/") if p]
                if u.path == "/v1/snapshot":
                    with stub.lock:  # the body is fixed now; a `gate` then holds the reply (a slow CapMesh)
                        rows = [{"key": f"{n}:{v}", "name": n, "version": v, "digest": x["digest"], "state": x["state"]}
                                for (n, v), x in sorted(stub.versions.items())]
                        body = {"generation": stub.generation, "versions": rows}
                    stub.snapshots += 1
                    if stub.gate is not None:
                        stub.entered.set()
                        stub.gate.wait(60)
                    return self._send(200, body)
                with stub.lock:
                    if u.path == "/v1/changes":
                        since = int(q.get("since", "0"))
                        if since > stub.generation:
                            return self._send(200, {"generation": stub.generation, "resync": True, "changes": []})
                        out = [c for c in stub.changes if c["generation"] > since]
                        return self._send(200, {"generation": stub.generation, "next": stub.generation, "changes": out})
                    if len(parts) >= 7 and parts[:2] == ["v1", "capabilities"] and parts[5] == "versions":
                        full, version = "/".join(parts[2:5]), parts[6]
                        x = stub.versions.get((full, version))
                        if x is None:
                            return self._send(404, {"error": "not_found"})
                        if len(parts) == 8 and parts[7] == "health":
                            return self._send(200, {"capability": full, "version": version, "state": x["state"],
                                                    "evidence": [{"evaluator_id": "manifest_lint", "score": 0.8,
                                                                  "outcome": "pass", "finished_at": 1794821818}]})
                        org, ns, name = parts[2:5]
                        return self._send(200, {"record": {"state": x["state"], "digest": x["digest"]}, "manifest": {
                            "metadata": {"kind": x["kind"], "namespace": ns, "name": name, "version": version},
                            "interface": {"protocol": x["protocol"]}}})
                return self._send(404, {"error": "not_found"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def publish(self, full: str, version: str, kind: str, protocol: str, state: str = "active", digest: str = None):
        import hashlib
        digest = digest or "sha256:" + hashlib.sha256(f"{full}:{version}".encode()).hexdigest()  # content-unique
        with self.lock:
            self.generation += 1
            self.versions[(full, version)] = {"digest": digest, "state": state, "kind": kind, "protocol": protocol}
            org, ns, name = full.split("/")
            self.changes.append({"generation": self.generation, "kind": "published", "version": version, "digest": digest,
                                 "name": {"org": org, "namespace": ns, "name": name}, "to_state": state})

    def set_state(self, full: str, version: str, state: str):
        with self.lock:
            self.generation += 1
            x = self.versions[(full, version)]
            prev, x["state"] = x["state"], state
            org, ns, name = full.split("/")
            self.changes.append({"generation": self.generation, "kind": "status_changed", "version": version,
                                 "digest": x["digest"], "name": {"org": org, "namespace": ns, "name": name},
                                 "from_state": prev, "to_state": state})

    def close(self):
        self.server.shutdown()
        self.server.server_close()
