"""Importing demo/cc_proxy.py (the old launcher path that tests and scripts still put on sys.path) must never start a
proxy: before this was fixed an import ran the proxy's main(), bound :8760 (the user's live proxy port) and hung.

The import runs in a child interpreter with socket bind/listen and thread start replaced by functions that fail
loudly, and with a short timeout, so a regression fails here instead of hanging or colliding with a live proxy."""
import subprocess
import sys
import textwrap
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]

_CHILD = textwrap.dedent(
    """
    import socket, sys, threading
    def _refuse(*a, **k):
        raise RuntimeError("importing demo/cc_proxy.py opened a socket or started a thread")
    socket.socket.bind = _refuse
    socket.socket.listen = _refuse
    threading.Thread.start = _refuse
    sys.path.insert(0, sys.argv[1])
    import cc_proxy
    assert hasattr(cc_proxy, "main"), "the import should give the real proxy module"
    assert cc_proxy.__file__.replace("\\\\", "/").endswith("proxy/cc_proxy.py"), cc_proxy.__file__
    print("IMPORT-OK")
    """
)


def test_importing_the_demo_launcher_starts_nothing(tmp_path):
    env = {k: v for k, v in __import__("os").environ.items() if k != "CC_METRICS_DSN"}
    env["HOME"] = env["USERPROFILE"] = str(tmp_path)  # nothing written to the real ~/.context-compiler
    env["PYTHONPATH"] = str(_REPO / "python")
    proc = subprocess.run(
        [sys.executable, "-c", _CHILD, str(_REPO / "demo")],
        capture_output=True, text=True, timeout=120, env=env, cwd=str(tmp_path),
    )
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-4000:]
    assert "IMPORT-OK" in proc.stdout
