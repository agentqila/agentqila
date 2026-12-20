"""`cc doctor` wiring checks: is this project/machine actually connected to its AgentQila dashboard and proxy?

This module only GATHERS FACTS (environment, one GET per URL, a control-plane round trip through the embedded
runtime, two client config files). What the facts mean, which checks apply per mode, what a dependency skip is and
the fix sentence are decided in Rust (`application_config` action `autowire_doctor`). Facts are True, False or None
(None = could not be measured / not installed -> the core reports `skip`).

No secret is ever printed: only check ids, statuses and the core's fix sentences reach the output.
Nothing is sent that is not a real, harmless request: GETs, an application-config read, and one agent heartbeat
(`Runtime.connect()`: presence only, no prompts, no runs, no usage). No model call is made.

`proxy_token_valid` is measured with one GET to the proxy's loopback route `/__cc_whoami` carrying the workspace token that
Claude Code's settings (or the project's `.env`) hold: the proxy's own resolver answers, nothing is forwarded and no model
is called (the token is sent only to the proxy URL on record). Facts left None on purpose: anything a missing
prerequisite makes unmeasurable, and a proxy that does not check tokens (local mode).
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

MODES = ("embedded", "proxy", "hybrid")
EXIT = {"ok": 0, "warn": 1, "fail": 2}
HTTP_TIMEOUT_S = 3.0
_RUNTIME_IDS = ("credential_valid", "application_bound", "bundle_fetched", "event_accepted")


def _urllib_http(url: str, timeout: float = HTTP_TIMEOUT_S) -> int:
    """GET `url`; the HTTP status (an error status is an answer), or an OSError when nothing answered."""
    req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - the operator's own URLs
            return int(r.status)
    except urllib.error.HTTPError as e:
        return int(e.code)
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise OSError(type(e).__name__) from None


def _urllib_token_probe(url: str, token: str, timeout: float = HTTP_TIMEOUT_S) -> tuple:
    """GET `url` with the workspace token; (status, parsed JSON or {}); an OSError when nothing answered."""
    req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json", "X-CC-Token": token})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - the operator's own proxy URL
            status, raw = int(r.status), r.read(65536)
    except urllib.error.HTTPError as e:
        status, raw = int(e.code), e.read(65536)
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise OSError(type(e).__name__) from None
    try:
        body = json.loads(raw.decode("utf-8")) if raw else {}
    except ValueError:
        body = {}
    return status, body if isinstance(body, dict) else {}


def proxy_token_of(settings: Path, env: dict) -> str:
    """The workspace token on record: Claude Code's `X-CC-Token` header, else the project's CC_PROXY_TOKEN. Never printed."""
    try:
        data = json.loads(settings.read_text(encoding="utf-8-sig"))
        headers = str(((data.get("env") or {}) if isinstance(data, dict) else {}).get("ANTHROPIC_CUSTOM_HEADERS") or "")
    except (OSError, ValueError, AttributeError):
        headers = ""
    for ln in headers.splitlines():
        name, sep, value = ln.partition(":")
        if sep and name.strip().lower() == "x-cc-token" and value.strip():
            return value.strip()
    return str(env.get("CC_PROXY_TOKEN") or "").strip()


def proxy_token_fact(probe: Callable, proxy_url: str, token: str) -> Optional[bool]:
    """True: the proxy accepts the token. False: it refuses it. None: no token on record, a proxy that does not check
    tokens, or nothing usable answered."""
    if not token:
        return None
    try:
        status, body = probe(proxy_url + "/__cc_whoami", token)
    except Exception:  # noqa: BLE001 - a probe never raises
        return None
    if status == 200 and body.get("valid") is True:
        return True
    if status in (401, 403) and body.get("valid") is False:
        return False
    return None


def _answers(http: Callable, url: str, accept: tuple) -> Optional[bool]:
    """True when `url` answers with one of `accept`; False when nothing (usable) answered."""
    try:
        return int(http(url)) in accept
    except Exception:  # noqa: BLE001 - a probe never raises
        return False


def _default_runtime(env: dict) -> Any:
    from context_compiler.embedded import Runtime
    return Runtime.from_env(env)


def _default_bundle_probe(rt: Any) -> bool:
    """Fetch and verify the policy bundle without opening a call or recording anything: `_bundle` is the one place the
    runtime fetches, verifies the signature and installs it (private, but `begin()` would also lease and queue usage)."""
    from context_compiler import embedded
    rt._bundle(embedded._Acting())
    return True


# ---------------------------------------------------------------- the facts

def read_config(project_dir: Path) -> dict:
    try:
        data = json.loads((project_dir / ".cc" / "init.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def merged_env(project_dir: Path, environ: dict) -> dict:
    """CC_* of the nearest .env, overridden by the real environment (same precedence as autowire)."""
    from context_compiler import autowire
    path = autowire.find_env_file(project_dir, environ)
    out = dict(autowire.read_env_file(path)) if path else {}
    out.update({k: v for k, v in environ.items() if k.startswith("CC_") and v not in (None, "")})
    return out


def has_env(env: dict) -> bool:
    url = str(env.get("CC_URL") or "").strip()
    cred = bool(str(env.get("CC_TOKEN") or "").strip()
                or (env.get("CC_CLIENT_ID") and env.get("CC_CLIENT_SECRET") and env.get("CC_WORKSPACE")))
    return bool(url and cred)


def claude_code_fact(settings: Path, proxy_url: str) -> Optional[bool]:
    try:
        data = json.loads(settings.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return False
    env = data.get("env") if isinstance(data, dict) else None
    if not isinstance(env, dict):
        return False
    base = str(env.get("ANTHROPIC_BASE_URL") or "").rstrip("/")
    headers = str(env.get("ANTHROPIC_CUSTOM_HEADERS") or "")
    has_token = any(ln.split(":", 1)[0].strip().lower() == "x-cc-token" and ln.partition(":")[2].strip()
                    for ln in headers.splitlines() if ":" in ln)
    return base == proxy_url.rstrip("/") and has_token


def codex_fact(config: Path, proxy_url: str) -> Optional[bool]:
    """Codex routes through the proxy: its selected custom provider points at `<proxy>/v1` and carries the X-CC-Token
    header (the top-level openai_base_url alone uses a WebSocket the proxy refuses and sends no token). None = no config."""
    from context_compiler import wiring
    if not config.is_file():
        return None
    base, tok = wiring.codex_proxy(config)
    return base.rstrip("/") == proxy_url.rstrip("/") + "/v1" and bool(tok)


def runtime_facts(env: dict, runtime_factory: Callable, bundle_probe: Callable) -> dict:
    """credential_valid, application_bound, bundle_fetched, event_accepted through one embedded Runtime (closed after)."""
    from context_compiler import embedded_control as ctl
    facts: dict = {k: None for k in _RUNTIME_IDS}
    try:
        rt = runtime_factory(env)
    except Exception:  # noqa: BLE001
        return facts
    if rt is None:
        facts["credential_valid"] = False
        return facts
    try:
        try:
            rt.application_config()
            facts["credential_valid"] = facts["application_bound"] = True
        except ctl.ControlError as exc:
            if exc.status in (401, 403):
                facts["credential_valid"] = False
                return facts
            if exc.status == 404:
                facts["credential_valid"], facts["application_bound"] = True, False
            else:
                return facts  # the dashboard answered but not usefully: not measurable
        try:
            facts["bundle_fetched"] = bool(bundle_probe(rt))
        except Exception:  # noqa: BLE001
            facts["bundle_fetched"] = False
        if facts["application_bound"]:  # a heartbeat needs an application to attribute presence to
            try:
                rt.connect()
                facts["event_accepted"] = True
            except Exception:  # noqa: BLE001
                facts["event_accepted"] = False
    finally:
        try:
            rt.close()
        except Exception:  # noqa: BLE001
            pass
    return facts


def gather(mode: str, *, project_dir: Path, environ: dict, http: Callable, runtime_factory: Callable,
           bundle_probe: Callable, claude_settings: Path, codex_config: Path, config: Optional[dict] = None,
           token_probe: Optional[Callable] = None) -> dict:
    """{check id: True | False | None} for the checks `mode` needs (the rest stay None)."""
    cfg = config if config is not None else read_config(project_dir)
    env = merged_env(project_dir, environ)
    proxy_url = str(cfg.get("proxy_url") or env.get("CC_PROXY_URL") or "http://127.0.0.1:8760").rstrip("/")
    dashboard = str(env.get("CC_URL") or cfg.get("dashboard") or "").strip().rstrip("/")
    ids = ("env_present", "dashboard_reachable", *_RUNTIME_IDS, "proxy_reachable", "claude_code_configured",
           "codex_configured", "proxy_token_valid")
    facts: dict = {k: None for k in ids}
    if mode in ("embedded", "hybrid"):
        facts["env_present"] = has_env(env)
    if mode in ("embedded", "hybrid", "proxy") and dashboard:
        facts["dashboard_reachable"] = (_answers(http, dashboard + "/api/health", (200, 401))
                                        or _answers(http, dashboard + "/healthz", (200, 401)))
    if mode in ("embedded", "hybrid") and facts["env_present"] and facts["dashboard_reachable"]:
        facts.update(runtime_facts(env, runtime_factory, bundle_probe))
    if mode in ("proxy", "hybrid"):
        facts["proxy_reachable"] = _answers(http, proxy_url + "/__cc_status", (200,))
        facts["claude_code_configured"] = claude_code_fact(claude_settings, proxy_url)
        facts["codex_configured"] = codex_fact(codex_config, proxy_url)
        probe = token_probe if token_probe is not None else (_urllib_token_probe if http is _urllib_http else None)
        if facts["proxy_reachable"] and probe is not None:
            facts["proxy_token_valid"] = proxy_token_fact(probe, proxy_url, proxy_token_of(claude_settings, env))
    return facts


def evaluate(mode: str, facts: dict) -> dict:
    from context_compiler import embedded_core
    out = embedded_core.handle("application_config", action="autowire_doctor", input={"mode": mode, "facts": facts})
    if not isinstance(out, dict) or not isinstance(out.get("rows"), list) or out.get("verdict") not in EXIT:
        raise RuntimeError("the core did not answer the wiring doctor")
    return out


def render_table(mode: str, result: dict) -> str:
    rows = result["rows"]
    width = max([len(r["id"]) for r in rows] + [2])
    lines = [f"wiring checks (mode: {mode})", ""]
    for r in rows:
        line = f"{r['status'].upper():<5} {r['id']:<{width}}"
        if r.get("fix"):
            line += "  " + r["fix"]
        lines.append(line)
    lines += ["", f"verdict: {result['verdict']}"]
    return "\n".join(lines)


def _with_adopters(result: dict, project: Path, home: Path, args: Any, cfg: dict, environ: dict) -> dict:
    """Add a row per adopter `aq adopt apply` recorded in this project (verdicts: the core's `adopter_doctor`). Nothing
    changes for a project with none, and a registry that cannot answer never hides the checks above."""
    try:
        from context_compiler import adopters
        if not adopters.read_state(project):
            return result
        o = adopters.Options.default(
            project_dir=project, home=home, dashboard=str(cfg.get("dashboard") or environ.get("CC_URL") or adopters.wiring.DEFAULT_DASHBOARD),
            proxy_url=str(cfg.get("proxy_url") or environ.get("CC_PROXY_URL") or adopters.wiring.DEFAULT_PROXY))
        o.claude_settings = Path(_opt(args, "claude_settings") or o.claude_settings)
        o.codex_config = Path(_opt(args, "codex_config") or o.codex_config)
        o.vscode_models = Path(_opt(args, "vscode_models")) if _opt(args, "vscode_models") else o.vscode_models
        return adopters.merge_doctor(o, result)
    except Exception:  # noqa: BLE001 - the extra rows are a bonus; the base verdict stands
        return result


def _only_adopted_clients(facts: dict, project: Path) -> dict:
    """A project wired only by `aq adopt` (no `.cc/init.json`) is checked for Claude Code / Codex only when it adopted
    them: a LangChain project must not fail because an installed Claude Code is not pointed at the proxy."""
    if read_config(project):
        return facts
    try:
        from context_compiler import adopters
        state = adopters.read_state(project)
    except Exception:  # noqa: BLE001
        return facts
    if not state:
        return facts
    out = dict(facts)
    for fact, adopter in (("claude_code_configured", "claude-code"), ("codex_configured", "codex")):
        if adopter not in state:
            out[fact] = None
    return out


def _with_stack_urls(cfg: dict, up_home: Optional[str], environ: dict, real: bool) -> dict:
    """A project with no `.cc/init.json` (wired only by `aq adopt`) is checked against the stack `aq up` started (the same
    discovery `aq adopt` uses), not the default ports. The project's init record and CC_URL / CC_PROXY_URL still win.
    Discovery runs for an explicit `up_home`, or in a real run (`environ` not injected)."""
    if not (up_home or real):
        return cfg
    try:
        from context_compiler import local_stack
        st = local_stack.discover(Path(up_home) if up_home else None) or {}
    except Exception:  # noqa: BLE001 - no stack recorded: the defaults stand
        return cfg
    out = dict(cfg)
    if st.get("proxy") and not out.get("proxy_url") and not environ.get("CC_PROXY_URL"):
        out["proxy_url"] = st["proxy"]
    if st.get("dashboard") and not out.get("dashboard") and not environ.get("CC_URL"):
        out["dashboard"] = st["dashboard"]
    return out


def _opt(args: Any, name: str, default: Any = None) -> Any:
    if isinstance(args, dict):
        return args.get(name, default)
    return getattr(args, name, default)


def run(args: Any = None, *, environ: Optional[dict] = None, http: Optional[Callable] = None,
        runtime_factory: Optional[Callable] = None, bundle_probe: Optional[Callable] = None,
        out: Callable = print, token_probe: Optional[Callable] = None) -> int:
    """`cc doctor --wiring`. `args` (namespace or dict): project_dir, mode, json, claude_settings, codex_config.
    Exit code: 0 ok, 1 warn, 2 fail."""
    real = environ is None
    environ = dict(os.environ if environ is None else environ)
    project = Path(_opt(args, "project_dir") or os.getcwd())
    home = Path.home()
    cfg = _with_stack_urls(read_config(project), _opt(args, "up_home"), environ, real)
    mode = _opt(args, "mode") or cfg.get("mode") or "embedded"
    if mode not in MODES:
        out(f"cc doctor: mode must be one of {', '.join(MODES)}")
        return 2
    facts = gather(mode, project_dir=project, environ=environ, http=http or _urllib_http,
                   runtime_factory=runtime_factory or _default_runtime,
                   bundle_probe=bundle_probe or _default_bundle_probe,
                   claude_settings=Path(_opt(args, "claude_settings") or home / ".claude" / "settings.json"),
                   codex_config=Path(_opt(args, "codex_config") or home / ".codex" / "config.toml"), config=cfg,
                   token_probe=token_probe)
    facts = _only_adopted_clients(facts, project)
    result = evaluate(mode, facts)
    result = _with_adopters(result, project, home, args, cfg, environ)
    if _opt(args, "json"):
        out(json.dumps({"mode": mode, "verdict": result["verdict"], "rows": result["rows"]}, indent=2))
    else:
        out(render_table(mode, result))
    return EXIT[result["verdict"]]
