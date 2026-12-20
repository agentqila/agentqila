"""A minimal out-of-process extension (contract 1), standard library only.

Run:   MY_EXT_SECRET=choose-a-long-random-secret python server.py
Test:  MY_EXT_SECRET=choose-a-long-random-secret cc ext test .      (the conformance suite)

The contract in one paragraph: AgentQila POSTs JSON to /v1/event with headers X-CC-Timestamp, X-CC-Call-Id and
X-CC-Signature = "v1=" + hex(HMAC-SHA256(secret, f"{timestamp}.{call_id}.{body}")). You MUST reject a bad or missing
signature and a timestamp more than 5 minutes off (HTTP 401), reject a body that is not JSON (400) and a contract other
than 1 (400). Answer {"ok": true} (or {"ok": false, "retry": true, "error": "..."}). The body holds metadata only.
"""
import hashlib
import hmac
import json
import os
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

SECRET = os.environ.get("MY_EXT_SECRET", "")
TOLERANCE_S = 300


def signature_ok(headers, body: str) -> bool:
    ts, call_id, sig = headers.get("X-CC-Timestamp", ""), headers.get("X-CC-Call-Id", ""), headers.get("X-CC-Signature", "")
    if not (SECRET and ts and call_id and sig):
        return False
    try:
        if abs(time.time() - int(ts)) > TOLERANCE_S:
            return False
    except ValueError:
        return False
    want = "v1=" + hmac.new(SECRET.encode(), f"{ts}.{call_id}.{body}".encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, sig)


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, obj: dict) -> None:
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> str:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(min(n, 1_000_000)).decode("utf-8", "replace")

    def do_GET(self):
        if not signature_ok(self.headers, ""):
            return self._send(401, {"ok": False, "error": "bad signature"})
        if self.path == "/v1/health":
            return self._send(200, {"ok": True, "contract": 1})
        self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        body = self._body()
        if not signature_ok(self.headers, body):
            return self._send(401, {"ok": False, "error": "bad signature"})
        try:
            event = json.loads(body)
        except ValueError:
            return self._send(400, {"ok": False, "error": "not JSON"})
        if not isinstance(event, dict) or event.get("contract") != 1:
            return self._send(400, {"ok": False, "error": "unsupported contract"})
        if self.path != "/v1/event":
            return self._send(404, {"ok": False, "error": "not found"})
        # Do your work here: forward event["data"] to your own system. Keep it fast (the default timeout is 2 s).
        print("event", event.get("call_id"), event.get("group"), flush=True)
        self._send(200, {"ok": True})

    def log_message(self, *args):  # no access log: it would carry request metadata
        pass


if __name__ == "__main__":
    if not SECRET:
        raise SystemExit("set MY_EXT_SECRET (the shared signing secret) before starting")
    HTTPServer(("127.0.0.1", 8799), Handler).serve_forever()
