"""Autowire's per-agent enrolment: connect a governed agent, or report it as a pending proposal.

For each agent the process governs (`AutoInstrument.govern`, the AgentCore entrypoint) this calls `rt.connect(agent=...)`.
When the application does not list the id (`agent_not_registered`) it sends `rt.propose_agent(...)`: a PENDING proposal
an administrator approves in the dashboard, never a registration (the decision is cc-embed's `agent_proposal`; this
module only sequences calls). With `register_agents="auto"` the proposal asks the server to register the id, which it
does only when the workspace setting `agents.auto_register` is on; the connect is then retried once.

It never raises into the host application: an outage or a refusal leaves the state `failed` and is looked at again no
sooner than `RECHECK_S`. A pending agent is re-checked at the same pace, so an approval turns it `connected` without a
restart. A dismissed agent is left alone. Names come from the framework object's own `name` / `agent_name` / `role`
(or the class name), reduced to the agent-id alphabet; no prompt or payload is ever read.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Callable, Optional

logger = logging.getLogger("context_compiler.agent_enrol")

MODES = ("propose", "auto", "off")
RECHECK_S = 60.0  # the soonest a pending or failed agent is looked at again
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_ATTRS = ("name", "agent_name", "role")


def valid_name(name: Any) -> bool:
    return isinstance(name, str) and _NAME.fullmatch(name) is not None


def _clean(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", value.strip()).strip("-_.")[:64].rstrip("-_.")
    return cleaned if valid_name(cleaned) else None


def agent_name_of(obj: Any, explicit: Optional[str] = None) -> str:
    """The agent id for a framework object: `explicit`, else its `name` / `agent_name` / `role`, else its class name."""
    for candidate in (explicit, *(getattr(obj, a, None) for a in _ATTRS)):
        got = _clean(candidate)
        if got:
            return got
    return _clean(type(obj).__name__) or "agent"


class Enrolment:
    """The agents one runtime has enrolled: `{connected, pending}`. Thread-safe; no network under the lock."""

    def __init__(self, rt: Any, mode: str = "propose", *, clock: Callable[[], float] = time.monotonic):
        if mode not in MODES:
            raise ValueError(f"register_agents must be one of {MODES}")
        self.rt, self.mode, self._clock = rt, mode, clock
        self._lock = threading.Lock()
        self._state: dict = {}  # agent -> {"state": ..., "next": monotonic time of the next look}

    def status(self) -> dict:
        with self._lock:
            return {"connected": sorted(a for a, s in self._state.items() if s["state"] == "connected"),
                    "pending": sorted(a for a, s in self._state.items() if s["state"] == "pending")}

    def enrol(self, agent: str, framework: Optional[str] = None) -> str:
        """`connected | pending | dismissed | failed | off`. Never raises."""
        if self.mode == "off" or not hasattr(self.rt, "connect") or not valid_name(agent):
            return "off"
        now = self._clock()
        with self._lock:
            held = self._state.get(agent)
            if held and (held["state"] in ("connected", "dismissed") or now < held["next"]):
                return held["state"]
            self._state[agent] = {"state": held["state"] if held else "failed", "next": now + RECHECK_S}  # one look at a time
        state = self._look(agent, framework)
        with self._lock:
            self._state[agent] = {"state": state, "next": self._clock() + RECHECK_S}
        return state

    def _look(self, agent: str, framework: Optional[str]) -> str:
        try:
            try:
                self.rt.connect(agent=agent)
                return "connected"
            except Exception as exc:  # noqa: BLE001 - classified below; nothing here may stop the host application
                if getattr(exc, "code", None) != "agent_not_registered":
                    raise
            with self._lock:
                held = (self._state.get(agent) or {}).get("state")
            if held == "pending":  # already reported: this look only checked whether it was approved
                return "pending"
            reply = self.rt.propose_agent(agent, framework, auto=self.mode == "auto")
            state = str((reply or {}).get("state") or "")
            if state == "registered":
                self.rt.connect(agent=agent)  # the server registered it (auto): connect once more
                return "connected"
            if state == "dismissed":
                logger.info("agent %r was dismissed by an administrator: it is not connected", agent)
                return "dismissed"
            logger.warning("agent %r is not registered on its application; proposed it for approval in the dashboard "
                           "(Workspace > Agents). It connects once an administrator approves it.", agent)
            return "pending"
        except Exception as exc:  # noqa: BLE001
            logger.info("agent %r not enrolled (%s)", agent, getattr(exc, "code", type(exc).__name__))
            return "failed"
