"""Tests for the custom dashboard."""
from __future__ import annotations
import pytest
from pathlib import Path

from context_compiler.metrics.broadcast import BroadcastSink
from context_compiler.metrics.base import TelemetryPacket
from context_compiler.metrics.memory import InMemorySink


# ── BroadcastSink tests ──────────────────────────────────────────

def test_broadcast_sink_emits_to_all_sinks():
    """BroadcastSink writes to all wrapped sinks."""
    sink1 = InMemorySink()
    sink2 = InMemorySink()
    broadcast = BroadcastSink(sinks=[sink1, sink2])

    broadcast.emit(TelemetryPacket(source_name="test"))
    assert len(sink1.packets) == 1
    assert len(sink2.packets) == 1


def test_broadcast_sink_notifies_listeners():
    """BroadcastSink calls all listeners on emit."""
    events = []
    broadcast = BroadcastSink(on_event=lambda p: events.append(p))

    broadcast.emit(TelemetryPacket(source_name="test"))
    assert len(events) == 1
    assert events[0].source_name == "test"


def test_broadcast_sink_handles_sink_failure():
    """If one sink fails, others still receive the packet."""
    class FailingSink:
        def emit(self, p): raise RuntimeError("fail")
        def flush(self): pass
        def close(self): pass

    good_sink = InMemorySink()
    broadcast = BroadcastSink(sinks=[FailingSink(), good_sink])

    broadcast.emit(TelemetryPacket(source_name="test"))
    assert len(good_sink.packets) == 1


def test_broadcast_sink_handles_listener_failure():
    """If one listener fails, others still get called."""
    events = []
    def bad_listener(p): raise RuntimeError("fail")
    def good_listener(p): events.append(p)

    broadcast = BroadcastSink()
    broadcast.add_listener(bad_listener)
    broadcast.add_listener(good_listener)

    broadcast.emit(TelemetryPacket(source_name="test"))
    assert len(events) == 1


def test_broadcast_sink_remove_listener():
    """Removed listeners don't receive events."""
    events = []
    listener = lambda p: events.append(p)
    broadcast = BroadcastSink()
    broadcast.add_listener(listener)
    broadcast.emit(TelemetryPacket())
    assert len(events) == 1

    broadcast.remove_listener(listener)
    broadcast.emit(TelemetryPacket())
    assert len(events) == 1  # still 1, not 2


# ── Dashboard static files ──────────────────────────────────────

def test_dashboard_static_files_exist():
    """Dashboard static directory has index.html (React build output)."""
    static_dir = Path(__file__).parent.parent / "context_compiler" / "dashboard" / "static"
    assert (static_dir / "index.html").exists(), "index.html missing"
    # React build outputs assets in assets/ directory
    assets_dir = static_dir / "assets"
    if assets_dir.exists():
        js_files = list(assets_dir.glob("*.js"))
        assert len(js_files) > 0, "No JS bundle found in assets/"


def test_dashboard_index_has_required_elements():
    """index.html loads the React app bundle."""
    static_dir = Path(__file__).parent.parent / "context_compiler" / "dashboard" / "static"
    html = (static_dir / "index.html").read_text()
    assert "root" in html  # React mount point
    assert "script" in html.lower()  # Has script tag


def test_dashboard_js_bundle_exists():
    """React JS bundle exists and contains app code."""
    static_dir = Path(__file__).parent.parent / "context_compiler" / "dashboard" / "static"
    assets_dir = static_dir / "assets"
    if not assets_dir.exists():
        pytest.skip("React build not found — run 'npm run build' in dashboard/")
    js_files = list(assets_dir.glob("index-*.js"))  # the app bundle (the WASM glue ships beside it)
    assert len(js_files) > 0
    # Check the bundle contains key app code
    content = js_files[0].read_text(encoding="utf-8")
    assert "api" in content.lower()  # API calls present


def test_dashboard_css_bundle_exists():
    """React CSS bundle exists."""
    static_dir = Path(__file__).parent.parent / "context_compiler" / "dashboard" / "static"
    assets_dir = static_dir / "assets"
    if not assets_dir.exists():
        pytest.skip("React build not found")
    css_files = list(assets_dir.glob("*.css"))
    assert len(css_files) > 0


# ── Dashboard server import ──────────────────────────────────────

def test_dashboard_module_importable():
    """Dashboard module is importable."""
    from context_compiler.dashboard import main
    assert callable(main)


def test_broadcast_sink_importable_from_metrics():
    """BroadcastSink is importable from metrics."""
    from context_compiler.metrics.broadcast import BroadcastSink
    assert BroadcastSink is not None


def test_dashboard_pusher_creates():
    """DashboardPusher can be instantiated."""
    from context_compiler.metrics.broadcast import DashboardPusher
    pusher = DashboardPusher("http://dash.example:9999")
    assert pusher._url == "http://dash.example:9999/api/push"
