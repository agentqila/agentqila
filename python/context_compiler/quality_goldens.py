"""The versioned SYNTHETIC golden set for the compression-quality harness.

Everything here is machine-made, deterministic and labelled synthetic: it exercises the harness and gates compressor
changes offline (the stub model solves every task exactly, so a score below 100 can only come from compression
removing or rewriting the information the task needs). It says nothing about how good any real model is. Real prompts
reach the harness only through `quality_ab.make_golden(..., source="workspace")`, which is opt-in and refuses
workspaces whose content storage is not on.

`python -m context_compiler.quality_goldens write` regenerates `quality_goldens/synthetic-v1.json`; a test fails if the
committed file differs from the generator. A changed set is a NEW version file (v2) with new task ids: goldens are
append-only so history stays comparable. Hashes come from the Rust pin (blake3) through `quality_ab.rust`.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Optional

VERSION = 1
SEED = 20261104
SET_NAME = "synthetic-v1"
LABEL = "SYNTHETIC: machine-generated tasks for testing the harness and gating compressor changes; not real traffic"
PER_KIND = 30
KINDS = ("lookup", "extract", "json_fields", "arithmetic", "multi_document", "needle")
GOLDEN_DIR = Path(__file__).parent / "quality_goldens"
GOLDEN_FILE = GOLDEN_DIR / f"{SET_NAME}.json"

_SENTENCES = (
    "The quarterly review covers staffing, budgets and delivery dates for every regional team.",
    "Maintenance windows are announced two weeks ahead and posted on the shared calendar.",
    "Customers who contact support receive a case number that stays valid for ninety days.",
    "All suppliers must renew their insurance certificates before the end of the financial year.",
    "The warehouse in the northern district handles returns, repairs and seasonal overflow stock.",
    "Meeting rooms on the third floor can be booked up to a month in advance by any employee.",
    "Shipping estimates assume standard handling and exclude public holidays and customs delays.",
    "New starters complete an orientation covering safety, tools, accounts and reporting lines.",
    "The cafeteria menu rotates weekly and always includes a vegetarian and a gluten free option.",
    "Network changes require a ticket, a rollback plan and approval from the on-call engineer.",
    "Travel claims are reimbursed within ten working days once receipts have been uploaded.",
    "The design guidelines describe spacing, typography, colour use and accessible contrast ratios.",
    "Quarterly audits sample transactions at random and compare them with the ledger totals.",
    "Visitors sign in at reception, wear a badge and are escorted between the public areas.",
    "The training catalogue lists courses on negotiation, writing, data analysis and leadership.",
    "Backups run nightly, are stored in two locations and are restored in a test every month.",
    "Printers on each floor are serviced on Mondays and supplies are kept in the cupboard.",
    "Feedback from the pilot group highlighted faster onboarding and clearer billing statements.",
    "The legal team reviews every contract template once a year and after any regulation change.",
    "Parking permits are issued by the facilities desk and renewed automatically each January.",
    "Inventory counts are reconciled weekly and any variance above two percent is investigated.",
    "The newsletter goes out on the first working day and summarises launches, hires and events.",
    "Open positions are advertised internally for one week before they appear on external boards.",
    "Equipment loans are limited to fourteen days unless a manager approves an extension.",
    "The data retention schedule sets how long each category of record is kept before disposal.",
    "Emergency exits are checked monthly and evacuation drills take place twice a year.",
    "Product releases follow a freeze period during which only critical fixes are accepted.",
    "Translation requests are handled by an external agency with a standard three day turnaround.",
    "Workshops are held in the annex and are open to staff from every department.",
    "Expense categories include travel, lodging, meals, software subscriptions and training fees.",
    "The helpdesk answers calls from eight in the morning until six in the evening on weekdays.",
    "Accessibility reviews are part of every release checklist alongside security and performance.",
    "Procurement compares at least three quotes for any purchase above the approval threshold.",
    "The archive room holds signed originals and is open to authorised staff by appointment.",
    "Remote workers receive a stipend for equipment and may use the coworking spaces listed online.",
    "A recycling programme collects paper, glass, batteries and old electronics at each site.",
    "Performance conversations happen twice a year and are recorded in the people system.",
    "Fire wardens carry a yellow vest and a checklist and report to the assembly point manager.",
    "Customer satisfaction surveys are sent after each closed case and summarised every month.",
    "The facilities budget includes cleaning, repairs, utilities and the annual safety inspection.",
)
_WORDS = ("amber", "birch", "cedar", "delta", "ember", "fjord", "garnet", "harbor", "iris", "juniper", "kestrel",
          "lumen", "marble", "nectar", "onyx", "pebble", "quartz", "raven", "sable", "tundra", "umber", "violet",
          "willow", "xenon", "yarrow", "zephyr")
_CITIES = ("Lisbon", "Osaka", "Nairobi", "Quito", "Tallinn", "Hanoi", "Perth", "Oslo", "Lima", "Accra", "Riga", "Baku")


class _Rng:
    """A tiny LCG so the set never depends on the standard library's generator."""

    def __init__(self, seed: int):
        self.s = seed & 0xFFFFFFFF

    def next(self) -> int:
        self.s = (self.s * 1664525 + 1013904223) & 0xFFFFFFFF
        return self.s >> 8

    def below(self, n: int) -> int:
        return self.next() % n

    def pick(self, seq):
        return seq[self.below(len(seq))]


def _filler(rng: _Rng, n: int) -> str:
    """n sentences, distinct within a prompt up to the pool size (so a compressor cannot just deduplicate them away)."""
    idx = list(range(len(_SENTENCES)))
    for i in range(len(idx) - 1, 0, -1):
        j = rng.below(i + 1)
        idx[i], idx[j] = idx[j], idx[i]
    out = [_SENTENCES[idx[i % len(idx)]] + (f" (ref {rng.below(900) + 100})" if i >= len(idx) else "") for i in range(n)]
    return " ".join(out)


def _key(rng: _Rng, i: int) -> str:
    return f"{rng.pick(_WORDS)}{i}"


def _task(task_id: str, kind: str, size: str, prompt: str, check: dict, reference: str) -> dict:
    return {"task_id": task_id, "kind": kind, "size_tag": size, "prompt": prompt, "check": check, "reference": reference}


def _size(i: int) -> tuple:
    return (("s", 3), ("m", 8), ("l", 20))[i % 3]


def _lookup(rng: _Rng, i: int) -> dict:
    tag, n = _size(i)
    keys = [_key(rng, j) for j in range(5)]
    vals = [f"{rng.pick(_CITIES)}-{rng.below(9000) + 1000}" for _ in keys]
    t = rng.below(len(keys))
    facts = "\n".join(f"FACT {k}: {v}" for k, v in zip(keys, vals))
    p = f"{_filler(rng, n)}\n{facts}\n{_filler(rng, n)}\nLook up the stored value for the key below and reply with the value only.\nASK {keys[t]}"
    return _task(f"syn1-lookup-{i:03d}", "lookup", tag, p, {"type": "exact", "expected": vals[t]}, vals[t])


def _extract(rng: _Rng, i: int) -> dict:
    tag, n = _size(i)
    fields = {"customer": f"{rng.pick(_WORDS).title()} {rng.pick(_WORDS).title()}", "city": rng.pick(_CITIES),
              "order": f"ORD-{rng.below(90000) + 10000}", "plan": rng.pick(("basic", "plus", "team", "scale")),
              "region": f"R{rng.below(80) + 10}"}
    want = [k for k in fields if rng.below(2) or k == "order"][:3]
    facts = "\n".join(f"FACT {k}: {v}" for k, v in fields.items())
    asks = "\n".join(f"ASK {k}" for k in want)
    p = (f"{_filler(rng, n)}\nSupport ticket record follows.\n{facts}\n{_filler(rng, n)}\n"
         f"Extract the requested fields from the record, one per line, values only.\n{asks}")
    return _task(f"syn1-extract-{i:03d}", "extract", tag, p, {"type": "contains", "all": [fields[k] for k in want]},
                 "\n".join(fields[k] for k in want))


def _json_fields(rng: _Rng, i: int) -> dict:
    tag, n = _size(i)
    vals = {f"qty{j}": rng.below(500) + 1 for j in range(3)}
    vals.update({"owner": rng.pick(_WORDS), "site": rng.pick(_CITIES)})
    facts = "\n".join(f"FACT {k}: {v}" for k, v in vals.items())
    pick = [k for k in vals if rng.below(3) > 0] or ["owner"]
    p = (f"{_filler(rng, n)}\n{facts}\n{_filler(rng, n)}\nReturn a JSON object with exactly the fields listed "
         f"below, using the stored values.\nJSON {' '.join(pick)}")
    exp = {k: vals[k] for k in pick}
    return _task(f"syn1-json-{i:03d}", "json_fields", tag, p, {"type": "json_fields", "expected": exp}, json.dumps(exp, sort_keys=True))


def _arithmetic(rng: _Rng, i: int) -> dict:
    tag, n = _size(i)
    nums = {f"n{j}": rng.below(900) + 10 for j in range(4)}
    facts = "\n".join(f"FACT {k}: {v}" for k, v in nums.items())
    if i % 2 == 0:
        names = list(nums)[: 2 + rng.below(3)]
        ans, ask, what = sum(nums[k] for k in names), f"SUM {' '.join(names)}", "Add the stored numbers named below"
    else:
        a = rng.pick(["n0", "n1", "n2"])
        ans, ask, what = nums[a] - nums["n3"], f"DIFF {a} n3", "Subtract the second stored number from the first"
    p = f"{_filler(rng, n)}\n{facts}\n{_filler(rng, n)}\n{what} and reply with the number only.\n{ask}"
    return _task(f"syn1-arith-{i:03d}", "arithmetic", tag, p, {"type": "exact", "expected": str(ans)}, str(ans))


def _multi_document(rng: _Rng, i: int) -> dict:
    tag, n = _size(i)
    docs, facts = [], {}
    for d in (1, 2, 3):
        ks = [f"doc{d}.{_key(rng, j)}" for j in range(2)]
        for k in ks:
            facts[k] = f"{rng.pick(_CITIES)}-{rng.below(900) + 100}"
        docs.append(f"=== DOCUMENT {d} ===\n{_filler(rng, n)}\n" + "\n".join(f"FACT {k}: {facts[k]}" for k in ks))
    order = list(facts)
    asked = [order[rng.below(2)], order[2 + rng.below(2)], order[4 + rng.below(2)]]
    p = ("\n".join(docs) + "\nAnswer using the three documents above: reply with one value per line, in the order asked.\n"
         + "\n".join(f"ASK {k}" for k in asked))
    return _task(f"syn1-multidoc-{i:03d}", "multi_document", tag, p, {"type": "contains", "all": [facts[k] for k in asked]},
                 "\n".join(facts[k] for k in asked))


def _needle(rng: _Rng, i: int) -> dict:
    n = 40 + 10 * (i % 4)
    k, v = f"needle{i}", f"{rng.pick(_WORDS)}-{rng.below(90000) + 10000}"
    before = rng.below(n)
    p = (f"{_filler(rng, before)}\nFACT {k}: {v}\n{_filler(rng, n - before)}\n"
         f"A single value was stored somewhere in the text above. Reply with that value only.\nASK {k}")
    return _task(f"syn1-needle-{i:03d}", "needle", "l", p, {"type": "exact", "expected": v}, v)


_MAKERS = {"lookup": _lookup, "extract": _extract, "json_fields": _json_fields, "arithmetic": _arithmetic,
           "multi_document": _multi_document, "needle": _needle}


def generate() -> list:
    out = []
    for kind in KINDS:
        rng = _Rng(SEED + sum(map(ord, kind)))
        out += [_MAKERS[kind](rng, i) for i in range(PER_KIND)]
    return out


def _canonical(tasks: list) -> str:
    return json.dumps(tasks, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def build_document() -> dict:
    from context_compiler.quality_ab import rust
    tasks = generate()
    set_hash = rust("pin", {"prompt": _canonical(tasks)})["hash"]
    for t in tasks:
        t["prompt_hash"] = rust("pin", {"prompt": t["prompt"]})["hash"]
    return {"name": SET_NAME, "version": VERSION, "synthetic": True, "label": LABEL, "seed": SEED, "count": len(tasks),
            "kinds": list(KINDS), "set_hash": set_hash, "tasks": tasks}


def write(path: Optional[Path] = None) -> Path:
    path = path or GOLDEN_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(build_document(), indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    return path


class GoldenFileError(ValueError):
    """The golden file does not match its recorded hashes (it was edited, not versioned)."""


def load(path: Optional[Path] = None) -> list:
    """Load and verify the set: the whole-set hash, then every task's prompt pin. Returns pinned `Golden` objects, all
    marked source='synthetic'."""
    from context_compiler.quality_ab import Golden, rust
    doc = json.loads((path or GOLDEN_FILE).read_text(encoding="utf-8"))
    if not doc.get("synthetic"):
        raise GoldenFileError("a golden file must declare itself synthetic")
    tasks = [{k: v for k, v in t.items() if k != "prompt_hash"} for t in doc["tasks"]]
    if rust("pin", {"prompt": _canonical(tasks)})["hash"] != doc["set_hash"]:
        raise GoldenFileError(f"{doc.get('name')}: the task list no longer matches its set hash")
    out = []
    for t in doc["tasks"]:
        g = Golden(t["task_id"], t["kind"], t["prompt"], t["check"], t["reference"], t["size_tag"], "synthetic", t["prompt_hash"])
        if not g.verify():
            raise GoldenFileError(f"{t['task_id']}: prompt does not match its pinned hash")
        out.append(g)
    return out


def main(argv: Optional[list] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args[:1] == ["write"]:
        print(write())
        return 0
    if args[:1] == ["verify"]:
        print(f"{len(load())} tasks verified")
        return 0
    print("usage: python -m context_compiler.quality_goldens write|verify", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
