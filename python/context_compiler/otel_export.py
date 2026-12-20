"""Deprecated (one release): use context_compiler.otel. Kept so existing imports keep working."""
from context_compiler.otel import CCOpenTelemetryExporter  # noqa: F401
from context_compiler.otel_config import sdk_available as _sdk_available

HAS_OTEL = _sdk_available()[0]
