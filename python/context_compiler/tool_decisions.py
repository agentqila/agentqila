"""Tool decisions (spec Phase B), host side. What happened to each tool call the client just sent back is decided
in Rust (crates/cc-telemetry: classify.rs for outcomes, command classes and the versioned pattern table; tracker.rs
for the per-conversation gap and dedupe state), reading the request dicts in place. This module reads the
User-Agent, turns a classification into the `tool_decisions` trace step plus cc_tool_decisions rows, and keeps the
dev-only local capture file (CC_PROXY_CAPTURE_DECISIONS=1) used to confirm denied_rule / denied_hook wording.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any, Optional

from context_compiler import _core
from context_compiler.telemetry_catalog import TOOL_OUTCOMES, bounded_tool

logger = logging.getLogger("context_compiler.tool_decisions")

DECISION_OUTCOMES = ("rejected_user", "denied_rule", "denied_hook")
CAPTURE_ENV = "CC_PROXY_CAPTURE_DECISIONS"
CAPTURE_PATH_ENV = "CC_PROXY_CAPTURE_PATH"
CAPTURE_TEXT_LEN = 400

#: Per conversation (bounded LRU, in Rust): last tool-using response end and its request id; classified ids.
DecisionTracker = _core.DecisionTracker


def client_version(headers: Any) -> str:
    """The client's version from its User-Agent (claude-cli/2.1.291 -> 2.1.291), or ""."""
    for k, v in headers or ():
        if str(k).lower() == "user-agent":
            return _core.telemetry_client_version(str(v))
    return ""


def command_class(command: Any) -> str:
    """A Bash command's class (first token through a fixed vocabulary; git + subcommand), else other."""
    return _core.telemetry_command_class(command) if isinstance(command, str) else "other"


def classify(body: Any, client: str = "claude_code", version: str = "", keep_unclassified: bool = False) -> dict:
    """{"decisions": [{tool_use_id, tool, command_class, outcome, interrupted}], "unclassified_errors",
    "interrupted", "unclassified": [[tool, text]]} for the newest user turn of `body`. Never raises."""
    return _core.telemetry_classify(body, client, version, keep_unclassified)


class DecisionCapture:
    """Dev only (CC_PROXY_CAPTURE_DECISIONS=1): appends unmatched error results, redacted and cut to 400 characters,
    to a local JSON-lines file outside the repository, to confirm denied_rule / denied_hook wording from real
    sessions. Never raises."""

    def __init__(self, path: Any):
        self.path = Path(path)
        self._lock = threading.Lock()

    @classmethod
    def from_env(cls, env: Any) -> Optional["DecisionCapture"]:
        if (env.get(CAPTURE_ENV) or "").strip() != "1":
            return None
        default = Path.home() / ".context-compiler" / "decision-samples.jsonl"
        return cls(Path((env.get(CAPTURE_PATH_ENV) or "").strip() or default))

    def write(self, client: str, version: str, samples: list) -> None:
        from context_compiler import privacy_mode
        if privacy_mode.current_mode() != "standard":  # Encrypted / Sealed: no tool text is kept in this file
            return
        from context_compiler.secret_redact import redact_secrets
        try:
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as fh:
                    for tool, text in samples:
                        fh.write(json.dumps({"client": client, "client_version": version, "tool": bounded_tool(tool),
                                             "text": redact_secrets(str(text))[:CAPTURE_TEXT_LEN]}) + "\n")
        except Exception as e:
            logger.debug("decision sample not written: %s", type(e).__name__)


def tool_decisions_step(trace: Any, data: Any, run_ctx: Any, headers: Any, tracker: Any,
                        capture: Optional[DecisionCapture] = None) -> None:
    """Classify the tool results the client just sent, as the `tool_decisions` trace step plus one row per new
    decision in trace.tool_decisions (written to cc_tool_decisions by the TraceWriter). Runs on the request thread
    before compression; reads `data`, never changes it; never raises (a failure is an error step)."""
    t0 = time.perf_counter()

    def ms():
        return (time.perf_counter() - t0) * 1000

    try:
        from context_compiler.runs import conversation_key
        messages = data.get("messages") if isinstance(data, dict) else None
        conv = conversation_key(messages) if isinstance(messages, list) and messages else ""
        if conv and data.get("tools"):
            trace.decision_conv = conv  # this tool-using response's end starts the conversation's next gap
        policy = trace.policy if isinstance(getattr(trace, "policy", None), dict) else {}
        client = str(policy.get("client") or "unknown")
        version = client_version(headers)
        res = classify(data, client, version, keep_unclassified=capture is not None)
        if not res["decisions"]:
            trace.step("tool_decisions", "skipped", "no tool results in the newest user turn", duration_ms=ms())
            return
        fresh = [d for d in res["decisions"]
                 if not (tracker is not None and conv and d["tool_use_id"] and tracker.seen(conv, d["tool_use_id"]))]
        if not fresh:
            trace.step("tool_decisions", "skipped", "tool results already recorded (request sent again)",
                       duration_ms=ms())
            return
        gap, prev = (tracker.lookup(conv, float(trace.started_at)) if tracker is not None and conv
                     else (None, None))
        run_id = getattr(run_ctx, "run_id", None) if run_ctx is not None else None
        trace.tool_decisions = [{
            **d, "created_at": float(trace.started_at), "request_id": trace.request_id, "run_id": run_id,
            "conversation_id": conv[:64], "agent_id": str(getattr(trace, "agent_id", "") or "")[:255],
            "client": client[:32], "client_version": version[:32], "gap_ms": gap, "prev_request_id": prev,
        } for d in fresh]
        counts = Counter(d["outcome"] for d in fresh)
        refused = sum(counts[o] for o in DECISION_OUTCOMES)
        text = ", ".join(f"{counts[o]} {o}" for o in TOOL_OUTCOMES if counts[o])
        if gap is not None:
            text += f"; {gap} ms since the previous response (approval + tool run + client time)"
        trace.step("tool_decisions", "warned" if refused else "passed", text, duration_ms=ms(),
                   detail={"counts": dict(counts), "unclassified_errors": res["unclassified_errors"],
                           "interrupted": res["interrupted"], "gap_ms": gap, "client_version": version})
        if capture is not None and res["unclassified"]:
            capture.write(client, version, res["unclassified"])
    except Exception as e:
        trace.error("tool_decisions", e)

def response_finished(trace: Any, tracker: Any, at: Optional[float] = None) -> None:
    """End of a request (the proxy's do_POST finally): a tool-using request whose response was delivered
    (trace.response_ok: upstream status < 400, relayed to the client in full) starts its conversation's next
    approval gap. Upstream errors, unreachable upstreams, guard blocks and client disconnects start none, so the
    next decision's gap_ms is measured from the last response the user actually saw. Never raises."""
    try:
        conv = getattr(trace, "decision_conv", "") or ""
        if tracker is not None and conv and getattr(trace, "response_ok", False) is True:
            tracker.response_done(conv, str(trace.request_id), time.time() if at is None else float(at))
    except Exception as e:
        logger.debug("decision gap not started: %s", type(e).__name__)
