"""Write the SeenBook conformance cases (tests/conformance/seen/*.json) from the reference Python `SeenHistory`.

The classes below are `proxy/cc_runs.py::SeenHistory`, `_Instance` and `RequestPieces` verbatim as they were before
record-once moved to Rust (C3 R3 Task 8): the recorded decisions are the behaviour the Rust `SeenBook` must keep.

A case is {name, config: {max_conversations, max_pieces, max_instances, enabled}, requests: [{conv, pieces: [[pos,
text]], fail: [pos], remember: [pos], commit}], out: [{seen_before, decisions, new, resent, sizes: {conv: n}}]}.
Per request: begin; seen_before for every piece; then per piece is_new, then remember (listed) / mark (unless it
fails); commit unless `commit` is false; then size of every conversation of the case.

Run: python -I crates/cc-checkpoint/tests/conformance/make_seen_cases.py
"""
import hashlib
import json
import pathlib
import random
from collections import OrderedDict
from typing import Optional

HERE = pathlib.Path(__file__).resolve().parent / "seen"


class SeenHistory:
    """Which pieces of each conversation were already sent in an earlier request.

    Claude Code resends the whole conversation on every call. Each piece is still
    processed in full (the bytes sent upstream must not change), but a piece that is
    byte-identical, at the same position, to one sent in an earlier request of the
    same conversation is not recorded again (no new cc_telemetry / cc_content row).

    A piece is keyed by (position, text): the same short text at a new position,
    e.g. a second "ok" tool result, is new. History that was rewritten (compacted,
    edited) no longer matches and is recorded again, which only costs rows.

    The proxy's conversation key is a hash of the first message only, so several
    real conversations can share it (a retried prompt, a side call that sends just
    the first message). Each key therefore holds up to `max_instances` instances,
    each remembering the ordered piece keys of its last request. A request continues
    an instance when it has at least as many pieces and matches that last request at
    its first and its last piece; it continues the longest such instance. Otherwise
    it starts a new instance and every piece is recorded.

    Remaining limit: two parallel conversations that share the first message and
    happen to match each other at those two anchor pieces are merged, so a piece one
    of them sends could be taken as already recorded by the other. More than
    `max_instances` live branches of one key evict the least recently used, which
    only re-records.

    In memory and bounded: the `max_conversations` most recently used keys, at most
    `max_pieces` seen keys per instance (an instance over the cap starts over).
    """

    def __init__(self, max_conversations: int = 64, max_pieces: int = 50_000, enabled: bool = True,
                 max_instances: int = 8):
        self.enabled = enabled
        self._max_conversations = max(1, max_conversations)
        self._max_pieces = max(1, max_pieces)
        self._max_instances = max(1, max_instances)
        self._convs: "OrderedDict[str, list]" = OrderedDict()  # conv -> [_Instance], most recent last

    @staticmethod
    def _key(position: str, text: str) -> bytes:
        h = hashlib.blake2b(digest_size=16)
        h.update(f"{position}\0".encode("utf-8", "surrogatepass"))
        h.update(str(text).encode("utf-8", "surrogatepass"))
        return h.digest()

    def begin(self, conv: str, pieces: list) -> "RequestPieces":
        """Start one request of `conv`. `pieces` is the request's ordered (position, text)
        list. Call `is_new`/`mark` per piece and `commit()` at the end."""
        keys = [(pos, self._key(pos, text)) for pos, text in pieces]
        if not self.enabled:
            return RequestPieces(self, None, keys)
        instances = self._convs.get(conv)
        if instances is None:
            instances = self._convs[conv] = []
            while len(self._convs) > self._max_conversations:
                self._convs.popitem(last=False)
        else:
            self._convs.move_to_end(conv)
        digests = [k for _, k in keys]
        best = None
        for inst in instances:
            last = inst.last
            if (last and len(digests) >= len(last) and digests[0] == last[0]
                    and digests[len(last) - 1] == last[-1]
                    and (best is None or len(last) > len(best.last))):
                best = inst
        if best is None:
            best = _Instance()
            instances.append(best)
            while len(instances) > self._max_instances:
                instances.pop(0)
        else:
            instances.remove(best)
            instances.append(best)
        return RequestPieces(self, best, keys)

    def size(self, conv: str) -> int:
        return sum(len(i.seen) for i in self._convs.get(conv, ()))


class _Instance:
    __slots__ = ("seen", "last")

    def __init__(self):
        self.seen: set = set()
        self.last: list = []


class RequestPieces:
    """One request's view of `SeenHistory`: decides, per piece, whether to record it."""

    def __init__(self, owner: SeenHistory, instance: Optional[_Instance], keys: list):
        self._owner = owner
        self._instance = instance
        self._keys = dict(keys)
        self._order = [k for _, k in keys]
        self._marked: list = []
        self.new = 0
        self.resent = 0

    def is_new(self, position: str) -> bool:
        """True when the piece at `position` is new to this conversation (record it);
        False when it was sent unchanged in an earlier request. Unknown positions are new."""
        key = self._keys.get(position)
        if key is not None and self._instance is not None and key in self._instance.seen:
            self.resent += 1
            return False
        return True

    def seen_before(self, position: str) -> bool:
        """True when the piece at `position` was sent unchanged in an earlier request. Read-only: unlike `is_new` it
        does not count (content moderation uses it to record each occurrence once)."""
        key = self._keys.get(position)
        return key is not None and self._instance is not None and key in self._instance.seen

    def remember(self, position: str) -> None:
        """Keep the piece at `position` for later requests without counting it: pieces the compression loop does not
        mark (a list-shaped tool result, read by content moderation) are registered as resent this way."""
        key = self._keys.get(position)
        if key is not None and self._instance is not None and key not in self._marked:
            self._marked.append(key)

    def was_sent(self, position: str) -> bool:
        """`not is_new(position)` without counting it (for looking ahead, e.g. the compile prefetch)."""
        return self.seen_before(position)

    def mark(self, position: str) -> None:
        """The piece at `position` was processed (and recorded, when new)."""
        key = self._keys.get(position)
        if self._instance is not None and key is not None and key in self._instance.seen:
            return
        self.new += 1
        if key is not None:
            self._marked.append(key)

    def commit(self) -> None:
        """Remember this request's marked pieces and its shape for later requests."""
        inst = self._instance
        if inst is None:
            return
        if len(inst.seen) + len(self._marked) > self._owner._max_pieces:
            inst.seen.clear()
        inst.seen.update(self._marked[-self._owner._max_pieces:])
        if self._order:
            inst.last = self._order
        self._marked = []


# ── recording ────────────────────────────────────────────────────────────────

def record(name, config, requests):
    seen = SeenHistory(**config)
    convs = []
    for r in requests:
        if r["conv"] not in convs:
            convs.append(r["conv"])
    out = []
    for r in requests:
        pieces = [tuple(p) for p in r["pieces"]]
        req = seen.begin(r["conv"], pieces)
        before = [req.seen_before(pos) for pos, _ in pieces]
        decisions = []
        for pos, _ in pieces:
            decisions.append(req.is_new(pos))
            if pos in r["remember"]:
                req.remember(pos)
            elif pos not in r["fail"]:
                req.mark(pos)
        if r["commit"]:
            req.commit()
        out.append({"seen_before": before, "decisions": decisions, "new": req.new, "resent": req.resent,
                    "sizes": {c: seen.size(c) for c in convs}})
    return {"name": name, "config": config, "requests": requests, "out": out}


def req(conv, pieces, fail=(), remember=(), commit=True):
    return {"conv": conv, "pieces": [list(p) for p in pieces], "fail": list(fail), "remember": list(remember),
            "commit": commit}


CFG = {"max_conversations": 64, "max_pieces": 50_000, "max_instances": 8, "enabled": True}
SYS, U, A1, R1 = ("system", "sys prompt"), ("m0", "fix the tests"), ("m1.0", "running pytest"), ("m2.0", "3 failed")


def hand_cases():
    yield "only-pieces-from-earlier-requests", CFG, [
        req("conv", [SYS, U]), req("conv", [SYS, U, A1, R1]),
        req("conv", [SYS, U, A1, R1, ("m3", "same text, new position")]), req("other-conv", [SYS, U])]
    yield "changed-bytes-at-a-seen-position", CFG, [
        req("c", [SYS, U, A1, R1]), req("c", [SYS, U, ("m1.0", "running pytest -x"), R1, ("m3", "next")])]
    b = [SYS, U, ("m1.0", "reading the file instead"), ("m2.0", "def test(): ...")]
    yield "diverging-branches-of-one-key", CFG, [
        req("c", [SYS, U, A1, R1]), req("c", b), req("c", [SYS, U, A1, R1, ("m3.0", "fixed it")]),
        req("c", b + [("m3.0", "now the file is clear")])]
    yield "shorter-request-is-its-own-instance", CFG, [
        req("c", [SYS, U, A1, R1]), req("c", [SYS, U]), req("c", [SYS, U, A1, R1, ("m3.0", "next")])]
    yield "marked-only-after-processing", CFG, [
        req("c", [SYS, U, A1], fail=["m1.0"]), req("c", [SYS, U, A1, R1])]
    yield "bounded", dict(CFG, max_conversations=2, max_pieces=3), [
        req("a", [U]), req("b", [U]), req("c", [U]), req("a", [U]),
        req("c", [U] + [(f"m{i}", "y") for i in range(1, 6)])]
    yield "disabled-records-everything", dict(CFG, enabled=False), [req("c", [SYS, U]), req("c", [SYS, U])]
    yield "remember-registers-without-counting", CFG, [
        req("c", [SYS, U, A1], remember=["m1.0"]), req("c", [SYS, U, A1, R1], remember=["m1.0"])]
    yield "uncommitted-request-is-forgotten", CFG, [
        req("c", [SYS, U], commit=False), req("c", [SYS, U, A1])]
    yield "duplicate-positions-last-wins", CFG, [
        req("c", [SYS, ("m0", "a"), ("m0", "b")]), req("c", [SYS, ("m0", "b"), A1]), req("c", [SYS, ("m0", "a")])]
    yield "empty-request", CFG, [req("c", []), req("c", [SYS]), req("c", []), req("c", [SYS, U])]
    yield "unicode-and-empty-text", CFG, [
        req("c", [("system", ""), ("m0", "héllo ✓ 日本"), ("m1", "")]),
        req("c", [("system", ""), ("m0", "héllo ✓ 日本"), ("m1", ""), ("m2", "x")])]
    yield "instance-cap-evicts-least-recent", dict(CFG, max_instances=2), [
        req("c", [U, ("m1", "a")]), req("c", [U, ("m1", "b")]), req("c", [U, ("m1", "c")]),
        req("c", [U, ("m1", "a"), ("m2", "z")]), req("c", [U, ("m1", "c"), ("m2", "z")])]


def random_case(rng, i):
    config = {"max_conversations": rng.choice([1, 2, 3, 64]), "max_pieces": rng.choice([2, 4, 7, 50_000]),
              "max_instances": rng.choice([1, 2, 3, 8]), "enabled": rng.random() > 0.08}
    convs = {c: [] for c in rng.sample(["a", "b", "c", "d"], rng.randint(1, 3))}
    vocab = ["ok", "yes", "ls", "3 failed", "done", "x", "running", "fix it"]
    requests = []
    for _ in range(rng.randint(3, 18)):
        conv = rng.choice(list(convs))
        hist = convs[conv]
        roll = rng.random()
        if not hist or roll < 0.45:
            hist = hist + [(f"m{len(hist)}.{rng.randint(0, 1)}", rng.choice(vocab)) for _ in range(rng.randint(1, 3))]
        elif roll < 0.6 and len(hist) > 1:
            k = rng.randrange(len(hist))
            hist = hist[:k] + [(hist[k][0], hist[k][1] + "!")] + hist[k + 1:]
        elif roll < 0.72:
            hist = hist[:rng.randint(1, len(hist))]  # a shorter side call or a branch point
        elif roll < 0.8 and len(hist) > 1:
            hist = hist[:-1] + [(hist[-1][0], rng.choice(vocab))]  # the last piece differs
        pieces = [("system", "sys")] + hist if rng.random() > 0.2 else list(hist)
        if rng.random() < 0.5:
            convs[conv] = hist
        positions = [p for p, _ in pieces]
        fail = [p for p in positions if rng.random() < 0.08]
        remember = [p for p in positions if p not in fail and rng.random() < 0.06]
        requests.append(req(conv, pieces, fail, remember, commit=rng.random() > 0.06))
    return f"random-{i:02d}", config, requests


def main():
    HERE.mkdir(parents=True, exist_ok=True)
    for old in HERE.glob("*.json"):
        old.unlink()
    cases = list(hand_cases())
    rng = random.Random(20261023)
    cases += [random_case(rng, i) for i in range(40)]
    for n, (name, config, requests) in enumerate(cases, 1):
        case = record(name, config, requests)
        (HERE / f"{n:02d}-{name}.json").write_text(json.dumps(case, ensure_ascii=False, indent=1) + "\n",
                                                   encoding="utf-8", newline="\n")
    print(f"{len(cases)} cases")


if __name__ == "__main__":
    main()
