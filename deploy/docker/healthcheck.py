"""Container health check (stdlib only; the slim images have no curl): `healthcheck.py dashboard|proxy`.

dashboard: GET /api/ready on 127.0.0.1:$CC_DASHBOARD_PORT (8741), sent with a Host header the dashboard accepts (the
first entry of CC_DASHBOARD_ALLOWED_HOSTS, else 127.0.0.1): off loopback the dashboard refuses any other Host.
proxy: GET /__cc_ready on 127.0.0.1:$CC_PROXY_PORT (8760).
Exit 0 when the answer is 200, 1 otherwise (the body is not printed)."""
import os
import sys
import urllib.request


def main(kind: str) -> int:
    if kind == "dashboard":
        host = (os.environ.get("CC_DASHBOARD_ALLOWED_HOSTS", "").split(",")[0].strip()) or "127.0.0.1"
        url = f"http://127.0.0.1:{os.environ.get('CC_DASHBOARD_PORT', '8741')}/api/ready"
    elif kind == "proxy":
        host = None
        url = f"http://127.0.0.1:{os.environ.get('CC_PROXY_PORT', '8760')}/__cc_ready"
    else:
        return 2
    req = urllib.request.Request(url, headers={"Host": host} if host else {})
    try:
        with urllib.request.urlopen(req, timeout=4) as r:
            return 0 if r.status == 200 else 1
    except Exception:
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else ""))
