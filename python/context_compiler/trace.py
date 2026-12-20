"""Execution trace: what each AgentQila component did to one request.

One TraceRecorder per proxied request. Components call `step(...)` as they
run. Content pieces are collected through `trace.sink`, passed to
`intercept_value(steps=...)`. After the response, a TraceWriter folds them into
cc_trace_steps rows (`rows()`) and inserts them on a background thread.

Everything here is fail-open: a broken trace never affects the request.
Exceptions are recorded by type name only, since driver errors can carry DSNs.
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
import uuid
from typing import Any, Optional

from context_compiler.secret_redact import redact_secrets
from context_compiler.trace_content import _RANK, aggregate_content, compression_tokens
from context_compiler.metrics.workspace_queue import set_current_workspace

logger = logging.getLogger("context_compiler.trace")

ACTIONS = ("skipped", "applied", "warned", "blocked", "passed", "error")

#: Actions that count as a component having "fired" (passed/skipped do not).
FIRED_ACTIONS = ("applied", "warned", "blocked", "error")

#: What a stage "acted" means in the pipeline graph: it changed, warned about or stopped the request. An error
#: is counted apart (never as acted), and a skipped step means the stage did not run.
ACTED_ACTIONS = ("applied", "warned", "blocked")

#: How to switch a stage on, for the graph's "off" boxes. Every entry names a switch the proxy really reads
#: (proxy/cc_proxy.py: PROMPT_CFG, TOOL_DECISIONS_ENABLED, GUARD_ENABLED, _vault_key, STORE_CONTENT, DEBUG_LOG_PATH,
#: the policy's auto_cache rule, the database and the exporter); a stage with no entry has no switch.
STAGE_SWITCHES = {
    "prompt_scoring": 'set "prompt_scoring": {"enabled": true} in cc.config.json (needs the Postgres metrics_dsn and '
                      "the httpx package); CC_PROXY_PROMPT_SCORING=0 forces it off",
    "ask_first": 'set "prompt_scoring": {"enabled": true, "ask_first": "shadow" or "block"} in cc.config.json',
    "tool_decisions": "on unless CC_PROXY_TOOL_DECISIONS=0; it needs a trace writer (Postgres or OpenTelemetry export)",
    "checkpoint": ("on unless CC_PROXY_CHECKPOINT=0 (local mode: ~/.context-compiler/checkpoint/; shared mode needs "
                   "CC_CHECKPOINT_KEY)"),
    "cache_check": "on unless CC_PROXY_GUARD=0",
    "stale_truncate": ("off by default: set CC_STALE_TRUNCATE=shadow (records what it would cut, changes nothing) "
                       "or on (its cache signal comes from the cache-miss guard). Anthropic Messages only"),
    "cache_guard": "on unless CC_CACHE_MISS_ACTION=off (the guard's own protection of a warm cache stays on)",
    "runaway_guard": "on unless CC_PROXY_GUARD=0",
    "rule_actions": "on unless CC_PROXY_GUARD=0",
    "pii_vault": "on by default (key from CC_VAULT_KEY or ~/.context-compiler/vault.key); CC_VAULT=0 turns it off",
    "content_moderation": "on unless CC_MODERATION=0",
    "reply_moderation": "on unless CC_MODERATION=0",
    "vault_restore": "on with the PII vault (CC_VAULT=0 turns both off)",
    "auto_cache": "on for Anthropic requests from clients that set no cache_control of their own (never Claude Code); "
                  'turn it on or off per pair in cc.config.json "policies", e.g. {"anthropic+sdk": {"auto_cache": true}}',
    "cbe_eval": "needs a Postgres metrics_dsn in cc.config.json",
    "content_store": "set CC_PROXY_STORE_CONTENT=1 (text is stored redacted, or as vault tokens with CC_VAULT_KEY)",
    "debug_log": "set CC_PROXY_DEBUG_LOG=1 (or a file path); entries are redacted",
    "runs_db": "set a Postgres metrics_dsn in cc.config.json",
    "otel_export": 'set "otel": {"enabled": true} in cc.config.json (CC_PROXY_OTEL=0 forces it off)',
    "live_feed": "start the dashboard (the proxy pushes to CC_DASHBOARD_URL, default 127.0.0.1:8741)",
    "decision_summary": "shared mode only (install_mode shared); local mode records no decision JSON",
}

#: What a stage would act on, for its box tooltip (shown whatever its state).
STAGE_NOTES = {
    "dictionary": ("Rewords prose with a phrase dictionary and shorthand (e.g. \"for example\" → \"e.g.\"). It only "
                   "acts on unprotected prose such as RAG, memory or agent text. It never touches tool output (exact "
                   "file and command text), system prompts, skills, tool schemas, user messages or the model's own "
                   "replies, so on Claude Code traffic nothing is eligible: that is by design, not a fault."),
    "stale_truncate": ("Replaces OLD tool results and old Write/Edit tool inputs over 2 KB with a short marker (tool, id, size, hash, first and last 200 bytes, how to re-fetch), but only when the provider cache is already cold, because a cut in a warm cache re-writes everything after it at 1.25x instead of reading it at 0.1x. Blocks cut once are cut identically on later turns so the new prefix stays cacheable. Never touches the latest result, errors, images, unanswered calls, system or tools. Gated by a cost model (per-request and monthly extra-cost caps). Default off; shadow only records. Counts, sizes, hashes and codes only, never content."),
    "checkpoint": ("Keeps which level and sentences each item was first compiled with, so a restarted proxy sends "
                   "the bytes it sent before and the provider's prompt cache still hits. Stores keyed digests and "
                   "parameters, never content; a pin that does not verify is a cold compile. Counts only: restored, "
                   "pinned, mismatched, or cold with a reason."),
    "auto_cache": ("Plans Anthropic cache_control breakpoints (at most 4: last tool, end of the system prompt, the "
                   "previous user turn, the last message) for a client that sets none, so the stable prefix is read "
                   "from the prompt cache. Mode per provider+client in cc.config.json \"policies\" (\"auto_cache\"): "
                   "advisory (the default: reports what it would add and the estimated saving, request unchanged), "
                   "apply (adds them; one-shot calls skipped) or off. Never below the model's minimum cacheable "
                   "length; never for a client that places its own markers (Claude Code)."),
    "content_moderation": ("Scans user text and tool results for harmful content (hate, harassment, sexual content, "
                           "violence, self-harm, extremism, weapons, drugs) and applies the builtin.moderation.* guard "
                           "rules: warn, redact the match, or block the request. Sexual content involving minors is "
                           "always blocked; self-harm is never blocked. Counts only, never the matched text."),
    "pii_vault": ("Replaces PII with format-preserving tokens minted for this request before compression, so the "
                  "model never sees the real values; the reply gets them back in Vault restore."),
    "reply_moderation": ("Moderates the reply's text and tool_use inputs as they stream, under the same "
                         "builtin.moderation.* rules: a redact rule replaces the match, a block rule withholds the "
                         "rest of the block. It reads tokenized text, never the restored values."),
    "vault_restore": ("Restores the PII vault's tokens to their real values in the reply's text and tool_use inputs "
                      "before the client sees them. Only tokens minted from this request are restored; counts only."),
    "cache_guard": ("Predicts a prompt-cache miss before the request is sent, names the cause (ours, system_changed, "
                    "tools_changed, model_changed, ttl_expired, history_edited, breakpoint_moved, first_request, "
                    "unknown) and prices the extra cost. CC_CACHE_MISS_ACTION: warn (default), block_above_usd=N "
                    "(409 cache_miss_cost; retry with X-CC-Confirm-Cache-Miss: 1) or off. When our own compression "
                    "would change a warm prefix, the original prefix is sent. Hashes, sizes and numbers only."),
    "tool_filter": ("Shared mode: removes the tools the caller's workspace and principal are not granted from the "
                    "request before the provider sees them; a tool_choice forcing one is refused. Ids, tool keys and "
                    "codes only."),
    "budget": ("Shared mode: the workspace's budget for the month (cc-rules budget.rs) before anything else works "
               "on the request. Within budget or warned: the bytes are unchanged; exhausted under block: 400 "
               "budget_exhausted; counters unreadable under fail closed: 503. Ids and numbers only."),
    "tool_withhold": ("Shared mode: a call to a withheld tool in the reply is replaced by a notice before anything "
                      "else (moderation, restore, the guard) sees it. Tool keys and codes only."),
    "prompt": ("Only when the request opts in with X-AQ-Prompt (name@label or name:vN): the registry prompt the "
               "caller may read in its workspace, rendered by the core, put first in the system text. Records "
               "prompt_id, prompt_version, prompt_label and prompt_hash only, never the text; a missing, unreadable "
               "or unavailable prompt refuses the request (404 prompt_not_found, 400, 503). A reference-mode prompt is never "
               "injected (409 prompt_reference_mode); X-AQ-Prompt-Used: name:vN records the version used (passed, "
               "prompt_recorded) without changing the request."),
    "run_tracker": "Links the request to its run and turn (new turn, loop request, retry, subagent). Reads only.",
    "rule_actions": ("Guard rules' request edits (switch_model, cap_max_tokens, set_effort, disable_thinking, "
                     "add_note, compress_more), throttles, and host actions queued (notify, record, tag). Runs in "
                     "the guard's check: \"ran\" is the runaway guard's count; a row is written only when a rule "
                     "acted."),
    "debug_hold": ("Debug mode (CC_PROXY_DEBUG=1): a row only when a debugger held the request, with how long it was "
                   "held and how it ended (continued, rejected, stopped, timed out). Ids, numbers and codes only."),
    "tool_calls": ("Tool calls in the reply: counted, fed to the guard's loop check and used to link subagent runs. "
                   "Reads only; never changes a byte."),
    "cbe_eval": "Online CBE evaluation of the reply, written to cc_cbe_evaluations off the request path.",
    "content_store": "Gate-protected text pairs (redacted or vault tokens, never raw) written to cc_content.",
    "debug_log": "The redacted, rotated debug log of every piece the compressor touched.",
    "runs_db": "Postgres writes for this request: trace steps, the run delta, tool decisions, usage and packets.",
    "otel_export": "This request's OpenTelemetry record (catalogued fields only), exported off the request path.",
    "live_feed": "Packets pushed to the dashboard's live (SSE) feed.",
    "decision_summary": ("Shared mode: the request's canonical decision JSON (who, workspace, project, tools allowed "
                         "and withheld, budget, guard and moderation outcomes, forwarded or not), the same bytes "
                         "whether the request came direct or through a gateway. Ids, tool keys and codes only."),
}

#: Capability-graph nodes in pipeline order: (id, label, group, phase).
#: Nodes from later phases are drawn as "not active yet". The "recording" group is where data is written.
COMPONENTS = (
    ("attribution", "Attribution", "policy", 1),
    ("provider_policy", "Provider policy", "policy", 1),
    ("run_tracker", "Run / turn", "observe", 1),
    ("prompt", "Registry prompt", "policy", 1),
    ("tool_filter", "Tool filter", "policy", 1),
    ("budget", "Budget", "policy", 1),
    ("tool_decisions", "Tool decisions", "observe", 1),
    ("app", "App step", "observe", 1),
    ("llm_ext", "External LLM call", "observe", 1),
    ("responses_store", "Responses storage", "policy", 1),
    ("ask_first", "Ask first", "guard", 1),
    ("prompt_scoring", "Prompt scoring", "guard", 1),
    ("secret_guard", "Secret guard", "safety", 1),
    ("content_moderation", "Content moderation", "safety", 1),
    ("pii_vault", "PII / vault", "safety", 1),
    ("json_toon", "JSON → TOON", "compression", 1),
    ("html_extract", "HTML extract", "compression", 1),
    ("log_collapse", "Log collapse", "compression", 1),
    ("bm25_select", "BM25 select", "compression", 1),
    ("dictionary", "Dictionary", "compression", 1),
    ("dedup", "Dedup", "compression", 1),
    ("compiler", "Compiler", "compression", 1),
    ("stale_truncate", "Stale truncate", "cache", 1),
    ("checkpoint", "Checkpoint", "cache", 1),
    ("cache_check", "Cache check", "cache", 1),
    ("runaway_guard", "Runaway guard", "guard", 1),
    ("rule_actions", "Rule actions", "guard", 1),
    ("cache_guard", "Cache guard", "cache", 1),
    ("auto_cache", "Auto cache", "cache", 1),
    ("debug_hold", "Debug hold", "guard", 1),
    ("forward", "Forward", "io", 1),
    ("tool_withhold", "Tool withhold", "safety", 1),
    ("response_scan", "Response scan", "safety", 1),
    ("tool_calls", "Tool calls", "observe", 1),
    ("reply_moderation", "Reply moderation", "safety", 1),
    ("vault_restore", "Vault restore", "safety", 1),
    ("usage_record", "Usage record", "io", 1),
    ("cbe_eval", "CBE eval", "recording", 1),
    ("content_store", "Content store", "recording", 1),
    ("debug_log", "Debug log", "recording", 1),
    ("runs_db", "Runs DB", "recording", 1),
    ("otel_export", "OTel export", "recording", 1),
    ("live_feed", "Live feed", "recording", 1),
    ("decision_summary", "Decision record", "recording", 1),
    ("recording", "Recording", "host", 1),
)
COMPONENT_IDS = tuple(c[0] for c in COMPONENTS)
RECORDING_COMPONENTS = tuple(c[0] for c in COMPONENTS if c[2] == "recording")
#: Recording components that write a row of their own (not a sub-stage of the recording row): the request's
#: canonical decision JSON (G25), whose text the row's detail carries.
ROW_RECORDING_COMPONENTS = ("decision_summary",)
#: Stages recorded inside another step's detail ("stages": {stage: {"state", "count", "note"}}) rather than as rows
#: of their own: stage -> the component whose row carries it. The graph expands them (build_graph `substages`).
SUB_STAGE_HOSTS = {"run_tracker": "provider_policy", "tool_calls": "response_scan",
                   **{c: "recording" for c in RECORDING_COMPONENTS if c not in ROW_RECORDING_COMPONENTS}}
#: A sub-stage's state -> the action its box counts it as. One verb set for the recording group: queued (handed to
#: a background writer), written (on disk now), skipped; error. run_tracker / tool_calls read only: passed.
SUB_STATE_ACTION = {"queued": "applied", "written": "applied", "skipped": "skipped", "error": "error",
                    "passed": "passed"}
#: Stages that write nothing when they are off by config: absent from a window that has requests means "off".
OFF_WHEN_ABSENT = ("auto_cache", "checkpoint", "stale_truncate", *RECORDING_COMPONENTS)
#: A stage that runs inside another one's call: its "ran" is that stage's (rule_actions writes a row only when a
#: rule acted).
DERIVED_RAN = {"rule_actions": "runaway_guard"}  # (debug_hold writes a row only when it held a request)
ACTIVE_PHASE = 1
_ORDER = {c: i for i, c in enumerate(COMPONENT_IDS)}

#: Kept identical to the block in metrics/schema.sql (a test checks it).
TRACE_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS cc_trace_steps (
    id              BIGSERIAL PRIMARY KEY,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    request_id      UUID NOT NULL,
    conversation_id VARCHAR(64) NOT NULL DEFAULT '',
    agent_id        VARCHAR(255) NOT NULL DEFAULT '',
    span_id         UUID,
    seq             SMALLINT NOT NULL,
    component       VARCHAR(32) NOT NULL,
    action          VARCHAR(12) NOT NULL,
    decision        TEXT NOT NULL DEFAULT '',
    tokens_before   INTEGER NOT NULL DEFAULT 0,
    tokens_after    INTEGER NOT NULL DEFAULT 0,
    duration_ms     REAL NOT NULL DEFAULT 0,
    detail          JSONB NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_trace_steps_request ON cc_trace_steps(request_id, seq);
CREATE INDEX IF NOT EXISTS idx_trace_steps_created ON cc_trace_steps(created_at DESC);
"""


def blended_input_price(usage: Optional[dict]) -> float:
    """USD per input token actually paid by one request: its input cost (uncached input + cache reads + cache
    writes, llm_usage.cost_parts) over all its input tokens (the same three). 0.0 without usage or input.
    One request's case of llm_usage.blended_input_price."""
    if not usage:
        return 0.0
    try:
        from context_compiler.llm_usage import blended_input_price as _blended
        return _blended([usage])
    except Exception:
        return 0.0


def compression_of(trace: Any) -> dict:
    """One request's compression outcome: tokens saved / added over every content piece
    (trace_content.compression_tokens) and the est. $ saved at the request's blended input price
    (0 when it has no usage row). Never raises."""
    try:
        saved, added = compression_tokens(getattr(trace, "content", None) or ())
        usd = saved * blended_input_price(getattr(trace, "usage_row", None)) if saved else 0.0
        return {"tokens_saved": int(saved), "tokens_added": int(added), "usd_saved": float(usd)}
    except Exception:
        return {"tokens_saved": 0, "tokens_added": 0, "usd_saved": 0.0}


def record_compression_scope(trace: Any, orig: bytes, sent: bytes) -> None:
    """Puts this request's compression scope on its usage_record step detail: the body split into parts (system,
    history, latest turn, tool results, tools, tool calls, images, other) with bytes and estimated tokens before and
    after, and each compression step's result. The core builds it (numbers and fixed names only, never content); this
    only hands it the two bodies and the steps the trace holds. Fail-open: a failure costs the record, not the request."""
    try:
        from context_compiler import _core
        steps = [[s["component"], s["action"], s["tokens_before"], s["tokens_after"]]
                 for s in aggregate_content(getattr(trace, "content", None) or ())]
        rec = _core.compression_scope(bytes(orig), bytes(sent), json.dumps(steps))
        if rec:
            trace.usage_detail["compression_scope"] = json.loads(rec)
    except Exception as e:
        logger.warning("compression scope not recorded: %s", type(e).__name__)


def _safe_json(d: dict) -> str:
    try:
        s = redact_secrets(json.dumps(d, default=str, ensure_ascii=False))
        json.loads(s)
        return s
    except Exception as e:
        return json.dumps({"detail_error": type(e).__name__})


def _merge_same_component(items: list, component: str) -> list:
    """Collapse several steps of one component into one (one row per component per request)."""
    same = [i for i in items if i[0] == component]
    if len(same) < 2:
        return items
    action = min((i[1] for i in same), key=lambda a: _RANK.get(a, 9))
    detail: dict = {}
    for i in same:
        for k, v in (i[6] or {}).items():
            detail.setdefault(k, v)
    merged = (component, action, "; ".join(dict.fromkeys(i[2] for i in same if i[2])),
              sum(i[3] for i in same), sum(i[4] for i in same), sum(i[5] for i in same), detail)
    out, placed = [], False
    for i in items:
        if i[0] != component:
            out.append(i)
        elif not placed:
            out.append(merged)
            placed = True
    return out


class TraceRecorder:
    """Collects the steps of one request. Every method is fail-open."""

    def __init__(self, request_id: Optional[str] = None, agent_id: str = "", model: str = "",
                 enabled: bool = True):
        self.request_id = request_id or str(uuid.uuid4())
        self.agent_id = agent_id or ""
        self.model = model or ""
        self.conversation_id = ""
        self.span_id: Optional[str] = None
        self.policy: Optional[dict] = None   # later phases read their switches from here
        self.enabled = enabled
        self.content: list = []              # ContentRecords from intercept_value(steps=...)
        self.prefetch = None                 # (items computed, wall ms) of cc.prefetch for this request
        self.usage_detail: dict = {}         # merged into this request's usage_record step detail
        self._notes: dict = {}               # component -> detail keys merged into that component's row (annotate)
        self.started_at = time.time()
        self.run = None                       # runs.RunContext of this request (link(run=...))
        #: Who is calling (the proxy's identify step): {org, workspace, principal, role, credential_id, chain,
        #: unattributed}, ids only; None in local mode without a AQ credential.
        self.identity: Optional[dict] = None
        self.run_id: Optional[str] = None
        self.turn_seq: Optional[int] = None
        self.usage_row: Optional[dict] = None  # this request's cc_llm_usage row, for the cc_runs delta
        self.tool_decisions: list = []  # cc_tool_decisions rows of this request (tool_decisions.tool_decisions_step)
        self.tool_access: list = []  # cc_tool_access_decisions rows of this request (tool_access.ToolAccess.record)
        self.attachment_rows: list = []  # cc_attachment_events rows of this request (attachments.AttachmentHost)
        # Workbench M2a: compression slots before/after (held in memory only; the writer keeps metadata via the core),
        # the raw references the current turn points at, and the installation secret that keys the fingerprints.
        self.context_units: list = []
        self.context_refs: list = []
        self.context_secret: Optional[bytes] = None
        self.context_truncated = False  # slots past the count or byte cap were not recorded
        self.context_dropped = 0  # how many
        # Auto workflow capture: (family, request bytes, profile level) handed over by workflow_capture.note on the
        # request thread; the writer parses, fingerprints and stores it (never the request thread).
        self.workflow_capture = None
        # Decoded response bytes the proxy relayed for a captured request (an int add per chunk; 0 when capture is off).
        self.workflow_response_bytes = 0
        self._context_bytes = 0
        self.decision_conv = ""  # conversation key of a tool-using request: its response end starts the next gap
        # True: the upstream answered < 400 and the reply reached the client in full; False: it did not; None: no
        # path set it (unknown). Readers test `is True` (tool_decisions) or show None as "no data" (context diff).
        self.response_ok: Optional[bool] = None
        self.recorded: dict = {}  # what the proxy queued for writing (cbe: "queued" or why not), for the recording steps
        self._steps: list = []
        self._subs: dict = {}  # host component -> {stage: {"state", "count", "note"}} (merged into the host's row)
        # Request timing: ms since arrival per mark (send, headers, first_byte, last_byte, done) plus flags
        # (streamed, interrupted); timing() folds them into the trace (see TIMING_MARKS).
        self._t0 = time.perf_counter()
        self._marks: dict = {}
        self.timing_flags: dict = {}

    def elapsed_ms(self) -> float:
        """ms since the request arrived at the proxy."""
        return (time.perf_counter() - self._t0) * 1000

    def mark(self, name: str) -> None:
        """Record when a request phase was reached (the first mark of a name wins). Never raises;
        works with tracing off too (the usage row's latency_ms reads elapsed_ms)."""
        try:
            if name not in self._marks:
                self._marks[name] = self.elapsed_ms()
        except Exception:
            pass

    def marks(self) -> dict:
        """A copy of the timing marks (ms since arrival per mark name). Never raises."""
        try:
            return dict(self._marks)
        except Exception:
            return {}

    def timing(self) -> dict:
        """The request's timing block (only what was measured; never a made-up zero):
        t_received (ISO, UTC) - arrival at the proxy; cc_pre_ms - arrival -> sent upstream (policy,
        scoring, compression, lock waits); upstream_headers_ms - sent -> response headers;
        upstream_ttfb_ms - sent -> first response byte (streams: first SSE bytes); stream_ms - first ->
        last response byte; total_ms - arrival -> response finished to the client; streamed, interrupted."""
        try:
            from datetime import datetime, timezone
            m = self._marks
            out: dict[str, Any] = {"t_received": datetime.fromtimestamp(self.started_at, timezone.utc).isoformat()}
            send, first = m.get("send"), m.get("first_byte")
            if send is not None:
                out["cc_pre_ms"] = round(send, 1)
                if m.get("headers") is not None:
                    out["upstream_headers_ms"] = round(max(m["headers"] - send, 0.0), 1)
                if first is not None:
                    out["upstream_ttfb_ms"] = round(max(first - send, 0.0), 1)
            if first is not None and m.get("last_byte") is not None:
                out["stream_ms"] = round(max(m["last_byte"] - first, 0.0), 1)
            if m.get("done") is not None:
                out["total_ms"] = round(m["done"], 1)
            for k, v in self.timing_flags.items():
                out[k] = v
            return out
        except Exception:
            return {}

    @property
    def sink(self) -> Optional[list]:
        """The list to pass as `intercept_value(steps=...)`, or None when disabled."""
        return self.content if self.enabled else None

    def link(self, conversation_id: str = "", span_id: Optional[str] = None, model: str = "", run: Any = None) -> None:
        try:
            self.conversation_id = str(conversation_id or "")[:64]
            self.span_id = span_id or None
            if model:
                self.model = str(model)
            if run is not None:
                self.run = run
                self.run_id = run.run_id
                self.turn_seq = run.turn_seq
        except Exception:
            pass

    def step(self, component: str, action: str, decision: str = "", tokens_before: int = 0,
             tokens_after: int = 0, duration_ms: float = 0.0, detail: Optional[dict] = None) -> None:
        if not self.enabled:
            return
        try:
            if component not in _ORDER:
                raise ValueError(f"unknown component {component!r}")
            if action not in ACTIONS:
                raise ValueError(f"unknown action {action!r}")
            if component == "usage_record" and self.usage_detail:
                detail = {**self.usage_detail, **(detail or {})}
            if component == "usage_record" and getattr(self.run, "retry", False):
                detail = {**(detail or {}), "retry": True}  # the run's turn prompt sent again
            self._steps.append((component, action, str(decision), int(tokens_before), int(tokens_after),
                                float(duration_ms), detail))
        except Exception as e:
            logger.debug("trace step dropped: %s", e)

    def context_unit(self, position: str, source: str, name: str, reference: Optional[str], before: Any,
                     after: Any) -> None:
        """One compression slot as sent by the client (before) and forwarded (after), for cc_context_manifest. The
        texts stay in memory until the writer reduces them to keyed metadata (context_units.build_row)."""
        if not self.enabled or not isinstance(before, str) or not isinstance(after, str):
            return
        try:
            from context_compiler.context_units import MAX_TEXT_BYTES, MAX_UNITS
            same = after == before
            # UTF-8 bytes: len(str) is characters, up to 4x fewer than the bytes held
            size = len(before.encode("utf-8", "surrogatepass")) + (
                0 if same else len(after.encode("utf-8", "surrogatepass")))
            if len(self.context_units) >= MAX_UNITS or self._context_bytes + size > MAX_TEXT_BYTES:
                self.context_truncated = True
                self.context_dropped += 1
                return
            self._context_bytes += size
            receipts = None
            # Each interceptor result may be consumed once. Do not attach a prior
            # slot's receipts when a protected/unsupported path made no record.
            content = self.content
            if content and len(content) > getattr(self, "_context_receipt_cursor", 0):
                self._context_receipt_cursor = len(content)
                last = content[-1]
                result = last.r
                if last.source == source and last.name == name and result is not None and "pass_receipts" in result:
                    origin = ("checkpoint" if result.get("from_checkpoint") else
                              "process_cache" if result.get("from_cache") else
                              "compile_cache" if result.get("compile_cache_hit") else "executed")
                    receipts = {"origin": origin, "reverted": bool(result.get("never_grow_reverted")),
                                "passes": result["pass_receipts"]}
            # an unchanged slot holds its text once (after None = same as before)
            self.context_units.append({"position": str(position), "source": str(source or ""), "name": str(name or ""),
                                       "reference": str(reference) if reference else None, "before": before,
                                       "after": None if same else after, "compiler_receipts": receipts})
        except Exception:
            pass

    def annotate(self, component: str, detail: dict) -> None:
        """Detail keys for `component`'s row, merged into it when the rows are built (the first row of that
        component; a `passed` row of its own when the request has none). For a fact that belongs to a row another
        stage writes, e.g. the secret guard's `history: "server_held"`. Fail-open."""
        if not self.enabled:
            return
        try:
            if component not in _ORDER:
                raise ValueError(f"unknown component {component!r}")
            self._notes.setdefault(component, {}).update(detail)
        except Exception as e:
            logger.debug("trace note dropped: %s", e)

    def sub(self, stage: str, state: str, count: int = 0, note: str = "") -> None:
        """A sub-stage's outcome (SUB_STAGE_HOSTS), carried in its host row's detail["stages"]. Counts and short
        notes only. Fail-open."""
        if not self.enabled:
            return
        try:
            host = SUB_STAGE_HOSTS[stage]
            if state not in SUB_STATE_ACTION:
                raise ValueError(f"unknown sub-stage state {state!r}")
            self._subs.setdefault(host, {})[stage] = {"state": state, "count": int(count),
                                                      "note": redact_secrets(str(note))[:200]}
        except Exception as e:
            logger.debug("trace sub-stage dropped: %s", e)

    def error(self, component: str, exc: BaseException, decision: str = "") -> None:
        name = type(exc).__name__
        self.step(component, "error", f"{decision} ({name})" if decision else f"{name}: request continued unchanged",
                  detail={"error": name})

    def rows(self) -> list[dict]:
        """cc_trace_steps rows in pipeline order. Never raises."""
        if not self.enabled:
            return []
        try:
            items = list(self._steps)
            for s in aggregate_content(self.content, getattr(self, "prefetch", None)):
                items.append((s["component"], s["action"], s["decision"], s["tokens_before"],
                              s["tokens_after"], s["duration_ms"], s["detail"]))
            items = _merge_same_component(items, "pii_vault")  # one pii_vault row per request
            for comp, extra in self._notes.items():
                n = next((k for k, i in enumerate(items) if i[0] == comp), None)
                if n is None:
                    items.append((comp, "passed", "", 0, 0, 0.0, dict(extra)))
                else:
                    items[n] = (*items[n][:6], {**(items[n][6] or {}), **extra})
            ordered = sorted(enumerate(items), key=lambda p: (_ORDER[p[1][0]], p[0]))
            # Per-step est. $ saved: the same blended input price as compression_usd_saved (0 without a usage row).
            price = blended_input_price(getattr(self, "usage_row", None))
            # The request's compression totals (per piece, not per component) ride on its usage_record row,
            # or on the compiler row when the request has none: the per-request source for the run APIs.
            comps = [i[0] for i in items]
            carrier = "usage_record" if "usage_record" in comps else ("compiler" if "compiler" in comps else None)
            comp_totals = compression_of(self) if carrier else None
            # The request's timing rides on its forward row (or the first row when nothing was forwarded).
            timing = self.timing() if self._marks else {}  # only requests the proxy timed
            t_seq = next((n for n, (_, i) in enumerate(ordered, start=1) if i[0] == "forward"), 1)
            out = []
            for seq, (_, (comp, action, decision, before, after, ms, detail)) in enumerate(ordered, start=1):
                d: dict[str, Any] = dict(detail or {})
                if comp in self._subs and "stages" not in d:
                    d["stages"] = self._subs.pop(comp)
                if seq == t_seq and timing:
                    d["timing"] = timing
                if comp == carrier and comp_totals is not None:
                    d["compression_tokens_saved"] = comp_totals["tokens_saved"]
                    d["compression_tokens_added"] = comp_totals["tokens_added"]
                    d["compression_usd_saved"] = round(comp_totals["usd_saved"], 8)
                    comp_totals = None  # one row only
                if price and before > after:
                    d["usd_saved"] = round((before - after) * price, 6)
                out.append({"request_id": self.request_id, "conversation_id": self.conversation_id,
                            "agent_id": self.agent_id[:255], "span_id": self.span_id,
                            "run_id": self.run_id, "turn_seq": self.turn_seq, "seq": seq,
                            "component": comp, "action": action, "decision": redact_secrets(decision)[:500],
                            "tokens_before": int(before), "tokens_after": int(after),
                            "duration_ms": round(float(ms), 3), "detail": _safe_json(d)})
            return out
        except Exception as e:
            return [{"request_id": self.request_id, "conversation_id": self.conversation_id,
                     "agent_id": self.agent_id[:255], "span_id": self.span_id,
                     "run_id": self.run_id, "turn_seq": self.turn_seq, "seq": 1,
                     "component": "usage_record", "action": "error",
                     "decision": f"trace aggregation failed ({type(e).__name__})", "tokens_before": 0,
                     "tokens_after": 0, "duration_ms": 0.0, "detail": json.dumps({"error": type(e).__name__})}]


class TraceWriter:
    """Writes traces, then the request's cc_runs delta, on one background thread. `submit` never
    blocks or raises; when the queue is full the request's trace is dropped and counted (`dropped`),
    and if it carried a counted run its run delta is lost too (also counted in `dropped_runs`)."""

    def __init__(self, sink: Any, maxsize: int = 1024, exporter: Any = None):
        self._sink = sink            # None: no database (the exporter alone still gets every request)
        self._exporter = exporter    # telemetry export: record(trace, rows, usage_row, decisions), called last
        self._q: queue.Queue = queue.Queue(maxsize=maxsize)
        self.dropped = 0
        self.dropped_runs = 0
        self.failed = 0
        self.export_failed = 0
        self._attributed: set = set()  # root runs whose attribution this writer already wrote
        self._thread = threading.Thread(target=self._run, name="cc-trace-writer", daemon=True)
        self._thread.start()

    @property
    def optional_dropped(self) -> int:
        """Traces dropped on a full queue (hardening Task 12, H11): optional records only (steps, the run delta). A
        call's usage row never rides on the trace: it is written by the proxy directly, or kept in the outbox."""
        return self.dropped

    @property
    def stores(self) -> bool:
        """Whether rows are written to a database (False: export only)."""
        return self._sink is not None

    @property
    def exporter(self) -> Any:
        """The telemetry exporter (None: export off). The proxy also hands it the guard's firings, from the
        rule-action worker: `record` and `record_firings` run on two threads, so an exporter must be thread-safe and
        non-blocking (see context_compiler.telemetry_records)."""
        return self._exporter

    def submit(self, trace: TraceRecorder) -> None:
        try:
            self._q.put_nowait(trace)
        except Exception:
            self.dropped += 1
            if getattr(trace, "workflow_capture", None) is not None:  # give back its queued capture bytes
                try:
                    from context_compiler import workflow_capture
                    workflow_capture.release(trace)
                except Exception:
                    pass
            run = getattr(trace, "run", None)
            if run is not None and getattr(run, "counted", True):
                self.dropped_runs += 1

    def _run(self) -> None:
        from context_compiler.runs import run_delta
        while True:
            trace = self._q.get()
            try:
                # The run delta queued below joins its request's workspace sub-queue (C3 R3 SO24).
                ident = getattr(trace, "identity", None)
                set_current_workspace(None if not isinstance(ident, dict) or ident.get("unattributed")
                                      else ident.get("workspace"))
                self._attribute(trace)  # first: a run is never visible without its workspace
                rows: list = []
                try:
                    rows = trace.rows()
                    if rows and self._sink is not None:
                        self._sink.emit_trace_steps(rows)
                except Exception as e:
                    # The rows stay: the run delta's warned/blocked/errors still come from them.
                    self.failed += 1
                    logger.warning("trace not recorded (non-fatal): %s", type(e).__name__)
                decisions = list(getattr(trace, "tool_decisions", None) or ())
                if decisions and self._sink is not None and hasattr(self._sink, "emit_tool_decisions"):
                    try:
                        self._sink.emit_tool_decisions(decisions)
                    except Exception as e:
                        self.failed += 1
                        logger.warning("tool decisions not recorded (non-fatal): %s", type(e).__name__)
                self._tool_access(trace)
                self._context_manifest(trace)
                self._workflow_capture(trace)
                self._flight_events(trace)
                attachment_rows = list(getattr(trace, "attachment_rows", None) or ())
                if attachment_rows and self._sink is not None and hasattr(self._sink, "emit_attachment_events"):
                    try:
                        self._sink.emit_attachment_events(attachment_rows)
                    except Exception as e:
                        self.failed += 1
                        logger.warning("attachment events not recorded (non-fatal): %s", type(e).__name__)
                if self._sink is not None:
                    try:
                        # After the steps: a run's totals never show a request whose steps aren't written yet.
                        delta = run_delta(trace, rows)
                        if delta is not None and hasattr(self._sink, "emit_run"):
                            self._sink.emit_run(delta)
                    except Exception as e:
                        self.failed += 1
                        logger.warning("run totals not recorded (non-fatal): %s", type(e).__name__)
                if self._exporter is not None:  # last: an export failure never costs the Postgres writes
                    try:
                        self._exporter.record(trace, rows, getattr(trace, "usage_row", None),
                                              list(getattr(trace, "tool_decisions", None) or ()))
                    except BaseException as e:  # a binding panic (PanicException) too: the writer thread lives on
                        self.export_failed += 1
                        logger.warning("telemetry not exported (non-fatal): %s", type(e).__name__)
            finally:
                set_current_workspace(None)
                self._q.task_done()

    def _tool_access(self, trace: Any) -> None:
        """This request's tool access decision rows (withheld and refused tools, content-free) into
        cc_tool_access_decisions, in one transaction on the sink's pool."""
        rows = list(getattr(trace, "tool_access", None) or ())
        pool = getattr(self._sink, "_pool", None)
        if not rows or pool is None:
            return
        try:
            from context_compiler import tool_access_store
            with pool.connection() as conn:
                with conn.transaction():
                    tool_access_store.insert_decisions(conn, rows)
        except Exception as e:
            self.failed += 1
            logger.warning("tool access decisions not recorded (non-fatal): %s", type(e).__name__)

    def _flight_events(self, trace: Any) -> None:
        events = getattr(trace, "flight_events", None)
        pool = getattr(self._sink, "_pool", None)
        if not events or pool is None:
            trace.flight_events = []
            return
        try:
            from context_compiler import flight_store
            for event in events:
                if event["payload"]["kind"] == "request":
                    event["payload"]["truncated"] = event["payload"].get("truncated", False) or bool(getattr(trace, "flight_dropped", 0))
            with pool.connection() as conn:
                with conn.transaction():
                    flight_store.write(conn, events)
        except Exception as error:
            self.failed += 1
            logger.warning("flight events not recorded: %s", type(error).__name__)
        finally:
            trace.flight_events = []

    def _context_manifest(self, trace: Any) -> None:
        """This request's context units (workbench M2a) into cc_context_manifest: metadata only, keyed fingerprints
        when the trace carries the installation secret. A missing table writes nothing."""
        pool = getattr(self._sink, "_pool", None)
        if pool is None or not getattr(trace, "context_units", None):
            return
        try:
            from context_compiler import context_units
            ident = getattr(trace, "identity", None)
            ws = (ident.get("workspace") or "") if isinstance(ident, dict) else ""
            row = context_units.build_row(trace, getattr(trace, "context_secret", None), workspace=ws)
            if row is None:
                return
            with pool.connection() as conn:
                with conn.transaction():
                    context_units.insert(conn, row)
        except BaseException as e:  # a binding panic too: the writer thread lives on
            self.failed += 1
            logger.warning("context units not recorded (non-fatal): %s", type(e).__name__)
        finally:
            trace.context_units = []  # drop the texts as soon as the row is built

    def _workflow_capture(self, trace: Any) -> None:
        """This run's captured workflow version and run link (auto workflow capture, slice 2). Off unless the client
        profile opted in; the privacy floor comes from the trace (P12). A failure costs only this record."""
        if getattr(trace, "workflow_capture", None) is None:
            return
        try:
            from context_compiler import workflow_capture
            trace.workflow_recorded = workflow_capture.write(trace, getattr(self._sink, "_pool", None))
        except BaseException as e:  # a binding panic too: the writer thread lives on
            self.failed += 1
            logger.warning("workflow capture not recorded (non-fatal): %s", type(e).__name__)
        finally:
            try:
                from context_compiler import workflow_capture
                workflow_capture.release(trace)
            except Exception:
                trace.workflow_capture = None

    def _attribute(self, trace: Any) -> None:
        """For a root run's request with an identity: its cc_run_workspaces (and cc_run_namespaces) row, once per
        run per writer (the rows are ON CONFLICT DO NOTHING). Subagent runs write nothing: they follow their root."""
        ident, run = getattr(trace, "identity", None), getattr(trace, "run", None)
        if (not ident or run is None or run.parent_run_id is not None or self._sink is None
                or not hasattr(self._sink, "emit_run_workspace") or run.run_id in self._attributed):
            return
        try:
            self._sink.emit_run_workspace({
                "run_id": run.run_id, "workspace": ident.get("workspace"), "principal": ident.get("principal"),
                "credential": ident.get("credential_id"), "chain": list(ident.get("chain") or ()),
                "unattributed": bool(ident.get("unattributed"))})
            if ident.get("project") and hasattr(self._sink, "emit_run_project"):
                self._sink.emit_run_project({"run_id": run.run_id, "project": ident["project"],
                                             "conversation": ident.get("conversation") or ""})
            if len(self._attributed) >= 100_000:
                self._attributed.clear()
            self._attributed.add(run.run_id)
        except Exception as e:
            self.failed += 1
            logger.warning("run attribution not recorded (non-fatal): %s", type(e).__name__)

    def drain(self, timeout: float = 5.0) -> bool:
        """Wait until every submitted trace has been handled (tests, shutdown)."""
        end = time.monotonic() + timeout
        while self._q.unfinished_tasks and time.monotonic() < end:
            time.sleep(0.01)
        return not self._q.unfinished_tasks


def stage_summary(cid: str, row: dict, acts: dict, decisions: list, total_requests: int) -> dict:
    """The one place a stage's counts are made, for a graph box and for its click-through panel alike.

    `acts` maps action -> requests, `row` may carry the exact distinct-request counts "ran", "acted", "errors",
    and `decisions` lists {"action", "text", "requests"} rows. "ran" is every request where the stage did not
    skip; "acted" is applied + warned + blocked; errors are separate. state: "none" (no steps in the window),
    "off" (every step skipped), "nothing_eligible" (a compression stage that ran but found nothing it could
    touch: every step skipped), "ran".
    """
    skipped = int(acts.get("skipped") or 0)
    ran = int(row["ran"]) if row.get("ran") is not None else sum(int(n) for a, n in acts.items() if a != "skipped")
    if total_requests:
        ran = min(ran, int(total_requests))  # a request with two steps is in two action counts but ran once
    acted = (int(row["acted"]) if row.get("acted") is not None
             else sum(int(acts.get(a) or 0) for a in ACTED_ACTIONS))
    errors = int(row["errors"]) if row.get("errors") is not None else int(acts.get("error") or 0)
    by_n = sorted(decisions, key=lambda d: -int(d.get("requests") or 0))
    top = [{"action": d["action"], "text": d["text"], "requests": int(d["requests"])} for d in by_n[:5]]
    skip_top = [d for d in by_n if d["action"] == "skipped"][:3]
    group = next((c[2] for c in COMPONENTS if c[0] == cid), "")
    state = "ran"
    if ran == 0 and skipped > 0:
        state = "nothing_eligible" if group == "compression" else "off"
    elif ran == 0 and total_requests and cid in OFF_WHEN_ABSENT:
        state = "off"  # off by config: such a stage writes nothing at all
    elif ran == 0:
        state = "none"
    return {
        "ran": ran, "acted": acted, "errors": errors,
        "ran_rate": round(ran / total_requests, 4) if total_requests else 0.0,
        "acted_rate": round(acted / ran, 4) if ran else 0.0,
        "state": state,
        "skip_reasons": [{"text": d["text"], "requests": int(d["requests"])} for d in skip_top],
        "top_decisions": top,
        "enable": STAGE_SWITCHES.get(cid) if state == "off" else None,
        "note": STAGE_NOTES.get(cid),
    }


def substage_rows(rows) -> tuple:
    """(actions, decisions) rows for build_graph from sub-stage aggregates: (stage, state, requests, note)."""
    acts: dict = {}
    decs = []
    for stage, state, n, note in rows or ():
        if stage not in SUB_STAGE_HOSTS:
            continue
        a = SUB_STATE_ACTION.get(state, "passed")
        acts[(stage, a)] = acts.get((stage, a), 0) + int(n or 0)
        if note:
            decs.append({"component": stage, "action": a, "text": f"{state}: {note}" if state != a else note,
                         "requests": int(n or 0)})
    return [{"component": c, "action": a, "requests": n} for (c, a), n in acts.items()], decs


def build_graph(components: list, actions: list, total_requests: int, since: str, recent: list,
                decisions: list | None = None, substages: list | None = None) -> dict:
    """Capability graph for a time window, from per-component and per-action aggregates.

    "fired" counts requests where the component applied/warned/blocked/errored;
    when per-action counts are supplied they decide it (passed/skipped never count).
    `substages` are (stage, state, requests, note) aggregates of rows' detail["stages"] (SUB_STAGE_HOSTS): those
    stages are counted from them, as if they had rows of their own.
    """
    sub_acts, sub_decs = substage_rows(substages)
    actions = list(actions) + sub_acts
    decisions = list(decisions or []) + sub_decs
    components = [c for c in components if c.get("component") not in SUB_STAGE_HOSTS]
    comp = {c["component"]: c for c in components if c.get("component") in _ORDER}
    acts: dict = {}
    for a in actions:
        if a.get("component") in _ORDER:
            acts.setdefault(a["component"], {})[a["action"]] = int(a.get("requests") or 0)
    decs: dict = {}
    for d in decisions or []:
        if d.get("component") in _ORDER:
            decs.setdefault(d["component"], []).append(d)
    for cid, base in DERIVED_RAN.items():  # ran as often as the stage it runs inside
        b = comp.get(base)
        if b is not None and b.get("ran") is not None:
            own = comp.get(cid, {})
            comp[cid] = {**own, "component": cid, "ran": max(int(own.get("ran") or 0), int(b["ran"])),
                         "acted": int(own.get("acted") or 0), "errors": int(own.get("errors") or 0)}
            if not own.get("ran") and not acts.get(cid) and acts.get(base, {}).get("skipped") == b.get("requests"):
                acts[cid] = {"skipped": int(acts[base]["skipped"])}  # the guard was off: so were the rules
    nodes = []
    for cid, label, group, phase in COMPONENTS:
        c = comp.get(cid, {})
        if cid in acts:
            fired = sum(n for act, n in acts[cid].items() if act in FIRED_ACTIONS)
        else:
            fired = int(c.get("fired") or 0)
        nodes.append({
            "id": cid, "label": label, "group": group, "phase": phase, "active": phase <= ACTIVE_PHASE,
            "requests": int(c.get("requests") or 0), "fired": fired,
            "fire_rate": round(fired / total_requests, 4) if total_requests else 0.0,
            "actions": acts.get(cid, {}),
            "tokens_saved": max(0, int(c.get("tokens_before") or 0) - int(c.get("tokens_after") or 0)),
            "usd_saved": round(float(c.get("usd") or 0.0), 6),
            **stage_summary(cid, c, acts.get(cid, {}), decs.get(cid, []), total_requests),
        })
    edges = [[COMPONENT_IDS[i], COMPONENT_IDS[i + 1]] for i in range(len(COMPONENT_IDS) - 1)]
    return {"since": since, "requests": int(total_requests), "nodes": nodes, "edges": edges,
            "recent": list(recent or [])}
