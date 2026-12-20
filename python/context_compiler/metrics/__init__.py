"""Metrics sinks and telemetry types."""
from __future__ import annotations
from context_compiler.metrics.base import (
    TelemetryPacket,
    InterceptionMeta,
    MetricsSink,
)
from context_compiler.metrics.memory import InMemorySink

__all__ = [
    "TelemetryPacket",
    "InterceptionMeta",
    "MetricsSink",
    "InMemorySink",
]

# Conditionally export PostgresSink when psycopg is available
try:
    from context_compiler.metrics.postgres import PostgresSink
    __all__.append("PostgresSink")
except ImportError:
    pass
