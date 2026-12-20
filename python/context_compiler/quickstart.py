"""`aq quickstart` helpers: facts in, the Rust core's rules applied, one proof out.

Detection rules, the preset, the proof line and the failure -> doctor-check table are the core's (`cc_safety::onboarding`);
this module gathers facts (which paths exist, which key NAMES are set), sends the one verification request and reads the run
back. No secret value is printed, logged or returned: a provider key is only ever placed in the verification request's header.
"""
from __future__ import annotations

import os
import shutil
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

PROBE_MODEL = "claude-sonnet-4-5"
PROBE_TEXT = "aq quickstart: one governed request"


def _core() -> Any:
    from context_compiler import _core as core
    return core


def host_os(platform: Optional[str] = None) -> str:
    p = platform or sys.platform
    return "windows" if p.startswith("win") else "macos" if p == "darwin" else "linux"


def preset_choices() -> list:
    """The preset ids quickstart accepts (from the core)."""
    return list(_core().onboarding_preset_choices())  # ids, then aliases


def default_preset() -> str:
    return _core().onboarding_default_preset()


def mode_choices() -> list:
    """The deployment modes (`proxy`, `embedded`, `hybrid`), from the core: the CLI choices and the dashboard dropdown share them."""
    return list(_core().onboarding_modes())


def parse_mode(raw: str) -> str:
    """A mode id from the core; ValueError (with the choices) for any other."""
    return _core().onboarding_parse_mode(raw)


def propose_mode(preset_mode: str, rows: list, python_project: bool) -> str:
    """The mode to start from when none is named (the core's rule over what was detected)."""
    found = {r["client"]: bool(r["found"]) for r in rows}
    return _core().onboarding_propose_mode(preset_mode, found.get("claude_code", False), found.get("codex", False), bool(python_project))


def starts_proxy(mode: str) -> bool:
    return bool(_core().onboarding_mode_starts_proxy(mode))


def is_embedded(mode: str) -> bool:
    return bool(_core().onboarding_mode_is_embedded(mode))


def import_line() -> str:
    return _core().onboarding_embedded_import_line()


def base_url_pairs(project: Path, environ: Optional[dict] = None) -> list:
    """`[(KEY, value)]` for every `*_BASE_URL` in the project's `.env` and in the environment: the facts the core's hybrid guard
    reads. Only names ending in `_BASE_URL` leave this function (URLs, never keys)."""
    out = []
    env_file = Path(project) / ".env"
    try:
        lines = env_file.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeDecodeError):
        lines = []
    for raw in lines:
        line = raw.strip()
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if sep and not line.startswith("#") and key.endswith("_BASE_URL"):
            out.append((key, value.strip()))
    for k, v in (os.environ if environ is None else environ).items():
        if k.endswith("_BASE_URL") and v:
            out.append((k, str(v)))
    return out


def hybrid_guard(project: Path, proxy_url: str, environ: Optional[dict] = None) -> Optional[str]:
    """The refusal (with its fix line) when an SDK in this project already points at the proxy, else None."""
    return _core().onboarding_hybrid_guard(base_url_pairs(project, environ), proxy_url)


def detect(home: Path, environ: Optional[dict] = None, which: Optional[Callable] = None, os_name: Optional[str] = None) -> list:
    """The core's detection table for this machine: [{client, label, found, will_wire, reason}]. Python only checks which of
    the paths the core names exist (and which commands are on PATH) and passes key NAMES, never values."""
    core = _core()
    which = which or shutil.which  # looked up at call time: a test (or a wrapper) can replace it
    env = os.environ if environ is None else environ
    name = os_name or host_os()
    existing = []
    for row in core.onboarding_client_paths(str(home), name):
        for p in row["paths"]:
            if p.startswith("cmd:"):
                if which(p[4:]):
                    existing.append(p)
            elif Path(p).exists():
                existing.append(p)
    return core.onboarding_detect(str(home), name, sorted(k for k, v in env.items() if v), existing)


def render_detection(rows: list, installed: Optional[list] = None) -> list:
    """The detection table. `installed` = adopter ids found in this environment (adopters.found_names): a provider SDK package
    that is installed counts as found even when no key is exported, so this table and the `frameworks found` line agree."""
    out = ["Detected on this machine:"]
    sdk_pkg = any(str(n).endswith("-sdk") for n in (installed or []))
    for r in rows:
        found, reason = r["found"], r["reason"]
        if r["client"] == "sdk" and not found and sdk_pkg:
            found, reason = True, "installed here (no key exported); two environment lines are printed for you to set"
        state = "will wire" if r["will_wire"] else "found" if found else "not found"
        out.append(f"  {r['label']:<24} {state:<10} {reason if found else ''}".rstrip())
    return out


def sdk_env_lines(proxy_url: str, rows: list, installed: Optional[list] = None) -> list:
    """Plain-SDK users get two environment lines instead of file edits (the token itself is in their .cc/init output, not here)."""
    if not any(r["client"] == "sdk" and r["found"] for r in rows) and not any(str(n).endswith("-sdk") for n in (installed or [])):
        return []
    return ["For your Anthropic / OpenAI SDK, set these in the shell that runs it (no file was edited):",
            f"  ANTHROPIC_BASE_URL={proxy_url}      (OpenAI: OPENAI_BASE_URL={proxy_url}/v1)",
            "  ANTHROPIC_CUSTOM_HEADERS='X-CC-Token: <the proxy token in your dashboard under Applications>'"]


@dataclass
class Proof:
    ok: bool
    stage: str = ""
    run_id: str = ""
    run_url: str = ""
    provider_status: int = 0
    runtime: str = "proxy"  # which path the proof ran through: proxy | embedded
    application_id: str = ""
    key_sent: bool = False  # the proof request carried a real provider key (not the placeholder bearer)

    def _provider(self) -> tuple:
        """The core's words for what the provider said (proxy proofs that were governed only)."""
        if self.runtime != "proxy" or not self.ok:
            return "", None
        return _core().onboarding_provider_field(self.key_sent, int(self.provider_status or 0))

    def line(self, mode: str = "observe") -> str:
        base = _core().onboarding_governed_line_for(self.runtime, self.ok, mode, self.run_url, self.stage)
        field, _ = self._provider()
        return f"{base}  {field}" if field else base

    def lines(self, mode: str = "observe") -> list:
        _, fix = self._provider()
        return [self.line(mode)] + ([fix] if fix else [])


def failure(stage: str) -> Optional[dict]:
    return _core().onboarding_failure(stage)


def verify_governed(*, dashboard: str, proxy_url: str, token: str, api_key: str, bearer: str,
                    http: Callable, wait_s: float = 25.0, sleep: Callable = time.sleep, clock: Callable = time.monotonic) -> Proof:
    """Send ONE request through the proxy and read the run back from the dashboard. `http(method, url, body, headers, timeout)
    -> (status, json)`. Governed means: the proxy answered and a new run row exists. A provider-side refusal (a placeholder key
    when none is set) does not unset it: the request was still governed on the way."""
    st, _ = http("GET", proxy_url.rstrip("/") + "/__cc_status", None, None, 5)
    if st != 200:
        return Proof(False, "proxy_down")
    head = {"Authorization": "Bearer " + bearer}

    def runs() -> Optional[list]:
        s, body = http("GET", dashboard.rstrip("/") + "/api/runs?limit=50", None, head, 10)
        if s != 200 or not isinstance(body, dict):
            return None
        return [r.get("run_id") for r in body.get("runs", []) if isinstance(r, dict) and r.get("run_id")]

    before = runs()
    if before is None:
        return Proof(False, "dashboard_down")
    probe = {"model": PROBE_MODEL, "max_tokens": 8, "messages": [{"role": "user", "content": f"{PROBE_TEXT} {uuid.uuid4().hex[:8]}"}]}
    # With a key in this shell the proxy (started from the same shell) injects its own; the header is only the client's side of it.
    # Without one, a placeholder bearer is sent, as a subscription-login client would send its own: the proxy keeps an
    # Authorization bearer as it is, so the request is governed and forwarded; the provider answers it (a placeholder is refused
    # there, which is the provider's verdict, not a gap in governance).
    cred = {"x-api-key": api_key} if api_key else {"Authorization": "Bearer aq-quickstart-probe"}
    s, body = http("POST", proxy_url.rstrip("/") + "/v1/messages", probe,
                   {"X-CC-Token": token, **cred, "anthropic-version": "2023-06-01",
                    "User-Agent": "claude-cli/2.0 (external, cli)"}, 60)
    code = ((body or {}).get("error") or {}).get("code") if isinstance(body, dict) and isinstance(body.get("error"), dict) else None
    if code == "provider_key_missing":
        return Proof(False, "no_provider_key", provider_status=s)
    if s == 0:
        return Proof(False, "proxy_down")
    end = clock() + wait_s
    while True:
        now = runs()
        new = [r for r in (now or []) if r not in set(before)]
        if new:
            return Proof(True, "", new[0], dashboard.rstrip("/") + "/runs/" + new[0], s, key_sent=bool(api_key))
        if clock() >= end:
            return Proof(False, "request_refused" if s >= 400 and s != 401 else "run_missing", provider_status=s)
        sleep(1.0)


# ---------------------------------------------------------------------------------------------------- embedded and hybrid

def _app_runs(http: Callable, dashboard: str, workspace: str, application_id: str, head: dict) -> Optional[list]:
    s, body = http("GET", f"{dashboard.rstrip('/')}/api/w/{workspace}/applications/{application_id}/runs?limit=50", None, head, 10)
    if s != 200 or not isinstance(body, dict):
        return None
    return [r.get("run_id") for r in body.get("runs", []) if isinstance(r, dict) and r.get("run_id")]


def _embedded_runs(http: Callable, dashboard: str, head: dict) -> Optional[list]:
    s, body = http("GET", dashboard.rstrip("/") + "/api/runs?path=embedded&limit=50", None, head, 10)
    if s != 200 or not isinstance(body, dict):
        return None
    return [r.get("run_id") for r in body.get("runs", []) if isinstance(r, dict) and r.get("run_id")]


def verify_embedded(*, dashboard: str, workspace: str, application_id: str, bearer: str, probe: Callable, http: Callable,
                    wait_s: float = 25.0, sleep: Callable = time.sleep, clock: Callable = time.monotonic) -> Proof:
    """The embedded proof. `probe()` runs the application's one governed call in a CHILD process and returns its JSON answer
    (`quickstart_probe`). Governed means: the child wired itself, a NEW run appeared on the application, and the dashboard lists
    that run on the `embedded` path. No proxy is involved."""
    head = {"Authorization": "Bearer " + bearer, "X-CC-Workspace": workspace}
    before = _app_runs(http, dashboard, workspace, application_id, head)
    if before is None:
        return Proof(False, "dashboard_down", runtime="embedded", application_id=application_id)
    got = probe() or {}
    if not got.get("active"):
        return Proof(False, "embedded_not_active", runtime="embedded", application_id=application_id)
    if got.get("reason") == "no_sdk":  # nothing to govern: no call was made, so no run will appear
        return Proof(False, "embedded_no_sdk", runtime="embedded", application_id=application_id)
    end = clock() + wait_s
    seen = set(before)
    while True:
        now = _app_runs(http, dashboard, workspace, application_id, head) or []
        new = [r for r in now if r not in seen]
        if new:
            on_path = set(_embedded_runs(http, dashboard, head) or [])
            if new[0] in on_path or any(r in on_path for r in new):
                run = new[0] if new[0] in on_path else next(r for r in new if r in on_path)
                return Proof(True, "", run, dashboard.rstrip("/") + "/runs/" + run, 0, "embedded", application_id)
        if clock() >= end:
            return Proof(False, "embedded_run_missing", runtime="embedded", application_id=application_id)
        sleep(1.0)


def same_application(*, dashboard: str, workspace: str, application_id: str, bearer: str, proxy_run: str, embedded_run: str,
                     http: Callable) -> bool:
    """Both runs are attributed to the one application (the hybrid promise)."""
    head = {"Authorization": "Bearer " + bearer, "X-CC-Workspace": workspace}
    mine = set(_app_runs(http, dashboard, workspace, application_id, head) or [])
    return proxy_run in mine and embedded_run in mine


def hybrid_line(application_id: str) -> str:
    return _core().onboarding_hybrid_line(application_id)


def run_probe(project: Path, upstream: str, python: Optional[str] = None, environ: Optional[dict] = None, timeout: float = 90.0) -> dict:
    """Run `quickstart_probe` in a child process from the project directory (so it finds the project's `.env`, exactly as the
    user's application would). The child's environment carries no `CC_*` value of this shell: only the `.env` configures it."""
    import json
    import subprocess
    base = os.environ if environ is None else environ
    env = {k: v for k, v in base.items() if not k.startswith("CC_") and k not in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")}
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        p = subprocess.run([python or sys.executable, "-m", "context_compiler.quickstart_probe", "--upstream", upstream], cwd=str(project),
                           env=env, capture_output=True, text=True, timeout=timeout, encoding="utf-8", errors="replace")
    except (OSError, subprocess.TimeoutExpired):
        return {"active": False, "reason": "probe_failed"}
    for line in reversed((p.stdout or "").strip().splitlines()):
        try:
            out = json.loads(line)
        except ValueError:
            continue
        if isinstance(out, dict):
            return out
    return {"active": False, "reason": "probe_no_answer"}
