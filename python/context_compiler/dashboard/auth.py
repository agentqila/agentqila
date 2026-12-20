"""Authentication and roles for the AgentQila dashboard.

- Signed tokens: HMAC-SHA256 over a JSON payload with `security.token_secret()` (persistent), 24 h by default.
- A persistent user store (`security.users_path()`) with salted scrypt password hashes. The file is created with
  mode 0600 (owner-only on POSIX); on Windows it keeps the user profile's default ACL, nothing narrower.
- Roles with a permission matrix. access.py calls `Role.has_permission` for every route (deny by default).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from context_compiler.dashboard.permissions import allowed, permissions_for
from context_compiler.dashboard.security import (ADMIN_PASSWORD_ENV, MIN_PASSWORD_LEN, InsecureStartup,
                                                 is_default_password, is_loopback_host, token_secret)

logger = logging.getLogger("context_compiler.dashboard.auth")

TOKEN_EXPIRY_HOURS = int(os.environ.get("CC_TOKEN_EXPIRY_HOURS", "24"))
#: Sign-out revocation records kept at once (each lives until its token would have expired). When the list is full a
#: sign-out ends all of the account's sessions instead (the session version moves up), so it never grows past this.
REVOKED_SESSIONS_CAP = 20000
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")


# ── Roles ──

class Role:
    ADMIN = "admin"        # everything: config, rules, users, audit, purge, restore
    OPERATOR = "operator"  # read, stored content, operational writes (playground, datasets, annotations, run stops)
    VIEWER = "viewer"      # read metrics only
    CUSTODIAN = "custodian"  # approves and releases re-identification of a pseudonymised person, nothing else; not admin
    PUSHER = "pusher"      # the push token / a local pusher: POST /api/push only. Not assignable to accounts.

    ALL = [ADMIN, OPERATOR, VIEWER, CUSTODIAN]

    # The roles' permissions are the Rust action registry's answer (cc-catalog `decide`, role ceilings): this table is
    # a read-only view of it, not a second rule set. token: hold a workspace access token (every account role, never
    # pusher); push: the push token and admin.
    PERMISSIONS = {role: permissions_for(role) for role in (ADMIN, OPERATOR, VIEWER, CUSTODIAN, PUSHER)}

    @classmethod
    def has_permission(cls, role: str, permission: str) -> bool:
        return allowed(role, permission)


# ── Passwords ──

# OWASP's scrypt baseline: N=2^17, r=8, p=1 (about 128 MiB and ~100 ms per hash). Python's default maxmem (32 MiB)
# rejects N >= 2^15 at r=8, so both hashing and verifying pass maxmem explicitly; it also caps what a tampered stored
# hash with a huge N can make verify_password allocate (it fails with ValueError instead).
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2 ** 17, 8, 1
_SCRYPT_MAXMEM = 256 * 1024 * 1024


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=32,
                       maxmem=_SCRYPT_MAXMEM)
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, dk = stored.split("$")
        if algo != "scrypt":
            return False
        want = bytes.fromhex(dk)
        got = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p),
                             dklen=len(want), maxmem=_SCRYPT_MAXMEM)
        return hmac.compare_digest(got, want)
    except (ValueError, TypeError, OverflowError, MemoryError):
        return False  # malformed, legacy or absurd stored hash: never a match


_dummy_hash: Optional[str] = None


def _dummy_hash_value() -> str:
    """A hash to verify against for unknown usernames (equalises timing). Made on first use, not at import: one scrypt
    per process that sees an unknown name. A race only makes two equivalent hashes."""
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = hash_password(secrets.token_hex(8))
    return _dummy_hash


_REPLACE_WAIT_S = 2.0


def _replace(src: str, dst: Path) -> None:
    """os.replace, retried briefly on Windows: there a replace fails with "Access is denied" while another process or
    thread is replacing (or has open) the same target. POSIX rename has no such window, so it is never retried."""
    deadline = time.monotonic() + _REPLACE_WAIT_S
    while True:
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if os.name != "nt" or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


# ── User Store ──

@dataclass
class User:
    username: str
    password_hash: str
    role: str = Role.VIEWER
    created_at: float = field(default_factory=time.time)
    last_login: float = 0.0
    active: bool = True
    weak_password: bool = False  # shorter than MIN_PASSWORD_LEN (only possible for a loopback CC_ADMIN_PASSWORD)
    mfa: Optional[dict] = None  # the sealed TOTP record (mfa.py, format version 1); None: not enrolled
    token_version: int = 0  # session version: sign-in tokens carry it; a bump (reset, deactivate, role change) ends older ones
    display_name: str = ""  # profile page: what the person is called (the username stays the identity); "" = not set
    email: str = ""  # profile page: contact address, validated by the Rust core; "" = not set
    prefs: dict = field(default_factory=dict)  # profile page preferences (theme, ui_mode, ...): values the Rust core accepted
    api_keys: list = field(default_factory=list)  # personal API keys: {id, name, hash (sha256 of the secret), created_at, expires_at (0: none)}

    def check_password(self, password: str) -> bool:
        return verify_password(password, self.password_hash)


API_KEY_PREFIX = "aqk_"
API_KEY_LIMIT = 10  # personal keys per account
_KEY_ID = re.compile(r"^[0-9a-f]{12}$")


def _load_api_keys(raw: Any) -> list:
    """The stored personal keys of one account, validated (a malformed record fails the whole file, like any other)."""
    if raw in (None, []):
        return []
    if not isinstance(raw, list) or len(raw) > API_KEY_LIMIT:
        raise ValueError("bad api_keys")
    out = []
    for k in raw:
        if not isinstance(k, dict) or not _KEY_ID.match(str(k.get("id", ""))) or not re.fullmatch(r"[0-9a-f]{64}", str(k.get("hash", ""))):
            raise ValueError("bad api key record")
        out.append({"id": str(k["id"]), "name": str(k.get("name") or "")[:80], "hash": str(k["hash"]),
                    "created_at": float(k.get("created_at") or 0.0), "expires_at": float(k.get("expires_at") or 0.0),
                    "tv": int(k.get("tv") or 0)})
    return out


def _admins(users: Dict[str, User]) -> List[str]:
    return [u.username for u in users.values() if u.role == Role.ADMIN and u.active]


# How long a save waits for another process's lock on the users file. A save holds it for milliseconds (read,
# change, write); hashing happens before.
LOCK_WAIT_S = 5.0


def _try_lock(fd: int) -> bool:
    """Take an exclusive kernel lock on `fd` without blocking. False when another process holds it."""
    if os.name == "nt":
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    import fcntl
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _unlock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def _users_file_lock(path: Path) -> Iterator[None]:
    """An exclusive kernel lock (fcntl.flock on POSIX, msvcrt.locking on Windows) on a persistent `<name>.lock` file
    next to the users file, held while a save re-reads, changes and writes the file, so the running dashboard and
    `cc-dashboard --reset-admin-password` never lose each other's changes. The OS drops the lock when its holder
    exits or crashes, so there is no stale-lock guessing; the lock file itself is never removed. Waits up to
    LOCK_WAIT_S, then InsecureStartup; a lock file that cannot be opened is reported as such."""
    lock = path.with_name(path.name + ".lock")
    try:
        fd = os.open(str(lock), os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as e:
        raise InsecureStartup(f"cannot open the dashboard users lock file {lock} ({type(e).__name__}: "
                              f"{e.strerror or e}); check the permissions of {lock.parent}") from None
    try:
        deadline = time.monotonic() + LOCK_WAIT_S
        while not _try_lock(fd):
            if time.monotonic() >= deadline:
                raise InsecureStartup(f"the dashboard users file is locked by another process ({lock}) for more "
                                      f"than {LOCK_WAIT_S:g} s; retry when that cc-dashboard command has finished")
            time.sleep(0.02)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


# How long a users file may stay unreadable (OSError) while the dashboard runs before every sign-in is denied.
REFRESH_FAIL_S = 30.0


def one_time_password() -> str:
    """A strong random password (24 URL-safe characters) for the admin bootstrap and for admin resets."""
    return secrets.token_urlsafe(18)


class UserStore:
    """Users in a JSON file (`path`; None keeps them in memory). Written atomically with mode 0600: owner-only on
    POSIX; on Windows the mode only maps to "not read-only" and the file keeps the profile's default ACL.

    Several processes may share the file (the dashboard and `cc-dashboard --reset-admin-password`). Every change
    takes the file lock, re-reads the file, applies that one change to the fresh copy and writes it, so no process
    overwrites another's change. Reads re-load the file when it changed on disk (a stat per call), so a reset is seen
    by a running dashboard at once. A file that becomes invalid or disappears while running leaves no users (deny),
    never the last copy in memory."""

    def __init__(self, path: Optional[Path] = None):
        self._path = Path(path) if path is not None else None
        self._users: Dict[str, User] = {}
        self._stamp: Optional[tuple] = None
        # file-level state kept beside the users: `mfa_required`, and `revoked` (sign-out records, digest -> expiry)
        self._meta: dict = {}
        self._fail_since: Optional[float] = None
        self._fail_logged = False
        self._lock = threading.RLock()
        if self._path is not None:
            self._stamp = self._file_stamp()
            self._users = self._read()

    def _file_stamp(self) -> Optional[tuple]:
        try:
            st = os.stat(self._path)
        except FileNotFoundError:
            return None
        except OSError:
            return ("unreadable",)
        return (st.st_ino, st.st_mtime_ns, st.st_size)

    def _read(self) -> Dict[str, User]:
        """The users on disk (empty if there is no file). InsecureStartup if unreadable or not a valid users file."""
        try:
            raw = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError as e:
            raise InsecureStartup(f"cannot read the dashboard users file {self._path} ({type(e).__name__})") from e
        users: Dict[str, User] = {}
        try:
            doc = json.loads(raw)
            revoked = doc.get("revoked_sessions") or {}
            if not isinstance(revoked, dict):
                raise ValueError("bad revoked_sessions")
            self._meta = {"mfa_required": bool(doc.get("mfa_required", False)),
                          "revoked": {str(k): float(v) for k, v in revoked.items()}}
            for r in doc["users"]:
                mfa = r.get("mfa")
                if mfa is not None and not isinstance(mfa, dict):
                    raise ValueError("bad mfa record")
                u = User(username=str(r["username"]), password_hash=str(r["password_hash"]), role=str(r["role"]),
                         created_at=float(r.get("created_at") or 0.0), active=bool(r.get("active", True)),
                         weak_password=bool(r.get("weak_password", False)), mfa=mfa,
                         token_version=int(r.get("token_version", 0) or 0),
                         display_name=str(r.get("display_name") or ""), email=str(r.get("email") or ""),
                         prefs={str(k): str(v) for k, v in (r.get("prefs") or {}).items()}
                         if isinstance(r.get("prefs") or {}, dict) else {},
                         api_keys=_load_api_keys(r.get("api_keys")))
                if u.token_version < 0:
                    raise ValueError("bad token_version")
                if u.role not in Role.ALL or not USERNAME_RE.match(u.username):
                    raise ValueError(f"bad entry {u.username!r} (role {u.role!r})")
                users[u.username] = u
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            raise InsecureStartup(f"{self._path} is not a valid dashboard users file ({e}): fix or remove it") from e
        return users

    def _adopt(self, fresh: Dict[str, User]) -> None:
        for name, u in fresh.items():  # sign-in times live in memory only
            old = self._users.get(name)
            if old is not None:
                u.last_login = old.last_login
        self._users = fresh

    def _refresh(self) -> None:
        """Re-load when the file changed on disk since this store last read or wrote it."""
        if self._path is None:
            return
        with self._lock:
            stamp = self._file_stamp()
            if stamp == self._stamp:
                return
            try:
                fresh = self._read()
            except InsecureStartup as e:
                if isinstance(e.__cause__, OSError):
                    # Transient (Windows: open during a replace): keep the last copy and retry on the next call,
                    # but only for REFRESH_FAIL_S; a file that stays unreadable denies everyone.
                    now = time.monotonic()
                    if self._fail_since is None:
                        self._fail_since = now
                    if now - self._fail_since < REFRESH_FAIL_S:
                        return
                if not self._fail_logged:
                    logger.error("%s; no dashboard user can sign in until it is fixed", e)
                    self._fail_logged = True
                self._users = {}
                return  # stamp not updated: re-read on every call until the file is readable again
            self._fail_since, self._fail_logged = None, False
            self._adopt(fresh)
            self._stamp = stamp

    def _write(self, users: Dict[str, User]) -> None:
        now = time.time()
        live = {k: v for k, v in (self._meta.get("revoked") or {}).items() if v > now}  # expired records are dropped
        self._meta["revoked"] = live
        data = {"version": 1, "mfa_required": bool(self._meta.get("mfa_required", False)),
                **({"revoked_sessions": live} if live else {}), "users": [
            {"username": u.username, "password_hash": u.password_hash, "role": u.role, "created_at": u.created_at,
             "active": u.active, "weak_password": u.weak_password, **({"mfa": u.mfa} if u.mfa else {}),
             **({"token_version": u.token_version} if u.token_version else {}),
             **({"display_name": u.display_name} if u.display_name else {}), **({"email": u.email} if u.email else {}),
             **({"prefs": u.prefs} if u.prefs else {}), **({"api_keys": u.api_keys} if u.api_keys else {})}
            for u in users.values()]}
        # A fresh private temp file per save (mkstemp: O_EXCL, mode 0600 from creation), so hashes never land in a
        # stale or shared file and concurrent saves never interleave; fsync before the atomic replace so a crash
        # leaves either the old file or the new one, never a torn one.
        fd, tmp = tempfile.mkstemp(dir=str(self._path.parent), prefix=self._path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=1)
                f.flush()
                os.fsync(f.fileno())
            _replace(tmp, self._path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _mutate(self, change: Callable[[Dict[str, User]], Tuple[bool, Any]]) -> Any:
        """Apply one change: under the file lock, re-read the file, `change(users)` -> (changed, result) on that
        fresh copy, write it if changed. A change that raises writes nothing."""
        with self._lock:
            if self._path is None:
                return change(self._users)[1]
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with _users_file_lock(self._path):
                stamp = self._file_stamp()
                fresh = self._read()
                changed, result = change(fresh)
                if changed:
                    self._write(fresh)
                    stamp = self._file_stamp()
                self._adopt(fresh)
                self._stamp = stamp
            return result

    @staticmethod
    def _check_password(username: str, password: str, min_length: int) -> None:
        if is_default_password(username, password):
            raise ValueError("that password is a default password or equals the username")
        if len(password) < min_length:
            raise ValueError(f"password: at least {min_length} characters")

    def create_user(self, username: str, password: str, role: str = Role.VIEWER, *,
                    min_length: int = MIN_PASSWORD_LEN) -> User:
        if not USERNAME_RE.match(username or ""):
            raise ValueError("username: 1-64 letters, digits, '.', '_', '@' or '-'")
        if role not in Role.ALL:
            raise ValueError(f"role must be one of {', '.join(Role.ALL)}")
        self._check_password(username, password, min_length)
        password_hash = hash_password(password)  # slow: before the lock

        def change(users: Dict[str, User]) -> Tuple[bool, User]:
            if username in users:
                raise ValueError(f"User '{username}' already exists")
            users[username] = User(username=username, password_hash=password_hash, role=role,
                                   weak_password=len(password) < MIN_PASSWORD_LEN)
            return True, users[username]

        user = self._mutate(change)
        logger.info("Created user '%s' with role '%s'", username, role)
        return user

    def set_password(self, username: str, password: str, *, min_length: int = MIN_PASSWORD_LEN) -> None:
        self._check_password(username, password, min_length)
        password_hash = hash_password(password)

        def change(users: Dict[str, User]) -> Tuple[bool, None]:
            user = users.get(username)
            if user is None:
                raise ValueError(f"User '{username}' does not exist")
            user.password_hash = password_hash
            user.weak_password = len(password) < MIN_PASSWORD_LEN
            user.token_version += 1  # a reset ends the person's existing sessions
            return True, None

        self._mutate(change)

    def update_profile(self, username: str, *, display_name: Optional[str] = None, email: Optional[str] = None,
                       prefs: Optional[Dict[str, str]] = None) -> bool:
        """Store the person's own profile fields (values already validated by the Rust core). False: no such user.
        Never touches the password, role or session version."""
        def change(users: Dict[str, User]) -> Tuple[bool, bool]:
            user = users.get(username)
            if user is None:
                return False, False
            if display_name is not None:
                user.display_name = display_name
            if email is not None:
                user.email = email
            if prefs:
                user.prefs = {**user.prefs, **prefs}
            return True, True

        return bool(self._mutate(change))

    def bump_session(self, username: str) -> Optional[int]:
        """End every sign-in token of the account (the session version moves up). The new version, or None."""
        def change(users: Dict[str, User]) -> Tuple[bool, Optional[int]]:
            user = users.get(username)
            if user is None:
                return False, None
            user.token_version += 1
            return True, user.token_version

        return self._mutate(change)

    def revoke_session(self, token: str) -> bool:
        """Sign-out: record that this sign-in token is no longer a session. Only a token that verifies now is recorded
        (so nobody can fill the list with invented values); the record is the token's SHA-256 digest and its expiry,
        and it is dropped once the token would have expired anyway. The record is in the users file, so every
        dashboard process that shares the file refuses the token on its next request. When the list is full
        (REVOKED_SESSIONS_CAP) the account's session version moves up instead, which ends all of its sessions.
        False: not a valid token, nothing changed."""
        payload = verify_token(token)
        if payload is None:
            return False
        digest, exp = session_digest(token), float(payload.get("exp", 0))

        def change(users: Dict[str, User]) -> Tuple[bool, bool]:
            now = time.time()
            revoked = {k: v for k, v in (self._meta.get("revoked") or {}).items() if v > now}
            if digest in revoked:
                self._meta["revoked"] = revoked
                return False, True
            if len(revoked) >= REVOKED_SESSIONS_CAP:
                user = users.get(payload["sub"])
                if user is None:
                    return False, True  # no such account: the token is already refused
                user.token_version += 1
                self._meta["revoked"] = revoked
                return True, True
            revoked[digest] = exp
            self._meta["revoked"] = revoked
            return True, True

        return bool(self._mutate(change))

    def session_revoked(self, token: str) -> bool:
        """Whether a sign-out recorded this token (and it has not expired since)."""
        self._refresh()
        exp = (self._meta.get("revoked") or {}).get(session_digest(token))
        return exp is not None and exp > time.time()

    def revoked_count(self) -> int:
        """How many sign-out records are live."""
        self._refresh()
        now = time.time()
        return sum(1 for v in (self._meta.get("revoked") or {}).values() if v > now)

    def create_api_key(self, username: str, name: str, expires_days: int = 0) -> Optional[Tuple[str, dict]]:
        """Mint a personal API key for the account: `(key, public record)`. The key (`aqk_<id>_<secret>`) is returned once; only
        the sha256 of its secret is stored. None: no such account, or it already holds API_KEY_LIMIT keys."""
        key_id, secret = secrets.token_hex(6), secrets.token_urlsafe(32)
        now = time.time()
        rec = {"id": key_id, "name": (name or "").strip()[:80], "hash": hashlib.sha256(secret.encode()).hexdigest(),
               "created_at": now, "expires_at": now + max(0, int(expires_days)) * 86400 if expires_days else 0.0}

        def change(users: Dict[str, User]) -> Tuple[bool, bool]:
            user = users.get(username)
            if user is None or len(user.api_keys) >= API_KEY_LIMIT:
                return False, False
            rec["tv"] = user.token_version  # the key ends with the sessions: a reset, role change, deactivation or end-others bumps it
            user.api_keys.append(rec)
            return True, True

        if not self._mutate(change):
            return None
        return f"{API_KEY_PREFIX}{key_id}_{secret}", {k: v for k, v in rec.items() if k not in ("hash", "tv")}

    def list_api_keys(self, username: str) -> List[dict]:
        """The account's keys without their hashes, oldest first."""
        user = self.get_user(username)
        return [{k: v for k, v in rec.items() if k not in ("hash", "tv")} for rec in (user.api_keys if user else [])]

    def revoke_api_key(self, username: str, key_id: str) -> bool:
        def change(users: Dict[str, User]) -> Tuple[bool, bool]:
            user = users.get(username)
            if user is None:
                return False, False
            kept = [k for k in user.api_keys if k["id"] != key_id]
            if len(kept) == len(user.api_keys):
                return False, False
            user.api_keys = kept
            return True, True

        return bool(self._mutate(change))

    def user_for_api_key(self, token: str) -> Optional[User]:
        """The active account a personal key belongs to, or None (unknown, wrong secret, expired, account off). The role is
        read now, so a role change or a deactivation takes effect on the next request."""
        if not token.startswith(API_KEY_PREFIX):
            return None
        try:
            key_id, secret = token[len(API_KEY_PREFIX):].split("_", 1)
        except ValueError:
            return None
        if not _KEY_ID.match(key_id) or not secret:
            return None
        digest = hashlib.sha256(secret.encode()).hexdigest()
        self._refresh()
        now = time.time()
        for user in self._users.values():
            for rec in user.api_keys:
                if rec["id"] == key_id and hmac.compare_digest(rec["hash"], digest):
                    if rec["expires_at"] and rec["expires_at"] < now:
                        return None
                    if rec.get("tv", 0) < user.token_version:  # the account's sessions were ended after this key was made
                        return None
                    return user if user.active else None
        return None

    def get_user(self, username: str) -> Optional[User]:
        self._refresh()
        return self._users.get(username)

    def authenticate(self, username: str, password: str) -> Optional[User]:
        user = self.get_user(username)
        if user is None:
            verify_password(password, _dummy_hash_value())
            return None
        ok = user.check_password(password)  # first, so a disabled account times like a wrong password
        if ok and user.active:
            user.last_login = time.time()  # in memory only: no file write per sign-in
            return user
        return None

    def list_users(self) -> List[dict]:
        self._refresh()
        return [{"username": u.username, "role": u.role, "active": u.active, "last_login": u.last_login,
                 "created_at": u.created_at, "mfa": bool(u.mfa and not u.mfa.get("pending"))}
                for u in self._users.values()]

    # -- MFA (mfa.py holds the record's format; the code checks are decided in Rust) --

    @property
    def mfa_required(self) -> bool:
        """Whether every local account must have MFA (an admin setting kept in the users file)."""
        self._refresh()
        return bool(self._meta.get("mfa_required", False))

    def set_mfa_required(self, required: bool) -> None:
        def change(users: Dict[str, User]) -> Tuple[bool, None]:
            if bool(self._meta.get("mfa_required", False)) == bool(required):
                return False, None
            self._meta["mfa_required"] = bool(required)
            return True, None

        self._mutate(change)

    def mfa_begin(self, username: str, record: dict) -> None:
        """Store a pending record (replacing an earlier pending one). ValueError: unknown user or already enrolled."""
        def change(users: Dict[str, User]) -> Tuple[bool, None]:
            user = users.get(username)
            if user is None:
                raise ValueError(f"User '{username}' does not exist")
            if user.mfa and not user.mfa.get("pending"):
                raise ValueError("already_enrolled")
            user.mfa = dict(record)
            return True, None

        self._mutate(change)

    def mfa_activate(self, username: str, sealed: str, recovery: List[str], step: int) -> bool:
        """Turn the pending record whose secret is `sealed` into an active one. False when it changed meanwhile."""
        def change(users: Dict[str, User]) -> Tuple[bool, bool]:
            user = users.get(username)
            rec = user.mfa if user else None
            if not rec or not rec.get("pending") or rec.get("secret") != sealed:
                return False, False
            user.mfa = {**rec, "pending": False, "recovery": list(recovery), "last_step": int(step),
                        "enrolled_at": time.time()}
            return True, True

        return self._mutate(change)

    def mfa_accept_step(self, username: str, step: int) -> bool:
        """Record `step` as used; False when it is not newer than the last accepted one (two sign-ins racing with the
        same code: one wins)."""
        def change(users: Dict[str, User]) -> Tuple[bool, bool]:
            user = users.get(username)
            rec = user.mfa if user else None
            if not rec or rec.get("pending") or int(rec.get("last_step", -1)) >= int(step):
                return False, False
            rec["last_step"] = int(step)
            return True, True

        return self._mutate(change)

    def mfa_consume_recovery(self, username: str, code_hash: str) -> bool:
        """Remove one recovery code hash (single use); False when it is not there (a racing use took it)."""
        def change(users: Dict[str, User]) -> Tuple[bool, bool]:
            user = users.get(username)
            rec = user.mfa if user else None
            if not rec or rec.get("pending") or code_hash not in (rec.get("recovery") or []):
                return False, False
            rec["recovery"] = [h for h in rec["recovery"] if h != code_hash]
            return True, True

        return self._mutate(change)

    def mfa_reset(self, username: str) -> bool:
        """Remove a user's MFA (an admin action, or `cc-dashboard --reset-mfa`). False when there was none."""
        def change(users: Dict[str, User]) -> Tuple[bool, bool]:
            user = users.get(username)
            if user is None or not user.mfa:
                return False, False
            user.mfa = None
            return True, True

        return self._mutate(change)

    def admin_usernames(self) -> List[str]:
        """The active admins' usernames."""
        self._refresh()
        return _admins(self._users)

    def has_admin(self) -> bool:
        self._refresh()
        return bool(_admins(self._users))

    def weak_users(self) -> List[str]:
        self._refresh()
        return sorted(u.username for u in self._users.values() if u.weak_password)

    def update_role(self, username: str, role: str) -> bool:
        def change(users: Dict[str, User]) -> Tuple[bool, bool]:
            user = users.get(username)
            if user is None or role not in Role.ALL:
                return False, False
            if user.role == Role.ADMIN and role != Role.ADMIN and _admins(users) == [username]:
                return False, False  # never remove the last admin
            if user.role != role:
                user.token_version += 1  # old tokens end; the next sign-in carries the new role
            user.role = role
            return True, True

        return self._mutate(change)

    def set_active(self, username: str, active: bool) -> bool:
        """Enable or disable an account (a disabled one cannot sign in). False when unknown, or when it would
        disable the last active admin."""
        def change(users: Dict[str, User]) -> Tuple[bool, bool]:
            user = users.get(username)
            if user is None or (not active and _admins(users) == [username]):
                return False, False
            if user.active and not active:
                user.token_version += 1  # deactivation ends sessions (also for SCIM / SSO deactivation)
            user.active = bool(active)
            return True, True

        return self._mutate(change)

    def delete_user(self, username: str) -> bool:
        def change(users: Dict[str, User]) -> Tuple[bool, bool]:
            if username not in users or _admins(users) == [username]:
                return False, False  # never the last active admin
            del users[username]
            return True, True

        return self._mutate(change)

    def _make_admin(self, password: str, min_length: int = MIN_PASSWORD_LEN) -> None:
        """`admin` exists, is an active admin and has `password` (written only when something differs)."""
        self._check_password("admin", password, min_length)
        current = self.get_user("admin")
        seen_hash = current.password_hash if current is not None else None
        # Hash (slow) before the lock; re-hash inside only if another process changed admin's hash meanwhile.
        new_hash = None if current is not None and current.check_password(password) else hash_password(password)
        weak = len(password) < MIN_PASSWORD_LEN

        def change(users: Dict[str, User]) -> Tuple[bool, None]:
            user = users.get("admin")
            h = new_hash
            if user is None:
                users["admin"] = User(username="admin", password_hash=h or hash_password(password), role=Role.ADMIN,
                                      weak_password=weak)
                return True, None
            if h is None and user.password_hash != seen_hash and not user.check_password(password):
                h = hash_password(password)
            changed = h is not None
            if h is not None:
                user.password_hash, user.weak_password = h, weak
            if user.role != Role.ADMIN or not user.active:
                user.role, user.active, changed = Role.ADMIN, True, True
            return changed, None

        self._mutate(change)

    def ensure_admin(self, bind_host: str) -> Optional[str]:
        """Make sure an admin can sign in. `CC_ADMIN_PASSWORD`, when set, is the admin password on every start
        (refused if it is a default, or shorter than 12 characters off loopback). Otherwise, on a loopback bind with
        no admin yet, a random password is generated and returned once for the caller to print. Off loopback with
        neither, nothing is created and check_startup refuses."""
        env = os.environ.get(ADMIN_PASSWORD_ENV, "")
        local = is_loopback_host(bind_host)
        if env:
            if is_default_password("admin", env):
                raise InsecureStartup(f"{ADMIN_PASSWORD_ENV} is a default password: choose another")
            min_length = 1 if local else MIN_PASSWORD_LEN
            if len(env) < min_length:
                raise InsecureStartup(f"{ADMIN_PASSWORD_ENV} must be at least {MIN_PASSWORD_LEN} characters "
                                      f"on a non-loopback bind")
            self._make_admin(env, min_length)
            return None
        if self.has_admin() or not local:
            return None
        password = one_time_password()
        self._make_admin(password)
        return password

    def reset_admin_password(self) -> str:
        """A new random password for `admin` (created if missing, made an active admin). Returned once."""
        password = one_time_password()
        self._make_admin(password)
        return password


# ── Tokens ──

def create_token(username: str, role: str, *, ttl_s: Optional[int] = None, version: int = 0) -> str:
    """A signed token. `role` is informational: access.py takes the role from the user store. `version` is the
    user's `token_version` at issue (`ver` claim); version 0 is left out, as in tokens issued before it existed."""
    now = int(time.time())
    # `jti`: two sign-ins of one account are two tokens even in the same second, so a sign-out ends only its own
    payload = {"sub": username, "role": role, "iat": now,
               "exp": now + (TOKEN_EXPIRY_HOURS * 3600 if ttl_s is None else int(ttl_s)),
               "jti": secrets.token_hex(8)}
    if version:
        payload["ver"] = int(version)
    body = _b64encode(json.dumps(payload, separators=(",", ":")))
    sig = hmac.new(token_secret().encode(), body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def verify_token(token: str) -> Optional[dict]:
    """The payload of a token signed with the current secret and not expired, else None (never raises)."""
    try:
        body, sig = token.split(".")
        expected = hmac.new(token_secret().encode(), body.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig.encode(), expected.encode()):
            return None
        payload = json.loads(_b64decode(body))
        if not isinstance(payload, dict) or not isinstance(payload.get("sub"), str):
            return None
        if float(payload.get("exp", 0)) <= time.time():
            return None
        return payload
    except Exception:
        return None


def session_digest(token: str) -> str:
    """The key of a token's sign-out record: its SHA-256 digest (the token itself is never stored)."""
    return hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()


def session_current(payload: dict, user: User) -> bool:
    """Whether a verified token is still this user's session: its `ver` claim (absent = 0, a token issued before
    versions existed) is not below the stored `token_version`. A malformed claim is not current (fail closed)."""
    ver = payload.get("ver", 0)
    if isinstance(ver, bool) or not isinstance(ver, int):
        return False
    return ver >= user.token_version


# ── Audit Log ──

@dataclass
class AuditEntry:
    timestamp: float
    username: str
    action: str
    resource: str
    detail: str = ""
    ip: str = ""


class AuditLog:
    """In-memory audit log for compliance."""

    def __init__(self, max_entries: int = 10000):
        self._entries: List[AuditEntry] = []
        self._max = max_entries

    def log(self, username: str, action: str, resource: str, detail: str = "", ip: str = "") -> None:
        entry = AuditEntry(
            timestamp=time.time(), username=username,
            action=action, resource=resource, detail=detail, ip=ip,
        )
        self._entries.append(entry)
        if len(self._entries) > self._max:
            self._entries = self._entries[-self._max:]

    def query(self, limit: int = 100, username: str = "", action: str = "") -> List[dict]:
        entries = self._entries
        if username:
            entries = [e for e in entries if e.username == username]
        if action:
            entries = [e for e in entries if e.action == action]
        return [
            {"timestamp": e.timestamp, "username": e.username, "action": e.action,
             "resource": e.resource, "detail": e.detail, "ip": e.ip}
            for e in reversed(entries[-limit:])
        ]

    def export(self) -> List[dict]:
        return self.query(limit=len(self._entries))

    def persist_to_db(self, db_pool) -> int:
        """Flush audit log entries to PostgreSQL for permanent storage."""
        if not self._entries:
            return 0
        count = 0
        try:
            with db_pool.connection() as conn:
                for entry in self._entries:
                    conn.execute(
                        """INSERT INTO cc_audit_log (timestamp, username, action, resource, detail, ip)
                        VALUES (to_timestamp(%(ts)s), %(user)s, %(action)s, %(resource)s, %(detail)s, %(ip)s)
                        ON CONFLICT DO NOTHING""",
                        {"ts": entry.timestamp, "user": entry.username, "action": entry.action,
                         "resource": entry.resource, "detail": entry.detail, "ip": entry.ip},
                    )
                    count += 1
                conn.commit()
        except Exception:
            pass
        return count


# ── Helpers ──

def _b64encode(data: str) -> str:
    return base64.urlsafe_b64encode(data.encode()).decode().rstrip("=")


def _b64decode(data: str) -> str:
    padding = 4 - len(data) % 4
    if padding != 4:
        data += "=" * padding
    return base64.urlsafe_b64decode(data.encode()).decode()
