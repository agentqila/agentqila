"""AgentQila's LiteLLM hook for `asserted` inbound identity (C3 R3 gateways, G10-G11).

LiteLLM calls AgentQila as its provider with a AQ `gateway_key`. In the gateway's `asserted` mode, AQ learns
who the person behind each call is from `X-CC-Assertion`, which this hook signs per request:
`v1.<b64url(json{gw, sub, ws, iat, nonce})>.<b64url(HMAC-SHA256)>`, made by the Rust core (`gateway_assert_sign`)
with a secret the client never sees.

Load it in the LiteLLM proxy config::

    litellm_settings:
      callbacks: context_compiler.integrations.litellm_gateway.proxy_handler_instance

and set, in LiteLLM's environment:

- `CC_LITELLM_GATEWAY_ID`: the gateway id AQ registered (`gw_...`).
- `CC_LITELLM_ASSERTION_SECRET` (the value) or `CC_LITELLM_ASSERTION_SECRET_FILE` (a file holding it): the same
  secret as the gateway's `assertion_secret_ref` in AQ, at least 32 bytes.
- `CC_LITELLM_USER_MAP`: a JSON file `{"<litellm user_id>": "<cc principal id>"}`. Only mapped users are asserted.

The workspace comes from the LiteLLM key's metadata (`cc_workspace`), so a key belongs to one AQ workspace.

It also sends LiteLLM's call id (`data["litellm_call_id"]`, the `litellm_call_id` of the spend-log row) as
`X-CC-Gateway-Call-Id`, which AQ records as the inbound request's gateway call id, so reconciliation matches the
request to its log row by call id rather than by fingerprint. A client's copy is removed first; an id that is not 1-128
of `A-Z a-z 0-9 _ . : -` is not sent. Loading the hook in any inbound mode adds the call id; it signs an assertion only
when configured (mapped user, workspace, secret).

Fails closed: any error (no mapping, no workspace, a weak or missing secret, a core without contract 3, ...) leaves
**no** assertion, so AQ refuses the call `forwarded_identity_required`. A client-supplied `X-CC-Assertion` (forwarded
by LiteLLM's client header forwarding) is always removed first, so only an assertion this hook signed reaches AQ.
`litellm` is never imported at module import time unless it is installed (the base class is taken when available)."""
from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger("context_compiler.integrations.litellm_gateway")

ENV_GATEWAY = "CC_LITELLM_GATEWAY_ID"
ENV_SECRET = "CC_LITELLM_ASSERTION_SECRET"
ENV_SECRET_FILE = "CC_LITELLM_ASSERTION_SECRET_FILE"
ENV_USER_MAP = "CC_LITELLM_USER_MAP"
WORKSPACE_KEY = "cc_workspace"
HEADER = "X-CC-Assertion"
CALL_ID_HEADER = "X-CC-Gateway-Call-Id"
_CALL_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_GATEWAY_ID = re.compile(r"gw_[0-9a-f]{16}")


def _base() -> type:
    try:  # the LiteLLM base class when LiteLLM is installed (the proxy loads this module), else a plain object
        from litellm.integrations.custom_logger import CustomLogger  # type: ignore[import-not-found]
        return CustomLogger
    except Exception:  # noqa: BLE001 - not installed (tests, docs): the hook still works as a plain object
        return object


def _field(obj: Any, name: str) -> Any:
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def strip_assertions(data: Any) -> None:
    """Remove every client-supplied `X-CC-Assertion` and `X-CC-Gateway-Call-Id` (any case) from the request's
    forwarded headers."""
    if not isinstance(data, dict):
        return
    own = {HEADER.lower(), CALL_ID_HEADER.lower()}
    for key in ("headers", "extra_headers"):
        h = data.get(key)
        if isinstance(h, dict):
            for name in [n for n in h if isinstance(n, str) and n.lower() in own]:
                del h[name]


def call_id(data: Any) -> Optional[str]:
    """LiteLLM's call id of the request when it is a valid id (1-128 of `A-Z a-z 0-9 _ . : -`, no AQ token), else
    None."""
    v = data.get("litellm_call_id") if isinstance(data, dict) else None
    return v if isinstance(v, str) and _CALL_ID.fullmatch(v) and "ccwt_" not in v.lower() else None


class CCAssertionHook(_base()):  # type: ignore[misc]
    """A LiteLLM `CustomLogger` whose `async_pre_call_hook` adds a signed `X-CC-Assertion` to the provider call.
    Arguments override the environment (tests); `now` is the clock (Unix seconds)."""

    def __init__(self, gateway_id: Optional[str] = None, secret: Optional[str] = None,
                 user_map: Optional[Any] = None, *, env: Optional[dict] = None,
                 now: Callable[[], float] = time.time) -> None:
        try:
            super().__init__()
        except Exception:  # noqa: BLE001 - a base class with another signature: nothing of it is needed
            pass
        self._gateway_id, self._secret, self._user_map = gateway_id, secret, user_map
        self._env, self._now = env, now
        self._map_cache: Optional[tuple] = None  # (path, mtime, mapping)

    # -- configuration (read per call: the environment may be set after import) --
    def _envget(self, name: str) -> Optional[str]:
        env = os.environ if self._env is None else self._env
        v = env.get(name)
        return v if isinstance(v, str) and v.strip() else None

    def gateway_id(self) -> Optional[str]:
        g = self._gateway_id or self._envget(ENV_GATEWAY)
        return g.strip() if isinstance(g, str) and _GATEWAY_ID.fullmatch(g.strip()) else None

    def secret(self) -> Optional[str]:
        """The secret as the core takes it (base64), None when missing, unreadable or shorter than 32 bytes."""
        from context_compiler import gateway_core
        raw = self._secret if self._secret is not None else self._envget(ENV_SECRET)
        if raw is None:
            path = self._envget(ENV_SECRET_FILE)
            if path is not None:
                try:
                    raw = Path(path).expanduser().read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError) as e:
                    logger.warning("assertion secret file not readable: %s", type(e).__name__)
                    raw = None
        return gateway_core.secret_b64(raw)

    def user_map(self) -> dict:
        """`{litellm user id: cc principal id}` (entries that are not two ids are dropped); {} when unreadable."""
        m = self._user_map if self._user_map is not None else self._envget(ENV_USER_MAP)
        if isinstance(m, dict):
            raw = m
        elif isinstance(m, (str, Path)):
            p = Path(m).expanduser()
            try:
                mtime = p.stat().st_mtime
                if self._map_cache and self._map_cache[:2] == (str(p), mtime):
                    return self._map_cache[2]
                raw = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                logger.warning("user map not readable: %s", type(e).__name__)
                return {}
        else:
            return {}
        out = {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, str) and k
               and _ID.fullmatch(v)} if isinstance(raw, dict) else {}
        if isinstance(m, (str, Path)):
            self._map_cache = (str(p), mtime, out)
        return out

    # -- signing --
    def assertion(self, user_id: Any, metadata: Any) -> Optional[str]:
        """The signed assertion for a LiteLLM user (mapped) acting in the key's workspace, or None."""
        from context_compiler import gateway_core
        gw, secret = self.gateway_id(), self.secret()
        sub = self.user_map().get(user_id) if isinstance(user_id, str) else None
        ws = metadata.get(WORKSPACE_KEY) if isinstance(metadata, dict) else None
        if gw is None or secret is None or sub is None or not (isinstance(ws, str) and _ID.fullmatch(ws)):
            return None
        out = gateway_core.assert_sign(secret=secret, gw=gw, sub=sub, ws=ws, iat=int(self._now()))
        a = out.get("assertion") if out.get("ok") else None
        return a if isinstance(a, str) else None

    async def async_pre_call_hook(self, user_api_key_dict: Any, cache: Any, data: dict, call_type: Any) -> dict:
        """LiteLLM's pre-call hook: drop any client `X-CC-Assertion`, then add this hook's (in `extra_headers`, the
        headers LiteLLM sends to the provider). Never raises: on any error no assertion is added."""
        try:
            strip_assertions(data)
            cid = call_id(data)
            if cid is not None:
                extra = data.get("extra_headers")
                if not isinstance(extra, dict):
                    extra = data["extra_headers"] = {}
                extra[CALL_ID_HEADER] = cid
            a = self.assertion(_field(user_api_key_dict, "user_id"), _field(user_api_key_dict, "metadata"))
            if a is not None and isinstance(data, dict):
                extra = data.get("extra_headers")
                if not isinstance(extra, dict):
                    extra = data["extra_headers"] = {}
                extra[HEADER] = a
        except Exception as e:  # noqa: BLE001 - fail closed: no header, AQ refuses forwarded_identity_required
            logger.warning("AQ assertion not added: %s", type(e).__name__)
            try:
                strip_assertions(data)
            except Exception:  # noqa: BLE001
                pass
        return data


#: The instance LiteLLM's `callbacks` setting names.
proxy_handler_instance = CCAssertionHook()
