"""agentqila command line (also `aq`; `context-compiler` and `cc` stay as deprecated aliases).

* `agentqila telemetry datasheet [--format md|json] [--output PATH]`: the sheet is rendered in Rust
  (cc_telemetry::datasheet) from the catalog; this is the entry point only.
* `agentqila login --dashboard URL [--settings PATH] [--no-write]`: OAuth 2.0 device authorization (RFC 8628)
  against the dashboard; on approval the workspace token and the proxy URL are merged into Claude Code's user settings
  (`env.ANTHROPIC_BASE_URL`, `env.ANTHROPIC_CUSTOM_HEADERS = "X-CC-Token: <token>"`). The token is never printed in
  full (only its `ccwt_<id>` prefix). It then pins the dashboard's embedded-runtime keys (`GET /api/runtime/keys`) in
  `cc.config.json` (`--config`, default ~/.cc.config.json): `runtime.url`, `runtime.iss`, `runtime.key_pins` (EM9); a
  dashboard without them (local mode, no signing key) leaves the file alone.
* `agentqila runtime-key init [--name NAME] [--dir DIR]`: a new embedded-runtime signing key (a random 32-byte
  Ed25519 seed, base64) written owner-only to `<DIR>/runtime-<NAME>.key` (DIR: CC_RUNTIME_SECRETS_DIR); prints the
  `CC_RUNTIME_SIGNING_KEY=file:<path>` line and the key id, never the seed. An existing file is never overwritten.
* `agentqila features plan|enable|disable <id> [--scope S] [--yes]`: the admin switch from the command line (dependency
  preview; applying needs `--yes`, is audited first and writes through the instance settings; Rust `cc-policy::feature_control`).
* `agentqila features list|explain <id>|docs [--json]`: the Feature Map (pillar, edition, state of every optional
  feature; Rust `cc-policy::features`); `capabilities` below stays as the older id switchboard.
* `agentqila capabilities list [--kind K] [--json]` / `capabilities explain <id>`: every capability id with its
  state and the level and rule that decided it (docs/capabilities.md); `--file` evaluates a file first, applying nothing.
* `agentqila doctor [--json] [--only IDS] [--network] ...`: read-only health checks (database, proxy,
  dashboard, build handshake, key fingerprints and files, config, clock, disk, replicas, content); exit 0 all pass,
  1 warnings, 2 failures. Facts here (context_compiler.doctor), verdicts in Rust.
* `agentqila checkpoint status [--json]` / `checkpoint clear`: the proxy's compile checkpoint. Local mode reads
  the file store's sizes and counts without the key (even while a proxy holds it); `clear` asks first and is refused
  while a proxy holds the store. `--store postgres`: the shared store's counts; clearing it needs
  `--yes-delete-shared` and the replicas' key (CC_CHECKPOINT_KEY or CC_CHECKPOINT_KEY_FILE)."""
from __future__ import annotations

import argparse
import json
import ipaddress
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional

GRANT = "urn:ietf:params:oauth:grant-type:device_code"
DEFAULT_SETTINGS = Path("~/.claude/settings.json")
DEFAULT_CONFIG = Path("~/.cc.config.json")
SLOW_DOWN_STEP = 5  # RFC 8628 3.5: add 5 seconds to the interval on slow_down


class LoginError(Exception):
    """A login that cannot go on; the message is printed, no secret in it."""


class UrllibHttp:
    """The default HTTP client: `post_form(url, data) -> (status, json body)`. Tests inject their own."""

    def post_form(self, url: str, data: dict) -> tuple:
        req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode(), method="POST",
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310 - the URL is the user's dashboard
                status, raw = r.status, r.read(1 << 20)
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read(1 << 20)
        except (urllib.error.URLError, OSError) as e:
            raise LoginError(f"cannot reach the dashboard: {type(e).__name__}") from None
        try:
            body = json.loads(raw)
        except ValueError:
            body = {}
        return status, body if isinstance(body, dict) else {}

    def get_json(self, url: str) -> tuple:
        req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310 - the URL is the user's dashboard
                status, raw = r.status, r.read(1 << 20)
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read(1 << 20)
        except (urllib.error.URLError, OSError) as e:
            raise LoginError(f"cannot reach the dashboard: {type(e).__name__}") from None
        try:
            body = json.loads(raw)
        except ValueError:
            body = {}
        return status, body if isinstance(body, dict) else {}


_KID = re.compile(r"rk_[0-9a-f]{16}")
_B64 = re.compile(r"[A-Za-z0-9+/]{1,64}={0,2}")
_ISS = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


def runtime_pins(body: dict) -> dict | None:
    """`{"iss", "key_pins": [{"kid", "public"}]}` from a /api/runtime/keys answer, None when it is not one."""
    keys, iss = body.get("keys"), body.get("iss")
    if not isinstance(iss, str) or not _ISS.fullmatch(iss) or not isinstance(keys, list) or not 1 <= len(keys) <= 2:
        return None
    pins = []
    for k in keys:
        if not isinstance(k, dict) or not isinstance(k.get("kid"), str) or not isinstance(k.get("public"), str) \
                or not _KID.fullmatch(k["kid"]) or not _B64.fullmatch(k["public"]):
            return None
        pins.append({"kid": k["kid"], "public": k["public"]})
    return {"iss": iss, "key_pins": pins}


def pin_runtime_keys(http, base: str, config: Path, out=print) -> None:
    """Write the dashboard's runtime keys into `config` (`runtime.url`, `runtime.iss`, `runtime.key_pins`; every other
    key kept). Nothing is written when the dashboard has none (or `http` cannot fetch them)."""
    get = getattr(http, "get_json", None)
    if get is None:
        return
    status, body = get(f"{base}/api/runtime/keys")
    pins = runtime_pins(body) if status == 200 else None
    if pins is None:
        out("No embedded-runtime keys pinned (the dashboard has none configured).")
        return
    try:
        text = config.read_text(encoding="utf-8")
        data = json.loads(text) if text.strip() else {}
    except FileNotFoundError:
        data = {}
    except (OSError, UnicodeDecodeError, ValueError):
        raise LoginError(f"{config} is not valid JSON; fix or move it and run login again") from None
    if not isinstance(data, dict) or not isinstance(data.get("runtime", {}), dict):
        raise LoginError(f"{config} is not a config object with a runtime object; not touching it")
    data["runtime"] = {**(data.get("runtime") or {}), "url": base, **pins}
    write_atomic(config, data)
    out(f"Pinned {len(pins['key_pins'])} embedded-runtime key(s) in {config}")


def runtime_key_init(name: str, directory: str | None, out=print) -> int:
    """`agentqila runtime-key init` (see the module docs). 0 on success, 1 otherwise."""
    from context_compiler import embedded_core, runtime_api
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", name or ""):
        out("runtime-key init failed: --name must be 1-32 of A-Z a-z 0-9 _ -")
        return 1
    folder = directory or os.environ.get(runtime_api.SECRETS_DIR_ENV, "").strip()
    if not folder:
        out(f"runtime-key init failed: set {runtime_api.SECRETS_DIR_ENV} (or pass --dir)")
        return 1
    path = Path(folder).expanduser() / f"runtime-{name}.key"
    seed = runtime_api.new_seed()
    kid = embedded_core.runtime_keygen(seed).get("kid")
    if not isinstance(kid, str):
        out("runtime-key init failed: the native core cannot derive the key (rebuild it)")
        return 1
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        out(f"runtime-key init failed: {path} exists (never overwritten)")
        return 1
    except OSError as e:
        out(f"runtime-key init failed: cannot write {path} ({type(e).__name__})")
        return 1
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(seed + "\n")
    out(f"Wrote a new runtime signing key ({kid}) to {path}")
    if not os.environ.get(runtime_api.SECRETS_DIR_ENV, "").strip():  # `file:` is only read from inside this folder
        out(f"Set {runtime_api.SECRETS_DIR_ENV}={path.parent}")
    out(f"Set {runtime_api.SIGNING_KEY_ENV}=file:{path}")
    return 0


def read_settings(path: Path) -> dict:
    """The settings object at `path` ({} when the file does not exist); anything unreadable is refused, never replaced."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as e:
        raise LoginError(f"cannot read {path}: {type(e).__name__}") from None
    try:
        data = json.loads(text) if text.strip() else {}
    except ValueError:
        raise LoginError(f"{path} is not valid JSON; fix or move it and run login again") from None
    if not isinstance(data, dict) or not isinstance(data.get("env", {}), dict):
        raise LoginError(f"{path} is not a settings object with an env object; not touching it")
    return data


def merge_settings(data: dict, proxy_url: str, token: str) -> dict:
    """`data` with the two env keys set; every other key (and env entry) kept."""
    out = dict(data)
    env = dict(out.get("env") or {})
    env["ANTHROPIC_BASE_URL"] = proxy_url
    # Claude Code's format is newline-separated `Name: value`; only the X-CC-Token header is replaced.
    kept = [ln for ln in str(env.get("ANTHROPIC_CUSTOM_HEADERS") or "").splitlines()
            if ln.strip() and ln.split(":", 1)[0].strip().lower() != "x-cc-token"]
    env["ANTHROPIC_CUSTOM_HEADERS"] = "\n".join(kept + [f"X-CC-Token: {token}"])
    out["env"] = env
    return out


def write_atomic(path: Path, data: dict) -> None:
    """Write `data` as JSON next to `path` and rename it over (create the directory and the file if missing)."""
    path = Path(os.path.realpath(path))  # a symlinked settings file stays a symlink
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        try:
            os.chmod(tmp, 0o600)  # it holds a token
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def token_prefix(token: str) -> str:
    """`ccwt_<16 hex>`: the only part of a workspace token that is safe to show ('(token)' for anything else)."""
    m = re.match(r"^(ccwt_[0-9a-f]{16})_", token if isinstance(token, str) else "")
    return m.group(1) if m else "(token)"


def is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def require_secure(url: str, what: str) -> None:
    """https, or http only to a loopback host; anything else would send the token in clear text."""
    u = urllib.parse.urlsplit(url)
    if u.scheme == "https" and u.hostname:
        return
    if u.scheme == "http" and is_loopback_host(u.hostname):
        return
    raise LoginError(f"the {what} must be https (http is allowed only for localhost); got {url!r}")


def poll_interval(value) -> int:
    """The server's interval as an int of at least 5 seconds (anything else is 5)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 5
    return max(5, int(value))


def login(dashboard: str, settings: str | None, no_write: bool, *, http=None, sleep=time.sleep,
          max_wait: int | None = None, out=print, config: str | None = None) -> int:
    """Run the device flow against `dashboard`. 0 on success, 1 otherwise. `http` (post_form) and `sleep` are
    injectable; `max_wait` caps the seconds waited (default: the code's own lifetime)."""
    http = http or UrllibHttp()
    base = dashboard.rstrip("/")
    path = Path(settings).expanduser() if settings else DEFAULT_SETTINGS.expanduser()
    try:
        require_secure(base, "dashboard URL")
        current = None if no_write else read_settings(path)  # refuse a bad file before asking the person anything
        status, dev = http.post_form(f"{base}/oauth/device", {})
        if status != 200 or not all(isinstance(dev.get(k), t) for k, t in
                                    (("device_code", str), ("user_code", str), ("verification_uri", str))):
            raise LoginError(f"the dashboard did not start a login (HTTP {status}); is it a shared-mode dashboard?")
        out(f"To sign in, open {dev['verification_uri']} and enter the code {dev['user_code']}")
        if dev.get("verification_uri_complete"):
            out(f"or open {dev['verification_uri_complete']}")
        interval = poll_interval(dev.get("interval"))
        deadline = max_wait if max_wait is not None else int(dev.get("expires_in") or 600)
        waited = 0
        while True:
            if waited > deadline:
                raise LoginError("the code expired before it was approved; run login again")
            sleep(interval)
            waited += interval
            status, body = http.post_form(f"{base}/oauth/token",
                                          {"grant_type": GRANT, "device_code": dev["device_code"]})
            error = body.get("error")
            if status == 200 and isinstance(body.get("access_token"), str):
                break
            if error == "authorization_pending":
                continue
            if error == "slow_down":
                interval += SLOW_DOWN_STEP
                continue
            if error == "access_denied":
                raise LoginError("the login was denied")
            if error == "expired_token":
                raise LoginError("the code expired before it was approved; run login again")
            raise LoginError(f"login failed ({error or 'HTTP ' + str(status)})")
        token, proxy = body["access_token"], body.get("proxy_url")
        if not isinstance(proxy, str) or not proxy:
            raise LoginError("the dashboard sent no proxy URL; ask an admin to set proxy_public_url")
        require_secure(proxy, "proxy URL")
        shown = f"ANTHROPIC_BASE_URL={proxy}, ANTHROPIC_CUSTOM_HEADERS=X-CC-Token: {token_prefix(token)}_..."
        if no_write:
            out(f"Signed in (workspace {body.get('workspace', '?')}). Not written (--no-write): {shown}")
            return 0
        write_atomic(path, merge_settings(current, proxy, token))
        out(f"Signed in (workspace {body.get('workspace', '?')}). Wrote env.ANTHROPIC_BASE_URL and "
            f"env.ANTHROPIC_CUSTOM_HEADERS to {path}: {shown}")
        pin_runtime_keys(http, base, Path(config).expanduser() if config else DEFAULT_CONFIG.expanduser(), out)
        return 0
    except LoginError as e:
        out(f"login failed: {e}")
        return 1
    except OSError as e:
        out(f"login failed: cannot write settings ({type(e).__name__})")
        return 1


# ── checkpoint status | clear (C3 R3 cache recovery, CR21 / CR22) ──


def _pg_checkpoint_counts(dsn: str, namespace: str) -> dict:
    from context_compiler.checkpoint_pg import stored_counts
    return stored_counts(dsn, namespace, int(time.time()))


def _pg_checkpoint_clear(dsn: str, namespace: str, workspace: Optional[str]) -> int:
    from context_compiler.checkpoint_pg import clear_store
    return clear_store(dsn, namespace, workspace)


def _checkpoint_dsn(dsn: Optional[str]) -> str:
    return (dsn or os.environ.get("CC_PROXY_DSN") or "").strip()


def checkpoint_status(store: str, directory: Optional[str], dsn: Optional[str], namespace: str, as_json: bool,
                      out=print) -> int:
    """The checkpoint's sizes and counts, read without the key: the local file store (default; read even while a
    proxy holds it) or the shared Postgres store. Never prints a key, a DSN, an id or content."""
    if store == "postgres":
        dsn = _checkpoint_dsn(dsn)
        if not dsn:
            out("checkpoint status: the shared store needs --dsn or CC_PROXY_DSN")
            return 2
        try:
            info = _pg_checkpoint_counts(dsn, namespace)
        except Exception as e:
            out(f"checkpoint status: the database could not be read ({type(e).__name__})")
            return 1
        out(json.dumps(info, indent=2) if as_json else
            f"Shared checkpoint store (namespace {namespace}): {info['conversations']} conversation(s), "
            f"{info['pins']} pin(s), {info['conversations_expired']} expired, {info['workspaces']} workspace(s)")
        return 0
    from context_compiler import _core
    from context_compiler.checkpoint import default_dir
    path = Path(directory).expanduser() if directory else default_dir()
    raw = _core.checkpoint_inspect_file(str(path), int(time.time()))
    if not raw:
        out(f"checkpoint status: {path} could not be read")
        return 1
    info = json.loads(raw)
    if as_json:
        out(json.dumps({"store": "file", "dir": str(path), **info}, indent=2))
        return 0
    if not info["exists"]:
        out(f"No checkpoint store at {path}")
        return 0
    line = (f"Checkpoint store {path}: {info['conversations']} conversation(s), {info['pins']} pin(s), "
            f"{info['conversations_expired']} expired; snapshot {info['snapshot_bytes']:,} B, "
            f"journal {info['journal_bytes']:,} B")
    if info["locked"]:
        line += "; in use by a running proxy"
    if info["records_unreadable"] or info["quarantined_files"]:
        line += (f"; {info['records_unreadable']} unreadable place(s), {info['quarantined_files']} quarantined "
                 "file(s)")
    if info["compats"] > 1:
        line += f"; {info['compats']} compiler versions (older pins are dropped at the next start)"
    out(line)
    return 0


def checkpoint_clear(store: str, directory: Optional[str], dsn: Optional[str], namespace: str, yes: bool,
                     yes_shared: bool, workspace: Optional[str], out=print, ask=None) -> int:
    """Empty the checkpoint (restarted proxies then start cold). Local: removes the store files after confirmation
    (`--yes` skips it); refused while a proxy holds the store. Shared: only with `--yes-delete-shared` and the
    replicas' key in CC_CHECKPOINT_KEY(_FILE), deleting the namespace's rows (one workspace with `--workspace`)."""
    if store == "postgres":
        if not yes_shared:
            out("checkpoint clear: the shared store is cleared only with --yes-delete-shared "
                "(every replica's conversations then start cold)")
            return 2
        from context_compiler.checkpoint import load_key
        key_hex, reason = load_key("postgres")
        if key_hex is None:
            out(f"checkpoint clear: needs the replicas' checkpoint key in CC_CHECKPOINT_KEY or CC_CHECKPOINT_KEY_FILE "
                f"({reason})")
            return 2
        dsn = _checkpoint_dsn(dsn)
        if not dsn:
            out("checkpoint clear: the shared store needs --dsn or CC_PROXY_DSN")
            return 2
        try:
            n = _pg_checkpoint_clear(dsn, namespace, workspace or None)
        except Exception as e:
            out(f"checkpoint clear: the database could not be cleared ({type(e).__name__})")
            return 1
        scope = f"workspace {workspace}" if workspace else f"namespace {namespace}"
        out(f"Deleted {n} conversation(s) of the shared checkpoint ({scope}).")
        return 0
    from context_compiler import _core
    from context_compiler.checkpoint import default_dir
    path = Path(directory).expanduser() if directory else default_dir()
    if not path.is_dir():
        out(f"No checkpoint store at {path}: nothing to clear")
        return 0
    if not yes:
        try:
            answer = (ask or input)(f"Delete the compile checkpoint in {path}? Restarted proxies then start cold. [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            out("Not cleared.")
            return 1
    code = _core.checkpoint_clear_file(str(path))
    if code.startswith("ok:"):
        out(f"Cleared {path} ({code[3:]} file(s) removed).")
        return 0
    if code == "locked":
        out(f"checkpoint clear: {path} is in use by a running proxy; stop it first")
        return 1
    out(f"checkpoint clear: failed ({code})")
    return 1


def _app_schema(conn) -> Optional[str]:
    """The schema holding the app's tables (cc_workspaces), when exactly one does."""
    rows = conn.execute("""SELECT n.nspname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                           WHERE c.relname = 'cc_workspaces' AND c.relkind IN ('r', 'p')""").fetchall()
    return rows[0][0] if len(rows) == 1 else None


def _tables_not_owned_by(conn, schema: str, role: str) -> list:
    """The cc_ tables of `schema` whose owner is not `role` (RLS SECURITY DEFINER helpers run as the app role)."""
    rows = conn.execute(r"""SELECT tablename FROM pg_tables WHERE schemaname = %s AND tablename LIKE 'cc\_%%'
                           AND tableowner <> %s ORDER BY tablename""", (schema, role)).fetchall()
    return [r[0] for r in rows]


def db_audit_verify(dsn: str, *, as_json: bool = False, out=print) -> int:
    """`db audit-verify`: walk the audit log's hash chains (audit_chain.verify). Prints the first broken link (chain, row
    id, sequence number, reason code; never row contents) and the head export to keep somewhere outside the database.
    Exit 0 intact, 1 broken, 2 could not run."""
    from context_compiler import audit_chain
    try:
        import psycopg
    except ImportError:
        out("db audit-verify: needs psycopg (pip install agentqila[postgres])")
        return 2
    if not dsn:
        out("db audit-verify: no database (set --dsn or CC_METRICS_DSN)")
        return 2
    try:
        with psycopg.connect(dsn) as conn:
            res = audit_chain.verify(conn)
    except Exception as e:
        out(f"db audit-verify: failed ({type(e).__name__})")
        return 2
    if as_json:
        out(json.dumps(res, sort_keys=True, default=str))
        return 0 if res["status"] in ("ok", "not_enabled") else 1
    if res["status"] == "not_enabled":
        out("audit chain: not enabled in this database yet (the schema step has not run)")
        return 0
    for c in res["chains"]:
        mark = "BROKEN" if c["broken"] else "ok"
        out(f"  chain {c['chain'] or '(install)'!s}: {c['rows']} rows verified, head seq {c['seq']}  [{mark}]")
    pre = res.get("unchained_prefix")
    if pre:
        out(f"  rows from before the chain: {pre['rows_now']} (recorded {pre['rows_recorded']}); they are NOT verified")
    if res["status"] == "ok":
        out("audit chain: intact. Keep this head export outside the database to detect a rewrite later:")
        for line in (res.get("head_export") or {}).get("lines", []):
            out("  " + line)
        out(f"  digest {(res.get('head_export') or {}).get('digest', '')}")
        return 0
    fb = res["first_break"]
    out(f"audit chain: BROKEN at chain {fb['chain']!r} row id {fb['id']} seq {fb['seq']}: {fb['reason']}")
    return 1


def db_audit_protect(dsn: str, app_roles: list, yes: bool = False, out=print) -> int:
    """`db audit-protect`: revoke UPDATE, DELETE and TRUNCATE on the audit table from the application roles (audit_chain.
    protect). Run as the table's owner or a superuser. A dry run (rolled back) unless `yes`."""
    from context_compiler import audit_chain
    try:
        import psycopg
    except ImportError:
        out("db audit-protect: needs psycopg (pip install agentqila[postgres])")
        return 2
    if not dsn:
        out("db audit-protect: no database (set --dsn or CC_ADMIN_DSN)")
        return 2
    try:
        with psycopg.connect(dsn) as conn:
            res = audit_chain.protect(conn, tuple(app_roles))
            conn.commit() if yes else conn.rollback()
    except Exception as e:
        out(f"db audit-protect: failed ({type(e).__name__})")
        return 2
    out(f"{'Applied' if yes else 'Would apply (dry run, nothing changed; add --yes)'}: no UPDATE/DELETE/TRUNCATE on "
        f"cc_audit_log for {', '.join(res['revoked_from']) or 'no role'}")
    if res["owner_roles"]:
        out(f"  not protected: {', '.join(res['owner_roles'])} owns the table and can always grant itself the privilege back; "
            "use a separate owner role (docs/security.md, Audit log)")
    return 0


def db_erase_workspace(dsn: str, workspace: str, include_ledger: bool = False, yes: bool = False, out=print) -> int:
    """Delete one workspace's recorded activity (context_compiler.workspace_erase): a dry run that shows the row counts
    unless `yes`. Use the database owner's DSN (a tenant-role session cannot see other workspaces' rows)."""
    from context_compiler import workspace_erase
    try:
        import psycopg
    except ImportError:
        out("db erase-workspace: needs psycopg (pip install agentqila[postgres])")
        return 2
    if not dsn:
        out("db erase-workspace: no database (set --dsn or CC_METRICS_DSN)")
        return 2
    try:
        with psycopg.connect(dsn) as conn:
            counts = workspace_erase.erase_workspace_data(conn, workspace, include_ledger=include_ledger,
                                                          dry_run=not yes)
    except ValueError as e:
        out(f"db erase-workspace: {e}")
        return 2
    except Exception as e:
        out(f"db erase-workspace: failed ({type(e).__name__})")
        return 1
    for table, n in counts.items():
        if n:
            out(f"  {table}: {n}")
    total = sum(n or 0 for n in counts.values())
    out(f"{'Deleted' if yes else 'Would delete (dry run, nothing changed; add --yes)'}: {total} row(s) of {workspace}.")
    return 0


def db_setup_roles(admin_dsn: str, app_role: Optional[str], app_dsn: Optional[str], schema: Optional[str] = None,
                   out=print) -> int:
    """Set up the database tenant role once as a privileged user (C3 R3 SO23): create `cc_tenant`, grant it to the
    dashboard's login role (`--app-role`, else the user of `--dsn` / CC_METRICS_DSN) and apply the tenant policies and
    grants (rls.ensure_roles) in the app's schema (`--schema`, else the one schema holding the cc_ tables; never the
    admin session's own search_path). Run it against the dashboard's database; DSNs are never printed."""
    from context_compiler import rls
    try:
        import psycopg
        from psycopg.conninfo import conninfo_to_dict
    except ImportError:
        out("db setup-roles: needs psycopg (pip install agentqila[postgres])")
        return 2
    role = app_role
    if not role:
        dsn = app_dsn or os.environ.get("CC_METRICS_DSN", "")
        try:
            role = conninfo_to_dict(dsn).get("user") if dsn else None
        except Exception:
            role = None
    if not role:
        out("db setup-roles: name the dashboard's database user with --app-role (or --dsn / CC_METRICS_DSN)")
        return 2
    try:
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            schema = schema or _app_schema(conn)
            if not schema:
                out("db setup-roles: no single schema holds the cc_ tables here; name it with --schema")
                return 2
            result = rls.ensure_roles(conn, member=role, schema=schema)
            foreign = _tables_not_owned_by(conn, schema, role)
    except rls.RoleSetupError as e:
        out(f"db setup-roles: {e}")
        return 1
    except Exception as e:
        out(f"db setup-roles: failed ({type(e).__name__})")
        return 1
    state = "applied" if result["applied"] else "already in place"
    out(f"Tenant role {rls.TENANT_ROLE} granted to {role}; policies and grants on {result['tables']} table(s) in "
        f"schema {schema} {state}.")
    if result["unclassified"]:
        out(f"Tables not in the tenancy inventory (no tenant grant): {', '.join(result['unclassified'])}")
    if foreign:
        shown = ", ".join(foreign[:5]) + (f" and {len(foreign) - 5} more" if len(foreign) > 5 else "")
        out(f"Warning: {role} does not own {len(foreign)} cc_ table(s) in {schema} ({shown}). The tenant helper "
            f"functions are owned by {role} and read these tables with its rights, so row-level security only holds "
            f"when {role} owns them: run the dashboard's migrations as {role}, or ALTER TABLE ... OWNER TO {role}.")
    return 0


def capabilities_cli(command, capability_id=None, as_json=False, kind=None, file=None, out=None) -> int:
    """`capabilities list [--kind K] [--json]` and `capabilities explain <id> [--json]`: the state of every capability id
    and the level and rule that decided it (evaluated in Rust). `--file` evaluates a capabilities file as the install
    level first (a dry run; nothing is written). Plugins of the entry-point group are registered first."""
    out = out or sys.stdout
    from context_compiler import capabilities
    if file:
        audit = capabilities.load_file(file)
        if not audit["ok"]:
            codes = ", ".join(sorted({i["code"] for i in audit["issues"]}))
            print(f"capabilities file refused ({codes}); nothing applied", file=sys.stderr)
            return 1
    capabilities.discover_plugins()
    if command == "explain":
        row = capabilities.explain(capability_id or "")
        if "error" in row:
            print(f"{row.get('id')}: not a capability id ({row['error']})", file=sys.stderr)
            return 2
        if as_json:
            out.write(json.dumps(row, indent=2) + "\n")
        else:
            note = "" if row["known"] else " [not a known id: the rules still apply to it]"
            out.write(row["why"] + note + "\n")
        return 0
    rows = [r for r in capabilities.list_all() if not kind or r["kind"] == kind]
    if as_json:
        out.write(json.dumps({"capabilities": rows}, indent=2) + "\n")
        return 0
    width = max([len(r["id"]) for r in rows] + [2])
    out.write("ID".ljust(width) + "  STATE  DECIDED BY             ENFORCED\n")
    for r in rows:
        by = "default" if r["level"] == "default" else f"{r['level']} {r['rule']}" + (f" {r['pattern']}" if r.get("pattern") else "")
        where = r["enforced_at"] if r["enforced"] else "registered only"
        out.write(r["id"].ljust(width) + "  " + ("on " if r["enabled"] else "off") + "    " + by.ljust(21) + "  " + where + "\n")
    return 0


def features_cli(command, feature_id=None, as_json=False, shared=False, out=None) -> int:
    """`features list [--json]`, `features explain <id> [--json]` and `features docs`: the Feature Map (Rust,
    cc-policy::features) resolved for this install. `capabilities` remains for the older id switchboard."""
    out = out or sys.stdout
    from context_compiler import features
    if command == "docs":
        from context_compiler import _core
        out.write(_core.feature_docs_markdown())
        return 0
    inp = features.state_input(shared, os.environ)
    if command == "explain":
        row = features.explain(feature_id or "", inp)
        if not row.get("ok"):
            print(f"{feature_id}: not a feature id (see `agentqila features list`)", file=sys.stderr)
            return 2
        if as_json:
            out.write(json.dumps(row, indent=2) + "\n")
            return 0
        f, st = row["feature"], row["state"]
        cat = f.get("catalog") or {}
        out.write(f"{f['name']} ({f['id']})\n")
        out.write(f"  pillar {f['category']}, edition {f['edition']}, fresh install {'on' if f['default_on'] else 'off'}"
                  f"{'' if f['switchable'] else ' (core: not switchable)'}\n")
        out.write(f"  state: {'on' if st['enabled'] else 'off'}" + (f" ({st['reason']})" if st["reason"] else "") + "\n")
        for k, label in (("on", "On"), ("off", "Off"), ("cost", "Cost")):
            if cat.get(k):
                out.write(f"  {label}: {cat[k]}\n")
        for k, label in (("requires", "Needs"), ("settings", "Settings"), ("nav", "Pages"), ("routes", "Routes")):
            if f.get(k):
                out.write(f"  {label}: {', '.join(f[k])}\n")
        if f.get("kill_switch"):
            out.write(f"  Kill switch: {f['kill_switch']}\n")
        if row["dependents"]:
            out.write(f"  Needed by: {', '.join(row['dependents'])}\n")
        return 0
    table = {r["id"]: r for r in features.feature_map()["features"]}
    rows = [(table[st["id"]], st) for st in features.states(inp)]
    if as_json:
        out.write(json.dumps({"features": [{**t, "state": st} for t, st in rows]}, indent=2) + "\n")
        return 0
    width = max(len(t["id"]) for t, _ in rows)
    out.write("ID".ljust(width) + "  PILLAR         EDITION     STATE  WHY\n")
    for t, st in rows:
        state = "on " if st["enabled"] else "off"
        out.write(t["id"].ljust(width) + "  " + t["category"].ljust(13) + "  " + t["edition"].ljust(10) + "  " + state + "    " + st["reason"] + "\n")
    return 0


def features_switch_cli(command, feature_id, as_json=False, shared=False, yes=False, dsn=None, scope="instance", out=None) -> int:
    """`features plan|enable|disable <id>`: the dependency preview of an admin switch and, with `--yes`, the switch itself.
    The plan is Rust (cc-policy::feature_control). Applying writes the audit row FIRST and stops if that fails; settings are
    written through the instance settings registry (an environment lock refuses), a narrowing as a `cc_feature_state` row.
    A shared install's risky switch needs a second approver: use the dashboard. Exit 0 ok, 1 blocked or failed, 2 usage."""
    out = out or sys.stdout
    from context_compiler import feature_control as fc
    from context_compiler import features
    from context_compiler import instance_settings as iset
    desired = {"enable": "on", "disable": "off", "plan": "on"}.get(command, "on")
    if command == "plan" and feature_id and ":" in feature_id:  # `plan judges_rules:off`
        feature_id, desired = feature_id.rsplit(":", 1)
    dsn = (dsn or os.environ.get("CC_METRICS_DSN") or "").strip()
    conn = None
    off: dict = {}
    if dsn:
        try:
            import psycopg
            conn = psycopg.connect(dsn)
            iset.ensure_schema(conn)
            iset.set_snapshot(iset.load_all(conn))
            off = fc.system_narrowings(conn) if conn.execute("SELECT to_regclass('cc_feature_state')").fetchone()[0] else {}
        except Exception as e:
            print(f"features {command}: the database could not be read ({type(e).__name__}); using the environment and defaults", file=sys.stderr)
            conn = None
    inp = features.state_input_with(shared, os.environ, off)
    plan = features.plan(feature_id or "", desired, scope, inp, os.environ)
    if as_json:
        out.write(json.dumps(plan, indent=2) + "\n")
    else:
        out.write(f"{plan.get('name') or feature_id}: switch {desired} ({scope})\n")
        for b in plan.get("blocks", []):
            out.write(f"  BLOCKED [{b['code']}]: {b['message']}\n")
        for c in plan.get("cascades", []):
            out.write(f"  {'also turns on' if c['action'] == 'enable' else 'will stop'}: {c['name']} ({c['reason']})\n")
        for w in plan.get("writes", []):
            out.write("  writes: " + (f"{w['name']} = {w['value']}" if w["kind"] == "setting" else f"narrowing of {w['feature_id']} at {w['scope_kind']}") + "\n")
        if plan.get("noop"):
            out.write("  nothing to do: already in that state\n")
        for cq in plan.get("consequences", []):
            out.write(f"  RISKY: {cq['name']}: {cq['on']} Cost: {cq['cost']}\n")
    if not plan.get("ok"):
        return 1 if plan.get("blocks") else 2
    if command == "plan" or plan.get("noop"):
        return 0
    if not yes:
        out.write("Dry run, nothing changed. Add --yes to apply.\n")
        return 0
    if plan.get("needs_approval") and shared:
        print("features: this switch is risky and needs a second approver on a shared install; use the dashboard (Admin > Features).", file=sys.stderr)
        return 1
    if conn is None:
        print("features: applying needs the database (set --dsn or CC_METRICS_DSN)", file=sys.stderr)
        return 1
    actor = "cli:" + (os.environ.get("USERNAME") or os.environ.get("USER") or "operator")
    try:
        detail = json.dumps({"feature": plan["id"], "desired": plan["desired"], "scope": scope, "writes": plan["writes"], "risky": plan["risky"],
                             "approval": "confirmation", "actor": actor}, sort_keys=True)[:4000]
        from context_compiler import audit_chain
        audit_chain.append(conn, action="feature.set", resource_id=plan["id"][:255], user_agent="cli", detail=detail, actor=actor)
        conn.commit()  # the audit row is durable BEFORE anything changes
    except Exception as e:
        print(f"features: the change could not be audit-logged ({type(e).__name__}), so it was not applied", file=sys.stderr)
        return 1
    try:
        for w in plan["writes"]:
            if w["kind"] == "setting":
                iset.save(conn, w["name"], w["value"], actor)
        rid = fc.new_id()
        fc.create_request(conn, plan, scope_kind="system", scope_id="", org_id="", workspace_id=None, actor=actor, state="applied", approval_code="confirmation")
        fc.apply_scope_writes(conn, plan["writes"], scope_id="", org_id="", workspace_id=None, actor=actor, source_request=rid)
        conn.commit()
    except Exception as e:
        conn.rollback()
        print(f"features: the change could not be stored ({type(e).__name__})", file=sys.stderr)
        return 1
    out.write("Applied.\n")
    return 0


def connectors_presets_cli(command, preset_id=None, sets=None, name=None, as_json=False, dsn=None, out=None) -> int:
    """`connectors presets list|show|create`: the ready-made connector gallery (Rust, cc-integrations presets). `create` builds
    the config from `--set key=value` pairs (secret fields take references such as env:NAME, never values), validates it the
    way the dashboard does, writes the audit row FIRST and then the connector (disabled: enable it in Admin > Integrations
    after Test). Exit 0 ok, 1 refused, 2 usage."""
    out = out or sys.stdout
    from context_compiler import integrations_core as core
    gallery = core.schema()["presets"]
    if command == "list":
        if as_json:
            out.write(json.dumps([{k: p[k] for k in ("id", "title", "family", "kind", "tested")} for p in gallery], indent=2) + "\n")
            return 0
        w = max(len(p["id"]) for p in gallery)
        for p in gallery:
            out.write(p["id"].ljust(w) + "  " + p["family"].ljust(10) + "  " + p["tested"].ljust(14) + "  " + p["title"] + "\n")
        return 0
    p = next((x for x in gallery if x["id"] == preset_id), None)
    if p is None:
        print(f"connectors presets: no preset {preset_id!r}; try `connectors presets list`", file=sys.stderr)
        return 2
    if command == "show":
        if as_json:
            out.write(json.dumps(p, indent=2) + "\n")
            return 0
        out.write(f"{p['title']} ({p['id']}): {p['sends']}\n  data: {p['data_note']}\n  kind: {p['kind']}   tested: {p['tested']}   docs: {p['docs']}\n  you supply:\n")
        for a in p["asks"]:
            out.write(f"    {a['name']}{'*' if a['required'] else ''} ({a['type']}{', default ' + a['default'] if a['default'] else ''}): {a['help']}\n")
        return 0
    values = {}
    for kv in sets or ():
        if "=" not in kv:
            print(f"connectors presets: --set wants key=value, got {kv!r}", file=sys.stderr)
            return 2
        k, v = kv.split("=", 1)
        values[k.strip()] = v
    built = core.op("preset_build", {"id": preset_id, "values": values})
    if built["ok"]:
        v = core.op("validate", {"kind": built["kind"], "config": built["config"], "scope": "org", "shared": core.shared_mode(), "failure_mode": built["failure_mode"]})
        errs = [] if v["ok"] else v["errors"]
    else:
        errs = built["errors"]
    if errs:
        for e in errs:
            print(f"  {e['field']}: {e['message']}", file=sys.stderr)
        return 1
    dsn = (dsn or os.environ.get("CC_METRICS_DSN") or "").strip()
    if not dsn:
        print("connectors presets create: needs the database (set --dsn or CC_METRICS_DSN)", file=sys.stderr)
        return 1
    from context_compiler import catalog
    from context_compiler import integrations_store as st
    actor = "cli:" + (os.environ.get("USERNAME") or os.environ.get("USER") or "operator")
    try:
        import psycopg
        with psycopg.connect(dsn) as conn:
            a = core.op("audit", {"op": "create", "kind": built["kind"], "connector_id": "", "changed": []})
            from context_compiler import audit_chain
            audit_chain.append(conn, action=a["action"], resource_id=built["kind"], user_agent="cli", detail=a["detail"], actor=actor)
            conn.commit()  # the audit row is durable BEFORE the connector exists
            row = st.create(conn, {"kind": built["kind"], "name": name or p["title"], "scope": "org", "config": built["config"], "failure_mode": built["failure_mode"]},
                            org_id=catalog.ORG_DEFAULT, actor=actor, shared=core.shared_mode(), workspace_ok=lambda ws: False)
            conn.commit()
    except st.ConnectorError as e:
        print(f"connectors presets create: refused ({e.code})", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"connectors presets create: could not be stored ({type(e).__name__})", file=sys.stderr)
        return 1
    out.write(f"Created {row['connector_id']} (disabled). Test and enable it in Admin > Integrations.\n")
    return 0


def _doctor_provider_key_note(args) -> None:
    """`cc up` started a proxy but no provider key is visible here: say what to export (a warning; it never changes the exit code)."""
    if getattr(args, "json", False):
        return
    try:
        from context_compiler import local_stack
        stack = local_stack.discover()
        warn = local_stack.provider_key_warning(home=local_stack.default_home()) if stack and stack.get("proxy") else None
    except Exception:  # noqa: BLE001 - a hint must never break the doctor
        return
    if warn:
        print("WARNING: " + warn, file=sys.stderr)


def doctor_cli(args) -> int:
    """`agentqila doctor`: read-only checks, exit 0 / 1 (warnings) / 2 (failures). The facts are gathered in
    context_compiler.doctor; the verdicts and the exit code are Rust (cc-scale doctor)."""
    project = Path(getattr(args, "project_dir", None) or ".")
    if getattr(args, "fix", False):  # the setup checks (Rust) and their fixes; without --yes nothing changes
        from context_compiler import doctor
        return doctor.run_fix(yes=bool(getattr(args, "yes", False)), as_json=bool(args.json), project_dir=project)
    if not args.install and (args.wiring or (project / ".cc" / "init.json").is_file()):
        # a project wired by `cc init` (or --wiring): is the wiring right? (context_compiler.wiring_doctor; verdicts in Rust)
        from context_compiler import wiring_doctor
        rc = wiring_doctor.run({"project_dir": str(project), "mode": args.wiring_mode, "json": args.json})
        _doctor_provider_key_note(args)
        return rc
    from context_compiler import doctor, local_stack
    stack = local_stack.discover()  # the stack `cc up` started: check THAT one, not whatever sits on the default ports
    rc = doctor.doctor_cli(as_json=args.json, only=args.only.split(",") if args.only else None, mode=args.mode,
                           proxy_url=args.proxy_url or (stack or {}).get("proxy"),
                           dashboard_url=args.dashboard_url or (stack or {}).get("dashboard"), dsn=args.dsn,
                           network=args.network, tls_terminated=args.tls_terminated, backup_dir=args.backup_dir)
    _doctor_provider_key_note(args)
    return rc


def db_rollup_backfill(dsn: str, chunk_hours: int = 6, timeout_ms: int = 20000) -> int:
    """`agentqila db rollup-backfill`: roll every hour of cc_trace_steps into the rollup tables (reads the
    source in hour chunks under statement timeouts; writes only the rollup tables)."""
    if not dsn:
        print("a database DSN is needed: --dsn or CC_METRICS_DSN", file=sys.stderr)
        return 2
    import psycopg
    from context_compiler.dashboard import rollup
    with psycopg.connect(dsn) as conn:
        rollup.ensure_schema(conn)
        out = rollup.backfill(conn, chunk_hours=chunk_hours, timeout_ms=timeout_ms,
                              progress=lambda m: print(m, flush=True))
    print("rollup backfill:", "skipped (another process holds the lock)" if out.get("skipped")
          else f"{out['hours']} hours in {out['seconds']} s")
    return 0


def db_migrate(dsn: str, mode: str, *, as_json: bool = False, app_role: Optional[str] = None) -> int:
    """`agentqila db migrate --status | --plan | --apply` (migrations.py). `--status` and `--plan` are read
    only (exit 0 up to date, 1 `--apply` has work, 2 refused: the database is newer than this build, or no database);
    `--apply` builds the whole schema and records its version, as a role that may create and alter tables (exit 0
    done, 2 refused or failed). The DSN is never printed."""
    import json as _json
    from context_compiler import migrations
    if not dsn:
        print("a database DSN is needed: --dsn or CC_METRICS_DSN", file=sys.stderr)
        return 2
    try:
        if mode == "apply":
            out = migrations.apply(dsn)
            if as_json:
                print(_json.dumps(out))
            else:
                print(f"schema version {out['to']} (was {out['from'] if out['from'] is not None else 'not recorded'}); "
                      f"applied: {', '.join(str(v) for v in out['applied']) or 'nothing, already current'}; "
                      f"cc_llm_usage idem_key index: {out.get('idem_index')}; tenant policies: "
                      f"{out['rls'].get('skipped') and 'skipped' or ('applied' if out['rls'].get('applied') else 'already in place')}")
            return 0
        st = migrations.status(dsn)
    except migrations.SchemaVersionError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    except Exception as e:  # noqa: BLE001 - the message can carry the DSN
        print(f"migrate failed: {type(e).__name__}", file=sys.stderr)
        return 2
    if as_json:
        print(_json.dumps(st))
    elif mode == "plan":
        if st["action"] == "refuse_newer":
            print(f"nothing to apply: the database is at version {st['db_version']}, newer than this build "
                  f"({st['code_version']}); this build does not start on it")
        elif not st["pending"]:
            print(f"nothing to apply: the database is at version {st['db_version']}, as this build")
        else:
            print(f"--apply would record, in order (database at "
                  f"{st['db_version'] if st['db_version'] is not None else 'no recorded version'}):")
            for m in st["pending"]:
                print(f"  {m['version']}: {m['description']}")
    else:
        print(f"database schema version: {st['db_version'] if st['db_version'] is not None else 'not recorded'}")
        print(f"this build: schema version {st['code_version']}, app {st['app_version']}")
        print(f"start-up DDL (CC_SCHEMA_AUTO_MIGRATE): {'on' if st['auto_migrate'] else 'off'}")
        print(f"state: {st['action']}" + (f" ({len(st['pending'])} step(s) for --apply)" if st["pending"] else ""))
        for r in st["applied"]:
            print(f"  {r['version']}: applied {r['applied_at']} by {r['applied_by']} (app {r['app_version']}) {r['description']}")
    return 2 if st["action"] == "refuse_newer" else (1 if st["pending"] else 0)


def config_cli(args) -> int:
    """`aq profile check|show` (and its deprecated alias `config`). Prints issue codes and field names only, never file contents."""
    from context_compiler import client_profiles

    if args.config_command == "check":
        try:
            text = Path(args.file).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            print("refused: file_unreadable")
            return 2
        audit = client_profiles.check_text(text)
        if audit.get("ok"):
            print("ok")
            return 0
        for i in audit.get("issues", []):
            print(" ".join(str(i[k]) for k in ("code", "client", "field") if i.get(k)))
        return 2
    prof = client_profiles.effective().get("clients", {}).get(args.client)
    if prof is None:
        print(f"unknown client: {args.client}")
        return 1
    print(json.dumps(prof, indent=2, sort_keys=True))
    return 0


def main(argv=None) -> int:
    from context_compiler.versioning import describe

    p = argparse.ArgumentParser(prog="agentqila")
    p.add_argument("--version", action="version", version=f"agentqila {describe()}")
    sub = p.add_subparsers(dest="command", required=True)
    tel = sub.add_parser("telemetry", help="telemetry governance")
    tsub = tel.add_subparsers(dest="telemetry_command", required=True)
    ds = tsub.add_parser("datasheet", help="print the telemetry data sheet (what may leave this machine)")
    ds.add_argument("--format", choices=("md", "json"), default="md")
    ds.add_argument("--output", help="write to this file (UTF-8, LF) instead of stdout")
    lg = sub.add_parser("login", help="sign in to a dashboard and point Claude Code at the proxy")
    lg.add_argument("--dashboard", required=True, help="the dashboard URL, e.g. https://cc.example.com")
    lg.add_argument("--settings", help="Claude Code user settings file (default ~/.claude/settings.json)")
    lg.add_argument("--no-write", action="store_true", help="sign in but do not write the settings file")
    lg.add_argument("--config", help="cc.config.json to pin the embedded-runtime keys in (default ~/.cc.config.json)")
    ini = sub.add_parser("init", help="wire this machine and project to a dashboard (shows a diff first; --undo reverses it)")
    from context_compiler import wiring
    wiring.add_arguments(ini)
    ad = sub.add_parser("adopt", help="wire one framework or client (Claude Code, Codex, LangChain, CrewAI, ...): list, plan, "
                                      "apply, verify, undo")
    from context_compiler import adopters
    adopters.add_arguments(ad)
    rk = sub.add_parser("runtime-key", help="embedded-runtime signing keys (dashboard operators)")
    rksub = rk.add_subparsers(dest="runtime_key_command", required=True)
    ri = rksub.add_parser("init", help="write a new signing key file (never printed)")
    ri.add_argument("--name", default="main", help="key file name part (default main)")
    ri.add_argument("--dir", help="directory (default CC_RUNTIME_SECRETS_DIR)")
    ck = sub.add_parser("checkpoint", help="the proxy's compile checkpoint (restart recovery)")
    cksub = ck.add_subparsers(dest="checkpoint_command", required=True)
    for name, text in (("status", "sizes and counts (no key needed)"), ("clear", "delete the stored checkpoint")):
        c = cksub.add_parser(name, help=text)
        c.add_argument("--store", choices=("file", "postgres"),
                       default=(os.environ.get("CC_CHECKPOINT_STORE") or "").strip().lower() or "file",
                       help="file (local mode, default) or postgres (shared mode)")
        c.add_argument("--dir", help="the local store (default CC_CHECKPOINT_DIR or ~/.context-compiler/checkpoint)")
        c.add_argument("--dsn", help="shared store: the proxy's database (default CC_PROXY_DSN; never printed)")
        c.add_argument("--namespace", default="proxy", help="shared store namespace (default proxy)")
        if name == "status":
            c.add_argument("--json", action="store_true", help="print JSON")
        else:
            c.add_argument("--yes", action="store_true", help="local store: do not ask")
            c.add_argument("--yes-delete-shared", action="store_true",
                           help="shared store: required to delete rows (needs the checkpoint key too)")
            c.add_argument("--workspace", help="shared store: delete one workspace's rows only")
    cp = sub.add_parser("capabilities", help="what is switched on or off: providers, frameworks, gateways, passes, pages")
    cpsub = cp.add_subparsers(dest="capabilities_command", required=True)
    cl = cpsub.add_parser("list", help="every capability id with its state and what decided it")
    cl.add_argument("--kind", choices=("provider", "framework", "protocol", "gateway", "pass", "ui", "connector", "plugin"))
    ce = cpsub.add_parser("explain", help="the state of one id and the level and rule that decided it")
    ce.add_argument("capability_id", help="for example provider:deepseek")
    for c in (cl, ce):
        c.add_argument("--json", action="store_true", help="print JSON")
        c.add_argument("--file", help="evaluate this capabilities file as the install level (a dry run)")
    cn = sub.add_parser("connectors", help="connectors: the ready-made preset gallery (Splunk, Datadog, Slack, PagerDuty, ...)")
    cnsub = cn.add_subparsers(dest="connectors_command", required=True)
    cp_ = cnsub.add_parser("presets", help="list, show or create a connector from a preset")
    cpsub = cp_.add_subparsers(dest="presets_command", required=True)
    pl = cpsub.add_parser("list", help="every preset")
    ps = cpsub.add_parser("show", help="one preset: what it sends and what you supply")
    ps.add_argument("preset_id")
    pc = cpsub.add_parser("create", help="create a (disabled) connector from a preset")
    pc.add_argument("preset_id")
    pc.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", help="a value the preset asks for; secrets as env:NAME or file:/path")
    pc.add_argument("--name", help="the connector's name (default: the preset's title)")
    pc.add_argument("--dsn", help="the database (default CC_METRICS_DSN)")
    for c in (pl, ps):
        c.add_argument("--json", action="store_true", help="print JSON")
    fp = sub.add_parser("features", help="the Feature Map: every optional feature, its pillar, edition and state (alias: capabilities)")
    fpsub = fp.add_subparsers(dest="features_command", required=True)
    fl = fpsub.add_parser("list", help="every feature with its pillar, edition and whether it is on")
    fe = fpsub.add_parser("explain", help="one feature: what it does, costs, needs and owns")
    fe.add_argument("feature_id", help="for example judges_rules")
    fd = fpsub.add_parser("docs", help="print the generated reference page (docs-site/docs/reference/features.md)")
    for name, helptext in (("plan", "preview a switch: what else turns on or stops, what blocks it (use <id> or <id>:off)"),
                           ("enable", "turn a feature on (dry run unless --yes)"), ("disable", "turn a feature off (dry run unless --yes)")):
        sp = fpsub.add_parser(name, help=helptext)
        sp.add_argument("feature_id", help="for example judges_rules")
        sp.add_argument("--json", action="store_true", help="print JSON")
        sp.add_argument("--shared", action="store_true", help="evaluate as a shared (hosted) install")
        sp.add_argument("--yes", action="store_true", help="apply (audited first)")
        sp.add_argument("--dsn", help="the database (default CC_METRICS_DSN)")
        sp.add_argument("--scope", default="instance", choices=("instance", "org", "workspace"), help="only instance is available from the command line")
    for c in (fl, fe):
        c.add_argument("--json", action="store_true", help="print JSON")
        c.add_argument("--shared", action="store_true", help="evaluate as a shared (hosted) install")
    md = sub.add_parser("models", help="model connections and the role (judge, classifier, compressor, upstream...) bindings in force")
    mdsub = md.add_subparsers(dest="models_command", required=True)
    ml = mdsub.add_parser("list", help="every role with the model it uses now, and the stored connections")
    mt = mdsub.add_parser("test", help="one content-free request (the word 'ping') to a connection's endpoint")
    mt.add_argument("target", help="judge, classifier, upstream, or the name of a stored connection")
    mt.add_argument("--model", default="", help="the model to ask (default: the connection's first)")
    mx = mdsub.add_parser("explain", help="why a role uses what it uses, what it may be sent, and what happens when it fails")
    mx.add_argument("role", help="upstream, judge, compressor, classifier, router or embedder")
    for c in (ml, mt, mx):
        c.add_argument("--json", action="store_true", help="print JSON")
    for c in (ml, mx):
        c.add_argument("--content", choices=("metadata_only", "redacted", "full"), default="metadata_only",
                       help="the scope's content policy to evaluate the data-handling guard under (default metadata_only)")
    ex = sub.add_parser("ext", help="extensions: scaffold, validate, test, pack, install and manage (declarative packs, out-of-process connectors)")
    exsub = ex.add_subparsers(dest="ext_command", required=True)
    ei = exsub.add_parser("init", help="scaffold a new extension from a template")
    ei.add_argument("dir")
    ei.add_argument("--tier", default="pack", choices=("pack", "widget", "connector-python", "connector-go", "connector-rust"))
    ei.add_argument("--id", default="", help="publisher.name (default: me.<directory name>)")
    en = exsub.add_parser("new", help="scaffold by what you want to build: widget, connector-preset, pack or extension")
    en.add_argument("kind", choices=("widget", "connector-preset", "pack", "extension"))
    en.add_argument("dir")
    en.add_argument("--id", default="", help="publisher.name (default: me.<directory name>)")
    ev = exsub.add_parser("validate", help="validate a manifest or extension directory and show its permission review")
    ev.add_argument("path")
    et = exsub.add_parser("test", help="run the conformance suite against your running extension server")
    et.add_argument("path")
    et.add_argument("--endpoint", default="", help="override remote.endpoint")
    et.add_argument("--secret-env", default="", help="the environment variable holding the signing secret (default: the manifest's)")
    et.add_argument("--timeout-ms", type=int, default=0)
    ek = exsub.add_parser("keygen", help="make a publisher signing key (private seed file + public key)")
    ek.add_argument("--out", required=True)
    ess = exsub.add_parser("sign-seed", help="sign the bundled community seed (every item and the index) with a publisher key; writes the signed index")
    ess.add_argument("--key", required=True, help="the private seed file from `ext keygen` (never committed)")
    ess.add_argument("--key-id", default="release", help="the key id recorded in the signatures (default: release)")
    ess.add_argument("--out", default="community-seed.signed.json", help="where to write the signed index (not overwritten unless --force)")
    ess.add_argument("--force", action="store_true", help="overwrite --out")
    ep = exsub.add_parser("pack", help="seal file hashes (and optionally sign) into dist/<id>-<version>.zip")
    ep.add_argument("dir")
    ep.add_argument("--sign-key", default="")
    ep.add_argument("--key-id", default="")
    ein = exsub.add_parser("install", help="install from a directory or packed zip into the local store (needs CC_EXTENSIONS=on)")
    ein.add_argument("path")
    ein.add_argument("--allow-unsigned", action="store_true")
    el = exsub.add_parser("list", help="installed extensions")
    for n, h in (("review", "show the permissions and mark it reviewed"), ("enable", "enable an installed, reviewed extension"),
                 ("disable", "disable"), ("remove", "remove"), ("kill", "stop it everywhere at once"), ("unkill", "lift a kill (it stays disabled)")):
        x = exsub.add_parser(n, help=h)
        x.add_argument("id")
        if n == "enable":
            x.add_argument("--yes", action="store_true", help="confirm risky permissions")
    for c in (ev, et, el):
        c.add_argument("--json", action="store_true", help="print JSON")
    cmpl = sub.add_parser("compliance", help="compliance frameworks: list them, scan this install, print a readiness report (not a certification)")
    cpsub = cmpl.add_subparsers(dest="compliance_command", required=True)
    cpsub.add_parser("list", help="the frameworks and how many controls each has").add_argument("--json", action="store_true", help="print JSON")
    for n, h in (("scan", "scan this install against one framework"), ("report", "print a readiness report (text, json or csv)")):
        x = cpsub.add_parser(n, help=h)
        x.add_argument("framework", help="gdpr, soc2, hipaa, iso27001 or eu_ai_act")
        x.add_argument("--json", action="store_true", help="print JSON")
        x.add_argument("--dsn", help="the database (default CC_METRICS_DSN)")
        x.add_argument("--fail-on-gap", action="store_true", help="exit 1 when any control is not compliant")
        if n == "report":
            x.add_argument("--format", choices=("text", "json", "csv"), default="text")
    rp = sub.add_parser("report", help="value reports from what this install recorded (counts only)")
    rpsub = rp.add_subparsers(dest="report_command", required=True)
    rpp = rpsub.add_parser("pilot", help="pilot value report: tokens and cost saved, top tools, MCP servers, would-deny, secrets caught")
    rpp.add_argument("--since", default="7d", help="window, <n>h or <n>d (default 7d, at most 90d)")
    rpp.add_argument("--format", choices=("md", "html", "json"), default="md")
    rpp.add_argument("--dsn", help="the database (default CC_METRICS_DSN)")
    db = sub.add_parser("db", help="database administration")
    dbsub = db.add_subparsers(dest="db_command", required=True)
    sr = dbsub.add_parser("setup-roles", help="create the cc_tenant role and its policies (once, as a privileged user)")
    sr.add_argument("--admin-dsn", default=os.environ.get("CC_ADMIN_DSN") or None,
                    help="a privileged user's DSN for the dashboard's database (default CC_ADMIN_DSN; never printed)")
    sr.add_argument("--schema", help="the app's schema (default: the one schema holding the cc_ tables)")
    sr.add_argument("--app-role", help="the dashboard's database user (default: the user of --dsn / CC_METRICS_DSN)")
    sr.add_argument("--dsn", help="the dashboard's DSN, to read its user from (default CC_METRICS_DSN)")
    ew = dbsub.add_parser("erase-workspace", help="delete one workspace's recorded activity (dry run unless --yes)")
    ew.add_argument("--workspace", required=True, help="the workspace id (ws_...)")
    ew.add_argument("--dsn", default=None, help="the database owner's DSN (default CC_METRICS_DSN; never printed)")
    ew.add_argument("--include-ledger", action="store_true",
                    help="also delete the budget ledger, leases and runtime charges (the money record)")
    ew.add_argument("--yes", action="store_true", help="really delete; without it the counts are shown and nothing changes")
    av = dbsub.add_parser("audit-verify", help="check the audit log's hash chains and print the head export (exit 1 if broken)")
    av.add_argument("--dsn", default=None, help="the database DSN (default CC_METRICS_DSN; never printed)")
    av.add_argument("--json", action="store_true", help="machine-readable result")
    ap = dbsub.add_parser("audit-protect", help="revoke UPDATE/DELETE/TRUNCATE on the audit log from the app roles (dry run unless --yes)")
    ap.add_argument("--dsn", default=None, help="the table owner's or a superuser's DSN (default CC_ADMIN_DSN; never printed)")
    ap.add_argument("--app-role", action="append", default=[], help="an application login role to protect against (repeatable; cc_tenant always)")
    ap.add_argument("--yes", action="store_true", help="really apply; without it the result is shown and rolled back")
    mg = dbsub.add_parser("migrate", help="schema version: show it, show what --apply would do, or apply (the explicit "
                                          "step when CC_SCHEMA_AUTO_MIGRATE=0; run --apply as the schema owner)")
    mgm = mg.add_mutually_exclusive_group(required=True)
    mgm.add_argument("--status", dest="migrate_mode", action="store_const", const="status",
                     help="the recorded and expected versions (read only; exit 0 current, 1 pending, 2 newer)")
    mgm.add_argument("--plan", dest="migrate_mode", action="store_const", const="plan",
                     help="what --apply would record (read only)")
    mgm.add_argument("--apply", dest="migrate_mode", action="store_const", const="apply",
                     help="build the schema and record its version (idempotent; needs a role that may create tables)")
    mg.add_argument("--dsn", default=None, help="the database (default CC_ADMIN_DSN, else CC_METRICS_DSN; never printed)")
    mg.add_argument("--json", action="store_true", help="print JSON")
    rb = dbsub.add_parser("rollup-backfill", help="build the hourly trace rollup from the raw steps (once; safe to re-run)")
    rb.add_argument("--dsn", default=None, help="the dashboard's database (default CC_METRICS_DSN; never printed)")
    rb.add_argument("--chunk-hours", type=int, default=6, help="hours committed together (default 6)")
    rb.add_argument("--statement-timeout-ms", type=int, default=20000, help="per statement (default 20000)")
    dr = sub.add_parser("doctor", help="read-only health checks of this install (exit 0 ok, 1 warnings, 2 failures)")
    dr.add_argument("--json", action="store_true", help="machine-readable output (codes and names, never values)")
    dr.add_argument("--only", default=None, help="comma-separated check ids (default: all)")
    dr.add_argument("--mode", choices=("local", "shared"), default=None,
                    help="install mode (default: CC_INSTALL_MODE, else from the proxy bind address)")
    dr.add_argument("--proxy-url", default=None, help="the proxy (default: http://127.0.0.1:CC_PROXY_PORT or 8760)")
    dr.add_argument("--dashboard-url", default=None, help="the dashboard (default: http://127.0.0.1:CC_DASHBOARD_PORT or 8741)")
    dr.add_argument("--dsn", default=None, help="database to check (default: as the services find it; never printed)")
    dr.add_argument("--network", action="store_true", help="also send one HEAD to the provider host (CC_UPSTREAM)")
    dr.add_argument("--tls-terminated", action="store_true",
                    help="declare that a balancer terminates TLS in front of a non-loopback bind")
    dr.add_argument("--backup-dir", default=None, help="a directory whose free space to check (where dumps go)")
    dr.add_argument("--wiring", action="store_true",
                    help="check the wiring of this project (embedded / proxy / hybrid) instead of the install; automatic when "
                         ".cc/init.json exists")
    dr.add_argument("--wiring-mode", choices=("embedded", "proxy", "hybrid"), default=None,
                    help="with the wiring checks: the mode to check (default: the one `cc init` recorded, else embedded)")
    dr.add_argument("--project-dir", default=None, help="with the wiring checks: the project (default: the working directory)")
    dr.add_argument("--install", action="store_true", help="force the install checks even in a project wired by `cc init`")
    dr.add_argument("--fix", action="store_true",
                    help="list what is wrong with the setup and the fix for each; changes nothing unless --yes is also given")
    dr.add_argument("--yes", action="store_true", help="with --fix: apply the fixes aq can make itself (re-wire, free port, restart a "
                                                       "stale proxy, new sign-in link), then check again")
    from context_compiler import demo_cli
    demo_cli.register(sub)
    from context_compiler import local_stack
    local_stack.add_arguments(sub)
    sub.add_parser("proxy", help="run the proxy in this terminal (what `cc up` runs in the background); settings are CC_PROXY_* "
                                 "environment variables")
    for _name, _help in (("profile", "client profile files: check one, show a profile"),
                         ("config", "DEPRECATED, use `profile` (`config` is for the configuration model)")):
        cf = sub.add_parser(_name, help=_help)
        cfsub = cf.add_subparsers(dest="config_command", required=True)
        cc_ = cfsub.add_parser("check", help="validate a client profile file (exit 0 ok, 2 refused; prints codes only)")
        cc_.add_argument("file", help="the operator file (JSON or YAML)")
        cs = cfsub.add_parser("show", help="print the effective profile of one client as JSON")
        cs.add_argument("--client", required=True, help="the client id, for example codex")
    from context_compiler import eval_cli
    eval_cli.register(sub)
    from context_compiler import reconcile_cli
    reconcile_cli.register(sub)
    from context_compiler import judge_cli
    judge_cli.register(sub)
    from context_compiler import workspace_split
    workspace_split.register(sub)
    from context_compiler import identity_sync_cli
    identity_sync_cli.register(sub)
    args = p.parse_args(argv)
    if args.command == "reconcile":
        return reconcile_cli.run(args)
    if args.command == "identity":
        return identity_sync_cli.run(args)
    if args.command == "workspaces":
        return workspace_split.run(args)
    if args.command == "eval":
        return eval_cli.run_cli(args)
    if args.command == "judge":
        return judge_cli.run_cli(args)
    if args.command == "init":
        return wiring.run_init(args)
    if args.command == "adopt":
        return adopters.run(args)
    if args.command == "config":  # the client-profile commands moved to `profile`; `config` now belongs to the configuration model
        print(f"aq config {args.config_command} is deprecated and will be removed: use `aq profile {args.config_command}` "
              "(same arguments, same output)", file=sys.stderr)
        return config_cli(args)
    if args.command == "profile":
        return config_cli(args)
    if args.command == "doctor":
        return doctor_cli(args)
    if args.command == "demo":
        return demo_cli.run(args)
    if args.command == "up":
        return local_stack.run_up(args)
    if args.command == "quickstart":
        return local_stack.run_quickstart(args)
    if args.command == "status":
        return local_stack.run_status(args)
    if args.command == "down":
        return local_stack.run_down(args)
    if args.command == "proxy":
        from context_compiler import proxy_main
        return proxy_main.main([])
    if args.command == "db" and args.db_command == "erase-workspace":
        return db_erase_workspace(args.dsn or os.environ.get("CC_METRICS_DSN", ""), args.workspace,
                                  include_ledger=args.include_ledger, yes=args.yes)
    if args.command == "db" and args.db_command == "audit-verify":
        return db_audit_verify(args.dsn or os.environ.get("CC_METRICS_DSN", ""), as_json=args.json)
    if args.command == "db" and args.db_command == "audit-protect":
        return db_audit_protect(args.dsn or os.environ.get("CC_ADMIN_DSN", ""), args.app_role, yes=args.yes)
    if args.command == "db" and args.db_command == "migrate":
        return db_migrate(args.dsn or os.environ.get("CC_ADMIN_DSN") or os.environ.get("CC_METRICS_DSN", ""),
                          args.migrate_mode, as_json=args.json, app_role=args.app_role)
    if args.command == "db" and args.db_command == "rollup-backfill":
        return db_rollup_backfill(args.dsn or os.environ.get("CC_METRICS_DSN", ""), args.chunk_hours,
                                  args.statement_timeout_ms)
    if args.command == "db" and args.db_command == "setup-roles":
        if not args.admin_dsn:
            sr.error("a privileged user's DSN is needed: --admin-dsn or CC_ADMIN_DSN")
        return db_setup_roles(args.admin_dsn, args.app_role, args.dsn, schema=args.schema)
    if args.command == "checkpoint":
        if args.store not in ("file", "postgres"):
            p.error("--store must be file or postgres")
        if args.checkpoint_command == "status":
            return checkpoint_status(args.store, args.dir, args.dsn, args.namespace, args.json)
        return checkpoint_clear(args.store, args.dir, args.dsn, args.namespace, args.yes, args.yes_delete_shared,
                                args.workspace)
    if args.command == "connectors":
        return connectors_presets_cli(args.presets_command, getattr(args, "preset_id", None), getattr(args, "set", None), getattr(args, "name", None),
                                      getattr(args, "json", False), getattr(args, "dsn", None))
    if args.command == "features" and args.features_command in ("plan", "enable", "disable"):
        return features_switch_cli(args.features_command, args.feature_id, args.json, args.shared, args.yes, args.dsn, args.scope)
    if args.command == "features":
        return features_cli(args.features_command, getattr(args, "feature_id", None), getattr(args, "json", False),
                            getattr(args, "shared", False))
    if args.command == "compliance":
        from context_compiler.compliance_cli import compliance_cli
        return compliance_cli(args.compliance_command, getattr(args, "framework", ""), getattr(args, "json", False),
                              getattr(args, "format", "text"), getattr(args, "dsn", None), getattr(args, "fail_on_gap", False))
    if args.command == "report":
        from context_compiler.pilot_report import report_cli
        return report_cli(args.report_command, args.since, args.format, args.dsn)
    if args.command == "ext":
        from context_compiler.ext_cli import ext_cli
        return ext_cli(args)
    if args.command == "models":
        from context_compiler.models_cli import models_cli
        return models_cli(args.models_command, getattr(args, "role", None) or getattr(args, "target", None), args.json,
                          getattr(args, "content", "metadata_only"), getattr(args, "model", ""))
    if args.command == "capabilities":
        return capabilities_cli(args.capabilities_command, getattr(args, "capability_id", None), args.json,
                                getattr(args, "kind", None), args.file)
    if args.command == "login":
        return login(args.dashboard, args.settings, args.no_write, config=args.config)
    if args.command == "runtime-key" and args.runtime_key_command == "init":
        return runtime_key_init(args.name, args.dir)
    if args.command == "telemetry" and args.telemetry_command == "datasheet":
        from context_compiler import _core
        from context_compiler.telemetry_catalog import FACTS_JSON
        text = _core.telemetry_datasheet(FACTS_JSON, args.format)
        if args.output:
            Path(args.output).write_text(text, encoding="utf-8", newline="\n")
        else:
            sys.stdout.write(text)
        return 0
    p.error("unknown command")
    return 2


if __name__ == "__main__":
    sys.exit(main())
