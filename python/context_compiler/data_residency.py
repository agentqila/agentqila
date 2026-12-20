"""Multi-region data residency controls.

Ensures telemetry and content stay within designated regions.
Required for GDPR, HIPAA, and other regulatory compliance.
"""
from __future__ import annotations
from dataclasses import dataclass
from typing import Dict, List, Optional


@dataclass
class Region:
    code: str           # us-east-1, eu-west-1, ap-south-1
    name: str           # US East, EU West, Asia Pacific South
    compliance: List[str]  # GDPR, HIPAA, SOC2, etc.
    endpoint: str       # PostgreSQL DSN for this region


REGIONS = {
    "us-east-1": Region("us-east-1", "US East (Virginia)", ["SOC2", "HIPAA"], ""),
    "us-west-2": Region("us-west-2", "US West (Oregon)", ["SOC2"], ""),
    "eu-west-1": Region("eu-west-1", "EU West (Ireland)", ["GDPR", "SOC2"], ""),
    "eu-central-1": Region("eu-central-1", "EU Central (Frankfurt)", ["GDPR", "SOC2"], ""),
    "ap-south-1": Region("ap-south-1", "Asia Pacific (Mumbai)", ["SOC2"], ""),
    "ap-northeast-1": Region("ap-northeast-1", "Asia Pacific (Tokyo)", ["SOC2"], ""),
}


class DataResidencyManager:
    """Route data to the correct region based on tenant configuration."""

    def __init__(self):
        self._region_sinks: Dict[str, any] = {}

    def configure_region(self, region_code: str, dsn: str) -> None:
        if region_code not in REGIONS:
            raise ValueError(f"Unknown region: {region_code}. Available: {list(REGIONS.keys())}")
        REGIONS[region_code].endpoint = dsn

    def get_region(self, region_code: str) -> Optional[Region]:
        return REGIONS.get(region_code)

    def get_sink_for_region(self, region_code: str):
        if region_code in self._region_sinks:
            return self._region_sinks[region_code]
        region = REGIONS.get(region_code)
        if not region or not region.endpoint:
            return None
        try:
            from context_compiler.metrics.postgres import PostgresSink
            sink = PostgresSink(region.endpoint)
            self._region_sinks[region_code] = sink
            return sink
        except Exception:
            return None

    def validate_compliance(self, region_code: str, required: List[str]) -> dict:
        region = REGIONS.get(region_code)
        if not region:
            return {"valid": False, "reason": f"Unknown region: {region_code}"}
        missing = [r for r in required if r not in region.compliance]
        return {
            "valid": len(missing) == 0,
            "region": region.name,
            "has": region.compliance,
            "missing": missing,
        }

    def list_regions(self) -> List[dict]:
        return [
            {"code": r.code, "name": r.name, "compliance": r.compliance,
             "configured": bool(r.endpoint)}
            for r in REGIONS.values()
        ]
