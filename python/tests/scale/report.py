"""The scaling test's report: one Gate per measure (value, threshold, pass, how it was measured), per replica counts,
throughput and the run's settings; printed as a table and written as JSON (`scale-report.json`).

`report_example.json` beside this file is the JSON's schema example, made by `example()`: placeholder numbers, never
a run's output. A test checks that it matches `Report.as_dict()`'s shape."""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

SCHEMA = "cc-scale-report/1"
EXAMPLE = Path(__file__).with_name("report_example.json")


@dataclass
class Gate:
    gate: str            # G1 ... G10 (a gate with parts: G8a, G8b, ...)
    name: str
    value: Any           # the measured number (or a short structure)
    threshold: str       # the pass rule, in words with its number
    passed: bool
    method: str          # how the value was measured
    unit: str = ""
    detail: dict = field(default_factory=dict)

    def line(self) -> str:
        v = self.value
        if isinstance(v, float):
            v = f"{v:.3f}"
        return f"  [{'PASS' if self.passed else 'FAIL'}] {self.gate:4} {self.name}: {v}{self.unit} ({self.threshold})"


@dataclass
class Report:
    k: int
    seed: int
    started_at: float = field(default_factory=time.time)
    gates: list = field(default_factory=list)
    per_replica: dict = field(default_factory=dict)  # run label -> replica -> counts
    throughput: dict = field(default_factory=dict)   # run label -> {requests, seconds, rps}
    honesty: dict = field(default_factory=dict)      # gate -> {"failed_without_shared_state": bool, ...}
    notes: list = field(default_factory=list)
    errors: list = field(default_factory=list)

    def add(self, gate: Gate) -> Gate:
        self.gates.append(gate)
        return gate

    def failures(self) -> list:
        return [g for g in self.gates if not g.passed]

    @property
    def passed(self) -> bool:
        return not self.failures() and not self.errors

    def as_dict(self) -> dict:
        return {"schema": SCHEMA, "k": self.k, "seed": self.seed, "started_at": self.started_at,
                "passed": self.passed, "gates": [asdict(g) for g in self.gates], "per_replica": self.per_replica,
                "throughput": self.throughput, "honesty": self.honesty, "notes": self.notes, "errors": self.errors}

    def lines(self) -> list:
        out = [f"Scaling test, k = {self.k}, seed {self.seed}:"]
        out += [g.line() for g in self.gates]
        for label, t in self.throughput.items():
            out.append(f"  throughput {label}: {t.get('requests')} requests in {t.get('seconds')} s "
                       f"= {t.get('rps')} requests/s (reported, not gated)")
        for label, reps in self.per_replica.items():
            out.append(f"  per replica ({label}): " + ", ".join(f"{r} {c}" for r, c in sorted(reps.items())))
        for n in self.notes:
            out.append(f"  note: {n}")
        for e in self.errors:
            out.append(f"  [FAIL] error: {e}")
        out.append("PASS: the scaling gates hold" if self.passed else
                   f"FAIL: {len(self.failures())} gate(s) failed" + (f", {len(self.errors)} error(s)"
                                                                    if self.errors else ""))
        return out

    def write(self, path: Path) -> Path:
        path = Path(path)
        path.write_text(json.dumps(self.as_dict(), indent=2, sort_keys=False, default=str) + "\n", encoding="utf-8")
        return path


def shape(obj: Any) -> Any:
    """The type skeleton of a JSON value (dict keys kept, list item shapes merged), for the schema check."""
    if isinstance(obj, dict):
        return {k: shape(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [shape(obj[0])] if obj else []
    if isinstance(obj, bool):
        return "bool"
    if isinstance(obj, (int, float)):
        return "number"
    if obj is None:
        return "null"
    return "string"


def example() -> Report:
    """The schema example: one gate of each kind, placeholder values (not a measurement)."""
    r = Report(k=3, seed=20261025, started_at=0.0)
    r.add(Gate("G1", "decision corpus: k = 3 equals k = 1 per request", 1.0,
               "100 % of (status, reason, forwarded body SHA-256) equal", True,
               "example only: per request id, the client's status and refusal code and the fake provider's "
               "SHA-256 of the forwarded body, k = 1 vs k = 3 on fresh databases, same seed",
               unit="", detail={"requests": 3000, "equal": 3000, "forwarded": 2892, "mismatches": []}))
    r.per_replica = {"k3": {"px_scale_0": 1000, "px_scale_1": 1000, "px_scale_2": 1000}}
    r.throughput = {"k1": {"requests": 3000, "seconds": 60.0, "rps": 50.0}}
    r.honesty = {"G1": {"failed_without_shared_state": True, "value": 0.9}}
    r.notes = ["example only"]
    return r


def write_example(path: Optional[Path] = None) -> Path:
    return example().write(path or EXAMPLE)
