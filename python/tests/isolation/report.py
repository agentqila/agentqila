"""One result per check: `{area, table_or_route, foreign_count}`. The suite fails on any non-zero count, and coverage
is asserted against what the product declares (routes, tenant tables), computed at run time."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Result:
    area: str  # routes | rls_role | stream | caches | queues
    table_or_route: str
    foreign_count: int
    detail: str = ""

    def as_dict(self) -> dict:
        return {"area": self.area, "table_or_route": self.table_or_route, "foreign_count": self.foreign_count}

    def line(self) -> str:
        return f"{self.area:9} {self.foreign_count:4}  {self.table_or_route}" + (f"  ({self.detail})" if self.detail else "")


@dataclass
class Results:
    items: list = field(default_factory=list)

    def add(self, area: str, name: str, foreign: int, detail: str = "") -> Result:
        r = Result(area, name, int(foreign), detail)
        self.items.append(r)
        return r

    def of(self, area: str) -> dict:
        return {r.table_or_route: r for r in self.items if r.area == area}

    def failures(self) -> list:
        return [r for r in self.items if r.foreign_count != 0]


def missing(expected, results) -> list:
    """What `expected` names that has no result: a skipped check is a failure."""
    return sorted(set(expected) - set(results))
