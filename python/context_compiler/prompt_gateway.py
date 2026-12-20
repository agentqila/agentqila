"""Gateway prompt resolution (Confident AI parity Task 9): a request opts in to a registry prompt with the `X-AQ-Prompt`
header, and only then does the proxy put the prompt's text into it. Nothing is ever injected implicitly.

The header (attacker-controlled, so strictly checked here before anything else reads it):

- `X-AQ-Prompt: <name>@<label>` (a label: `production`, `staging`, `latest` or a free label) or `<name>:v<N>` (a version
  number). Name `[a-z][a-z0-9_-]{0,63}`, label `[a-z][a-z0-9_-]{0,31}`, N 1-999999999 without a leading zero; ASCII
  only, at most 100 characters, exactly one header. Anything else (unicode, NUL, CR/LF, spaces, a repeated header) is
  400 `prompt_header_invalid`, and the value is never echoed.
- `X-AQ-Prompt-Vars: <JSON object>` (optional): the template variables, at most 16 KiB, no repeated key, values strings,
  numbers or booleans only (400 `prompt_variables_invalid`). The core substitutes them (closed substitution: a value is
  never re-scanned for placeholders); a missing or unused variable is refused by the core, not ignored.

The prompt is found by name in the caller's authenticated workspace only (the identity's workspace, never a header or a
body field): every prompt asset of that name is a candidate, and the one policy engine decides `read` on each for the
authenticated principal chain (`prompt_render` in `_core.catalog_handle`, contract 8: the decision, the resolve and
the render are one Rust call). A candidate the caller may not read is not a candidate: a prompt that does not exist and
one the caller may not read both answer 404 `prompt_not_found` with the same body. Two readable prompts of the name
(in two namespaces of the workspace) are 400 `prompt_ambiguous`.

Reference-mode prompts (Task 8b) have no text in the registry: `X-AQ-Prompt` naming one is 409
`prompt_reference_mode` (the app fetches the text from its own store) and nothing is sent. To record which version
the app used, it sends instead `X-AQ-Prompt-Used: <name>:v<N>` (an exact version only: a label can move between the
app's fetch and the request, so a recorded label would not say what was used). It is decided like a read
(`prompt_resolve`, the same candidates and 404 for missing and forbidden alike), never changes the request body, and
the trace gets the ids, the version, the content hash, `prompt_mode` and `prompt_recorded: true`. It works for an
inline prompt too. It is a separate header rather than a flavour of `X-AQ-Prompt` so that one header never means
both "inject" and "do not inject": a client that drops one header cannot turn a record into an injection. With
`X-AQ-Prompt` or `X-AQ-Prompt-Vars` in the same request it is 400 `prompt_header_conflict`. Like every `X-AQ-*`
header it is never forwarded upstream; a request without these headers is never touched.

Where the text goes (a fixed place, as a prefix of the client's own system text, which is kept after it):
Anthropic Messages `system` (a string gets `<text>\\n\\n<system>`, a block list gets a text block first); OpenAI Chat
Completions one `{"role": "system"}` message first; OpenAI Responses `instructions` (`<text>\\n\\n<instructions>`).
Any other route with the header is 400 `prompt_unsupported_route`.

Caching (no database round trip per request in the common case): the prompt rows of a name (asset ids and their
state) are kept per (workspace, name) for at most CACHE_TTL_S (5 s) and dropped on `invalidate()` (the proxy calls it
on every `cc_auth` / snapshot notification). The policy decision is never cached here: it is made on every request on
the policy snapshot and principal facts the tool gate already keeps fresh (cc_auth). So a revoked reader is refused at
the next request once the snapshot or facts move (immediately on the notification; within the facts TTL without a
healthy listener), and a moved label is seen within 5 s.

Fail closed: a request that opts in when the core lacks contract 8, the registry's database, the snapshot or the facts
cannot answer is 503 `prompt_registry_unavailable`; it is never sent on without its prompt. A request without the
header is never touched. Prompt text is never logged, put in a trace or an error: the trace gets `prompt_id`,
`prompt_version`, `prompt_label`, `prompt_hash` (the version's content hash) only."""
from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from context_compiler import catalog
from context_compiler import prompt_registry as pr

logger = logging.getLogger("context_compiler.prompt_gateway")

HEADER = "x-aq-prompt"
VARS_HEADER = "x-aq-prompt-vars"
USED_HEADER = "x-aq-prompt-used"
_USED = re.compile(r"([a-z][a-z0-9_-]{0,63}):v([1-9][0-9]{0,8})")
#: The freshness bound of the cached prompt rows (seconds). A label move is seen within it.
CACHE_TTL_S = 5.0
MAX_HEADER = 100
MAX_VARS = 16 * 1024
MAX_CANDIDATES = 16
MAX_ENTRIES = 256
_GRAMMAR = re.compile(r"([a-z][a-z0-9_-]{0,63})(?:@([a-z][a-z0-9_-]{0,31})|:v([1-9][0-9]{0,8}))")

#: Core error code -> (status, stable code). Anything not listed (and every engine failure) is 503.
_CORE = {"unknown_label": (400, "prompt_label_unknown"), "unknown_version": (400, "prompt_version_unknown"),
         "missing_var": (400, "prompt_variables_invalid"), "unknown_var": (400, "prompt_variables_invalid"),
         "bad_var_value": (400, "prompt_variables_invalid"), "value_too_large": (400, "prompt_variables_invalid"),
         "control_character": (400, "prompt_variables_invalid"), "render_too_large": (413, "prompt_too_large"),
         "bad_selector": (400, "prompt_header_invalid"), "reference_mode": (409, "prompt_reference_mode")}
#: Per-candidate structural answers: the candidate is not one (an asset the snapshot does not know yet, a scope or
#: workspace it cannot place, not a prompt, another name). Skipped like a denial; never a 503 for the request.
_NOT_A_CANDIDATE = frozenset({"unknown_scope", "unknown_node", "unknown_workspace", "not_a_prompt", "name_mismatch"})
_NOT_FOUND = "AgentQila: no prompt of this name and label can be used here"
_UNAVAILABLE = "AgentQila: the prompt registry is unavailable; the request was not sent"


class PromptRefusal(Exception):
    """A refusal with a stable code and a fixed message (never the header value or any prompt text)."""

    def __init__(self, status: int, code: str, message: str = ""):
        super().__init__(code)
        self.status, self.code, self.message = status, code, message or f"AgentQila: {code}"


def _unavailable() -> PromptRefusal:
    return PromptRefusal(503, "prompt_registry_unavailable", _UNAVAILABLE)


@dataclass(frozen=True)
class Resolved:
    prompt_id: str
    version: int
    label: Optional[str]
    hash: str
    text: Optional[str]  # None: recorded only (X-AQ-Prompt-Used), nothing to inject
    mode: str = "inline"

    def stamp(self) -> dict:
        """What a trace or an eval run records: ids, the version, the label and the content hash; never the text."""
        out = {"prompt_id": self.prompt_id, "prompt_version": self.version, "prompt_label": self.label,
               "prompt_hash": self.hash}
        if self.text is None:
            out.update(prompt_mode=self.mode, prompt_recorded=True)
        return out

    def __repr__(self) -> str:  # never the text
        return f"Resolved({self.prompt_id!r}, v{self.version}, {self.label!r})"


def _values(headers: Any, name: str) -> list:
    return [v for k, v in (headers or ()) if isinstance(k, str) and k.lower() == name]


def requested(headers: Any) -> bool:
    """Whether the request opts in (any of the three headers present, in any case)."""
    return any(isinstance(k, str) and k.lower() in (HEADER, VARS_HEADER, USED_HEADER) for k, _ in (headers or ()))


def record_only(headers: Any) -> bool:
    """Whether the request carries `X-AQ-Prompt-Used` (record the version, inject nothing)."""
    return bool(_values(headers, USED_HEADER))


def effective_headers(headers: Any, route_prompt: Optional[str]) -> Any:
    """The request's opt-in headers with its route's `prompt` (an upstream row's, validated by the core with this grammar)
    applied as if the client had sent it. A header carrying a different value is 400 `prompt_conflict` (an equal one is
    fine); the values are never echoed. A repeated header is left for `parse` to refuse. With `X-AQ-Prompt-Used` the
    result is the usual `prompt_header_conflict` (a route prompt injects; the app cannot also record)."""
    if not route_prompt:
        return headers
    values = _values(headers, HEADER)
    if not values:
        return [*(headers or ()), (HEADER, route_prompt)]
    if len(values) == 1 and values[0] != route_prompt:
        raise PromptRefusal(400, "prompt_conflict",
                            "AgentQila: the request's X-AQ-Prompt differs from the prompt its route sets; send one or the same")
    return headers


def parse_used(headers: Any) -> tuple:
    """(name, core selector, version) of `X-AQ-Prompt-Used`, or PromptRefusal (the value is never echoed)."""
    if _values(headers, HEADER) or _values(headers, VARS_HEADER):
        raise PromptRefusal(400, "prompt_header_conflict",
                            "AgentQila: send X-AQ-Prompt (inject) or X-AQ-Prompt-Used (record), not both")
    values = _values(headers, USED_HEADER)
    bad = PromptRefusal(400, "prompt_header_invalid", "AgentQila: X-AQ-Prompt-Used must be one name:vN")
    if len(values) != 1 or not isinstance(values[0], str):
        raise bad
    value = values[0]
    if not value or len(value) > MAX_HEADER or not value.isascii():
        raise bad
    m = _USED.fullmatch(value)
    if m is None or not pr.valid_name(m.group(1)):
        raise bad
    return m.group(1), f"{m.group(1)}#{m.group(2)}", int(m.group(2))


def _bad_header() -> PromptRefusal:
    return PromptRefusal(400, "prompt_header_invalid", "AgentQila: X-AQ-Prompt must be one name@label or name:vN")


def _bad_vars() -> PromptRefusal:
    return PromptRefusal(400, "prompt_variables_invalid",
                         "AgentQila: X-AQ-Prompt-Vars must be one JSON object of strings, numbers or booleans")


def _pairs(pairs: list) -> dict:
    out: dict = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("repeated key")
        out[k] = v
    return out


def _no_constant(name: str) -> Any:
    raise ValueError("non-finite number")


def parse(headers: Any) -> tuple:
    """(name, core selector, label or None, version or None, variables) of the opt-in headers, or PromptRefusal."""
    values = _values(headers, HEADER)
    if len(values) != 1 or not isinstance(values[0], str):
        raise _bad_header()
    value = values[0]
    if not value or len(value) > MAX_HEADER or not value.isascii():
        raise _bad_header()
    m = _GRAMMAR.fullmatch(value)
    if m is None:
        raise _bad_header()
    name, label, version = m.group(1), m.group(2), m.group(3)
    if not pr.valid_name(name):
        raise _bad_header()
    selector = f"{name}@{label}" if label is not None else f"{name}#{version}"
    raw = _values(headers, VARS_HEADER)
    variables: dict = {}
    if len(raw) > 1:
        raise _bad_vars()
    if raw:
        text = raw[0]
        if not isinstance(text, str) or len(text.encode("utf-8", "surrogatepass")) > MAX_VARS or "\x00" in text:
            raise _bad_vars()
        try:
            variables = json.loads(text, object_pairs_hook=_pairs, parse_constant=_no_constant)
        except (ValueError, RecursionError):
            raise _bad_vars() from None
        if not isinstance(variables, dict) or not all(
                isinstance(k, str) and type(v) in (str, int, float, bool)
                and not (type(v) is float and not math.isfinite(v)) for k, v in variables.items()):
            raise _bad_vars()  # NaN, Infinity and 1e400 (inf) are not JSON the core can take
    return name, selector, label, (int(version) if version is not None else None), variables


def inject(data: Any, family: str, text: str) -> None:
    """Put `text` in its fixed place for the client API shape (in place). PromptRefusal for a shape it cannot hold."""
    if not isinstance(data, dict):
        raise PromptRefusal(400, "prompt_body_invalid", "AgentQila: the request body is not a JSON object")
    bad = PromptRefusal(400, "prompt_body_invalid", "AgentQila: the request's system text has an unexpected shape")
    if family == "anthropic":
        system = data.get("system")
        if system is None or system == "":
            data["system"] = text
        elif isinstance(system, str):
            data["system"] = f"{text}\n\n{system}"
        elif isinstance(system, list):
            data["system"] = [{"type": "text", "text": text}, *system]
        else:
            raise bad
    elif family == "openai_chat":
        messages = data.get("messages")
        if not isinstance(messages, list):
            raise bad
        data["messages"] = [{"role": "system", "content": text}, *messages]
    elif family == "openai_responses":
        inst = data.get("instructions")
        if inst is None or inst == "":
            data["instructions"] = text
        elif isinstance(inst, str):
            data["instructions"] = f"{text}\n\n{inst}"
        else:
            raise bad
    else:
        raise PromptRefusal(400, "prompt_unsupported_route",
                            "AgentQila: X-AQ-Prompt is taken on Messages, Chat Completions and Responses only")


class PromptGateway:
    """Resolves the opt-in headers of one request for an authenticated identity. `pool`: a connection pool of the
    registry's database (`.connection(timeout=)`); `snapshot()`: the policy snapshot (the tool gate's, kept fresh by
    cc_auth); `chain(ident)`: the identity's principal2 chain (the facts cache). Both raise when they cannot answer."""

    def __init__(self, pool: Any, snapshot: Callable[[], Any], chain: Callable[[dict], list], *,
                 clock: Optional[Callable[[], float]] = None, ttl: float = CACHE_TTL_S, scoped: bool = True):
        self._pool, self._snapshot, self._chain = pool, snapshot, chain
        #: shared mode: candidates only from namespaces of catalogs bound to the caller's workspace; local mode (one
        #: user, one tenant, no bindings needed) reads the install's prompts of the name
        self.scoped = scoped
        self._clock = clock or time.monotonic
        self.ttl = min(float(ttl), CACHE_TTL_S)
        self._lock = threading.Lock()
        self._cache: dict = {}  # (workspace, name) -> (loaded_at, generation, [(asset_id, state)])
        self._gen = 0
        self.loads = 0

    def invalidate(self) -> None:
        with self._lock:
            self._gen += 1
            self._cache.clear()

    def _rows(self, workspace: str, name: str) -> list:
        key = (workspace, name)
        now = self._clock()
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None and hit[1] == self._gen and now - hit[0] < self.ttl:
                return hit[2]
            gen = self._gen
        try:
            with self._pool.connection(timeout=2.0) as conn:
                if self.scoped:  # the workspace -> catalog binding the core decides on, applied before the LIMIT
                    rows = conn.execute(
                        """SELECT a.asset_id, s.state FROM cc_assets a
                           JOIN cc_prompt_state s ON s.asset_id = a.asset_id
                           JOIN cc_namespaces n ON n.namespace_id = a.namespace_id
                           JOIN cc_workspace_bindings b ON b.catalog_id = n.catalog_id AND b.workspace_id = %s
                           WHERE a.kind = %s AND a.name = %s ORDER BY a.asset_id LIMIT %s""",
                        (workspace, pr.KIND, name, MAX_CANDIDATES)).fetchall()
                else:
                    rows = conn.execute(
                        """SELECT a.asset_id, s.state FROM cc_assets a JOIN cc_prompt_state s ON s.asset_id = a.asset_id
                           WHERE a.kind = %s AND a.name = %s ORDER BY a.asset_id LIMIT %s""",
                        (pr.KIND, name, MAX_CANDIDATES)).fetchall()
                try:
                    conn.rollback()
                except Exception:  # noqa: BLE001 - a read; nothing to keep
                    pass
        except Exception as e:  # noqa: BLE001 - fail closed; the type name only (a driver message may hold the DSN)
            logger.warning("prompt rows not read: %s", type(e).__name__)
            raise _unavailable() from None
        rows = [(str(r[0]), r[1]) for r in rows if isinstance(r[1], dict)]
        with self._lock:
            self.loads += 1
            if gen == self._gen:
                if len(self._cache) >= MAX_ENTRIES:
                    self._cache.clear()
                self._cache[key] = (now, gen, rows)
        return rows

    def resolve(self, ident: Any, headers: Any) -> Resolved:
        if record_only(headers):
            name, selector, version = parse_used(headers)
            label, variables, op = None, None, "prompt_resolve"
        else:
            name, selector, label, version, variables = parse(headers)
            op = "prompt_render"
        if (not isinstance(ident, dict) or ident.get("unattributed") is True
                or not isinstance(ident.get("workspace"), str) or not ident.get("workspace")):
            raise PromptRefusal(401, "prompt_identity_required",
                                "AgentQila: X-AQ-Prompt needs an AgentQila credential bound to a workspace")
        workspace = ident["workspace"]
        if not catalog.core_supports_prompts():
            raise _unavailable()
        try:  # before the rows: a missing name and an unreadable one answer alike, also under an outage
            snap, chain = self._snapshot(), self._chain(ident)
        except Exception as e:  # noqa: BLE001 - fail closed
            logger.warning("prompt policy unavailable: %s", type(e).__name__)
            raise _unavailable() from None
        rows = self._rows(workspace, name)
        if not rows:
            raise PromptRefusal(404, "prompt_not_found", _NOT_FOUND)
        hits, errors = [], []
        for asset, state in rows:
            fields = {"selector": selector} if op == "prompt_resolve" else {"selector": selector, "vars": variables}
            out = pr.ask(snap, op, chain, workspace, asset, state, **fields)
            if out.get("ok") is True and out.get("allowed") is False:
                continue  # may not read it: not a candidate (and never said to exist)
            if out.get("ok") is not True:
                code = str(out.get("error") or "engine_error")
                if code in _NOT_A_CANDIDATE:
                    continue
                if code not in _CORE:
                    logger.warning("prompt resolve failed: %s", code[:40])
                    raise _unavailable()
                errors.append(code)
                continue
            v = out.get("version") if isinstance(out.get("version"), dict) else {}
            if type(v.get("number")) is not int or not isinstance(v.get("id"), str):
                raise _unavailable()
            if op == "prompt_resolve":  # record only: never the text, even of an inline prompt
                hits.append(Resolved(asset, v["number"], None, v["id"], None, pr.mode_of(state)))
                continue
            text = out.get("text")
            if not isinstance(text, str):
                raise _unavailable()
            hits.append(Resolved(asset, v["number"], label, v["id"], text))
        if len(hits) > 1:
            raise PromptRefusal(400, "prompt_ambiguous",
                                "AgentQila: more than one prompt of this name can be read in this workspace")
        if hits:
            return hits[0]
        if errors:
            status, code = _CORE[errors[0]]
            if "prompt_reference_mode" in [_CORE[c][1] for c in errors]:
                raise PromptRefusal(409, "prompt_reference_mode",
                                    "AgentQila: this prompt is in reference mode: its text is in your own store, not the "
                                    "registry; send X-AQ-Prompt-Used: name:vN to record the version instead")
            if code == "prompt_label_unknown":
                return_msg = f"AgentQila: prompt label '{label}' is not set"  # the label passed the grammar
            elif code == "prompt_version_unknown":
                return_msg = f"AgentQila: prompt version {version} does not exist"
            else:
                return_msg = f"AgentQila: {code} ({errors[0]})"
            raise PromptRefusal(status, code, return_msg)
        raise PromptRefusal(404, "prompt_not_found", _NOT_FOUND)
