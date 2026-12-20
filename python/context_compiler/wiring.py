"""`cc init`: wire this machine / project to an AgentQila dashboard (facts and file edits only).

Detection and file I/O are here; every decision (which keys, which client edits, notes) is the Rust core's
(`application_config` action `autowire_plan`). Flow: `plan()` (no secrets, nothing written) -> `render_diff()` -> the user
approves -> `apply()` (mints credentials, backs up, writes) -> `undo()` reverses it from the manifest.

Only three files are ever edited: the Claude Code settings, the Codex config and `<project>/.env`; plus
`<project>/.cc/` (backups, manifest, init.json with no secrets). Secrets never reach stdout, stderr or logs.
"""
from __future__ import annotations

import datetime as _dt
import difflib
import hashlib
import importlib.util
import json
import os
import platform
import re
import shutil
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

MASK = "<new secret, written on approval>"
MASK_ID = "<new client id, written on approval>"
MODES = ("embedded", "proxy", "hybrid")
_INTEGRATION = {"embedded": "embedded", "proxy": "proxy", "hybrid": "both"}
DEFAULT_DASHBOARD = "http://127.0.0.1:8741"
DEFAULT_PROXY = "http://127.0.0.1:8760"
_SDK_MODULES = ("openai", "anthropic")


class WiringError(Exception):
    """A refusal with a message that is safe to print (never contains a secret)."""


class UndoRefused(WiringError):
    """`cc init --undo` would overwrite a file you changed since init wrote it."""


class DashboardError(WiringError):
    pass


class DashboardUnreachable(DashboardError):
    pass


# ---------------------------------------------------------------- dashboard client

def _urllib_transport(method: str, url: str, headers: dict, body: Optional[bytes]) -> tuple[int, Any]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:  # noqa: S310 - the operator's own dashboard URL
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        raise DashboardUnreachable(f"the dashboard did not answer ({type(e).__name__})") from None
    try:
        return status, json.loads(raw.decode("utf-8")) if raw else {}
    except ValueError:
        return status, {}


class DashboardClient:
    """The few dashboard calls `cc init` needs. `transport(method, url, headers, body_bytes) -> (status, json)` is
    injectable for tests."""

    def __init__(self, base_url: str, transport: Optional[Callable] = None, token: Optional[str] = None):
        self.base = base_url.rstrip("/")
        self._t = transport or _urllib_transport
        self._token = token

    def _call(self, method: str, path: str, body: Optional[dict] = None, workspace: Optional[str] = None) -> Any:
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if self._token:
            headers["Authorization"] = "Bearer " + self._token
        if workspace:
            headers["X-CC-Workspace"] = workspace
        data = json.dumps(body).encode("utf-8") if body is not None else None
        status, out = self._t(method, self.base + path, headers, data)
        if status >= 400:
            code = out.get("error") if isinstance(out, dict) and isinstance(out.get("error"), str) else ""
            raise DashboardError(f"the dashboard refused {method} {path.split('?')[0]} (HTTP {status}{': ' + code[:80] if code else ''})")
        return out

    def login(self, user: str, password: str) -> None:
        out = self._call("POST", "/api/auth/login", {"username": user, "password": password})
        tok = out.get("token") if isinstance(out, dict) else None
        if not isinstance(tok, str) or not tok:
            raise DashboardError("sign-in did not return a token")
        self._token = tok

    def use_token(self, bearer: str) -> None:
        self._token = bearer

    def bearer(self) -> str:
        """The sign-in token this client holds (for a follow-up call by the same command; never printed)."""
        return self._token or ""

    def workspaces(self) -> list:
        """The workspaces this sign-in can use: [{id, name}]."""
        out = self._call("GET", "/api/workspaces")
        rows = out.get("workspaces") if isinstance(out, dict) else None
        return [w for w in (rows or []) if isinstance(w, dict) and w.get("id")]

    def ensure_application(self, workspace: str, name: str, integration_mode: str, client_profile: Optional[str] = None) -> dict:
        """The application called `name` in the workspace (reused if it exists, else created as environment 'local')."""
        base = f"/api/w/{workspace}/applications"
        listed = self._call("GET", base, workspace=workspace)
        for a in (listed.get("applications") if isinstance(listed, dict) else None) or []:
            if isinstance(a, dict) and a.get("name") == name and a.get("application_id"):
                have = a.get("integration_mode") or "both"
                if have in (integration_mode, "both"):
                    return a
                # wired before as something narrower (`cc init --embedded`, now `--hybrid` or `--proxy`): widen the same
                # application instead of failing at the first proxy token or making a second application
                widened = "both" if integration_mode in ("both", "proxy", "embedded") else have
                out = self._call("PATCH", f"{base}/{a['application_id']}",
                                 {"expected_version": int(a.get("version") or 0), "integration_mode": widened}, workspace=workspace)
                return out if isinstance(out, dict) and out.get("application_id") else a
        body = {"name": name, "environment": "local", "integration_mode": integration_mode}
        if client_profile:
            body["client_profile"] = client_profile
        out = self._call("POST", base, body, workspace=workspace)
        if not isinstance(out, dict) or not out.get("application_id"):
            raise DashboardError("the dashboard did not return the new application")
        return out

    def issue_credentials(self, workspace: str, app_id: str) -> dict:
        out = self._call("POST", f"/api/w/{workspace}/applications/{app_id}/credentials", {}, workspace=workspace)
        if not isinstance(out, dict) or not out.get("client_id") or not out.get("client_secret"):
            raise DashboardError("the dashboard did not return a credential")
        return out

    def signin_link(self, next_path: str = "/") -> dict:
        """A one-time, short-lived, loopback-only link that opens the dashboard signed in as this admin (`{url, expires_in}`)."""
        out = self._call("POST", "/api/auth/signin-link", {"next": next_path})
        if not isinstance(out, dict) or not out.get("url"):
            raise DashboardError("the dashboard did not return a sign-in link")
        return out

    def mint_proxy_token(self, workspace: str, app_id: str) -> dict:
        out = self._call("POST", f"/api/w/{workspace}/applications/{app_id}/proxy-token", {}, workspace=workspace)
        if not isinstance(out, dict) or not out.get("token"):
            raise DashboardError("the dashboard did not return a proxy token")
        return out


def authenticate(client: DashboardClient, user: str = "admin", env: Optional[dict] = None, stack_password: str = "",
                 prompt: Optional[Callable] = None) -> None:
    """A ready bearer (CC_ADMIN_TOKEN), the password of the stack `cc up` started (read from its owner-only file by the
    caller, only when the dashboard is that stack's), a sign-in with CC_ADMIN_PASSWORD, or (at a terminal) a hidden prompt."""
    e = os.environ if env is None else env
    if e.get("CC_ADMIN_TOKEN"):
        client.use_token(e["CC_ADMIN_TOKEN"])
    elif stack_password:
        client.login(user, stack_password)
    elif e.get("CC_ADMIN_PASSWORD"):
        client.login(user, e["CC_ADMIN_PASSWORD"])
    elif prompt is not None:
        client.login(user, prompt())
    else:
        raise WiringError("no dashboard sign-in: start the stack with `cc up` (cc init reads its password file), or set "
                          "CC_ADMIN_PASSWORD (or CC_ADMIN_TOKEN) so cc init can create the application and credentials")


# ---------------------------------------------------------------- detection and mode

def _has_spec(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError, AttributeError):
        return False


def is_wsl(environ: Optional[dict] = None, release: Optional[str] = None) -> bool:
    """Running inside Windows Subsystem for Linux (a fact; what it means for the URLs is the core's note)."""
    e = os.environ if environ is None else environ
    if e.get("WSL_DISTRO_NAME") or e.get("WSL_INTEROP"):
        return True
    rel = (release if release is not None else platform.uname().release).lower()
    return "microsoft" in rel or "wsl" in rel


def detect(project_dir: Path, claude_settings: Path, codex_config: Path, which: Callable = shutil.which,
           has_module: Callable = _has_spec) -> dict:
    """Facts only: {claude_code, codex, python_sdks: [names], python_project}."""
    from context_compiler import adopters  # the registry (Rust) says which SDK modules and client files count
    sdks = [m for m in _SDK_MODULES if m in adopters.sdk_modules() and has_module(m)]
    try:
        from context_compiler import embedded_auto
        sdks += [n for n, v in embedded_auto.installed().items() if v["installed"]]
    except Exception:  # noqa: BLE001 - detection never fails the command
        pass
    project = project_dir.is_dir() and (
        any((project_dir / m).exists() for m in ("pyproject.toml", "requirements.txt", "setup.py", "setup.cfg", "Pipfile"))
        or any(project_dir.glob("*.py")))
    facts = {"binaries": {"claude": bool(which("claude")), "codex": bool(which("codex"))},
             "files": {"claude_settings": claude_settings.is_file(), "codex_config": codex_config.is_file()}}
    clients = {i: adopters.detect_installed(i, facts) for i in ("claude-code", "codex")}
    return {"claude_code": clients["claude-code"], "codex": clients["codex"],
            "python_sdks": sdks, "python_project": bool(project), "wsl": is_wsl()}


def choose_mode(detected: dict, flag: Optional[str] = None) -> str:
    if flag:
        if flag not in MODES:
            raise WiringError(f"mode must be one of {', '.join(MODES)}")
        return flag
    clients = bool(detected.get("claude_code") or detected.get("codex"))
    project = bool(detected.get("python_project"))
    if clients and project:
        return "hybrid"
    if clients:
        return "proxy"
    return "embedded"


# ---------------------------------------------------------------- the plan

@dataclass
class InitOptions:
    project_dir: Path
    claude_settings: Path
    codex_config: Path
    dashboard: str = DEFAULT_DASHBOARD
    proxy_url: str = DEFAULT_PROXY
    workspace: str = ""
    application: str = ""
    mode: Optional[str] = None


@dataclass
class Plan:
    opts: InitOptions
    mode: str
    detected: dict
    core: dict  # the Rust core's autowire_plan answer
    files: list = field(default_factory=list)  # paths, in edit order

    @property
    def application(self) -> str:
        return self.opts.application or self.opts.project_dir.resolve().name or "app"

    @property
    def sources(self) -> set:
        return {e["source"] for e in self.core["dotenv"] + self.core["client_edits"] if "source" in e}


def _core_plan(mode: str, o: InitOptions, detected: dict) -> dict:
    from context_compiler import embedded_core
    out = embedded_core.handle("application_config", action="autowire_plan", input={
        "mode": mode, "dashboard_url": o.dashboard, "proxy_url": o.proxy_url,
        "detected": {"claude_code": detected["claude_code"], "codex": detected["codex"],
                     "python_sdks": detected["python_sdks"], "wsl": bool(detected.get("wsl"))}})
    if not isinstance(out, dict) or not out.get("ok", True) or "dotenv" not in out:
        raise WiringError("the core refused the plan (" + str((out or {}).get("error", "unknown"))[:60] + ")")
    return out


def plan(opts: InitOptions, detected: Optional[dict] = None) -> Plan:
    """Detect, decide (Rust) and list the files that will change. No secrets, no writes."""
    det = detected if detected is not None else detect(opts.project_dir, opts.claude_settings, opts.codex_config)
    mode = choose_mode(det, opts.mode)
    core = _core_plan(mode, opts, det)
    p = Plan(opts, mode, det, core)
    targets = {e.get("target") for e in core["client_edits"]}
    if core["dotenv"]:
        p.files.append(opts.project_dir / ".env")
    if "claude_code_settings" in targets:
        p.files.append(opts.claude_settings)
    if "codex_config" in targets:
        p.files.append(opts.codex_config)
    p.files.append(opts.project_dir / ".cc" / "init.json")
    return p


# ---------------------------------------------------------------- rendering (pure)

def _value(entry: dict, values: dict) -> str:
    if "value" in entry:
        return str(entry["value"])
    v = values[entry["source"]]
    return entry["template"].replace("{}", v) if entry.get("template") else v


def _nl(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def edit_env(old: Optional[str], pairs: list) -> str:
    text = old or ""
    nl = _nl(text)
    lines = text.splitlines()
    remaining = dict(pairs)
    out = []
    for ln in lines:
        m = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=", ln)
        if m and m.group(1) in remaining:
            out.append(f"{m.group(1)}={remaining.pop(m.group(1))}")
        else:
            out.append(ln)
    out += [f"{k}={v}" for k, v in remaining.items()]
    return nl.join(out) + nl


def _merge_header_list(old: Any, new: str) -> str:
    """ANTHROPIC_CUSTOM_HEADERS is a newline separated `Name: value` list: set our header, keep the user's others."""
    name, sep, _ = new.partition(":")
    if not isinstance(old, str) or not old.strip() or not sep:
        return new
    out, done = [], False
    for ln in re.split(r"\r?\n", old):
        if ln.partition(":")[1] and ln.partition(":")[0].strip().lower() == name.strip().lower():
            if not done:
                out.append(new)
                done = True
        elif ln.strip():
            out.append(ln)
    if not done:
        out.append(new)
    return "\n".join(out)


def edit_json(old: Optional[str], edits: list) -> str:
    try:
        data = json.loads(old.lstrip("\ufeff")) if old and old.strip() else {}
    except ValueError:
        raise WiringError("the Claude Code settings file is not valid JSON; nothing was changed") from None
    if not isinstance(data, dict):
        raise WiringError("the Claude Code settings file is not a JSON object; nothing was changed")
    for path, val in edits:
        cur = data
        for k in path[:-1]:
            if not isinstance(cur.get(k), dict):
                cur[k] = {}
            cur = cur[k]
        cur[path[-1]] = _merge_header_list(cur.get(path[-1]), val) if path[-1] == "ANTHROPIC_CUSTOM_HEADERS" else val
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    return text.replace("\n", "\r\n") if old and "\r\n" in old else text


def edit_toml(old: Optional[str], key: str, value: str) -> str:
    text = old or ""
    nl = _nl(text)
    lines = text.splitlines()
    new = f"{key} = {json.dumps(value)}"
    first_table = next((i for i, ln in enumerate(lines) if ln.lstrip().startswith("[")), len(lines))
    for i in range(first_table):
        if re.match(rf"\s*{re.escape(key)}\s*=", lines[i]):
            lines[i] = new
            return nl.join(lines) + nl
    if first_table < len(lines):
        lines[first_table:first_table] = [new, ""]
    else:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(new)
    return nl.join(lines) + nl


def _toml_key(k: str) -> str:
    return k if re.fullmatch(r"[A-Za-z0-9_-]+", k) else json.dumps(k)


def _toml_header_re(table: list) -> "re.Pattern":
    parts = r"\s*\.\s*".join(rf"(?:{re.escape(t)}|\"{re.escape(t)}\"|'{re.escape(t)}')" for t in table)
    return re.compile(rf"\s*\[\s*{parts}\s*\]\s*(?:#.*)?")


def edit_toml_table(old: Optional[str], table: list, key: str, rendered: str) -> str:
    """`old` with `key = <rendered>` set inside `[table]` (a minimal text edit: every other line, comment and table is kept
    byte for byte). The table is appended at the end when it is not there; an existing key line in it is replaced."""
    text = old or ""
    nl = _nl(text)
    lines = text.splitlines()
    new = f"{_toml_key(key)} = {rendered}"
    hdr = _toml_header_re(table)
    start = next((i for i, ln in enumerate(lines) if hdr.fullmatch(ln)), None)
    if start is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines += ["[" + ".".join(_toml_key(t) for t in table) + "]", new]
        return nl.join(lines) + nl
    end = next((i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")), len(lines))
    key_re = re.compile(rf"\s*(?:{re.escape(key)}|\"{re.escape(key)}\"|'{re.escape(key)}')\s*=")
    for i in range(start + 1, end):
        if key_re.match(lines[i]):
            lines[i] = new
            return nl.join(lines) + nl
    last = max([i for i in range(start, end) if lines[i].strip()] or [start])
    lines.insert(last + 1, new)
    return nl.join(lines) + nl


def edit_toml_path(old: Optional[str], key_path: list, value: str) -> str:
    """One Codex config edit by key path: `[key]` a top-level key, `[t1, t2, key]` a key of table `[t1.t2]`,
    `[t1, t2, key, sub]` an inline table `key = { "sub" = value }` in `[t1.t2]` (the whole inline table is ours)."""
    if len(key_path) == 1:
        return edit_toml(old, key_path[0], value)
    if len(key_path) == 3:
        return edit_toml_table(old, key_path[:2], key_path[2], json.dumps(value))
    if len(key_path) == 4:
        return edit_toml_table(old, key_path[:2], key_path[2], "{ " + f"{json.dumps(key_path[3])} = {json.dumps(value)}" + " }")
    raise WiringError("unsupported Codex key path")


def codex_proxy(path: Path) -> tuple:
    """`(base_url, proxy_token)` Codex uses, read from its config: the selected custom provider's `base_url` and its
    `X-CC-Token` header; with no `model_provider`, the top-level `openai_base_url` and no token. ("", "") when unreadable."""
    try:
        import tomllib
        data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001 - missing, unreadable or not TOML: nothing routes
        return "", ""
    prov = data.get("model_provider")
    if not isinstance(prov, str) or not prov:
        base = data.get("openai_base_url")
        return (base if isinstance(base, str) else ""), ""
    entry = (data.get("model_providers") or {}).get(prov) if isinstance(data.get("model_providers"), dict) else None
    if not isinstance(entry, dict):
        return "", ""
    base = entry.get("base_url") if isinstance(entry.get("base_url"), str) else ""
    headers = entry.get("http_headers") if isinstance(entry.get("http_headers"), dict) else {}
    tok = next((str(v).strip() for k, v in headers.items() if str(k).strip().lower() == "x-cc-token" and str(v).strip()), "")
    return base, tok


def _read(path: Path) -> Optional[bytes]:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        raise WiringError(f"cannot read {path}") from None


def render(p: Plan, values: dict) -> dict:
    """{path: new text} for every file of the plan, with `values` resolving the entry sources."""
    o = p.opts
    out = {}
    env_path = o.project_dir / ".env"
    if env_path in p.files:
        old = _read(env_path)
        out[env_path] = edit_env(old.decode("utf-8-sig") if old is not None else None,
                                 [(e["key"], _value(e, values)) for e in p.core["dotenv"]])
    for target, path in (("claude_code_settings", o.claude_settings), ("codex_config", o.codex_config)):
        edits = [e for e in p.core["client_edits"] if e.get("target") == target]
        if not edits:
            continue
        old = _read(path)
        old_t = old.decode("utf-8-sig") if old is not None else None
        if target == "claude_code_settings":
            out[path] = edit_json(old_t, [(e["key_path"], _value(e, values)) for e in edits])
        else:
            text = old_t
            for e in edits:
                text = edit_toml_path(text, e["key_path"], _value(e, values))
            out[path] = text
    out[o.project_dir / ".cc" / "init.json"] = json.dumps(
        {"mode": p.mode, "dashboard": o.dashboard.rstrip("/"), "application": p.application,
         "workspace": o.workspace, "proxy_url": o.proxy_url.rstrip("/")}, indent=2) + "\n"
    return out


def _masked_values(p: Plan) -> dict:
    v = {"workspace": p.opts.workspace, "application": p.application, "client_id": MASK_ID,
         "client_secret": MASK, "proxy_token": MASK}
    return v


_SECRET_WORDS = r"(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|HEADERS|AUTH)"
_ENV_SECRET = re.compile(rf"^(\s*(?:export\s+)?[A-Za-z0-9_]*{_SECRET_WORDS}[A-Za-z0-9_]*\s*=)(.*)$", re.I)
_JSON_SECRET = re.compile(rf'^(\s*"[^"]*{_SECRET_WORDS}[^"]*"\s*:\s*)(.*?)(,?)$', re.I)


def hide_secrets(text: str) -> str:
    """`text` with the value of every secret-looking line replaced by `<hidden #xxxxxxxx>` (a short hash, so a value that did
    not change shows the same tag on both sides of a diff and one that did shows two). A diff prints the lines around a change too,
    and `.env` and Claude Code's settings hold other programs' keys; none of them may reach a terminal or a CI log."""
    def tag(v: str) -> str:
        return "<hidden #" + hashlib.sha256(v.encode("utf-8")).hexdigest()[:8] + ">"

    out = []
    for ln in text.splitlines():
        m = _ENV_SECRET.match(ln)
        if m and m.group(2).strip() and "written on approval" not in m.group(2):
            out.append(m.group(1) + tag(m.group(2)))
            continue
        m = _JSON_SECRET.match(ln)
        if m and m.group(2).strip() not in ("", "{", "[", "null") and "written on approval" not in m.group(2):
            out.append(m.group(1) + tag(m.group(2)) + m.group(3))
            continue
        out.append(ln)
    return "\n".join(out)


def render_diff(p: Plan) -> str:
    """A unified diff of every file that will change; secrets (new and already there) are shown masked."""
    new = render(p, _masked_values(p))
    chunks = []
    for path, text in new.items():
        text = hide_secrets(text)
        old = _read(path)
        old_t = hide_secrets(old.decode("utf-8", errors="replace")) if old is not None else ""
        d = list(difflib.unified_diff(old_t.splitlines(), text.splitlines(), fromfile=str(path) if old is not None else "/dev/null",
                                      tofile=str(path), lineterm=""))
        header = f"# {path} ({'modified' if old is not None else 'new file'})"
        chunks.append(header + ("\n" + "\n".join(d) if d else "\n(no change)"))
    for note in p.core.get("notes", []):
        chunks.append(f"# note: {NOTE_TEXT.get(note, note)}")
    return "\n\n".join(chunks) + "\n"


# ---------------------------------------------------------------- files

def _write_atomic(path: Path, data: bytes, private: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    try:
        tmp.write_bytes(data)
        if private:
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _timestamp() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


# ---------------------------------------------------------------- what is already there

def _sha(data: Optional[bytes]) -> str:
    return hashlib.sha256(data).hexdigest() if data is not None else ""


def _claude_env(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    env = data.get("env") if isinstance(data, dict) else None
    return env if isinstance(env, dict) else {}


def _token_of(headers: str) -> str:
    for ln in str(headers or "").splitlines():
        name, sep, value = ln.partition(":")
        if sep and name.strip().lower() == "x-cc-token" and value.strip():
            return value.strip()
    return ""


def existing_values(p: Plan) -> dict:
    """The credentials this plan would mint, when the files already hold them for the SAME dashboard, workspace and
    application (so a second `cc init` changes nothing and mints nothing). Never validated here: `cc doctor` does that."""
    o = p.opts
    out: dict = {}
    from context_compiler import autowire
    env_path = o.project_dir / ".env"
    env = autowire.read_env_file(env_path) if env_path.is_file() else {}
    if (env.get("CC_CLIENT_ID") and env.get("CC_CLIENT_SECRET") and env.get("CC_URL", "").rstrip("/") == o.dashboard.rstrip("/")
            and env.get("CC_WORKSPACE") == o.workspace and env.get("CC_APPLICATION") == p.application):
        out["client_id"], out["client_secret"] = env["CC_CLIENT_ID"], env["CC_CLIENT_SECRET"]
    cenv = _claude_env(o.claude_settings)
    tok = _token_of(cenv.get("ANTHROPIC_CUSTOM_HEADERS", "")) if str(cenv.get("ANTHROPIC_BASE_URL", "")).rstrip("/") == o.proxy_url.rstrip("/") else ""
    if tok:
        out["proxy_token"] = tok
    elif any(e.get("target") == "codex_config" for e in p.core.get("client_edits", [])):
        base, ctok = codex_proxy(o.codex_config)
        if ctok and base.rstrip("/") == o.proxy_url.rstrip("/") + "/v1":
            out["proxy_token"] = ctok
    return out


def _norm_url(v: Any) -> str:
    return str(v or "").strip().rstrip("/")


def conflicts(p: Plan) -> list:
    """Existing settings this plan would REPLACE with something else: [(file, key, current value)]. A value that already is
    the one planned is no conflict. Only URL-like literals are listed (credentials are ours to rewrite)."""
    o = p.opts
    found: list = []
    cenv = _claude_env(o.claude_settings)
    for e in p.core["client_edits"]:
        if e.get("target") == "claude_code_settings" and "value" in e and e["key_path"][-1] in cenv:
            cur = cenv[e["key_path"][-1]]
            if _norm_url(cur) != _norm_url(e["value"]):
                found.append((str(o.claude_settings), e["key_path"][-1], str(cur)))
        if e.get("target") == "codex_config" and "value" in e and len(e["key_path"]) == 1:
            try:
                text = o.codex_config.read_text(encoding="utf-8-sig")
            except OSError:
                continue
            for ln in text.splitlines():
                if ln.lstrip().startswith("["):
                    break
                m = re.match(rf"\s*{re.escape(e['key_path'][0])}\s*=\s*(\"([^\"]*)\"|'([^']*)')", ln)
                if m:
                    cur = m.group(2) if m.group(2) is not None else m.group(3)
                    if _norm_url(cur) != _norm_url(e["value"]):
                        found.append((str(o.codex_config), e["key_path"][0], cur))
    env_path = o.project_dir / ".env"
    if env_path.is_file():
        try:
            envtext = env_path.read_text(encoding="utf-8-sig")
        except OSError:
            envtext = ""
        for e in p.core["dotenv"]:
            if "value" not in e or e["key"].startswith("CC_"):
                continue
            m = re.search(rf"^\s*(?:export\s+)?{re.escape(e['key'])}\s*=\s*(.*)$", envtext, re.M)
            if m and _norm_url(m.group(1).strip().strip("\"'")) != _norm_url(e["value"]):
                found.append((str(env_path), e["key"], m.group(1).strip()))
    return found


def gitignore_note(project_dir: Path) -> Optional[str]:
    """A sentence when `.env` (which gets a secret) sits in a git work tree that does not ignore it; None otherwise."""
    here = project_dir.resolve()
    for d in (here, *here.parents):
        if (d / ".git").exists():
            try:
                ignored = any(ln.strip() in (".env", "/.env", "*.env", ".env*") for ln in
                              (d / ".gitignore").read_text(encoding="utf-8", errors="replace").splitlines())
            except OSError:
                ignored = False
            return None if ignored else (".env now holds a client secret and this is a git repository that does not ignore it: "
                                         "add `.env` to .gitignore before you commit")
    return None


# ---------------------------------------------------------------- apply and undo

def apply(p: Plan, client: Optional[DashboardClient], out: Callable = print, now: Callable = _timestamp,
          rotate: bool = False) -> Optional[Path]:
    """Mint what the mode needs (reusing what the files already hold unless `rotate`), back up pre-existing files, write
    the new ones. Returns the manifest path, or None when every file already is what it would be (nothing minted, nothing
    written). Minting happens first: if the dashboard refuses, nothing has been written."""
    o = p.opts
    values = {"workspace": o.workspace, "application": p.application}
    have = {} if rotate else existing_values(p)
    need = p.sources
    mint = {k for k in need & {"client_id", "client_secret", "proxy_token"} if k not in have}
    if mint & {"client_id", "client_secret"}:
        mint |= {"client_id", "client_secret"}  # the pair is minted together
    values.update({k: v for k, v in have.items() if k in need and k not in mint})
    if mint:
        app = client.ensure_application(o.workspace, p.application, _INTEGRATION[p.mode],
                                        None if p.mode == "embedded" else _client_profile(p))
        app_id = app["application_id"]
        if mint & {"client_id", "client_secret"}:
            cred = client.issue_credentials(o.workspace, app_id)
            values["client_id"], values["client_secret"] = cred["client_id"], cred["client_secret"]
        if "proxy_token" in mint:
            values["proxy_token"] = client.mint_proxy_token(o.workspace, app_id)["token"]
    new = render(p, values)
    changed = {path: text for path, text in new.items() if _read(path) != text.encode("utf-8")}
    if not changed:
        return None
    bdir = o.project_dir / ".cc" / "backups" / now()
    manifest: dict = {"created": [], "modified": [], "mode": p.mode, "undone": False, "written": {}}
    for i, path in enumerate(changed):
        old = _read(path)
        if old is None:
            manifest["created"].append(str(path))
        else:
            b = bdir / f"{i}-{path.name}.bak"
            _write_atomic(b, old, private=True)
            manifest["modified"].append({"path": str(path), "backup": str(b), "backup_sha256": _sha(old)})
        manifest["written"][str(path)] = _sha(changed[path].encode("utf-8"))
    mpath = bdir / "manifest.json"
    _write_atomic(mpath, json.dumps(manifest, indent=2).encode("utf-8"), private=True)  # before any edit
    for path, text in changed.items():
        _write_atomic(path, text.encode("utf-8"), private=path.name == ".env")
    out(f"backup and manifest: {bdir}")
    return mpath


def embedded_then_proxy_hint(p: Plan, requested: Optional[str]) -> Optional[str]:
    """`cc init --proxy` in a project whose `.env` already holds an embedded credential would put the proxy URL next to it,
    and the embedded client then refuses every call (`embedded_behind_proxy`). Say to use --hybrid instead."""
    if requested != "proxy" or p.mode != "proxy":
        return None
    from context_compiler import autowire
    env_path = p.opts.project_dir / ".env"
    try:
        env = autowire.read_env_file(env_path) if env_path.is_file() else {}
    except OSError:
        return None
    if env.get("CC_CLIENT_ID") or env.get("CC_TOKEN"):
        return (f"this project ({env_path}) is already wired for embedded mode; adding the proxy URL to the same .env would make "
                f"the embedded client refuse every call (embedded_behind_proxy). Use `cc init --hybrid` to keep embedded "
                f"and also route Claude Code / Codex through the proxy, or `aq init --undo` first to switch this project to "
                f"proxy only (--force writes it anyway)")
    return None


def _client_profile(p: Plan) -> str:
    return "codex" if p.detected.get("codex") and not p.detected.get("claude_code") else "claude_code"


def undo(project_dir: Path, out: Callable = print, force: bool = False) -> list:
    """Restore every modified file byte-for-byte from the latest manifest not yet undone and delete the files init
    created. A file that changed since init wrote it (you edited it) is NOT clobbered: nothing is undone and the changed
    files are named, unless `force`. Returns the restored/removed paths."""
    root = project_dir / ".cc" / "backups"
    for d in sorted((x for x in root.iterdir() if x.is_dir()), reverse=True) if root.is_dir() else []:
        mp = d / "manifest.json"
        try:
            m = json.loads(mp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if m.get("undone"):
            continue
        written = m.get("written") or {}
        edited = []
        for path, digest in written.items():
            cur = _read(Path(path))
            if cur is not None and digest and _sha(cur) != digest:
                edited.append(path)
        if edited and not force:
            raise UndoRefused("these files changed since cc init wrote them, so they were left alone and nothing was undone: "
                              + ", ".join(edited) + ". Review them, then run `aq init --undo --force` to restore the backups "
                              "anyway (your edits to them are lost), or fix them by hand")
        done = []
        for e in m.get("modified", []):
            _write_atomic(Path(e["path"]), Path(e["backup"]).read_bytes())
            done.append(e["path"])
        for c in m.get("created", []):
            try:
                Path(c).unlink()
                done.append(c)
            except FileNotFoundError:
                pass
        m["undone"] = True
        _write_atomic(mp, json.dumps(m, indent=2).encode("utf-8"), private=True)
        out(f"undone: {len(done)} file(s) restored or removed (from {d})")
        return done
    raise WiringError("nothing to undo: no cc init backup found in " + str(root))


# ---------------------------------------------------------------- the command

NOTE_TEXT = {
    "no_client_detected": "no Claude Code, Codex or Python SDK was found, so nothing points at the proxy yet",
    "set_sdk_key_to_proxy_token": "set your SDK's API key to the proxy token (CC_PROXY_TOKEN in .env), for example "
                                  "OpenAI(api_key=os.environ[\"CC_PROXY_TOKEN\"]), so the proxy can attribute the calls "
                                  "(the proxy adds the real provider key)",
    "load_dotenv_in_program": "your program must load .env itself: the OpenAI / Anthropic SDKs read OPENAI_BASE_URL / "
                              "ANTHROPIC_BASE_URL from the process environment, not from .env. Call "
                              "`from dotenv import load_dotenv; load_dotenv()` (pip install python-dotenv) before creating "
                              "the client, or export the variables; otherwise the calls go straight to the provider, ungoverned",
    "one_application_two_credentials": "hybrid mode: one application with an embedded credential and a proxy token",
    "wsl_loopback": "you are in WSL: 127.0.0.1 here is not Windows' 127.0.0.1. If `cc up` runs on Windows, pass --dashboard "
                    "http://<windows-host>:8741 (and --proxy-url) or run `cc up` inside WSL",
}


def _default_ask(prompt: str) -> str:
    return input(prompt)


def _hidden_prompt() -> str:
    import getpass
    return getpass.getpass("dashboard admin password (hidden): ")


def _interactive() -> bool:
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def run_init(args: Any, client: Optional[DashboardClient] = None, ask: Callable = _default_ask, out: Callable = print,
             env: Optional[dict] = None) -> int:
    """`cc init` / `cc init --undo`. 0 ok (including "already wired"), 1 refusal or soft failure (nothing written)."""
    e = os.environ if env is None else env
    project = Path(getattr(args, "project_dir", None) or os.getcwd())
    try:
        if getattr(args, "undo", False):
            undo(project, out, force=bool(getattr(args, "force", False)))
            return 0
        home = Path.home()
        from context_compiler import local_stack
        up_home = getattr(args, "up_home", None)  # where `aq up` keeps its state when it is not the default (quickstart --home)
        stack = local_stack.discover(Path(up_home) if up_home else None) if env is None else None  # a test passes its own env: no machine state
        dashboard = getattr(args, "dashboard", None) or e.get("CC_URL") or (stack or {}).get("dashboard") or DEFAULT_DASHBOARD
        on_stack = bool(stack and _norm_url(dashboard) == _norm_url(stack.get("dashboard")))
        opts = InitOptions(
            project_dir=project,
            claude_settings=Path(getattr(args, "claude_settings", None) or home / ".claude" / "settings.json"),
            codex_config=Path(getattr(args, "codex_config", None) or home / ".codex" / "config.toml"),
            dashboard=dashboard,
            proxy_url=getattr(args, "proxy_url", None) or (stack or {}).get("proxy") or DEFAULT_PROXY,
            workspace=getattr(args, "workspace", None) or e.get("CC_WORKSPACE") or (stack.get("workspace") if on_stack else "") or "",
            application=getattr(args, "application", None) or "",
            mode=getattr(args, "mode", None))
        dry = bool(getattr(args, "dry_run", False))
        yes = bool(getattr(args, "yes", False))
        if not dry:
            client = client or DashboardClient(opts.dashboard)
            authenticate(client, getattr(args, "admin_user", None) or "admin", e,
                         stack_password=(stack or {}).get("admin_password", "") if on_stack else "",
                         prompt=_hidden_prompt if _interactive() and not yes else None)
            if not opts.workspace and hasattr(client, "workspaces"):
                rows = client.workspaces()
                if len(rows) == 1:
                    opts.workspace = rows[0]["id"]
                elif rows:
                    raise WiringError("several workspaces: pass --workspace one of "
                                      + ", ".join(f"{w.get('name', '?')} ({w['id']})" for w in rows[:8]))
        p = plan(opts)
        if p.sources & {"workspace", "client_id", "client_secret", "proxy_token"} and not opts.workspace:
            if stack is None and not getattr(args, "dashboard", None) and not e.get("CC_URL"):
                raise WiringError(f"no AgentQila stack was found (`cc up` has not been run on this machine, or it was "
                                  f"stopped): run `cc up` first, then `cc init`. To use a dashboard that is already running "
                                  f"elsewhere, pass --dashboard URL and --workspace ID")
            raise WiringError("pass --workspace (or set CC_WORKSPACE)")
        hint = embedded_then_proxy_hint(p, getattr(args, "mode", None))
        if hint and not getattr(args, "force", False):
            raise WiringError(hint)
        out(f"mode: {p.mode}")
        out(render_diff(p))
        clash = conflicts(p)
        for f, k, cur in clash:
            shown = "<hidden>" if any(w in k.upper() for w in ("KEY", "TOKEN", "SECRET")) else cur
            out(f"# CONFLICT: {f} already sets {k} = {shown}; this would replace it")
        note = gitignore_note(project) if any(f.name == ".env" for f in p.files) else None
        if note:
            out(f"# note: {note}")
        if dry:
            out("dry run: nothing written")
            return 0
        if clash and not getattr(args, "force", False) and yes:
            out("cc init: refusing to replace the settings listed above without --force (you or another tool set them). "
                "Nothing was written.")
            return 1
        if not yes:
            question = ("Apply these changes (this REPLACES the conflicting settings above)? [y/N] " if clash
                        else "Apply these changes? [y/N] ")
            try:
                answer = ask(question)
            except EOFError:
                out("cc init: no terminal to ask on; nothing was written. Re-run with --yes to apply without asking.")
                return 1
            if str(answer).strip().lower() not in ("y", "yes"):
                out("declined: nothing written")
                return 1
        mp = apply(p, client, out, rotate=bool(getattr(args, "rotate", False)))
        if mp is None:
            out("already wired: every file is what it would be, nothing minted or written (use --rotate for new credentials)")
            return 0
        out(f"done; undo with: aq init --undo  (manifest {mp}).  Check it with: aq doctor")
        return 0
    except UndoRefused as exc:
        out(f"cc init: {exc}")
        return 1
    except WiringError as exc:
        out(f"cc init: {exc}. Nothing was written.")
        return 1


def add_arguments(sp: Any) -> None:
    """The `init` subcommand's options (used by cli.py)."""
    g = sp.add_mutually_exclusive_group()
    for m in MODES:
        g.add_argument(f"--{m}", dest="mode", action="store_const", const=m, help=f"wire for {m} mode")
    sp.add_argument("--dashboard", help="dashboard URL (default $CC_URL, else the stack `cc up` started, else " + DEFAULT_DASHBOARD + ")")
    sp.add_argument("--proxy-url", dest="proxy_url", help="proxy URL (default: the stack `cc up` started, else " + DEFAULT_PROXY + ")")
    sp.add_argument("--workspace", help="workspace id (default $CC_WORKSPACE, the `cc up` workspace, or the only one you can use)")
    sp.add_argument("--application", help="application name (default: the project directory name)")
    sp.add_argument("--up-home", dest="up_home", help="state directory of the stack `cc up --home` started (default $CC_UP_HOME or ~/.context-compiler/up)")
    sp.add_argument("--project-dir", dest="project_dir", help="where .env and .cc/ go (default: cwd)")
    sp.add_argument("--claude-settings", dest="claude_settings", help="default ~/.claude/settings.json")
    sp.add_argument("--codex-config", dest="codex_config", help="default ~/.codex/config.toml")
    sp.add_argument("--admin-user", dest="admin_user", default="admin",
                    help="dashboard user (password: the `cc up` password file, else $CC_ADMIN_PASSWORD, else asked)")
    sp.add_argument("--yes", action="store_true",
                    help="do not ask (the diff is still printed); refuses to replace conflicting settings without --force")
    sp.add_argument("--dry-run", dest="dry_run", action="store_true", help="show the diff, write nothing, mint nothing")
    sp.add_argument("--force", action="store_true",
                    help="replace conflicting existing settings; with --undo, restore even files you edited since")
    sp.add_argument("--rotate", action="store_true", help="mint new credentials even when the files already hold valid-looking ones")
    sp.add_argument("--undo", action="store_true", help="restore the files the last cc init changed (refuses files you edited since)")
