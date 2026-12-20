"""Runaway guard (docs/superpowers/specs/2026-10-12-runaway-guard-design.md): spend and turn limits, predicted cache
loss, loops, no progress and stop requests, checked per request before the proxy forwards it.

A thin wrapper over the Rust rule engine (crates/cc-rules, `_core.RuleEngine`): the guard's checks are the engine's
built-in rules, and user rules run on the same state. This module keeps the guard's Python API (the proxy, the
loader, the dashboard and the offline replay use it) and only converts arguments and results; there is no decision
logic here and no Python fallback (`_core` is required).

What the engine does, unchanged from the Python guard it replaced (golden vectors: tests/fixtures/guard_vectors.json):
- spend = recorded cost (incl. pre-boot bases from the loader) + this request's estimate (bytes scaled by the
  conversation's last tokens/bytes, at the run's average input price); limits per session (incl. subagents), per
  subagent run and per local day; turns = max(stored base, live turn), never a sum;
- loops: identical (tool, input hash) calls among the last LOOP_WINDOW calls; no progress: failed results in a row;
- cache loss: the request's fingerprint vs what its conversation's previous request cached (model switch, TTL
  expiry, system/tools change, history change) priced as a re-cache; a block only for a model switch; at most one
  expiry warning per session per EXPIRY_WARN_EVERY_S;
- ONE_SHOT blocks fire once per occurrence (the next request passes: the user chose to continue); warnings are
  deduplicated per occurrence key; when several blocks fire, the reported one follows the priority order.

In memory and cheap (the proxy's added p50 must stay under 2 ms): request bodies are read in place by the engine (no
JSON round trip). Fingerprints are opaque per-process digests: only meaningful inside the proxy process that took
them, never stored. Settings, rules, stop requests and the spend recorded before this process started arrive through
`apply_snapshot` (guard_store.GuardLoader, a background thread). Thread-safe. Callers fail open: they wrap every call
and forward the request on any error. A warning never changes a byte; a block is a Finding the proxy turns into an
HTTP 400.

Across proxy replicas (C3 R3 SO14; plan docs/superpowers/plans/2026-10-23-c3-r3-scale-out.md):
- settings, rules and stop requests reach every replica within 2 s (the snapshot hub wakes the loader);
- spend and turn bases of the roots active on this replica are re-read every 1 s from what every replica recorded
  (`refresh_bases`; the PostgresSink flushes within 1 s), so per-session, per-subagent and turn limits hold across
  replicas with staleness <= 2 s plus the request in flight;
- `max_concurrent_subagents` counts the other live replicas' in-flight subagent requests (the `guard_subagents`
  gauge, `set_remote_slots`; the local share while the counters are degraded);
- the workspace quotas are the `builtin.workspace_quota` rule over the shared `ws_rpm` / `ws_streams` counters
  (`GuardRequest.quota`); over a quota the proxy answers 429 `workspace_quota` with `Retry-After`;
- pattern state stays per replica (loop window, no-progress streak, cache-loss fingerprints, turn-sticky edits):
  under round-robin a loop or failure streak is detected after at most k x the threshold (k replicas), exactly with
  header affinity (hash on Authorization / x-api-key). Persisting it moves to R4 "Guard by level".
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from context_compiler import _core
from context_compiler.cost_tracker import DEFAULT_PRICING, MODEL_PRICING

PREFIX = "AgentQila guard: "
LOOP_WINDOW = 10
GUARD_PAGE = "the dashboard's Safety page"
_MAX_PENDING = 256  # issued tool calls per run awaiting their result (enforced by the engine)


@dataclass(frozen=True)
class Limit:
    warn: Optional[float]
    block: Optional[float]
    enabled: bool = True
    repeat: Any = None  # the warn rule's repeat ("crossing" / {"mode", "step"} / "per_turn" / "every_request"); None: default


#: scope -> (label, unit), in the dashboard's order.
_LABELS = {
    "session_usd": ("Session spend (incl. subagents)", "usd"),
    "subagent_usd": ("Subagent run spend", "usd"),
    "day_usd": ("Spend today (all runs)", "usd"),
    "session_turns": ("Turns per session", "turns"),
    "loop": (f"Identical tool call repeats (last {LOOP_WINDOW} calls)", "repeats"),
    "no_progress": ("Failed tool calls in a row", "errors"),
    "cache_loss_usd": ("Predicted cache loss (block: model switch only)", "usd"),
}


def _limits_of(settings_json: str) -> dict:
    v = json.loads(settings_json)
    return {k: Limit(v[k][0], v[k][1], bool(v[k][2]), v[k][3] if len(v[k]) > 3 else None) for k in _LABELS if k in v}


#: Defaults come from the engine's built-in rules (every block is off: the guard only warns until the user opts in).
DEFAULT_SETTINGS = _limits_of(_core.rules_to_settings("[]"))
#: scope -> (label, unit, default), for the dashboard and the settings API.
LIMITS = {k: (*_LABELS[k], d) for k, d in DEFAULT_SETTINGS.items()}
#: Blocks that fire once per occurrence: the next request with the same key passes (the user chose to continue).
ONE_SHOT = ("loop", "no_progress", "cache_loss_usd")
#: Cache-expiry warnings are shown at most once per session in this window (model switches: every occurrence).
EXPIRY_WARN_EVERY_S = 1800

#: The request's cache-relevant shape (model, system, tools, ordered history digests); opaque, per process.
Fingerprint = _core.RuleFingerprint

_PRICES_JSON = json.dumps({"models": [[k, v] for k, v in MODEL_PRICING.items()], "default": DEFAULT_PRICING})


@dataclass
class Finding:
    kind: str
    action: str           # "warn" | "block"
    message: str          # "AgentQila guard: <reason> — <how to change it>"
    usd: float = 0.0
    key: str = ""         # occurrence key: event dedupe and one-shot blocks


@dataclass
class GuardRequest:
    run_id: str
    root_run_id: str
    turn_seq: int
    conv: str
    model: str
    body_bytes: int
    request_id: str = ""
    fingerprint: Optional[Fingerprint] = None
    now: Optional[float] = None
    tool_use_id: str = ""  # subagent runs: the parent's Task/Agent call that spawned it (its result ends the run)
    client: str = ""       # client name (claude_code, ...): rule filters and request.client
    starts_turn: bool = False  # the request's last chat message is a human prompt (a new turn)
    subagent_type: str = ""  # subagent runs: the spawning call's subagent_type (rule filters)
    body: Any = None       # the request as sent upstream, read in place (request metrics, edit planning); the check
                           # never changes it: RunawayGuard.apply_edits applies a Decision's edits
    quota: Optional[dict] = None  # C3 R3 SO9: {workspace, facts: {workspace_requests_per_min,
                                  # workspace_active_streams}, limits: {rpm, streams}, streaming} for the
                                  # builtin.workspace_quota rule (passed through as is); None: no quota applies
    workspace: str = ""    # the run's workspace ("" in local mode): keys a restored conversation (CR17)
    context: Optional[str] = None  # C3 R3 CT27: the request's context facts as JSON (`_core.context_facts`);
                                   # None: no rule on a context fact fires

    @property
    def is_subagent(self) -> bool:
        return self.run_id != self.root_run_id


@dataclass
class Decision:
    findings: list = field(default_factory=list)
    events: list = field(default_factory=list)   # new cc_guard_events rows (deduplicated)
    block: Optional[Finding] = None
    cache: dict = field(default_factory=dict)    # cache_check step: action, note, detail
    runaway: dict = field(default_factory=dict)  # runaway_guard step: action, note, detail
    at: float = 0.0                              # guard clock at the check (request start: usage_meta["guard_at"])
    edits: list = field(default_factory=list)    # request edits from rules (dicts: action, field, value, rule_id,
                                                 # outcome done|overridden|skipped: <why>, action_index, op)
    actions: list = field(default_factory=list)  # host work from rules (dicts: action, params, rule_id); no
                                                 # warn/block (findings) and no throttles (wait_ms / slot_wait)
    firings: list = field(default_factory=list)  # rule firings (dicts), enforced and shadow
    wait_ms: int = 0                             # throttle: sleep this long before forwarding (≤ 60 000)
    slot_wait: bool = False                      # throttle: then poll RunawayGuard.slot_wait until it says go/over
    throttle: list = field(default_factory=list)  # throttle notes (dicts: rule_id, action, wait_ms, outcome)
    compress_level: Optional[int] = None         # compress_more: the level the host's compressor should use
    quota: Optional[dict] = None                 # the quota rule's answer: {state: off|allow|over|shadow|error,
                                                 # quota, retry_after, count, limit}; None without a quota input


#: The workspace quota built-in (C3 R3 SO9): its rule id and finding kind (the proxy answers it 429 with Retry-After).
QUOTA_RULE_ID = "builtin.workspace_quota"
QUOTA_KIND = "workspace_quota"


def message(reason: str, how: str) -> str:
    return f"{PREFIX}{reason} — {how}"


def finding_rule_id(f: Finding) -> str:
    """The id of the rule a Finding came from: a built-in kind maps to its warn or block rule (`stopped` to
    builtin.stopped); a user rule's kind is its id."""
    if f.kind == "stopped":
        return "builtin.stopped"
    if f.kind == QUOTA_KIND:
        return QUOTA_RULE_ID
    if f.kind in _LABELS:
        return f"builtin.{f.kind}" + (".block" if f.action == "block" else "")
    return f.kind


def digest(value: Any) -> bytes:
    """12-byte blake2b of str/bytes, or of an object's compact JSON (key order kept: what is sent)."""
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
    elif isinstance(value, str):
        raw = value.encode("utf-8", "surrogatepass")
    else:
        raw = json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8", "surrogatepass")
    return hashlib.blake2b(raw, digest_size=12).digest()


def history_digests(data: dict) -> tuple:
    """Per-process digests (ints) of the request's history pieces, in order: the same pieces cc_proxy._history_pieces
    lists (non-empty string content, text blocks, string tool_result content), each keyed by its (message, block)
    index. Computed in Rust over the dict in place; only comparable inside this process."""
    return _core.rules_history_digests(data)


def fingerprint(data: dict, pieces: Optional[list] = None) -> Fingerprint:
    """A request's cache-relevant shape as sent upstream: model, system, tools and its ordered history pieces,
    taken after compression. `pieces` None (the proxy) digests the history with history_digests(data); a list of
    (position, text) pairs digests exactly those (tests, replays). Only fingerprints made the same way are compared.
    tools/system are digested structurally in dict order (key order is part of the bytes sent, so of the cache key);
    1, 1.0 and true stay different. Per-process digests: never persisted."""
    return _core.rules_fingerprint(data, pieces)


def predict_cause(prev: Optional[Fingerprint], prev_at: float, uses_1h: bool, fp: Fingerprint,
                  now: float) -> Optional[str]:
    """Why this request will miss what the conversation's previous request cached, or None (predicted hit).
    Same causes, wording and TTL rule as llm_usage.miss_cause, from what the proxy sees before forwarding."""
    return _core.rules_predict_cause(prev, prev_at, uses_1h, fp, now)


INPUT_PARSE_MAX = 65536  # streamed tool input longer than this (in characters) is hashed as raw text, not parsed


class HashedInput(str):
    """A streamed tool input already hashed as raw text (it was over INPUT_PARSE_MAX, so its text was not kept):
    the hex digest input_hash would give for that text."""


def raw_input_hasher():
    """Incremental form of input_hash's raw-text hash: update with each piece's UTF-8 bytes, then
    HashedInput(h.hexdigest())."""
    return hashlib.blake2b(digest_size=12)


def input_hash(value: Any) -> str:
    """Hash of one tool call's input: a dict, or its streamed JSON text (parsed when ≤ 64 KB, so formatting doesn't
    matter), or a HashedInput. Equal inputs give equal hashes. Stays in Python: the value is the input's canonical
    json.dumps (sort_keys), which a Rust port could not reproduce byte for byte for every input."""
    if isinstance(value, HashedInput):
        return str.__str__(value)
    if isinstance(value, str):
        if len(value) > INPUT_PARSE_MAX:
            return digest(value).hex()
        try:
            value = json.loads(value or "{}")
        except ValueError:
            return digest(value).hex()
    return digest(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)).hex()


def _settings_json(settings: dict) -> str:
    """scope -> Limit as the engine's settings JSON ({scope: [warn, block, enabled]}, or {warn, block, enabled, repeat}
    when the Limit carries a repeat). A value that is not a Limit is passed through as is: the engine also accepts a
    [warn, block(, enabled)] list/tuple or a {"warn", "block", "enabled", "repeat"} dict, and rejects anything else
    (ValueError). Scopes the guard does not know are ignored (as they
    always were)."""
    out = {}
    for k, v in settings.items():
        if k not in DEFAULT_SETTINGS:
            continue
        if isinstance(v, Limit):
            out[k] = ([v.warn, v.block, v.enabled] if v.repeat is None
                      else {"warn": v.warn, "block": v.block, "enabled": v.enabled, "repeat": v.repeat})
        else:
            out[k] = v
    return json.dumps(out)


def _local_offset(now: float) -> int:
    """The machine's UTC offset (seconds east) at `now`."""
    return int(time.localtime(now).tm_gmtoff)


#: Rule actions the Decision carries elsewhere (findings / its block; wait_ms / slot_wait): left out of
#: Decision.actions.
_REPORTED = ("warn", "block", "delay", "rate_limit", "max_concurrent_subagents")


def _finding(f: dict) -> Finding:
    return Finding(f["kind"], f["action"], f["message"], f["usd"], f["key"])


class RunawayGuard:
    """The guard on one `_core.RuleEngine`. `clock` is injectable (tests, offline replay)."""

    def __init__(self, settings: Optional[dict] = None, max_tracked: int = 10_000, clock=time.time):
        self._clock = clock
        self._engine = _core.RuleEngine(max(1, int(max_tracked)))
        from context_compiler.rule_history import configured_key
        self._revision_key = configured_key()
        if self._revision_key is not None:
            self._engine.set_revision_key(self._revision_key)
        self._engine.set_prices(_PRICES_JSON)
        self._rules_lock = threading.Lock()
        self._settings_rules: list = []   # built-in rules from the last `settings` (empty: defaults)
        self._rules: list = []            # the last `rules` list (built-in overrides win, then user rules)
        self._builtins: list = []         # the built-in rules currently loaded
        self._loaded: Optional[str] = None
        self._stops: frozenset = frozenset()  # the stop requests last applied (diagnostics; the engine enforces them)
        self._minute: Optional[int] = None
        self._offset: Optional[int] = None
        try:
            self._sync_offset(float(clock()))  # the local offset from the start (refreshed once a minute)
        except Exception:
            pass  # an unusual clock: the first check sets it
        if settings:
            self.apply_snapshot(settings=settings)

    @property
    def engine(self):
        """The underlying `_core.RuleEngine`."""
        return self._engine

    @property
    def settings(self) -> dict:
        """scope -> Limit of the loaded built-in rules (the old settings view)."""
        return _limits_of(_core.rules_to_settings(json.dumps(self._builtins)))

    def rules(self) -> list:
        """The active rule set as dicts (built-ins first)."""
        return json.loads(self._engine.rules())

    def _sync_offset(self, now: float) -> None:
        """Day keys use the machine's local UTC offset at `now`, re-read once per minute (DST changes)."""
        minute = int(now // 60)
        if minute == self._minute:
            return
        try:
            off = _local_offset(now)
        except (OverflowError, OSError, ValueError):
            return
        if off != self._offset:
            self._engine.set_day_offset(off)
            self._offset = off
        self._minute = minute  # after the engine has the offset: a concurrent call never skips ahead of it

    # ── inputs ──
    def record_usage(self, meta: dict, usage: dict, now: Optional[float] = None) -> Optional[dict]:
        """One response's usage: spend counters and the conversation's cache state (committing the request's
        fingerprint, meta["guard_fp"]; meta["guard_at"] is when its check ran, the request's start). Without
        meta["conv"] the request's check did not run: spend only, no cache state. Returns the engine's Outcome."""
        run_id = meta.get("run_id")
        if not run_id or not isinstance(usage, dict):
            return None
        now = self._clock() if now is None else now
        self._sync_offset(now)
        try:
            guard_at = float(meta.get("guard_at") or 0.0) or None
        except (TypeError, ValueError):
            guard_at = None
        try:
            body_bytes = int(meta.get("request_bytes_sent") or 0)
        except (TypeError, ValueError):
            body_bytes = 0
        return self._engine.after_response(
            run_id=str(run_id), root_run_id=str(meta.get("root_run_id") or run_id), model=str(meta.get("model") or ""),
            client=str(meta.get("client") or ""), conv=str(meta.get("conv") or "") if "conv" in meta else None,
            usage=usage, body_bytes=body_bytes, guard_at=guard_at, fingerprint=meta.get("guard_fp"),
            request_id=str(meta.get("request_id") or ""), workspace=str(meta.get("workspace") or ""), now=now,
            **({"family": str(meta["family"])} if meta.get("family") else {}))

    def note_tool_call(self, run_id: str, tool_use_id: str, name: str, ihash: str) -> dict:
        """A tool call the model issued in `run_id` (streamed block or JSON reply)."""
        return self._engine.tool_call(str(run_id or ""), str(tool_use_id or ""), str(name or ""), str(ihash or ""),
                                      self._clock())

    def note_result(self, run_id: str, tool_use_id: str, is_error: Any) -> dict:
        """A tool_result sent back in `run_id`; counted once, and only for calls this guard saw issued."""
        return self._engine.tool_result(str(run_id or ""), str(tool_use_id or ""), bool(is_error), self._clock())

    def note_indirect_injection(self, run_id: str, count: int) -> None:
        """Indirect-injection hits withheld from a reply of `run_id` (C3 R4 RA29, a count): they add to the run's fact
        `request.indirect_injection`, which a Guard rule can act on at the run's next request."""
        self._engine.note_indirect_injection(str(run_id or ""), max(0, int(count)))

    def tick(self, now: Optional[float] = None) -> dict:
        """The periodic tick (tick-triggered rules)."""
        now = self._clock() if now is None else now
        self._sync_offset(now)
        return self._engine.tick(now)

    def apply_snapshot(self, settings: Optional[dict] = None, stops: Any = None, bases: Optional[dict] = None,
                       day: Optional[tuple] = None, rules: Optional[list] = None) -> None:
        """From the loader: stop requests (run ids), pre-boot bases {root: {"family_cost", "turns", "runs":
        {run_id: cost}}} (applied once per root), the day base (day key, cost before this process started; applied
        for the current day only), then the rules: `settings` (scope -> Limit, merged over the defaults) become the
        built-in rules, and `rules` (rule dicts) are validated and loaded with them — its built-in rules win over
        `settings` for their ids. An invalid rule set raises ValueError(list of {rule_id, field, message}) after
        everything else was applied, and the previous rules stay active."""
        if stops is not None:
            ids = frozenset(str(s) for s in stops)
            self._engine.set_stops(sorted(ids))
            self._stops = ids
        for root_id, b in (bases or {}).items():
            self._engine.set_base(str(root_id), float(b.get("family_cost") or 0.0), int(b.get("turns") or 0),
                                  {str(k): float(v or 0.0) for k, v in (b.get("runs") or {}).items()})
        if day is not None:
            self._engine.set_day_base(str(day[0]), float(day[1] or 0.0))
        if settings is not None or rules is not None:
            self._set_rules(settings, rules)

    def refresh_bases(self, bases: dict) -> None:
        """C3 R3 SO14: the spend and turns every replica recorded for roots active here, {root: {"family_cost",
        "turns", "runs": {run_id: cost}}} (as load_spend gives, read without the boot cut-off). The engine keeps each
        base at recorded − own live spend (only growing), so other replicas' spend counts against per-run limits."""
        for root_id, b in (bases or {}).items():
            self._engine.refresh_base(str(root_id), float(b.get("family_cost") or 0.0), int(b.get("turns") or 0),
                                      {str(k): float(v or 0.0) for k, v in (b.get("runs") or {}).items()})

    def active_roots(self, within_s: float = 60.0, limit: int = 200, now: Optional[float] = None) -> list:
        """Root runs with a request here in the last `within_s` seconds (most recent first)."""
        return self._engine.active_roots(self._clock() if now is None else now, float(within_s), int(limit))

    def _set_rules(self, settings: Optional[dict], rules: Optional[list]) -> None:
        with self._rules_lock:
            settings_rules = (json.loads(_core.rules_from_settings(_settings_json(settings)))
                              if settings is not None else self._settings_rules)
            rule_list = list(rules) if rules is not None else self._rules
            builtins = {r["id"]: r for r in settings_rules}
            user = []
            for r in rule_list:
                if isinstance(r, dict) and str(r.get("id") or "").startswith("builtin."):
                    builtins[str(r["id"])] = r
                else:
                    user.append(r)
            text = json.dumps(list(builtins.values()) + user)
            if text != self._loaded:
                self._engine.load_rules(text)  # ValueError on any error: nothing changes
                self._loaded = text
            self._settings_rules, self._rules, self._builtins = settings_rules, rule_list, list(builtins.values())

    def roots_needing_base(self, limit: int = 50) -> list:
        return self._engine.roots_needing_base(limit)

    def day_needs_base(self) -> Optional[tuple]:
        return self._engine.day_needs_base()

    def forget_conversations(self) -> None:
        """Drop every conversation's cache state (offline replay of a proxy restart)."""
        self._engine.forget_conversations()

    def restore_conversation(self, conv: str, last_at: float, uses_1h: bool, model: str, workspace: str = "") -> None:
        """A conversation the compile checkpoint restored after a restart (C3 R3 CR17): its first cache check
        predicts warm within the TTL instead of "first request since the proxy started". Keyed by `workspace` ("" in
        local mode) and the conversation, never the conversation alone."""
        self._engine.restore_conversation(str(conv or ""), float(last_at), bool(uses_1h), str(model or ""),
                                          workspace=str(workspace or ""))

    def conversation_uses_1h(self, run_id: str, conv: str, workspace: str = "") -> Optional[bool]:
        """Whether the tracked conversation writes the 1-hour cache (None when not tracked). Conversations are keyed
        by `workspace` ("" in local mode), run and conversation (C3 R3 SO24): two workspaces with the same first
        message never share cache state."""
        return self._engine.conversation_uses_1h(str(run_id or ""), str(conv or ""), workspace=str(workspace or ""))

    def table_sizes(self) -> dict:
        """Entries per engine table (diagnostics; every table is bounded by max_tracked)."""
        return self._engine.table_sizes()

    # ── the check ──
    def check(self, req: GuardRequest) -> Decision:
        now = self._clock() if req.now is None else req.now
        self._sync_offset(now)
        out = self._engine.before_request(
            run_id=req.run_id, root_run_id=req.root_run_id, turn_seq=int(req.turn_seq or 0), conv=req.conv,
            model=req.model, client=req.client, subagent_type=req.subagent_type, body_bytes=int(req.body_bytes or 0),
            request_id=req.request_id, tool_use_id=req.tool_use_id, now=now, starts_turn=bool(req.starts_turn), fingerprint=req.fingerprint,
            body=req.body, quota=None if req.quota is None else json.dumps(req.quota, separators=(",", ":")),
            workspace=str(req.workspace or ""), context=req.context)
        g = out.get("guard")
        if g is None:  # an engine invariant broke; the caller fails open
            raise RuntimeError("cc-rules engine returned no guard view")
        findings = [_finding(f) for f in g["findings"]]
        block = None
        if g["block"] is not None:
            b = g["block"]
            block = next((f for f in findings if f.action == "block" and f.key == b["key"]), None) or _finding(b)
        t = out.get("throttle") or {}
        level = next((e["value"] for e in out["edits"]
                      if e["action"] == "compress_more" and e["outcome"] == "done"), None)
        return Decision(findings=findings, events=g["events"], block=block, cache=g["cache"], runaway=g["runaway"],
                        at=g["at"], edits=out["edits"],
                        actions=[a for a in out["actions"] if a["action"] not in _REPORTED],
                        firings=out["firings"], wait_ms=int(t.get("wait_ms") or 0),
                        slot_wait=bool(t.get("slot_wait")), throttle=list(t.get("notes") or []),
                        compress_level=level, quota=g.get("quota"))

    # ── rule actions the host carries out ──
    @staticmethod
    def apply_edits(body: Any, edits: list) -> list:
        """Applies a Decision's `done` edits to the request dict in place (the engine planned and checks them; this
        only assigns): [(rule_id, outcome)] per edit. All or nothing: an edit that no longer applies leaves the body
        untouched and the done edits `failed: <why>`. Raises on an unexpected error (the caller forwards the original
        bytes)."""
        return _core.rules_apply_edits(body, edits)

    def edits_failed(self, run_id: str, turn_seq: int) -> None:
        """The host could not apply a turn start's edits: its sticky edits (switch_model, set_effort,
        disable_thinking kept for the turn) are dropped, so the rest of the turn is not changed either."""
        self._engine.edits_failed(str(run_id or ""), int(turn_seq or 0))

    def set_root_cap(self, root_run_id: str, usd: Any) -> None:
        """C3 R4 (AG20): an A2A task run's `spend_usd`: the engine blocks the root's requests (`task_spend_usd`) once
        its spend reaches it, whatever the configured limits. Anything but a positive number is ignored."""
        if isinstance(usd, bool) or not isinstance(usd, (int, float)):
            return
        self._engine.set_root_cap(str(root_run_id or ""), float(usd))

    def set_remote_slots(self, root_run_id: str, others: int, live: int = 1) -> None:
        """Subagent requests of a root other live replicas have in flight (the `guard_subagents` gauge less this
        replica's own level), or while the shared counters are degraded others=0 and `live` the replica count (each
        replica then allows its local share of `max_concurrent_subagents`). (0, 1): a single replica."""
        self._engine.set_remote_slots(str(root_run_id or ""), max(0, int(others)), max(1, int(live)))

    def quota_only(self, quota: dict, now: Optional[float] = None) -> dict:
        """The `builtin.workspace_quota` rule alone, for a request the guard does not check (no linked run, or the
        guard off): `{state: off|allow|over|shadow|error, quota, retry_after, count, limit}` plus `message` when
        over (the rule's switch and shadow mode hold). Raises on an engine error (the caller applies
        `cost_rules_fail`)."""
        t = self._clock() if now is None else now
        return json.loads(self._engine.quota_only(json.dumps(quota, separators=(",", ":")), t))

    def request_done(self, run_id: str, root_run_id: Optional[str], request_id: str) -> None:
        """A request ended (normal end, upstream error, client gone, exception, block): its subagent slot is
        released. Hosts call it on every completion path; slots also expire after 10 minutes."""
        self._engine.request_done(str(run_id or ""), str(root_run_id or ""), str(request_id or ""))

    def slot_wait(self, run_id: str, root_run_id: Optional[str], request_id: str,
                  now: Optional[float] = None) -> dict:
        """A request queued for a subagent slot (Decision.slot_wait) asks whether it may go: {state: go | wait |
        over, wait_ms, over: warn|block, rule_id, message}. Sleep wait_ms (outside any lock) between polls."""
        return self._engine.slot_wait(str(run_id or ""), str(root_run_id or ""), str(request_id or ""),
                                      self._clock() if now is None else now)

    # ── status (restart guard, /__cc_status, status line) ──
    def active_conversations(self, now: Optional[float] = None) -> list:
        """Main conversations whose cached prefix is still inside its TTL, costliest re-cache first: per run only its
        largest-prefix conversation (side calls such as title/quota checks don't count), and no subagent whose
        result already went back to its parent."""
        return self._engine.active_conversations(self._clock() if now is None else now)

    def status(self, session: Optional[str] = None, now: Optional[float] = None,
               checkpoint: Optional[dict] = None) -> dict:
        """Restart-guard status. `checkpoint` ({healthy, flushed_age_s}, the compile checkpoint's health, CR17): a
        healthy checkpoint flushed within 2 s makes a restart safe (it re-caches nothing) and adds `checkpoint`."""
        health = None
        if isinstance(checkpoint, dict):
            age = checkpoint.get("flushed_age_s")
            health = (bool(checkpoint.get("healthy")), None if age is None else float(age))
        return self._engine.status(self._clock() if now is None else now, session, health)
