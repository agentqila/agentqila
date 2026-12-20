"""Python wrapper for the Rust-native policy engine (result-validation
rule engine, spec §7.3 Policy Adherence). No pure-Python fallback exists
for this — unlike GuardrailEngine, this is new functionality, so there's
no legacy caller to keep working when the compiled extension is absent.
"""
from __future__ import annotations

try:
    from context_compiler._core import PolicyEngine, PolicyCheckResult, PolicyViolation
except ImportError as e:
    raise ImportError(
        "context_compiler._core.PolicyEngine is not available — build the "
        "Rust extension first (`python -m maturin develop` from the python/ "
        "directory)."
    ) from e

__all__ = ["PolicyEngine", "PolicyCheckResult", "PolicyViolation"]
