"""LlamaIndex integration — callback handler for AQ interception.

Usage::

    from llama_index.core import VectorStoreIndex, Settings
    from context_compiler.integrations.llamaindex import CCCallbackHandler

    cc = ContextInterceptor(guardrails=True)
    handler = CCCallbackHandler(cc)

    Settings.callback_manager.add_handler(handler)

    # All retrieval and LLM calls now go through AQ
    index = VectorStoreIndex.from_documents(documents)
    response = index.as_query_engine().query("What is this about?")
"""
from __future__ import annotations
import logging
import re
from typing import Any, Dict, List, Optional

logger = logging.getLogger("context_compiler.integrations.llamaindex")


class CCCallbackHandler:
    """LlamaIndex callback handler that intercepts retrieval and LLM events.

    Compresses retrieved nodes and scans LLM outputs.
    """

    def __init__(self, interceptor: Any):
        self._cc = interceptor
        self._base_handler = None

    def _get_base(self) -> Any:
        if self._base_handler is None:
            try:
                from llama_index.core.callbacks.base_handler import BaseCallbackHandler
                self._base_handler = BaseCallbackHandler
            except ImportError:
                pass
        return self._base_handler

    def on_event_start(self, event_type: str, payload: Optional[Dict] = None, **kwargs: Any) -> None:
        """Called when an event starts."""
        pass

    def on_event_end(self, event_type: str, payload: Optional[Dict] = None, **kwargs: Any) -> None:
        """Called when an event ends — intercept retrieval and LLM results."""
        if payload is None:
            return

        # Intercept retrieved nodes
        if event_type == "retrieve" and "nodes" in payload:
            for node in payload["nodes"]:
                if hasattr(node, "text") and node.text:
                    compressed = self._cc.intercept_value(
                        node.text, source="rag", name="llamaindex_retrieval"
                    )
                    node.text = str(compressed)

        # Intercept LLM response
        if event_type == "llm" and "response" in payload:
            resp = payload["response"]
            if isinstance(resp, str):
                self._cc.intercept_value(resp, source="llm_response", name="llamaindex_llm")

    # Required interface methods
    def start_trace(self, trace_id: Optional[str] = None) -> None:
        pass

    def end_trace(self, trace_id: Optional[str] = None, trace_map: Optional[Dict] = None) -> None:
        pass


def cc_wrap_retriever(retriever: Any, interceptor: Any) -> Any:
    """Wrap a LlamaIndex retriever to compress retrieved nodes.

    Usage::
        retriever = index.as_retriever()
        wrapped = cc_wrap_retriever(retriever, cc)
    """
    return CCRetrieverWrapper(retriever, interceptor)


class CCRetrieverWrapper:
    """Wraps a LlamaIndex retriever to intercept retrieved text."""

    def __init__(self, retriever: Any, interceptor: Any):
        self._retriever = retriever
        self._cc = interceptor

    def __getattr__(self, name: str) -> Any:
        return getattr(self._retriever, name)

    def retrieve(self, query: str, **kwargs: Any) -> list:
        nodes = self._retriever.retrieve(query, **kwargs)
        for node in nodes:
            if hasattr(node, "text") and node.text:
                compressed = self._cc.intercept_value(
                    node.text, source="rag", name="llamaindex_node"
                )
                node.text = str(compressed)
        return nodes


# ---------------------------------------------------------------------------------------------------------------------
# Execution lifecycle (auto-instrumentation phase 3, group C): LlamaIndex instrumentation SPAN handler, observe only.
#
#     from llama_index.core.instrumentation import get_dispatcher
#     from context_compiler.integrations.llamaindex import CCExecSpanHandler, span_handler_class
#
#     core = CCExecSpanHandler(rt, user_token=tok, project=None)         # rt: an embedded Runtime
#     get_dispatcher().add_span_handler(span_handler_class()(core))      # root dispatcher: every LlamaIndex component
#
# STATUS: verified against llama-index-core 0.14.25 (llama-index-workflows 2.26.1, llama-index-instrumentation 0.6.0)
# with scripted LLMs (tests/test_exec_llamaindex.py, "REAL SDK" half). Observed there: a span id is
# `<Class>.<method>-<uuid4>`; a FunctionAgent/Workflow run opens `<Class>.run`; its internal steps (init_run,
# run_agent_step, call_tool ...) arrive with instance=None and are passed through; a tool call is a
# `<Tool>.call`/`acall` span whose parent is the agent's `call_tool` step; a raising tool is a `prepare_to_drop_span`
# with the exception and the agent still succeeds; `new_span` and the exits run in the opening context (a
# contextvar set in `new_span` is visible in the matching exit) so the acting scope is restored; cancelling a running
# tool drops its span with CancelledError. `span_handler_class()` imports the SDK and raises ImportError without it.
#
# What it records (content-free; the framework's own span ids give the parentage, never names or timing): tool calls
# (`BaseTool.call` / `acall`) as `tool`, agents (`BaseAgent` / `AgentRunner` / `BaseWorkflowAgent`) as `agent`,
# workflows (`workflows.workflow.Workflow`, including `AgentWorkflow`) and query engines as `workflow`; started, then succeeded / failed / timed_out / cancelled. Other spans (LLM
# and embedding calls: the governed provider client reports those as `model_call`; retrievers, synthesizers) are passed
# through: their children attach to the nearest recorded ancestor the framework names.
#
# What it cannot do: event and span handlers observe, they cannot block, so there is NO policy check and no `denied`
# here. That is `embedded_llamaindex.govern_tools` / `govern_agent` (re-exported below): an opt-in wrapper of the
# tools' call path; the span of a governed tool is then skipped here (no double count). The handler also never reads a
# tool's returned value (except the framework's own `is_error` flag): a failure returned as a value is visible only
# through the wrapper's `tool_result_failed` predicate. No retry layer, approval
# hook or handoff concept is visible through instrumentation: those are unsupported, not guessed. Event handlers are
# not used: a tool call is already one span, and `ToolCallEvent` would be a second report of the same call.
# ---------------------------------------------------------------------------------------------------------------------

#: (qualified class names found in the instance's MRO, spans' methods) -> exec type. Class identity by module + name, so
#: it works with or without the SDK imported and never matches a user's subclass by its own name.
_SPAN_TYPES = (
    (("llama_index.core.tools.types.BaseTool",), ("call", "acall"), "tool"),
    (("llama_index.core.agent.runner.base.AgentRunner", "llama_index.core.base.agent.types.BaseAgent",
      "llama_index.core.agent.workflow.base_agent.BaseWorkflowAgent"),
     ("run", "arun", "chat", "achat", "stream_chat", "astream_chat", "query", "aquery"), "agent"),
    (("workflows.workflow.Workflow", "llama_index.core.workflow.workflow.Workflow",
      "llama_index.core.base.base_query_engine.BaseQueryEngine"),
     ("run", "query", "aquery"), "workflow"),
)


_UUID_TAIL = re.compile(r"-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")


def _span_type(instance: Any, id_: Any) -> Optional[str]:
    """The exec type of a span from the public base class of `instance` and the method that opened it (`id_` is
    `<Class>.<method>-<uuid>`), or None to pass the span through."""
    # the framework's span id is `<Class>.<method>-<uuid4>` (the uuid itself contains dashes: strip it as a whole)
    text = str(id_)
    text = _UUID_TAIL.sub("", text) if _UUID_TAIL.search(text) else text.rpartition("-")[0] or text
    method = text.rpartition(".")[2]
    qualified = {f"{k.__module__}.{k.__qualname__}" for k in type(instance).__mro__}
    for classes, methods, exec_type in _SPAN_TYPES:
        if method in methods and qualified.intersection(classes):
            return exec_type
    return None


class _Node:
    __slots__ = ("run", "exec_id", "scope_token", "started_at", "type", "label")

    def __init__(self, run: str, exec_id: Optional[str]):
        self.run, self.exec_id = run, exec_id
        self.scope_token: Any = None
        self.started_at = 0.0
        self.type: Optional[str] = None
        self.label: Optional[str] = None


class CCExecSpanHandler:
    """The framework-independent core of the span handler: three methods with LlamaIndex's hook signatures. Never
    raises into the application (a failure is counted in the runtime's `records_dropped`)."""

    def __init__(self, rt: Any, *, user_token: Optional[str] = None, project: Optional[str] = None,
                 conversation: Optional[str] = None):
        import threading

        from context_compiler import embedded_frameworks as fw
        self._rt, self._fw = rt, fw
        self._binding = {k: v for k, v in (("user_token", user_token), ("project", project),
                                           ("conversation", conversation)) if v is not None}
        self._nodes: Dict[str, _Node] = {}
        self._lock = threading.Lock()

    def _acting(self, run: str, exec_id: Optional[str]) -> Any:
        import dataclasses

        from context_compiler import embedded as emb
        with self._rt.acting_as(run=run, **self._binding):
            return dataclasses.replace(emb._ACTING.get(), exec=exec_id)

    def _drop(self) -> None:
        try:
            with self._rt._lock:
                self._rt._counts["records_dropped"] += 1
        except Exception:  # noqa: BLE001
            pass

    # -- the LlamaIndex span-handler hooks --

    def new_span(self, id_: str, bound_args: Any = None, instance: Any = None, parent_span_id: Optional[str] = None,
                 tags: Any = None, **kwargs: Any) -> Optional[_Node]:
        try:
            import uuid

            from context_compiler import embedded as emb
            from context_compiler import embedded_exec as xe
            from context_compiler import embedded_exec_observe as xo
            with self._lock:
                if id_ in self._nodes:  # the same span reported twice counts once
                    return self._nodes[id_]
                parent = self._nodes.get(parent_span_id) if parent_span_id else None
            run = parent.run if parent is not None else self._fw.new_run_id()
            parent_exec = parent.exec_id if parent is not None else None
            if parent is None:  # the root span of a run started inside an application execution of the same run
                ambient = emb._ACTING.get()
                if ambient.exec is not None and ambient.run == run:
                    parent_exec = ambient.exec
            exec_type = _span_type(instance, id_) if instance is not None else None
            governed = False
            if exec_type == "tool":
                # a tool governed by `embedded_llamaindex.govern_tools` for this runtime reports its own attempt (the
                # one record of that call): this span is not a second one, and the attempt stays the current execution
                from context_compiler import embedded_llamaindex as gl
                governed = gl.is_governed(instance, self._rt)
                if governed:
                    exec_type = None
                    ambient = emb._ACTING.get()
                    if ambient.run == run and ambient.exec is not None:
                        parent_exec = ambient.exec
            node = _Node(run, parent_exec)
            if exec_type is not None:
                node.exec_id, node.type = uuid.uuid4().hex, exec_type
                name = getattr(getattr(instance, "metadata", None), "name", None) if exec_type == "tool" \
                    else type(instance).__name__
                node.label = xo.label_for(name)
                node.started_at = self._rt._clock()
                fields = xe.common_fields(self._rt, label=node.label)
                xe.emit(self._rt, self._acting(run, parent_exec), {
                    "exec_id": node.exec_id, "type": exec_type, "phase": "started", "parent_exec_id": parent_exec,
                    **fields})
            # what runs inside the span (a governed provider call, a nested tool check) belongs to it
            node.scope_token = emb._ACTING.set(self._acting(run, node.exec_id))
            with self._lock:
                self._nodes[id_] = node
            return node
        except Exception:  # noqa: BLE001 - telemetry never changes the application
            self._drop()
            return None

    def _finish(self, id_: str, exc: Optional[BaseException], result: Any = None) -> None:
        try:
            from context_compiler import embedded as emb
            from context_compiler import embedded_exec as xe
            from context_compiler import embedded_exec_observe as xo
            with self._lock:
                node = self._nodes.pop(id_, None)
            if node is None:
                return
            if node.scope_token is not None:
                xo.reset(emb._ACTING, node.scope_token)
            if node.exec_id is None or node.type is None:
                return
            if exc is None and getattr(result, "is_error", False) is True:  # a tool that reports failure as a value
                phase, ec = "failed", "other"
            else:
                phase, ec = xe.classify_exit(exc)
            fields = xe.common_fields(self._rt, label=node.label)
            xe.emit(self._rt, self._acting(node.run, node.exec_id), {
                "exec_id": node.exec_id, "type": node.type, "phase": phase, "error_class": ec,
                "duration_ms": max(0, int((self._rt._clock() - node.started_at) * 1000)),
                **fields}, fetch=phase != "cancelled")
        except Exception:  # noqa: BLE001
            self._drop()

    def prepare_to_exit_span(self, id_: str, bound_args: Any = None, instance: Any = None, result: Any = None,
                             **kwargs: Any) -> Any:
        self._finish(id_, None, result)
        return None

    def prepare_to_drop_span(self, id_: str, bound_args: Any = None, instance: Any = None, err: Any = None,
                             **kwargs: Any) -> Any:
        self._finish(id_, err if isinstance(err, BaseException) else RuntimeError())
        return None


def govern_tools(rt: Any, tools: Any, **kw: Any) -> list:
    """`embedded_llamaindex.govern_tools` (policy check, `denied`, failed / cancelled attempts, optional
    `tool_result_failed` predicate); see that module."""
    from context_compiler import embedded_llamaindex
    return embedded_llamaindex.govern_tools(rt, tools, **kw)


def govern_agent(rt: Any, agent: Any, **kw: Any) -> Any:
    """`embedded_llamaindex.govern_agent`: govern the tools of an agent / AgentWorkflow in place."""
    from context_compiler import embedded_llamaindex
    return embedded_llamaindex.govern_agent(rt, agent, **kw)


def span_handler_class() -> Any:
    """A LlamaIndex `BaseSpanHandler` subclass that forwards to a `CCExecSpanHandler`: `span_handler_class()(core)` is
    what `dispatcher.add_span_handler` takes. Imports the SDK (ImportError when it is not installed)."""
    from llama_index.core.instrumentation.span_handlers import BaseSpanHandler

    class _Handler(BaseSpanHandler):  # type: ignore[type-arg, misc]
        model_config = {"arbitrary_types_allowed": True, "extra": "allow"}

        def __init__(self, core: CCExecSpanHandler, **kw: Any):
            super().__init__(**kw)
            object.__setattr__(self, "_core", core)

        @classmethod
        def class_name(cls) -> str:
            return "CCExecSpanHandler"

        def new_span(self, id_, bound_args, instance=None, parent_span_id=None, tags=None, **kw):  # noqa: ANN001
            return self._core.new_span(id_, bound_args, instance, parent_span_id, tags)

        def prepare_to_exit_span(self, id_, bound_args, instance=None, result=None, **kw):  # noqa: ANN001
            return self._core.prepare_to_exit_span(id_, bound_args, instance, result)

        def prepare_to_drop_span(self, id_, bound_args, instance=None, err=None, **kw):  # noqa: ANN001
            return self._core.prepare_to_drop_span(id_, bound_args, instance, err)

    return _Handler
