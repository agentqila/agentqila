"""Universal context interception layer.

Intercepts all data flowing in and out of LLM calls: tool outputs,
MCP responses, RAG chunks, memory, and LLM client calls. Each
interception compresses, scans for PII, applies guardrails, and
logs metrics.
"""
from __future__ import annotations
import json
import logging
import math
import os
import threading
import time
import functools
import uuid
from contextlib import contextmanager
from typing import Any, Callable, List, Optional

from context_compiler._core import ContextCompiler, CompileResult
from context_compiler.middleware import CompressedClient
from context_compiler.metrics.base import (
    TelemetryPacket,
    InterceptionMeta,
    MetricsSink,
)
from context_compiler.metrics.memory import InMemorySink
from context_compiler.trace_content import ContentRecord

logger = logging.getLogger("context_compiler.interceptor")

def _strict_decision(secrets_count: int, on_secrets: Optional[str]) -> dict:
    """The last resort when cc_safety::secret_guard cannot answer (a stale or broken _core): a secret found in the
    piece blocks it unless this call's on_secrets relaxes that. Never forwards a secret the policy blocks."""
    if secrets_count > 0 and on_secrets in (None, "block"):
        return {"passed": False, "action": "block", "rule": "secrets/detected", "blocked": True,
                "secret_action": "block", "marker": "[BLOCKED by guardrail 'secrets/detected']"}
    # a relaxed secret is still recorded as such (the warn findings and trace count it), as the Rust decision does
    relaxed = on_secrets if secrets_count > 0 and on_secrets not in (None, "block", "pass") else ""
    return {"passed": True, "action": "", "rule": "", "blocked": False, "secret_action": relaxed, "marker": None}


def _fail_strict(rust_fail_strict, secrets_count: int, on_secrets: Optional[str]) -> dict:
    """cc_safety::secret_guard::fail_strict, or the Python last resort when the Rust call is missing or raises."""
    try:
        if rust_fail_strict is not None:
            return rust_fail_strict(secrets_count, on_secrets)
    except BaseException as e:
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
    return _strict_decision(secrets_count, on_secrets)


# Content names that are instructions or conversation. Dictionary and
# shorthand substitution never run on these (see `_process_result`).
_LEVEL_ORDER = {"O0": 0, "O1": 1, "O2": 2, "O3": 3}  # a request level cap only ever lowers the level

_PROTECTED_NAMES = frozenset({
    "system_prompt", "skills", "tool_schemas", "response_schema",
    "user_message", "assistant_response", "user", "assistant",
    "system",  # mid-conversation system messages (role "system" inside messages)
})

# Thread-local nesting depth to prevent double-compression
_nesting = threading.local()

# Thread-local span tracking
_span_local = threading.local()
_request_local = threading.local()


def _get_nesting_depth() -> int:
    return getattr(_nesting, "depth", 0)


def _set_nesting_depth(depth: int) -> None:
    _nesting.depth = depth


def _get_current_span() -> str | None:
    return getattr(_span_local, "span_id", None)


def _set_current_span(span_id: str | None) -> None:
    _span_local.span_id = span_id


def _get_current_request() -> str | None:
    return getattr(_request_local, "request_id", None)


def _set_current_request(request_id: str | None) -> None:
    """Tag telemetry emitted on this thread with a proxied request id (execution trace)."""
    _request_local.request_id = request_id


_run_local = threading.local()


def _get_current_run() -> tuple:
    """(run_id, turn_seq) of the proxied request on this thread, or (None, None)."""
    return getattr(_run_local, "run", (None, None))


def _set_current_run(run_id: str | None, turn_seq: int | None = None) -> None:
    """Tag telemetry and span starts emitted on this thread with a run (see context_compiler.runs)."""
    _run_local.run = (run_id, turn_seq)


def _protect_reason(source: str, name: str, dict_on: bool) -> str:
    """Why dictionary/shorthand did not run on this piece ("" when they did)."""
    if source == "tool":
        return "tool output is never reworded"
    if source == "system":
        return "protected: system"
    if name in _PROTECTED_NAMES:
        return f"protected: {name}"
    if not dict_on:
        return "dictionary off"
    return ""


def _estimate_tokens(text: str) -> int:
    """Estimate token count — tries: Rust cc-hir > tiktoken > char/4."""
    if not text:
        return 0
    # Rust estimation (fastest)
    try:
        from context_compiler import _core
        r = _core.memory_ops("tokens", text, None)
        if "tokens" not in r:  # a core from before the `tokens` op: the same estimate, with extra counts
            r = _core.memory_ops("estimate", text, None)
        return r["tokens"]
    except (ImportError, Exception):
        pass
    # Tiktoken if available (most accurate for OpenAI)
    try:
        from context_compiler.tokenizer_adapter import count_tokens
        return count_tokens(text)
    except (ImportError, Exception):
        pass
    return max(1, math.ceil(len(text) / 4))


class _InterceptedStr(str):
    """String subclass that can carry _cc_meta attribute."""
    _cc_meta: InterceptionMeta


class ContextInterceptor:
    """Universal context interception layer.

    Intercepts tool outputs, MCP responses, RAG chunks, and LLM calls.
    Compresses, scans PII, applies guardrails, and logs metrics.

    Usage::

        cc = ContextInterceptor(level="O2", safety=True)

        @cc.intercept
        def my_tool(query: str) -> str:
            return large_result

        raw = external_api()
        safe = cc.intercept_value(raw, source="mcp", name="read_file")

        client = cc.wrap(anthropic.Anthropic())

    Guard rules in process (``rules=``: a list, a JSON file path, or True for cc.config.json "rules")::

        cc = ContextInterceptor(rules=[...], rule_channels={})   # None: channels from cc.config.json
        req = cc.intercept_request(messages, system, model="claude-...", max_tokens=1024)  # GuardBlocked on a block
        system, messages = req
        resp = client.messages.create(model=req.model, max_tokens=req.max_tokens, system=system, messages=messages)
        cc.after_response(resp.usage, content=resp.content, request=req)

    The engine's built-in rules always run as well (warnings at session $20, subagent $5, day $100, 200 turns,
    3 tool-loop repeats, 5 consecutive tool errors, $1 cache loss). Pass a rule with a ``builtin.*`` id to turn
    one off (``"enabled": false``) or retune it; ``builtin.stopped`` never fires without a database.

    Create one interceptor with rules per process and close it on shutdown (``cc.close()`` or ``with
    ContextInterceptor(rules=...) as cc:``): close stops the guard's tick and its record/notify threads (started on
    the first rule firing) after flushing their queue, and the legacy OpenTelemetry exporter.

    Compression level with ``context_window`` set (adaptive): the level follows the context pressure, tokens /
    window. Inside ``begin_request(tokens)`` ... ``end_request()`` (what the proxy does for every proxied call) the
    pressure is that request's own size against the request model's window, the same for every item of the request.
    Otherwise it is the output tokens intercepted in the current ``span()``. It is never the process lifetime.

    ``stable_history=True`` (the proxy): an item's first result is reused for its later copies whatever the level
    or task, so a resent conversation keeps the bytes sent before (the provider's prompt cache depends on them).
    Results come from the Rust result cache; resent items skip the memory bookkeeping.
    """

    # Valid model tier values
    VALID_TIERS = ("compress_only", "slm", "full")

    def __init__(
        self,
        level: str = "O2",
        safety: bool = True,
        redact_pii: bool = False,
        min_quality: float = 0.98,
        metrics_sink: Any | None = None,
        metrics_dsn: str | None = None,
        agent_id: str = "default",
        environment: str = "development",
        guardrails: bool = False,
        on_pii: str = "pass",
        on_secrets: str = "pass",
        on_blocked_content: str = "block",
        store_content: bool = False,
        monitor_config: Any | None = None,
        monitor_config_path: str | None = None,
        session_id: str = "",
        user_id: str = "",
        breakpoint_manager: Any | None = None,
        model_tier: str = "full",
        slm_model: str = "",
        llm_model: str = "",
        context_window: int | str = "max",
        compress_threshold: float = 0.6,
        cache_alignment: bool = False,
        dedup: bool = False,
        progressive: bool = False,
        rag_scoring: bool = False,
        compliance_mode: bool = False,
        time_travel: bool = False,
        budget_allocation: dict | None = None,
        context_sharing: bool = False,
        anomaly_detection: bool = False,
        lineage: bool = False,
        compression_dict: str | bool = False,
        ab_mode: bool = False,
        domain_prompt: str = "",
        prompt_scoring: Any | None = None,
        rules: Any = None,
        rule_channels: Any = None,
        content_vault_key: str | None = None,
        content_vault_store: Any | None = None,
        handoff_governance: Any | None = None,
        stable_history: bool = False,
        checkpoint: Any | None = None,
        context_budgets: dict | None = None,
    ):
        if model_tier not in self.VALID_TIERS:
            raise ValueError(f"Invalid model_tier '{model_tier}'. Use: {self.VALID_TIERS}")
        self.level = level
        self.safety = safety
        # C3 R3 CT25: per-kind context budgets ({tool: {"*": n, name: n}, code, document, table}); resolved in Rust.
        self.context_budgets = context_budgets
        self._request_budgets: Optional[dict] = None  # the request's workspace budgets (begin_request, CT25)
        self.redact_pii = redact_pii
        self.min_quality = min_quality
        self.agent_id = agent_id
        self.environment = environment
        self.session_id = session_id
        self.last_run = None
        self._run_identity = self._new_run_identity()  # eager: two first requests on two threads share one tracker
        self.user_id = user_id
        self.model_tier = model_tier
        self.slm_model = slm_model
        self.llm_model = llm_model
        self.context_window = self._resolve_context_window(context_window)
        self.compress_threshold = compress_threshold
        self.cache_alignment = cache_alignment
        self.dedup = dedup
        self.progressive = progressive
        self.rag_scoring = rag_scoring
        self.compliance_mode = compliance_mode
        self.time_travel = time_travel
        self.budget_allocation = budget_allocation
        self.context_sharing = context_sharing
        self.anomaly_detection = anomaly_detection
        self.lineage = lineage
        self.ab_mode = ab_mode
        self.domain_prompt = domain_prompt
        self._prompt_scoring = prompt_scoring
        self._ab_results: list[dict] = []
        self._cumulative_tokens = 0  # tracks token usage within current span
        self._request_tokens: int | None = None  # set by begin_request(): this request's size drives the level
        # stable_history: a per-instance scope for the Rust result cache's reuse keys (see the class docstring).
        # checkpoint (a `context_compiler.checkpoint.Checkpoint`, with stable_history): the reuse scope is then
        # namespace + workspace + conversation, so the pins survive a restart; without it the scope is the random
        # per-instance base and the library's behaviour is unchanged.
        self._checkpoint = checkpoint if stable_history else None
        self._fallback_base = uuid.uuid4().hex if stable_history else None
        self._reuse_base = (self._checkpoint.namespace if self._checkpoint is not None and self._checkpoint.enabled
                            else self._fallback_base)
        self.checkpoint_outcomes: dict[str, int] = {}  # this request's `process()` checkpoint outcomes, by code
        # Outside a request (and for a conversation the checkpoint does not take) the scope is private to the instance.
        self._idle_scope = self._fallback_base if self._checkpoint is not None else self._reuse_base
        self._reuse_scope = self._idle_scope  # per conversation inside begin_request(conversation=...)
        self._breakpoint_manager = breakpoint_manager

        # Compiler instances per level — each has its own Rust cache
        self._compilers = {}
        for lvl in ("O0", "O1", "O2"):
            self._compilers[lvl] = ContextCompiler(
                level=lvl,
                min_quality=min_quality,
                safety=safety,
                redact_pii=redact_pii,
            )
        self._compiler = self._compilers.get(level, self._compilers["O2"])
        # Separate O0 compiler for safety-only scans (no compression)
        self._scanner = ContextCompiler(
            level="O0",
            safety=True,
            redact_pii=redact_pii,
        )

        # Resolve metrics sink: explicit sink > explicit DSN > env var > in-memory
        self._sink = self._resolve_sink(metrics_sink, metrics_dsn)

        # Load monitor config: explicit object > path > default
        if monitor_config is not None:
            self._monitor = monitor_config
        elif monitor_config_path:
            try:
                from context_compiler._core import MonitorConfig
                self._monitor = MonitorConfig.from_file(monitor_config_path)
            except Exception as e:
                logger.warning("Failed to load monitor config from %s: %s", monitor_config_path, e)
                self._monitor = None
        else:
            try:
                from context_compiler._core import MonitorConfig
                self._monitor = MonitorConfig()
            except ImportError:
                self._monitor = None

        self._guardrails: Any = None
        if guardrails:
            # Prefer Rust-native guardrail engine (microsecond performance)
            try:
                from context_compiler._core import GuardrailEngine as RustGuardrailEngine
                # CC_GUARDRAILS_YAML: a guardrail YAML (the preset's shape) replaces the built-in preset, e.g. to set a
                # category's local_read_action or the local_read_tools list. Unset or unreadable: the built-in preset.
                _yaml = os.environ.get("CC_GUARDRAILS_YAML", "").strip()
                try:
                    self._guardrails = RustGuardrailEngine.from_file(_yaml) if _yaml else RustGuardrailEngine.default_presets()
                except Exception as e:
                    logger.warning("CC_GUARDRAILS_YAML not loaded (%s); using the built-in preset", type(e).__name__)
                    self._guardrails = RustGuardrailEngine.default_presets()
                self._guardrails_rust = True
                logger.info("Using Rust-native GuardrailEngine (%d rules)", self._guardrails.rule_count)
            except (ImportError, AttributeError):
                # Fallback to Python guardrail engine
                from context_compiler.guardrails import GuardrailEngine
                self._guardrails = GuardrailEngine(
                    on_pii=on_pii,
                    on_secrets=on_secrets,
                    on_blocked_content=on_blocked_content,
                )
                self._guardrails_rust = False
                logger.info("Using Python GuardrailEngine (Rust engine not available)")

        self._content_store: Any = None
        if store_content:
            from context_compiler.metrics.content_store import ContentStore
            self._content_store = ContentStore()
        # Stored content is never raw (security plan S6): redacted, or vault tokens when both of these are given
        # (content_protect.protect_pair; the vault store holds only AES-GCM ciphertext).
        self._content_vault_key = content_vault_key or None
        self._content_vault_store = content_vault_store

        self._dedup_store = None
        if dedup:
            from context_compiler.dedup import ContentDedup
            self._dedup_store = ContentDedup()

        # Delta compression for conversation history
        self._delta = None
        if dedup:  # Delta works alongside dedup
            try:
                from context_compiler.delta import DeltaCompressor
                self._delta = DeltaCompressor()
            except ImportError:
                pass

        # Progressive summarization (lazy-loaded compilers)
        self._progressive = None
        if progressive:
            from context_compiler.progressive import ProgressiveSummarizer
            self._progressive = ProgressiveSummarizer()

        # Time travel — snapshot recording
        self._time_travel = None
        if time_travel:
            from context_compiler.time_travel import TimeTraveler
            self._time_travel = TimeTraveler()

        # Budget marketplace — per-category budget enforcement
        self._budget_market = None
        if budget_allocation is not None:
            from context_compiler.budget_market import BudgetMarketplace
            self._budget_market = BudgetMarketplace(self.context_window, budget_allocation)

        # Lossless restore guarantee (compliance mode)
        self._compliance = None
        if compliance_mode:
            from context_compiler.compliance import ComplianceManager
            self._compliance = ComplianceManager(session_id=session_id, agent_id=agent_id)

        # Cross-agent context sharing
        self._context_exporter = None
        if context_sharing:
            from context_compiler.context_package import ContextExporter
            self._context_exporter = ContextExporter()
        self._imported_contexts: list = []
        self._handoff = handoff_governance  # HandoffGovernance shared by the project's agents; None = process default

        # Compression anomaly detection
        self._anomaly_detector = None
        if anomaly_detection:
            from context_compiler.anomaly import AnomalyDetector
            self._anomaly_detector = AnomalyDetector()

        # Context lineage tracking
        self._lineage = None
        if lineage:
            from context_compiler.lineage import LineageTracker
            self._lineage = LineageTracker()

        # Compression dictionary (lossless phrase replacement)
        self._compression_dict = None
        self._shorthand = None
        self._rust_dict = False
        if compression_dict:
            # Try Rust dictionary first (2046 entries, Aho-Corasick — much faster)
            try:
                from context_compiler._core import dict_compress, shorthand_compress
                self._rust_dict = True
                logger.info("Using Rust dictionary (2046 entries) + shorthand (139 entries)")
            except ImportError:
                self._rust_dict = False
            # Fallback to Python dictionary
            if not self._rust_dict:
                from context_compiler.compression_dict import CompressionDictionary, load_english
                if compression_dict is True or compression_dict == "english":
                    self._compression_dict = load_english()
                elif isinstance(compression_dict, str):
                    self._compression_dict = CompressionDictionary(name=compression_dict)
                    self._compression_dict.load_file(compression_dict)
            # Always load Python shorthand as secondary layer
            try:
                from context_compiler.shorthand import compress_shorthand
                self._shorthand = compress_shorthand
            except ImportError:
                pass

        # Memory manager — STM (current span) + LTM (cross-span)
        self._memory = None
        try:
            from context_compiler.memory import ContextMemoryManager
            self._memory = ContextMemoryManager(
                stm_tokens=min(self.context_window // 4, 32000) if self.context_window > 0 else 32000,
                ltm_tokens=50000,
            )
        except ImportError:
            pass

        # Cost tracker
        self._cost_tracker = None
        try:
            from context_compiler.cost_tracker import CostTracker
            self._cost_tracker = CostTracker(model=self.llm_model or "gpt-4o")
        except ImportError:
            pass

        # Streaming compressor (available for wrapper to use)
        self._streaming_available = False
        try:
            from context_compiler._core import stream_compress
            self._streaming_available = True
        except ImportError:
            pass

        # A/B strategy testing (optional)
        self._ab_test = None
        if self.ab_mode:
            try:
                from context_compiler.ab_strategies import ABTestManager
                self._ab_test = ABTestManager()
                self._ab_test.load_presets("full", "light", "none")
            except ImportError:
                pass

        # Budget tracker
        self._budget_tracker = None
        try:
            from context_compiler.budget_tracker import BudgetTracker
            self._budget_tracker = BudgetTracker(model=self.llm_model or "gpt-4o")
        except ImportError:
            pass

        # OpenTelemetry export (optional, legacy CC_OTEL_ENDPOINT): metrics only, through context_compiler.otel's
        # batch pipeline, so nothing is exported on this thread. Agent ids are local_only and are not sent.
        self._otel = None
        otel_endpoint = os.environ.get("CC_OTEL_ENDPOINT", "")
        if otel_endpoint:
            try:
                from context_compiler.otel import legacy_packet_exporter
                self._otel = legacy_packet_exporter(otel_endpoint)
            except Exception:
                self._otel = None

        # Shorthand ledger (tracks AQ vs user abbreviations)
        self._shorthand_ledger = None
        if self._rust_dict or self._shorthand:
            try:
                from context_compiler.shorthand_ledger import ShorthandLedger
                self._shorthand_ledger = ShorthandLedger()
            except ImportError:
                pass

        # Guard rules (cc-rules) for apps that call the model directly: None/False = off (no cost), a list of rules,
        # a path to a JSON rules file, or True for cc.config.json "rules". Invalid rules raise ValueError here.
        # rule_channels: notify channels (a list of {id, kind, ...} or a dict id -> {kind, ...}); when None they are
        # read from cc.config.json "rule_channels" (also with a rules list); pass {} for none.
        # The engine's built-in rules (spend $20 session / $5 subagent / $100 day, 200 turns, tool loops, no
        # progress, cache loss) always run too; pass a rule with a builtin.* id (e.g. "enabled": false) to turn one
        # off or retune it. builtin.stopped never fires here (no database to stop a session). See RuntimeGuard.
        self._guard_tl = threading.local()  # last_run / last_guard per thread: an interceptor shared by threads
        self._fallback_run_id = str(uuid.uuid4())
        self._rules_guard = None
        if rules is not None and rules is not False:
            from context_compiler.rule_actions import config_channels
            from context_compiler.runtime_guard import RuntimeGuard, rules_from
            cfg = self._load_config() if (rules is True or rule_channels is None) else {}
            chans = rule_channels if rule_channels is not None else cfg.get("rule_channels")
            self._rules_guard = RuntimeGuard(rules_from(rules, cfg), config_channels(chans), client="runtime")

    def set_llm_model(self, model: str) -> None:
        """Switch the model being served, e.g. from each proxied request's
        `model` field. Span metadata and cost pricing follow it."""
        if not model or model == self.llm_model:
            return
        self.llm_model = model
        if self._cost_tracker is not None:
            from context_compiler.cost_tracker import get_pricing
            self._cost_tracker.model = model
            self._cost_tracker.pricing = get_pricing(model)

    def _resolve_context_window(self, value):
        from context_compiler.middleware import MODEL_WINDOWS, model_window
        if value == "max":
            return max(MODEL_WINDOWS.values()) if MODEL_WINDOWS else 128_000
        if value == "auto":
            for model in (self.llm_model, self.slm_model):
                if model and model_window(model):
                    return model_window(model)
            return 128_000
        return int(value) if value else 0

    @property
    def features(self) -> dict[str, bool]:
        return {
            "cache_alignment": self.cache_alignment,
            "dedup": self.dedup,
            "progressive": self.progressive,
            "rag_scoring": self.rag_scoring,
            "compliance_mode": self.compliance_mode,
            "time_travel": self.time_travel,
            "budget_allocation": self.budget_allocation is not None,
            "context_sharing": self.context_sharing,
            "anomaly_detection": self.anomaly_detection,
            "lineage": self.lineage,
            "compression_dict": self._compression_dict is not None or self._rust_dict,
            "shorthand": self._shorthand is not None or self._rust_dict,
            "ab_mode": self.ab_mode,
            "memory": self._memory is not None,
            "cost_tracking": self._cost_tracker is not None,
            "delta_compression": self._delta is not None,
            "streaming": self._streaming_available,
            "ab_testing": self._ab_test is not None,
            "budget_tracker": self._budget_tracker is not None,
            "otel_export": self._otel is not None,
            "shorthand_ledger": self._shorthand_ledger is not None,
            "checkpoint": self._checkpoint is not None and self._checkpoint.enabled,
        }

    def export_context(self, span_id: str = "", recipients=None, labels=(), ttl_s: int = 3600,
                       export: bool = True, original_content: bool = True):
        """Export recorded context. Without `recipients`: the legacy, unsigned ContextPackage (imports as
        unverified). With `recipients`: a governed package sealed in Rust for exactly those agents, every item
        carrying `labels` and the `export` / `original_content` permissions; returns the package JSON.
        Raises HandoffRefused when Rust refuses to seal."""
        if self._context_exporter is None:
            raise RuntimeError("context_sharing is not enabled")
        if recipients is None:
            return self._context_exporter.export(self.agent_id, span_id)
        from context_compiler.handoff_governance import default_governance
        gov = self._handoff or default_governance()
        items = self._context_exporter.governed_items(labels=labels, export=export, original_content=original_content)
        return gov.seal(self.agent_id, recipients, items, ttl_s=ttl_s)

    def import_context(self, package, recipient: str | None = None) -> dict:
        """Import a package from another agent through the Rust handoff governor (integrity, expiry, project,
        recipient, replay, blocked set, policy controls). Only released items are kept, as an ImportedContext.
        Returns the decision {verdict, record, items, vault_entries}. A legacy ContextPackage is unverified: allowed
        with a warning on a local install, blocked on a shared one."""
        from context_compiler.context_package import ImportedContext
        from context_compiler.handoff_governance import default_governance
        gov = self._handoff or default_governance()
        decision = gov.import_package(package, recipient or self.agent_id)
        if decision["verdict"] != "block":
            self._imported_contexts.append(ImportedContext.from_decision(decision))
        return decision

    @property
    def anomalies(self):
        """Return list of anomaly alerts detected so far."""
        if self._anomaly_detector is None:
            return []
        return self._anomaly_detector.alerts

    @property
    def ab_results(self) -> list[dict]:
        """A/B test results — comparison of compressed vs passthrough."""
        return list(self._ab_results)

    def ab_summary(self) -> dict:
        """Aggregate A/B test summary."""
        if not self._ab_results:
            return {"tests": 0}
        total_a = sum(r["a_tokens"] for r in self._ab_results)
        total_b = sum(r["b_tokens"] for r in self._ab_results)
        savings = (1 - total_a / max(total_b, 1)) * 100
        return {
            "tests": len(self._ab_results),
            "a_total_tokens": total_a,
            "b_total_tokens": total_b,
            "savings_pct": round(savings, 1),
            "a_label": "compressed",
            "b_label": "passthrough",
            "per_source": self._ab_results,
        }

    def ab_reset(self) -> None:
        """Clear A/B test results."""
        self._ab_results.clear()

    def get_memory_context(self, budget: int = 8000) -> list:
        """Get assembled context from STM + LTM within token budget."""
        if self._memory is None:
            return []
        return self._memory.get_context(budget=budget)

    def store_fact(self, key: str, fact: str, source_type: str = "system") -> None:
        """Store a persistent fact in long-term memory (skips compression)."""
        if self._memory:
            self._memory.store_fact(key, fact, source_type=source_type)

    def memory_summary(self) -> dict:
        """Get memory utilization summary."""
        if self._memory is None:
            return {"enabled": False}
        return {"enabled": True, **self._memory.summary()}

    def cost_summary(self) -> dict:
        """Get cost tracking summary."""
        if self._cost_tracker is None:
            return {"enabled": False}
        return {"enabled": True, **self._cost_tracker.summary()}

    def budget_summary(self) -> dict:
        """Get budget tracking summary."""
        if self._budget_tracker is None:
            return {"enabled": False}
        try:
            return {"enabled": True, **self._budget_tracker.summary()}
        except Exception:
            return {"enabled": False}

    def decompress(self, text: str) -> str:
        """Reverse dictionary + shorthand compression — restore original verbose phrases."""
        if self._rust_dict:
            try:
                from context_compiler._core import dict_decompress, shorthand_expand
                text = shorthand_expand(text)
                text = dict_decompress(text)
                return text
            except Exception:
                pass
        if self._shorthand:
            text = self._shorthand.expand(text)
        if self._compression_dict:
            text = self._compression_dict.decompress(text)
        return text

    def trace_lineage(self, packet_id: str) -> list | None:
        """Trace lineage back to root origin for a packet."""
        if self._lineage is None:
            return None
        return self._lineage.trace_back(packet_id)

    def lineage_summary(self) -> dict | None:
        """Get lineage summary statistics."""
        if self._lineage is None:
            return None
        return self._lineage.summary()

    def lineage_graph(self) -> dict | None:
        """Export lineage as a graph for visualization."""
        if self._lineage is None:
            return None
        return self._lineage.to_graph()

    @staticmethod
    def _load_config() -> dict:
        """Load config from cc.config.json (searches current dir, project root, home dir)."""
        import json as _json
        from pathlib import Path as _Path
        search_paths = [
            _Path.cwd() / "cc.config.json",
            _Path(__file__).parent.parent.parent.parent / "cc.config.json",
            _Path.home() / ".cc.config.json",
            _Path.home() / ".config" / "context-compiler" / "config.json",
        ]
        for p in search_paths:
            try:
                if p.exists():
                    return _json.loads(p.read_text())
            except Exception:
                pass
        return {}

    @staticmethod
    def _resolve_sink(explicit_sink: Any, dsn: str | None) -> Any:
        """Resolve which metrics sink to use.

        Priority: explicit sink > explicit DSN > CC_METRICS_DSN env var > config file > InMemorySink.
        """
        if explicit_sink is not None:
            return explicit_sink

        # Check explicit DSN, then env var, then config file
        resolved_dsn = dsn or os.environ.get("CC_METRICS_DSN", "")
        if not resolved_dsn:
            config = ContextInterceptor._load_config()
            resolved_dsn = config.get("metrics_dsn", "")

        if resolved_dsn and resolved_dsn.startswith("postgresql"):
            try:
                from context_compiler.metrics.postgres import PostgresSink
                return PostgresSink(resolved_dsn)
            except ImportError:
                logger.warning(
                    "CC_METRICS_DSN is set to PostgreSQL but psycopg is not installed. "
                    "Install with: pip install agentqila[postgres]. "
                    "Falling back to in-memory sink."
                )
            except Exception as e:
                logger.warning(
                    "Failed to connect to PostgreSQL (%s). Falling back to in-memory sink.", e
                )

        from context_compiler.metrics.memory import InMemorySink
        return InMemorySink()

    def intercept(
        self,
        fn: Optional[Callable] = None,
        *,
        source: str = "tool",
        name: Optional[str] = None,
        level: Optional[str] = None,
        preserve_keys: Optional[List[str]] = None,
    ) -> Callable:
        """Decorator to intercept a function's return value.

        Compresses the result, scans for PII, applies guardrails,
        and logs metrics. Works with or without arguments::

            @cc.intercept
            def tool(): ...

            @cc.intercept(source="mcp", name="read_file")
            def handler(): ...
        """
        def decorator(func: Callable) -> Callable:
            tool_name = name or func.__name__
            tool_level = level or self.level

            @functools.wraps(func)
            def wrapper(*args: Any, **kwargs: Any) -> Any:
                if preserve_keys is not None:
                    logger.warning("preserve_keys is not yet implemented and will be ignored")
                # Track nesting at decorator level
                depth = _get_nesting_depth()
                _set_nesting_depth(depth + 1)
                try:
                    # Time only the call itself, in nanoseconds (microsecond precision when reported)
                    t0 = time.perf_counter_ns()
                    result = func(*args, **kwargs)
                    call_ms = (time.perf_counter_ns() - t0) / 1_000_000
                    return self._process_result(
                        result,
                        source=source,
                        name=tool_name,
                        level=tool_level,
                        call_latency_ms=call_ms,
                    )
                finally:
                    _set_nesting_depth(depth)

            return wrapper

        if fn is not None:
            return decorator(fn)
        return decorator

    # ── Convenience decorators for common source types ──

    def tool(self, fn=None, *, name=None):
        """Decorator for tool functions. Usage: @cc.tool"""
        return self.intercept(fn, source="tool", name=name)

    def mcp_tool(self, fn=None, *, name=None):
        """Decorator for MCP server tools. Usage: @cc.mcp_tool"""
        return self.intercept(fn, source="mcp", name=name)

    def agent_call(self, fn=None, *, name=None):
        """Decorator for sub-agent calls. Usage: @cc.agent_call"""
        return self.intercept(fn, source="agent", name=name)

    def a2a_call(self, fn=None, *, name=None):
        """Decorator for agent-to-agent calls. Usage: @cc.a2a_call"""
        return self.intercept(fn, source="a2a", name=name)

    def rag_retrieve(self, fn=None, *, name=None):
        """Decorator for RAG retrieval. Usage: @cc.rag_retrieve"""
        return self.intercept(fn, source="rag", name=name)

    def memory_read(self, fn=None, *, name=None):
        """Decorator for memory reads. Usage: @cc.memory_read"""
        return self.intercept(fn, source="memory_read", name=name)

    def intercept_value(
        self,
        value: Any,
        source: str = "tool",
        name: str = "",
        task: Optional[str] = None,
        call_latency_ms: Optional[float] = None,
        steps: Optional[list] = None,
        record: bool = True,
        redact_pii: Optional[bool] = None,
        on_secrets: Optional[str] = None,
    ) -> str:
        """Intercept a raw value inline (no decorator needed).

        Usage::

            raw = external_tool(args)
            safe = cc.intercept_value(raw, source="rag", name="chunk_1")

        Pass `call_latency_ms` when the caller measured how long producing the
        value took. It is recorded as the packet's latency.

        Pass a list as `steps` to receive one `ContentRecord` describing what each
        pass did (execution trace); the return value is the same either way.

        `record=False` processes the value exactly as usual (same output, same
        `steps` record) but emits no telemetry packet or content pair. The proxy
        uses it for conversation history resent unchanged from an earlier request,
        which was already recorded when it was first sent.

        `redact_pii` overrides the instance's `redact_pii` for this call only (None =
        the instance setting). `on_secrets` sets the secrets guardrail's action for
        this call: "block", "warn" or "pass". None keeps the guardrail engine's own
        action, which for the built-in Rust engine is "block" whatever the
        constructor's `on_secrets` says (that argument only configures the Python
        engine). The instance is never changed, so one interceptor can serve
        concurrent requests under different policies.
        """
        depth = _get_nesting_depth()
        _set_nesting_depth(depth + 1)
        try:
            return self._process_result(value, source=source, name=name, call_latency_ms=call_latency_ms, task=task,
                                        steps=steps, record=record, redact_pii=redact_pii, on_secrets=on_secrets)
        finally:
            _set_nesting_depth(depth)

    def intercept_messages(
        self,
        messages: list,
        system: str = "",
        response_text: str = "",
    ) -> None:
        """Emit telemetry for an LLM call's messages (system, user, assistant).

        Call this around each LLM API call to trace the full conversation::

            cc.intercept_messages(messages, system=system_prompt)
            response = client.messages.create(...)
            cc.intercept_messages([], response_text=response_content)
        """
        # Analyze full context using Rust (accumulated breakdown)
        try:
            from context_compiler._core import analyze_context as _analyze
            msg_tuples = []
            if system:
                msg_tuples.append(("system", system))
            for msg in messages:
                role = msg.get("role", "")
                content = msg.get("content", "")
                if isinstance(content, list):
                    parts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
                    content = "\n".join(parts) if parts else str(content)
                if content and isinstance(content, str):
                    msg_tuples.append((role, content))
            if msg_tuples:
                self._last_context_analysis = _analyze(msg_tuples, self.context_window)
        except (ImportError, Exception):
            self._last_context_analysis = None

        # Emit each message part as a separate interception
        if system:
            self._process_result(system, source="llm_call", name="system_prompt")
        for msg in messages:
            role = msg.get("role", "")
            content = msg.get("content", "")
            if isinstance(content, list):
                parts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
                content = "\n".join(parts) if parts else str(content)
            if not content or not isinstance(content, str):
                continue
            if role == "user":
                self._process_result(content, source="llm_call", name="user_message")
            elif role == "assistant":
                self._process_result(content, source="llm_call", name="assistant_response")
            elif role in ("tool", "function"):
                self._process_result(content, source="tool", name="tool_result")
        if response_text:
            self._process_result(response_text, source="llm_call", name="assistant_response")

    def _report_prompts(self, messages: list, system: str) -> None:
        """Hand the request's system / domain / user prompts to prompt scoring.

        Never raises: scoring must not break the request path.
        """
        try:
            import json as _json
            from context_compiler._core import prompt_extract, prompt_version

            # The Rust split (cc_observe prompt_scoring::extract_prompts): the user prompt is the last message a
            # person typed (classify_prompt == human), and human_turn holds only when it is the last chat message.
            body = _json.dumps({"system": system if isinstance(system, str) else "",
                                "messages": messages if isinstance(messages, list) else []},
                               default=str).encode("utf-8")
            prompts = _json.loads(prompt_extract(body))
            if self.domain_prompt and isinstance(self.domain_prompt, str):
                prompts["domain"] = _json.loads(prompt_version("domain", self.domain_prompt))
            run_id, turn_seq = _get_current_run()
            run_kw = {"run_id": run_id, "turn_seq": turn_seq} if run_id else {}
            self._prompt_scoring.observe(prompts, _get_current_span() or "", self.session_id, self.agent_id,
                                         model=self.llm_model, **run_kw)
        except Exception:
            logger.warning("prompt scoring observe failed", exc_info=True)

    @staticmethod
    def _new_run_identity():
        """The per-interceptor run tracker (no turn seed: no database on the request path), or None when the run
        module cannot load (then every request's last_run is None)."""
        try:
            from context_compiler import runs
            return runs.RunIdentity()
        except Exception:
            logger.warning("run tracking unavailable", exc_info=True)
            return None

    def _resolve_run(self, messages: list, conversation_id: Optional[str]) -> None:
        """Assign this request its run and turn; never raises."""
        try:
            from context_compiler import runs
            tracker = getattr(self, "_run_identity", None)
            if tracker is None:
                raise RuntimeError("run tracking unavailable")
            sid = runs.canonical_uuid(self.session_id) if self.session_id else None
            headers = [("x-claude-code-session-id", sid)] if sid else []
            data: dict = {"messages": messages}
            if self.llm_model:
                data["model"] = self.llm_model
            key = (conversation_id if isinstance(conversation_id, str) and conversation_id
                   else runs.conversation_key_for_runtime(messages))
            ctx = tracker.resolve(headers, data, key, count=True, is_main=True)
            self.last_run = ctx
            self._thread_run = ctx
            _set_current_run(ctx.run_id, ctx.turn_seq)
        except Exception:
            self.last_run = None
            self._thread_run = None
            logger.debug("run resolution failed", exc_info=True)

    def intercept_request(
        self,
        messages: list,
        system: str = "",
        *,
        conversation_id: Optional[str] = None,
        model: Optional[str] = None,
        max_tokens: Optional[int] = None,
    ) -> tuple:
        """Intercept and compress an LLM request BEFORE sending.

        With rules (``ContextInterceptor(rules=...)``) the result is a ``GuardedRequest``: unpack
        ``(system, messages)`` as before and send ``.model`` / ``.max_tokens`` (a rule may have switched or capped
        them); a blocked request raises ``GuardBlocked``. Report the response with ``after_response(usage)``.
        Without rules the result is the plain ``(system, messages)`` tuple and ``model`` / ``max_tokens`` are unused.

        Also resolves the run and turn (see ``context_compiler.runs``) with a per-interceptor tracker: the
        session is ``session_id`` when it is a UUID, the conversation is ``conversation_id`` or, when not
        given, derived from ``messages``. The result is in ``self.last_run`` and tags telemetry on this thread.
        The current run is deliberately NOT cleared on return, so the LLM call the app makes next carries it.
        Tracker failures are swallowed (``last_run`` becomes None).

        Compresses system prompt, skills, user messages, and history.
        Returns (compressed_system, compressed_messages) ready for the LLM.

        This is where AQ adds the most value — compressing the entire
        request payload including system prompt, skills files, CLAUDE.md,
        AGENTS.md, conversation history, etc.

        Usage::

            # Before:
            response = client.chat.completions.create(
                model="gpt-4o",
                messages=[{"role": "system", "content": huge_system_prompt}, ...],
            )

            # After — AQ compresses everything:
            compressed_sys, compressed_msgs = cc.intercept_request(
                messages=messages,
                system=system_prompt,  # includes skills.md, CLAUDE.md, etc.
            )
            response = client.chat.completions.create(
                model="gpt-4o",
                messages=[{"role": "system", "content": compressed_sys}] + compressed_msgs,
            )

        Source types tracked:
        - system prompt → source="system", name="system_prompt"
        - skills/instructions → source="system", name="skills"
        - user messages → source="llm_call", name="user_message"
        - assistant messages → source="llm_call", name="assistant_response"
        - tool results → source="tool", name="tool_result"
        - history → source="history", name="history"
        """
        self._resolve_run(messages, conversation_id)
        if self._prompt_scoring is not None:
            self._report_prompts(messages, system)

        # Compress system prompt (biggest win — static, repeats every call)
        compressed_system = system
        if system:
            compressed_system = str(self._process_result(
                system, source="system", name="system_prompt"
            ))
            # Mark as compressed for cache alignment
            if self._memory:
                self._memory.mark_compressed(compressed_system)

        # Compress each message
        compressed_messages = []
        for msg in messages:
            role = msg.get("role", "")
            content = msg.get("content", "")

            if not content or not isinstance(content, str):
                compressed_messages.append(msg)
                continue

            # Determine source type
            if role == "system":
                source, name = "system", "system_prompt"
            elif role == "user":
                source, name = "llm_call", "user_message"
            elif role == "assistant":
                source, name = "llm_call", "assistant_response"
            elif role in ("tool", "function"):
                source, name = "tool", msg.get("name", "tool_result")
            else:
                source, name = "history", "history"

            compressed_content = str(self._process_result(content, source=source, name=name))
            compressed_messages.append({**msg, "content": compressed_content})

        # Run context analysis on the compressed request
        try:
            from context_compiler._core import analyze_context as _analyze
            msg_tuples = []
            if compressed_system:
                msg_tuples.append(("system", compressed_system))
            for msg in compressed_messages:
                c = msg.get("content", "")
                if c and isinstance(c, str):
                    msg_tuples.append((msg.get("role", ""), c))
            if msg_tuples:
                self._last_context_analysis = _analyze(msg_tuples, self.context_window)
        except Exception:
            pass

        if self._rules_guard is None:
            return compressed_system, compressed_messages
        return self._guard_request(compressed_system, compressed_messages, model, max_tokens)

    def close(self) -> None:
        """Stop the guard rules' threads (tick, record/notify) after flushing queued notifications, and shut down
        the legacy OpenTelemetry packet exporter (CC_OTEL_ENDPOINT) if there is one. Idempotent. The interceptor
        still works afterwards, but rule firings are no longer recorded or notified and packets are not exported."""
        otel, self._otel = getattr(self, "_otel", None), None
        if otel is not None:
            try:
                otel.shutdown()
            except Exception:
                logger.debug("otel shutdown failed", exc_info=True)
        g = getattr(self, "_rules_guard", None)
        if g is not None and not getattr(self, "_rules_closed", False):
            self._rules_closed = True
            try:
                g.close()
            except Exception:
                logger.debug("guard close failed", exc_info=True)

    def __enter__(self) -> "ContextInterceptor":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    @property
    def last_guard(self):
        """The guard's decision on this thread's last intercept_request (RuntimeDecision), None after its
        after_response or without rules. Per thread: threads sharing one interceptor each see their own."""
        tl = getattr(self, "_guard_tl", None)
        return getattr(tl, "guard", None) if tl is not None else None

    @last_guard.setter
    def last_guard(self, d) -> None:
        tl = getattr(self, "_guard_tl", None)
        if tl is not None:
            tl.guard = d

    @property
    def _thread_run(self):
        tl = getattr(self, "_guard_tl", None)
        return getattr(tl, "run", self.last_run) if tl is not None else self.last_run

    @_thread_run.setter
    def _thread_run(self, ctx) -> None:
        tl = getattr(self, "_guard_tl", None)
        if tl is not None:
            tl.run = ctx

    # Request-body keys of a provider call the guard reads and may edit; everything else (timeout, extra_headers,
    # ...) is a transport option and passes through untouched.
    _GUARD_BODY_KEYS = ("model", "messages", "system", "max_tokens", "tools", "tool_choice", "thinking",
                        "output_config", "metadata", "stop_sequences", "temperature", "top_p", "top_k", "stream")

    def _guard_call(self, kwargs: dict) -> tuple:
        """The guard on a provider call's keyword arguments (cc_wrap): (kwargs to send, decision). Raises
        GuardBlocked when a rule blocks the call; any other failure sends the original kwargs (decision None).
        The checked body shares the caller's objects (the engine reads them and never mutates them); an edit
        replaces the keys it changed."""
        from context_compiler.runtime_guard import GuardBlocked
        try:
            self._resolve_run(kwargs.get("messages") or [], None)
            body = {k: kwargs[k] for k in self._GUARD_BODY_KEYS if k in kwargs}
            d = self._guard_body(body)
            return {**kwargs, **d.body}, d
        except GuardBlocked:
            raise
        except Exception:
            logger.warning("guard preparation failed; sending the request unchanged", exc_info=True)
            return kwargs, None

    def _guard_body(self, body: dict):
        """The guard on a request body with this thread's run and turn (fail open; GuardBlocked on a block).
        Without run tracking the engine counts the turns from the body itself."""
        run = self._thread_run
        run_id = run.run_id if run else self._fallback_run_id
        d = self._rules_guard.before(
            body, run_id=run_id, root_run_id=(run.parent_run_id or run.run_id) if run else run_id,
            turn_seq=run.turn_seq if run else None, starts_turn=bool(run.new_turn) if run else None,
            subagent_type=(run.agent_type if run else ""))
        self.last_guard = d
        return d

    def _guard_request(self, system: Any, messages: list, model: Optional[str], max_tokens: Optional[int]):
        import copy
        from context_compiler.runtime_guard import GuardedRequest
        body: dict = {"model": model or self.llm_model or "", "messages": copy.deepcopy(list(messages))}
        if system:
            body["system"] = system
        if max_tokens is not None:
            body["max_tokens"] = int(max_tokens)
        self.last_guard = None
        d = self._guard_body(body)
        b = d.body
        return GuardedRequest(b.get("system", system), b.get("messages", messages), model=b.get("model") or model,
                              max_tokens=b.get("max_tokens", max_tokens), guard=d)

    def after_response(self, usage: Any, *, request: Any = None, content: Any = None,
                       model: Optional[str] = None) -> Optional[dict]:
        """Report a model response to the guard: its usage (spend, cache state, after_response rules) and the tool
        calls in ``content`` (e.g. Anthropic ``response.usage`` and ``response.content``). Releases the request.

        ``request``: the GuardedRequest (or its RuntimeDecision ``.guard``) the response answers; when omitted, this
        thread's last intercept_request. Pass it when requests overlap on one thread (async) or a response is
        reported on another thread. No-op (None) without rules."""
        if self._rules_guard is None:
            return None
        d = getattr(request, "guard", request) if request is not None else self.last_guard
        if d is not None and getattr(d, "run_id", None):
            run_id, root, rid = d.run_id, (d.root_run_id or d.run_id), (d.request_id or None)
        else:
            run = self._thread_run
            run_id = run.run_id if run else self._fallback_run_id
            root, rid = ((run.parent_run_id or run.run_id) if run else run_id), None
        if d is not None and d is self.last_guard:
            self.last_guard = None  # one response per request: a second report counts spend only
        return self._rules_guard.after(usage, request_id=rid, run_id=run_id, root_run_id=root, model=model,
                                       content=content)

    @property
    def last_context_analysis(self) -> dict | None:
        """Last context analysis from Rust (accumulated breakdown)."""
        return getattr(self, '_last_context_analysis', None)

    def get_model(self, step: str = "intermediate") -> str | None:
        """Return the appropriate model name for the current tier and step.

        Args:
            step: "intermediate" for tool-processing steps, "final" for synthesis.

        Returns:
            Model name string, or None if model_tier is "compress_only".

        Usage::

            model = cc.get_model("intermediate")  # SLM for tool steps
            if model is None:
                # compress_only mode — no LLM call
                return compressed_result
            response = client.messages.create(model=model, ...)

            model = cc.get_model("final")  # LLM for synthesis
        """
        if self.model_tier == "compress_only":
            return None
        if self.model_tier == "slm":
            return self.slm_model
        # full tier
        if step == "final":
            return self.llm_model
        return self.slm_model

    def wrap(self, client: Any) -> CompressedClient:
        """Wrap an LLM client with compression.

        Returns a CompressedClient configured with this interceptor's settings.
        """
        return CompressedClient(
            client,
            level=self.level,
            min_quality=self.min_quality,
            redact_pii=self.redact_pii,
            cache_alignment=self.cache_alignment,
        )

    def wrap_bedrock(self, client: Any) -> Any:
        """Wrap an AWS Bedrock runtime client with AQ interception.

        Usage::
            bedrock = boto3.client("bedrock-runtime")
            wrapped = cc.wrap_bedrock(bedrock)
            response = wrapped.converse(modelId="anthropic.claude-3-sonnet-...", messages=[...])
        """
        from context_compiler.integrations.aws import BedrockWrapper
        return BedrockWrapper(client, self)

    def wrap_strands(self, model_id: str = "anthropic.claude-sonnet-4-20250514", **kwargs) -> Any:
        """Create a CC-wrapped Strands BedrockModel.

        Usage::
            model = cc.wrap_strands("anthropic.claude-sonnet-4-20250514")
            agent = Agent(model=model, tools=[...])
        """
        from context_compiler.integrations.strands import CCBedrockModel
        return CCBedrockModel(self, model_id, **kwargs)

    def wrap_google(self, client: Any) -> Any:
        """Wrap a Google GenAI client with AQ interception.

        Usage::
            client = genai.Client()
            wrapped = cc.wrap_google(client)
            response = wrapped.models.generate_content(model="gemini-2.0-flash", contents="...")
        """
        from context_compiler.integrations.google import GoogleWrapper
        return GoogleWrapper(client, self)

    def expand(self, packet_id: str, level: int = 0) -> str:
        """Retrieve content at a specific resolution level.

        Checks progressive store first, then time_travel originals as fallback.
        """
        if self._progressive is not None:
            result = self._progressive.get_level(packet_id, level)
            if result:
                return result
        # Fallback to time-travel store (returns original text)
        if self._time_travel is not None:
            result = self._time_travel.expand(packet_id)
            if result:
                return result
        return ""

    def rewind(self, step: int):
        """Rewind to a specific step (time travel)."""
        if self._time_travel is None:
            return []
        return self._time_travel.rewind(step)

    def replay(self):
        """Replay all steps as a timeline (time travel)."""
        if self._time_travel is None:
            return []
        return self._time_travel.replay()

    def diff(self, packet_id: str):
        """Show original vs compressed diff (time travel)."""
        if self._time_travel is None:
            return {}
        return self._time_travel.diff(packet_id)

    @property
    def allocations(self):
        """Current budget marketplace allocations."""
        if self._budget_market is None:
            return {}
        return self._budget_market.allocations

    def verify_compliance(self) -> dict | None:
        """Verify all stored originals match their recorded hashes."""
        if self._compliance is None:
            return None
        return self._compliance.verify()

    def export_audit_trail(self) -> str | None:
        """Export compliance record as JSON for auditors."""
        if self._compliance is None:
            return None
        return self._compliance.export_audit_trail()

    def restore(self, packet_id: str) -> str | None:
        """Restore original text for a packet (compliance mode)."""
        if self._compliance is None:
            return None
        return self._compliance.restore(packet_id)

    @property
    def content_store(self):
        return self._content_store

    def _process_kwargs(self, source: str, name: str, redact_pii: Optional[bool], task: Optional[str],
                        text: Optional[str] = None) -> dict:
        """The Rust `process()` keyword arguments for one item (shared by `_process_result` and `prefetch`)."""
        lossy_ok = source not in ("tool", "system") and name not in _PROTECTED_NAMES
        level = self._capped(self.effective_level if self.context_window > 0 else self.level)
        ceiling = self._safety_ceiling(level, source, text)
        if ceiling is not None:
            # The hard safety ceiling (diagnosis 2026-12-14, rounds 1 and 3): the core cuts the item to it at this
            # level and its marker says `safety ceiling`.
            budgets = dict(self._request_budgets if self._request_budgets is not None else self.context_budgets or {})
            budgets["ceiling"] = ceiling
            kw = self._process_kwargs_at(level, source, name, redact_pii, task, lossy_ok)
            kw["budgets"] = json.dumps(budgets, sort_keys=True, separators=(",", ":"))
            return kw
        return self._process_kwargs_at(level, source, name, redact_pii, task, lossy_ok)

    #: Adaptive O0's ceiling: this share of the model's window, or ADAPTIVE_CEILING_TOKENS when the window is unknown.
    ADAPTIVE_CEILING_SHARE = 0.25
    ADAPTIVE_CEILING_TOKENS = 50_000
    #: The core's own ceiling at every level (cc_compiler::process::SAFETY_CEILING_TOKENS).
    CORE_CEILING_TOKENS = 200_000

    def _safety_ceiling(self, level: str, source: str, text: Optional[str]) -> Optional[int]:
        """The token ceiling to hand the core for this item, or None (the core's 200,000 alone, or under it). Adaptive
        O0: 25% of the window (50,000 unknown). Any other O0 (an explicit level or cap): the model's window when it is
        known and under 200,000. Only for tool and agent output over the ceiling."""
        if level != "O0" or source not in ("tool", "agent") or not text:
            return None
        if self.context_window > 0 and getattr(self, "_request_level_cap", None) != "O0":
            window = self._pressure_window()
            ceiling = int(window * self.ADAPTIVE_CEILING_SHARE) if window > 0 else self.ADAPTIVE_CEILING_TOKENS
        else:
            from context_compiler.middleware import model_window
            window = model_window(self.llm_model or "") or 0
            if not window or window >= self.CORE_CEILING_TOKENS:
                return None
            ceiling = window
        ceiling = max(200, min(ceiling, self.CORE_CEILING_TOKENS))  # the core's budget bounds
        return ceiling if _estimate_tokens(text) > ceiling else None

    def _process_kwargs_at(self, level, source, name, redact_pii, task, lossy_ok) -> dict:
        return dict(
            level=level,
            dict_compress_enabled=lossy_ok and bool(self._rust_dict or self._compression_dict),
            shorthand_enabled=lossy_ok and bool(self._rust_dict or self._shorthand),
            safety_enabled=self.safety,
            model=self.llm_model or "",
            redact_pii=self.redact_pii if redact_pii is None else bool(redact_pii),
            task=task,
            reuse_scope=self._reuse_scope,
            **self._budget_kwargs(),
        )

    def _budget_kwargs(self) -> dict:
        """`budgets=` for the Rust `process()` (JSON text; sorted keys so equal settings give equal text), or nothing."""
        budgets = self._request_budgets if self._request_budgets is not None else self.context_budgets
        if not budgets:
            return {}
        return {"budgets": json.dumps(budgets, sort_keys=True, separators=(",", ":"))}

    def prefetch(self, items, redact_pii: Optional[bool] = None) -> int:
        """Compute the Rust results for many string items at once, in parallel, before the sequential
        `intercept_value` calls that then hit the result cache. `items`: (text, source, name) or (text, source,
        name, task). Only warms the cache: what `intercept_value` returns is unchanged, and an item whose
        arguments differ there is simply computed again. Returns how many items were computed (0 on any error).

        Host hook: pass each text exactly as it will be given to `intercept_value`, i.e. after any host-side
        transform such as PII vault tokenization (the proxy tokenizes first, then prefetches the tokenized
        strings, then passes those same strings to `intercept_value`). Prefetching untransformed text only
        warms entries nothing will look up."""
        try:
            from context_compiler._core import process_prefetch
        except ImportError:
            return 0
        try:
            batch = self.prefetch_batch(items, redact_pii)
            return process_prefetch(batch, **self._budget_kwargs()) if batch else 0
        except BaseException:
            logger.warning("prefetch failed; items are compressed one by one", exc_info=True)
            return 0

    def prefetch_batch(self, items, redact_pii: Optional[bool] = None, reuse_scope: Optional[str] = None) -> list:
        """The `process_prefetch` tuples of `items` (see `prefetch`). `reuse_scope` replaces the request's scope: a
        host building the batch before `begin_request` (the checkpoint's read-through across replicas, C3 R3 SO16)
        passes the checkpoint scope it got; the level then does not matter (it is not part of an item's key)."""
        batch = []
        for item in items:
            text, source, name = item[0], item[1], item[2]
            task = item[3] if len(item) > 3 else None
            if not isinstance(text, str) or not text:
                continue
            if (reuse_scope is None and self._memory and not self._scoped_memo_off
                    and self._memory.is_already_compressed(text)):
                continue
            kw = self._process_kwargs(source, name, redact_pii, task, text)
            batch.append((text, source, name, kw["level"], kw["dict_compress_enabled"],
                          kw["shorthand_enabled"], kw["safety_enabled"], kw["model"], kw["redact_pii"],
                          kw["task"], kw["reuse_scope"] if reuse_scope is None else reuse_scope))
        return batch

    def begin_request(self, context_tokens: int, conversation: str = "", workspace: str = "",
                      checkpoint_scope: Optional[str] = None, context_budgets: Optional[dict] = None,
                      level_cap: Optional[str] = None, store_content: bool = True) -> None:
        """Pin the context pressure to one request: `context_tokens` (the request's size) against the window of
        the request's model (see `set_llm_model`; the configured window when the model is unknown), until
        `end_request()`. Every item of the request then gets the same level, and nothing carries over to the next
        request. Without it the pressure is per span.

        With `stable_history`, results are reused within `conversation` only (scope "<instance>:<conversation>"),
        so a selection or level chosen for one conversation is never reused in another; without a conversation
        the instance scope applies.

        With a checkpoint the scope is built in Rust from the checkpoint's namespace, `workspace` ("" in local mode)
        and `conversation`, and the conversation is noted for the checkpoint's TTL and flush. A conversation the
        checkpoint refuses (or a checkpoint that is off) gets a private per-instance scope: no pins, never shared.

        `context_budgets`: the request's workspace budgets (CT25, `{tool, code, document, table}`), used for every item
        of this request instead of the instance's `context_budgets`; None: the instance's. Cleared by `end_request`.

        `checkpoint_scope`: the scope a host already got from `checkpoint.begin(workspace, conversation)` (`""`:
        refused), so the note and any lazy load can run outside the host's own lock; this then only reads it."""
        self._request_tokens = max(0, int(context_tokens or 0))
        self._request_budgets = context_budgets if isinstance(context_budgets, dict) else None
        # `level_cap` (a client profile's level, O0..O3): this request's items use min(adaptive/configured, cap).
        # Per request and cleared by end_request; hosts call begin/end under their own lock, so no shared mutation.
        self._request_level_cap = level_cap if level_cap in _LEVEL_ORDER else None
        # store_content=False: no content pair for this request (narrow-only: True never turns storage on).
        self._request_no_content = store_content is False
        self.checkpoint_outcomes = {}
        # The request's workspace ("" in local mode): it keys the fallback scope and turns off the "already
        # compressed" shortcut, so one workspace's history never decides what another is sent (CR6), checkpoint or
        # not. The separators of the checkpoint scope never appear in the fallback one.
        self._request_workspace = str(workspace or "").replace("\x1f", "").replace("\x1e", "")
        from context_compiler import privacy_mode  # the content privacy mode of this request's workspace
        privacy_mode.CURRENT_WORKSPACE.set(self._request_workspace or privacy_mode.WS_DEFAULT)
        if self._reuse_base is not None:
            scope = ""
            if self._checkpoint is not None and conversation and checkpoint_scope is not None:
                scope = str(checkpoint_scope or "")
            elif self._checkpoint is not None and conversation:
                try:  # a checkpoint fault is a cold start, never a failed request
                    scope = self._checkpoint.begin(workspace, conversation) or ""
                except Exception:
                    scope = ""
            if scope:
                self._reuse_scope = scope
            else:
                base, ws = self._idle_scope, self._request_workspace
                if ws:
                    self._reuse_scope = f"{base}:{ws}\x1e{conversation}"
                else:
                    self._reuse_scope = f"{base}:{conversation}" if conversation else base

    @property
    def checkpoint_scoped(self) -> bool:
        """True inside a request whose items take the checkpoint (`begin_request` got a checkpoint scope for its
        conversation); False without a checkpoint, outside a request, or for a conversation the checkpoint refused."""
        return self._checkpoint is not None and "\x1f" in (self._reuse_scope or "")

    @property
    def _scoped_memo_off(self) -> bool:
        """The "already compressed" shortcut is off inside a checkpointed request and for any request with a
        workspace: its set of output hashes is shared by every conversation and workspace and lives in memory only."""
        return self.checkpoint_scoped or bool(getattr(self, "_request_workspace", ""))

    def end_request(self) -> None:
        """Back to per-span pressure and the instance reuse scope (see `begin_request`)."""
        self._request_tokens = None
        self._request_budgets = None
        self._request_level_cap = None
        self._request_no_content = False
        self._request_workspace = ""
        from context_compiler import privacy_mode
        privacy_mode.CURRENT_WORKSPACE.set(None)
        self._reuse_scope = self._idle_scope

    def _pressure_window(self) -> int:
        if self._request_tokens is not None and self.context_window > 0:
            from context_compiler.middleware import model_window
            return model_window(self.llm_model) or self.context_window
        return self.context_window

    @property
    def pressure(self) -> float:
        """Current context pressure as a fraction (0.0-1.0).

        Inside `begin_request()` it is the request's size over its model's window; otherwise the output tokens of
        the current span over the context window. Returns 0.0 if context_window is not set.
        """
        if self.context_window <= 0:
            return 0.0
        used = self._request_tokens if self._request_tokens is not None else self._cumulative_tokens
        return used / max(self._pressure_window(), 1)

    def _capped(self, level: str) -> str:
        """`level` lowered to this request's level cap (see `begin_request`); unchanged without one."""
        cap = getattr(self, "_request_level_cap", None)
        if cap is None or level not in _LEVEL_ORDER:
            return level
        return cap if _LEVEL_ORDER[cap] < _LEVEL_ORDER[level] else level

    @property
    def effective_level(self) -> str:
        """Current compression level based on context pressure.

        Adapts automatically when context_window is set:
          pressure < 0.4  → O0 (no compression, fastest)
          pressure < 0.7  → O1 (light compression)
          pressure >= 0.7 → O2 (full semantic compression)

        Returns the fixed level when context_window is not set.
        """
        if self.context_window <= 0:
            return self.level
        p = self.pressure
        if p < 0.4:
            return "O0"
        if p < 0.7:
            return "O1"
        return "O2"

    def add_guardrail(self, name: str, pattern: str, action: str = "block") -> None:
        """Add a regex guardrail rule. Auto-creates guardrail engine if needed."""
        if self._guardrails is None:
            from context_compiler.guardrails import GuardrailEngine
            self._guardrails = GuardrailEngine()
        self._guardrails.add_rule(name=name, pattern=pattern, action=action)

    def add_check(self, name: str, check: Callable, action: str = "block") -> None:
        """Add a callable guardrail check. Auto-creates guardrail engine if needed."""
        if self._guardrails is None:
            from context_compiler.guardrails import GuardrailEngine
            self._guardrails = GuardrailEngine()
        self._guardrails.add_check(name=name, check=check, action=action)

    @contextmanager
    def span(self, name: str = "", kind: str = "run", conversation_id: str = ""):
        """Group multiple interceptions under a single span.

        Spans nest: a span opened inside another records the outer span as its
        parent, which the dashboard uses to draw session → conversation → run → tool.

        Usage::
            with cc.span("resolve-ticket-123", kind="conversation", conversation_id="c-1"):
                result1 = my_tool("query")
                result2 = cc.intercept_value(data, source="rag")
                # both get the same span_id
        """
        span_id = str(uuid.uuid4())
        parent_span_id = _get_current_span()
        _set_current_span(span_id)
        prev_tokens = self._cumulative_tokens
        self._cumulative_tokens = 0  # reset for new span
        if self._dedup_store:
            self._dedup_store.reset()
        start_time = time.time()  # wall-clock start, for display
        start_perf = time.perf_counter()  # high-resolution clock for the duration
        # Emit span START so dashboard shows it as "ongoing"
        self._emit_span_start(span_id, name, start_time, parent_span_id, kind, conversation_id)
        try:
            yield span_id
        finally:
            elapsed = time.perf_counter() - start_perf
            if self._memory:
                self._memory.on_span_end()
            self._cumulative_tokens = prev_tokens  # restore parent span's count
            _set_current_span(None)
            # Emit span END with duration
            self._emit_span_summary(span_id, name, start_time, elapsed)

    def _emit_span_start(
        self,
        span_id: str,
        name: str,
        start_time: float,
        parent_span_id: str | None = None,
        kind: str = "run",
        conversation_id: str = "",
        tool_use_id: str = "",
        prompt_preview: str = "",
        prompt_kind: str = "",
        prompt_sender: str = "",
        command_head: str = "",
    ) -> None:
        """Emit a span start event so dashboard shows it as ongoing. The span records the run and turn of
        the proxied request on this thread (None outside one); a tool/agent span its tool_use_id (metadata),
        which links an agent span to its subagent run (cc_runs.tool_use_id); a legacy run span its turn's
        prompt preview (metadata "prompt", already redacted by the caller, <= 200 chars)."""
        import json as _json
        run_id, turn_seq = _get_current_run()
        meta = {
            "level": self.level,
            "model_tier": self.model_tier,
            "llm_model": self.llm_model or "default",
            "slm_model": self.slm_model or "",
            "context_window": self.context_window,
            "features": {k: v for k, v in self.features.items() if v},
            "safety": self.safety,
            "redact_pii": self.redact_pii,
        }
        if tool_use_id:
            meta["tool_use_id"] = str(tool_use_id)[:128]
        if prompt_preview:
            from context_compiler import privacy_mode
            meta["prompt"] = privacy_mode.protect_label(str(prompt_preview)[:200])
        if prompt_kind:  # who wrote the turn's prompt (runs.classify_prompt): a label and a sender name, no text
            meta["prompt_kind"] = str(prompt_kind)[:24]
            if prompt_sender:
                meta["prompt_sender"] = str(prompt_sender)[:64]
        span_data = {
            "span_id": span_id,
            "agent_id": self.agent_id,
            "environment": self.environment,
            "name": name,
            "start_time": start_time,
            "duration_ms": 0,
            "is_start": True,
            "parent_span_id": parent_span_id,
            "kind": kind,
            "conversation_id": conversation_id,
            "run_id": run_id,
            "turn_seq": turn_seq,
            "metadata": _json.dumps(meta),
            # a shell tool span's allow-listed command heads (no argument; Rust's cc_safety::command_head), else NULL
            "command_head": str(command_head)[:255] if command_head else None,
        }
        try:
            if hasattr(self._sink, 'emit_span'):
                self._sink.emit_span(span_data)
            elif hasattr(self._sink, '_sinks'):
                for s in self._sink._sinks:
                    if hasattr(s, 'emit_span'):
                        try:
                            s.emit_span(span_data)
                        except Exception:
                            pass
        except Exception:
            pass

    def _emit_span_summary(self, span_id: str, name: str, start_time: float, elapsed: float,
                           is_error: Optional[bool] = None) -> None:
        """Emit a span summary packet when a span ends. `is_error` (a tool span: its tool_result's
        is_error flag) is only sent when known, so other ends keep what the span recorded."""
        data = {
            "span_id": span_id,
            "agent_id": self.agent_id,
            "environment": self.environment,
            "name": name,
            "start_time": start_time,
            "duration_ms": elapsed * 1000,
        }
        if is_error is not None:
            data["is_error"] = bool(is_error)
        try:
            # Try to write to cc_spans via PostgresSink if available
            if hasattr(self._sink, 'emit_span'):
                self._sink.emit_span(dict(data))
            # For BroadcastSink, try each underlying sink
            elif hasattr(self._sink, '_sinks'):
                for s in self._sink._sinks:
                    if hasattr(s, 'emit_span'):
                        try:
                            s.emit_span(dict(data))
                        except Exception:
                            pass
        except Exception:
            logger.warning("Failed to emit span summary", exc_info=True)

    def _emit_row(self, method: str, row: dict) -> None:
        """Hand one content-free row to every sink that has `method` (the sink itself, or a fan-out's sinks).
        Never raises."""
        try:
            sinks = [self._sink] if hasattr(self._sink, method) else list(getattr(self._sink, "_sinks", None) or [])
            for s in sinks:
                if hasattr(s, method):
                    try:
                        getattr(s, method)(dict(row))
                    except Exception:
                        pass
        except Exception:
            pass

    def _guard_decision(self, text: str, source: str, pii_count: int, secrets_count: int,
                        on_secrets: Optional[str], name: str = "") -> dict:
        """The secret guard's decision for one piece: cc_safety::secret_guard's (the engine's triggers, this call's
        on_secrets, the block marker); only the engine call is made here. A _core without it (stale), or an engine or
        decision that raises, fails strict: a secret is blocked unless this call's on_secrets relaxes it."""
        try:
            from context_compiler._core import secret_guard_decide, secret_guard_fail_strict
        except Exception:
            secret_guard_decide = secret_guard_fail_strict = None
        try:
            if secret_guard_decide is None:
                raise RuntimeError("secret guard unavailable in _core")
            if hasattr(self._guardrails, "check_named"):  # the tool name picks a local read's action (Rust)
                check = self._guardrails.check_named(text, source, name or "", pii_count, secrets_count)
                triggers = getattr(check, "triggered", None) or []
                return secret_guard_decide([(str(t.rule_name), str(t.action)) for t in triggers], bool(check.passed),
                                           secrets_count, on_secrets)
            if hasattr(self._guardrails, "check_with_safety"):
                check = self._guardrails.check_with_safety(text, source, pii_count, secrets_count)
                # The Python engine exposes `triggers`; the Rust engine exposes `triggered`.
                triggers = getattr(check, "triggers", None) or getattr(check, "triggered", None) or []
                return secret_guard_decide([(str(t.rule_name), str(t.action)) for t in triggers], bool(check.passed),
                                           secrets_count, on_secrets)
            # An engine without check_with_safety (the Python fallback, with a stale _core) fails strict:
            # a secret is blocked, unless this call's on_secrets says otherwise.
            return secret_guard_decide(None, True, secrets_count, on_secrets)
        except BaseException as e:  # a pyo3 PanicException is a BaseException
            if isinstance(e, (KeyboardInterrupt, SystemExit)):
                raise
            # A guardrail engine (or the Rust decision) that errors must not wave a secret through:
            # fail strict for secrets unless this call's on_secrets relaxes it.
            logger.warning("guardrail check failed; secrets fail strict")
            return _fail_strict(secret_guard_fail_strict, secrets_count, on_secrets)

    def scan_value(
        self,
        value: str,
        source: str = "tool",
        name: str = "",
        steps: Optional[list] = None,
        redact_pii: Optional[bool] = None,
        on_secrets: Optional[str] = None,
    ) -> str:
        """The secret guard and the optional one-way PII redaction of one text, without compression: what a text
        slot that is scanned but never compressed gets (C3 R3 CT7: a list system prompt, list tool_result content,
        text documents, earlier tool_use inputs; OpenAI chat slots until they are compressed).

        Detection is cc_safety::secret_guard::detect (`_core.secret_guard_detect`) and the decision is the same one
        `intercept_value` makes (`_guard_decision`, cc_safety::secret_guard). Returns the text unchanged, with PII
        redacted (`redact_pii`, None = the instance setting), or the guard's block marker. Fails closed: a text that
        could not be scanned (a stale or failing _core, or one above the scan ceiling) counts as holding a secret.
        No telemetry packet or content pair; `steps` receives one scan-only `ContentRecord` (counts and pattern names
        only, never the text)."""
        if not isinstance(value, str) or value == "":
            return value
        redact = self.redact_pii if redact_pii is None else bool(redact_pii)
        det = None
        try:
            from context_compiler._core import secret_guard_detect
            det = secret_guard_detect(value, redact)
        except BaseException as e:  # a pyo3 PanicException is a BaseException; a stale _core lacks the function
            if isinstance(e, (KeyboardInterrupt, SystemExit)):
                raise
            logger.warning("secret scan failed (%s); the text fails strict", type(e).__name__)
        if det is not None and det.get("scanned", False):
            text, pii_count, pii_redacted = str(det["text"]), int(det["pii_count"]), bool(det["pii_redacted"])
            secrets_count, kinds = int(det["secrets_count"]), [str(k) for k in det["secret_types"]]
        else:  # unscanned: never forwarded as clean
            text, pii_count, pii_redacted, secrets_count, kinds = value, 0, False, 1, ["unscanned"]
        if self._guardrails is not None:
            d = self._guard_decision(text, source, pii_count, secrets_count, on_secrets, name)
        else:
            d = {"passed": True, "action": "", "rule": "", "blocked": False, "secret_action": "", "marker": None}
        out = d["marker"] if d["blocked"] else text
        if steps is not None:
            try:
                r = {"pii_count": pii_count, "pii_redacted": pii_redacted, "secrets_count": secrets_count,
                     "secret_types": kinds}
                steps.append(ContentRecord(
                    "", source, name, r, "", "", "skipped", "scan only", 0, 0, bool(d["blocked"]), str(d["rule"]),
                    str(d["secret_action"] or ""), 0, False, False, True,
                ))
            except Exception:
                logger.debug("trace record dropped", exc_info=True)
        return out

    def _fallback_scan(self, text: str, redact_pii: Optional[bool]) -> tuple:
        """The secret scan (and the optional PII redaction) of a piece `process` failed on: (text, pii_count,
        pii_redacted, secrets_count), as `scan_value` reads it; a text that cannot be scanned counts 1 secret."""
        redact = self.redact_pii if redact_pii is None else bool(redact_pii)
        try:
            from context_compiler._core import secret_guard_detect
            det = secret_guard_detect(text, redact)
            if det.get("scanned", False):
                return str(det["text"]), int(det["pii_count"]), bool(det["pii_redacted"]), int(det["secrets_count"])
        except BaseException as e:  # a pyo3 PanicException is a BaseException
            if isinstance(e, (KeyboardInterrupt, SystemExit)):
                raise
            logger.warning("secret scan failed (%s); the text fails strict", type(e).__name__)
        return text, 0, False, 1

    def _process_result(
        self,
        result: Any,
        source: str,
        name: str,
        level: Optional[str] = None,
        call_latency_ms: Optional[float] = None,
        task: Optional[str] = None,
        steps: Optional[list] = None,
        record: bool = True,
        redact_pii: Optional[bool] = None,
        on_secrets: Optional[str] = None,
    ) -> Any:
        """Core interception — delegates ALL compression to Rust `process()`.

        `call_latency_ms` is the measured run time of the wrapped call. When it is
        not given, the packet's latency falls back to the compression pipeline time.

        Python only handles: serialization, dedup, guardrails, telemetry emission.
        Rust handles: dict compress, shorthand, compiler, PII scan, token counting,
                      content type detection, quality scoring, cost calculation.
        """
        if result is None:
            return None
        if isinstance(result, str) and result == "":
            return ""

        # Convert to string
        if isinstance(result, (dict, list)):
            text = json.dumps(result, indent=2, default=str)
        elif not isinstance(result, str):
            text = str(result)
        else:
            text = result

        original_text = text

        # Skip if nested (decorator-within-decorator)
        depth = _get_nesting_depth()
        is_nested = depth > 1

        # Skip re-compression check. Not inside a checkpointed request: the set of compressed outputs is shared by
        # every conversation and workspace and lives in memory only, so it would let one workspace's history decide
        # what another is sent (CR6) and change a conversation's bytes after a restart. There every item goes to
        # `process`, whose per-conversation result cache and pins give a resent item the bytes it was first sent with.
        _already_compressed = (bool(self._memory) and not self._scoped_memo_off
                               and self._memory.is_already_compressed(text))

        # ── Rust does ALL compression + scanning in one call ──
        # Word-level substitution (dict compress, shorthand) paraphrases text —
        # safe for prose the model only needs to understand, never safe for
        # "tool" content: file contents, command output, code an agent is
        # expected to reproduce exactly. "function" silently becoming "fn"
        # inside real source is a correctness bug, not a compression win.
        # Instructions and conversation are never reworded either: system
        # prompts, skills, user messages and the model's own replies. The
        # model follows these word for word, and once its context is full of
        # "bc"/"w/o"/"ref" it starts writing that way itself.
        r = None
        fallback_scan = None  # (text, pii_count, pii_redacted, secrets_count) when `process` failed
        skip_reason = "nested call" if is_nested else ("already compressed" if _already_compressed else "")
        if not is_nested and not _already_compressed:
            try:
                from context_compiler._core import process as _rust_process
                r = _rust_process(text, source, name, **self._process_kwargs(source, name, redact_pii, task, text))
                text = r["output"]
                outcome = r.get("checkpoint")
                if outcome:
                    self.checkpoint_outcomes[outcome] = self.checkpoint_outcomes.get(outcome, 0) + 1
            except BaseException as e:
                r = None  # fallback below — includes Rust panics, which aren't Exception subclasses
                skip_reason = f"native error: {type(e).__name__}"
                if isinstance(e, (KeyboardInterrupt, SystemExit)):
                    raise
                if self._guardrails is not None:  # uncompressed, but never unscanned (fail closed, C3 R3 CT8)
                    fallback_scan = self._fallback_scan(text, redact_pii)
                    text = fallback_scan[0]

        # Delta compression for conversation history
        if self._delta and source == "history":
            try:
                from context_compiler._core import delta_compress
                # Get last known content for this source
                last_text = getattr(self._delta, '_last_history', '')
                dr = delta_compress(text, last_text)
                if dr["savings_pct"] > 10:  # Only apply if >10% savings
                    text = dr["delta"]
                self._delta._last_history = original_text
            except Exception:
                pass

        # Dedup check (Python — cross-call state)
        _deduped = False
        # Never for instructions or conversation: a repeated "yes" from the user
        # must reach the model as "yes", not as a duplicate stub.
        if self._dedup_store and source != "system" and name not in _PROTECTED_NAMES:
            ref = self._dedup_store.check(text)
            if ref:
                text = ref
                _deduped = True
            dedup_action, dedup_decision = (("applied", "duplicate of earlier content → stub") if _deduped
                                            else ("passed", "first occurrence"))
        elif not self._dedup_store:
            dedup_action, dedup_decision = "skipped", "dedup off"
        else:
            dedup_action, dedup_decision = "skipped", f"protected: {name if name in _PROTECTED_NAMES else source}"

        # ── Build telemetry from Rust result or passthrough ──
        if r:
            input_tokens = r["input_tokens"]
            # If deduped, output tokens = the short reference, not the full compressed text
            output_tokens = _estimate_tokens(text) if _deduped else r["output_tokens"]
            compression_ratio = output_tokens / max(input_tokens, 1) if _deduped else r["compression_ratio"]
            quality_score = r["quality_score"]
            pii_count = r["pii_count"]
            pii_redacted_now = bool(r.get("pii_redacted", False))
            secrets_count = r["secrets_count"]
            safety_score = r["safety_score"]
            latency_ms = call_latency_ms if call_latency_ms is not None else r["total_ms"]
            compiled_text = text if _deduped else r["output"]
        else:
            input_tokens = _estimate_tokens(original_text)
            output_tokens = _estimate_tokens(text)
            compression_ratio = output_tokens / max(input_tokens, 1)
            quality_score = 1.0
            pii_count = fallback_scan[1] if fallback_scan else 0
            pii_redacted_now = fallback_scan[2] if fallback_scan else False
            secrets_count = fallback_scan[3] if fallback_scan else 0
            safety_score = 1.0
            latency_ms = call_latency_ms or 0.0
            compiled_text = text

        # Track cumulative tokens
        self._cumulative_tokens += output_tokens

        # ── Guardrails (Python — needs access to guardrail engine state) ──
        guardrail_passed = True
        guardrail_action = ""
        guardrail_rule = ""
        blocked = False
        secret_action = ""  # what the secrets guardrail did with this piece (execution trace)
        if self._guardrails is not None:
            d = self._guard_decision(compiled_text, source, pii_count, secrets_count, on_secrets, name)
            guardrail_passed, guardrail_action, guardrail_rule = d["passed"], d["action"], d["rule"]
            blocked, secret_action = d["blocked"], d["secret_action"]
            if blocked:
                compiled_text = d["marker"]

        # ── Build output ──
        meta = InterceptionMeta(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            compression_ratio=compression_ratio,
            pii_detected=pii_count,
            pii_redacted=pii_redacted_now,
            guardrail_passed=guardrail_passed,
            latency_ms=latency_ms,
            source=source,
            name=name,
        )
        output = _make_intercepted_str(compiled_text, meta)

        # ── Emit telemetry packet ──
        packet = TelemetryPacket(
            agent_id=self.agent_id,
            environment=self.environment,
            source_type=source,
            source_name=name,
            span_id=_get_current_span() or "",
            request_id=_get_current_request() or "",
            run_id=_get_current_run()[0] or "",
            turn_seq=_get_current_run()[1],
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            compression_ratio=compression_ratio,
            quality_score=quality_score,
            latency_ms=latency_ms,
            pii_count=pii_count,
            pii_redacted=pii_redacted_now,
            secrets_count=secrets_count,
            blocked=blocked,
            safety_score=safety_score,
            guardrail_triggered=not guardrail_passed,
            guardrail_action=guardrail_action,
            guardrail_rule=guardrail_rule,
            completeness=r.get("completeness", 1.0) if r else 1.0,
            redundancy_removed=r.get("redundancy_removed", 0.0) if r else 0.0,
            structure_preserved=r.get("structure_preserved", 1.0) if r else 1.0,
            token_estimation_method="rust_compiler" if r else "char_div_4",
            session_id=self.session_id,
            user_id=self.user_id,
        )

        # ── Guardrail firing: one content-free row (rule, action, source, ids) for the Security run scope ──
        # a blocked piece, or an injection rule that only warned (a local read): both are findings
        if record and (not guardrail_passed or (guardrail_action == "warn" and guardrail_rule)):
            self._emit_row("emit_guardrail", {
                "packet_id": packet.packet_id, "agent_id": self.agent_id, "timestamp": time.time(),
                "rule_name": guardrail_rule or "guardrail", "action_taken": guardrail_action or ("block" if blocked else "warn"),
                "source_type": source, "source_name": name, "detail": None,
                "run_id": packet.run_id or None, "turn_seq": packet.turn_seq})

        # ── Breakpoints: dev mode pauses for a human, prod mode auto-acts ──
        if self._breakpoint_manager is not None:
            try:
                from context_compiler.breakpoints import BreakpointResolution
                hit = self._breakpoint_manager.check(packet, meta)
                if hit is not None:
                    bp_row = {"breakpoint_id": hit.breakpoint_id, "span_id": packet.span_id or None,
                              "packet_id": packet.packet_id, "agent_id": self.agent_id,
                              "condition": hit.condition.name, "trigger": hit.condition.trigger,
                              "mode": hit.condition.mode, "run_id": packet.run_id or None}
                    if hit.condition.mode == "prod":
                        taken = self._breakpoint_manager.auto_act(hit)
                        self._emit_row("emit_breakpoint_event", {**bp_row, "action_taken": taken or hit.condition.action})
                    else:
                        t0 = time.time()
                        resolution = self._breakpoint_manager.pause(hit)
                        self._emit_row("emit_breakpoint_event", {
                            **bp_row, "action_taken": "pause", "resolution": resolution.value,
                            "pause_duration_ms": int((time.time() - t0) * 1000)})
                        if resolution == BreakpointResolution.SKIP:
                            output = _make_intercepted_str(original_text, meta)
                        elif resolution == BreakpointResolution.EDIT:
                            edited = self._breakpoint_manager.get_edited_text(hit.breakpoint_id)
                            if edited is not None:
                                output = _make_intercepted_str(edited, meta)
            except Exception:
                logger.warning("Breakpoint handling failed", exc_info=True)

        # ── Store content pair (through the storage gate: never the raw original) ──
        # record=False (history resent unchanged): no content pair, packet or A/B packet.
        stored = False
        if record and self._content_store is not None and not getattr(self, "_request_no_content", False):
            from context_compiler.content_protect import protect_pair
            store = self._content_vault_store
            ws = getattr(self, "_request_workspace", "")
            if ws and store is not None and hasattr(store, "for_workspace"):
                store = store.for_workspace(ws)  # C3 R3 SO24: shared mode mints into `<workspace_id>/cc_content`
            from context_compiler import privacy_mode
            safe = protect_pair(original_text, compiled_text, vault_key=self._content_vault_key,
                                vault_store=store, mode=privacy_mode.current_mode(ws or privacy_mode.WS_DEFAULT))
            if safe is not None:  # None: the gate failed, so nothing is stored
                from context_compiler.metrics.content_store import ContentPair
                self._content_store.store(ContentPair(
                    packet_id=packet.packet_id, source_type=source, source_name=name,
                    original=safe.original, compressed=safe.compressed,
                    original_tokens=input_tokens, compressed_tokens=output_tokens,
                ))
                self._emit_content_to_sinks(
                    packet.packet_id, source, name, safe.original, safe.compressed, input_tokens, output_tokens,
                    protection=safe.protection, restorable=safe.restorable,
                )
                stored = True

        # ── Emit telemetry ──
        if record:
            self._emit_packet_obj(packet)

        # ── A/B comparison: B is the uncompressed passthrough baseline ──
        if record and self.ab_mode:
            self._record_ab(source, name, input_tokens, output_tokens)

        # Track cost
        if self._cost_tracker:
            try:
                self._cost_tracker.record(
                    input_tokens=input_tokens, output_tokens=output_tokens,
                    saved_tokens=input_tokens - output_tokens,
                    span_id=_get_current_span() or "", source_type=source,
                )
            except Exception:
                pass

        # Track budget
        if self._budget_tracker:
            try:
                self._budget_tracker.record(source, name, output_tokens)
            except Exception:
                pass

        # Export to OpenTelemetry
        if self._otel:
            try:
                self._otel.export_packet({
                    "packet_id": packet.packet_id,
                    "source_type": source, "source_name": name,
                    "input_tokens": input_tokens, "output_tokens": output_tokens,
                    "compression_ratio": compression_ratio,
                    "quality_score": quality_score, "latency_ms": latency_ms,
                    "pii_count": pii_count, "blocked": blocked,
                })
            except Exception:
                pass

        # ── Python-side features (state-dependent, can't move to Rust) ──
        if self._compliance is not None:
            try: self._compliance.record(packet.packet_id, original_text, compiled_text, source, name, pii_count)
            except Exception: pass

        if self._context_exporter is not None:
            try: self._context_exporter.record(packet.packet_id, source, name, compiled_text, input_tokens, output_tokens, pii_count)
            except Exception: pass

        if self._anomaly_detector is not None:
            try:
                for metric, val in [("input_tokens", input_tokens), ("compression_ratio", compression_ratio), ("pii_count", pii_count)]:
                    alert = self._anomaly_detector.record(f"{source}/{name}", metric, val)
                    if alert: logger.warning("Anomaly: %s", alert.message)
            except Exception: pass

        # Resent content (record=False: the caller says it was sent before, as the proxy does for history; or
        # text already marked compressed) was added to memory the first time: adding it again on every request
        # only re-ran the STM/LTM eviction scans. Never decided from a cache hit: a new piece that was prefetched
        # is a hit too. Its output is still marked compressed (one hash), so a later identical piece is
        # recognised as before.
        _resent = _already_compressed or not record
        if self._memory:
            try:
                # Text that still carries a secret or unredacted PII (e.g. a per-call override
                # let it through) is never marked compressed: a later call under a stricter
                # policy must scan it again instead of skipping it as "already compressed".
                still_sensitive = (secrets_count > 0 and not blocked) or (pii_count > 0 and not pii_redacted_now)
                mark = not _already_compressed and not still_sensitive
                if not _resent:
                    self._memory.add(
                        key=packet.packet_id, content=compiled_text, source_type=source, source_name=name,
                        tokens=output_tokens, is_compressed=mark,
                        compression_method=r.get("compression_method", "") if r else "",
                        relevance=1.2 if source == "tool" else 1.1 if source == "rag" else 0.8,
                        span_id=_get_current_span() or "",
                    )
                elif mark:
                    self._memory.mark_compressed(compiled_text)
            except Exception: pass

        if self._lineage is not None:
            try:
                self._lineage.ingest(packet.packet_id, source, name, self.agent_id, _get_current_span() or "", input_tokens, output_tokens)
                if input_tokens > output_tokens:
                    self._lineage.record_transformation(packet.packet_id, "compressed", tokens_after=output_tokens, level=self._capped(self.effective_level))
                if pii_count > 0:
                    self._lineage.record_transformation(packet.packet_id, "pii_detected", pii_count=pii_count)
                if blocked:
                    self._lineage.record_transformation(packet.packet_id, "blocked", rule=guardrail_rule)
            except Exception: pass

        if self._time_travel is not None:
            try: self._time_travel.record(packet.packet_id, source, name, original_text, compiled_text, input_tokens, output_tokens)
            except Exception: pass

        # ── Execution trace: one record per piece for the caller's TraceRecorder ──
        # Last, so "output" can be dropped from r: the trace keeps numbers, never content.
        if steps is not None:
            try:
                if r is not None:
                    r.pop("output", None)
                steps.append(ContentRecord(
                    packet.packet_id, source, name, r, skip_reason,
                    _protect_reason(source, name, bool(self._rust_dict or self._compression_dict)),
                    dedup_action, dedup_decision,
                    ((r["output_tokens"] if r else input_tokens) if _deduped else 0),
                    output_tokens, blocked, guardrail_rule, secret_action, int(input_tokens or 0),
                    bool(record), stored,
                ))
            except Exception:
                logger.debug("trace record dropped", exc_info=True)

        return output

    def _record_ab(self, source: str, name: str, a_tokens: int, original_tokens: int) -> None:
        """Emit the passthrough (B) packet and record the A-vs-B comparison.

        A is the compressed output; B is the uncompressed original, so B's
        tokens equal the original input tokens.
        """
        b_packet = TelemetryPacket(
            agent_id=f"{self.agent_id}/B",
            environment=self.environment,
            source_type=source,
            source_name=name,
            span_id=_get_current_span() or "",
            input_tokens=original_tokens,
            output_tokens=original_tokens,
            compression_ratio=1.0,
            token_estimation_method="char_div_4",
            session_id=self.session_id,
            user_id=self.user_id,
        )
        self._emit_packet_obj(b_packet)
        savings = round((1 - a_tokens / max(original_tokens, 1)) * 100, 1) if original_tokens else 0.0
        self._ab_results.append({
            "source": f"{source}/{name}",
            "a_tokens": a_tokens,
            "b_tokens": original_tokens,
            "savings_pct": savings,
        })

    def _emit_packet(self, meta: InterceptionMeta, passthrough: bool = False) -> None:
        """Emit a telemetry packet from InterceptionMeta."""
        packet = TelemetryPacket(
            agent_id=self.agent_id,
            environment=self.environment,
            source_type=meta.source,
            source_name=meta.name,
            span_id=_get_current_span() or "",
            input_tokens=meta.input_tokens,
            output_tokens=meta.output_tokens,
            compression_ratio=meta.compression_ratio,
            quality_score=1.0,
            latency_ms=meta.latency_ms,
            pii_count=meta.pii_detected,
            pii_redacted=meta.pii_redacted,
            session_id=self.session_id,
            user_id=self.user_id,
        )
        self._emit_packet_obj(packet)

    def _emit_packet_obj(self, packet: TelemetryPacket) -> None:
        """Emit a packet to the sink, swallowing errors."""
        try:
            self._sink.emit(packet)
        except Exception:
            logger.warning("Failed to emit telemetry packet", exc_info=True)

    def _capture_tool_command(self, span_id: str, tool_name: str, tool_input: Any, workspace: str = "") -> bool:
        """Opt-in full shell-command capture (tool_command_capture.capture: off by default, needs content storage and
        the workspace setting; secret guard first, then the run's privacy mode). Never raises."""
        from context_compiler import tool_command_capture
        return tool_command_capture.capture(self, span_id, tool_name, tool_input, workspace)

    def _capture_plan_text(self, span_id: str, tool_name: str, tool_input: Any, workspace: str = "") -> bool:
        """Opt-in capture of plan and todo item text (plan_text_capture.capture: off by default, needs content storage
        and the workspace setting; secret guard first, then the run's privacy mode). Never raises."""
        from context_compiler import plan_text_capture
        return plan_text_capture.capture(self, span_id, tool_name, tool_input, workspace)

    def _emit_content_to_sinks(
        self, packet_id: str, source_type: str, source_name: str,
        original: str, compressed: str, original_tokens: int, compressed_tokens: int,
        protection: str = "redacted", restorable: bool = False,
    ) -> None:
        """Emit an already-protected content pair (content_protect.protect_pair) to any sink that supports
        emit_content."""
        kw = dict(packet_id=packet_id, source_type=source_type, source_name=source_name,
                  original=original, compressed=compressed,
                  original_tokens=original_tokens, compressed_tokens=compressed_tokens,
                  protection=protection, restorable=restorable)
        try:
            if hasattr(self._sink, 'emit_content'):
                self._sink.emit_content(**kw)
            elif hasattr(self._sink, '_sinks'):
                for s in self._sink._sinks:
                    if hasattr(s, 'emit_content'):
                        try:
                            s.emit_content(**kw)
                        except Exception:
                            pass
        except Exception:
            logger.warning("Failed to emit content pair", exc_info=True)


def _make_intercepted_str(text: str, meta: InterceptionMeta) -> str:
    """Create a string with attached _cc_meta."""
    s = _InterceptedStr(text)
    s._cc_meta = meta
    return s
