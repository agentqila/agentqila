"""Upstream timeouts and the overall deadline (proxy-hardening plan Task 5, D3/D4/D9).

The arithmetic is Rust (`_core.deadline_next`: the seconds the next blocking call may wait, or None once the overall
deadline passed); Python sets the socket timeouts (D3). An old `_core` without the binding uses the same rule below.

Environment (read once by `Timeouts.from_env`; invalid or 0 logs a warning and keeps the default; `inf` or `off`
disables that phase; the overall deadline still bounds every phase unless it is disabled too):
    CC_UPSTREAM_CONNECT_TIMEOUT  default 10 s     (a timeout here is `upstream_unreachable`, 502)
    CC_UPSTREAM_HEADER_TIMEOUT   default 600 s    (until the response headers; `upstream_header_timeout`, 504;
                                 a non-streamed call with extended thinking sends headers only after generating)
    CC_UPSTREAM_IDLE_TIMEOUT     default 300 s    (no bytes from the upstream for this long, per read)
    CC_UPSTREAM_DEADLINE         default 3600 s   (the whole upstream call; `upstream_deadline`, 504)
"""
from __future__ import annotations

import http.client
import logging
import math
import os
import socket
import time

try:
    from context_compiler import _core as _core_mod
except Exception:  # pragma: no cover
    _core_mod = None

logger = logging.getLogger("cc_proxy.upstream_deadline")

DEFAULTS = {"connect": 10.0, "header": 600.0, "idle": 300.0, "overall": 3600.0}
ENV = {"connect": "CC_UPSTREAM_CONNECT_TIMEOUT", "header": "CC_UPSTREAM_HEADER_TIMEOUT",
       "idle": "CC_UPSTREAM_IDLE_TIMEOUT", "overall": "CC_UPSTREAM_DEADLINE"}
_MAX_WAIT = 31_536_000.0


def _parse(raw, default, name):
    if raw is None or str(raw).strip() == "":
        return default
    s = str(raw).strip().lower()
    if s in ("off", "inf", "+inf", "infinity"):
        return math.inf
    try:
        v = float(s)
    except ValueError:
        v = None
    if v is None or not math.isfinite(v) or v <= 0:
        logger.warning("%s=%r is not valid (a positive number of seconds, or inf/off); using the default %s",
                       name, raw, default)
        return default
    return v


class Timeouts:
    """Seconds per phase; math.inf = disabled."""

    def __init__(self, connect=10.0, header=600.0, idle=300.0, overall=3600.0):
        self.connect, self.header, self.idle, self.overall = connect, header, idle, overall

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        return cls(**{k: _parse(env.get(ENV[k]), DEFAULTS[k], ENV[k]) for k in DEFAULTS})

    def status(self):
        """For /__cc_status.timeouts (None = disabled); `deadline_disabled_warning` when the overall deadline is off."""
        f = lambda v: None if math.isinf(v) else v  # noqa: E731
        out = {"upstream_connect_s": f(self.connect), "upstream_header_s": f(self.header),
               "upstream_idle_s": f(self.idle), "upstream_deadline_s": f(self.overall)}
        if math.isinf(self.overall):
            out["deadline_disabled_warning"] = True
        return out


class DeadlineExpired(socket.timeout):
    """The overall upstream deadline passed before a blocking call (a socket.timeout, so callers treat it alike)."""


class UpstreamRedirect(http.client.HTTPException):
    """The upstream answered 3xx (plan 2026-11-08): never followed nor relayed; public kind `upstream_redirect`."""

    def __init__(self, status):
        super().__init__(f"upstream answered {int(status)}")
        self.status = int(status)


class Deadline:
    """One upstream call's budget, started at creation (monotonic clock)."""

    def __init__(self, timeouts):
        self.t = timeouts
        self.start_ms = time.monotonic() * 1000.0
        self.phase = "connect"

    def overall_passed(self):
        if math.isinf(self.t.overall):
            return False
        return time.monotonic() * 1000.0 - self.start_ms >= self.t.overall * 1000.0

    def next_wait(self, phase):
        """Seconds the next blocking call in `phase` may wait; raises DeadlineExpired once the overall deadline passed.
        An unknown phase raises ValueError (a bug, never caught here)."""
        now_ms = time.monotonic() * 1000.0
        fn = getattr(_core_mod, "deadline_next", None)
        t = self.t
        if fn is not None:
            left = fn(self.start_ms, t.connect, t.header, t.idle, t.overall, phase, now_ms)
        else:
            if phase not in ("connect", "header", "idle"):
                raise ValueError("unknown_phase")
            rest = t.overall - max(0.0, now_ms - self.start_ms) / 1000.0
            left = None if rest <= 0 else min(getattr(t, phase), rest, _MAX_WAIT)
        if left is None or left < 0.001:
            raise DeadlineExpired("upstream_deadline")
        return left

    def arm(self, sock, phase):
        self.phase = phase
        if sock is not None:
            sock.settimeout(self.next_wait(phase))


def failure_kind(exc, deadline):
    """The public error kind (D9) for an exception raised while connecting or waiting for headers, or None when it is
    not a timeout (the caller keeps its own handling)."""
    if not isinstance(exc, (socket.timeout, TimeoutError)):
        return None
    if isinstance(exc, DeadlineExpired) or (deadline is not None and deadline.overall_passed()):
        return "upstream_deadline"
    if deadline is not None and deadline.phase == "connect":
        return "upstream_unreachable"
    return "upstream_header_timeout"  # headers, or a non-streamed body that stalls (idle): "did not respond in time"


def public_kind(exc, deadline):
    """The public error kind (D9) for any failure of an upstream call: the timeout kinds above; a malformed or cut
    reply (http.client.HTTPException, which RemoteDisconnected also is) `upstream_protocol_error`; any other socket
    or name error `upstream_unreachable`; a 3xx `upstream_redirect`; anything else `internal_error` (a bug: its detail goes to the log only)."""
    kind = failure_kind(exc, deadline)
    if kind is not None:
        return kind
    if isinstance(exc, UpstreamRedirect):
        return "upstream_redirect"
    if isinstance(exc, http.client.HTTPException):
        return "upstream_protocol_error"
    if isinstance(exc, OSError):
        return "upstream_unreachable"
    return "internal_error"
