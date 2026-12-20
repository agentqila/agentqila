"""The proxy's log set-up (operations audit finding 8): the level and an opt-in JSON format.

Default, unchanged: INFO, one text line per record, `2026-12-05 10:00:00 [AQ Proxy] message`.

Environment (read once at start):
    CC_LOG_LEVEL    DEBUG | INFO | WARNING | ERROR | CRITICAL (any case). Default INFO. A value that is none of
                    these keeps INFO and logs one warning.
    CC_LOG_FORMAT   `json`: one JSON object per line with `ts` (UTC, RFC 3339, milliseconds), `level`, `logger`,
                    `message`, and when known `request_id` (the id a public error carries as x-cc-request-id) and
                    `replica`; `exc` holds the traceback text when the record has one. `text` or unset: the default
                    line. Any other value keeps the text format and logs one warning.

The JSON format adds no information the text line lacks apart from the level, the logger name and the ids, so it is
bound by the same rule as the text log: fixed codes and type names, never request or reply content.
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Callable, Optional

LEVEL_ENV, FORMAT_ENV = "CC_LOG_LEVEL", "CC_LOG_FORMAT"
TEXT_FORMAT, TEXT_DATEFMT = "%(asctime)s [AQ Proxy] %(message)s", "%Y-%m-%d %H:%M:%S"
LEVELS = {"DEBUG": logging.DEBUG, "INFO": logging.INFO, "WARNING": logging.WARNING, "WARN": logging.WARNING,
          "ERROR": logging.ERROR, "CRITICAL": logging.CRITICAL}


class JsonFormatter(logging.Formatter):
    """One JSON object per record. `request_id` and `static` are read per record and must never raise."""

    def __init__(self, request_id: Optional[Callable[[], Optional[str]]] = None, static: Optional[dict] = None):
        super().__init__()
        self._request_id = request_id
        self.static = dict(static or {})

    def format(self, record: logging.LogRecord) -> str:
        t = record.created
        out = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + ".%03dZ" % int((t % 1) * 1000),
               "level": record.levelname, "logger": record.name, "message": record.getMessage()}
        if self._request_id is not None:
            try:
                rid = self._request_id()
            except Exception:  # noqa: BLE001
                rid = None
            if rid:
                out["request_id"] = str(rid)
        for k, v in self.static.items():
            if v is not None and k not in out:
                out[k] = v
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out, ensure_ascii=False, default=str)


def settings(env=None):
    """(level, format, problems): the level number, `text` or `json`, and the variables whose value was not valid."""
    env = os.environ if env is None else env
    problems = []
    raw = (env.get(LEVEL_ENV) or "").strip().upper()
    level = LEVELS.get(raw, logging.INFO)
    if raw and raw not in LEVELS:
        problems.append(LEVEL_ENV)
    fmt = (env.get(FORMAT_ENV) or "").strip().lower() or "text"
    if fmt not in ("text", "json"):
        problems.append(FORMAT_ENV)
        fmt = "text"
    return level, fmt, problems


def configure(env=None, request_id: Optional[Callable[[], Optional[str]]] = None, stream=None):
    """Set the root logger up as the proxy always did (`logging.basicConfig`: nothing happens when the process
    already configured logging), with the level and format from the environment. Returns the JsonFormatter when the
    JSON format is on (the proxy adds its replica id to `static` once it knows it), else None."""
    level, fmt, problems = settings(env)
    formatter = None
    if fmt == "json":
        handler = logging.StreamHandler(stream)
        formatter = JsonFormatter(request_id)
        handler.setFormatter(formatter)
        logging.basicConfig(level=level, handlers=[handler])
    elif stream is not None:
        logging.basicConfig(level=level, format=TEXT_FORMAT, datefmt=TEXT_DATEFMT, stream=stream)
    else:
        logging.basicConfig(level=level, format=TEXT_FORMAT, datefmt=TEXT_DATEFMT)
    for name in problems:
        logging.getLogger("cc_proxy").warning(
            "%s is not valid (%s); using the default", name,
            "DEBUG, INFO, WARNING, ERROR or CRITICAL" if name == LEVEL_ENV else "text or json")
    return formatter
