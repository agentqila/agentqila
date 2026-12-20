"""Host glue for the compliance scanner. Rust (`cc_compliance`, through `_core.compliance_op`) decides every verdict: the
framework packs, which control passes, readiness, whether an attestation is valid and the CSV export. This module only
carries JSON to it and back."""
from __future__ import annotations

import json
from typing import Any, Optional

from context_compiler import _core


def op(name: str, payload: Optional[dict] = None) -> Any:
    return json.loads(_core.compliance_op(name, json.dumps(payload or {}, default=str)))


def frameworks() -> dict:
    return op("frameworks")


def pack(framework: str) -> dict:
    return op("pack", {"framework": framework})


def scan(framework: str, evidence: dict, attestations: list, now: int) -> dict:
    return op("scan", {"framework": framework, "evidence": evidence, "attestations": attestations, "now": now})


def check_attestation(framework: str, attestation: dict, now: int) -> dict:
    return op("check_attestation", {"framework": framework, "attestation": attestation, "now": now})


def csv(scan_result: dict) -> str:
    return op("csv", {"scan": scan_result})


# ---- the agentic security posture (a criteria check, not a framework) ----
def posture() -> dict:
    return op("posture")


def posture_scan(evidence: dict, attestations: list, now: int) -> dict:
    return op("posture_scan", {"evidence": evidence, "attestations": attestations, "now": now})


def posture_check_attestation(attestation: dict, now: int) -> dict:
    return op("posture_check_attestation", {"attestation": attestation, "now": now})
