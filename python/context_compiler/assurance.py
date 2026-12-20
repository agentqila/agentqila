"""Host I/O for native, purpose-bound assurance contracts. No decision fallback."""
import json
import os
import time
import uuid

from context_compiler import _core


class Refused(ValueError):
    """Fixed public refusal code; never includes request content or key material."""


def native(op, *, secret=None, **fields):
    function = getattr(_core, "assurance_handle", None)
    if function is None:
        raise Refused("assurance_core_required")
    response = json.loads(function(json.dumps({"op":op, **fields}, allow_nan=False), secret))
    if response.get("ok") is not True:
        raise Refused(response.get("error", "assurance_engine_unavailable"))
    return response["result"]


def seed(name):
    try:
        value = bytes.fromhex(os.environ.get(name, ""))
    except ValueError:
        value = b""
    if len(value) != 32:
        raise Refused("assurance_signing_key_required")
    return value


def install_id():
    value = os.environ.get("CC_INSTALL_ID", "")
    if not value:
        raise Refused("assurance_install_identity_required")
    return value


def sign(purpose, workspace, object_id, revision, audience, body, key, *, nonce=None, ttl=60, now=None, issuer=None):
    now = int(time.time()) if now is None else now
    claims = {"schema":1,"purpose":purpose,"issuer":issuer or install_id(),"audience":audience,"workspace":workspace,
        "object_id":str(uuid.UUID(object_id)),"nonce":nonce or str(uuid.uuid4()),"revision":revision,
        "issued_at":now,"expires_at":now+ttl}
    return native("sign", claims=claims, body=body, now=now, secret=key)["token"]
