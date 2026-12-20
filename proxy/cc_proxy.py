#!/usr/bin/env python3
"""AgentQila Proxy — sits between Claude Code and Anthropic API.

Intercepts all Anthropic API calls, compresses messages, forwards to real API,
and tracks savings in the dashboard. Streamed (SSE) responses are relayed chunk
by chunk while being scanned by the guardrails.

Usage:
    # Terminal 1: Start the proxy
    python proxy/cc_proxy.py

    # Terminal 2: Use Claude Code with the proxy
    set ANTHROPIC_BASE_URL=http://localhost:8760
    claude

    # Terminal 3: Watch the dashboard
    # http://localhost:8741

Environment:
    CC_UPSTREAM     Upstream API base URL (default https://api.anthropic.com).
                    Point it at any compatible provider or a local test server.
    CC_POLICY_PATH  Optional path to a policy YAML file. When set, every proxied
                    response is also policy-checked as part of the online CBE
                    evaluation written to cc_cbe_evaluations (needs a Postgres
                    metrics_dsn in cc.config.json). Unset = empty policy engine.
    CC_PROXY_HOST   Address to listen on (default 127.0.0.1, this machine only). Anything
                    else, such as 0.0.0.0, exposes the proxy to the network and logs a warning.
    CC_PROXY_ALLOWED_HOSTS
                    Host names the proxy answers to besides localhost and IP addresses (comma list, `name` or
                    `name:port`): its public name behind a reverse proxy, a container service name. Local mode
                    refuses any other Host with 403 host_not_allowed (DNS rebinding); shared mode checks Host only
                    when this is set.
    CC_PROXY_ALLOWED_ORIGINS
                    Browser origins allowed to call the proxy (comma list of scheme://host[:port]). Default none: a
                    request carrying an Origin header (or Sec-Fetch-Site: cross-site) is refused 403
                    origin_not_allowed. Clients that are not browsers send no Origin and are not affected.
    CC_PROXY_STORE_CONTENT=1
                    Store gate-protected (redacted or vault-token) request text in cc_content.
                    Off by default.
    CC_PROXY_DEBUG_LOG=1
                    Write the redacted, rotated debug log (or give a file path). Off by default.
                    CC_PROXY_DEBUG_LOG_MAX_MB sets the size cap (default 50).
    CC_PROXY_TRACE=0
                    Execution trace off (provider policy is still resolved).
    CC_PROXY_GUARD=0
                    Runaway guard and guard rules off.
    CC_PROXY_TOOL_DECISIONS=0
                    Tool decision recording off (on by default). Each request's newest tool
                    results are classified (approved / rejected / denied / failed, command
                    class, approval gap): stored in cc_tool_decisions with Postgres, exported
                    with OpenTelemetry export on; classes only, never command text or tool
                    content. With neither, nothing is classified.
    CC_INSTALL_MODE local | shared
                    Unset: local on a loopback bind, shared otherwise. In shared mode every request needs a
                    workspace token (ccwt_..., in x-api-key, Authorization: Bearer or X-CC-Token) unless the org
                    settings flag unattributed requests; shared mode does not start without a database. A token
                    is resolved, stripped and replaced by the provider key (ANTHROPIC_API_KEY, OPENAI_API_KEY, or
                    cc.config.json "provider_keys": {"anthropic": {"env": NAME} | {"file": PATH}}). Local mode
                    without a token forwards exactly as before.
    CC_DRAIN_S      Shared mode: seconds a replica keeps serving after SIGTERM while GET /__cc_ready answers 503
                    (default 10); then in-flight requests finish (CC_DRAIN_INFLIGHT_S, default 30, at most 3600),
                    the streams still open are ended with an error event, the final flushes run, exit 0.
    CC_DRAIN_INFLIGHT_S
                    Seconds a stopping shared-mode replica waits for in-flight requests (default 30, 0-3600). Set the
                    orchestrator's termination grace period to CC_DRAIN_S + this + about 15 s.
    CC_PROXY_LISTEN_BACKLOG
                    Pending connections the listener queues (default 128, 1-4096; the library default is 5).
    CC_PROXY_KEEPALIVE
                    Client connections are kept open between requests (HTTP/1.1; default 1). 0: HTTP/1.0, closed after
                    every response, as before. CC_PROXY_KEEPALIVE_IDLE_S (default 30): seconds a connection may wait
                    for its next request. CC_PROXY_KEEPALIVE_MAX_REQUESTS (default 1000): requests per connection.
                    docs/proxy-connections.md.
    CC_PROXY_UPSTREAM_POOL
                    Connections to the provider are reused across requests (default 1). 0: a new connection (and TLS
                    handshake) per request, as before. CC_PROXY_UPSTREAM_POOL_PER_HOST (default 32) and
                    CC_PROXY_UPSTREAM_POOL_TOTAL (default 128): idle connections kept. CC_PROXY_UPSTREAM_POOL_IDLE_S
                    (default 30): an idle connection older than this is closed. docs/proxy-connections.md.
    CC_PROXY_METRICS_TOKEN
                    GET /__cc_metrics (Prometheus text) answers loopback callers; a scraper elsewhere sends
                    `Authorization: Bearer <this token>` (at least 16 characters). Unset: loopback only.
    CC_LOG_LEVEL    DEBUG, INFO (default), WARNING, ERROR or CRITICAL.
    CC_LOG_FORMAT   `json`: one JSON object per log line (ts, level, logger, message, request_id). Default: text.
    CC_ALLOW_KEY_MISMATCH=1
                    Shared mode: a replica whose key fingerprints (checkpoint, vault, single-use, token secret)
                    differ from the oldest live replica's stays ready and serves (rotation drills). Without it such
                    a replica is not ready and answers proxied requests 503 replica_misconfigured. Every
                    replica answers them 503 replica_not_ready (Retry-After 1) until its first shared tick has
                    read the other replicas' fingerprints.
    CC_SINGLE_USE_KEY
                    Shared mode: 64 hex, the same on every replica: keys the digests of gateway assertion nonces
                    and hop markers in cc_single_use (single-use across replicas). Unset: derived from the
                    checkpoint key; with neither, asserted gateway requests are refused 503
                    attribution_unavailable and relayed requests are charged again (fail closed).
    CC_PG_LINK_OPTIONS=0
                    Leave the database connections without the TCP keepalive / tcp_user_timeout settings the
                    proxy adds by default (a cut or half-open database link is otherwise noticed within ~5 s).
    CC_TRUSTED_PROXIES
                    Addresses or CIDRs (comma-separated) of the balancers in front of the proxy. From those peers the
                    auth failure limiter keys on X-Forwarded-For's client address, or per credential when the
                    header is missing (a balancer never blocks everyone behind it); from any other peer it keys on
                    the socket address. In shared mode the failure counts are shared by every replica.
    CC_PROXY_CAPTURE_DECISIONS=1
                    Dev only: appends unmatched tool error texts, redacted and cut to 400
                    characters, to ~/.context-compiler/decision-samples.jsonl
                    (CC_PROXY_CAPTURE_PATH overrides the path) to confirm denial wording.
"""
from __future__ import annotations
import copy
import hashlib
import dataclasses
import json
import logging
import os
import re
import socket
import ssl
import sys
import threading
from collections import OrderedDict
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from context_compiler import workforce_privacy as _workforce_privacy
WORKFORCE_PRIVATE = _workforce_privacy.apply(os.environ)
if WORKFORCE_PRIVATE:
    _workforce_privacy.suppress_activity_logging()

# Every line carries its local time (to the second), so a failure in the log can be matched to what the user saw.
from context_compiler import proxy_logging as _proxy_logging
from context_compiler.interceptor import _get_current_request as _log_request_id
_proxy_logging.configure(request_id=_log_request_id)  # CC_LOG_LEVEL / CC_LOG_FORMAT; defaults: INFO, text
logger = logging.getLogger("cc_proxy")

# Debug log: every piece of text the compressor touches, original -> compressed, to spot a pass that mangles code.
# Off by default (security plan S5). CC_PROXY_DEBUG_LOG=1 writes demo/cc_proxy_debug.redacted.log; any other value is
# a file path. Both sides of every entry pass the Rust storage gate (PII and secrets redacted), the file rotates at
# CC_PROXY_DEBUG_LOG_MAX_MB (default 50) with 3 backups. The old unredacted cc_proxy_debug.log is never touched by
# code: delete it yourself (docs/security.md).
from logging.handlers import RotatingFileHandler

from context_compiler.content_protect import CONTENT_VAULT_SCOPE, protect_text
from context_compiler import privacy_mode as _privacy_mode
from context_compiler import privacy_stage as _privacy_stage
from context_compiler import ingress as _ingress
from context_compiler import upstream_deadline as _upstream_deadline

LEGACY_DEBUG_LOG_PATH = Path(__file__).parent / "cc_proxy_debug.log"
_REDACTED_DEBUG_LOG_PATH = Path(__file__).parent / "cc_proxy_debug.redacted.log"
_TRUE = ("1", "true", "yes", "on")
_FALSE = ("", "0", "false", "no", "off")


def _env_flag(name):
    return (os.environ.get(name) or "").strip().lower() in _TRUE


def _debug_log_path(value):
    """None when off; the redacted default for a true flag; else the given path (never the legacy file)."""
    v = (value or "").strip()
    if v.lower() in _FALSE:
        return None
    if v.lower() in _TRUE:
        return _REDACTED_DEBUG_LOG_PATH
    p = Path(v)
    if p.resolve() == LEGACY_DEBUG_LOG_PATH.resolve():
        logger.warning("CC_PROXY_DEBUG_LOG names the old unredacted log; writing %s instead", _REDACTED_DEBUG_LOG_PATH)
        return _REDACTED_DEBUG_LOG_PATH
    return p


def _debug_max_bytes():
    try:
        mb = int((os.environ.get("CC_PROXY_DEBUG_LOG_MAX_MB") or "50").strip())
    except ValueError:
        mb = 50
    return max(1, min(mb, 1024)) * 1024 * 1024


STORE_CONTENT = _env_flag("CC_PROXY_STORE_CONTENT")
DEBUG_LOG_PATH = _debug_log_path(os.environ.get("CC_PROXY_DEBUG_LOG"))
debug_logger = logging.getLogger("cc_proxy.debug")
debug_logger.setLevel(logging.DEBUG)
debug_logger.propagate = False
_debug_handler = None
import contextvars as _contextvars
# Task 4b: this request's client profile allows the debug log (narrow-only: ANDed with CC_PROXY_DEBUG_LOG).
_REQ_DEBUG_LOG = _contextvars.ContextVar("cc_req_debug_log", default=True)
if DEBUG_LOG_PATH is not None:
    _debug_handler = RotatingFileHandler(DEBUG_LOG_PATH, maxBytes=_debug_max_bytes(), backupCount=3,
                                         encoding="utf-8")
    _debug_handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    debug_logger.addHandler(_debug_handler)


def _bind_address():
    """Where the proxy listens (security plan S8): loopback unless CC_PROXY_HOST says otherwise; warns off loopback."""
    import ipaddress
    host = (os.environ.get("CC_PROXY_HOST") or "").strip() or "127.0.0.1"
    if ":" in host:
        sys.exit("CC_PROXY_HOST: IPv6 addresses are not supported; use 127.0.0.1 or an IPv4 address")
    try:
        loopback = host.lower() == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if loopback:
        logger.info("Proxy bind address: %s", host)
    else:
        logger.warning("Proxy bind address %s: the proxy is reachable from the network (unauthenticated).", host)
    return host


def _recording_status():
    """What this proxy writes to disk, for /__cc_status (the dashboard's content views say it out loud)."""
    tokenized = VAULT_ENABLED and pg_sink is not None and len(os.environ.get("CC_ENCRYPTION_KEY", "")) == 64
    return {"store_content": STORE_CONTENT,
            "content_protection": ("tokenized" if tokenized else "redacted") if STORE_CONTENT else None,
            "debug_log": DEBUG_LOG_PATH is not None,
            # Encrypted without a key stores a marker instead of the text: the loss is shown, never silent
            "encryption_key_missing": _privacy_mode.key_missing(),
            "content_withheld_since_start": _privacy_mode.withheld_writes(),  # this process, since it started
            # workspace Protection overrides: reading/failed with no good read = fail closed (no storage, no debug log)
            "protection": _protection_status()}


def _protection_status():
    try:
        from context_compiler import protection_settings as _pset
        return _pset.status()
    except Exception:
        return {"state": "failed", "last_ok_age_s": None}



def _recoverable(e: BaseException) -> bool:
    """An error this fail-open path may swallow: any Exception, or a Rust panic surfaced by pyo3 (PanicException derives
    from BaseException). KeyboardInterrupt and SystemExit are never swallowed."""
    return isinstance(e, Exception) or type(e).__name__ == "PanicException"

def _log_transform(stage, source, name, before, after):
    """Record one compression step when the debug log is on. Both sides pass the storage gate first.
    Flags a mismatched length as a possible corruption."""
    if _debug_handler is None or not _REQ_DEBUG_LOG.get():  # a client profile may turn it off per request
        return
    changed = before != after
    before, after = protect_text(before), protect_text(after)
    if _privacy_mode.current_mode() != "standard":  # Encrypted / Sealed: the debug log keeps lengths and hashes only
        before, after = _privacy_mode.protect_label(before), _privacy_mode.protect_label(after)
    debug_logger.debug(
        "[%s] source=%s name=%s changed=%s before_len=%d after_len=%d\n"
        "  BEFORE: %r\n  AFTER:  %r",
        stage, source, name, changed, len(before), len(after),
        before[:800], after[:800],
    )
    _debug_handler.flush()


_CTX_KEY = []  # [32-byte key or None], the context-unit fingerprint key material, read once


def _ctx_key():
    """32 bytes of key material for the context-unit fingerprints (workbench M2a): SHA-256 of the token secret
    (CC_SECRET_KEY, else the dashboard secret file when it exists; never created here). None without a secret: the
    units are then recorded with token estimates and actions only, no fingerprints."""
    if not _CTX_KEY:
        ts = os.environ.get("CC_SECRET_KEY") or None
        if ts is None:
            try:
                from context_compiler.dashboard import security as _security
                path = _security.secret_path()
                ts = _security.load_or_create_secret(path, create=False) if path.exists() else None
            except Exception:
                ts = None
        if isinstance(ts, str):
            ts = ts.encode("utf-8")
        _CTX_KEY.append(hashlib.sha256(b"aq context-unit key v1\x00" + ts).digest() if ts else None)
    return _CTX_KEY[0]


def _ctx_unit(trace, position, source, name, reference, before, after):
    """One compression slot for the request's context manifest (cc_context_manifest, metadata only). Never raises."""
    try:
        if trace.context_secret is None:
            trace.context_secret = _ctx_key()
        trace.context_unit(position, source, name, reference, before, after)
    except Exception:
        pass


def _ctx_turn_refs(trace, data):
    """The references the current turn points at (tool_use ids, the core's turn_references). Never raises."""
    try:
        fn = getattr(_core, "context_units_turn_refs", None)
        if callable(fn):
            if isinstance(data.get("messages"), list) or isinstance(data.get("input"), list):
                from context_compiler.context_units import turn_ref_input
                trace.context_refs = json.loads(fn(json.dumps(turn_ref_input(data), separators=(",", ":"))))
    except Exception:
        pass


# ── Setup AQ ──
from context_compiler import ContextInterceptor
from context_compiler import versioning as _versioning
from context_compiler.secret_redact import redact_secrets
from context_compiler.interceptor import _set_current_span, _set_current_request, _set_current_run
from context_compiler.provider_policy import resolve_policy
from context_compiler.trace import TraceRecorder, TraceWriter, record_compression_scope
from context_compiler import pipeline_steps
from context_compiler import workflow_capture as _workflow_capture
from context_compiler.tool_decisions import DecisionCapture, DecisionTracker, response_finished, tool_decisions_step
from context_compiler import cache_guard as cache_guard_mod
from context_compiler import compression_shadow as compression_shadow_mod
from context_compiler.guard import (INPUT_PARSE_MAX, QUOTA_KIND, GuardRequest, HashedInput, RunawayGuard,
                                    finding_rule_id,
                                    fingerprint, input_hash, raw_input_hasher)
from cc_runs import RunTracker, SeenHistory, _classify as _classify_tool
from context_compiler.runs import (RunIdentity, ResponseChain, canonical_uuid, conversation_key_of, db_turn_seed,
                                   responses_conversation_key, responses_run_view)
from context_compiler.runs import turn_task as runs_turn_task
from context_compiler.runs import session_id_from_request as _session_id_from_request
from context_compiler.metrics.memory import InMemorySink
from context_compiler.metrics.broadcast import BroadcastSink
from context_compiler.metrics import workspace_queue as _metrics_ws

mem_sink = _workforce_privacy.DiscardSink() if WORKFORCE_PRIVATE else InMemorySink()
sinks = [mem_sink]

# CC_CONFIG_FILE names the config file explicitly (a deploy that runs the code from a copy of the checkout keeps its
# cc.config.json in another folder); unset: the file next to the repository root, as before.
_CONFIG_PATH = Path(os.environ.get("CC_CONFIG_FILE") or (Path(__file__).parent.parent / "cc.config.json"))


def _config_value(key, default=None):
    try:
        return json.loads(_CONFIG_PATH.read_text()).get(key, default)
    except Exception:
        return default


# Auto-discover DSN (never logged)
def _resolve_dsn(env, cfg_value):
    """Metrics DSN (never logged): CC_PROXY_NO_DB=1 (test suite) -> none; CC_PROXY_DSN (live checks against a
    throwaway database) -> it; else cc.config.json's metrics_dsn."""
    if (env.get("CC_PROXY_NO_DB") or "").strip() == "1":
        return ""
    return (env.get("CC_PROXY_DSN") or "").strip() or (cfg_value or "")


from context_compiler import scale as _scale  # noqa: E402 - the link options below; the scale-out wiring further down

# C3 R3 (Task 13): every Postgres connection the proxy opens from this DSN (pool, cc_auth listener, checkpoint store)
# carries TCP keepalives and tcp_user_timeout, so a cut or half-open database link is noticed within ~5 s.
dsn = _scale.link_dsn(_resolve_dsn(os.environ, _config_value("metrics_dsn", "")))
# Per provider/client rule overrides for cc-policy ("policies" in cc.config.json)
POLICY_OVERRIDES = _config_value("policies")

pg_sink = None
if dsn:
    try:
        from context_compiler.metrics.postgres import PostgresSink
        pg_sink = PostgresSink(dsn)
        sinks.append(pg_sink)
        # Telemetry rows are written by the sink's background writer; the sink
        # registers its own bounded (5 s) flush at exit for what is still queued.
        logger.info("PostgreSQL connected")
    except Exception as e:
        logger.warning("PostgreSQL failed: %s", type(e).__name__)  # the message can carry the DSN

# hardening Task 11 (D8): usage rows the database cannot take go to a durable outbox and are replayed when it is back.
# Started by main() (_start_outbox). CC_OUTBOX=0 turns it off (rows are then counted as usage insert failures).
OUTBOX = None
OUTBOX_ERROR = None
OUTBOX_LOCKED = False


def _outbox_dir():
    """CC_OUTBOX_DIR, else ~/.context-compiler/outbox/<replica id>: one directory (and one lock) per process."""
    if os.environ.get("CC_OUTBOX_DIR"):
        return os.environ["CC_OUTBOX_DIR"]
    rid = re.sub(r"[^A-Za-z0-9_.-]", "_", str(globals().get("REPLICA_ID") or "local"))[:64]
    return str(Path.home() / ".context-compiler" / "outbox" / rid)


def _start_outbox():
    """Open this process's outbox and start its replay. Fails open: without it recording works as before, and
    /__cc_status.recording says why (outbox_locked_by_other when another process holds the directory)."""
    global OUTBOX, OUTBOX_ERROR, OUTBOX_LOCKED
    if pg_sink is None or os.environ.get("CC_OUTBOX", "1") == "0":
        return None
    try:
        from context_compiler.outbox import Outbox as _Outbox, OutboxLocked as _OutboxLocked
        try:
            OUTBOX = _Outbox(_outbox_dir())
        except _OutboxLocked:
            OUTBOX_LOCKED, OUTBOX_ERROR = True, "locked_by_other"
            logger.error("outbox directory is held by another process: running without an outbox")
            return None
        pg_sink.outbox = OUTBOX
        OUTBOX.start_replay(open_sink=pg_sink.replay_session, probe=pg_sink.ping)
    except Exception as e:
        OUTBOX_ERROR = type(e).__name__
        logger.warning("outbox not available: %s", OUTBOX_ERROR)
    return OUTBOX

# ── Who is calling (spec 6): install mode, the identify step's resolvers, provider keys ──
from context_compiler import catalog as _catalog, identity as _identity, project_store as _project_store
from context_compiler.dashboard.security import is_loopback_host as _is_loopback_host


def _install_mode(env):
    """(mode, None) or (None, why): `local` or `shared` from CC_INSTALL_MODE and whether CC_PROXY_HOST is loopback
    (cc-catalog decides; R1's rule). Local mode off loopback is refused at start (main())."""
    host = (env.get("CC_PROXY_HOST") or "").strip() or "127.0.0.1"
    try:
        return _catalog.resolve_mode(_is_loopback_host(host)), None
    except _catalog.CatalogError:
        return None, (f"{_catalog.MODE_ENV}=local serves one person on loopback, but CC_PROXY_HOST is not a loopback "
                      f"address. Set {_catalog.MODE_ENV}=shared (or unset it) for a shared install.")


INSTALL_MODE, _INSTALL_MODE_ERROR = _install_mode(os.environ)
# Security audit M1: the Host and Origin checks every request passes before anything else (DNS rebinding, cross-site
# requests from a web page). CC_PROXY_ALLOWED_HOSTS / CC_PROXY_ALLOWED_ORIGINS; see context_compiler.proxy_origin.
from context_compiler import proxy_origin as _proxy_origin
ORIGIN_GUARD = _proxy_origin.OriginGuard.from_env(os.environ)


# The scaling test's honesty run (G10) turns the C3 R3 shared state off; it is not an operator setting and is
# honoured only with the harness flag too (scale.shared_state_mode). Alone it is ignored, and said so.
SHARED_STATE, _SHARED_STATE_NOTE = _scale.shared_state_mode(os.environ)
if _SHARED_STATE_NOTE == "ignored":
    logger.warning("%s=0 ignored: it is honoured only inside the scaling test harness; the shared state stays on",
                   _scale.SHARED_STATE_ENV)
elif _SHARED_STATE_NOTE == "unshared":
    logger.warning("!!! SCALE TEST HARNESS: the shared state is OFF on this replica (counters, single-use and "
                   "checkpoint sync are per replica: replays and k x quota are possible). Never in production. !!!")


def _replica_identity(env):
    """(this replica's id, None) or (a random id, why): `CC_REPLICA_ID` when valid, else `px_<16 hex>` (C3 R3 SO4).
    One id per process: the auth listener's heartbeat row, the budget ledger, the counter rows and the replica state
    all use it. An invalid CC_REPLICA_ID stops a shared-mode start (main()); local mode logs it and goes on."""
    try:
        return _scale.replica_id(env), None
    except ValueError as e:
        return _scale.replica_id({}), str(e)


REPLICA_ID, _REPLICA_ID_ERROR = _replica_identity(os.environ)


def _start_identity(dsn_value, mode, sink):
    """The Identifier holding the workspace token resolver (on the metrics database's pool), or None without a
    database. Shared mode without one refuses to start (main()); a token presented to a proxy without one is 503."""
    if not dsn_value or sink is None:
        return None
    try:
        pool = sink._pool
        tokens = _identity.WorkspaceTokenResolver(pool, mode=mode or "shared", dsn=dsn_value, replica_id=REPLICA_ID)
        # C3 R4 (AG8): a delegation ticket (X-CC-Delegation) is admitted, with the agent's own credential, by the
        # same identifier on every path (LLM, MCP gateway, A2A gateway); it claims any request carrying one, so a
        # ticket is never ignored (local mode refuses it: there is no A2A gateway there).
        return _identity.Identifier([_identity.DelegationResolver(tokens), tokens], pool)
    except Exception as e:
        logger.warning("workspace token resolver not started: %s", type(e).__name__)
        return None


IDENTITY = _start_identity(dsn, INSTALL_MODE, pg_sink)

# Local install with workspaces on (plan 2026-11-19 L4): tokenless requests are attributed to a workspace (a mapped
# client profile, else ws_default) and CC_LOCAL_TOKEN_ENFORCEMENT may require a token. None in shared mode, with
# CC_LOCAL_WORKSPACES=off or without a database: nothing changes there.
from context_compiler import local_attribution as _local_attribution


def _start_local_attribution(mode, sink):
    if mode != "local" or sink is None:
        return None
    try:
        return _local_attribution.start(mode, sink._pool, os.environ)
    except Exception as e:
        logger.warning("local attribution not started: %s", type(e).__name__)
        return None


LOCAL_ATTRIBUTION = _start_local_attribution(INSTALL_MODE, pg_sink)


def _load_a2a_signing(mode):
    """The install's A2A signing key (CC_A2A_SIGNING_KEY, C3 R4 AG9) whose public half `/.well-known/
    cc-a2a-jwks.json` serves; None in local mode (no A2A gateway)."""
    if mode != "shared":
        return None
    try:
        from context_compiler import a2a_store as _a2a_store
        return _a2a_store.load_signing_key()
    except Exception as e:
        logger.warning("A2A signing key not loaded: %s", type(e).__name__)
        return None


A2A_SIGNING = _load_a2a_signing(INSTALL_MODE)
A2A_JWKS_PATH = "/.well-known/cc-a2a-jwks.json"


def _listener_of(identifier):
    """Slice 1's cc_auth listener of the first resolver that has one (None in local mode or without a database)."""
    if identifier is None:
        return None
    return next((getattr(r, "listener", None) for r in identifier.resolvers
                 if getattr(r, "listener", None) is not None), None)


def _start_snapshot_hub(identifier, mode):
    """C3 R3 (SO11): this replica's one SnapshotHub — pushes from the cc_auth listener (which also LISTENs
    cc_snapshot) and a version pull every 1 s on the metrics pool; every access-deciding snapshot cache registers
    with it. Shared mode with a listener only: local mode has no hub (no thread, no query, nothing changes)."""
    if mode != "shared" or identifier is None or getattr(identifier, "pool", None) is None:
        return None
    listener = _listener_of(identifier)
    if listener is None:
        return None
    try:
        hub = _scale.SnapshotHub(identifier.pool, listener=listener)
        if hasattr(identifier, "attach_hub"):
            identifier.attach_hub(hub)
        return hub
    except Exception as e:  # tool access then decides on the listener alone (still fail closed)
        logger.warning("snapshot hub not started: %s", type(e).__name__)
        return None


HUB = _start_snapshot_hub(IDENTITY, INSTALL_MODE)

# ── Tool access (slice 2 spec 6): which tools a caller may use. Shared mode with a database only; local mode builds
# nothing (no gate, no query, byte-identical traffic). Every decision is cc-catalog's; tool_access does the I/O. ──
from context_compiler import tool_access as _tool_access


def _start_tool_access(identifier, mode, sink):
    """The ToolAccess (policy snapshot and principal-facts caches on slice 1's cc_auth listener), or None in local
    mode or without a database. Shared mode does not start without one (main()): no database, or a failure here."""
    if mode != "shared" or identifier is None or sink is None:
        return None
    try:
        listener = next((getattr(r, "listener", None) for r in identifier.resolvers
                         if getattr(r, "listener", None) is not None), None)
        return _tool_access.ToolAccess(sink._pool, listener, mode=mode, hub=HUB)
    except Exception as e:
        logger.warning("tool access not started: %s", type(e).__name__)
        return None


TOOL_ACCESS = _start_tool_access(IDENTITY, INSTALL_MODE, pg_sink)

# ── MCP gateway (C3 R3): `POST|GET|DELETE /mcp/<workspace>/<server>`, shared mode with tool access only; local mode
# builds nothing and answers 404 mcp_gateway_shared_only (M1). Every decision is cc-catalog's (McpGate, contract 6);
# mcp_gateway does the upstream I/O. The proxy authenticates (M4), caps the body and relays the answer. ──
from context_compiler import mcp_gateway as _mcp_gateway

#: Longest an MCP SSE stream to a client is kept open (seconds; 0: no limit, only the 300 s upstream idle timeout).
def _mcp_max_stream_s(env):
    try:
        v = float((env.get("CC_MCP_MAX_STREAM_S") or "").strip() or 3600.0)
    except ValueError:
        return 3600.0
    return v if v >= 0 and v == v and v != float("inf") else 3600.0


MCP_MAX_STREAM_S = _mcp_max_stream_s(os.environ)
_MCP_PATH = re.compile(r"/mcp/([A-Za-z0-9_]{1,48})/([A-Za-z0-9_.:-]{1,128})")


def _start_mcp_gateway(access, identifier, mode, sink):
    """The Gateway of this replica (gateway rows from the tool-access policy snapshot, sessions and observations in
    Postgres), its caches dropped on every `cc_auth` notification; None in local mode, without tool access or on a
    failure (every /mcp request is then refused 503 tool_policy_unavailable; `_MCP_START_ERROR` holds the failure's
    type name for /__cc_status, None when nothing was to be started)."""
    global _MCP_START_ERROR
    _MCP_START_ERROR = None
    if mode != "shared" or access is None or identifier is None or sink is None:
        return None
    try:
        replica = next((getattr(r, "replica_id", None) for r in identifier.resolvers
                        if getattr(r, "replica_id", None)), None) or ("px_" + os.urandom(8).hex())
        from context_compiler import obo_exchange as _obo
        # Act-as-the-caller servers: the subject token is checked against the org's OIDC provider and the
        # principal's linked identity (cc_principals) on every request; exchanged tokens are cached in memory only
        # and dropped on every cc_auth notification (gw.invalidate).
        gw = _mcp_gateway.Gateway(access, _mcp_gateway.PgStore(sink._pool), replica=str(replica)[:48],
                                  subject_verifier=_obo.SubjectVerifier.from_pool(sink._pool))
        listener = getattr(access, "listener", None)
        if listener is not None:
            listener.add_callback(gw.invalidate)
        return gw
    except Exception as e:
        logger.warning("mcp gateway not started: %s", type(e).__name__)
        _MCP_START_ERROR = type(e).__name__[:64]
        return None


_MCP_START_ERROR = None
MCP_GATEWAY = _start_mcp_gateway(TOOL_ACCESS, IDENTITY, INSTALL_MODE, pg_sink)

# ── Registry prompts (Confident AI parity Task 9): a request that opts in with `X-AQ-Prompt` gets the prompt's text as
# its system-text prefix (context_compiler/prompt_gateway.py, docs/prompt-registry.md). Never implicit; ids only on the
# trace; fail closed (503 prompt_registry_unavailable) when the opt-in cannot be honoured. ──
from context_compiler import prompt_gateway as _prompt_gateway


def _start_prompts(access, mode, sink):
    """The PromptGateway of this replica, or None (no database: every opt-in is refused 503). Shared mode: the tool
    gate's policy snapshot and principal facts (kept fresh by cc_auth), rows dropped on every cc_auth notification.
    Local mode: one snapshot over the install's database, kept at most the gateway's freshness bound, and the identity's
    own principal (the core answers `local_mode`)."""
    if sink is None or getattr(sink, "_pool", None) is None:
        return None
    try:
        if mode == "shared":
            if access is None:
                return None
            gw = _prompt_gateway.PromptGateway(
                sink._pool, lambda: access.policy.snapshot(),
                lambda ident: access.principals([str(p) for p in ident.get("chain") or () if p]
                                                or [str(ident.get("principal") or "")], ident.get("role") or "viewer"))
            listener = getattr(access, "listener", None)
            if listener is not None:
                listener.add_callback(gw.invalidate)
            return gw
        from context_compiler.tool_access_api import _ToolSnapshotCache
        cache, held = _ToolSnapshotCache("local"), {"at": 0.0, "snap": None}

        def snapshot():
            now = time.monotonic()
            if held["snap"] is None or now - held["at"] >= _prompt_gateway.CACHE_TTL_S:
                with sink._pool.connection(timeout=2.0) as conn:
                    held["snap"], held["at"] = cache.get(conn)[0], now
                    conn.rollback()
            return held["snap"]
        return _prompt_gateway.PromptGateway(
            sink._pool, snapshot,
            # local mode is the single-user loopback install: an identity without a role is the local admin
            lambda ident: [_catalog.principal2(str(ident.get("principal") or "local"), ident.get("role") or "admin")],
            scoped=False)
    except Exception as e:
        logger.warning("prompt gateway not started: %s", type(e).__name__)
        return None


PROMPTS = _start_prompts(TOOL_ACCESS, INSTALL_MODE, pg_sink)


def _mcp_origin_allowed(origin_values):
    """M4: no Origin header passes (agents send none); one Origin passes only when listed in CC_MCP_ALLOWED_ORIGINS
    (comma separated, exact, default empty); several never pass."""
    if not origin_values:
        return True
    if len(origin_values) != 1:
        return False
    allowed = {o.strip().rstrip("/").lower() for o in (os.environ.get("CC_MCP_ALLOWED_ORIGINS") or "").split(",")
               if o.strip()}
    return origin_values[0].strip().rstrip("/").lower() in allowed


def _mcp_gateway_status():
    """/__cc_status.mcp_gateway: servers by status, probe ages, sessions cached, dropped server requests, refusals by
    reason, busy answers. Ids and counts only (no endpoint, credential or session id)."""
    gw = MCP_GATEWAY
    if gw is None:  # not configured (local mode, no tool access) or a start that failed
        if _MCP_START_ERROR is None:
            return {"enabled": False, "mode": INSTALL_MODE, "start_failed": False}
        return {"enabled": False, "mode": INSTALL_MODE, "start_failed": True, "error": "gateway_start_failed",
                "error_type": _MCP_START_ERROR}
    st = {"enabled": True, "mode": INSTALL_MODE, "start_failed": False, "servers": None}
    try:
        st.update(gw.status())
    except Exception as e:
        logger.warning("mcp gateway status failed: %s", type(e).__name__)
        st["error"] = True
    try:
        counts = {}
        for row in TOOL_ACCESS.policy.get().mcp if TOOL_ACCESS is not None else ():
            k = str(row.get("status") or "-")
            counts[k] = counts.get(k, 0) + 1
        st["servers"] = counts
    except Exception as e:  # the policy cannot be had: requests are refused 503 tool_policy_unavailable
        logger.warning("mcp gateway servers not read: %s", type(e).__name__)
    return st

# ── A2A gateway (C3 R4): `POST /a2a/<workspace>/<agent>` (JSON-RPC), `GET /a2a/<workspace>/<agent>/.well-known/
# agent-card.json` (the republished, signed card) and `POST /a2a-push/<config id>` (the push relay's webhook), shared
# mode with tool access only (AG1); local mode builds nothing and answers 404 a2a_gateway_shared_only. Every decision is
# a Rust core's (cc-a2a gate, cc-catalog contract 7, cc-identity, cc-scale); a2a_gateway does the I/O. The proxy
# authenticates (AG4, as for /mcp), caps the body and relays the answer. ──
from context_compiler import a2a_gateway as _a2a_gateway, a2a_push as _a2a_push

_A2A_PATH = re.compile(r"/a2a/([A-Za-z0-9_]{1,48})/([A-Za-z0-9_.-]{1,64})")
_A2A_CARD_PATH = re.compile(r"/a2a/([A-Za-z0-9_]{1,48})/([A-Za-z0-9_.-]{1,64})/\.well-known/agent-card\.json")
_A2A_PUSH_PATH = re.compile(r"/a2a-push/([A-Za-z0-9_-]{1,64})")


def _a2a_settings(workspace):
    """The gate's content settings for a workspace (AG23, AG26): secrets `block` (the proxy's own secrets action: the
    LLM path's default, which only the provider policy relaxes for an LLM client; an A2A caller is not one) and the
    reply moderation the Guard enforces (`builtin.moderation.*`: the same categories the LLM reply moderator redacts
    and blocks). CC_MODERATION=0 leaves the gate's floor (sexual_minors blocks). One install-wide setting: the Guard's
    moderation rules are not per workspace."""
    moderation = None
    if MODERATION_ENABLED:
        pol = json.loads(guard.engine.moderation_policy())  # a failure: the gateway uses the engine's own (floor)
        moderation = {"redact": [str(c) for c in pol.get("redact") or ()],
                      "block": [str(c) for c in pol.get("block") or ()]}
    return {"on_secrets": "block", "moderation": moderation}


def _a2a_handoff_key():
    """The install's handoff key (CC_HANDOFF_KEY_PATH, default ~/.context-compiler/handoff.key), read only: never
    created here (replicas must share one key; a key made by one replica would not verify another's packages).
    None when the file is missing or unreadable: every governed package is then blocked."""
    from context_compiler import handoff_governance as _hg
    path = _hg.default_key_path()
    try:
        text = path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):  # missing or unreadable: never created here
        return None
    return bytes.fromhex(text) if re.fullmatch(r"[0-9a-f]{64}", text) else None


class _A2aHandoffs:
    """`handoff(project)` for the A2A gateway (AG25): one HandoffGovernance per source namespace, cached, with the
    shared single-use replay hook (`cc_single_use` kind `handoff`, SO15) and the proxy's sink for the content-free
    decision records. No handoff key or no single-use key: None (every package is blocked: fail closed). The keys are
    read on first use (the single-use key is the one the inbound gateway uses, `_key_material`)."""

    MAX_PROJECTS = 1024

    def __init__(self, pool, sink):
        self._pool, self._sink = pool, sink
        self._lock = threading.Lock()
        self._govs = {}
        self._keys = None

    def _load(self):
        if self._keys is None:
            try:
                su = _key_material(os.environ)["single_use"]
            except Exception:
                su = None
            try:
                hk = _a2a_handoff_key()
            except Exception:
                hk = None
            if su is None or hk is None:
                logger.warning("A2A governed handoffs are blocked: no %s", "single-use key" if su is None
                               else "handoff key (CC_HANDOFF_KEY_PATH)")
            self._keys = (hk, _scale.PostgresSingleUse(self._pool, su) if su is not None else None)
        return self._keys

    def ready(self):
        hk, single = self._load()
        return hk is not None and single is not None

    def __call__(self, project):
        if not isinstance(project, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", project):
            return None
        with self._lock:
            gov = self._govs.get(project)
            if gov is not None:
                return gov
            hk, single = self._load()
            if hk is None or single is None or len(self._govs) >= self.MAX_PROJECTS:
                return None
            from context_compiler.handoff_governance import HandoffGovernance
            gov = HandoffGovernance(project, key=hk, deployment="shared", sink=self._sink,
                                    replay=lambda pid, single=single: single.insert("handoff", pid))
            self._govs[project] = gov
            return gov


def _start_a2a_gateway(access, identifier, mode, sink, **kw):
    """The A2A Gateway of this replica (agent rows from the tool-access policy snapshot; tasks, contexts, tickets and
    push configs in Postgres), its probes dropped on every `cc_auth` notification and `a2a` snapshot push; None in
    local mode, without tool access or on a failure (every /a2a request is then refused 503 a2a_policy_unavailable;
    `_A2A_START_ERROR` holds the failure's type name for /__cc_status). The window book is set in main()
    (`set_windows`): until then, and if it never comes, a request is refused 503 (never uncounted). `kw`: more
    Gateway arguments (tests: `upstream`, `max_streams`)."""
    global _A2A_START_ERROR
    _A2A_START_ERROR = None
    if mode != "shared" or access is None or identifier is None or sink is None:
        return None
    try:
        replica = next((getattr(r, "replica_id", None) for r in identifier.resolvers
                        if getattr(r, "replica_id", None)), None) or ("px_" + os.urandom(8).hex())
        store = _a2a_gateway.GatewayStore(sink._pool)
        relay = _a2a_push.PushRelay(store)  # CC_A2A_PUBLIC_URL, CC_A2A_PUSH_ALLOWED_HOSTS, CC_ENCRYPTION_KEY
        gw = _a2a_gateway.Gateway(
            access, store, replica=str(replica)[:48], windows=None, rate_required=True,
            handoff=_A2aHandoffs(sink._pool, sink), settings=_a2a_settings,
            signing=A2A_SIGNING if A2A_SIGNING is not None else _a2a_gateway._FROM_ENV,
            tickets_ended=getattr(identifier, "forget_task", None), push=relay, **kw)
        listener = getattr(access, "listener", None)
        if listener is not None:
            listener.add_callback(gw.invalidate)
        if HUB is not None:
            HUB.register("a2a", gw.invalidate)  # an agent or card write elsewhere: probe again (the policy too)
        return gw
    except Exception as e:
        logger.warning("a2a gateway not started: %s", type(e).__name__)
        _A2A_START_ERROR = type(e).__name__[:64]
        return None


_A2A_START_ERROR = None
A2A_GATEWAY = _start_a2a_gateway(TOOL_ACCESS, IDENTITY, INSTALL_MODE, pg_sink)
from context_compiler.federation import Federation as _Federation
FEDERATION = (_Federation(pg_sink._pool,TOOL_ACCESS,A2A_GATEWAY)
              if INSTALL_MODE=="shared" and A2A_GATEWAY is not None and pg_sink is not None else None)


def _a2a_origin_allowed(origin_values):
    """AG4: no Origin header passes (agents send none); one Origin passes only when listed in CC_A2A_ALLOWED_ORIGINS
    (comma separated, exact, default empty); several never pass."""
    if not origin_values:
        return True
    if len(origin_values) != 1:
        return False
    allowed = {o.strip().rstrip("/").lower() for o in (os.environ.get("CC_A2A_ALLOWED_ORIGINS") or "").split(",")
               if o.strip()}
    return origin_values[0].strip().rstrip("/").lower() in allowed


def _a2a_gateway_status():
    """/__cc_status.a2a_gateway (AG29): agents by status, probe ages, tickets, push queue, refusals by reason, whether
    the signing and pairwise keys are loaded (never their values). Ids and counts only."""
    gw = A2A_GATEWAY
    if gw is None:
        if _A2A_START_ERROR is None:
            return {"enabled": False, "mode": INSTALL_MODE, "start_failed": False}
        return {"enabled": False, "mode": INSTALL_MODE, "start_failed": True, "error": "gateway_start_failed",
                "error_type": _A2A_START_ERROR}
    st = {"enabled": True, "mode": INSTALL_MODE, "start_failed": False, "agents": None}
    try:
        st.update(gw.status())
    except Exception as e:
        logger.warning("a2a gateway status failed: %s", type(e).__name__)
        st["error"] = True
    try:
        st["handoff_ready"] = bool(gw._handoff.ready()) if hasattr(gw._handoff, "ready") else False
    except Exception:
        st["handoff_ready"] = False
    try:
        counts = {}
        for row in TOOL_ACCESS.policy.get().a2a if TOOL_ACCESS is not None else ():
            k = str(row.get("status") or "-")
            counts[k] = counts.get(k, 0) + 1
        st["agents"] = counts
    except Exception as e:  # the policy cannot be had: requests are refused 503 a2a_policy_unavailable
        logger.warning("a2a gateway agents not read: %s", type(e).__name__)
    return st

# ── Workspace budgets (slice 4 spec 6) and the shared tick (C3 R3 SO5): shared mode with a database only, started
# in main(); local mode builds nothing (no book, no sync thread, byte-identical traffic). Every decision is
# budget.rs's (budgets.Book behind budget_sync.BudgetSync) or cc_scale's (the counter books); the proxy only carries
# out the verdict. One SharedSync per replica moves the budget deltas, the counters and the replica state in one
# transaction per 0.9 s. ──
from context_compiler import budget_sync as _budget_sync, budgets as _budgets, shared_sync as _shared_sync

BUDGETS = None
SHARED = None  # the replica's SharedSync (shared mode only)
SCALE_WINDOWS = None  # the replica's cc_scale window book (shared mode only)
SCALE_GAUGES = None  # the replica's cc_scale gauge book (shared mode only)
SCALE_STATE = None  # the replica state participant (its `live` list: more than one replica -> SO14 base refresh)
QUOTAS = None  # workspace_store.QuotaCache: the workspaces' quotas (shared mode only; SO9)
CONTEXT_BUDGETS = None  # workspace_store.ContextBudgetCache: the workspaces' context budgets (shared mode only; CT25)
RESPONSES_POLICIES = None  # workspace_store.ResponsesPolicyCache: the workspaces' Responses API policy (shared; RA12 / RA15)
READY = None  # scale.Readiness (shared mode only; local mode: /__cc_ready is always 200 and SIGTERM stops at once)
KEY_FPS = {}  # this replica's key fingerprints (8 hex each, SO27; shared mode only)
POOL_BUDGET = None  # SO29: the connection budget at start ({state: ok | tight, ...}; shared mode only)
INFLIGHT = _scale.InFlight()  # the requests being served (a drain waits for them)


def _start_shared(identifier, mode, sink):
    """The BudgetSync (the budget book) as the first participant of this replica's SharedSync (with the counter books
    and the replica state; one tick per 0.9 s on the metrics pool, under this replica's id from slice 1's
    registration), started; returns the BudgetSync. None in local mode, without a database or on a failure (shared
    mode then does not start: main())."""
    global SHARED, SCALE_WINDOWS, SCALE_GAUGES, SCALE_STATE, QUOTAS, CONTEXT_BUDGETS, RESPONSES_POLICIES
    if mode != "shared" or identifier is None or sink is None:
        return None
    try:
        replica = next((getattr(r, "replica_id", None) for r in identifier.resolvers
                        if getattr(r, "replica_id", None)), None) or REPLICA_ID
        pool = sink._pool
        budget = _budget_sync.BudgetSync(pool, replica)
        windows, gauges = _scale.window_book(), _scale.gauge_book()
        state = _shared_sync.ReplicaStateParticipant(replica)
        if HUB is not None:
            state.versions = HUB.versions  # the snapshot versions this replica has seen (SO4)
        _wire_stored_keys(state)  # {mode, readable, reason, families}: words only (multi-proxy stored keys)
        # Shared state off (the scaling test's honesty run, G10): the counter books are never flushed or read, so
        # each replica counts alone (local mode of cc_scale); the budget and the replica state stay shared.
        # Auth failures are counted across replicas (one limit for k replicas; identity.SharedFailureLimiter) in a
        # book of their own: failure keys an attacker can multiply never fill the quota / rate book (its key cap).
        auth_book = _scale.window_book()
        counters = ([_shared_sync.CountersParticipant(replica, windows, gauges, _scale.PostgresCounterStore()),
                     _shared_sync.CountersParticipant(replica, auth_book, _scale.gauge_book(),
                                                      _scale.PostgresCounterStore(), name="auth_failures")]
                    if SHARED_STATE else [])
        shared = _shared_sync.SharedSync(pool, replica, [budget, *counters, state])
        if counters:
            for r in identifier.resolvers:
                if hasattr(r, "set_failure_book"):
                    r.set_failure_book(auth_book)
        _start_readiness(shared, state, replica)
        shared.start()
        from context_compiler.workspace_store import ContextBudgetCache, QuotaCache, ResponsesPolicyCache
        QUOTAS = QuotaCache(pool, hub=HUB)  # read on first use, again when the `quota` snapshot kind moves
        CONTEXT_BUDGETS = ContextBudgetCache(pool, hub=HUB)  # same policy snapshot path; the `runtime` kind (CT25)
        RESPONSES_POLICIES = ResponsesPolicyCache(pool, hub=HUB)  # and the Responses API policy (RA12 / RA15)
        SHARED, SCALE_WINDOWS, SCALE_GAUGES, SCALE_STATE = shared, windows, gauges, state
        return budget
    except Exception as e:
        logger.warning("workspace budgets not started: %s", type(e).__name__)
        return None


_start_budgets = _start_shared  # the slice 4 name


# ── Readiness, drain and key agreement (C3 R3 SO27-SO29). Shared mode only; local mode builds none of it. ──
def _key_material(env):
    """The keys whose fingerprints replicas compare (never logged, never stored: only their fingerprints leave):
    the checkpoint key (CC_CHECKPOINT_KEY / _FILE; never created here), the vault key in use, the single-use key
    (CC_SINGLE_USE_KEY, else derived from the checkpoint key, SO15) and the token secret (CC_SECRET_KEY, else the
    dashboard secret file when it exists)."""
    try:
        ck = _checkpoint_key("postgres")[0]
    except Exception:
        ck = None
    su = _scale.single_use_key(env, ck)  # the key the single-use store digests with (SO15)
    ts = env.get("CC_SECRET_KEY") or None
    if ts is None:
        try:
            from context_compiler.dashboard import security as _security
            path = _security.secret_path()
            ts = _security.load_or_create_secret(path, create=False) if path.exists() else None
        except Exception:
            ts = None
    return {"checkpoint": ck, "vault": _vault_key if VAULT_ENABLED else None, "single_use": su, "token_secret": ts}


_TRACE_CONV_KEY = []  # [key or None], read once (shared mode)


def _agent_header(headers):
    """The first X-CC-Agent value, at most 64 chars, else None. Validation is Rust's (agent_proxied_attribution); this
    only bounds length. The header is an AgentQila header: strip_cc_credentials keeps it from the provider."""
    for name, value in (headers.items() if hasattr(headers, "items") else headers or ()):
        if isinstance(name, str) and isinstance(value, str) and name.lower() == "x-cc-agent":
            return value.strip()[:64] or None
    return None


def _stored_conversation(conv, workspace):
    """The conversation id a stored row carries (C3 R3 SO24: trace rows, cc_spans, cc_prompt_usage,
    cc_ask_first_events, cc_run_projects). The conversation key is an unkeyed digest of the first message: local mode
    keeps it as today; shared mode stores `cc_scale` keyed digest of (workspace, conversation) under the single-use
    key (the same on every replica, SO27), so two workspaces with the same first message get different ids and no
    stored row holds the unkeyed digest. No key: the id is left out ("")."""
    if not conv:
        return conv
    # The pseudonymous works-council modes digest in local mode too (privacy_stage; Standard: unchanged). Accepted
    # (S2 ruling): a local install with no single-use/checkpoint key stores "" (fail closed), so conversation links
    # are lost there until a key exists.
    force = INSTALL_MODE != "shared" and _privacy_stage.pseudonymous(
        _privacy_stage.of(None, str(workspace or "") or _privacy_mode.WS_DEFAULT))
    if INSTALL_MODE != "shared" and not force:
        return conv
    if not _TRACE_CONV_KEY:
        try:
            _TRACE_CONV_KEY.append(_key_material(os.environ)["single_use"])
        except Exception:
            _TRACE_CONV_KEY.append(None)
    return _scale.stored_conversation(str(workspace or ""), conv, _TRACE_CONV_KEY[0], force=force)


def _trace_conversation(conv, ident):
    """The conversation id a trace row carries: `_stored_conversation` under the identity's workspace."""
    return _stored_conversation(conv, (ident or {}).get("workspace") or "")


def _conversation_memory_key(conv, workspace):
    """An in-memory per-conversation key (ask-first override and asked marks): workspace-qualified in shared mode,
    so a conversation of one workspace never answers for another's; today's key in local mode. Never stored."""
    if INSTALL_MODE != "shared" or not conv:
        return conv
    return f"{workspace or ''}\x1f{conv}"


def _listener_healthy():
    lst = _listener_of(IDENTITY)
    return lst is not None and bool(lst.healthy())


def _core_unavailable():
    """The native core binding is unusable (the build handshake says incompatible, or cannot say): not ready."""
    try:
        from context_compiler import _build
        return str(_build.status().get("status")) in ("incompatible", "error")
    except Exception:  # noqa: BLE001
        return True


def _policy_loaded(load=False):
    """A tool-access policy snapshot is loaded (`load`: try to load one now; a failure is not loaded)."""
    ta = TOOL_ACCESS
    if ta is None:
        return False
    cache = getattr(ta, "policy", None)
    if getattr(cache, "_policy", None) is not None:
        return True
    if not load:
        return False
    try:
        cache.get()
        return True
    except Exception:
        return False


def _start_readiness(shared, state, replica):
    """READY over this replica's checks; the state row publishes its key fingerprints and readiness each tick."""
    global READY, KEY_FPS
    KEY_FPS = _scale.key_fingerprints(_key_material(os.environ))
    READY = _scale.Readiness(listener=_listener_healthy, policy=_policy_loaded,
                             tick=lambda: state.confirmed,  # a committed tick read the live fingerprints
                             mismatch=lambda: _scale.key_mismatch(KEY_FPS, state.live, replica),
                             unshared=lambda: _scale.unshared_unguarded(SHARED_STATE))
    state.key_fps = lambda: dict(KEY_FPS)
    state.ready = READY.ready


def _first_tick(timeout=2.0):
    """Shared mode at start: wait (bounded) for the first shared tick, so key agreement is known before the
    listener opens, then warm the policy snapshot and check the connection budget (SO29). If the tick is slower,
    proxied requests are refused 503 replica_not_ready until it has confirmed key agreement (never served unchecked)."""
    global POOL_BUDGET
    if SHARED is None:
        return
    end = time.monotonic() + timeout
    while not getattr(SCALE_STATE, "confirmed", False) and time.monotonic() < end:
        time.sleep(0.05)
    if not getattr(SCALE_STATE, "confirmed", False):
        logger.warning("First shared tick pending: proxied requests are refused 503 replica_not_ready until it "
                       "confirms key agreement")
    _policy_loaded(load=True)
    try:
        with pg_sink._pool.connection(timeout=1.0) as conn:
            POOL_BUDGET = _scale.pool_budget(conn, len(getattr(SCALE_STATE, "live", None) or ()) or 1,
                                             _scale.connections_per_replica())
        if POOL_BUDGET["state"] == "tight":
            logger.warning("Connection budget tight: %d live replicas x %d connections > max_connections %d - %d",
                           POOL_BUDGET["live"], POOL_BUDGET["per_replica"], POOL_BUDGET["max_connections"],
                           _scale.POOL_HEADROOM)
    except Exception as e:
        logger.warning("connection budget not read: %s", type(e).__name__)
    if READY is not None and READY.mismatch():
        logger.error("Replica keys differ from the oldest live replica's (%s)%s", ", ".join(READY.mismatch()),
                     ": allowed (CC_ALLOW_KEY_MISMATCH=1)" if READY.allow_mismatch
                     else ": not ready, proxied requests are refused 503 replica_misconfigured")


def _tell_streams():
    """Stopping: every SSE stream still open gets one error event in its own format (proxy_drain), so the client
    reads "the proxy is going away, retry" rather than a cut. Returns how many were told. Never raises."""
    try:
        n = STREAMS.end_all()
    except Exception as e:  # noqa: BLE001
        logger.warning("could not end open streams (non-fatal): %s", type(e).__name__)
        return 0
    if n:
        METRICS.streams_told.inc(n)
        logger.warning("Shutdown: %d open stream(s) ended with a proxy_shutting_down error event", n)
    return n


def _finish_inflight():
    """Shared-mode stop: wait for the requests in flight, at most CC_DRAIN_INFLIGHT_S (default 30 s, at most 3600),
    then end the streams still open. True when none was left at the end of the wait."""
    wait = _scale.inflight_s()
    idle = INFLIGHT.wait_idle(wait)
    if not idle:
        logger.warning("Drain: %d requests still in flight after %.0f s (CC_DRAIN_INFLIGHT_S)", INFLIGHT.count, wait)
    _tell_streams()
    return idle


def _drain(server, drain_s=None):
    """SIGTERM in shared mode (SO28): not ready at once, keep serving for CC_DRAIN_S (the balancer moves traffic),
    then stop the listener; main() then waits for in-flight requests (at most 30 s) and runs the final flushes."""
    READY.drain()
    getattr(server, "stop_keepalive", lambda: None)()  # kept-alive connections close; the balancer reconnects elsewhere
    wait = _scale.drain_s() if drain_s is None else drain_s
    logger.info("Draining: not ready; serving %.0f s more, then finishing in-flight requests", wait)
    time.sleep(wait)
    server.shutdown()


# ── Shared counters on the request path (C3 R3 SO6-SO9, SO14). Shared mode only: in local mode the books are None and
# none of this runs. Every decision is cc_scale's (the books) or cc-rules' (builtin.workspace_quota,
# max_concurrent_subagents); the proxy reads the views, passes them to the guard and enters / leaves the levels. ──
_SUBAGENT_OWN = {}  # root run id -> this replica's guard_subagents level (to tell other replicas' part of the view)
_SUBAGENT_LOCK = threading.Lock()


def _multi_replica():
    """More than one proxy replica was live at the last shared tick (SO14's 1 s base refresh runs only then)."""
    st = SCALE_STATE
    return st is not None and len(st.live or ()) > 1


def _wants_stream(data):
    return isinstance(data, dict) and data.get("stream") is True


def _context_budgets_of(ident):
    """The request's workspace context budgets (CT25) from the policy snapshot, or None (local mode, no identity, or a
    workspace on the defaults). Never raises."""
    try:
        ws = (ident.get("workspace") or "") if ident else ""
        return CONTEXT_BUDGETS.get(ws) if CONTEXT_BUDGETS is not None and ws else None
    except Exception:
        return None


class _PolicyUnavailable(Exception):
    """The workspace's Responses policy cannot be read yet (shared mode, the snapshot never loaded): fail closed."""


def _responses_policy_of(ident):
    """The request's workspace Responses API policy (RA12 / RA15) from the policy snapshot as the JSON text the core
    reads, or "" (local mode, no identity, or a workspace on allow / allow). Raises _PolicyUnavailable in shared mode
    when the snapshot has never loaded: a refuse policy must not be skipped because the database was down at the
    first request. A snapshot once loaded stays in force across a failed reload."""
    ws = (ident.get("workspace") or "") if ident else ""
    if RESPONSES_POLICIES is None or not ws:
        return ""
    policy = RESPONSES_POLICIES.get(ws)
    if policy is None and not RESPONSES_POLICIES.status().get("loaded"):
        raise _PolicyUnavailable()
    return json.dumps(policy, separators=(",", ":")) if policy else ""


_RESPONSES_POLICY_MESSAGES = {
    "responses_background_unsupported": "AgentQila: background responses are not supported",
    "responses_server_history_refused": (
        "AgentQila: this workspace does not allow history held by the provider (previous_response_id, "
        "conversation, item_reference or a stored prompt); send the history in the request"),
    "responses_store_refused": (
        "AgentQila: this workspace does not allow the provider to store responses; send store: false"),
}


def _responses_policy_check(trace, rdata, ident, count):
    """RA10 / RA12 / RA14 / RA15 / RA17 on a Responses create or count request (`_core.responses_policy`, the function
    the embedded runtime runs too). Returns ("refused", code, message) before anything is forwarded; ("unavailable",)
    when the policy cannot be read or understood (fail closed, 503); else ("ok", dirty): the content-free steps are
    recorded (`secret_guard` `history: server_held`, `responses_store`) and, under `store: no_store` with no `store`,
    `"store": false` is written into `rdata` (dirty True); the third item is the function that records the history
    step (the caller runs it after the slot scan)."""
    try:
        out = json.loads(_core.responses_policy(json.dumps(rdata, separators=(",", ":")), _responses_policy_of(ident),
                                                bool(count)))
    except (_PolicyUnavailable, ValueError):
        return ("unavailable",)
    f = out["facts"]
    code = out.get("refuse")
    if code:
        trace.step("provider_policy", "blocked", f"responses request refused: {code}",
                   detail={"reason": code, "status": 400})
        return "refused", code, _RESPONSES_POLICY_MESSAGES.get(code)
    def history():  # noted on the scan's secret_guard row
        if f["server_history"]:  # on the guard's own row (trace.annotate)
            trace.annotate("secret_guard", {"history": "server_held", "previous_response_id": f["previous_response_id"],
                                            "conversation": f["conversation"], "item_references": f["item_references"],
                                            "stored_prompt": f["stored_prompt"]})

    forced = bool(out.get("force_store_off"))
    if not count:
        detail = {"stored": bool(f["response_stored"]) and not forced, "background": False}
        if forced:
            detail["forced_off"] = True
        trace.step("responses_store", "applied", "provider-side storage", detail=detail)
    if forced:
        rdata["store"] = False
    return "ok", forced, history


def _quota_input(workspace, streaming):
    """The builtin.workspace_quota input for this request (GuardRequest.quota), or None (local mode, unattributed,
    or the workspace has no quota): scale.quota_input over this replica's books and its quota snapshot."""
    if QUOTAS is None or SCALE_WINDOWS is None or SCALE_GAUGES is None or not workspace:
        return None
    return _scale.quota_input(SCALE_WINDOWS, SCALE_GAUGES, QUOTAS.get(workspace), workspace, streaming, time.time())


def _quota_fail_closed():
    """The org's cost_rules_fail is `closed` (a quota the engine could not decide answers 503)."""
    book = getattr(BUDGETS, "book", None) if BUDGETS is not None else None
    return getattr(book, "fail", "open") == "closed"


def _remote_slots(root):
    """Tell the guard how many subagent requests of `root` other live replicas have in flight (the guard_subagents
    gauge less this replica's own level), or the live count for the local share while the counters are degraded.
    Never raises."""
    if SCALE_GAUGES is None or not root:
        return
    try:
        with _SUBAGENT_LOCK:
            own = _SUBAGENT_OWN.get(root, 0)
        others, live = _scale.remote_subagents(SCALE_GAUGES, root, own, time.time())
        guard.set_remote_slots(root, others, live)
    except Exception as e:  # noqa: BLE001 - the local count stands
        logger.debug("remote subagent slots not set: %s", type(e).__name__)


def _scale_enter(workspace, streaming, root=None):
    """Count a forwarded request (scale.count_request: ws_rpm, ws_streams while it streams, guard_subagents for a
    subagent). Returns what `_scale_leave` releases. Never raises."""
    if SCALE_WINDOWS is None:
        return []
    try:
        held = _scale.count_request(SCALE_WINDOWS, SCALE_GAUGES, workspace, streaming, root, time.time())
    except Exception as e:  # noqa: BLE001 - counting never fails a request
        logger.warning("shared counters not counted: %s", type(e).__name__)
        return []
    for scope, key in held:
        if scope == _scale.SUBAGENTS_SCOPE:
            with _SUBAGENT_LOCK:
                _SUBAGENT_OWN[key] = _SUBAGENT_OWN.get(key, 0) + 1
    return held


def _scale_leave(held):
    """Release the levels `_scale_enter` took (every completion path: called from do_POST's finally)."""
    if not held or SCALE_GAUGES is None:
        return
    try:
        _scale.release(SCALE_GAUGES, held)
    except Exception as e:  # noqa: BLE001
        logger.debug("shared levels not released: %s", type(e).__name__)
    for scope, key in held:
        if scope == _scale.SUBAGENTS_SCOPE:
            with _SUBAGENT_LOCK:
                n = _SUBAGENT_OWN.get(key, 0) - 1
                if n > 0:
                    _SUBAGENT_OWN[key] = n
                else:
                    _SUBAGENT_OWN.pop(key, None)


# ── C3 R3 gateways, outbound (plan 2026-10-22-c3-r3-gateways G1-G8, G15, G26): AQ in front of a LiteLLM / Portkey
# gateway. The decisions are the core's (gateway_core); gateway_upstream reads the registration and the secret
# references. Shared mode only: in local mode GATEWAYS stays None and CC_UPSTREAM is a plain pass-through. ──
from context_compiler import gateway_upstream as _gateway_upstream
from context_compiler import gateway_inbound as _gateway_inbound

GATEWAYS = None
#: C3 R3 gateways, inbound (G9-G13, G15): AQ behind a LiteLLM / Portkey gateway. The token resolver hands every
#: gateway key to it (decisions: the core's gateway_inbound); None in local mode, where a gateway key is refused.
GATEWAY_INBOUND = None
#: G25: compute each request's canonical decision JSON (trace.decision_summary) and store it as the trace's
#: `decision_summary` row (shared mode only; no per-request core call when this is off).
DECISION_SUMMARY_STORED = True


def _start_gateways(identifier, mode, upstream):
    """The outbound gateway profile reader (its caches dropped on slice 1's cc_auth listener); None in local mode,
    without a database or on a failure (shared mode then does not start: main())."""
    if mode != "shared" or identifier is None or getattr(identifier, "pool", None) is None:
        return None
    try:
        listener = next((getattr(r, "listener", None) for r in identifier.resolvers
                         if getattr(r, "listener", None) is not None), None)
        hop_key = _gateway_upstream.hop_key_value(_config_value("hop_key"))
        return _gateway_upstream.GatewayUpstream(identifier.pool, upstream, listener, hop_key, hub=HUB)
    except Exception as e:
        logger.warning("gateway profile not started: %s", type(e).__name__)
        return None


def _start_gateway_inbound(identifier, mode):
    """The inbound gateway path (shared mode with a database only), handed to every token resolver; None otherwise
    (a gateway key is then refused gateway_not_inbound: fail closed). The hop key is read exactly as the outer
    proxy reads it (gateway_upstream.hop_key_value), so both ends of a relay hold the same key."""
    if mode != "shared" or identifier is None or getattr(identifier, "pool", None) is None:
        return None
    try:
        listener = next((getattr(r, "listener", None) for r in identifier.resolvers
                         if getattr(r, "listener", None) is not None), None)
        hop_key = _gateway_upstream.hop_key_value(_config_value("hop_key"))
        # C3 R3 SO15: nonces and hop markers single-use across replicas (cc_single_use), behind the local sets
        su_key = _key_material(os.environ)["single_use"]
        if su_key is None:
            logger.error("No single-use key (CC_SINGLE_USE_KEY, or CC_CHECKPOINT_KEY to derive it): asserted "
                         "gateway requests are refused 503 attribution_unavailable and relays are charged again")
        # Shared state off (honesty run, G10): the per-replica sets alone, as before C3 R3
        shared = _scale.PostgresSingleUse(identifier.pool, su_key) if SHARED_STATE else None
        inbound = _gateway_inbound.GatewayInbound(
            identifier.pool, listener, hop_key, hub=HUB,
            nonces=_gateway_inbound.SingleUse(shared=shared, kind="nonce"),
            hops=_gateway_inbound.SingleUse(shared=shared, kind="hop"))
        for r in identifier.resolvers:
            if hasattr(r, "set_inbound"):
                r.set_inbound(inbound)
        return inbound
    except Exception as e:
        logger.warning("inbound gateway path not started: %s", type(e).__name__)
        for r in identifier.resolvers:  # forwarded identity headers are then refused, never ignored
            if hasattr(r, "set_inbound_unavailable"):
                r.set_inbound_unavailable(True)
        return None


def _scale_status():
    """/__cc_status.scale (C3 R3 SO14-SO29): one operator view of this replica in shared mode, numbers, codes and key
    fingerprints only (never a key, a nonce, a token or content). Local mode: None. Never raises."""
    if SHARED is None or READY is None:
        return None
    try:
        out = {"replica_id": getattr(SCALE_STATE, "replica_id", None) or REPLICA_ID,
               "live_replicas": len(getattr(SCALE_STATE, "live", None) or ()),
               "mode": "shared" if SHARED_STATE else "unshared"}
        ready = READY.status()
        out["ready"], out["checks"] = ready["ready"], ready["checks"]
        kinds = (HUB.status().get("kinds") if HUB is not None else None) or {}
        out["snapshot"] = {k: {"version": v.get("version"), "age_s": v.get("age_s")} for k, v in kinds.items()}
        sh = SHARED.status()
        out["sync"] = {"last_age_s": sh.get("last_sync_age_s"), "lag_ms": sh.get("sync_lag_ms"),
                       "errors": sh.get("sync_errors")}
        now = time.time()
        win, gau = json.loads(SCALE_WINDOWS.status(now)), json.loads(SCALE_GAUGES.status(now))
        modes = {win.get("mode"), gau.get("mode")}
        out["counters"] = {"mode": next(iter(modes)) if len(modes) == 1 else "degraded",
                           "keys": int(win.get("keys") or 0) + int(gau.get("keys") or 0)}
        su = getattr(GATEWAY_INBOUND, "nonces", None)
        shared_su = getattr(su, "shared", None)
        held = len(su) if su is not None else 0
        counts = shared_su.status() if shared_su is not None else {}
        out["single_use"] = {"held": held, "unavailable": int(counts.get("error", 0)) + int(counts.get("timeout", 0))}
        cp = _checkpoint_status().get("sync") or {}
        out["checkpoint_sync"] = {"mode": cp.get("mode"), "readthrough": cp.get("readthrough_reads", 0),
                                  "writethrough_late": cp.get("writethrough_late", 0)}
        out["keys"] = {**KEY_FPS, "mismatch": READY.mismatch()}
        out["pool_budget"] = POOL_BUDGET
        return out
    except Exception as e:
        logger.warning("scale status failed: %s", type(e).__name__)
        return {"error": "unavailable"}


def _gateway_status():
    """/__cc_status.gateways (G26): the outbound profile, inbound gateways, counts. No secret or header values."""
    if GATEWAYS is None and GATEWAY_INBOUND is None:
        return {"enabled": False}
    try:
        out = GATEWAYS.status() if GATEWAYS is not None else {"enabled": True, "outbound": None}
    except Exception as e:
        logger.warning("gateway status failed: %s", type(e).__name__)
        out = {"enabled": True, "error": "unavailable"}
    try:
        out["inbound"] = GATEWAY_INBOUND.status() if GATEWAY_INBOUND is not None else None
    except Exception as e:
        logger.warning("inbound gateway status failed: %s", type(e).__name__)
        out["inbound"] = {"error": "unavailable"}
    return out


def _send_upstream(conn, method, path, body, pairs):
    """Send a request whose headers are (name, value) pairs in order, repeats kept (the gateway plan)."""
    conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
    for k, v in pairs:
        conn.putheader(k, v)
    conn.endheaders(body)


def _gateway_pairs(fwd, body_len):
    """The gateway plan's headers plus the framing the proxy sets (Host, Content-Length, Accept-Encoding: identity,
    as _upstream_headers does for the provider path)."""
    return [*fwd.headers, ("Content-Length", str(body_len)), ("Host", ANTHROPIC_API), ("Accept-Encoding", "identity")]


def _reply_pairs(response, forward_base):
    """The reply's headers the client may see: the gateway's reply filter (G8) on a gateway request, else all of
    them as before."""
    headers = response.getheaders()
    if isinstance(forward_base, _gateway_upstream.Forward) and GATEWAYS is not None:
        return GATEWAYS.reply(forward_base, headers)
    return headers


# ── Debug mode (spec 2026-10-31-debug-mode-design.md): pause, step and continue on model requests. Off unless
# CC_PROXY_DEBUG=1; off builds nothing and adds no hold step. Every decision is cc-debug's (Rust); the proxy holds the
# connection and carries out the answer. ──
from context_compiler import debug_mode as _debug_mode
from context_compiler import debug_switch as _debug_switch


def _debug_user_text(messages):
    """The text of the last user message (a plain string or its first text block); "" if none. For the debug view only:
    shown when content capture is on, redacted like stored content."""
    try:
        for msg in reversed(messages or []):
            if not isinstance(msg, dict) or msg.get("role") != "user":
                continue
            content = msg.get("content", "")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
                        return block["text"]
    except Exception:
        pass
    return ""


def _new_debug_mode(mode, identifier, sink):
    """A DebugMode wired to its audit trail and catalog snapshot, or None when it cannot be built safely (shared mode needs
    the database for the identity and the audit trail: nothing is ever held without an audit trail)."""
    if not _debug_mode.available():
        logger.warning("debug mode not started: this core has no debug mode (rebuild it)")
        return None
    if mode == "shared":
        if identifier is None or sink is None:
            logger.warning("debug mode not started: shared mode needs the database (identity and audit trail)")
            return None
        audit, snapshot = _debug_mode.pg_audit_writer(sink._pool), identifier.project_snapshot
    else:
        audit = _debug_mode.log_audit_writer()
        if sink is not None:
            audit = _debug_mode.fallback_audit_writer(_debug_mode.pg_audit_writer(sink._pool), audit)
        snapshot = _debug_mode.local_snapshot
    return _debug_mode.DebugMode(audit, snapshot)


def _start_debug(env, mode, identifier, sink, cfg=None, actor="system", reason="startup"):
    """The DebugMode, or None when off or when it cannot be started safely. `cfg` (the console switch) is used when given;
    otherwise CC_PROXY_DEBUG must be on in `env` and the hold settings come from the CC_PROXY_DEBUG_* variables."""
    if cfg is None and (env.get("CC_PROXY_DEBUG") or "").strip().lower() not in _TRUE:
        return None
    try:
        dbg = _new_debug_mode(mode, identifier, sink)
        if dbg is None:
            return None
        cfg = cfg if cfg is not None else _debug_mode.settings_from_env(env)
        dbg.settings = cfg  # for /__cc_status.debug
        if dbg.configure(True, actor=actor, reason=reason, **cfg).get("ok") is not True:
            logger.warning("debug mode not started: invalid settings")
            return None
        return dbg
    except Exception as e:
        logger.warning("debug mode not started: %s", type(e).__name__)
        return None


DEBUG = _start_debug(os.environ, INSTALL_MODE, IDENTITY, pg_sink)


def _debug_put(dbg):
    global DEBUG
    DEBUG = dbg


def _debug_switch_read():
    """The stored console switch (cc_instance_settings), read like the other live settings: one short query on the sink's pool."""
    with pg_sink._pool.connection(timeout=2) as conn:
        try:
            return _debug_switch.read_record(conn)
        finally:
            conn.rollback()


#: The console switch for debug mode (decisions are Rust's, cc-safety debug_switch). Only with a database: the record is stored
#: there and a console-started DebugMode needs the audit trail. None otherwise (CC_PROXY_DEBUG at start-up still works).
DEBUG_SWITCH = (_debug_switch.DebugSwitchWatcher(
    read=_debug_switch_read, put=_debug_put, env=lambda: os.environ.get("CC_PROXY_DEBUG"),
    build=lambda settings: _start_debug(os.environ, INSTALL_MODE, IDENTITY, pg_sink, cfg=dict(settings), actor="console", reason="console"))
    if pg_sink is not None and _debug_switch.available() else None)


def _record_debug_hold(trace, run_ctx, held_s, outcome):
    """The held request was released: add its wait to the trace (so the proxy-overhead figure leaves it out) and write one
    cc_debug_holds row (Overview "Held requests per day"). Never raises and never slows the request: the insert runs on a
    daemon thread; no database means nothing is written."""
    try:
        trace.debug_held_ms = float(getattr(trace, "debug_held_ms", 0.0) or 0.0) + max(held_s, 0.0) * 1000.0
        if pg_sink is None:
            return
        run_id = getattr(run_ctx, "run_id", None) if run_ctx is not None else None
        threading.Thread(target=pg_sink.emit_debug_hold, args=(run_id, held_s, str(outcome or "")), daemon=True).start()
    except BaseException as e:  # noqa: BLE001 - a record of a hold must never break the request path
        if not _recoverable(e):
            raise
        logger.warning("debug hold not recorded: %s", type(e).__name__)


def _proxy_overhead_ms(trace):
    """What the proxy added before forwarding: arrival -> sent upstream (policy, scoring, compression, lock waits), minus
    any time debug mode held the request. None when the request was never forwarded or the figure is not above zero
    ("not recorded", never a healthy 0)."""
    try:
        send = trace.marks().get("send")
        if send is None:
            return None
        ms = float(send) - float(getattr(trace, "debug_held_ms", 0.0) or 0.0)
        return round(ms, 1) if ms > 0 else None
    except Exception:
        return None


def _debug_sync():
    """Apply the console switch now if it is due (at most every few seconds); never raises and never blocks a request twice."""
    if DEBUG_SWITCH is None:
        return
    try:
        DEBUG_SWITCH.poll()
    except BaseException as e:  # a pyo3 PanicException is a BaseException
        if not _recoverable(e):
            raise
        logger.warning("debug switch not applied: %s", type(e).__name__)


def _debug_status():
    """/__cc_status.debug (the Debug setup page): whether debug mode is on, whether it was asked for but could not start
    (`requested`), the hold settings, the held count and whether stop checkpoints can be written. No path, no request.
    `source` says who decides: `env` (CC_PROXY_DEBUG is set), `console` (the Debug setup switch) or `none`; `switchable`
    whether the console can switch it (needs the database); `until` when a console switch turns itself off (epoch s)."""
    _debug_sync()
    env_set = bool((os.environ.get("CC_PROXY_DEBUG") or "").strip())
    requested = (os.environ.get("CC_PROXY_DEBUG") or "").strip().lower() in _TRUE
    source = "env" if env_set else ("console" if DEBUG_SWITCH is not None else "none")
    wanted = source == "console" and bool(getattr(DEBUG_SWITCH, "wanted", False))
    extra = {"source": source, "switchable": DEBUG_SWITCH is not None and not env_set,
             "until": getattr(DEBUG_SWITCH, "until", None) if source == "console" else None}
    if DEBUG is None:
        return {"enabled": False, "requested": requested or wanted, "available": _debug_mode.available(), **extra}
    try:
        return {**DEBUG.status(), "requested": requested or DEBUG.enabled or wanted, "available": True, **extra}
    except Exception as e:
        logger.warning("debug status failed: %s", type(e).__name__)
        return {"enabled": True, "requested": True, "available": True, "held": None, **extra}


#: Budget outcome -> (trace step outcome, cc_budget_events outcome or None, guard event action or None).
_BUDGET_REASONS = {
    "no_budget": ("passed", None, None), "within": ("passed", None, None),
    "budget_warning": ("warned", "warned", "warn"), "budget_exceeded": ("warned", "exceeded", "warn"),
    "budget_unknown": ("warned", "unknown", "warn"), "budget_exhausted": ("blocked", "blocked", "block"),
    "budget_unavailable": ("blocked", "unavailable", None),
    # the department rung: the action (block or warn) decides refuse or forward
    "department_budget_exceeded": ("warned", "exceeded", "warn"),
}


def _workspace_name(workspace):
    """The workspace's display name for a refusal or warning message: the budgeted workspace's name as of the last
    counter sync (BudgetSync.workspace_name, memory only, so it holds with the database down); the id otherwise."""
    try:
        return (BUDGETS.workspace_name(workspace) if BUDGETS is not None else None) or workspace
    except Exception as e:  # noqa: BLE001 - the id stands; type only
        logger.warning("workspace name not read: %s", type(e).__name__)
        return workspace


#: The one POST endpoint a budget never refuses or charges (it costs nothing): Anthropic's token count.
_FREE_ENDPOINT = "/v1/messages/count_tokens"


def _normal_path(path):
    """The path as an upstream would route it: query and fragment dropped, percent-escapes decoded (repeatedly),
    backslashes as slashes, empty and `.` segments dropped, `..` resolved, lower case, no trailing slash."""
    from urllib.parse import unquote
    p = (path or "").split("?", 1)[0].split("#", 1)[0]
    for _ in range(4):  # a double-encoded %252F reads as / too
        q = unquote(p)
        if q == p:
            break
        p = q
    out = []
    for seg in p.replace("\\", "/").split("/"):
        seg = seg.split(";", 1)[0].strip()
        if seg in ("", "."):
            continue
        if seg == "..":
            if out:
                out.pop()
            continue
        out.append(seg.lower())
    return "/" + "/".join(out)


def _budget_counted(path):
    """Whether a request is budgeted: every POST but Anthropic's count_tokens and the Responses routes that are never
    charged (C3 R4 RA34), judged on the normalised path (case, encoding, dot segments, trailing slash), never on the
    run's `counted` flag alone: a run is also left uncounted for other /v1/messages/* paths (batches), which cost
    money."""
    return not _normal_path(path).endswith(_FREE_ENDPOINT) and _responses_route("POST", path) not in _RESPONSES_UNCHARGED


#: C3 R4 RA34: the Responses routes never charged, even when their reply carries `usage` (a retrieved or cancelled
#: response's usage was charged at create); `unsupported` paths are refused before forwarding.
_RESPONSES_UNCHARGED = ("count", "retrieve", "input_items", "cancel", "delete", "conversation_items", "unsupported")


def _responses_route(method, path):
    """The Responses route of a request (`cc_shape::responses::route`, RA1): create, count, retrieve, ..., or "other"
    for every path outside the Responses and Conversations APIs (and on a core without the binding)."""
    norm = _normal_path(path)  # an escaped spelling (%72esponses) reads as the route it is
    if "/responses" not in norm and "/conversations" not in norm:
        return "other"  # no Responses route can match: the common paths never cross the binding
    try:
        route = _core.shape_route(method, path)
    except Exception as e:
        logger.debug("responses route unavailable: %s", type(e).__name__)
        return "other"
    if route == "other" and _conversation_kind(path) == "object":
        return "conversation_items"  # Task 12: `/v1/conversations/{id}` (retrieve, update, delete) is never charged
    return route


_CONVERSATION_PATH = re.compile(r"(^|/)v1/conversations(?:/[^/]+(?:/items(?:/[^/]+)?)?)?$")
#: The methods the Conversations API answers on each path kind (anything else is refused 400, never forwarded).
_CONVERSATION_METHODS = {"collection": ("POST",), "object": ("GET", "POST", "DELETE"), "items": ("GET", "POST"),
                         "item": ("GET", "DELETE")}


def _conversation_kind(path):
    """The Conversations API path kind (C3 R4 Task 12, `cc_shape::responses::conversation_path`): `collection`
    (`/v1/conversations`), `object` (`/{id}`), `items` (`/{id}/items`), `item` (`/{id}/items/{item}`), else None."""
    norm = _normal_path(path)
    m = _CONVERSATION_PATH.search(norm)
    if m is None:
        return None
    tail = norm[norm.index("/conversations") + len("/conversations"):].strip("/")
    segs = tail.split("/") if tail else []
    return ("collection", "object", "items", "item")[len(segs)] if len(segs) <= 3 and (len(segs) != 2 or segs[1] == "items") else None


def _conversation_route_ok(method, path):
    """A governed Conversations path answered on a method it has."""
    kind = _conversation_kind(path)
    return kind is not None and method.upper() in _CONVERSATION_METHODS[kind]


def _usage_family(path):
    """The `cc_shape` family of a request's usage (RA32): `anthropic` on /v1/messages, `openai_chat` on chat
    completions, `openai_responses` on a Responses route, else "" (the usage object's shape decides)."""
    if "/v1/messages" in path:
        return "anthropic"
    if _is_chat_call(path):
        return "openai_chat"
    return "openai_responses" if _responses_route("POST", path) != "other" else ""


def _budget_detail(v):
    """The budget step's detail: ids and numbers only."""
    return {"workspace": v.get("workspace"), "period": v.get("period"),
            "spent_usd": round((v.get("spent_micros") or 0) / 1e6, 6),
            "limit_usd": round((v.get("limit_micros") or 0) / 1e6, 6), "pct": v.get("pct"),
            "reason": v.get("reason"), "stale_s": v.get("stale_s")}


def _budget_charge(meta, usage):
    """Charge one reply's usage to the request's workspace (the model its usage row is priced with). Fail open:
    an error is logged by type only."""
    b = BUDGETS
    workspace = (meta or {}).get("budget_workspace")
    if b is None or not workspace or not isinstance(usage, dict):
        return
    try:
        if meta.get("family") == "openai_responses":  # C3 R4 RA32: priced by its family (chat, Anthropic: unchanged)
            out = b.charge(workspace, str(meta.get("model") or ""), usage, family="openai_responses")
        else:
            out = b.charge(workspace, str(meta.get("model") or ""), usage)
        if not out.get("ok"):
            logger.warning("budget charge failed (non-fatal): %s", out.get("error"))
    except Exception as e:
        logger.warning("budget charge failed (non-fatal): %s", type(e).__name__)


def _budget_status():
    if BUDGETS is None:
        return {"enabled": False}
    try:
        return BUDGETS.status()
    except Exception as e:
        logger.warning("budget status failed: %s", type(e).__name__)
        return {"enabled": True, "error": "unavailable"}


def _provider_keys(cfg, env):
    """The provider credentials AQ injects for a token request: Anthropic ANTHROPIC_API_KEY, OpenAI OPENAI_API_KEY,
    or what cc.config.json "provider_keys" names ({"anthropic": {"env": NAME} | {"file": PATH}}; never the key).
    Never logged."""
    out = {"anthropic": env.get("ANTHROPIC_API_KEY", ""), "openai": env.get("OPENAI_API_KEY", "")}
    for name, src in (cfg.items() if isinstance(cfg, dict) else ()):
        if name not in out or not isinstance(src, dict):
            continue
        if isinstance(src.get("env"), str):
            out[name] = env.get(src["env"], "")
        elif isinstance(src.get("file"), str):
            try:
                out[name] = Path(src["file"]).expanduser().read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as e:
                logger.warning("provider key file for %s not readable: %s", name, type(e).__name__)
                out[name] = ""
    return {k: (v or "").strip() for k, v in out.items()}


PROVIDER_KEYS = _provider_keys(_config_value("provider_keys"), os.environ)

# Connect your first agent (Task 4): a provider key pasted in the console is sealed in cc_provider_keys; the proxy
# reads it at request time through a 10 s cache per family. Which source wins (the row's own credential, the stored
# key, the environment/config key) is the Rust core's verdict. Any failure (no database, no table, no or wrong
# CC_ENCRYPTION_KEY, a closed pool) means "no stored key": never an exception, never a failed request.
from context_compiler import provider_keys as _stored_provider_keys

STORED_KEY_TTL = 10.0
STORED_KEY_CHECKOUT_TIMEOUT = 0.25  # seconds a request may wait for a pool connection to read a stored key
_STORED_KEY_CACHE = {}  # family -> (expires_at monotonic, key or None)
_STORED_KEY_LOCK = threading.Lock()
_STORED_KEY_REFRESHING = set()  # families one request is reading now (stampede guard)
_STORED_KEY_FAMILIES = ("anthropic", "openai")

# Multi-proxy stored keys: CC_PROXY_STORED_KEYS (read once at start) says how this proxy uses console-stored keys.
# auto (default): a stored key only fills a gap (no environment/config key for that provider); on: stored beats env;
# off: stored keys are never read (no database lookup for keys at all). The rule is the Rust core's.
STORED_KEYS_ENV = "CC_PROXY_STORED_KEYS"


def _stored_keys_mode(env):
    """The mode `env` names (`_core.provider_key_parse_mode`); an invalid non-empty value logs one fixed line (never
    the value) and is `auto`."""
    from context_compiler import _core as core  # the module-level import comes later in this file
    raw = (env.get(STORED_KEYS_ENV) or "").strip()
    parse = getattr(core, "provider_key_parse_mode", None)
    if parse is None:  # a stale native core: stored keys are off anyway (_resolve_provider_key)
        _log_stale_core()
        return "auto"
    mode = parse(raw)
    if raw and raw.lower() != mode:
        logger.warning("CC_PROXY_STORED_KEYS is not auto, on or off; using auto.")
    return mode


_STALE_CORE_LOGGED = []  # [True] once the stale-core line was logged


def _log_stale_core():
    if not _STALE_CORE_LOGGED:
        _STALE_CORE_LOGGED.append(True)
        logger.warning("the native core is older than this proxy; stored provider keys are off until it is rebuilt")


STORED_KEYS_MODE = _stored_keys_mode(os.environ)


def _stored_key_pool():
    """The metrics database pool the proxy already holds, or None (CC_PROXY_NO_DB, no DSN)."""
    return getattr(pg_sink, "_pool", None) if pg_sink is not None else None


def _encryption_key_ok(env=None):
    v = ((os.environ if env is None else env).get("CC_ENCRYPTION_KEY") or "").strip()
    return len(v) == 64 and all(c in "0123456789abcdefABCDEF" for c in v)


def _stored_key(family):
    """The opened stored key for `family` or None, cached for STORED_KEY_TTL seconds (failures cached too, so a
    database that is down costs one short wait per family per TTL, not one per request). Never raises."""
    now = time.monotonic()
    with _STORED_KEY_LOCK:
        hit = _STORED_KEY_CACHE.get(family)
        if hit is not None and hit[0] > now:
            return hit[1]
        if family in _STORED_KEY_REFRESHING:  # another request is reading: use the stale value, never wait
            return hit[1] if hit is not None else None
        _STORED_KEY_REFRESHING.add(family)
    try:
        return _refresh_stored_key(family)
    finally:
        with _STORED_KEY_LOCK:
            _STORED_KEY_REFRESHING.discard(family)


def _refresh_stored_key(family):
    value = None
    try:
        pool = _stored_key_pool()
        if pool is not None and _encryption_key_ok():
            with pool.connection(timeout=STORED_KEY_CHECKOUT_TIMEOUT) as conn:
                value = _stored_provider_keys.stored_key(conn, family) or None
    except Exception as e:  # noqa: BLE001 - pool checkout failed: no stored key
        _stored_provider_keys._log_once(type(e).__name__)
        value = None
    with _STORED_KEY_LOCK:
        _STORED_KEY_CACHE[family] = (time.monotonic() + STORED_KEY_TTL, value)
    return value


def _resolve_provider_key(family, static_key, row_credential):
    """The provider key to send for `family` under STORED_KEYS_MODE: the row's own credential first, then the
    environment/config key (`static_key`) and the console-stored key in the mode's order, by
    `_core.provider_key_pick_source_mode`. The stored key is read only when it could win (never in mode off, never
    with a row credential, in mode auto only without an env key). Never raises: on any failure the environment
    behaviour is kept."""
    static_key = static_key or ""
    try:
        pick = getattr(_core, "provider_key_pick_source_mode", None)
        if pick is None:  # a stale native core: keep the environment behaviour (no lookup), say so once
            _log_stale_core()
            return static_key
        mode = STORED_KEYS_MODE
        could_use = not row_credential and (mode == "on" or (mode == "auto" and not static_key))
        stored = _stored_key(family) if could_use else None
        src = pick(mode, bool(row_credential), stored is not None, bool(static_key))
    except Exception as e:  # noqa: BLE001
        _stored_provider_keys._log_once(type(e).__name__)
        return static_key
    if src == "stored":
        return stored or static_key
    if src in ("row", "env"):
        return static_key
    return ""


def _row_provider_key(up):
    """A routed table row's key: an account backend (S8) never gets one, stored or not."""
    if getattr(up, "account_backend", False):
        return ""
    return _resolve_provider_key(up.wire, up.key or "", bool(getattr(up, "own_credential", False)))


def _stored_row_exists(family):
    """Whether a stored row exists for `family`, readable or not. Never raises."""
    try:
        pool = _stored_key_pool()
        if pool is None:
            return False
        with pool.connection(timeout=STORED_KEY_CHECKOUT_TIMEOUT) as conn:
            return _stored_provider_keys.row_exists(conn, family)
    except Exception:  # noqa: BLE001
        return False


def _stored_keys_status():
    """/__cc_status stored_keys: this proxy's mode, can it read console-stored keys, and which families have one.
    Never a key. Mode off reads nothing (families all "unset": not looked at)."""
    mode = STORED_KEYS_MODE
    families = {f: "unset" for f in _STORED_KEY_FAMILIES}
    own = _own_keys()
    if mode == "off":
        return {"mode": mode, "readable": False,
                "reason": "This proxy is set not to use keys stored in the console (CC_PROXY_STORED_KEYS=off).",
                "families": families, "own_keys": own}
    if _stored_key_pool() is None:
        return {"mode": mode, "readable": False,
                "reason": "This proxy has no database, so it cannot read keys stored in the console.",
                "families": families, "own_keys": own}
    if not _encryption_key_ok():
        return {"mode": mode, "readable": False,
                "reason": "CC_ENCRYPTION_KEY (64 hex characters) is not set in the proxy's "
                          "environment, so it cannot open keys stored in the console.",
                "families": families, "own_keys": own}
    for f in _STORED_KEY_FAMILIES:
        if _stored_key(f) is not None:
            families[f] = "set"
        elif _stored_row_exists(f):
            families[f] = "unreadable"  # saved, but this proxy cannot open it (another unlock key, or a damaged value)
    return {"mode": mode, "readable": True, "reason": None, "families": families, "own_keys": own}


def _own_keys():
    """Per family, whether this proxy has its own key from its environment or cc.config.json (booleans only, never
    the key): the dashboard needs it to say which key the proxy actually uses in mode auto."""
    out = {f: bool((PROVIDER_KEYS.get(f) or "").strip()) for f in _STORED_KEY_FAMILIES}
    out["anthropic"] = out["anthropic"] or bool((API_KEY or "").strip())
    return out


_PUBLISHED_STORED_KEYS = []  # [(expires_at monotonic, state)]: the replica row's copy, refreshed every STORED_KEY_TTL


def _published_stored_keys():
    """The stored-key state the replica-state row carries: `_stored_keys_status()`, recomputed at most once per
    STORED_KEY_TTL (the tick runs every 0.9 s). Raises on a failure: the participant publishes None then."""
    now = time.monotonic()
    if _PUBLISHED_STORED_KEYS and _PUBLISHED_STORED_KEYS[0][0] > now:
        return _PUBLISHED_STORED_KEYS[0][1]
    st = _stored_keys_status()
    _PUBLISHED_STORED_KEYS[:] = [(now + STORED_KEY_TTL, st)]
    return st


def _wire_stored_keys(state):
    """The replica state participant publishes this proxy's stored-key state each tick."""
    state.stored_keys = _published_stored_keys
_OPENAI_PATH = re.compile(r"/v1/(chat/completions|responses|completions|embeddings|moderations|images|audio)(/|$)")
# cc_llm_usage inserts that failed (the request still completed; its usage_record trace step says "applied" but no usage
# row exists, so its spend is missing). Counted for /__cc_status.usage_insert_failures; the last error is a type name only.
_USAGE_FAIL = {"count": 0, "last_type": "", "last_at": 0.0}
_USAGE_FAIL_LOCK = threading.Lock()


def _note_usage_insert_failure(exc, request_id=None):
    """Count (and log, with the request id) one failed cc_llm_usage insert. Never raises."""
    try:
        with _USAGE_FAIL_LOCK:
            _USAGE_FAIL["count"] += 1
            _USAGE_FAIL["last_type"] = type(exc).__name__
            _USAGE_FAIL["last_at"] = time.time()
        logger.warning(f"LLM usage NOT recorded (non-fatal) request={request_id}: {type(exc).__name__}")
    except Exception:
        pass


def _usage_insert_status():
    with _USAGE_FAIL_LOCK:
        return dict(_USAGE_FAIL)


# Outcomes the proxy decides itself (the resolver counts its own), for /__cc_status.attribution.
_ATTR_OUTCOMES = {}
# A workspace token's shape (id part), in any header, scheme or case: never forwarded.
_TOKEN_SHAPED = re.compile(r"ccwt_[0-9a-f]{16}_", re.IGNORECASE)
_ATTR_LOCK = threading.Lock()
# The identity of the request this handler thread is serving (ids only), for rule and moderation records.
_REQUEST_IDENTITY = threading.local()

# Connect page (OC3): the most recent requests this replica served, content-free (time, route shape, status, client name,
# model name, workspace, public token id), bounded, reported in /__cc_status `recent_clients`.
from context_compiler import connect as _cc_connect
SEEN = _cc_connect.SeenRing()


def _note_seen(handler, ident):
    """One ring entry for the request `handler` just served. Never raises; nothing here is content."""
    try:
        path = urllib.parse.urlsplit(handler.path).path
        if path.startswith(("/__cc_", "/v1/debug/")):
            return
        ws = (ident.get("workspace") or "") if isinstance(ident, dict) and not ident.get("unattributed") else (
            "" if INSTALL_MODE == "shared" else "ws_default")
        SEEN.note(path=handler.path, status=getattr(handler, "_seen_status", 0),
                  user_agent=handler.headers.get("User-Agent", ""), model=getattr(handler, "_seen_model", ""),
                  workspace=ws, token_id=(ident.get("credential_id") or "") if isinstance(ident, dict) else "")
    except Exception:
        pass


def _set_request_identity(ident):
    """This handler thread's identity (None clears it), and the workspace its queued telemetry and live events belong
    to (C3 R3 SO24: per-workspace sub-queues; an unattributed request's rows are the "" queue, as in local mode)."""
    _REQUEST_IDENTITY.value = ident
    _metrics_ws.set_current_workspace(None if not ident or ident.get("unattributed") else ident.get("workspace"))


#: Gemini API and Vertex AI routes (P1): `/v1beta/models/m:generateContent`, `/v1/projects/p/locations/l/publishers/google/
#: models/m:streamGenerateContent`, an upload, a cache, a tuned model.
_GEMINI_PATH = re.compile(r"^/(upload/)?v1(beta1?|alpha)/|/publishers/[^/]+/models/|:(\w*[gG]enerateContent|\w*[eE]mbed\w*|"
                          r"countTokens|computeTokens|predict\w*|rawPredict|streamRawPredict)$")


def _is_gemini_route(path):
    return bool(_GEMINI_PATH.search((path or "").split("?", 1)[0].rstrip("/")))


def _path_family(path):
    """`openai`, `anthropic` or `gemini`: which client error shape and provider key a path takes."""
    p = (path or "").split("?", 1)[0].rstrip("/")
    if _is_gemini_route(p):
        return "gemini"
    if _OPENAI_PATH.search(p):
        return "openai"
    if "/v1/messages" in p or p.endswith("/v1/complete"):
        return "anthropic"
    return "openai" if _upstream_provider(UPSTREAM) == "openai" else "anthropic"


#: Slice 2 refusals and their Anthropic error type by HTTP status (slice 2 spec 6.3); every other code (slice 1's)
#: keeps authentication_error.
_TOOL_REFUSALS = ("tool_not_permitted", "invalid_tools", "tool_filtering_unsupported_path", "tool_policy_unavailable",
                  "tool_gate_error", "client_tools_denied")
_TOOL_ERROR_TYPES = {403: "permission_error", 400: "invalid_request_error"}


def _refusal_body(family, reason, status=None, message=None):
    """The refusal in the shape the client expects (spec 6.1). `reason` is a fixed code, never a credential;
    `message` (budgets: built in Rust from ids and numbers) replaces the default text."""
    message = message or f"AgentQila: {reason}"
    if family == "gemini":  # Gemini's own error shape (what google-genai and @google/genai read)
        code = status or 400
        kind = {400: "INVALID_ARGUMENT", 401: "UNAUTHENTICATED", 403: "PERMISSION_DENIED", 404: "NOT_FOUND",
                429: "RESOURCE_EXHAUSTED", 500: "INTERNAL"}.get(code, "UNAVAILABLE")
        return {"error": {"code": code, "message": message, "status": kind,
                          "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason,
                                       "domain": "contextcompiler"}]}}
    if family == "openai":
        kind = ("server_error" if reason in ("budget_unavailable", "workspace_quota_unavailable",
                                             "replica_misconfigured", "replica_not_ready")
                else "rate_limit_error" if reason == "workspace_quota" else "invalid_request_error")
        return {"error": {"message": message, "type": kind, "code": reason}}
    if reason in ("budget_exhausted", "department_budget_exceeded", "budget_unavailable"):  # slice 4 spec 6.3
        kind = "api_error" if reason == "budget_unavailable" else "invalid_request_error"
        return {"type": "error", "error": {"type": kind, "message": message}}
    if reason == "stale_truncate_risk":  # CC_STALE_TRUNCATE_ON_RISK=block: a fixed message, no content, stable code
        return {"type": "error", "error": {"type": "invalid_request_error", "code": reason, "message": message}}
    if reason in ("project_not_permitted", "project_archived"):  # C3 v3: the same body for every refused project
        return {"type": "error", "error": {"type": "permission_error", "message": message}}
    if reason in ("invalid_conversation", "unsupported_provider", "provider_disabled", "provider_excluded",
                  "capability_excluded", "unsupported_transport", "upstreams_file_invalid",
                  "credential_provider_mismatch"):
        return {"type": "error", "error": {"type": "invalid_request_error", "message": message}}
    if reason == "workspace_quota":  # C3 R3 SO9: 429 with Retry-After; the SDKs retry rate limits on their own
        return {"type": "error", "error": {"type": "rate_limit_error", "message": message}}
    if reason in ("workspace_quota_unavailable", "replica_misconfigured", "replica_not_ready"):
        return {"type": "error", "error": {"type": "api_error", "message": message}}
    kind = _TOOL_ERROR_TYPES.get(status, "authentication_error") if reason in _TOOL_REFUSALS else "authentication_error"
    if reason == "tool_gate_error":
        kind = "api_error"
    return {"type": "error", "error": {"type": kind, "message": message}}


#: One plain sentence per refusal code: what happened and what to do. A code without one (a refusal the core decided,
#: a budget) keeps the message its caller gave; failing that, the sentence for its status class below.
_REFUSAL_TEXT = {
    "credential_required": "This request has no AgentQila credential; send your workspace token as the API key.",
    "invalid_credential": "The credential on this request is not valid; check the token and send a current one.",
    "client_provider_key": "This request carries a provider key where an AgentQila token is required; send your workspace token instead.",
    "forwarded_identity_not_permitted": "This credential may not act for another identity; send the request with its own token.",
    "gateway_identity_required": "This gateway call needs an identified caller; send your workspace token.",
    "gateway_not_configured": "No outbound gateway is configured for this request; ask an admin to set one up, then retry.",
    "attribution_unavailable": "The proxy could not look up who is calling right now; retry in a moment.",
    "application_unavailable": "The proxy could not look up this application right now; retry in a moment.",
    "provider_key_missing": "No provider key is set for this workspace; ask an admin to add one, then retry.",
    "invalid_conversation": "The conversation or run id on this request cannot be used; start a new session.",
    "project_not_permitted": "This token may not use that project; use a project you have access to.",
    "project_archived": "That project is archived; use an active project.",
    "run_in_another_workspace": "This run belongs to another workspace; start a new session in your own.",
    "workspace_not_permitted": "This token may not use that workspace; use a token for your own workspace.",
    "workspace_archived": "This workspace is archived; ask an admin to restore it.",
    "token_expired": "This token has expired; create a new one and retry.",
    "token_revoked": "This token was revoked; create a new one and retry.",
    "principal_disabled": "This user is disabled; ask an admin to enable it.",
    "workspace_quota": "This workspace has used its request quota; wait for the Retry-After time and retry.",
    "workspace_quota_unavailable": "The proxy could not check the workspace quota right now; retry in a moment.",
    "budget_exhausted": "A spend budget has been used up; raise the budget or wait for it to reset.",
    "department_budget_exceeded": "The department's spend budget has been used up; raise it or wait for it to reset.",
    "budget_unavailable": "The proxy could not check the spend budget right now; retry in a moment.",
    "secret_guard_unavailable": "The proxy could not scan this exchange for secrets and so did not send it; retry in a moment.",
    "stream_guard_unavailable": "The proxy could not guard this stream and so did not start it; retry in a moment.",
    "tool_not_permitted": "A tool in this request is not permitted for this workspace; remove it or ask an admin to allow it.",
    "invalid_tools": "The tool fields of this request could not be checked; send plain JSON with valid tools.",
    "tool_filtering_unsupported_path": "Tools cannot be filtered on this path, so it is refused; use /v1/messages or /v1/chat/completions.",
    "tool_policy_unavailable": "The tool policy could not be read right now; retry in a moment.",
    "tool_gate_error": "The proxy could not check the tools in the reply and did not forward it; retry the request.",
    "client_tools_denied": "This workspace does not allow client-supplied tools; remove them from the request.",
    "responses_path_unsupported": "This /v1/responses path is not supported by the proxy; use POST /v1/responses.",
    "responses_resume_unsupported": "Resuming a stored response is not supported through the proxy; send the full request again.",
    "responses_policy_unavailable": "The proxy could not check the response policy right now; retry in a moment.",
    "invalid_body": "The request body is not valid for this route; send a JSON body in the shape the API expects.",
    "stale_truncate_risk": "This request would drop cached context and cost more; send it again with the cache-miss confirmation or shorten the session.",
    "unsupported_transport": "Protocol upgrades such as WebSocket are not supported; use plain HTTP with server-sent events.",
    "unsupported_provider": "The proxy does not support this provider; point CC_UPSTREAM at a supported one.",
    "replica_not_ready": "This proxy replica is still starting; retry in a moment.",
    "replica_misconfigured": "This proxy replica's keys differ from the other replicas'; ask an admin to fix the shared keys.",
    "metrics_unauthorized": "The metrics route needs its bearer token; send it in the Authorization header.",
    "metrics_loopback_only": "The metrics route is open only to the local machine; query it from there or set its token.",
}
_REFUSAL_BY_STATUS = {400: "The request could not be accepted; check it and retry.",
                      401: "This request is not authenticated; send a valid credential.",
                      403: "This request is not permitted; ask an admin for access.",
                      409: "This request needs confirmation before it is sent; confirm it or change it.",
                      422: "This request was refused before it was sent; change it and retry.",
                      429: "Too many requests; wait for the Retry-After time and retry.",
                      503: "The proxy cannot take this request right now; retry in a moment."}
_OVERLOADED = frozenset({"replica_not_ready", "proxy_busy"})

import email.errors
# Defects the email parser reports for a multipart Content-Type when it is given the headers alone (Python 3.12 does; there is
# no body part to find). They say nothing about a header line, so they are not "malformed headers".
_BODY_PART_DEFECTS = (email.errors.StartBoundaryNotFoundDefect, email.errors.MultipartInvariantViolationDefect,
                      email.errors.NoBoundaryInMultipartDefect, email.errors.CloseBoundaryNotFoundDefect)


def _refusal_type(family, status, reason):
    """The error type for a status: authentication_error only for 401, permission_error for 403, rate_limit_error for
    429, invalid_request_error for any other client fault, api_error (overloaded_error while the proxy is busy or
    starting) for a 5xx; the OpenAI shape says server_error for a 5xx."""
    status = status or 400
    if status == 401:
        return "authentication_error"
    if status == 403:
        return "permission_error"
    if status == 429:
        return "rate_limit_error"
    if status >= 500:
        return "server_error" if family == "openai" else "overloaded_error" if reason in _OVERLOADED else "api_error"
    return "invalid_request_error"


def _refusal_payload(family, reason, status, message=None, request_id=None):
    """The body of every refusal the proxy itself writes: `{"error": {type, code, message, request_id}}` (the Anthropic
    shape keeps its top-level `type: error`; Gemini keeps its own fields and gains `request_id`). `code` is the
    stable `reason`; the type follows the status, never the old default."""
    if not message or message == f"AgentQila: {reason}":
        message = _REFUSAL_TEXT.get(reason) or _REFUSAL_BY_STATUS.get(status or 400) or _REFUSAL_BY_STATUS[400]
    body = _refusal_body(family, reason, status, message)
    err = body["error"]
    if family == "gemini":
        err["request_id"] = request_id
        return body
    body["error"] = {"type": _refusal_type(family, status, reason), "code": reason, "message": err.get("message"),
                     "request_id": request_id}
    return body


def _count_outcome(outcome):
    with _ATTR_LOCK:
        _ATTR_OUTCOMES[outcome] = _ATTR_OUTCOMES.get(outcome, 0) + 1


def _identity_ids():
    """{workspace_id, principal_id, chain} of this thread's request (ids only), {} without one."""
    ident = getattr(_REQUEST_IDENTITY, "value", None)
    if not ident:
        return {}
    return {"workspace_id": ident.get("workspace"), "principal_id": ident.get("principal"),
            "chain": list(ident.get("chain") or ())}


# ── Tool filtering helpers (slice 2 spec 5.4, 6). The gate decides; these only move fields, bytes and records. ──
#: The request fields the gate filters (it ignores the ones a shape does not have). Anthropic's MCP connector field
#: `mcp_servers` is one of them: a server attached there exposes tools too.
_TOOL_FIELDS = ("tools", "tool_choice", "functions", "function_call", "mcp_servers")
_BATCH_PATH = re.compile(r"(^|/)v1/(messages/)?batches(/|$)")
#: Bytes that may spell a tool field in a body the proxy cannot parse (a `\u` escape can spell any key).
_TOOL_MARKERS = (b"tool", b"function", b"mcp", b"\\u")
#: A short JSON string spelled with at least one `\u` escape: it may be a tool field's name in disguise.
_ESCAPED_KEY = re.compile(rb'"(?:[A-Za-z_]|\\u[0-9A-Fa-f]{4}){1,40}"')
#: Streamed text deltas never reach the gate (spec 6.5: nothing is held back for it).
_TEXT_DELTAS = ("text_delta", "thinking_delta", "signature_delta", "citations_delta")
_RESPONSES_CALL_DELTAS = ("response.function_call_arguments.delta", "response.custom_tool_call_input.delta",
                          "response.mcp_call_arguments.delta")


def _encoded(value):
    """True for a Content-Encoding other than identity: a body the proxy cannot read as JSON (gzip, br, ...)."""
    return bool(value) and any(e.strip().lower() not in ("", "identity") for e in str(value).split(","))


#: Hop-by-hop headers (RFC 9110 7.6.1) and the proxy-only ones: never forwarded upstream, nor any header the client's
#: Connection header names (plan 2026-11-08 S2).
_HOP_BY_HOP = frozenset({"connection", "keep-alive", "proxy-authorization", "proxy-authenticate", "proxy-connection",
                         "te", "trailer", "trailers", "transfer-encoding", "upgrade"})


#: Headers a Connection token can never remove: provider credentials and the request's content framing.
_NEVER_HOP = frozenset({"authorization", "x-api-key", "api-key", "x-goog-api-key", "chatgpt-account-id",
                        "openai-organization", "openai-project", "content-type", "content-length", "host"})


def _hop_names(items):
    """The lower-case header names that must not be forwarded: the fixed hop-by-hop set (plus HTTP2-Settings, which
    only travels with an h2c upgrade) and the Connection tokens, never a credential or content header."""
    names = set(_HOP_BY_HOP) | {"http2-settings"}
    for k, v in items:
        if k.lower() == "connection" and isinstance(v, str):
            names.update(t.strip().lower() for t in v.split(",") if t.strip())
    return names - _NEVER_HOP


#: An AgentQila request option in any spelling: `x-aq-`, `x_aq_`, mixed separators (names compared stripped, lower-case).
_AQ_HEADER = re.compile(r"x[-_]aq[-_]")


def _forwardable(items):
    """The client's header pairs that may go on to an upstream at all: never Host, the C3 scope headers
    (X-CC-Project/Conversation) or any `X-AQ-*` request option (X-AQ-Prompt, X-AQ-Prompt-Vars: read by the proxy, may
    hold user data). Every forwarding header builder starts from this (tests/test_prompt_gateway.py checks it)."""
    out = []
    for k, v in items:
        name = str(k).strip().lower()
        if name == "host" or name in _identity.SCOPE_HEADERS or _AQ_HEADER.match(name):
            continue
        out.append((k, v))
    return out


def _upstream_headers(items, body_len, host=None):
    """Request headers for the upstream: the client's minus host, length, transfer coding (the proxy sends the
    body it read with a Content-Length) and the hop-by-hop headers, and with `Accept-Encoding: identity` in place of
    the client's, matched in any case, so the reply comes back readable (a gated reply must be; spec 6.5). `host`:
    the routed upstream's Host (default the single CC_UPSTREAM's)."""
    items = list(items)
    hop = _hop_names(items)
    out, ae = {}, None
    for k, v in _forwardable(items):  # never the scope headers or X-AQ-* (read here, never forwarded)
        low = k.lower()
        if low in hop and low not in ("host", "content-length"):
            continue
        if low == "cookie":  # the dashboard's own session cookies are for the dashboard: never sent on to a provider
            kept = "; ".join(c.strip() for c in v.split(";") if c.strip() and c.split("=", 1)[0].strip() not in ("cc_api", "cc_session"))
            if kept:
                out[k] = kept
            continue
        if low == "accept-encoding":
            if ae is None:  # in the client's place and spelling, as before; any other spelling dropped
                ae = k
                out[k] = "identity"
        elif low not in ("host", "content-length", "transfer-encoding"):
            out[k] = v
    out["Content-Length"] = str(body_len)
    out["Host"] = host or ANTHROPIC_API
    out[ae or "Accept-Encoding"] = "identity"
    return out


_BodyError = _ingress.BodyError  # status 400/411, or 413 `body_too_large` / 408 `body_timeout` (D9 code)
INGRESS_LIMITS = _ingress.Limits.from_env()  # hardening D4: CC_PROXY_MAX_BODY / _BODY_READ_TIMEOUT / _MAX_INFLIGHT
ADMISSION = _ingress.Admission(INGRESS_LIMITS.max_inflight)  # proxied POSTs in flight (H3); status routes not counted

# Operations audit finding 8: GET /__cc_metrics. The counters live in this process (Python), so they are kept and
# rendered by context_compiler.proxy_metrics; gauges read the books below at scrape time. No content, bounded labels.
from context_compiler import proxy_metrics as _proxy_metrics
from context_compiler import proxy_drain as _proxy_drain
METRICS = _proxy_metrics.ProxyMetrics()
METRICS_TOKEN, _METRICS_TOKEN_PROBLEM = _proxy_metrics.token_from_env(os.environ)
if _METRICS_TOKEN_PROBLEM:
    logger.warning("CC_PROXY_METRICS_TOKEN is shorter than %d characters: ignored, /__cc_metrics stays loopback-only",
                   _proxy_metrics.TOKEN_MIN)
_METRIC_CTX = threading.local()  # the route family of the request this thread serves (labels the upstream series)
STREAMS = _proxy_drain.StreamBook()  # the SSE streams being relayed, told when the proxy stops


def _metrics_family(path):
    """The bounded `family` label of a request path: the provider route family, the gateways or the proxy's own."""
    p = (path or "").split("?", 1)[0]
    if p.startswith(("/__cc_", "/v1/debug/", "/.well-known/")):
        return "internal"
    if _is_mcp_route(path):
        return "mcp"
    if _is_a2a_route(path):
        return "a2a"
    return _path_family(path)


def _telemetry_queue(attr):
    tw = trace_writer
    if tw is None:
        return None
    if attr == "depth":
        q = getattr(tw, "_q", None)
        return q.qsize() if q is not None else None
    return getattr(tw, "dropped", None)


def _register_metric_samples(m):
    """The values read at scrape time from the proxy's own books (a fresh ProxyMetrics in a test gets them too)."""
    m.add_sample("cc_proxy_inflight_requests", "gauge", "Requests being served now.", lambda: INFLIGHT.count)
    m.add_sample("cc_proxy_admission_inflight", "gauge", "Proxied requests admitted now (limit CC_PROXY_MAX_INFLIGHT).",
                       lambda: ADMISSION.inflight_now)
    m.add_sample("cc_proxy_admission_limit", "gauge", "The admission limit (CC_PROXY_MAX_INFLIGHT).",
                       lambda: ADMISSION.max_inflight)
    m.add_sample("cc_proxy_admission_rejected_total", "counter",
                       "Requests refused 503 proxy_busy because the admission limit was reached.",
                       lambda: ADMISSION.rejected_busy)
    m.add_sample("cc_proxy_open_streams", "gauge", "Streamed replies being relayed now.", lambda: STREAMS.count)
    m.add_sample("cc_proxy_telemetry_queue_depth", "gauge", "Traces waiting in the telemetry writer's queue.",
                       lambda: _telemetry_queue("depth"))
    m.add_sample("cc_proxy_telemetry_dropped_total", "counter",
                       "Traces dropped because the telemetry writer's queue was full.", lambda: _telemetry_queue("dropped"))
    m.add_sample("cc_proxy_origin_refused_total", "counter", "Requests refused by the Host / Origin guard, by code.",
                       lambda: {(("code", c),): n for c, n in ORIGIN_GUARD.status()["refused"].items()})


_register_metric_samples(METRICS)


_NO_SOCK_LOGGED = False


def _recording_health_status():
    """/__cc_status.recording (hardening Task 12): the outbox backlog and age, quarantined mandatory records, and the
    optional records dropped (trace queue and telemetry queue overflow). Counts and type names only."""
    out = {"outbox": OUTBOX is not None, "outbox_backlog": 0, "backlog_age_s": 0, "mandatory_quarantined": 0,
           "outbox_locked_by_other": OUTBOX_LOCKED}
    if OUTBOX is not None:
        try:
            out.update(OUTBOX.status())
        except Exception as e:
            out["error"] = type(e).__name__
    elif OUTBOX_ERROR:
        out["error"] = OUTBOX_ERROR
    dropped = 0
    for src in (trace_writer, pg_sink):
        try:
            dropped += int(getattr(src, "optional_dropped", None) if src is trace_writer
                           else getattr(src, "dropped", 0) or 0) if src is not None else 0
        except Exception:
            pass
    out["optional_dropped"] = dropped
    try:  # valid | valid_dedup_off | building | building_elsewhere | invalid | owner_denied | missing | error
        out["idem_index"] = pg_sink.idem_status() if pg_sink is not None else None
    except Exception:
        out["idem_index"] = None
    out["schema"] = getattr(pg_sink, "schema_state", None)  # applied | lock_timeout (started on the columns it had)
    try:  # the shared pool's own counters (numbers only): is it recovering after an outage?
        stats = pg_sink._pool.get_stats() if pg_sink is not None else {}
        out["pool"] = {k: int(v) for k, v in stats.items() if k in (
            "pool_min", "pool_max", "pool_size", "pool_available", "requests_waiting", "requests_num",
            "requests_queued", "requests_errors", "connections_num", "connections_errors", "connections_lost",
            "returns_bad")}
    except Exception:
        out["pool"] = None
    return out


def _public_errors_status():
    """/__cc_status.public_errors (hardening Task 9): the D9 codes and whether the Rust map is bound."""
    return {"codes": sorted(_ingress._FALLBACK_ERRORS),
            "binding": getattr(_core, "public_error", None) is not None}


def _completion_status():
    """/__cc_status.completion (hardening Task 8): whether this core decides stream completion (D14)."""
    return {"tracker": getattr(_core, "CompletionTracker", None) is not None}


def _timeouts_status():
    """/__cc_status.timeouts (hardening Task 3; Task 5 adds the upstream timeouts)."""
    return {**_ingress.status(INGRESS_LIMITS, ADMISSION), **UPSTREAM_TIMEOUTS.status()}


def _read_body(headers, rfile, limit=None, timeout=None, sock=None):
    """A request body (context_compiler.ingress.read_body): by Content-Length or chunked; 411 / 400 for another
    coding or a malformed body; 413 above the stricter of `limit` (a route's own cap) and CC_PROXY_MAX_BODY, refused
    before it is read; 408 when the whole body has not arrived within `timeout` (default CC_PROXY_BODY_READ_TIMEOUT)
    seconds. `sock` is the handler's connection (the read timeout is set on it, then restored); without one the cap
    still applies but no deadline (logged once)."""
    global _NO_SOCK_LOGGED
    if sock is None and not _NO_SOCK_LOGGED:
        _NO_SOCK_LOGGED = True
        logger.warning("request body read without a socket: no body-read deadline applies")
    body = _ingress.read_body(headers, rfile, _ingress.effective_limit(limit, INGRESS_LIMITS.max_body),
                              INGRESS_LIMITS.body_read_timeout if timeout is None else timeout, sock)
    try:
        headers._cc_body_read = True  # read to its end (a chunked body's terminator included): the connection may be reused
    except AttributeError:
        pass
    return body


def _normalised_path(path):
    """The path an upstream may route `path` to: escapes decoded, `;` parameters, empty and dot segments removed,
    lower case (query and fragment dropped)."""
    p = (path or "").split("?", 1)[0].split("#", 1)[0]
    for _ in range(4):
        q = urllib.parse.unquote(p)
        if q == p:
            break
        p = q
    segs = []
    for seg in p.split("/"):
        seg = seg.split(";", 1)[0].strip().lower()
        if seg in ("", "."):
            continue
        if seg == "..":
            if segs:
                segs.pop()
            continue
        segs.append(seg)
    return "/" + "/".join(segs)


def _disguised_path(path):
    """True when `path` is not spelled as the filtered or batch path it may reach after an upstream normalises it."""
    raw = (path or "").split("?", 1)[0].split("#", 1)[0].rstrip("/") or "/"
    norm = _normalised_path(path)
    if raw == norm:
        return False
    return _tool_access.shape_for(norm) is not None or bool(_BATCH_PATH.search(norm))


def _sse_data(raw):
    """An SSE event's data as a client reads it: every `data` line, joined by a newline (None: no data line). Lines
    are split on CR, LF or CRLF; a byte order mark at a line's start is ignored."""
    data = None
    for line in raw.splitlines():
        if line.startswith(b"\xef\xbb\xbf"):
            line = line[3:]
        if line.startswith(b"data:"):
            v = line[5:]
            data = v if data is None else data + b"\n" + v
    return None if data is None else data.strip()


def _tool_fields(data):
    """The request's tool fields (top level of the parsed body), {} when there are none."""
    fields = {k: data[k] for k in _TOOL_FIELDS if k in data} if isinstance(data, dict) else {}
    if isinstance(data, dict) and isinstance(data.get("input"), list) and any(
            isinstance(item, dict) and item.get("type") == "additional_tools" for item in data["input"]):
        fields["input"] = data["input"]
    return fields


def _duplicate_tool_field(body):
    """True when the body's top-level object names a tool field more than once, in any spelling. Python keeps the
    last value; a provider whose parser keeps the first would see a list the gate never saw, so such a body is
    refused. Parsed again only when the bytes allow a second spelling (a literal name twice, or a `\\u` escape)."""
    try:  # UTF-16 or UTF-32 JSON (a NUL byte, never in UTF-8 JSON): the byte counts below cannot see a name
        utf8 = b"\x00" not in body and body.decode("utf-8") is not None
    except UnicodeDecodeError:
        utf8 = False
    literal = not utf8 or any(body.count(b'"' + f.encode() + b'"') > 1 for f in _TOOL_FIELDS)
    if not literal:
        escaped = False
        if b"\\u" in body:
            for m in _ESCAPED_KEY.finditer(body):
                if b"\\u" in m.group(0):
                    try:
                        escaped = json.loads(m.group(0)) in _TOOL_FIELDS
                    except ValueError:
                        escaped = False
                    if escaped:
                        break
        if not escaped:
            return False
    last = [None]

    def hook(pairs):
        last[0] = pairs  # the top-level object is the last one to close
        return dict(pairs)
    try:
        json.loads(body, object_pairs_hook=hook)
    except Exception:
        return True
    keys = [k for k, _ in (last[0] or ())]
    return any(keys.count(f) > 1 for f in _TOOL_FIELDS)


def _declared_tool_names(fields):
    """Names of the declared tool entries (for the per-minute counts only; nameless built-ins are not counted)."""
    names = []
    for item in fields.get("input", []) if isinstance(fields.get("input"), list) else ():
        if isinstance(item, dict) and item.get("type") == "additional_tools":
            names.extend(_declared_tool_names({"tools": item.get("tools")}))
    for k in ("tools", "functions"):
        entries = fields.get(k)
        for e in entries if isinstance(entries, list) else ():
            if not isinstance(e, dict):
                continue
            n = e.get("name")
            if not isinstance(n, str) and isinstance(e.get("function"), dict):
                n = e["function"].get("name")
            if isinstance(n, str) and n:
                names.append(n)
    return names


def _stop_of(obj):
    """The stop reason(s) an Anthropic message / event or an OpenAI reply / chunk carries, for the trace only."""
    if not isinstance(obj, dict):
        return None
    if isinstance(obj.get("choices"), list):
        return tuple(c.get("finish_reason") for c in obj["choices"] if isinstance(c, dict))
    for o in (obj, obj.get("delta"), obj.get("message")):
        if isinstance(o, dict) and "stop_reason" in o:
            return o.get("stop_reason")
    return None


def _withheld_detail(withheld, with_asset=False):
    out = []
    for w in withheld or ():
        if isinstance(w, dict):
            d = {"tool": w.get("key", w.get("tool")) or "-", "reason": w.get("reason") or "-"}
            if with_asset:
                d["asset_id"] = w.get("asset_id")
            out.append(d)
    return out


def _tool_records(trace, gate, phase, withheld, outcome):
    """Decision rows (trace.tool_access, stored by the trace writer) and per-minute counts. Never raises."""
    ta = TOOL_ACCESS
    if ta is None or gate is None or not withheld:
        return
    try:
        rows = gate.rows(phase, withheld, outcome)
        ta.record(trace, rows)
        if outcome != "would_deny":  # a governance observe row is a decision row only, never a minute count
            ta.count(gate.workspace, [(r["tool"], outcome) for r in rows])
    except Exception as e:
        logger.warning("tool access records failed: %s", type(e).__name__)


def _tool_withhold_step(trace, gate, withheld, stop_changed, errors=0):
    """The reply side's record: one `reply` row per withheld call and the tool_withhold trace step."""
    withheld = list(withheld or ())
    if errors:
        withheld.append({"key": "-", "reason": "gate_error"})
    _tool_records(trace, gate, "reply", withheld, "withheld")
    if trace is None:
        return
    detail = {"withheld": _withheld_detail(withheld), "stop_reason_changed": bool(stop_changed)}
    if errors:
        trace.step("tool_withhold", "error", f"tool gate failed closed ({errors})", detail=detail)
    elif withheld:
        trace.step("tool_withhold", "applied", f"{len(withheld)} call(s) to withheld tools replaced", detail=detail)
    else:
        trace.step("tool_withhold", "passed", "no call to a withheld tool", detail=detail)


def _tool_access_status():
    if TOOL_ACCESS is None:
        return {"enabled": False}
    try:
        return TOOL_ACCESS.status()
    except Exception as e:
        logger.warning("tool access status failed: %s", type(e).__name__)
        return {"enabled": True, "error": True}


def _attribution_status():
    """/__cc_status.attribution: mode, counts by outcome, cache hits, listener health, auth epoch. `listener`: the auth
    listener's health (identity.Identifier.listener_health; None without one): healthy, seconds since the last
    keepalive and notification, unhealthy episodes. No DSN, token or payload."""
    st = {"outcomes": {}, "cache_hits": 0, "listener_ok": False, "auth_epoch": None}
    listener = None
    if IDENTITY is not None:
        try:
            st.update(IDENTITY.status())
            health = getattr(IDENTITY, "listener_health", None)
            listener = health() if callable(health) else None
        except Exception as e:
            logger.warning("attribution status failed: %s", type(e).__name__)
    outcomes = dict(st.get("outcomes") or {})
    with _ATTR_LOCK:
        for k, n in _ATTR_OUTCOMES.items():
            outcomes[k] = outcomes.get(k, 0) + n
    return {"mode": INSTALL_MODE, "outcomes": outcomes, "cache_hits": st.get("cache_hits", 0),
            "listener_ok": bool(st.get("listener_ok")), "auth_epoch": st.get("auth_epoch"), "listener": listener}


broadcast = BroadcastSink(sinks=sinks)
pusher = None  # DashboardPusher, when the dashboard push is set up
if not WORKFORCE_PRIVATE:
    try:
        from context_compiler.metrics.broadcast import DashboardPusher
        # URL: CC_DASHBOARD_URL env, else the IPv4 loopback :8741.
        pusher = DashboardPusher()
        broadcast.add_listener(lambda p: pusher.push(p))
        # New run spans reach the SSE stream before their first content packet.
        broadcast.add_span_listener(lambda s: pusher.push_span(s))
    except Exception:
        pass

# ── PII vault (tokenize before the model, restore before the client) ──
# On by default: the key comes from CC_VAULT_KEY or the owner-only key file ~/.context-compiler/vault.key
# (created on first start, like the telemetry and handoff keys); CC_VAULT=0 turns it off. Each request gets its
# own vault (Rust cc_safety::restore::RequestVault): PII is replaced with format-preserving tokens before
# compression, and the reply's text and tool_use inputs get the real values back. Only tokens minted from this
# request are restored. This REPLACES the one-way redact_pii below; running both would destroy the tokens.
from context_compiler import _core
from context_compiler.vault import PostgresVaultStore, request_vault_key, vault_types_for

_vault_key, VAULT_SOURCE = request_vault_key()
_vault_key = _vault_key or ""
VAULT_ENABLED = bool(_vault_key)
if VAULT_ENABLED:
    logger.info("PII vault on (%s): PII is tokenized before the model and restored in the reply", VAULT_SOURCE)
else:
    logger.warning("PII vault %s: PII follows the provider policy (Claude Code: sent in clear)", VAULT_SOURCE)

# ── Prompt scoring and ask-first (opt-in via "prompt_scoring" in cc.config.json) ──
# The scoring modules (httpx, psycopg, the prompt functions in _core) are only
# imported when enabled, so the proxy starts fine without them.
# CC_PROXY_PROMPT_SCORING=0 forces it off regardless of cc.config.json (used by tests).
from context_compiler.prompt_scoring.config import PromptScoringConfig

PROMPT_CFG = PromptScoringConfig.load(Path(__file__).parent.parent / "cc.config.json")
if os.environ.get("CC_PROXY_PROMPT_SCORING", "").strip() == "0":
    PROMPT_CFG.enabled = False


def _start_prompt_scoring(cfg, sink):
    """(prompt_store, prompt_scoring, ask_first), or Nones. Whenever it can't fully
    start, cfg.enabled is set to False so nothing (ask-first included) half-runs."""
    if not cfg.enabled:
        return None, None, None
    if sink is None:
        cfg.enabled = False
        logger.warning("Prompt scoring disabled: it needs Postgres (metrics_dsn in cc.config.json)")
        return None, None, None
    try:
        from context_compiler.prompt_scoring.ask_first import AskFirst
        from context_compiler.prompt_scoring.judges import DeciderGate, OllamaJudge
        from context_compiler.prompt_scoring.service import PromptScoring
        from context_compiler.prompt_scoring.store import PromptStore

        try:  # Settings > Configuration may set the clarity judge's URL, model and time budget (env var > UI > cc.config.json)
            from context_compiler.prompt_scoring.config import apply_instance_settings
            with sink._pool.connection() as _c:
                _stored = {r[0]: r[1] for r in _c.execute("SELECT name, value FROM cc_instance_settings WHERE name LIKE 'CC_CLARITY_%'").fetchall()}
                _c.rollback()
            apply_instance_settings(cfg, _stored, dict(os.environ))
        except Exception as e:  # no table yet, or a bad value: the cc.config.json values stay
            logger.warning(f"Clarity judge settings not read ({type(e).__name__}); using cc.config.json")
        judge = OllamaJudge(cfg.judge_url, cfg.judge_model)
        gate = DeciderGate(cfg.decider_url)
        store = PromptStore(sink._pool)
        scoring = PromptScoring(cfg, store, judge=judge, gate=gate)
        asker = AskFirst(cfg, gate, judge)
    except Exception as e:
        cfg.enabled = False
        logger.warning(f"Prompt scoring disabled, could not start it: {e}")
        return None, None, None
    logger.info(f"Prompt scoring enabled (ask-first: {cfg.ask_first})")
    return store, scoring, asker


prompt_store, prompt_scoring, ask_first = _start_prompt_scoring(PROMPT_CFG, pg_sink)
# Task readiness R1: the cc_readiness record, written beside the shadow ask-first event (same pool, same worker).
readiness_store = None
if prompt_store is not None:
    from context_compiler.readiness.store import ReadinessStore
    readiness_store = ReadinessStore(pg_sink._pool)
# Imported once here, never first on the request path (task readiness R3, Q2 latency).
from context_compiler.readiness import evaluator as _readiness_evaluator_mod  # noqa: E402,F401
from context_compiler.readiness.instruction import identity as _readiness_identity  # noqa: E402
from context_compiler.readiness.local import run_checks as _readiness_run_checks  # noqa: E402
from context_compiler.readiness import config as _readiness_config  # noqa: E402

# Task readiness R4 (B9): the install mode (cc.config.json "readiness", else prompt_scoring.ask_first read as an
# alias) and minimum; per-workspace overrides from cc_readiness_settings, refreshed on the scoring worker (never a
# database read on the request path).
READINESS_CFG = _readiness_config.ReadinessConfig.load(Path(__file__).parent.parent / "cc.config.json", PROMPT_CFG)
for _e in READINESS_CFG.errors:
    logger.warning(_e)
if PROMPT_CFG.enabled:
    logger.info(READINESS_CFG.startup_note())


class _ReadinessOverrides:
    """workspace -> override mode (None: none), each refreshed at most every TTL seconds off the request path."""
    TTL_S = 30.0

    def __init__(self):
        self._d, self._lock = {}, threading.Lock()
        self.preloaded = False  # every stored override is in _d (a workspace absent from it has none)

    def put(self, workspace, mode, at=None):
        with self._lock:
            self._d[workspace] = (mode, time.monotonic() if at is None else at)

    def preload(self):
        """Queue one read of every stored override (at most 10 000, like stuck_alerts) on the worker, at start. Until
        it lands, an unknown workspace runs at the install mode raised to the minimum."""
        if pg_sink is None or prompt_scoring is None:
            return

        def job():
            try:
                with pg_sink._pool.connection() as conn:
                    rows = conn.execute("SELECT workspace_id, settings FROM cc_readiness_settings LIMIT 10000"
                                        ).fetchall()
                for ws, settings in rows:
                    self.put("" if ws == "ws_default" else ws, (settings or {}).get("mode"))
                    if ws == "ws_default":
                        self.put("ws_default", (settings or {}).get("mode"))
                self.preloaded = True
            except Exception as e:  # a missing table or a database error: per-workspace reads as before
                logger.debug(f"readiness overrides not preloaded: {type(e).__name__}")

        prompt_scoring.submit(job)

    def get(self, workspace):
        with self._lock:
            hit = self._d.get(workspace)
        if hit is None and self.preloaded:
            self.put(workspace, None)  # preloaded and absent: no override; re-read after the TTL like any other
            return None
        if hit is None or time.monotonic() - hit[1] > self.TTL_S:
            self._refresh(workspace, hit)
        return hit[0] if hit else None

    def _refresh(self, workspace, hit):
        if pg_sink is None or prompt_scoring is None:
            return

        def job():
            try:
                with pg_sink._pool.connection() as conn:
                    ov = _readiness_config.load_override(conn, workspace or "ws_default")
                self.put(workspace, ov.get("mode"))
            except Exception as e:  # a missing table (schema not applied) or a database error: no override
                logger.debug(f"readiness override not read: {e}")

        if prompt_scoring.submit(job):
            self.put(workspace, hit[0] if hit else None)  # one refresh per TTL, even while it is queued
        # a full queue: the known value (or none) stays, and the next request tries again


_READINESS_OVERRIDES = _ReadinessOverrides()
_READINESS_OVERRIDES.preload()
_READINESS_LEGACY = {"off": "off", "local": "local", "warn": "shadow", "review": "block"}


def _readiness_mode(workspace=""):
    """The effective readiness mode (off / local / warn / review) for `workspace` (Rust resolution). Without an
    explicit `readiness` key the install mode is the live prompt_scoring.ask_first value. Any error: the install
    mode, never a stricter or looser surprise."""
    if WORKFORCE_PRIVATE:
        return "off"
    install = READINESS_CFG.mode if READINESS_CFG.explicit else (PROMPT_CFG.ask_first or "off")
    try:
        return _readiness_config.resolve(install, READINESS_CFG.minimum,
                                         workspace=_READINESS_OVERRIDES.get(workspace or ""))["mode"]
    except Exception:
        return (_readiness_config.canonical(install) or ("off",))[0]


def _is_messages_call(path):
    """True only for the Messages endpoint itself (not /v1/messages/count_tokens etc.)."""
    return path.split("?", 1)[0].rstrip("/").endswith("/v1/messages")


def _is_chat_call(path):
    """True for OpenAI Chat Completions (/v1/chat/completions)."""
    return bool(_CHAT_COMPLETIONS.search(path.split("?", 1)[0].rstrip("/")))


def _is_responses_create(path):
    """True for OpenAI Responses `POST /v1/responses` (the create route; `input_tokens` and the stored-response routes
    are never runs, RA1 / RA34)."""
    return _responses_route("POST", path) == "create"


def _is_openai_run_call(path):
    """The OpenAI calls that open or continue a run: chat completions and the Responses create (C3 R3 CT17, C3 R4
    RA36)."""
    return _is_chat_call(path) or _is_responses_create(path)


def _is_counted_call(path):
    """The calls a run counts (a request, a turn) and the runaway guard checks: the Messages endpoint, OpenAI chat
    (C3 R3 CT17 / CT18) and the Responses create (C3 R4 RA36). Prompt scoring, auto-cache and tool decisions keep
    _is_messages_call."""
    return _is_messages_call(path) or _is_openai_run_call(path)


def _run_key(data, path, headers=(), workspace=None):
    """(conversation key, is_main) of a request's run: on OpenAI chat the key of its first message that is not system
    or developer (cc_shape, CT17), and every call is a main request (OpenAI clients have no tool-less side calls to
    leave out of the turn count); on a Responses create the key in RA36's order (`X-CC-Conversation`, the
    `conversation` id, the chain map's key for `previous_response_id`, the first user text; `headers` and the
    caller's `workspace` scope the lookup); else RunTracker's key and RunIdentity's default (the body has tools)."""
    if _is_chat_call(path):
        return conversation_key_of("openai_chat", data), True
    if _is_responses_create(path):
        return responses_conversation_key(RESPONSE_CHAIN, headers, data, workspace), True
    return RunTracker._conv_key(data.get("messages", [])), None


_warned_no_prompt_extract = False


def _prompt_parts(body, agent_id):
    """System / domain / user prompts of a raw request, or None if it can't be parsed."""
    global _warned_no_prompt_extract
    try:
        from context_compiler._core import prompt_extract, prompt_version
    except ImportError as e:
        if not _warned_no_prompt_extract:
            _warned_no_prompt_extract = True
            logger.warning(f"Prompt scoring skipped: _core has no prompt_extract (rebuild the Rust extension): {e}")
        return None
    try:
        p = json.loads(prompt_extract(body))
        if p.get("domain") is None and PROMPT_CFG.domain_prompts.get(agent_id):
            p["domain"] = json.loads(prompt_version("domain", PROMPT_CFG.domain_prompts[agent_id]))
    except Exception:
        return None
    return p


def _record_ask(verdict, prompts, conv, span_id, mode, run=None):
    # `conv` is the stored conversation id (_stored_conversation), never the unkeyed key in shared mode
    if prompt_store is None:
        return
    try:
        prompt_store.record_ask_first({
            "span_id": span_id, "conversation_id": conv, "user_hash": (prompts.get("user") or {}).get("hash", ""),
            "mode": mode, "p_ambiguous": verdict.p_ambiguous, "clarity": verdict.clarity,
            "questions": verdict.questions, "action": verdict.action, "latency_ms": verdict.latency_ms,
            "run_id": run[0] if run else None, "turn_seq": run[1] if run else None})
    except Exception as e:
        logger.warning(f"ask-first event not recorded (non-fatal): {e}")


def _record_ask_async(verdict, prompts, conv, span_id, mode, run=None):
    """Hand the DB write to the scoring worker so the request path never waits on it."""
    if prompt_scoring is not None and prompt_scoring.submit(
            lambda: _record_ask(verdict, prompts, conv, span_id, mode, run)):
        return
    _record_ask(verdict, prompts, conv, span_id, mode, run)


def _ask_first_decision(prompts, conv, span_id, has_tools=True, run=None, stored=None, subagent=False, workspace=""):
    """Inline block-mode verdict for a request that starts a new run; None if not applicable.
    Requests without tools (Claude Code's own title/topic side calls) are never checked, nor subagent requests
    (`subagent`: the run has a parent; its first request carries the parent agent's prompt, not a person's). `conv` keys the in-memory
    override marks (_conversation_memory_key); `stored` (default `conv`) is the id the recorded event carries."""
    if (subagent or not has_tools or not prompts or not prompts.get("human_turn") or not prompts.get("user")
            or _readiness_mode(workspace) != "review"):
        return None
    if ask_first is None:
        return None
    from context_compiler.prompt_scoring.ask_first import Verdict
    user = prompts["user"]
    if ask_first.is_override(conv, user["hash"], user["text"]):
        v = Verdict("overridden")
    else:
        v = ask_first.judge(redact_secrets(user["text"]), redact_secrets(prompts.get("prev_assistant", "")), inline=True)
        if v.action == "asked":
            ask_first.remember_asked(conv, user["hash"])
    _record_ask_async(v, prompts, conv if stored is None else stored, span_id, "block", run)
    return v


# Task readiness R3 shared state: one breaker, one daily budget (seeded from today's rows), the latest instruction and a
# request counter per conversation. Kept across evaluator rebuilds (a config reload replaces ask_first).
from context_compiler.readiness.evaluator import (Activity as _RActivity, Breaker as _RBreaker,  # noqa: E402
                                                  DailyBudget as _RBudget, Supersession as _RSupersession)

_READINESS_BREAKER = _RBreaker()
_READINESS_BUDGET = _RBudget(PROMPT_CFG.readiness_daily_cap_usd)
_READINESS_SUPERSESSION = _RSupersession()
_READINESS_ACTIVITY = _RActivity()
_READINESS_DROPPED = [0]  # jobs refused by a full scoring queue (/__cc_status readiness.dropped)
_READINESS_SEEDED = [False]
readiness_evaluator = None


def _readiness_http_judge():
    """An eval_judge.HttpJudge from prompt_scoring.readiness_judge, or None (then the local Decider + Ollama). The
    base URL must not be a link-local / metadata, private (RFC 1918, unique-local), unspecified or IPv4-mapped
    address unless `allow_private` is true; eval_net refuses other schemes and metadata names. Errors are logged by
    type and code only: never the URL's credentials or a key."""
    rj = PROMPT_CFG.readiness_judge or {}
    if not (rj.get("base_url") and rj.get("model")):
        return None
    from context_compiler import eval_judge as ej
    from context_compiler.readiness.evaluator import private_or_internal
    if private_or_internal(str(rj["base_url"])) and rj.get("allow_private") is not True:
        logger.warning("readiness judge refused: base_url is a private or internal address "
                       "(set readiness_judge.allow_private to allow it); using the local judge")
        return None
    try:
        return ej.HttpJudge(api=rj.get("api", "anthropic"), base_url=rj["base_url"], model=rj["model"],
                            policy=ej.JudgePolicy(), api_key_env=rj.get("api_key_env", ""),
                            price_in=float(rj.get("price_in", 0.0)), price_out=float(rj.get("price_out", 0.0)),
                            max_tokens=int(rj.get("max_tokens", 300)), timeout=float(rj.get("timeout_s", 30.0)))
    except Exception as e:
        logger.warning(f"readiness judge not usable ({type(e).__name__}); using the local judge")
        return None


def _get_readiness_evaluator():
    """The Warn async evaluator over the current ask_first (rebuilt if it was replaced), with the proxy's one breaker
    and one budget. The first call seeds the budget from today's rows (on the worker)."""
    global readiness_evaluator
    from context_compiler.readiness.evaluator import Evaluator
    if not _READINESS_SEEDED[0] and readiness_store is not None:
        _READINESS_SEEDED[0] = True
        try:
            _READINESS_BUDGET.seed(readiness_store.spent_today())
        except Exception as e:
            logger.debug(f"readiness budget not seeded: {type(e).__name__}")
    if readiness_evaluator is None or readiness_evaluator.ask_first is not ask_first:
        readiness_evaluator = Evaluator(PROMPT_CFG, ask_first, _readiness_http_judge(), breaker=_READINESS_BREAKER,
                                        budget=_READINESS_BUDGET)
    return readiness_evaluator


def _readiness_status():
    """/__cc_status readiness: the mode, the evaluator destination and model name, the breaker state and the jobs
    dropped by a full queue. Never a URL, key or key variable."""
    ev = readiness_evaluator
    return {"mode": _readiness_mode(""), "minimum": READINESS_CFG.minimum,
            "destination": getattr(ev, "destination", None), "breaker": _READINESS_BREAKER.state(),
            "dropped": _READINESS_DROPPED[0]}


def _record_readiness(a, ident, span_id, run=None, workspace="", acted=None):
    """The cc_readiness row of a Warn async assessment (`a`, readiness.evaluator.Assessment), on the scoring worker.
    Never raises: a missing table or a database error records nothing and changes nothing else."""
    if readiness_store is None or ident is None:
        return
    try:
        # late: the agent's next request of this conversation arrived before the result. Otherwise acted is
        # unknown (None): the result may still have come first, or the agent may never have needed another call.
        status = "late" if a.status == "done" and acted is True else a.status
        readiness_store.record({
            "workspace_id": workspace or "", "run_id": run[0] if run else None, "turn_seq": run[1] if run else None,
            "span_id": span_id, "instruction_key": ident[0], "instruction_version": ident[1], "mode": "warn",
            "evaluator_model": a.model, "evaluator_destination": a.destination, "evaluator_config_id": a.config_id,
            "input_tokens": a.tokens_in, "output_tokens": a.tokens_out, "cost_usd": a.cost_usd,
            "latency_ms": a.latency_ms, "wait_ms": 0, "verdict": a.verdict, "reason_codes": a.reason_codes,
            "questions": a.questions, "status": status, "agent_acted_before_result": acted})
    except Exception as e:
        logger.warning(f"readiness not recorded (non-fatal): {e}")


def _local_check(prompts, conv, span_id, data=None, has_tools=True, run=None, subagent=False, workspace=""):
    """Readiness Local mode (task readiness R2): the Rust local checks inline (no model call, no network), the record
    on the scoring worker. Record only: nothing is refused, nothing in the body changes. The results, or None."""
    if (subagent or not has_tools or _readiness_mode(workspace) != "local" or not prompts or not prompts.get("human_turn")
            or not prompts.get("user")):
        return None
    out = _readiness_run_checks(prompts["user"]["text"], data)
    if out is None or readiness_store is None or prompt_scoring is None:
        return out
    ident = _readiness_identity(conv, prompts)
    if ident is None:
        return out
    row = {"workspace_id": workspace or "", "run_id": run[0] if run else None, "turn_seq": run[1] if run else None,
           "span_id": span_id, "instruction_key": ident[0], "instruction_version": ident[1], "mode": "local",
           "local_results": out["results"], "verdict": out["verdict"], "latency_ms": out["latency_ms"],
           "wait_ms": 0, "status": "done"}

    def job():
        try:
            readiness_store.record(row)
        except Exception as e:
            logger.warning(f"readiness not recorded (non-fatal): {e}")

    prompt_scoring.submit(job)
    return out


def _shadow_check(prompts, conv, span_id, has_tools=True, run=None, subagent=False, workspace="", tools=(),
                  limits=None, activity_seq=None):
    """Warn async (`shadow`): assess off the request path and only record (task readiness R3). The request path
    notes the latest instruction of the conversation and queues the texts; nothing is held, injected or rewritten.
    `activity_seq`: this request's count in _READINESS_ACTIVITY (a later request of the conversation = the agent
    acted). Never for a subagent request."""
    if (subagent or not has_tools or prompt_scoring is None or ask_first is None or _readiness_mode(workspace) != "warn"
            or not prompts or not prompts.get("human_turn") or not prompts.get("user")):
        return
    raw_user, raw_prev = prompts["user"]["text"], prompts.get("prev_assistant", "")
    user_hash = prompts["user"].get("hash", "")
    try:
        ident = _readiness_identity(conv, prompts)
    except Exception:
        ident = None
    if ident is not None:
        _READINESS_SUPERSESSION.note(conv, ident)
    tools = tuple(tools or ())
    limits = dict(limits or {})

    def job():
        from context_compiler.readiness.evaluator import Assessment
        evaluator = _get_readiness_evaluator()  # built on the worker: never on the request path
        if ident is not None and not _READINESS_SUPERSESSION.is_current(conv, ident):
            # a later instruction of this conversation arrived while this one was queued: no evaluator call
            _record_readiness(Assessment(status="obsolete", destination=evaluator.destination, model=evaluator.model,
                                         config_id=evaluator.config_id), ident, span_id, run, workspace, acted=None)
            return
        from context_compiler import privacy_mode as _pm
        mode = _pm.current_mode(workspace or None)  # the mode in force when text would be sent
        user, prev = redact_secrets(raw_user), redact_secrets(raw_prev)
        a = evaluator.assess(user, prev, tools, privacy_mode=mode, client_limits=limits, workspace=workspace)
        if a.ask_verdict is not None:  # cc_ask_first_events keeps its history row while the UI still reads it
            _record_ask(a.ask_verdict, {"user": {"hash": user_hash}}, conv, span_id, "shadow", run)
        acted = _READINESS_ACTIVITY.acted_since(conv, activity_seq) if activity_seq is not None else None
        _record_readiness(a, ident, span_id, run, workspace, acted=acted)

    if not prompt_scoring.submit(job):
        _READINESS_DROPPED[0] += 1

# ── Compile checkpoint (C3 R3 cache recovery, CR9 / CR18): a restarted proxy sends the bytes it sent before ──
# On by default; CC_PROXY_CHECKPOINT=0 turns it off (exactly today's behaviour). Local mode: the file store in
# CC_CHECKPOINT_DIR (default ~/.context-compiler/checkpoint/), key file created owner-only. Shared mode: the proxy's
# own database, and only with CC_CHECKPOINT_KEY(_FILE) (else off, reason no_key). CC_CHECKPOINT_STORE overrides.
from context_compiler.checkpoint import Checkpoint, load_key as _checkpoint_key

CHECKPOINT_TTL_RANGE = (600, 172_800)


def _checkpoint_ttl(env):
    """CC_CHECKPOINT_TTL_S within CR12's range (600-172,800 s); the 2 h default when unset or not a number."""
    try:
        ttl = int((env.get("CC_CHECKPOINT_TTL_S") or "").strip())
    except ValueError:
        return 7200
    return max(CHECKPOINT_TTL_RANGE[0], min(ttl, CHECKPOINT_TTL_RANGE[1]))


def _open_checkpoint(env, mode, dsn_value):
    """The proxy's Checkpoint (always one; a disabled one carries `off_reason`). Never raises."""
    store = (env.get("CC_CHECKPOINT_STORE") or "").strip().lower() or ("postgres" if mode == "shared" else "file")
    try:
        if (env.get("CC_PROXY_CHECKPOINT") or "").strip().lower() in ("0", "false", "no", "off"):
            return Checkpoint(store, "proxy", False, "disabled")
        if store == "postgres" and not dsn_value:  # the proxy's own database only (CR9), never another DSN
            key_hex, reason = _checkpoint_key("postgres")
            return Checkpoint(store, "proxy", False, reason if key_hex is None else "no_dsn")
        return Checkpoint.open(store=store, dsn=dsn_value or None, ttl_s=_checkpoint_ttl(env))
    except Exception as e:  # never stops the proxy: a cold start is today's behaviour
        logger.warning("checkpoint not opened (non-fatal): %s", type(e).__name__)
        return Checkpoint(store, "proxy", False, "error")


def _checkpoint_cold(conv, ident):
    """Why this request's items take no checkpoint ("" when they do, or when it is off: the step says why)."""
    try:
        if not CHECKPOINT.enabled or getattr(cc, "checkpoint_scoped", False):
            return ""
        if not conv:
            return "no conversation"
        if INSTALL_MODE == "shared" and not (ident or {}).get("workspace"):
            return "no workspace"  # shared mode without an identity (CR6), whatever the store
        return "refused"
    except Exception:
        return "error"


def _scoped_conv(scope, conv):
    """A per-conversation state key under a state scope (plan 2026-11-08 S5): unchanged for the empty scope (legacy and
    the anthropic row: every earlier key stays valid), `<scope>|<conv>` otherwise."""
    return f"{scope}|{conv}" if scope and conv else conv


def _run_conv(scope, conv, ident):
    """The run's conversation key: under the state scope, then under the caller's application (else principal) so
    runs never merge across credentials (tm-frameworks G2; the rule is cc_runs::ids::credential_conv_key). A
    tokenless request keeps its key."""
    conv = _scoped_conv(scope, conv)
    if not isinstance(ident, dict):
        return conv
    app = ((ident.get("application") or {}).get("application_id") or "") if isinstance(ident.get("application"), dict) else ""
    return _core.runs_credential_conv_key(str(app), str(ident.get("principal") or ""), conv)


def _checkpoint_begin(data, ident, scope=""):
    """The request's checkpoint scope ("": none), outside the compression lock: `Checkpoint.begin` notes the
    conversation and, in shared mode, reads it lazily (up to 250 ms, CR11). The workspace is the resolved identity's,
    never a header. None (begin_request then asks the checkpoint itself) when the checkpoint is off or the body did
    not parse. Never raises: a fault is a cold start."""
    try:
        if not CHECKPOINT.enabled or not isinstance(data, dict):
            return None
        conv = _scoped_conv(scope, RunTracker._conv_key(data.get("messages", []) or []))
        ws = (ident.get("workspace") or "") if ident else ""
        if not conv or (INSTALL_MODE == "shared" and not ws):
            return ""  # shared mode refuses a scope with no workspace by install mode, not by store (CR6)
        return CHECKPOINT.begin(ws, conv) or ""
    except Exception:
        return ""


def _checkpoint_read_through(scope, ident, data, policy, redact_pii):
    """C3 R3 SO16 read-through, outside the compression lock: the request's items as the compression loop will pass
    them (vault-tokenized), and one read of the pins this replica lacks (250 ms deadline; a miss or fault is a cold
    compile). Returns `(request_vault, redact_pii, tokenize, code)` for the lock section to reuse (the vault's tokens
    are deterministic: tokenizing once is the same as tokenizing inside the lock), or None when sync is off or the
    request has no checkpoint scope (the lock section then does it all, as before). Never raises."""
    try:
        if not scope or not isinstance(data, dict) or not CHECKPOINT.sync_active():
            return None
        request_vault = _request_vault(policy)
        redact_pii = _pii_redaction_without_vault(redact_pii, request_vault, policy)
        tokenize = _memo_tokenizer(request_vault)
        messages = data.get("messages", []) or []
        items = _prefetch_items(data.get("system", ""), messages, _turn_task(messages)[0], None, transform=tokenize,
                                tools=_request_tools(messages))
        batch = cc.prefetch_batch(items, redact_pii=redact_pii, reuse_scope=scope)
        ws = (ident.get("workspace") or "") if ident else ""
        return request_vault, redact_pii, tokenize, CHECKPOINT.read_through(scope, ws, batch)
    except Exception as e:
        logger.debug("checkpoint read-through skipped: %s", type(e).__name__)
        return None


def _checkpoint_status():
    """/__cc_status.checkpoint (CR21): the checkpoint's counts and codes (never a key, an id or content)."""
    try:
        return CHECKPOINT.status()
    except Exception as e:
        logger.warning("checkpoint status failed: %s", type(e).__name__)
        return {"enabled": False, "off_reason": "error"}


#: The restart guard relaxes only when the final flush finishes within this many seconds (CR17).
CHECKPOINT_SHUTDOWN_FLUSH_S = 2.0


def _checkpoint_health(flush=False):
    """The compile checkpoint's health for the restart guard (CR17), or None when it is off (today's rule).
    `healthy`: open with no open or flush error. `flushed_age_s`: seconds since the last successful flush. With
    `flush` (the shutdown path) it first flushes, and only a flush that succeeds within CHECKPOINT_SHUTDOWN_FLUSH_S
    counts: anything else is unhealthy, so the guard refuses as before (fail closed). Never raises."""
    try:
        if not CHECKPOINT.enabled:
            return None
        if flush:
            t0 = time.monotonic()
            ok = CHECKPOINT.flush(timeout=CHECKPOINT_SHUTDOWN_FLUSH_S)
            took = time.monotonic() - t0
            st = CHECKPOINT.status()
            healthy = bool(ok and took <= CHECKPOINT_SHUTDOWN_FLUSH_S and st.get("enabled")
                           and not st.get("off_reason") and not st.get("last_flush_error"))
            return {"healthy": healthy, "flushed_age_s": st.get("last_flush_age_s") if healthy else None}
        st = CHECKPOINT.status()
        healthy = bool(st.get("enabled") and not st.get("off_reason") and not st.get("last_flush_error"))
        return {"healthy": healthy, "flushed_age_s": st.get("last_flush_age_s")}
    except Exception as e:
        logger.debug("checkpoint health failed: %s", type(e).__name__)
        return {"healthy": False, "flushed_age_s": None}


def _shutdown_checkpoint(limit=5.0):
    """The final flush on shutdown (CR10), bounded at `limit` seconds: True when the store took everything. Runs on
    a helper thread so a stuck store cannot hold the exit; never raises (atexit is the last resort)."""
    done = []

    def close():
        try:
            done.append(bool(CHECKPOINT.close(timeout=limit)))
        except Exception as e:
            logger.warning("checkpoint shutdown failed (non-fatal): %s", type(e).__name__)
            done.append(False)
    t = threading.Thread(target=close, name="cc-checkpoint-close", daemon=True)
    t.start()
    t.join(limit)
    if not done:
        logger.warning("checkpoint shutdown did not finish within %.0f s; newer pins are lost (cold next time)", limit)
        return False
    return done[0]


COMPRESSION_CONFIG = None  # /__cc_status.compression_config: the values the core applied (never a secret)


def _configure_compile_cache():
    """The compression thresholds (result-cache size CC_COMPILE_CACHE_MB, the gain gate CC_GAIN_GATE_PCT /
    CC_GAIN_GATE_TOKENS, the stale truncation and log collapse thresholds, an optional JSON override file
    CC_COMPRESSION_CONFIG) are one Rust configuration: the core parses and validates it once, applies it, and falls
    back to the default for a value it refuses; this passes the environment in and logs what it refused."""
    global COMPRESSION_CONFIG
    try:
        from context_compiler import _core
    except ImportError:
        return
    try:
        COMPRESSION_CONFIG = json.loads(_core.compression_config_apply({str(k): str(v) for k, v in os.environ.items()}))
    except (ValueError, AttributeError) as e:
        logger.warning("compression config not applied: %s", type(e).__name__)
        return
    for w in COMPRESSION_CONFIG.get("warnings", []):
        logger.warning("compression config: %s", w)


# The gain gate is part of the checkpoint's compat: set it before the checkpoint opens, or a restart with
# CC_GAIN_GATE_* set skips the previous run's records as another compat (and compacts them away).
_configure_compile_cache()


CHECKPOINT = _open_checkpoint(os.environ, INSTALL_MODE, dsn)
CHECKPOINT.require_workspace = INSTALL_MODE == "shared"  # CR6 by install mode (CC_CHECKPOINT_STORE=file too)
# C3 R3 SO16: read-through / write-through across replicas while the last shared tick saw more than one live proxy
# (CC_CHECKPOINT_SYNC=auto; always / off). One replica: no extra statement on the request path.
CHECKPOINT.sync_live = lambda: _multi_replica()
if not SHARED_STATE:  # shared state off (honesty run, G10): no write-through / read-through
    CHECKPOINT.sync_mode = "off"
if CHECKPOINT.enabled:  # one line, never the key (only the store)
    logger.info("Compile checkpoint: on (%s store)", CHECKPOINT.store)
else:
    logger.info("Compile checkpoint: off (%s)", CHECKPOINT.off_reason or "unknown")

if pg_sink is not None:  # content privacy modes read their settings from the same database
    # hardening Task 12 (H10): a short pool wait on the request path (the resolver keeps the last known settings)
    _privacy_mode.set_resolver(_privacy_mode.PrivacyResolver(lambda: pg_sink._pool.connection(timeout=1.0)))
    from context_compiler import protection_settings as _pset_start
    _pset_start.prime()  # first read of the workspace Protection overrides in the background (fail closed meanwhile)
    from context_compiler import key_management as _key_management  # per-org key service keys (BYOK); local = no row
    _key_management.set_ring(_key_management.KeyRing(pg_sink._pool.connection))

# Breakpoints: conditions come from the dashboard's store (BreakpointLoader, started in main); none until then, so a
# proxy with no breakpoints configured behaves as before. A dev pause is capped (CC_BREAKPOINT_PAUSE_S, 60 s at most).
def _pause_seconds(env):
    try:
        return float(env.get("CC_BREAKPOINT_PAUSE_S") or _breakpoint_store.DEFAULT_PAUSE_S)
    except ValueError:
        return _breakpoint_store.DEFAULT_PAUSE_S


from context_compiler import breakpoint_store as _breakpoint_store
from context_compiler import client_profiles as _client_profiles
breakpoints = _breakpoint_store.make_manager(_pause_seconds(os.environ))
_breakpoint_loader = None

cc = ContextInterceptor(
    breakpoint_manager=breakpoints,
    level="O2", safety=True, compression_dict="english", dedup=True,
    # Guardrails: redact PII, block secrets. In responses PII is only logged and secrets are
    # blocked (see _check_response_text).
    # redact_pii is off when the vault handles PII instead (see above). These are the defaults;
    # the provider policy relaxes them per request for Claude Code (see _safety_overrides).
    guardrails=True, redact_pii=not VAULT_ENABLED, on_secrets="block",
    # Content storage is opt-in (CC_PROXY_STORE_CONTENT=1) and never raw: the storage gate redacts it, or stores vault
    # tokens when the vault, a database and CC_ENCRYPTION_KEY are all there (security plan S5/S6).
    store_content=STORE_CONTENT, lineage=not WORKFORCE_PRIVATE, agent_id="claude-code",
    content_vault_key=_vault_key if (VAULT_ENABLED and STORE_CONTENT) else None,
    content_vault_store=(PostgresVaultStore(pg_sink, CONTENT_VAULT_SCOPE)
                         if (VAULT_ENABLED and STORE_CONTENT and pg_sink is not None) else None),
    metrics_sink=broadcast,  # llm_model is set per request from its "model" field
    # Claude Code resends the whole conversation every call: each item's first result is reused for its later
    # copies (Rust result cache), so resent history keeps its bytes and nothing is recompiled.
    stable_history=True,
    # The reuse decisions survive a restart (see CHECKPOINT above); off: the per-instance scope, today's bytes.
    checkpoint=CHECKPOINT if CHECKPOINT.enabled else None,
)


def _memo_tokenizer(vault):
    """`_vault_tokenize(vault, text)`, computed once per distinct text within one request (prefetch and the
    compression loop share it)."""
    if vault is None:
        return lambda text: text
    memo = {}

    def tokenize(text):
        out = memo.get(text)
        if out is None:
            out = memo[text] = _vault_tokenize(vault, text)
        return out
    return tokenize


def _request_tools(messages):
    """tool_use id -> (name, source) from this request's own assistant tool_use blocks, as RunTracker.begin names them
    (a pure function of the block): the tool items' source and name without the tracker, outside the lock."""
    out = {}
    for msg in messages or ():
        if not isinstance(msg, dict) or msg.get("role") != "assistant" or not isinstance(msg.get("content"), list):
            continue
        for block in msg["content"]:
            if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("id"):
                out.setdefault(block["id"], _classify_tool(block))
    return out


def _prefetch_items(system, messages, task, pieces=None, transform=None, tools=None):
    """(text, source, name[, task]) for every item the compression loop below passes to cc.intercept_value, with
    the same source and name, so cc.prefetch can compute them in parallel first (a mismatch only costs a cache
    miss, never a different result). Pieces `pieces` says were sent before are left out: they are cache hits.

    `transform` is the host hook for text the loop rewrites before intercept_value (the PII vault's
    tokenization): items carry `transform(text)`, the exact strings intercept_value will get. `tools` (from
    `_request_tools`) names tool results without the tracker (the read-through runs before the lock)."""
    items = []
    sent = pieces.was_sent if pieces is not None else (lambda pos: False)
    tf = transform or (lambda text: text)
    if system and isinstance(system, str) and not sent("system"):
        items.append((tf(system), "system", "system_prompt"))
    for i, msg in enumerate(messages):
        role, content = msg.get("role", ""), msg.get("content", "")
        if isinstance(content, str) and content:
            if sent(f"m{i}"):
                continue
            src, name = {"user": ("llm_call", "user_message"), "assistant": ("llm_call", "assistant_response"),
                         "system": ("system", "system")}.get(role, ("tool", role))
            items.append((tf(content), src, name))
        elif isinstance(content, list):
            for j, block in enumerate(content):
                if not isinstance(block, dict) or sent(f"m{i}.{j}"):
                    continue
                if block.get("type") == "text" and block.get("text"):
                    items.append((tf(block["text"]), "system" if role == "system" else "llm_call", role))
                elif block.get("type") == "tool_result":
                    tc, tid = block.get("content", ""), block.get("tool_use_id", "")
                    if isinstance(tc, str) and tc:
                        if tools is not None:
                            name, source = tools.get(tid, ("tool", "tool"))
                        else:
                            name, source = tracker.tool_name(tid), tracker.tool_source(tid)
                        items.append((tf(tc), source, name, task))
    return items


logger.info("Content storage: %s. Debug log: %s.",
            "on (redacted)" if STORE_CONTENT else "off (CC_PROXY_STORE_CONTENT=1 keeps redacted text)",
            DEBUG_LOG_PATH if DEBUG_LOG_PATH is not None else "off (CC_PROXY_DEBUG_LOG=1)")
tracker = RunTracker(cc, stored_conversation=_stored_conversation)  # spans carry the stored conversation id
# Run identity: Claude Code session -> run, Task/Agent subagents -> child runs (context_compiler.runs).
# After a proxy restart a session's turns continue from the highest one already stored (one read per session).
run_identity = RunIdentity(turn_seed=db_turn_seed(lambda: pg_sink._pool.connection(timeout=2.0))
                           if pg_sink is not None else None)
# C3 R4 RA36: which run a Responses reply belongs to, so a turn that sends only `previous_response_id` joins it. An
# in-process LRU; with Postgres also the content-free `cc_response_chain` table (read-through, write-through), so
# replicas agree.
RESPONSE_CHAIN = ResponseChain(pg_sink._pool if pg_sink is not None else None)


def _run_pair(meta):
    """(run_id, turn_seq) from usage_meta, or None when the request has no run."""
    return (meta.get("run_id"), meta.get("turn_seq")) if meta and meta.get("run_id") else None


def _delegated_parent(ctx, ident):
    """C3 R4 (AG20, AG22): a call under a delegation ticket is a child of the ticket's task run, whatever the
    session headers say, so the Guard's per-run spend with the task run as root covers it. The task's `spend_usd`
    (AG20) is handed to the Guard as that root's cap on every ticket call (every replica resolves the ticket)."""
    deleg = ((ident or {}).get("delegation") or {}) if isinstance(ident, dict) else {}
    run = deleg.get("task_run")
    if isinstance(run, str) and run and deleg.get("spend_usd") is not None:
        guard.set_root_cap(run, deleg.get("spend_usd"))  # AG20: the task's spend_usd caps its run (engine rule)
    if ctx is None or not isinstance(run, str) or not run or ctx.run_id == run:
        return ctx
    return dataclasses.replace(ctx, parent_run_id=run)


def _resolve_run(trace, headers, data, messages, path, workspace=None, ident=None, run_key=None, scope=""):
    """This request's RunContext (read-only); None if resolution fails (recorded as a trace error).
    count_tokens calls are linked but not counted. `workspace` (the caller's, from the identify step) scopes the run
    key (spec 5.5); None in local mode without a AQ credential, where run ids are unchanged. `run_key`: _run_key's
    answer when the caller has it (OpenAI chat). Under a delegation ticket (`ident["delegation"]`) the run's
    parent is the ticket's task run."""
    try:
        if _is_chat_call(path):  # C3 R3 CT17: OpenAI chat calls are runs too
            key, is_main = run_key or _run_key(data, path)
            key = _run_conv(scope, key, ident)  # plan 2026-11-08 + G2: two rows / two credentials never share a run
            ctx = run_identity.resolve(headers, data, key, count=True, is_main=is_main, workspace=workspace)
        elif _is_responses_create(path):  # C3 R4 RA36 / RA37: ... and so is a Responses create
            key, is_main = run_key or _run_key(data, path, headers, workspace)
            key = _run_conv(scope, key, ident)
            view = responses_run_view(data)
            ctx = run_identity.resolve(headers, {"model": data.get("model"), "messages": view["messages"],
                                                 "metadata": data.get("metadata")},
                                       key, count=True, is_main=is_main, workspace=workspace)
        elif workspace is None:  # the run key under the request's state scope (plan 2026-11-08: "" keeps old ids)
            ctx = run_identity.resolve(headers, data, _run_conv(scope, RunTracker._conv_key(messages), ident),
                                       count=_is_messages_call(path))
        else:
            ctx = run_identity.resolve(headers, data, _run_conv(scope, RunTracker._conv_key(messages), ident),
                                       count=_is_messages_call(path), workspace=workspace)
        ctx = _delegated_parent(ctx, ident)
    except Exception as e:
        trace.sub("run_tracker", "error", 0, f"run identity failed ({type(e).__name__}); request not linked to a run")
        return None
    _trace_safe(trace, "run_tracker", pipeline_steps.run_step, trace, ctx)
    return ctx
# Resent history is processed as usual but not recorded again (see SeenHistory).
# CC_PROXY_RECORD_RESENT=1 records every piece of every request, as before.
# Saved with the compile checkpoint when it is on, so resent pieces are not recorded again after a restart either.
seen_history = SeenHistory(enabled=os.environ.get("CC_PROXY_RECORD_RESENT", "").strip() != "1",
                           checkpoint=CHECKPOINT if CHECKPOINT.enabled else None)

# ── OpenTelemetry export (docs/superpowers/specs/2026-10-13-otel-export-design.md, phase C): off unless
# "otel": {"enabled": true} in cc.config.json (or the standard OTEL_* / legacy CC_OTEL_* variables). Exports run on the
# TraceWriter thread after the Postgres writes. CC_PROXY_OTEL=0 forces it off (the test suite sets it).
from context_compiler.otel_config import load_settings as _otel_load_settings

OTEL_SETTINGS = _otel_load_settings(_config_value("otel"), os.environ)
if os.environ.get("CC_PROXY_OTEL", "").strip() == "0":
    OTEL_SETTINGS.enabled = False


def _otel_profile_source():
    """`{workspace: telemetry schema profile}` read from the database, or None without one (no profile = today's
    export). The exporter calls it on a short interval from the writer thread; a failure keeps the previous profile."""
    if not dsn:
        return None

    def read():
        import psycopg
        from context_compiler import telemetry_rules
        with psycopg.connect(dsn, connect_timeout=3) as conn:
            return telemetry_rules.load_all(conn)
    return read


def _privacy_profile_reader():
    """`{workspace: stored profile}` from the database (3 s connect and 3 s statement timeout, so a slow read cannot
    stall a request thread for long), or None without one."""
    if not dsn:
        return None

    def read():
        import psycopg
        from context_compiler import telemetry_rules
        with psycopg.connect(dsn, connect_timeout=3, options="-c statement_timeout=3000") as conn:
            return telemetry_rules.load_all(conn)
    return read


def _register_privacy_source():
    """The works-council mode of each workspace for the write sites built without a connection (run records, telemetry
    rows, conversation ids, the attribution step): `privacy_stage.polled_source` over the stored profiles, refreshed
    every 15 s. The FIRST read runs here, at start-up before the proxy serves (writers arriving earlier wait for it,
    bounded); until a poll has SUCCEEDED every workspace is degraded-pseudonymised (fail closed, retried every 2 s);
    after it a failed read keeps the previous snapshot. Cost (accepted, S2 round 3): with a DSN configured and the
    database unreachable at start-up, even Standard workspaces store pseudonyms until the first successful poll.
    No database: no source (every workspace is Standard, no waiting). Returns whether one was registered."""
    # Accepted (S2 ruling): later polls run synchronously on whichever thread writes first after the interval
    # (request or writer thread), at most every 15 s, bounded by the 3 s connect and 3 s statement timeouts.
    read = _privacy_profile_reader()
    if read is None:
        return False
    source = _privacy_stage.polled_source(read)
    _privacy_stage.set_source(source)
    source.prime()
    return True


_register_privacy_source()


def _start_otel(settings):
    """(OtelExporter or None, reason). Never raises: a failed start leaves export off."""
    if not settings.enabled:
        return None, "disabled"
    try:
        from context_compiler.otel import start_exporter
        return start_exporter(settings, profile_source=_otel_profile_source())
    except Exception as e:
        logger.warning("OpenTelemetry export not started (non-fatal): %s", type(e).__name__)
        return None, f"start failed ({type(e).__name__})"


otel_exporter, OTEL_REASON = _start_otel(OTEL_SETTINGS)


def _extend_otel_with_connectors(primary):
    """The primary destination stays exactly as configured; each enabled `otlp_export` connector adds one more (otel_fanout).
    No connector (or no database, or the connectors flag off): `primary` itself. Never raises."""
    if not dsn or os.environ.get("CC_PROXY_OTEL", "").strip() == "0":
        return primary
    try:
        from context_compiler import otel_fanout
        rows = otel_fanout.enabled_rows(dsn)
        if not rows:
            return primary
        out = otel_fanout.extend(primary, rows, os.environ, profile_source=_otel_profile_source())
        if hasattr(out, "start_health_sync"):
            import psycopg
            out.start_health_sync(lambda: psycopg.connect(dsn, connect_timeout=3))
        return out
    except Exception as e:
        logger.warning("OTLP connectors not started (non-fatal): %s", type(e).__name__)
        return primary


otel_exporter = _extend_otel_with_connectors(otel_exporter)


def _start_connector_alerts():
    """Alert connectors (PagerDuty, Opsgenie, email, Slack, Teams, webhook) receive this process's notify firings. SIEM sinks run
    in the dashboard process, not here. CC_CONNECTOR_WORKER=0 turns it off."""
    if not dsn or os.environ.get("CC_CONNECTOR_WORKER", "").strip() == "0":
        return None
    try:
        import psycopg
        from context_compiler import integrations_worker
        w = integrations_worker.DeliveryWorker(lambda: psycopg.connect(dsn, connect_timeout=3), siem=False)
        w.start()
        return w
    except Exception as e:
        logger.warning("connector alert delivery not started (non-fatal): %s", type(e).__name__)
        return None


connector_worker = _start_connector_alerts() if not os.environ.get("PYTEST_CURRENT_TEST") else None
# The interceptor's legacy per-packet export (CC_OTEL_ENDPOINT): the proxy exports once, through otel_exporter, so
# there is one export guard per proxy. Stopped off this thread (its flush may wait on the backend).
# CC_OTEL_ENDPOINT alone turns OTEL_SETTINGS on (otel_config, deprecated one release), so the new exporter replaces
# the legacy one rather than dropping it.
_legacy_otel, cc._otel = getattr(cc, "_otel", None), None
if _legacy_otel is not None:
    threading.Thread(target=_legacy_otel.shutdown, name="cc-otel-legacy-stop", daemon=True).start()
    if otel_exporter is None:
        logger.warning("CC_OTEL_ENDPOINT export replaced by the proxy's OpenTelemetry export, which is off (%s)",
                       OTEL_REASON)


def _shutdown_telemetry(drain_s=1.0, flush_s=2.0):
    """On exit: let queued traces reach the exporter, then flush it (capped). Never raises."""
    try:
        if trace_writer is not None:
            trace_writer.drain(drain_s)
    except Exception as e:
        logger.warning("trace writer drain failed (non-fatal): %s", type(e).__name__)
    try:
        if otel_exporter is not None:
            otel_exporter.shutdown(flush_s)
    except Exception as e:
        logger.warning("telemetry shutdown failed (non-fatal): %s", type(e).__name__)


# ── Execution trace (one TraceRecorder per request, written off the request path) ──
# CC_PROXY_TRACE=0 turns recording off; provider policy is still resolved.
TRACE_ENABLED = os.environ.get("CC_PROXY_TRACE", "").strip() != "0"


def _warn_export_without_trace(exporter, trace_enabled) -> bool:
    """Once at start: export on with tracing off exports degraded records (no steps: every outcome `ok`, no
    component actions, upstream status unknown). True when it warned."""
    if exporter is None or trace_enabled:
        return False
    logger.warning("OpenTelemetry export is on but CC_PROXY_TRACE=0: exported requests carry no trace steps "
                   "(every outcome reads ok, no component actions or upstream status); unset CC_PROXY_TRACE")
    return True


_warn_export_without_trace(otel_exporter, TRACE_ENABLED)
trace_writer = (TraceWriter(pg_sink, exporter=otel_exporter)
                if (pg_sink is not None or otel_exporter is not None) else None)
# ── Tool decisions (docs/superpowers/specs/2026-10-13-otel-export-design.md, phase B): per-conversation gap and
# dedupe state. CC_PROXY_TOOL_DECISIONS=0 turns recording off. Classified only when a trace writer runs: rows are
# stored with Postgres and exported with OpenTelemetry export on; with neither (no writer) nothing is classified.
# CC_PROXY_CAPTURE_DECISIONS=1 (dev only) appends unmatched error results, redacted, to a local file.
TOOL_DECISIONS_ENABLED = os.environ.get("CC_PROXY_TOOL_DECISIONS", "").strip() != "0"
# Attachment observation (attachments.AttachmentHost): content-free descriptors of images, documents and uploads,
# written to cc_attachment_events by the trace writer. Never changes a request. CC_PROXY_ATTACHMENTS=0 turns it off.
from context_compiler.attachments import AttachmentHost as _AttachmentHost, upstream_provider as _upstream_provider
ATTACHMENTS = _AttachmentHost.from_env()
decision_tracker = DecisionTracker()
decision_capture = DecisionCapture.from_env(os.environ)

# ── Runaway guard (docs/superpowers/specs/2026-10-12-runaway-guard-design.md) ──
# CC_PROXY_GUARD=0 turns it off. In memory on the request path; settings, stops and pre-boot spend come from a
# background loader (started in main()).
GUARD_ENABLED = os.environ.get("CC_PROXY_GUARD", "").strip() != "0"
guard = RunawayGuard()
# Cache-miss guard (plans/2026-11-04-cache-miss-guard.md): Rust predicts and decides, this file maps the outcome.
# CC_CACHE_MISS_ACTION=warn|off|block_above_usd=N, CC_CACHE_MISS_ALERT_USD (default 1.0).
CACHE_GUARD = cache_guard_mod.CacheMissGuard()
_BOOT_TS = time.time()  # usage rows written before this are "recorded before this process started"
_config_rules_error = None  # why the cc.config.json rules were not (fully) applied when there is no loader
_guard_loader = None  # the GuardLoader started in main() (None: no database or guard off)


# Rule record/notify actions and firing persistence: one runner per process, work happens on its own threads.
_rule_runner = None
_rule_cache = (0.0, {})


def _rule_lookup(rule_id):
    """A rule dict by id (name, scope), from the active set; refreshed every 5 s. Runs on the runner's threads."""
    global _rule_cache
    at, rules = _rule_cache
    if time.monotonic() - at > 5.0:
        rules = {r.get("id"): r for r in guard.rules() if isinstance(r, dict)}
        _rule_cache = (time.monotonic(), rules)
    return rules.get(rule_id)


def _export_firings(firings, ctx):
    """Guard firings to the telemetry exporter (if any): the RuleActionRunner's worker thread calls this with every
    batch, so each firing on every trigger is exported once. Never raises.

    ctx carries the run's workspace_id and principal_id (`_identity_ids`), so workspace and per-user schema rules apply
    to firings. KNOWN GAP: it carries no client label (no per-request client is kept on the handler thread), so
    per-client rules do not reach firing records; the workspace and user rules do."""
    exp = getattr(trace_writer, "exporter", None)
    if exp is None or not hasattr(exp, "record_firings"):
        return
    try:
        exp.record_firings(firings, ctx)
    except BaseException as e:  # a binding panic (PanicException) too: this runs on the rule-action worker
        if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
            raise
        logger.debug("guard firings not exported: %s", type(e).__name__)


def _rule_channels():
    """Notification channels: the loader's (database + config), else the cc.config.json ones. The `moderation`
    channel (builtin.moderation.self_harm notifies it) is the proxy's status line unless one is configured."""
    if _guard_loader is not None:
        channels = dict(_guard_loader.channels() or {})
    else:
        from context_compiler.rule_actions import config_channels
        channels = dict(config_channels(_config_value("rule_channels")) or {})
    channels.setdefault("moderation", {"id": "moderation", "kind": "statusline", "config": {}})
    return channels


def _start_rule_runner():
    global _rule_runner
    if WORKFORCE_PRIVATE or not GUARD_ENABLED or _rule_runner is not None:
        return
    try:
        from context_compiler.rule_actions import RuleActionRunner
        _rule_runner = RuleActionRunner(pg_sink._pool if pg_sink is not None else None, _rule_channels,
                                        rule_lookup=_rule_lookup, telemetry=_export_firings, start=True)
    except Exception as e:  # fail open: rules still enforce, nothing is recorded or notified
        logger.warning("rule action runner not started (non-fatal): %s", type(e).__name__)


_start_rule_runner()

#: Seconds between the engine's ticks (tick-triggered rules). Tests override it.
GUARD_TICK_S = 30.0


def _guard_tick_once():
    """One engine tick; its firings and host actions go to the runner. Never raises."""
    try:
        _rule_record(guard.tick(), None, None, None)
    except Exception as e:
        logger.debug("guard tick failed: %s", type(e).__name__)


def _start_guard_tick(interval=None):
    """Daemon thread ticking the engine every `interval` s (GUARD_TICK_S) until the returned Event is set."""
    stop = threading.Event()

    def loop():
        while not stop.wait(float(interval if interval is not None else GUARD_TICK_S)):
            _guard_tick_once()

    threading.Thread(target=loop, name="cc-guard-tick", daemon=True).start()
    return stop


_tick_stop = None


def _shutdown_rule_actions():
    """Stop the tick, give queued firings and tags a moment to be written, then stop the runner. Never raises."""
    try:
        if _tick_stop is not None:
            _tick_stop.set()
        if _rule_runner is not None:
            _rule_runner.flush(3.0)
            _rule_runner.stop()
    except Exception as e:
        logger.debug("rule actions shutdown failed: %s", type(e).__name__)


def _rule_record(out, run_id, root_run_id, request_id, findings=(), tool_call_id=None):
    """Hand an engine Outcome / Decision (firings, host actions) to the runner. O(1), never raises."""
    if _rule_runner is None or out is None:
        return
    try:
        firings = out.get("firings") if isinstance(out, dict) else getattr(out, "firings", None)
        if not firings:
            return
        actions = out.get("actions") if isinstance(out, dict) else getattr(out, "actions", None)
        found = [f for f in findings or () if getattr(f, "kind", None)]
        identity = _identity_ids()
        correlation = json.loads(_core.context_correlation(str(request_id or ""), identity.get("workspace_id") or "ws_default",
            tool_call_id, getattr(guard, "_revision_key", None), str(run_id or "")))
        _rule_runner.submit(actions, firings, {
            "run_id": run_id, "root_run_id": root_run_id, "request_id": request_id,
            "messages": {finding_rule_id(f): f.message for f in found},
            "usd": {finding_rule_id(f): f.usd for f in found}, **identity, "tool_call_ref": correlation["tool_call_ref"]})
    except Exception as e:
        logger.debug("rule actions not queued: %s", type(e).__name__)


def _decision_record(decision, run_ctx, request_id):
    """The Decision's firings as finally adjusted (after throttle waits and edits)."""
    if decision is None or run_ctx is None:
        return
    _rule_record(decision, run_ctx.run_id, run_ctx.parent_run_id or run_ctx.run_id, request_id, decision.findings)


def _guard_block_body(message, family="anthropic", code=None, request_id=None):
    """The error a block returns (400, so Claude Code stops instead of retrying). OpenAI clients get the OpenAI error
    object, its `code` the component that blocked (C3 R3 CT15, as the embedded runtime)."""
    if family == "openai":
        return json.dumps(_refusal_payload("openai", code or "content_moderation", 400, message, request_id)).encode()
    return json.dumps({"type": "error", "error": {"type": "invalid_request_error", "code": code or "content_moderation",
                                                  "message": message, "request_id": request_id}}).encode()


def _emit_guard_events(events):
    """Queue the guard's new events for cc_guard_events and the dashboard's live feed. Never raises or blocks."""
    for ev in events or ():
        try:
            if pg_sink is not None and hasattr(pg_sink, "emit_guard_event"):
                pg_sink.emit_guard_event(ev)
            if pusher is not None:
                pusher.push_event({"type": "guard_event", **ev, "timestamp": time.time()})
        except Exception:
            pass


def _guard_usage(meta, usage, trace=None):
    """Feed one response's usage to the guard (spend counters, cache state). Fail open. The engine's reconciliation
    of a predicted cache miss (content-free numbers) is passed through to the request's usage_record step detail."""
    if not GUARD_ENABLED or not meta or not meta.get("run_id"):
        return
    try:
        out = guard.record_usage(meta, usage)
        resolution = out.get("cache_resolution") if isinstance(out, dict) else None
        if resolution and trace is not None:
            trace.usage_detail["cache_resolution"] = resolution
        _rule_record(out, meta.get("run_id"), meta.get("root_run_id") or meta.get("run_id"), meta.get("request_id"))
    except Exception as e:
        logger.debug("guard usage not recorded: %s", type(e).__name__)
    _guard_note_meta(meta)


def _guard_restore(conv, workspace):
    """Register a conversation the compile checkpoint restored with the guard, once (CR17). Fail open."""
    if not GUARD_ENABLED or not conv or not CHECKPOINT.enabled:
        return
    try:
        got = seen_history.take_restored(conv, workspace)
        if got is not None:
            guard.restore_conversation(conv, *got, workspace=workspace)
    except Exception as e:
        logger.debug("restored conversation not registered: %s", type(e).__name__)


def _guard_note_meta(meta):
    """Save the guard's view of the conversation's last call (model, 1-hour cache) with the checkpoint, so a restart
    can restore it (CR17): ids and a flag, never content. Fail open."""
    conv = meta.get("conv")
    if not conv or not CHECKPOINT.enabled:
        return
    try:
        uses_1h = guard.conversation_uses_1h(meta.get("run_id"), conv, workspace=meta.get("workspace") or "")
        if uses_1h is not None:
            seen_history.note_meta(conv, meta.get("workspace") or "", str(meta.get("model") or ""), uses_1h)
    except Exception as e:
        logger.debug("checkpoint meta not noted: %s", type(e).__name__)


def _flight_note(trace, method, *args, **kwargs):
    if trace is None:
        return
    try:
        from context_compiler import flight_store
        getattr(flight_store, method)(trace, *args, mode=INSTALL_MODE, **kwargs)
    except Exception:
        trace.flight_dropped = getattr(trace, "flight_dropped", 0) + 1


def _guard_tool(run_id, tool_use_id, name, value, root_run_id=None, request_id=None, trace=None):
    """A tool call the model issued (streamed JSON text, a HashedInput, or a JSON reply's input dict). Fail open.
    A call whose result never comes back (broken stream, client gave up) stays pending in the guard; pending ids are
    capped per run (256 per run in the rule engine), oldest dropped first."""
    _flight_note(trace, "note_tool", tool_use_id, "proposal", run_id)
    if not GUARD_ENABLED or not run_id:
        return
    try:
        _rule_record(guard.note_tool_call(run_id, str(tool_use_id or ""), str(name or ""), input_hash(value)),
                     run_id, root_run_id or run_id, request_id, tool_call_id=str(tool_use_id or ""))
    except Exception as e:
        logger.debug("guard tool call not recorded: %s", type(e).__name__)


#: Plan tool calls already recorded: (run id, tool_use id), bounded, oldest dropped first. A replayed reply or a
#: retried request must not count one plan call twice (cc_plan_snapshots has no tool_use_id to dedupe on).
_PLAN_SEEN = OrderedDict()
_PLAN_SEEN_MAX = 4096
_PLAN_SEEN_LOCK = threading.Lock()


def _plan_record(run_ctx, tool_use_id, name, raw_input):
    """Record the counts and status codes of a plan tool call (TodoWrite, ExitPlanMode, Responses update_plan) as one
    cc_plan_snapshots row through the Postgres sink. Structure only: no title or plan text reaches the row (the opt-in
    text capture is a separate path, not wired here: the plan tool's span id does not exist yet when the model issues
    the call). Never raises, never touches a forwarded byte. A HashedInput (over INPUT_PARSE_MAX) or a non-plan tool
    is ignored; Rust (`plan_snapshot`) decides what a plan is, and checks the tool name before parsing anything."""
    try:
        if run_ctx is None or not run_ctx.run_id or isinstance(raw_input, HashedInput):
            return False
        if pg_sink is None or not hasattr(pg_sink, "emit_plan_snapshot"):
            return False
        from context_compiler import plan_record
        snap = plan_record.snapshot(str(name or ""), raw_input)
        if snap is None:
            return False
        key = (run_ctx.run_id, str(tool_use_id or ""))
        if key[1]:
            with _PLAN_SEEN_LOCK:
                if key in _PLAN_SEEN:
                    return False
                _PLAN_SEEN[key] = True
                while len(_PLAN_SEEN) > _PLAN_SEEN_MAX:
                    _PLAN_SEEN.popitem(last=False)
        pg_sink.emit_plan_snapshot(plan_record.row_of(snap, run_ctx.run_id, None, getattr(run_ctx, "turn_seq", None)))
        return True
    except Exception as e:
        logger.debug("plan snapshot not recorded: %s", type(e).__name__)
        return False


def _openai_reply_tool_calls(resp_data):
    """(id, name, arguments JSON text) of each tool call in a whole OpenAI chat reply's choices, in order."""
    out = []
    for c in (resp_data.get("choices") if isinstance(resp_data, dict) else None) or []:
        msg = c.get("message") if isinstance(c, dict) else None
        for tc in (msg.get("tool_calls") if isinstance(msg, dict) else None) or []:
            f = tc.get("function") if isinstance(tc, dict) else None
            if isinstance(f, dict):
                args = f.get("arguments")
                out.append((tc.get("id"), f.get("name"), args if isinstance(args, str) else json.dumps(args or {})))
    return out


def _guard_responses_reply(run_ctx, reply, conv_key, workspace, calls=True, request_id=None, trace=None):
    """A Responses reply of a create: its tool calls to the guard (`cc_shape.responses.reply_tool_events`: client
    calls are starts; a provider-executed built-in is one start and one result, so a runaway of searches inside one
    response trips the same built-ins, RA38) and its `id` to the chain map (RA36). Fail open."""
    root = run_ctx.parent_run_id or run_ctx.run_id
    try:
        if calls:
            for ev in json.loads(_core.responses_reply_tool_events(json.dumps(reply, separators=(",", ":"),
                                                                              ensure_ascii=False))):
                if ev.get("kind") == "start":
                    _guard_tool(run_ctx.run_id, ev.get("id"), ev.get("name"), ev.get("input"), root, request_id, trace)
                    _plan_record(run_ctx, ev.get("id"), ev.get("name"), ev.get("input"))
                elif ev.get("kind") == "result":
                    _guard_result(run_ctx.run_id, ev.get("id"), ev.get("is_error"), root, request_id, trace, provider_result=True)
    except Exception as e:
        logger.debug("responses reply calls not noted: %s", type(e).__name__)
    _note_response_id(run_ctx, reply, conv_key, workspace)


def _note_response_id(run_ctx, reply, conv_key, workspace):
    """The reply's `id` joins its conversation's chain (RA36). Never raises; the id is hashed on the way in."""
    try:
        rid = reply.get("id") if isinstance(reply, dict) else None
        if isinstance(rid, str) and rid and conv_key:
            RESPONSE_CHAIN.put(workspace, rid, conv_key, run_ctx.run_id)
    except Exception as e:
        logger.debug("response chain not noted: %s", type(e).__name__)


def _guard_result(run_id, tool_use_id, is_error, root_run_id=None, request_id=None, trace=None, provider_result=False):
    """A tool_result sent back; only is_error True counts as a failure. Fail open."""
    _flight_note(trace, "note_tool", tool_use_id, "result", run_id, is_error=is_error, provider_result=provider_result)
    if not GUARD_ENABLED or not run_id:
        return
    try:
        _rule_record(guard.note_result(run_id, str(tool_use_id or ""), is_error is True),
                     run_id, root_run_id or run_id, request_id, tool_call_id=str(tool_use_id or ""))
    except Exception as e:
        logger.debug("guard tool result not recorded: %s", type(e).__name__)


def _guard_results(run_id, data, root_run_id=None, family="anthropic", request_id=None, trace=None):
    """Note the tool_results in the request's trailing user messages (independent of compression, which may fail);
    OpenAI chat (C3 R3 CT18): the `tool` messages after the last assistant message, read through cc_shape (never an
    error: OpenAI has no flag). Results the guard already counted, or whose call it never saw issued, are no-ops.
    Fail open."""
    if not run_id:
        return
    try:
        if family == "openai_responses":  # C3 R4 RA38: the tool outputs of `input`, read through cc_shape
            for ev in json.loads(_core.shape_tool_events("openai_responses", json.dumps(data, separators=(",", ":")))):
                if ev.get("kind") == "result":
                    _guard_result(run_id, ev.get("id"), ev.get("is_error"), root_run_id, request_id, trace)
            return
        msgs = data.get("messages") if isinstance(data, dict) else None
        if not isinstance(msgs, list):
            return
        if family == "openai_chat":
            last = max((n for n, m in enumerate(msgs) if isinstance(m, dict) and m.get("role") == "assistant"),
                       default=-1)
            for ev in json.loads(_core.shape_tool_events("openai_chat", json.dumps(data, separators=(",", ":")))):
                if ev.get("kind") == "result" and ev.get("message", -1) > last:
                    _guard_result(run_id, ev.get("id"), ev.get("is_error"), root_run_id, request_id, trace)
            return
        i = len(msgs)
        while i > 0 and isinstance(msgs[i - 1], dict) and msgs[i - 1].get("role") == "user":
            i -= 1
        for m in msgs[i:]:
            content = m.get("content")
            if not isinstance(content, list):
                continue
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    _guard_result(run_id, b.get("tool_use_id"), b.get("is_error"), root_run_id, request_id, trace)
    except Exception as e:
        logger.debug("guard tool results not recorded: %s", type(e).__name__)


def _mcp_gateway_urls_json():
    """The base URLs of this proxy's MCP gateway routes (`/mcp/<workspace>/<server>`) as a JSON array: a Responses `mcp`
    tool whose `server_url` starts with one and continues with exactly `<workspace>/<server>` is governed (RA31, the
    fact `mcp_server_ungoverned`). The loopback hosts on this port, plus CC_MCP_GATEWAY_URLS (comma separated base
    URLs, for a proxy behind a public name). Empty when the gateway did not start."""
    if MCP_GATEWAY is None:
        return ""
    bases = [f"http://127.0.0.1:{PROXY_PORT}/mcp/", f"http://localhost:{PROXY_PORT}/mcp/"]
    for u in os.environ.get("CC_MCP_GATEWAY_URLS", "").split(","):
        u = u.strip()
        if u:
            bases.append(u if u.endswith("/") else u + "/")
    return json.dumps(bases)


def _context_facts(trace, data, family):
    """The rule facts of the request as it will be sent (CT27 / CT28): `_core.context_facts`, the function the
    embedded runtime calls too. Returns (JSON text for the engine, parsed facts) or (None, None) when they cannot be
    had (no rule on a fact then fires). `trace.ctx_withheld` is the tool gate's withheld keys, None without a gate in
    force (nothing is ungranted)."""
    try:
        withheld = getattr(trace, "ctx_withheld", None)
        text = _core.context_facts(family, json.dumps(data, separators=(",", ":"), ensure_ascii=False),
                                   "" if withheld is None else json.dumps(list(withheld)),
                                   _mcp_gateway_urls_json() if family == "openai_responses" else "")
        return text, json.loads(text)
    except Exception as e:
        logger.debug("context facts not computed: %s", type(e).__name__)
        return None, None


def _context_detail(facts):
    """The runaway_guard step's context detail: the kind counts, and the content-free `tool_output_ungranted` record
    (one count per tool slot, by tool name) when a tool output is ungranted. Same keys as the embedded runtime's."""
    if not facts:
        return {}
    out = {"context": facts.get("kinds") or {}}
    if int(facts.get("document_binary") or 0):
        out["document_binary"] = int(facts["document_binary"])
    n = int(facts.get("tool_outputs_ungranted") or 0)
    if n:
        out["tool_output_ungranted"] = {"count": n, "tools": facts.get("ungranted_tools") or {}}
    return out


def _guard_family(path):
    """The cc_shape family the guard reads a request of this path as (CT18, RA38)."""
    if _is_chat_call(path):
        return "openai_chat"
    return "openai_responses" if _responses_route("POST", path) in ("create", "compact") else "anthropic"


def _guard_step(trace, run_ctx, conv, data, usage_meta, transformed=True, quota=None, family="anthropic"):
    """The guard's checks for one request, as the cache_check and runaway_guard trace steps. Returns the Decision,
    or None when skipped or failed. Fail open: an error is an error step and the request is forwarded unchanged.
    `transformed` False (compression failed: the original body is forwarded, `data` may be half-rewritten) takes no
    fingerprint, so this request's cache check is skipped and the conversation's next request is treated as cold.
    `quota`: the builtin.workspace_quota input (C3 R3 SO9); a failed check with one sets usage_meta["quota_error"]
    (the caller applies cost_rules_fail to it). `family`: `openai_chat` reads the tool results of an OpenAI chat body
    (CT18)."""
    if run_ctx is not None and run_ctx.counted and isinstance(data, dict):
        _flight_note(trace, "note_request", data, family, run_ctx.run_id)
        _guard_results(run_ctx.run_id, data, run_ctx.parent_run_id or run_ctx.run_id, family, trace.request_id, trace)
    if not GUARD_ENABLED or run_ctx is None or not run_ctx.counted or not isinstance(data, dict):
        why = ("guard off (CC_PROXY_GUARD=0)" if not GUARD_ENABLED else "request not linked to a run"
               if run_ctx is None else "not counted (count_tokens)" if not run_ctx.counted else "request not parsed")
        for comp in ("cache_check", "runaway_guard"):
            _trace_safe(trace, comp, lambda c=comp: trace.step(c, "skipped", why))
        return None
    t0 = time.perf_counter()
    try:
        root = run_ctx.parent_run_id or run_ctx.run_id
        policy = getattr(trace, "policy", None) if isinstance(getattr(trace, "policy", None), dict) else {}
        client = str(policy.get("client") or "")
        usage_meta.update(root_run_id=root, conv=conv, client=client)
        # Taken from the request as it will be sent (after compression); committed when its usage arrives.
        usage_meta["guard_fp"] = fingerprint(data) if transformed else None  # history: guard.history_digests
        if run_ctx.parent_run_id:
            _remote_slots(root)  # C3 R3: other replicas' in-flight subagent requests count against the limit
        ctx_text, ctx_facts = _context_facts(trace, data, family)
        d = guard.check(GuardRequest(
            run_id=run_ctx.run_id, root_run_id=root, turn_seq=run_ctx.turn_seq, conv=conv,
            model=str(data.get("model") or ""), body_bytes=int(usage_meta.get("request_bytes_sent") or 0),
            request_id=trace.request_id, fingerprint=usage_meta.get("guard_fp"),
            tool_use_id=(run_ctx.tool_use_id or "") if run_ctx.parent_run_id else "",
            # new_turn: a new turn was placed (false on a retried prompt; a subagent's first request only) —
            # switch_model / add_note rules only act on such requests
            client=client, starts_turn=bool(run_ctx.new_turn),
            subagent_type=str(getattr(run_ctx, "agent_type", "") or "") if run_ctx.parent_run_id else "",
            # the identity's workspace ("" in local mode): a restored conversation is keyed by it (CR17)
            workspace=str(usage_meta.get("workspace") or ""),
            context=ctx_text,
            body=data, quota=quota))  # read in place by the engine; rule edits are applied afterwards by _rule_edits
        usage_meta["guard_at"] = d.at  # the request's start on the guard clock: TTL evidence measures idle from here
        ms = (time.perf_counter() - t0) * 1000
        runaway = dict(d.runaway)
        extra = _context_detail(ctx_facts)
        if extra:
            runaway["detail"] = {**(runaway.get("detail") or {}), **extra}
        steps = (("cache_check", d.cache), ("runaway_guard", runaway))
        events = d.events
    except Exception as e:
        logger.warning("guard check failed, forwarding normally: %s", type(e).__name__)
        if quota is not None:
            usage_meta["quota_error"] = True
        for k in ("conv", "guard_fp"):  # no cache state from a request the guard did not check
            usage_meta.pop(k, None)
        _trace_safe(trace, "runaway_guard", trace.error, "runaway_guard", e, "guard failed; forwarded normally")
        return None
    for comp, step in steps:
        _trace_safe(trace, comp, lambda c=comp, s=step: trace.step(c, s["action"], s["note"], duration_ms=ms / 2,
                                                                  detail=s.get("detail") or {}))
    _emit_guard_events(events)
    return d


# ── Stale-result truncation (CC_STALE_TRUNCATE=off|shadow|on, default off; plan 2026-11-04-stale-result-truncation) ──
# The decision, marker, cost gate, caps and ledger are Rust (cc-rules stale.rs through _core.StaleTruncator); this
# only reads the cache signal, hands the request over, applies the returned ops and maps a block to the response.
STALE = pipeline_steps.stale_settings(os.environ)
STALE_TRUNCATOR = pipeline_steps.make_stale_truncator() if STALE["mode"] != "off" else None
_stale_months_loaded = set()


def _stale_month_load(workspace, now):
    """The workspace's month row from the database, once per month and workspace (a restart keeps the counter)."""
    key = (workspace, time.strftime("%Y-%m", time.gmtime(now)))
    if key in _stale_months_loaded or pg_sink is None:
        _stale_months_loaded.add(key)
        return
    _stale_months_loaded.add(key)
    try:
        with pg_sink._pool.connection(timeout=1.0) as conn:
            row = conn.execute("SELECT extra_usd, warned, capped FROM cc_stale_truncate_month "
                               "WHERE workspace_id = %s AND month = %s", (workspace, key[1])).fetchone()
        if row:
            STALE_TRUNCATOR.load_month(workspace, key[1], float(row[0]), bool(row[1]), bool(row[2]))
    except Exception as e:
        logger.debug("stale truncation month not loaded: %s", type(e).__name__)


def _stale_month_save(workspace, now):
    """Write the workspace's running month (additive counter row). Fail open."""
    if pg_sink is None:
        return
    try:
        m = STALE_TRUNCATOR.month(workspace, now)
        with pg_sink._pool.connection(timeout=1.0) as conn:
            conn.execute("INSERT INTO cc_stale_truncate_month (workspace_id, month, extra_usd, warned, capped, updated_at) "
                         "VALUES (%s, %s, %s, %s, %s, NOW()) ON CONFLICT (workspace_id, month) DO UPDATE SET "
                         "extra_usd = EXCLUDED.extra_usd, warned = EXCLUDED.warned, capped = EXCLUDED.capped, "
                         "updated_at = NOW()", (workspace, m["month"], m["used_usd"], m["warned"], m["capped"]))
    except Exception as e:
        logger.debug("stale truncation month not saved: %s", type(e).__name__)


_QUALITY_GATE = None
_QUALITY_GATE_LOCK = threading.Lock()


def _quality_gate():
    """The quality monitor of the stale step (canary, rework signals, off-switch), made once; None when the feature
    is off or CC_QUALITY_MONITOR=off. Needs the database for the persisted switch; without one it is in memory."""
    global _QUALITY_GATE
    if STALE["mode"] == "off" or _capabilities.check_feature("quality-monitor") is not None:  # excluded: no gate, no thread
        return None
    with _QUALITY_GATE_LOCK:
        if _QUALITY_GATE is None or _QUALITY_GATE.mode != STALE["mode"]:
            from context_compiler.quality_monitor import QualityGate
            connect = (lambda: pg_sink._pool.connection(timeout=2.0)) if getattr(pg_sink, "_pool", None) is not None else None
            g = QualityGate(STALE["mode"], os.environ, connect=connect, sink=pg_sink,
                            emit_event=lambda ev: _emit_guard_events([{**ev, "run_id": None, "root_run_id": None,
                                                                       "request_id": None}]))
            _QUALITY_GATE = g
            g.start()
    return _QUALITY_GATE if _QUALITY_GATE.cfg["monitor"] else None


def _quality_cost(meta, mapped):
    """The finished request's price-weighted cost units to its arm's window row. Fail open."""
    try:
        arm = (meta or {}).get("quality_arm")
        if arm and _QUALITY_GATE is not None:
            _QUALITY_GATE.record_cost(str(meta.get("workspace") or ""), str(meta.get("run_id") or ""), arm, mapped)
    except Exception as e:
        logger.debug("quality cost not recorded: %s", type(e).__name__)


def _stale_truncate(trace, data, body, run_ctx, conv, usage_meta, path, transformed):
    """The stale_truncate step for one Anthropic Messages request, before the guard fingerprints it. Returns
    (bytes to forward, blocked): `blocked` True = the caller refuses the request (risk mode block). Fail open: any
    failure of the step forwards the request as it was (warn semantics) and records an error step."""
    if STALE["mode"] == "off" or STALE_TRUNCATOR is None or not isinstance(data, dict) or not _is_messages_call(path):
        return body, False
    # capabilities: feature:stale-truncate off -> the step does nothing and writes nothing. Without the quality monitor
    # (feature:quality-monitor off) its off-switch is gone, so the step does not run either.
    if _capabilities.check_feature("stale-truncate") is not None or _capabilities.check_feature("quality-monitor") is not None:
        return body, False
    if not transformed:
        _trace_safe(trace, "stale_truncate", lambda: trace.step("stale_truncate", "skipped", "request not transformed"))
        return body, False
    try:
        now = time.time()
        ws = str(usage_meta.get("workspace") or "")
        signal = None
        if conv:  # the cache guard is the one judge of warm and cold (cc-rules cache_guard)
            try:
                signal = CACHE_GUARD.stale_signal(f"{ws}/{conv}", data)
            except Exception as e:
                logger.debug("stale cache signal unavailable: %s", type(e).__name__)
        gate = _quality_gate()
        arm = gate.arm(ws, conv or "") if gate is not None else None
        settings = STALE
        hook = None
        if gate is not None:
            eff = gate.effective(arm)  # Rust: off when tripped, state unreadable, or a canary conversation (mode on)
            if arm:
                usage_meta["quality_arm"] = arm
            if eff == "off":
                why = "canary arm" if arm == "CANARY" else ("switched off (tripped)" if gate.tripped() else "switch state unreadable")
                obs = gate.observe(data, conv or "", ws, run_ctx.run_id if run_ctx else "", arm, []) if arm == "CANARY" else {}
                _trace_safe(trace, "stale_truncate", lambda: trace.step(
                    "stale_truncate", "skipped", why, detail={"arm": arm, "quality": obs, "reason": why}))
                return body, False
            settings = {**STALE, "mode": eff}
            run_id = run_ctx.run_id if run_ctx else ""

            def hook(rep, _arm=arm, _run=run_id):
                ids = [c.get("id") for c in rep.get("cuts") or () if c.get("kind") == "tool_result" and c.get("id")]
                return {"arm": _arm, "quality": gate.observe(data, conv or "", ws, _run, _arm, ids)}
        if STALE["mode"] == "on":
            _stale_month_load(ws, now)
        rep = pipeline_steps.stale_truncate_step(trace, STALE_TRUNCATOR, settings, signal, data, conv or "", ws, now,
                                                 detail_hook=hook)
    except BaseException as e:  # a pyo3 PanicException is a BaseException
        if not _recoverable(e):
            raise
        logger.warning("stale truncation failed, forwarding unchanged: %s", type(e).__name__)
        _trace_safe(trace, "stale_truncate", trace.error, "stale_truncate", e, "stale truncation failed; forwarded unchanged")
        fresh = json.loads(body)  # `data` may be half-edited: it must describe the bytes forwarded
        data.clear()
        data.update(fresh)
        return body, False
    if rep.get("block"):
        return body, True
    if rep.get("alert"):
        _stale_month_alert(rep["alert"], run_ctx, trace.request_id, rep.get("month_used_usd") or 0.0)
    if rep.get("action") == "applied" and rep.get("ops"):
        try:
            new = _dump_body(data)
        except Exception as e:
            logger.warning("stale truncation not serialised, forwarding the original: %s", type(e).__name__)
            return body, False
        usage_meta["request_bytes_sent"] = len(new)
        if rep.get("month_used_usd") is not None:
            _stale_month_save(str(usage_meta.get("workspace") or ""), time.time())
        return new, False
    return body, False


def _stale_month_alert(code, run_ctx, request_id, used):
    """The monthly extra-cost cap alert, through the guard events (cc_guard_events and the live feed)."""
    _emit_guard_events([{"run_id": run_ctx.run_id if run_ctx else None,
                         "root_run_id": (run_ctx.parent_run_id or run_ctx.run_id) if run_ctx else None,
                         "request_id": request_id, "kind": "stale_truncate_budget", "action": "warn",
                         "message": pipeline_steps.STALE_MONTH_ALERTS.get(code, code), "usd": round(float(used), 6)}])



# ── Compression shadow (CC_COMPRESSION_SHADOW=off|sample|all, default off; plan 2026-11-05-compression-shadow) ──
# Records what each technique WOULD have saved per content sub-kind, counts only. It never changes a request or a
# response: the final bytes are handed to a bounded worker thread (Rust analyses them there), nothing waits for it.
_SHADOW = None
_SHADOW_LOCK = threading.Lock()


def _shadow_recorder():
    """The recorder, made once (reads the environment then); None if it could not be made."""
    global _SHADOW
    if _SHADOW is None:
        with _SHADOW_LOCK:
            if _SHADOW is None:
                try:
                    _SHADOW = compression_shadow_mod.ShadowRecorder(os.environ, pg_sink)
                except Exception as e:
                    logger.warning("compression shadow not started: %s", type(e).__name__)
                    _SHADOW = False
    return _SHADOW or None


def _shadow_signal(conv, data, usage_meta, path, parse_error):
    """Whether this request is shadowed, and if so the cache signal BEFORE the guard commits the request (the one
    request-thread cost, only for sampled requests). Returns None when not shadowed. Never raises."""
    try:
        if os.environ.get("CC_COMPRESSION_SHADOW", "off").strip().lower() in ("", "off"):
            return None
        if _capabilities.check_feature("compression-shadow") is not None:  # capabilities: excluded -> no analysis, no rows
            return None
        rec = _shadow_recorder()
        if rec is None or parse_error is not None or not isinstance(data, dict) or not _is_messages_call(path):
            return None
        ws = str(usage_meta.get("workspace") or "")
        if not rec.selected(f"{ws}/{conv}" if conv else ""):
            return None
        sig = {}
        if conv:
            try:
                sig = CACHE_GUARD.stale_signal(f"{ws}/{conv}", data) or {}
            except Exception as e:
                logger.debug("shadow cache signal unavailable: %s", type(e).__name__)
        return {"signal": sig, "workspace": ws}
    except BaseException as e:  # a pyo3 PanicException is a BaseException
        if not _recoverable(e):
            raise
        logger.debug("compression shadow signal failed: %s", type(e).__name__)
        return None


def _shadow_submit(shadow, body):
    """Hand the final forwarded bytes to the worker. Never blocks, never raises."""
    try:
        if shadow is not None and _SHADOW:
            _SHADOW.submit(body, shadow["workspace"], shadow["signal"])
    except BaseException as e:
        if not _recoverable(e):
            raise
        logger.debug("compression shadow not submitted: %s", type(e).__name__)


def _revert_safe(redact_pii, vault, mod_decision):
    """True when compression changed nothing a privacy control is responsible for: no PII redaction or vault token,
    no moderation. Only then may the cache guard send the pre-compression bytes (a cache saving never weakens a
    privacy control). Conservative: any doubt is False."""
    try:
        minted = vault.minted() if vault is not None else 0
    except Exception:
        return False
    return not redact_pii and not minted and mod_decision is None


def _cache_miss_record(o, run_ctx, trace, conv, model, workspace=""):
    """The compact content-free row of cc_cache_misses, and the guard event (the alert) above the threshold."""
    root = (run_ctx.parent_run_id or run_ctx.run_id) if run_ctx is not None else None
    run_id = run_ctx.run_id if run_ctx is not None else None
    try:
        if pg_sink is not None and hasattr(pg_sink, "emit_cache_miss"):
            pg_sink.emit_cache_miss(o.row(run_id, root, trace.request_id, conv or "", model))
        if o.get("alert") or o.blocked:
            usd = o.get("est_usd")
            _emit_guard_events([{
                "run_id": run_id, "root_run_id": root, "request_id": trace.request_id, "kind": "cache_miss",
                "action": "block" if o.blocked else "warn", "usd": float(usd or 0.0), "workspace": workspace,
                "message": o.note}])
    except Exception as e:
        logger.debug("cache miss not recorded: %s", type(e).__name__)


def _cache_guard_step(trace, run_ctx, conv, body, orig_body, usage_meta, headers, can_revert):
    """The cache-miss guard for the request about to be forwarded. Returns (body, blocked outcome or None). The
    outcome is Rust's (cc_rules::cache_guard); a revert sends the pre-compression bytes. Fail open."""
    workspace = str(usage_meta.get("workspace") or "")
    key = f"{workspace}/{conv}" if conv else ""
    if not key or _capabilities.check_feature("cache-guard") is not None:  # capabilities: excluded -> no check, no record
        return body, None
    o = CACHE_GUARD.check(key, body, orig_body, cache_guard_mod.confirmed(headers), bool(can_revert))
    if o is None:
        _trace_safe(trace, "cache_guard", lambda: trace.step("cache_guard", "error", "cache guard failed; forwarded normally"))
        return body, None
    usage_meta["cache_conv"] = key
    if o.revert:
        body = orig_body
        usage_meta["request_bytes_sent"] = len(body)
        try:  # the runaway guard's own fingerprint follows the bytes that go out
            usage_meta["guard_fp"] = fingerprint(json.loads(body))
        except Exception:
            pass
    if not o.predicted and o.get("action") != "off":
        CACHE_GUARD.commit(key)
        return body, None
    model = str(usage_meta.get("model") or "")
    _trace_safe(trace, "cache_guard", lambda: trace.step("cache_guard", o.step_action, o.note, detail=o.detail()))
    if o.get("action") == "off":
        CACHE_GUARD.commit(key)
        return body, None
    _cache_miss_record(o, run_ctx, trace, conv, model, workspace)
    if o.blocked:
        usage_meta.pop("cache_conv", None)
        return body, o
    CACHE_GUARD.commit(key)
    return body, None


def _cache_guard_usage(meta, mapped, trace=None):
    """A response's usage to the cache guard: stores the real prefix size and records a miss it did not predict."""
    key = (meta or {}).get("cache_conv")
    if not key or _capabilities.check_feature("cache-guard") is not None:
        return
    o = CACHE_GUARD.observe_usage(key, str(meta.get("model") or ""), mapped.get("cache_read_tokens"),
                                  mapped.get("cache_write_tokens"), mapped.get("cache_write_1h_tokens"))
    if not o:
        return
    out = cache_guard_mod.Outcome({**o, "predicted": True, "action": "observed"})
    if trace is not None:
        trace.usage_detail["cache_miss_unknown"] = {"prefix_tokens": o.get("prefix_tokens"), "est_usd": o.get("est_usd")}
    try:
        if pg_sink is not None and hasattr(pg_sink, "emit_cache_miss"):
            pg_sink.emit_cache_miss(out.row(meta.get("run_id"), meta.get("root_run_id") or meta.get("run_id"),
                                            meta.get("request_id"), meta.get("conv") or "",
                                            str(meta.get("model") or "")))
    except Exception as e:
        logger.debug("unknown cache miss not recorded: %s", type(e).__name__)


#: Outcome of a compress_more edit in the proxy: compression already ran (before the guard, which checks the request
#: as it will be sent) and ContextInterceptor has no per-request level, so the level is not applied.
COMPRESS_MORE_SKIPPED = "skipped: compressor has no level"


def _applies(outcome):
    """An edit with this outcome changes the body: `done`, or `done (turn)` (a turn-start edit kept for the turn)."""
    return outcome in ("done", "done (turn)")


def _set_action_outcome(decision, rule_id, index, outcome):
    """Record an action's final outcome on its firing (enforced), as the dashboard shows it."""
    for f in decision.firings:
        if f.get("rule_id") == rule_id and f.get("mode") == "enforce":
            oc = f.get("action_outcomes") or []
            if 0 <= index < len(oc):
                oc[index] = outcome
            return


def _edits_failed(run_ctx):
    """A turn start's edits could not be applied: the engine drops their turn-sticky copy, so the turn's loop
    requests are not changed either (the turn start went out unchanged). Never raises."""
    if run_ctx is None or not run_ctx.new_turn:
        return
    try:
        guard.edits_failed(run_ctx.run_id, run_ctx.turn_seq)
    except Exception as e:
        logger.debug("guard edits_failed not recorded: %s", type(e).__name__)


def _rule_edits(trace, decision, data, body, usage_meta, transformed, run_ctx=None):
    """Apply the Decision's request edits (rules: switch_model, cap_max_tokens, ...) and return the bytes to forward.
    The edits were planned by the engine; the dict is changed in place (the compressed `data`, or the original body
    re-parsed when compression failed). Fail open: on any error the original bytes are forwarded unchanged and an
    error step is recorded. A request without done edits (e.g. only warnings) keeps its exact bytes."""
    edits = decision.edits
    if not any(_applies(e.get("outcome")) for e in edits):
        return body
    for e in edits:
        if e.get("action") == "compress_more" and e.get("outcome") == "done":
            e["outcome"] = COMPRESS_MORE_SKIPPED
            _set_action_outcome(decision, e.get("rule_id"), int(e.get("action_index") or 0), COMPRESS_MORE_SKIPPED)
    if not any(_applies(e.get("outcome")) for e in edits):
        _trace_safe(trace, "rule_actions", lambda: trace.step(
            "rule_actions", "skipped", f"rule compress_more {COMPRESS_MORE_SKIPPED}"))
        return body
    t0 = time.perf_counter()
    try:
        target = data if transformed else json.loads(body)
        outcomes = guard.apply_edits(target, edits)
        applied = []
        for e, (rule_id, oc) in zip(edits, outcomes):
            if _applies(e.get("outcome")) and oc != e.get("outcome"):
                e["outcome"] = oc
                _set_action_outcome(decision, rule_id, int(e.get("action_index") or 0), oc)
            if _applies(oc):
                applied.append(e)
        if not applied:
            failed = [oc for _, oc in outcomes if oc.startswith("failed")]
            if failed:
                _edits_failed(run_ctx)
            _trace_safe(trace, "rule_actions", lambda: trace.step(
                "rule_actions", "error" if failed else "skipped",
                "rule edits not applied" + (f" ({failed[0]}); forwarded unchanged" if failed else "")))
            return body
        new = json.dumps(target, separators=(",", ":"), ensure_ascii=False).encode()
    except Exception as e:
        logger.warning("rule edits failed, forwarding unchanged: %s", type(e).__name__)
        for x in edits:
            if _applies(x.get("outcome")):
                x["outcome"] = f"failed: {type(e).__name__}"
                _set_action_outcome(decision, x.get("rule_id"), int(x.get("action_index") or 0), x["outcome"])
        _edits_failed(run_ctx)
        _trace_safe(trace, "rule_actions", trace.error, "rule_actions", e, "rule edits failed; forwarded unchanged")
        return body
    usage_meta["request_bytes_sent"] = len(new)
    if isinstance(target.get("model"), str) and target["model"]:
        usage_meta["model"] = target["model"]  # priced and recorded as the model actually called
    if usage_meta.get("guard_fp") is not None:
        try:  # the conversation's cache state is what was actually sent
            usage_meta["guard_fp"] = fingerprint(target)
        except Exception:
            usage_meta["guard_fp"] = None
    note = "; ".join(f"{e['action']}" + (f" → {e['value']}" if e["action"] == "switch_model" else "")
                     + f" (rule {e['rule_id']})" for e in applied)
    _trace_safe(trace, "rule_actions", lambda: trace.step(
        "rule_actions", "applied", f"rule edits: {note}", duration_ms=(time.perf_counter() - t0) * 1000,
        detail={"edits": [{k: e.get(k) for k in ("rule_id", "action", "field", "value", "outcome")} for e in edits]}))
    return new


def _drop_edits(decision):
    """The request is not forwarded (a throttle blocked it): its edits did not happen."""
    for e in decision.edits:
        if _applies(e.get("outcome")):
            e["outcome"] = "overridden"
            _set_action_outcome(decision, e.get("rule_id"), int(e.get("action_index") or 0), "overridden")


def _rule_wait(trace, decision, run_ctx, request_id, usage_meta=None):
    """Throttle rules: sleep the Decision's wait, then (a subagent request queued for a slot) poll until a slot frees
    or the rule's wait budget is spent. Runs with no lock held; never longer than ~60 s. Returns the block message
    when a rule's `over: block` applies, else None. Fail open: an error forwards the request."""
    if not decision.wait_ms and not decision.slot_wait:
        return None
    t0 = time.monotonic()
    root = run_ctx.parent_run_id or run_ctx.run_id
    over = None
    try:
        if decision.wait_ms:
            time.sleep(min(int(decision.wait_ms), 60_000) / 1000)
        end = t0 + 60  # total wait (delay + slot queue) never exceeds 60 s
        while decision.slot_wait:
            _remote_slots(root)  # C3 R3: the other replicas' in-flight subagent requests, fresh for each poll
            p = guard.slot_wait(run_ctx.run_id, root, request_id)
            left = end - time.monotonic()
            if p.get("state") != "wait" or left <= 0:
                over = p if p.get("state") == "over" else None
                break
            time.sleep(min(max(1, min(int(p.get("wait_ms") or 100), 1000)) / 1000, max(0.0, left)))
    except Exception as e:
        logger.warning("rule wait failed, forwarding: %s", type(e).__name__)
        _trace_safe(trace, "rule_actions", trace.error, "rule_actions", e, "rule wait failed; forwarded")
        return None
    ms = (time.monotonic() - t0) * 1000
    if usage_meta is not None and usage_meta.get("guard_at"):
        # the request starts upstream after the wait: TTL evidence measures idle from there
        usage_meta["guard_at"] = float(usage_meta["guard_at"]) + ms / 1000
    notes = "; ".join(f"{n['action']} {n['outcome']} (rule {n['rule_id']})" for n in decision.throttle)
    if over is not None:
        blocked = over.get("over") == "block"
        _set_action_outcome(decision, over.get("rule_id"), _throttle_index(decision, over.get("rule_id")),
                            f"over: {over.get('over')}")
        _emit_guard_events([{"run_id": run_ctx.run_id, "root_run_id": root, "request_id": request_id,
                             "kind": over.get("rule_id") or "", "action": "block" if blocked else "warn",
                             "message": over.get("message") or "", "usd": 0.0}])
        _trace_safe(trace, "rule_actions", lambda: trace.step(
            "rule_actions", "blocked" if blocked else "warned", over.get("message") or "", duration_ms=ms,
            detail={"throttle": decision.throttle, "waited_ms": round(ms)}))
        return over.get("message") if blocked else None
    _trace_safe(trace, "rule_actions", lambda: trace.step(
        "rule_actions", "applied", f"throttled {ms / 1000:.1f} s: {notes}", duration_ms=ms,
        detail={"throttle": decision.throttle, "waited_ms": round(ms)}))
    return None


def _throttle_index(decision, rule_id):
    """Index of a rule's max_concurrent_subagents action in its firing."""
    for f in decision.firings:
        if f.get("rule_id") == rule_id:
            for i, a in enumerate(f.get("actions") or []):
                if isinstance(a, dict) and a.get("action") == "max_concurrent_subagents":
                    return i
    return -1


def _guard_request_done(slot):
    """Release the request's subagent slot (every completion path; see CCProxyHandler.do_POST). Never raises."""
    if not slot:
        return
    try:
        guard.request_done(*slot)
    except Exception as e:
        logger.debug("guard request_done failed: %s", type(e).__name__)


def _system_prefix(system):
    """Start of the system prompt, for client detection."""
    if isinstance(system, str):
        return system[:400]
    if isinstance(system, list):
        for b in system:
            if isinstance(b, dict) and b.get("type") == "text":
                return str(b.get("text", ""))[:400]
    return ""


_CLIENT_ROUTES = ("/v1/messages", "/v1/responses")


def _client_route(path):
    """The request path as client profiles match it: no query string, no trailing slash (`/` stays `/`)."""
    p = str(path or "").split("?", 1)[0].split("#", 1)[0]
    return p.rstrip("/") or "/"


def _client_resolution(path, headers):
    """Client profile resolution (Task 4a) for /v1/messages and /v1/responses, else None. `applied` is True when a
    profile matched (explicit|route|user_agent), or on a default when the operator file defines `default_client`.
    No token-to-client binding or workspace ceiling exists yet: explicit_client and ceiling are None. Never raises."""
    route = _client_route(path)
    if route not in _CLIENT_ROUTES:
        return None
    try:
        ua = ""
        for k, v in headers or ():
            if str(k).lower() == "user-agent":
                ua = str(v)
                break
        _client_profiles.reload_if_changed()
        res = _client_profiles.resolve(route, ua)
        res["applied"] = res.get("matched_by") != "default" or _client_profiles.has_operator_default()
        return res
    except Exception as e:
        logger.warning("client profile not resolved (non-fatal): %s", type(e).__name__)
        return None


def _clients_status():
    """/__cc_status.clients: the table's digest, profile count, whether an operator default applies, the last load's
    content-free audit. No profile text or values."""
    try:
        eff = _client_profiles.effective()
        return {"digest": eff.get("digest"), "profiles": len(eff.get("clients") or {}),
                "default_applied": _client_profiles.has_operator_default(), "last_audit": _client_profiles.last_audit()}
    except Exception as e:
        return {"digest": None, "profiles": 0, "default_applied": False, "last_audit": None,
                "error": type(e).__name__}


def _policy_step(trace, data, path, headers):
    """Resolve provider/client policy once per request and record it as the first step.
    `data` may be None (unparseable body): provider/client then come from path and headers."""
    _REQ_DEBUG_LOG.set(True)  # reset first: an early return never leaves the previous request's value (keep-alive)
    _privacy_mode.CURRENT_CLIENT_FLOOR.set(None)  # same for the client profile's privacy mode floor
    _set_unknown_items_scope(None, None)  # and the unknown-items policy (W20): refuse until the profile is known
    t0 = time.perf_counter()
    try:
        data = data if isinstance(data, dict) else {}
        policy = resolve_policy(str(data.get("model") or ""), path, headers, _system_prefix(data.get("system")),
                                POLICY_OVERRIDES)
    except Exception as e:
        trace.error("provider_policy", e, "policy resolution failed; defaults used")
        return None
    res = _client_resolution(path, headers)
    application = (getattr(trace, "identity", None) or {}).get("application")
    if application is not None:
        res = _client_profiles.resolve(_client_route(path), "", application["client_profile"])
        if res.get("client") != application["client_profile"]:
            raise RuntimeError("registered application profile unavailable")
        res["applied"] = True
        trace.step("application", "configured", application["application_id"], detail=application)
    # per request: {client, matched_by, profile, applied}; None off the two routes. Recorded beside the legacy
    # policy["client"], never in place of it (vaults, PII fallback and rules keep reading the legacy client).
    trace.client_resolution = res
    _set_unknown_items_scope(res, headers)
    profile_headers = headers if hasattr(headers, "get") else {}
    trace.client_capability_headers = {"user-agent": profile_headers.get("User-Agent", profile_headers.get("user-agent", ""))}
    _REQ_DEBUG_LOG.set(_client_limits(trace)["debug_logs"])  # every request sets it (keep-alive threads reuse it)
    _set_request_privacy_floor(trace)
    trace.policy = policy
    trace.step("provider_policy", "applied", f"{policy.get('provider')}+{policy.get('client')}",
               duration_ms=(time.perf_counter() - t0) * 1000, detail=policy)
    return policy


def _set_unknown_items_scope(res, headers):
    """Decision W20: this thread's unknown-items policy for the request (the matched profile's `unknown_items`, the
    Rust resolver already applied the built-in default and the CC_UNKNOWN_ITEMS=refuse kill switch). Set on every
    request (keep-alive threads reuse the thread); `refuse` when no profile applies or anything fails."""
    fn = getattr(_core, "shape_unknown_items_scope", None)
    if not callable(fn):
        return
    policy, client, ua = "refuse", "", ""
    try:
        if isinstance(res, dict) and res.get("applied") is not False:
            policy = str(res.get("unknown_items") or "refuse")
            client = str(res.get("client") or "")
        pairs = headers.items() if hasattr(headers, "items") else (headers or ())
        ua = next((str(v) for k, v in pairs if str(k).lower() == "user-agent"), "")
    except Exception:
        policy = "refuse"
    try:
        fn(policy, client, ua)
    except Exception:
        try:
            fn("refuse", "", "")
        except Exception:
            pass


def _unknown_items_status():
    """/__cc_status.unknown_items: unknown Responses item type tokens seen (type, direction, action, client, client
    version, count, first and last seen) and first sightings of client versions. Ids and tokens only, never content."""
    fn = getattr(_core, "shape_unknown_items_status", None)
    if not callable(fn):
        return {"items": [], "versions": [], "kill_switch": False, "error": "stale_core"}
    try:
        return json.loads(fn())
    except Exception as e:
        return {"items": [], "versions": [], "kill_switch": False, "error": type(e).__name__}


def _set_request_privacy_floor(trace):
    """The matched client profile's privacy mode, as this request's floor (privacy_mode.current_mode takes the
    strictest of it and the workspace's mode, so it only tightens). Set on every request (keep-alive threads reuse
    the context); None when no profile applies or it sets none."""
    _privacy_mode.CURRENT_CLIENT_FLOOR.set(_privacy_mode.client_floor_of(trace))


_NO_CLIENT_LIMITS = {"level_cap": None, "store_content": True, "debug_logs": True, "prompt_scoring": True,
                     "tools_denied": False, "additional_tools_denied": False}


def _client_limits(trace):
    """The request's limits: the client profile's (below), ANDed with what this request's workspace turned off on
    the Protection screen (protection_settings.workspace_limits: cached, narrow-only; never turns anything on)."""
    lim = _client_profile_limits(trace)
    try:
        from context_compiler import protection_settings as _pset
        off = _pset.workspace_limits(_trace_workspace(trace))
    except Exception:
        off = {}
    return {**lim, **off} if off else lim


def _client_profile_limits(trace):
    """Task 4b: what this request's client profile narrows, only when `trace.client_resolution.applied`. Narrow-only:
    each value is ANDed with (or, for the level, min'd against) the install's own setting by the caller, so a profile
    never turns on what the install has off. Safety scanning, the vault and budgets are never read from a profile."""
    res = getattr(trace, "client_resolution", None)
    if not (isinstance(res, dict) and res.get("applied") and isinstance(res.get("profile"), dict)):
        return _NO_CLIENT_LIMITS
    p = res["profile"]
    tools = p.get("tools") if isinstance(p.get("tools"), dict) else {}
    level = p.get("level")
    # The profile's protection level (computed by the core: protection_levels; the raw object is read too, so a value
    # can only ever add an `off`). `off` here tightens; nothing in a profile turns content storage or debug logs on.
    lv = res.get("protection_levels") if isinstance(res.get("protection_levels"), dict) else {}
    raw = p.get("protection") if isinstance(p.get("protection"), dict) else {}
    off = lambda k: lv.get(k) == "off" or raw.get(k) == "off"  # noqa: E731
    return {"level_cap": level if level in ("O0", "O1", "O2", "O3") else None,
            "store_content": p.get("content_storage") is True and not off("content_storage"),
            "debug_logs": p.get("debug_logs") is True and not off("debug_logs"),
            "prompt_scoring": p.get("prompt_scoring") in ("workspace", "on"),
            "tools_denied": tools.get("mode") == "deny_all",
            "additional_tools_denied": tools.get("additional_tools") == "deny_all"}


def _client_tools_denied(trace, data, path):
    """True when the profile denies every tool and the request carries some (`additional_tools` too on Responses)."""
    lim = _client_limits(trace)
    if isinstance(data, dict):
        servers = list(data.get("mcp_servers") or []) if isinstance(data.get("mcp_servers"), list) else []
        for field in ("tools", "additional_tools"):
            if isinstance(data.get(field), list):
                servers.extend(t for t in data[field] if isinstance(t, dict) and t.get("type") == "mcp")
        for server in servers:
            name = server.get("name", server.get("server_label", "")) if isinstance(server, dict) else ""
            endpoint = server.get("url", server.get("server_url")) if isinstance(server, dict) else None
            restriction = _client_profiles.capability("mcp", name, _client_route(path), getattr(trace, "client_capability_headers", {}),
                inline=True, endpoint=endpoint, gateway_bases=json.loads(_mcp_gateway_urls_json() or "[]"), workspace=_trace_workspace(trace), application_profile=((getattr(trace, "identity", None) or {}).get("application") or {}).get("client_profile"))
            if not restriction["allowed"]:
                return True
    if not isinstance(data, dict) or not (lim["tools_denied"] or lim["additional_tools_denied"]):
        return False
    # mcp_servers is a tool field too (controller ruling): deny_all refuses it as well.
    if lim["tools_denied"] and any(data.get(k) for k in ("tools", "functions", "mcp_servers")):
        return True
    return (lim["additional_tools_denied"] and _client_route(path) == "/v1/responses"
            and bool(data.get("additional_tools")))


def _safety_overrides(policy):
    """Per-request (redact_pii, on_secrets) for `cc.intercept_value`, from the provider policy.

    None means "the interceptor's own setting" (redact PII unless the vault is on, block
    secrets). A rule only relaxes that when the policy explicitly turns it off — for
    Claude Code: no PII masking on Anthropic, secrets warned on instead of blocked. A
    missing or failed policy keeps the defaults. The shared interceptor is never changed.
    """
    rules = (policy or {}).get("rules") if isinstance(policy, dict) else None
    rules = rules if isinstance(rules, dict) else {}
    redact_pii = False if rules.get("pii_redaction") is False else None
    on_secrets = "warn" if rules.get("secrets_block") is False else None
    return redact_pii, on_secrets


def _trace_safe(trace, component, fn, *args):
    """Run a trace helper fail-open: a failure becomes that component's error step, never the request's."""
    try:
        fn(*args)
    except BaseException as e:  # a pyo3 PanicException is a BaseException
        if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
            raise
        trace.error(component, e, "trace step failed; request continued")


def _trace_prompt_scoring(trace, prompts, path):
    if prompts and prompt_scoring is not None:
        trace.step("prompt_scoring", "applied", "queued for scoring"
                   + (" + shadow ask-first" if PROMPT_CFG.ask_first == "shadow" else ""))
    else:
        trace.step("prompt_scoring", "skipped",
                   "prompt scoring off" if not PROMPT_CFG.enabled or prompt_scoring is None
                   else "not a Messages call" if not _is_messages_call(path)
                   else "prompt not extracted")


def _trace_ask_first(trace, prompts, has_tools, verdict, ms):
    if verdict is None:
        if not prompts:
            why = "prompt scoring off" if not PROMPT_CFG.enabled else "prompt not extracted"
        elif PROMPT_CFG.ask_first != "block":
            why = f"ask-first mode: {PROMPT_CFG.ask_first}"
        elif not has_tools:
            why = "no tools (side call)"
        else:
            why = "not a new human turn"
        trace.step("ask_first", "skipped", why, duration_ms=ms)
    elif verdict.action == "asked":
        trace.step("ask_first", "blocked",
                   f"asked {len(verdict.questions)} clarifying question(s) instead of calling the API",
                   duration_ms=ms)
    else:
        trace.step("ask_first", "passed", verdict.action, duration_ms=ms)


def _history_pieces(data):
    """The request's pieces in the order the compression loop below visits them, as
    (position, text). Positions must match the ones that loop passes to `is_new`/`mark`."""
    out = []
    system = data.get("system", "")
    if system and isinstance(system, str):
        out.append(("system", system))
    for i, msg in enumerate(data.get("messages", [])):
        content = msg.get("content", "")
        if isinstance(content, str) and content:
            out.append((f"m{i}", content))
        elif isinstance(content, list):
            for j, block in enumerate(content):
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and block.get("text"):
                    out.append((f"m{i}.{j}", block["text"]))
                elif block.get("type") == "tool_result":
                    tc = block.get("content", "")
                    if isinstance(tc, str) and tc:
                        out.append((f"m{i}.{j}", tc))
                    elif isinstance(tc, list):  # one piece: its text items (moderation remembers it, see there)
                        texts = [c["text"] for c in tc if isinstance(c, dict) and c.get("type") == "text"
                                 and isinstance(c.get("text"), str) and c["text"]]
                        if texts:
                            out.append((f"m{i}.{j}", "\n".join(texts)))
    return out


def _history_counts(trace, pieces):
    """New vs resent piece counts, folded into this request's usage_record step detail."""
    trace.usage_detail.update(pieces_new=pieces.new, pieces_resent=pieces.resent)  # merged: attachments add theirs


_CHAT_COMPLETIONS = re.compile(r"/v1/chat/completions$")


def _stream_usage(path, body, usage_meta, ident=None):
    """An OpenAI chat-completions stream that does not ask for usage (cc_rules::stream_usage decides), in either
    install mode: ask the provider for it (`stream_options.include_usage`) so the stream is recorded and charged.
    The usage-only chunk is then kept from the client (`usage_meta["strip_usage_chunk"]`), which sees the bytes it
    saw before, except for a verified inbound gateway (`ident["gateway_inbound"]`): the gateway gets the chunk, to
    log and reconcile the tokens. Returns the body to send; any failure sends the body unchanged."""
    if not _CHAT_COMPLETIONS.search((path or "").split("?", 1)[0].rstrip("/")):
        return body
    try:
        # only the stream_options bytes change; every other byte is the client's (cc_rules::stream_usage)
        new = _core.rules_stream_usage_add(bytes(body))
        if new is None:
            return body
        new = bytes(new)
    except BaseException as e:  # a pyo3 PanicException is a BaseException
        if not _recoverable(e):
            raise
        logger.warning("stream usage not requested (non-fatal): %s", type(e).__name__)
        return body
    usage_meta["strip_usage_chunk"] = not (ident or {}).get("gateway_inbound")
    usage_meta["request_bytes_sent"] = len(new)
    return new


def _auto_cache(trace, policy, body, path, usage_meta):
    """Auto cache (cc-policy::auto_cache): the bytes to forward, with cache_control breakpoints added when the policy
    is on and the client set none. Fail open: on any error the bytes are forwarded unchanged with an error step."""
    try:
        new = pipeline_steps.auto_cache_step(trace, policy, body, str(usage_meta.get("model") or ""),
                                             _is_messages_call(path))
    except BaseException as e:  # a pyo3 PanicException is a BaseException
        if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
            raise
        trace.error("auto_cache", e, "auto cache failed; forwarded unchanged")
        return body
    if new is not body:
        usage_meta["request_bytes_sent"] = len(new)
    return new


def _recording_steps(trace):
    """Where this request's data is written (the trace's recording stages), just before the trace is submitted."""
    pipeline_steps.recording_steps(
        trace, writer=trace_writer, store_content=STORE_CONTENT and _client_limits(trace)["store_content"],
        content_protection=_recording_status().get("content_protection"),
        debug_log=_debug_handler is not None and _client_limits(trace)["debug_logs"],
        live_feed=pusher is not None, cbe_available=cbe is not None)


def _forward_step(trace, status, is_stream, ms, bytes_sent):
    """F9: 2xx/3xx is a passed forward; 4xx/5xx is warned (the upstream refused or failed)."""
    detail = {"status": status, "bytes_sent": bytes_sent}
    if status >= 400:
        trace.step("forward", "warned", f"upstream HTTP {status}", duration_ms=ms, detail=detail)
    else:
        trace.step("forward", "passed", f"HTTP {status}" + (" (stream)" if is_stream else ""),
                   duration_ms=ms, detail=detail)


def _request_vault(policy):
    """This request's vault (`_core.RequestVault`), or None when the vault is off. It lives only for the request:
    Claude Code resends the whole conversation each time, and tokens are deterministic, so every token the reply
    can legitimately contain is minted again from this request. Nothing is stored."""
    if not VAULT_ENABLED:
        return None
    client = (policy or {}).get("client") if isinstance(policy, dict) else None
    try:
        return _VaultHandle(_core.RequestVault(_vault_key, list(vault_types_for(client))), client)
    except BaseException as e:  # a pyo3 PanicException is a BaseException
        if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
            raise
        logger.warning("PII vault unavailable for this request (%s)", type(e).__name__)
        return None


def _pii_redaction_without_vault(redact_pii, request_vault, policy):
    """The vault is on but could not be built for this request: any client other than Claude Code gets one-way PII
    redaction instead, so PII never goes out in clear (Claude Code's policy lets it through). An explicit policy
    setting (`redact_pii` already True or False) is kept."""
    if redact_pii is None and request_vault is None and VAULT_ENABLED:
        client = (policy or {}).get("client") if isinstance(policy, dict) else None
        if client != "claude_code":
            return True
    return redact_pii


class _VaultHandle:
    """The request's `_core.RequestVault` plus the client it was built for (the tokenize-failure fallback differs).
    Everything else is the Rust vault's."""

    def __init__(self, vault, client):
        self._v = vault
        self.client = client

    def __getattr__(self, name):
        return getattr(self._v, name)


def _vault_tokenize(vault, text):
    """Tokenize `text` if the vault is active. A tokenization failure falls back to the original text (logged by
    type only) rather than failing the request, like the one-way redaction it replaces."""
    if vault is None or not text:
        return text
    try:
        return vault.tokenize(text)
    except BaseException as e:
        if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
            raise
        logger.warning("Vault tokenize failed (non-fatal): %s", type(e).__name__)
        if getattr(vault, "client", "claude_code") == "claude_code":
            return text  # Claude Code policy: PII is not masked when the vault cannot
        try:  # other clients: fall back to one-way redaction
            return str(cc.intercept_value(text, source="vault_fallback", name="vault_fallback", record=False,
                                          redact_pii=True))
        except BaseException as e2:
            if not _recoverable(e2):  # KeyboardInterrupt / SystemExit still stop the proxy
                raise
            return "[text withheld: PII redaction failed]"


def _vault_tokenize_slots(vault, data, tokenize, family="openai_chat"):
    """The request vault over every slot of an OpenAI chat request (C3 R3 CT16, `_core.shape_vault_slots`: message
    content strings and text parts, refusals, tool call argument values, custom tool inputs, predictions, tool
    descriptions), each text through `tokenize` (`_vault_tokenize`: its failure falls back to one-way redaction, or
    withholds the slot). An `arguments` string is rewritten once, only where a value changed; one that cannot be
    rewritten is withheld. Returns whether anything changed. Raises when the slots cannot be walked (nothing was
    changed then)."""
    slots = json.loads(_core.shape_vault_slots(family, json.dumps(data, separators=(",", ":"))))
    pending = {}
    changed = False
    for _, text, put in list(_shape_slot_setters(data, slots, pending)):
        out = tokenize(text)
        if out != text:
            put(out)
            changed = True
    _flush_argument_edits(pending)
    return changed


def _fallback_redact_pii(redact_pii):
    """PII redaction for a request whose vault tokenization was skipped (the transform failed part-way): with the vault
    on, PII is always redacted one way, so it never goes out in clear because tokenization did not run (C3 R3 Task 5).
    Otherwise the request's own setting."""
    return True if VAULT_ENABLED else redact_pii


def _pii_vault_step(trace, request_vault, redact_pii, policy):
    """The pii_vault step after the request vault ran (or could not): the same notes as the Anthropic path."""
    if request_vault is not None:
        trace.step("pii_vault", "applied" if request_vault.minted() else "passed",
                   f"{request_vault.minted()} PII value(s) tokenized "
                   f"({', '.join(vault_types_for((policy or {}).get('client')))})",
                   detail={"minted": request_vault.minted()})
    elif VAULT_ENABLED:
        trace.step("pii_vault", "error", "vault unavailable for this request; PII follows the "
                   "provider policy (Claude Code: sent in clear)")
    elif redact_pii is False:
        trace.step("pii_vault", "skipped", f"vault {VAULT_SOURCE}; PII not masked (policy: pii_redaction off)")
    else:
        trace.step("pii_vault", "skipped", f"vault {VAULT_SOURCE}; Rust PII redaction per item")


def _walk_strings(obj, fn):
    """Replace every string value inside a JSON-like dict/list in place (keys are left alone)."""
    items = obj.items() if isinstance(obj, dict) else enumerate(obj) if isinstance(obj, list) else ()
    for k, v in list(items):
        if isinstance(v, str):
            obj[k] = fn(v)
        elif isinstance(v, (dict, list)):
            _walk_strings(v, fn)


def _vault_tokenize_rest(vault, data):
    """Tokenize what the compression loop does not touch: text blocks of a list `system`, text blocks inside a
    tool_result's list content, and the string values of tool_use inputs in the history (Claude Code sends back the
    restored values it received, so they would otherwise reach the model in clear). Thinking blocks are never
    touched: their signature covers their text."""
    if vault is None or not isinstance(data, dict):
        return
    system = data.get("system")
    if isinstance(system, list):
        for b in system:
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
                b["text"] = _vault_tokenize(vault, b["text"])
    for msg in data.get("messages") or []:
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, list):
            continue
        for b in content:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use" and isinstance(b.get("input"), (dict, list)):
                _walk_strings(b["input"], lambda v: _vault_tokenize(vault, v))
            elif b.get("type") == "tool_result" and isinstance(b.get("content"), list):
                for c in b["content"]:
                    if isinstance(c, dict) and c.get("type") == "text" and isinstance(c.get("text"), str):
                        c["text"] = _vault_tokenize(vault, c["text"])


#: The cc-shape and cc_safety bindings the request guard needs for the text slots the compression loop does not visit
#: (C3 R3 CT6 / CT7). A stale _core without them cannot scan those slots: in block mode the request is refused 503
#: `secret_guard_unavailable` (never forwarded unscanned).
SCAN_ONLY_FUNCTIONS = ("shape_scan_only_slots", "shape_vault_slots", "shape_slots", "shape_set_slots",
                       "secret_guard_detect", "shape_reply_slots")
#: The bindings a Responses request needs (C3 R4 RA1 / RA7): the route table and the refusing slot walk. A stale _core
#: without them cannot tell a governed Responses route from `compact`, or read an item type: the request is refused 503
#: `secret_guard_unavailable` in every secret mode (never forwarded ungoverned).
RESPONSES_FUNCTIONS = ("shape_route", "shape_try_slots", "shape_reply_slots", "shape_reply_unknown_items",
                       "shape_rebase_annotations", "responses_policy", "responses_builtin_facts", "shape_has_duplicate_keys")
#: Every path of the Responses and Conversations APIs (normalised). Fix round 1 (I1): any of them that no task has made
#: governed yet is refused 400 `responses_path_unsupported`, whatever the method, as the embedded runtime does (Tasks
#: 6 and 12 replace the refusals with governed handling).
_RESPONSES_PATH = re.compile(r"(^|/)v1/(responses|conversations)(/|$)")
_scan_only_logged = False


class SecretGuardUnavailable(Exception):
    """Raised inside the request transform when the request's text slots cannot be scanned (fail closed)."""


def _scan_only_missing():
    """The scan-only bindings the loaded _core lacks (a stale build): [] when it has them all."""
    return [f for f in SCAN_ONLY_FUNCTIONS if not callable(getattr(_core, f, None))]


def _scan_unavailable(trace, on_secrets, missing, why):
    """Slots that cannot be scanned: raise SecretGuardUnavailable in block mode (the request is refused 503); with
    secrets relaxed (warn / pass) the request goes on with an error step. Logged once per process (names only)."""
    global _scan_only_logged
    if not _scan_only_logged:
        _scan_only_logged = True
        logger.error("request secret guard cannot scan every text slot (%s): %s; requests in block mode are refused "
                     "503 secret_guard_unavailable until this is fixed", why, ", ".join(missing))
    if on_secrets in (None, "block"):
        raise SecretGuardUnavailable(why)
    trace.step("secret_guard", "error", f"text slots not scanned ({why})", detail={"missing": list(missing)})


def _slot_holder(data, path):
    """(container, key) of the string at `path` (keys and indexes from the body root), or (None, None)."""
    if not path:
        return None, None
    cur = data
    try:
        for part in path[:-1]:
            cur = cur[part]
        return (cur, path[-1]) if isinstance(cur[path[-1]], str) else (None, None)
    except (KeyError, IndexError, TypeError):
        return None, None


def _scan_only(trace, data, on_secrets, redact_pii, tokenize, vault=None):
    """The Anthropic slots the compression loop does not visit (C3 R3 CT7, `cc_shape::scan_only_slots`: text blocks of
    a list system prompt, text items and text documents of a list tool_result, document blocks, earlier tool_use input
    values), after the loop and `_vault_tokenize_rest`: each tokenized by the request vault where that has not run
    (`tokenize`: text documents), then the secret guard and the optional PII redaction (`cc.scan_value`, which shares
    the loop's decision). A slot that passes keeps its exact text; a blocked one gets the marker, in that slot only.
    Never compressed: a list `system` carries the provider-cache breakpoints."""
    missing = _scan_only_missing()
    if missing:
        return _scan_unavailable(trace, on_secrets, missing, "native core is stale")
    try:
        raw = json.dumps(data, separators=(",", ":"))
        slots = json.loads(_core.shape_scan_only_slots("anthropic", raw))
        tokenized = set()
        if vault is not None and slots:
            tokenized = {json.dumps(s["path"]) for s in json.loads(_core.shape_vault_slots("anthropic", raw))}
    except BaseException as e:  # a pyo3 PanicException is a BaseException
        if not _recoverable(e):
            raise
        return _scan_unavailable(trace, on_secrets, [type(e).__name__], "slot walker failed")
    for s in slots:
        holder, key = _slot_holder(data, s["path"])
        if holder is None or not holder[key]:
            continue
        text = holder[key]
        if vault is not None and json.dumps(s["path"]) not in tokenized:
            text = tokenize(text)
        out = str(cc.scan_value(text, source=s["source"], name="scan_only", steps=trace.sink, redact_pii=redact_pii,
                                on_secrets=on_secrets))
        if out != holder[key]:
            holder[key] = out


def _withheld_marker():
    """The text that withholds a slot the guard could not write: cc_safety::secret_guard's block marker (the
    interceptor's Python last resort when the binding is missing or raises)."""
    try:
        marker = _core.secret_guard_fail_strict(1, None)["marker"]
        if isinstance(marker, str) and marker:
            return marker
    except BaseException as e:  # a pyo3 PanicException is a BaseException
        if not _recoverable(e):
            raise
    from context_compiler.interceptor import _strict_decision
    return _strict_decision(1, None)["marker"]


def _scan_slots(trace, data, body, family, walker, on_secrets, redact_pii, dirty=False):
    """The secret guard and the optional PII redaction (`cc.scan_value`, the Anthropic loop's decision) on every slot
    `_core.<walker>(family, ...)` lists, in order. Returns the bytes to forward: the original bytes when no slot
    changed; else the body re-serialised as the Anthropic path does, an `arguments` string rewritten only where one
    of its values changed (`_core.shape_set_slots`: its key order and numbers are kept). Fails closed: when the
    slots cannot be walked or scanned, SecretGuardUnavailable in block mode (refused 503); with secrets relaxed, an
    error step and the original bytes. An `arguments` string that cannot be rewritten is withheld whole. `dirty`: `data`
    was already changed (the vault, moderation), so it is serialised even when no slot changes here."""
    missing = _scan_only_missing()
    if missing:
        _scan_unavailable(trace, on_secrets, missing, "native core is stale")
        return _dump_body(data) if dirty else body
    try:
        slots = json.loads(getattr(_core, walker)(family, json.dumps(data, separators=(",", ":"))))
        args = {}  # an arguments string's path -> (holder, key, edits inside it)
        changed = False
        for s in slots:
            holder, key = _slot_holder(data, s["path"])
            text = s.get("text")
            if holder is None or not isinstance(text, str) or not text:
                continue
            out = str(cc.scan_value(text, source=s["source"], name=s.get("role") or "message", steps=trace.sink,
                                    redact_pii=redact_pii, on_secrets=on_secrets))
            if out == text:
                continue
            if s.get("inner") is None:
                holder[key] = out
                changed = True
            else:
                args.setdefault(json.dumps(s["path"]), (holder, key, []))[2].append(
                    {"path": ["a"], "inner": s["inner"], "text": out})
        for holder, key, edits in args.values():
            try:
                res = json.loads(_core.shape_set_slots(json.dumps({"a": holder[key]}), json.dumps(edits)))
                new = res["body"]
                holder[key] = (json.loads(new) if isinstance(new, str) else new)["a"]
            except BaseException as e:  # fail closed: arguments that cannot be rewritten are withheld whole
                if not _recoverable(e):
                    raise
                holder[key] = _withheld_marker()
            changed = True
    except SecretGuardUnavailable:
        raise
    except BaseException as e:  # a pyo3 PanicException is a BaseException
        if not _recoverable(e):
            raise
        _scan_unavailable(trace, on_secrets, [type(e).__name__], "slot scan failed")
        return _dump_body(data) if dirty else body
    if not changed and not dirty:
        return body
    return _dump_body(data)


def _responses_missing():
    """The Responses bindings the loaded _core lacks (a stale build): [] when it has them all."""
    return [f for f in RESPONSES_FUNCTIONS if not callable(getattr(_core, f, None))]


def _responses_request(trace, data, body, on_secrets, redact_pii, before=None, policy=None, compress=None):
    """A Responses create or count request (C3 R4 RA7, RA4-RA6, RM2): ("refused", code, type) for an input item or
    content part of a type the walker does not know (or an `input` that is neither a string nor a list), else
    ("ok", bytes to forward). Every slot of `cc_shape` (`openai_responses`, document order) gets the secret guard and
    the one-way PII redaction (what the vault did not tokenize); a block writes the marker into that slot only, and a
    body in which no slot changed is forwarded as the exact bytes it came in (`_scan_slots`). `before(data)` runs once
    the body is known to be walkable (moderation, then the vault: RA8 / RA9) and returns (dirty, redact_pii) or
    ("blocked", decision). `policy(data)` runs right after the body is known to be walkable (RA12 / RA15 / RA17) and
    returns ("refused", code, message) or ("unavailable",), answered as ("policy", ...), or ("ok", dirty).
    `compress(data, body, dirty, redact_pii)` (C3 R4 RA39, the create route) replaces the plain scan: it compresses the
    compression slots with the guard on each and scans the rest, falling back to the full slot scan on a failure, and
    answers (bytes, checkpoint scope); the verdict is then ("ok", bytes, scope).
    Raises SecretGuardUnavailable when the slots cannot be scanned in block mode (refused 503)."""
    try:
        compact = json.dumps(data, separators=(",", ":"), allow_nan=False)
        tried = json.loads(_core.shape_try_slots("openai_responses", compact))
    except ValueError:  # NaN / Infinity, a lone surrogate: JSON the core (serde) rejects, as embedded does (Task 13)
        return "refused", "invalid_body", None
    if not tried.get("ok"):
        refused = tried.get("refused") or {}
        return "refused", str(refused.get("code") or "responses_item_unsupported"), refused.get("kind")
    # Task 13 follow-up: each `metadata` key is text the provider stores; it cannot be masked in place, so a key the
    # guard would change (a secret in block mode, PII under redaction) refuses the request (as embedded)
    for key in json.loads(_core.responses_metadata_keys(compact)):
        if str(cc.scan_value(key, source="llm_call", name="metadata", steps=trace.sink, redact_pii=redact_pii,
                             on_secrets=on_secrets)) != key:
            return "refused", "responses_metadata_key_refused", None
    dirty, policy_done = False, None
    if policy is not None:
        verdict = policy(data)
        if verdict[0] != "ok":
            return ("policy", *verdict)
        dirty, policy_done = verdict[1], verdict[2]
    if before is not None:
        changed, redact_pii = before(data)
        if changed == "blocked":
            return "blocked", redact_pii
        dirty = bool(changed) or dirty
    scope = None
    if compress is not None:
        out, scope = compress(data, body, dirty, redact_pii)
    else:
        out = _scan_slots(trace, data, body, "openai_responses", "shape_slots", on_secrets, redact_pii, dirty)
    if policy_done is not None:
        policy_done()
    return "ok", out, scope


def _body_or_original(orig, data):
    """The request body to forward: the client's exact bytes when no step changed anything (the parsed tree equals a
    fresh parse of them), else the rewritten tree, compact and UTF-8 as the Anthropic path serialises it. A
    re-serialised copy of an unchanged body can differ from the client's (spacing, escapes, number spelling), and the
    provider's prompt cache matches bytes."""
    try:
        if json.loads(orig) == data:
            return orig
    except ValueError:
        pass
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode()


def _dump_body(data):
    """A rewritten request body: compact and UTF-8, as the Anthropic path serialises it."""
    try:
        return json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode()
    except UnicodeEncodeError:  # a lone surrogate: escape it instead
        return json.dumps(data, separators=(",", ":")).encode()


def _scan_openai_chat(trace, data, body, on_secrets, redact_pii, dirty=False):
    """An OpenAI chat request's text slots (C3 R3 CT5 / CT6, `cc_shape::slots`: message content strings and text
    parts, refusals, tool call argument values and custom tool inputs, predictions, tool descriptions): the guard and
    the optional PII redaction per slot, no compression yet (`_scan_slots`)."""
    return _scan_slots(trace, data, body, "openai_chat", "shape_slots", on_secrets, redact_pii, dirty)


def _openai_compress_items(data, family="openai_chat"):
    """(items, task) of an OpenAI chat body: its compression slots in body order with the interceptor's source, name
    and record-once position (`_core.compress_items`, cc_compiler::request, C3 R3 CT20), and the task tool output
    is compressed against (the last user text). None when the binding is missing or fails (a stale core)."""
    fn = getattr(_core, "compress_items", None)
    if not callable(fn):
        return None
    try:
        out = json.loads(fn(family, json.dumps(data, separators=(",", ":"))))
        return out["items"], out["task"]
    except BaseException as e:  # a pyo3 PanicException is a BaseException
        if not _recoverable(e):
            raise
        logger.warning("OpenAI compression slots not read (%s): forwarded uncompressed", type(e).__name__)
        return None


def _openai_item_texts(data, items, task):
    """(item, holder, key, text, prefetch tuple) for every compression item whose slot still holds a non-empty
    string: the exact strings the loop passes to intercept_value (the vault already tokenized them in place)."""
    out = []
    for it in items:
        holder, key = _slot_holder(data, it["path"])
        if holder is None or not holder[key]:
            continue
        text = holder[key]
        pre = (text, it["source"], it["name"], task) if it["task"] else (text, it["source"], it["name"])
        out.append((it, holder, key, text, pre))
    return out


def _chat_conversation(data, path):
    """The run's conversation key of an OpenAI chat request when the run was not resolved ("" when it cannot be read:
    the request then compresses in the instance scope, without checkpoint pins)."""
    try:
        return _run_key(data, path)[0]
    except Exception:
        return ""


def _checkpoint_scope_of(conv, ident):
    """`_checkpoint_begin` for a conversation key the caller already has (OpenAI chat: the run's key, CT17): the
    checkpoint scope ("" none, None when the checkpoint is off), outside the compression lock. Never raises."""
    try:
        if not CHECKPOINT.enabled:
            return None
        ws = (ident.get("workspace") or "") if ident else ""
        if not conv or (INSTALL_MODE == "shared" and not ws):
            return ""
        return CHECKPOINT.begin(ws, conv) or ""
    except Exception:
        return ""


def _compress_openai_chat(trace, data, body, on_secrets, redact_pii, dirty, ident, conv, family="openai_chat"):
    """Compression of an OpenAI chat request in the proxy (C3 R3 CT20), after moderation and the vault: every
    compression slot through `cc.intercept_value`, in `compress_slots` order, with the Anthropic loop's treatment
    (the secret guard and PII redaction per slot, the per-conversation reuse scope and checkpoint pins keyed on the
    run's conversation key, prefetch, the task for tool output, record-once of resent history); then the slots that
    are scanned but never compressed (`_scan_slots` over `shape_scan_only_slots`). Returns (bytes to forward,
    checkpoint scope): the original bytes when nothing changed, else the body re-serialised as the Anthropic path
    does. A compression failure forwards the request uncompressed, but only through `_scan_openai_chat`'s guard
    over every slot (never unscanned); a guard that cannot run raises SecretGuardUnavailable (block mode, 503).
    `family` `openai_responses` (C3 R4 RA39) runs the same loop over a Responses body: the same compressor, scopes and
    record-once book (positions `instructions`, `input`, `i<k>`, `i<k>.<j>`)."""
    _ctx_turn_refs(trace, data)
    got = _openai_compress_items(data, family)
    if got is None:
        return _scan_slots(trace, data, body, family, "shape_slots", on_secrets, redact_pii, dirty), None
    items, task = got
    ws = (ident.get("workspace") or "") if ident else ""
    before = _dump_body(data) if dirty else body  # what is forwarded (scanned) if compression fails part-way
    entries = _openai_item_texts(data, items, task)
    scope = _checkpoint_scope_of(conv, ident)
    if scope and CHECKPOINT.sync_active():  # across replicas (SO16): the pins this replica lacks, before the lock
        try:
            CHECKPOINT.read_through(scope, ws, cc.prefetch_batch([e[4] for e in entries], redact_pii=redact_pii,
                                                                 reuse_scope=scope))
        except Exception as e:
            logger.debug("checkpoint read-through skipped: %s", type(e).__name__)
    changed = False
    try:
        with _cc_lock:
            pieces = None
            try:
                if cc._dedup_store:  # dedup catches repeats within this one request only (see the Anthropic loop)
                    cc._dedup_store.reset()
                cc.set_llm_model(data.get("model", ""))
                _lim = _client_limits(trace)  # Task 4b: narrow-only level cap and content storage
                cc.begin_request(len(body) // 4, conversation=conv or "", workspace=ws, checkpoint_scope=scope,
                                 context_budgets=_context_budgets_of(ident), level_cap=_lim["level_cap"],
                                 store_content=_lim["store_content"])
                pieces = seen_history.begin(conv, [(e[0]["position"], e[3]) for e in entries], workspace=ws)
                ckpt_before = pipeline_steps.checkpoint_counters()
                ckpt_cold = _checkpoint_cold(conv, ident)
                t_pre = time.perf_counter()
                n_pre = cc.prefetch([e[4] for e in entries if not pieces.was_sent(e[0]["position"])],
                                    redact_pii=redact_pii)
                trace.prefetch = (n_pre, (time.perf_counter() - t_pre) * 1000)
                for it, holder, key, text, _ in entries:
                    out = str(cc.intercept_value(
                        text, source=it["source"], name=it["name"], task=task if it["task"] else None,
                        steps=trace.sink, record=pieces.is_new(it["position"]), redact_pii=redact_pii,
                        on_secrets=on_secrets))
                    pieces.mark(it["position"])
                    _ctx_unit(trace, it["position"], it["source"], it["name"], it.get("reference"), text, out)
                    if out != text:
                        holder[key] = out
                        changed = True
                _trace_safe(trace, "checkpoint", pipeline_steps.checkpoint_step, trace, CHECKPOINT, ckpt_cold,
                            ckpt_before, pipeline_steps.checkpoint_counters())
            finally:
                cc.end_request()
                if pieces is not None:
                    pieces.commit()
                    _trace_safe(trace, "usage_record", _history_counts, trace, pieces)
    except SecretGuardUnavailable:
        raise
    except BaseException as e:  # a pyo3 PanicException is a BaseException
        if not _recoverable(e):
            raise
        trace.error("compiler", e, "request transform failed; forwarded uncompressed")
        logger.warning("Could not compress (OpenAI chat): %s", type(e).__name__)
        fresh = json.loads(before)
        data.clear()
        data.update(fresh)
        return _scan_slots(trace, data, before, family, "shape_slots", on_secrets, redact_pii, dirty), scope
    return _scan_slots(trace, data, body, family, "shape_scan_only_slots", on_secrets, redact_pii,
                       dirty or changed), scope


def _guard_original(trace, body, on_secrets, redact_pii):
    """The compression loop (or the scan after it) failed part-way, so its rewritten `data` cannot be trusted: the
    ORIGINAL bytes are parsed again and every slot (`_core.shape_guard_pieces`: the loop's places and the scan-only
    ones) gets the guard, as `_scan_slots`. Never forwards unscanned: a body that does not parse is scanned as one
    text (forwarded unchanged when it holds no secret the policy blocks); anything that cannot be scanned is
    SecretGuardUnavailable in block mode (refused 503). Returns the bytes to forward."""
    try:
        data = json.loads(body)
    except Exception:
        data = None
    if not isinstance(data, dict):
        try:
            text = body.decode("utf-8", errors="replace") if isinstance(body, (bytes, bytearray)) else str(body)
            out = str(cc.scan_value(text, source="llm_call", name="unparsed_body", steps=trace.sink,
                                    redact_pii=False, on_secrets=on_secrets))
        except BaseException as e:  # a pyo3 PanicException is a BaseException
            if not _recoverable(e):
                raise
            out = None
        if out is None or (out != text and on_secrets in (None, "block")):
            return _scan_unavailable(trace, on_secrets, ["unparsed_body"], "body not parsed") or body
        return body
    return _scan_slots(trace, data, body, "anthropic", "shape_guard_pieces", on_secrets, redact_pii)


def _restore_step(trace, vault, stats):
    """The vault_restore trace step: counts only, never values. `stats`: restored, unresolved, blocks, error."""
    if trace is None:
        return
    if vault is None:
        trace.step("vault_restore", "skipped", f"vault {VAULT_SOURCE}" if not VAULT_ENABLED else "vault unavailable")
        return
    minted = vault.minted()
    detail = {"minted": minted, "restored": stats.get("restored", 0), "unresolved": stats.get("unresolved", 0),
              "blocks": stats.get("blocks", 0)}
    if stats.get("error"):
        trace.step("vault_restore", "error", f"restore failed ({stats['error']}); tokens left as tokens", detail=detail)
    elif minted == 0:
        trace.step("vault_restore", "skipped", "no PII tokenized in this request", detail=detail)
    elif detail["restored"]:
        note = f"{detail['restored']} token(s) restored in {detail['blocks']} block(s)"
        if detail["unresolved"]:
            note += f"; {detail['unresolved']} unknown token(s) left as they are"
        trace.step("vault_restore", "applied", note, detail=detail)
    else:
        trace.step("vault_restore", "passed", f"{minted} token(s) minted, none in the reply", detail=detail)


def _restore_blocks(vault, content, stats):
    """Non-streamed reply: restore tokens in text blocks and tool_use inputs, in place. True when anything changed.
    A failure leaves the block as it is (tokens stay) and is recorded in stats["error"]."""
    if vault is None or vault.minted() == 0:
        return False
    changed = False
    for b in content or []:
        if not isinstance(b, dict):
            continue
        try:
            if b.get("type") == "text" and isinstance(b.get("text"), str):
                text, n, u = vault.restore(b["text"])
            elif b.get("type") == "tool_use" and isinstance(b.get("input"), (dict, list)):
                raw, n, u = vault.restore_json(json.dumps(b["input"], ensure_ascii=False))
                text = json.loads(raw) if n else None
            else:
                continue
        except BaseException as e:
            if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
                raise
            stats["error"] = type(e).__name__
            continue
        stats["restored"] = stats.get("restored", 0) + n
        stats["unresolved"] = stats.get("unresolved", 0) + u
        if n:
            stats["blocks"] = stats.get("blocks", 0) + 1
            b["text" if b.get("type") == "text" else "input"] = text
            changed = True
    return changed

def _restore_reply(vault, resp_data, family, stats):
    """Non-streamed reply: vault tokens restored in place, per family. Anthropic: `_restore_blocks` (text blocks and
    tool_use inputs, unchanged). OpenAI chat (C3 R3 CT16): every `_core.shape_reply_slots` text (content, text parts,
    refusal) restored as text, and each tool call's arguments (or custom input) string restored as JSON, as the stream
    observer does. True when anything changed; a failure leaves the slot as it is (tokens stay) and is recorded in
    stats["error"]."""
    if family not in ("openai_chat", "openai_responses"):
        return _restore_blocks(vault, resp_data.get("content") if isinstance(resp_data, dict) else None, stats)
    if vault is None or vault.minted() == 0:
        return False
    try:
        slots = json.loads(_core.shape_reply_slots(family, json.dumps(resp_data, separators=(",", ":"))))
    except BaseException as e:  # a pyo3 PanicException is a BaseException
        if not _recoverable(e):
            raise
        stats["error"] = type(e).__name__
        return False
    # Responses (RA19): what the provider already executed (`scan_no_restore`) is not restored; the echoed
    # `instructions` (`restore_only`) is. A tool input is JSON only in `arguments` (a command or a patch is text).
    targets = [(s["path"], False) for s in slots if not s.get("tool_input") and s.get("mode") != "scan_no_restore"]
    for s in slots:
        if not s.get("tool_input") or s.get("mode", "scan_only") != "scan_only":
            continue
        as_json = family == "openai_chat" or s["path"][-1] == "arguments"
        if (s["path"], as_json) not in targets:
            targets.append((s["path"], as_json))
    changed = False
    for path, json_mode in targets:
        holder, key = _slot_holder(resp_data, path)
        if holder is None:
            continue
        try:
            text, n, u = (vault.restore_json if json_mode else vault.restore)(holder[key])
        except BaseException as e:
            if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
                raise
            stats["error"] = type(e).__name__
            continue
        stats["restored"] = stats.get("restored", 0) + n
        stats["unresolved"] = stats.get("unresolved", 0) + u
        if n:
            stats["blocks"] = stats.get("blocks", 0) + 1
            holder[key] = text
            changed = True
    return changed


def _moderate_openai_reply(moderator, resp_data, family="openai_chat"):
    """Reply moderation of a whole OpenAI chat reply, as the stream observer moderates it: each text slot (content,
    text parts, refusal) checked whole, a blocking match keeping the text before it and the withheld marker; each tool
    call's arguments parsed and moderated value by value (`_moderate_tool_input`), a blocking match replacing them with
    the withheld-input object, an edit re-serialising them (compact, sorted keys, as the Rust observer); arguments
    that do not parse are checked as one text. Returns (changed, moderation error type or None); with
    CC_MODERATION_FAIL=closed a failing check withholds its slot."""
    slots = json.loads(_core.shape_reply_slots(family, json.dumps(resp_data, separators=(",", ":"))))
    changed, error, inputs = False, None, []
    for s in slots:
        if s.get("mode", "scan_only") != "scan_only":  # Responses: executed / fetched text and the echoed instructions
            continue
        if s.get("tool_input"):
            if s["path"] not in inputs:
                inputs.append(s["path"])
            continue
        holder, key = _slot_holder(resp_data, s["path"])
        if holder is None or not holder[key]:
            continue
        text = holder[key]
        try:
            out, _, withheld = moderator.check(text, "")
        except BaseException as e:
            if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
                raise
            error = type(e).__name__
            _moderation_error(e)
            if not MODERATION_FAIL_CLOSED:
                continue
            out, withheld = "", "moderation_error"
        if withheld is not None:
            out += f"[AgentQila: the rest of this reply was withheld by content moderation ({_moderation_label(withheld)})]"
        if out != text:
            holder[key] = out
            changed = True
    for path in inputs:
        holder, key = _slot_holder(resp_data, path)
        if holder is None or not holder[key]:
            continue
        raw, new = holder[key], None
        try:
            obj = json.loads(raw)
        except ValueError:
            obj = None
        try:
            if isinstance(obj, (dict, list)):
                withheld, edited = _moderate_tool_input(moderator, obj)
                if edited and withheld is None:
                    new = json.dumps(obj, separators=(",", ":"), ensure_ascii=False, sort_keys=True)
            else:
                withheld = moderator.check(raw, "")[2]
        except BaseException as e:
            if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
                raise
            error = type(e).__name__
            _moderation_error(e)
            withheld = "moderation_error" if MODERATION_FAIL_CLOSED else None
        if withheld is not None:
            new = json.dumps(_withheld_input(withheld), separators=(",", ":"), ensure_ascii=False)
        if new is not None and new != raw:
            holder[key] = new
            changed = True
    return changed, error

# ── Content moderation (Rust cc_safety::moderation + the builtin.moderation.* guard rules) ──
# CC_MODERATION=0 turns it off. CC_MODERATION_LEXICON=<file> adds entries (category<TAB>pattern<TAB>exclude) to
# the built-in lexicon, e.g. a slur list kept out of the repository.
MODERATION_ENABLED = os.environ.get("CC_MODERATION", "").strip() != "0"
# CC_MODERATION_FAIL=closed: any moderation error blocks the request (shared deployments). Default: fail open,
# except that a floor match (sexual_minors) is blocked even when the decision itself failed.
MODERATION_FAIL_CLOSED = os.environ.get("CC_MODERATION_FAIL", "").strip().lower() == "closed"
TOOL_INPUT_MODERATION_MAX = 4 * 1024 * 1024  # chars of a streamed tool_use input held for moderation
MODERATION_LOOKAHEAD = 160  # chars of held text the reply check reads past a release (cc_safety MAX_HIT_BYTES)
MODERATION_BEHIND = 320     # chars of released text kept as look-behind (at least MAX_HIT_BYTES bytes)
_MOD_HEALTH = {"errors": 0, "last_error": None, "lexicon_error": None}
MODERATION_LABELS = (("hate", "hate"), ("harassment", "harassment"), ("sexual", "sexual content"),
                     ("sexual_minors", "sexual content involving minors"), ("violence", "violence or threats"),
                     ("self_harm", "self-harm"), ("extremism", "violent extremism"), ("weapons", "weapons"),
                     ("drugs", "illegal drugs"))


def _load_moderation_lexicon():
    path = os.environ.get("CC_MODERATION_LEXICON", "").strip()
    if not path or not MODERATION_ENABLED:
        return
    try:
        _core.moderation_load_lexicon(Path(path).read_text(encoding="utf-8"))
        logger.info("Moderation lexicon loaded from %s", path)
    except BaseException as e:
        if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
            raise
        # The error type and the line number only: a lexicon may hold terms that must not reach a log.
        where = re.match(r"line (\d+)", str(e))
        _MOD_HEALTH["lexicon_error"] = type(e).__name__ + (f" at line {where.group(1)}" if where else "")
        logger.warning("Moderation lexicon %s not loaded (%s): built-in lexicon only", path, _MOD_HEALTH["lexicon_error"])


def _moderation_error(e):
    """Count a moderation failure for /__cc_status (type only)."""
    _MOD_HEALTH["errors"] += 1
    _MOD_HEALTH["last_error"] = type(e).__name__
    (METRICS.fail_closed if MODERATION_FAIL_CLOSED else METRICS.fail_open).inc(component="moderation")


def _moderation_status():
    return {"enabled": MODERATION_ENABLED, "fail": "closed" if MODERATION_FAIL_CLOSED else "open",
            "degraded": bool(MODERATION_ENABLED and (_MOD_HEALTH["errors"] or _MOD_HEALTH["lexicon_error"])),
            "errors": _MOD_HEALTH["errors"], "last_error": _MOD_HEALTH["last_error"],
            "lexicon_error": _MOD_HEALTH["lexicon_error"]}


_load_moderation_lexicon()


class ModerationBlocked(Exception):
    """Raised inside the request transform when content moderation blocks the request."""

    def __init__(self, decision):
        super().__init__("moderation block")
        self.decision = decision


def _moderation_pieces(data):
    """(piece key, text, setter, typed) for what moderation reads in a request: user text and tool results, and the
    string values of the assistant's earlier tool_use inputs (keys start with `t`: counted for block and redact, never
    warned about again). `typed`: the user typed it; tool results and tool_use inputs are tool content (a blocking
    match there is redacted instead). The system prompt (the client's own) and the assistant's text (moderated as
    replies) are skipped. Other keys match seen_history's."""
    for i, msg in enumerate((data.get("messages") or []) if isinstance(data, dict) else []):
        if isinstance(msg, dict) and msg.get("role") == "assistant" and isinstance(msg.get("content"), list):
            for j, b in enumerate(msg["content"]):
                if isinstance(b, dict) and b.get("type") == "tool_use" and isinstance(b.get("input"), (dict, list)):
                    for n, (text, put) in enumerate(_json_string_slots(b["input"])):
                        if text:
                            yield f"t{i}.{j}.{n}", text, put, False
            continue
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str) and content:
            yield f"m{i}", content, (lambda v, m=msg: m.__setitem__("content", v)), True
        elif isinstance(content, list):
            for j, b in enumerate(content):
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text" and isinstance(b.get("text"), str):
                    yield f"m{i}.{j}", b["text"], (lambda v, b=b: b.__setitem__("text", v)), True
                elif b.get("type") == "tool_result" and isinstance(b.get("content"), str):
                    yield f"m{i}.{j}", b["content"], (lambda v, b=b: b.__setitem__("content", v)), False
                elif b.get("type") == "tool_result" and isinstance(b.get("content"), list):
                    for c in b["content"]:
                        if isinstance(c, dict) and c.get("type") == "text" and isinstance(c.get("text"), str):
                            yield f"m{i}.{j}", c["text"], (lambda v, c=c: c.__setitem__("text", v)), False


def _add_moderation_notice(data, text):
    """Append the decision's notice as a text block to the last user message (string content becomes a text block
    first), so the model tells the user that tool output was withheld. Nothing when there is no user message."""
    for msg in reversed(data.get("messages") or []):
        if isinstance(msg, dict) and msg.get("role") == "user":
            content = msg.get("content")
            if isinstance(content, str):
                msg["content"] = content = [{"type": "text", "text": content}]
            if isinstance(content, list):
                content.append({"type": "text", "text": text})
            return


def _json_string_slots(obj):
    """(string, setter) for every string value inside a JSON-like dict/list (keys are left alone)."""
    items = obj.items() if isinstance(obj, dict) else enumerate(obj) if isinstance(obj, list) else ()
    for k, v in list(items):
        if isinstance(v, str):
            yield v, (lambda nv, o=obj, k=k: o.__setitem__(k, nv))
        elif isinstance(v, (dict, list)):
            yield from _json_string_slots(v)


def _moderation_label(category):
    if category == "moderation_error":
        return "a moderation failure"
    return next((lab for c, lab in MODERATION_LABELS if c == category), category)


def _moderate_tool_input(moderator, obj):
    """Moderate the string values of a tool_use input (tokenized, before restore), in place. (blocking category or
    None, changed). Each value is its own piece; a redact hit becomes the marker inside the value, so the JSON stays
    valid. Raises what the moderator raises."""
    changed = False
    for text, put in list(_json_string_slots(obj)):
        out, _, withheld = moderator.check(text, "")
        if withheld is not None:
            return withheld, changed
        if out != text:
            put(out)
            changed = True
    return None, changed


def _withheld_input(category):
    """What replaces a tool_use input that content moderation withheld: valid JSON the tool will refuse."""
    return {"withheld_by_content_moderation": _moderation_label(category)}


def _list_result_keys(data):
    """Piece keys of tool results whose content is a list of blocks (see _history_pieces)."""
    keys = set()
    for i, msg in enumerate((data.get("messages") or []) if isinstance(data, dict) else []):
        content = msg.get("content") if isinstance(msg, dict) else None
        for j, b in enumerate(content if isinstance(content, list) else ()):
            if isinstance(b, dict) and b.get("type") == "tool_result" and isinstance(b.get("content"), list):
                keys.add(f"m{i}.{j}")
    return keys


def _set_argument_values(raw, edits):
    """An `arguments` string with some of its values replaced (`_core.shape_set_slots` on a one-key wrapper: key order
    and numbers kept, re-serialised compactly only when a value changed). `edits`: [{inner, text}]. Raises what the
    binding raises."""
    edits = [{"path": ["a"], "inner": e["inner"], "text": e["text"]} for e in edits]
    res = json.loads(_core.shape_set_slots(json.dumps({"a": raw}), json.dumps(edits)))
    new = res["body"]
    return (json.loads(new) if isinstance(new, str) else new)["a"]


def _flush_argument_edits(pending):
    """Write each arguments string's pending value edits (`pending`: path key -> (holder, key, edits)). Fails closed: an
    arguments string that cannot be rewritten is withheld whole (the guard's marker), never left as it was."""
    for holder, key, edits in pending.values():
        try:
            holder[key] = _set_argument_values(holder[key], edits)
        except BaseException as e:  # a pyo3 PanicException is a BaseException
            if not _recoverable(e):
                raise
            holder[key] = _withheld_marker()
    pending.clear()


def _shape_slot_setters(data, slots, pending):
    """(slot, text, setter) for each non-empty slot of a cc-shape slot list over `data`. A value inside an `arguments`
    string is not written at once: its setter queues the edit in `pending` for `_flush_argument_edits`."""
    for s in slots:
        holder, key = _slot_holder(data, s["path"])
        text = s.get("text")
        if holder is None or not isinstance(text, str) or not text:
            continue
        if s.get("inner") is None:
            put = (lambda v, h=holder, k=key: h.__setitem__(k, v))
        else:
            put = (lambda v, s=s, h=holder, k=key: pending.setdefault(json.dumps(s["path"]), (h, k, []))[2].append(
                {"inner": s["inner"], "text": v}))
        yield s, text, put


def _openai_moderation_pieces(data, pending, family="openai_chat"):
    """`_moderation_pieces` for an OpenAI chat request (C3 R3 CT15, `_core.shape_moderation_pieces`): user content and
    text parts (typed), tool / function messages (tool output) and the argument values of assistant tool calls (tool
    input: key `t…`, counted for block and redact, never as new). Argument edits queue in `pending`. `openai_responses`
    (C3 R4 RA8): the same pieces of a Responses request (`instructions`, `system` and `developer` are skipped)."""
    slots = json.loads(_core.shape_moderation_pieces(family, json.dumps(data, separators=(",", ":"))))
    for n, (s, text, put) in enumerate(_shape_slot_setters(data, slots, pending)):
        yield (f"t{n}" if s.get("tool_input") else f"m{n}"), text, put, bool(s.get("typed"))


def _moderate_request(trace, data, pieces, request_id, family="anthropic"):
    """Scan the request (Rust), decide with the builtin.moderation.* rules (Rust), redact in place when a rule says
    so, and record the content_moderation trace step. Returns the decision dict, or None (off or failed: fail open,
    except that nothing is redacted or blocked). Counts only reach the trace and the firings. `family`: `anthropic`
    (the proxy's own walk) or `openai_chat` (the cc-shape pieces, CT15)."""
    if not MODERATION_ENABLED:
        trace.step("content_moderation", "skipped", "moderation off (CC_MODERATION=0)")
        return None
    t0 = time.perf_counter()
    report = None
    pending = {}  # OpenAI argument values redacted, written once per arguments string
    try:
        tally = _core.ModerationTally()
        found = list(_openai_moderation_pieces(data, pending, family) if family in ("openai_chat", "openai_responses")
                     else _moderation_pieces(data))
        for key, text, _, typed in found:
            tally.add(text, not key.startswith("t") and (pieces is None or not pieces.seen_before(key)), typed)
        if pieces is not None:  # list-shaped tool results are not marked by the compression loop: register them here
            for key in _list_result_keys(data):
                pieces.remember(key)
        report = tally.report_json()
        decision = json.loads(guard.engine.moderation_decide(report, "request", request_id))
        if decision.get("redact") and not decision.get("block"):
            redactions = []
            for _, text, put, _ in found:
                red, n = _core.moderation_redact(text, decision["redact"])
                if n:
                    redactions.append((put, red))
            for put, red in redactions:  # only once every piece redacted: a failure leaves the request untouched
                put(red)
            _flush_argument_edits(pending)
            if decision.get("notice"):
                if family == "openai_responses":  # RA8: an input_text part of the last user message item
                    noticed = json.loads(_core.shape_add_moderation_notice(
                        family, json.dumps(data, separators=(",", ":")), decision["notice"]))
                    data.clear()
                    data.update(noticed)
                else:
                    _add_moderation_notice(data, decision["notice"])
    except BaseException as e:  # a pyo3 PanicException is a BaseException
        if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
            raise
        _moderation_error(e)
        blocked = _moderation_failed_closed(report)
        if blocked is not None:
            trace.step("content_moderation", "blocked", f"moderation failed ({type(e).__name__}); {blocked['why']}")
            return blocked
        trace.error("content_moderation", e, "moderation failed; request forwarded unmoderated")
        return None
    trace.step("content_moderation", decision.get("trace_action") or "passed", decision.get("trace_note") or "",
               duration_ms=(time.perf_counter() - t0) * 1000, detail=decision.get("detail") or {})
    return decision


def _moderation_failed_closed(report):
    """A block decision when moderation failed but must not let the request through: a floor match in the tally
    (decided in Rust, no engine needed), or any failure under CC_MODERATION_FAIL=closed. Else None (fail open)."""
    try:
        floor = _core.moderation_floor_block(report) if report else None
    except BaseException as e:
        if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
            raise
        floor = None
    if floor is not None:
        category, message = floor
        why = "a match of the always-blocked category is blocked anyway"
    elif MODERATION_FAIL_CLOSED:
        category, why = "moderation_error", "blocked (CC_MODERATION_FAIL=closed)"
        message = ("AgentQila: this request was blocked because content moderation failed and this proxy is "
                   "set to fail closed (CC_MODERATION_FAIL=closed).")
    else:
        return None
    return {"block": category, "block_message": message, "redact": [], "warned": [], "firings": [], "messages": {},
            "trace_action": "blocked", "trace_note": why, "detail": {}, "why": why}


def _moderation_record(decision, run_id, root_run_id, request_id):
    """Hand a moderation decision's firings to the rule action runner (cc_rule_firings, notify). Never raises."""
    if not decision or not decision.get("firings") or _rule_runner is None:
        return
    try:
        _rule_runner.submit(None, decision["firings"], {
            "run_id": run_id, "root_run_id": root_run_id or run_id,
            "request_id": request_id, "messages": decision.get("messages") or {}, **_identity_ids()})
    except BaseException as e:
        if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
            raise
        logger.debug("moderation firings not queued: %s", type(e).__name__)


def _reply_moderator():
    """A ReplyModerator over the enforced reply policy, or None (moderation off or unavailable)."""
    if not MODERATION_ENABLED:
        return None
    try:
        pol = json.loads(guard.engine.moderation_policy())
        return _core.ReplyModerator(pol.get("redact") or [], pol.get("block") or [])
    except BaseException as e:
        if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
            raise
        logger.warning("reply moderation unavailable (%s)", type(e).__name__)
        return None


def _reply_moderation_step(trace, moderator, usage_meta, error=None):
    """The reply_moderation trace step and its firings, from the reply's counts. Never raises."""
    if trace is None:
        return
    if moderator is None:
        trace.step("reply_moderation", "skipped", "moderation off" if not MODERATION_ENABLED else "unavailable")
        return
    if error:
        trace.step("reply_moderation", "error", f"moderation failed ({error}); reply sent unmoderated")
        return
    try:
        d = json.loads(guard.engine.moderation_decide(moderator.report_json(), "reply", trace.request_id))
    except BaseException as e:
        if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
            raise
        trace.error("reply_moderation", e, "moderation decision failed")
        return
    trace.step("reply_moderation", d.get("trace_action") or "passed", d.get("trace_note") or "",
               detail=d.get("detail") or {})
    _moderation_record(d, (usage_meta or {}).get("run_id"), None, trace.request_id)


# ── Online CBE evaluation ──
# Everything here fails open: if the CBE module / Rust extension / policy file
# is unavailable, evaluation is simply skipped and the proxy runs as before.
cbe = None
_RustGuardrailEngine = None
_policy_engine = None
try:
    from context_compiler import cbe
    from context_compiler._core import GuardrailEngine as _RustGuardrailEngine, PolicyEngine as _RustPolicyEngine

    _policy_engine = _RustPolicyEngine.empty()
    _policy_path = os.environ.get("CC_POLICY_PATH", "")
    if _policy_path:
        try:
            _policy_engine = _RustPolicyEngine.from_file(_policy_path)
            logger.info(f"Policy engine loaded from {_policy_path}")
        except Exception as e:
            logger.warning(f"Failed to load policy engine from {_policy_path}: {e}")
except Exception as e:
    cbe = None
    logger.warning(f"CBE evaluation unavailable (non-fatal): {e}")


def _guardrail_engine_for_cbe():
    """`cc._guardrails` is either the Rust GuardrailEngine or a pure-Python
    fallback (see interceptor.py) depending on whether the Rust extension
    loaded. CBE's `cbe_evaluate` requires the native Rust type specifically
    — passing the Python fallback would fail. Only use it if it's the
    right type; None is a safe, already-handled "skip safety signals" path."""
    g = getattr(cc, "_guardrails", None)
    if _RustGuardrailEngine is None:
        return None
    return g if isinstance(g, _RustGuardrailEngine) else None


def _turn_task(messages, is_subagent=False):
    """(task, prompt kind) of a request for BM25 compression and CBE: the reminder-stripped text of the current
    human turn's prompt (the turn-start prompt during a tool loop; task notifications, command output, hooks,
    nudges, continued summaries and agent messages are skipped), "" when there is none, and who wrote the
    instruction (human | agent_message | subagent | notification | ... | none). The rule is Rust's
    (cc_runs::text::turn_task). Never raises: ("", "") on any error (CBE handles an empty task)."""
    try:
        return runs_turn_task(messages if isinstance(messages, list) else [], is_subagent)
    except Exception:
        return "", ""


def _build_cbe_context(system, messages, max_messages=6):
    """Join what the model was actually given this turn into one context
    string for CBE. Claude Code sends `system` as a list of content blocks,
    not a plain string — a naive `isinstance(system, str)` check leaves
    context empty for virtually all real traffic (this was the exact bug
    being fixed here). Also folds in the last `max_messages` messages'
    text/tool_result content, since the system prompt alone rarely contains
    the actual grounding evidence for a response — bounded to the most
    recent turns (not the full conversation) to keep this cheap on long
    Claude Code sessions, not for correctness reasons CBE itself requires.

    Never raises (like `_turn_task`): it runs inside the compression
    `try` in do_POST, so an exception here on a malformed request must not
    be what causes compression to be skipped. Returns whatever was gathered
    before any failure.
    """
    parts = []
    try:
        if isinstance(system, str):
            if system:
                parts.append(system)
        elif isinstance(system, list):
            for block in system:
                if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
                    parts.append(block["text"])

        if isinstance(messages, list):
            for msg in messages[-max_messages:]:
                if not isinstance(msg, dict):
                    continue
                content = msg.get("content", "")
                if isinstance(content, str):
                    if content:
                        parts.append(content)
                elif isinstance(content, list):
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        if block.get("type") == "text" and block.get("text"):
                            parts.append(block["text"])
                        elif block.get("type") == "tool_result":
                            tc = block.get("content", "")
                            if isinstance(tc, str) and tc:
                                parts.append(tc)
    except Exception:
        pass
    return "\n".join(p for p in parts if isinstance(p, str))


def _extract_tool_calls_and_allowed(data):
    """Pull this turn's tool_use/tool_result pairs and the request's declared
    tool names out of the raw (pre-compression) request body, for CBE's
    Behavioral signals (spec §3: unauthorized tools, fabricated args, wrong
    sequencing). Without this, CBE only ever checks content-quality/safety —
    it's blind to the failure modes that actually matter for an agent (did
    it call the right tool with real arguments), which is the whole reason
    this function exists.

    Anthropic's Messages API puts `tool_use` blocks in an assistant message's
    `content` and the matching `tool_result` in a LATER message, joined by
    `tool_use_id` — this walks the full message list once to pair them up.
    Never raises: runs inside the same try block as `_build_cbe_context`/
    `_turn_task`, must not be what breaks compression on a malformed
    request.

    Returns `(tool_calls_json: str, allowed_tools: list[str])`. `tool_calls_json`
    matches the Rust `ToolCallRecord` shape Task 11 documented:
    `{"tool", "args_json", "result_text", "status": "Success"|"Error", "timestamp"}`.
    """
    try:
        messages = data.get("messages", [])
        if not isinstance(messages, list):
            return "[]", []

        uses = {}  # tool_use_id -> (name, args_json)
        for msg in messages:
            if not isinstance(msg, dict) or msg.get("role") != "assistant":
                continue
            content = msg.get("content", "")
            if not isinstance(content, list):
                continue
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("id"):
                    uses[block["id"]] = (block.get("name", ""), json.dumps(block.get("input", {})))

        calls = []
        for i, msg in enumerate(messages):
            if not isinstance(msg, dict):
                continue
            content = msg.get("content", "")
            if not isinstance(content, list):
                continue
            for block in content:
                if not (isinstance(block, dict) and block.get("type") == "tool_result"):
                    continue
                tid = block.get("tool_use_id", "")
                name, args_json = uses.get(tid, ("", "{}"))
                result = block.get("content", "")
                if isinstance(result, list):  # tool_result content can itself be a block list
                    result = "".join(
                        b.get("text", "") for b in result if isinstance(b, dict) and b.get("type") == "text"
                    )
                calls.append({
                    "tool": name,
                    "args_json": args_json,
                    "result_text": result if isinstance(result, str) else "",
                    "status": "Error" if block.get("is_error") else "Success",
                    "timestamp": i,
                })

        allowed_tools = [
            t.get("name") for t in (data.get("tools") or [])
            if isinstance(t, dict) and t.get("name")
        ]
        return json.dumps(calls), allowed_tools
    except Exception:
        return "[]", []


def _trace_workspace(trace):
    """The workspace of the request a trace belongs to, or None when unknown (the strictest mode then applies)."""
    ident = getattr(trace, "identity", None)
    return (ident.get("workspace") or None) if isinstance(ident, dict) and not ident.get("unattributed") else None


def _cbe_protected_breakdown(context_text, task_text, response_text, tool_calls_json, allowed_tools):
    """The breakdown to store under Standard: from an evaluation of the inputs after the Rust storage gate (PII and
    secrets redacted), because the breakdown splits text into tokens (an SSN's digit groups, a key's lower-cased body)
    that no redaction of the stored strings can recognise. The scores stay those of the raw evaluation. Fails closed:
    the content-free breakdown."""
    from context_compiler import content_protect
    p = lambda s: content_protect.protect_text(s, strict=True) if s else s  # noqa: E731
    try:
        calls = json.loads(tool_calls_json or "[]")
        for c in calls if isinstance(calls, list) else ():
            if isinstance(c, dict):
                for k in ("args_json", "result_text"):
                    if isinstance(c.get(k), str):
                        c[k] = p(c[k])
        return cbe.evaluate_for_storage(
            context=p(context_text), task=p(task_text), response=p(response_text),
            tool_calls_json=json.dumps(calls), allowed_tools=allowed_tools,
            guardrail_engine=_guardrail_engine_for_cbe(), policy_engine=_policy_engine)["breakdown"]
    except Exception as e:
        logger.warning(f"CBE protected breakdown failed ({type(e).__name__}): content-free breakdown stored")
        return cbe.evaluate_for_storage(context=context_text, task=task_text, response=response_text,
                                        tool_calls_json=tool_calls_json, allowed_tools=allowed_tools,
                                        content_free=True)["breakdown"]


def _run_cbe_evaluation(sink, context_text, task_text, response_text, agent_id, span_id, tool_calls_json, allowed_tools,
                        run_id=None, turn_seq=None, prompt_kind=None, content_free=None, workspace=None):
    try:
        from context_compiler import privacy_mode
        # This runs on its own thread: the request's workspace is set here so the sink protects the breakdown under
        # that workspace's mode (None = the strictest mode in force anywhere, never looser).
        privacy_mode.CURRENT_WORKSPACE.set(workspace)
        content_free = (not STORE_CONTENT) if content_free is None else content_free
        if privacy_mode.current_mode(workspace) != "standard":
            content_free = True  # Encrypted / Sealed: scores and counts only, no text-derived breakdown
        evaluation = cbe.evaluate_for_storage(
            context=context_text, task=task_text, response=response_text,
            tool_calls_json=tool_calls_json, allowed_tools=allowed_tools,
            guardrail_engine=_guardrail_engine_for_cbe(),
            policy_engine=_policy_engine,
            content_free=content_free,  # content storage off: scores and counts, no concepts or entities
        )
        if not content_free:
            evaluation["breakdown"] = _cbe_protected_breakdown(context_text, task_text, response_text,
                                                               tool_calls_json, allowed_tools)
        sink.emit_cbe_evaluation(
            evaluation,
            # packet_id/span_id are UUID columns: "" is rejected by Postgres
            # ("invalid input syntax for type uuid"), so blanks go in as NULL.
            # No single packet_id represents a whole streamed response.
            packet_id=None,
            span_id=span_id or None,
            agent_id=agent_id,
            timestamp=time.time(),
            run_id=run_id, turn_seq=turn_seq, prompt_kind=prompt_kind or None,
        )
    except Exception as e:
        logger.warning(f"CBE evaluation failed (non-fatal): {type(e).__name__}")  # never the message: it can quote content


def _new_blocks():
    """Output byte counters of one call: the split's input (thinking / text / tool bytes, thinking seen)."""
    return {"thinking": 0, "text": 0, "tool": 0, "thinking_seen": False}


_now = time.monotonic  # the streamed-block clock (time analytics T11); tests inject their own


def _new_block_times():
    """Per kind [sum of closed blocks' first-to-last seconds, open block's first delta, its last]. Measured time of
    a kind = the sum of its blocks' deltas (not first-to-last over the reply); time to first token is not in it."""
    return {"thinking": [0.0, None, None], "text": [0.0, None, None], "tool": [0.0, None, None]}


def _block_times_row(times):
    """Measured times (ms) for the usage row via Rust `output_timing`; {} on any error (the columns stay NULL)."""
    try:
        from context_compiler import _core
        ms = {}
        for kind, col in (("thinking", "thinking_ms"), ("text", "answer_ms"), ("tool", "tool_request_ms")):
            s, first, last = times[kind]
            ms[col] = int(round(1000 * (s + (last - first if first is not None else 0.0))))
        out = json.loads(_core.output_timing(json.dumps([{"measured": ms, "model": ""}])))[0]
        if out.get("basis") != "measured":
            return {}
        return {"thinking_ms": out["thinking_ms"], "answer_ms": out["answer_ms"],
                "tool_request_ms": out["tool_request_ms"], "output_timing_basis": "measured"}
    except Exception as e:
        logger.warning("output timing not recorded (non-fatal): %s", type(e).__name__)
        return {}


def _nbytes(s):
    return len(s.encode("utf-8", "surrogatepass")) if isinstance(s, str) else 0


def _blocks_of_json_reply(body):
    """The same totals from a non-streamed Anthropic reply (Review Focus 4: stream or not, the same split).
    None when the body has no content blocks to measure. Never raises."""
    try:
        if not isinstance(body, dict):
            return None
        blocks = _new_blocks()
        if isinstance(body.get("choices"), list):  # OpenAI chat
            for c in body["choices"]:
                m = c.get("message") if isinstance(c, dict) else None
                if isinstance(m, dict):
                    blocks["text"] += _nbytes(m.get("content"))
                    for tc in m.get("tool_calls") or ():
                        fn = tc.get("function") if isinstance(tc, dict) else None
                        blocks["tool"] += _nbytes(fn.get("arguments")) if isinstance(fn, dict) else 0
            return blocks
        if isinstance(body.get("output"), list):  # OpenAI Responses
            for item in body["output"]:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "function_call":
                    blocks["tool"] += _nbytes(item.get("arguments"))
                for part in item.get("content") or () if item.get("type") == "message" else ():
                    if isinstance(part, dict) and part.get("type") == "output_text":
                        blocks["text"] += _nbytes(part.get("text"))
            return blocks
        content = body.get("content")
        if not isinstance(content, list):
            return None
        for b in content:
            t = b.get("type") if isinstance(b, dict) else None
            if t == "thinking":
                blocks["thinking_seen"] = True
                blocks["thinking"] += _nbytes(b.get("thinking"))
            elif t == "redacted_thinking":
                blocks["thinking_seen"] = True
            elif t == "text":
                blocks["text"] += _nbytes(b.get("text"))
            elif t == "tool_use":
                inp = b.get("input")
                # compact dumps vs the streamed partial_json can differ by a few bytes (spacing, \uXXXX escapes);
                # accepted: it only moves a few tokens between tool and thinking
                if inp:  # an empty input streams as no partial_json at all
                    blocks["tool"] += _nbytes(json.dumps(inp, separators=(",", ":"), ensure_ascii=False))
        return blocks
    except Exception as e:
        logger.warning("output blocks not measured (non-fatal): %s", type(e).__name__)
        return None


def _reply_blocks(body, gate_changed):
    """The blocks of a non-streamed reply; None when the tool gate changed the body (a withheld call is unmeasured,
    so its tokens would read as thinking)."""
    return None if gate_changed else _blocks_of_json_reply(body)


def _record_llm_usage(meta, usage, trace=None, estimated=False):
    """Store one call's real token usage (incl. prompt-cache reads/writes) for cost reporting. `estimated`: a streamed
    Responses create that ended without a terminal usage event (C3 R4): the row is the proxy's estimate, written with
    `estimated` set. The Responses routes of RA34 are never recorded or charged."""
    blocks = meta.pop("output_blocks", None) if isinstance(meta, dict) else None  # measured bytes, set by the reply
    completion = {k: meta.pop(k) for k in ("completion", "termination", "usage_basis")
                  if isinstance(meta, dict) and k in meta}  # hardening Task 8: streams only
    times = meta.pop("output_times", None) if isinstance(meta, dict) else None  # streamed block times (T11)
    route = (meta or {}).get("route")
    if route in _RESPONSES_UNCHARGED:
        if trace is not None:
            trace.step("usage_record", "skipped", f"responses {route}: never charged")
        return
    _guard_usage(meta, usage, trace)
    _budget_charge(meta, usage)
    family = str((meta or {}).get("family") or "")
    from context_compiler.llm_usage import usage_row
    try:  # the mapping is Rust's (RA32); a core without it records nothing (fail open, logged by type)
        mapped = usage_row(meta.get("model", ""), usage, family=family)
    except Exception as e:
        logger.warning("LLM usage not mapped (non-fatal): %s", type(e).__name__)
        if trace is not None:
            trace.step("usage_record", "error", "usage not mapped", detail={"error": type(e).__name__})
        return
    _quality_cost(meta, mapped)
    if (meta or {}).get("upstream_id"):  # plan 2026-11-08 S6: never the default price; the row says so
        from context_compiler.cost_tracker import price_known
        mapped["upstream_id"] = str(meta["upstream_id"])[:40]
        mapped["upstream_wire"] = str(meta.get("upstream_wire") or "")[:16] or None
        mapped["unpriced"] = bool(meta.get("upstream_unpriced")) or not price_known(
            str(mapped.get("model") or meta.get("model") or ""), wire=meta.get("upstream_wire"))
    if not estimated:
        _cache_guard_usage(meta, mapped, trace)
    mapped.update(completion)
    if estimated:
        mapped["estimated"] = True
    else:  # the output split and harness ride real usage only; any failure records the call without them
        try:
            from context_compiler.llm_usage import harness_of, output_split
            if blocks is not None:
                mapped.update(output_split(family, usage, blocks))
            mapped["harness"] = harness_of((meta or {}).get("user_agent", ""))
        except Exception as e:
            logger.warning("output split not recorded (non-fatal): %s", type(e).__name__)
            for k in ("thinking_tokens", "text_tokens", "tool_tokens", "output_split_basis"):
                mapped.pop(k, None)
        if times is not None:  # streamed replies only; {} on failure: NULL columns, the estimate path covers them
            mapped.update(_block_times_row(times))
    if pg_sink is None:
        if trace is not None and otel_exporter is not None:  # the exporter prices the request without a database
            trace.usage_row = mapped
        if trace is not None:
            trace.step("usage_record", "skipped", "no database" + ("; usage estimated" if estimated else ""),
                       detail={"estimated": True} if estimated else None)
        return
    # usage_row also records cache_write_1h_tokens from usage.cache_creation.ephemeral_1h_input_tokens,
    # so 1-hour cache writes are priced at 2x input rather than the 5-minute 1.25x.
    row = {**mapped, "agent_id": getattr(cc, "agent_id", ""),
           "span_id": meta.get("span_id"), "request_bytes_original": meta.get("request_bytes_original", 0),
           "request_bytes_sent": meta.get("request_bytes_sent", 0), "request_id": meta.get("request_id"),
           "run_id": meta.get("run_id"), "turn_seq": meta.get("turn_seq")}
    if trace is not None:
        try:  # arrival at the proxy -> the reply's usage received (streams: message_stop), in ms
            row["latency_ms"] = int(round(trace.elapsed_ms()))
        except Exception:
            pass
        ov = _proxy_overhead_ms(trace)
        if ov is not None:
            row["proxy_overhead_ms"] = ov
        trace.usage_row = row  # the trace writer turns it into this request's cc_runs delta
        nums = {k: row.get(k, 0) for k in ("input_tokens", "cache_read_tokens", "cache_write_tokens",
                                           "cache_write_1h_tokens", "output_tokens")}
        if estimated:  # C3 R4: no terminal usage event; the estimate is recorded and charged, and says so
            trace.step("usage_record", "applied",
                       f"estimated (stream ended without usage): in {nums['input_tokens']:,}, "
                       f"out {nums['output_tokens']:,}", detail={**nums, "estimated": True})
        else:
            trace.step("usage_record", "applied",
                       f"in {nums['input_tokens']:,}, cache read {nums['cache_read_tokens']:,}, "
                       f"cache write {nums['cache_write_tokens']:,}, out {nums['output_tokens']:,}", detail=nums)

    def _write():
        try:
            pg_sink.emit_llm_usage(row)
        except Exception as e:
            _note_usage_insert_failure(e, row.get("request_id"))  # fail-open: counted and logged, never raised
    threading.Thread(target=_write, daemon=True).start()


def _record_cbe_evaluation(context_text, task_text, response_text, agent_id, span_id="", tool_calls_json="[]", allowed_tools=None,
                           run_id=None, turn_seq=None, trace=None, prompt_kind=None):
    """Run CBE (+ policy if configured) and write the result. Fails open:
    any exception here is logged and swallowed, never raised — this is
    observability bolted onto a critical request path and must never
    break a real response delivery. Runs on a daemon thread so neither the
    evaluation nor the Postgres write adds latency to the proxied response
    (for streams, this is called before the final bytes reach the client)."""
    try:
        if trace is not None:  # the cbe_eval recording step
            trace.recorded["cbe"] = ("no reply text" if not response_text else "no database" if pg_sink is None
                                     else "CBE unavailable" if cbe is None else "queued")
        if not response_text or pg_sink is None or cbe is None:
            return
        # the thread runs in a copy of this request's context, so the client profile's privacy floor reaches it
        threading.Thread(
            target=_contextvars.copy_context().run,
            args=(_run_cbe_evaluation, pg_sink, context_text or "", task_text or "", response_text, agent_id, span_id,
                  tool_calls_json or "[]", allowed_tools or [], run_id, turn_seq, prompt_kind,
                  # Task 4b: narrow-only, the install's setting AND this request's client profile
                  not (STORE_CONTENT and (trace is None or _client_limits(trace)["store_content"])),
                  _trace_workspace(trace)),
            name="cc-cbe-eval", daemon=True,
        ).start()
    except Exception as e:
        logger.warning(f"CBE evaluation failed (non-fatal): {type(e).__name__}")  # never the message: it can quote content

# ── Proxy Server ──
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
import http.client

UPSTREAM = os.environ.get("CC_UPSTREAM", "https://api.anthropic.com")
# The upstream host must be a listed provider (built-in table plus CC_PROVIDERS_FILE) or a host that cannot leave the
# machine; anything else is refused `unsupported_provider` on every forwarded route and never contacted (the decision
# is the core's: cc-policy providers). None: the upstream may be used.
from context_compiler import provider_profiles as _provider_profiles
UPSTREAM_REFUSAL = _provider_profiles.check(UPSTREAM)
UPSTREAM_REFUSAL_MESSAGE = None
if UPSTREAM_REFUSAL is None and _provider_profiles.wire_api(UPSTREAM) == "bedrock":
    # AWS Bedrock is a listed provider but never a proxied one: every request is SigV4-signed by the caller over its own
    # host, path and body, so the proxy can neither forward a body it has redacted (the signature would no longer
    # match) nor sign for the caller (it holds no AWS credentials, and will not). Refused 400, nothing sent; the
    # governed route is the embedded runtime, which sits at the SDK method before the request is signed (P2).
    UPSTREAM_REFUSAL = "unsupported_provider"
    UPSTREAM_REFUSAL_MESSAGE = ("AgentQila: AWS Bedrock calls are SigV4-signed by the caller, so the proxy cannot govern "
                                "them (unsupported_provider); use the embedded runtime: Runtime.wrap on a boto3 "
                                "bedrock-runtime client or an @aws-sdk/client-bedrock-runtime client")
if UPSTREAM_REFUSAL is None and _provider_profiles.wire_api(UPSTREAM) == "cohere":
    # Cohere is a listed provider but the proxy has no Cohere request path (no scan, guard, tool gate or stream
    # handling for /v2/chat), so forwarding would send content ungoverned. Refused 400, nothing sent; the governed route
    # is the embedded runtime (Runtime.wrap on a cohere ClientV2 / cohere-ai client).
    UPSTREAM_REFUSAL = "unsupported_provider"
    UPSTREAM_REFUSAL_MESSAGE = ("AgentQila: the proxy does not govern Cohere calls (unsupported_provider); use the "
                                "embedded runtime: Runtime.wrap on a cohere ClientV2 or a cohere-ai client")
_providers_audit = _provider_profiles.audit()  # CC_PROVIDERS_FILE at startup: codes only, never values
if _providers_audit is not None and not _providers_audit["ok"]:
    logger.warning("CC_PROVIDERS_FILE refused (%s); the built-in provider table is in force",
                   ", ".join(sorted({i["code"] for i in _providers_audit["issues"]})))
# Capabilities (docs/capabilities.md): an upstream whose provider is switched off (`provider:<id>` excluded, or not in an
# `only:` list) is refused `provider_excluded`, naming the deciding level; never contacted, never routed around.
from context_compiler import capabilities as _capabilities
if UPSTREAM_REFUSAL is None:
    _cap_refusal = _capabilities.check_provider(UPSTREAM)
    if _cap_refusal is not None:
        UPSTREAM_REFUSAL = _cap_refusal["code"]
        UPSTREAM_REFUSAL_MESSAGE = "AgentQila: " + _capabilities.message(_cap_refusal)
        logger.warning("CC_UPSTREAM provider is switched off by the capabilities (%s): every forwarded request is "
                       "refused", _capabilities.message(_cap_refusal))
_capabilities_audit = _capabilities.audit()
if _capabilities_audit is not None and not _capabilities_audit["ok"]:
    logger.warning("capabilities file refused (%s); zero config is in force",
                   ", ".join(sorted({i["code"] for i in _capabilities_audit["issues"]})))
if UPSTREAM_REFUSAL is not None and UPSTREAM_REFUSAL_MESSAGE is None:
    logger.warning("CC_UPSTREAM host is not a supported provider (%s): every forwarded request is refused; "
                   "add a profile in CC_PROVIDERS_FILE (docs/providers.md)", UPSTREAM_REFUSAL)
_upstream = urllib.parse.urlsplit(UPSTREAM)
ANTHROPIC_API = _upstream.netloc
UPSTREAM_SCHEME = _upstream.scheme or "https"
API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
PROXY_PORT = int(os.environ.get("CC_PROXY_PORT", "8760"))

# Streamed text is released in batches, keeping at least this many chars back so a secret
# spanning a batch boundary is caught before any part of it is sent; an open secret prefix (an unclosed
# `token = "`, an `sk-` run, URL userinfo, a Bearer token) is held too, whatever its length
# (cc_safety::stream_hold, _core.stream_release_point; C3 R3 Task 4 fix round 1)
TEXT_HOLDBACK = 256

# Headers that must not be copied from upstream to client
HOP_HEADERS = {"transfer-encoding", "content-encoding", "content-length", "connection"}

# Track per-session
total_input_original = 0
total_input_compressed = 0
total_calls = 0
span_ctx = None

# Handler threads share the interceptor, tracker and counters; this serializes access to them.
# Network I/O happens outside the lock, so streams never block other requests.
_cc_lock = threading.Lock()
# The byte totals only (total_input_original / total_input_compressed), updated after `_cc_lock` is released.
_totals_lock = threading.Lock()


UPSTREAM_TIMEOUTS = _upstream_deadline.Timeouts.from_env()  # hardening D4: CC_UPSTREAM_* (connect/header/idle/deadline)
from context_compiler import upstream_routes as _upstream_routes


def upstream_pool_settings(env=None):
    """Upstream connection reuse (docs/proxy-connections.md): `(on, per_host, total, idle_s)`. `CC_PROXY_UPSTREAM_POOL`
    (default on; 0 opens a connection per call, as before), `CC_PROXY_UPSTREAM_POOL_PER_HOST` (idle connections kept
    per scheme, host and port: default 32), `CC_PROXY_UPSTREAM_POOL_TOTAL` (idle connections kept in all: default 128)
    and `CC_PROXY_UPSTREAM_POOL_IDLE_S` (an idle connection older than this is closed, not reused: default 30, below
    the idle timeouts providers and balancers usually apply)."""
    env = os.environ if env is None else env

    def num(name, default, lo, hi, cast):
        try:
            return min(max(cast((env.get(name) or "").strip() or default), lo), hi)
        except ValueError:
            return default

    on = (env.get("CC_PROXY_UPSTREAM_POOL") or "1").strip().lower() not in ("0", "false", "off", "no")
    return (on, num("CC_PROXY_UPSTREAM_POOL_PER_HOST", 32, 1, 1024, int),
            num("CC_PROXY_UPSTREAM_POOL_TOTAL", 128, 1, 4096, int),
            num("CC_PROXY_UPSTREAM_POOL_IDLE_S", 30.0, 0.1, 600.0, float))


def _socket_quiet(sock):
    """The health check on reuse: an idle connection is usable only while nothing can be read from it. Readable means
    the server closed it (end of stream, reset) or sent bytes nobody asked for; either way it is never used again.
    Anything that cannot be checked is not quiet."""
    try:
        if sock.fileno() < 0:
            return False
        pending = getattr(sock, "pending", None)
        if pending is not None and pending():
            return False  # TLS: decrypted bytes already waiting
        import select
        if hasattr(select, "poll"):
            p = select.poll()
            p.register(sock.fileno(), select.POLLIN | select.POLLERR | select.POLLHUP)
            return not p.poll(0)
        return not select.select([sock], [], [sock], 0)[0]
    except Exception:
        return False


def _socket_close(sock):
    try:
        sock.close()
    except Exception:
        pass


class _UpstreamPool:
    """Idle upstream connections, keyed by (scheme, host, port, TLS context): bounded per key and in all, newest
    first, each closed once older than `idle_s`. Thread-safe. Holds sockets only: never a credential, and a connection
    made for one host and port is never handed out for another."""

    def __init__(self, on=True, per_host=32, total=128, idle_s=30.0):
        self.on, self.per_host, self.total, self.idle_s = on, per_host, total, idle_s
        self._lock = threading.Lock()
        self._idle = {}  # key -> [(socket, idle since)], oldest first
        self._n = 0
        self._closed = False
        self._counts = {"opened": 0, "reused": 0, "retried": 0, "discarded": 0}

    def count(self, what):
        with self._lock:
            self._counts[what] += 1

    def take(self, key):
        """The most recently used idle connection for `key` that is young enough and quiet, or None. One that fails
        either check is closed."""
        if not self.on:
            return None
        while True:
            with self._lock:
                q = self._idle.get(key)
                if not q:
                    return None
                sock, since = q.pop()
                self._n -= 1
                if not q:
                    del self._idle[key]
            if time.monotonic() - since <= self.idle_s and _socket_quiet(sock):
                self.count("reused")
                return sock
            _socket_close(sock)
            self.count("discarded")

    def give(self, key, sock):
        """Keep `sock` for `key`; True when kept (the caller must not use or close it again). Over a cap, the oldest
        idle connection (of this key, then of all) is closed to make room."""
        if not self.on:
            return False
        now, drop = time.monotonic(), []
        with self._lock:
            if self._closed:
                return False
            for k in list(self._idle):  # at most `total` entries: every connection past its age goes now
                q = self._idle[k]
                while q and now - q[0][1] > self.idle_s:
                    drop.append(q.pop(0)[0])
                if not q:
                    del self._idle[k]
            q = self._idle.setdefault(key, [])
            if len(q) >= self.per_host:
                drop.append(q.pop(0)[0])
            q.append((sock, now))
            self._n = sum(len(v) for v in self._idle.values())
            while self._n > self.total:
                oldest = min((k for k in self._idle if self._idle[k]), key=lambda k: self._idle[k][0][1])
                drop.append(self._idle[oldest].pop(0)[0])
                if not self._idle[oldest]:
                    del self._idle[oldest]
                self._n -= 1
            self._counts["discarded"] += len(drop)
        for s in drop:
            _socket_close(s)
        return True

    def close_all(self):
        """Shutdown: every idle connection is closed and nothing is kept from now on."""
        with self._lock:
            self._closed = True
            socks = [s for q in self._idle.values() for s, _ in q]
            self._idle.clear()
            self._n = 0
        for s in socks:
            _socket_close(s)

    def status(self):
        """/__cc_status.connections.upstream_pool: limits and counts, no host names beyond a count."""
        with self._lock:
            return {"enabled": self.on, "per_host": self.per_host, "total": self.total, "idle_s": self.idle_s,
                    "idle": self._n, "hosts": len(self._idle), **self._counts}


_UPSTREAM_POOL = _UpstreamPool(*upstream_pool_settings())


class _UpstreamResponse(http.client.HTTPResponse):
    """An upstream reply that knows whether it ended cleanly, for the pool's rule (_DeadlineMixin.close)."""

    def __init__(self, sock, *a, **k):
        super().__init__(sock, *a, **k)
        self._cc_rsock, self._cc_early, self._cc_extra, self._cc_chunks_done = sock, False, None, False

    def _read_status(self):
        """The status line of the next reply that is not an interim one: 102 Processing, 103 Early Hints and the other
        1xx replies (not 101, which is no interim reply, and not 100, which http.client skips itself) are read and
        dropped here, headers included, so the final reply is what the proxy relays."""
        while True:
            version, status, reason = super()._read_status()
            if status == 101 or not 102 <= status < 200:
                return version, status, reason
            http.client._read_headers(self.fp)

    def _read_and_discard_trailer(self):  # http.client calls this once, after a chunked body's last chunk
        super()._read_and_discard_trailer()
        self._cc_chunks_done = True

    def _cc_body_done(self):
        return self._cc_chunks_done if self.chunked else self.length == 0

    def _close_conn(self):
        if self._cc_extra is None:
            self._cc_extra = self._cc_peek_extra()
        super()._close_conn()

    def close(self):
        if self.fp is not None and not self._cc_body_done():
            self._cc_early = True  # closed before the end of the body: the connection is never reused
        super().close()

    def _cc_peek_extra(self):
        """True when the reader already holds bytes beyond this reply (a server that sent more than it was asked
        for: the next reply on this connection could not be trusted), or when that cannot be checked."""
        fp, sock = self.fp, self._cc_rsock
        if fp is None:
            return True
        try:
            prev = sock.gettimeout()
            sock.settimeout(0)
            try:
                return bool(fp.peek(1))
            except (BlockingIOError, ssl.SSLWantReadError):
                return False
            finally:
                sock.settimeout(prev)
        except Exception:
            return True

    def _cc_reusable(self):
        return (self.status >= 200 and not self.will_close and not self._cc_early and self._cc_body_done()
                and self._cc_extra is False)


class _DeadlineMixin:
    """hardening Task 5: one Deadline per upstream call. connect() waits at most the connect budget, the request and
    the response headers the header budget, and every body read after the headers the idle budget (the overall
    deadline bounds them all; _arm_upstream refreshes it before each streamed read).

    Connection reuse (docs/proxy-connections.md): connect() first takes an idle connection to the same (scheme, host,
    port) from _UPSTREAM_POOL, and close() gives the connection back when the reply ended cleanly (see close). The
    object itself is still one per call: only the socket is shared, one call at a time."""

    _cc_reused = False   # this call runs on a connection taken from the pool
    _cc_fresh = False    # the retry: never from the pool
    _cc_discard = False  # set by _close_upstream: closed for good, whatever state the reply is in
    _cc_resp = None
    _cc_replay = None
    _cc_tls = "default"

    def _cc_pool_key(self):
        """(scheme, host, port, TLS context): never a credential, a path or a header."""
        tls = isinstance(self, http.client.HTTPSConnection)
        return ("https" if tls else "http", (self.host or "").lower(), self.port, self._cc_tls if tls else "")

    def connect(self):
        self._cc_deadline.phase = "connect"
        self._cc_reused = False
        if not self._cc_fresh:
            sock = _UPSTREAM_POOL.take(self._cc_pool_key())
            if sock is not None:
                self.sock = self._cc_sock = sock
                self._cc_reused = True
                self._cc_deadline.arm(sock, "header")
                return
        self.timeout = self._cc_deadline.next_wait("connect")
        try:
            super().connect()
        except Exception as e:  # a table row's breaker counts it (plan 2026-11-08 S7); re-raised unchanged
            METRICS.upstream_errors.inc(family=getattr(_METRIC_CTX, "family", "other"))
            _circuit_failure(self, type(e).__name__)
            raise
        _UPSTREAM_POOL.count("opened")
        self._cc_sock = self.sock  # kept: http.client drops conn.sock after a Connection: close reply's headers
        self._cc_deadline.arm(self.sock, "header")

    # The request as it was put together, so it can be sent once more (see _cc_resend).
    def putrequest(self, method, url, *a, **k):
        self._cc_replay = [("putrequest", (method, url, *a), k)]
        super().putrequest(method, url, *a, **k)

    def putheader(self, header, *values):
        if self._cc_replay is not None:
            self._cc_replay.append(("putheader", (header, *values), {}))
        super().putheader(header, *values)

    def endheaders(self, message_body=None, **k):
        self._cc_body, self._cc_body_kw = message_body, k
        try:
            super().endheaders(message_body, **k)
        except OSError as e:
            # The write to a reused connection failed (the server had closed it while it was idle): the request did
            # not reach the server whole (headers and a bytes body go out in one write, framed by Content-Length), so
            # it cannot have been acted on. Sent once more on a new connection, whatever the method. Never a timeout.
            if not (self._cc_reused and self._cc_replayable() and not isinstance(e, (socket.timeout, TimeoutError))):
                raise
            self._cc_resend()

    def _cc_replayable(self):
        return self._cc_replay is not None and (self._cc_body is None or isinstance(self._cc_body, (bytes, bytearray)))

    def _cc_resend(self):
        """The retry rule's one resend: the pooled connection is closed for good and the same request is written to a
        new connection (the pool is not asked again). A failure here is the call's failure."""
        _UPSTREAM_POOL.count("retried")
        self._cc_fresh, self._cc_resp = True, None
        super().close()
        for name, a, k in self._cc_replay:
            getattr(super(), name)(*a, **k)
        super().endheaders(self._cc_body, **self._cc_body_kw)

    def close(self):
        """Give the connection back to the pool when ALL of these hold, else close it: a reply was received and it
        was not an interim (1xx) one; its body was read to its end (never closed early: an abandoned stream, a
        timeout, a policy cut); the server did not announce `Connection: close` and the body was not delimited by
        the close; no byte beyond the reply was buffered; nothing marked the connection for discard."""
        resp, sock = self._cc_resp, self.sock
        self._cc_resp = None
        if sock is not None and resp is not None and not self._cc_discard and _UPSTREAM_POOL.on:
            try:
                resp.close()  # a body not read to its end is marked early here
                clean = resp._cc_reusable()
            except Exception:
                clean = False
            if clean and _UPSTREAM_POOL.give(self._cc_pool_key(), sock):
                self.sock = self._cc_sock = None  # the pool's now: nothing here may touch it again
        if self.sock is not None and resp is not None and _UPSTREAM_POOL.on:
            _UPSTREAM_POOL.count("discarded")
        super().close()

    def getresponse(self):
        if self.sock is not None:
            self._cc_deadline.arm(self.sock, "header")
        family, t_up = getattr(_METRIC_CTX, "family", "other"), time.perf_counter()
        try:
            try:
                response = super().getresponse()
            except ConnectionError:
                # A reused connection that ended before any reply (http.client.RemoteDisconnected, a reset): the
                # server most likely closed it as the request was written, but the request was sent whole and may
                # have been processed. Sent again (once, on a new connection) only when repeating it is harmless:
                # GET and HEAD. A POST or DELETE is never repeated: the caller gets the 502 and decides.
                if not (self._cc_reused and self._cc_replayable() and self._cc_replay[0][1][0] in ("GET", "HEAD")):
                    raise
                self._cc_resend()
                response = super().getresponse()
        except Exception as e:
            METRICS.upstream_errors.inc(family=family)
            _circuit_failure(self, type(e).__name__)
            raise
        self._cc_resp = response
        METRICS.upstream_latency.observe(time.perf_counter() - t_up, family=family)
        if response.status >= 500:
            _circuit_failure(self, f"http_{response.status}")
        else:
            _circuit_success(self)
        response._cc_conn = self
        if (getattr(self, "_cc_no_redirect", False) and 300 <= response.status < 400 and response.status != 304
                and not getattr(self, "_cc_conditional", False)):
            # plan 2026-11-08 S2: a redirect is never followed nor relayed (its Location could send the client, and
            # its credential, anywhere): the call fails as `upstream_redirect` (502, D9 public shape)
            status = response.status
            try:
                response.close()
            finally:
                self.close()
            raise _upstream_deadline.UpstreamRedirect(status)
        self._cc_deadline.arm(getattr(self, "_cc_sock", None), "idle")
        return response


_UPSTREAM_SOCKET = socket.socket
_TCP_MAXRT = 5  # Windows ws2ipdef.h: the max SYN/data retransmission time in whole seconds (no Python constant)


def _upstream_create_connection(address, timeout=None, source_address=None, *a, **k):
    """http.client's connect hook for upstream calls. Windows: a socket with a timeout connects through a select()
    that waits up to a ~15 ms timer tick (measured +10 ms p50 per proxied call), so the connect is blocking, bounded
    by TCP_MAXRT (the connect budget, whole seconds rounded up); the phase timeouts are set right after. Elsewhere the
    usual timed connect (poll is precise)."""
    if os.name != "nt" or not timeout:
        return socket.create_connection(address, timeout, source_address)
    host, port = address
    err = None
    for af, kind, proto, _name, sa in socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM):
        s = _UPSTREAM_SOCKET(af, kind, proto)
        try:
            try:
                s.setsockopt(socket.IPPROTO_TCP, _TCP_MAXRT, max(1, int(-(-float(timeout) // 1))))
                bounded = True
            except OSError:  # an old or unusual stack: the timed connect (slower, never failing every call)
                s.settimeout(timeout)
                bounded = False
            if source_address:
                s.bind(source_address)
            s.connect(sa)  # blocking, bounded by TCP_MAXRT (or the timed connect above)
            if bounded:
                try:  # the stream after the connect is never capped by the connect budget: back to the OS default
                    s.setsockopt(socket.IPPROTO_TCP, _TCP_MAXRT, 0)
                except OSError:
                    pass
            s.settimeout(timeout)
            return s
        except OSError as e:
            err = e
            s.close()
    raise err if err is not None else OSError("getaddrinfo returned nothing")


class _UpstreamHTTP(_DeadlineMixin, http.client.HTTPConnection):
    pass


class _UpstreamHTTPS(_DeadlineMixin, http.client.HTTPSConnection):
    pass


#: The client's provider credential headers, dropped under profile auth proxy_key / ref (plan 2026-11-08 S3).
_CLIENT_CREDENTIAL_HEADERS = frozenset({"authorization", "x-api-key", "api-key", "x-goog-api-key",
                                        "chatgpt-account-id"})
#: Table rows (plan 2026-11-08): a verifying TLS context, hostname checked; no per-row switch turns it off.
_UPSTREAM_TLS = ssl.create_default_context()


def _connect(up=None):
    """One upstream connection: the single CC_UPSTREAM (`up` None: exactly as before), or a routed table row
    (`upstream_routes.Upstream`: its own host, scheme and timeouts, TLS verified). Same deadline and connect hook."""
    if up is None:
        cls = _UpstreamHTTP if UPSTREAM_SCHEME == "http" else _UpstreamHTTPS
        conn = cls(ANTHROPIC_API)
        timeouts = UPSTREAM_TIMEOUTS
    else:
        conn = _UpstreamHTTP(up.host) if up.scheme == "http" else _UpstreamHTTPS(up.host, context=_UPSTREAM_TLS)
        timeouts = up.timeouts
        conn._cc_no_redirect = True  # a table row's 3xx is never followed nor relayed (502 upstream_redirect)
        conn._cc_tls = "table"  # its own TLS context: never shares an idle connection with the legacy one
    conn.response_class = _UpstreamResponse
    conn._cc_deadline = _upstream_deadline.Deadline(timeouts)
    conn._create_connection = _upstream_create_connection  # Windows: no timed connect (see the hook)
    return conn


class _LegacyUpstream:
    """No CC_UPSTREAMS_FILE: CC_UPSTREAM as a one-row table. Every attribute reads the module setting when used, so the
    proxy behaves exactly as before (and the settings stay the ones tests and operators set)."""

    id = "default"
    family = None
    base_path = ""
    enabled = True

    @property
    def host(self):
        return ANTHROPIC_API

    @property
    def scheme(self):
        return UPSTREAM_SCHEME

    @property
    def timeouts(self):
        return UPSTREAM_TIMEOUTS

    @property
    def refusal(self):
        return UPSTREAM_REFUSAL

    @property
    def refusal_message(self):
        return UPSTREAM_REFUSAL_MESSAGE

    @property
    def wire(self):
        return _upstream_provider(UPSTREAM)

    def target(self, path):
        return path


LEGACY_UPSTREAM = _LegacyUpstream()

#: Plan 2026-11-08 S7 (owner decision D4 proposal): a table row's breaker opens after this many consecutive failures
#: (connect error, timeout before the headers, 5xx) for CIRCUIT_OPEN_S, then lets one probe through. Legacy mode
#: (no table) has no breaker. 0 disables it.
CIRCUIT_FAILURES = max(0, int(os.environ.get("CC_UPSTREAM_CIRCUIT_FAILURES", "5") or 5))
CIRCUIT_OPEN_S = float(os.environ.get("CC_UPSTREAM_CIRCUIT_OPEN_S", "30") or 30)
_BREAKERS = {}
_LAST_ERROR = {}
_BREAKER_LOCK = threading.Lock()


def _breaker(up):
    """The row's breaker (core `CircuitBreaker`), created on first use."""
    with _BREAKER_LOCK:
        b = _BREAKERS.get(up.id)
        if b is None:
            b = _BREAKERS[up.id] = _core.CircuitBreaker(CIRCUIT_FAILURES, CIRCUIT_OPEN_S)
        return b


def _circuit_failure(conn, exc_name):
    b = getattr(conn, "_cc_breaker", None)
    if b is not None:
        b.failure(time.monotonic())
        with _BREAKER_LOCK:
            _LAST_ERROR[conn._cc_up_id] = exc_name[:40]


def _circuit_success(conn):
    b = getattr(conn, "_cc_breaker", None)
    if b is not None:
        b.success(time.monotonic())



def _load_upstreams(env=None):
    """The upstream allow-list CC_UPSTREAMS_FILE names (plan 2026-11-08), or None without one (the single
    CC_UPSTREAM, unchanged). A row whose provider the capabilities switch off is refused like CC_UPSTREAM would be.
    Logs codes only, never a value."""
    env = os.environ if env is None else env
    table = _upstream_routes.load(env, default_keys=PROVIDER_KEYS, base_timeouts=UPSTREAM_TIMEOUTS)
    if table is None:
        return None
    if not table.ok:
        logger.warning("CC_UPSTREAMS_FILE refused (%s): every forwarded request is refused upstreams_file_invalid",
                       ", ".join(sorted({i.get("code", "?") for i in table.audit.get("issues", [])})))
        return table
    for up in table.rows.values():
        if up.refusal is None:
            cap = _capabilities.check_provider(f"{up.scheme}://{up.host}{up.base_path}")
            if cap is not None:
                up.refusal, up.refusal_message = cap["code"], "AgentQila: " + _capabilities.message(cap)
        if up.refusal is not None:
            logger.warning("upstream %s refused (%s): requests routed to it are refused", up.id, up.refusal)
    logger.info("upstreams: %s", ", ".join(f"{u.id}={u.host} ({u.family})" for u in table.rows.values()))
    return table


UPSTREAMS = _load_upstreams()


def _same_host(a, b, scheme_a="https", scheme_b="https"):
    """Two Host values naming the same server, compared as the gateway registry compares them
    (gateway_upstream.host_key: scheme, lower-case host without a trailing dot or brackets, port with defaults)."""
    ka = _gateway_upstream.host_key(f"{scheme_a}://{a}")
    return ka is not None and ka == _gateway_upstream.host_key(f"{scheme_b}://{b}")


def _upstreams_status():
    """/__cc_status.upstreams: ids, hosts, families and refusal codes per row (never a key) and the rows refused now
    (count and reasons: load-time refusals and the last gateway verdict). None without a table."""
    if UPSTREAMS is None:
        return None
    st = UPSTREAMS.status()
    reasons = {}
    for u in st.get("upstreams", []):
        b = _BREAKERS.get(u["id"])
        u["circuit"] = b.state(time.monotonic()) if b is not None else "closed"  # plan 2026-11-08 S7
        u["last_error_class"] = _LAST_ERROR.get(u["id"])
        why = u.get("refusal") or _ROW_VERDICTS.get(u["id"])
        if why:
            reasons[why] = reasons.get(why, 0) + 1
    st["upstream_rows_refused"] = {"count": sum(reasons.values()), "reasons": reasons}
    return st


#: The last gateway verdict per row id (`gateway_host`, `gateway_registry_unavailable`, or None), for the status.
_ROW_VERDICTS = {}


def _gateway_row_refusal(up, gateways):
    """None when `up` may be used, `gateway_host` when its host is a registered gateway's (host_key equality), or
    `gateway_registry_unavailable` when the registry cannot be read (this request only). Codes only."""
    try:
        hosts = gateways.gateway_hosts()
    except Exception as e:
        logger.warning("gateway hosts not readable (%s): request refused", type(e).__name__)
        code = "gateway_registry_unavailable"
    else:
        code = "gateway_host" if _gateway_upstream.host_key(f"{up.scheme}://{up.host}") in hosts else None
    _ROW_VERDICTS[up.id] = code
    return code


def _warn_shared_table(table, mode):
    """Shared mode with more than one row: no per-workspace upstream registration exists in this release, so any
    token holder reaches any enabled row with that row's install key."""
    if mode == "shared" and table is not None and table.ok and len(table.rows) > 1:
        logger.warning("CC_UPSTREAMS_FILE has %d rows in shared mode: there is no per-workspace upstream registration; "
                       "every token holder can reach every enabled row with its install key", len(table.rows))


def _read_upstream(response):
    """A non-streamed upstream reply body, read in bounded slices with the idle budget re-armed before each (so the
    overall deadline holds; raises a socket.timeout once it passed). A response not from _connect: read() as before."""
    if getattr(response, "_cc_conn", None) is None:
        return response.read()
    parts = []
    while True:
        _arm_upstream(response, "idle")
        part = response.read1(65536)
        if not part:
            if response.length:  # the reply ended before its Content-Length: never relayed as a complete answer
                raise http.client.IncompleteRead(b"".join(parts), response.length)
            return b"".join(parts)
        parts.append(part)


def _client_write(wfile, data):
    """Write to the client; a disconnect is marked as the client's (`_cc_client`), apart from an upstream reset.
    `wfile` may be a proxy_drain.Stream (a relayed SSE stream the shutdown can end with an error event): it writes
    under its lock and raises ProxyGoingAway once the stream was ended."""
    try:
        if isinstance(wfile, _proxy_drain.Stream):
            wfile.write(data)
        else:
            wfile.write(data)
            wfile.flush()
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError) as e:
        e._cc_client = True
        raise


def _close_upstream(response):
    """Close an upstream reply and its connection's socket (hardening Task 6): the provider sees the call end."""
    conn = getattr(response, "_cc_conn", None)
    if conn is not None:
        try:
            conn._cc_discard = True  # never back into the pool: closed for good
        except AttributeError:
            pass
    for obj in (response, conn, getattr(conn, "_cc_sock", None)):
        try:
            if obj is not None:
                obj.close()
        except Exception:
            pass


def _arm_upstream(response, phase):
    """Set the upstream socket's timeout for the next read of `response` (idle budget, bounded by the overall
    deadline; raises a socket.timeout once that passed). No-op for a response not from _connect."""
    conn = getattr(response, "_cc_conn", None)
    sock = getattr(conn, "_cc_sock", None)
    if sock is None or getattr(response, "fp", True) is None or sock.fileno() == -1:
        return  # no socket, or the reply was read to its end and http.client closed it
    conn._cc_deadline.arm(sock, phase)


#: The cc_safety::secret_guard bindings the proxy's secret guard and reply scan need (Task 4b).
SECRET_GUARD_FUNCTIONS = ("secret_guard_decide", "secret_guard_fail_strict", "secret_guard_outcome",
                          "secret_guard_pii_outcome", "secret_guard_reply_blocked", "secret_guard_reply_finding",
                          "stream_release_point", "stream_unterminated_secret")


def _secret_guard_missing():
    """The secret guard bindings the loaded _core lacks (a stale build): [] when it has them all (the scan-only
    slots' bindings included: without them a request in block mode is refused 503, see _scan_unavailable)."""
    return [f for f in SECRET_GUARD_FUNCTIONS + SCAN_ONLY_FUNCTIONS if not callable(getattr(_core, f, None))]


def _stream_release_point(text):
    """cc_safety::stream_hold's release point in characters (None: withhold). A stale core (refused 503 in block mode,
    SECRET_GUARD_FUNCTIONS): the old fixed tail."""
    try:
        return _core.stream_release_point(text)
    except BaseException as e:
        if not _recoverable(e):
            raise
        return max(0, len(text) - TEXT_HOLDBACK)


def _stream_unterminated_secret(text):
    try:
        return bool(_core.stream_unterminated_secret(text))
    except BaseException as e:
        if not _recoverable(e):
            raise
        return False


def _reply_blocks_active():
    """Reply moderation with a blocking category is on (fail closed: True when its policy cannot be read)."""
    if not MODERATION_ENABLED:
        return False
    try:
        return bool(json.loads(guard.engine.moderation_policy()).get("block"))
    except BaseException as e:
        if not _recoverable(e):
            raise
        return True


_stream_guard_logged = False


def _responses_stream_guard():
    """C3 R4 RA27: whether the loaded core holds Responses streams (`StreamGuard("openai_responses")`)."""
    try:
        _core.StreamGuard("openai_responses", None, None, None, False)
        return True
    except BaseException as e:  # a stale core: no class, or a ValueError for the family
        if not _recoverable(e):
            raise
        return False


def _stream_guard_refused(trace, on_secrets, responses=False):
    """C3 R3 CT13: an OpenAI chat stream is held by the Rust StreamGuard; a stale _core without it cannot hold one,
    so in block mode the request is refused 503 `stream_guard_unavailable` before forwarding (logged once). With
    secrets relaxed the stream is forwarded unheld, with a `response_scan` error step."""
    global _stream_guard_logged
    if (_responses_stream_guard() if responses else callable(getattr(_core, "StreamGuard", None))):
        return False
    if not _stream_guard_logged:
        _stream_guard_logged = True
        logger.error("the loaded core has no StreamGuard: OpenAI chat streams in block mode are refused 503 "
                     "stream_guard_unavailable until it is rebuilt")
    if on_secrets in (None, "block") or _reply_blocks_active():  # M-1: moderation's blocks need the hold too
        trace.step("response_scan", "error", "stream guard unavailable; refused 503",
                   detail={"reason": "stream_guard_unavailable", "status": 503})
        return True
    return False


_INJECTION_MARKER = re.compile(r"^\[BLOCKED by guardrail '((?:indirect|prompt)_injection/[a-z0-9_]{1,64})'\]")


def _check_response_text(text, on_secrets=None, findings=None, source="llm_call", injections=None):
    """Run guardrails on model output. Returns (blocked, text).

    `source` (C3 R4 RA29): the guard's source of text the provider fetched or ran for a Responses reply (`rag`, `mcp`,
    `tool`), so the guardrails' indirect-injection rules apply as they do to a request's tool output; a block by an
    injection rule appends its rule name (never the text) to `injections`.

    Secrets are blocked (replaced by a [BLOCKED...] marker); PII is only logged.
    `on_secrets` is this request's secrets action (see _safety_overrides): with
    "warn" a reply holding a secret-looking string is returned unchanged, and
    (count, pattern names) is appended to `findings` — never the value.
    """
    if not text:
        return False, text
    steps = []
    with _cc_lock:
        out = cc.intercept_value(text, source=source, name="assistant_response",
                                 on_secrets=on_secrets, steps=steps)
    out_str = str(out)
    try:  # cc_safety::secret_guard: the reply's verdict
        blocked = bool(_core.secret_guard_reply_blocked(out_str))
    except BaseException as e:  # a stale _core: the guard's own marker still blocks (never sent back)
        if not _recoverable(e):
            raise
        blocked = out_str.startswith("[BLOCKED")
    if blocked:
        m = _INJECTION_MARKER.match(out_str) if injections is not None else None
        if m:
            injections.append(m.group(1))
        return True, out_str
    if findings is not None:
        for rec in steps:
            r = rec.r or {}
            count, types = int(r.get("secrets_count") or 0), [str(t) for t in (r.get("secret_types") or [])]
            try:
                found = _core.secret_guard_reply_finding(str(rec.secret_action or ""), count, types)
            except BaseException as e:
                if not _recoverable(e):
                    raise
                found = (count, types) if rec.secret_action == "warn" and count else None
            if found is not None:
                findings.append((int(found[0]), list(found[1])))
    meta = getattr(out, "_cc_meta", None)
    if meta is not None and (not meta.guardrail_passed or meta.pii_detected > 0):
        logger.warning("Model response flagged by guardrails (warn only): %s findings", meta.pii_detected)
    return False, text


def _reply_family(path):
    """The `cc_shape` family of a whole reply: `openai_chat` on /v1/chat/completions, `openai_responses` on the
    Responses create route (C3 R4 RA2), else `anthropic` (today's text-block scan, which finds nothing in other
    replies)."""
    if _CHAT_COMPLETIONS.search((path or "").split("?", 1)[0].rstrip("/")):
        return "openai_chat"
    route = _responses_route("POST", path or "")
    return "openai_responses" if route in ("create", "compact", "cancel", "conversation_items") else "anthropic"


_DIAG_BAD = re.compile(r"[^a-z0-9_.-]")


def _diag_tok(v):
    """One diagnostic token: lower case, [a-z0-9_.-], at most 40 characters (never content)."""
    t = _DIAG_BAD.sub("_", str(v).lower())[:40]
    return t or "none"


#: The published Responses request fields whose names the diagnostic may log (any other key is only counted).
_DIAG_REQUEST_FIELDS = frozenset((
    "model", "input", "instructions", "stream", "stream_options", "store", "include", "reasoning", "text", "tools",
    "tool_choice", "parallel_tool_calls", "max_output_tokens", "max_tool_calls", "temperature", "top_p", "top_logprobs",
    "truncation", "metadata", "user", "safety_identifier", "prompt_cache_key", "prompt_cache_retention",
    "previous_response_id", "conversation", "prompt", "service_tier", "background", "client_metadata",
    "context_management", "compaction"))


def _diag_item(it):
    """An item as `type(key+key)`: its type and its key names only, never a value, text or id."""
    if not isinstance(it, dict):
        return "nonobject"
    return f"{_diag_tok(it.get('type'))}({'+'.join(_diag_tok(k) for k in sorted(it)[:12])})"


class _RespDiag:
    """A Responses reply's item diagnostics, logged as ONE stderr line (tokens only) when the request carried a
    `compaction_trigger` or the proxy replaced, dropped or rewrote an output item: the request's top-level key names
    and last item shapes, whether the proxy rewrote the body, the SSE event type counts in and out, the upstream's and
    the forwarded item types with their key names, and the reason codes. Never a value, text, id or ciphertext."""

    def __init__(self, request_id, route, client, stream, data):
        items = data.get("input") if isinstance(data, dict) and isinstance(data.get("input"), list) else []
        self.trigger = any(isinstance(i, dict) and i.get("type") == "compaction_trigger" for i in items)
        self.head = (f"request={_diag_tok(request_id)} route={_diag_tok(route)} client={_diag_tok(client)} "
                     f"stream={'yes' if stream else 'no'} trigger={'yes' if self.trigger else 'no'}")
        keys = sorted(data) if isinstance(data, dict) else []
        other = sum(1 for k in keys if k not in _DIAG_REQUEST_FIELDS)  # a client-chosen key name is never logged
        self.req_keys = "+".join([_diag_tok(k) for k in keys if k in _DIAG_REQUEST_FIELDS] + ([f"other*{other}"] if other else [])) or "none"
        self.req_items = ",".join(_diag_item(i) for i in items[-4:])
        self.rewritten = "no"
        self.ev_in, self.ev_out = {}, {}
        self.items_in, self.items_out, self.final_in, self.final_out = [], [], [], []
        self.reasons = set()
        self.emitted = False

    @staticmethod
    def _events(frames, counts, items, final):
        for f in frames:
            try:
                o = json.loads(f)
            except (ValueError, TypeError):
                continue
            if not isinstance(o, dict):
                continue
            t = _diag_tok(o.get("type"))
            counts[t] = counts.get(t, 0) + 1
            if t == "response.output_item.done":
                items.append(_diag_item(o.get("item")))
            elif t in ("response.completed", "response.incomplete", "response.failed") and isinstance(
                    o.get("response"), dict):
                final[:] = [_diag_item(i) for i in (o["response"].get("output") or [])]

    def request_changed(self, before, after):
        """`rewritten=`: which known top-level fields and which input items (position and type) the proxy changed,
        as tokens (`yes` alone when the bodies cannot be compared)."""
        try:
            a, b = json.loads(before), json.loads(after)
            fields = [_diag_tok(k) for k in sorted(set(a) | set(b)) if k != "input" and a.get(k) != b.get(k)]
            named = [f for f in fields if f in _DIAG_REQUEST_FIELDS]
            other = len(fields) - len(named)
            ia, ib = a.get("input"), b.get("input")
            items = []
            if isinstance(ia, list) and isinstance(ib, list):
                if len(ia) != len(ib):
                    items.append(f"count{len(ia)}to{len(ib)}")
                items += [f"{i}.{_diag_tok(x.get('type') or ('message' if 'role' in x else 'other'))}"
                          for i, (x, y) in enumerate(zip(ia, ib)) if x != y and isinstance(x, dict)][:12]
            elif ia != ib:
                items.append("input")
            self.rewritten = "yes:" + "+".join(named + ([f"other*{other}"] if other else []) + items)
        except Exception:
            self.rewritten = "yes"

    def stream(self, payload, frames):
        self._events([payload], self.ev_in, self.items_in, self.final_in)
        self._events(frames, self.ev_out, self.items_out, self.final_out)

    def whole(self, before, after):
        self.final_in = [_diag_item(i) for i in (before.get("output") or [])] if isinstance(before, dict) else []
        self.final_out = [_diag_item(i) for i in (after.get("output") or [])] if isinstance(after, dict) else []

    def emit(self, reason=None):
        """The one line (at most once per request)."""
        try:
            if reason:
                self.reasons.add(_diag_tok(reason))
            if self.emitted:
                return
            if self.items_in != self.items_out or self.final_in != self.final_out or self.ev_in != self.ev_out:
                self.reasons.add("items_changed")
            if not (self.trigger or self.reasons):
                return
            self.emitted = True

            def ev(c):
                return ",".join(f"{k}*{n}" for k, n in c.items()) or "none"

            logger.warning("responses_item_diag %s req_keys=%s req_tail=%s rewritten=%s events_in=%s events_out=%s "
                           "items_in=%s items_out=%s final_in=%s final_out=%s reasons=%s", self.head, self.req_keys,
                           self.req_items or "none", self.rewritten, ev(self.ev_in), ev(self.ev_out),
                           ",".join(self.items_in) or "none", ",".join(self.items_out) or "none",
                           ",".join(self.final_in) or "none", ",".join(self.final_out) or "none",
                           "+".join(sorted(self.reasons)) or "none")
        except Exception:  # a diagnostic never breaks a reply
            pass


def _diag_of(trace):
    return getattr(trace, "resp_diag", None) if trace is not None else None


def _withhold_unknown_items(resp_data):
    """RA20: every output item of a type the reply walker does not know is replaced by a notice message item
    (`cc_shape::reply_ops`): what cannot be scanned is not delivered. Returns how many. Fails closed: a core that
    cannot say raises SecretGuardUnavailable in every secret mode."""
    try:
        items = json.loads(_core.shape_reply_unknown_items(json.dumps(resp_data)))
        for it in items:  # `output`, or `data` for an input item list (RA16)
            resp_data[it.get("key") or "output"][it["index"]] = it["item"]
    except BaseException as e:  # a pyo3 PanicException is a BaseException
        if not _recoverable(e):
            raise
        logger.error("reply item check failed (%s); the reply is refused", type(e).__name__)
        raise SecretGuardUnavailable("reply items not checked") from None
    return len(items)


def _stored_vault_step(trace, resp_data):
    """RA13 / RA16: a stored copy (retrieve, input_items, cancel) is restored by no vault (this call minted nothing),
    so a vault token in it stays; the token-shaped strings are counted (`vault_unrestored`, count only)."""
    unrestored = 0
    try:
        vault = _core.RequestVault(_vault_key, [])
        slots = json.loads(_core.shape_reply_slots("openai_responses", json.dumps(resp_data, separators=(",", ":"))))
        for slot in slots:
            text = slot.get("text")
            if isinstance(text, str) and text:
                unrestored += vault.restore(text)[2]
    except BaseException as e:  # a pyo3 PanicException is a BaseException
        if not _recoverable(e):
            raise
        unrestored = 0
    trace.step("vault_restore", "skipped", "stored copy: this call minted no tokens",
               detail={"minted": 0, "restored": 0, "unresolved": unrestored, "blocks": 0,
                       "vault_unrestored": unrestored})


def _guard_stored_reply(trace, resp_body, on_secrets):
    """RA16: a stored response or its input item list (retrieve, input_items) through the reply guard, as a create
    reply is: an unknown item replaced by a notice, every slot secret-scanned, moderated, citations dropped where
    the text changed, the vault tokens counted. Returns the bytes to send, or None (refuse 503
    `secret_guard_unavailable`: what cannot be scanned is not delivered)."""
    try:
        resp_data = json.loads(resp_body)
        if not isinstance(resp_data, dict):
            raise ValueError("not an object")
        warn_findings = []
        unknown = _withhold_unknown_items(resp_data)
        changed = unknown > 0
        before = copy.deepcopy(resp_data)
        injections = []
        scan = _scan_reply(trace, resp_data, "openai_responses", on_secrets, warn_findings, injections)
        if scan is not None:
            scanned, blocked_n, scan_changed = scan
            changed = changed or scan_changed
            decision = f"{scanned} reply slot(s) scanned, {blocked_n} blocked"
            if warn_findings:
                decision += "; " + _reply_warn_note(warn_findings)
            trace.step("response_scan", "blocked" if blocked_n else "warned" if warn_findings else "passed", decision,
                       detail={"scans": scanned, "blocked": blocked_n, "warned": len(warn_findings),
                               "slots": scanned, "unknown_items": unknown,
                               **_responses_scan_extras(resp_data, injections)})
        reply_mod, mod_error = _reply_moderator(), None
        if reply_mod is not None:
            try:
                mod_changed, mod_error = _moderate_openai_reply(reply_mod, resp_data, "openai_responses")
            except BaseException as e:
                if not _recoverable(e):
                    raise
                _moderation_error(e)
                mod_changed, mod_error = False, type(e).__name__
            changed = changed or mod_changed
        _reply_moderation_step(trace, reply_mod, None, mod_error)
        if _responses_annotations(before, resp_data, "drop"):
            changed = True
        _stored_vault_step(trace, resp_data)
        return json.dumps(resp_data).encode() if changed else resp_body
    except SecretGuardUnavailable:
        return None
    except Exception as e:
        logger.debug(f"Stored response not inspected: {e}")
        return resp_body if _scan_raw_reply(trace, resp_body, on_secrets) else None


def _guard_conversation_item(trace, resp_body, on_secrets):
    """Task 12: `GET /v1/conversations/{id}/items/{item}` answers one bare item. It goes through the stored-reply guard
    as a one-item list (the same walker, scan, moderation and unknown-item notice) and comes back out as one item;
    anything that is not an item (an error object) is guarded as it is."""
    try:
        item = json.loads(resp_body)
    except Exception:
        item = None
    if not isinstance(item, dict) or not isinstance(item.get("type"), str):
        return _guard_stored_reply(trace, resp_body, on_secrets)
    wrapped = json.dumps({"object": "list", "data": [item]}).encode()
    out = _guard_stored_reply(trace, wrapped, on_secrets)
    if out is None:
        return None
    if out is wrapped:
        return resp_body
    try:
        return json.dumps(json.loads(out)["data"][0]).encode()
    except Exception:
        return None


def _responses_annotations(before, resp_data, mode):
    """RA21: `output_text.annotations` after the reply's text changed since `before` - `drop` (a guard replaced or cut
    the text: its citations go) or `rebase` (restored values moved the indices): the parts handled are updated in
    place, True when any was. Fails closed to dropping every annotation (never a citation on the wrong words)."""
    try:
        done = json.loads(_core.shape_rebase_annotations(json.dumps(before), json.dumps(resp_data), mode))
        for d in done:
            holder = resp_data
            for part in d["path"]:
                holder = holder[part]
            holder["annotations"] = d["annotations"]
        return bool(done)
    except BaseException as e:
        if not _recoverable(e):
            raise
        logger.error("reply annotations not re-based (%s); dropped", type(e).__name__)
    dropped = False
    for item in resp_data.get("output") or ():
        if not (isinstance(item, dict) and item.get("type") == "message"):
            continue
        for part in item.get("content") or ():
            if isinstance(part, dict) and part.get("annotations"):
                part["annotations"] = []
                dropped = True
    return dropped


def _responses_scan_extras(resp_data, injections, run_ctx=None):
    """C3 R4 RA29 / RA35: what a Responses reply's scan adds to the `response_scan` detail, content-free: the
    indirect-injection hits (count, rule names) and the built-in calls per tool. The hits join the run's fact
    `request.indirect_injection` (a Guard rule can stop the run's next turn). Never raises."""
    extra = {}
    try:
        if injections:
            extra["indirect_injection"] = {"count": len(injections), "rules": sorted(set(injections))}
            if run_ctx is not None and GUARD_ENABLED:
                guard.note_indirect_injection(run_ctx.run_id, len(injections))
    except Exception as e:
        logger.debug("indirect injection not noted: %s", type(e).__name__)
    try:
        calls = json.loads(_core.responses_builtin_facts(json.dumps(resp_data, separators=(",", ":"),
                                                                    ensure_ascii=False)))["builtin_calls"]
        if calls:
            extra["builtin_calls"] = calls
    except Exception as e:
        logger.debug("built-in calls not counted: %s", type(e).__name__)
    return extra


def _scan_reply(trace, resp_data, family, on_secrets, findings, injections=None):
    """Whole-reply scanning (C3 R3 CT9): every `_core.shape_reply_slots` text (Anthropic text blocks and tool_use
    input values; OpenAI content, text parts, refusal and tool call arguments, for each choice), in order, through
    `_check_response_text`. A blocked text slot gets the guard's marker; a blocked tool call input is replaced whole
    by moderation's withheld-input object (`_withheld_input("secret")`): an Anthropic `tool_use.input` becomes the
    object, an OpenAI `arguments` (or custom `input`) string its compact JSON, so the call stays well formed. Returns
    (slots scanned, slots blocked, changed). Fails closed: slots that cannot be walked or scanned raise
    SecretGuardUnavailable in block mode (the reply is never forwarded); with secrets relaxed, an error step and
    None."""
    try:
        missing = [f for f in ("shape_reply_slots",) if not callable(getattr(_core, f, None))]
        if missing:
            raise SecretGuardUnavailable("native core is stale")
        slots = json.loads(_core.shape_reply_slots(family, json.dumps(resp_data)))
        hits = []
        for s in slots:
            text = s.get("text")
            if not isinstance(text, str) or not text or s.get("mode") == "restore_only":
                continue  # the echoed `instructions` were scanned on the way in (restore only)
            src = s.get("source") if family == "openai_responses" and s.get("source") in ("rag", "mcp", "tool", "agent")                 else "llm_call"  # RA29: what the provider fetched or ran is judged as a request's tool output is
            blocked, marker = _check_response_text(text, on_secrets, findings, src, injections)
            hits.append((s, marker if blocked else None))
    except BaseException as e:  # a pyo3 PanicException is a BaseException
        if not _recoverable(e):
            raise
        logger.error("reply secret scan failed (%s); %s", type(e).__name__,
                     "the reply is refused" if on_secrets in (None, "block") else "forwarded unscanned (secrets relaxed)")
        if on_secrets in (None, "block"):
            raise SecretGuardUnavailable("reply scan failed") from None
        trace.step("response_scan", "error", f"reply slots not scanned ({type(e).__name__})")
        return None
    changed = False
    withheld = {}
    for s, marker in hits:
        if marker is None:
            continue
        if not s.get("tool_input"):
            holder, key = _slot_holder(resp_data, s["path"])
            if holder is not None:
                holder[key] = marker
                changed = True
            continue
        target = s["path"][:3] if family == "anthropic" else s["path"]  # content[k].input / the arguments string
        withheld.setdefault(json.dumps(target), target)
    for target in withheld.values():
        obj = _withheld_input("secret")
        if family == "anthropic":
            block = resp_data["content"][target[1]]
            block["input"] = obj
        else:
            holder, key = _slot_holder(resp_data, target)
            if holder is None:
                continue
            holder[key] = json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
        changed = True
    return len(hits), sum(1 for _, m in hits if m is not None), changed


def _scan_raw_reply(trace, resp_body, on_secrets):
    """The reply-handling block failed (the reply is not JSON, or anything else raised): the ORIGINAL reply bytes are
    scanned as one text before they are forwarded (C3 R3 Task 3, fix round 1). Returns True to forward them: no secret
    the policy blocks, with the "response not JSON" step (as before) or `warned` (secrets relaxed, counts only).
    False (refuse 503) in block mode when a secret is found or the text cannot be scanned. Never forwards unscanned."""
    findings = []
    try:
        text = resp_body.decode("utf-8", errors="replace") if isinstance(resp_body, (bytes, bytearray))             else str(resp_body)
        blocked, _ = _check_response_text(text, on_secrets, findings)
    except BaseException as e:  # a pyo3 PanicException is a BaseException
        if not _recoverable(e):
            raise
        logger.error("raw reply secret scan failed (%s)", type(e).__name__)
        if on_secrets in (None, "block"):
            return False
        trace.step("response_scan", "error", f"reply not scanned ({type(e).__name__})")
        return True
    if blocked:
        return False
    if findings:
        trace.step("response_scan", "warned", "response not JSON; " + _reply_warn_note(findings),
                   detail={"scans": 1, "blocked": 0, "warned": len(findings)})
    else:
        trace.step("response_scan", "skipped", "response not JSON", detail={"scans": 1, "blocked": 0, "warned": 0})
    return True


def _reply_warn_note(findings, scans=None):
    """Trace text for secret-looking strings forwarded in a reply (warn mode): counts and
    pattern names only. Streams rescan held text, so they count scans, not matches."""
    types = sorted({t for _, ts in findings for t in ts})
    kinds = f" ({', '.join(types)})" if types else ""
    if scans is None:
        return f"secret-looking string in reply forwarded (warn mode): {sum(n for n, _ in findings)} found{kinds}"
    return f"secret-looking string in reply forwarded (warn mode): in {len(findings)} of {scans} scan(s){kinds}"


def _sse_payload(raw):
    for line in raw.splitlines():
        if line.startswith(b"data:"):
            return line[5:].strip()
    return None


def _sse_event(event, obj):
    return f"event: {event}\ndata: {json.dumps(obj)}\n\n".encode()


def _usage_only_chunk(obj):
    """cc_rules::stream_usage: the usage-only chunk of a chat-completions stream (False on any failure: passed on)."""
    try:
        return bool(_core.rules_stream_usage_chunk(json.dumps(obj)))
    except BaseException as e:  # a pyo3 PanicException is a BaseException
        if not _recoverable(e):
            raise
        return False


#: The terminal events of a Responses stream (C3 R4 RA33): the first one carries the call's usage.
_RESPONSES_TERMINAL = ("response.completed", "response.incomplete", "response.failed")


def _responses_sse(frames):
    """Responses payloads as SSE events, `event:` the payload's type ([DONE] bare)."""
    out = []
    for f in frames:
        if f == "[DONE]":
            out.append(b"data: [DONE]\n\n")
            continue
        try:
            t = json.loads(f).get("type")
        except (ValueError, AttributeError):
            t = None
        out.append(((f"event: {t}\n" if isinstance(t, str) and t else "") + f"data: {f}\n\n").encode())
    return b"".join(out)


class StreamObserver:
    """Tees an SSE response: forwards bytes unchanged while running guardrails on the text.

    Anthropic text is released in batches (see TEXT_HOLDBACK; the release point is cc_safety::stream_hold's, so an
    open secret prefix stays held and an unclosed quoted value at the block's end is withheld), so a secret can be
    replaced before the client sees it while the reply still streams. Other events pass
    through untouched. OpenAI chat chunks go to the Rust StreamGuard (C3 R3 CT11-CT13: held per choice for the secret
    guard, moderation and the vault restore, tool-call arguments held whole); if it fails, the stream ends with the
    guard's marker and the upstream read stops (`aborted`).

    Vault tokens are restored after the secret check, by one Rust StreamRestorer per content block: it holds back
    a partial token at a release boundary (at most one token length), so a token split across two releases is
    still restored. tool_use input JSON is restored the same way, per block, with JSON-escaped values. Thinking
    blocks are never changed. Reply moderation (ReplyModerator) runs on each release with the held text as
    lookahead, before restore (it reads tokenized text, never the restored values).
    """

    def __init__(self, t0, context="", task="", agent_id="claude-code", tool_calls_json="[]", allowed_tools=None, vault=None, usage_meta=None,
                 trace=None, on_secrets=None, on_tool_use=None, on_tool_issued=None,
                 on_tool_input=None, moderation=None, tool_gate=None, openai_chat=False, responses=False,
                 on_response_id=None, on_response_done=None, on_injection=None, track_completion=True):
        # Slice 2 spec 6.5: the tool gate (tool_access.GateHandle) sees tool-call events before every other watcher;
        # a withheld call's block index is gated, so nothing else ever sees it. None: no tool filtering.
        self.tool_gate = tool_gate
        self._gated = set()            # Anthropic content block indexes the gate replaced
        self._gate_withheld = []       # withheld calls the gate reported, in order
        self._gate_errors = 0          # events the gate could not answer (dropped: fail closed)
        self._gate_stop_changed = False
        self._gate_done = False
        self._cr = b""                 # a CR held back at a chunk's end (gated streams only)
        self.on_tool_use = on_tool_use  # called with each streamed Task/Agent tool_use block (run linking)
        self.on_tool_issued = on_tool_issued  # called with every streamed tool_use id at its block's end
        self._tool_blocks = {}          # content block index -> Task/Agent tool_use being assembled
        self._tool_ids = {}             # content block index -> id of any streamed tool_use
        self.on_tool_input = on_tool_input  # called with (id, name, input JSON text) of every streamed tool_use
        self._inputs = {}               # content block index -> any tool_use being assembled for on_tool_input
        self._oa_inputs = {}            # OpenAI chat: (choice, tool call index) -> the call being assembled (CT18)
        self.usage_meta = usage_meta
        self.on_secrets = on_secrets  # this request's secrets action (None = block)
        self.warn_findings = []       # (count, pattern names) per scan that warned
        self.trace = trace
        self.scans = 0           # guardrail scans of released/held text (execution trace)
        self.blocked_count = 0
        self.usage = {}  # Anthropic usage: message_start input/cache counts, message_delta output
        # C3 R4 RA33: a Responses stream's usage is the first terminal event's `response.usage`; until then the text
        # deltas are measured for the estimate a stream without one is charged (ruling R2-2)
        self._responses = responses or (usage_meta or {}).get("family") == "openai_responses"
        self._resp_terminal = None
        self.on_response_id = on_response_id      # RA36: called once with the stream's response object at its first
        self.on_injection = on_injection  # RA29 (C3 R4 Task 13): streamed fetched-text injection hits -> the run fact
        self.on_response_done = on_response_done  # event / at its first terminal event (RA38: the calls it made)
        self._resp_id_seen = False
        self._resp_text_bytes = 0
        self._blocks = _new_blocks()   # thinking / text / tool bytes of this reply, reduced to the split at record time
        self._blocks_final = False     # the reply's own usage arrived: only then is the split recorded
        self._blocks_failed = False    # a measuring error: the call is recorded without a split
        self._btimes = _new_block_times()  # T11: streamed block timestamps -> measured thinking/answer/tool time
        self._btimes_failed = False        # a timing error: the four timing columns stay NULL
        self._resp_seq = 0         # the next sequence number a fallback end uses (RA23)
        self.t0 = t0
        self.context = context    # system prompt / task, only used for the online CBE evaluation
        self.task = task
        self.agent_id = agent_id
        self.tool_calls_json = tool_calls_json
        self.allowed_tools = allowed_tools or []
        self.vault = vault if vault is not None and vault.minted() else None  # nothing to restore: no work
        self._vault_seen = vault
        self.restore_stats = {"restored": 0, "unresolved": 0, "blocks": 0}
        self._json_restore = {}   # content block index -> StreamRestorer of a tool_use input
        self._tool_mod = {}       # content block index -> tool_use input held for moderation until its block ends
        self.moderation = moderation  # ReplyModerator (None: moderation off)
        self.moderation_blocked = None  # category that withheld text
        self.moderation_error = None
        self._full_text_parts = []  # Anthropic and OpenAI chat text actually released to the client
        self._buf = b""
        self._event = []          # raw lines of the SSE event being assembled
        self._held = None         # open Anthropic text block: index, unsent text, blocked flag
        self._oguard = None       # the Rust StreamGuard of an OpenAI chat stream (C3 R3 CT11)
        self._oguard_failed = False
        self._oguard_missing = False
        self._openai_unheld = False
        self.aborted = False      # the guard failed: the stream was ended here (the caller stops reading upstream)
        self.stream_guard_error = False
        if openai_chat or self._responses:
            try:
                self._oguard = _core.StreamGuard("openai_responses" if self._responses else "openai_chat",
                                                 on_secrets, moderation,
                                                 getattr(self.vault, "_v", self.vault), not VAULT_ENABLED)
            except BaseException as e:
                if not _recoverable(e):
                    raise
                # block mode: the first chunk ends the stream (CT13); secrets relaxed: the stream passes unheld
                self._oguard_failed = on_secrets in (None, "block") or (moderation is not None
                                                                       and _reply_blocks_active())
                self._oguard_missing = not self._oguard_failed
        self._reported = False
        # hardening Task 8 (D5, D14): the stream's completion, decided by the Rust tracker from the SSE events; an old
        # core without it records NULL and never reports the stream as a success
        self.completion = self.termination = None
        self._completion = None
        self._completion_estimates = False  # an incomplete stream without usage is recorded on the estimate
        _tracker = getattr(_core, "CompletionTracker", None) if track_completion else None
        if _tracker is not None:
            try:
                self._completion = _tracker("chat" if openai_chat and not self._responses
                                            else "responses" if self._responses else "anthropic")
            except ValueError:
                self._completion = None
        self.ttft_ms = None
        self.input_tokens = 0
        self.output_tokens = 0
        self.tool_uses = 0        # streamed tool_use blocks and Task/Agent spawns (the tool_calls step)
        self.spawns = 0

    def feed(self, chunk):
        """Consume upstream bytes, return the bytes that are ready for the client."""
        if self.aborted:
            return b""
        if self.tool_gate is not None:
            # SSE lines may end with CR, LF or CRLF: with a gate, every event must be cut where a client cuts it,
            # so CR and CRLF become LF (a CR at a chunk's end waits for the next chunk).
            chunk = self._cr + chunk
            self._cr = b""
            if chunk.endswith(b"\r"):
                chunk, self._cr = chunk[:-1], b"\r"
            chunk = chunk.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        self._buf += chunk
        out = []
        while True:
            i = self._buf.find(b"\n")
            if i < 0:
                break
            line, self._buf = self._buf[:i + 1], self._buf[i + 1:]
            self._event.append(line)
            if line.strip() == b"":
                out.append(self._handle_event(b"".join(self._event)))
                self._event = []
                if self.aborted:
                    break
        return b"".join(out)

    def finish(self):
        """Called when upstream ends. Flushes held text and any partial event."""
        out = []
        if self._held is not None:
            out.append(self._end_text(b""))
        for index in list(self._tool_mod):  # a truncated stream: moderate what arrived, then flush
            tail = self._tool_mod_finish(index, self._tool_mod.pop(index))
            if tail:
                out.append(tail)
        for index in list(self._json_restore):  # a truncated stream: nothing may stay held back
            sr = self._json_restore.pop(index)
            tail = self._json_finish(sr)
            if tail:
                out.append(self._json_delta(index, tail))
        tail = self._buf + b"".join(self._event) + (b"\n" if self._cr else b"")
        self._buf, self._event, self._cr = b"", [], b""
        if tail and not self.aborted:  # a truncated stream's last event still goes through the gate (and the guard)
            if self.tool_gate is not None or self._openai_held():
                out.append(self._handle_event(tail))
            else:
                self._completion_event(_sse_payload(tail))  # a last event without its blank line still counts
                out.append(tail)
        out.append(self._openai_finish())
        self._gate_finish()
        self._end_completion("eof")  # a complete stream reports terminal_event, else the upstream closed early
        self._report()
        return b"".join(out)

    # ── event handling ──

    def _completion_event(self, payload):
        """Feed one SSE event to the completion tracker (Chat: the chunk's choices[0].finish_reason; the sentinel as
        the literal "[DONE]"). Never raises."""
        if self._completion is None or payload is None:
            return
        try:
            if payload.strip() == b"[DONE]":
                self._completion.on_event("[DONE]", None)
                return
            obj = json.loads(payload)
            if not isinstance(obj, dict):
                return
            finish = None
            for choice in obj.get("choices") or ():  # n > 1: a later choice may carry it
                fr = choice.get("finish_reason") if isinstance(choice, dict) else None
                if isinstance(fr, str) and fr:
                    finish = fr
                    break
            self._completion.on_event(str(obj.get("type") or "chunk"), finish if isinstance(finish, str) else None)
        except Exception:
            pass

    def _end_completion(self, reason):
        """Close the completion (the first end decides) and put completion / termination / usage_basis on the usage
        record (D10). `reason`: eof, idle_timeout, deadline, client_disconnect or upstream_error."""
        if self._completion is not None and self.completion is None:
            try:
                self.completion, self.termination = self._completion.on_end(reason)
                saw = bool(self.usage) or (self._responses and self._resp_terminal is not None)
                basis = _core.completion_usage_basis(self.completion, saw)
                if basis == "missing" and (self._responses or self._completion_estimates):
                    basis = "estimated"  # D10: the row carries the proxy's estimate
                if self.usage_meta is not None:
                    self.usage_meta.update(completion=self.completion, termination=self.termination,
                                           usage_basis=basis)
            except Exception as e:
                logger.warning("stream completion not recorded (non-fatal): %s", type(e).__name__)

    def _handle_event(self, raw):
        payload = _sse_payload(raw) if self.tool_gate is None else _sse_data(raw)
        self._completion_event(payload)
        if payload is None:
            return raw
        if payload == b"[DONE]":
            if self._openai_held():  # every choice still held is flushed before the end
                return self._openai_guard("[DONE]", raw)
            return raw
        try:
            obj = json.loads(payload)
        except ValueError:
            return self._opaque(raw, payload)
        if not isinstance(obj, dict):
            return self._opaque(raw, payload)
        if self.tool_gate is not None and self._gate_routes(obj):
            gated = self._gate(raw, payload, obj)
            if gated is not None:
                return gated
        return self._dispatch(raw, obj)

    def _opaque(self, raw, payload):
        """Data that is not a JSON object: the gate's say; in a held OpenAI chat stream it is dropped (it cannot be
        held, fix round 1 I-3b)."""
        out = self._gate_opaque(raw, payload)
        return b"" if self._openai_held() else out

    # ── the tool gate (slice 2 spec 6.5) ──

    def _gate_routes(self, obj):
        """Whether an event goes to the gate: tool-call starts, deltas and ends, message ends; never a text delta."""
        shape, t = self.tool_gate.shape, obj.get("type")
        if shape == "anthropic_messages":
            if t != "content_block_delta" or obj.get("index") in self._gated:
                return True
            delta = obj.get("delta")
            return not isinstance(delta, dict) or delta.get("type") not in _TEXT_DELTAS
        if shape == "openai_chat":
            choices = obj.get("choices")
            if not isinstance(choices, list):
                return "choices" in obj
            for c in choices:
                if not isinstance(c, dict):
                    return True
                delta = c.get("delta")
                if c.get("finish_reason") or (isinstance(delta, dict) and ("tool_calls" in delta
                                                                           or "function_call" in delta)):
                    return True
                if delta is not None and not isinstance(delta, dict):
                    return True
            return False
        return not (isinstance(t, str) and t.endswith(".delta") and t not in _RESPONSES_CALL_DELTAS)

    def _gate_opaque(self, raw, payload):
        """An event whose data is not a JSON object: the gate says whether it may pass (a tool-call marker in an
        unreadable event fails closed)."""
        if self.tool_gate is None:
            return raw
        ans = self.tool_gate.event(payload)
        if not ans.get("ok"):
            self._gate_errors += 1
            return b""
        self._gate_withheld.extend(ans.get("withheld") or ())
        return raw if ans.get("action") == "pass" else b""

    def _gate(self, raw, payload, obj):
        """The gate's answer for one event: None to go on with it (pass), else the bytes to send instead."""
        ans = self.tool_gate.event(payload)
        if not ans.get("ok"):  # fail closed: send nothing for this event
            self._gate_errors += 1
            return b""
        self._gate_withheld.extend(ans.get("withheld") or ())
        action = ans.get("action")
        anthropic = self.tool_gate.shape == "anthropic_messages"
        if action == "pass":
            # A gated block's remaining events (its stop) reach no other watcher.
            return raw if anthropic and obj.get("index") in self._gated else None
        if action != "replace":
            return b""
        start = anthropic and obj.get("type") == "content_block_start"
        if start:
            self._gated.add(obj.get("index"))
        out = []
        for ev in ans.get("events") or ():
            data = ev.get("data") if isinstance(ev, dict) else None
            if not isinstance(data, str):
                continue
            name = ev.get("event")
            new_raw = ((f"event: {name}\n" if isinstance(name, str) and name else "") + f"data: {data}\n\n").encode()
            try:
                new_obj = json.loads(data)
            except ValueError:
                new_obj = None
            if not start and _stop_of(obj) != _stop_of(new_obj):
                self._gate_stop_changed = True
            if start or not isinstance(new_obj, dict):
                self._mark_first()
                out.append(new_raw)  # the notice that stands in for a withheld call: no other watcher sees it
            else:
                out.append(self._dispatch(new_raw, new_obj))  # a rewritten end of message / chunk: as usual
        return b"".join(out)

    def _gate_finish(self):
        """The end of the stream, complete or not: the tool_withhold step and one row per withheld call (once)."""
        if self.tool_gate is None or self._gate_done:
            return
        self._gate_done = True
        try:
            self.tool_gate.finish()
        except Exception:
            pass
        _tool_withhold_step(self.trace, self.tool_gate, self._gate_withheld, self._gate_stop_changed,
                            self._gate_errors)

    def _dispatch(self, raw, obj):
        self._measure(obj)
        self._time_event(obj)
        if "choices" in obj:  # OpenAI-style chunk
            # The last chunk (stream_options.include_usage) carries usage with empty choices; keep it so the
            # call is recorded (llm_usage.usage_row maps prompt/completion/cached tokens to the four kinds).
            if isinstance(obj.get("usage"), dict):
                self.usage.update(obj["usage"])
                self.output_tokens = obj["usage"].get("completion_tokens", self.output_tokens) or 0
                if (self.usage_meta or {}).get("strip_usage_chunk") and _usage_only_chunk(obj):
                    return b""  # the proxy asked for it (_stream_usage): the client did not
            if self.on_tool_input is not None:
                self._watch_openai_tools(obj)
            if self._openai_held():
                return self._openai_guard(json.dumps(obj, ensure_ascii=False), raw)
            self._openai_unheld = True  # M-6: an OpenAI-style stream on another path is not scanned
            if self._note_openai_text(obj):
                self._mark_first()
            return raw
        if self._responses:
            return self._responses_event(raw, obj)
        return self._anthropic(raw, obj)

    # ── OpenAI Responses: usage (C3 R4 RA33; the stream guard arrives with Task 7) ──

    def _responses_event(self, raw, obj):
        """One Responses event, passed unchanged. Text deltas are measured (the estimate of R2-2); the first of
        response.completed / .incomplete / .failed reports the stream (`_report`), with its `response.usage` when it
        carries one: recorded and charged once, whatever terminal events follow (a malformed stream)."""
        t = obj.get("type")
        delta = obj.get("delta")
        if not self._resp_id_seen and self.on_response_id is not None and isinstance(obj.get("response"), dict):
            rid = obj["response"].get("id")
            if isinstance(rid, str) and rid:  # RA36: the id joins its conversation's chain as soon as it is known
                self._resp_id_seen = True
                try:
                    self.on_response_id(rid)
                except Exception as e:
                    logger.debug("response chain not noted: %s", type(e).__name__)
        if isinstance(t, str) and t.endswith(".delta") and isinstance(delta, str):
            self._resp_text_bytes += len(delta.encode("utf-8", "surrogatepass"))
            self._mark_first()
        elif t in _RESPONSES_TERMINAL and self._resp_terminal is None:
            self._resp_terminal = t
            resp = obj.get("response")
            if self.on_response_done is not None and isinstance(resp, dict):
                try:  # RA38: the calls the whole response made (a built-in's as one start and one result)
                    self.on_response_done(resp)
                except Exception as e:
                    logger.debug("responses reply calls not noted: %s", type(e).__name__)
            usage = resp.get("usage") if isinstance(resp, dict) else None
            if isinstance(usage, dict) and usage:
                self.usage = dict(usage)
                self._blocks_final = True
                try:
                    self.output_tokens = max(int(usage.get("output_tokens") or 0), 0)
                except (TypeError, ValueError):
                    self.output_tokens = 0
            if self._oguard is None and not self._oguard_failed:
                self._report()
        if self._openai_held():  # RA22-RA27: held, rebuilt and renumbered by the Rust observer
            out = self._responses_guard(json.dumps(obj, ensure_ascii=False))
            if self._resp_terminal is not None and not self._reported:
                self._report()
            return out
        return raw

    def _responses_guard(self, payload):
        """One Responses payload through the guard: SSE events named by their type. A failure ends the stream (RA27)."""
        if self._oguard is None:
            return self._openai_abort()
        diag = _diag_of(self.trace)
        try:
            frames = self._oguard.feed(payload)
        except BaseException as e:
            if not _recoverable(e):
                raise
            if diag is not None:
                diag.emit("stream_guard_abort")
            return self._openai_abort()
        if diag is not None:
            try:
                diag.stream(payload, frames)
                if any(f'"{t}"' in payload for t in _RESPONSES_TERMINAL):
                    diag.emit()
            except Exception:
                pass
        if frames:
            self._mark_first()
            self._note_resp_seq(frames)
        return _responses_sse(frames)

    def _note_resp_seq(self, frames):
        """M5: the next sequence number, so a fallback end continues RA23's numbering."""
        for f in reversed(frames):
            try:
                n = json.loads(f).get("sequence_number")
            except (ValueError, AttributeError):
                continue
            if isinstance(n, int):
                self._resp_seq = n + 1
                return

    def _incomplete_estimate(self):
        """The estimate an incomplete Anthropic / Chat stream without usage is recorded on (D10): input = forwarded
        bytes / 4, output = released text bytes / 4, in the family's own usage shape. Numbers only."""
        est = self._estimated_usage()
        out = len("".join(self._full_text_parts).encode("utf-8", "surrogatepass")) // 4
        if self._oguard is not None or (self.usage_meta or {}).get("family") == "openai":
            return {"prompt_tokens": est["input_tokens"], "completion_tokens": out}
        return {"input_tokens": est["input_tokens"], "output_tokens": out}

    def _estimated_usage(self):
        """Ruling R2-2: a streamed Responses create is always charged. Without a terminal usage event the usage is the
        proxy's estimate: input = the forwarded body's bytes / 4 (the estimate the compression level uses), no cache
        read, output = the bytes / 4 of the text deltas this stream carried. Numbers only."""
        try:
            sent = max(int((self.usage_meta or {}).get("request_bytes_sent") or 0), 0)
        except (TypeError, ValueError):
            sent = 0
        return {"input_tokens": sent // 4, "input_tokens_details": {"cached_tokens": 0},
                "output_tokens": self._resp_text_bytes // 4, "output_tokens_details": {"reasoning_tokens": 0}}

    # ── OpenAI chat: the Rust StreamGuard (C3 R3 CT11-CT13) ──

    def _openai_held(self):
        return self._oguard is not None or self._oguard_failed

    def _note_openai_text(self, obj):
        """Record the delta text of an OpenAI chunk that is released to the client (the reply text the CBE evaluation
        reads); True when it had any."""
        found = False
        for choice in obj.get("choices") or []:
            content = (choice.get("delta") or {}).get("content") if isinstance(choice, dict) else None
            if isinstance(content, str) and content:
                self._full_text_parts.append(content)
                found = True
        return found

    def _note_released_frames(self, frames):
        """The same for the guard's output frames (JSON strings; the held text is recorded when it is released)."""
        for f in frames:
            if isinstance(f, str) and '"content"' in f:
                try:
                    obj = json.loads(f)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    self._note_openai_text(obj)

    def _openai_guard(self, payload, raw):
        """One OpenAI payload through the guard: the bytes for the client (`raw` when unchanged). Any failure ends
        the stream with the marker (CT13)."""
        if self._responses:
            return self._responses_guard(payload)
        if self._oguard is None:
            return self._openai_abort()
        try:
            frames = self._oguard.feed(payload)
        except BaseException as e:  # a pyo3 PanicException is a BaseException
            if not _recoverable(e):
                raise
            return self._openai_abort()
        self._note_released_frames(frames)
        if frames == [payload]:
            out = raw
        else:
            out = b"".join(f"data: {f}\n\n".encode() for f in frames)
        if out and payload != "[DONE]":
            self._mark_first()
        return out

    def _openai_finish(self):
        """The end of the stream: what the guard still holds."""
        if self._oguard is None or self.aborted:
            return b""
        try:
            frames = self._oguard.finish()
        except BaseException as e:
            if not _recoverable(e):
                raise
            return self._openai_abort()
        if self._responses:
            self._note_resp_seq(frames)
            return _responses_sse(frames)
        self._note_released_frames(frames)
        return b"".join(f"data: {f}\n\n".encode() for f in frames)

    def _openai_abort(self):
        """CT13: the guard failed: the marker for every open choice, finish "stop" and [DONE], from the guard when it
        can still answer, else for choice 0; nothing more is sent and the caller stops reading upstream."""
        if self.aborted:
            return b""
        self.aborted = True
        self.stream_guard_error = True
        logger.warning("OpenAI stream guard failed; the stream was ended with the guard's marker")
        frames = None
        if self._oguard is not None:
            try:
                frames = self._oguard.abort()
            except BaseException as e:
                if not _recoverable(e):
                    raise
        if self._responses:  # RA27: the markers, then response.incomplete (content_filter)
            if not frames:
                frames = [json.dumps({"type": "response.incomplete", "sequence_number": self._resp_seq, "response": {
                    "object": "response", "status": "incomplete", "output": [],
                    "incomplete_details": {"reason": "content_filter"}}})]
            return _responses_sse(frames)
        if not frames:
            mark = {"object": "chat.completion.chunk", "choices": [
                {"index": 0, "delta": {"content": "[BLOCKED by guardrail 'secrets/detected']"}, "finish_reason": None}]}
            stop = {"object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
            frames = [json.dumps(mark), json.dumps(stop), "[DONE]"]
        return b"".join(f"data: {f}\n\n".encode() for f in frames)

    def _measure(self, obj):
        """Count one event's output bytes by block kind (Anthropic, OpenAI chat or Responses). Observes only: it
        changes nothing that is forwarded, and an error is logged by type and costs the call its split, no more."""
        try:
            b = self._blocks
            if "choices" in obj:
                for c in obj.get("choices") or ():
                    d = c.get("delta") if isinstance(c, dict) else None
                    if not isinstance(d, dict):
                        continue
                    b["text"] += _nbytes(d.get("content"))
                    for tc in d.get("tool_calls") or ():
                        fn = tc.get("function") if isinstance(tc, dict) else None
                        b["tool"] += _nbytes(fn.get("arguments")) if isinstance(fn, dict) else 0
                if isinstance(obj.get("usage"), dict):
                    self._blocks_final = True
                return
            t = obj.get("type")
            if self._responses:
                if t == "response.output_text.delta":
                    b["text"] += _nbytes(obj.get("delta"))
                elif t == "response.function_call_arguments.delta":
                    b["tool"] += _nbytes(obj.get("delta"))
                return
            if t == "content_block_start":
                if (obj.get("content_block") or {}).get("type") in ("thinking", "redacted_thinking"):
                    b["thinking_seen"] = True
            elif t == "content_block_delta":
                d = obj.get("delta") or {}
                dt = d.get("type")
                if dt == "text_delta":
                    b["text"] += _nbytes(d.get("text"))
                elif dt == "input_json_delta":
                    b["tool"] += _nbytes(d.get("partial_json"))
                elif dt == "thinking_delta":
                    b["thinking_seen"] = True
                    b["thinking"] += _nbytes(d.get("thinking"))
            elif t == "message_delta" and isinstance((obj.get("usage") or {}).get("output_tokens"), int):
                self._blocks_final = True
        except Exception as e:
            self._blocks_failed = True
            logger.warning("output bytes not measured (non-fatal): %s", type(e).__name__)

    _RESP_TIMED = {"response.output_text.delta": "text", "response.function_call_arguments.delta": "tool",
                   "response.custom_tool_call_input.delta": "tool",
                   "response.reasoning_summary_text.delta": "thinking", "response.reasoning_text.delta": "thinking"}
    _RESP_ITEM = {"reasoning": "thinking", "message": "text", "function_call": "tool", "custom_tool_call": "tool"}
    _ANT_START = {"thinking": "thinking", "redacted_thinking": "thinking", "text": "text", "tool_use": "tool",
                  "server_tool_use": "tool"}
    _ANT_DELTA = {"thinking_delta": "thinking", "text_delta": "text", "input_json_delta": "tool"}

    def on_block_event(self, kind, t, start=False):
        """The stream event hook (one per observer, shared with other trackers): a content block of `kind`
        (thinking / text / tool) starts (`start`: the open one of that kind is closed into the sum) or has a delta
        at monotonic time `t` (first and last kept). O(1), no allocation."""
        s = self._btimes[kind]
        if start:
            if s[1] is not None:
                s[0] += s[2] - s[1]
                s[1] = None
            return
        if s[1] is None:
            s[1] = t
        s[2] = t

    def _time_event(self, obj):
        """Timestamp one event's block (Anthropic, Responses). OpenAI chat streams are not timed: a reasoning
        model's thinking hides in time to first token, so a 0 would read as measured; their four columns stay NULL
        (the estimate path applies). Observes only; an error is logged by type and leaves the call's timing NULL."""
        if self._btimes_failed:
            return
        try:
            t = obj.get("type")
            if "choices" in obj:  # chat completions: not measured (see above)
                self._btimes_failed = True
                return
            if self._responses:
                if t in self._RESP_TIMED:
                    self.on_block_event(self._RESP_TIMED[t], _now())
                elif t == "response.output_item.added":
                    k = self._RESP_ITEM.get((obj.get("item") or {}).get("type"))
                    if k is not None:
                        self.on_block_event(k, 0.0, start=True)
            elif t == "content_block_delta":
                k = self._ANT_DELTA.get((obj.get("delta") or {}).get("type"))
                if k is not None:
                    self.on_block_event(k, _now())
            elif t == "content_block_start":
                k = self._ANT_START.get((obj.get("content_block") or {}).get("type"))
                if k is not None:
                    self.on_block_event(k, 0.0, start=True)
        except Exception as e:
            self._btimes_failed = True
            logger.warning("output timing not measured (non-fatal): %s", type(e).__name__)

    def _anthropic(self, raw, obj):
        t = obj.get("type")
        if self.on_tool_use is not None or self.on_tool_issued is not None or self.on_tool_input is not None:
            self._watch_tool_use(t, obj)
        if t == "content_block_start" and (obj.get("content_block") or {}).get("type") == "tool_use":
            self.tool_uses += 1
            self.spawns += (obj.get("content_block") or {}).get("name") in ("Task", "Agent")
        if t == "message_start":
            usage = (obj.get("message") or {}).get("usage") or {}
            self.input_tokens = usage.get("input_tokens", 0)
            self.usage.update(usage)
        elif t == "message_delta":
            self.output_tokens = (obj.get("usage") or {}).get("output_tokens", self.output_tokens)
            self.usage["output_tokens"] = self.output_tokens
        elif t == "message_stop":
            self._report()

        if self._held is not None:
            delta = obj.get("delta") or {}
            if t == "content_block_delta" and delta.get("type") == "text_delta":
                return self._text(delta.get("text", ""))
            if t == "content_block_stop" and obj.get("index") == self._held["index"]:
                return self._end_text(raw)
            return raw

        if self._tool_mod:
            tm = self._tool_mod.get(obj.get("index"))
            delta = obj.get("delta") or {}
            if tm is not None and t == "content_block_delta" and delta.get("type") == "input_json_delta":
                part = str(delta.get("partial_json") or "")
                if tm["fail"]:
                    return b""
                if tm["pass"]:
                    return self._json_delta(obj.get("index"), self._tool_mod_chunk(tm, part))
                tm["parts"].append(part)
                tm["raws"].append(raw)
                tm["n"] += len(part)
                if tm["n"] > TOOL_INPUT_MODERATION_MAX:  # too big to hold: moderation gives up on this input
                    self.moderation_error = "InputTooLarge"
                    _moderation_error(ValueError("InputTooLarge"))
                    held, tm["parts"], tm["pass"] = "".join(tm["parts"]), [], True
                    if MODERATION_FAIL_CLOSED:
                        tm["pass"] = False
                        tm["parts"] = ["{"]  # unparseable: the finish step withholds it (fail closed)
                        tm["fail"] = True
                        return b""
                    return self._json_delta(obj.get("index"), self._tool_mod_chunk(tm, held))
                return b""
            if tm is not None and t == "content_block_stop":
                self._tool_mod.pop(obj.get("index"), None)
                tail = self._tool_mod_finish(obj.get("index"), tm)
                return tail + raw
        if self._json_restore:
            sr = self._json_restore.get(obj.get("index"))
            delta = obj.get("delta") or {}
            if sr is not None and t == "content_block_delta" and delta.get("type") == "input_json_delta":
                part = str(delta.get("partial_json") or "")
                try:
                    out = sr.push(part)
                except BaseException as e:
                    if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
                        raise
                    # Fail open: pass the raw text (and what the restorer still held) so nothing is lost.
                    self.restore_stats["error"] = type(e).__name__
                    self._json_restore.pop(obj.get("index"), None)
                    out = self._held_raw(sr, part)
                return self._json_delta(obj.get("index"), out)
            if sr is not None and t == "content_block_stop":
                self._json_restore.pop(obj.get("index"), None)
                tail = self._json_finish(sr)
                return (self._json_delta(obj.get("index"), tail) if tail else b"") + raw

        cb = obj.get("content_block") or {}
        if t == "content_block_start" and cb.get("type") == "text":
            self._held = {"index": obj.get("index"), "pending": "", "blocked": False,
                          "restore": self._new_stream(False)}
        elif t == "content_block_start" and cb.get("type") == "tool_use" and self.moderation is not None:
            # The input is held until its block ends: moderation reads whole string values, not JSON fragments.
            self._tool_mod[obj.get("index")] = {"parts": [], "raws": [], "n": 0, "pass": False,
                                                "fail": False, "sr": self._new_stream(True)}
        elif t == "content_block_start" and cb.get("type") == "tool_use" and self.vault is not None:
            sr = self._new_stream(True)
            if sr is not None:
                self._json_restore[obj.get("index")] = sr
        return raw

    def _tool_mod_chunk(self, tm, text):
        """Restore (tokens to values) a piece of a tool_use input on its way out; fail open to the raw text."""
        sr = tm["sr"]
        if sr is None:
            return text
        try:
            return sr.push(text)
        except BaseException as e:
            if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
                raise
            self.restore_stats["error"] = type(e).__name__
            tm["sr"] = None
            return self._held_raw(sr, text)

    def _tool_mod_finish(self, index, tm):
        """The moderated (then restored) input of a tool_use block as one input_json_delta; b"" when empty."""
        sr = tm["sr"]
        if tm["pass"]:  # moderation gave up on this oversized input: flush the restorer
            tail = self._json_finish(sr) if sr is not None else ""
            return self._json_delta(index, tail) if tail else b""
        full = "".join(tm["parts"])
        if not full:
            return b""
        text, withheld = full, None
        try:
            if tm["fail"]:
                raise ValueError("InputTooLarge")
            try:
                obj = json.loads(full)
            except ValueError:
                obj = None
            if isinstance(obj, (dict, list)):
                withheld, edited = _moderate_tool_input(self.moderation, obj)
                if edited and withheld is None:
                    text = json.dumps(obj, ensure_ascii=False)
            else:  # truncated or not JSON: judge the raw text; redaction would not be safe here
                _, _, withheld = self.moderation.check(full, "")
        except BaseException as e:
            if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
                raise
            self.moderation_error = type(e).__name__
            _moderation_error(e)
            withheld = "moderation_error" if MODERATION_FAIL_CLOSED else None
        if withheld is not None:
            self.moderation_blocked = withheld
            logger.warning("Streamed tool input withheld by content moderation (%s)", withheld)
            return self._json_delta(index, json.dumps(_withheld_input(withheld)))
        out = self._tool_mod_chunk(tm, text)
        if tm["sr"] is not None:
            out += self._json_finish(tm["sr"])
        if out == full:  # nothing redacted or restored: the upstream events go out byte for byte
            return b"".join(tm["raws"])
        return self._json_delta(index, out) if out else b""

    def _new_stream(self, json_mode):
        """A StreamRestorer for one block, or None (no vault, or it failed: the block then streams as it is)."""
        if self.vault is None:
            return None
        try:
            return self.vault.stream(json_mode)
        except BaseException as e:
            if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
                raise
            self.restore_stats["error"] = type(e).__name__
            return None

    @staticmethod
    def _held_raw(sr, chunk):
        """After a restorer failed on `chunk`: the raw text it still holds (which includes the chunk once it was
        appended), else the chunk itself."""
        try:
            held = sr.held()
            return held if held.endswith(chunk) else held + chunk
        except BaseException as e:
            if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
                raise
            return chunk

    def _json_finish(self, sr):
        try:
            tail = sr.finish()
            self._count_restore(sr)
            return tail
        except BaseException as e:
            if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
                raise
            self.restore_stats["error"] = type(e).__name__
            return self._held_raw(sr, "")

    def _watch_openai_tools(self, obj):
        """OpenAI chat tool calls as they stream (C3 R3 CT18): the id and name from a call's deltas, its arguments
        joined (hashed as they arrive past INPUT_PARSE_MAX, as _watch_tool_use does); each call is reported to
        on_tool_input (the guard's loop check) when its choice finishes. Reads only; never changes a byte; never
        raises."""
        try:
            for c in obj.get("choices") or ():
                if not isinstance(c, dict):
                    continue
                delta = c.get("delta")
                for tc in (delta.get("tool_calls") if isinstance(delta, dict) else None) or ():
                    if not isinstance(tc, dict):
                        continue
                    ib = self._oa_inputs.setdefault((c.get("index"), tc.get("index")),
                                                    {"id": "", "name": "", "parts": [], "n": 0, "hasher": None})
                    if isinstance(tc.get("id"), str) and tc["id"]:
                        ib["id"] = tc["id"]
                    f = tc.get("function")
                    if not isinstance(f, dict):
                        continue
                    if isinstance(f.get("name"), str) and f["name"]:
                        ib["name"] = f["name"]
                    part = f.get("arguments")
                    if not isinstance(part, str) or not part:
                        continue
                    ib["n"] += len(part)
                    if ib["hasher"] is not None:
                        ib["hasher"].update(part.encode("utf-8", "surrogatepass"))
                    elif ib["n"] > INPUT_PARSE_MAX:  # too big to keep: hash the raw text as it arrives
                        ib["hasher"] = raw_input_hasher()
                        for p in ib["parts"] + [part]:
                            ib["hasher"].update(p.encode("utf-8", "surrogatepass"))
                        ib["parts"] = []
                    else:
                        ib["parts"].append(part)
                if c.get("finish_reason"):
                    for key in [k for k in self._oa_inputs if k[0] == c.get("index")]:  # in the order the calls began
                        ib = self._oa_inputs.pop(key)
                        if not ib["id"]:
                            continue
                        try:
                            raw = (HashedInput(ib["hasher"].hexdigest()) if ib["hasher"] is not None
                                   else "".join(ib["parts"]))
                            self.on_tool_input(ib["id"], ib["name"], raw)
                        except Exception:
                            pass
        except Exception:
            pass

    def _watch_tool_use(self, t, obj):
        """Assemble streamed Task/Agent tool_use blocks and report each at its content_block_stop,
        before that event is forwarded; report every tool_use id there too (when the model issued it:
        the client runs the tool only after this), and every tool_use's id, name and input JSON text
        (on_tool_input: the guard's loop check). Reads only; never changes a byte; never raises."""
        try:
            if t == "content_block_start":
                cb = obj.get("content_block") or {}
                if (cb.get("type") == "tool_use" and self.on_tool_input is not None
                        and isinstance(cb.get("id"), str) and cb.get("id")):
                    self._inputs[obj.get("index")] = {"id": cb["id"], "name": str(cb.get("name") or ""), "parts": [],
                                                      "n": 0, "hasher": None}
                if cb.get("type") == "tool_use" and isinstance(cb.get("id"), str) and cb.get("id"):
                    self._tool_ids[obj.get("index")] = cb["id"]
                if (cb.get("type") == "tool_use" and cb.get("name") in ("Task", "Agent")
                        and self.on_tool_use is not None):
                    self._tool_blocks[obj.get("index")] = {"id": cb.get("id", ""), "name": cb.get("name"), "parts": []}
            elif t == "content_block_delta":
                delta = obj.get("delta") or {}
                ib = self._inputs.get(obj.get("index"))
                if ib is not None and delta.get("type") == "input_json_delta":
                    part = str(delta.get("partial_json") or "")
                    ib["n"] += len(part)
                    if ib["hasher"] is not None:
                        ib["hasher"].update(part.encode("utf-8", "surrogatepass"))
                    elif ib["n"] > INPUT_PARSE_MAX:  # too big to keep: hash the raw text as it arrives
                        ib["hasher"] = raw_input_hasher()
                        for p in ib["parts"]:
                            ib["hasher"].update(p.encode("utf-8", "surrogatepass"))
                        ib["hasher"].update(part.encode("utf-8", "surrogatepass"))
                        ib["parts"] = []
                    else:
                        ib["parts"].append(part)
                tb = self._tool_blocks.get(obj.get("index"))
                if tb is not None and delta.get("type") == "input_json_delta":
                    tb["parts"].append(str(delta.get("partial_json") or ""))
            elif t == "content_block_stop":
                ib = self._inputs.pop(obj.get("index"), None)
                if ib is not None:
                    try:
                        raw = (HashedInput(ib["hasher"].hexdigest()) if ib["hasher"] is not None
                               else "".join(ib["parts"]))
                        self.on_tool_input(ib["id"], ib["name"], raw)
                    except Exception:
                        pass
                tid = self._tool_ids.pop(obj.get("index"), None)
                if tid is not None and self.on_tool_issued is not None:
                    try:
                        self.on_tool_issued(tid)
                    except Exception:
                        pass
                tb = self._tool_blocks.pop(obj.get("index"), None)
                if tb is not None:
                    raw_input = "".join(tb["parts"]) or "{}"
                    if self.vault is not None:  # the subagent will arrive with the restored text: link on that
                        try:
                            raw_input = self.vault.restore_json(raw_input)[0]
                        except BaseException as e:
                            if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
                                raise
                    inp = json.loads(raw_input)
                    self.on_tool_use({"type": "tool_use", "id": tb["id"], "name": tb["name"], "input": inp})
        except Exception:
            pass

    def _text(self, text):
        """Add a text delta to the open block.

        Text is released in batches, keeping TEXT_HOLDBACK chars unsent (and any open secret prefix,
        `_core.stream_release_point`) so a secret that spans a batch boundary is still caught before any part of it
        is sent.
        """
        h = self._held
        if h["blocked"]:
            return b""
        h["pending"] += text
        if len(h["pending"]) <= TEXT_HOLDBACK:
            return b""
        blocked, marker = _check_response_text(h["pending"], self.on_secrets, self.warn_findings)
        self._count_scan(blocked)
        if blocked:
            return self._block(h, marker)
        cut = _stream_release_point(h["pending"])
        if cut is None:  # the hold behind an open secret prefix is over its limit
            marker = self._withhold_secret()
            if marker is not None:
                return self._block(h, marker)
            cut = len(h["pending"])
        if cut <= 0:
            return b""
        release = h["pending"][:cut]
        h["pending"] = h["pending"][len(release):]
        release, blocked_by = self._moderate(release, h["pending"], h)
        # A block ends the text block: flush the restorer first so a held partial token precedes the marker.
        release = self._restore(h, release, final=blocked_by is not None)
        out = self._delta(h["index"], release) if release else b""
        if release:
            self._full_text_parts.append(release)
        if blocked_by is not None:
            out += self._moderation_block(h, blocked_by)
        return out

    def _end_text(self, stop_raw):
        h, self._held = self._held, None
        if h["blocked"]:
            return stop_raw
        blocked, marker = _check_response_text(h["pending"], self.on_secrets, self.warn_findings)
        self._count_scan(blocked)
        if not blocked and _stream_unterminated_secret(h["pending"]):  # an unclosed quoted value at the end
            marker = self._withhold_secret()
            blocked = marker is not None
        if blocked:
            return self._block(h, marker) + stop_raw
        pending, blocked_by = self._moderate(h["pending"], "", h)
        pending = self._restore(h, pending, final=True)
        out = self._delta(h["index"], pending) if pending else b""
        if pending:
            self._full_text_parts.append(pending)
        if blocked_by is not None:
            out += self._moderation_block(h, blocked_by)
        return out + stop_raw

    def _moderate(self, release, lookahead, h):
        """(text to release, blocking category or None). A hit crossing the release end goes back to the held
        text. Fail open: a moderation error releases the text unchanged (recorded on the trace at the end)."""
        if self.moderation is None or not release:
            return release, None
        behind = h.get("behind", "")  # unredacted text released before this piece: look-behind context
        try:
            out, carry, blocked = self.moderation.check(release, lookahead[:MODERATION_LOOKAHEAD], behind)
        except BaseException as e:
            if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
                raise
            self.moderation_error = type(e).__name__
            _moderation_error(e)
            if MODERATION_FAIL_CLOSED:  # fail closed: withhold the rest of the block
                return "", "moderation_error"
            return release, None
        h["behind"] = (behind + release[:len(release) - len(carry)])[-MODERATION_BEHIND:]
        if carry:
            h["pending"] = carry + h["pending"]
        return out, blocked

    def _moderation_block(self, h, category):
        """Withhold the rest of this text block: one marker, later text dropped (like a secret block)."""
        h["blocked"] = True
        h["pending"] = ""
        self.moderation_blocked = category
        label = _moderation_label(category)
        logger.warning("Streamed text withheld by content moderation (%s)", category)
        return self._delta(h["index"], f"[AgentQila: the rest of this reply was withheld by content "
                                       f"moderation ({label})]")

    def _restore(self, h, text, final=False):
        """Restore vault tokens in released text (Rust StreamRestorer; holds back a partial token). Fail open:
        on error the text goes out as it is, tokens included."""
        sr = h.get("restore")
        if sr is None:
            return text
        try:
            out = sr.push(text)
            if final:
                out += sr.finish()
                self._count_restore(sr)
            return out
        except BaseException as e:
            if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
                raise
            self.restore_stats["error"] = type(e).__name__
            h["restore"] = None
            return self._held_raw(sr, text)

    def _count_restore(self, sr):
        restored, unresolved = sr.stats()
        self.restore_stats["restored"] += restored
        self.restore_stats["unresolved"] += unresolved
        if restored:
            self.restore_stats["blocks"] += 1

    def _json_delta(self, index, partial):
        return _sse_event("content_block_delta", {
            "type": "content_block_delta", "index": index,
            "delta": {"type": "input_json_delta", "partial_json": partial},
        })

    def _block(self, h, marker):
        """Replace the rest of a text block with the guardrail marker; later text is dropped."""
        h["blocked"] = True
        h["pending"] = ""
        logger.warning("Streamed text blocked by guardrails (secret replaced)")
        return self._delta(h["index"], marker)

    def _delta(self, index, text):
        self._mark_first()
        return _sse_event("content_block_delta", {
            "type": "content_block_delta", "index": index,
            "delta": {"type": "text_delta", "text": text},
        })

    # ── metrics ──

    def _withhold_secret(self):
        """Held text that cannot be scanned whole (cc_embed's `withhold`): the guard's marker in block mode (counted
        blocked), None with secrets relaxed (counted warned, content-free)."""
        if self.on_secrets in (None, "block"):
            self._count_scan(True)
            return "[BLOCKED by guardrail 'secrets/detected']"
        self._count_scan(False)
        self.warn_findings.append((1, ["held_secret"]))
        return None

    def _count_scan(self, blocked):
        self.scans += 1
        if blocked:
            self.blocked_count += 1

    def _note_stream_injection(self):
        """RA29: the streamed fetched-text hits the guard withheld join the run's fact, once per stream, whether the
        stream ended or broke (Task 13 follow-up: a client that disconnects mid-stream). Returns the guard's
        `indirect_injection` stats or None. Never raises."""
        if self._oguard is None or getattr(self, "_injection_noted", False):
            return None
        try:
            inj = json.loads(self._oguard.stats()).get("indirect_injection")
        except BaseException as e:
            if not _recoverable(e):
                raise
            return None
        if isinstance(inj, dict) and inj.get("count"):
            self._injection_noted = True
            if self.on_injection is not None:
                try:
                    self.on_injection(int(inj["count"]))
                except Exception as e:
                    logger.debug("indirect injection not noted: %s", type(e).__name__)
            return inj
        return None

    def interrupted(self, reason="upstream_error"):
        """The stream broke before it ended: record the unfinished steps as errors (once). `reason` (hardening Task
        8): idle_timeout, deadline, client_disconnect or upstream_error."""
        self._note_stream_injection()
        self._gate_finish()
        self._completion_estimates = not self.usage and not self._reported
        self._end_completion(reason)
        if not self._reported:
            self._reported = True
            # The provider bills what it streamed before the break: the budget is charged the usage seen so far
            # (once: _report and this share _reported). No usage row is written, as before (the cost page's
            # reconciliation shows the difference).
            if self._responses and self.usage_meta is not None:
                # R2-2: a broken Responses stream is charged and recorded on the estimate, marked estimated
                if self.trace is not None:
                    self.trace.step("response_scan", "error", "stream interrupted")
                _record_llm_usage(self.usage_meta, self._estimated_usage(), self.trace, estimated=True)
                return
            if self.trace is not None:
                self.trace.step("response_scan", "error", "stream interrupted")
            if self.usage_meta is not None and self.usage:
                # D10: the usage seen so far is recorded (usage_basis partial) and charged once, as before
                if not self._btimes_failed:
                    self.usage_meta["output_times"] = self._btimes
                _record_llm_usage(self.usage_meta, self.usage, self.trace)
            elif self.usage_meta is not None and self.completion is not None:
                # D10: an incomplete stream keeps a row even when no usage arrived (a reset can discard the unread
                # message_start): the estimate, marked estimated
                _record_llm_usage(self.usage_meta, self._incomplete_estimate(), self.trace, estimated=True)
            elif self.trace is not None:
                self.trace.step("usage_record", "error", "stream interrupted")

    def _mark_first(self):
        if self.ttft_ms is None:
            self.ttft_ms = (time.monotonic() - self.t0) * 1000

    def _report(self):
        if self._reported:
            return
        self._reported = True
        self._end_completion("eof")  # at message_stop the terminal event decides; else the stream ended early
        elapsed = time.monotonic() - self.t0
        ttft = f"{self.ttft_ms:.0f}ms" if self.ttft_ms is not None else "n/a"
        rate = self.output_tokens / elapsed if self.output_tokens and elapsed > 0 else 0.0
        logger.info("Stream done: TTFT %s, %s output tokens, %.1f tok/s, %.1fs total",
                    ttft, self.output_tokens, rate, elapsed)
        if self.usage_meta is not None and self.usage:
            gated = bool(self._gated or self._gate_withheld or self._gate_errors)  # unmeasured calls: no split
            if self._blocks_final and not self._blocks_failed and not gated:  # a cut-off stream has no complete usage: no split
                self.usage_meta["output_blocks"] = self._blocks
            if not self._btimes_failed:  # T11: what was seen, a cut stream included
                self.usage_meta["output_times"] = self._btimes
            _record_llm_usage(self.usage_meta, self.usage, self.trace)
        elif self._responses and self.usage_meta is not None:  # R2-2: no terminal usage event: the estimate
            _record_llm_usage(self.usage_meta, self._estimated_usage(), self.trace, estimated=True)
        elif self.trace is not None:
            self.trace.step("usage_record", "skipped", "no usage in stream")
        if self.trace is not None:
            scans, blocked, warned = self.scans, self.blocked_count, len(self.warn_findings)
            resp_counts = {}
            if self._oguard is not None:  # CT14: the guard's own counts (holdback scans)
                try:
                    st = json.loads(self._oguard.stats())
                    scans, blocked, warned = scans + st["scans"], blocked + st["blocked"], warned + st["warned"]
                    resp_counts = {k: int(st.get(k) or 0) for k in ("stream_text_mismatch", "stream_unknown_event")
                                   if k in st}
                    inj = st.get("indirect_injection")
                    if isinstance(inj, dict) and inj.get("count"):  # RA29: as a whole reply's (content-free)
                        resp_counts["indirect_injection"] = {"count": int(inj["count"]),
                                                             "rules": [str(r) for r in inj.get("rules") or ()]}
                        self._note_stream_injection()
                    self.moderation_blocked = self.moderation_blocked or st.get("moderation_blocked")
                    for k in ("restored", "unresolved", "blocks"):
                        self.restore_stats[k] += int(st.get(k) or 0)
                except BaseException as e:
                    if not _recoverable(e):
                        raise
                    self.stream_guard_error = True
            if self.stream_guard_error or self._oguard_failed:
                self.trace.step("response_scan", "error", "stream guard failed; stream ended with the marker",
                                detail={"scans": scans, "blocked": blocked, "warned": warned,
                                        "error": "stream_guard_error"})
            elif self._oguard_missing:
                self.trace.step("response_scan", "error", "stream guard unavailable; the stream was not held",
                                detail={"scans": scans, "blocked": blocked, "warned": warned,
                                        "error": "stream_guard_unavailable"})
            elif self._openai_unheld and self._oguard is None and not self.scans:
                self.trace.step("response_scan", "skipped", "OpenAI-style stream outside chat completions: not scanned",
                                detail={"scans": 0, "blocked": 0, "warned": 0})
            elif self._oguard is not None:
                decision = f"{scans} stream scan(s), {blocked} blocked" + (f", {warned} warned" if warned else "")
                self.trace.step("response_scan", "blocked" if blocked else "warned" if warned else "passed",
                                decision, detail={"scans": scans, "blocked": blocked, "warned": warned, **resp_counts})
            else:
                decision = f"{self.scans} stream scan(s), {self.blocked_count} blocked"
                if self.warn_findings:
                    decision += "; " + _reply_warn_note(self.warn_findings, self.scans)
                self.trace.step("response_scan", "blocked" if self.blocked_count
                                else "warned" if self.warn_findings else "passed", decision)
            try:
                pipeline_steps.tool_calls_step(self.trace, self.tool_uses, self.spawns,
                                               guarded=GUARD_ENABLED and self.on_tool_input is not None)
            except BaseException as e:
                if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
                    raise
                self.trace.error("tool_calls", e, "trace step failed; request continued")
            _reply_moderation_step(self.trace, self.moderation, self.usage_meta, self.moderation_error)
            _restore_step(self.trace, self._vault_seen, self.restore_stats)
        try:
            full_text = "".join(self._full_text_parts)
            _record_cbe_evaluation(
                context_text=self.context, task_text=self.task, response_text=full_text,
                agent_id=self.agent_id,
                span_id=(self.usage_meta or {}).get("span_id") or "",
                tool_calls_json=self.tool_calls_json, allowed_tools=self.allowed_tools,
                run_id=(self.usage_meta or {}).get("run_id"), turn_seq=(self.usage_meta or {}).get("turn_seq"),
                trace=self.trace, prompt_kind=(self.usage_meta or {}).get("task_kind"),
            )
        except Exception as e:
            logger.warning(f"CBE evaluation failed (non-fatal): {type(e).__name__}")  # never the message: it can quote content


def _is_mcp_route(path):
    """An MCP gateway path: /mcp or anything under /mcp/ (any case; the query ignored)."""
    p = urllib.parse.urlsplit(path or "").path.lower()
    return p == "/mcp" or p.startswith("/mcp/")


def _is_a2a_route(path):
    """An A2A gateway path (AG1): /a2a, /a2a-push or anything under them (any case; the query ignored)."""
    p = urllib.parse.urlsplit(path or "").path.lower()
    return p in ("/a2a", "/a2a-push", "/federation", "/federation-send") or p.startswith(("/a2a/", "/a2a-push/", "/federation/", "/federation-send/"))


def _mcp_run_id(headers, workspace):
    """M17: the run an MCP request belongs to, for its decision rows: the run of the request's run header (the
    Claude Code session id), scoped to the caller's workspace as on the LLM path, resolved without counting; kept only
    when that run is already attributed to the caller's workspace (the LLM path's ownership check). No header, a
    malformed one, a run of another workspace, an unknown run or a failed lookup: None. Nothing is created or
    counted: the trace carries the id only, never a RunContext."""
    try:
        if _session_id_from_request(headers, None) is None:
            return None
        ctx = run_identity.resolve(headers, None, "", count=False, is_main=True, workspace=workspace)
        rid = getattr(ctx, "run_id", None)
        if not rid or IDENTITY is None:
            return None
        owners = IDENTITY.run_owners([rid, getattr(ctx, "parent_run_id", None)])
    except Exception as e:  # no run rather than a wrong one
        logger.warning("mcp run lookup failed: %s", type(e).__name__)
        return None
    if owners.get(rid) != workspace or any(ws != workspace for ws in owners.values()):
        return None
    return rid


def _mcp_reason(resp):
    """The fixed code of a gateway HTTP refusal (`{"error": code}`), else None."""
    if resp.status < 400 or resp.streaming:
        return None
    try:
        err = json.loads(b"".join(resp.body)).get("error")
    except (ValueError, AttributeError, TypeError):
        return None
    return err if isinstance(err, str) and re.fullmatch(r"[a-z_]{1,64}", err) else None


def _mcp_watch(sock, resp, done, max_s, heartbeat, end_client):
    """Watch a relayed MCP stream's client (once a second; ends when `done` is set).
    - Bytes the client sends after its request mean nothing here: they are read and dropped, so they never hide a
      later hang-up.
    - The end of the client's sending side is a half-close or a hang-up, which a read cannot tell apart: from then on
      an SSE comment (`heartbeat`) is written every second; a client still reading ignores it, a client gone makes
      the write fail. A failed write or a socket error aborts the stream (the slot is freed at once).
    - A stream open `max_s` seconds (0: no limit) is ended: the upstream socket is shut down (no handle close: see
      mcp_gateway.UpstreamResponse.abort) and so is the client's connection (`end_client`)."""
    import select
    deadline = time.monotonic() + max_s if max_s and max_s > 0 else None
    eof = False
    while not done.is_set():
        wait = 1.0
        if deadline is not None:
            wait = min(wait, deadline - time.monotonic())
            if wait <= 0:
                resp.abort(close_handle=False)
                end_client()
                return
        try:
            if eof:
                if done.wait(wait):
                    return
                heartbeat()
                continue
            readable, _, _ = select.select([sock], [], [], wait)
            if readable and not done.is_set():
                if not sock.recv(4096):  # stray bytes are dropped; nothing more: the sending side has ended
                    eof = True
                    heartbeat()
        except (OSError, ValueError):
            if not done.is_set():
                resp.abort()
            return


def listen_backlog(env=None):
    """`CC_PROXY_LISTEN_BACKLOG`: pending connections the listener queues (default 128, 1-4096). The library's own
    default is 5, which a burst of agents (each opening a connection per request) overflows."""
    raw = ((os.environ if env is None else env).get("CC_PROXY_LISTEN_BACKLOG") or "").strip()
    try:
        return min(max(int(raw), 1), 4096) if raw else 128
    except ValueError:
        return 128


def keepalive_settings(env=None):
    """Client connection reuse (docs/proxy-connections.md): `(on, idle_s, max_requests)`. `CC_PROXY_KEEPALIVE` (default
    on; 0 answers HTTP/1.0 and closes after every response, as before), `CC_PROXY_KEEPALIVE_IDLE_S` (how long a
    connection may wait for its next request, and for a request's headers: default 30, 0.1-3600) and
    `CC_PROXY_KEEPALIVE_MAX_REQUESTS` (requests served on one connection before it is closed: default 1000)."""
    env = os.environ if env is None else env

    def num(name, default, lo, hi, cast):
        try:
            return min(max(cast((env.get(name) or "").strip() or default), lo), hi)
        except ValueError:
            return default

    on = (env.get("CC_PROXY_KEEPALIVE") or "1").strip().lower() not in ("0", "false", "off", "no")
    return (on, num("CC_PROXY_KEEPALIVE_IDLE_S", 30.0, 0.1, 3600.0, float),
            num("CC_PROXY_KEEPALIVE_MAX_REQUESTS", 1000, 1, 1_000_000, int))


KEEPALIVE, KEEPALIVE_IDLE_S, KEEPALIVE_MAX_REQUESTS = keepalive_settings()


class _CountingReader:
    """A connection's rfile, counting the bytes handed out: after a request's headers the count tells whether its
    body was read to the end (a connection is reused only then). peek() consumes nothing and is not counted."""

    __slots__ = ("_f", "consumed")

    def __init__(self, f):
        self._f, self.consumed = f, 0

    def _n(self, b):
        self.consumed += len(b or b"")
        return b

    def read(self, *a):
        return self._n(self._f.read(*a))

    def read1(self, *a):
        return self._n(self._f.read1(*a))

    def readline(self, *a):
        return self._n(self._f.readline(*a))

    def readinto(self, buf):
        n = self._f.readinto(buf)
        self.consumed += n or 0
        return n

    def __getattr__(self, name):
        return getattr(self._f, name)


class _CountingWriter:
    """A connection's wfile, counting the bytes written: a response that announced a Content-Length and wrote another
    number of body bytes closes the connection."""

    __slots__ = ("_f", "written")

    def __init__(self, f):
        self._f, self.written = f, 0

    def write(self, b):
        n = self._f.write(b)
        self.written += len(b)
        return n

    def __getattr__(self, name):
        return getattr(self._f, name)


class ProxyServer(ThreadingHTTPServer):
    request_queue_size = listen_backlog()

    def __init__(self, *a, **k):
        self.cc_stopping = False  # set by stop_keepalive: every response from then on says Connection: close
        self._cc_idle, self._cc_idle_lock = set(), threading.Lock()  # connections waiting for a next request
        super().__init__(*a, **k)

    def stop_keepalive(self):
        """Stopping or draining: connections idle between requests are closed now, and every later response carries
        `Connection: close` (a balancer's kept-alive connections move to another replica). Never raises."""
        self.cc_stopping = True
        with self._cc_idle_lock:
            idle = list(self._cc_idle)
        for s in idle:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def shutdown(self):
        self.stop_keepalive()
        super().shutdown()


class CCProxyHandler(BaseHTTPRequestHandler):
    """Proxy Anthropic API calls through AgentQila.

    Connection reuse (docs/proxy-connections.md): HTTP/1.1 with keep-alive unless CC_PROXY_KEEPALIVE=0. Whether a
    connection may serve another request is decided in ONE place, `end_headers` (plus the check after the request in
    `handle_one_request`), never by the code that writes an answer: a response is reused only when it carried a
    Content-Length (or has no body), the request's body was read to its end, and nothing asked for a close; anything
    else is sent with `Connection: close` and closed. A new answer path cannot forget."""

    _ckpt_wt = None
    #: HTTP/1.0 (close after every response) with CC_PROXY_KEEPALIVE=0, read when used so a test can switch it.
    protocol_version = property(lambda self: "HTTP/1.1" if KEEPALIVE else "HTTP/1.0")

    # ── connection reuse ──

    def setup(self):
        super().setup()
        self._cc_conn_requests = 0
        if KEEPALIVE:
            self.rfile, self.wfile = _CountingReader(self.rfile), _CountingWriter(self.wfile)
            try:  # headers and body are separate writes: on a kept connection the body must not wait for an ACK
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass

    def _cc_live(self):
        """A real connection with reuse on (a handler built by hand around buffers behaves as before)."""
        return KEEPALIVE and isinstance(getattr(self, "rfile", None), _CountingReader)

    def handle(self):
        """The connection's requests, one after another. The first runs on the connection's own thread. Each later
        one runs on a fresh thread joined here: everything that keeps per-request state in thread-locals (identity,
        workspace, metric labels, the interceptor's scopes) was written for one thread per request, and a reused
        connection may carry different callers (a balancer in front). Between requests the connection waits at most
        KEEPALIVE_IDLE_S, and a stopping server closes it."""
        self.close_connection = True
        self.handle_one_request()
        while not self.close_connection:
            if not self._cc_await_request():
                return
            err = []

            def run():
                try:
                    self.handle_one_request()
                except BaseException as e:  # re-raised on the connection's thread (logged, connection closed)
                    err.append(e)

            t = threading.Thread(target=run, name="cc-keepalive-request", daemon=True)
            t.start()
            t.join()
            if err:
                raise err[0]

    def _cc_await_request(self):
        """Wait for the next request's first byte: False when none came within the idle time, the client closed, or
        the server is stopping."""
        srv = self.server
        lock = getattr(srv, "_cc_idle_lock", None)
        try:
            if lock is not None:
                with lock:
                    srv._cc_idle.add(self.connection)
            if getattr(srv, "cc_stopping", False):
                return False
            self.connection.settimeout(KEEPALIVE_IDLE_S)
            return bool(self.rfile.peek(1))
        except (OSError, ValueError):  # idle timeout, reset, or closed by stop_keepalive
            return False
        finally:
            if lock is not None:
                with lock:
                    srv._cc_idle.discard(self.connection)

    def _cc_body_unread(self):
        """True unless this request's body was read to its end (so the next bytes are the next request). A body sent
        with both a Transfer-Encoding and a Content-Length, a repeated or malformed Content-Length: always True."""
        hdrs = getattr(self, "headers", None)
        if hdrs is None:
            return True
        lengths = hdrs.get_all("Content-Length") or []
        if hdrs.get("Transfer-Encoding") is not None:
            return bool(lengths) or not getattr(hdrs, "_cc_body_read", False)
        if len(lengths) > 1:
            return True
        raw = lengths[0] if lengths else "0"
        raw = raw or "0"
        if not (raw.isascii() and raw.isdigit()):
            return True
        return self.rfile.consumed - getattr(self, "_cc_body_start", self.rfile.consumed) != int(raw)

    def _cc_close_reason(self):
        """Why this response must be the connection's last, or None. Read by end_headers."""
        sent = getattr(self, "_cc_sent", {})
        bodyless = self._cc_status in (204, 304) or self.command == "HEAD"
        if sent.get("te") or sent.get("cl") == "invalid":
            return "framing"
        if sent.get("cl") is None and not bodyless:
            return "no_length"
        if getattr(self, "_cc_conn_requests", 0) >= KEEPALIVE_MAX_REQUESTS:
            return "request_cap"
        if getattr(self.server, "cc_stopping", False) or (READY is not None and READY.draining):
            return "stopping"
        if self._cc_body_unread():
            return "request_body"
        return None

    def send_response_only(self, code, message=None):
        self._cc_status, self._cc_sent = code, {}
        super().send_response_only(code, message)

    def send_header(self, keyword, value):
        if self._cc_live():
            low = keyword.lower()
            if low == "connection":  # the proxy's own decision, written once by end_headers
                if "close" in str(value).lower():
                    self.close_connection = True
                return
            if low == "keep-alive":  # an upstream's keep-alive terms are not this connection's
                return
            sent = self._cc_sent
            if low == "content-length":
                v = str(value).strip()
                sent["cl"] = v if sent.get("cl") in (None, v) and v.isascii() and v.isdigit() else "invalid"
            elif low == "transfer-encoding":
                sent["te"] = True
        super().send_header(keyword, value)

    def end_headers(self):
        if not self._cc_live() or getattr(self, "_cc_status", 0) < 200:  # 1xx: not the answer yet
            return super().end_headers()
        if not self.close_connection and self._cc_close_reason() is not None:
            self.close_connection = True
        if self.close_connection:
            BaseHTTPRequestHandler.send_header(self, "Connection", "close")
        elif self.request_version != "HTTP/1.1":  # an HTTP/1.0 client that asked to keep the connection
            BaseHTTPRequestHandler.send_header(self, "Connection", "keep-alive")
        super().end_headers()
        self._cc_body_at = self.wfile.written  # the body starts here

    def parse_request(self):
        """Every request on a keep-alive connection starts clean (hardening review): the previous request's status
        (which _send_error reads as "headers already sent") and its request id never carry over, on any route."""
        self._release_probe()
        self._seen_status = 0
        self._cc_request_id = None
        self._cc_application_identity = None  # review H1: a resolved identity belongs to the request that resolved it
        self._cc_application = None  # (application row or None,) resolved with that identity; the same rule
        self._cc_up = self._cc_route = self._cc_refusal = None
        self._cc_refusal_status = 400
        self._stored_body = self._guard_slot = self._ckpt_wt = None
        self._scale_held = []
        self._seen_model = ""
        ok = super().parse_request()
        if ok and [d for d in self.headers.defects if not isinstance(d, _BODY_PART_DEFECTS)]:
            # review M3: a header line that did not parse hides every header after it (Content-Length, Transfer-
            # Encoding), so the body would be read as the next request. Refused, closed, nothing read or forwarded.
            self.close_connection = True
            self._send_refusal(_path_family(self.path), 400, "malformed_headers", close=True)
            ok = False
        self._cc_mfamily = _METRIC_CTX.family = _metrics_family(self.path) if ok else "other"
        if ok and self._cc_live():
            self._cc_parsed = True
            self._cc_conn_requests += 1
            self._cc_body_start = self.rfile.consumed  # the headers end here
            try:
                self.connection.settimeout(None)  # the idle / header wait is over: the body has its own deadline
            except OSError:
                pass
        return ok

    def handle_one_request(self):
        """One request, counted for /__cc_metrics by route family and status class (`no_response`: none was sent).
        A connection that sent no request line (a probe, a timeout) is not a request."""
        self.raw_requestline = b""
        self._cc_mstatus, self._cc_mfamily = 0, "other"
        live = self._cc_live()
        if live:
            self._cc_status, self._cc_sent, self._cc_body_at, self._cc_drained = 0, {}, None, False
            self._cc_parsed = False
            try:
                self.connection.settimeout(KEEPALIVE_IDLE_S)  # request line and headers; parse_request clears it
            except OSError:
                pass
        try:
            super().handle_one_request()
            if live and self._cc_parsed:
                self._cc_after_request()
        finally:
            if self.raw_requestline:
                METRICS.requests.inc(family=self._cc_mfamily, outcome=_proxy_metrics.status_class(self._cc_mstatus))

    def _cc_after_request(self):
        """After a request's handler returned: the connection is kept only when an answer went out whole (the body
        bytes written equal the Content-Length it announced) and the request body was read to its end. A connection
        closed with request body still unread is drained (bounded) first, so the client reads the answer and an end
        of stream instead of a reset."""
        if not self.close_connection:
            sent, at = self._cc_sent, self._cc_body_at
            why = None
            if self._cc_status < 200 or at is None:
                why = "no_response"
            elif (sent.get("cl") is not None and self.command != "HEAD" and self._cc_status not in (204, 304)
                  and self.wfile.written - at != int(sent["cl"])):
                why = "length_mismatch"
            elif self._cc_body_unread():
                why = "request_body"
            if why is not None:
                logger.warning("connection closed after %s %s: %s", self.command, _metrics_family(self.path), why)
                self.close_connection = True
        if self.close_connection and not self._cc_drained:
            hdrs = self.headers
            chunked = hdrs.get("Transfer-Encoding") is not None
            if chunked and getattr(hdrs, "_cc_body_read", False):
                return
            left = None if chunked else _ingress.unread_length(hdrs)
            if left is not None:
                left = max(0, left - (self.rfile.consumed - self._cc_body_start))
            if left != 0:
                _ingress.drain(self.rfile, getattr(self, "connection", None), left)

    def send_response(self, code, message=None):
        self._cc_mstatus = code
        # C3 R3 SO16: the next request of a sequential client starts after these headers, so this request's new pins
        # are in the shared store first (the write overlapped the upstream call; at most 250 ms more here, then the
        # write goes on and the 1 s flusher covers a failure, counted writethrough_late).
        self._seen_status = code  # for the Connect page's recent-clients ring
        wt, self._ckpt_wt = self._ckpt_wt, None
        if wt is not None:
            try:
                wt.wait()
            except Exception:
                pass
        super().send_response(code, message)

    def _release_probe(self):
        """An admitted half-open probe that ended before reaching the upstream (refused locally, client gone, an
        exception before the connect) is handed back, so the next request may probe at once."""
        held, self._cc_probe = getattr(self, "_cc_probe", None), None
        if held is not None:  # the token: a stale probe's release never frees a newer probe's slot
            held[0].release(time.monotonic(), held[1])

    def _refuse_origin(self):
        """Security audit M1, first on every request: a Host that is not one of the proxy's own names (a page that
        rebound its DNS name to this machine) is refused 403 `host_not_allowed`, and a request a browser sent from
        another site 403 `origin_not_allowed` (context_compiler.proxy_origin). Nothing is read, forwarded or
        recorded, and no provider key is added. The MCP and A2A routes check Origin against their own lists. True
        when refused (answered)."""
        own = _is_mcp_route(self.path) or _is_a2a_route(self.path)
        code = ORIGIN_GUARD.check(self.headers.items(), origin=not own, shared=INSTALL_MODE == "shared")
        if code is None:
            return False
        self._send_refusal(_path_family(self.path), _proxy_origin.STATUS, code,
                           message=_proxy_origin.MESSAGES[code], close=True)
        self._drain_unread()
        return True

    def do_POST(self):
        if self._refuse_origin():
            return
        if WORKFORCE_PRIVATE and not _workforce_privacy.provider_path(self.path):
            self.close_connection = True  # before the answer, so it says Connection: close
            self._send_json(403, {"error": "workforce_profile_recording_disabled"})
            return
        self._cc_up = self._cc_route = None  # this request's route (set by _refuse_unsupported_upstream)
        self._cc_request_id = None  # this request's (a keep-alive handler serves several); set by its trace
        if urllib.parse.urlsplit(self.path).path.startswith("/v1/debug/"):
            return self._handle_debug("POST")  # the proxy's own endpoints; never forwarded
        if not ADMISSION.try_enter():  # hardening H3: bounded, never queued, before the body is read
            self._ckpt_wt = None
            self._send_public_error("proxy_busy", retry_after=1)
            return self._drain_unread()
        try:
            return self._do_post_admitted()
        finally:
            self._release_probe()
            ADMISSION.leave()  # every exit path: answered, exception, client gone

    def _do_post_admitted(self):
        trace = TraceRecorder(agent_id=getattr(cc, "agent_id", ""), enabled=TRACE_ENABLED)
        self._cc_request_id = trace.request_id  # D9: the id a public error carries (x-cc-request-id)
        _set_current_request(trace.request_id)
        self._guard_slot = None  # (run_id, root_run_id, request_id) once the guard checked the request
        self._scale_held = []  # C3 R3: the shared levels this request holds (ws_streams, guard_subagents)
        self._ckpt_wt = None  # C3 R3 SO16: this request's checkpoint write-through, waited for before the status line
        self._seen_status = 0
        self._seen_model = ""
        self._cc_run_conv = ""  # the conversation whose run `_do_post` began (tracker.begin); ended once, below
        INFLIGHT.enter()
        try:
            if not self._refuse_misconfigured():
                try:
                    self._do_post(trace)
                finally:
                    # The single cleanup point (proxy hardening): every exit of `_do_post` after its run began (a reply,
                    # a refusal, an upstream error, a stream that ended or broke, an exception) refreshes the run's end
                    # here, once, after the reply was sent and before the trace below is submitted. Never add another
                    # `tracker.end_request` call (tests/test_proxy_single_cleanup.py).
                    if self._cc_run_conv:
                        try:  # never masks an exception of _do_post; the type name only (a sink error may quote content)
                            with _cc_lock:
                                tracker.end_request(self._cc_run_conv)
                        except Exception as e:
                            logger.warning("run end not recorded: %s", type(e).__name__)
        finally:
            INFLIGHT.leave()
            _note_seen(self, getattr(_REQUEST_IDENTITY, "value", None))
            _scale_leave(self._scale_held)  # every path: a streamed reply's slot is freed when the request ends
            _REQUEST_IDENTITY.value = None  # the workspace stays named until the rows below are queued
            if (DECISION_SUMMARY_STORED and INSTALL_MODE == "shared" and trace.enabled
                    and trace.identity is not None):
                # G25: the request's canonical decision JSON (cc-telemetry decision_summary over {component, action,
                # detail?} steps), the same bytes on the direct, outbound and inbound paths for the same decisions
                trace.decision_summary = _gateway_upstream.decision_summary(trace.identity, trace._steps)
                if trace.decision_summary is not None:
                    trace.step("decision_summary", "applied", "decision JSON recorded",
                               detail={"summary": trace.decision_summary})
                else:
                    trace.step("decision_summary", "error", "decision JSON not computed")
            # every path (response sent, upstream error, client gone, exception): release a subagent slot
            _guard_request_done(self._guard_slot)
            trace.mark("done")  # no-op when a response path already marked it
            response_finished(trace, decision_tracker)  # a delivered tool-using response starts the next gap
            _set_current_request(None)
            _set_current_run(None, None)
            # Submitted also when tracing is off: the writer turns it into this request's cc_runs delta, and
            # writes its cc_tool_decisions rows (with or without a run).
            if trace_writer is not None and (trace.enabled or trace.run is not None or trace.tool_decisions
                                             or trace.attachment_rows or getattr(trace, "tool_access", None)
                                             or getattr(trace, "workflow_capture", None)):
                _trace_safe(trace, "recording", _recording_steps, trace)
                trace_writer.submit(trace)
            _metrics_ws.set_current_workspace(None)

    def _do_post(self, trace):
        global total_input_original, total_input_compressed, total_calls

        if _is_a2a_route(self.path):  # the A2A gateway (AG1): its own body cap, authentication and answers
            return self._a2a(trace, "POST")
        if _is_mcp_route(self.path):  # the MCP gateway: its own body cap, authentication and answers
            return self._mcp(trace, "POST")
        if self._refuse_unsupported_upstream():
            reason = getattr(self, "_cc_refusal", None) or UPSTREAM_REFUSAL
            status = getattr(self, "_cc_refusal_status", 400)
            trace.step("provider_policy", "blocked", f"upstream refused ({reason}); {status} returned",
                       detail={"reason": reason, "status": status})
            return
        start = time.monotonic()
        path = self.path
        # Step 1, identify (spec 6.1, hardening D1): from the path and headers only, before the body is read. A
        # refusal has been answered already; its unread body is drained (bounded) and the connection closed.
        identified = self._identify(trace, path)
        if identified is None:
            self._drain_unread()
            return
        ident, forward_base = identified
        try:
            body = _read_body(self.headers, self.rfile, sock=getattr(self, "connection", None))
        except _BodyError as e:
            self._send_body_error(e)
            return
        # Parsed once, here, so the policy is resolved (first trace step) for every POST:
        # for an unparseable body or another endpoint it comes from path and headers alone.
        try:
            data, parse_error = json.loads(body), None
        except Exception as e:
            data, parse_error = None, e
        if isinstance(data, dict) and isinstance(data.get("model"), str):
            self._seen_model = data["model"][:64]  # a model name, for the Connect page's recent-clients ring
        policy = _policy_step(trace, data, path, self.headers.items())
        redact_pii, on_secrets = _safety_overrides(policy)
        with _cc_lock:
            total_calls += 1

        # Inputs for the online CBE evaluation. Always defined (empty) so the
        # response paths below can use them even if parsing fails or this
        # isn't a /v1/messages call. Captured BEFORE compression, since the
        # messages list is compressed in place.
        cbe_context, cbe_task = "", ""
        cbe_tool_calls_json, cbe_allowed_tools = "[]", []
        request_vault = None  # set below once this request's conversation id is known
        moderation_block = None  # a content moderation block decision (the request is not forwarded)
        guard_unavailable = False  # the request's text slots could not be scanned in block mode (refused 503)
        moderated_body = None  # the body after moderation redactions, when moderation acted (the fail-closed fallback's input)
        conv = ""  # set below once known; end_request() fires after the real response completes
        run_ctx = None  # this request's runs.RunContext, set once messages are parsed
        has_tools = False  # request carries a non-empty "tools" list
        prompts = None  # extracted prompt parts; stays None when scoring is off or parsing fails
        usage_meta = {"model": "", "span_id": None, "request_bytes_original": len(body),
                      "request_bytes_sent": len(body), "request_id": trace.request_id,
                      "run_id": None, "turn_seq": None}
        if self._up() is not LEGACY_UPSTREAM:  # plan 2026-11-08 S6: the routed upstream, for the usage row
            usage_meta["upstream_id"], usage_meta["upstream_wire"] = self._up().id, self._up().wire
            if getattr(self._up(), "account_backend", False):  # S8: plan usage, never an API list price
                usage_meta["upstream_unpriced"] = True
        transformed = False  # the request body was rewritten from `data` (compression succeeded)
        orig_body = None  # the bytes that entered compression (cache guard: the prefix the provider may hold warm)
        revert_safe = False  # compression changed nothing a privacy control needs (the original may be sent instead)
        if isinstance(data, dict) and "/v1/messages" not in path and data.get("model"):
            usage_meta["model"] = str(data.get("model"))[:128]  # OpenAI paths: price the row by its model
        usage_meta["user_agent"] = self.headers.get("User-Agent", "")  # classified at record time, never stored raw
        _res = getattr(trace, "client_resolution", None)
        if isinstance(_res, dict):  # in-memory only (no column yet): the profile beside the legacy client
            usage_meta["client_profile"] = _res.get("client")
            usage_meta["client_profile_matched_by"] = _res.get("matched_by")
        usage_meta["family"] = _usage_family(path)  # C3 R4 RA32: the usage is mapped and charged by its family
        if usage_meta["family"] == "openai_responses":
            usage_meta["route"] = _responses_route("POST", path)  # RA34: only `create` is recorded and charged
        if (trace_writer is not None and parse_error is None
                and (_is_messages_call(path) or _is_responses_create(path))):
            # Auto workflow capture: a reference to the bytes the client sent (before any rewrite); the writer thread
            # does the rest. Off unless the client profile opted in.
            _workflow_capture.note(trace, usage_meta["family"], body)
        if ATTACHMENTS is not None and parse_error is None and isinstance(data, dict):
            try:  # fails open inside; a binding panic (a BaseException) must not fail the request either
                ATTACHMENTS.request(trace, path, body, str(data.get("model") or ""), self.headers.items())
            except BaseException as e:
                if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
                    raise
                logger.warning("attachments not observed (non-fatal): %s", type(e).__name__)

        run_conv = ""  # OpenAI chat and Responses: the run's conversation key (the guard's conversation; CT17)
        if "/v1/messages" in path or _is_openai_run_call(path):
            # Run identity is read-only and has its own lock (runs.RunIdentity): resolve it before taking
            # _cc_lock so its text hashing doesn't serialize every request.
            if parse_error is None and isinstance(data, dict):
                # With an identity, the run is checked against its owner first, linked but not counted
                # (count=False, as count_tokens): a refused request never counts in another workspace's run.
                try:  # once per request: it serialises the body (a failure is _resolve_run's error step)
                    run_key = (_run_key(data, path, self.headers.items(), ident["workspace"] if ident else None)
                               if _is_openai_run_call(path) else None)
                except Exception:
                    run_key = None
                if ident is not None and not self._run_in_workspace(trace, data, ident, path, run_key):
                    return
                run_ctx = _resolve_run(trace, self.headers.items(), data, data.get("messages", []), path,
                                       workspace=ident["workspace"] if ident else None, ident=ident, run_key=run_key, scope=self._state_scope())
                if run_ctx is not None:
                    _set_current_run(run_ctx.run_id, run_ctx.turn_seq)  # before span starts and packets
                    # A request refused before compression (tool filter, budget) belongs to its run too, as a
                    # guard or moderation refusal does; compression links it again with the conversation.
                    trace.link(run=run_ctx)
                    if _is_openai_run_call(path):  # no compression lock below: the usage row and the guard read these
                        run_conv = (run_key or _run_key(data, path, self.headers.items(),
                                                        ident["workspace"] if ident else None))[0]
                        usage_meta.update(run_id=run_ctx.run_id, turn_seq=run_ctx.turn_seq,
                                          workspace=(ident.get("workspace") or "") if ident else "")
            else:
                trace.sub("run_tracker", "skipped", 0, "request body not parsed")
        # Registry prompt (Task 9): only when the request opts in with X-AQ-Prompt. Before the tool filter, budget,
        # compression and guard, so the resolved text is ordinary system text for every later step (it counts toward
        # the size, budget and limits, and is never a tool output). A refusal is answered here and nothing is sent.
        route_prompt = getattr(getattr(self, "_cc_up", None), "prompt", None)  # an upstream row's `prompt` (Task 9b)
        if route_prompt or _prompt_gateway.requested(self.headers.items()):
            applied = self._apply_prompt(trace, data, parse_error, path, ident, body, route_prompt)
            if applied is None:
                return
            body = applied
            usage_meta["request_bytes_sent"] = len(body)
        # Tool filter (slice 2 spec 6.1): shared mode with an identity only, right after the run check and before
        # anything else reads or rewrites the tool fields. A changed body is re-serialised here, so every later path
        # (compression failure included) forwards the filtered bytes.
        tool_gate = None
        if parse_error is None and _client_tools_denied(trace, data, path):  # Task 4b: tools.mode deny_all
            self._refuse_tool(trace, _path_family(path), 403, "client_tools_denied", ident, time.perf_counter())
            return
        if ident is not None and TOOL_ACCESS is not None:
            filtered = self._tool_filter(trace, data, body, parse_error, ident, path)
            if filtered is None:
                return
            data, body, tool_gate = filtered
            usage_meta["request_bytes_sent"] = len(body)
        # Budget check (slice 4 spec 6.1): right after the tool filter, before compression and the guard, so a
        # refused request costs no work. Shared mode with an identity and a counted run only.
        if ident is not None and BUDGETS is not None:
            if not self._budget_step(trace, run_ctx, ident, path, usage_meta):
                return
        if "/v1/messages" in path:
            if (TOOL_DECISIONS_ENABLED and trace_writer is not None and parse_error is None
                    and isinstance(data, dict) and _is_messages_call(path)):
                # Before compression, which rewrites tool results in place. Reads only; fail-open. Not without a
                # writer: no request-thread work when there is nowhere to store the rows.
                tool_decisions_step(trace, data, run_ctx, self.headers.items(), decision_tracker, decision_capture)
            # This is the main messages endpoint — compress it
            # The checkpoint's note of the conversation (and, in shared mode, its lazy read of up to 250 ms, CR11)
            # runs before the global lock, so one slow read never holds every other request behind it.
            ckpt_scope = _checkpoint_begin(data if parse_error is None else None, ident, self._state_scope())
            # Across replicas (SO16): the pins another replica compiled, read before the lock (≤ 250 ms).
            ckpt_pre = _checkpoint_read_through(ckpt_scope, ident, data if parse_error is None else None, policy,
                                                redact_pii)
            if ckpt_pre is not None:
                trace.timing_flags["checkpoint_sync"] = ckpt_pre[3]
            serialise = None  # set under the lock on success: what the body is serialised from after it
            t_lock = time.perf_counter()
            with _cc_lock:
                # Time spent waiting for other requests' compression (part of cc_pre_ms).
                t_locked = time.perf_counter()
                trace.timing_flags["lock_wait_ms"] = round((t_locked - t_lock) * 1000, 1)
                pieces = None  # which pieces are new to the conversation (recorded) vs resent
                try:
                    # The Messages API is stateless: Claude Code resends the whole
                    # conversation on every call. Dedup must only catch repeats
                    # *within this one request* — if it persisted across requests,
                    # history the model needs this turn would get replaced with a
                    # stub the moment it's resent, silently starving its context.
                    if cc._dedup_store:
                        cc._dedup_store.reset()

                    if parse_error is not None:
                        raise parse_error
                    original_size = len(body)
                    orig_body = body

                    # conv is needed before system-prompt compression now (the vault
                    # is scoped per-conversation), so tracker.begin() runs first —
                    # it only derives conv/run_id from messages and is safe to call
                    # before system is touched (see RunTracker.begin).
                    messages = data.get("messages", [])
                    # Set before tracker.begin() so a new run span records the
                    # model this request actually uses, not a hardcoded default.
                    cc.set_llm_model(data.get("model", ""))
                    run_id, conv = tracker.begin(messages, workspace=(ident.get("workspace") or "") if ident else "")
                    self._cc_run_conv = conv  # ended by _do_post_admitted, on every exit
                    # The compression level follows this request's own size against its model's window, the
                    # same for every item, never the tokens of earlier requests (see ContextInterceptor).
                    # The checkpoint scope's workspace is the resolved identity's, never a header; no identity
                    # (local mode, or shared mode without one: CR6) is "" (shared mode then has no checkpoint).
                    _lim = _client_limits(trace)  # Task 4b: narrow-only level cap and content storage
                    cc.begin_request(original_size // 4, conversation=_scoped_conv(self._state_scope(), conv) or "",
                                     workspace=(ident.get("workspace") or "") if ident else "",
                                     checkpoint_scope=ckpt_scope, context_budgets=_context_budgets_of(ident),
                                     level_cap=_lim["level_cap"], store_content=_lim["store_content"])
                    # After the checkpoint noted the conversation (and, in shared mode, loaded it: before the lock):
                    # keyed by workspace and conversation (the identity's workspace, never a header).
                    pieces = seen_history.begin(conv, _history_pieces(data),
                                                workspace=(ident.get("workspace") or "") if ident else "")
                    # A conversation the checkpoint restored after a restart: the guard predicts it warm (CR17).
                    usage_meta["workspace"] = (ident.get("workspace") or "") if ident else ""
                    _guard_restore(conv, usage_meta["workspace"])
                    ckpt_before = pipeline_steps.checkpoint_counters()
                    ckpt_cold = _checkpoint_cold(conv, ident)
                    usage_meta.update(model=data.get("model", ""), span_id=run_id,
                                      run_id=run_ctx.run_id if run_ctx else None,
                                      turn_seq=run_ctx.turn_seq if run_ctx else None)
                    trace.link(conversation_id=_trace_conversation(conv, ident), span_id=run_id,
                               model=data.get("model", ""), run=run_ctx)
                    has_tools = bool(data.get("tools"))
                    scoring_on = PROMPT_CFG.enabled and _is_messages_call(path) and _lim["prompt_scoring"]
                    prompts = _prompt_parts(body, cc.agent_id) if scoring_on else None
                    if prompts and prompt_scoring is not None:
                        stored_conv = _stored_conversation(conv, usage_meta["workspace"])
                        # the agent's own requests of the conversation (tools offered, not a subagent's): a
                        # title/topic side call or a subagent request is not the agent acting on the instruction
                        _r_seq = (_READINESS_ACTIVITY.note(stored_conv)
                                  if has_tools and not (run_ctx and run_ctx.parent_run_id) else None)
                        prompt_scoring.observe(prompts, run_id, stored_conv, cc.agent_id, model=usage_meta["model"],
                                               run_id=usage_meta["run_id"], turn_seq=usage_meta["turn_seq"])
                        _shadow_check(prompts, stored_conv, run_id, has_tools, run=_run_pair(usage_meta),
                                      workspace=usage_meta.get("workspace") or "",
                                      subagent=bool(run_ctx and run_ctx.parent_run_id),
                                      tools=[t.get("name") for t in (data.get("tools") or [])
                                             if isinstance(t, dict) and t.get("name")],
                                      limits=_lim, activity_seq=_r_seq)
                        _local_check(prompts, stored_conv, run_id, data, has_tools, run=_run_pair(usage_meta),
                                     subagent=bool(run_ctx and run_ctx.parent_run_id),
                                     workspace=usage_meta.get("workspace") or "")
                    _trace_safe(trace, "prompt_scoring", _trace_prompt_scoring, trace, prompts, path)
                    if PROMPT_CFG.enabled and _readiness_mode(usage_meta.get("workspace") or "") == "review":
                        # Also for count_tokens, so its count matches the real call's.
                        from context_compiler.prompt_scoring.ask_first import strip_override
                        strip_override(messages)
                    _set_current_span(run_id)
                    if ckpt_pre is not None:  # built before the lock for the read-through: the same vault
                        request_vault, redact_pii = ckpt_pre[0], ckpt_pre[1]
                    else:
                        request_vault = _request_vault(policy)
                        redact_pii = _pii_redaction_without_vault(redact_pii, request_vault, policy)
                    mod_decision = _moderate_request(trace, data, pieces, trace.request_id)
                    if mod_decision is not None and mod_decision.get("block"):
                        raise ModerationBlocked(mod_decision)
                    if mod_decision is not None:
                        moderated_body = _dump_body(data)  # a compression failure must not drop the redactions
                        _moderation_record(mod_decision, run_ctx.run_id if run_ctx else None,
                                           (run_ctx.parent_run_id or run_ctx.run_id) if run_ctx else None,
                                           trace.request_id)

                    # Compress system prompt
                    system = data.get("system", "")
                    _ctx_turn_refs(trace, data)
                    cbe_context = _build_cbe_context(system, data.get("messages", []))
                    cbe_task, usage_meta["task_kind"] = _turn_task(
                        data.get("messages", []), bool(run_ctx and run_ctx.parent_run_id))
                    cbe_tool_calls_json, cbe_allowed_tools = _extract_tool_calls_and_allowed(data)
                    # Tokenize first (once per text: the vault's tokens are deterministic), then prefetch the
                    # tokenized strings; the loop below passes the same strings to intercept_value.
                    tokenize = ckpt_pre[2] if ckpt_pre is not None else _memo_tokenizer(request_vault)
                    t_pre = time.perf_counter()
                    n_pre = cc.prefetch(_prefetch_items(system, messages, cbe_task, pieces, transform=tokenize),
                                        redact_pii=redact_pii)
                    trace.prefetch = (n_pre, (time.perf_counter() - t_pre) * 1000)
                    if system and isinstance(system, str):
                        tokenized_sys = tokenize(system)
                        compressed_sys = str(cc.intercept_value(
                            tokenized_sys, source="system", name="system_prompt", steps=trace.sink,
                            record=pieces.is_new("system"), redact_pii=redact_pii, on_secrets=on_secrets))
                        pieces.mark("system")
                        _log_transform("system", "system", "system_prompt", system, compressed_sys)
                        _ctx_unit(trace, "system", "system", "system_prompt", None, tokenized_sys, compressed_sys)
                        data["system"] = compressed_sys

                    # Compress messages
                    for i, msg in enumerate(messages):
                        role = msg.get("role", "")
                        content = msg.get("content", "")

                        if isinstance(content, str) and content:
                            if role == "user":
                                src, name = "llm_call", "user_message"
                            elif role == "assistant":
                                src, name = "llm_call", "assistant_response"
                            elif role == "system":
                                # Mid-conversation system messages are instructions, not tool output.
                                src, name = "system", "system"
                            else:
                                src, name = "tool", role
                            tokenized = tokenize(content)
                            compressed = str(cc.intercept_value(
                                tokenized, source=src, name=name, steps=trace.sink,
                                record=pieces.is_new(f"m{i}"), redact_pii=redact_pii, on_secrets=on_secrets))
                            pieces.mark(f"m{i}")
                            _log_transform("message", src, name, content, compressed)
                            _ctx_unit(trace, f"m{i}", src, name, None, tokenized, compressed)
                            msg["content"] = compressed

                        elif isinstance(content, list):
                            for j, block in enumerate(content):
                                if isinstance(block, dict):
                                    if block.get("type") == "text" and block.get("text"):
                                        tokenized = tokenize(block["text"])
                                        bsrc = "system" if role == "system" else "llm_call"
                                        compressed = str(cc.intercept_value(
                                            tokenized, source=bsrc, name=role, steps=trace.sink,
                                            record=pieces.is_new(f"m{i}.{j}"),
                                            redact_pii=redact_pii, on_secrets=on_secrets))
                                        pieces.mark(f"m{i}.{j}")
                                        _log_transform("block_text", "llm_call", role, block["text"], compressed)
                                        _ctx_unit(trace, f"m{i}.{j}", bsrc, role, None, tokenized, compressed)
                                        block["text"] = compressed
                                    elif block.get("type") == "tool_result":
                                        tc = block.get("content", "")
                                        tid = block.get("tool_use_id", "")
                                        _set_current_span(tracker.result_span(tid) or run_id)
                                        if isinstance(tc, str) and tc:
                                            tokenized_tc = tokenize(tc)
                                            tsrc, tname = tracker.tool_source(tid), tracker.tool_name(tid)
                                            compressed = str(cc.intercept_value(
                                                tokenized_tc, source=tsrc, name=tname,
                                                call_latency_ms=tracker.tool_duration_ms(tid),
                                                task=cbe_task, steps=trace.sink,
                                                record=pieces.is_new(f"m{i}.{j}"),
                                                redact_pii=redact_pii, on_secrets=on_secrets,
                                            ))
                                            pieces.mark(f"m{i}.{j}")
                                            _log_transform("tool_result", tracker.tool_source(tid), tracker.tool_name(tid), tc, compressed)
                                            _ctx_unit(trace, f"m{i}.{j}", tsrc, tname, tid, tokenized_tc, compressed)
                                            block["content"] = compressed
                                        tracker.finish_result(tid, is_error=bool(block.get("is_error")))
                                        _set_current_span(run_id)
                    _vault_tokenize_rest(request_vault, data)
                    _scan_only(trace, data, on_secrets, redact_pii, tokenize, request_vault)
                    if request_vault is not None:
                        trace.step("pii_vault", "applied" if request_vault.minted() else "passed",
                                   f"{request_vault.minted()} PII value(s) tokenized "
                                   f"({', '.join(vault_types_for((policy or {}).get('client')))})",
                                   detail={"minted": request_vault.minted()})
                    elif VAULT_ENABLED:
                        trace.step("pii_vault", "error", "vault unavailable for this request; PII follows the "
                                   "provider policy (Claude Code: sent in clear)")
                    elif redact_pii is False:
                        trace.step("pii_vault", "skipped", f"vault {VAULT_SOURCE}; PII not masked (policy: pii_redaction off)")
                    else:
                        trace.step("pii_vault", "skipped", f"vault {VAULT_SOURCE}; Rust PII redaction per item")
                    revert_safe = _revert_safe(redact_pii, request_vault, mod_decision)
                    _set_current_span(None)
                    _trace_safe(trace, "checkpoint", pipeline_steps.checkpoint_step, trace, CHECKPOINT, ckpt_cold,
                                ckpt_before, pipeline_steps.checkpoint_counters())
                    # The run's end is intentionally NOT refreshed here — it is,
                    # once, after the real response completes (the single
                    # cleanup point in _do_post_admitted). Doing it this early marked the run "done" the
                    # moment the REQUEST was compressed, before the actual
                    # LLM call (the real work, often tens of seconds) had
                    # even been sent — the dashboard showed "Done" for a
                    # run that was still actively streaming.

                    # Compact and UTF-8, like the client sends. Default json.dumps
                    # adds a space after every separator and escapes non-ASCII,
                    # making the request ~1% bigger than it arrived.
                    # Serialising the rewritten tree and the compression scope read only this request's own `data`,
                    # `orig_body` and trace, so they run after the lock is released (benchmark 2026-12-14: a third
                    # of the time the lock was held on a 150 KB body). A failure there takes the same fail-closed
                    # path as one in here (`serialise_failed` below).
                    serialise = (orig_body, original_size, t_locked)

                except ModerationBlocked as mb:
                    moderation_block = mb.decision
                except SecretGuardUnavailable:
                    guard_unavailable = True
                    METRICS.fail_closed.inc(component="secret_guard")
                except BaseException as e:  # a pyo3 PanicException is a BaseException
                    if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
                        raise
                    METRICS.fail_open.inc(component="compression")
                    trace.error("compiler", e, "request transform failed; forwarded uncompressed")
                    logger.warning(f"Could not compress: {e}")
                    try:  # fail closed (fix round 1, I-1): the original bytes, every slot guarded, never unscanned
                        # vault on: tokenization was skipped, so PII is redacted one way (never sent in clear)
                        body = _guard_original(trace, moderated_body if moderated_body is not None else body, on_secrets,
                                               _fallback_redact_pii(redact_pii))
                        usage_meta["request_bytes_sent"] = len(body)
                    except SecretGuardUnavailable:
                        guard_unavailable = True
                finally:
                    cc.end_request()
                    if pieces is not None:
                        pieces.commit()
                        _trace_safe(trace, "usage_record", _history_counts, trace, pieces)
                held_s = time.perf_counter() - t_locked
            if serialise is not None:
                orig_body, original_size, t_locked = serialise
                try:
                    body = _body_or_original(orig_body, data)
                    record_compression_scope(trace, orig_body, body)
                except BaseException as e:  # as a failure under the lock: forwarded only through the guard
                    if not _recoverable(e):
                        raise
                    METRICS.fail_open.inc(component="compression")
                    trace.error("compiler", e, "request transform failed; forwarded uncompressed")
                    logger.warning(f"Could not compress: {e}")
                    with _cc_lock:  # the guard reads the shared interceptor, as in the handler under the lock
                        try:
                            body = _guard_original(trace, moderated_body if moderated_body is not None else orig_body,
                                                   on_secrets, _fallback_redact_pii(redact_pii))
                            usage_meta["request_bytes_sent"] = len(body)
                        except SecretGuardUnavailable:
                            guard_unavailable = True
                else:
                    compressed_size = len(body)
                    usage_meta["request_bytes_sent"] = compressed_size
                    transformed = True
                    with _totals_lock:
                        total_input_original += original_size
                        total_input_compressed += compressed_size
                        saved_total = total_input_original - total_input_compressed
                    savings = original_size - compressed_size
                    pct = round(savings / max(original_size, 1) * 100)
                    # total_calls is incremented under _cc_lock; read here for the log line only (a racy read is harmless)
                    logger.info(f"Call {total_calls}: {original_size:,} -> {compressed_size:,} bytes ({pct}% saved) | Total saved: {saved_total:,} bytes")
                    METRICS.note_compression(held_s, t_locked - t_lock, original_size, compressed_size)
            # Across replicas (SO16): this request's new pins and record-once rows are written while the upstream call
            # runs; send_response waits for the write (≤ 250 ms) before the status line.
            if ckpt_scope:
                self._ckpt_wt = CHECKPOINT.write_through(ckpt_scope)

        if parse_error is None and isinstance(data, dict) and _CHAT_COMPLETIONS.search(path.split("?", 1)[0].rstrip("/")):
            # C3 R3 CT15 / CT16: request moderation, then the request vault, then the secret guard (as embedded)
            request_vault = _request_vault(policy)
            redact_pii = _pii_redaction_without_vault(redact_pii, request_vault, policy)
            dirty = False
            mod_decision = _moderate_request(trace, data, None, trace.request_id, family="openai_chat")
            if mod_decision is not None and mod_decision.get("block"):
                moderation_block = mod_decision
            else:
                if mod_decision is not None:
                    _moderation_record(mod_decision, run_ctx.run_id if run_ctx else None,
                                       (run_ctx.parent_run_id or run_ctx.run_id) if run_ctx else None,
                                       trace.request_id)
                    dirty = bool(mod_decision.get("redact") or mod_decision.get("notice"))
                if request_vault is not None:
                    try:
                        dirty = _vault_tokenize_slots(request_vault, data, _memo_tokenizer(request_vault)) or dirty
                    except BaseException as e:  # a pyo3 PanicException is a BaseException
                        if not _recoverable(e):
                            raise
                        # the slots could not be walked, so nothing was tokenized: PII is redacted one way instead
                        logger.warning("Vault tokenize skipped (%s): PII redacted instead", type(e).__name__)
                        request_vault, redact_pii = None, _fallback_redact_pii(redact_pii)
                _pii_vault_step(trace, request_vault, redact_pii, policy)
                try:  # C3 R3 CT5 / CT6 / CT20: every text slot gets the secret guard; compression slots compress
                    body, oai_scope = _compress_openai_chat(trace, data, body, on_secrets, redact_pii, dirty, ident,
                                                            run_conv or _chat_conversation(data, path))
                    usage_meta["request_bytes_sent"] = len(body)
                    if oai_scope:  # across replicas (SO16): the new pins are written while the upstream call runs
                        self._ckpt_wt = CHECKPOINT.write_through(oai_scope)
                except SecretGuardUnavailable:
                    guard_unavailable = True
            if (data.get("stream") and not guard_unavailable and moderation_block is None
                    and _stream_guard_refused(trace, on_secrets)):
                trace.mark("done")  # CT13: the stream could not be held, so it is never forwarded
                self._send_refusal(_path_family(path), 503, "stream_guard_unavailable", retry_after="5")
                return
        elif (_CHAT_COMPLETIONS.search(path.split("?", 1)[0].rstrip("/"))
              and (parse_error is not None or not isinstance(data, dict))):
            # Fail closed (final review I-1): a chat body that is not a JSON object (trailing comma, invalid UTF-8,
            # an array or scalar) is scanned as the Anthropic path scans it, never forwarded unscanned.
            try:
                body = _guard_original(trace, body, on_secrets, _fallback_redact_pii(redact_pii))
                usage_meta["request_bytes_sent"] = len(body)
            except SecretGuardUnavailable:
                guard_unavailable = True
        if _RESPONSES_PATH.search(_normal_path(path)) and not guard_unavailable and moderation_block is None:
            # C3 R4 RA1 / RA7 / RM2: the Responses routes (POST create, input_tokens; every other subpath refused)
            missing = _responses_missing()
            if missing:
                trace.step("secret_guard", "error", "responses routes cannot be read (stale core); refused 503",
                           detail={"missing": missing})
                guard_unavailable = True
            elif (post_route := _responses_route("POST", path)) not in ("create", "compact", "count", "cancel", "conversation_items") or (
                    post_route == "conversation_items" and not _conversation_route_ok("POST", path)):  # do_POST: POST
                trace.step("provider_policy", "blocked", "responses path not governed; refused 400",
                           detail={"reason": "responses_path_unsupported", "status": 400})
                trace.mark("done")
                self._send_refusal("openai", 400, "responses_path_unsupported",
                                   message="AgentQila: this /v1/responses path is not supported")
                return
            elif body and _core.shape_has_duplicate_keys(body):
                # a repeated JSON key (any depth): a first-wins provider would read a value other than the one scanned
                trace.step("secret_guard", "blocked", "request body repeats a JSON key; refused 400",
                           detail={"reason": "invalid_body", "status": 400})
                trace.mark("done")
                self._send_refusal("openai", 400, "invalid_body")
                return
            elif _responses_route("POST", path) == "cancel":
                # RA16: a cancel carries no body; its reply is guarded below. A body is never forwarded unscanned.
                if body.strip() not in (b"", b"{}"):
                    trace.step("secret_guard", "blocked", "cancel carries a body; refused 400",
                               detail={"reason": "invalid_body", "status": 400})
                    trace.mark("done")
                    self._send_refusal("openai", 400, "invalid_body")
                    return
            else:
                conv_kind = _conversation_kind(path) if post_route == "conversation_items" else None
                conv_view = conv_vbody = None
                if conv_kind is not None:
                    # Task 12: a Conversations write is its `items` walked as the `input` of a Responses request; a
                    # read, a delete and an update with no body carry nothing to scan
                    blank = not body.strip()
                    if not blank and (parse_error is not None or not isinstance(data, dict)):
                        trace.step("secret_guard", "blocked", "conversation body is not a JSON object; refused 400",
                                   detail={"reason": "invalid_body", "status": 400})
                        trace.mark("done")
                        self._send_refusal("openai", 400, "invalid_body")
                        return
                    write = conv_kind == "collection" or bool(data)
                    if conv_kind == "item" and write:
                        trace.step("secret_guard", "blocked", "conversation item call carries a body; refused 400",
                                   detail={"reason": "invalid_body", "status": 400})
                        trace.mark("done")
                        self._send_refusal("openai", 400, "invalid_body")
                        return
                    items = data.get("items") if isinstance(data, dict) else None
                    if write and items is not None and not isinstance(items, list):
                        trace.step("secret_guard", "blocked", "conversation items is not a list; refused 400",
                                   detail={"reason": "invalid_body", "status": 400})
                        trace.mark("done")
                        self._send_refusal("openai", 400, "invalid_body")
                        return
                    if write:
                        # C3 R4 Task 13 (fail closed): every string position is a slot (items, metadata values)
                        # or refused (a field this write does not take), in the core as embedded does
                        try:
                            cv = json.loads(_core.responses_conversation_view(
                                conv_kind, json.dumps(data or {}, allow_nan=False)))
                        except ValueError:  # NaN / Infinity, a lone surrogate (Task 13): what serde rejects
                            cv = {"refuse": {"code": "invalid_body", "kind": None}}
                        if cv["refuse"] is not None:
                            code, kind = cv["refuse"]["code"], cv["refuse"]["kind"]
                            trace.step("secret_guard", "blocked", f"conversation field {kind or 'other'} refused",
                                       detail={"reason": code, "status": 400, "type": kind})
                            trace.mark("done")
                            self._send_refusal("openai", 400, code, message=(
                                f'AgentQila: unsupported Conversations field "{kind}"' if kind else None))
                            return
                        conv_view = cv["view"] or {"input": []}
                        conv_vbody = _dump_body(conv_view)
                if conv_kind is None or conv_view is not None:
                    if parse_error is not None or not isinstance(data, dict):
                        trace.step("secret_guard", "blocked", "responses body is not a JSON object; refused 400",
                                   detail={"reason": "invalid_body", "status": 400})
                        trace.mark("done")
                        self._send_refusal("openai", 400, "invalid_body")
                        return
                    request_vault = _request_vault(policy)
                    redact_pii = _pii_redaction_without_vault(redact_pii, request_vault, policy)
                    responses_vault = {"vault": request_vault}

                    def _before(rdata, _rp=redact_pii):
                        """RA8 moderation, then RA9 the vault (as the chat branch); the vault on but unbuildable, or its
                        slots unwalkable, keeps the one-way PII redaction."""
                        dirty, rp = False, _rp
                        md = _moderate_request(trace, rdata, None, trace.request_id, family="openai_responses")
                        if md is not None and md.get("block"):
                            return "blocked", md
                        if md is not None:
                            _moderation_record(md, run_ctx.run_id if run_ctx else None,
                                               (run_ctx.parent_run_id or run_ctx.run_id) if run_ctx else None,
                                               trace.request_id)
                            dirty = bool(md.get("redact") or md.get("notice"))
                        rv = responses_vault["vault"]
                        if rv is not None:
                            try:
                                dirty = _vault_tokenize_slots(rv, rdata, _memo_tokenizer(rv), "openai_responses") or dirty
                            except BaseException as e:  # a pyo3 PanicException is a BaseException
                                if not _recoverable(e):
                                    raise
                                logger.warning("Vault tokenize skipped (%s): PII redacted instead", type(e).__name__)
                                responses_vault["vault"], rp = None, _fallback_redact_pii(rp)
                        _pii_vault_step(trace, responses_vault["vault"], rp, policy)
                        return dirty, rp

                    try:  # the reply item diagnostic (one token-only log line; see _RespDiag)
                        if conv_view is None and post_route in ("create", "compact"):
                            trace.resp_diag = _RespDiag(trace.request_id, post_route,
                                                        (self.headers.get("User-Agent") or "").split(" ", 1)[0],
                                                        isinstance(data, dict) and data.get("stream") is True, data)
                    except Exception:
                        pass
                    try:
                        if conv_view is not None:
                            # RA12: creating or adding to a conversation is history the provider holds (the policy
                            # reads a request that names one); the items are guarded, never compressed
                            verdict = _responses_request(trace, conv_view, conv_vbody, on_secrets, redact_pii, _before,
                                                         lambda rd: _responses_policy_check(
                                                             trace, {"conversation": "c"}, ident, True))
                        else:
                            verdict = _responses_request(trace, data, body, on_secrets, redact_pii, _before,
                                                         lambda rd: _responses_policy_check(
                                                             trace, rd, ident, post_route in ("count", "compact")),
                                                         None if post_route in ("count", "compact") or any(
                                                             isinstance(item, dict) and item.get("type") == "compaction_trigger"
                                                             for item in (data.get("input") if isinstance(data.get("input"), list) else [])) else
                                                         (lambda rd, b, dirty, rp: _compress_openai_chat(
                                                             trace, rd, b, on_secrets, rp, dirty, ident,
                                                             run_conv or _chat_conversation(rd, path),
                                                             family="openai_responses")))
                    except SecretGuardUnavailable:
                        guard_unavailable = True
                        verdict = None
                    request_vault = responses_vault["vault"]
                    if verdict is not None and verdict[0] == "blocked":
                        moderation_block, verdict = verdict[1], None
                    if verdict is not None and verdict[0] == "policy":
                        if verdict[1] == "unavailable":  # the policy could not be read: never forwarded unchecked
                            trace.step("provider_policy", "error", "responses policy unavailable; refused 503",
                                       detail={"reason": "responses_policy_unavailable", "status": 503})
                            trace.mark("done")
                            self._send_refusal("openai", 503, "responses_policy_unavailable", retry_after="5")
                        else:
                            trace.mark("done")
                            self._send_refusal("openai", 400, verdict[2], message=verdict[3])
                        return
                    if verdict is not None and verdict[0] == "refused":
                        _, code, kind = verdict
                        trace.step("secret_guard", "blocked", f"responses input type {kind or 'other'} refused",
                                   detail={"reason": code, "status": 400, "type": kind})
                        trace.mark("done")
                        self._send_refusal("openai", 400, code, message=(
                            f'AgentQila: unsupported Responses input type "{kind}"' if kind else None))
                        return
                    if verdict is not None and conv_view is not None:
                        if verdict[1] != conv_vbody:  # a slot changed: back into the request's `items` / `metadata`
                            walked = json.loads(verdict[1])
                            if isinstance(data.get("items"), list):
                                data["items"] = walked["input"]
                            if isinstance(data.get("metadata"), dict) and "metadata" in walked:
                                data["metadata"] = walked["metadata"]
                            body = _dump_body(data)
                        usage_meta["request_bytes_sent"] = len(body)
                    elif verdict is not None:
                        if _diag_of(trace) is not None and verdict[1] != body:
                            trace.resp_diag.request_changed(body, verdict[1])
                        body = verdict[1]
                        usage_meta["request_bytes_sent"] = len(body)
                        if verdict[2]:  # across replicas (SO16): the new pins are written while the upstream call runs
                            self._ckpt_wt = CHECKPOINT.write_through(verdict[2])
        if guard_unavailable:
            trace.step("secret_guard", "error", "text slots could not be scanned; refused 503",
                       detail={"reason": "secret_guard_unavailable", "status": 503})
            trace.mark("done")
            self._send_refusal(_path_family(path), 503, "secret_guard_unavailable", retry_after="5")
            return

        if (usage_meta.get("family") == "openai_responses" and isinstance(data, dict) and data.get("stream")
                and moderation_block is None and _stream_guard_refused(trace, on_secrets, responses=True)):
            trace.mark("done")  # RA27: a stale core cannot hold a Responses stream, so it is never forwarded
            self._send_refusal("openai", 503, "stream_guard_unavailable", retry_after="5")
            return

        if moderation_block is not None:
            _moderation_record(moderation_block, run_ctx.run_id if run_ctx else None,
                               (run_ctx.parent_run_id or run_ctx.run_id) if run_ctx else None, trace.request_id)
            self._send_guard_block(trace, conv, moderation_block.get("block_message") or "blocked", "moderation",
                                   _path_family(path))
            return

        t_ask = time.perf_counter()
        try:
            ws_conv = usage_meta.get("workspace") or ""
            verdict = (_ask_first_decision(prompts, _conversation_memory_key(conv, ws_conv), usage_meta.get("span_id"),
                                           has_tools, run=_run_pair(usage_meta),
                                           stored=_stored_conversation(conv, ws_conv),
                                           subagent=bool(run_ctx and run_ctx.parent_run_id), workspace=ws_conv)
                       if prompts else None)
        except Exception as e:  # fail open: any ask-first error forwards the request normally
            logger.warning(f"ask-first check failed, forwarding normally: {e}")
            trace.error("ask_first", e, "ask-first failed; forwarded normally")
            verdict = None
        else:
            _trace_safe(trace, "ask_first", _trace_ask_first, trace, prompts, has_tools, verdict,
                        (time.perf_counter() - t_ask) * 1000)
        if verdict is not None and verdict.action == "asked":
            from context_compiler.prompt_scoring.ask_first import json_reply, reply_text, sse_reply
            text = reply_text(verdict.questions)
            model = usage_meta.get("model") or "claude"
            wants_stream = b'"stream":true' in body.replace(b" ", b"")
            payload = sse_reply(model, text) if wants_stream else json.dumps(json_reply(model, text)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream" if wants_stream else "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            trace.mark("done")
            logger.info("Ask-first: asked %d clarifying question(s) instead of calling the API", len(verdict.questions))
            return

        # Runaway guard: warnings only change the trace and the dashboard; a block answers here with a 400 (a workspace
        # quota with a 429 and Retry-After, C3 R3 SO9).
        if run_ctx is not None:  # before the check: a slot the engine takes is released even if the check fails after
            self._guard_slot = (run_ctx.run_id, run_ctx.parent_run_id or run_ctx.run_id, trace.request_id)
        streaming = parse_error is None and _wants_stream(data)
        workspace = (ident or {}).get("workspace") if SCALE_WINDOWS is not None else None
        quota_in, quota_err, quota_alone = None, False, None
        # C3 R3 SO9 (ruling): every counted request with a workspace is checked against its quotas, whether or not the
        # guard checks it (CC_PROXY_GUARD, a linked run): the guard's check carries the quota when it runs, else the
        # quota rule runs alone.
        guarded = (GUARD_ENABLED and run_ctx is not None and run_ctx.counted and parse_error is None
                   and isinstance(data, dict))
        if workspace and _budget_counted(path):
            try:
                quota_in = _quota_input(workspace, streaming)
                if quota_in is not None and not guarded:
                    quota_alone = guard.quota_only(quota_in)
            except Exception as e:  # never expected: the org's cost_rules_fail answers
                logger.warning("workspace quota not checked: %s", type(e).__name__)
                quota_err = True
        if STALE["mode"] != "off" and parse_error is None:
            body, stale_blocked = _stale_truncate(trace, data, body, run_ctx,
                                                  _scoped_conv(self._state_scope(), conv or run_conv), usage_meta, path,
                                                  transformed)
            if stale_blocked:
                trace.mark("done")
                self._send_refusal(_path_family(path), 422, pipeline_steps.STALE_BLOCK_CODE,
                                   message=pipeline_steps.STALE_BLOCK_MESSAGE)
                return
        decision = _guard_step(trace, run_ctx, conv or run_conv, data if parse_error is None else None, usage_meta,
                               transformed, quota=quota_in if guarded else None,
                               family=_guard_family(path))
        if quota_alone is not None and quota_alone.get("state") in ("over", "shadow"):
            q = quota_alone
            _trace_safe(trace, "runaway_guard", lambda: trace.step(
                "runaway_guard", "blocked" if q["state"] == "over" else "passed",
                f"workspace quota ({q.get('quota')}): {q.get('count')} of {q.get('limit')}",
                detail={"workspace": workspace, "quota": q.get("quota"), "count": q.get("count"),
                        "limit": q.get("limit"), "state": q["state"]}))
            if q["state"] == "over":
                self._send_quota_refusal(trace, conv, path, q, q.get("message"))
                return
        if quota_err or usage_meta.pop("quota_error", False) or (quota_alone or {}).get("state") == "error" or (
                decision is not None and (decision.quota or {}).get("state") == "error"):
            closed = _quota_fail_closed()
            _trace_safe(trace, "runaway_guard", lambda: trace.step(
                "runaway_guard", "error", "workspace quota not decided (engine error); "
                + ("refused: cost_rules_fail is closed" if closed else "forwarded: cost_rules_fail is open"),
                detail={"workspace": workspace, "cost_rules_fail": "closed" if closed else "open"}))
            if closed:
                trace.mark("done")
                self._send_refusal(_path_family(path), 503, "workspace_quota_unavailable", retry_after="5")
                return
        if decision is not None and decision.block is not None:
            _decision_record(decision, run_ctx, trace.request_id)
            if decision.block.kind == QUOTA_KIND:
                self._send_quota_refusal(trace, conv, path, decision.quota or {}, decision.block.message)
                return
            self._send_guard_block(trace, conv, decision.block.message, decision.block.kind, _path_family(path))
            return
        if decision is not None:
            # Rule actions: throttles wait here (no lock held), then edits change the bytes sent upstream.
            blocked = _rule_wait(trace, decision, run_ctx, trace.request_id, usage_meta)
            if blocked is not None:
                _drop_edits(decision)
                _decision_record(decision, run_ctx, trace.request_id)
                self._send_guard_block(trace, conv, blocked, "throttle", _path_family(path))
                return
            body = _rule_edits(trace, decision, data, body, usage_meta, transformed, run_ctx)
            _decision_record(decision, run_ctx, trace.request_id)
            _trace_safe(trace, "rule_actions", pipeline_steps.rule_actions_step, trace, decision)
        shadow = _shadow_signal(conv or run_conv, data, usage_meta, path, parse_error)
        if _is_messages_call(path) and parse_error is None:
            rules_edited = decision is not None and any(_applies(e.get("outcome")) for e in decision.edits)
            body, miss = _cache_guard_step(trace, run_ctx, _scoped_conv(self._state_scope(), conv or run_conv), body,
                                           orig_body if transformed else None,
                                           usage_meta, self.headers.items(),
                                           revert_safe and not rules_edited and not moderation_block)
            if miss is not None:  # a block: answered here, nothing reaches the provider
                self._send_cache_miss_block(trace, conv, miss)
                return
        body = _auto_cache(trace, policy, body, path, usage_meta)
        body = _stream_usage(path, body, usage_meta, ident)
        _shadow_submit(shadow, body)
        if SCALE_WINDOWS is not None and _budget_counted(path):  # C3 R3: counted once it is forwarded (shared mode)
            sub_root = (run_ctx.parent_run_id or run_ctx.run_id) if run_ctx is not None and run_ctx.parent_run_id \
                else None
            self._scale_held = _scale_enter(workspace, streaming, sub_root)

        # Debug mode: the final bytes are known and nothing has left yet. Off (DEBUG is None): this adds nothing.
        _debug_sync()
        if DEBUG is not None and parse_error is None and _is_messages_call(path):
            if not self._debug_hold(trace, data, body, ident, run_ctx, conv, usage_meta, decision):
                return

        # Forward to real API
        t_fwd = time.perf_counter()
        trace.mark("send")  # AQ's own work ends here; connect + upstream wait count as upstream time
        conn = None  # set below; a failure before it is still answered (hardening Task 5 reads it)
        try:
            conn = self._open_upstream()
            up = self._up()

            if forward_base is None:
                # All the client's headers except host, length, transfer coding and hop-by-hop; never its
                # Accept-Encoding
                forward_headers = _upstream_headers(self.headers.items(), len(body), up.host)
                if up is LEGACY_UPSTREAM:
                    # Subscription logins send an Authorization bearer token instead of x-api-key;
                    # only add a key when one is configured and the client didn't send one.
                    has_auth = {k.lower() for k in forward_headers} & {"x-api-key", "authorization"}
                    legacy_key = _resolve_provider_key("anthropic", API_KEY, False) if not has_auth else ""
                    if legacy_key:
                        forward_headers["x-api-key"] = legacy_key
                else:
                    self._apply_upstream_auth(forward_headers)  # the routed upstream's own rules and key only
            elif isinstance(forward_base, _gateway_upstream.Forward):
                # The outbound gateway (G4-G7): the core's plan, in order, repeats kept; never AQ's provider keys.
                forward_headers = None
            else:
                # A token request: AQ credentials stripped and the provider key set by the identify step.
                forward_headers = _upstream_headers(forward_base.items(), len(body), up.host)

            if forward_headers is None:
                _send_upstream(conn, "POST", path, body, _gateway_pairs(forward_base, len(body)))
            else:
                conn.request("POST", up.target(path), body=body, headers=forward_headers)
            response = conn.getresponse()
            trace.mark("headers")
        except Exception as e:
            logger.error(f"Proxy error: {e}")
            trace.error("forward", e, "upstream unreachable; 502 returned")
            if not self._send_upstream_timeout(e, conn):
                self._send_error(_upstream_deadline.public_kind(e, getattr(conn, "_cc_deadline", None)), e)
            trace.mark("done")
            return

        try:
            if tool_gate is not None and _encoded(response.getheader("Content-Encoding")):
                # The proxy asked for identity; an encoded reply cannot be gated, so it is never forwarded.
                _tool_withhold_step(trace, tool_gate, [], False, errors=1)
                self._send_tool_gate_error(path)
                trace.mark("done")
                return
            content_type = response.getheader("Content-Type", "") or ""
            # Some Codex account endpoints omit the SSE media type. A successful explicit
            # Responses stream must still go through the stream guard and usage observer.
            is_stream = response.status == 200 and (content_type.lower().startswith("text/event-stream") or (
                _is_responses_create(path) and isinstance(data, dict) and data.get("stream") is True))
            trace.timing_flags["streamed"] = is_stream
            _forward_step(trace, response.status, is_stream, (time.perf_counter() - t_fwd) * 1000, len(body))
            reply_headers = _reply_pairs(response, forward_base)
            if is_stream:
                reply_headers = [(k, v) for k, v in reply_headers if k.lower() != "content-type"]
                reply_headers.append(("Content-Type", "text/event-stream"))
            if INSTALL_MODE == "shared" and run_ctx is not None and getattr(run_ctx, "run_id", None):
                # AG22: the caller's run id, so an A2A call can link to it (X-CC-Run) without guessing; shared mode
                # only (local mode replies are unchanged). An upstream's own header of that name never passes.
                reply_headers = [*((k, v) for k, v in reply_headers if k.lower() != "x-cc-run-id"),
                                 ("x-cc-run-id", str(run_ctx.run_id))]
            if isinstance(forward_base, _gateway_upstream.Forward) and GATEWAYS is not None:
                try:  # G26: call / trace id, provisional cost (null on streams), cache status; written off the path
                    GATEWAYS.record(forward_base, trace.request_id, response.getheaders(), is_stream)
                except Exception as e:
                    logger.warning("gateway record not queued (non-fatal): %s", type(e).__name__)
            if ident is not None and ident.get("gateway_inbound") and GATEWAY_INBOUND is not None:
                try:  # G26: the inbound request's row (relay_of when it is a verified relay); written off the path
                    GATEWAY_INBOUND.record(trace.request_id, ident["gateway_inbound"])
                except Exception as e:
                    logger.warning("inbound gateway record not queued (non-fatal): %s", type(e).__name__)
            if is_stream:
                self._relay_stream(
                    response, start, context_text=cbe_context, task_text=cbe_task,
                    tool_calls_json=cbe_tool_calls_json, allowed_tools=cbe_allowed_tools,
                    vault=request_vault, conv=conv, usage_meta=usage_meta, trace=trace,
                    on_secrets=on_secrets,
                    on_tool_use=(lambda b, rid=run_ctx.run_id: run_identity.note_spawns(rid, [b]))
                    if run_ctx is not None else None,
                    # Only for tracked conversations: ids from clients that never send results back would pile up.
                    on_tool_issued=tracker.mark_issued_id if conv else None,
                    on_tool_input=(lambda tid, name, raw, rid=run_ctx.run_id, root=run_ctx.parent_run_id or run_ctx.run_id, rc=run_ctx:
                                   (_guard_tool(rid, tid, name, raw, root, trace.request_id, trace),
                                    _plan_record(rc, tid, name, raw)))
                    if run_ctx is not None else None,
                    tool_gate=tool_gate, reply_headers=reply_headers,
                    openai_chat=bool(_CHAT_COMPLETIONS.search(path.split("?", 1)[0].rstrip("/"))),
                    # C3 R4 RA36 / RA38: a Responses create's id joins its conversation's chain, its calls go to the guard
                    on_response_id=(lambda rid, rc=run_ctx, ck=run_conv, ws=usage_meta.get("workspace"):
                                    _note_response_id(rc, {"id": rid}, ck, ws))
                    if run_ctx is not None and _is_responses_create(path) else None,
                    on_response_done=(lambda resp, rc=run_ctx, ck=run_conv, ws=usage_meta.get("workspace"):
                                      _guard_responses_reply(rc, resp, ck, ws, request_id=trace.request_id, trace=trace))
                    if run_ctx is not None and _is_responses_create(path) else None,
                    on_injection=(lambda n, rc=run_ctx: guard.note_indirect_injection(rc.run_id, n))
                    if run_ctx is not None and GUARD_ENABLED and _is_responses_create(path) else None,
                )
                return

            # Read response
            gate_changed = False
            trace.mark("first_byte")  # headers are in; the body follows (not observable separately)
            resp_body = _read_upstream(response)
            trace.mark("last_byte")
            if tool_gate is not None:  # first: nothing below ever sees a call to a withheld tool
                pre_gate = resp_body
                resp_body = self._tool_withhold_reply(trace, tool_gate, resp_body)
                gate_changed = resp_body != pre_gate
                if resp_body is None:  # the gate failed closed: the upstream reply is never forwarded
                    self._send_tool_gate_error(path)
                    trace.mark("done")
                    return
            if ATTACHMENTS is not None:
                try:  # fails open inside; a binding panic (a BaseException) must not fail the response either
                    ATTACHMENTS.upload(trace, path, self.headers.items(), body, resp_body, response.status,
                                       self._upstream_wire())
                except BaseException as e:
                    if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
                        raise
                    logger.warning("upload not observed (non-fatal): %s", type(e).__name__)

            # Intercept response
            try:
                resp_data = json.loads(resp_body)
                if response.status == 200 and isinstance(resp_data.get("usage"), dict):
                    blocks = _reply_blocks(resp_data, gate_changed)
                    if blocks is not None:
                        usage_meta["output_blocks"] = blocks
                    _record_llm_usage(usage_meta, resp_data["usage"], trace)
                else:
                    trace.step("usage_record", "skipped", f"no usage (HTTP {response.status})")
                with _cc_lock:
                    tracker.mark_issued(resp_data.get("content", []))
                if run_ctx is not None:
                    for b in resp_data.get("content", []) or []:
                        if isinstance(b, dict) and b.get("type") == "tool_use":
                            _guard_tool(run_ctx.run_id, b.get("id"), b.get("name"), b.get("input"),
                                        run_ctx.parent_run_id or run_ctx.run_id, trace.request_id, trace)
                            _plan_record(run_ctx, b.get("id"), b.get("name"), b.get("input"))
                if run_ctx is not None and _is_chat_call(path):  # C3 R3 CT18: the tool calls an OpenAI reply makes
                    for tid, name, args in _openai_reply_tool_calls(resp_data):
                        _guard_tool(run_ctx.run_id, tid, name, args, run_ctx.parent_run_id or run_ctx.run_id, trace.request_id, trace)
                if run_ctx is not None and 200 <= response.status < 300 and _is_responses_create(path):
                    # C3 R4 RA36 / RA38: the reply's calls (a built-in's as one start and one result), and its id
                    # joins the conversation's chain
                    _guard_responses_reply(run_ctx, resp_data, run_conv, usage_meta.get("workspace"), request_id=trace.request_id, trace=trace)
                changed = False
                warn_findings = []
                reply_mod = _reply_moderator()
                reply_family = _reply_family(path)
                if reply_family == "anthropic":  # content that cannot be iterated: "response not JSON", as before
                    iter(resp_data.get("content", []))
                unknown_items, reply_before = 0, None
                if reply_family == "openai_responses":  # RA20 / RA21: unknown items out, the text as scanned kept
                    diag_before = copy.deepcopy(resp_data) if _diag_of(trace) is not None else None
                    unknown_items = _withhold_unknown_items(resp_data)
                    if diag_before is not None:
                        trace.resp_diag.whole(diag_before, resp_data)
                        trace.resp_diag.emit("unknown_item_withheld" if unknown_items else None)
                    changed = unknown_items > 0
                    reply_before = copy.deepcopy(resp_data)
                # C3 R3 CT9: every reply slot (a secret in the reply, or in a tool call it makes, is never sent back)
                injections = []
                scan = _scan_reply(trace, resp_data, reply_family, on_secrets, warn_findings, injections)
                if scan is not None:  # None: not scanned, secrets relaxed (its error step is written)
                    scanned, blocked_n, scan_changed = scan
                    changed = changed or scan_changed
                    decision = f"{scanned} reply slot(s) scanned, {blocked_n} blocked"
                    if warn_findings:
                        decision += "; " + _reply_warn_note(warn_findings)
                    scan_detail = {"scans": scanned, "blocked": blocked_n, "warned": len(warn_findings)}
                    if reply_family == "openai_responses":
                        scan_detail.update({"slots": scanned, "unknown_items": unknown_items})
                        scan_detail.update(_responses_scan_extras(resp_data, injections, run_ctx))
                    trace.step("response_scan", "blocked" if blocked_n else "warned" if warn_findings else "passed",
                               decision, detail=scan_detail)
                mod_error = None
                for block in resp_data.get("content", []) if reply_mod is not None else ():
                    if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
                        try:
                            out, _, withheld = reply_mod.check(block["text"], "")
                        except BaseException as e:
                            if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
                                raise
                            mod_error = type(e).__name__
                            _moderation_error(e)
                            if not MODERATION_FAIL_CLOSED:
                                continue
                            out, withheld = "", "moderation_error"
                        if withheld is not None:
                            out += (f"[AgentQila: the rest of this reply was withheld by content moderation "
                                    f"({_moderation_label(withheld)})]")
                        if out != block["text"]:
                            block["text"] = out
                            changed = True
                    elif (isinstance(block, dict) and block.get("type") == "tool_use"
                          and isinstance(block.get("input"), (dict, list))):
                        try:
                            withheld, edited = _moderate_tool_input(reply_mod, block["input"])
                        except BaseException as e:
                            if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
                                raise
                            mod_error = type(e).__name__
                            _moderation_error(e)
                            withheld, edited = ("moderation_error" if MODERATION_FAIL_CLOSED else None), False
                        if withheld is not None:
                            block["input"] = _withheld_input(withheld)
                            changed = True
                        elif edited:
                            changed = True
                if reply_mod is not None and reply_family in ("openai_chat", "openai_responses"):  # as the observer does
                    try:
                        mod_changed, oai_error = _moderate_openai_reply(reply_mod, resp_data, reply_family)
                    except BaseException as e:  # the walker failed: unmoderated (fail closed withholds below)
                        if not _recoverable(e):
                            raise
                        _moderation_error(e)
                        mod_changed, oai_error = False, type(e).__name__
                    changed = changed or mod_changed
                    mod_error = mod_error or oai_error
                _reply_moderation_step(trace, reply_mod, usage_meta, mod_error)
                if reply_before is not None:  # RA21: text a guard replaced or cut loses its citations
                    changed = _responses_annotations(reply_before, resp_data, "drop") or changed
                    reply_before = copy.deepcopy(resp_data)
                restore_stats = {"restored": 0, "unresolved": 0, "blocks": 0}
                if _restore_reply(request_vault, resp_data, reply_family, restore_stats):
                    changed = True
                if reply_before is not None:  # RA21: restored values moved the indices of the citations after them
                    changed = _responses_annotations(reply_before, resp_data, "rebase") or changed
                if usage_meta.get("route") == "cancel":  # RA16: nothing was minted by a cancel
                    _stored_vault_step(trace, resp_data)
                else:
                    _restore_step(trace, request_vault, restore_stats)
                if run_ctx is not None:  # after the restore: the subagent arrives with the real text
                    run_identity.note_spawns(run_ctx.run_id, resp_data.get("content", []))
                _trace_safe(trace, "tool_calls", lambda: pipeline_steps.tool_calls_step(
                    trace, *pipeline_steps.count_tool_uses(resp_data.get("content")),
                    guarded=GUARD_ENABLED and run_ctx is not None))
                try:
                    response_text = "".join(
                        block.get("text", "") for block in resp_data.get("content", [])
                        if isinstance(block, dict) and block.get("type") == "text"
                    )
                    _record_cbe_evaluation(
                        context_text=cbe_context,
                        task_text=cbe_task,
                        response_text=response_text,
                        agent_id=getattr(cc, "agent_id", "claude-code"),
                        span_id=usage_meta.get("span_id") or "",
                        tool_calls_json=cbe_tool_calls_json,
                        allowed_tools=cbe_allowed_tools,
                        run_id=usage_meta.get("run_id"), turn_seq=usage_meta.get("turn_seq"), trace=trace,
                        prompt_kind=usage_meta.get("task_kind"),
                    )
                except Exception as e:
                    logger.warning(f"CBE evaluation failed (non-fatal): {type(e).__name__}")  # never the message: it can quote content
                if changed:
                    resp_body = json.dumps(resp_data).encode()
            except SecretGuardUnavailable:  # C3 R3 CT9, fail closed: an unscanned reply is never forwarded
                reply_refused = True
            except Exception as e:
                logger.debug(f"Response not inspected: {e}")
                # C3 R3 Task 3 fix round 1: the original reply is forwarded only after its raw text is scanned
                reply_refused = not _scan_raw_reply(trace, resp_body, on_secrets)
            else:
                reply_refused = False
            if reply_refused:
                trace.step("response_scan", "error", "reply could not be forwarded scanned; refused 503",
                           detail={"reason": "secret_guard_unavailable", "status": 503})
                trace.mark("done")
                self._send_refusal(_path_family(path), 503, "secret_guard_unavailable", retry_after="5")
                return

            # Send response back
            self.send_response(response.status)
            for key, value in reply_headers:
                if key.lower() not in HOP_HEADERS:
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            self.wfile.write(resp_body)
            trace.mark("done")
            trace.response_ok = response.status < 400  # delivered (the approval gap starts here)
            if trace.workflow_capture is not None:  # auto workflow capture counts (an int add)
                trace.workflow_response_bytes += len(resp_body)

        except Exception as e:
            logger.error(f"Proxy error: {e}")
            if not self._send_upstream_timeout(e, conn, trace):  # hardening Task 5: a slow reply body too
                self._send_error(_upstream_deadline.public_kind(e, getattr(conn, "_cc_deadline", None)), e)
        finally:
            conn.close()

    # ── Step 3: tool filter, and the reply's tool withhold (slice 2 spec 6) ──

    def _tool_filter(self, trace, data, body, parse_error, ident, path):
        """Filter the request's tool fields through the gate. Returns (data, body, gate): `body` re-serialised from
        `data` only when the gate changed a field (else the client's bytes); `gate` None when the request is not
        gated. None when a refusal was sent (nothing forwarded)."""
        ta = TOOL_ACCESS
        if ta is None or ident is None or not ta.enabled():
            return data, body, None
        t0 = time.perf_counter()
        family = _path_family(path)
        shape = _tool_access.shape_for(path)
        fields = _tool_fields(data) if parse_error is None else {}
        if _encoded(self.headers.get("Content-Encoding")) and ta.in_force():
            # An encoded body (gzip, ...) hides its tool fields from the gate: never forwarded while in force.
            return self._refuse_tool(trace, family, 400, "invalid_tools", ident, t0)
        if (shape is None or _disguised_path(path)) and (
                _disguised_path(path) or _BATCH_PATH.search((path or "").split("?", 1)[0].rstrip("/")) or fields):
            # A path whose tool fields the gate cannot filter (batches, a filtered path spelled so an upstream may
            # normalise it, any other path with a tool field): refused while filtering is in force, so a tool never
            # slips past by another endpoint.
            if ta.in_force():
                return self._refuse_tool(trace, family, 403, "tool_filtering_unsupported_path", ident, t0)
            return data, body, None
        if shape is None:
            return data, body, None
        if parse_error is not None or not isinstance(data, dict):
            if any(m in body for m in _TOOL_MARKERS) and ta.in_force():
                return self._refuse_tool(trace, family, 400, "invalid_tools", ident, t0)
            return data, body, None
        try:
            gate = ta.gate(ident, shape)
            unavailable = gate.error is not None
        except Exception as e:  # PolicyUnavailable, or anything else: fail closed for a request with tools
            if not isinstance(e, _tool_access.PolicyUnavailable):
                logger.warning("tool gate not built: %s", type(e).__name__)
            gate, unavailable = None, True
        if unavailable:
            if fields:
                return self._refuse_tool(trace, family, 503, "tool_policy_unavailable", ident, t0)
            return data, body, None  # no tool field: unaffected (spec 6.3)
        if ta.in_force():
            trace.ctx_withheld = []  # a gate is in force: the guard step counts ungranted tool outputs (CT27)
        if not fields:
            return data, body, gate  # kept for the reply: a call the request never declared is still decided
        if _duplicate_tool_field(body):
            return self._refuse_tool(trace, family, 400, "invalid_tools", ident, t0, gate=gate,
                                     withheld=[{"key": "-", "reason": "invalid_tools"}])
        out = gate.filter(fields)
        report = out.get("report") if isinstance(out.get("report"), dict) else {}
        withheld = [w for w in report.get("withheld") or () if isinstance(w, dict)]
        if not out.get("ok"):  # an engine error is a denial, never a pass
            return self._refuse_tool(trace, family, 503, "tool_policy_unavailable", ident, t0, gate=gate,
                                     withheld=[{"key": "-", "reason": str(out.get("error") or "gate_error")}])
        refuse = out.get("refuse")
        if refuse:
            status, code = ((403, "tool_not_permitted") if refuse == "tool_not_permitted" else
                            (400, "invalid_tools") if refuse == "invalid_tools" else (503, "tool_policy_unavailable"))
            return self._refuse_tool(trace, family, status, code, ident, t0, gate=gate,
                                     withheld=withheld or [{"key": "-", "reason": str(refuse)}])
        if out.get("changed"):
            for k, v in (out.get("set") or {}).items():
                data[k] = v
            for k in out.get("remove") or ():
                data.pop(k, None)
            try:
                body = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode()
            except UnicodeEncodeError:  # a lone surrogate in the conversation: escape it instead
                body = json.dumps(data, separators=(",", ":")).encode()
        _tool_records(trace, gate, "request", withheld, "withheld")
        # capability governance G1 observe: allowed tools enforce would withhold (absent without governance)
        _tool_records(trace, gate, "request", [w for w in out.get("observed") or () if isinstance(w, dict)],
                      "would_deny")
        keys = {w.get("key") for w in withheld}
        if getattr(trace, "ctx_withheld", None) is not None:
            trace.ctx_withheld = sorted(k for k in keys if isinstance(k, str))
        unregistered = {k for k in report.get("unregistered") or () if isinstance(k, str)}
        # Withheld keys were counted with their decision rows (_tool_records): counts equal rows.
        pairs = [(k, "unregistered") for k in unregistered - keys]
        pairs += [(n, "allowed") for n in _declared_tool_names(fields) if n not in keys and n not in unregistered]
        ta.count(gate.workspace, pairs)
        # application use list (no application identity: nothing): offered keys, use-list withholds and findings
        if getattr(gate, "application_id", None):
            ta.count_use(gate, allowed=[k for k, o in pairs if o in ("allowed", "unregistered")], withheld=withheld,
                         observed=[w for w in out.get("observed") or () if isinstance(w, dict)])
        # the allowed tool keys (not a count): the decision summary (G25) lists them
        allowed = sorted({k for k, outcome in pairs if outcome == "allowed"})
        detail = {"allowed": allowed, "withheld": _withheld_detail(withheld, with_asset=True),
                  "unregistered": len(unregistered), "policy_version": gate.policy_version}
        ms = (time.perf_counter() - t0) * 1000
        if withheld:
            trace.step("tool_filter", "applied", f"{len(withheld)} tool(s) withheld before the provider",
                       duration_ms=ms, detail=detail)
        else:
            trace.step("tool_filter", "passed", f"{report.get('allowed', 0)} tool(s) permitted", duration_ms=ms,
                       detail=detail)
        return data, body, gate

    # ── Step 4: budget check (slice 4 spec 6) ──

    def _budget_step(self, trace, run_ctx, ident, path, usage_meta):
        """Carry out the book's verdict for this request's workspace. Returns False when a refusal was sent (nothing
        forwarded). A forwarded request is marked for the charge (`usage_meta["budget_workspace"]`)."""
        b = BUDGETS
        if b is None or not _budget_counted(path):
            if b is not None:
                route = _responses_route("POST", path)
                trace.step("budget", "skipped", f"{'count_tokens' if route == 'other' else 'responses ' + route}"
                                                " (never refused or charged)")
            return True
        t0 = time.perf_counter()
        workspace = ident.get("workspace") or "ws_default"
        family = _path_family(path)
        book = getattr(b, "book", None)
        error = False
        try:
            v = b.check(workspace)
            error = bool(getattr(book, "broken", False))
        except Exception as e:  # never expected (the wrapper never raises): the org's fail mode answers
            logger.warning("budget check failed: %s", type(e).__name__)
            closed = getattr(book, "fail", "open") == "closed"
            v = {"action": "unavailable" if closed else "allow",
                 "reason": "budget_unavailable" if closed else "budget_unknown", "workspace": workspace,
                 "first": False}
            error = True
        reason = v.get("reason")
        outcome, counted, event = _BUDGET_REASONS.get(reason, ("warned", "unknown", None))
        action = v.get("action")
        refuse = action in ("block", "unavailable")
        if refuse:
            outcome = "blocked"
            if reason == "department_budget_exceeded":
                counted, event = "blocked", "block"
        if counted is not None:
            try:
                b.count(workspace, counted)
            except Exception as e:
                logger.warning("budget count failed: %s", type(e).__name__)
        message = None
        if refuse or (event is not None and v.get("first")):
            message = _budgets.refusal_message(v, _workspace_name(workspace))
        if event is not None and v.get("first"):
            _emit_guard_events([{"run_id": run_ctx.run_id if run_ctx else None,
                                 "root_run_id": (run_ctx.parent_run_id or run_ctx.run_id) if run_ctx else None,
                                 "request_id": trace.request_id, "kind": "budget", "action": event,
                                 "message": message, "usd": (v.get("spent_micros") or 0) / 1e6,
                                 "workspace": workspace}])  # scopes a runless (OpenAI-path) event to its workspace
        trace.step("budget", "error" if error else outcome,
                   f"{reason}: workspace {workspace}" + (" (engine error)" if error else ""),
                   duration_ms=(time.perf_counter() - t0) * 1000, detail=_budget_detail(v))
        if not refuse:
            relay_of = (ident.get("gateway_inbound") or {}).get("relay_of")
            if relay_of:  # G15: a verified relay was charged by the outer proxy; checked here, never charged twice
                usage_meta["relay_of"] = relay_of
            else:
                usage_meta["budget_workspace"] = workspace
            return True
        trace.mark("done")
        if action == "block":
            self._send_refusal(family, 400, "department_budget_exceeded" if reason == "department_budget_exceeded"
                               else "budget_exhausted", message=message)
        else:
            self._send_refusal(family, 503, "budget_unavailable", message=message, retry_after="5")
        return False

    def _refuse_tool(self, trace, family, status, reason, ident, t0, gate=None, withheld=None):
        """A tool filtering refusal in the client's shape: the tool_filter step, `refused` rows (when a gate was
        built) and a count. Nothing is forwarded. Returns None."""
        if gate is not None:
            _tool_records(trace, gate, "request", withheld or [{"key": "-", "reason": reason}], "refused")
        if status == 503:  # counted like the slice 1 auth outcomes (cc_auth_events)
            _count_outcome(reason)
            if IDENTITY is not None:
                IDENTITY.record(reason, ident.get("workspace"), ident.get("credential_id"))
        if trace is not None:
            detail = {"reason": reason, "status": status, "withheld": _withheld_detail(withheld, with_asset=True)}
            if gate is not None:
                detail["policy_version"] = gate.policy_version
            trace.step("tool_filter", "blocked", f"refused: {reason}",
                       duration_ms=(time.perf_counter() - t0) * 1000, detail=detail)
            trace.mark("done")
        self._send_refusal(family, status, reason)
        return None

    def _stored_get(self, route):
        """`GET /v1/responses/{id}` and `GET /v1/responses/{id}/input_items` (C3 R4 RA16 / RA17): the stored copy
        comes back only through the reply guard, uncounted and never charged. A `starting_after` is refused 400
        `responses_resume_unsupported`; a streamed retrieve is held by the Responses stream observer (RA22-RA27), and
        refused 503 `stream_guard_unavailable` before forwarding when the core cannot hold it."""
        trace = TraceRecorder(agent_id=getattr(cc, "agent_id", ""), enabled=TRACE_ENABLED)
        _set_current_request(trace.request_id)
        try:
            self._stored_get_inner(trace, route)
        finally:
            _REQUEST_IDENTITY.value = None
            trace.mark("done")
            _set_current_request(None)
            if trace_writer is not None and (trace.enabled or getattr(trace, "tool_access", None)):
                _trace_safe(trace, "recording", _recording_steps, trace)
                trace_writer.submit(trace)

    def _stored_get_inner(self, trace, route):
        path = self.path
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query, keep_blank_values=True)
        keys = {k.lower(): v for k, v in query.items()}
        if route == "retrieve" and "starting_after" in keys:
            trace.step("provider_policy", "blocked", "stream resumption refused; 400",
                       detail={"reason": "responses_resume_unsupported", "status": 400})
            self._send_refusal("openai", 400, "responses_resume_unsupported",
                               message="AgentQila: resuming a stream is not supported")
            return
        streamed = route == "retrieve" and any(v.lower() in ("true", "1") for v in keys.get("stream", ()))
        identified = self._identify(trace, path)
        if identified is None:
            return self._drain_unread()  # refused before the body was read
        ident, forward_base = identified
        policy = _policy_step(trace, None, path, self.headers.items())
        _, on_secrets = _safety_overrides(policy)
        if streamed and _stream_guard_refused(trace, on_secrets, responses=True):
            self._send_refusal("openai", 503, "stream_guard_unavailable", retry_after="5")
            return
        trace.step("budget", "skipped", "stored response call (never counted)")
        t_fwd = time.perf_counter()
        conn = None
        try:
            conn = self._open_upstream()
            up = self._up()
            if isinstance(forward_base, _gateway_upstream.Forward):
                _send_upstream(conn, "GET", path, None, _gateway_pairs(forward_base, 0))
            else:
                headers = _upstream_headers(self.headers.items() if forward_base is None else forward_base.items(), 0,
                                            up.host)
                headers.pop("Content-Length", None)
                if up is not LEGACY_UPSTREAM:
                    if forward_base is None:
                        self._apply_upstream_auth(headers)
                else:
                    has_auth = {k.lower() for k in headers} & {"x-api-key", "authorization"}
                    legacy_key = (_resolve_provider_key("anthropic", API_KEY, False)
                                  if forward_base is None and not has_auth else "")
                    if legacy_key:
                        headers["x-api-key"] = legacy_key
                conn.request("GET", up.target(path), headers=headers)
            response = conn.getresponse()
            trace.mark("headers")
        except Exception as e:
            logger.error(f"Proxy error: {e}")
            trace.error("forward", e, "upstream unreachable; 502 returned")
            if not self._send_upstream_timeout(e, conn):
                self._send_error(_upstream_deadline.public_kind(e, getattr(conn, "_cc_deadline", None)), e)
            if conn is not None:
                conn.close()
            return
        try:
            content_type = response.getheader("Content-Type", "") or ""
            is_stream = response.status == 200 and content_type.startswith("text/event-stream")
            _forward_step(trace, response.status, is_stream, (time.perf_counter() - t_fwd) * 1000, 0)
            if is_stream and not _encoded(response.getheader("Content-Encoding")):
                # RA22-RA27: held like a create's stream; never counted or charged (no usage_meta)
                self._relay_stream(response, time.monotonic(), vault=None, usage_meta=None, trace=trace,
                                   on_secrets=on_secrets, reply_headers=_reply_pairs(response, forward_base),
                                   responses=True)
                return
            if is_stream or _encoded(response.getheader("Content-Encoding")):
                # a reply that cannot be read is never forwarded
                reason = "stream_guard_unavailable" if is_stream else "secret_guard_unavailable"
                trace.step("response_scan", "error", f"reply cannot be scanned; refused 503",
                           detail={"reason": reason, "status": 503})
                self._send_refusal("openai", 503, reason, retry_after="5")
                return
            resp_body = _read_upstream(response)
            trace.mark("last_byte")
            guarded = (_guard_conversation_item(trace, resp_body, on_secrets) if route == "conversation_item"
                       else _guard_stored_reply(trace, resp_body, on_secrets))
            if guarded is None:
                trace.step("response_scan", "error", "reply could not be forwarded scanned; refused 503",
                           detail={"reason": "secret_guard_unavailable", "status": 503})
                self._send_refusal("openai", 503, "secret_guard_unavailable", retry_after="5")
                return
            self.send_response(response.status)
            for key, value in _reply_pairs(response, forward_base):
                if key.lower() not in HOP_HEADERS:
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(guarded)))
            self.end_headers()
            self.wfile.write(guarded)
            trace.response_ok = response.status < 400
        except Exception as e:
            logger.error(f"Proxy error: {e}")
            if not self._send_upstream_timeout(e, conn, trace):
                self._send_error(_upstream_deadline.public_kind(e, getattr(conn, "_cc_deadline", None)), e)
        finally:
            conn.close()

    def _refuse_ungoverned_responses(self):
        """A GET or DELETE on a Responses or Conversations path (C3 R4 fix round 1, I1): none is governed yet (their
        reply guard is Task 6 / Task 12), so it is refused 400 `responses_path_unsupported`, never forwarded."""
        if not _RESPONSES_PATH.search(_normal_path(self.path)):
            return False
        self._send_refusal("openai", 400, "responses_path_unsupported",
                           message="AgentQila: this /v1/responses path is not supported", close=True)
        self._drain_unread()
        return True

    def _send_refusal(self, family, status, reason, message=None, retry_after=None, close=False):
        """`close`: answered before the request body was read (Connection: close; the caller drains)."""
        if reason in ("secret_guard_unavailable", "stream_guard_unavailable"):  # refused rather than sent unchecked
            METRICS.fail_closed.inc(component=reason.replace("_unavailable", ""))
        rid = self._request_id()
        payload = json.dumps(_refusal_payload(family, reason, status, message, rid)).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Request-Id", rid)
            if status in (400, 403):
                self.send_header("x-should-retry", "false")
            if retry_after is not None:
                self.send_header("Retry-After", retry_after)
            if close and _ingress.unread_length(self.headers) != 0:
                self.send_header("Connection", "close")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except Exception:
            pass  # client already went away

    def _send_tool_gate_error(self, path):
        self._send_refusal(_path_family(path), 502, "tool_gate_error")

    def _tool_withhold_reply(self, trace, gate, resp_body):
        """A non-streamed reply through the gate, before the scans, moderation, restore and the guard see it: each
        call to a withheld tool replaced by its notice. Returns the bytes to send, or None (never forward)."""
        out = gate.reply(resp_body)
        changed = out.get("changed") is True
        new = out.get("body")
        if not out.get("ok") or (changed and not isinstance(new, str)):
            _tool_withhold_step(trace, gate, [], False, errors=1)
            return None
        withheld = [w for w in out.get("withheld") or () if isinstance(w, dict)]
        stop_changed = False
        if changed:
            try:
                stop_changed = _stop_of(json.loads(resp_body)) != _stop_of(json.loads(new))
            except ValueError:
                stop_changed = False
            resp_body = new.encode("utf-8", "surrogatepass")
        _tool_withhold_step(trace, gate, withheld, stop_changed)
        return resp_body

    def _apply_prompt(self, trace, data, parse_error, path, ident, body=b"", route_prompt=None):
        """Resolve the request's X-AQ-Prompt (PROMPTS: the core decides read for the authenticated principal in the
        authenticated workspace) and put the text in its fixed place in `data`. `route_prompt`: the upstream row's own `prompt`,
        treated exactly like the header (a different header is 400 prompt_conflict). Returns the re-serialised body, or
        None after a refusal was answered (fixed codes; never the header value or the prompt text). Fails closed."""
        family = _path_family(path)
        p = path.split("?", 1)[0].rstrip("/")
        shape = ("anthropic" if "/v1/messages" in p else "openai_chat" if _is_chat_call(path)
                 else "openai_responses" if _responses_route("POST", path) == "create" else "")
        try:
            headers = _prompt_gateway.effective_headers(self.headers.items(), route_prompt)
            record = _prompt_gateway.record_only(headers)
            if record:  # X-AQ-Prompt-Used: decide and record the version; the body is never changed
                if PROMPTS is None:
                    raise _prompt_gateway.PromptRefusal(503, "prompt_registry_unavailable",
                                                        "AgentQila: the prompt registry is unavailable; the request was not sent")
                resolved = PROMPTS.resolve(ident, headers)
                trace.step("prompt", "passed", f"registry prompt v{resolved.version} recorded (not injected)",
                           detail=resolved.stamp())
                return body
            if parse_error is not None or not isinstance(data, dict):
                raise _prompt_gateway.PromptRefusal(400, "prompt_body_invalid",
                                                    "AgentQila: the request body is not a JSON object")
            if not shape:
                _prompt_gateway.inject(data, "", "")  # raises prompt_unsupported_route
            if PROMPTS is None:
                raise _prompt_gateway.PromptRefusal(503, "prompt_registry_unavailable",
                                                    "AgentQila: the prompt registry is unavailable; the request was not sent")
            resolved = PROMPTS.resolve(ident, headers)
            _prompt_gateway.inject(data, shape, resolved.text)
            body = json.dumps(data, ensure_ascii=False).encode("utf-8", "surrogatepass")
        except _prompt_gateway.PromptRefusal as r:
            trace.step("prompt", "blocked", f"prompt refused: {r.code}", detail={"reason": r.code, "status": r.status})
            self._send_refusal(family, r.status, r.code, message=r.message,
                               retry_after="5" if r.status == 503 else None)
            return None
        except Exception as e:  # fail closed: an opted-in request is never sent without its prompt
            logger.warning("prompt not applied: %s", type(e).__name__)
            trace.step("prompt", "error", "prompt resolution failed; refused 503",
                       detail={"reason": "prompt_registry_unavailable", "status": 503})
            self._send_refusal(family, 503, "prompt_registry_unavailable", retry_after="5")
            return None
        trace.step("prompt", "applied", f"registry prompt v{resolved.version} applied", detail=resolved.stamp())
        return body

    # ── Step 1: identify (spec 6.1-6.3) ──

    def _identify(self, trace, path):
        """Who is calling. Returns (identity, forward_headers_base): (None, None) in local mode without a AQ
        credential (the request is forwarded exactly as before); (identity, None) for an unattributed request a
        shared install flags (the client's own credential, the usual header code); (identity, headers) for a token,
        the AQ credentials stripped and the provider key set. Otherwise the refusal has been sent: None.
        `identity` holds ids only: {org, workspace, principal, role, credential_id, chain, unattributed}."""
        _set_request_identity(None)
        headers = self.headers.items()
        family = _path_family(path)
        tokens = _identity.presented_tokens(headers)
        if INSTALL_MODE == "shared" and not tokens:
            fwd = _identity.forwarded_counts(headers)
            if fwd["user_token"] or fwd["assertion"]:
                # G13: a forwarded identity is taken only with a gateway key, never alone (never silently ignored)
                return self._refuse(trace, family, 403, "forwarded_identity_not_permitted")
            if _identity.delegation_count(headers):
                # AG8: a ticket alone proves nothing (it is bound to its agent's credential); never forwarded
                return self._refuse(trace, family, 401, "credential_required")
        if not tokens and any(_TOKEN_SHAPED.search(v) for _, v in headers if isinstance(v, str)):
            # A token-shaped value anywhere else (another header, another scheme, other case) is never forwarded.
            return self._refuse(trace, family, 401, "invalid_credential")
        if tokens:
            if IDENTITY is None:  # started without a database: a presented token is never ignored
                return self._refuse(trace, family, 503, "attribution_unavailable")
            try:
                res = getattr(self, '_cc_application_identity', None) or IDENTITY.resolve(headers, self.client_address[0] if self.client_address else "")
            except Exception as e:  # fail closed: never forwarded unidentified
                logger.warning("credential resolver failed: %s", type(e).__name__)
                return self._refuse(trace, family, 503, "attribution_unavailable")
            if isinstance(res, _identity.Refusal):
                token_id = None
                if len(tokens) == 1 and res.reason not in ("invalid_credential", "ambiguous_credential",
                                                           "too_many_auth_failures", "attribution_unavailable"):
                    token_id = _catalog.token_parse(tokens[0])
                return self._refuse(trace, family, res.status, res.reason, token_id=token_id, counted=True)
            ident = {"org": res.org, "workspace": res.workspace, "principal": res.principal_id, "role": res.role,
                     "credential_id": res.credential_id, "chain": list(res.chain), "unattributed": False,
                     "project": None, "conversation": ""}
            try:
                cached = getattr(self, "_cc_application", None)
                if cached is not None and res is getattr(self, "_cc_application_identity", None):
                    application = cached[0]  # resolved by the routing step for this identity: never looked up twice
                else:
                    from context_compiler import application_store
                    with IDENTITY.pool.connection(timeout=2.0) as application_conn:  # the credential's database
                        application = application_store.resolve(application_conn, res.workspace, res.principal_id)
                        application_conn.rollback()
                if application is not None:
                    ident["application"] = {k: application[k] for k in
                        ("application_id", "client_profile", "version", "environment")}
            except Exception as e:  # fail closed, and say why in the log (never the message: it may hold a DSN)
                logger.warning("application resolver failed: %s", type(e).__name__)
                return self._refuse(trace, family, 503, "application_unavailable",
                                    workspace=res.workspace, token_id=res.credential_id)
            ident["agent_header"] = _agent_header(headers)
            if getattr(res, "gateway", None):  # inbound through a gateway (G12, G15): chain [person, gateway SP]
                ident["gateway_inbound"] = dict(res.gateway)
            if getattr(res, "delegation", None):  # under a delegation ticket (AG8): chain [origin, ..., this agent]
                ident["delegation"] = dict(res.delegation)
            gw = None
            up = self._up()
            if GATEWAYS is not None and _same_host(up.host, ANTHROPIC_API, up.scheme, UPSTREAM_SCHEME):  # shared mode: is CC_UPSTREAM a registered outbound
                # gateway (G3)? A routed table row on another host is never one (plan 2026-11-08)
                gw = self._gateway_profile(trace, family, res.workspace, res.credential_id)
                if gw is False:
                    return None
            if gw is None:
                forward = _identity.strip_cc_credentials(headers)
                # The provider key of the routed upstream only (plan 2026-11-08): never another upstream's
                # A console-stored key wins over the environment, a row's own credential over both (connect flow)
                key = (_resolve_provider_key(family, PROVIDER_KEYS.get(family) or "", False)
                       if up is LEGACY_UPSTREAM else _row_provider_key(up))
                if (family if up is LEGACY_UPSTREAM else up.wire) == "openai":
                    for k in [k for k in forward if k.lower() in ("authorization", "x-api-key")]:
                        del forward[k]
                    if not key:
                        return self._refuse(trace, family, 503, "provider_key_missing", workspace=res.workspace,
                                            token_id=res.credential_id)
                    forward["Authorization"] = f"Bearer {key}"
                elif not any(k.lower() == "authorization" for k in forward):
                    # A subscription Authorization bearer that is not a AQ token is kept as it is (limit D8b).
                    if not key:
                        return self._refuse(trace, family, 503, "provider_key_missing", workspace=res.workspace,
                                            token_id=res.credential_id)
                    for k in [k for k in forward if k.lower() == "x-api-key"]:
                        del forward[k]
                    forward["x-api-key"] = key
            scope = self._scope(trace, family, headers, res)
            if scope is None:
                return None
            # the run's project row stores the conversation keyed by workspace (SO24), never the header value
            ident["project"], ident["conversation"] = scope[0], _stored_conversation(scope[1], res.workspace)
            if gw is not None:  # the gateway plan instead of PROVIDER_KEYS (G4, G5): AQ's provider keys never go
                forward = self._gateway_plan(trace, family, headers, gw, ident)
                if forward is None:
                    return None
            self._identified(trace, ident, "token", forward)
            return ident, forward
        if INSTALL_MODE != "shared":
            # local mode, no AQ credential: forwarded exactly as before, unless the install attributes traffic
            # (workspaces on, a database): L4, a mapped client profile or ws_default, and `require_token` refuses
            return self._local_attribute(trace, path, family, headers)
        settings = IDENTITY.org_settings() if IDENTITY is not None else None
        if settings is None:
            return self._refuse(trace, family, 503, "attribution_unavailable")
        names = {k.lower() for k, _ in headers}
        if settings["unattributed_requests"] != "flag" or not names & {"x-api-key", "authorization"}:
            return self._refuse(trace, family, 401, "credential_required")
        if "x-api-key" in names and not settings["allow_client_provider_keys"]:
            return self._refuse(trace, family, 401, "client_provider_key")
        ident = {"org": _catalog.ORG_DEFAULT, "workspace": "ws_default", "principal": None, "role": None,
                 "credential_id": None, "chain": [], "unattributed": True,
                 "project": None, "conversation": ""}
        forward = None
        if GATEWAYS is not None and _same_host(self._up().host, ANTHROPIC_API, self._up().scheme, UPSTREAM_SCHEME):  # flagged: gateway
            # follows its plan too
            gw = self._gateway_profile(trace, family, "ws_default", None)
            if gw is False:
                return None
            if gw is not None and gw["mode"] == "managed":
                # A managed gateway key is the org's: never spent on a request no AQ token identified (fixed code)
                return self._refuse(trace, family, 401, "gateway_identity_required", workspace="ws_default")
            if gw is not None:
                forward = self._gateway_plan(trace, family, headers, gw, ident)
                if forward is None:
                    return None
        _count_outcome("unattributed")
        IDENTITY.record("unattributed", "ws_default")
        self._identified(trace, ident, "unattributed", forward)
        return ident, forward

    def _local_attribute(self, trace, path, family, headers):
        """Local install, workspaces on, no AQ token (plan 2026-11-19 L4): (identity, None) for the workspace Rust
        names (the request's client profile as an admin mapped it, else ws_default), or the 401 refusal when the
        instance setting requires a token. (None, None) when this install does not attribute (shared mode, workspaces
        off, no database, no snapshot yet): the request is forwarded exactly as before."""
        if LOCAL_ATTRIBUTION is None:
            return None, None
        try:
            res = _client_resolution(path, headers)
            decision = LOCAL_ATTRIBUTION.decide((res or {}).get("client") if res else None)
        except Exception as e:  # fail open like today's local mode (never a new way to refuse), but never silently
            # unattributed: the run is still recorded as the default workspace's, flagged unattributed
            logger.warning("local attribution failed (request forwarded, run recorded as ws_default unattributed): %s: %s",
                           type(e).__name__, str(e)[:200])
            ident = {"org": _catalog.ORG_DEFAULT, "workspace": "ws_default", "principal": None, "role": None,
                     "credential_id": None, "chain": [], "unattributed": True, "project": None, "conversation": ""}
            self._identified(trace, ident, "local_default")
            return ident, None
        if decision is None:
            return None, None
        if not decision["allowed"]:
            return self._refuse(trace, family, decision["status"], decision["reason"])
        ident = {"org": _catalog.ORG_DEFAULT, "workspace": decision["workspace"], "principal": None, "role": None,
                 "credential_id": None, "chain": [], "unattributed": decision["via"] == "default",
                 "project": None, "conversation": ""}
        self._identified(trace, ident, "local_" + decision["via"])
        return ident, None

    def _gateway_profile(self, trace, family, workspace, token_id):
        """The outbound gateway profile (dict), None when CC_UPSTREAM is no registered gateway's host, or False after
        a refusal: the registration could not be read (never forwarded without knowing), or CC_UPSTREAM is a gateway
        host with no outbound profile (G3 as amended: 503 gateway_not_configured, never AQ's provider keys)."""
        try:
            return GATEWAYS.profile()
        except _gateway_upstream.GatewayNotConfigured:  # a gateway host without a profile: never AQ's provider keys
            self._refuse(trace, family, 503, "gateway_not_configured", workspace=workspace, token_id=token_id)
            return False
        except Exception:
            self._refuse(trace, family, 503, "attribution_unavailable", workspace=workspace, token_id=token_id)
            return False

    def _gateway_plan(self, trace, family, headers, profile, ident):
        """The gateway Forward of this request (G4-G7, G15), or None after a refusal (fixed codes)."""
        request_id = trace.request_id if trace is not None else str(uuid.uuid4())
        try:
            headers = [(k, v) for k, v in headers if not str(k).lower().startswith("x-aq-")]  # never forwarded
            plan = GATEWAYS.plan(headers, family, ident.get("workspace"), request_id, profile=profile,
                                 post=self.command == "POST")
        except Exception as e:  # fail closed: never forwarded without a plan
            logger.warning("gateway plan failed: %s", type(e).__name__)
            plan = _gateway_upstream.Refused(503, "attribution_unavailable")
        if isinstance(plan, _gateway_upstream.Refused):
            return self._refuse(trace, family, plan.status, plan.reason, workspace=ident.get("workspace"),
                                token_id=ident.get("credential_id"))
        return plan

    def _scope(self, trace, family, headers, res):
        """C3 v3: (project, conversation) of a token request, or None after a refusal. An empty or absent header is
        no header: the project is then the caller's personal project. Every project the caller may not enter (made-up
        id, another workspace, not a member, someone's personal project) is one refusal with one body; only an
        archived project the caller could enter says so."""
        conv_values = [v for k, v in headers if k.lower() == "x-cc-conversation"]
        proj_values = [v for k, v in headers if k.lower() == "x-cc-project"]
        convs = {v.strip() for v in conv_values if v.strip()}
        projs = {v.strip() for v in proj_values if v.strip()}
        conv = next(iter(convs)) if len(convs) == 1 else ""
        if len(convs) > 1 or (conv and not _project_store.CONVERSATION_RE.fullmatch(conv)):
            return self._refuse(trace, family, 400, "invalid_conversation", workspace=res.workspace,
                                token_id=res.credential_id)
        if len(projs) > 1:
            return self._refuse(trace, family, 403, "project_not_permitted", workspace=res.workspace,
                                token_id=res.credential_id)
        if not res.workspace:  # fail closed: a token without a workspace is never attributed
            return self._refuse(trace, family, 503, "attribution_unavailable", workspace=res.workspace,
                                token_id=res.credential_id)
        try:
            project = next(iter(projs)) if projs else IDENTITY.personal_project(res.workspace, res.principal_id)
            snap = IDENTITY.project_snapshot()
            # a token works in its own workspace only: the core answers unknown_project for a project of any other
            # workspace, an org admin included
            decision = _catalog.prj_enter(snap, res.principal, project, within=res.workspace)
        except Exception as e:  # fail closed: never forwarded unattributed
            logger.warning("project scope failed: %s", type(e).__name__)
            return self._refuse(trace, family, 503, "attribution_unavailable", workspace=res.workspace,
                                token_id=res.credential_id)
        if not decision.get("allowed"):
            reason = "project_archived" if decision.get("reason") == "project_archived" else "project_not_permitted"
            return self._refuse(trace, family, 403, reason, workspace=res.workspace, token_id=res.credential_id)
        return project, conv

    def _identified(self, trace, ident, how, forward=None):
        _set_request_identity(ident)
        if trace is None:
            return
        trace.identity = ident  # raw ids in memory (attribution, policy); the stored step carries what privacy_stage stores
        ws = ident["workspace"] or _privacy_mode.WS_DEFAULT
        principal = _privacy_stage.person(None, ws, ident["principal"]) if ident["principal"] else ident["principal"]
        chain = _privacy_stage.people(None, ws, ident["chain"])
        credential = (_privacy_stage.credential(None, ws, ident["credential_id"])
                      if ident["credential_id"] else ident["credential_id"])
        detail = {"workspace_id": ident["workspace"], "principal_id": principal,
                  "chain": chain, "credential_id": credential,
                  "unattributed": ident["unattributed"]}
        if isinstance(forward, _gateway_upstream.Forward):  # G26: the identify step names the outbound gateway
            detail["gateway"] = {"gateway_id": forward.gateway_id, "mode": forward.mode}
        inbound = ident.get("gateway_inbound")
        if inbound:  # G26: ... and the inbound one (its identity mode; relay_of when a verified hop marker came)
            detail["inbound_gateway"] = {"gateway_id": inbound.get("gateway_id"), "mode": inbound.get("mode"),
                                         "relay_of": inbound.get("relay_of")}
        delegated = ident.get("delegation")
        if delegated:  # AG8: the ticket's task and depth (ids only; never the ticket)
            detail["delegation"] = {"task": delegated.get("task"), "depth": delegated.get("depth"),
                                    "agent": delegated.get("agent")}
        note = (f"unattributed request flagged: workspace {ident['workspace']}" if how == "unattributed" else
                f"local attribution ({how[6:]}): workspace {ident['workspace']}" if how.startswith("local_") else
                f"token {credential}: workspace {ident['workspace']}, principal {principal}")
        trace.step("attribution", "passed", note, detail=detail)

    def _request_id(self):
        """This request's id: the trace's, else one made now; the same id is in the error body, the X-Request-Id
        header and (for a public error) x-cc-request-id."""
        rid = getattr(self, "_cc_request_id", None)
        if not rid:
            rid = self._cc_request_id = _ingress.new_request_id()
        return rid

    def _refuse(self, trace, family, status, reason, workspace=None, token_id=None, counted=False):
        """Answer a refusal in the client's shape (429 adds Retry-After: 60), record the attribution step and a
        cc_auth_events count. Nothing is forwarded. Returns None."""
        if not counted:
            _count_outcome(reason)
        if IDENTITY is not None:
            IDENTITY.record(reason, workspace, token_id)
        if trace is not None:
            trace.step("attribution", "blocked", f"refused: {reason}",
                       detail={"reason": reason, "status": status, "workspace_id": workspace,
                               "credential_id": token_id})
            trace.mark("done")
        rid = self._request_id()
        payload = json.dumps(_refusal_payload(family, reason, status, None, rid)).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Request-Id", rid)
            if status == 429:
                self.send_header("Retry-After", "60")
            if _ingress.unread_length(self.headers) != 0:  # answered before the body is read (hardening D1)
                self.send_header("Connection", "close")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except Exception:
            pass  # client already went away
        return None

    def _run_in_workspace(self, trace, data, ident, path, run_key=None):
        """False (refusal sent) when this request's run, or the run it links to, is already attributed to another
        workspace than the caller's: a client cannot add to another workspace's run by choosing its session id.
        The run is resolved without counting (the counted resolve follows only when the request is allowed)."""
        if IDENTITY is None:
            return True
        family = _path_family(path)
        try:
            key, is_main = run_key or _run_key(data, path, self.headers.items(), ident["workspace"])
            key = _run_conv(self._state_scope(), key, ident)  # the same scoped key the counted resolve uses
            probe = data
            if _is_responses_create(path):  # the tracker reads chat-shaped messages (RA37)
                probe = {"model": data.get("model"), "messages": responses_run_view(data)["messages"],
                         "metadata": data.get("metadata")}
            run_ctx = run_identity.resolve(self.headers.items(), probe, key, count=False, is_main=is_main,
                                           workspace=ident["workspace"])
            run_ctx = _delegated_parent(run_ctx, ident)
        except Exception:
            return True  # no run: the counted resolve records the failure and links nothing
        try:
            owners = IDENTITY.run_owners([run_ctx.run_id, run_ctx.parent_run_id])
        except Exception as e:
            logger.warning("run attribution lookup failed: %s", type(e).__name__)
            self._refuse(trace, family, 503, "attribution_unavailable", workspace=ident["workspace"])
            return False
        if any(ws != ident["workspace"] for ws in owners.values()):
            self._refuse(trace, family, 403, "run_in_another_workspace", workspace=ident["workspace"],
                         token_id=ident["credential_id"])
            return False
        return True

    def _debug_hold(self, trace, data, body, ident, run_ctx, conv, usage_meta, decision):
        """Debug mode (spec section 6): ask the core whether this request may leave; if it is held, wait here (this
        connection stays open, nothing is in flight) for the core's release. True: forward. False: refused (the
        client has its answer). Fail closed: any problem refuses the request."""
        try:
            root = (run_ctx.parent_run_id or run_ctx.run_id) if run_ctx is not None else (conv or "")
            sub = run_ctx is not None and bool(run_ctx.parent_run_id)
            policy = getattr(trace, "policy", None) if isinstance(getattr(trace, "policy", None), dict) else {}
            findings = list(getattr(decision, "findings", None) or [])
            content = None
            if STORE_CONTENT and _client_limits(trace)["store_content"] and isinstance(data, dict):  # + profile (4b)
                content = protect_text(_debug_user_text(data.get("messages", [])))[:2000]
            facts = _debug_mode.facts_from_request(
                run_id=run_ctx.run_id if run_ctx is not None else "", session=str(root), is_subagent=sub,
                agent=str(getattr(run_ctx, "agent_type", "") or "") if sub else "", model=str(data.get("model") or ""),
                client=str(policy.get("client") or ""), turn=run_ctx.turn_seq if run_ctx is not None else 0,
                bytes_original=int(usage_meta.get("request_bytes_original") or len(body)), bytes_sent=len(body),
                data=data, guard_verdict="warn" if findings else "ok",
                guard_rules=[getattr(f, "kind", "") for f in findings], body_hash=hashlib.sha256(body).hexdigest()[:16],
                content=content)
            ctx = {"owner": (ident or {}).get("principal") or "", "workspace": (ident or {}).get("workspace") or "ws_default",
                   "namespace": self._debug_namespace(ident, run_ctx)}
            admission = DEBUG.admit(facts, ctx)
            if admission["decision"] == "reject":
                _trace_safe(trace, "debug_hold", pipeline_steps.debug_hold_step, trace, admission.get("trace"))
            if admission["decision"] == "hold":
                logger.info("Debug mode: request %s held (%s)", admission["id"], admission["reason"]["kind"])
                t_hold = time.monotonic()
                release = DEBUG.wait(admission["id"])
                _record_debug_hold(trace, run_ctx, time.monotonic() - t_hold, release.get("action"))
                _trace_safe(trace, "debug_hold", pipeline_steps.debug_hold_step, trace, release.get("trace"))
                admission = ({"decision": "pass"} if release.get("action") == "forward" else
                             {"decision": "reject", "code": release.get("code"), "message": release.get("message")})
        except BaseException as e:  # a pyo3 PanicException is a BaseException
            if not _recoverable(e):
                raise
            logger.warning("debug mode failed, request refused: %s", type(e).__name__)
            admission = {"decision": "reject", "code": "debug_engine_error",
                         "message": "AgentQila debug mode failed on this request, so it was refused."}
        if admission["decision"] == "pass":
            return True
        self._send_guard_block(trace, conv, admission.get("message") or "refused by debug mode", "debug")
        return False

    def _debug_namespace(self, ident, run_ctx):
        """The namespace of the request's run (shared mode: cc-catalog's rule via the run assignment table); empty when
        unknown, which the core treats as the organization (stricter)."""
        if ident is None or IDENTITY is None or run_ctx is None:
            return ""
        try:
            from context_compiler import catalog_store
            with IDENTITY.pool.connection(timeout=2) as conn:
                return catalog_store.namespace_of_run(conn, run_ctx.parent_run_id or run_ctx.run_id)
        except Exception as e:
            logger.warning("debug mode: run namespace lookup failed: %s", type(e).__name__)
            return ""

    def _debug_caller(self):
        """Who is calling a /v1/debug endpoint: `{"actor", "workspace", "chain"}`, or None after the refusal has been
        sent. Shared mode: a workspace token (the same resolver as any request). Local mode: loopback only."""
        if INSTALL_MODE == "shared":
            if IDENTITY is None:
                self._send_json(503, {"error": "attribution_unavailable"})
                return None
            try:
                res = IDENTITY.resolve(self.headers.items(), self.client_address[0] if self.client_address else "")
            except Exception as e:
                logger.warning("debug caller resolution failed: %s", type(e).__name__)
                self._send_json(503, {"error": "attribution_unavailable"})
                return None
            if isinstance(res, _identity.Refusal):
                self._send_json(res.status, {"error": res.reason})
                return None
            try:
                chain = (TOOL_ACCESS._chain([str(p) for p in res.chain], res.role) if TOOL_ACCESS is not None
                         else [res.principal])
            except Exception as e:
                logger.warning("debug caller chain failed: %s", type(e).__name__)
                self._send_json(503, {"error": "attribution_unavailable"})
                return None
            return {"actor": res.principal_id, "workspace": res.workspace, "chain": chain}
        if not self._loopback():
            return None
        return _debug_mode.local_caller()

    def _handle_debug(self, method):
        """/v1/debug/breakpoints (GET, POST), /v1/debug/paused (GET) and /v1/debug/paused/{id}/{continue|step|reject|
        stop} (POST). Always answered here, never forwarded; 404 when debug mode is off."""
        route = urllib.parse.urlsplit(self.path)
        parts = [p for p in route.path.split("/") if p]  # ["v1", "debug", ...]
        query = urllib.parse.parse_qs(route.query)
        body = None
        _debug_sync()
        if DEBUG is None:
            self._send_json(404, {"error": "debug_mode_off"})
            return self._drain_unread()
        caller = self._debug_caller()  # headers only (hardening D1): the body is read once the caller is known
        if caller is None:
            return self._drain_unread()
        if method == "POST":
            try:
                raw = _read_body(self.headers, self.rfile, sock=getattr(self, "connection", None))
            except _BodyError as e:
                return self._send_body_error(e)
            try:
                body = json.loads(raw) if raw else {}
            except ValueError:
                body = None
        try:
            if parts == ["v1", "debug", "breakpoints"] and method == "GET":
                status, out = DEBUG.get_breakpoints(caller)
            elif parts == ["v1", "debug", "breakpoints"] and method == "POST":
                status, out = DEBUG.set_breakpoints(body, caller)
            elif parts == ["v1", "debug", "paused"] and method == "GET":
                status, out = DEBUG.paused(caller, content=query.get("content") == ["1"])
            elif len(parts) == 5 and parts[:3] == ["v1", "debug", "paused"] and method == "POST":
                status, out = DEBUG.resolve(parts[3], parts[4], caller)
            else:
                status, out = 404, {"error": "not_found"}
        except BaseException as e:
            if not _recoverable(e):
                raise
            logger.warning("debug endpoint failed: %s", type(e).__name__)
            status, out = 500, {"error": "engine_error"}
        return self._send_json(status, out)

    def _send_quota_refusal(self, trace, conv, path, q, message):
        """A workspace quota refusal (builtin.workspace_quota; `q` its answer, `message` its text): HTTP 429
        `workspace_quota` with Retry-After (the window's end for requests per minute, 1 s for streams), in the client's
        error shape."""
        retry = q.get("retry_after")
        retry = int(retry) if isinstance(retry, int) and retry > 0 else 1
        self._send_refusal(_path_family(path), 429, QUOTA_KIND, message=message, retry_after=str(retry))
        trace.mark("done")
        logger.info("Workspace quota refused a request (%s, retry after %d s)", q.get("quota"), retry)

    def _send_cache_miss_block(self, trace, conv, o):
        """The cache-miss guard's block: HTTP 409 `cache_miss_cost` with the cause and the estimate, no content. The
        caller retries with X-CC-Confirm-Cache-Miss: 1."""
        rid = self._request_id()
        payload = json.dumps({"type": "error", "error": {
            "type": "invalid_request_error", "code": cache_guard_mod.BLOCK_CODE, "message": o.get("message") or "",
            "request_id": rid, "cause": o.get("cause"), "est_usd": o.get("est_usd"), "prefix_tokens": o.get("prefix_tokens"),
            "confirm_header": cache_guard_mod.CONFIRM_HEADER + ": 1"}}).encode()
        self.send_response(cache_guard_mod.BLOCK_STATUS)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Request-Id", rid)
        self.send_header("x-should-retry", "false")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
        trace.mark("done")
        logger.info("Cache guard blocked a request (%s)", o.get("cause"))

    def _send_guard_block(self, trace, conv, message, kind, family="anthropic"):
        """A guard block: HTTP 400 invalid_request_error that the SDKs do not retry (in the OpenAI shape for an OpenAI
        client)."""
        rid = self._request_id()
        payload = _guard_block_body(message, family, "content_moderation" if kind == "moderation" else "runaway_guard", rid)
        self.send_response(400)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Request-Id", rid)
        self.send_header("x-should-retry", "false")  # the Anthropic SDKs honour it: no automatic resend
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
        trace.mark("done")
        logger.info("Guard blocked a request (%s)", kind)

    def _relay_stream(self, response, start, context_text="", task_text="", tool_calls_json="[]", allowed_tools=None, vault=None, conv="", usage_meta=None, trace=None, on_secrets=None,
                      on_tool_use=None, on_tool_issued=None, on_tool_input=None, tool_gate=None, reply_headers=None,
                      openai_chat=False, responses=False, on_response_id=None, on_response_done=None, on_injection=None):
        """Send an SSE response to the client as it arrives, scanning it on the way. `reply_headers`: the headers
        the client may see (the gateway reply filter's answer), else the upstream's."""
        sse = any(k.lower() == "content-type" and "text/event-stream" in str(v).lower()
                  for k, v in (response.getheaders() or ()))
        observer = StreamObserver(
            track_completion=sse,  # a provider that ignored stream: true and sent JSON is not an unfinished stream
            t0=start, context=context_text, task=task_text,
            agent_id=getattr(cc, "agent_id", "claude-code"),
            tool_calls_json=tool_calls_json, allowed_tools=allowed_tools,
            vault=vault, usage_meta=usage_meta, trace=trace, on_secrets=on_secrets,
            on_tool_use=on_tool_use, on_tool_issued=on_tool_issued, on_tool_input=on_tool_input,
            moderation=_reply_moderator(), tool_gate=tool_gate, openai_chat=openai_chat, responses=responses,
            on_response_id=on_response_id, on_response_done=on_response_done, on_injection=on_injection,
        )
        self.send_response(response.status)
        for key, value in (response.getheaders() if reply_headers is None else reply_headers):
            if key.lower() not in HOP_HEADERS:
                self.send_header(key, value)
        self.send_header("Connection", "close")
        self.end_headers()
        # Entered in the stream book once the headers are out: a stopping proxy ends the stream with an error event
        # in this family's format instead of cutting it (every write below goes through the stream's lock).
        out_stream = STREAMS.open(self.wfile, "responses" if responses else "openai" if openai_chat
                                  else _path_family(self.path)) if sse else None
        client = out_stream if out_stream is not None else self.wfile
        # Auto workflow capture counts: response bytes summed per chunk (an int add), only for a captured request.
        wf_count = trace is not None and getattr(trace, "workflow_capture", None) is not None
        try:
            try:
                while True:
                    _arm_upstream(response, "idle")  # hardening H5: idle budget per read, overall deadline
                    chunk = response.read1(8192)
                    if not chunk:
                        if response.length:  # ended before its Content-Length: an interrupted stream, not a finished one
                            raise http.client.IncompleteRead(b"", response.length)
                        break
                    if wf_count:
                        trace.workflow_response_bytes += len(chunk)
                    if _ingress.client_gone(getattr(self, "connection", None)):  # hardening H6: within one read
                        gone = ConnectionAbortedError("client disconnected")
                        gone._cc_client = True
                        raise gone
                    if trace is not None:
                        trace.mark("first_byte")  # first SSE bytes from upstream
                    out = observer.feed(chunk)
                    if out:
                        _client_write(client, out)
                    if observer.aborted:  # CT13: the stream was ended with the marker; nothing more is read
                        observer._end_completion("policy_block")  # D5: blocked by the proxy, not cut short
                        response.close()
                        break
                if trace is not None:
                    trace.mark("last_byte")
                tail = observer.finish()
                if tail:
                    _client_write(client, tail)
                if _diag_of(trace) is not None:
                    trace.resp_diag.emit()
                if trace is not None:
                    trace.mark("done")
                    # D14: a stream succeeds only when complete (never from the HTTP status alone)
                    # D14 as revised by the deep review: a tracked stream succeeds only when complete; with no
                    # tracker (an old core, or a non-SSE body) the completion is unknown and success is the status
                    trace.response_ok = response.status < 400 and (observer._completion is None
                                                                   or observer.completion == "complete")
            except _proxy_drain.ProxyGoingAway:
                # The proxy is stopping: the client was already sent the error event (never another byte after it)
                logger.info("Stream ended: the proxy is shutting down")
                self.close_connection = True
                _close_upstream(response)
                if trace is not None:
                    trace.timing_flags["interrupted"] = True
                    trace.mark("last_byte")
                    trace.mark("done")
                observer.interrupted("eof")
            except Exception as e:
                # Headers are already sent, so a 502 can no longer be returned
                logger.warning(f"Stream interrupted: {e}")
                self.close_connection = True  # the client's stream ends here (no invented terminal event)
                timed_out = isinstance(e, (socket.timeout, TimeoutError))
                client_gone = isinstance(e, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)) and                     getattr(e, "_cc_client", False)
                if timed_out or client_gone:
                    _close_upstream(response)  # hardening H5 / H6: never read on, never left open
                if trace is not None and timed_out:
                    trace.timing_flags["upstream_timeout"] = (
                        "deadline" if isinstance(e, _upstream_deadline.DeadlineExpired) else "idle_timeout")
                if trace is not None and client_gone:
                    trace.timing_flags["client_gone"] = True
                if trace is not None:  # record what was measured up to the break
                    trace.timing_flags["interrupted"] = True
                    trace.mark("last_byte")
                    trace.mark("done")
                if _diag_of(trace) is not None:
                    trace.resp_diag.emit("stream_interrupted")
                # H7: an upstream reset or short read before the terminal event is eof (incomplete), not failed
                observer.interrupted("client_disconnect" if client_gone else
                                     ("deadline" if isinstance(e, _upstream_deadline.DeadlineExpired)
                                      else "idle_timeout") if timed_out else
                                     "eof" if isinstance(e, (OSError, http.client.IncompleteRead)) else "upstream_error")
        finally:
            STREAMS.close(out_stream)
            # The run's end is refreshed by the caller's single cleanup point (_do_post_admitted) once this stream
            # has finished or been interrupted, never right after the request was forwarded.

    def _refuse_stored_body(self):
        """A GET or DELETE on a Responses / Conversations route carries no body (C3 R4 Task 13 follow-up, as the
        embedded runtime): one that does is refused 400 `invalid_body` and never forwarded (a DELETE used to forward
        its body unscanned). True when refused (answered)."""
        if self.headers.get("Content-Length") in (None, "0") and self.headers.get("Transfer-Encoding") is None:
            return False
        try:
            body = _read_body(self.headers, self.rfile, sock=getattr(self, "connection", None))
        except _BodyError as e:
            self._send_body_error(e)
            return True
        self._stored_body = body  # consumed: the DELETE that follows reuses it (never reads twice)
        if (body or b"").strip() in (b"", b"{}"):
            return False
        self._send_refusal("openai", 400, "invalid_body")
        return True

    def _drain_unread(self):
        """After an answer sent before the request body was read (hardening Task 2): close the connection (the rest of
        the body is never parsed as a next request), read and discard a bounded part of the body and half-close, so a
        Windows client reads the answer instead of a reset. Nothing to do for a request without a body."""
        remaining = _ingress.unread_length(self.headers)
        if remaining == 0:
            return None
        self.close_connection = True
        self._cc_drained = True
        _ingress.drain(self.rfile, getattr(self, "connection", None), remaining)
        return None

    def _send_public_error(self, kind, retry_after=None):
        """The proxy's own error in the public shape (D9): fixed code and text, `x-cc-request-id`, connection closed."""
        status, headers, payload = _ingress.error_response(kind, getattr(self, "_cc_request_id", None), retry_after)
        self.close_connection = True
        try:
            self.send_response(status)
            for k, v in headers:
                self.send_header(k, v)
                if k.lower() == "x-cc-request-id":
                    self.send_header("X-Request-Id", v)
            self.end_headers()
            self.wfile.write(payload)
        except Exception:
            pass  # client already went away

    def _send_upstream_timeout(self, e, conn, trace=None):
        """hardening Task 5: a connect / header / overall timeout is answered in the public shape (D9:
        upstream_unreachable 502, upstream_header_timeout 504, upstream_deadline 504) and the upstream closed. True
        when answered; other failures keep the caller's answer."""
        kind = _upstream_deadline.failure_kind(e, getattr(conn, "_cc_deadline", None))
        if kind is None:
            return False
        if trace is not None:
            trace.timing_flags["upstream_timeout"] = kind
        try:
            conn.close()
        except Exception:
            pass
        self._send_public_error(kind)
        return True

    def _send_body_error(self, e):
        """A request body the proxy could not read: answered, never forwarded, and the connection closed (what is
        left of the body is never read as a next request; a bounded part is drained first). 413 / 408 in the public
        shape (D9), 400 / 411 as before."""
        self.close_connection = True
        if e.code:
            self._send_public_error(e.code)
            return self._drain_unread()
        try:
            rid = self._request_id()
            payload = json.dumps({"error": {"type": "invalid_request_error", "code": "length_required" if e.status == 411 else "invalid_body",
                                            "message": f"AgentQila: {e}", "request_id": rid}}).encode()
            self.send_response(e.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Request-Id", rid)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
        except Exception:
            pass  # client already went away
        return self._drain_unread()

    def _send_error(self, kind, exc=None):
        """hardening Task 9 (D9, H9): the proxy's own upstream failure in the public shape (fixed code and text,
        request id); the exception's detail goes to the proxy log only, under the same request id."""
        rid = getattr(self, "_cc_request_id", None) or _ingress.new_request_id()
        self._cc_request_id = rid
        logger.warning("proxy_error %s %s %s", rid, kind, repr(exc) if exc is not None else "-")
        if getattr(self, "_seen_status", 0):  # the status line is already out: only close (never a second one)
            self.close_connection = True
            return
        self._send_public_error(kind)

    def _refuse_misconfigured(self):
        """C3 R3 SO27: a replica answers every proxied request 503 `replica_not_ready` until its first shared tick
        has confirmed key agreement, and 503 `replica_misconfigured` while its keys differ from the oldest live
        replica's (fail closed: it would mint what no other replica can read). True when refused."""
        code = READY.refusal() if READY is not None else None
        if code is None:
            return False
        self._send_refusal(_path_family(self.path), 503, code,
                           retry_after="1" if code == _scale.REFUSE_NOT_READY else "5", close=True)
        self._drain_unread()  # bounded, so the reply is read cleanly (never the whole body)
        return True

    def _refuse_unsupported_upstream(self):
        """The upstream decision, before the request body is read for any purpose; nothing is sent upstream when
        refused (400). True when refused.

        Without CC_UPSTREAMS_FILE: CC_UPSTREAM is not a supported provider (profile registry). With one (plan
        2026-11-08): the request is routed here, route(path family, client profile) against the allow-list (the
        core's rule); a refused route, an absolute-URI request line (never read as a host) or a client credential
        shaped for the other provider is refused. Either way a protocol upgrade (WebSocket, h2c) is refused
        `unsupported_transport`: the proxy relays HTTP and SSE only, and a frame stream would pass ungoverned."""
        self._cc_up = self._cc_route = None
        self._cc_application_identity = None
        self._cc_application = None
        self._cc_probe = None
        self._cc_refusal_status = 400
        code, message = None, None
        upgrade = [u for u in (self.headers.get_all("Upgrade") or []) if u.strip()]  # an empty value: no upgrade
        if upgrade and not all(t.strip().lower() == "h2c" for u in upgrade for t in u.split(",") if t.strip()):
            # h2c alone is ignored as before (Upgrade and HTTP2-Settings are hop-by-hop: stripped, HTTP/1.1 served)
            code = "unsupported_transport"
            message = ("AgentQila: unsupported_transport (protocol upgrades such as WebSocket are not supported; "
                       "use HTTP with server-sent events)")
        elif UPSTREAMS is None:
            code, message = UPSTREAM_REFUSAL, UPSTREAM_REFUSAL_MESSAGE
            if code is None and _is_gemini_route(self.path):
                # P1: the proxy does not govern the Gemini wire API yet (the embedded runtime does,
                # `rt.wrap(genai.Client)`): such a route is refused here, never forwarded ungoverned to a host the
                # profile table now lists
                code = "unsupported_path"
        elif not self.path.startswith("/") or _is_gemini_route(self.path):
            code = "unsupported_path"
        else:
            application_profile = None
            if INSTALL_MODE == 'shared' and _identity.presented_tokens(self.headers.items()):
                try:
                    resolved = IDENTITY.resolve(self.headers.items(), self.client_address[0] if self.client_address else '')
                    if isinstance(resolved, _identity.Refusal):
                        self._send_refusal(_path_family(self.path), resolved.status, resolved.reason, close=True)
                        self._drain_unread()
                        return True
                    self._cc_application_identity = resolved
                    from context_compiler import application_store
                    with IDENTITY.pool.connection(timeout=2.0) as application_conn:  # the credential's database
                        application = application_store.resolve(application_conn, resolved.workspace, resolved.principal_id)
                        application_conn.rollback()
                    self._cc_application = (application,)  # _identify reuses it with the identity (one lookup each)
                    if application is not None:
                        application_profile = application['client_profile']
                except Exception:
                    self._send_refusal(_path_family(self.path), 503, 'application_unavailable', close=True)
                    self._drain_unread()
                    return True
            route = UPSTREAMS.route(self.path, self.headers.get("User-Agent", "") or "", application_profile) if application_profile else UPSTREAMS.route(self.path, self.headers.get("User-Agent", "") or "")
            if route.refusal is not None:
                code, message = route.refusal, route.message
            else:
                code, message, status = self._auth_refusal(route)
                if code is None and GATEWAYS is not None:
                    # shared mode, per request (plan 2026-11-08 re-review): a row on a registered gateway's host never
                    # receives AQ's install keys, also for a gateway registered after start; an unreadable registry
                    # refuses this request only (503), never the row for the life of the process
                    gcode = _gateway_row_refusal(route.upstream, GATEWAYS)
                    if gcode is not None:
                        status = 400 if gcode == "gateway_host" else 503
                        self._cc_refusal, self._cc_refusal_status = gcode, status
                        self._send_refusal(_path_family(self.path), status, gcode, close=True,
                                           retry_after="5" if status == 503 else None)
                        self._drain_unread()
                        return True
                if code is None and CIRCUIT_FAILURES:
                    verdict, wait = _breaker(route.upstream).admit(time.monotonic())
                    if verdict == "probe":  # handed back (release) if this request never reaches the upstream
                        self._cc_probe = (_breaker(route.upstream), wait)  # `wait` is the probe's token here
                    if verdict == "no":  # fast, never tried against another upstream
                        self._cc_refusal, self._cc_refusal_status = "upstream_unavailable", 503
                        self._send_public_error("upstream_unavailable", retry_after=max(1, int(-(-wait // 1))))
                        self._drain_unread()
                        return True
                if code is None:
                    self._cc_up, self._cc_route = route.upstream, route
                elif status != 400:
                    self._cc_refusal, self._cc_refusal_status = code, status
                    self._send_refusal(_path_family(self.path), status, code, message=message, close=True)
                    self._drain_unread()
                    return True
        self._cc_refusal = code
        if code is None:
            return False
        self._send_refusal(_path_family(self.path), 400, code, message=message, close=True)
        self._drain_unread()  # bounded, so the reply is read cleanly
        return True

    def _auth_refusal(self, route):
        """The profile's `auth` against the routed upstream (plan 2026-11-08 S3), from the headers alone: (code,
        message, status) of a refusal, or (None, None, None). A request carrying a AQ token keeps the token rules.
        passthrough: a client credential shaped for the other provider is never forwarded (400). proxy_key / ref:
        the routed upstream must hold that key (503 otherwise; the client's credential is never sent instead)."""
        mode = route.auth or "passthrough"
        account = getattr(route.upstream, "account_backend", False)
        if _identity.presented_tokens(self.headers.items()):
            if account:  # S8: token mode injects install keys; an account backend never takes one (D5 open)
                return ("auth_not_supported", "AgentQila: auth_not_supported (an account backend such as "
                        "ChatGPT takes the client's own sign-in only)", 400)
            # S8: token mode skips the passthrough credential scan below, but the account header names a ChatGPT
            # account and must still never leave for a row that is not an account backend
            for k, v in self.headers.items():
                if k.lower() == "chatgpt-account-id" and _upstream_routes.credential_refused(
                        route.upstream.id, route.family, k, str(v)):
                    return ("credential_provider_mismatch", "AgentQila: credential_provider_mismatch (the "
                            "credential sent is another provider's; it is never forwarded)", 400)
            return None, None, None
        if mode == "passthrough":
            for k, v in self.headers.items():
                if (isinstance(v, str) and not _TOKEN_SHAPED.search(v)
                        and _upstream_routes.credential_refused(route.upstream.id, route.family, k, v)):
                    return ("credential_provider_mismatch", "AgentQila: credential_provider_mismatch (the "
                            "credential sent is another provider's; it is never forwarded)", 400)
            if account and not any(k.lower() == "authorization" and v.lower().startswith("bearer ")
                                   and v[7:].strip() for k, v in self.headers.items()):
                # S8: no install key exists for an account backend; nothing is sent without the client's sign-in
                return ("client_credential_required", "AgentQila: client_credential_required (sign in "
                        "to the account in the client; the proxy holds no credential for this upstream)", 401)
            return None, None, None
        if mode == "proxy_key":
            if not _row_provider_key(route.upstream):  # env/row key or a console-stored one (connect flow)
                return "provider_key_missing", None, 503
            return None, None, None
        name = mode[4:] if mode.startswith("ref:") else ""
        if not name or not route.upstream.refs.get(name):
            return "credential_ref_unavailable", None, 503
        return None, None, None

    def _up(self):
        """This request's routed upstream (a table row), or the single CC_UPSTREAM without a table."""
        return getattr(self, "_cc_up", None) or LEGACY_UPSTREAM

    def _open_upstream(self):
        up = self._up()
        conn = _connect() if up is LEGACY_UPSTREAM else _connect(up)
        if up is not LEGACY_UPSTREAM:
            conn._cc_breaker, conn._cc_up_id = _breaker(up), up.id
            self._cc_probe = None  # reaching the upstream: the connect / reply decides the probe
        # a 304, or any 3xx to the client's own conditional request, is the client's to read: relayed untouched
        conn._cc_conditional = self.command in ("GET", "HEAD") and any(k.lower().startswith("if-")
                                                                        for k in self.headers.keys())
        return conn

    def _state_scope(self):
        """The state-key scope of this request (core rule): "" without a table and for the anthropic row."""
        up = self._up()
        if up is LEGACY_UPSTREAM:
            return ""
        route = getattr(self, "_cc_route", None)
        return _core.upstreams_state_scope((route.family if route is not None else None) or "", up.id, up.host)

    def _upstream_wire(self):
        """The routed upstream's wire API (`anthropic`, `openai`, ...): attachment ids are scoped to it."""
        up = self._up()
        return _upstream_provider(UPSTREAM) if up is LEGACY_UPSTREAM else up.wire

    def _apply_upstream_auth(self, headers):
        """A table-routed request without a AQ token (plan 2026-11-08 S3), by the profile's `auth`: passthrough (and
        null) sends the client's own provider credential to the routed upstream as sent, or without one that
        upstream's install key; proxy_key / ref:<name> drop the client's credential headers and set the routed
        upstream's install key / its `refs.<name>` key (presence checked before the body was read). Never another
        upstream's key. `headers` is changed in place."""
        up = self._up()
        if up is LEGACY_UPSTREAM:
            return headers
        route = getattr(self, "_cc_route", None)
        mode = (route.auth if route is not None else None) or "passthrough"
        if mode == "passthrough":
            if not any(k.lower() in ("authorization", "x-api-key") for k in headers):
                own = _row_provider_key(up)
                if own:
                    name, value = up.credential(own)
                    headers[name] = value
            return headers
        key = _row_provider_key(up) if mode == "proxy_key" else up.refs.get(mode[4:] if mode.startswith("ref:") else "", "")
        for k in [k for k in headers if k.lower() in _CLIENT_CREDENTIAL_HEADERS]:
            del headers[k]
        if key:
            name, value = up.credential(key)
            headers[name] = value
        return headers

    def _handle_ready(self):
        """GET /__cc_ready (SO28): 200 when this replica is ready, else 503 with the failing checks (codes only).
        Local mode: always 200 (one process, nothing to agree with)."""
        core_bad = _core_unavailable()
        table_bad = ["upstreams_file_invalid"] if UPSTREAMS is not None and not UPSTREAMS.ok else []
        if READY is None:
            checks = (["core_unavailable"] if core_bad else []) + table_bad
            return self._send_json(503 if checks else 200, {"ready": not checks, "checks": checks})
        if not _policy_loaded():
            _policy_loaded(load=True)
        checks = READY.checks() + (["core_unavailable"] if core_bad else []) + table_bad
        self._send_json(503 if checks else 200, {"ready": not checks, "checks": checks})

    def _handle_live(self):
        """GET /__cc_live: the process is up and answering (an orchestrator's liveness probe). Nothing else is
        checked: a database or key problem must take a replica out of rotation (/__cc_ready), not restart it."""
        self._send_json(200, {"live": True})

    def _handle_a2a_jwks(self):
        """GET /.well-known/cc-a2a-jwks.json (C3 R4 AG9): the public key that signs this install's delegation
        assertions and republished agent cards, as a JWK set (public by nature; no credential). Shared mode only (404
        a2a_gateway_shared_only); 503 a2a_not_configured without a usable CC_A2A_SIGNING_KEY."""
        if INSTALL_MODE != "shared":
            return self._send_json(404, {"error": "a2a_gateway_shared_only"})
        key = A2A_SIGNING
        if key is None or not key.ready or not isinstance(key.jwk, dict):
            return self._send_json(503, {"error": "a2a_not_configured"})
        self._send_json(200, {"keys": [dict(key.jwk)]})

    def do_GET(self):
        if self._refuse_origin():
            return
        if WORKFORCE_PRIVATE:
            path = self.path.split("?", 1)[0]
            if path == "/__cc_ready":
                return self._handle_ready()
            if path == "/__cc_live":
                return self._handle_live()
            if path == "/__cc_status":
                self._send_json(200, _workforce_privacy.status())
            else:
                self._send_json(403, {"error": "workforce_profile_recording_disabled"})
            return
        self._cc_up = self._cc_route = None  # this request's route (set by _refuse_unsupported_upstream)
        self._cc_request_id = None  # this request's (a keep-alive handler serves several); set by a trace, else fresh
        INFLIGHT.enter()
        try:
            self._do_get()
        finally:
            self._release_probe()
            INFLIGHT.leave()

    def _do_get(self):
        route = urllib.parse.urlsplit(self.path)
        if route.path == "/__cc_ready":
            return self._handle_ready()
        if route.path == "/__cc_live":
            return self._handle_live()
        if route.path == "/__cc_shutdown":
            return self._handle_shutdown(urllib.parse.parse_qs(route.query))
        if route.path == "/__cc_status":
            return self._handle_status(urllib.parse.parse_qs(route.query))
        if route.path == "/__cc_metrics":
            return self._handle_metrics()
        if route.path == "/__cc_whoami":
            return self._handle_whoami()
        if route.path == A2A_JWKS_PATH:
            return self._handle_a2a_jwks()
        if self._refuse_misconfigured():
            return
        if route.path.startswith("/v1/debug/"):
            return self._handle_debug("GET")  # the proxy's own endpoints; never forwarded
        if _is_a2a_route(self.path):
            return self._a2a_entry("GET")
        if _is_mcp_route(self.path):
            return self._mcp_entry("GET")
        if self._refuse_unsupported_upstream():
            return
        if _RESPONSES_PATH.search(_normal_path(self.path)):
            if self._refuse_stored_body():
                return
            stored = _responses_route("GET", self.path) if not _responses_missing() else None
            if stored in ("retrieve", "input_items"):
                return self._stored_get(stored)
            if not _responses_missing() and _conversation_route_ok("GET", self.path):
                # Task 12: a conversation, its item list or one item: guarded like a stored response, never charged
                return self._stored_get("conversation_item" if _conversation_kind(self.path) == "item"
                                        else "conversation_items")
            if self._refuse_ungoverned_responses():
                return

        identified = self._identify(None, self.path)
        if identified is None:
            return self._drain_unread()  # refused before the body was read
        _set_request_identity(None)
        forward_base = identified[1]

        # Forward GET requests (for health checks etc)
        conn = None
        try:
            conn = self._open_upstream()
            up = self._up()
            if isinstance(forward_base, _gateway_upstream.Forward):  # the gateway plan (G4-G7), repeats kept
                _send_upstream(conn, "GET", self.path, None, [*forward_base.headers, ("Host", ANTHROPIC_API)])
            else:
                src = _forwardable(self.headers.items() if forward_base is None else forward_base.items())
                hop = _hop_names(src)
                headers = {k: v for k, v in src if k.lower() not in hop}
                headers["Host"] = up.host
                if forward_base is None and up is not LEGACY_UPSTREAM:
                    self._apply_upstream_auth(headers)
                conn.request("GET", up.target(self.path), headers=headers)
            response = conn.getresponse()
            resp_body = _read_upstream(response)

            self.send_response(response.status)
            for key, value in _reply_pairs(response, forward_base):
                if key.lower() not in HOP_HEADERS:
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            self.wfile.write(resp_body)
            conn.close()
        except Exception as e:
            if not self._send_upstream_timeout(e, conn):  # hardening Task 5: connect / header / deadline
                self._send_error(_upstream_deadline.public_kind(e, getattr(conn, "_cc_deadline", None)), e)

    def do_DELETE(self):
        if self._refuse_origin():
            return
        if WORKFORCE_PRIVATE:
            self._send_json(403, {"error": "workforce_profile_recording_disabled"})
            return
        self._cc_up = self._cc_route = None  # this request's route (set by _refuse_unsupported_upstream)
        self._cc_request_id = None  # this request's (a keep-alive handler serves several); set by a trace, else fresh
        INFLIGHT.enter()
        try:
            if not self._refuse_misconfigured():
                self._do_delete()
        finally:
            self._release_probe()
            INFLIGHT.leave()

    def _do_delete(self):
        """Forward a DELETE unchanged (the Files API deletes files this way) and relay the upstream answer. A 2xx on
        /v1/files/<id> also drops that file id's mapping in the attachment registry, so a later reference to it reads
        as unresolved."""
        self._stored_body = None  # this request's (a keep-alive handler serves several)
        if _is_a2a_route(self.path):
            return self._a2a_entry("DELETE")
        if _is_mcp_route(self.path):
            return self._mcp_entry("DELETE")
        if self._refuse_unsupported_upstream():
            return
        # RA16: a stored response's delete is forwarded (attribution only); the other Responses paths are refused
        if (not (_RESPONSES_PATH.search(_normal_path(self.path)) and not _responses_missing()
                 and (_responses_route("DELETE", self.path) == "delete" or _conversation_route_ok("DELETE", self.path)))
                and self._refuse_ungoverned_responses()):
            return
        if _RESPONSES_PATH.search(_normal_path(self.path)) and self._refuse_stored_body():
            return
        identified = self._identify(None, self.path)
        if identified is None:
            return self._drain_unread()  # refused before the body was read
        _set_request_identity(None)
        forward_base = identified[1]
        try:
            try:
                stored = getattr(self, "_stored_body", None)  # already read by _refuse_stored_body
                body = (stored if stored is not None else _read_body(self.headers, self.rfile, sock=getattr(self, "connection", None))) or None
            except _BodyError as e:
                self._send_body_error(e)
                return
            conn = self._open_upstream()
            up = self._up()
            if isinstance(forward_base, _gateway_upstream.Forward):  # the gateway plan (G4-G7), repeats kept
                extra = [("Content-Length", str(len(body)))] if body is not None else []
                _send_upstream(conn, "DELETE", self.path, body,
                               [*forward_base.headers, *extra, ("Host", ANTHROPIC_API)])
            else:
                chunked = self.headers.get("Transfer-Encoding") is not None
                src = _forwardable(self.headers.items() if forward_base is None else forward_base.items())
                hop = _hop_names(src) - {"content-length"}
                headers = {k: v for k, v in src
                           if k.lower() not in hop
                           and not (chunked and k.lower() in ("transfer-encoding", "content-length"))}
                if chunked and body is not None:
                    headers["Content-Length"] = str(len(body))
                headers["Host"] = up.host
                if forward_base is None and up is not LEGACY_UPSTREAM:
                    self._apply_upstream_auth(headers)
                conn.request("DELETE", up.target(self.path), body=body, headers=headers)
            response = conn.getresponse()
            resp_body = _read_upstream(response)
            if ATTACHMENTS is not None:
                ATTACHMENTS.forget_file(self.path, self.headers.items(), response.status, self._upstream_wire())
            self.send_response(response.status)
            for key, value in _reply_pairs(response, forward_base):
                if key.lower() not in HOP_HEADERS:
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            self.wfile.write(resp_body)
            conn.close()
        except BaseException as e:  # a pyo3 PanicException (the attachment registry) is a BaseException
            if not _recoverable(e):  # KeyboardInterrupt / SystemExit still stop the proxy
                raise
            if not self._send_upstream_timeout(e, locals().get("conn")):  # hardening Task 5
                self._send_error(_upstream_deadline.public_kind(e, None), e)

    # ── the MCP gateway (C3 R3): /mcp/<workspace>/<server> ──

    def _mcp_entry(self, verb):
        """GET / DELETE on an MCP route: the trace (attribution, gateway step, decision rows) as do_POST keeps it."""
        trace = TraceRecorder(agent_id=getattr(cc, "agent_id", ""), enabled=TRACE_ENABLED)
        _set_current_request(trace.request_id)
        try:
            self._mcp(trace, verb)
        finally:
            _set_request_identity(None)
            trace.mark("done")
            _set_current_request(None)
            if trace_writer is not None and (trace.enabled or getattr(trace, "tool_access", None)):
                _trace_safe(trace, "recording", _recording_steps, trace)
                trace_writer.submit(trace)

    def _mcp(self, trace, verb):
        """One MCP request. In order: the body capped at 4 MiB (413 `body_too_large`, refused before it is read); local
        mode 404 `mcp_gateway_shared_only` (nothing resolved); a path that is not /mcp/<workspace>/<server> 404
        `unknown_server`; an Origin not allowed 403 `origin_not_allowed`; the AQ token required and
        resolved as for LLM calls (failure limiter and auth events included; 401 / 429 / 503 with the resolver's
        reason); its workspace must be the path's (403 `workspace_mismatch`); the AQ credentials stripped; then the
        gateway answers (fixed codes; JSON-RPC refusals are HTTP 200). Fails closed."""
        t0 = time.perf_counter()
        self.close_connection = True
        body = b""
        if verb == "POST":  # read (capped) before any answer: a client still sending would see a reset
            try:
                body = _read_body(self.headers, self.rfile, sock=getattr(self, "connection", None), limit=_mcp_gateway.MAX_CLIENT_BODY)
            except _BodyError as e:
                return self._mcp_answer(trace, e.status, {413: "body_too_large", 411: "length_required", 408: "body_timeout"}.get(
                    e.status, "parse_error"), counted=None)
        excluded = _capabilities.check_gateway("mcp")  # capabilities: gateway:mcp / protocol:mcp off
        if excluded is not None:
            return self._mcp_answer(trace, 403, "capability_excluded", counted=None, close=True, extra=excluded)
        if INSTALL_MODE != "shared":
            return self._mcp_answer(trace, 404, "mcp_gateway_shared_only", counted=None)
        m = _MCP_PATH.fullmatch(urllib.parse.urlsplit(self.path).path)
        if m is None:
            return self._mcp_answer(trace, 404, "unknown_server", counted=None)
        workspace, server = m.group(1), m.group(2)
        headers = self.headers.items()
        if not _mcp_origin_allowed([v for k, v in headers if k.lower() == "origin"]):
            return self._mcp_answer(trace, 403, "origin_not_allowed")
        tokens = _identity.presented_tokens(headers)
        if not tokens:
            reason = ("invalid_credential" if any(_TOKEN_SHAPED.search(v) for _, v in headers if isinstance(v, str))
                      else "credential_required")
            return self._mcp_answer(trace, 401, reason)
        if IDENTITY is None:  # started without a database: a presented token is never ignored
            return self._mcp_answer(trace, 503, "attribution_unavailable")
        try:
            res = IDENTITY.resolve(headers, self.client_address[0] if self.client_address else "")
        except Exception as e:  # fail closed: never served unidentified
            logger.warning("credential resolver failed: %s", type(e).__name__)
            return self._mcp_answer(trace, 503, "attribution_unavailable")
        if isinstance(res, _identity.Refusal):
            token_id = None
            if len(tokens) == 1 and res.reason not in ("invalid_credential", "ambiguous_credential",
                                                       "too_many_auth_failures", "attribution_unavailable"):
                token_id = _catalog.token_parse(tokens[0])
            return self._mcp_answer(trace, res.status, res.reason, token_id=token_id, counted=True)
        if not res.workspace:  # fail closed: a token without a workspace is never attributed
            return self._mcp_answer(trace, 503, "attribution_unavailable", token_id=res.credential_id)
        if res.workspace != workspace:
            return self._mcp_answer(trace, 403, "workspace_mismatch", workspace=res.workspace,
                                    token_id=res.credential_id)
        ident = {"org": res.org, "workspace": res.workspace, "principal": res.principal_id, "role": res.role,
                 "credential_id": res.credential_id, "chain": list(res.chain), "unattributed": False,
                 "project": None, "conversation": ""}
        if getattr(res, "delegation", None):  # AG8: the ticket's chain gates every tool call of this session
            ident["delegation"] = dict(res.delegation)
        self._identified(trace, ident, "token")
        if trace is not None:
            trace.run_id = _mcp_run_id(headers, res.workspace)  # the decision rows' run (M17); never a new run
        gw = MCP_GATEWAY
        if gw is None:  # shared mode without a gateway: never served ungoverned
            return self._mcp_answer(trace, 503, "tool_policy_unavailable", counted=None)
        # X-CC-Subject-Token (act-as-the-caller servers) is read here, before the X-CC-* headers are stripped; the
        # gateway uses it only for the token exchange (never forwarded, logged or recorded).
        subject = [v for k, v in headers if k.lower() == "x-cc-subject-token"]
        forward = _identity.strip_cc_credentials(headers)  # the AQ token goes no further than this line
        resp = gw.handle(verb, server, ident, forward, body, trace=trace, subject_token=subject)
        try:
            if trace is not None:
                reason = _mcp_reason(resp)
                trace.step("tool_filter", "blocked" if resp.status >= 400 else "passed",
                           f"mcp gateway {verb} {server}: {resp.status}" + (f" {reason}" if reason else ""),
                           duration_ms=(time.perf_counter() - t0) * 1000,
                           detail={"mcp_server": server, "status": resp.status, "reason": reason})
            self._mcp_send(resp)
        finally:
            resp.close()  # always, from this (the iterating) thread: frees the upstream connection and the slot

    def _mcp_answer(self, trace, status, reason, workspace=None, token_id=None, counted=False, close=False,
                    extra=None):
        """A refusal the proxy decides itself: `{"error": reason}` with `status`. An authentication refusal is counted
        and recorded as on the LLM path (`counted=True`: the resolver counted it already; None: not an
        authentication outcome)."""
        if counted is False:
            _count_outcome(reason)
        if counted is not None and IDENTITY is not None:
            IDENTITY.record(reason, workspace, token_id)
        if trace is not None:
            trace.step("attribution", "blocked", f"refused: {reason}",
                       detail={"reason": reason, "status": status, "workspace_id": workspace,
                               "credential_id": token_id})
            trace.mark("done")
        resp = _mcp_gateway.Response(status, [("Content-Type", "application/json")],
                                     [json.dumps({"error": reason, **(extra or {})}).encode()])
        if status == 429:
            resp.headers.append(("Retry-After", "60"))
        if close:
            resp.headers.append(("Connection", "close"))
            self.close_connection = True
        try:
            self._mcp_send(resp)
        finally:
            resp.close()

    def _mcp_send(self, resp):
        """Write a gateway Response. A plain answer goes with its length; a stream event by event, flushed, while a
        watcher aborts it when the client hangs up or the stream outlives MCP_MAX_STREAM_S (the slot is freed at
        once; the upstream read returns and this thread ends the body). The caller closes `resp`."""
        if not resp.streaming:
            payload = b"".join(resp.body)
            try:
                self.send_response(resp.status)
                for k, v in resp.headers:
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except OSError:
                pass  # client already went away
            return
        done = threading.Event()
        lock = threading.Lock()  # the relay and the watcher's heartbeat never interleave inside an event
        conn = self.connection

        def heartbeat():
            with lock:
                if not done.is_set():
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()

        def end_client():
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        try:
            self.send_response(resp.status)
            for k, v in resp.headers:
                self.send_header(k, v)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.flush()
            threading.Thread(target=_mcp_watch, args=(conn, resp, done, MCP_MAX_STREAM_S, heartbeat, end_client),
                             name="mcp-stream-watch", daemon=True).start()
            for chunk in resp.body:
                with lock:
                    self.wfile.write(chunk)
                    self.wfile.flush()
        except (OSError, ValueError):
            resp.abort()  # client gone mid-write: free the slot now
        except Exception as e:  # never leave a stream half-open: the slot is freed, the caller closes
            logger.warning("mcp stream relay failed: %s", type(e).__name__)
            resp.abort()
        finally:
            with lock:
                done.set()

    # ── the A2A gateway (C3 R4): /a2a/<workspace>/<agent>, its card, /a2a-push/<config id> ──

    def _a2a_entry(self, verb):
        """GET / DELETE on an A2A route: the trace (attribution, gateway step, decision rows) as do_POST keeps it."""
        trace = TraceRecorder(agent_id=getattr(cc, "agent_id", ""), enabled=TRACE_ENABLED)
        _set_current_request(trace.request_id)
        try:
            self._a2a(trace, verb)
        finally:
            _set_request_identity(None)
            trace.mark("done")
            _set_current_request(None)
            if trace_writer is not None and (trace.enabled or getattr(trace, "tool_access", None)):
                _trace_safe(trace, "recording", _recording_steps, trace)
                trace_writer.submit(trace)

    def _a2a(self, trace, verb):
        """One A2A request (AG1, AG4). In order: local mode 404 `a2a_gateway_shared_only` (nothing resolved,
        the body not read); a /a2a POST with no AQ credential 401 (body not read); the body capped (4 MiB for /a2a,
        1 MiB for /a2a-push: 413 `body_too_large`, refused before it is read);
        `/a2a-push/<config id>`: POST only, no AQ credential (the relay checks the agent's token), to the relay; a path
        that is neither `/a2a/<workspace>/<agent>` nor its card 404 `unknown_agent`; an Origin not in
        CC_A2A_ALLOWED_ORIGINS 403 `origin_not_allowed`; the AQ credential required and resolved as for LLM calls
        (failure limiter and auth events; 401 / 429 / 503 with the resolver's reason); its workspace must be the
        path's (403 `workspace_mismatch`); a verb the route does not serve 405; no gateway in shared mode 503
        `a2a_policy_unavailable`; the AQ credentials stripped (X-CC-Run kept: AG22); then the gateway answers (fixed
        codes; JSON-RPC refusals are HTTP 200, AG30). Fails closed."""
        t0 = time.perf_counter()
        self.close_connection = True
        path = urllib.parse.urlsplit(self.path).path
        is_push = path.lower() == "/a2a-push" or path.lower().startswith("/a2a-push/")
        if path.startswith(("/federation/","/federation-send/")) or path in ("/federation","/federation-send"):
            return self._federation(trace,verb,path)
        headers = self.headers.items()
        # Answered before the body is read (Connection: close: the unread body is never parsed as a next request):
        # local mode, and a /a2a POST with no AQ credential at all (final review M1). The push route keeps its read:
        # its own bearer token is checked after the body.
        excluded = _capabilities.check_gateway("a2a")  # capabilities: gateway:a2a / protocol:a2a off
        if excluded is not None:
            return self._mcp_answer(trace, 403, "capability_excluded", counted=None, close=True, extra=excluded)
        if INSTALL_MODE != "shared":
            return self._a2a_answer(trace, 404, "a2a_gateway_shared_only", counted=None, close=True)
        if verb == "POST" and not is_push and not _identity.presented_tokens(headers):
            reason = ("invalid_credential" if any(_TOKEN_SHAPED.search(v) for _, v in headers if isinstance(v, str))
                      else "credential_required")
            return self._a2a_answer(trace, 401, reason, close=True)
        body = b""
        if verb == "POST":  # read (capped) before any other answer: a client still sending would see a reset
            limit = _a2a_push.MAX_WEBHOOK_BYTES if is_push else _a2a_gateway.MAX_CLIENT_BODY
            try:
                body = _read_body(self.headers, self.rfile, sock=getattr(self, "connection", None), limit=limit)
            except _BodyError as e:
                return self._a2a_answer(trace, e.status, {413: "body_too_large", 411: "length_required", 408: "body_timeout"}.get(
                    e.status, "parse_error"), counted=None)
        if is_push:
            return self._a2a_push(trace, verb, path, headers, body)
        card = _A2A_CARD_PATH.fullmatch(path)
        m = card or _A2A_PATH.fullmatch(path)
        if m is None:
            return self._a2a_answer(trace, 404, "unknown_agent", counted=None)
        workspace, agent = m.group(1), m.group(2)
        if not _a2a_origin_allowed([v for k, v in headers if k.lower() == "origin"]):
            return self._a2a_answer(trace, 403, "origin_not_allowed")
        tokens = _identity.presented_tokens(headers)
        if not tokens:
            reason = ("invalid_credential" if any(_TOKEN_SHAPED.search(v) for _, v in headers if isinstance(v, str))
                      else "credential_required")
            return self._a2a_answer(trace, 401, reason)
        if IDENTITY is None:  # started without a database: a presented token is never ignored
            return self._a2a_answer(trace, 503, "attribution_unavailable")
        try:
            res = IDENTITY.resolve(headers, self.client_address[0] if self.client_address else "")
        except Exception as e:  # fail closed: never served unidentified
            logger.warning("credential resolver failed: %s", type(e).__name__)
            return self._a2a_answer(trace, 503, "attribution_unavailable")
        if isinstance(res, _identity.Refusal):
            token_id = None
            if len(tokens) == 1 and res.reason not in ("invalid_credential", "ambiguous_credential",
                                                       "too_many_auth_failures", "attribution_unavailable"):
                token_id = _catalog.token_parse(tokens[0])
            return self._a2a_answer(trace, res.status, res.reason, token_id=token_id, counted=True)
        if not res.workspace:  # fail closed: a token without a workspace is never attributed
            return self._a2a_answer(trace, 503, "attribution_unavailable", token_id=res.credential_id)
        if res.workspace != workspace:
            return self._a2a_answer(trace, 403, "workspace_mismatch", workspace=res.workspace,
                                    token_id=res.credential_id)
        ident = {"org": res.org, "workspace": res.workspace, "principal": res.principal_id, "role": res.role,
                 "credential_id": res.credential_id, "chain": list(res.chain), "unattributed": False,
                 "project": None, "conversation": ""}
        if getattr(res, "delegation", None):  # AG8: the ticket's chain is the caller's chain
            ident["delegation"] = dict(res.delegation)
        self._identified(trace, ident, "token")
        want = "GET" if card else "POST"
        if verb != want:
            resp = _mcp_gateway.Response(405, [("Allow", want), ("Content-Type", "application/json")],
                                         [json.dumps({"error": "method_not_allowed"}).encode()])
            try:
                return self._mcp_send(resp)
            finally:
                resp.close()
        gw = A2A_GATEWAY
        if gw is None:  # shared mode without a gateway: never served ungoverned
            return self._a2a_answer(trace, 503, "a2a_policy_unavailable", counted=None)
        forward = _identity.strip_cc_credentials(headers)  # the AQ token goes no further than this line
        runs = [v for k, v in headers if k.lower() == "x-cc-run"]
        if runs:  # AG22: the run link is the caller's, not a credential; a repeated one is malformed (400)
            if len(runs) != 1:
                return self._a2a_answer(trace, 400, "malformed_run_header", counted=None)
            forward["X-CC-Run"] = runs[0]
        if card:
            # the card URL is the operator's (CC_A2A_PUBLIC_URL), never made from the request's Host: without it, 503
            resp = gw.card(workspace, agent, ident, None, trace=trace)
        else:
            resp = gw.handle(verb, workspace, agent, ident, forward, body, trace=trace)
        try:
            self._a2a_step(trace, t0, f"a2a gateway {'card' if card else verb} {agent}", resp, agent)
            self._mcp_send(resp)  # an A2aResponse is an mcp_gateway Response: streams relayed event by event
        finally:
            resp.close()  # always, from this (the iterating) thread: frees the upstream connection and the slot

    def _federation(self, trace, verb, path):
        from context_compiler.assurance import Refused
        excluded = _capabilities.check_gateway("a2a")
        if excluded is not None:
            return self._mcp_answer(trace,403,"capability_excluded",counted=None,close=True,extra=excluded)
        if INSTALL_MODE!="shared":
            return self._send_json(404,{"error":"federation_shared_only"})
        if verb!="POST":
            return self._send_json(405,{"error":"method_not_allowed"})
        if FEDERATION is None:
            return self._send_json(503,{"error":"federation_unavailable"})
        match = re.fullmatch(r"/(federation|federation-send)/([A-Za-z0-9_]{1,64})/([A-Za-z0-9_.:-]{1,128})(?:/([A-Za-z0-9_.-]{1,128}))?",path)
        if match is None:
            return self._send_json(404,{"error":"peer_unavailable"})
        route,workspace,peer,target = match.groups()
        ident = None
        if route=="federation-send":
            if not _a2a_origin_allowed([v for k,v in self.headers.items() if k.lower()=="origin"]):
                return self._send_json(403,{"error":"origin_not_allowed"})
            resolved = self._identify(trace,path)
            if resolved is None:
                return
            ident,_ = resolved
        try:
            raw = _read_body(self.headers,self.rfile,sock=getattr(self,"connection",None),limit=2*1024*1024)
            packet = json.loads(raw)
            if not isinstance(packet,dict):
                raise ValueError()
            if route=="federation":
                if target is not None:
                    raise ValueError()
                result = FEDERATION.receive(workspace,peer,packet)
            else:
                if target is None:
                    raise ValueError()
                result = FEDERATION.send(workspace,str(uuid.UUID(peer)),target,ident,packet,self.headers.items())
            return self._send_json(200,result)
        except _BodyError as error:
            return self._send_json(error.status,{"error":"peer_body_refused"})
        except Refused as error:
            return self._send_json(403,{"error":str(error)})
        except (ValueError,TypeError,KeyError):
            return self._send_json(422,{"error":"invalid_peer_request"})
        except Exception:
            return self._send_json(503,{"error":"peer_unavailable"})

    def _a2a_push(self, trace, verb, path, headers, body):
        """`POST /a2a-push/<config id>` (AG24): the remote agent's webhook. No AQ credential (the relay checks the
        token AQ minted for this config, in constant time); POST only; to the gateway's relay."""
        m = _A2A_PUSH_PATH.fullmatch(path)
        if m is None:
            return self._a2a_answer(trace, 404, "unknown_push_config", counted=None)
        if verb != "POST":
            resp = _mcp_gateway.Response(405, [("Allow", "POST"), ("Content-Type", "application/json")],
                                         [json.dumps({"error": "method_not_allowed"}).encode()])
            try:
                return self._mcp_send(resp)
            finally:
                resp.close()
        gw = A2A_GATEWAY
        if gw is None:
            return self._a2a_answer(trace, 503, "a2a_policy_unavailable", counted=None)
        t0 = time.perf_counter()
        resp = gw.handle_push(m.group(1), list(headers), body)
        try:
            self._a2a_step(trace, t0, "a2a push webhook", resp, None)
            self._mcp_send(resp)
        finally:
            resp.close()

    def _a2a_step(self, trace, t0, note, resp, agent):
        if trace is None:
            return
        reason = _mcp_reason(resp)
        trace.step("tool_filter", "blocked" if resp.status >= 400 else "passed",
                   f"{note}: {resp.status}" + (f" {reason}" if reason else ""),
                   duration_ms=(time.perf_counter() - t0) * 1000,
                   detail={"a2a_agent": agent, "status": resp.status, "reason": reason})

    def _a2a_answer(self, trace, status, reason, workspace=None, token_id=None, counted=False, close=False):
        """A refusal the proxy decides itself on an A2A route (as `_mcp_answer`); `close`: sent with
        `Connection: close` (a refusal before the body was read)."""
        return self._mcp_answer(trace, status, reason, workspace=workspace, token_id=token_id, counted=counted,
                                close=close)

    def _loopback(self):
        """Loopback peer AND a loopback Host header (a browser page on another origin that DNS-rebinds to
        127.0.0.1 still sends its own Host). 403 otherwise."""
        host = (self.headers.get("Host") or "").strip().lower()
        if host.startswith("["):
            host = host[1:host.find("]")] if "]" in host else host
        else:
            host = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
        if self.client_address[0] in ("127.0.0.1", "::1") and host in ("localhost", "127.0.0.1", "::1"):
            return True
        self.send_response(403)
        self.end_headers()
        return False

    def _send_json(self, status, obj):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle_shutdown(self, query=None):
        """Graceful-shutdown endpoint, loopback only. A hard kill
        (`taskkill /F`, Stop-Process -Force, SIGKILL) skips `main()`'s
        `finally` block entirely, leaving the process-lifetime span stuck
        "LIVE" forever (exactly what happened before this endpoint existed
        — see the dashboard-side self-healing reaper for the other half of
        that fix). Hitting this endpoint instead calls `server.shutdown()`,
        which returns control to `main()` and lets it close that span
        cleanly before the process exits.

        `server.shutdown()` blocks until `serve_forever()` actually returns,
        and `serve_forever()` is running on the thread that's blocked
        reading this very request — so `shutdown()` must run on a different
        thread, or it would deadlock waiting for itself.

        Restart guard: refused with 409 while any conversation is inside its cache TTL (restarting changes the
        bytes AQ sends for earlier turns, so every warm session re-caches), unless ?force=1. With the compile
        checkpoint on (C3 R3 CR17) it flushes first: a healthy checkpoint whose flush succeeds within 2 s means the
        restarted proxy sends the same bytes, so the shutdown proceeds (200, `checkpoint: "recoverable"`); off,
        unhealthy or a failed flush keeps the 409 rule. A guard error never prevents the shutdown.
        """
        if not self._loopback():
            return
        force = (query or {}).get("force") == ["1"]
        recoverable = False
        if GUARD_ENABLED and not force:
            health = _checkpoint_health(flush=True)
            try:
                st = guard.status(checkpoint=health) if health is not None else guard.status()
            except Exception as e:
                logger.warning("restart guard failed, shutting down anyway: %s", type(e).__name__)
                st = {"safe_to_restart": True}
            recoverable = (st.get("checkpoint") or {}).get("state") == "recoverable"
            if not st["safe_to_restart"]:
                n = st["active_sessions"]
                return self._send_json(409, {
                    "refused": True, "active_sessions": n, "recache_usd": st["recache_usd"], "active": st["active"],
                    "message": f"{n} active session{'s' if n != 1 else ''} inside the cache TTL — restarting now "
                               f"re-caches ≈${st['recache_usd']:.2f}. Add ?force=1 to restart anyway."})
        if recoverable:  # the checkpoint was just flushed: warm sessions resume on the cached prefix
            self._send_json(200, {"shutting_down": True, "checkpoint": "recoverable",
                                  "active_sessions": st.get("active_sessions", 0)})
            threading.Thread(target=_server.shutdown, daemon=True).start()
            return
        self.send_response(200)
        body = b"shutting down"
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        threading.Thread(target=_server.shutdown, daemon=True).start()

    def _handle_whoami(self):
        """GET /__cc_whoami (loopback only): does the proxy accept the workspace token this request presents (`X-CC-Token`,
        `Authorization: Bearer` or `x-api-key`)? The same resolver that identifies every proxied request decides (the Rust
        token check behind `IDENTITY.resolve`); nothing is forwarded, no model is called, no token is echoed. 200
        `{"valid": true, "workspace": id}`; 401 `{"valid": false, "reason"}` (`no_token`, or the resolver's refusal code); 200
        `{"valid": null, "mode": "local"}` where the proxy does not check tokens (local mode, no database); 503
        `attribution_unavailable` when the resolver itself fails. `aq doctor` reads this for `proxy_token_valid`."""
        if not self._loopback():
            return
        if INSTALL_MODE != "shared" or IDENTITY is None:
            return self._send_json(200, {"valid": None, "mode": INSTALL_MODE})
        headers = list(self.headers.items())
        if not _identity.presented_tokens(headers):
            return self._send_json(401, {"valid": False, "reason": "no_token"})
        try:
            res = IDENTITY.resolve(headers, self.client_address[0] if self.client_address else "")
        except Exception as e:  # noqa: BLE001 - the resolver failing is not "the token is bad"
            logger.warning("whoami resolver failed: %s", type(e).__name__)
            return self._send_json(503, {"valid": None, "reason": "attribution_unavailable"})
        if isinstance(res, _identity.Refusal):
            return self._send_json(res.status, {"valid": False, "reason": res.reason})
        self._send_json(200, {"valid": True, "workspace": res.workspace})

    def _metrics_peer_is_loopback(self):
        return self.client_address[0] in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

    def _handle_metrics(self):
        """GET /__cc_metrics: the Prometheus text exposition (numbers and fixed labels only, never content). Like
        /__cc_status it answers loopback callers (peer and Host); a scraper elsewhere needs the bearer token in
        CC_PROXY_METRICS_TOKEN. 401 for a remote caller without a valid token when one is set, else 403."""
        if not (METRICS_TOKEN and _proxy_metrics.bearer_ok(self.headers.get("Authorization"), METRICS_TOKEN)):
            if not self._metrics_peer_is_loopback():
                if METRICS_TOKEN:
                    return self._send_refusal("openai", 401, "metrics_unauthorized")
                return self._send_refusal("openai", 403, "metrics_loopback_only")
            if not self._loopback():
                return
        body = METRICS.render()
        self.send_response(200)
        self.send_header("Content-Type", _proxy_metrics.CONTENT_TYPE)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle_status(self, query):
        """Guard status for the dashboard's restart panel and the Claude Code status line (loopback only)."""
        if not self._loopback():
            return
        raw = (query.get("session") or [None])[0]
        session = canonical_uuid(raw) if raw is not None else None
        health = _checkpoint_health()
        try:  # with the checkpoint on, its health decides whether a restart re-caches (CR17)
            st = guard.status(session, checkpoint=health) if health is not None else guard.status(session)
        except Exception as e:
            logger.warning("guard status failed: %s", type(e).__name__)
            st = {"safe_to_restart": True, "active_sessions": 0, "recache_usd": 0.0, "active": [], "error": True}
        if raw is not None and (session is None or "session" not in st):
            st["session"] = None
        try:  # the settings loader's health: failed loads, the latest failure's type, last successful loads
            st["loader"] = _guard_loader.status() if _guard_loader is not None else None
        except Exception as e:
            logger.warning("guard loader status failed: %s", type(e).__name__)
            st["loader"] = {"error": True}
        try:  # the active rule set: how many rules, and why the latest stored/config set was not (fully) used
            st["rules"] = {"count": len(guard.rules()),
                           "error": (st["loader"].get("rules_error") if isinstance(st["loader"], dict) else _config_rules_error)}
        except Exception as e:
            logger.warning("guard rules status failed: %s", type(e).__name__)
            st["rules"] = {"count": None, "error": "unavailable"}
        try:  # task readiness: mode, destination, breaker, dropped jobs (never a URL or key)
            st["readiness"] = _readiness_status()
        except Exception:
            st["readiness"] = {"error": "unavailable"}
        try:  # the action runner's queue: dropped jobs and failed writes
            st["rules"]["actions"] = _rule_runner.status() if _rule_runner is not None else None
        except Exception:
            st["rules"]["actions"] = None
        try:  # latest statusline notices from rules (notify -> statusline channel), newest first
            st["notices"] = _rule_runner.notices() if _rule_runner is not None else []
        except Exception:
            st["notices"] = []
        st["guard_enabled"] = GUARD_ENABLED
        # Tool decisions: the switch (CC_PROXY_TOOL_DECISIONS), whether rows are stored (a writer with Postgres) and
        # whether they are exported (a writer with an OpenTelemetry exporter).
        st["tool_decisions"] = {
            "enabled": TOOL_DECISIONS_ENABLED,
            "recording": bool(TOOL_DECISIONS_ENABLED and trace_writer is not None and trace_writer.stores),
            "exported": bool(TOOL_DECISIONS_ENABLED and trace_writer is not None
                             and trace_writer.exporter is not None)}
        try:  # OpenTelemetry export: availability, level, exported/dropped/failed counts (never headers)
            st["otel"] = (otel_exporter.status() if otel_exporter is not None
                          else {"enabled": OTEL_SETTINGS.enabled, "available": False, "reason": OTEL_REASON})
        except Exception:
            st["otel"] = None
        try:  # the build/load handshake: was the loaded _core built from the sources on disk (context_compiler._build)
            from context_compiler import _build
            st["core_build"] = _build.status()
        except Exception:
            st["core_build"] = None
        st["attachments"] = ATTACHMENTS.status() if ATTACHMENTS is not None else {"enabled": False}
        st["timeouts"] = _timeouts_status()
        st["connections"] = {"keepalive": KEEPALIVE, "keepalive_idle_s": KEEPALIVE_IDLE_S,
                             "keepalive_max_requests": KEEPALIVE_MAX_REQUESTS, "upstream_pool": _UPSTREAM_POOL.status()}
        st["completion"] = _completion_status()
        st["public_errors"] = _public_errors_status()
        st["recording"] = _recording_health_status()  # hardening Task 12: outbox backlog, quarantine, drops
        try:  # the clarity judge's circuit breaker: paused until when, and why (platform health)
            st["clarity_judge"] = prompt_scoring.judge_status() if prompt_scoring is not None else None
        except Exception:
            st["clarity_judge"] = None
        st["content_recording"] = _recording_status()
        st["debug"] = _debug_status()  # one block: enabled (Sources panel, banner) plus the Debug setup fields
        st["version"] = _versioning.info()  # application, native core, build commit, match
        st["moderation"] = _moderation_status()
        st["attribution"] = _attribution_status()
        st["usage_insert_failures"] = _usage_insert_status()["count"]
        st["usage_insert_last"] = _usage_insert_status()
        st["recent_clients"] = SEEN.snapshot(50)  # Connect page: content-free, newest last
        st["clients"] = _clients_status()
        st["unknown_items"] = _unknown_items_status()
        st["tool_access"] = _tool_access_status()
        st["budgets"] = _budget_status()
        st["mcp_gateway"] = _mcp_gateway_status()
        st["a2a_gateway"] = _a2a_gateway_status()
        if HUB is not None:  # C3 R3 shared mode: the snapshot hub (versions, ages, pushes, pulls); local mode: absent
            try:
                st["snapshots"] = HUB.status()
            except Exception:
                st["snapshots"] = None
        if SCALE_WINDOWS is not None:  # C3 R3 shared mode: the counter books (mode, read age, live) and quotas
            try:
                now = time.time()
                st["counters"] = {"windows": json.loads(SCALE_WINDOWS.status(now)),
                                  "gauges": json.loads(SCALE_GAUGES.status(now)),
                                  "quotas": QUOTAS.status() if QUOTAS is not None else None}
            except Exception:
                st["counters"] = None
        if READY is not None:  # C3 R3 shared mode: readiness, key fingerprints (8 hex, never a key), pool budget
            try:
                st["readiness"] = {**READY.status(), "key_fps": dict(KEY_FPS), "pool_budget": POOL_BUDGET,
                                   "in_flight": INFLIGHT.count}
            except Exception:
                st["readiness"] = None
        st["scale"] = _scale_status()
        st["gateways"] = _gateway_status()
        st["origin_guard"] = ORIGIN_GUARD.status(INSTALL_MODE == "shared")  # audit M1: what is enforced, refusals by code (no header value)
        # plan 2026-11-08: the routed upstreams (ids, hosts, families, refusal codes; never a key), None without a table
        st["upstreams"] = _upstreams_status()
        try:  # connect flow: can this proxy read console-stored provider keys (never a key)
            st["stored_keys"] = _stored_keys_status()
        except Exception:
            st["stored_keys"] = {"readable": False, "reason": "Stored keys could not be checked.", "families": {}}
        missing = _secret_guard_missing()  # a stale _core: secrets fail strict per request (see main)
        st["secret_guard"] = {"available": not missing, "missing": missing}
        restart = st.get("checkpoint") if isinstance(st.get("checkpoint"), dict) else {}
        st["checkpoint"] = _checkpoint_status()
        if restart:  # the restart view: recoverable / stale / unhealthy, restored conversations and their misses
            st["checkpoint"]["restart"] = restart
        try:  # the Rust result cache behind the Compiler step: hits, misses, evictions, entries, bytes, limits
            st["compile_cache"] = _core.process_cache_stats()
        except Exception:
            st["compile_cache"] = None
        if _SHADOW:
            st["compression_shadow"] = _SHADOW.status()
        st["compression_config"] = COMPRESSION_CONFIG  # values the core applied, what differs, refused settings
        self._send_json(200, st)

    def log_message(self, format, *args):
        pass  # Suppress default logging


_server = None


def _install_stop_signals(server):
    """SIGTERM / SIGINT (and SIGBREAK on Windows) stop `serve_forever()` through `server.shutdown()`, so `main()`'s
    `finally` runs the same shutdown path as /__cc_shutdown (the checkpoint's final flush included). shutdown() runs
    on a helper thread: the handler runs on the serving thread, which shutdown() waits for. A second signal stops at
    once (KeyboardInterrupt). Not the main thread: nothing is installed."""
    import signal
    hits = []

    def handler(signum, frame):
        hits.append(signum)
        if len(hits) > 1:
            raise KeyboardInterrupt
        if READY is not None:  # C3 R3 shared mode: drain (SO28) instead of stopping at once
            logger.info("Signal %s: draining...", signum)
            threading.Thread(target=_drain, args=(server,), name="cc-drain", daemon=True).start()
            return
        logger.info("Signal %s: shutting down...", signum)
        threading.Thread(target=server.shutdown, name="cc-signal-shutdown", daemon=True).start()

    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):
            pass
    return handler


def _apply_config_rules(rules):
    """Without a loader (no database) the cc.config.json rules are applied once; a rejected rule is dropped and
    reported in /__cc_status rules.error, the guard keeps its defaults for it."""
    global _config_rules_error
    try:
        from context_compiler.guard_store import apply_config_rules
        _config_rules_error = apply_config_rules(guard, rules)
        if _config_rules_error:
            logger.warning("guard config rules problem: %s", _config_rules_error)
    except Exception as e:  # fail open
        _config_rules_error = "config rules not applied"
        logger.warning("guard config rules not applied (non-fatal): %s", type(e).__name__)


def main():
    global span_ctx, _server, _guard_loader, _breakpoint_loader, _tick_stop, BUDGETS, GATEWAYS, GATEWAY_INBOUND
    bind_host = _bind_address()
    if INSTALL_MODE is None:
        sys.exit(_INSTALL_MODE_ERROR)
    missing = _secret_guard_missing()
    if missing and INSTALL_MODE == "shared":  # never fail open: a stale _core cannot decide secrets in Rust
        sys.exit(f"Shared mode: the native core lacks the secret guard ({', '.join(missing)}); rebuild it "
                 "(python/dev_build_core.py or reinstall). The proxy does not start without it.")
    if missing:  # local mode starts as before; every piece then fails strict on secrets (see /__cc_status)
        logger.error("The native core lacks the secret guard (%s): secrets are blocked strictly until it is rebuilt",
                     ", ".join(missing))
    if INSTALL_MODE == "shared" and IDENTITY is None:
        sys.exit("Shared mode needs a database to identify callers: set metrics_dsn in cc.config.json (or "
                 "CC_PROXY_DSN). The proxy does not start without one.")
    if INSTALL_MODE == "shared" and TOOL_ACCESS is None:  # never fail open: no tool filter means every tool passes
        sys.exit("Shared mode could not start tool access (see the log above). The proxy does not start without it.")
    if INSTALL_MODE == "shared" and _REPLICA_ID_ERROR:
        sys.exit(f"Shared mode: {_REPLICA_ID_ERROR}. The proxy does not start with it.")
    if _REPLICA_ID_ERROR:
        logger.warning("%s; this replica uses %s", _REPLICA_ID_ERROR, REPLICA_ID)
    BUDGETS = _start_shared(IDENTITY, INSTALL_MODE, pg_sink)  # shared mode with a database only
    _start_outbox()  # hardening Task 11: keep and replay what the database could not take
    if A2A_GATEWAY is not None:  # AG21: the per-caller rate counts in this replica's window book (none: refused)
        A2A_GATEWAY.set_windows(SCALE_WINDOWS)
    if INSTALL_MODE == "shared" and BUDGETS is None:  # never fail open: no book means no budget is enforced
        sys.exit("Shared mode could not start workspace budgets (see the log above). The proxy does not start "
                 "without them.")
    GATEWAYS = _start_gateways(IDENTITY, INSTALL_MODE, UPSTREAM)  # shared mode with a database only
    if INSTALL_MODE == "shared" and GATEWAYS is None:  # never fail open: a gateway upstream would get AQ's keys
        sys.exit("Shared mode could not start the gateway profile (see the log above). The proxy does not start "
                 "without it.")
    _warn_shared_table(UPSTREAMS, INSTALL_MODE)
    GATEWAY_INBOUND = _start_gateway_inbound(IDENTITY, INSTALL_MODE)  # without it every gateway key is refused
    _first_tick()  # shared mode: key agreement, the policy snapshot and the connection budget before listening
    logger.info("Install mode: %s", INSTALL_MODE)
    url_host = "localhost" if bind_host in ("0.0.0.0", "127.0.0.1") else bind_host

    print(f"""
================================================================
  AgentQila Proxy for Claude Code

  Proxy:     http://{bind_host}:{PROXY_PORT}
  Upstream:  {UPSTREAM}
  Dashboard: http://localhost:8741

  To use with Claude Code:
    set ANTHROPIC_BASE_URL=http://{url_host}:{PROXY_PORT}
    claude

  All API calls will be compressed and tracked.
================================================================
""")

    span_ctx = cc.span("claude-code-session")
    span_ctx.__enter__()

    if GUARD_ENABLED and pg_sink is not None:  # settings, stops and pre-boot spend every 5 s, off the request path
        try:
            from context_compiler.guard_store import GuardLoader
            _guard_loader = GuardLoader(guard, pg_sink._pool.connection, boot=_BOOT_TS,
                                        config_rules=_config_value("rules"),
                                        config_channels=_config_value("rule_channels"), hub=HUB,
                                        # C3 R3 SO14: bases of the roots active here every 1 s, with > 1 replica
                                        bases_when=_multi_replica if INSTALL_MODE == "shared" else None).start()
        except Exception as e:  # fail open: the guard runs on its defaults
            logger.warning("guard loader not started (non-fatal): %s", type(e).__name__)
    if pg_sink is not None:  # breakpoint conditions from the dashboard's store, every 5 s, off the request path
        try:
            _breakpoint_loader = _breakpoint_store.BreakpointLoader(breakpoints, pg_sink._pool.connection).start()
        except Exception as e:  # fail open: no breakpoints
            logger.warning("breakpoint loader not started (non-fatal): %s", type(e).__name__)
    if GUARD_ENABLED:
        _tick_stop = _start_guard_tick()
    if GUARD_ENABLED and _guard_loader is None:  # no database: the config rules are applied once
        _apply_config_rules(_config_value("rules"))

    # `finally` (not just `except KeyboardInterrupt`) so the span is closed
    # on ANY exit path — a normal Ctrl+C, an unhandled exception in
    # serve_forever(), or a plain process-terminate signal all reach here.
    # The one thing nothing can catch is a hard kill (`Stop-Process -Force`
    # / SIGKILL) — that always skips Python cleanup entirely and leaves the
    # span "LIVE" forever in the dashboard. Prefer Ctrl+C or an unforced
    # stop to shut this down cleanly.
    try:
        server = ProxyServer((bind_host, PROXY_PORT), CCProxyHandler)
        _server = server
        logger.info(f"Proxy listening on {bind_host}:{PROXY_PORT}")
        _install_stop_signals(server)
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down...")
    finally:
        if READY is not None:  # C3 R3 drain (SO28): no new connection, then the in-flight requests (<= 30 s)
            READY.drain()
            try:
                if _server is not None:
                    _server.server_close()
            except Exception:
                pass
            _finish_inflight()
        else:
            _tell_streams()  # local mode stops at once: a stream still open is ended with an error event, not cut
        _UPSTREAM_POOL.close_all()  # idle upstream connections: closed, and none is kept from here on
        # First, so the bounded (5 s) final flush is not eaten by the others: a restart then resumes warm.
        _shutdown_checkpoint()
        _shutdown_rule_actions()
        _shutdown_telemetry()  # queued traces to the exporter, then a flush capped at 2 s
        if A2A_GATEWAY is not None:
            try:
                A2A_GATEWAY.close()  # the push relay's workers (queued deliveries are lost: at-least-once, AG24)
            except Exception as e:
                logger.warning("a2a gateway shutdown failed (non-fatal): %s", type(e).__name__)
        for g in (GATEWAYS, GATEWAY_INBOUND):
            if g is None:
                continue
            try:
                g.close()  # a last flush of the request records
            except Exception as e:
                logger.warning("gateway records shutdown failed (non-fatal): %s", type(e).__name__)
        if SHARED is not None or BUDGETS is not None:
            try:  # a last tick (budget deltas, counters, state) and the per-minute counts
                (SHARED if SHARED is not None else BUDGETS).stop(timeout=10.0)
            except Exception as e:
                logger.warning("budget sync shutdown failed (non-fatal): %s", type(e).__name__)
        if HUB is not None:
            try:
                HUB.close()
            except Exception as e:
                logger.warning("snapshot hub shutdown failed (non-fatal): %s", type(e).__name__)
        if TOOL_ACCESS is not None:
            try:
                TOOL_ACCESS.close()  # flushes the per-minute counts
            except Exception as e:
                logger.warning("tool access shutdown failed (non-fatal): %s", type(e).__name__)
        if IDENTITY is not None:
            try:
                IDENTITY.close()
            except Exception as e:
                logger.warning("identity shutdown failed (non-fatal): %s", type(e).__name__)
        span_ctx.__exit__(None, None, None)

        # Print stats
        packets = mem_sink.packets
        total_in = sum(p.input_tokens for p in packets)
        total_out = sum(p.output_tokens for p in packets)
        saved = total_in - total_out

        print(f"\n{'='*50}")
        print(f"Session Stats")
        print(f"{'='*50}")
        print(f"API calls:      {total_calls}")
        print(f"Interceptions:  {len(packets)}")
        print(f"Tokens:         {total_in:,} in -> {total_out:,} out")
        print(f"Saved:          {saved:,} tokens ({round(saved/max(total_in,1)*100)}%)")
        print(f"Bytes:          {total_input_original:,} -> {total_input_compressed:,}")
        print(f"Dashboard:      http://localhost:8741")


if __name__ == "__main__":
    main()
