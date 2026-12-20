"""`aq adopt`: wire one framework or client to AgentQila (facts and file edits only).

The list of adopters, which modes each supports, whether it is installed, the plan (what to write, as data) and whether
the wiring still routes are the Rust core's (`cc_embed::adopters`, through `application_config` actions `adopter_*`).
This module gathers facts (which modules import, which binaries and files exist, what the config files hold), writes the
edits the core's plan describes, keeps a byte-identical backup of every file it changes and restores it on `undo`.

Flow per adopter: `detect` -> `plan` (no secrets, nothing written) -> `render_diff` -> `apply` (after `--yes`; mints
nothing the files do not already hold unless a dashboard sign-in is available) -> `verify` -> `undo`.

Targets (the only files ever written): the project's `.env`, Claude Code's settings, the Codex config; plus
`<project>/.cc/adopters.json` (which adopters are applied; no secrets) and `<project>/.cc/adopters/<id>/<stamp>/`
(backups and the manifest). A secret never reaches stdout, stderr or logs; the facts sent to the core hold `"<set>"`
where a value is secret.
"""
from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from context_compiler import wiring

_SECRET_KEY = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|HEADERS)", re.I)
_OBSERVED_ENV = ("CC_URL", "CC_CLIENT_ID", "CC_CLIENT_SECRET", "ANTHROPIC_BASE_URL", "OPENAI_BASE_URL", "CC_PROXY_TOKEN",
                 "OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_HEADERS")
_PROVIDER_MODULES = ("anthropic", "openai")
_MODE_FILE = ("init.json",)


class AdopterError(Exception):
    """A refusal with a message that is safe to print (never contains a secret)."""


class Refused(AdopterError):
    """The core refused: `code` (unknown_adopter, mode_not_supported, queued, not_installed), `choices` when it lists them."""

    def __init__(self, code: str, reason: str, choices: Optional[list] = None):
        super().__init__(f"{code}: {reason}" + (f" (choose one of: {', '.join(choices)})" if choices else ""))
        self.code, self.reason, self.choices = code, reason, list(choices or [])


# ---------------------------------------------------------------- the core's answers

def _ask(action: str, **input: Any) -> dict:
    from context_compiler import embedded_core
    out = embedded_core.handle("application_config", action=action, input=input)
    if not isinstance(out, dict) or not out.get("ok", False):
        raise AdopterError("the core did not answer the adopter registry (" + str((out or {}).get("error", "unknown"))[:60] + ")")
    if out.get("refused"):
        raise Refused(str(out["refused"]), str(out.get("reason", "")), out.get("choices"))
    return out


_LIST: Optional[dict] = None


def registry() -> dict:
    """`{modes, adopters, ids}`: the Rust list (fixed; read once)."""
    global _LIST
    if _LIST is None:
        _LIST = _ask("adopter_list")
    return _LIST


def ids() -> tuple:
    return tuple(registry()["ids"])


def modes() -> tuple:
    return tuple(registry()["modes"])


def get(adopter_id: str) -> dict:
    for a in registry()["adopters"]:
        if a["id"] == adopter_id:
            return a
    raise Refused("unknown_adopter", "that adopter is not in the list", list(ids()))


def framework_table() -> dict:
    """`{id: (modules, pip, adapter module)}` for the adopters `embedded_auto` hooks by name."""
    return {a["id"]: (tuple(a["framework"]["modules"]), a["framework"]["pip"], a["framework"]["adapter"])
            for a in registry()["adopters"] if "framework" in a}


def sdk_modules() -> tuple:
    """The provider SDK modules a project may point at the proxy (the `sdk` adopters)."""
    return tuple(m for a in registry()["adopters"] if a["kind"] == "sdk" for m in a["detect"]["modules"])


# ---------------------------------------------------------------- options and facts

@dataclass
class Options:
    project_dir: Path
    claude_settings: Path
    codex_config: Path
    dashboard: str = wiring.DEFAULT_DASHBOARD
    proxy_url: str = wiring.DEFAULT_PROXY
    workspace: str = ""
    application: str = ""
    vscode_models: Optional[Path] = None  # VS Code's chatLanguageModels.json (the core's per-OS user dir)
    cursor_dir: Optional[Path] = None  # Cursor's user dir (detection only: no documented file-based base-URL setting)

    @classmethod
    def default(cls, project_dir: Optional[Path] = None, home: Optional[Path] = None, os_name: Optional[str] = None,
                **kw: Any) -> "Options":
        h = home or Path.home()
        dirs = editor_dirs(h, os_name)
        kw.setdefault("vscode_models", dirs["vscode"] / VSCODE_MODELS_FILE if "vscode" in dirs else None)
        kw.setdefault("cursor_dir", dirs.get("cursor"))
        return cls(project_dir=Path(project_dir or os.getcwd()), claude_settings=h / ".claude" / "settings.json",
                   codex_config=h / ".codex" / "config.toml", **kw)


VSCODE_MODELS_FILE = "chatLanguageModels.json"
VSCODE_GROUP = "AgentQila proxy"  # the group name the core's plan writes (adopters.rs VSCODE_GROUP)


def editor_dirs(home: Path, os_name: Optional[str] = None) -> dict:
    """`{vscode, cursor}`: each editor's user settings directory, from the core's per-OS detection table (Windows
    %APPDATA% = AppData/Roaming, macOS Application Support, Linux ~/.config). Empty when the core is not built."""
    try:
        from context_compiler import _core
        name = os_name or sys.platform
        out = {}
        for row in _core.onboarding_client_paths(str(home), name):
            if row["client"] in ("vscode", "cursor"):
                out[row["client"]] = Path(row["paths"][1])
        return out
    except Exception:  # noqa: BLE001
        return {}


def _models_state(path: Optional[Path]) -> str:
    """What `chatLanguageModels.json` is, for the core to decide on: absent | ok | jsonc | invalid | not_a_list | locked."""
    if path is None or not path.exists():
        return "absent"
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return "invalid"
    if not os.access(path, os.W_OK):
        return "locked"
    if not text.strip():
        return "ok"
    try:
        data = json.loads(text)
    except ValueError:
        return "jsonc" if ("//" in text or "/*" in text) else "invalid"
    return "ok" if isinstance(data, list) else "not_a_list"


def _vscode_observed(path: Optional[Path]) -> dict:
    """The model url and whether the apiKey is set in our group (the key itself never leaves this function)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig")) if path is not None else []
    except (OSError, ValueError):
        return {"vscode_model_url": "", "vscode_has_token": False}
    for g in data if isinstance(data, list) else []:
        if isinstance(g, dict) and g.get("name") == VSCODE_GROUP:
            models = [m for m in g.get("models") or [] if isinstance(m, dict)]
            return {"vscode_model_url": str(models[0].get("url") or "") if models else "",
                    "vscode_has_token": bool(g.get("apiKey"))}
    return {"vscode_model_url": "", "vscode_has_token": False}


def _env_facts(path: Path) -> dict:
    """The observed keys of a dotenv file (`autowire.read_env_file` returns only CC_* and the provider base URLs are not):
    secret-looking keys give `"<set>"`, never the value."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return {}
    out: dict = {}
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or key not in _OBSERVED_ENV:
            continue
        if value[:1] in "\"'" and value[-1:] == value[:1] and len(value) >= 2:
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        if value:
            out[key] = "<set>" if _SECRET_KEY.search(key) else value
    return out


def _codex_observed(path: Path) -> dict:
    """What Codex's config routes to: the selected provider's base URL and whether it carries the proxy token (never the
    token itself: facts sent to the core hold no secret)."""
    base, tok = wiring.codex_proxy(path)
    return {"codex_base_url": base, "codex_has_token": bool(tok)}


def gather_facts(o: Options, which: Callable = None, has_module: Callable = None, wsl: Optional[bool] = None) -> dict:
    """Facts for every adopter at once: modules importable, binaries on PATH, files present, what the config files hold."""
    import shutil
    which = which or shutil.which
    has_module = has_module or wiring._has_spec
    mods = {m for a in registry()["adopters"] for m in a["detect"]["modules"]} | set(_PROVIDER_MODULES)
    bins = {b for a in registry()["adopters"] for b in a["detect"]["binaries"]}
    cenv = wiring._claude_env(o.claude_settings)
    return {
        "modules": {m: bool(has_module(m)) for m in sorted(mods)},
        "binaries": {b: bool(which(b)) for b in sorted(bins)},
        "files": {"claude_settings": o.claude_settings.is_file(), "codex_config": o.codex_config.is_file(),
                  "vscode_user_dir": bool(o.vscode_models and o.vscode_models.parent.is_dir()),
                  "cursor_user_dir": bool(o.cursor_dir and o.cursor_dir.is_dir())},
        "editor_files": {"vscode_models": _models_state(o.vscode_models)},
        "wsl": wiring.is_wsl() if wsl is None else bool(wsl),
        "observed": {
            "claude_base_url": str(cenv.get("ANTHROPIC_BASE_URL") or ""),
            "claude_has_token": bool(wiring._token_of(cenv.get("ANTHROPIC_CUSTOM_HEADERS", ""))),
            **_codex_observed(o.codex_config),
            "env": _env_facts(o.project_dir / ".env"),
            **_vscode_observed(o.vscode_models),
        },
    }


def _recorded_mode(project: Path) -> str:
    try:
        data = json.loads((project / ".cc" / "init.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return str(data.get("mode") or "") if isinstance(data, dict) else ""


def detect_installed(adopter_id: str, facts: dict) -> bool:
    """Whether the core finds this adopter on the machine described by `facts` (modules, binaries, files)."""
    return bool(_ask("adopter_detect", id=adopter_id, facts=facts)["installed"])


def default_mode(adopter_id: str, o: Options) -> str:
    """The mode `cc init` recorded for this project when the adopter supports it, else the adopter's first listed mode."""
    supported = get(adopter_id)["modes"]
    rec = _recorded_mode(o.project_dir)
    return rec if rec in supported else supported[0]


# ---------------------------------------------------------------- detect / plan / verify

def detect(adopter_id: str, o: Options, facts: Optional[dict] = None, mode: Optional[str] = None) -> dict:
    f = facts if facts is not None else gather_facts(o)
    ask: dict = {"id": adopter_id, "facts": f, "proxy_url": o.proxy_url, "dashboard_url": o.dashboard}
    if mode:
        ask["mode"] = mode
    return _ask("adopter_detect", **ask)


def plan(adopter_id: str, o: Options, mode: Optional[str] = None, facts: Optional[dict] = None) -> dict:
    """The core's plan `{id, mode, edits, code_line, notes}`; `Refused` when it will not plan (unknown, mode, queued,
    not installed)."""
    get(adopter_id)  # unknown id: refused with the choice list, before anything else
    m = mode or default_mode(adopter_id, o)
    f = facts if facts is not None else gather_facts(o)
    return _ask("adopter_plan", id=adopter_id, mode=m, facts=f, dashboard_url=o.dashboard, proxy_url=o.proxy_url)


# ---------------------------------------------------------------- state

def _state_path(project: Path) -> Path:
    return project / ".cc" / "adopters.json"


def read_state(project: Path) -> dict:
    try:
        data = json.loads(_state_path(project).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    applied = data.get("applied") if isinstance(data, dict) else None
    return applied if isinstance(applied, dict) else {}


def _write_state(project: Path, applied: dict) -> None:
    wiring._write_atomic(_state_path(project), (json.dumps({"applied": applied}, indent=2) + "\n").encode("utf-8"), private=True)


def verify(adopter_id: str, o: Options, facts: Optional[dict] = None, mode: Optional[str] = None) -> dict:
    """`{id, mode, status: routed | not_routed | not_applied | not_installed, fix}`: a static check of what the files say."""
    get(adopter_id)
    rec = read_state(o.project_dir).get(adopter_id)
    m = mode or (rec or {}).get("mode") or default_mode(adopter_id, o)
    f = facts if facts is not None else gather_facts(o)
    return _ask("adopter_verify", id=adopter_id, mode=m, applied=rec is not None, facts=f,
                dashboard_url=o.dashboard, proxy_url=o.proxy_url)


# ---------------------------------------------------------------- rendering

_TARGET_PATH = {"claude_code_settings": "claude_settings", "codex_config": "codex_config"}


def _shim(o: Options, mode: str, p: dict) -> "wiring.Plan":
    """The plan in the shape `wiring`'s helpers (existing credentials, conflicts, sources) already take."""
    edits = p["edits"]
    core = {"dotenv": [e for e in edits if e.get("target") == "dotenv"],
            "client_edits": [e for e in edits if e.get("target") != "dotenv"], "notes": p.get("notes", [])}
    opts = wiring.InitOptions(project_dir=o.project_dir, claude_settings=o.claude_settings, codex_config=o.codex_config,
                              dashboard=o.dashboard, proxy_url=o.proxy_url, workspace=o.workspace,
                              application=o.application, mode=mode)
    return wiring.Plan(opts, mode, {}, core)


def render(o: Options, p: dict, values: dict) -> dict:
    """{path: new text} for every file the plan edits; `values` resolves the edits' sources."""
    out: dict = {}
    by_target: dict = {}
    for e in p["edits"]:
        by_target.setdefault(e["target"], []).append(e)
    for target, edits in by_target.items():
        if target == "dotenv":
            path = o.project_dir / ".env"
            old = wiring._read(path)
            out[path] = wiring.edit_env(old.decode("utf-8-sig") if old is not None else None,
                                        [(e["key"], wiring._value(e, values)) for e in edits])
        elif target == "claude_code_settings":
            old = wiring._read(o.claude_settings)
            out[o.claude_settings] = wiring.edit_json(old.decode("utf-8-sig") if old is not None else None,
                                                      [(e["key_path"], wiring._value(e, values)) for e in edits])
        elif target == "vscode_language_models":
            if o.vscode_models is None:
                raise AdopterError("this machine's VS Code settings directory is unknown")
            old = wiring._read(o.vscode_models)
            out[o.vscode_models] = edit_vscode_models(old.decode("utf-8-sig") if old is not None else None, edits[0],
                                                      wiring._value(edits[0], values))
        elif target == "codex_config":
            old = wiring._read(o.codex_config)
            text = old.decode("utf-8-sig") if old is not None else None
            for e in edits:
                try:
                    text = wiring.edit_toml_path(text, e["key_path"], wiring._value(e, values))
                except wiring.WiringError:
                    raise AdopterError("unsupported Codex key path") from None
            out[o.codex_config] = text
        else:
            raise AdopterError("the plan names a target this version does not write")
    return out


def edit_vscode_models(old: Optional[str], edit: dict, token: str) -> str:
    """`chatLanguageModels.json` with one Custom Endpoint group (named by the plan) added or replaced; every other group is
    kept. The file must be strict JSON (the core skips one with comments, so nothing here ever drops a comment). The key is
    written once (`apiKey`); the header reuses it through VS Code's documented `${apiKey}` substitution."""
    data = json.loads(old) if old and old.strip() else []
    if not isinstance(data, list):
        raise AdopterError("chatLanguageModels.json is not a list of provider groups")
    group = {"name": edit["group"], "vendor": "customendpoint", "apiKey": token,
             "models": [{"id": edit["model_id"], "name": edit["model_id"] + " via AgentQila", "url": edit["url"], "toolCalling": True,
                         "requestHeaders": {edit["header"]: "${apiKey}"}}]}
    data = [g for g in data if not (isinstance(g, dict) and g.get("name") == edit["group"])] + [group]
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    return text.replace("\n", "\r\n") if old and "\r\n" in old else text


def render_diff(o: Options, p: dict) -> str:
    """A unified diff of every file the plan changes; secrets (new and already there) are masked. Plus the code line."""
    import difflib
    values = {"workspace": o.workspace, "application": o.application or o.project_dir.resolve().name or "app",
              "client_id": wiring.MASK_ID, "client_secret": wiring.MASK, "proxy_token": wiring.MASK}
    chunks = []
    for path, text in render(o, p, values).items():
        text = wiring.hide_secrets(text)
        old = wiring._read(path)
        old_t = wiring.hide_secrets(old.decode("utf-8", errors="replace")) if old is not None else ""
        d = list(difflib.unified_diff(old_t.splitlines(), text.splitlines(), fromfile=str(path) if old is not None else "/dev/null",
                                      tofile=str(path), lineterm=""))
        chunks.append(f"# {path} ({'modified' if old is not None else 'new file'})" + ("\n" + "\n".join(d) if d else "\n(no change)"))
    if p.get("code_line"):
        chunks.append("# add this line where your agent starts (not written for you):\n" + p["code_line"])
    for n in p.get("notes", []):
        chunks.append(f"# note: {wiring.NOTE_TEXT.get(n, NOTE_TEXT.get(n, n))}")
    return "\n\n".join(chunks) + "\n"


NOTE_TEXT = {"otel_observe_only": "observe only: spans are recorded after the fact, nothing is governed or blocked; the exporter "
                                  "appends /v1/traces to the endpoint; restart the app so it reads .env",
             "otel_genai_spans_only": "only a trace with a GenAI semantic-convention span (gen_ai.operation.name = chat, "
                                      "execute_tool, invoke_agent, ...) becomes a run; the dashboard answers 200 and drops "
                                      "other traces. Use an instrumentation that emits GenAI spans (OpenLLMetry, the "
                                      "framework's own GenAI tracing)",
             "vscode_model_id": "the model id in the new group is a placeholder: change `id` to a model your provider serves, "
                                "then pick it in the chat model picker",
             "vscode_reload": "reload VS Code (Developer: Reload Window) so it re-reads chatLanguageModels.json",
             "claude_agent_governed_query": "autowire(framework=\"claude-agent\") governs claude_agent_sdk.query() and "
                                            "ClaudeSDKClient: their options get a local relay (model calls) and a tool hook. "
                                            "Call autowire before the agent runs; a query function saved in a variable "
                                            "before autowire ran is not governed, and a custom transport is refused. "
                                            "governed_query / GovernedClaudeSDKClient (context_compiler.embedded_claude_agent) "
                                            "do the same explicitly",
             "no_provider_sdk_detected": "no OpenAI or Anthropic SDK was found in this environment, so there is no provider "
                                         "base URL to point at the proxy"}


# ---------------------------------------------------------------- apply and undo

def _resolve_values(o: Options, mode: str, adopter_id: str, p: dict, client: Optional["wiring.DashboardClient"],
                    client_factory: Optional[Callable] = None) -> dict:
    shim = _shim(o, mode, p)
    values = {"workspace": o.workspace, "application": shim.application}
    have = wiring.existing_values(shim)
    need = shim.sources
    mint = {k for k in need & {"client_id", "client_secret", "proxy_token"} if k not in have}
    if mint & {"client_id", "client_secret"}:
        mint |= {"client_id", "client_secret"}
    values.update({k: v for k, v in have.items() if k in need and k not in mint})
    if mint:
        if client is None and client_factory is not None:
            client = client_factory()  # signs in only now, when a credential really has to be minted
        if client is None:
            raise AdopterError("this wiring needs a credential the project does not hold yet: run `aq quickstart` (or `aq init`) "
                               "first, or pass --dashboard and --workspace and sign in so `aq adopt apply` can mint one. "
                               "Nothing was written")
        # a client profile is for the desktop clients only: a framework's embedded runs would otherwise say claude_code
        # (vscode: there is no VS Code profile; None is refused for proxy apps with unknown_client_profile)
        profile = (None if mode == "embedded"
                   else "codex" if adopter_id == "codex" else "claude_code" if adopter_id == "claude-code" else "embedded_sdk")
        app = client.ensure_application(o.workspace, shim.application, wiring._INTEGRATION[mode], profile)
        if mint & {"client_id", "client_secret"}:
            cred = client.issue_credentials(o.workspace, app["application_id"])
            values["client_id"], values["client_secret"] = cred["client_id"], cred["client_secret"]
        if "proxy_token" in mint:
            values["proxy_token"] = client.mint_proxy_token(o.workspace, app["application_id"])["token"]
    return values


def apply(adopter_id: str, o: Options, p: dict, client: Optional["wiring.DashboardClient"] = None,
          out: Callable = print, now: Callable = wiring._timestamp, client_factory: Optional[Callable] = None) -> Optional[Path]:
    """Write the plan: back up what exists (byte-identical), write the new text, record the adopter as applied. Returns the
    manifest path, or None when every file already is what it would be. Credentials are minted first: a refusal there
    leaves every file as it was."""
    mode = p["mode"]
    values = _resolve_values(o, mode, adopter_id, p, client, client_factory)
    new = render(o, p, values)
    changed = {path: text for path, text in new.items() if wiring._read(path) != text.encode("utf-8")}
    state = read_state(o.project_dir)
    if not changed:
        if adopter_id not in state:  # the files already say it: record it so verify and doctor see it
            state[adopter_id] = {"mode": mode, "manifest": ""}
            _write_state(o.project_dir, state)
        return None
    bdir = o.project_dir / ".cc" / "adopters" / adopter_id / now()
    manifest: dict = {"created": [], "modified": [], "mode": mode, "undone": False, "written": {}}
    for i, path in enumerate(changed):
        old = wiring._read(path)
        if old is None:
            manifest["created"].append(str(path))
        else:
            b = bdir / f"{i}-{path.name}.bak"
            wiring._write_atomic(b, old, private=True)
            manifest["modified"].append({"path": str(path), "backup": str(b), "backup_sha256": wiring._sha(old)})
        manifest["written"][str(path)] = wiring._sha(changed[path].encode("utf-8"))
    mpath = bdir / "manifest.json"
    wiring._write_atomic(mpath, json.dumps(manifest, indent=2).encode("utf-8"), private=True)  # before any edit
    for path, text in changed.items():
        wiring._write_atomic(path, text.encode("utf-8"), private=path.name == ".env")
    state[adopter_id] = {"mode": mode, "manifest": str(mpath)}
    _write_state(o.project_dir, state)
    out(f"backup and manifest: {bdir}")
    return mpath


def undo(adopter_id: str, o: Options, out: Callable = print, force: bool = False) -> list:
    """Restore every file this adopter's apply changed, byte for byte, and delete the files it created. A file you changed
    since is not clobbered (nothing is undone) unless `force`. Returns the restored or removed paths."""
    get(adopter_id)
    state = read_state(o.project_dir)
    rec = state.get(adopter_id)
    if rec is None:
        raise AdopterError(f"nothing to undo: {adopter_id} was not applied by `aq adopt` in this project")
    done: list = []
    if rec.get("manifest"):
        mp = Path(rec["manifest"])
        try:
            m = json.loads(mp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise AdopterError(f"the manifest {mp} cannot be read, so nothing was undone") from None
        edited = [p for p, digest in (m.get("written") or {}).items()
                  if (cur := wiring._read(Path(p))) is not None and digest and wiring._sha(cur) != digest]
        if edited and not force:
            raise AdopterError("these files changed since `aq adopt apply` wrote them, so they were left alone and nothing was "
                               "undone: " + ", ".join(edited) + f". Review them, then run `aq adopt undo {adopter_id} --force` "
                               "to restore the backups anyway (your edits to them are lost)")
        for e in m.get("modified", []):
            wiring._write_atomic(Path(e["path"]), Path(e["backup"]).read_bytes())
            done.append(e["path"])
        for c in m.get("created", []):
            try:
                Path(c).unlink()
                done.append(c)
            except FileNotFoundError:
                pass
        m["undone"] = True
        wiring._write_atomic(mp, json.dumps(m, indent=2).encode("utf-8"), private=True)
    del state[adopter_id]
    _write_state(o.project_dir, state)
    out(f"undone {adopter_id}: {len(done)} file(s) restored or removed")
    return done


# ---------------------------------------------------------------- doctor

def merge_doctor(o: Options, result: dict, facts: Optional[dict] = None) -> dict:
    """The wiring doctor's `{verdict, rows}` plus a row per adopter this project applied (verdict merged by the core).
    Unchanged when nothing was applied."""
    state = read_state(o.project_dir)
    if not state:
        return result
    f = facts if facts is not None else gather_facts(o)
    results = []
    for adopter_id in state:
        try:
            results.append(verify(adopter_id, o, facts=f))
        except AdopterError:
            continue
    merged = _ask("adopter_doctor", verdict=result["verdict"], results=results)
    return {**result, "verdict": merged["verdict"], "rows": list(result["rows"]) + merged["rows"]}


def found_names(o: Optional[Options] = None, facts: Optional[dict] = None) -> list:
    """The ids of the framework and SDK adopters installed in this environment; [] when none or on any error (one source of
    truth for what `aq quickstart` says it found)."""
    try:
        o = o or Options.default()
        f = facts if facts is not None else gather_facts(o)
        return [a["id"] for a in registry()["adopters"]
                if a["kind"] in ("framework", "sdk") and a["status"] != "queued" and detect(a["id"], o, facts=f)["installed"]]
    except Exception:  # noqa: BLE001
        return []


def found_lines(o: Optional[Options] = None, facts: Optional[dict] = None, names: Optional[list] = None) -> list:
    """Lines naming the framework and SDK adopters found in this environment (what `aq quickstart` shows beside the client
    detection); [] when none. Never raises: a hint must not break the command it decorates."""
    names = names if names is not None else found_names(o, facts)
    return [f"frameworks found: {', '.join(names)} (wire one with `aq adopt apply ID --yes`; `aq adopt list` shows all)"] if names else []


# ---------------------------------------------------------------- the command

ACTIONS = ("list", "plan", "apply", "verify", "undo")


def _choices() -> Optional[list]:
    try:
        return list(ids())
    except Exception:  # noqa: BLE001 - a core that cannot answer must not break `aq --help`; the command then says so
        return None


def add_arguments(sp: Any) -> None:
    """The `adopt` subcommand's options (used by cli.py). Adopter ids and modes are the Rust list's."""
    sub = sp.add_subparsers(dest="adopt_command", required=True)
    for name, text in (("list", "every adopter, whether it is installed here and whether it is applied"),
                       ("plan", "show the diff for each adopter (writes nothing)"),
                       ("apply", "wire each adopter (shows the diff; writes only with --yes)"),
                       ("verify", "check that each applied adopter still routes through AgentQila"),
                       ("undo", "restore the files `aq adopt apply` changed, byte for byte")):
        s = sub.add_parser(name, help=text)
        if name != "list":
            s.add_argument("ids", nargs="*", choices=_choices(), metavar="ID",
                           help="adopter ids (default: every detected adopter; for verify/undo every applied one)")
        s.add_argument("--mode", choices=list(modes()) if _choices() else None, default=None,
                       help="the mode to wire for (default: the one `aq init` recorded, else the adopter's first)")
        s.add_argument("--project-dir", dest="project_dir", help="where .env and .cc/ go (default: cwd)")
        s.add_argument("--claude-settings", dest="claude_settings", help="default ~/.claude/settings.json")
        s.add_argument("--codex-config", dest="codex_config", help="default ~/.codex/config.toml")
        s.add_argument("--vscode-models", dest="vscode_models", help="default: VS Code's user dir for this OS / chatLanguageModels.json")
        s.add_argument("--json", action="store_true", help="machine-readable output")
        if name in ("plan", "apply", "verify"):
            s.add_argument("--dashboard", help="dashboard URL (default $CC_URL, else the stack `aq up` started)")
            s.add_argument("--proxy-url", dest="proxy_url", help="proxy URL (default: the stack `aq up` started)")
            s.add_argument("--workspace", help="workspace id (default $CC_WORKSPACE or the `aq up` workspace)")
            s.add_argument("--application", help="application name (default: the project directory name)")
        if name == "apply":
            s.add_argument("--up-home", dest="up_home", help="state directory of the stack `aq up --home` started")
            s.add_argument("--admin-user", dest="admin_user", default="admin")
            s.add_argument("--yes", action="store_true", help="write the files (without it only the diff is shown)")
        if name == "undo":
            s.add_argument("--force", action="store_true", help="restore even files you edited since apply")


def _options(args: Any, env: Optional[dict]) -> tuple:
    e = os.environ if env is None else env
    home = Path.home()
    from context_compiler import local_stack
    stack = local_stack.discover(Path(a) if (a := getattr(args, "up_home", None)) else None) if env is None else None
    dashboard = getattr(args, "dashboard", None) or e.get("CC_URL") or (stack or {}).get("dashboard") or wiring.DEFAULT_DASHBOARD
    on_stack = bool(stack and wiring._norm_url(dashboard) == wiring._norm_url(stack.get("dashboard")))
    ed = editor_dirs(home)
    given = getattr(args, "vscode_models", None)
    vsm = Path(given) if given else (ed["vscode"] / VSCODE_MODELS_FILE if "vscode" in ed else None)
    o = Options(project_dir=Path(getattr(args, "project_dir", None) or os.getcwd()),
                vscode_models=vsm,
                cursor_dir=ed.get("cursor"),
                claude_settings=Path(getattr(args, "claude_settings", None) or home / ".claude" / "settings.json"),
                codex_config=Path(getattr(args, "codex_config", None) or home / ".codex" / "config.toml"),
                dashboard=dashboard, proxy_url=getattr(args, "proxy_url", None) or (stack or {}).get("proxy") or wiring.DEFAULT_PROXY,
                workspace=getattr(args, "workspace", None) or e.get("CC_WORKSPACE") or (stack.get("workspace") if on_stack else "") or "",
                application=getattr(args, "application", None) or "")
    return o, (stack if on_stack else None), e


def _client_factory(o: Options, args: Any, stack: Optional[dict], e: dict) -> Callable:
    def make() -> "wiring.DashboardClient":
        client = wiring.DashboardClient(o.dashboard)
        try:
            wiring.authenticate(client, getattr(args, "admin_user", None) or "admin", e,
                                stack_password=(stack or {}).get("admin_password", ""))
            if not o.workspace:
                rows = client.workspaces()
                if len(rows) != 1:
                    raise AdopterError("pass --workspace (or set CC_WORKSPACE)")
                o.workspace = rows[0]["id"]
        except wiring.WiringError as exc:
            raise AdopterError(str(exc)) from None
        return client
    return make


def run(args: Any, out: Callable = print, env: Optional[dict] = None, client: Any = None) -> int:
    """`aq adopt list|plan|apply|verify|undo [ID...]`. 0 ok, 1 refused / not routed / nothing done."""
    try:
        o, stack, e = _options(args, env)
        action = args.adopt_command
        explicit = list(getattr(args, "ids", []) or [])
        facts = gather_facts(o)
        state = read_state(o.project_dir)
        if action == "list":
            rows = []
            for a in registry()["adopters"]:
                d = detect(a["id"], o, facts=facts)
                rows.append({"id": a["id"], "label": a["label"], "kind": a["kind"], "mechanism": a["mechanism"],
                             "modes": a["modes"], "status": a["status"], "installed": d["installed"],
                             "applied": a["id"] in state})
            if getattr(args, "json", False):
                out(json.dumps(rows, indent=2))
            else:
                w = max(len(r["id"]) for r in rows)
                for r in rows:
                    out(f"{r['id']:<{w}}  {r['kind']:<9} {r['mechanism']:<9} {','.join(r['modes']):<22} {r['status']:<7} "
                        f"{'installed' if r['installed'] else '-':<9} {'applied' if r['applied'] else '-'}  {r['label']}")
            return 0
        if action in ("verify", "undo"):
            targets = explicit or list(state)
            if not targets:
                out(f"aq adopt {action}: nothing was applied in this project")
                return 0 if action == "verify" else 1
        else:
            # protocol adopters (OTLP ingest) change where telemetry goes: only when named, never by default
            targets = explicit or [a["id"] for a in registry()["adopters"]
                                   if a["status"] != "queued" and a["kind"] != "protocol" and detect(a["id"], o, facts=facts)["installed"]]
            if not targets:
                out("aq adopt: no supported framework or client was found here (see `aq adopt list`)")
                return 1
        rc = 0
        yes = bool(getattr(args, "yes", False))
        for aid in targets:
            try:
                if action == "undo":
                    undo(aid, o, out, force=bool(getattr(args, "force", False)))
                elif action == "verify":
                    v = verify(aid, o, facts=facts, mode=getattr(args, "mode", None))
                    out(json.dumps(v) if getattr(args, "json", False) else
                        f"{aid}: {v['status']}" + (f"  ({v['fix']})" if v["fix"] else ""))
                    rc = rc or (0 if v["status"] == "routed" else 1)
                else:
                    p = plan(aid, o, getattr(args, "mode", None), facts=facts)
                    out(f"# {aid} ({p['mode']})")
                    out(render_diff(o, p))
                    if action == "apply":
                        if not yes:
                            out(f"nothing written: re-run with --yes to apply {aid}")
                            continue
                        mp = apply(aid, o, p, client=client, out=out,
                                   client_factory=None if client is not None else _client_factory(o, args, stack, e))
                        out(f"{aid}: already wired, nothing written" if mp is None
                            else f"{aid}: done; undo with: aq adopt undo {aid}")
            except Refused as exc:
                if explicit:
                    out(f"aq adopt {action} {aid}: {exc}")
                    rc = 1
        return rc
    except AdopterError as exc:
        out(f"aq adopt: {exc}")
        return 1
    except wiring.WiringError as exc:
        out(f"aq adopt: {exc}. Nothing was written.")
        return 1
