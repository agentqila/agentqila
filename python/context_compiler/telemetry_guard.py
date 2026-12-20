"""Export guard (spec Phase A): enforced in Rust (cc_telemetry::guard::ExportGuard, as _core.TelemetryGuard).

This module keeps the host chore: the installation's HMAC key file. The key never leaves: it is not exported,
logged or returned by an API. Without a key, pseudonymized fields are dropped, never sent in clear.
"""
from __future__ import annotations

import logging
import os
import re
import secrets
import time
from pathlib import Path
from typing import Optional

from context_compiler import _core
from context_compiler.telemetry_catalog import FACTS_JSON

logger = logging.getLogger("context_compiler.telemetry")

KEY_ENV = "CC_TELEMETRY_KEY_PATH"
_KEY_RE = re.compile(r"[0-9a-f]{64}")
_HEX_RE = re.compile(r"[0-9a-f]*")


def default_key_path() -> Path:
    env = os.environ.get(KEY_ENV, "").strip()
    return Path(env) if env else Path.home() / ".context-compiler" / "telemetry.key"


def load_or_create_key(path=None) -> Optional[bytes]:
    """This installation's 32-byte HMAC key, created on first use with user-only permissions (mode 0600 on POSIX; on
    Windows the file inherits the user profile's ACL). None when it cannot be read or written: pseudonymized fields
    are then dropped, never sent in clear. A file with other content is left alone (delete it to rotate the key)."""
    p = Path(path) if path else default_key_path()
    last = None
    for _ in range(50):
        try:
            text = p.read_text(encoding="ascii").strip()
        except FileNotFoundError:
            text = None
        except (OSError, UnicodeDecodeError) as e:
            logger.warning("telemetry key unreadable (%s): pseudonymized fields are not exported", type(e).__name__)
            return None
        if text is not None:
            if _KEY_RE.fullmatch(text):
                return bytes.fromhex(text)
            # Empty, or a hex prefix that is still growing: another process created it and is writing it.
            if len(text) < 64 and _HEX_RE.fullmatch(text) and (text == "" or text != last):
                last = text
                time.sleep(0.02)
                continue
            logger.warning("telemetry key file is not 64 hex characters: pseudonymized fields are not exported "
                           "(delete the file to create a new key)")
            return None
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            logger.warning("telemetry key not created (%s): pseudonymized fields are not exported", type(e).__name__)
            return None
        try:
            fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        except FileExistsError:
            continue  # lost the race: read the winner's key
        except OSError as e:
            logger.warning("telemetry key not created (%s): pseudonymized fields are not exported", type(e).__name__)
            return None
        key = secrets.token_bytes(32)
        try:
            with os.fdopen(fd, "w", encoding="ascii") as fh:
                fh.write(key.hex())
            if os.name != "nt":
                os.chmod(str(p), 0o600)
        except OSError as e:
            logger.warning("telemetry key not written (%s): pseudonymized fields are not exported", type(e).__name__)
            try:
                p.unlink()  # never leave a half-written key behind
            except OSError:
                pass
            return None
        return key
    logger.warning("telemetry key not ready: pseudonymized fields are not exported")
    return None


def ExportGuard(level: str = "info", key: Optional[bytes] = None):  # noqa: N802 (a factory named like the type)
    """The Rust export guard over this host's catalog: .filter(signal, attrs), .take_dropped(), .conforms(...),
    .build_request(facts), .build_firings(firings, at, ids), .allows_level(level), .level, .pseudonyms_enabled,
    .dropped_total. An unknown level reads as info."""
    return _core.TelemetryGuard(FACTS_JSON, level, key)


def pseudonym(key: bytes, value) -> str:
    """HMAC-SHA256(key, str(value)) as 16 hex characters: what a pseudonymized field of value is exported as. The
    Rust guard computes it (there is no raw HMAC in _core). ValueError unless key is exactly 32 bytes."""
    p = _core.TelemetryGuard(FACTS_JSON, "info", key).pseudonym(str(value))
    if p is None:
        raise ValueError("telemetry pseudonym needs a 32-byte key")
    return p
