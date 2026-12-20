"""Dictionary marketplace — share and discover domain-specific compression patterns.

Teams can create, publish, and import custom dictionaries for their domain:
- Legal: contract terms, clause patterns
- Medical: diagnosis codes, procedure names
- Financial: trading terms, regulatory phrases
- DevOps: infrastructure patterns, cloud terms
"""
from __future__ import annotations
import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


@dataclass
class DictionaryPack:
    pack_id: str
    name: str
    domain: str           # legal, medical, financial, devops, etc.
    description: str
    entries: List[Tuple[str, str]]  # (verbose, compact) pairs
    author: str = ""
    version: str = "1.0.0"
    downloads: int = 0
    rating: float = 0.0
    created_at: float = field(default_factory=time.time)
    tags: List[str] = field(default_factory=list)

    @property
    def entry_count(self) -> int:
        return len(self.entries)

    @property
    def avg_compression(self) -> float:
        if not self.entries:
            return 0.0
        ratios = [len(c) / max(len(v), 1) for v, c in self.entries]
        return round(1 - sum(ratios) / len(ratios), 3)


class DictionaryMarketplace:
    """Browse, publish, and install domain-specific compression dictionaries.

    Usage:
        market = DictionaryMarketplace()

        # Browse available packs
        packs = market.search(domain="legal")

        # Install a pack
        market.install("legal-contracts-v2")

        # Create and publish your own
        market.publish(DictionaryPack(
            pack_id="my-pack",
            name="Healthcare Terms",
            domain="medical",
            entries=[("diagnosis", "dx"), ("prescription", "rx"), ...],
        ))

        # Get merged entries for compression
        entries = market.get_active_entries()
    """

    def __init__(self):
        self._packs: Dict[str, DictionaryPack] = {}
        self._installed: List[str] = []
        self._load_builtin()

    def _load_builtin(self):
        builtins = [
            DictionaryPack("devops-v1", "DevOps & Cloud", "devops",
                "Infrastructure, cloud, and DevOps terminology",
                [("kubernetes", "k8s"), ("container", "ctr"), ("deployment", "deploy"),
                 ("infrastructure", "infra"), ("configuration", "config"),
                 ("load balancer", "LB"), ("auto scaling", "AS"),
                 ("continuous integration", "CI"), ("continuous deployment", "CD"),
                 ("virtual machine", "VM"), ("service mesh", "smesh"),
                 ("container orchestration", "corch"), ("infrastructure as code", "IaC")],
                author="builtin", tags=["cloud", "k8s", "docker"]),
            DictionaryPack("legal-v1", "Legal & Contracts", "legal",
                "Contract clauses, legal terminology",
                [("notwithstanding", "notw."), ("hereinafter", "h/a"),
                 ("aforementioned", "afm."), ("indemnification", "indem."),
                 ("representations and warranties", "reps&warr"),
                 ("intellectual property", "IP"), ("confidential information", "conf.info"),
                 ("governing law", "gov.law"), ("force majeure", "FM"),
                 ("limitation of liability", "LoL"), ("termination", "term.")],
                author="builtin", tags=["contracts", "legal"]),
            DictionaryPack("medical-v1", "Medical & Healthcare", "medical",
                "Medical terminology and clinical abbreviations",
                [("diagnosis", "dx"), ("prescription", "rx"), ("treatment", "tx"),
                 ("patient", "pt"), ("examination", "exam"), ("laboratory", "lab"),
                 ("symptoms", "sx"), ("history", "hx"), ("prognosis", "px"),
                 ("medication", "med"), ("intravenous", "IV"), ("emergency department", "ED"),
                 ("electrocardiogram", "ECG"), ("magnetic resonance imaging", "MRI")],
                author="builtin", tags=["healthcare", "clinical"]),
            DictionaryPack("finance-v1", "Financial & Trading", "financial",
                "Financial markets, banking, and regulatory terms",
                [("transaction", "txn"), ("portfolio", "ptf"), ("securities", "sec"),
                 ("dividend", "div"), ("quarterly", "qtr"), ("year over year", "YoY"),
                 ("return on investment", "ROI"), ("earnings per share", "EPS"),
                 ("price to earnings", "P/E"), ("market capitalization", "mktcap"),
                 ("regulatory compliance", "reg.comp"), ("anti money laundering", "AML"),
                 ("know your customer", "KYC")],
                author="builtin", tags=["finance", "banking", "trading"]),
        ]
        for pack in builtins:
            self._packs[pack.pack_id] = pack

    def search(self, domain: str = "", query: str = "", tag: str = "") -> List[dict]:
        results = []
        for pack in self._packs.values():
            if domain and pack.domain != domain:
                continue
            if tag and tag not in pack.tags:
                continue
            if query and query.lower() not in pack.name.lower() and query.lower() not in pack.description.lower():
                continue
            results.append({
                "pack_id": pack.pack_id, "name": pack.name, "domain": pack.domain,
                "entries": pack.entry_count, "avg_compression": pack.avg_compression,
                "description": pack.description, "installed": pack.pack_id in self._installed,
                "downloads": pack.downloads, "rating": pack.rating,
            })
        return results

    def install(self, pack_id: str) -> bool:
        if pack_id in self._packs and pack_id not in self._installed:
            self._installed.append(pack_id)
            self._packs[pack_id].downloads += 1
            return True
        return False

    def uninstall(self, pack_id: str) -> bool:
        if pack_id in self._installed:
            self._installed.remove(pack_id)
            return True
        return False

    def publish(self, pack: DictionaryPack) -> str:
        if not pack.pack_id:
            pack.pack_id = hashlib.blake2b(pack.name.encode(), digest_size=8).hexdigest()
        self._packs[pack.pack_id] = pack
        return pack.pack_id

    def get_active_entries(self) -> List[Tuple[str, str]]:
        entries = []
        for pack_id in self._installed:
            pack = self._packs.get(pack_id)
            if pack:
                entries.extend(pack.entries)
        return entries

    def get_pack(self, pack_id: str) -> Optional[DictionaryPack]:
        return self._packs.get(pack_id)

    def list_installed(self) -> List[str]:
        return list(self._installed)

    def summary(self) -> dict:
        return {
            "available_packs": len(self._packs),
            "installed": len(self._installed),
            "total_entries": sum(p.entry_count for p in self._packs.values()),
            "active_entries": len(self.get_active_entries()),
            "domains": list(set(p.domain for p in self._packs.values())),
        }
