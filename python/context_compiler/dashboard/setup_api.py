"""Admin Setup API (ten-minute setup, Task 5.1). Registered by dashboard/server.py with one call.

The CLI and the Setup page call the SAME registry: every write here goes through the instance-settings change function
(`PUT /api/settings/instance/{name}`: Rust validation, env lock, audit first), and a file of settings is an export of what
the registry holds, never the source. Rust owns the choices (mode, preset, adopter modes); this module only joins them.

- `GET /api/setup/mode`, `PUT /api/setup/mode` `{mode}`: the deployment mode (`CC_DEPLOYMENT_MODE`); 422 outside the Rust choices.
- `GET /api/setup/preset`, `POST /api/setup/preset` `{preset, apply?}`: the preset choices and a plan (the registry diff);
  `apply: true` writes the changed settings through the same change function.
- `GET /api/setup/adopters[?mode=]`: the Rust adopter registry with, where the dashboard runs on the user's machine, the
  detected / applied / verified state. A browser cannot write `~/.claude`, so each row carries the exact `aq adopt` command.
- `GET /api/setup/export`: the registry's non-secret settings as `NAME=value` lines (what `aq` exports to a file).

Every route is admin (`config`) and install scope. No response carries a secret: settings marked secret are left out of the
export, adopter facts are never returned, and no value comes from an environment variable other than a registry setting.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

ROUTES = (
    ("GET", "/api/setup/mode"), ("PUT", "/api/setup/mode"),
    ("GET", "/api/setup/preset"), ("POST", "/api/setup/preset"),
    ("GET", "/api/setup/adopters"), ("GET", "/api/setup/export"),
)
MODE_SETTING = "CC_DEPLOYMENT_MODE"
MAX_BODY = 2_000


def host_options() -> Any:
    """Where the dashboard looks for the user's files when it runs on the user's machine (the project is the process's
    working directory, or `CC_PROJECT_DIR`)."""
    from context_compiler import adopters
    return adopters.Options.default(project_dir=Path(os.environ.get("CC_PROJECT_DIR") or os.getcwd()))


def _err(status: int, error: str, **extra: Any) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": error, **extra})


def adopter_command(adopter: dict, mode: Optional[str], verb: str = "apply") -> Optional[str]:
    """The exact `aq adopt` line for this adopter in `mode` (None when the adopter does not support that mode)."""
    if mode not in adopter["modes"]:
        return None
    return f"aq adopt {verb} {adopter['id']} --mode {mode}" + (" --yes" if verb == "apply" else "")


def adopter_rows(mode: Optional[str], current_mode: str, opts: Optional[Any]) -> list:
    """One row per Rust adopter. `opts` None = the dashboard is not on the user's machine: state is not reported."""
    from context_compiler import adopters
    facts = adopters.gather_facts(opts) if opts is not None else None
    applied = adopters.read_state(opts.project_dir) if opts is not None else {}
    rows = []
    for a in adopters.registry()["adopters"]:
        m = mode if mode else (current_mode if current_mode in a["modes"] else (a["modes"][0] if a["modes"] else None))
        installed = verified = None
        is_applied: Optional[bool] = None
        if opts is not None:
            is_applied = a["id"] in applied
            try:
                installed = bool(adopters.detect(a["id"], opts, facts=facts)["installed"])
                if is_applied:
                    verified = adopters.verify(a["id"], opts, facts=facts).get("status")
            except adopters.AdopterError:
                pass  # queued adopters refuse: the row stays unknown
        rows.append({"id": a["id"], "label": a["label"], "kind": a["kind"], "mechanism": a["mechanism"], "modes": a["modes"],
                     "status": a["status"], "mode": m, "installed": installed, "applied": is_applied, "verified": verified,
                     "command": adopter_command(a, m) if a["status"] != "queued" else None,
                     "diff_command": adopter_command(a, m, "plan") if a["status"] != "queued" else None})
    return rows


def export_lines(items: list) -> list:
    return [f"{i['name']}={i['value']}" for i in items if not i.get("secret") and i.get("value") not in (None, "")]


def register_routes(app: Any, change: Callable[..., Awaitable[Any]], view: Callable[[], dict]) -> None:
    """`change(request, name, value, clear)` is the instance-settings change function; `view()` its current view."""

    def _item(name: str) -> dict:
        return next(i for i in view()["items"] if i["name"] == name)

    def _mode_view() -> dict:
        i = _item(MODE_SETTING)
        return {"mode": i["value"], "choices": i["options"], "default": i["default"], "source": i["source"], "locked": i["locked"],
                "applies": i["applies"], "pending_restart": i["pending_restart"], "updated_by": i["updated_by"]}

    async def _json(request: Request) -> Any:
        raw = await request.body()
        if len(raw) > MAX_BODY:
            return None
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            return None
        return body if isinstance(body, dict) else None

    @app.get("/api/setup/mode")
    async def get_mode():
        return await run_in_threadpool(_mode_view)

    @app.put("/api/setup/mode")
    async def put_mode(request: Request):
        body = await _json(request)
        if body is None or "mode" not in body:
            return _err(400, 'send {"mode": "proxy|embedded|hybrid"}')
        res = await change(request, MODE_SETTING, body["mode"], False)
        if isinstance(res, JSONResponse):
            return res  # 422 (outside the Rust choices), 409 (env lock), 503: the registry's own answer
        return await run_in_threadpool(_mode_view)

    def _presets() -> tuple:
        from context_compiler import quickstart
        return quickstart.preset_choices(), quickstart.default_preset()

    def _plan(preset_id: str) -> dict:
        """The Rust preset table's own row for `preset_id` (deployment mode, enforce/egress/audit flags, the diff against this
        install's effective values and the loopback refusal): the same plan `aq up --preset` prints."""
        from context_compiler import _core, instance_settings
        canonical = _core.onboarding_preset(preset_id)["id"]  # an alias resolves to its preset
        rows = instance_settings.presets_view(view()["items"], os.environ)["presets"]
        return next(p for p in rows if p["id"] == canonical)

    @app.get("/api/setup/preset")
    async def get_preset():
        from context_compiler import instance_settings
        choices, default = _presets()
        rows = await run_in_threadpool(lambda: instance_settings.presets_view(view()["items"], os.environ)["presets"])
        return {"choices": choices, "default": default, "presets": rows}

    @app.post("/api/setup/preset")
    async def post_preset(request: Request):
        body = await _json(request)
        if body is None or "preset" not in body or ("apply" in body and not isinstance(body["apply"], bool)):
            return _err(400, 'send {"preset": "<id>", "apply": true|false}')
        choices, _ = _presets()
        if not isinstance(body["preset"], str) or body["preset"] not in choices:
            return _err(422, "unknown preset", reason="not_a_choice", choices=choices)
        plan = await run_in_threadpool(_plan, body["preset"])
        items = {i["name"]: i for i in (await run_in_threadpool(view))["items"]}
        changes = [{**c, "changed": True, "registry": c["name"] in items, "locked": bool(items.get(c["name"], {}).get("locked"))}
                   for c in plan["changes"]]
        info = {k: v for k, v in plan.items() if k not in ("id", "changes", "refusal")}
        if body.get("apply"):
            if plan["refusal"]:
                return _err(422, plan["refusal"], reason="refused", preset=plan["id"])
            for ch in changes:
                if ch["registry"]:  # installation-level settings (governance, egress) are the install's environment: shown, not written
                    res = await change(request, ch["name"], ch["to"], False)
                    if isinstance(res, JSONResponse):
                        return res
        return {"preset": plan["id"], "applied": bool(body.get("apply")), "changes": changes, "refusal": plan["refusal"], "info": info}

    @app.get("/api/setup/adopters")
    async def get_adopters(request: Request):
        from context_compiler import adopters
        mode = request.query_params.get("mode") or None
        if mode is not None and mode not in adopters.modes():
            return _err(422, "unknown mode", reason="not_a_choice", choices=list(adopters.modes()))
        shared = getattr(request.app.state, "install_mode", "") == "shared"

        def build() -> dict:
            rows = adopter_rows(mode, _mode_view()["mode"], None if shared else host_options())
            return {"modes": list(adopters.modes()), "adopters": rows, "host_state": "not_reported" if shared else "this_machine"}
        return await run_in_threadpool(build)

    @app.get("/api/setup/export")
    async def get_export():
        def build() -> dict:
            lines = export_lines(view()["items"])
            return {"lines": lines, "text": "\n".join(lines) + "\n"}
        return await run_in_threadpool(build)
