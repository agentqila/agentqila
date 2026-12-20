"""One dashboard process of the scaling test: `server.create_app(CC_SCALE_DASH_DSN)` (shared mode, from the
environment) under uvicorn on 127.0.0.1:CC_SCALE_DASH_PORT. The proxy status probe is stubbed (no proxy is asked;
the replicas are not at the default port). Started by replicas.DashboardSet with the run's throwaway state."""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # python/


def main() -> None:
    import faulthandler
    import signal
    if hasattr(signal, "SIGUSR1"):  # a hung start dumps its threads to the log on SIGUSR1 (debugging aid)
        faulthandler.register(signal.SIGUSR1, all_threads=True)
    dsn, port = os.environ["CC_SCALE_DASH_DSN"], int(os.environ["CC_SCALE_DASH_PORT"])
    from context_compiler.dashboard import server
    server._proxy_status = lambda: {"reachable": False}
    app = server.create_app(dsn, bind_host="127.0.0.1")
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=port, proxy_headers=False, log_level="warning")


if __name__ == "__main__":
    main()
