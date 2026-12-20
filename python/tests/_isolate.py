"""Throwaway dashboard state for the tests and for anything that imports the test helpers (_dash, _scratch_pg,
proxy_session): the users file, the token secret and the handoff and attachment keys never land in the real
~/.context-compiler. conftest.py forces every path into the throwaway directory; a helper imported by a script run
outside python/tests (which skips conftest.py) moves only the paths that are unset or point into the real directory."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Optional

#: Environment variable -> file name in the throwaway directory.
STATE_FILES = {
    "CC_DASHBOARD_USERS_PATH": "dashboard-users.json",
    "CC_DASHBOARD_SECRET_PATH": "dashboard-secret.key",
    "CC_HANDOFF_KEY_PATH": "handoff.key",
    "CC_ATTACH_KEY_PATH": "attach.key",
    "CC_CLIENTS_MANAGED_FILE": "clients.json",  # the managed client profiles file (client_profiles.managed_path)
    "CC_UPSTREAMS_MANAGED_FILE": "upstreams.json",  # the managed upstreams table (upstream_routes.managed_path)
}
_STATE: Optional[str] = None


def real_state_dir() -> Path:
    """The real per-user state directory (dashboard.security.state_dir), resolved."""
    return (Path.home() / ".context-compiler").resolve()


def in_real_state(path) -> bool:
    return Path(path).expanduser().resolve().is_relative_to(real_state_dir())


def ensure_throwaway(force: bool = False) -> str:
    """Point the state paths at one throwaway directory (made once per process) and return it: every path when
    `force`, else only those unset or inside the real ~/.context-compiler."""
    global _STATE
    if _STATE is None:
        _STATE = tempfile.mkdtemp(prefix="cc-dash-test-")
    for env, name in STATE_FILES.items():
        current = os.environ.get(env, "").strip()
        if force or not current or in_real_state(current):
            os.environ[env] = os.path.join(_STATE, name)
    return _STATE
