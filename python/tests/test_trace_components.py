"""The trace components of this plan: the request and response boxes exist in pipeline order, and the dashboard
graph mirrors context_compiler.trace.COMPONENTS."""
import re
from pathlib import Path

from context_compiler.trace import COMPONENTS, COMPONENT_IDS, TraceRecorder

GRAPH = Path(__file__).resolve().parents[2] / "dashboard" / "src" / "components" / "TraceFlowGraph.jsx"


def test_new_components_sit_on_their_paths():
    ids = list(COMPONENT_IDS)
    assert ids.index("secret_guard") < ids.index("content_moderation") < ids.index("pii_vault")
    assert ids.index("response_scan") < ids.index("reply_moderation") < ids.index("vault_restore") < ids.index("usage_record")
    t = TraceRecorder()
    for c in ("content_moderation", "reply_moderation", "vault_restore"):
        t.step(c, "passed", "0 matches")
    assert [r["component"] for r in t.rows()] == ["content_moderation", "reply_moderation", "vault_restore"]


def test_dashboard_flow_graph_mirrors_trace_components():
    src = GRAPH.read_text(encoding="utf-8")
    block = src[src.index("export const FLOW_COMPONENTS"):src.index("].map(")]
    ids = re.findall(r"\['([a-z0-9_]+)',", block)
    # a "host" component (the Recording group) is drawn as the box around its stages, not as a flow node
    assert ids == [c[0] for c in COMPONENTS if c[2] != "host"]
