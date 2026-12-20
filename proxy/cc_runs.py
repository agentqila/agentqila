"""Run and tool tracking for the Claude Code proxy.

The proxy sees each Messages API request on its own. This module rebuilds the
hierarchy from the messages themselves:

    conversation  (one per Claude Code conversation, keyed by its first message)
      └─ run      (one per user prompt; tool results continue the same run)
           └─ tool (one per tool_use, closed when its tool_result arrives)

Tool duration is the time from when the proxy first sees a tool_use to when
the matching tool_result arrives. That includes the model's time to continue,
so treat it as an upper bound on tool execution time.
"""
from __future__ import annotations

import json
import logging
import secrets
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

from context_compiler import _core
from context_compiler.interceptor import _set_current_span
from context_compiler.runs import chat_length, conversation_key, is_user_text, last_chat_message, message_texts, prompt_key, title_of, classify_prompt

_log = logging.getLogger(__name__)
_MAX_TRACKED = 10_000
_PREVIEW_LEN = 200  # turn prompt preview kept on a legacy run span (metadata "prompt")

# Claude Code starts sub-agents through these tool names. They are agent calls,
# not plain tools, so they are tracked under the "agent" source type.
_SUBAGENT_TOOLS = {"Task", "Agent"}


def _has_span_core(core: Any) -> bool:
    """True when the native core has the span rules (cc_runs::spans, plan Task 12); an older .pyd has not and
    the Python code below is used instead (same behaviour, parity-tested)."""
    return hasattr(core, "SpanBook") and hasattr(core, "runs_classify_span")


_RUST_SPANS = _has_span_core(_core)


def _classify(block: dict) -> tuple:
    """(display name, source type) for a tool_use block.

    A sub-agent is named by its subagent_type when given, so the aggregates can
    tell apart different agents. The rule lives in Rust (cc_runs::spans::classify_parts); shapes it does not
    take (non-string fields) keep the Python rule.
    """
    name = block.get("name", "tool")
    if _RUST_SPANS and isinstance(name, str):
        inp = block.get("input") or {}
        if isinstance(inp, dict):
            sub, desc = inp.get("subagent_type"), inp.get("description")
            if (sub is None or isinstance(sub, str)) and (desc is None or isinstance(desc, str)):
                return tuple(_core.runs_classify_span(name, sub, desc))
    return _classify_py(block)


def _classify_py(block: dict) -> tuple:
    """The Python rule (fallback for an old .pyd and for non-string fields)."""
    name = block.get("name", "tool")
    if name in _SUBAGENT_TOOLS:
        inp = block.get("input") or {}
        label = inp.get("subagent_type") or inp.get("description") or name
        return str(label), "agent"
    return name, "tool"


def _command_head(block: dict, source: str) -> str:
    """The allow-listed command heads of a shell tool_use, joined with " ; " ("" when none: not a shell tool, a shell
    wrapper, unreadable input). Rust decides (cc_safety::command_head); the heads never hold an argument, so they are
    not content and are kept whatever the content setting. Never raises: a failure is no head."""
    if source != "tool":
        return ""
    try:
        heads = _core.tool_command_heads(str(block.get("name", "")), json.dumps(block.get("input") or {}))
    except Exception:
        return ""
    return " ; ".join(heads)


class RunTracker:
    """Opens and closes conversation, run and tool spans for proxied requests.

    Conversations are keyed by (workspace, conversation key) (C3 R3 SO24): two workspaces whose conversations start
    with the same first message never share a conversation or run span. Workspace "" (local mode) is today's key.
    `stored_conversation(conv, workspace)` names the conversation id the spans carry (shared mode: a keyed digest of
    (workspace, conversation), never the unkeyed first-message key); without it, the conversation key itself."""

    def __init__(self, cc: Any, stored_conversation: Optional[Any] = None):
        self._cc = cc
        self._stored_conversation = stored_conversation
        self._local = threading.local()             # the handler thread's workspace of its last begin()
        self._conversations: Dict[tuple, str] = {}   # (workspace, conv key) -> conversation span id
        self._conv_ids: Dict[tuple, str] = {}        # (workspace, conv key) -> the conversation id spans carry
        self._runs: Dict[tuple, Dict[str, Any]] = {}  # (workspace, conv key) -> current run info
        self._tools: Dict[str, Dict[str, Any]] = {}  # tool_use_id -> tool info
        self._tool_names: Dict[str, str] = {}        # tool_use_id -> tool name
        self._conv_start: Dict[tuple, float] = {}    # (workspace, conv key) -> conversation start
        self._done: set = set()                      # tool_use_ids already closed
        self._issued: Dict[str, int] = {}            # tool_use_id -> perf_counter_ns when the model issued it
        # Own lock: streams mark issue times without the proxy-wide lock (never stall a stream on it).
        self._issued_lock = threading.Lock()
        self._tool_sources: Dict[str, str] = {}      # tool_use_id -> "tool" or "agent"
        # The tool-span book in Rust (cc_runs::spans::SpanBook) when the core has it; the dicts above otherwise.
        self._book = _core.SpanBook() if _RUST_SPANS else None
        # Book key -> the original non-string tool name (malformed history), emitted and returned as the old code
        # did; the book itself holds "tool" for it. Unbounded like the name map (TODO in cc_runs::spans).
        self._raw_names: Dict[str, Any] = {}

    @staticmethod
    def _bk(tool_use_id: Any) -> str:
        """Book key of a tool_use id: the id itself, or a tagged repr for a non-string id (never equal to a str)."""
        return tool_use_id if isinstance(tool_use_id, str) else "\x00%s:%r" % (type(tool_use_id).__name__, tool_use_id)

    # ── helpers ─────────────────────────────────────────────

    @staticmethod
    def _conv_key(messages: List[dict]) -> str:
        return conversation_key(messages)

    def _start(self, span_id: str, name: str, start: float, parent: Optional[str], kind: str, conv: str,
               **extra: str) -> None:
        extra = {k: v for k, v in extra.items() if v}  # tool_use_id / prompt_preview, only when known
        self._cc._emit_span_start(span_id, name, start, parent, kind, conv, **extra)

    @staticmethod
    def _turn_prompt(messages: List[dict]) -> tuple:
        """(prompt key, last chat message) of the human prompt this request ends with, or (None, None)
        (tool_result, assistant, ...).
        Same rule as runs.RunIdentity: trailing non-chat messages (Claude Code 2.1.x ends with a role
        "system" message) are skipped, and list content counts when it has text and no tool_result."""
        last = last_chat_message(messages)
        if not is_user_text(last):
            return None, None
        return prompt_key("\n".join(message_texts(last))), last

    def _end(self, span_id: str, name: str, start: float) -> None:
        self._cc._emit_span_summary(span_id, name, start, time.time() - start)

    @staticmethod
    def _trim(d: dict) -> None:
        if len(d) > _MAX_TRACKED:
            d.clear()

    # ── per request ─────────────────────────────────────────

    def _key(self, conv: str, workspace: Optional[str]) -> tuple:
        if workspace is None:  # end_request without a workspace: the one this thread's begin() named
            workspace = getattr(self._local, "workspace", "")
        return (str(workspace or ""), conv)

    def _conv_id(self, conv: str, workspace: str) -> str:
        if self._stored_conversation is None:
            return conv
        try:
            return str(self._stored_conversation(conv, workspace) or "")
        except Exception:
            return ""  # never the unkeyed key when the keyed one cannot be made

    def begin(self, messages: List[dict], workspace: str = "") -> tuple:
        """Register one request of `workspace` ("" = local mode). Returns (run span id, conversation key): the
        key is the unkeyed one the rest of the request path uses in memory; the spans carry the stored id."""
        conv = self._conv_key(messages)
        now = time.time()
        workspace = str(workspace or "")
        self._local.workspace = workspace
        key = (workspace, conv)

        if key not in self._conversations:
            conv_span = str(uuid.uuid4())
            self._conversations[key] = conv_span
            self._conv_ids[key] = self._conv_id(conv, workspace)
            self._conv_start[key] = now
            self._trim(self._conversations)
            self._trim(self._conv_ids)
            self._start(conv_span, "conversation", now, None, "conversation", self._conv_ids[key])
        stored = self._conv_ids.get(key)
        if stored is None:
            stored = self._conv_ids[key] = self._conv_id(conv, workspace)

        # A new run span per human turn: the request ends with user text that differs from the prompt
        # that started the current run span, or repeats it with another message count (a retry, the
        # same request sent again, keeps it; RunIdentity's rule). Unlike RunIdentity, requests without
        # `tools` count too (the tracker only sees messages).
        turn_prompt, last = self._turn_prompt(messages)
        n_chat = chat_length(messages)
        cur = self._runs.get(key)
        if cur is None or (turn_prompt is not None
                           and (turn_prompt != cur.get("prompt") or n_chat != cur.get("len", 0))):
            run_id = str(uuid.uuid4())
            self._runs[key] = {"span_id": run_id, "start": now, "prompt": turn_prompt, "len": n_chat}
            self._trim(self._runs)
            # The turn's prompt preview (redacted before truncation by title_of) titles the turn in the
            # run timeline when prompt scoring is off. Only on new turns, so the text work is rare.
            preview = title_of(last)[:_PREVIEW_LEN] if last is not None else ""
            kind, sender = classify_prompt(last) if last is not None else ("", "")
            self._start(run_id, "run", now, self._conversations[key], "run", stored, prompt_preview=preview,
                        prompt_kind=kind, prompt_sender=sender)

        run = self._runs[key]

        # Open a tool span for every tool_use not seen before.
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if msg.get("role") != "assistant" or not isinstance(content, list):
                continue
            for block in content:
                if not (isinstance(block, dict) and block.get("type") == "tool_use"):
                    continue
                tid = block.get("id", "")
                if self._book is not None:
                    if not tid or self._book.known(self._bk(tid)):
                        continue
                    try:
                        name, source = _classify(block)
                    except TypeError:  # unhashable name (the old code raised here): a plain tool, never a crash
                        name, source = block.get("name", "tool"), "tool"
                    key = self._bk(tid)
                    if not isinstance(name, str):
                        self._raw_names[key] = name
                    span_id = str(uuid.uuid4())
                    start = self._book.open(key, span_id, name if isinstance(name, str) else "tool", source,
                                            run["span_id"], now, time.perf_counter_ns())
                    self._start(span_id, name, start, run["span_id"], source, stored, tool_use_id=str(tid)[:128],
                                command_head=_command_head(block, source))
                    self._capture_command(span_id, name, source, block, workspace)
                    continue
                if not tid or tid in self._tools or tid in self._done:
                    continue
                name, source = _classify(block)
                span_id = str(uuid.uuid4())
                # The span starts when the model issued the tool_use (mark_issued), not when the request
                # carrying its result arrives; finish_result then ends it at the result.
                with self._issued_lock:
                    issued = self._issued.get(tid)
                start = now - (time.perf_counter_ns() - issued) / 1e9 if issued is not None else now
                self._tools[tid] = {"span_id": span_id, "start": start, "name": name, "source": source, "run": run["span_id"]}
                self._trim(self._tools)
                self._tool_names[tid] = name
                self._tool_sources[tid] = source
                self._start(span_id, name, start, run["span_id"], source, stored, tool_use_id=str(tid)[:128],
                            command_head=_command_head(block, source))
                self._capture_command(span_id, name, source, block, workspace)

        return run["span_id"], conv

    def _capture_command(self, span_id: str, name: Any, source: str, block: dict, workspace: str) -> None:
        """Opt-in full command capture for a new shell tool span (off by default; the interceptor decides). Both the
        span-book path and the Python path call it. Never raises: a fixed code and the exception class only."""
        if source != "tool":
            return
        cap = getattr(self._cc, "_capture_tool_command", None)
        if callable(cap):
            try:
                cap(span_id, name, block.get("input"), workspace)
            except Exception as e:
                _log.warning("command_capture_failed (%s)", type(e).__name__)

    def tool_name(self, tool_use_id: str) -> str:
        if self._book is not None:
            key = self._bk(tool_use_id)
            if key in self._raw_names:
                return self._raw_names[key]
            return self._book.tool_name(key)
        return self._tool_names.get(tool_use_id, "tool")

    def tool_source(self, tool_use_id: str) -> str:
        """Telemetry source type for a tool_use: "tool" or "agent" (sub-agent)."""
        if self._book is not None:
            return self._book.tool_source(self._bk(tool_use_id))
        return self._tool_sources.get(tool_use_id, "tool")

    def result_span(self, tool_use_id: str) -> Optional[str]:
        """Span id a tool_result belongs to, for telemetry attribution."""
        if self._book is not None:
            return self._book.result_span(self._bk(tool_use_id))
        info = self._tools.get(tool_use_id)
        return info["span_id"] if info else None

    def mark_issued(self, content: Any) -> None:
        """Record when the model issued each tool_use in a (JSON) response.

        Called as soon as the response arrives. The time until the matching
        tool_result is the tool's run time.
        """
        if not isinstance(content, list):
            return
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("id"):
                self.mark_issued_id(block["id"])

    def mark_issued_id(self, tool_use_id: Any) -> None:
        """Record now as the issue time of one tool_use (streams: at its content_block_stop). The first
        mark wins. Thread-safe; never raises."""
        if not isinstance(tool_use_id, str) or not tool_use_id:
            return
        now = time.perf_counter_ns()
        if self._book is not None:
            self._book.mark_issued(tool_use_id, now)
            return
        with self._issued_lock:
            self._issued.setdefault(tool_use_id, now)
            self._trim(self._issued)

    def tool_duration_ms(self, tool_use_id: str) -> Optional[float]:
        """Measured run time of a tool, from issue to result. None if not known."""
        if self._book is not None:
            return self._book.tool_duration_ms(self._bk(tool_use_id), time.perf_counter_ns())
        with self._issued_lock:
            issued = self._issued.get(tool_use_id)
        if issued is None:
            return None
        return (time.perf_counter_ns() - issued) / 1_000_000

    def finish_result(self, tool_use_id: str, is_error: Optional[bool] = None) -> None:
        """Close the tool span when its result arrives. `is_error`: the tool_result's is_error flag (None
        when unknown), recorded on the span (cc_spans.task_completed / error_patterns)."""
        if self._book is not None:
            key = self._bk(tool_use_id)
            closed = self._book.finish_result(key, time.time(), time.perf_counter_ns())
            if closed:
                span_id, name, start, elapsed = closed
                name = self._raw_names.get(key, name)
                if is_error is None:
                    self._cc._emit_span_summary(span_id, name, start, elapsed)
                else:
                    self._cc._emit_span_summary(span_id, name, start, elapsed, is_error=bool(is_error))
            return
        duration_ms = self.tool_duration_ms(tool_use_id)
        with self._issued_lock:
            self._issued.pop(tool_use_id, None)
        info = self._tools.pop(tool_use_id, None)
        if info:
            self._done.add(tool_use_id)
            self._trim(self._done)
            elapsed = duration_ms / 1000 if duration_ms is not None else time.time() - info["start"]
            if is_error is None:
                self._cc._emit_span_summary(info["span_id"], info["name"], info["start"], elapsed)
            else:
                self._cc._emit_span_summary(info["span_id"], info["name"], info["start"], elapsed,
                                            is_error=bool(is_error))

    def end_request(self, conv: str, workspace: Optional[str] = None) -> None:
        """Refresh the run and conversation end times after a request (of `workspace`; None: the workspace this
        handler thread's last begin() named)."""
        key = self._key(conv, workspace)
        if key not in self._runs or key not in self._conversations:
            return
        run = self._runs[key]
        self._end(run["span_id"], "run", run["start"])
        self._end(self._conversations[key], "conversation", self._conv_start[key])


class SeenHistory:
    """Which pieces of each conversation were already sent in an earlier request.

    Claude Code resends the whole conversation on every call. Each piece is still
    processed in full (the bytes sent upstream must not change), but a piece that is
    byte-identical, at the same position, to one sent in an earlier request of the
    same conversation is not recorded again (no new cc_telemetry / cc_content row).

    A piece is keyed by (position, text): the same short text at a new position,
    e.g. a second "ok" tool result, is new. History that was rewritten (compacted,
    edited) no longer matches and is recorded again, which only costs rows.

    The proxy's conversation key is a hash of the first message only, so several
    real conversations can share it (a retried prompt, a side call that sends just
    the first message). Each key therefore holds up to `max_instances` instances,
    each remembering the ordered piece keys of its last request. A request continues
    an instance when it has at least as many pieces and matches that last request at
    its first and its last piece; it continues the longest such instance. Otherwise
    it starts a new instance and every piece is recorded.

    Remaining limit: two parallel conversations that share the first message and
    happen to match each other at those two anchor pieces are merged, so a piece one
    of them sends could be taken as already recorded by the other. More than
    `max_instances` live branches of one key evict the least recently used, which
    only re-records.

    Bounded: the `max_conversations` most recently used keys, at most `max_pieces`
    seen keys per instance (an instance over the cap starts over).

    The rules live in Rust (`cc_checkpoint::seen::SeenBook`, C3 R3 Task 8); this class
    only passes the pieces. Conversations are keyed by workspace and conversation, and
    piece keys are keyed digests. With an enabled `checkpoint` (the proxy's compile
    checkpoint), what was seen is saved with the checkpoint and restored after a
    restart, so resent pieces are still not recorded again; without one (or when the
    saved state is missing or unreadable) it lives in memory only, as before.
    """

    def __init__(self, max_conversations: int = 64, max_pieces: int = 50_000, enabled: bool = True,
                 max_instances: int = 8, checkpoint: Any = None):
        self.enabled = enabled
        self._checkpoint = checkpoint if checkpoint is not None and getattr(checkpoint, "enabled", False) else None
        self._book = _core.SeenBook(secrets.token_hex(32), max(1, max_conversations), max(1, max_pieces),
                                    max(1, max_instances))
        if self._checkpoint is not None:
            self._book.attach()

    def _scope(self, conv: str, workspace: str) -> str:
        """The conversation's checkpoint scope ("" when none: no checkpoint, no conversation, shared mode without a
        workspace (CR6), or any fault). Reads only: the request's `begin_request` notes the conversation (and, in
        shared mode, loads what the store holds for it, so call this after it)."""
        cp = self._checkpoint
        if cp is None or not conv:
            return ""
        try:
            if getattr(cp, "store", "") == "postgres" and not workspace:
                return ""
            return cp.scope(workspace, conv) or ""
        except Exception:  # a checkpoint fault is a cold start: this conversation is kept in memory only
            return ""

    def begin(self, conv: str, pieces: list, workspace: str = "") -> "RequestPieces":
        """Start one request of `conv` (in `workspace`). `pieces` is the request's ordered (position, text)
        list. Call `is_new`/`mark` per piece and `commit()` at the end."""
        conv, workspace = str(conv or ""), str(workspace or "")
        scope = self._scope(conv, workspace) if self.enabled else ""
        enc = [(str(pos), str(text).encode("utf-8", "surrogatepass")) for pos, text in pieces]
        return self._book.begin(conv, workspace, scope, enc, bool(self.enabled))

    def note_meta(self, conv: str, workspace: str, model: str, uses_1h: bool) -> None:
        """Save the guard's view of the conversation's last call (model id, 1-hour cache, now) with the checkpoint
        (C3 R3 CR17). No-op without a checkpoint."""
        conv, workspace = str(conv or ""), str(workspace or "")
        scope = self._scope(conv, workspace)
        if scope:
            self._book.note_meta(conv, workspace, scope, str(model or ""), bool(uses_1h))

    def take_restored(self, conv: str, workspace: str = "") -> Optional[tuple]:
        """What a restart restored for the conversation, once: `(last_call_at, uses_1h, model)` or None."""
        conv, workspace = str(conv or ""), str(workspace or "")
        scope = self._scope(conv, workspace)
        return self._book.take_restored(conv, workspace, scope) if scope else None

    def size(self, conv: str, workspace: str = "") -> int:
        conv, workspace = str(conv or ""), str(workspace or "")
        return self._book.size(conv, workspace, self._scope(conv, workspace))


#: One request's view of `SeenHistory` (`is_new`, `seen_before`, `was_sent`, `remember`, `mark`, `commit`, and the
#: `new` / `resent` counts): the Rust `SeenRequest`.
RequestPieces = _core.SeenRequest
