"""`GET /api/admin/flow`: how the Admin console's pages connect (the guide on the Admin home).

Rust owns the table (`cc-policy::admin_flow`): the recommended setup order, and for each page what it depends on and what it
feeds. This module only serves it. Static, content-free, the same for everyone who can read; the dashboard shows only the
rows the viewer's own sidebar has. Permission `read`, scope class global."""
from __future__ import annotations

import json
from typing import Any

from context_compiler import _core

ROUTES = (("GET", "/api/admin/flow"),)


def guide() -> dict:
    """The guide from the Rust core."""
    return json.loads(_core.admin_flow_json())


def register_routes(app: Any) -> None:
    @app.get("/api/admin/flow")
    async def get_admin_flow():
        """The setup order and the per-page depends-on / feeds lines (Rust table)."""
        return guide()
