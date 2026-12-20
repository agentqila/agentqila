"""Debug mode host glue: pause, step and continue on model requests (spec 2026-10-31-debug-mode-design.md).

Every decision is made in Rust (`cc-debug`, through `_core.DebugEngine` and `_core.debug_authorize`): which request is
held, what a resume does, who may resume, when a hold times out. This module only
  - turns the engine's JSON into dicts and the proxy's wait into a `threading.Event` (I/O),
  - passes the caller's identity to the Rust authorisation (a `cc-catalog` decision, never a role check here),
  - writes the engine's audit events to the audit trail before a decision takes effect.

Fail closed: an engine error or an unwritable audit trail refuses the request or leaves it held until its timeout.
(`python/context_compiler/breakpoints.py` is an older, unrelated module.)
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from context_compiler import _core

logger = logging.getLogger("cc_proxy.debug")

#: Rust's `Action` names a caller may use over HTTP. `edit_continue` exists in the core but is not exposed (spec F1).
HTTP_ACTIONS = {"continue": "continue", "step": "step", "reject": "reject", "stop": "stop"}

LOCAL_NODES = [{"id": "org_default", "parent": None, "name": "Local"},
               {"id": "cat_default", "parent": "org_default", "name": "Local"},
               {"id": "ns_default", "parent": "cat_default", "name": "Local"}]


def available() -> bool:
    """Whether the compiled core has debug mode."""
    return hasattr(_core, "DebugEngine") and hasattr(_core, "debug_authorize")


def default_checkpoint_dir(env: Any = None) -> Path:
    """Where stop checkpoints are kept: `CC_PROXY_DEBUG_CHECKPOINT_DIR`, else `~/.context-compiler/debug-checkpoints`."""
    value = (env if env is not None else os.environ).get("CC_PROXY_DEBUG_CHECKPOINT_DIR")
    return Path(value) if value else Path.home() / ".context-compiler" / "debug-checkpoints"


def default_handoff() -> Any:
    """The handoff governance a stop checkpoint is sealed with: the project's `local` governor and its key file
    (`~/.context-compiler/handoff.key`, created on first use, like every other governed handoff)."""
    from context_compiler.handoff_governance import HandoffGovernance
    return HandoffGovernance("local")


def local_snapshot() -> Any:
    """The one-person catalog snapshot for local mode."""
    return _core.CatalogSnapshot("local", json.dumps(LOCAL_NODES), 1)


def local_caller() -> dict:
    """The caller of a loopback request in local mode: the one person, the `admin` role."""
    return {"actor": "local", "workspace": "ws_default",
            "chain": [{"sub": "local", "kind": "user", "role": "admin", "groups": [], "grants": [], "memberships": []}]}


def pg_audit_writer(pool: Any) -> Callable[[list], None]:
    """A writer of audit rows `{action, resource_id, actor, detail}` into the existing `cc_audit_log`. Raises when it
    cannot write (the caller then does not release the request)."""
    def write(rows: list) -> None:
        with pool.connection() as conn:
            cols = {c for (c,) in conn.execute("""SELECT column_name FROM information_schema.columns
                                                  WHERE table_schema = current_schema()
                                                    AND table_name = 'cc_audit_log'""")}
            if not {"action", "resource_id", "detail", "actor"} <= cols:
                raise RuntimeError("audit_unavailable")
            for r in rows:
                who = (r["actor"] or "unknown")[:255]
                from context_compiler import audit_chain
                audit_chain.append(conn, action=r["action"][:50], resource_id=r["resource_id"][:255], detail=r["detail"], actor=who)
    return write


def log_audit_writer() -> Callable[[list], None]:
    """Local mode without a database: one structured log line per audit row (the loopback single-user install has no
    `cc_audit_log`). Ids and numbers only."""
    audit_logger = logging.getLogger("cc_proxy.debug.audit")

    def write(rows: list) -> None:
        for r in rows:
            audit_logger.info("%s", json.dumps(r, sort_keys=True))
    return write


def fallback_audit_writer(primary: Callable[[list], None], fallback: Callable[[list], None]) -> Callable[[list], None]:
    """Local mode: the audit table when there is one, else the log line (a one-person install must not lose its
    debugger because the table is missing). Shared mode uses the table alone."""
    def write(rows: list) -> None:
        try:
            primary(rows)
        except Exception:
            fallback(rows)
    return write


def dir_writable(path: Any) -> bool:
    """Whether a stop checkpoint could be written under `path`: the directory, or its nearest existing parent, accepts
    writes. Creates nothing."""
    p = Path(path)
    while not p.exists():
        if p.parent == p:
            return False
        p = p.parent
    return p.is_dir() and os.access(str(p), os.W_OK)


def settings_from_env(env: Any) -> dict:
    """`CC_PROXY_DEBUG_TIMEOUT_S` (default 120), `CC_PROXY_DEBUG_ON_TIMEOUT` (`reject` | `release`),
    `CC_PROXY_DEBUG_MAX_PAUSED` (default 8). A bad value falls back to the default (the core validates the rest)."""
    def num(name: str, default: float) -> float:
        try:
            return float(env.get(name) or default)
        except ValueError:
            return default
    on = (env.get("CC_PROXY_DEBUG_ON_TIMEOUT") or "reject").strip().lower()
    return {"timeout_s": num("CC_PROXY_DEBUG_TIMEOUT_S", 120.0), "on_timeout": on if on in ("reject", "release") else "reject",
            "max_paused": int(num("CC_PROXY_DEBUG_MAX_PAUSED", 8))}


def _loads(text: str) -> dict:
    try:
        out = json.loads(text)
        return out if isinstance(out, dict) else {"ok": False, "error": "engine_error"}
    except ValueError:
        return {"ok": False, "error": "engine_error"}


class DebugMode:
    """The debugger of one proxy. `audit(rows)` is required (it raises on failure); `snapshot()` returns the
    `CatalogSnapshot` authorisation is decided against."""

    def __init__(self, audit: Callable[[list], None], snapshot: Callable[[], Any], engine: Any = None,
                 clock: Callable[[], float] = time.time, handoff: Optional[Callable[[], Any]] = None,
                 checkpoint_dir: Any = None):
        self.engine = engine if engine is not None else _core.DebugEngine()
        self._audit, self._snapshot, self._clock = audit, snapshot, clock
        self._handoff, self._handoff_gov = handoff or default_handoff, None
        self._checkpoint_dir = Path(checkpoint_dir) if checkpoint_dir else default_checkpoint_dir()
        self._events: dict = {}
        self.enabled = True  # what configure() last set; off admits nothing, but a request already held still ends by its rules
        self._lock = threading.Lock()
        self._audit_lock = threading.Lock()

    # -- audit ---------------------------------------------------------------------------------------------------
    def flush_audit(self) -> None:
        """Write the engine's events to the audit trail. Raises if the trail cannot be written."""
        with self._audit_lock:
            events = json.loads(self.engine.drain_events())
            if not events:
                return
            rows = [{"action": "debug." + e["kind"], "resource_id": e["held_id"] or e["session"] or "",
                     "actor": e["actor"],
                     "detail": json.dumps({"reason": e["reason"], "session": e["session"], "run_id": e["run_id"],
                                           "at": e["at"], **(e["detail"] or {})}, sort_keys=True)} for e in events]
            try:
                self._audit(rows)
            except Exception:
                logger.warning("debug audit rows could not be written (%d)", len(rows))
                raise

    def _safe_flush(self) -> bool:
        try:
            self.flush_audit()
            return True
        except Exception:
            return False

    def status(self) -> dict:
        """What /__cc_status reports about debug mode: counts, codes and settings; never a path or a request."""
        cfg = getattr(self, "settings", None) or {}
        held = _loads(self.engine.held_targets())
        return {"enabled": self.enabled, "held": len(held.get("held") or []) if held.get("ok") is True else None,
                "timeout_s": cfg.get("timeout_s"), "on_timeout": cfg.get("on_timeout"), "max_paused": cfg.get("max_paused"),
                "checkpoint_dir_custom": bool(os.environ.get("CC_PROXY_DEBUG_CHECKPOINT_DIR")),
                "checkpoint_dir_writable": dir_writable(self._checkpoint_dir)}

    # -- configuration ---------------------------------------------------------------------------------------------
    def configure(self, enabled: bool, timeout_s: float = 120.0, on_timeout: str = "reject", max_paused: int = 8,
                  actor: str = "system", reason: str = "startup") -> dict:
        cfg = json.dumps({"enabled": bool(enabled), "timeout_s": timeout_s, "on_timeout": on_timeout,
                          "max_paused": max_paused})
        out = _loads(self.engine.configure(cfg, actor, reason, self._clock()))
        if out.get("ok") is True:
            self.enabled = bool(enabled)
        self._safe_flush()
        return out

    # -- the request path ------------------------------------------------------------------------------------------
    def admit(self, facts: dict, ctx: dict) -> dict:
        """`{"decision": "pass"}`, `{"decision": "hold", "id", "reason"}` or `{"decision": "reject", "code",
        "message"}`. An engine error is a reject (fail closed)."""
        out = _loads(self.engine.admit(json.dumps(facts), json.dumps(ctx), self._clock()))
        if out.get("ok") is not True:
            return {"decision": "reject", "code": "debug_engine_error",
                    "message": "AgentQila debug mode could not decide on this request, so it was refused."}
        if out["decision"] == "hold":
            ev = threading.Event()
            with self._lock:
                self._events[out["id"]] = ev
            if not self._safe_flush():  # a pause that cannot be audited is not held: refuse it
                self.engine.resolve(out["id"], "reject", "system", json.dumps({"allowed": True, "reason": "audit_failed"}),
                                    self._clock())
                self.engine.poll(out["id"], self._clock())
                with self._lock:
                    self._events.pop(out["id"], None)
                return {"decision": "reject", "code": "debug_audit_unavailable",
                        "message": "AgentQila debug mode could not write its audit trail, so the request was refused."}
        elif out["decision"] == "reject":
            self._safe_flush()
        return out

    def wait(self, held_id: str) -> dict:
        """Blocks until the held request is released; `{"action": "forward", "edited"}` or `{"action": "reject",
        "code", "message"}`. The wait ends at a resume (audit already written) or at the deadline."""
        with self._lock:
            ev = self._events.get(held_id)
        while True:
            out = _loads(self.engine.poll(held_id, self._clock()))
            if out.get("ok") is not True:
                break
            if out["state"] == "released":
                self._safe_flush()
                with self._lock:
                    self._events.pop(held_id, None)
                return out
            if out["state"] == "gone":
                break
            if ev is not None:
                ev.wait(max(out["remaining_s"], 0.0) + 0.001)
            else:
                time.sleep(min(out["remaining_s"], 0.25))
        with self._lock:
            self._events.pop(held_id, None)
        return {"action": "reject", "code": "debug_engine_error",
                "message": "AgentQila debug mode lost track of this request, so it was refused."}

    # -- stop checkpoint (Rust draft, sealed by cc-handoff-gov) -----------------------------------------------------
    def _checkpoint(self, held_id: str, actor: str) -> dict:
        """The handoff checkpoint a stop asked for: the core drafts it (facts only), the handoff governor seals it,
        it is stored under the checkpoint directory and the audit trail gets a `debug.checkpoint` row with its id.
        Never raises: the stop has already taken effect, a failed checkpoint is audited with its code."""
        got = _loads(self.engine.take_checkpoint(held_id))
        if got.get("ok") is not True:
            return {"ok": False, "error": "no_checkpoint"}
        draft, package_id, code = got["draft"], str(got["draft"].get("package_id") or ""), ""
        try:
            if self._handoff_gov is None:
                self._handoff_gov = self._handoff()
            sealed = self._handoff_gov.seal(draft["sender"], draft["recipients"], draft["items"], ttl_s=int(draft["ttl_s"]),
                                            package_id=package_id)
            self._checkpoint_dir.mkdir(parents=True, exist_ok=True)
            path = self._checkpoint_dir / (package_id + ".json")
            tmp = path.with_suffix(".tmp")
            tmp.write_text(sealed, encoding="utf-8")
            os.replace(tmp, path)
        except Exception as e:  # noqa: BLE001 - audited by type / refusal code, never by message
            code = str(getattr(e, "code", "") or type(e).__name__)[:60]
            logger.warning("debug stop checkpoint failed: %s", code)
        self.engine.record_checkpoint(held_id, got.get("session") or "", got.get("run_id") or "", actor,
                                      package_id if not code else "", code, self._clock())
        self._safe_flush()
        return {"ok": not code, "package_id": package_id} if not code else {"ok": False, "error": code}

    # -- authorisation (Rust: cc-catalog) --------------------------------------------------------------------------
    def authorize(self, caller: dict, action: str, target: dict) -> dict:
        """`{"allowed", "reason"}`. Any failure is a denial."""
        try:
            req = {"action": action, "workspace": target.get("workspace") or caller.get("workspace") or "",
                   "namespace": target.get("namespace"), "owner": target.get("owner"), "chain": caller["chain"]}
            out = _loads(_core.debug_authorize(self._snapshot(), json.dumps(req)))
            return {"allowed": out.get("allowed") is True, "reason": str(out.get("reason") or "engine_error")}
        except Exception as e:  # noqa: BLE001 - fail closed; the type name only
            logger.warning("debug authorisation failed: %s", type(e).__name__)
            return {"allowed": False, "reason": "authorisation_unavailable"}

    # -- the HTTP operations; each returns (status, body) -------------------------------------------------------------
    def resolve(self, held_id: str, action: str, caller: dict) -> tuple:
        if action not in HTTP_ACTIONS:
            return 404, {"error": "unknown_action"}
        t = _loads(self.engine.target_of(held_id))
        if t.get("ok") is not True:
            return 404, {"error": "not_found"}
        authz = self.authorize(caller, "change", t["target"])
        out = _loads(self.engine.resolve(held_id, HTTP_ACTIONS[action], caller["actor"], json.dumps(authz), self._clock()))
        if out.get("error") == "unauthorised":
            self._safe_flush()
            return 403, {"error": "forbidden", "reason": out.get("reason")}
        if out.get("ok") is not True:
            return (404, {"error": "not_found"}) if out.get("error") == "not_found" else (500, {"error": "engine_error"})
        try:
            self.flush_audit()  # the decision is on record before the request is released
        except Exception:
            return 503, {"error": "audit_failed"}  # not released: it stays held until its timeout (then refused)
        body = {"id": held_id, "action": action, "reason": authz["reason"]}
        if action == "stop":
            body["checkpoint"] = self._checkpoint(held_id, caller["actor"])  # before the request is released
        with self._lock:
            ev = self._events.get(held_id)
        if ev is not None:
            ev.set()
        return 200, body

    def paused(self, caller: dict, content: bool = False) -> tuple:
        held = _loads(self.engine.held_targets())
        if held.get("ok") is not True:
            return 500, {"error": "engine_error"}
        need = "read_content" if content else "read_paused"
        allowed = [h["id"] for h in held["held"] if self.authorize(caller, need, h["target"])["allowed"]]
        out = _loads(self.engine.list(self._clock(), content, json.dumps(allowed)))
        if out.get("ok") is not True:
            return 500, {"error": "engine_error"}
        return 200, {"paused": out["paused"]}

    def get_breakpoints(self, caller: dict) -> tuple:
        d = self.authorize(caller, "read_paused", {"workspace": caller.get("workspace"), "namespace": None})
        if not d["allowed"]:
            self.engine.record_denied(caller["actor"], "read_breakpoints", d["reason"], self._clock())
            self._safe_flush()
            return 403, {"error": "forbidden", "reason": d["reason"]}
        out = _loads(self.engine.breakpoints())
        return 200, {"breakpoints": out.get("breakpoints", [])}

    def set_breakpoints(self, body: Any, caller: dict) -> tuple:
        if not isinstance(body, dict) or not isinstance(body.get("breakpoints"), list):
            return 400, {"error": "invalid_request", "message": "expected {\"breakpoints\": [...]}"}
        clear = body.get("clear_stop") or []
        if not isinstance(clear, list) or not all(isinstance(c, str) for c in clear):
            return 400, {"error": "invalid_request", "message": "clear_stop must be a list of session keys"}
        bps, clr = json.dumps(body["breakpoints"]), json.dumps(clear)
        plan = _loads(self.engine.plan_breakpoints(bps, clr))
        if plan.get("error") == "invalid_breakpoints":
            return 400, {"error": "invalid_breakpoints", "errors": plan.get("errors", [])}
        if plan.get("ok") is not True:
            return 500, {"error": "engine_error"}
        reason = "grant"
        for target in plan["targets"] or [{"workspace": caller.get("workspace"), "namespace": None, "owner": None}]:
            d = self.authorize(caller, "change", target)
            if not d["allowed"]:
                self.engine.record_denied(caller["actor"], "set_breakpoints", d["reason"], self._clock())
                self._safe_flush()
                return 403, {"error": "forbidden", "reason": d["reason"]}
            reason = d["reason"]
        out = _loads(self.engine.set_breakpoints(bps, clr, caller["actor"], reason, self._clock()))
        if out.get("ok") is not True:
            return 500, {"error": "engine_error"}
        try:
            self.flush_audit()
        except Exception:
            return 503, {"error": "audit_failed"}
        return 200, {"count": out["count"]}


def facts_from_request(*, run_id: str, session: str, agent: str, model: str, client: str, turn: int,
                       bytes_original: int, bytes_sent: int, data: Optional[dict], is_subagent: bool,
                       guard_verdict: str, guard_rules: list, body_hash: str, content: Optional[str] = None) -> dict:
    """The request facts the core reads, from the parsed request body (ids, sizes and names; never message text,
    except `content`, which the caller sets only when content capture is on)."""
    tools = data.get("tools") if isinstance(data, dict) else None
    messages = data.get("messages") if isinstance(data, dict) else None
    results, name = 0, ""
    names = {}  # tool_use id -> tool name, from the assistant turns of this same request
    for m in messages if isinstance(messages, list) else []:
        if isinstance(m, dict) and m.get("role") == "assistant" and isinstance(m.get("content"), list):
            for b in m["content"]:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    names[b.get("id")] = str(b.get("name") or "")
    last = messages[-1] if isinstance(messages, list) and messages and isinstance(messages[-1], dict) else None
    if last and last.get("role") == "user" and isinstance(last.get("content"), list):
        for block in last["content"]:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                results += 1
                name = names.get(block.get("tool_use_id"), name)
    max_tokens = data.get("max_tokens") if isinstance(data, dict) else 0
    return {"run_id": run_id or "", "session": session or "", "agent": agent or "", "model": model or "",
            "client": client or "", "turn": int(turn or 0), "bytes_original": int(bytes_original),
            "bytes_sent": int(bytes_sent), "tools_count": len(tools) if isinstance(tools, list) else 0,
            "max_tokens": int(max_tokens) if isinstance(max_tokens, (int, float)) else 0,
            "is_subagent": bool(is_subagent), "tool_name": name or "", "tool_results": results,
            "guard_verdict": guard_verdict or "ok", "guard_rules": [str(r)[:100] for r in (guard_rules or [])][:20],
            "body_hash": body_hash, "content": content}
