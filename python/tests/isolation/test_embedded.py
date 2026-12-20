"""The embedded SDK's isolation cases (Task 11), imported into this package's run: the same tests, not a copy. The
routes they exercise (`/api/runtime/*`) are the ones checks_rows.py attributes to this file."""
from __future__ import annotations

from test_isolation_suite_embedded_pg import *  # noqa: F401,F403 - the tests and the `two` fixture
from test_isolation_suite_embedded_pg import two  # noqa: F401
