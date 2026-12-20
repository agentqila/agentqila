"""MFA for the dashboard's local password sign-in (security review F-12). A thin layer over the Rust core
(`idp.totp_*`, `idp.recovery_*`: RFC 6238 TOTP, recovery codes, constant-time comparison); this module seals the secret
for storage, shapes the stored record and runs the sign-in step. Nothing here decides a code.

Stored record (per user, in the users file, format version 1):
`{"v": 1, "secret": "mfa1:<marker>:<AES-256-GCM ciphertext>", "pending": bool, "recovery": [sha256 hex, ...],
"last_step": int, "enrolled_at": float}`. `<marker>` names the key: `e` = `CC_ENCRYPTION_KEY` (the installation key
the encryption manager uses elsewhere), `k` = a key derived from the installation token secret (used when no
`CC_ENCRYPTION_KEY` is set, so the secret is never stored in the clear). A new marker (envelope / KMS) can be added
without migrating older records. Secrets and codes are never logged or audited.

Sign-in (`login_gate`): enrolled -> a correct TOTP code (or an unused recovery code) in `otp` is required; not
enrolled but required by the installation -> `enrol` (the caller answers 403 `mfa_enrolment_required`); otherwise
`ok`. A wrong code is `bad` (the caller counts it in the sign-in FailureLimiter, like a wrong password). A TOTP code
is accepted once: its step is stored atomically (`UserStore.mfa_accept_step`), so a replayed code is `bad`."""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import time
from typing import Any, Optional

from context_compiler import idp

logger = logging.getLogger("context_compiler.mfa")

RECORD_VERSION = 1
ISSUER = "AgentQila"
_SECRET_RE = re.compile(r"^[A-Z2-7]{16,64}$")
_OTP_RE = re.compile(r"^\d{6}$")
KEY_ENV = "CC_ENCRYPTION_KEY"


def _key() -> tuple:
    """`(marker, 64-hex key)`: the installation encryption key when set and well formed, else one derived from the
    token secret (domain separated from the dashboard tokens)."""
    env = os.environ.get(KEY_ENV, "").strip()
    if len(env) == 64 and re.fullmatch(r"[0-9a-fA-F]{64}", env):
        return "e", env.lower()
    from context_compiler.dashboard.security import token_secret
    return "k", hmac.new(token_secret().encode(), b"cc-mfa-secret-key-v1", hashlib.sha256).hexdigest()


def seal(secret: str) -> str:
    """The storable form of a TOTP secret (`mfa1:<marker>:<ciphertext>`). Raises when nothing can encrypt."""
    from context_compiler.encryption import EncryptionManager
    marker, key = _key()
    ct = EncryptionManager(key=key).encrypt(secret)
    if not ct or ct == secret:
        raise RuntimeError("no encryption backend: the MFA secret was not stored")
    return f"mfa1:{marker}:{ct}"


def unseal(blob: Any) -> Optional[str]:
    """The TOTP secret of a stored blob; None for anything unreadable (wrong key, tampering, unknown format)."""
    if not isinstance(blob, str):
        return None
    parts = blob.split(":", 2)
    if len(parts) != 3 or parts[0] != "mfa1" or parts[1] not in ("e", "k"):
        return None
    marker, key = _key()
    if parts[1] != marker:
        return None  # sealed with a key that is no longer the configured one: not guessed at
    try:
        from context_compiler.encryption import EncryptionManager
        plain = EncryptionManager(key=key).decrypt(parts[2])
    except Exception:  # noqa: BLE001 - a bad blob is no secret
        return None
    return plain if isinstance(plain, str) and _SECRET_RE.match(plain) else None


def enrolled(user: Any) -> bool:
    rec = getattr(user, "mfa", None)
    return isinstance(rec, dict) and rec.get("v") == RECORD_VERSION and not rec.get("pending") \
        and isinstance(rec.get("secret"), str)


def begin(users: Any, username: str) -> Optional[dict]:
    """Start enrolment: a fresh secret stored sealed and pending. `{"secret", "uri", "issuer"}` (shown once), None
    when the core cannot make one. Raises ValueError for an unknown user, `AlreadyEnrolled` when MFA is active."""
    made = idp.totp_new(ISSUER, username)
    if made is None:
        return None
    users.mfa_begin(username, {"v": RECORD_VERSION, "secret": seal(made["secret"]), "pending": True,
                               "recovery": [], "last_step": -1, "enrolled_at": 0.0})
    return {"secret": made["secret"], "uri": made["uri"], "issuer": ISSUER}


def confirm(users: Any, user: Any, otp: str, now: Optional[int] = None) -> Optional[list]:
    """Activate a pending enrolment when `otp` is a valid code for its secret: the ten recovery codes (shown once),
    else None."""
    rec = getattr(user, "mfa", None)
    if not isinstance(rec, dict) or not rec.get("pending"):
        return None
    secret = unseal(rec.get("secret"))
    if secret is None or not isinstance(otp, str) or not _OTP_RE.match(otp.strip().replace(" ", "")):
        return None
    ok = idp.totp_verify(secret, otp, now)
    if not ok["valid"]:
        return None
    codes = idp.recovery_new()
    if codes is None:
        return None
    if not users.mfa_activate(user.username, rec["secret"], codes["hashes"], int(ok["step"])):
        return None
    return codes["codes"]


def login_gate(users: Any, user: Any, otp: Any, now: Optional[int] = None) -> str:
    """`ok` | `enrol` | `need` (an enrolled account, no code sent) | `bad` (a code that does not verify)."""
    if not enrolled(user):
        return "enrol" if users.mfa_required else "ok"
    if not isinstance(otp, str) or not otp.strip():
        return "need"
    rec = user.mfa
    code = otp.strip()
    secret = unseal(rec.get("secret"))
    if secret is None:
        return "bad"  # an unreadable secret never admits (recovery codes below still can)
    compact = code.replace(" ", "")
    if _OTP_RE.match(compact):
        out = idp.totp_verify(secret, compact, now, rec.get("last_step"))
        if out["valid"] and users.mfa_accept_step(user.username, int(out["step"])):
            return "ok"
        return "bad"
    idx = idp.recovery_check(code, rec.get("recovery") or [])
    if idx is not None and users.mfa_consume_recovery(user.username, rec["recovery"][idx]):
        return "ok"
    return "bad"


def now_s() -> int:
    return int(time.time())
